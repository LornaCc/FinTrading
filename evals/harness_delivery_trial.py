"""One fresh real verification of the v6 parser and bounded delivery repair.

Continues the existing ledger and retains the failed baseline byte for byte.
The dataset, model, global caps and grading code must remain unchanged.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import time

from . import harness_current_trial as current
from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json

ROOT = current.ROOT
BASELINE = 'data/evaluations/harness-live-v6-20261022/current-live'
MARKER = 'data/evaluations/harness-v6-20261022.delivery-patch-started.json'
ALLOWED = {'app/agent/numeric_chain.py', 'app/agent/runner.py', 'app/agent/evidence_review.py', 'app/assistant/required_answer.py',
           'app/assistant/verification_guard.py', 'app/assistant/research_result.py'}
QUOTAS = {'main': 6, 'research': 10, 'report_repair': 4,
          'semantic_review': 7, 'final_reply': 2, 'judge': 1}


def files(root):
    return {str(path.relative_to(root)): fresh._digest(path)
            for path in sorted((root / BASELINE).rglob('*')) if path.is_file()}


def preflight(root):
    baseline = root / BASELINE
    result = json.loads((baseline / fresh.CASE_ID / 'result.json').read_text())
    if result['run_validity'] != 'valid' or result['task_success'] is not False:
        raise ValueError('requires the recorded valid failed baseline')
    manifest = json.loads((baseline / 'manifest.json').read_text())
    old = manifest['source_hashes']
    for name, digest in manifest['input_hashes'].items():
        if fresh._digest(root / name) != digest:
            raise ValueError('frozen dataset or gold changed: ' + name)
    prompt_snapshot = json.loads((root / current.SOURCE_MANIFEST).read_text())
    for name, digest in prompt_snapshot.items():
        if name.startswith('app/skills/') and fresh._digest(root / name) != digest:
            raise ValueError('unrelated production skill prompt changed: ' + name)
    observed = {str(p.relative_to(root)): fresh._digest(p)
                for p in (root / 'app').rglob('*.py')}
    changed = {name: {'before': old.get(name), 'after': observed.get(name)}
               for name in old.keys() | observed.keys()
               if name.startswith('app/') and old.get(name) != observed.get(name)}
    if not changed or set(changed) - ALLOWED:
        raise ValueError('unexpected or absent production repair: ' + ', '.join(changed))
    # Evaluation logic and source inputs stay fixed across the production patch.
    for name, digest in old.items():
        if name.startswith('evals/') and fresh._digest(root / name) != digest:
            raise ValueError('existing evaluation code changed: ' + name)
    ledger = root / current.LEDGER
    saved = json.loads(ledger.read_text())
    prior = json.loads((baseline / 'budget.json').read_text())
    if saved['records'] != prior['records'] or saved['limits'] != prior['limits']:
        raise ValueError('ledger no longer matches the baseline')
    if saved['cancelled'] or saved['breached'] or any(r['status'] != 'known' for r in saved['records']):
        raise ValueError('ledger has stopped or unsettled requests')
    settings = fresh.get_settings()
    model = json.loads((baseline / 'model.json').read_text())
    if settings.model_provider != model['provider'] or settings.model_name != model['model']:
        raise ValueError('model changed from the failed baseline')
    fresh._preflight(root)
    return {'changed_production_files': changed, 'baseline_files': files(root),
            'ledger_sha256_before': fresh._digest(ledger),
            'preserved_requests': len(saved['records']), 'prior_campaigns': current.receipts(root)}


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists() or output.is_relative_to(root / BASELINE):
        raise ValueError('refusing to overwrite trial artifacts')
    if enable_model_calls and (root / MARKER).exists():
        raise ValueError('delivery verification already started; no automatic retry')
    receipt = preflight(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=current.CAMPAIGN, request_ledger=current.LEDGER,
                  trial_start_marker=MARKER, phase_quotas=QUOTAS,
                  separate_verification_campaign=False, controlled_patch=receipt)
    config['continuation'] = {
        'authorization_id': 'user-continue-real-retest-20261022-delivery',
        'reason': 'User explicitly requested continued real retesting and delegated experiment choices. Verify the changed parser and deterministic bounded delivery in one fresh production flow, preserving all previous requests and failures.',
        'ledger_sha256_before': receipt['ledger_sha256_before'],
        'baseline_trace': BASELINE + '/' + fresh.CASE_ID + '/model-trace.jsonl'}
    config['authorization'] = {'id': config['continuation']['authorization_id'],
                              'human_request': '为啥不复测呀！继续做吧！'}
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config})
        return {'real_model_calls': 0, 'kind': 'preflight'}
    if not fresh.get_settings().model_configured:
        raise ValueError('model not configured')
    with (root / MARKER).open('x', encoding='utf-8') as handle:
        json.dump({'output': str(output), 'receipt': receipt, 'authorization': config['authorization'],
                   'started_at_epoch': time.time()}, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    result = run_supervised(root, output, config, worker_target=current.worker)
    after = current.receipts(root)
    atomic_json(output / 'preservation.json', {
        'baseline_unchanged': receipt['baseline_files'] == files(root),
        'prior_campaigns_unchanged': receipt['prior_campaigns'] == after,
        'combined_observed_requests': sum(r['requests'] for r in after)
            + (result.get('budget') or {}).get('requests', 0)})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials',
        'passes', 'worker_exitcode', 'supervisor_termination', 'real_model_calls')}))
