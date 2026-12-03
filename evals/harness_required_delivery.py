"""Read back a proved saved report, with one independent live judge request.

No new research, semantic verdict or model answer draft is planned. The existing
campaign's 19 requests and the job's exhausted two-repair cap remain intact.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from app.agent.evidence_review import build_review_batches
from app.agent.semantic_feedback import _repair_calls
from app.assistant.required_answer import _fingerprints, build_required_answer
from app.agent.verify import verify_report
from . import harness_scope_completion as previous
from . import harness_mixed_scope_trial as campaign
from . import harness_execution_trial as initial
from . import harness_fresh_trial as fresh
from . import harness_live as live
from .background_audit import ledger_audit
from .runtime import atomic_json

ROOT = fresh.ROOT
BASELINE = previous.OUTPUT
OUTPUT = 'data/evaluations/harness-live-v7-20261022/required-delivery-live'
MARKER = ROOT / 'data/evaluations/harness-v7h-20261023.required-delivery-started.json'
ALLOWED = {'app/assistant/runner.py', 'app/assistant/required_answer.py',
           'app/assistant/required_delivery.py', 'evals/harness_required_delivery.py'}


def preserved():
    result = previous.preserved()
    result.update({str(path.relative_to(ROOT)): fresh._digest(path)
                   for path in (ROOT / BASELINE).rglob('*') if path.is_file()})
    return result


def run(output, *, enable_model_calls=False):
    output = Path(output).resolve()
    if output.exists() or output.is_relative_to(ROOT / BASELINE) or MARKER.exists():
        raise ValueError('refusing to overwrite or repeat the saved readback')
    baseline = ROOT / BASELINE
    before = json.loads((baseline / 'condition-receipt.json').read_text())['source_hashes']
    observed = initial.source_hashes(ROOT)
    changed = {name for name in before.keys() | observed.keys() if before.get(name) != observed.get(name)}
    if changed - ALLOWED or 'app/assistant/required_delivery.py' not in changed:
        raise ValueError('unexpected source change: ' + ', '.join(sorted(changed)))
    manifest = json.loads((ROOT / campaign.OUTPUT / 'manifest.json').read_text())
    if any(fresh._digest(ROOT / name) != digest for name, digest in manifest['input_hashes'].items()):
        raise ValueError('frozen source or grading input changed')
    ledger = ROOT / campaign.LEDGER
    state = json.loads(ledger.read_text())
    recorded = json.loads((baseline / 'request-ledger.after.json').read_text())
    if len(state['records']) != 19 or state != recorded:
        raise ValueError('ledger differs from the preserved 19-request baseline')
    if state['cancelled'] or state['breached'] or any(row['status'] != 'known' for row in state['records']):
        raise ValueError('campaign stopped or has unsettled usage')
    settings = fresh.get_settings()
    model = json.loads((baseline / 'model.json').read_text())
    if (settings.model_provider, settings.model_name) != (model['provider'], model['model']):
        raise ValueError('model changed')
    artifact = json.loads((baseline / 'artifacts.json').read_text())
    child = next(job for job in artifact['jobs'] if job.get('report_json'))
    saved_report = json.loads(child['report_json'])
    used = sum(event['job_id'] == child['id'] and event['name'] in {'report_repair', 'semantic_feedback_model_attempt'}
               for event in artifact['events'])
    if used != 2 or child['status'] != 'succeeded':
        raise ValueError('requires completed saved job with its two repairs retained')
    case, _, _ = fresh._preflight(ROOT)
    live.SOURCE = baseline
    live.MARKER, live.LEDGER, live.CAMPAIGN = MARKER, ledger, campaign.CAMPAIGN
    live.CHILD, live.AS_OF, live.FOLLOWUP = child['id'], case['as_of'], case['completion_followup']
    live.AUTHORIZATION = 'user-continue-required-delivery-20261023'
    live.REASON = ('User authorized real testing. Validate deterministic delivery of the saved fully supported report '
                   'and run the independent live final-answer judge under unchanged campaign quotas. '
                   'No new research, repair, semantic opinion or free model draft is authorized in this condition.')
    live.QUOTAS, live.preserved_hashes = state['phase_quotas'], preserved

    def unchanged_current_review(conn, active, adapter, job_id, report, started):
        report.clear(); report.update(deepcopy(saved_report))
        review = report['semantic_review']
        plan = build_review_batches(active.db_path, job_id, report,
                                    supplemental_citations=review.get('supplemental_citations'))
        if _fingerprints(plan) != review['evidence_fingerprints'] or _repair_calls(conn, job_id) != 2:
            raise ValueError('saved proof identity or repair count changed')
        checked = verify_report(active.db_path, job_id, json.loads(child['source_ids_json']), report)
        required = build_required_answer(conn, job_id, report, checked)
        if (not checked['all_checks_passed'] or required['status'] != 'complete'
                or not required['current_report_semantic_complete']):
            raise ValueError('saved report is not currently deliverable: ' + str(required))
        return review

    live._review_evidence = unchanged_current_review
    receipt = {'kind': 'saved_report_required_delivery_not_fresh_research', 'source_hashes': observed,
               'changed_files': sorted(changed), 'source_run': BASELINE, 'existing_job_repair_calls': used,
               'existing_campaign_requests': 19, 'prior_campaigns': campaign.receipts(ROOT),
               'global_limits': state['limits'], 'phase_quotas_unchanged': state['phase_quotas'],
               'old_artifacts': preserved(), 'input_hashes': manifest['input_hashes']}
    result = live.run(output, enable_model_calls=enable_model_calls)
    input_path = output / 'input-receipt.json'
    input_receipt = json.loads(input_path.read_text())
    input_receipt.update(kind='saved_report_required_delivery', planned_semantic_requests=0,
                         planned_final_requests=0, planned_judge_requests=1,
                         acquisition_or_calculation_allowed=False, remaining_shared_repair_requests=0,
                         current_fingerprint_matched_opinions_reused=True)
    atomic_json(input_path, input_receipt)
    atomic_json(output / 'condition-receipt.json', {**receipt,
        'sources_unchanged_during_run': initial.source_hashes(ROOT) == observed})
    if enable_model_calls:
        paths = [ROOT / campaign.OUTPUT / fresh.CASE_ID / 'model-trace.jsonl',
                 baseline / 'model-trace.jsonl', output / 'model-trace.jsonl']
        records = [json.loads(line) for path in paths for line in path.read_text().splitlines() if line.strip()]
        audit = ledger_audit(json.loads(ledger.read_text()), records)
        atomic_json(output / 'combined-ledger-audit.json', audit)
        atomic_json(output / 'aggregate-usage.json', {
            'prior_campaigns_unchanged': receipt['prior_campaigns'] == campaign.receipts(ROOT),
            'old_artifacts_unchanged': receipt['old_artifacts'] == preserved(),
            'new_http_attempts': result.get('new_http_attempts'),
            'combined_observed_requests': sum(row['requests'] for row in receipt['prior_campaigns']) + audit['requests']})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=OUTPUT)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    result = run(args.output, enable_model_calls=args.enable_model_calls)
    print(json.dumps({key: result.get(key) for key in ('kind', 'new_end_to_end_trial', 'new_http_attempts',
        'cumulative_requests', 'old_requests_unchanged', 'old_artifacts_unchanged', 'error')}, ensure_ascii=False))
