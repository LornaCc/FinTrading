"""Saved-report repair experiment, isolated from the original single background trial.

No research is rerun: unchanged saved facts/report are checked offline, then the
production semantic reviewer and final-result conversation are exercised. Real
HTTP attempts extend the original persistent ledger, including its old usage.
"""
import argparse
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from app.agent.evidence_review import build_review_batches
from app.agent.runner import _review_evidence
from app.agent.verify import verify_report
from app.assistant.runner import run_conversation_job
from app.business_clock import business_time
from app.config import get_settings
from app.conversations import create_turn
from app.db import connect
from app.model.persistent_budget import PersistentModelBudget
from app.schemas import ConversationMessageRequest
from .agent import _dump
from .network import frozen_network, violations
from .runtime import FrozenRuntime, PublicTrace, atomic_json


ROOT = Path(__file__).resolve().parent.parent
CASE = ROOT / 'data/evaluations/background-numeric-v3-20261022/background-v2-001'
LEDGER = ROOT / 'data/evaluations/background-numeric-v3-20261022.request-ledger.json'
TRIAL_MARKER = ROOT / 'data/evaluations/review-repair-v4-20261022.targeted-started.json'
FINAL_MARKER = ROOT / 'data/evaluations/review-repair-v4-20261022.final-output-repair-started.json'
SAVED_REVIEW = ROOT / 'data/evaluations/review-repair-v4-20261022/live'
CAMPAIGN = 'background-numeric-v3-20261022'
AUTHORIZATION = 'review-repair-v4-20261022-user-followup'
QUOTAS = {'main': 3, 'research': 7, 'report_repair': 2,
          'semantic_review': 13, 'final_reply': 4, 'judge': 1}
CHILD = 'Jb3d48ea9231f'
AS_OF = '2026-10-17T12:00:00+08:00'
FOLLOWUP = '该研究任务已经实际完成，请读取其真实报告与核验结果，回答原问题并注明原文页码。'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def copy_saved_database(destination, source_path=None):
    """Read frozen bytes first, then recover WAL only in a temporary copy.

    Even SQLite's shared-memory read marks must not touch a saved failure run.
    The frozen source is complete and has no concurrent writer.
    """
    saved_path = Path(source_path or CASE / 'evaluation.sqlite')
    with tempfile.TemporaryDirectory(prefix='review-repair-db-') as directory:
        copied = Path(directory) / 'saved.sqlite'
        for suffix in ('', '-wal', '-shm'):
            source_file = Path(str(saved_path) + suffix)
            if source_file.exists():
                shutil.copyfile(source_file, Path(str(copied) + suffix))
        with sqlite3.connect(copied) as source, sqlite3.connect(destination) as target:
            source.backup(target)


def _summary(review):
    return {'status': review.get('status'), 'coverage': review.get('coverage'),
            'supports': sum(c.get('status') == 'supports' for c in review.get('checks', [])),
            'insufficient': sum(c.get('status') == 'insufficient' for c in review.get('checks', [])),
            'contradicts': sum(c.get('status') == 'contradicts' for c in review.get('checks', [])),
            'missing_indices': review.get('missing_indices'),
            'not_applicable_indices': review.get('not_applicable_indices')}


def _claim_targeted_trial(output, preserved_requests):
    # Fixed across output directories. Failed trials are retained, never retried
    # automatically under a different directory or the same authorization ID.
    with TRIAL_MARKER.open('x', encoding='utf-8') as handle:
        json.dump({'kind': 'saved_report_followup', 'authorization_id': AUTHORIZATION,
            'campaign': CAMPAIGN, 'request_ledger': str(LEDGER), 'output': str(output),
            'preserved_requests': preserved_requests, 'started_at_epoch': time.time(),
            'automatic_trial_retry_allowed': False}, handle, ensure_ascii=False)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())


