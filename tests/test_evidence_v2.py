"""来源登记、typed 金融数据与表格数值核验；不代表模型结论语义正确。"""
import json

import pytest

from app.agent.report import build_export_json, normalize_report, report_to_markdown
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import register_source, store_financial_records


@pytest.fixture
def financial_evidence(env):
    with db_conn(env.db_path) as conn:
        for job_id in ('Jresearch', 'Jother'):
            conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,cutoff_date)"
                         " VALUES (?,'研究财报','research','[]','running',?,'2025-03-01')", (job_id, utcnow_iso()))
    records = store_financial_records(env.db_path, 'Jresearch', [{
        'entity_id': 'sec:CIK1', 'metric': 'revenue', 'value': '100.0', 'unit': 'USD', 'currency': 'USD',
        'period_start': '2024-01-01', 'period_end': '2024-12-31', 'announced_at': '2025-02-01',
        'provider': 'test_double', 'source_url': 'https://www.sec.gov/Archives/example'}])
    return env, records[0]


def _report(record, value=100.0, unit='USD'):
    citation = {'data_id': record['data_id']}
    return normalize_report({'summary': '来自财务接口的数据。', 'key_findings': [
        {'type': 'fact', 'text': '营收100美元', 'result_value': 100.0, 'result_unit': 'USD',
         'data_citations': [citation]}], 'comparison': {'table': {
             'headers': ['公司', '营收'], 'rows': [['示例公司',
                {'value': value, 'unit': unit, 'data_citations': [citation]}]]}}}, '研究财报')


def test_typed_records_are_verifiable_without_a_local_text_source(financial_evidence):
    env, record = financial_evidence
    checks = verify_report(env.db_path, 'Jresearch', [], _report(record))
    assert checks['data_citations']['verified'] == 2
    assert checks['has_evidence'] and checks['all_checks_passed']
    assert '不保证分析结论正确' in checks['note']
    wrong_job = verify_report(env.db_path, 'Jother', [], _report(record))
    assert wrong_job['data_citations']['failed'] == 2 and not wrong_job['all_checks_passed']


@pytest.mark.parametrize('value,unit', [(999.0, 'USD'), (100.0, 'CNY'), ('100美元', 'USD')])
def test_table_data_values_must_match_the_typed_record(financial_evidence, value, unit):
    env, record = financial_evidence
    checks = verify_report(env.db_path, 'Jresearch', [], _report(record, value, unit))
    assert checks['data_citations']['failed'] == 1
    assert checks['result_mismatches'] == 1 and not checks['all_checks_passed']


def test_calculation_restatement_must_match_result_and_unit(financial_evidence):
    env, record = financial_evidence
    ctx = ToolContext(env.db_path, 'Jresearch', [], 10)
    calculated = run_tool(ctx, 'calculate', json.dumps({'expression': 'revenue * 2',
        'inputs': {'revenue': {'data_id': record['data_id']}}}))
    assert calculated['ok']
    raw = {'summary': '计算', 'key_findings': [{'type': 'calculation', 'text': '双倍营收',
        'calc_id': calculated['calc_id'], 'result_value': 200, 'result_unit': 'USD',
        'data_citations': [{'data_id': record['data_id']}]}]}
    checks = verify_report(env.db_path, 'Jresearch', [], normalize_report(raw, '研究'))
    assert checks['all_checks_passed']
    raw['key_findings'][0]['result_value'] = 999
    wrong = verify_report(env.db_path, 'Jresearch', [], normalize_report(raw, '研究'))
    assert wrong['result_mismatches'] == 1 and not wrong['all_checks_passed']


