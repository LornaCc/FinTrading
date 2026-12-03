"""聊天状态、跨轮历史及可信卡片；模型和数据来源均为测试替身。"""
import json
import time
from dataclasses import replace

import pytest

from app.assistant import run_conversation_job
from app.conversations import create_conversation, create_turn
from app.db import db_conn
from app.ingestion.ingest import ingest_upload
from app.model.adapter import ModelError, ModelResponse
from app.providers import ProviderError
from app.schemas import ConversationMessageRequest
from fake_adapter import FakeAdapter, tool_call_response


class RegistryDouble:
    def __init__(self, cn=False, us=False, web=False):
        self.cn, self.us, self.web = cn, us, web

    def capabilities(self):
        return [{'provider': 'test_double', 'available': self.cn or self.us or self.web,
                 'markets': ['CN'] if self.cn else ['US'] if self.us else [],
                 'tools': (['search_filings'] if self.cn else ['get_financial_metrics'] if self.us else [])
                          + (['search_web', 'search_news'] if self.web else [])}]

    def has_capability(self, name):
        return self.web and name in {'search_web', 'search_news'}


class MarketDouble:
    def __init__(self, ambiguous=False, failure=False, as_of='2026-10-14T14:40:00+08:00', fund=False):
        self.ambiguous, self.failure, self.as_of, self.fund = ambiguous, failure, as_of, fund
        self.calls = []

    def capability(self):
        return {'provider': 'market_test_double', 'available': True, 'tools': ['search_instruments', 'get_quote']}

    def search_instruments(self, query, asset_type=None, limit=5):
        self.calls.append(('search', query))
        matches = [{'instrument_id': 'cn:stock:600519.SH', 'name': '测试公司', 'asset_type': 'stock'}]
        if self.ambiguous:
            matches.append({'instrument_id': 'cn:index:000001.SH', 'name': '测试指数', 'asset_type': 'index'})
        return {'ok': True, 'matches': matches, 'requires_clarification': self.ambiguous}

    def get_quote(self, instrument_id):
        self.calls.append(('quote', instrument_id))
        if self.failure:
            raise ProviderError('provider_unavailable', '测试来源暂不可用')
        return {'ok': True, 'quote': {'instrument_id': instrument_id, 'name': '测试公司', 'code': '600519',
            'asset_type': 'fund' if self.fund else 'stock', 'kind': 'disclosed_nav' if self.fund else 'price',
            'value': 1.23 if self.fund else 100, 'unit': 'CNY', 'change': None, 'change_percent': None,
            'as_of': self.as_of, 'fetched_at': '2026-10-14T06:40:00Z', 'source_name': '测试公开来源',
            'source_url': 'https://example.com/quote', 'freshness_note': '测试替身，不代表真实行情'}}


def answer(reply, **extra):
    return ModelResponse({'role': 'assistant', 'content': json.dumps({'reply': reply, **extra}, ensure_ascii=False),
                          'reasoning_content': 'PRIVATE_REASONING_MUST_NOT_SAVE'}, 'stop',
                         {'prompt_tokens': 10, 'completion_tokens': 5})


def turn(env, content, conversation_id=None, source_ids=None):
    conversation_id = conversation_id or create_conversation(env)['conversation']['id']
    result = create_turn(env, conversation_id, ConversationMessageRequest(content=content, source_ids=source_ids))
    return conversation_id, result


def result(env, job_id):
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
        message = dict(conn.execute("SELECT * FROM conversation_messages WHERE job_id=? AND role='assistant'", (job_id,)).fetchone())
    message['payload'] = json.loads(message['payload_json'])
    return job, message


def run(env, item, adapter, market=None, registry=None):
    run_conversation_job(item['job_id'], env, adapter, market or MarketDouble(), registry or RegistryDouble())


def test_short_followups_use_completed_history_once_and_survive_refresh(env):
    cid, first = turn(env, '我希望稳一点')
    run(env, first, FakeAdapter([answer('这笔钱大概多久不会用？', suggestions=['半年', '三年'])]))
    _, second = turn(env, '半年', cid)
    adapter = FakeAdapter([answer('期限只有半年，还需确认资金用途和能承受的亏损。')])
    run(env, second, adapter)
    messages = adapter.calls[0]['messages']
    assert [message['content'] for message in messages if message['role'] == 'user'] == ['我希望稳一点', '半年']
    # A useful clarification remains in history; missing conditions no longer
    # replace it with a fixed questionnaire. Orders are checked independently.
    assert sum('这笔钱大概多久不会用？' in message['content'] for message in messages) == 1
    assert all('先确认资金用途和投资期限' not in message['content'] for message in messages)
    assert 'Asia/Shanghai' in messages[0]['content'] and '投资期限' in messages[0]['content']
    job, message = result(env, second['job_id'])
    assert job['status'] == 'succeeded' and '半年' in message['content']


