"""One fresh v7 production-flow verification of execution-scope repairs.

The prior 78 requests, failures and source receipts remain immutable. This is a
new bounded 30-request campaign, never a reset of an earlier ledger. Reuses the
empty-database worker: only the frozen source PDF is parsed/indexed in advance;
facts, calculations, report, readback and grading come from the real flow.
"""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import time

from . import harness_current_trial as current
from . import harness_fresh_trial as fresh
from .agent import run_supervised
from .runtime import atomic_json


ROOT = fresh.ROOT
CAMPAIGN = 'harness-v7-20261022'
LEDGER = 'data/evaluations/' + CAMPAIGN + '.request-ledger.json'
MARKER = 'data/evaluations/' + CAMPAIGN + '.trial-started.json'
DEFAULT_OUTPUT = 'data/evaluations/harness-live-v7-20261022/fresh-live'
BASELINE = 'data/evaluations/harness-live-v6-20261022'
SOURCE_MANIFEST = BASELINE + '/final-source-files.json'
SKILL_TRACE = BASELINE + '/delivery-live/' + fresh.CASE_ID + '/model-trace.jsonl'
PRIOR = (*current.PRIOR, current.LEDGER)
EXPECTED_COUNTS = (25, 24, 29)
PRESERVED_FOLDERS = ('data/evaluations/background-numeric-v3-20261022',
                     'data/evaluations/harness-contract-v5-20261022', BASELINE)
ALLOWED_PRODUCTION = {
    'app/agent/evidence_review.py', 'app/agent/execution_scope.py',
    'app/agent/prompts.py', 'app/agent/runner.py',
    'app/agent/semantic_feedback.py',
    'app/skills/50_reporting.md',
}
QUOTAS = {'main': 4, 'research': 10, 'report_repair': 4,
          'semantic_review': 8, 'final_reply': 2, 'judge': 2}
AUTHORIZATION = {
    'id': 'user-fix-execution-scope-and-retest-20261022',
    'human_request': '那你快来修复一下！',
    'earlier_explicit_real_call_authorization': '你可以直接执行真实请求用于测试，我不想grant 预算给对照试验，你先做应该做的实验吧',
    'scope': 'One fresh production-flow verification after execution-scope repairs; retain all previous usage and failures; no automatic trial retry.',
}


def prior_receipts(root):
    receipts = []
    for name, count in zip(PRIOR, EXPECTED_COUNTS):
        path = root / name
        saved = json.loads(path.read_text())
        if len(saved['records']) != count:
            raise ValueError('prior request count differs from recorded history: ' + name)
        if any(record['status'] != 'known' for record in saved['records']):
            raise ValueError('prior ledger has unsettled usage: ' + name)
        receipts.append({'path': name, 'sha256': fresh._digest(path),
                         'campaign': saved['campaign_id'], 'requests': count})
    return receipts


def preserved_files(root):
    paths = {root / name for name in PRIOR}
    for name in (*PRESERVED_FOLDERS, fresh.DATASET):
        paths.update(path for path in (root / name).rglob('*') if path.is_file())
    return {str(path.relative_to(root)): fresh._digest(path) for path in sorted(paths)}


def source_hashes(root):
    paths = {path for folder in ('app', 'evals')
             for path in (root / folder).rglob('*.py')}
    paths.update((root / 'app/skills').rglob('*.md'))
    return {str(path.relative_to(root)): fresh._digest(path) for path in sorted(paths)}


def skill_changes(root):
    """Compare actual v6 model-visible skills; old manifests omit Markdown.

    load_skills strips each file and joins it with this exact separator. The
    recorded production request therefore proves model-visible text, not the
    old file's trailing whitespace or byte hash. Keep that distinction explicit.
    """
    previous = None
    for line in (root / SKILL_TRACE).read_text().splitlines():
        record = json.loads(line)
        if record.get('kind') != 'model_request':
            continue
        for message in record.get('payload', {}).get('messages', []):
            body = message.get('content')
            if message.get('role') == 'system' and isinstance(body, str) and body.startswith('# Skill: '):
                previous = {part.splitlines()[0]: part.strip()
                            for part in body.split('\n\n---\n\n') if part.startswith('# Skill: ')}
                break
        if previous is not None:
            break
    if not previous:
        raise ValueError('recorded v6 production skill text unavailable')
    changes, seen = {}, set()
    for path in sorted((root / 'app/skills').glob('*.md')):
        content = path.read_text().strip()
        heading = content.splitlines()[0] if content else ''
        before = previous.get(heading)
        seen.add(heading)
        if before != content:
            changes[str(path.relative_to(root))] = {
                'before': hashlib.sha256(before.encode()).hexdigest() if before is not None else None,
                'after': hashlib.sha256(content.encode()).hexdigest(),
                'comparison': 'stripped_model_visible_skill_text', 'baseline_trace': SKILL_TRACE}
    if previous.keys() - seen:
        raise ValueError('a recorded production skill was removed or renamed')
    return changes