def test_all_table_text_citations_are_checked(financial_evidence):
    env, record = financial_evidence
    sid = ingest_upload(env.db_path, 'report.txt', '营业收入100美元。'.encode(), max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jresearch', sid, publish_date='2025-02-01')
    report = _report(record)
    report['comparison']['rows'][0][1]['citations'] = [
        {'source_id': sid, 'chunk_id': 9999, 'excerpt': '营业收入100美元。'}]
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert checks['citations']['failed'] == 1
    assert any(p['where'] == 'comparison.rows[1][2]' for p in checks['problems'])
    assert not checks['all_checks_passed']


def test_research_table_numeric_strings_require_evidence(financial_evidence):
    env, record = financial_evidence
    report = _report(record)
    report['comparison']['rows'][0][1] = '100 USD'
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert checks['table_without_citations'] == 1 and not checks['all_checks_passed']


def test_structured_cells_and_data_sources_survive_export(financial_evidence):
    env, record = financial_evidence
    report = _report(record)
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id='Jresearch'").fetchone())
    md = report_to_markdown(report, job, [], checks, financial_records=[record])
    assert record['data_id'] in md and record['source_url'] in md
    assert '结构化数据记录' in md and '100.0 USD' in md
    exported = build_export_json(job, report, checks, [], [], financial_records=[record])
    assert exported['financial_records'][0]['data_id'] == record['data_id']
    assert exported['report']['comparison']['rows'][0][1]['value'] == 100.0


def test_malformed_data_citation_is_retained_and_rejected(financial_evidence):
    env, _ = financial_evidence
    report = normalize_report({'summary': '研究', 'key_findings': [
        {'type': 'fact', 'text': '数据', 'data_citations': ['invalid']} ]}, '问题')
    assert len(report['key_findings'][0]['data_citations']) == 1
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert checks['data_citations']['failed'] == 1 and not checks['all_checks_passed']


def test_model_evidence_explanation_is_not_counted_as_independent_verification(financial_evidence):
    env, record = financial_evidence
    report = _report(record)
    raw = {'summary': '研究', 'key_findings': [{'type': 'inference', 'text': '模型声称支持',
        'evidence_assessment': {'status': 'supports', 'reason': '自报理由', 'independently_verified': True}}]}
    normalized = normalize_report(raw, '研究')
    checks = verify_report(env.db_path, 'Jresearch', [], normalized)
    assert checks['model_evidence_assessments'][0]['independently_verified'] is False
    assert checks['has_evidence'] is False and checks['all_checks_passed'] is False


def test_every_used_calculation_variable_needs_evidence(financial_evidence):
    env, record = financial_evidence
    ctx = ToolContext(env.db_path, 'Jresearch', [], 10)
    calculated = run_tool(ctx, 'calculate', json.dumps({'expression': 'round(revenue / baseline, 2)',
        'inputs': {'revenue': {'data_id': record['data_id']}, 'baseline': 25}}))
    assert calculated['ok']
    report = normalize_report({'summary': '计算', 'key_findings': [{'type': 'calculation',
        'text': '相对基线', 'calc_id': calculated['calc_id'], 'result_value': 4, 'result_unit': 'USD'}]}, '问题')
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert not checks['all_checks_passed']
    assert any('baseline' in problem['reason'] for problem in checks['problems'])


@pytest.mark.parametrize('field,value,blocking', [
    ('currency', 'CNY', True), ('unit', 'CNY', True), ('metric', 'net_income', True),
    ('accounting_basis', 'IFRS', False), ('period_start', '2023-10-01', False),
    ('period_end', '2024-09-30', False), ('metric_scope', 'customer_contract_revenue', False),
])
def test_comparison_row_discloses_differences(financial_evidence, field, value, blocking):
    env, record = financial_evidence
    second = {**record, 'entity_id': 'sec:CIK2', field: value}
    second = store_financial_records(env.db_path, 'Jresearch', [second])[0]
    report = normalize_report({'summary': '比较', 'comparison': {'table': {'headers': ['指标', '公司A', '公司B'],
        'rows': [['收入', *[{'value': row['value'], 'unit': row['unit'],
            'data_citations': [{'data_id': row['data_id']}]} for row in (record, second)]]]}}}, '比较')
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    warnings = [warning for warning in checks['comparison_warnings'] if warning['field'] == field]
    assert warnings and warnings[0]['row'] == 1 and warnings[0]['blocking'] is blocking
    assert checks['all_checks_passed'] is not blocking
    if field.startswith('period_'):
        assert warnings[0]['requires_note'] and '自然年转换' in warnings[0]['reason']


def test_provider_scope_and_alternative_concepts_are_exposed_as_warnings(financial_evidence):
    env, record = financial_evidence
    record = store_financial_records(env.db_path, 'Jresearch', [{**record, 'entity_id': 'sec:CIK2',
        'scope_warning': '可能包含不同收入分类', 'alternative_concepts': [{'raw_tag': 'Revenues', 'value': 99}]}])[0]
    checks = verify_report(env.db_path, 'Jresearch', [], _report(record))
    assert {warning['field'] for warning in checks['comparison_warnings']} == {'scope_warning', 'alternative_concepts'}
    assert checks['all_checks_passed']


def test_multi_value_finding_matches_its_main_result_without_requiring_all_refs_equal(financial_evidence):
    env, current = financial_evidence
    prior = store_financial_records(env.db_path, 'Jresearch', [{**current, 'value': '90', 'value_text': '90',
        'period_start': '2023-01-01', 'period_end': '2023-12-31'}])[0]
    raw = {'summary': '比较', 'key_findings': [{'type': 'fact', 'text': '当期100，基期90美元',
        'result_value': 100, 'result_unit': 'USD',
        'data_citations': [{'data_id': current['data_id']}, {'data_id': prior['data_id']}]}]}
    checks = verify_report(env.db_path, 'Jresearch', [], normalize_report(raw, '研究'))
    assert checks['all_checks_passed'] and checks['data_citations']['verified'] == 2
    raw['key_findings'][0]['result_value'] = 99
    assert not verify_report(env.db_path, 'Jresearch', [], normalize_report(raw, '研究'))['all_checks_passed']
    raw['key_findings'][0]['result_value'] = 100
    raw['key_findings'][0]['result_data_id'] = prior['data_id']
    report = normalize_report(raw, '研究')
    assert report['key_findings'][0]['result_data_id'] == prior['data_id']
    assert not verify_report(env.db_path, 'Jresearch', [], report)['all_checks_passed']


@pytest.mark.parametrize('value,is_date', [('2024-12-31', True), ('2024-01-01 至 2024-12-31', True),
                                         ('2024-02-31', False), ('2024', False), ('100 USD', False)])
def test_date_metadata_is_separate_from_numeric_measures(financial_evidence, value, is_date):
    env, record = financial_evidence
    report = _report(record)
    report['comparison']['rows'].append(['期间', value])
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert checks['table_without_citations'] == (0 if is_date else 1)
    assert checks['all_checks_passed'] is is_date
    if is_date:
        assert any(warning['field'] == 'temporal_metadata' for warning in checks['comparison_warnings'])


def test_percentage_label_still_requires_actual_calculation_unit(financial_evidence):
    env, record = financial_evidence
    calculated = run_tool(ToolContext(env.db_path, 'Jresearch', [], 10), 'calculate', json.dumps(
        {'expression': 'revenue / revenue * 100', 'inputs': {'revenue': {'data_id': record['data_id']}}}))
    assert calculated['unit'] == ''
    report = normalize_report({'summary': '比例', 'key_findings': [{'type': 'calculation', 'text': '100%',
        'calc_id': calculated['calc_id'], 'result_value': 100, 'result_unit': '%'}]}, '研究')
    checks = verify_report(env.db_path, 'Jresearch', [], report)
    assert checks['result_mismatches'] == 1 and not checks['all_checks_passed']
