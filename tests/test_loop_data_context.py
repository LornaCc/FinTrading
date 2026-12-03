from decimal import Decimal
"""Real runner loops with explicit TEST DOUBLE models and offline SDK tables.

These regressions verify software decisions and persisted evidence. They do not
call a real model or data vendor and do not establish financial accuracy.
"""
import json
from dataclasses import replace

from app.db import db_conn, utcnow_iso
from app.domestic_data import DomesticDataService
from app.verification_view import CURRENT_VERIFICATION_VERSION
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import answer, result, run, turn
from test_assistant_amounts import _report
from test_domestic_tools import registry
from test_session_orchestration import SectorDouble


class FundBackendDouble:
    """Fictional SDK rows, never network requests or user financial data."""
    def fetch(self, request, timeout):
        if request['operation'] == 'fund_profile':
            rows = [{'基金代码': '000001', '基金简称': '虚构测试基金', '基金类型': '混合型'}]
        else:
            assert request['operation'] == 'fund_nav'
            key = '单位净值' if request['indicator'] == '单位净值走势' else '累计净值'
            rows = [{'净值日期': '2026-10-15', key: '1.25' if key == '单位净值' else '1.50'}]
        return {'provider': 'akshare_eastmoney', 'rows': rows, 'adjust': 'none'}


def tool_result(messages, name):
    return next(json.loads(message['content']) for message in reversed(messages)
                if message['role'] == 'tool' and message.get('name') == name)


def seed_report(env):
    cid, initial = turn(env, '跟进虚构测试公司的年度研究')
    run(env, initial, FakeAdapter([answer('测试报告已关联。')]))
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,period_start,period_end,"
                     "created_at,report_json,verification_json) VALUES "
                     "('Jloopamount','测试替身年度报告','research','succeeded','[]','2024-01-01','2025-12-31',?,?,?)",
                     (utcnow_iso(), json.dumps(_report(), ensure_ascii=False),
                      json.dumps({'all_checks_passed': True, 'verification_version': CURRENT_VERIFICATION_VERSION})))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': 'Jloopamount'}]}), initial['job_id']))
    return cid


def test_chat_domestic_result_drives_next_calculation_and_persists_evidence(env):
    _, item = turn(env, '查看华夏成长混合基金的披露净值，再计算两份净值的金额')
    settings = replace(env, domestic_data_enabled=True)
    source = registry(DomesticDataService(settings, backend=FundBackendDouble()))
    chosen = {}

    def after_dataset(messages):
        fetched = tool_result(messages, 'get_domestic_dataset')
        assert fetched['ok'] and fetched['metadata']['snapshot_id']
        nav = next(record for record in fetched['records'] if record['metric'] == 'unit_nav')
        chosen.update(data_id=nav['data_id'], snapshot_id=fetched['metadata']['snapshot_id'])
        return tool_call_response('calculate-after-data', 'calculate', {
            'expression': 'nav * 2', 'inputs': {'nav': {'data_id': nav['data_id']}}})

    def after_calculation(messages):
        calculated = tool_result(messages, 'calculate')
        assert calculated['ok'] and Decimal(calculated['result']) == Decimal('2.5')
        assert calculated['input_evidence']['nav']['data_id'] == chosen['data_id']
        return answer('已取得披露净值及计算结果；净值所属日期不表示盘中报价。')

    model = FakeAdapter([tool_call_response('dataset-first', 'get_domestic_dataset', {
        'dataset': 'fund_nav', 'code': '000001'}), after_dataset, after_calculation])
    run(settings, item, model, registry=source)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 2 and job['model_calls'] == 3
    assert len(model.calls) == 3 and '披露净值' in message['content']
    with db_conn(env.db_path) as conn:
        record = json.loads(conn.execute('SELECT record_json FROM financial_records WHERE data_id=?',
                                         (chosen['data_id'],)).fetchone()[0])
        calc = conn.execute('SELECT result,input_evidence_json FROM calculations WHERE job_id=?',
                             (item['job_id'],)).fetchone()
        assert record['provider'] == 'akshare_eastmoney' and record['snapshot_id'] == chosen['snapshot_id']
        assert record['source_url'].startswith('https://fund.eastmoney.com/')
        assert float(calc['result']) == 2.5
        assert json.loads(calc['input_evidence_json'])['nav']['data_id'] == chosen['data_id']