def test_history_isolated_between_conversations_and_ignores_failed_assistant(env):
    cid, first = turn(env, '不应跨会话读取的秘密问句')
    run(env, first, FakeAdapter([answer('不应跨会话读取的秘密回复')]))
    _, failed = turn(env, '失败的模型请求', cid)
    run(env, failed, FakeAdapter([ModelError('SECRET_API_ERROR_BODY')]))
    _, next_item = turn(env, '为什么', cid)
    adapter = FakeAdapter([answer('我会结合先前已完成的内容继续核查。')])
    run(env, next_item, adapter)
    assert all('模型服务调用失败' not in message['content'] for message in adapter.calls[0]['messages'])
    other, independent = turn(env, '半年')
    isolated = FakeAdapter([answer('这笔钱的用途是什么？')])
    run(env, independent, isolated)
    assert other != cid and '不应跨会话读取的秘密' not in json.dumps(isolated.calls[0]['messages'], ensure_ascii=False)


def test_trusted_quotes_ignore_model_self_reported_cards_and_record_usage(env):
    _, item = turn(env, '测试公司今天怎么样')
    adapter = FakeAdapter([tool_call_response('t1', 'search_instruments', {'query': '测试公司'}),
        tool_call_response('t2', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('已取得报价；涨跌原因仍需更多可核查证据。', quotes=[{'value': 999999}], research_jobs=[{'job_id': 'Jfake'}])])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['model_calls'] == 3
    assert job['prompt_tokens'] == 30 and job['completion_tokens'] == 15 and job['tool_steps'] == 2
    assert message['payload']['quotes'][0]['value'] == 100 and message['payload']['research_jobs'] == []
    with db_conn(env.db_path) as conn:
        events = ''.join(row['detail_json'] or '' for row in conn.execute('SELECT detail_json FROM events WHERE job_id=?', (item['job_id'],)))
    assert 'PRIVATE_REASONING_MUST_NOT_SAVE' not in events + message['content'] + message['payload_json']


def test_quote_history_keeps_instrument_and_timestamp_for_why_followup(env):
    cid, first = turn(env, '测试公司行情')
    run(env, first, FakeAdapter([tool_call_response('q', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}), answer('已取得该公司行情。')]))
    _, follow = turn(env, '为什么', cid)
    adapter = FakeAdapter([answer('先核查新闻，不能只凭价格猜测原因。')])
    run(env, follow, adapter)
    history = '\n'.join(message['content'] for message in adapter.calls[0]['messages'])
    assert 'cn:stock:600519.SH' in history and '2026-10-14T14:40:00+08:00' in history


@pytest.mark.parametrize('fund,as_of', [(False, None), (True, '2026-10-13')])
def test_unknown_quote_time_and_fund_nav_are_visible(env, fund, as_of):
    _, item = turn(env, '查询行情')
    iid = 'cn:fund:000001.OF' if fund else 'cn:stock:600519.SH'
    run(env, item, FakeAdapter([tool_call_response('q', 'get_quote', {'instrument_id': iid}), answer('已查询。')]),
        MarketDouble(fund=fund, as_of=as_of))
    _, message = result(env, item['job_id'])
    quote = message['payload']['quotes'][0]
    assert quote['as_of'] == as_of
    assert ('不是盘中报价' if fund else '时刻未知') in quote['freshness_note']


def test_ambiguous_symbol_cannot_be_silently_picked_in_same_round(env):
    _, item = turn(env, '000001')
    market = MarketDouble(ambiguous=True)
    adapter = FakeAdapter([tool_call_response('a', 'search_instruments', {'query': '000001'}),
        tool_call_response('b', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('这个代码对应多个候选，请确认是股票还是指数。')])
    run(env, item, adapter, market)
    assert len(market.calls) == 1
    assert result(env, item['job_id'])[1]['payload']['quotes'] == []
    last_tool = next(message for message in reversed(adapter.calls[-1]['messages']) if message['role'] == 'tool')
    assert json.loads(last_tool['content'])['error']['code'] == 'needs_clarification'


def test_provider_failure_does_not_create_quote_and_model_disconnect_is_failed(env):
    cid, item = turn(env, '查询报价')
    adapter = FakeAdapter([tool_call_response('q', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}), answer('数据来源暂不可用，当前不能给出价格。')])
    run(env, item, adapter, MarketDouble(failure=True))
    assert result(env, item['job_id'])[1]['payload']['quotes'] == []
    _, disconnected = turn(env, '重试', cid)
    run(env, disconnected, FakeAdapter([ModelError('SECRET_PROVIDER_RESPONSE')]))
    job, message = result(env, disconnected['job_id'])
    assert job['status'] == 'failed' and '未完成分析' in message['content'] and 'SECRET_PROVIDER_RESPONSE' not in message['content']


