"""Conversation owner: resolve context, fetch information, preserve advice boundaries."""
import json

from fastapi.testclient import TestClient

from app.assistant.orchestrator import prepare_turn
from app.conversation_memory import read_memory
from app.db import db_conn
from app.main import app
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import MarketDouble, answer, result, run, turn


class SectorDouble(MarketDouble):
    def capability(self):
        return {'available': True, 'tools': ['search_instruments', 'get_quote', 'get_sector_overview']}

    def get_sector_overview(self, query, market='CN'):
        self.calls.append(('sector', query, market))
        quote = super().get_quote('cn:index:BK1106.EM')['quote']
        quote.update({'asset_type': 'index', 'kind': 'index_level', 'name': '测试创新药板块',
                      'code': 'BK1106', 'change_percent': -1.5})
        return {'ok': True, 'sector': {'id': 'innovative_drugs', 'name': 'A股创新药', 'market': 'CN',
                    'coverage_kind': 'provider_board_with_proxies', 'scope': '测试概念板块分类'},
                'quotes': [quote], 'proxies': [], 'breadth': None, 'leaders': [],
                'limitations': ['测试替身，不代表真实行情；未取得市场广度。']}


def test_market_slot_resumes_question_for_model_without_investor_profile(env):
    cid, first = turn(env, '创新药今天整体表现怎么样')
    run(env, first, FakeAdapter([answer('想看A股还是港股口径？')]))
    _, second = turn(env, 'A股', cid)
    market = SectorDouble()
    adapter = FakeAdapter([
        tool_call_response('sector', 'get_sector_overview', {'query': '创新药今天整体表现怎么样', 'market': 'CN'}),
        answer('先看A股创新药，已取得本次公开板块快照；这不是买入建议。'),
    ])
    run(env, second, adapter, market)
    job, message = result(env, second['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    assert market.calls[0][0] == 'sector' and '创新药' in market.calls[0][1] and market.calls[0][2] == 'CN'
    assert message['payload']['orchestration']['resolved_followup'] is True
    assert message['payload']['orchestration']['next_action'] == 'model_decision'
    assert message['payload']['quotes'][0]['code'] == 'BK1106'
    assert message['payload']['sector_overviews'][0]['breadth'] is None
    assert '资金用途' not in message['content'] and 'investment_advice' not in message['payload']
    assert '针对A股市场，创新药今天整体表现怎么样' in adapter.calls[0]['messages'][0]['content']
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT question FROM jobs WHERE id=?', (second['job_id'],)).fetchone()[0] == 'A股'
        assert read_memory(conn, cid)['last_instruments'][0]['instrument_id'] == 'cn:index:BK1106.EM'


def test_information_model_trade_or_code_demand_falls_back_to_actual_data(env):
    for proposed in ['可以买入这只ETF，配置50%。', '请提供具体标的代码，我才能查询。']:
        _, item = turn(env, '机器人ETF今天怎么样')
        run(env, item, FakeAdapter([
            tool_call_response('sector', 'get_sector_overview', {'query': '机器人ETF今天怎么样', 'market': 'CN'}),
            answer(proposed), answer(proposed),
        ]), SectorDouble())
        job, message = result(env, item['job_id'])
        assert job['status'] == 'succeeded'
        assert '100' in message['content'] and '测试创新药板块' in message['content']
        assert proposed not in message['content'] and '先确认资金用途' not in message['content']
        assert message['payload']['quotes'] and job['tool_steps'] == 1


def test_explicit_new_stock_switches_away_from_sector_without_prefetch(env):
    cid, first = turn(env, '创新药板块今天如何')
    run(env, first, FakeAdapter([answer('这轮板块数据已查到。')]), SectorDouble())
    _, second = turn(env, '茅台今天怎么样', cid)
    market = SectorDouble()
    run(env, second, FakeAdapter([tool_call_response('stock', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
                                 answer('已更新茅台行情。')]), market)
    job, message = result(env, second['job_id'])
    assert job['status'] == 'succeeded' and all(call[0] != 'sector' for call in market.calls)
    assert message['payload']['orchestration']['topic'] == '贵州茅台'
    assert 'sector_overviews' not in message['payload']
    with db_conn(env.db_path) as conn:
        memory = read_memory(conn, cid)
        assert memory['current_topic']['label'] == '贵州茅台'
        assert memory['last_instruments'][0]['instrument_id'] == 'cn:stock:600519.SH'


def test_clear_memory_keeps_ui_history_and_profile_but_excludes_old_model_context(env):
    with TestClient(app) as client:
        cid, first = turn(env, '创新药今天整体表现怎么样')
        run(env, first, FakeAdapter([answer('A股还是港股？')]))
        assert client.put(f'/api/conversations/{cid}/investor-profile',
                          json={'fields': {'max_loss_percent': 0}}).status_code == 200
        response = client.delete(f'/api/conversations/{cid}/memory')
        assert response.status_code == 200 and response.json()['memory']['current_topic'] is None
        assert response.json()['memory']['history_floor_message_id'] > 0
        assert client.get(f'/api/conversations/{cid}').json()['messages']
        assert client.get(f'/api/conversations/{cid}/investor-profile').json()['profile']['constraints']['no_loss']
        _, second = turn(env, '这是什么', cid)
        adapter = FakeAdapter([answer('你想了解哪个概念？')])
        run(env, second, adapter)
        assert [m['content'] for m in adapter.calls[0]['messages'] if m['role'] == 'user'] == ['这是什么']
        assert client.get('/api/conversations/absent/memory').status_code == 404
        assert client.delete('/api/conversations/absent/memory').status_code == 404
        _, pending = turn(env, '创新药整体呢', cid)
        assert client.delete(f'/api/conversations/{cid}/memory').status_code == 409


def test_orchestrator_uses_confirmed_market_preference_without_turning_lookup_into_advice(env):
    cid, first = turn(env, '以后默认看港股，回答简短一点')
    run(env, first, FakeAdapter([answer('好的，按你的要求。')]))
    _, item = turn(env, '创新药今天整体怎么样', cid)
    with db_conn(env.db_path) as conn:
        plan = prepare_turn(conn, cid, '创新药今天整体怎么样', item['user_message_id'])
        assert plan.public['market'] == '港股'
        assert plan.public['next_action'] == 'model_decision'
        assert plan.memory['preferences']['answer_length']['value'] == 'concise'


def test_model_cannot_present_historical_quote_as_current_without_fresh_data(env):
    cid, first = turn(env, '茅台今天怎么样')
    run(env, first, FakeAdapter([tool_call_response('q', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
                                answer('这是本次价格快照。')]))
    _, second = turn(env, '茅台今天怎么样，简短说一下', cid)
    market = MarketDouble()
    run(env, second, FakeAdapter([answer('今天收盘价是100元。')]), market)
    job, message = result(env, second['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 0
    assert market.calls == []
    assert message['payload']['orchestration']['next_action'] == 'model_decision'
    assert not message['payload']['quotes']
    assert message['payload']['answer_state']['delivery']['status'] == 'degraded'
    assert '尚未取得' in message['content'] and '100元' not in message['content']


def test_main_agent_can_recall_earlier_topic_outside_recent_window(env):
    cid, first = turn(env, '创新药今天整体表现怎么样')
    run(env, first, FakeAdapter([answer('之前讨论创新药主题行情，仍需要来源核查。')]))
    for _ in range(12):
        _, filler = turn(env, '嗯', cid)
        run(env, filler, FakeAdapter([answer('明白。')]))
    _, current = turn(env, '之前聊的创新药是什么', cid)
    adapter = FakeAdapter([tool_call_response('recall', 'recall_conversation', {'query': '创新药', 'limit': 4}),
                           answer('之前聊的是创新药主题的行情查询；历史内容不能当作当前报价。')])
    run(env, current, adapter)
    job, message = result(env, current['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1
    tool = next(item for item in adapter.calls[1]['messages'] if item['role'] == 'tool')
    recalled = json.loads(tool['content'])
    assert recalled['ok'] and recalled['scope']['conversation_id'] == cid
    assert recalled['results'] and all(item['message_id'] < current['user_message_id'] for item in recalled['results'])
    assert any('之前讨论创新药' in item['content'] for item in recalled['results'])
    assert not any('之前讨论创新药' in item['content'] for item in adapter.calls[0]['messages'][1:])
