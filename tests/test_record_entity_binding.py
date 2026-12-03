"""Entity key contracts; fictional values and offline SQLite, no live providers."""
import copy
import json

import pytest

from app.agent.evidence_review import build_review_messages
from app.agent.report import normalize_report
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.research_store import store_financial_records


def fixture_record(env, *, name_key='entity_name', metric='revenue'):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) VALUES "
                     "('Jentityrecord','虚构数字核验','research','[]','running',?)", (utcnow_iso(),))
    record = store_financial_records(env.db_path, 'Jentityrecord', [{
        'entity_id': 'cn:600519.SH', name_key: '贵州茅台', 'metric': metric, 'value': 100,
        'unit': '元', 'currency': 'CNY', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
        'publish_date': '2025-03-01', 'provider': 'test_double',
        'source_url': 'https://example.com/fictional-only'}])[0]
    label = '经营活动现金流净额' if metric == 'operating_cash_flow' else '营业收入'
    text = f'贵州茅台2024年{label}100元。'
    report = normalize_report({'schema_version': '2', 'summary': text,
        'summary_claim_ids': ['amount'], 'claims': [{'claim_id': 'amount', 'type': 'fact', 'text': text,
            'entity': '贵州茅台', 'entity_id': record['entity_id'], 'metric': label,
            'period_start': record['period_start'], 'period_end': record['period_end'],
            'currency': 'CNY', 'value': 100, 'unit': '元', 'data_id': record['data_id']}],
        'key_findings': [{'type': 'fact', 'text': text, 'claim_ids': ['amount']}],
        'comparison': {'headers': ['指标', '2024年'], 'rows': [[label,
            {'value': 100, 'unit': '元', 'claim_id': 'amount'}]]}}, '虚构数字核验')
    return record, report


@pytest.mark.parametrize('name_key', ['entity_name', 'name'])
def test_supplier_name_keys_bind_exact_entity_label_without_changing_id(env, name_key):
    _, report = fixture_record(env, name_key=name_key)
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert verified['all_checks_passed'], verified['problems']


@pytest.mark.parametrize('mutation', ['claim_name', 'unknown_alias', 'id_as_name', 'claim_id',
                                     'summary', 'row', 'column'])
def test_bound_supplier_name_does_not_accept_other_entity_or_invented_alias(env, mutation):
    _, report = fixture_record(env)
    if mutation == 'claim_name':
        report['claims'][0]['entity'] = '五粮液'
    elif mutation == 'unknown_alias':
        report['claims'][0]['entity'] = '贵州茅台股份有限公司'  # No such alias was registered.
    elif mutation == 'id_as_name':
        report['claims'][0]['entity'] = 'cn:600519.SH'
    elif mutation == 'claim_id':
        report['claims'][0]['entity_id'] = 'cn:000858.SZ'
    elif mutation == 'summary':
        report['summary'] = '五粮液2024年营业收入100元。'
    elif mutation == 'row':
        report['comparison']['rows'][0][0] = '五粮液营业收入'
    else:
        report['comparison']['headers'][1] = '五粮液2024年'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert not verified['all_checks_passed']
    assert any('实体' in problem['reason'] or 'entity' in problem['reason'] for problem in verified['problems'])


def test_operating_cash_flow_metric_prefix_is_not_invented_entity(env):
    _, report = fixture_record(env, metric='operating_cash_flow')
    report['summary'] = '2024年度经营活动现金流净额100元。'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert verified['all_checks_passed'], verified['problems']


def test_decimal_digits_cannot_be_interpreted_as_year_and_entity_prefix(env):
    record, _ = fixture_record(env)
    second = store_financial_records(env.db_path, 'Jentityrecord', [{
        **record, 'value': '115.71195129479079', 'value_text': '115.71195129479079', 'period_start': '2023-01-01',
        'period_end': '2023-12-31'}])[0]
    ctx = ToolContext(env.db_path, 'Jentityrecord', [], 10)
    calculated = run_tool(ctx, 'calculate', json.dumps({'expression': '(current - previous) / previous * 100',
        'inputs': {'current': {'data_id': second['data_id']}, 'previous': {'data_id': record['data_id']}}}))
    assert calculated['ok']
    text = f"营业收入同比变化率{calculated['result']}（单位为百分数）。"
    report = normalize_report({'schema_version': '2', 'summary': '展示真实计算结果。',
        'claims': [{'claim_id': 'growth', 'type': 'calculation', 'text': text,
                   'value': calculated['result'], 'unit': calculated['unit'], 'calc_id': calculated['calc_id']}],
        'key_findings': [{'type': 'calculation', 'text': text, 'claim_ids': ['growth'],
                         'calc_id': calculated['calc_id'], 'result_value': calculated['result'],
                         'result_unit': calculated['unit']}],
        'comparison': {'headers': ['指标', '同比变化率'], 'rows': [['营业收入', {
            'value': calculated['result'], 'unit': calculated['unit'], 'claim_id': 'growth'}]],
            'notes': [f"原始输出{calculated['result']}，单位为空字符串，含义为百分数。"]},
        'field_claim_ids': {'comparison.notes[1]': ['growth']}}, '虚构计算核验')
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert verified['all_checks_passed'], verified['problems']


def test_independent_review_receives_real_domestic_entity_name(env):
    record, report = fixture_record(env)
    messages = build_review_messages(env.db_path, 'Jentityrecord', report)
    payload = json.loads(messages[1]['content'])
    assert 'entity_name' in json.dumps(payload, ensure_ascii=False)
    assert record['entity_name'] in messages[1]['content']


def test_unbound_numeric_title_is_not_hidden_by_entity_contract_fix(env):
    _, report = fixture_record(env)
    report['comparison']['title'] = '贵州茅台2024与2023年度比较'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert not verified['all_checks_passed']
    assert {problem['where'] for problem in verified['problems']} == {'comparison.title'}
    corrected = copy.deepcopy(report)
    corrected['comparison']['title'] = '年度财务比较'
    assert verify_report(env.db_path, 'Jentityrecord', [], corrected)['all_checks_passed']
