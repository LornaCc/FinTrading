"""Explicitly authorized, single saved-report live validation of v5 contracts.

Continues the original durable ledger without resetting old requests. The saved
report and sources are copied; this is not a new end-to-end research trial.
"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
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
from .agent import _dump, grade
from .contract_replay import preserved_hashes
from .dataset import load_cases
from .network import frozen_network, violations
from .review_repair import ROOT, CHILD, LEDGER, CAMPAIGN, AS_OF, FOLLOWUP, copy_saved_database, _summary
from .runtime import FrozenRuntime, PublicTrace, atomic_json

SOURCE = ROOT / 'data/evaluations/review-repair-v4-20261022/final-output-live'
MARKER = ROOT / 'data/evaluations/harness-contract-v5-20261022.saved-live-started.json'
AUTHORIZATION = 'harness-v5-20261022-direct-real-test-authorization'
QUOTAS = {'main': 3, 'research': 7, 'report_repair': 4,
          'semantic_review': 8, 'final_reply': 6, 'judge': 2}
REASON = 'User explicitly instructed real model testing now and delegated experiment budget decisions; continue usage without resetting prior requests.'


def run(output, *, enable_model_calls=False):
    if enable_model_calls and MARKER.exists():
        raise ValueError('saved live trial already attempted; no automatic trial retry')
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    preserved = preserved_hashes()
    atomic_json(output / 'preserved.before.json', preserved)
    copy_saved_database(output / 'evaluation.sqlite', SOURCE / 'evaluation.sqlite')
    original = get_settings()
    settings = replace(original, data_dir=output, db_path=output / 'evaluation.sqlite',
        upload_dir=output / 'uploads', total_timeout=300, call_timeout=90,
        provider_cache_ttl=0, domestic_data_enabled=False)
    settings.upload_dir.mkdir()
    cases, gold, _ = load_cases(ROOT, 'agent', 'evals/versions/agent-repair-v2')
    case = next(item for item in cases if item['case_id'] == 'background-v2-001')
    with connect(settings.db_path) as conn:
        row = conn.execute('SELECT * FROM jobs WHERE id=?', (CHILD,)).fetchone()
        report = json.loads(row['report_json'])
        source_ids = json.loads(row['source_ids_json'])
        cid = conn.execute('SELECT id FROM conversations').fetchone()['id']
    old_review = report.pop('semantic_review', None)
    plan = build_review_batches(settings.db_path, CHILD, report)
    atomic_json(output / 'review-plan.json', plan)
    atomic_json(output / 'old-review.json', old_review)
    atomic_json(output / 'input-receipt.json', {'kind': 'saved_report_live_regression',
        'new_end_to_end_trial': False, 'report_text_and_facts_unchanged': True,
        'source_run': str(SOURCE), 'model_calls_enabled': enable_model_calls,
        'authorization_id': AUTHORIZATION, 'authorization_reason': REASON,
        'planned_semantic_requests': len(plan['batches']), 'planned_final_requests': 1,
        'planned_judge_requests': 1, 'cumulative_phase_caps': QUOTAS,
        'prior_job_repair_allowance_not_reset': True})
    if not enable_model_calls:
        return {'kind': 'offline_preparation', 'planned_requests': len(plan['batches']) + 2}
    if not original.model_configured:
        raise ValueError('model is not configured; no model requests sent')
    saved = json.loads(LEDGER.read_text())
    (output / 'request-ledger.before.json').write_bytes(LEDGER.read_bytes())
    trace = PublicTrace(output / 'model-trace.jsonl', secrets=[original.model_api_key, original.search_api_key])
    with MARKER.open('x') as handle:
        json.dump({'authorization_id': AUTHORIZATION, 'output': str(output),
                   'automatic_trial_retry_allowed': False, 'previous_requests': len(saved['records'])}, handle)
    result = {'kind': 'saved_report_live_regression', 'new_end_to_end_trial': False}
    with PersistentModelBudget(campaign_id=CAMPAIGN, ledger_path=LEDGER,
            phase_quotas=saved['phase_quotas'], protected_input_tokens=saved['protected_input_tokens'],
            **saved['limits'], seconds=1800,
            on_change=lambda state: atomic_json(output / 'budget.json', state)) as shared:
        before = shared.snapshot()
        shared.authorize_continuation(authorization_id=AUTHORIZATION, reason=REASON,
                                      seconds=1800, phase_quotas=QUOTAS)
        atomic_json(output / 'model.json', {'provider': settings.model_provider,
            'model': settings.model_name, 'sampling': 'provider default',
            'output_per_request': shared.limits['output_per_request'], 'human_calibrated': False})
        try:
            with business_time(AS_OF), frozen_network():
                runtime = FrozenRuntime(CHILD, AS_OF, shared, trace, ROOT, phase='semantic_review')
                adapter = runtime.make_adapter(settings, lambda event: trace('semantic_adapter_event', event))
                with connect(settings.db_path) as conn:
                    review = _review_evidence(conn, settings, adapter, CHILD, report, time.monotonic())
                    report['semantic_review'] = review
                    verification = verify_report(settings.db_path, CHILD, source_ids, report)
                    verification['semantic_review'] = review
                    conn.execute('UPDATE jobs SET report_json=?,verification_json=? WHERE id=?',
                        (json.dumps(report, ensure_ascii=False), json.dumps(verification, ensure_ascii=False), CHILD))
                    conn.commit()
                atomic_json(output / 'semantic-review.json', review)
                atomic_json(output / 'report.json', report)
                atomic_json(output / 'verification.json', verification)
                print(json.dumps({'stage': 'semantic_review', **_summary(review)}, ensure_ascii=False), flush=True)
                item = create_turn(settings, cid, ConversationMessageRequest(content=FOLLOWUP))
                runtime = FrozenRuntime(item['job_id'], AS_OF, shared, trace, ROOT, phase='final_reply')
                run_conversation_job(item['job_id'], settings, runtime=runtime)
                artifact = _dump(settings, cid)
                atomic_json(output / 'artifacts.json', trace.clean(artifact))
                final = next(message for message in artifact['messages'] if message['id'] == item['message_id'])
                (output / 'final-reply.txt').write_text(final['content'] + '\n')
                scored = grade(settings, case, gold[case['case_id']], artifact, runtime,
                               {'moutai-2024': 'Seval_moutai_2024'})
                result.update(semantic_review=_summary(review), final_message_id=final['id'],
                              final_job_id=item['job_id'], score=scored, network_violations=violations())
        except Exception as failure:
            result['error'] = trace.clean({'type': type(failure).__name__, 'message': str(failure)})
            trace('saved_live_failed', result['error'])
        finally:
            after = shared.snapshot()
            delta = after['records'][before['requests']:]
            result.update(new_http_attempts=len(delta), cumulative_requests=after['requests'],
                          old_requests_unchanged=after['records'][:before['requests']] == before['records'])
            atomic_json(output / 'budget-audit.json', {'before_requests': before['requests'],
                'after_requests': after['requests'], 'new_http_attempts': len(delta), 'records': delta,
                'old_records_unchanged': result['old_requests_unchanged'],
                'global_limits_unchanged': after['limits'] == before['limits']})
            (output / 'request-ledger.after.json').write_bytes(LEDGER.read_bytes())
    ledger_key = str(LEDGER.relative_to(ROOT))
    after_files = preserved_hashes()
    result['old_artifacts_unchanged'] = all(after_files.get(key) == value
        for key, value in preserved.items() if key != ledger_key)
    atomic_json(output / 'preserved.after.json', after_files)
    atomic_json(output / 'result.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps(result, ensure_ascii=False, indent=2))
