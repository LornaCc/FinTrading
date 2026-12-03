"""Stage-one offline numeric replay. Never opens the saved database for writing.

Copy the SQLite main/WAL files before connecting, preserve the original report,
then register new facts and calculations in a new job. A deterministic repaired
report exercises numeric verification only; it is not a new model answer.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from app.agent.numeric_chain import verified_calculation
from app.agent.report import normalize_report
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, init_db, utcnow_iso
from app.research_store import seed_job_sources


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')


def _fingerprints(baseline):
    return {name: _sha(baseline / name) for name in
            ('artifacts.json', 'evaluation.sqlite', 'evaluation.sqlite-wal')
            if (baseline / name).exists()}


def _copy_database(baseline, output):
    # Reading a WAL database, even in SQLite's read-only mode, can touch shared
    # memory coordination files. Connect only to filesystem copies instead.
    with tempfile.TemporaryDirectory(prefix='numeric-replay-copy-') as temporary:
        copied = Path(temporary) / 'copy.sqlite'
        shutil.copyfile(baseline / 'evaluation.sqlite', copied)
        if (baseline / 'evaluation.sqlite-wal').exists():
            shutil.copyfile(baseline / 'evaluation.sqlite-wal', str(copied) + '-wal')
        source = sqlite3.connect(copied)
        destination = sqlite3.connect(output)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()


def build_numeric_report(facts, calculation, *, question):
    """Explicitly authored numeric fixture, independent of the saved report."""
    current, previous = facts['2024'], facts['2023']
    entity = current['entity']
    current_text = f'{entity}2024年度合并营业收入为{current["value"]}元。'
    previous_text = f'{entity}2023年度合并营业收入为{previous["value"]}元。'
    difference_text = f'营业收入差额为{calculation["display_value"]}{calculation["display_unit"]}。'
    claims = []
    for year, fact, text in (('2024', current, current_text), ('2023', previous, previous_text)):
        claims.append({'claim_id': 'revenue_' + year, 'type': 'fact', 'text': text,
            'entity': entity, 'metric': '营业收入', 'period_start': year + '-01-01',
            'period_end': year + '-12-31', 'value': fact['value'], 'unit': fact['unit'],
            'currency': fact.get('currency'), 'fact_id': fact['fact_id']})
    claims.append({'claim_id': 'difference', 'type': 'calculation', 'text': difference_text,
        'value': calculation['display_value'], 'unit': calculation['display_unit'],
        'calc_id': calculation['calc_id']})
    report = normalize_report({'schema_version': '3', 'summary': current_text + previous_text + difference_text,
        'summary_claim_ids': ['revenue_2024', 'revenue_2023', 'difference'], 'claims': claims,
        'key_findings': [
            {'type': 'fact', 'text': current_text, 'claim_ids': ['revenue_2024']},
            {'type': 'fact', 'text': previous_text, 'claim_ids': ['revenue_2023']},
            {'type': 'calculation', 'text': difference_text, 'claim_ids': ['difference'],
             'calc_id': calculation['calc_id'], 'result_value': calculation['display_value'],
             'result_unit': calculation['display_unit']}],
        'comparison': {'headers': ['指标', '金额'], 'rows': [
            ['2024年度营业收入', {'value': current['value'], 'unit': '元', 'claim_id': 'revenue_2024'}],
            ['2023年度营业收入', {'value': previous['value'], 'unit': '元', 'claim_id': 'revenue_2023'}],
            ['营业收入差额', {'value': calculation['display_value'], 'unit': calculation['display_unit'],
                           'calc_id': calculation['calc_id'], 'claim_id': 'difference'}]]},
        'limitations': ['此为离线数值链回放构造的报告，仅核对绑定数字与展示规则。']}, question)
    report['semantic_review'] = {'status': 'unverified', 'checks': [],
        'reason': '离线程序回放没有模型语义复核调用，不标记语义通过。'}
    return report


def _calculation(ctx, facts, *, expression='current-previous', **options):
    return run_tool(ctx, 'calculate', json.dumps({'expression': expression,
        'inputs': {'current': {'fact_id': facts['2024']['fact_id']},
                   'previous': {'fact_id': facts['2023']['fact_id']}}, **options}, ensure_ascii=False))


def run_replay(baseline, output):
    baseline, output = Path(baseline).resolve(), Path(output).resolve()
    if not (baseline / 'artifacts.json').is_file() or not (baseline / 'evaluation.sqlite').is_file():
        raise ValueError('Saved artifacts.json and evaluation.sqlite are required')
    before = _fingerprints(baseline)
    output.mkdir(parents=True, exist_ok=False)
    # This exact byte copy remains the authority for the unmodified historical report.
    shutil.copyfile(baseline / 'artifacts.json', output / 'original-artifacts.json')
    artifacts = json.loads((baseline / 'artifacts.json').read_text(), parse_float=str)
    old_job = next(job for job in artifacts['jobs'] if job.get('report') and job['mode'] != 'chat')
    original_report = old_job['report']
    _write(output / 'original-report.json', original_report)
    database = output / 'replay.sqlite'
    _copy_database(baseline, database)
    init_db(database)
    with db_conn(database) as conn:
        old_row = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (old_job['id'],)).fetchone())
        old_report_json = old_row['report_json']
        old_scope = json.loads(old_row['source_ids_json'])
        legacy_rows = [dict(row) for row in conn.execute('SELECT * FROM calculations WHERE job_id=?', (old_job['id'],))]
        legacy_checks = []
        for row in legacy_rows:
            status, reason, record = verified_calculation(conn, old_job['id'], set(old_scope), row['id'])
            legacy_checks.append({'calc_id': row['id'], 'stored_result': row['result'], 'stored_unit': row['unit'],
                                  'numeric_version': row['numeric_version'], 'status': status, 'reason': reason})
        fact_rows = [dict(row) for row in conn.execute(
            "SELECT * FROM financial_facts WHERE job_id=? AND status='verified' AND metric='营业收入'", (old_job['id'],))]
    old_verification = verify_report(database, old_job['id'], old_scope, original_report)
    old_verification['verification_scope'] = 'deterministic_numeric_checks_only'
    old_verification['semantic_review'] = original_report.get('semantic_review', {'status': 'unverified'})
    _write(output / 'original-report-current-verification.json', old_verification)
    _write(output / 'legacy-calculation-checks.json', legacy_checks)
    job_id = 'Jdecimalreplay'
    with db_conn(database) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,mode,created_at) VALUES (?,?,?,'running','materials',?)",
                     (job_id, old_row['question'], json.dumps(old_scope), utcnow_iso()))
        seed_job_sources(conn, job_id, old_scope)
    ctx = ToolContext(database, job_id, old_scope, 20)
    facts, payloads = {}, {}
    for row in fact_rows:
        payload = json.loads(row['provenance_json'])['payload']
        year = payload['period_end'][:4]
        if year not in ('2024', '2023'):
            continue
        registered = run_tool(ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False))
        if not registered.get('ok') or registered.get('status') != 'verified':
            raise AssertionError({'new_fact_registration': registered})
        facts[year] = {**{key: payload[key] for key in ('entity', 'metric', 'unit', 'currency')}, **registered}
        payloads[year] = payload
    if set(facts) != {'2023', '2024'}:
        raise AssertionError('Two independently re-registered annual facts are required')
    yuan = _calculation(ctx, facts)
    converted = _calculation(ctx, facts, output_unit='亿元', display_precision=2, rounding='ROUND_HALF_UP')
    divided = _calculation(ctx, facts, expression='(current-previous)/100000000')
    if not all(item.get('ok') for item in (yuan, converted, divided)):
        raise AssertionError({'calculation_failure': (yuan, converted, divided)})
    with db_conn(database) as conn:
        status, reason, verified = verified_calculation(conn, job_id, set(old_scope), converted['calc_id'])
    new_report = build_numeric_report(facts, converted, question=old_row['question'])
    new_verification = verify_report(database, job_id, old_scope, new_report)
    new_verification['verification_scope'] = 'deterministic_numeric_checks_only'
    new_verification['semantic_review'] = new_report['semantic_review']
    _write(output / 'new-facts.json', facts)
    _write(output / 'new-calculations.json', {'yuan': yuan, 'converted': converted, 'mathematical_division': divided})
    _write(output / 'new-report.json', new_report)
    _write(output / 'new-report-verification.json', new_verification)
    # Counterexamples reuse real evidence and change one binding/value at a time.
    counterexamples = []
    for label, value, unit in [('wrong_unit', '232.06', '元'),
                               ('wrong_direction', '-232.06', '亿元'),
                               ('wrong_rounding', '232.05', '亿元')]:
        wrong = copy.deepcopy(new_report)
        wrong['claims'][-1].update(value=value, unit=unit, text=f'营业收入差额为{value}{unit}。')
        checked = verify_report(database, job_id, old_scope, wrong)
        counterexamples.append({'case': label, 'rejected': not checked['all_checks_passed'],
                                'problems': checked['problems']})
    changed_input = run_tool(ctx, 'calculate', json.dumps({'expression': 'current',
        'inputs': {'current': {'fact_id': facts['2024']['fact_id'], 'value': '170899152276.35'}}}))
    foreign_output = _calculation(ctx, facts, output_unit='USD')
    counterexamples.extend([
        {'case': 'wrong_input', 'rejected': not changed_input['ok'], 'result': changed_input},
        {'case': 'currency_exchange', 'rejected': not foreign_output['ok'], 'result': foreign_output}])
    wrong_payload = copy.deepcopy(payloads['2024'])
    wrong_payload['citation']['excerpt'] = '合并利润表'
    wrong_fact = run_tool(ctx, 'register_financial_fact', json.dumps(wrong_payload, ensure_ascii=False))
    counterexamples.append({'case': 'wrong_evidence',
        'rejected': not wrong_fact.get('ok') or wrong_fact.get('status') != 'verified', 'result': wrong_fact})
    _write(output / 'counterexamples.json', counterexamples)
    with db_conn(database) as conn:
        preserved = conn.execute('SELECT report_json FROM jobs WHERE id=?', (old_job['id'],)).fetchone()[0] == old_report_json
        legacy_rows_preserved = all(dict(conn.execute('SELECT * FROM calculations WHERE id=?',
            (row['id'],)).fetchone()) == row for row in legacy_rows)
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?",
                     (json.dumps(new_report, ensure_ascii=False), json.dumps(new_verification, ensure_ascii=False), job_id))
    after = _fingerprints(baseline)
    summary = {'mode': 'offline_numeric_replay', 'model_calls': 0, 'external_requests': 0,
        'baseline': str(baseline), 'baseline_sha256_before': before, 'baseline_sha256_after': after,
        'baseline_files_unchanged': before == after, 'original_report_row_preserved': preserved,
        'original_calculation_rows_preserved': legacy_rows_preserved,
        'original_artifact_bytes_preserved': _sha(output / 'original-artifacts.json') == before['artifacts.json'],
        'legacy_calculations_total': len(legacy_checks),
        'legacy_calculations_rejected': sum(item['status'] != 'verified' for item in legacy_checks),
        'original_report_still_rejected': not old_verification['all_checks_passed'],
        'new_calculation_status': status, 'new_calculation_reason': reason,
        'new_yuan_exact': yuan['result'], 'new_converted_exact': converted['result'],
        'new_display_value': converted['display_value'], 'new_display_unit': converted['display_unit'],
        'ordinary_division_unit': divided['unit'], 'ordinary_division_result': divided['result'],
        'new_report_numeric_checks_passed': new_verification['all_checks_passed'],
        'original_report_semantic_review_status': (original_report.get('semantic_review') or {}).get('status', 'unverified'),
        'new_report_semantic_review_status': 'unverified',
        'counterexamples_total': len(counterexamples),
        'counterexamples_rejected': sum(item['rejected'] for item in counterexamples),
        'software_sha256': {str(path.relative_to(Path(__file__).resolve().parents[1])): _sha(path)
            for path in [Path(__file__).resolve(), *[Path(__file__).resolve().parents[1] / name for name in
                ('app/agent/calc.py', 'app/agent/tools.py', 'app/agent/numeric_chain.py',
                 'app/financial_facts.py', 'app/agent/verify.py', 'app/agent/report.py',
                 'app/agent/report_schema.py', 'app/db.py')]]},
        'limitations': ['No model or semantic-review rerun; the new report is a deterministic numeric fixture.',
                        'Historical report and calculation records are retained, not silently repaired.']}
    summary['accepted'] = (summary['baseline_files_unchanged'] and preserved and legacy_rows_preserved
        and summary['original_artifact_bytes_preserved'] and bool(legacy_checks)
        and summary['legacy_calculations_total'] == summary['legacy_calculations_rejected']
        and summary['original_report_still_rejected'] and status == 'verified'
        and yuan['result'] == '23205547282.20' and converted['result'] == '232.055472822'
        and converted['display_value'] == '232.06' and divided['unit'] == '元'
        and new_verification['all_checks_passed'] and all(item['rejected'] for item in counterexamples))
    _write(output / 'summary.json', summary)
    (output / 'report.md').write_text(
        '# 阶段一：保存失败数值链的离线重放\n\n'
        f'验收：{summary["accepted"]}。模型请求0，外部请求0。\n\n'
        f'旧计算拒绝 {summary["legacy_calculations_rejected"]}/{len(legacy_checks)}；旧报告保留且仍不通过。\n\n'
        f'新链：{yuan["result"]} 元 → {converted["result"]} 亿元 → 展示 {converted["display_value"]} 亿元。'
        '普通除一亿保留元，不作为单位转换。\n\n'
        f'新报告数值核验：{new_verification["all_checks_passed"]}；反例拒绝 '
        f'{summary["counterexamples_rejected"]}/{len(counterexamples)}。\n\n'
        '新报告为离线人工构造的数值测试材料，不表示模型首轮答复或 Agent 能力改善。\n')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', default='data/evaluations/agent-repair-v2-20261021/background-v2-001')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    summary = run_replay(args.baseline, args.output)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['accepted'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
