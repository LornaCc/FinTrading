"""One fresh flow after bounded semantic continuation and required-item delivery.

The successful saved-report readback is not a fresh trial. Start from an empty
database with the same original PDF/task/gold/scorer; retain all 198 prior calls.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import time

from . import harness_required_delivery as saved
from . import harness_mixed_scope_trial as previous
from . import harness_execution_trial as initial
from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json

ROOT = fresh.ROOT
BASELINE = saved.OUTPUT
CAMPAIGN = 'harness-v7i-20261023'
LEDGER = f'data/evaluations/{CAMPAIGN}.request-ledger.json'
MARKER = f'data/evaluations/{CAMPAIGN}.trial-started.json'
OUTPUT = 'data/evaluations/harness-live-v7-20261022/complete-flow-live'


def receipts(root):
    before = previous.receipts(root)
    state = json.loads((root / previous.LEDGER).read_text())
    if len(state['records']) != 20 or any(row['status'] != 'known' for row in state['records']):
        raise ValueError('previous v7h requests changed or unsettled')
    return [*before, {'path': previous.LEDGER, 'sha256': fresh._digest(root / previous.LEDGER),
                     'campaign': state['campaign_id'], 'requests': len(state['records'])}]


def preserved(root):
    result = saved.preserved()
    result[previous.LEDGER] = fresh._digest(root / previous.LEDGER)
    result.update({str(path.relative_to(root)): fresh._digest(path)
                   for path in (root / BASELINE).rglob('*') if path.is_file()})
    return result


def preflight(root):
    fresh._preflight(root)
    baseline = root / BASELINE
    result = json.loads((baseline / 'result.json').read_text())
    if result.get('error') or result['score']['task_success'] is not True:
        raise ValueError('requires the preserved successful saved-report delivery')
    prior_receipt = json.loads((baseline / 'condition-receipt.json').read_text())
    old, observed = prior_receipt['source_hashes'], initial.source_hashes(root)
    changed = {name for name in old.keys() | observed.keys() if old.get(name) != observed.get(name)}
    if changed != {'evals/harness_complete_flow_trial.py'}:
        raise ValueError('production source changed since saved delivery: ' + ', '.join(sorted(changed)))
    inputs = prior_receipt['input_hashes']
    if any(fresh._digest(root / name) != digest for name, digest in inputs.items()):
        raise ValueError('frozen input or grading gold changed')
    model = json.loads((baseline / 'model.json').read_text())
    settings = fresh.get_settings()
    if (settings.model_provider, settings.model_name) != (model['provider'], model['model']):
        raise ValueError('model changed')
    prior = receipts(root)
    return {'kind': 'fresh_end_to_end_complete_flow_verification',
            'source_hashes': observed, 'changed_files_since_saved_delivery': sorted(changed), 'input_hashes': inputs,
            'prior_campaigns': prior, 'historical_requests': sum(item['requests'] for item in prior),
            'preserved_files': preserved(root), 'new_empty_database_required': True,
            'facts_preseeded': False, 'calculations_preseeded': False,
            'automatic_same_condition_retry_allowed': False,
            'reason': 'Verify both in-job second semantic repair scheduling and final delivery from a fresh task.'}


def worker(root_string, output_string, config, cache_string):
    root = Path(root_string)
    receipt = config['condition_receipt']
    if initial.source_hashes(root) != receipt['source_hashes'] or receipts(root) != receipt['prior_campaigns']:
        raise ValueError('source or old usage changed after preflight')
    fresh.CAMPAIGN, fresh.LEDGER = CAMPAIGN, LEDGER
    fresh._worker(root_string, output_string, config, cache_string)


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    if root != ROOT or output.exists() or any(output.is_relative_to(root / name)
            for name in (*initial.PRESERVED_FOLDERS, initial.DEFAULT_OUTPUT, previous.OUTPUT, BASELINE)):
        raise ValueError('refusing alternate root or overwriting artifacts')
    if (root / LEDGER).exists() or (root / MARKER).exists():
        raise ValueError('campaign already started; no automatic retry or reset')
    receipt = preflight(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=CAMPAIGN, request_ledger=LEDGER, trial_start_marker=MARKER,
                  phase_quotas=initial.QUOTAS, condition_receipt=receipt,
                  prior_campaigns=receipt['prior_campaigns'], historical_requests=receipt['historical_requests'],
                  authorization={'id': 'user-continue-complete-flow-20261023', 'human_request': '继续',
                    'scope': 'One fresh full flow under existing real-call authorization; retain all usage and failures.'})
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
