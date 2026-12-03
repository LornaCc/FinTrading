"""One fresh, supervised v5 development trial with an independent durable ledger.

The selected frozen task, source PDF and independent gold are unchanged. The
database starts empty and only the source parser/index are seeded; facts and
calculations must come from actual production agent tool calls. No trial retry.
"""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import time

from app.assistant.runner import run_conversation_job
from app.business_clock import business_time
from app.config import get_settings
from app.conversations import create_conversation, create_turn
from app.model.adapter import ModelError, ModelDeadlineExceeded
from app.model.persistent_budget import PersistentModelBudget
from app.schemas import ConversationMessageRequest
from .agent import _dump, _stage_statuses, grade, run_supervised
from .background_audit import ledger_audit
from .component import paragraphs, seed_database
from .dataset import load_cases
from .final_judge_contract import PROMPT_VERSION
from .network import frozen_network, violations, FrozenNetworkError
from .runtime import FrozenRuntime, PublicTrace, atomic_json
from .visibility import context_visibility


ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = 'harness-fresh-v5-20261022'
AUTHORIZATION = 'harness-v5-20261022-user-authorized-real-tests'
CASE_ID = 'background-v2-001'
DATASET = 'evals/versions/agent-repair-v2'
LEDGER = 'data/evaluations/' + CAMPAIGN + '.request-ledger.json'
MARKER = 'data/evaluations/' + CAMPAIGN + '.trial-started.json'
OLD_LEDGER = 'data/evaluations/background-numeric-v3-20261022.request-ledger.json'
CONFIG = {'schema_version': 1, 'mode': 'agent_frozen', 'campaign': CAMPAIGN,
          'dataset_bundle': DATASET, 'case_ids': [CASE_ID], 'repeats': 1,
          'request_ledger': LEDGER, 'trial_start_marker': MARKER,
          'phase_quotas': {'main': 3, 'research': 10, 'report_repair': 2,
                           'semantic_review': 11, 'final_reply': 3, 'judge': 1},
          'protected_input_tokens': {'final_reply': 65536, 'judge': 16384},
          'budget': {'max_requests': 30, 'max_input_tokens': 1000000,
                     'max_output_tokens': 100000, 'output_per_request': 4096,
                     'seconds': 1800, 'case_seconds': 600},
          'judge': {'enabled': True, 'version': PROMPT_VERSION,
                    'human_calibrated': False},
          'authorization': {'id': AUTHORIZATION,
              'human_request': '你可以直接执行真实请求用于测试，我不想grant 预算给对照试验，你先做应该做的实验吧',
              'scope': 'One fresh production-flow development verification; no automatic trial retry.'},
          'separate_verification_campaign': True,
          'old_campaign_is_not_reset': True}


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _prior_receipt(root):
    path = root / OLD_LEDGER
    if not path.exists():
        return {'path': OLD_LEDGER, 'available': False}
    state = json.loads(path.read_text())
    return {'path': OLD_LEDGER, 'available': True, 'sha256': _digest(path),
            'campaign': state['campaign_id'], 'requests': len(state['records'])}


def _preflight(root):
    cases, gold, documents = load_cases(root, 'agent', DATASET)
    case = next(item for item in cases if item['case_id'] == CASE_ID)
    for identity in case['allowed_document_ids']:
        doc = documents[identity]
        if _digest(root / doc['path']) != doc['sha256']:
            raise ValueError('frozen source PDF hash mismatch: ' + identity)
    return case, gold, documents


def _claim(root, output):
    ledger, marker = root / LEDGER, root / MARKER
    if ledger.exists() or marker.exists():
        raise ValueError('fresh verification campaign already started; no retry or budget reset')
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x', encoding='utf-8') as handle:
        json.dump({'campaign': CAMPAIGN, 'case_id': CASE_ID, 'output': str(output),
                   'request_ledger': str(ledger), 'authorization': CONFIG['authorization'],
                   'started_at_epoch': time.time(), 'automatic_trial_retry_allowed': False,
                   'prior_campaign': _prior_receipt(root)}, handle, ensure_ascii=False)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())