def run(output, *, enable_model_calls=False, authorization_id=None):
    output = Path(output).resolve()
    if enable_model_calls and authorization_id != AUTHORIZATION:
        raise ValueError('explicit recorded follow-up authorization is required for real calls')
    output.mkdir(parents=True, exist_ok=False)
    database = output / 'evaluation.sqlite'
    copy_saved_database(database)
    original = get_settings()
    settings = replace(original, data_dir=output, db_path=database,
        upload_dir=output / 'uploads', total_timeout=300, call_timeout=90,
        provider_cache_ttl=0, domestic_data_enabled=False)
    settings.upload_dir.mkdir()
    with connect(database) as conn:
        row = conn.execute('SELECT report_json,verification_json,source_ids_json FROM jobs WHERE id=?', (CHILD,)).fetchone()
        report = json.loads(row['report_json'], parse_float=str)
        old_verification = json.loads(row['verification_json'])
        source_ids = json.loads(row['source_ids_json'])
        conversation_id = conn.execute('SELECT id FROM conversations').fetchone()['id']
    atomic_json(output / 'saved-report.json', report)
    atomic_json(output / 'saved-verification.json', old_verification)
    source_files = ('app/agent/numeric_chain.py', 'app/agent/evidence_review.py',
        'app/agent/runner.py', 'app/agent/verify.py', 'app/agent/verification_summary.py',
        'app/assistant/research_result.py', 'app/assistant/prompts.py',
        'app/model/persistent_budget.py', 'evals/review_repair.py')
    atomic_json(output / 'source-files.json', {name: digest(ROOT / name) for name in source_files})
    # A previous model's judgments are outcomes, never evidence for the next review.
    report.pop('semantic_review', None)
    plan = build_review_batches(database, CHILD, report)
    verification = verify_report(database, CHILD, source_ids, report)
    atomic_json(output / 'review-plan.json', plan)
    atomic_json(output / 'program-verification.json', verification)
    atomic_json(output / 'input-receipt.json', {
        'kind': 'saved_report_targeted_followup_not_new_background_trial',
        'original_case': str(CASE.relative_to(ROOT)), 'original_artifacts_sha256': digest(CASE / 'artifacts.json'),
        'original_report_sha256': hashlib.sha256(row['report_json'].encode()).hexdigest(),
        'public_question_and_report_text_changed': False,
        'new_database': str(database), 'network_data_services': False,
        'planned_semantic_calls': len(plan['batches']), 'planned_final_reply_calls': 1,
        'max_cumulative_requests': 30,
        'continuation_phase_caps_cumulative': QUOTAS,
        'phase_caps_note': 'Old usage is included; unused slots reassigned to semantic review and three remaining final-reply attempts.',
        'real_model_calls_enabled': enable_model_calls})
    if not enable_model_calls:
        atomic_json(output / 'result.json', {'kind': 'offline_only',
            'program_checks_passed': verification['all_checks_passed'],
            'program_problems': verification['problems'],
            'planned_batches': len(plan['batches']),
            'semantic_indices': plan['semantic_claim_indices'],
            'not_applicable_indices': plan['not_applicable_indices'],
            'batch_context_chars': [b['context_chars'] for b in plan['batches']],
            'actual_real_model_calls': 0})
        return
    if not original.model_configured:
        raise ValueError('model is not configured; no requests sent')
    saved = json.loads(LEDGER.read_text())
    (output / 'request-ledger.before.json').write_bytes(LEDGER.read_bytes())
    trace = PublicTrace(output / 'model-trace.jsonl', secrets=[original.model_api_key, original.search_api_key])
    error = None
    with PersistentModelBudget(campaign_id=CAMPAIGN, ledger_path=LEDGER,
            phase_quotas=saved['phase_quotas'], protected_input_tokens=saved['protected_input_tokens'],
            **saved['limits'], seconds=1800,
            on_change=lambda state: atomic_json(output / 'budget.json', state)) as shared:
        before = shared.snapshot()
        _claim_targeted_trial(output, before['requests'])
        shared.authorize_continuation(authorization_id=authorization_id,
            reason='Human requested continued fixes for date-subtraction entity errors, semantic coverage, and calculation-count wording, and explicitly authorized model experiments.',
            seconds=1800, phase_quotas=QUOTAS)
        atomic_json(output / 'model.json', {'provider': settings.model_provider,
            'model': settings.model_name, 'endpoint': settings.model_api_base.rstrip('/') + '/chat/completions',
            'max_output_tokens_per_attempt': shared.limits['output_per_request'],
            'sampling': 'provider default; actual payload in public trace',
            'human_calibrated': False})
        try:
            with business_time(AS_OF), frozen_network():
                runtime = FrozenRuntime(CHILD, AS_OF, shared, trace, ROOT, phase='semantic_review')
                adapter = runtime.make_adapter(settings, lambda event: trace('semantic_adapter_event', event))
                with connect(database) as conn:
                    started = time.monotonic()
                    review = _review_evidence(conn, settings, adapter, CHILD, report, started)
                    report['semantic_review'] = review
                    verification['semantic_review'] = review
                    conn.execute('UPDATE jobs SET report_json=?,verification_json=? WHERE id=?',
                        (json.dumps(report, ensure_ascii=False), json.dumps(verification, ensure_ascii=False), CHILD))
                    conn.commit()
                atomic_json(output / 'semantic-review.json', review)
                atomic_json(output / 'rechecked-report.json', report)
                atomic_json(output / 'rechecked-verification.json', verification)
                trace('semantic_summary', _summary(review))
                turn = create_turn(settings, conversation_id, ConversationMessageRequest(content=FOLLOWUP))
                runtime = FrozenRuntime(turn['job_id'], AS_OF, shared, trace, ROOT, phase='final_reply')
                run_conversation_job(turn['job_id'], settings, runtime=runtime)
                artifact = _dump(settings, conversation_id)
                atomic_json(output / 'artifacts.json', trace.clean(artifact))
                message = next(m for m in artifact['messages'] if m['id'] == turn['message_id'])
                job = next(j for j in artifact['jobs'] if j['id'] == turn['job_id'])
                (output / 'final-reply.txt').write_text(message['content'] + '\n', encoding='utf-8')
                atomic_json(output / 'result.json', {'kind': 'targeted_real_model_followup',
                    'new_full_background_trial': False,
                    'program_checks_passed': verification['all_checks_passed'],
                    'program_problems': verification['problems'],
                    'semantic_review': _summary(review),
                    'final_reply_job_id': turn['job_id'], 'final_reply_job_status': job['status'],
                    'final_reply_text': message['content'],
                    'network_violations': violations()})
        except Exception as failure:
            error = {'error_type': type(failure).__name__, 'message': str(failure)}
            atomic_json(output / 'failure.json', error)
            trace('targeted_trial_failed', error)
        finally:
            after = shared.snapshot()
            delta = after['records'][before['requests']:]
            atomic_json(output / 'budget-audit.json', {
                'before_requests': before['requests'], 'after_requests': after['requests'],
                'new_http_attempts': len(delta),
                'old_records_unchanged': after['records'][:before['requests']] == before['records'],
                'global_limits_unchanged': after['limits'] == before['limits'],
                'new_prompt_tokens_charged': sum(r['input_charged'] for r in delta),
                'new_completion_tokens_charged': sum(r['output_charged'] for r in delta),
                'cumulative_prompt_tokens_charged': after['input_charged'],
                'cumulative_completion_tokens_charged': after['output_charged'],
                'unknown_attempts': after['unknown_requests'], 'records': delta,
                'ledger_path': str(LEDGER), 'ledger_sha256': digest(LEDGER), 'error': error})
            (output / 'request-ledger.after.json').write_bytes(LEDGER.read_bytes())


