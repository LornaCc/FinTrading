"""One changed-condition fresh flow in a separate bounded v7b campaign.

The first 15 v7 requests and all 78 older requests remain immutable. The prior
15 unspent tickets cannot cover the complete new condition with its larger
semantic dependency review. A new 30-request campaign avoids forcing a flow
truncation; it does not reset the previous ledger or copy prior research facts.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import time

from . import harness_execution_trial as current
from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json


ROOT = current.ROOT
BASELINE = current.DEFAULT_OUTPUT
CAMPAIGN = 'harness-v7b-20261023'
LEDGER = 'data/evaluations/' + CAMPAIGN + '.request-ledger.json'
DEFAULT_OUTPUT = 'data/evaluations/harness-live-v7-20261022/scope-patch-live'
MARKER = 'data/evaluations/' + CAMPAIGN + '.trial-started.json'
ALLOWED_PRODUCTION = {'app/agent/evidence_review.py', 'app/agent/prompts.py',
                      'app/agent/report_schema.py', 'app/skills/50_reporting.md'}
QUOTAS = {'main': 4, 'research': 10, 'report_repair': 4,
          'semantic_review': 8, 'final_reply': 2, 'judge': 2}
AUTHORIZATION = {**current.AUTHORIZATION,
    'id': 'user-fix-execution-scope-and-retest-20261023-patch',
    'scope': 'One changed-condition fresh production run in an independent fixed 30-request campaign. The user delegated necessary experiment choices and authorized real calls. Preserve all 15 v7 requests, its 15 unspent slots, and all 78 older requests. No automatic trial retry.'}


def prior_receipts(root):
    result = current.prior_receipts(root)
    ledger = root / current.LEDGER
    saved = json.loads(ledger.read_text())
    if len(saved['records']) != 15 or any(item['status'] != 'known' for item in saved['records']):
        raise ValueError('prior v7 ledger must retain all 15 settled requests')
    return [*result, {'path': current.LEDGER, 'sha256': fresh._digest(ledger),
                     'campaign': saved['campaign_id'], 'requests': len(saved['records'])}]


def preserved_files(root):
    result = current.preserved_files(root)
    result[current.LEDGER] = fresh._digest(root / current.LEDGER)
    result.update({str(path.relative_to(root)): fresh._digest(path)
                   for path in (root / BASELINE).rglob('*') if path.is_file()})
    audit = root / 'data/evaluations/harness-live-v7-20261022/live-protocol-audit.json'
    if audit.exists():
        result[str(audit.relative_to(root))] = fresh._digest(audit)
    return result


def preflight(root):
    baseline = root / BASELINE
    result = json.loads((baseline / fresh.CASE_ID / 'result.json').read_text())
    if result['run_validity'] != 'valid' or result['task_success'] is not False:
        raise ValueError('requires the recorded valid failed v7 trial')
    before = json.loads((baseline / 'condition-receipt.json').read_text())
    manifest = json.loads((baseline / 'manifest.json').read_text())
    for name, digest in manifest['input_hashes'].items():
        if fresh._digest(root / name) != digest:
            raise ValueError('frozen dataset or gold changed: ' + name)
    source_hashes = current.source_hashes(root)
    changed = {name: {'before': before['source_hashes'].get(name), 'after': source_hashes.get(name)}
               for name in before['source_hashes'].keys() | source_hashes.keys()
               if before['source_hashes'].get(name) != source_hashes.get(name)}
    production = {name: values for name, values in changed.items() if name.startswith('app/')}
    if not production or set(production) - ALLOWED_PRODUCTION:
        raise ValueError('unexpected or absent production repair: ' + ', '.join(sorted(production)))
    other = set(changed) - set(production) - {'evals/harness_execution_patch.py'}
    if other:
        raise ValueError('existing evaluation code changed: ' + ', '.join(sorted(other)))
    ledger_path = root / current.LEDGER
    ledger = json.loads(ledger_path.read_text())
    saved = json.loads((baseline / 'budget.json').read_text())
    if len(ledger['records']) != 15 or ledger['records'] != saved['records'] or ledger['limits'] != saved['limits']:
        raise ValueError('ledger differs from the recorded 15-request v7 baseline')
    if ledger['cancelled'] or ledger['breached'] or any(item['status'] != 'known' for item in ledger['records']):
        raise ValueError('cannot continue stopped or unsettled campaign')
    used = {phase: sum(item['phase'] == phase for item in ledger['records']) for phase in QUOTAS}
    if sum(QUOTAS.values()) > fresh.CONFIG['budget']['max_requests']:
        raise ValueError('phase allocation exceeds new fixed campaign cap')
    model = json.loads((baseline / 'model.json').read_text())
    settings = fresh.get_settings()
    if settings.model_provider != model['provider'] or settings.model_name != model['model']:
        raise ValueError('model changed from the failed baseline')
    fresh._preflight(root)
    prior = prior_receipts(root)
    return {'kind': 'changed_condition_fresh_end_to_end_with_separate_v7b_ledger',
            'changed_production_files': production, 'source_hashes': source_hashes,
            'prior_campaigns': prior, 'historical_requests': sum(item['requests'] for item in prior),
            'preserved_files': preserved_files(root), 'ledger_sha256_before': fresh._digest(ledger_path),
            'preserved_v7_requests': len(ledger['records']),
            'maximum_new_requests': fresh.CONFIG['budget']['max_requests'],
            'unused_previous_campaign_capacity': ledger['limits']['max_requests'] - len(ledger['records']),
            'prior_v7_phase_requests': used, 'new_campaign_phase_caps': QUOTAS,
            'quota_note': 'Expanded evidence closure needs four semantic batches before potential repairs. The previous 15 unused tickets do not cover a complete new flow with judge; they remain unused. This is a new repair condition, not an equal-budget comparison or a reset of old usage.',
            'facts_preseeded': False, 'calculations_preseeded': False, 'old_job_database_copied': False,
            'new_empty_database_required': True, 'automatic_same_condition_retry_allowed': False}


def _claim(root, output, receipt):
    marker = root / MARKER
    if marker.exists() or (root / LEDGER).exists():
        raise ValueError('v7b campaign already started; no automatic retry or budget reset')
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x', encoding='utf-8') as handle:
        json.dump({'campaign': CAMPAIGN, 'output': str(output), 'authorization': AUTHORIZATION,
                   'started_at_epoch': time.time(), 'ledger_sha256_before': receipt['ledger_sha256_before'],
                   'prior_campaigns': receipt['prior_campaigns'], 'historical_requests': receipt['historical_requests'],
                   'preserved_v7_requests': receipt['preserved_v7_requests'],
                   'maximum_new_requests': receipt['maximum_new_requests'],
                   'automatic_same_condition_retry_allowed': False}, handle, ensure_ascii=False)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())


def worker(root_string, output_string, config, cache_string):
    root = Path(root_string)
    receipt = config['condition_receipt']
    if current.source_hashes(root) != receipt['source_hashes']:
        raise ValueError('source changed after preflight, before real execution')
    if prior_receipts(root) != receipt['prior_campaigns']:
        raise ValueError('historical ledger changed after preflight')
    fresh.CAMPAIGN, fresh.LEDGER = CAMPAIGN, LEDGER
    fresh._worker(root_string, output_string, config, cache_string)


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists() or output.is_relative_to(root / BASELINE) or any(
            output.is_relative_to(root / name) for name in current.PRESERVED_FOLDERS):
        raise ValueError('refusing to overwrite previous artifacts')
    if (root / MARKER).exists() or (root / LEDGER).exists():
        raise ValueError('v7b campaign already started; no automatic retry or budget reset')
    receipt = preflight(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=CAMPAIGN, request_ledger=LEDGER,
                  trial_start_marker=MARKER, phase_quotas=QUOTAS,
                  condition_receipt=receipt, authorization=AUTHORIZATION,
                  prior_campaigns=receipt['prior_campaigns'], historical_requests=receipt['historical_requests'],
                  separate_verification_campaign=True, old_campaign_is_not_reset=True)
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config})
        return {'kind': 'preflight', 'real_model_calls': 0}
    if not fresh.get_settings().model_configured:
        raise ValueError('model not configured')
    _claim(root, output, receipt)
    try:
        return run_supervised(root, output, config, worker_target=worker)
    finally:
        if output.exists():
            ledger_path = root / LEDGER
            requests = len(json.loads(ledger_path.read_text())['records']) if ledger_path.exists() else 0
            old_ledger = json.loads((root / current.LEDGER).read_text())
            baseline_ledger = json.loads((root / BASELINE / 'budget.json').read_text())
            prior = prior_receipts(root)
            atomic_json(output / 'condition-receipt.json', {**receipt,
                'sources_unchanged_during_run': receipt['source_hashes'] == current.source_hashes(root)})
            atomic_json(output / 'preservation.json', {
                'old_artifacts_unchanged': receipt['preserved_files'] == preserved_files(root),
                'prior_campaigns_unchanged': receipt['prior_campaigns'] == prior,
                'original_v7_requests_unchanged': old_ledger['records'] == baseline_ledger['records'],
                'original_v7_global_limits_unchanged': old_ledger['limits'] == baseline_ledger['limits'],
                'unused_previous_campaign_capacity': receipt['unused_previous_campaign_capacity'],
                'new_http_attempts': requests, 'new_campaign': CAMPAIGN,
                'combined_observed_requests': sum(item['requests'] for item in prior) + requests})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=DEFAULT_OUTPUT)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials',
        'passes', 'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
