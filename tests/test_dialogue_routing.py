"""Offline routing regressions; model and market doubles never provide live data."""
import pytest

from app.assistant.orchestrator import prepare_turn
from app.db import db_conn
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import MarketDouble, answer, result, run, turn
from test_session_orchestration import SectorDouble


@pytest.mark.parametrize('question', [
    '你觉得我如果买的黄金ETF场内基金，成本控制在806/g现在，我应该补仓吗',
    '黄金ETF现在应该加仓吗',
    '我想把黄金ETF的成本摊低，现在怎么做',
    '黄金ETF现在摊成本合适吗',
    '黄金ETF还有救吗',
    '我买的机器人ETF跌了，现在要不要卖',
    '整个投资组合现在应该怎么配置',
    '我的持仓整体如何调整',
    'ETF是什么，如何运作',
    '黄金ETF和黄金基金有什么区别',
    '机器人ETF现在为什么下跌',
    '创新药板块现在投资价值如何',
    '机器人ETF如何运作',
    '整体如何',
    '总体怎么样',
])
def test_reply_without_model_tool_call_does_not_fetch_market_data(env, question):
    _, item = turn(env, question)
    market = SectorDouble()
    model = FakeAdapter([answer('先确认口径，再判断是否需要查询。')])
    run(env, item, model, market)
    job, _ = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 0
    assert market.calls == []


@pytest.mark.parametrize('question', [
    '创新药今天整体表现怎么样',
    '大A创新药板块今天总体如何',
    '机器人ETF今天怎么样',
    '半导体今天走势如何',
    '黄金ETF今天表现如何',
])
def test_clear_market_question_does_not_fetch_until_model_requests_it(env, question):
    _, item = turn(env, question)
    market = SectorDouble()

    def decide(messages):
        assert market.calls == []
        assert question in messages[-1]['content']
        return tool_call_response('sector', 'get_sector_overview', {'query': question, 'market': 'CN'})

    run(env, item, FakeAdapter([decide, answer('已查询主题表现。')]), market)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    assert market.calls[0] == ('sector', question, 'CN')
    assert message['payload']['orchestration']['next_action'] == 'model_decision'


def test_cost_and_top_up_discussion_does_not_run_theme_tool_before_model(env):
    cid, previous = turn(env, '黄金ETF今天怎么样')
    run(env, previous, FakeAdapter([answer('上一轮只讨论行情。')]), SectorDouble())
    question = '你觉得我如果买的黄金ETF场内基金，成本控制在806/g现在，我应该补仓吗'
    _, item = turn(env, question, cid)
    market = SectorDouble()
    adapter = FakeAdapter([answer('806元每克属于你提供的成本，需要先区分基金交易价格与黄金克价。')])
    run(env, item, adapter, market)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded'
    assert market.calls == [] and job['tool_steps'] == 0
    assert message['payload']['orchestration']['next_action'] == 'model_decision'
    assert message['payload']['investment_advice']['status'] == 'discussion'
    assert not message['payload'].get('sector_overviews')
    with db_conn(env.db_path) as conn:
        assert not conn.execute("SELECT 1 FROM events WHERE job_id=? AND name='get_sector_overview'", (item['job_id'],)).fetchone()


def test_investment_discussion_retains_model_selected_fact_tools(env):
    _, item = turn(env, '黄金ETF现在该补仓吗')
    market = MarketDouble()
    adapter = FakeAdapter([
        tool_call_response('lookup', 'search_instruments', {'query': '黄金ETF', 'asset_type': 'etf'}),
        answer('需要先确认具体基金；黄金克价与ETF每份交易价格不能直接相比。'),
    ])
    run(env, item, adapter, market)
    job, _ = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    assert market.calls == [('search', '黄金ETF')]


def test_short_market_followup_reuses_theme_but_explanation_does_not_prefetch(env):
    cid, first = turn(env, '创新药今天整体表现怎么样')
    run(env, first, FakeAdapter([answer('已查询板块快照。')]), SectorDouble())
    _, second = turn(env, '那现在呢', cid)
    market = SectorDouble()
    run(env, second, FakeAdapter([
        tool_call_response('sector-refresh', 'get_sector_overview', {'query': '创新药现在整体如何', 'market': 'CN'}),
        answer('已重新查询当前板块快照。'),
    ]), market)
    job, message = result(env, second['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    assert market.calls[0][0] == 'sector' and '创新药' in market.calls[0][1]
    assert message['payload']['orchestration']['resolved_followup'] is True
    _, third = turn(env, '为什么', cid)
    explanation_market = SectorDouble()
    run(env, third, FakeAdapter([answer('涨跌原因需要另找证据，快照本身不能说明原因。')]), explanation_market)
    assert explanation_market.calls == []


@pytest.mark.parametrize('new_question', ['特斯拉今天呢', '海天今天如何', '宁德时代今天怎么样'])
def test_new_instrument_question_never_prefetches_previous_stock(env, new_question):
    cid, first = turn(env, '茅台今天怎么样')
    run(env, first, FakeAdapter([
        tool_call_response('first', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('已获取本次茅台价格快照。'),
    ]))
    _, item = turn(env, new_question, cid)
    with db_conn(env.db_path) as conn:
        plan = prepare_turn(conn, cid, new_question, item['user_message_id'])
        assert not plan.public['resolved_followup']
        assert plan.public['effective_question'] == new_question
    market = MarketDouble()
    run(env, item, FakeAdapter([answer('我会先确认这次提到的标的和数据口径。')]), market)
    assert market.calls == []


def test_short_quote_followup_still_refreshes_current_instrument(env):
    cid, first = turn(env, '茅台今天怎么样')
    run(env, first, FakeAdapter([
        tool_call_response('first', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('已获取本次茅台价格快照。'),
    ]))
    _, item = turn(env, '那现在呢', cid)
    market = MarketDouble()
    run(env, item, FakeAdapter([
        tool_call_response('quote-refresh', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('已重新查询当前快照。'),
    ]), market)
    assert market.calls == [('quote', 'cn:stock:600519.SH')]


def test_negated_trade_request_can_query_quote_without_advice_route(env):
    _, item = turn(env, '我不想补仓，只想查黄金ETF（518880）的最新报价。')
    market = MarketDouble()

    def decide(messages):
        assert market.calls == []
        return tool_call_response('quote', 'get_quote', {'instrument_id': 'cn:etf:518880.SH'})

    run(env, item, FakeAdapter([decide, answer('报价及数据时间见行情卡。')]), market)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    assert market.calls == [('quote', 'cn:etf:518880.SH')]
    assert message['payload']['orchestration']['next_action'] == 'model_decision'
    assert 'investment_advice' not in message['payload']
