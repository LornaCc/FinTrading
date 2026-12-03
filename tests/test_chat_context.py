"""Context selection regressions using stored turns and scripted model responses."""
import json

import pytest

from app.assistant.chat_context import GENERAL, QUOTE, select_tools
from app.assistant.prompts import turn_policy
from app.conversation_memory import clear_memory, recall_history
from app.db import db_conn
from app.investor_profile import confirm_profile
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import RegistryDouble, answer, result, run, turn


class CaptureTools(FakeAdapter):
    def __init__(self, script):
        super().__init__(script)
        self.tool_names = []

    def chat(self, messages, tools, timeout, deadline=None):
        self.tool_names.append({tool['function']['name'] for tool in tools or []})
        return super().chat(messages, tools, timeout, deadline)


def first_context_event(env, item):
    with db_conn(env.db_path) as conn:
        row = conn.execute("SELECT detail_json FROM events WHERE job_id=? AND name='chat_context_selected'",
                           (item['job_id'],)).fetchone()
    return json.loads(row['detail_json'])


def test_standalone_quote_omits_old_history_and_enforces_the_advertised_tools(env):
    cid, old = turn(env, '请解释旧话题的边界条件旧记录987')
    run(env, old, FakeAdapter([answer('这是旧记录987的解释。')]))
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, {'max_loss_percent': 0})
    _, item = turn(env, '帮我查一下茅台的最新股价', cid)
    adapter = CaptureTools([
        tool_call_response('other', 'read_portfolio_account', {}),
        tool_call_response('quote', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('已取得茅台行情快照。'),
    ])
    run(env, item, adapter, registry=RegistryDouble(web=True))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and len(message['payload']['quotes']) == 1
    assert all(names == {'search_instruments', 'get_quote'} for names in adapter.tool_names)
    messages = adapter.calls[0]['messages']
    assert messages[1:] == [{'role': 'user', 'content': '帮我查一下茅台的最新股价'}]
    assert '旧记录987' not in messages[0]['content'] and '"no_loss": true' in messages[0]['content']
    denial = json.loads(adapter.calls[1]['messages'][-1]['content'])
    assert denial['error']['code'] == 'tool_out_of_scope'
    context = first_context_event(env, item)
    assert context['route'] == QUOTE and context['history_turns'] == 0 and context['tool_schemas'] == 2


@pytest.mark.parametrize('question, expected', [
    ('英伟达今天怎么样', QUOTE),
    ('NVDA.NASDAQ现价', QUOTE),
    ('华夏成长（000001）的最新净值', QUOTE),
    ('黄金ETF报价', GENERAL),
    ('今天股价', GENERAL),
    ('昨天英伟达股价', GENERAL),
    ('英伟达和微软的股价', GENERAL),
    ('上次那只基金的最新报价', GENERAL),
    ('创新药板块今天表现如何', GENERAL),
    ('英伟达今天怎么样，为什么跌', GENERAL),
    ('帮我对比英伟达和微软的股价', GENERAL),
    ('别查英伟达股价', GENERAL),
    ('怎么查询英伟达的股价', GENERAL),
    ('黄金ETF现在应该加仓吗', GENERAL),
])
def test_quote_routing_requires_an_independent_single_instrument_request(question, expected):
    schemas = [{'function': {'name': name}} for name in ('search_instruments', 'get_quote', 'search_news')]
    mode, _ = select_tools(question, turn_policy(question), {}, [], schemas)
    assert mode == expected


def test_price_reason_followup_keeps_the_previous_pair_and_opens_news_tools(env):
    cid, unrelated = turn(env, '沪深300指数怎么构成')
    run(env, unrelated, FakeAdapter([answer('这是无关话题的归纳。')]))
    _, quote = turn(env, '茅台今天怎么样', cid)
    run(env, quote, FakeAdapter([
        tool_call_response('price', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('这是茅台的报价快照。'),
    ]))
    _, item = turn(env, '那它今天为什么跌？', cid)
    adapter = CaptureTools([answer('要查同一时段的公开新闻才能进一步解释。')])
    run(env, item, adapter, registry=RegistryDouble(web=True))
    job, _ = result(env, item['job_id'])
    assert job['status'] == 'succeeded'
    history = adapter.calls[0]['messages'][1:]
    assert [message['role'] for message in history] == ['user', 'assistant', 'user']
    assert history[0]['content'] == '茅台今天怎么样' and history[-1]['content'] == '那它今天为什么跌？'
    assert 'cn:stock:600519.SH' in history[1]['content'] and '2026-10-14T14:40:00+08:00' in history[1]['content']
    assert '"change_percent"' in history[1]['content']
    assert {'get_quote', 'search_news', 'acquire_source', 'read_source'} <= adapter.tool_names[0]
    assert 'refresh_portfolio_review' not in adapter.tool_names[0]
    assert first_context_event(env, item)['history_scope'] == 'active_topic'


def test_explicit_next_turn_instruction_keeps_wider_context_for_a_new_quote(env):
    instruction = '下一条查询请用两句回答，并注明是否是盘后行情。'
    cid, old = turn(env, instruction)
    run(env, old, FakeAdapter([answer('好的。')]))
    _, item = turn(env, '英伟达今天怎么样', cid)
    adapter = CaptureTools([answer('先核对行情时间。')])
    run(env, item, adapter, registry=RegistryDouble(web=True))
    assert first_context_event(env, item)['route'] == GENERAL
    assert any(message['content'] == instruction for message in adapter.calls[0]['messages'])
    assert 'search_news' in adapter.tool_names[0]


def test_old_topic_turns_roll_up_with_a_watermark_and_remain_readable_by_id(env):
    original = '请核对茅台的初始条件，' + '需要回查当时的资料和口径。' * 18
    cid, first = turn(env, original)
    run(env, first, FakeAdapter([
        tool_call_response('quote', 'get_quote', {'instrument_id': 'cn:stock:600519.SH'}),
        answer('谨记初始口径，并已获取当时行情。'),
    ]))
    for step in range(6):
        _, old = turn(env, f'继续核对茅台的口径细节第{step}项', cid)
        run(env, old, FakeAdapter([answer('按这次问题继续梳理。')]))

    _, follow = turn(env, '继续', cid)
    adapter = FakeAdapter([answer('继续沿用本话题的条件。')])
    run(env, follow, adapter)
    _, message = result(env, follow['job_id'])
    summary = message['payload']['topic_context_summary']
    assert summary['covered_turns'] == 3
    assert original not in json.dumps(adapter.calls[0]['messages'], ensure_ascii=False)
    assert summary['user_requests'][0]['message_id'] == first['user_message_id']
    assert summary['user_requests'][0]['truncated']
    assert summary['quote_checks'] == [{'instrument_id': 'cn:stock:600519.SH',
                                       'as_of': '2026-10-14T14:40:00+08:00',
                                       'message_id': first['message_id']}]

    _, next_item = turn(env, '继续', cid)
    adapter = FakeAdapter([
        tool_call_response('recall', 'recall_conversation', {'message_id': first['user_message_id']}),
        answer('已复查最初的原话。'),
    ])
    run(env, next_item, adapter)
    _, message = result(env, next_item['job_id'])
    updated = message['payload']['topic_context_summary']
    assert updated['covered_turns'] == summary['covered_turns'] + 1
    assert updated['through_user_message_id'] > summary['through_user_message_id']
    result_message = json.loads(adapter.calls[1]['messages'][-1]['content'])
    assert result_message['method'] == 'message_id' and result_message['results'][0]['content'] == original

    other_cid, other = turn(env, '请复查上一条', None)
    with db_conn(env.db_path) as conn:
        assert not recall_history(conn, other_cid, None, other['user_message_id'],
                                  message_id=first['user_message_id'])['results']
        clear_memory(conn, cid)
    _, cleared = turn(env, '继续', cid)
    adapter = FakeAdapter([
        tool_call_response('recall', 'recall_conversation', {'message_id': first['user_message_id']}),
        answer('从本条消息开始。'),
    ])
    run(env, cleared, adapter)
    assert not json.loads(adapter.calls[1]['messages'][-1]['content'])['results']
    assert result(env, cleared['job_id'])[1]['payload'].get('topic_context_summary') is None
    assert '同话题较早记录' not in adapter.calls[0]['messages'][0]['content']
