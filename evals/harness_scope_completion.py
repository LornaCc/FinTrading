"""One saved-report scope correction using the existing campaign's remaining budget.

This is a checkpoint continuation, not a fresh research run. The original 16
requests, report, facts, calculations and repair counter are preserved.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import time

from app.agent import runner
from app.agent.semantic_feedback import refine_report, _repair_calls
from app.agent.tools import ToolContext
from app.assistant.required_answer import _fingerprints
from app.agent.evidence_review import build_review_batches
from app.db import add_event
from . import harness_mixed_scope_trial as current
from . import harness_execution_trial as initial
from . import harness_fresh_trial as fresh
from . import harness_live as live
from .background_audit import ledger_audit
from .runtime import atomic_json

ROOT = fresh.ROOT
BASELINE = current.OUTPUT
OUTPUT = 'data/evaluations/harness-live-v7-20261022/scope-completion-live'
MARKER = ROOT / 'data/evaluations/harness-v7h-20261023.scope-completion-started.json'
ALLOWED = {'app/agent/runner.py', 'app/agent/semantic_feedback.py', 'evals/harness_scope_completion.py'}


def preserved():
    result = current.preserved(ROOT)
    result.update({str(path.relative_to(ROOT)): fresh._digest(path)
                   for path in (ROOT / BASELINE).rglob('*') if path.is_file()})
    return result


def run(output, *, enable_model_calls=False):
    output = Path(output).resolve()
    if output.exists() or output.is_relative_to(ROOT / BASELINE) or MARKER.exists():
        raise ValueError('refusing to overwrite or repeat the saved continuation')
    baseline = ROOT / BASELINE
    before = json.loads((baseline / 'condition-receipt.json').read_text())['source_hashes']
    observed = initial.source_hashes(ROOT)
    changed = {name for name in before.keys() | observed.keys() if before.get(name) != observed.get(name)}
    if not changed & {'app/agent/runner.py', 'app/agent/semantic_feedback.py'} or changed - ALLOWED:
        raise ValueError('unexpected source change: ' + ', '.join(sorted(changed)))
    manifest = json.loads((baseline / 'manifest.json').read_text())
    if any(fresh._digest(ROOT / name) != digest for name, digest in manifest['input_hashes'].items()):
        raise ValueError('frozen source or grading input changed')
    ledger = ROOT / current.LEDGER
    state = json.loads(ledger.read_text())
    recorded = json.loads((baseline / 'budget.json').read_text())
    if len(state['records']) != 16 or state['records'] != recorded['records'] or state['limits'] != recorded['limits']:
        raise ValueError('ledger differs from the preserved 16-request baseline')
    if state['cancelled'] or state['breached'] or any(row['status'] != 'known' for row in state['records']):
        raise ValueError('campaign stopped or has unsettled usage')
    settings = fresh.get_settings()
    model = json.loads((baseline / 'model.json').read_text())
    if (settings.model_provider, settings.model_name) != (model['provider'], model['model']):
        raise ValueError('model changed')
    artifact = json.loads((baseline / fresh.CASE_ID / 'artifacts.json').read_text())
    child = next(job for job in artifact['jobs'] if job.get('report_json'))
    saved_report = json.loads(child['report_json'])
    used = sum(event['job_id'] == child['id'] and event['name'] in {'report_repair', 'semantic_feedback_model_attempt'}
               for event in artifact['events'])
    if used != 1 or child['status'] != 'succeeded':
        raise ValueError('requires exactly one existing repair and a completed saved job')
    case, _, _ = fresh._preflight(ROOT)
    live.SOURCE = baseline / fresh.CASE_ID
    live.MARKER, live.LEDGER, live.CAMPAIGN = MARKER, ledger, current.CAMPAIGN
    live.CHILD, live.AS_OF, live.FOLLOWUP = child['id'], case['as_of'], case['completion_followup']
    live.AUTHORIZATION = 'user-continue-repair-saved-scope-20261023'
    live.REASON = ('User authorized real testing and delegated experiment choices. Correct the single saved scope issue '
                   'under the unchanged 30-request campaign and two-repair job cap, then independently review and read back. '
                   'Preserve all previous calls, facts, calculations and failed artifacts; no new research or retry.')
    live.QUOTAS, live.preserved_hashes = state['phase_quotas'], preserved

    def repair_and_review(conn, active, adapter, job_id, report, started):
        old_review = deepcopy(saved_report['semantic_review'])
        report['semantic_review'] = old_review
        plan = build_review_batches(active.db_path, job_id, report,
                                    supplemental_citations=old_review.get('supplemental_citations'))
        if _fingerprints(plan) != old_review['evidence_fingerprints'] or _repair_calls(conn, job_id) != 1:
            raise ValueError('saved proof identity or repair usage changed')
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
        add_event(conn, job_id, 'evaluation', 'checkpoint_continuation', '在副本使用剩余一次修复额度，旧任务与用量不重置',
                  detail={'source_run': BASELINE, 'prior_repair_calls': 1, 'new_repair_calls_max': 1})
        conn.commit()
        ctx = ToolContext(active.db_path, job_id, json.loads(child['source_ids_json']), active.read_budget,
                          settings=active, deadline=started + active.total_timeout)
        candidate, feedback = refine_report(conn, active, adapter, job_id, report, ctx, started)
        if not feedback.get('changed') or feedback['model_calls'] != 1 or feedback['local_tool_steps'] != 0:
            raise ValueError('saved continuation did not produce one bounded text-only repair: ' + str(feedback))
        if _repair_calls(conn, job_id) != 2:
            raise ValueError('persisted two-repair ceiling violated')
        candidate['semantic_feedback'] = {**feedback, 'previous_feedback': saved_report.get('semantic_feedback'),
                                          'checkpoint_continuation': True, 'total_job_repair_calls': 2}
        report.clear(); report.update(candidate)
        review = runner._review_evidence(conn, active, adapter, job_id, report, started, previous_review=old_review,
                                        supplemental_citations=old_review.get('supplemental_citations'))
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job_id,));conn.commit()
        return review

    live._review_evidence = repair_and_review
    receipt = {'kind': 'saved_report_scope_repair_review_readback_not_fresh_research', 'source_hashes': observed,
               'changed_files': sorted(changed), 'source_run': BASELINE, 'existing_job_repair_calls': used,
               'existing_campaign_requests': 16, 'prior_campaigns': current.receipts(ROOT),
               'global_limits': state['limits'], 'phase_quotas_unchanged': state['phase_quotas'],
               'old_artifacts': preserved()}
    result = live.run(output, enable_model_calls=enable_model_calls)
    input_path = output / 'input-receipt.json'
    input_receipt = json.loads(input_path.read_text())
    input_receipt.update(kind='saved_report_scope_repair_review_readback',
                         report_text_and_facts_unchanged=False,
                         report_text_correction_planned=True,
                         acquisition_or_calculation_allowed=False,
                         remaining_shared_repair_requests=1)
    atomic_json(input_path, input_receipt)
    atomic_json(output / 'condition-receipt.json', {**receipt,
        'sources_unchanged_during_run': initial.source_hashes(ROOT) == observed})
    if enable_model_calls:
        records = [json.loads(line) for path in (baseline / fresh.CASE_ID / 'model-trace.jsonl', output / 'model-trace.jsonl')
                   for line in path.read_text().splitlines() if line.strip()]
        audit = ledger_audit(json.loads(ledger.read_text()), records)
        atomic_json(output / 'combined-ledger-audit.json', audit)
        atomic_json(output / 'aggregate-usage.json', {
            'prior_campaigns_unchanged': receipt['prior_campaigns'] == current.receipts(ROOT),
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