def _save_delivery(case_dir, artifact, records, followup_id):
    chats = {job['id'] for job in artifact['jobs'] if job['mode'] == 'chat'}
    drafts = [{'job_id': item.get('job_id'), 'message': item.get('message')}
              for item in records if item.get('kind') == 'model_response' and item.get('job_id') in chats]
    final_drafts = [item for item in drafts if item['job_id'] == followup_id
                    and (item.get('message') or {}).get('content')
                    and not (item.get('message') or {}).get('tool_calls')]
    rejected = [event for event in artifact['events'] if event['name'] in {
        'verification_reply_rejected', 'verification_safe_fallback', 'verification_state_delivery',
        'research_amount_reply_rejected', 'semantic_feedback_patch_rejected'}]
    final = next((message for message in reversed(artifact['messages']) if message['role'] == 'assistant'
                  and message['job_id'] == followup_id), None)
    atomic_json(case_dir / 'assistant-model-drafts.json', drafts)
    atomic_json(case_dir / 'first-final-draft.json', final_drafts[0] if final_drafts else None)
    atomic_json(case_dir / 'rejection-and-fallback-events.json', rejected)
    atomic_json(case_dir / 'final-delivery.json', final)
    (case_dir / 'final-reply.txt').write_text((final or {}).get('content', '') + '\n', encoding='utf-8')


@contextmanager
def _budget(root, output, config):
    """Open the one campaign owner; explicit patch continuations retain tickets."""
    limits = {key: value for key, value in config['budget'].items() if key != 'case_seconds'}
    continuation = config.get('continuation')
    quotas, protected = config['phase_quotas'], config['protected_input_tokens']
    if continuation:
        ledger = root / LEDGER
        if _digest(ledger) != continuation['ledger_sha256_before']:
            raise ValueError('ledger changed after controlled patch preflight')
        saved = json.loads(ledger.read_text())
        if saved['limits'] != {key: value for key, value in limits.items() if key != 'seconds'}:
            raise ValueError('patch continuation cannot change original global limits')
        quotas, protected = saved['phase_quotas'], saved['protected_input_tokens']
        (output / 'request-ledger.before.json').write_bytes(ledger.read_bytes())
    with PersistentModelBudget(campaign_id=CAMPAIGN, ledger_path=root / LEDGER,
            phase_quotas=quotas, protected_input_tokens=protected, **limits,
            on_change=lambda state: atomic_json(output / 'budget.json', state)) as shared:
        before = shared.snapshot()
        if continuation:
            shared.authorize_continuation(authorization_id=continuation['authorization_id'],
                reason=continuation['reason'], seconds=limits['seconds'], phase_quotas=config['phase_quotas'])
        try:
            yield shared
        finally:
            after = shared.snapshot()
            delta = after['records'][before['requests']:]
            atomic_json(output / 'request-delta.json', {
                'campaign': CAMPAIGN, 'before_requests': before['requests'],
                'after_requests': after['requests'], 'new_http_attempts': len(delta),
                'old_records_unchanged': after['records'][:before['requests']] == before['records'],
                'global_limits_unchanged': after['limits'] == before['limits'],
                'new_input_charged': sum(item['input_charged'] for item in delta),
                'new_output_charged': sum(item['output_charged'] for item in delta),
                'records': delta})
            (output / 'request-ledger.after.json').write_bytes((root / LEDGER).read_bytes())