def test_model_sector_call_and_report_prefetch_both_consume_tool_budget(env, monkeypatch):
    import app.assistant.runner as runner
    cid = seed_report(env)
    monkeypatch.setattr(runner, 'research_followup_target', lambda *args, **kwargs: 'Jloopamount')
    _, item = turn(env, '创新药今天整体表现怎么样', cid)

    def after_both(messages):
        text = '\n'.join(str(message.get('content') or '') for message in messages)
        assert 'get_sector_overview' in text and 'get_financial_research_result' in text
        assert 'Jloopamount' in text
        return answer('已查询本次板块快照，同时读取了关联研究的实际核验状态。')

    model = FakeAdapter([
        tool_call_response('sector', 'get_sector_overview', {'query': '创新药今天整体表现怎么样', 'market': 'CN'}),
        after_both,
    ])
    run(env, item, model, market=SectorDouble())
    job, _ = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 2 and job['model_calls'] == 2
    with db_conn(env.db_path) as conn:
        prefetched = [row['name'] for row in conn.execute(
            "SELECT name,detail_json FROM events WHERE job_id=? AND phase='tool' AND detail_json IS NOT NULL",
            (item['job_id'],)) if json.loads(row['detail_json']).get('prefetch')
            and 'result' in json.loads(row['detail_json'])]
    assert prefetched == ['get_financial_research_result']


def test_explicit_report_tool_result_enables_amount_repair_without_prefetch(env, monkeypatch):
    import app.assistant.runner as runner
    cid = seed_report(env)
    monkeypatch.setattr(runner, 'research_followup_target', lambda *args, **kwargs: None)
    _, item = turn(env, '看看关联报告的具体金额和经营原因', cid)
    corrected = '营业收入1709亿降至1688亿，减少约20.6亿元；归母净利润减少39.08亿元。经营原因仍缺少证据。'

    def after_report(messages):
        fetched = tool_result(messages, 'get_financial_research_result')
        assert fetched['ok'] and fetched['completed'] and fetched['job_id'] == 'Jloopamount'
        return answer('营业收入减少206亿元。')

    model = FakeAdapter([tool_call_response('read-report', 'get_financial_research_result', {'job_id': 'Jloopamount'}),
                         after_report, answer(corrected)])
    run(env, item, model)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1 and job['model_calls'] == 3
    assert message['content'] == corrected and model.calls[-1]['tools'] is False
    with db_conn(env.db_path) as conn:
        names = [row['name'] for row in conn.execute('SELECT name FROM events WHERE job_id=?', (item['job_id'],))]
    assert 'amount_consistency' in names and 'amount_corrected' in names
    assert 'amount_safe_fallback' not in names


def test_chat_financial_dataset_schema_and_execution_cannot_bypass_research(env, monkeypatch):
    import app.assistant.tools as tools
    from app.agent.tools import ToolContext, get_tool_schemas
    from app.db import connect
    from test_domestic_tools import DomesticDouble

    _, item = turn(env, '请看看这家公司的收入情况')
    service = DomesticDouble()
    source = registry(service)
    ctx = ToolContext(env.db_path, item['job_id'], [], 10, settings=env, registry=source)
    schema = next(schema for schema in tools.tool_schemas(ctx, None)
                  if schema['function']['name'] == 'get_domestic_dataset')
    assert not {'income', 'balance', 'cashflow'} & set(schema['function']['parameters']['properties']['dataset']['enum'])
    research_schema = next(schema for schema in get_tool_schemas(ctx)
                           if schema['function']['name'] == 'get_domestic_dataset')
    assert {'income', 'balance', 'cashflow'} <= set(research_schema['function']['parameters']['properties']['dataset']['enum'])
    conn = connect(env.db_path)
    try:
        for dataset in ('income', 'balance', 'cashflow'):
            state = {'policy': {}, 'research_jobs': [], 'quotes': [], 'suggestions': []}
            blocked = tools.execute_tool(conn, ctx, None, 'get_domestic_dataset', json.dumps({
                'dataset': dataset, 'code': '600519'}), state, item['message_id'], lambda: None)
            assert blocked['error']['code'] == 'use_financial_research'
            assert state['policy']['requires_research']
            assert state['policy']['research_question'] == '请看看这家公司的收入情况'
        assert service.calls == []
    finally:
        conn.close()


def test_chat_unrecognized_financial_query_escalates_and_delegates_original_question(env, monkeypatch):
    import app.assistant.tools as tools
    from test_domestic_tools import DomesticDouble

    starts = []
    monkeypatch.setattr(tools, 'start_job_thread', lambda job_id, settings: starts.append(job_id))
    original = '帮我看看茅台的收入'
    _, item = turn(env, original)
    service = DomesticDouble()

    def after_denial(messages):
        denied = tool_result(messages, 'get_domestic_dataset')
        assert denied['error']['code'] == 'use_financial_research'
        return tool_call_response('delegate', 'start_financial_research', {
            'question': '模型擅改的范围不得采用', 'subjects': ['贵州茅台']})

    model = FakeAdapter([
        tool_call_response('forbidden-financial', 'get_domestic_dataset', {'dataset': 'income', 'code': '600519'}),
        after_denial, answer('已启动财务研究，将通过研究任务核验收入与来源。')])
    run(env, item, model, registry=registry(service))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and len(starts) == 1 and service.calls == []
    assert message['payload']['research_jobs'][0]['job_id'] == starts[0]
    with db_conn(env.db_path) as conn:
        child = conn.execute('SELECT question,period_start,period_end FROM jobs WHERE id=?', (starts[0],)).fetchone()
        assert child['question'] == original and child['period_start'] is None and child['period_end'] is None