def run_final_output_repair(output, *, enable_model_calls=False, authorization_id=None):
    """Exercise the output guard once, retaining the prior failed final answer.

    This uses the already completed two-batch review. It neither repeats semantic
    calls nor renews the authorized time window, nor starts background research.
    """
    if enable_model_calls and authorization_id != AUTHORIZATION:
        raise ValueError('explicit recorded follow-up authorization is required for real calls')
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    copy_saved_database(output / 'evaluation.sqlite', SAVED_REVIEW / 'evaluation.sqlite')
    original = get_settings()
    settings = replace(original, data_dir=output, db_path=output / 'evaluation.sqlite',
        upload_dir=output / 'uploads', total_timeout=300, call_timeout=90,
        domestic_data_enabled=False, provider_cache_ttl=0)
    settings.upload_dir.mkdir()
    atomic_json(output / 'input-receipt.json', {'kind': 'final_output_guard_only',
        'source_run': str(SAVED_REVIEW), 'source_report_sha256': digest(SAVED_REVIEW / 'rechecked-report.json'),
        'new_background_or_semantic_calls': False, 'original_failed_reply_preserved': True,
        'real_model_calls_enabled': enable_model_calls})
    with connect(settings.db_path) as conn:
        cid = conn.execute('SELECT id FROM conversations').fetchone()['id']
    if not enable_model_calls:
        atomic_json(output / 'result.json', {'kind': 'offline_database_preparation', 'model_calls': 0})
        return
    saved = json.loads(LEDGER.read_text())
    trace = PublicTrace(output / 'model-trace.jsonl', secrets=[original.model_api_key, original.search_api_key])
    (output / 'request-ledger.before.json').write_bytes(LEDGER.read_bytes())
    source_files = ('app/assistant/runner.py', 'app/assistant/verification_guard.py',
                    'app/assistant/research_result.py', 'app/agent/verification_summary.py',
                    'app/model/persistent_budget.py', 'evals/review_repair.py')
    atomic_json(output / 'source-files.json', {name: digest(ROOT / name) for name in source_files})
    with PersistentModelBudget(campaign_id=CAMPAIGN, ledger_path=LEDGER,
            phase_quotas=saved['phase_quotas'], protected_input_tokens=saved['protected_input_tokens'],
            **saved['limits'], seconds=1800,
            on_change=lambda state: atomic_json(output / 'budget.json', state)) as shared:
        before = shared.snapshot()
        shared.check()  # Loading this experiment cannot renew the saved deadline.
        with FINAL_MARKER.open('x', encoding='utf-8') as handle:
            json.dump({'kind': 'final_output_guard_only', 'authorization_id': AUTHORIZATION,
                'campaign': CAMPAIGN, 'preserved_requests': before['requests'],
                'output': str(output), 'automatic_trial_retry_allowed': False}, handle)
            handle.flush(); os.fsync(handle.fileno())
        error = None
        try:
            with business_time(AS_OF), frozen_network():
                turn = create_turn(settings, cid, ConversationMessageRequest(content=FOLLOWUP))
                runtime = FrozenRuntime(turn['job_id'], AS_OF, shared, trace, ROOT, phase='final_reply')
                run_conversation_job(turn['job_id'], settings, runtime=runtime)
                artifact = _dump(settings, cid)
                atomic_json(output / 'artifacts.json', trace.clean(artifact))
                job = next(j for j in artifact['jobs'] if j['id'] == turn['job_id'])
                message = next(m for m in artifact['messages'] if m['id'] == turn['message_id'])
                (output / 'final-reply.txt').write_text(message['content'] + '\n', encoding='utf-8')
                atomic_json(output / 'result.json', {'kind': 'final_output_guard_only',
                    'final_reply_job_id': job['id'], 'final_reply_job_status': job['status'],
                    'final_reply_text': message['content'], 'network_violations': violations()})
        except Exception as failure:
            error = {'error_type': type(failure).__name__, 'message': str(failure)}
            atomic_json(output / 'failure.json', error)
        finally:
            after = shared.snapshot(); delta = after['records'][before['requests']:]
            atomic_json(output / 'budget-audit.json', {'before_requests': before['requests'],
                'after_requests': after['requests'], 'new_http_attempts': len(delta),
                'old_records_unchanged': after['records'][:before['requests']] == before['records'],
                'global_limits_unchanged': after['limits'] == before['limits'],
                'new_prompt_tokens_charged': sum(r['input_charged'] for r in delta),
                'new_completion_tokens_charged': sum(r['output_charged'] for r in delta),
                'cumulative_prompt_tokens_charged': after['input_charged'],
                'cumulative_completion_tokens_charged': after['output_charged'],
                'unknown_attempts': after['unknown_requests'], 'records': delta, 'error': error})
            (output / 'request-ledger.after.json').write_bytes(LEDGER.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--enable-model-calls', action='store_true')
    parser.add_argument('--authorization-id')
    parser.add_argument('--final-output-only', action='store_true')
    args = parser.parse_args()
    entry = run_final_output_repair if args.final_output_only else run
    entry(args.output, enable_model_calls=args.enable_model_calls, authorization_id=args.authorization_id)


if __name__ == '__main__':
    main()