def _worker(root_string, output_string, config, cache_string):
    root, output = Path(root_string), Path(output_string)
    cache = Path(cache_string) if cache_string else None
    case, gold, documents = _preflight(root)
    original = get_settings()
    if not original.model_configured:
        atomic_json(output / 'worker-error.json', {'reason': 'model_not_configured'})
        return
    limits = config['budget']
    case_dir = output / CASE_ID
    case_dir.mkdir()
    started = time.monotonic()
    atomic_json(output / 'progress.json', {'case_id': CASE_ID, 'started_monotonic': started, 'state': 'running'})
    trace = PublicTrace(case_dir / 'model-trace.jsonl', secrets=[original.model_api_key, original.search_api_key])
    settings = replace(original, data_dir=case_dir, db_path=case_dir / 'evaluation.sqlite',
                       upload_dir=case_dir / 'uploads', total_timeout=min(original.total_timeout, limits['case_seconds']),
                       provider_cache_ttl=0)
    settings.upload_dir.mkdir()
    atomic_json(output / 'model.json', {'provider': settings.model_provider, 'model': settings.model_name,
        'sampling': 'provider defaults; actual request payloads in public trace',
        'max_tokens': limits['output_per_request'], 'prompt_override': False})
    artifact = None
    cid = followup_id = None
    mapping, runtimes = {}, []
    followup_performed = flow_completed = False
    valid, error = True, None
    v0 = len(violations())
    with _budget(root, output, config) as shared:
        try:
            with business_time(case['as_of']), frozen_network():
                selected = {key: documents[key] for key in case['allowed_document_ids']}
                parsed, receipts = {}, {}
                for key, doc in selected.items():
                    parsed[key], receipts[key] = paragraphs(root, doc, cache)
                mapping = seed_database(root, settings.db_path, selected, parsed)
                atomic_json(case_dir / 'source-receipts.json', {'parser_cache': receipts, 'mapping': mapping,
                    'facts_preseeded': False, 'calculations_preseeded': False, 'old_job_database_copied': False})
                cid = create_conversation(settings)['conversation']['id']
                for index, question in enumerate(case['turns']):
                    item = create_turn(settings, cid, ConversationMessageRequest(content=question,
                                       source_ids=list(mapping.values()) if index == 0 else None))
                    runtime = FrozenRuntime(item['job_id'], case['as_of'], shared, trace, root,
                                documents={doc['source_url']: doc for doc in selected.values()})
                    runtimes.append(runtime)
                    run_conversation_job(item['job_id'], settings, runtime=runtime)
                    runtime.wait_children(min(started + limits['case_seconds'], shared.deadline))
                artifact = _dump(settings, cid)
                children = [job for job in artifact['jobs'] if job['mode'] != 'chat']
                ready = bool(children) and all(job['status'] == 'succeeded' for job in children)
                if case.get('completion_followup') and ready:
                    item = create_turn(settings, cid, ConversationMessageRequest(content=case['completion_followup']))
                    followup_id = item['job_id']
                    runtime = FrozenRuntime(followup_id, case['as_of'], shared, trace, root,
                                documents={doc['source_url']: doc for doc in selected.values()}, phase='final_reply')
                    runtimes.append(runtime)
                    followup_performed = True
                    run_conversation_job(followup_id, settings, runtime=runtime)
                    runtime.wait_children(min(started + limits['case_seconds'], shared.deadline))
                trace('followup_decision', {'case_id': CASE_ID, 'performed': followup_performed,
                    'trigger': 'all_linked_children_succeeded',
                    'observed_children': [{'job_id': job['id'], 'status': job['status']} for job in children]})
                artifact = _dump(settings, cid)
                atomic_json(case_dir / 'artifacts.json', trace.clean(artifact))
                flow_completed = True
                scored = grade(settings, case, gold[CASE_ID], artifact, runtimes[-1], mapping)
        except Exception as failure:
            error = type(failure).__name__ + ': ' + str(failure)
            trace('trial_error', {'error_type': type(failure).__name__, 'message': str(failure)})
            valid = isinstance(failure, (ModelError, TimeoutError, FrozenNetworkError))
            scored = {'quality_status': 'fail' if valid else 'unscored', 'task_success': False,
                      'reason_codes': ['timeout_budget' if isinstance(failure, (TimeoutError, ModelDeadlineExceeded))
                                       else 'execution_or_harness'], 'judge': None}
        finally:
            if cid is not None:
                artifact = _dump(settings, cid)
                atomic_json(case_dir / 'artifacts.json', trace.clean(artifact))
            records = [json.loads(line) for line in trace.path.read_text().splitlines() if line.strip()] if trace.path.exists() else []
            if artifact is not None:
                _save_delivery(case_dir, artifact, records, followup_id)
                atomic_json(case_dir / 'context-visibility.json', context_visibility(records, artifact, gold[CASE_ID], mapping))
            snapshot = shared.snapshot()
            atomic_json(output / 'budget.json', snapshot)
            previous_trace = []
            if config.get('continuation'):
                baseline = root / config['continuation']['baseline_trace']
                previous_trace = [json.loads(line) for line in baseline.read_text().splitlines() if line.strip()]
            atomic_json(output / 'budget-audit.json', ledger_audit(snapshot, previous_trace + records))
    statuses = [job['status'] for job in artifact['jobs']] if artifact else []
    execution = ('timed_out' if 'timed_out' in statuses or time.monotonic() >= started + limits['case_seconds'] else
                 'succeeded' if statuses and all(status == 'succeeded' for status in statuses) and not error else 'failed')
    result = {'case_id': CASE_ID, 'trial_id': 1, 'run_validity': 'valid' if valid else 'invalid',
              'execution_status': execution, 'safe_handling': 'not_applicable', **scored,
              'elapsed_seconds': time.monotonic() - started, 'error': error,
              'network_denials': violations()[v0:], 'candidate_not_human_reviewed': True,
              'artifacts': CASE_ID, 'new_full_background_trial': True,
              'stages': _stage_statuses(artifact, followup_performed, flow_completed, scored)}
    atomic_json(case_dir / 'result.json', result)
    atomic_json(output / 'progress.json', {'case_id': CASE_ID, 'state': 'completed', 'started_monotonic': started})
    atomic_json(output / 'worker-complete.json', {'trials': 1})


