"""Changed-condition live review/readback of the saved v6 delivery failure.

This is explicitly NOT a fresh research trial. It copies existing report/facts,
keeps old repair counters and all prior requests, and uses at most five remaining
campaign tickets to test typed derivation evidence and final-answer grading.
"""
import argparse
import json
from pathlib import Path

from . import harness_current_trial as current
from . import harness_fresh_trial as fresh
from . import harness_live as live
from .background_audit import ledger_audit
from .runtime import atomic_json

ROOT = current.ROOT
BASELINE = 'data/evaluations/harness-live-v6-20261022/delivery-live'
QUOTAS = {'main': 5, 'research': 10, 'report_repair': 4,
          'semantic_review': 7, 'final_reply': 3, 'judge': 1}
ALLOWED = {'app/agent/evidence_review.py', 'evals/agent_checks.py',
           'evals/final_fact_dimensions.py', 'evals/final_text_claims.py'}


def preserved():
    paths = {path for name in ('current-live', 'delivery-live')
             for path in (ROOT / 'data/evaluations/harness-live-v6-20261022' / name).rglob('*') if path.is_file()}
    paths.update(ROOT / name for name in current.PRIOR)
    paths.update(path for path in (ROOT / fresh.DATASET).rglob('*') if path.is_file())
    return {str(path.relative_to(ROOT)): fresh._digest(path) for path in sorted(paths)}


def configure():
    baseline = ROOT / BASELINE
    manifest = json.loads((baseline / 'manifest.json').read_text())
    for name, digest in manifest['input_hashes'].items():
        if fresh._digest(ROOT / name) != digest:
            raise ValueError('frozen gold/data changed: ' + name)
    changed = {name: {'before': digest, 'after': fresh._digest(ROOT / name)}
               for name, digest in manifest['source_hashes'].items() if fresh._digest(ROOT / name) != digest}
    if not changed or set(changed) - ALLOWED or 'app/agent/evidence_review.py' not in changed:
        raise ValueError('unexpected or absent semantic repair: ' + ', '.join(changed))
    for directory in ('app', 'evals'):
        for path in (ROOT / directory).rglob('*.py'):
            name = str(path.relative_to(ROOT))
            if name not in manifest['source_hashes'] and name not in ALLOWED and name != 'evals/harness_semantic_delivery.py':
                raise ValueError('unexpected new source file: ' + name)
    ledger = ROOT / current.LEDGER
    state = json.loads(ledger.read_text())
    prior = json.loads((baseline / 'budget.json').read_text())
    if state['records'] != prior['records'] or state['limits'] != prior['limits'] or len(state['records']) != 25:
        raise ValueError('ledger differs from the recorded 25-request baseline')
    if state['cancelled'] or state['breached'] or any(item['status'] != 'known' for item in state['records']):
        raise ValueError('cannot continue a stopped or unsettled campaign')
    model = json.loads((baseline / 'model.json').read_text())
    settings = live.get_settings()
    if settings.model_provider != model['provider'] or settings.model_name != model['model']:
        raise ValueError('saved review must use the same model')
    artifact = json.loads((baseline / fresh.CASE_ID / 'artifacts.json').read_text())
    jobs = [job for job in artifact['jobs'] if job['mode'] != 'chat']
    if len(jobs) != 1 or jobs[0]['status'] != 'succeeded':
        raise ValueError('one completed saved research job is required')
    case, _, _ = fresh._preflight(ROOT)
    live.SOURCE = baseline / fresh.CASE_ID
    live.MARKER = ROOT / 'data/evaluations/harness-v6-20261022.semantic-delivery-started.json'
    live.LEDGER, live.CAMPAIGN = ledger, current.CAMPAIGN
    live.CHILD, live.AS_OF = jobs[0]['id'], case['as_of']
    live.FOLLOWUP = case['completion_followup']
    live.AUTHORIZATION = 'user-continue-real-retest-20261022-derived-evidence'
    live.REASON = 'User authorized continued real testing and delegated experiment choices. Re-review the saved v6 report after fixing derived-evidence semantics and final-answer attribution; retain original request cap, previous calls and repair counters.'
    live.QUOTAS, live.preserved_hashes = QUOTAS, preserved
    return {'kind': 'saved_report_review_and_readback_not_fresh_end_to_end',
            'changed_existing_sources': changed, 'preserved_requests': len(state['records']),
            'prior_campaigns': current.receipts(ROOT), 'case_id': case['case_id'],
            'child_job_id': live.CHILD, 'cumulative_phase_caps': QUOTAS}


def run(output, *, enable_model_calls=False):
    output = Path(output).resolve()
    for name in ('current-live', 'delivery-live'):
        if output.is_relative_to(ROOT / 'data/evaluations/harness-live-v6-20261022' / name):
            raise ValueError('output must not be inside a preserved baseline')
    receipt = configure()
    sources = {str(path.relative_to(ROOT)): fresh._digest(path)
               for folder in ('app', 'evals') for path in (ROOT / folder).rglob('*.py')}
    result = live.run(output, enable_model_calls=enable_model_calls)
    atomic_json(output / 'condition-receipt.json', {**receipt, 'source_hashes': sources,
        'sources_unchanged_during_run': all(fresh._digest(ROOT / name) == digest for name, digest in sources.items())})
    if enable_model_calls:
        records = []
        for path in (ROOT / 'data/evaluations/harness-live-v6-20261022/current-live' / fresh.CASE_ID / 'model-trace.jsonl',
                     ROOT / BASELINE / fresh.CASE_ID / 'model-trace.jsonl', output / 'model-trace.jsonl'):
            records.extend(json.loads(line) for line in path.read_text().splitlines() if line.strip())
        audit = ledger_audit(json.loads((output / 'budget.json').read_text()), records)
        atomic_json(output / 'combined-ledger-audit.json', audit)
        atomic_json(output / 'aggregate-usage.json', {
            'prior_campaigns_unchanged': receipt['prior_campaigns'] == current.receipts(ROOT),
            'combined_observed_requests': sum(item['requests'] for item in receipt['prior_campaigns']) + audit['requests'],
            'new_http_attempts': result.get('new_http_attempts')})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'new_end_to_end_trial', 'new_http_attempts',
        'cumulative_requests', 'old_requests_unchanged', 'old_artifacts_unchanged', 'error')}, ensure_ascii=False))