def test_cancel_during_model_call_discards_late_reply(env):
    _, item = turn(env, '查询行情')
    def cancelled(messages):
        with db_conn(env.db_path) as conn:
            conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (item['job_id'],))
        return answer('迟到回复不应提交')
    run(env, item, FakeAdapter([cancelled]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'cancelled' and '迟到回复' not in message['content']


def test_timeout_during_model_call_does_not_report_success(env):
    _, item = turn(env, '查询行情')
    def late(messages):
        time.sleep(0.03)
        return answer('迟到回复不应提交')
    run(replace(env, total_timeout=0.01), item, FakeAdapter([late]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'timed_out' and '迟到回复' not in message['content']


def test_duplicate_execution_is_atomically_ignored(env):
    _, item = turn(env, '半年')
    adapter = FakeAdapter([answer('半年期限较短，需要了解资金用途。')])
    run(env, item, adapter)
    run(env, item, FakeAdapter([AssertionError('重复执行不应调用模型')]))
    assert result(env, item['job_id'])[0]['model_calls'] == 1


def test_tool_budget_eight_forces_final_call_without_tools(env):
    _, item = turn(env, '多次查询')
    calls = [{'id': f'q{i}', 'type': 'function', 'function': {'name': 'get_quote',
             'arguments': json.dumps({'instrument_id': 'cn:stock:600519.SH'})}} for i in range(9)]
    adapter = FakeAdapter([ModelResponse({'role': 'assistant', 'content': None, 'tool_calls': calls}, 'tool_calls'), answer('工具预算已到，尚未确定原因。')])
    market = MarketDouble()
    run(env, item, adapter, market)
    job, _ = result(env, item['job_id'])
    assert job['tool_steps'] == 8 and len(market.calls) == 8 and adapter.calls[-1]['tools'] is False


def test_research_start_checks_actual_market_capability_and_missing_provider(env, monkeypatch):
    from app.assistant import tools
    started = []
    monkeypatch.setattr(tools, 'start_job_thread', lambda jid, settings: started.append((jid, settings.total_timeout)))
    cid, missing = turn(env, '比较茅台和五粮液财报')
    request = {'question': '比较茅台和五粮液2024财报', 'subjects': ['贵州茅台', '五粮液']}
    adapter = FakeAdapter([tool_call_response('r', 'start_financial_research', request), answer('目前缺少公告发现来源，可以补充财报材料。')])
    run(env, missing, adapter)
    assert started == [] and result(env, missing['job_id'])[1]['payload']['research_jobs'] == []
    _, capable = turn(env, '开始比较', cid)
    run(env, capable, FakeAdapter([tool_call_response('r', 'start_financial_research', request), answer('已开始核对两家公司财报。')]), registry=RegistryDouble(cn=True))
    job, message = result(env, capable['job_id'])
    assert job['status'] == 'succeeded' and len(started) == 1 and started[0][1] == env.total_timeout
    child = message['payload']['research_jobs'][0]
    assert child['job_id'] == started[0][0] and child['mode'] == 'research'


def test_material_research_inherits_selected_sources_without_claiming_cn_api(env, monkeypatch):
    from app.assistant import tools
    monkeypatch.setattr(tools, 'start_job_thread', lambda *args: None)
    sid = ingest_upload(env.db_path, 'report.txt', '公司收入利润报告'.encode(), max_bytes=10000)['source_id']
    _, item = turn(env, '解释这份财报', source_ids=[sid])
    run(env, item, FakeAdapter([tool_call_response('r', 'start_financial_research', {'question': '解释公司收入利润变化', 'subjects': ['测试A股公司']}), answer('已开始分析所选材料。')]))
    _, message = result(env, item['job_id'])
    child = message['payload']['research_jobs'][0]
    with db_conn(env.db_path) as conn:
        row = conn.execute('SELECT mode,source_ids_json FROM jobs WHERE id=?', (child['job_id'],)).fetchone()
    assert row['mode'] == 'materials' and json.loads(row['source_ids_json']) == [sid]


def test_cancellation_after_research_link_stops_waiting_child(env, monkeypatch):
    from app.assistant import tools
    _, item = turn(env, '研究AAPL财报')
    def dispatched(child, settings):
        with db_conn(env.db_path) as conn:
            conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (item['job_id'],))
    monkeypatch.setattr(tools, 'start_job_thread', dispatched)
    run(env, item, FakeAdapter([tool_call_response('r', 'start_financial_research', {'question': '研究AAPL收入变化', 'subjects': ['AAPL']})]), registry=RegistryDouble(us=True))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'cancelled'
    with db_conn(env.db_path) as conn:
        child = conn.execute('SELECT status,cancel_requested FROM jobs WHERE id=?', (message['payload']['research_jobs'][0]['job_id'],)).fetchone()
    assert child['status'] == 'cancelled' and child['cancel_requested'] == 1


def test_plaintext_fallback_and_private_json_fields(env):
    cid, item = turn(env, '沪深300是什么')
    response = ModelResponse({'role': 'assistant', 'content': '它是一种股票指数。', 'reasoning_content': 'PRIVATE'}, 'stop')
    run(env, item, FakeAdapter([response]))
    assert result(env, item['job_id'])[1]['content'] == '它是一种股票指数。'
    _, second = turn(env, '为什么', cid)
    run(env, second, FakeAdapter([answer('需要结合当前问题解释。', reasoning_content='PRIVATE')]))
    assert 'PRIVATE' not in result(env, second['job_id'])[1]['payload_json']


def test_price_snapshot_usage_is_reused_for_chat(env):
    priced = replace(env, input_price_per_million=1, output_price_per_million=2, price_currency='CNY')
    _, item = turn(priced, '半年')
    run(priced, item, FakeAdapter([answer('先了解资金用途。')]))
    job, _ = result(priced, item['job_id'])
    assert job['estimated_cost'] == pytest.approx(0.00002) and job['cost_currency'] == 'CNY'


def test_linked_research_history_uses_actual_checks_status_and_report_limits(env, monkeypatch):
    from app.assistant import tools
    from app.agent.evidence_review import parse_review_response
    from app.agent.report import normalize_report
    monkeypatch.setattr(tools, 'start_job_thread', lambda *args: None)
    cid, first = turn(env, '研究AAPL收入')
    run(env, first, FakeAdapter([tool_call_response('r', 'start_financial_research',
        {'question': '核查AAPL收入变化', 'subjects': ['AAPL']}), answer('研究任务已启动。')]), registry=RegistryDouble(us=True))
    child = result(env, first['job_id'])[1]['payload']['research_jobs'][0]['job_id']
    review = parse_review_response(json.dumps({'checks': [
        {'finding_index': 1, 'status': 'insufficient', 'reason': '缺少成本数据'},
        {'finding_index': 2, 'status': 'contradicts', 'reason': '原文与断言不同'}]}), 3)
    report = normalize_report({'summary': '任务生成的研究摘要', 'missing': ['缺少成本原文'],
        'limitations': ['两家公司期间不同']}, '研究')
    report['semantic_review'] = review
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?",
            (json.dumps(report, ensure_ascii=False), json.dumps({'all_checks_passed': False, 'semantic_review': review}), child))
    _, follow = turn(env, '能依据它投资吗', cid)
    adapter = FakeAdapter([answer('还不能把仅部分支持的研究当成可靠投资依据。')])
    run(env, follow, adapter)
    history = next(message['content'] for message in adapter.calls[0]['messages'] if message['role'] == 'assistant')
    data = json.loads(history.split('[本会话关联研究的当前状态] ')[1])
    assert data[0]['all_checks_passed'] is False
    assert data[0]['semantic_review'] == {'status': 'partial', 'insufficient': 1, 'contradicts': 1, 'unreviewed': 1}
    assert data[0]['missing'] == ['缺少成本原文'] and data[0]['limitations'] == ['两家公司期间不同']


def test_news_discovery_can_acquire_and_read_source_within_chat_budget(env, monkeypatch):
    from app.agent import research_tools
    sid = ingest_upload(env.db_path, 'news.txt', '测试替身新闻：收入变化与产品交付有关。'.encode(), max_bytes=10000)['source_id']
    class SearchDouble(RegistryDouble):
        def search_web(self, query, limit=5, domains=None, cutoff_date=None):
            return {'ok': True, 'results': [{'url': 'https://example.com/news', 'provider': 'test_double',
                'title': '测试新闻', 'published_date': '2026-10-14'}]}
    monkeypatch.setattr(research_tools, 'ingest_url', lambda *a, **kw: {
        'source_id': sid, 'url': 'https://example.com/news', 'publish_date': None, 'status': 'ready'})
    _, item = turn(env, '为什么收入变化')
    adapter = FakeAdapter([tool_call_response('s', 'search_web', {'query': '测试公司产品'}),
        tool_call_response('a', 'acquire_source', {'url': 'https://example.com/news'}),
        tool_call_response('r', 'read_source', {'source_id': sid, 'context': 0}),
        answer('原文指出收入变化与产品交付有关；不能据此断言股价涨跌原因。')])
    run(env, item, adapter, registry=SearchDouble(web=True))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 3 and '产品交付' in message['content']
    tool_message = next(message for message in reversed(adapter.calls[-1]['messages']) if message['role'] == 'tool')
    assert json.loads(tool_message['content'])['chunks'][0]['text'].startswith('测试替身新闻')


def test_late_quote_is_not_collected_after_total_deadline(env):
    class LateMarket(MarketDouble):
        def get_quote(self, instrument_id):
            time.sleep(0.03)
            return super().get_quote(instrument_id)
    _, item = turn(env, '查询行情')
    run(replace(env, total_timeout=0.01), item, FakeAdapter([
        tool_call_response('q', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'})]), LateMarket())
    job, message = result(env, item['job_id'])
    assert job['status'] == 'timed_out' and message['payload']['quotes'] == []


def test_invalid_market_number_does_not_become_a_trusted_card(env):
    class InvalidMarket(MarketDouble):
        def get_quote(self, instrument_id):
            result = super().get_quote(instrument_id)
            result['quote']['value'] = float('nan')
            return result
    _, item = turn(env, '查询行情')
    adapter = FakeAdapter([tool_call_response('q', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
                           answer('这次未取得有效报价。')])
    run(env, item, adapter, InvalidMarket())
    assert result(env, item['job_id'])[1]['payload']['quotes'] == []
    tool_message = next(message for message in reversed(adapter.calls[-1]['messages']) if message['role'] == 'tool')
    assert json.loads(tool_message['content'])['error']['code'] == 'invalid_quote'


def test_explicit_fund_name_code_and_type_avoid_repeated_name_ambiguity(env):
    class FundNames(MarketDouble):
        def search_instruments(self, query, asset_type=None, limit=5):
            self.calls.append((query, asset_type))
            return {'ok': True, 'requires_clarification': True, 'matches': [
                {'instrument_id': 'cn:fund:000001.OF', 'code': '000001', 'name': '华夏成长混合', 'asset_type': 'fund'},
                {'instrument_id': 'cn:fund:000002.OF', 'code': '000002', 'name': '同名其他子产品', 'asset_type': 'fund'}]}
    _, item = turn(env, '请查询场外基金华夏成长混合（000001）的最新净值')
    market = FundNames(fund=True, as_of='2026-10-13')
    adapter = FakeAdapter([tool_call_response('s', 'search_instruments', {'query': '华夏成长混合'}),
        tool_call_response('q', 'get_quote', {'instrument_id': 'cn:fund:000001.OF'}), answer('已找到您指定代码的基金净值。')])
    run(env, item, adapter, market)
    assert market.calls[0] == ('000001', 'fund')
    assert result(env, item['job_id'])[1]['payload']['quotes'][0]['instrument_id'] == 'cn:fund:000001.OF'
    lookup = next(message for message in adapter.calls[1]['messages'] if message['role'] == 'tool')
    assert json.loads(lookup['content'])['requires_clarification'] is False


def test_three_asset_searches_are_not_all_rewritten_to_one_etf_code(env):
    _, item = turn(env, '查一下贵州茅台股票、沪深300指数和华泰柏瑞沪深300ETF（510300）的最新行情')
    market = MarketDouble()
    adapter = FakeAdapter([tool_call_response('s1', 'search_instruments', {'query': '贵州茅台', 'asset_type': 'stock'}),
        tool_call_response('s2', 'search_instruments', {'query': '沪深300', 'asset_type': 'index'}),
        tool_call_response('s3', 'search_instruments', {'query': '华泰柏瑞沪深300ETF', 'asset_type': 'etf'}),
        answer('已分别识别三种标的，继续核对各自行情。')])
    run(env, item, adapter, market)
    assert market.calls == [('search', '贵州茅台'), ('search', '沪深300'), ('search', '华泰柏瑞沪深300ETF')]


def test_specific_annual_report_cannot_bypass_research_via_chat_web_tools(env, monkeypatch):
    from app.assistant import tools
    launched = []
    monkeypatch.setattr(tools, 'start_job_thread', lambda jid, settings: launched.append(jid))
    class NoDirectSearch(RegistryDouble):
        def search_web(self, **kwargs):
            raise AssertionError('具体财报不应由聊天短循环查网页直接答')
    question = '请研究贵州茅台2025年年度报告摘要：查官方原文，比较2025与2024营业收入归母净利润解释变化'
    _, item = turn(env, question)
    adapter = FakeAdapter([tool_call_response('w', 'search_web', {'query': question}),
        tool_call_response('r', 'start_financial_research', {'question': question, 'subjects': ['贵州茅台']}),
        answer('已启动官方年报核查，结果将包含原文引用与计算。')])
    run(env, item, adapter, registry=NoDirectSearch(web=True))
    assert len(launched) == 1 and result(env, item['job_id'])[1]['payload']['research_jobs'][0]['job_id'] == launched[0]
    refused = next(message for message in adapter.calls[1]['messages'] if message['role'] == 'tool')
    assert json.loads(refused['content'])['error']['code'] == 'use_financial_research'


def test_unverified_financial_draft_is_not_committed_before_starting_research(env, monkeypatch):
    from app.assistant import tools
    monkeypatch.setattr(tools, 'start_job_thread', lambda *args: None)
    _, item = turn(env, '研究AAPL2025年报收入和净利润')
    adapter = FakeAdapter([answer('未经取证的草稿收入999999美元。'),
        tool_call_response('r', 'start_financial_research', {'question': '核查AAPL2025年报收入和净利润', 'subjects': ['AAPL']}),
        answer('财报研究已经启动，待核查完成后查看结论。')])
    run(env, item, adapter, registry=RegistryDouble(us=True))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and message['payload']['research_jobs']
    assert '999999' not in message['content'] and len(adapter.calls) == 3


@pytest.mark.parametrize('question', ['财报是什么', '什么是年度报告', '帮我看刚完成的报告结论', '请分析刚完成的年度报告结论'])
def test_concept_explanation_or_completed_report_review_does_not_force_new_research(env, question):
    _, item = turn(env, question)
    run(env, item, FakeAdapter([answer('这是概念解释或对已有结论的说明，仍需注意其来源与核验限制。')]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and message['payload']['research_jobs'] == [] and job['model_calls'] == 1


def test_risk_prompt_requires_cash_needs_and_no_fund_principal_guarantee(env):
    _, item = turn(env, '我这笔钱半年内可能用，想稳一点')
    adapter = FakeAdapter([answer('先确认这是否是应急现金，以及能承受多大亏损；暂不列产品推荐。')])
    run(env, item, adapter)
    system = adapter.calls[0]['messages'][0]['content']
    assert '货币、短债和同业存单基金，都不保证本金' in system and '信用风险/利率风险/赎回规则' in system
    assert '历史波动、特定年份回撤或具体产品表现需真实来源' in system


def test_default_market_and_registry_share_request_budget(env, monkeypatch):
    from app.assistant import runner
    from types import SimpleNamespace
    budget = object()
    registry = RegistryDouble()
    registry.sec = SimpleNamespace(http=SimpleNamespace(request_budget=budget))
    captured = []
    def market_factory(settings, **kwargs):
        captured.append(kwargs['request_budget'])
        return MarketDouble()
    monkeypatch.setattr(runner, 'DomesticMarketProvider', market_factory)
    _, item = turn(env, '沪深300是什么')
    run_conversation_job(item['job_id'], env, FakeAdapter([answer('先解释指数的含义。')]), registry=registry)
    assert captured == [budget] and result(env, item['job_id'])[0]['status'] == 'succeeded'


def test_chat_portfolio_refresh_uses_its_own_request_budget(env, monkeypatch):
    from app.assistant import runner
    from app.portfolio_store import latest_review, save_account
    from app.providers.http import RequestBudget
    from types import SimpleNamespace

    shared_budget = RequestBudget(30)
    registry = RegistryDouble()
    registry.sec = SimpleNamespace(http=SimpleNamespace(request_budget=shared_budget))
    monkeypatch.setattr(runner, 'DomesticMarketProvider', lambda *args, **kwargs: MarketDouble())
    with db_conn(env.db_path) as conn:
        account = save_account(conn, {'expected_revision': 0, 'cash_amount': '1000'})

    _, item = turn(env, '请刷新我的持仓分析')
    adapter = FakeAdapter([tool_call_response('p', 'refresh_portfolio_review',
        {'expected_revision': account['revision']}), answer('持仓已刷新。')])
    run_conversation_job(item['job_id'], env, adapter, registry=registry)

    assert result(env, item['job_id'])[0]['status'] == 'succeeded'
    with db_conn(env.db_path) as conn:
        assert latest_review(conn)['review']['data_requests_limit'] == 150
    assert shared_budget.maximum == 30 and shared_budget.used == 0


def test_same_conversation_can_read_full_report_and_insufficient_evidence(env, monkeypatch):
    from app.assistant import tools
    from app.agent.evidence_review import parse_review_response
    from app.agent.report import normalize_report
    from app.research_store import register_source
    monkeypatch.setattr(tools, 'start_job_thread', lambda *args: None)
    cid, first = turn(env, '研究AAPL2025年报收入')
    run(env, first, FakeAdapter([tool_call_response('r', 'start_financial_research',
        {'question': '研究AAPL2025年报收入', 'subjects': ['AAPL']}), answer('研究已启动。')]), registry=RegistryDouble(us=True))
    child = result(env, first['job_id'])[1]['payload']['research_jobs'][0]['job_id']
    sid = ingest_upload(env.db_path, '测试年报.txt', '测试替身年报：营业收入100，经营变化仍需更多原文。'.encode(), max_bytes=10000)['source_id']
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (child,))
        conn.execute('UPDATE chunks SET page=2 WHERE source_id=?', (sid,))
        chunk_id = conn.execute('SELECT id FROM chunks WHERE source_id=?', (sid,)).fetchone()['id']
    register_source(env.db_path, child, sid, requested_url='https://example.com/annual.pdf', publish_date='2026-04-01')
    report = normalize_report({'summary': '测试报告营业收入100。', 'key_findings': [{'type': 'fact', 'text': '营业收入100',
        'citations': [{'source_id': sid, 'chunk_id': chunk_id, 'page': 2, 'excerpt': '营业收入100'}]}],
        'comparison': {'table': {'headers': ['项目', '金额'], 'rows': [['收入', '100']]}},
        'missing': ['缺少成本原文'], 'limitations': ['未充分核查收入变化原因']}, '研究')
    review = parse_review_response(json.dumps({'checks': [{'finding_index': 1, 'status': 'insufficient', 'reason': '缺少经营原因证据'}]}), 1)
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?", (
            json.dumps(report, ensure_ascii=False), json.dumps({'all_checks_passed': False, 'semantic_review': review}), child))
    _, follow = turn(env, '这个收入和经营原因能作为投资依据吗', cid)
    adapter = FakeAdapter([tool_call_response('read', 'get_financial_research_result', {'job_id': child}),
        answer('研究已生成，但经营原因证据不足，不能直接当作可靠投资依据。')])
    run(env, follow, adapter)
    tool = next(message for message in adapter.calls[-1]['messages'] if message['role'] == 'tool')
    actual = json.loads(tool['content'])
    assert actual['completed'] and actual['report']['key_findings'][0]['text'] == '营业收入100'
    assert actual['report']['key_findings'][0]['citations'][0]['page'] == 2
    assert actual['sources'][0]['url'] == 'https://example.com/annual.pdf'
    assert actual['verification']['all_checks_passed'] is False
    assert actual['verification']['semantic_review']['totals']['insufficient'] == 1
    assert actual['report']['missing'] == ['缺少成本原文'] and len(tool['content']) <= 20000


def test_research_result_reader_rejects_other_conversation_even_with_known_job_id(env, monkeypatch):
    from app.assistant import tools
    monkeypatch.setattr(tools, 'start_job_thread', lambda *args: None)
    _, first = turn(env, '研究AAPL2025年报收入')
    run(env, first, FakeAdapter([tool_call_response('r', 'start_financial_research',
        {'question': '研究AAPL2025年报收入', 'subjects': ['AAPL']}), answer('研究已启动。')]), registry=RegistryDouble(us=True))
    child = result(env, first['job_id'])[1]['payload']['research_jobs'][0]['job_id']
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=? WHERE id=?", ('{"summary":"OTHER_CONVERSATION_PRIVATE_REPORT"}', child))
    _, other = turn(env, '读取这个任务的数字')
    adapter = FakeAdapter([tool_call_response('read', 'get_financial_research_result', {'job_id': child}), answer('只能读取本会话已关联的研究。')])
    run(env, other, adapter)
    tool = next(message for message in adapter.calls[-1]['messages'] if message['role'] == 'tool')
    assert json.loads(tool['content'])['error']['code'] == 'research_not_in_conversation'
    assert 'OTHER_CONVERSATION_PRIVATE_REPORT' not in tool['content']


def test_running_research_reader_returns_progress_without_report_or_new_task(env, monkeypatch):
    from app.assistant import tools
    launched = []
    monkeypatch.setattr(tools, 'start_job_thread', lambda jid, settings: launched.append(jid))
    cid, first = turn(env, '研究AAPL2025年报收入')
    run(env, first, FakeAdapter([tool_call_response('r', 'start_financial_research',
        {'question': '研究AAPL2025年报收入', 'subjects': ['AAPL']}), answer('研究已启动。')]), registry=RegistryDouble(us=True))
    child = launched[0]
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running',tool_steps=3,provider_requests=4,report_json=? WHERE id=?",
                     ('{"summary":"INCOMPLETE_REPORT_MUST_NOT_READ"}', child))
    _, follow = turn(env, '刚才研究到哪了', cid)
    adapter = FakeAdapter([tool_call_response('read', 'get_financial_research_result', {'job_id': child}),
        answer('研究仍在进行，已有问题范围保持固定；新范围需要另启研究。')])
    run(env, follow, adapter)
    tool = next(message for message in adapter.calls[-1]['messages'] if message['role'] == 'tool')
    actual = json.loads(tool['content'])
    assert actual['status'] == 'running' and not actual['completed'] and actual['progress']['tool_steps'] == 3
    assert 'report' not in actual and 'sources' not in actual and 'INCOMPLETE_REPORT' not in tool['content']
    assert launched == [child] and actual['scope_is_fixed'] is True


def test_chat_network_wait_is_short_but_child_research_keeps_its_budget(env, monkeypatch):
    from app.assistant import runner, tools
    original = replace(env, provider_timeout=30, provider_retries=3, total_timeout=900)
    captured, launched = [], []
    def registry_factory(settings, **kwargs):
        captured.append(settings)
        return RegistryDouble(us=True)
    def market_factory(settings, **kwargs):
        captured.append(settings)
        return MarketDouble()
    monkeypatch.setattr(runner, 'build_provider_registry', registry_factory)
    monkeypatch.setattr(runner, 'DomesticMarketProvider', market_factory)
    monkeypatch.setattr(tools, 'start_job_thread', lambda job_id, settings: launched.append(settings))
    _, item = turn(original, '研究AAPL2025年报收入')
    adapter = FakeAdapter([tool_call_response('r', 'start_financial_research',
        {'question': '核查AAPL2025年报收入', 'subjects': ['AAPL']}), answer('研究已开始，完成后查看证据。')])
    run_conversation_job(item['job_id'], original, adapter)
    assert result(original, item['job_id'])[0]['status'] == 'succeeded'
    assert len(captured) == 2 and all(s.provider_timeout == 5 and s.provider_retries == 1 for s in captured)
    assert launched == [original] and launched[0].total_timeout == 900 and launched[0].provider_timeout == 30


def test_report_followup_prefetches_full_result_and_shares_isolated_tool_budget(env):
    cid, first = turn(env, '继续跟进年度研究')
    run(env, first, FakeAdapter([answer('年度研究已启动。')]))
    report = {'summary': '已形成年度报告。', 'key_findings': [
        {'type': 'fact', 'text': '营业收入2025年为120，2024年为100。', 'result_value': 120, 'result_unit': '亿元'}],
        'comparison': {'headers': ['项目', '2025', '2024'], 'rows': [['营业收入', 120, 100]]},
        'missing': ['尚未取得解释产品销量变化的原文。'], 'limitations': ['变化原因证据不足。']}
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,subjects_json,period_start,period_end,report_json,verification_json,created_at)"
                     " VALUES ('Jboundreport','贵州茅台年度对比','research','succeeded','[]',?,'2024-01-01','2025-12-31',?,?,datetime('now'))",
                     (json.dumps(['贵州茅台']), json.dumps(report, ensure_ascii=False),
                      json.dumps({'all_checks_passed': True, 'semantic_review': {'status': 'completed', 'checks': [
                          {'finding_index': 1, 'status': 'supports', 'reason': '年度数字有证据'}]}})))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': 'Jboundreport'}]}), first['job_id']))
    _, unrelated = turn(env, '无关联研究的另一个会话')
    run(env, unrelated, FakeAdapter([answer('没有关联研究。')]))
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,report_json,created_at) VALUES"
                     " ('Jotherreport','OTHER_PRIVATE_REPORT','research','succeeded','[]','{}',datetime('now'))")
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': 'Jotherreport'}]}), unrelated['job_id']))
    _, follow = turn(env, '研究完成了吗？具体对比数字和经营原因、核验与投资依据？', cid)
    calls = [tool_call_response(f'q{i}', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'})
             .message['tool_calls'][0] for i in range(8)]
    adapter = FakeAdapter([ModelResponse({'role': 'assistant', 'content': None, 'tool_calls': calls}, 'tool_calls'),
                           answer('研究已完成，数字见真实报告；产品销量原因仍缺少原文。')])
    market = MarketDouble()
    run(env, follow, adapter, market)
    context = next(message['content'] for message in adapter.calls[0]['messages']
                   if message['role'] == 'user' and '以下是后端实际执行' in message['content'])
    fetched = json.loads(context.rsplit('\n', 1)[1])
    assert fetched['job_id'] == 'Jboundreport' and fetched['report']['comparison']['rows'][0] == ['营业收入', 120, 100]
    assert fetched['report']['missing'] == report['missing']
    assert fetched['scope']['period_end'] == '2025-12-31' and fetched['scope']['cutoff_date'] is None
    assert fetched['verification']['semantic_review']['totals']['supports'] == 1
    assert 'OTHER_PRIVATE_REPORT' not in context
    assert not any(message['role'] == 'tool' for message in adapter.calls[0]['messages'])
    job, _ = result(env, follow['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 8 and len(market.calls) == 7
    assert adapter.calls[-1]['tools'] is False
    with db_conn(env.db_path) as conn:
        event = conn.execute("SELECT detail_json FROM events WHERE job_id=? AND name='get_financial_research_result'"
                             " ORDER BY id DESC LIMIT 1", (follow['job_id'],)).fetchone()
    assert json.loads(event['detail_json'])['result']['job_id'] == 'Jboundreport'
    _, new_stock = turn(env, '查一下五粮液股票今天行情', cid)
    ordinary = FakeAdapter([answer('需要查询五粮液的最新行情。')])
    run(env, new_stock, ordinary)
    assert result(env, new_stock['job_id'])[0]['tool_steps'] == 0
    assert not any('以下是后端实际执行' in message['content'] for message in ordinary.calls[0]['messages'])


@pytest.mark.parametrize('content,expected', [
    ('自然长文。\n\n{"reply":"按结构回复。","suggestions":["继续核查"]}', '按结构回复。'),
    ('公式中的 {金额} 是参数，例如 {"value":100}，还需核对单位。',
     '公式中的 {金额} 是参数，例如 {"value":100}，还需核对单位。'),
    ('格式示例 {"reply":"这里只是内嵌示例"}', '格式示例 {"reply":"这里只是内嵌示例"}'),
    ('自然长文。\n\n{"reply":"不完整尾对象",', None),
])
def test_mixed_reply_extracts_only_complete_trailing_reply_object(env, content, expected):
    _, item = turn(env, '解释一下研究结果')
    adapter = FakeAdapter([ModelResponse({'role': 'assistant', 'content': content}, 'stop')])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    if expected is None:
        assert job['status'] == 'failed' and '不完整尾对象' not in message['content']
    else:
        assert job['status'] == 'succeeded' and message['content'] == expected
        if expected == '按结构回复。':
            assert message['payload']['suggestions'] == ['继续核查']