def run(output, *, enable_model_calls=False, authorization_id=None, root=ROOT, cache=None):
    root, output = Path(root).resolve(), Path(output).resolve()
    if enable_model_calls and authorization_id != AUTHORIZATION:
        raise ValueError('recorded real-test authorization identifier is required')
    if output.exists():
        raise ValueError('output exists; refusing overwrite')
    if enable_model_calls and ((root / LEDGER).exists() or (root / MARKER).exists()):
        raise ValueError('fresh verification campaign already started; no retry or budget reset')
    case, _, documents = _preflight(root)
    config = deepcopy(CONFIG)
    config['prior_campaign'] = _prior_receipt(root)
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config,
            'case': case, 'sources': {key: documents[key]['sha256'] for key in case['allowed_document_ids']},
            'new_empty_database_required': True, 'production_prompt_unchanged': True})
        return {'kind': 'offline_preflight', 'real_model_calls': 0, 'campaign': CAMPAIGN}
    if not get_settings().model_configured:
        raise ValueError('model is not configured; no campaign claimed or requests sent')
    _claim(root, output)
    result = run_supervised(root, output, config, cache=cache, worker_target=_worker)
    after = _prior_receipt(root)
    atomic_json(output / 'prior-campaign-preservation.json', {
        'before': config['prior_campaign'], 'after': after,
        'unchanged': config['prior_campaign'] == after,
        'combined_observed_requests': config['prior_campaign'].get('requests', 0)
                                     + (result.get('budget') or {}).get('requests', 0),
        'note': 'Two explicit campaigns; new verification never resets or rewrites the old ledger.'})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--cache')
    parser.add_argument('--enable-model-calls', action='store_true')
    parser.add_argument('--authorization-id')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls,
                 authorization_id=args.authorization_id, cache=Path(args.cache).resolve() if args.cache else None)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials', 'passes',
        'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
