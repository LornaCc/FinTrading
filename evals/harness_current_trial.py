"""User-authorized fresh verification of the final v5 repair and scoring code.

All earlier ledgers and failures stay immutable. A separate bounded campaign is
needed because the previous one has fewer tickets left than a full fresh flow.
This entry runs exactly once; another code condition needs a recorded new run.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import time

from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json

ROOT = fresh.ROOT
CAMPAIGN = 'harness-v6-20261022'
LEDGER = 'data/evaluations/' + CAMPAIGN + '.request-ledger.json'
MARKER = 'data/evaluations/' + CAMPAIGN + '.trial-started.json'
PRIOR = (fresh.OLD_LEDGER, fresh.LEDGER)
SOURCE_MANIFEST = 'data/evaluations/harness-contract-v5-20261022/final-source-files.json'


def receipts(root):
    result = []
    for name in PRIOR:
        path = root / name
        data = json.loads(path.read_text())
        result.append({'path': name, 'sha256': fresh._digest(path),
                       'campaign': data['campaign_id'], 'requests': len(data['records'])})
    return result


def worker(root, output, config, cache):
    # Spawn-local configuration: no old ledger is opened for writing.
    fresh.CAMPAIGN, fresh.LEDGER = CAMPAIGN, LEDGER
    fresh._worker(root, output, config, cache)


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists() or (root / LEDGER).exists() or (root / MARKER).exists():
        raise ValueError('current-code trial already exists; refusing overwrite or retry')
    fresh._preflight(root)
    expected = json.loads((root / SOURCE_MANIFEST).read_text())
    changed = [name for name, digest in expected.items() if fresh._digest(root / name) != digest]
    if changed:
        raise ValueError('final v5 source snapshot changed before its real verification: ' + ', '.join(changed))
    before = receipts(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=CAMPAIGN, request_ledger=LEDGER, trial_start_marker=MARKER,
        prior_campaigns=before, historical_requests=sum(item['requests'] for item in before),
        authorization={'id': 'user-continue-real-retest-20261022',
                       'human_request': '为啥不复测呀！继续做吧！',
                       'scope': 'Fresh current-code real verification, preserving all earlier usage and failures.'})
    config['phase_quotas'] = {'main': 4, 'research': 10, 'report_repair': 4,
                              'semantic_review': 8, 'final_reply': 2, 'judge': 2}
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config,
            'verified_source_manifest': SOURCE_MANIFEST, 'empty_database_required': True})
        return {'kind': 'preflight', 'real_model_calls': 0}
    if not fresh.get_settings().model_configured:
        raise ValueError('model not configured')
    with (root / MARKER).open('x', encoding='utf-8') as stream:
        json.dump({'output': str(output), 'authorization': config['authorization'],
                   'prior_campaigns': before, 'started_at_epoch': time.time(),
                   'automatic_same_condition_retry_allowed': False}, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    result = run_supervised(root, output, config, worker_target=worker)
    after = receipts(root)
    atomic_json(output / 'prior-campaigns-preservation.json', {
        'before': before, 'after': after, 'unchanged': before == after,
        'combined_observed_requests': sum(item['requests'] for item in after)
            + (result.get('budget') or {}).get('requests', 0)})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials',
        'passes', 'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