def preflight(root):
    case, _, documents = fresh._preflight(root)
    baseline = root / BASELINE
    old = json.loads((root / SOURCE_MANIFEST).read_text())
    manifest = json.loads((baseline / 'delivery-live/manifest.json').read_text())
    for name, digest in manifest['input_hashes'].items():
        if fresh._digest(root / name) != digest:
            raise ValueError('frozen dataset or gold changed: ' + name)
    observed = source_hashes(root)
    changed = {name: {'before': old.get(name), 'after': observed.get(name)}
               for name in old.keys() | observed.keys()
               if name.endswith('.py') and name.startswith(('app/', 'evals/'))
               and old.get(name) != observed.get(name)}
    changed.update(skill_changes(root))
    production = {name: values for name, values in changed.items() if name.startswith('app/')}
    if not production or set(production) - ALLOWED_PRODUCTION:
        raise ValueError('unexpected or absent production scope repair: ' + ', '.join(sorted(production)))
    changed_evals = {name for name in changed if name.startswith('evals/')}
    if changed_evals - {'evals/harness_execution_trial.py'}:
        raise ValueError('existing evaluation code changed: ' + ', '.join(sorted(changed_evals)))
    model = json.loads((baseline / 'delivery-live/model.json').read_text())
    settings = fresh.get_settings()
    if settings.model_provider != model['provider'] or settings.model_name != model['model']:
        raise ValueError('model changed from the recorded v6 run')
    before = prior_receipts(root)
    return {'kind': 'fresh_end_to_end_execution_scope_verification',
            'case_id': case['case_id'], 'prior_campaigns': before,
            'historical_requests': sum(item['requests'] for item in before),
            'changed_production_files': production, 'source_hashes': observed,
            'skill_baseline': {'trace': SKILL_TRACE, 'comparison': 'stripped_model_visible_skill_text'},
            'input_hashes': manifest['input_hashes'],
            'sources': {key: documents[key]['sha256'] for key in case['allowed_document_ids']},
            'preserved_files': preserved_files(root),
            'new_empty_database_required': True, 'facts_preseeded': False,
            'calculations_preseeded': False, 'old_job_database_copied': False,
            'automatic_same_condition_retry_allowed': False}


def worker(root_string, output_string, config, cache_string):
    root = Path(root_string)
    receipt = config['condition_receipt']
    if source_hashes(root) != receipt['source_hashes']:
        raise ValueError('source changed after preflight, before real execution')
    if prior_receipts(root) != receipt['prior_campaigns']:
        raise ValueError('historical ledger changed after preflight')
    # These assignments are confined to the spawned worker process.
    fresh.CAMPAIGN, fresh.LEDGER = CAMPAIGN, LEDGER
    fresh._worker(root_string, output_string, config, cache_string)


def _claim(root, output, receipt):
    marker = root / MARKER
    if (root / LEDGER).exists() or marker.exists():
        raise ValueError('v7 campaign already started; refusing retry or budget reset')
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open('x', encoding='utf-8') as stream:
        json.dump({'campaign': CAMPAIGN, 'output': str(output), 'authorization': AUTHORIZATION,
                   'prior_campaigns': receipt['prior_campaigns'],
                   'historical_requests': receipt['historical_requests'],
                   'started_at_epoch': time.time(),
                   'automatic_same_condition_retry_allowed': False}, stream, ensure_ascii=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def run(output, *, enable_model_calls=False, root=ROOT):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists() or any(output.is_relative_to(root / name) for name in PRESERVED_FOLDERS):
        raise ValueError('refusing to overwrite preserved trial artifacts')
    if (root / LEDGER).exists() or (root / MARKER).exists():
        raise ValueError('v7 campaign already started; refusing retry or budget reset')
    receipt = preflight(root)
    config = deepcopy(fresh.CONFIG)
    config.update(campaign=CAMPAIGN, request_ledger=LEDGER, trial_start_marker=MARKER,
                  phase_quotas=QUOTAS, condition_receipt=receipt,
                  prior_campaigns=receipt['prior_campaigns'],
                  historical_requests=receipt['historical_requests'],
                  authorization=AUTHORIZATION, separate_verification_campaign=True,
                  old_campaign_is_not_reset=True)
    if not enable_model_calls:
        output.mkdir(parents=True)
        atomic_json(output / 'preflight.json', {'real_model_calls': 0, 'configuration': config})
        return {'kind': 'preflight', 'real_model_calls': 0, 'campaign': CAMPAIGN}
    if not fresh.get_settings().model_configured:
        raise ValueError('model not configured; no ledger claimed')
    _claim(root, output, receipt)
    result = None
    try:
        result = run_supervised(root, output, config, worker_target=worker)
        return result
    finally:
        # Preserve forensic information even if the supervisor itself errors.
        if output.exists():
            after = prior_receipts(root)
            ledger = root / LEDGER
            requests = len(json.loads(ledger.read_text())['records']) if ledger.exists() else 0
            atomic_json(output / 'condition-receipt.json', {**receipt,
                'sources_unchanged_during_run': receipt['source_hashes'] == source_hashes(root)})
            atomic_json(output / 'preservation.json', {
                'old_artifacts_unchanged': receipt['preserved_files'] == preserved_files(root),
                'prior_campaigns_unchanged': receipt['prior_campaigns'] == after,
                'new_campaign_requests': requests,
                'combined_observed_requests': sum(item['requests'] for item in after) + requests})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=DEFAULT_OUTPUT)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'campaign', 'valid_trials',
        'passes', 'worker_exitcode', 'supervisor_termination', 'real_model_calls')}, ensure_ascii=False))
