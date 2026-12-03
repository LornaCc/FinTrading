"""Fresh verification of structural scope context and non-regressing repairs.

Every previous condition and its ledger remains immutable. This entry starts
one empty-database flow in a fixed 30-request campaign; never retries a trial.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import time

from . import harness_execution_patch as previous
from . import harness_execution_trial as initial
from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json

ROOT = fresh.ROOT
BASELINE = previous.DEFAULT_OUTPUT
CAMPAIGN = 'harness-v7c-20261023'
LEDGER = f'data/evaluations/{CAMPAIGN}.request-ledger.json'
MARKER = f'data/evaluations/{CAMPAIGN}.trial-started.json'
OUTPUT = 'data/evaluations/harness-live-v7-20261022/closure-live'
ALLOWED = {'app/agent/evidence_review.py', 'app/agent/numeric_chain.py', 'app/agent/runner.py'}


def receipts(root):
    before = previous.prior_receipts(root)
    state = json.loads((root / previous.LEDGER).read_text())
    if len(state['records']) != 14 or any(row['status'] != 'known' for row in state['records']):
        raise ValueError('previous v7b requests changed or unsettled')
    return [*before, {'path': previous.LEDGER, 'sha256': fresh._digest(root / previous.LEDGER),
                     'campaign': state['campaign_id'], 'requests': len(state['records'])}]


def preserved(root):
    result = previous.preserved_files(root)
    result[previous.LEDGER] = fresh._digest(root / previous.LEDGER)
    result.update({str(path.relative_to(root)): fresh._digest(path)
                   for path in (root / BASELINE).rglob('*') if path.is_file()})
    return result


def preflight(root):
    fresh._preflight(root)
    baseline = root / BASELINE
    result = json.loads((baseline / fresh.CASE_ID / 'result.json').read_text())
    if result['run_validity'] != 'valid' or result['task_success'] is not False:
        raise ValueError('requires the unchanged valid failed baseline')
    old = json.loads((baseline / 'condition-receipt.json').read_text())['source_hashes']
    observed = initial.source_hashes(root)
    changed = {name for name in old.keys() | observed.keys() if old.get(name) != observed.get(name)}
    if changed - ALLOWED - {'evals/harness_scope_closure_trial.py'} or not changed & ALLOWED:
        raise ValueError('unexpected or absent source repair: ' + ', '.join(sorted(changed)))
    inputs = json.loads((baseline / 'manifest.json').read_text())['input_hashes']
    if any(fresh._digest(root / name) != digest for name, digest in inputs.items()):
        raise ValueError('frozen input or grading gold changed')
    model = json.loads((baseline / 'model.json').read_text())
    settings = fresh.get_settings()
    if (settings.model_provider, settings.model_name) != (model['provider'], model['model']):
        raise ValueError('model changed')
    prior = receipts(root)
    return {'kind': 'fresh_end_to_end_structural_scope_and_repair_verification',
            'source_hashes': observed, 'changed_files': sorted(changed), 'input_hashes': inputs,
            'prior_campaigns': prior, 'historical_requests': sum(item['requests'] for item in prior),
            'preserved_files': preserved(root), 'new_empty_database_required': True,
            'facts_preseeded': False, 'calculations_preseeded': False,
            'automatic_same_condition_retry_allowed': False}


def worker(root_string, output_string, config, cache_string):
    root = Path(root_string)
    receipt = config['condition_receipt']
    if initial.source_hashes(root) != receipt['source_hashes'] or receipts(root) != receipt['prior_campaigns']:
        raise ValueError('source or old usage changed after preflight')
    fresh.CAMPAIGN, fresh.LEDGER = CAMPAIGN, LEDGER
    fresh._worker(root_string, output_string, config, cache_string)


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    protected = (*initial.PRESERVED_FOLDERS, initial.DEFAULT_OUTPUT, previous.DEFAULT_OUTPUT)
    if output.exists() or any(output.is_relative_to(root / name) for name in protected):
        raise ValueError('refusing to overwrite artifacts')
    if (root / LEDGER).exists() or (root / MARKER).exists():
        raise ValueError('campaign already started; no automatic retry or reset')
    receipt = preflight(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=CAMPAIGN, request_ledger=LEDGER, trial_start_marker=MARKER,
                  phase_quotas=initial.QUOTAS, condition_receipt=receipt,
                  prior_campaigns=receipt['prior_campaigns'], historical_requests=receipt['historical_requests'],
                  authorization={'id': 'user-continue-fixes-20261023', 'human_request': '继续',
                    'scope': 'One complete changed-condition verification under existing explicit real-call authorization; retain all previous usage and failures.'})
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config})
        return {'kind': 'preflight', 'real_model_calls': 0}
    if not fresh.get_settings().model_configured:
        raise ValueError('model not configured')
    with (root / MARKER).open('x', encoding='utf-8') as handle:
        json.dump({'campaign': CAMPAIGN, 'output': str(output), 'authorization': config['authorization'],
                   'prior_campaigns': receipt['prior_campaigns'], 'started_at_epoch': time.time()}, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        return run_supervised(root, output, config, worker_target=worker)
    finally:
        if output.exists():
            state = json.loads((root / LEDGER).read_text()) if (root / LEDGER).exists() else {'records': []}
            atomic_json(output / 'condition-receipt.json', {**receipt,
                'sources_unchanged_during_run': initial.source_hashes(root) == receipt['source_hashes']})
            atomic_json(output / 'preservation.json', {
                'old_artifacts_unchanged': preserved(root) == receipt['preserved_files'],
                'prior_campaigns_unchanged': receipts(root) == receipt['prior_campaigns'],
                'new_http_attempts': len(state['records']),
                'combined_observed_requests': receipt['historical_requests'] + len(state['records'])})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=OUTPUT)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials', 'passes',
        'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
