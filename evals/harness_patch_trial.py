"""One controlled fresh rerun after the observed numeric parser defect is fixed.

It continues the v5 ledger, preserves the failed baseline, starts an empty
database, and refuses unchanged or unrelated production changes. This is a
new-condition verification, never an automatic retry of the failed trial.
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
BASELINE = 'data/evaluations/harness-contract-v5-20261022/fresh-live'
MARKER = 'data/evaluations/' + fresh.CAMPAIGN + '.numeric-parser-patch-started.json'
AUTHORIZATION = 'harness-v5-20261022-numeric-parser-patch'
TARGET = 'app/agent/numeric_chain.py'
QUOTAS = {'main': 5, 'research': 11, 'report_repair': 4,
          'semantic_review': 7, 'final_reply': 2, 'judge': 1}


def _baseline_files(root):
    folder = root / BASELINE
    return {str(path.relative_to(root)): fresh._digest(path)
            for path in sorted(folder.rglob('*')) if path.is_file()}


def _preflight(root):
    folder = root / BASELINE
    result = json.loads((folder / fresh.CASE_ID / 'result.json').read_text())
    if (result.get('run_validity') != 'valid' or result.get('task_success') is not False
            or result.get('quality_status') != 'fail'):
        raise ValueError('controlled patch requires the recorded valid failed baseline')
    manifest = json.loads((folder / 'manifest.json').read_text())
    old_hashes = manifest['source_hashes']
    current = fresh._digest(root / TARGET)
    if current == old_hashes[TARGET]:
        raise ValueError('numeric parser is unchanged; same-condition retry is forbidden')
    unexpected = [name for name, digest in old_hashes.items() if name.startswith('app/')
                  and name != TARGET and fresh._digest(root / name) != digest]
    if unexpected:
        raise ValueError('unrelated production files changed: ' + ', '.join(unexpected))
    # Skills are production prompt inputs but the generic run manifest covers
    # Python sources only. Their preceding v5 snapshot supplies the missing hash.
    snapshot = root / 'data/evaluations/harness-contract-v5-20261022/source-files.json'
    if snapshot.exists():
        prior = json.loads(snapshot.read_text())
        for name, digest in prior.items():
            if name.startswith('app/skills/') and fresh._digest(root / name) != digest:
                raise ValueError('production reporting prompt changed: ' + name)
    ledger = root / fresh.LEDGER
    state = json.loads(ledger.read_text())
    baseline_state = json.loads((folder / 'budget.json').read_text())
    if (state['campaign_id'] != fresh.CAMPAIGN or state['records'] != baseline_state['records']
            or state['limits'] != baseline_state['limits'] or len(state['records']) >= state['limits']['max_requests']):
        raise ValueError('fresh baseline ledger changed or exhausted; refusing hidden additional trial')
    if any(item['status'] != 'known' for item in state['records']) or state['cancelled'] or state['breached']:
        raise ValueError('unsettled or stopped ledger cannot start controlled patch verification')
    for name, quota in QUOTAS.items():
        if sum(item['phase'] == name for item in state['records']) > quota:
            raise ValueError('patch phase quota cannot erase charged requests')
    fresh._preflight(root)
    return {'baseline': BASELINE, 'baseline_valid_failure': True,
            'changed_production_file': TARGET, 'before_sha256': old_hashes[TARGET], 'after_sha256': current,
            'other_production_python_files_unchanged': True,
            'production_prompt_unchanged': True, 'ledger_sha256_before': fresh._digest(ledger),
            'preserved_requests': len(state['records']), 'old_job_repair_counters_unchanged': True,
            'baseline_files': _baseline_files(root)}


def _claim(root, output, receipt):
    marker = root / MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x', encoding='utf-8') as handle:
        json.dump({'campaign': fresh.CAMPAIGN, 'output': str(output), 'authorization_id': AUTHORIZATION,
                   'automatic_trial_retry_allowed': False, 'started_at_epoch': time.time(),
                   'patch_receipt': receipt}, handle, ensure_ascii=False)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())


def run(output, *, enable_model_calls=False, authorization_id=None, root=ROOT, cache=None):
    root, output = Path(root).resolve(), Path(output).resolve()
    if enable_model_calls and authorization_id != AUTHORIZATION:
        raise ValueError('recorded real-test continuation authorization is required')
    if output.exists() or output.is_relative_to(root / BASELINE):
        raise ValueError('refusing to overwrite an output or the failed baseline')
    if enable_model_calls and (root / MARKER).exists():
        raise ValueError('controlled numeric patch trial already started; no automatic retry')
    receipt = _preflight(root)
    config = deepcopy(fresh.CONFIG)
    config['phase_quotas'] = QUOTAS
    config['separate_verification_campaign'] = False
    config['continued_existing_v5_campaign'] = True
    config['prior_campaign'] = fresh._prior_receipt(root)
    config['controlled_patch'] = receipt
    config['authorization']['id'] = AUTHORIZATION
    config['continuation'] = {
        'authorization_id': AUTHORIZATION,
        'reason': 'Human authorized autonomous real tests. Verify the repaired numeric parser after the valid fresh baseline failed; preserve prior usage and failure, run exactly one changed-condition fresh trial.',
        'ledger_sha256_before': receipt['ledger_sha256_before'],
        'baseline_trace': BASELINE + '/' + fresh.CASE_ID + '/model-trace.jsonl'}
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config})
        return {'kind': 'offline_patch_preflight', 'real_model_calls': 0, 'campaign': fresh.CAMPAIGN}
    settings = fresh.get_settings()
    old_model = json.loads((root / BASELINE / 'model.json').read_text())
    if not settings.model_configured:
        raise ValueError('model not configured; no continuation claimed')
    if settings.model_provider != old_model['provider'] or settings.model_name != old_model['model']:
        raise ValueError('controlled parser verification must keep the baseline provider and model')
    _claim(root, output, receipt)
    result = run_supervised(root, output, config, cache=cache, worker_target=fresh._worker)
    after = _baseline_files(root)
    prior_after = fresh._prior_receipt(root)
    atomic_json(output / 'baseline-preservation.json', {'before': receipt['baseline_files'], 'after': after,
                                                       'unchanged': receipt['baseline_files'] == after})
    atomic_json(output / 'prior-campaign-preservation.json', {
        'before': config['prior_campaign'], 'after': prior_after, 'unchanged': config['prior_campaign'] == prior_after,
        'combined_observed_requests': prior_after.get('requests', 0) + (result.get('budget') or {}).get('requests', 0)})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--cache')
    parser.add_argument('--enable-model-calls', action='store_true')
    parser.add_argument('--authorization-id')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls, authorization_id=args.authorization_id,
                 cache=Path(args.cache).resolve() if args.cache else None)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials', 'passes',
        'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
