"""Decimal strings remain bound across JSON parse, report schema and review.

These are offline software tests against synthetic original evidence, not model
evaluation results. Report strings have no weaker evidence rules than numbers.
"""
import json

import pytest

from app.agent.evidence_review import build_review_messages
from app.agent.report import extract_final_json, normalize_report, report_to_markdown
from app.agent.report_schema import validate_report_schema
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import _number_equal, verify_report
from app.db import db_conn, utcnow_iso
from app.financial_facts import register_financial_fact
from app.ingestion.ingest import ingest_upload
from app.research_store import seed_job_sources


def fact_context(env, values=('170899152276.34',)):
    sources, facts = [], []
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) "
                     "VALUES ('Jdecimalreport','核对精确原值','research','[]','running',?)", (utcnow_iso(),))
    for index, value in enumerate(values):
        year = 2024 - index
        text = f'精确示例公司{year}年营业收入{value}人民币元。'
        source = ingest_upload(env.db_path, f'精确示例公司{year}.txt', text.encode(), max_bytes=10000)
        sources.append(source['source_id'])
        with db_conn(env.db_path) as conn:
            seed_job_sources(conn, 'Jdecimalreport', sources)
            chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        fact = register_financial_fact(env.db_path, 'Jdecimalreport', {
            'entity': '精确示例公司', 'metric': '营业收入', 'raw_number': value,
            'period_start': f'{year}-01-01', 'period_end': f'{year}-12-31', 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': text}})
        assert fact['status'] == 'verified', fact
        facts.append(fact)
    return ToolContext(env.db_path, 'Jdecimalreport', sources, 20), facts


def fact_report(fact_id, value='170899152276.34', version='3'):
    return normalize_report({'schema_version': version,
        'summary': f'精确示例公司2024年营业收入{value}元。', 'summary_claim_ids': ['revenue'],
        'claims': [{'claim_id': 'revenue', 'type': 'fact',
                    'text': f'精确示例公司2024年营业收入{value}元。', 'value': value, 'unit': '元', 'fact_id': fact_id}],
        'key_findings': [{'type': 'fact', 'text': f'营业收入{value}元。', 'claim_ids': ['revenue']}],
        'comparison': {'headers': ['指标', '2024年'],
                       'rows': [['营业收入', {'value': value, 'unit': '元', 'claim_id': 'revenue'}]]}}, '核对精确原值')


def test_report_json_decimal_lexemes_never_pass_through_float():
    data = extract_final_json('''{"schema_version":"3","summary":"精确数字", "claims":[
        {"claim_id":"x","text":"原始金额","value":12345678901234567890.1234567890123456789,"unit":"元"},
        {"claim_id":"y","text":"科学记数","value":1.234567890123456789e-20,"unit":"元"}]}''')
    assert data['claims'][0]['value'] == '12345678901234567890.1234567890123456789'
    assert data['claims'][1]['value'] == '1.234567890123456789e-20'
    assert not validate_report_schema(data)
    assert normalize_report(data, '精确数字')['schema_version'] == '3'


@pytest.mark.parametrize('version', ['2', 2, '3', 3])
def test_report_schema_reads_v2_and_v3_with_exact_strings(version):
    assert not validate_report_schema({'schema_version': version, 'summary': '保留已有证据绑定',
        'claims': [{'claim_id': 'x', 'text': '金额', 'value': '1000000000000000001', 'unit': '元'}]})


@pytest.mark.parametrize('bad', ['NaN', 'Infinity', True, '100元', {}, []])
def test_nonfinite_or_nonnumeric_claim_values_remain_invalid(bad):
    errors = validate_report_schema({'schema_version': '3', 'summary': '金额',
        'claims': [{'claim_id': 'x', 'text': '金额', 'value': bad, 'unit': '元'}]})
    assert any('claims[1].value' in error for error in errors)


def test_decimal_comparison_does_not_tolerate_a_one_cent_large_amount_error():
    assert _number_equal('170899152276.34', '170899152276.3400')
    assert not _number_equal('170899152276.35', '170899152276.34')
    assert not _number_equal('1000000000000000001', '1000000000000000000')
    assert not _number_equal(True, 1)


@pytest.mark.parametrize('version', ['2', '3'])
def test_exact_string_fact_binds_all_visible_report_fields(env, version):
    ctx, facts = fact_context(env)
    report = fact_report(facts[0]['fact_id'], version=version)
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert check['all_checks_passed'], check
    md = report_to_markdown(report, {'id': ctx.job_id, 'status': 'succeeded'}, [], check)
    assert '170899152276.34' in md
    payload = json.loads(build_review_messages(env.db_path, ctx.job_id, report)[1]['content'])
    cell = next(item for item in payload['findings'] if item['where'] == 'comparison.rows[1][2]')
    assert cell['result_value'] == '170899152276.34'
    evidence = next(item for item in cell['evidence'] if item['kind'] == 'financial_fact')
    assert evidence['value'] == '170899152276.34'
    assert evidence['number_version'] == 'decimal-string-v1'


@pytest.mark.parametrize('attack', ['wrong_value', 'wrong_unit', 'unbound'])
def test_numeric_string_cannot_bypass_report_evidence_binding(env, attack):
    ctx, facts = fact_context(env)
    report = fact_report(facts[0]['fact_id'])
    cell = report['comparison']['rows'][0][1]
    if attack == 'wrong_value':
        cell['value'] = '170899152276.35'
    elif attack == 'wrong_unit':
        cell['unit'] = '万元'
    else:
        cell.pop('claim_id')
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert not check['all_checks_passed'], check


def calculated_report(calc_id, value='23205547282.20', unit='元'):
    text = f'收入差额{value}{unit}。'
    return normalize_report({'schema_version': '3', 'summary': text, 'summary_claim_ids': ['difference'],
        'claims': [{'claim_id': 'difference', 'type': 'calculation', 'text': text,
                    'value': value, 'unit': unit, 'calc_id': calc_id}],
        'key_findings': [{'type': 'calculation', 'text': text, 'calc_id': calc_id,
                          'result_value': value, 'result_unit': unit, 'claim_ids': ['difference']}],
        'comparison': {'headers': ['指标', '金额'], 'rows': [['收入差额',
            {'value': value, 'unit': unit, 'calc_id': calc_id, 'claim_id': 'difference'}]]}}, '收入差额')


def test_exact_calculation_report_rejects_nearby_float_artifact_and_changed_record(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous', 'inputs': {
        'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}}}))
    assert calculation['ok'], calculation
    report = calculated_report(calculation['calc_id'])
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert check['all_checks_passed'], check
    wrong = calculated_report(calculation['calc_id'], '23205547282.19998')
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, wrong)['all_checks_passed']
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE calculations SET result=? WHERE id=?', ('23205547282.19998', calculation['calc_id']))
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


def test_only_backend_declared_rounded_display_is_accepted(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous',
        'inputs': {'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}},
        'output_unit': '亿元', 'display_precision': 2, 'rounding': 'ROUND_HALF_UP'}))
    assert calculation['ok'], calculation
    report = calculated_report(calculation['calc_id'], '232.06', '亿元')
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert check['all_checks_passed'], check
    # The rounded display cannot turn into an exact original yuan amount.
    wrong = calculated_report(calculation['calc_id'], '23206000000', '元')
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, wrong)['all_checks_passed']
    undeclared = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous',
        'inputs': {'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}},
        'output_unit': '亿元'}))
    assert undeclared['ok'], undeclared
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids,
                             calculated_report(undeclared['calc_id'], '232.06', '亿元'))['all_checks_passed']
