"""Offline replay of saved failures against context, evidence and delivery contracts.

This command cannot make model requests and does not rewrite old results. It
copies SQLite/WAL bytes before opening a database and hashes preserved artifacts.
It is a regression diagnostic, not an independent task-success measurement.
"""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from app.agent.evidence_review import build_review_batches
from app.agent.verify import verify_report
from app.assistant.history_quality import project_assistant_history
from app.assistant.research_result import read_research_result
from app.assistant.verification_guard import build_verification_guard
from app.db import connect
from .agent import _delivery_assessment
from .agent_checks import research_checks
from .network import frozen_network, violations
from .review_repair import ROOT, CHILD, LEDGER, copy_saved_database
from .runtime import atomic_json


SOURCE = ROOT / 'data/evaluations/review-repair-v4-20261022/final-output-live'
OLD_RUNS = (ROOT / 'data/evaluations/review-repair-v4-20261022',
            ROOT / 'data/evaluations/background-numeric-v3-20261022')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preserved_hashes():
    paths = {path for directory in OLD_RUNS for path in directory.rglob('*') if path.is_file()}
    paths.add(LEDGER)
    paths.update(path for path in (ROOT / 'evals/versions/agent-repair-v2').rglob('*') if path.is_file())
    return {str(path.relative_to(ROOT)): digest(path) for path in sorted(paths)}


def run(output):
    output = Path(output).resolve()
    if any(output.is_relative_to(directory) for directory in OLD_RUNS):
        raise ValueError('output must be outside preserved trial directories')
    output.mkdir(parents=True, exist_ok=False)
    before = preserved_hashes()
    atomic_json(output / 'preserved.before.json', before)
    database = output / 'evaluation.sqlite'
    copy_saved_database(database, SOURCE / 'evaluation.sqlite')
    with frozen_network(), connect(database) as conn:
        row = conn.execute('SELECT * FROM jobs WHERE id=?', (CHILD,)).fetchone()
        report = json.loads(row['report_json'])
        plan = build_review_batches(database, CHILD, report)
        program = verify_report(database, CHILD, json.loads(row['source_ids_json']), report)
        history, fetched = [], None
        for message in conn.execute("SELECT m.*,j.status AS execution_status FROM conversation_messages m "
                                    "LEFT JOIN jobs j ON j.id=m.job_id WHERE m.role='assistant' ORDER BY m.id"):
            projected = project_assistant_history(conn, message, json.loads(message['payload_json'] or '{}'),
                                                  question='读取已完成研究的真实结果与核验状态。')
            history.append({'message_id': message['id'], 'original_content': message['content'], **projected})
            value = read_research_result(conn, message['job_id'], message['id'], CHILD)
            if value.get('ok') is True:
                fetched = value
        checker = build_verification_guard([fetched]) if fetched else None
        if checker is None:
            raise ValueError('saved trial did not expose its associated report')
        safe = checker.safe_reply()
    gold = json.loads((ROOT / 'evals/versions/agent-repair-v2/agent-gold.json').read_text())['direct-v2-001']
    artifact = json.loads((SOURCE / 'artifacts.json').read_text())
    case = {'scenario_mode': 'background_research', 'citation_requirement': 'page'}
    mapping = {'moutai-2024': 'Seval_moutai_2024'}
    last = next(message for message in reversed(artifact['messages']) if message['role'] == 'assistant')
    observed, observed_reasons = research_checks(case, gold, artifact, mapping)
    mutated = deepcopy(artifact)
    mutated_last = next(message for message in reversed(mutated['messages']) if message['role'] == 'assistant')
    mutated_last['content'] = '差额999亿元。全部核验通过，完整研究解释已完成。'
    wrong, wrong_reasons = research_checks(case, gold, mutated, mapping)
    safe_artifact = deepcopy(artifact)
    next(message for message in reversed(safe_artifact['messages']) if message['role'] == 'assistant')['content'] = safe
    safe_checks, safe_reasons = research_checks(case, gold, safe_artifact, mapping)
    original_insufficient = [item for item in report.get('semantic_review', {}).get('checks', [])
                             if item.get('status') == 'insufficient']
    total_income_row = '第2行：一、营业总收入 |  | 174,144,069,958.25 | 150,560,330,316.45'
    batch_rows = [any(total_income_row in item.get('original_snippet', '') for item in
                      json.loads(batch['messages'][1]['content'])['evidence_library'].values())
                  for batch in plan['batches']]
    restricted = [item['message_id'] for item in history if item['restricted']]
    result = {'kind': 'offline_saved_failure_regression_not_new_trial', 'actual_real_model_calls': 0,
              'request_ledger_requests': len(json.loads(LEDGER.read_text())['records']),
              'history_restricted_message_ids': restricted,
              'program_checks_passed': program['all_checks_passed'],
              'visible_items': len(plan['review_items']), 'semantic_items': len(plan['semantic_claim_indices']),
              'planned_review_batches': len(plan['batches']),
              'batch_context_chars': [batch['context_chars'] for batch in plan['batches']],
              'complete_total_income_row_in_each_batch': batch_rows,
              'unbatchable_items': plan['unbatchable_items'],
              'old_insufficient_retained': len(original_insufficient),
              'no_new_semantic_judgments': True,
              'observed_final_message_id': last['id'], 'observed_final_checks': observed,
              'observed_final_failure_reasons': observed_reasons,
              'wrong_final_checks': wrong, 'wrong_final_failure_reasons': wrong_reasons,
              'safe_projection_checks': safe_checks, 'safe_projection_failure_reasons': safe_reasons,
              'safe_projection_delivery': _delivery_assessment(safe_checks),
              'network_violations': violations()}
    atomic_json(output / 'review-plan.json', plan)
    atomic_json(output / 'history-projections.json', history)
    atomic_json(output / 'program-verification.json', program)
    (output / 'safe-projection.txt').write_text(safe + '\n', encoding='utf-8')
    after = preserved_hashes()
    atomic_json(output / 'preserved.after.json', after)
    result['preserved_artifacts_unchanged'] = before == after
    result['preserved_file_count'] = len(before)
    atomic_json(output / 'result.json', result)
    if (before != after or not all(batch_rows) or not restricted
            or wrong['calculation']['status'] != 'fail'
            or wrong['final_verification_state']['status'] != 'fail'):
        raise AssertionError('offline contract replay gate failed; inspect saved result')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    result = run(args.output)
    print(json.dumps({key: result[key] for key in ('kind', 'actual_real_model_calls',
        'request_ledger_requests', 'history_restricted_message_ids', 'planned_review_batches',
        'complete_total_income_row_in_each_batch', 'old_insufficient_retained',
        'preserved_artifacts_unchanged', 'preserved_file_count')}, ensure_ascii=False, indent=2))
