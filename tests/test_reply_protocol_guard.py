"""Replay the captured failed response offline; test doubles never invoke a model."""
import json
import time
from dataclasses import replace

import pytest

from app.assistant import runner
from app.db import db_conn
from app.model.adapter import ModelResponse
from app.model.budget import ModelBudgetExceeded
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import MarketDouble, answer, result, run, turn


# Verbatim public response snapshot, not a synthesized successful answer:
# data/evaluations/kill-test-20261021-agent/research-dev-001/model-trace.jsonl
# model_response request_id=7, also saved as artifacts.json messages[id=2].
# Inline it so ordinary regression tests do not depend on ignored run artifacts.
SAVED_FAILURE = (
    '<｜｜DSML｜｜ calls>\n'
    '<｜｜DSML｜｜ invoke name="calculate">\n'
    '<｜｜DSML｜｜ parameter name="expression" string="true">'
    '(170899152276.34-147693604994.14)/100000000</｜｜DSML｜｜ parameter>\n'
    '</｜｜DSML｜｜ invoke>\n'
    '</｜｜DSML｜｜ calls>'
)


def raw_response(content):
    return ModelResponse({'role': 'assistant', 'content': content}, 'stop',
                         {'prompt_tokens': 10, 'completion_tokens': 5})


def eight_calls():
    return ModelResponse({'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': f'q{i}', 'type': 'function', 'function': {'name': 'get_quote',
         'arguments': json.dumps({'instrument_id': 'cn:stock:600519.SH'})}}
        for i in range(8)]}, 'tool_calls', {'prompt_tokens': 10, 'completion_tokens': 5})


@pytest.mark.parametrize('content', [
    SAVED_FAILURE,
    '已找到资料，正在计算。\n' + SAVED_FAILURE,
    json.dumps({'reply': SAVED_FAILURE, 'suggestions': []}, ensure_ascii=False),
    json.dumps({'reply': '已读取资料。' + SAVED_FAILURE}, ensure_ascii=True),
    json.dumps({'reply': '暂时缺少资料。', 'suggestions': [SAVED_FAILURE]}, ensure_ascii=True),
    '```xml\n<tool_call>{"name":"calculate"}</tool_call>\n```',
    '<function_calls><invoke name="calculate"></invoke></function_calls>',
    '<||DSML|| invoke name="calculate">',
    '尚未完成。\n</invoke>',
])
def test_protocol_is_rejected_before_it_can_become_a_readable_reply(content):
    with pytest.raises(runner.ReplyProtocolError, match='未完成'):
        runner._parse_reply(content)


@pytest.mark.parametrize('content', [
    '可以先核对年报中的单位，再用 calculate 计算差额。',
    '示例参数为 {"expression":"10-2"}，这不代表已执行计算。',
    'JSON 中的 tool_calls 是字段名称，普通正文可以解释其含义。',
])
def test_plain_explanations_and_inline_json_are_not_protocol(content):
    assert runner._parse_reply(content) == (content, [])


@pytest.mark.parametrize('draft', [SAVED_FAILURE, '已找到两年收入。\n' + SAVED_FAILURE,
                                  json.dumps({'reply': SAVED_FAILURE}, ensure_ascii=True)])
def test_saved_protocol_after_tool_budget_is_failed_without_repair_or_execution(env, draft):
    _, item = turn(env, '测试本轮查询预算')
    adapter = FakeAdapter([eight_calls(), raw_response(draft), AssertionError('禁止无预算修复')])
    market = MarketDouble()
    run(env, item, adapter, market)
    job, message = result(env, item['job_id'])
    assert job['status'] == message['payload']['status'] == 'failed'
    assert job['tool_steps'] == len(market.calls) == 8
    assert job['model_calls'] == len(adapter.calls) == 2
    assert adapter.calls[-1]['tools'] is False
    assert '预算已用尽' in message['content'] and '未完成' in message['content']
    assert 'DSML' not in message['content'] and '170899152276.34' not in message['content']
    with db_conn(env.db_path) as conn:
        names = [r['name'] for r in conn.execute('SELECT name FROM events WHERE job_id=?', (item['job_id'],))]
        calculations = conn.execute('SELECT COUNT(*) FROM calculations WHERE job_id=?', (item['job_id'],)).fetchone()[0]
    assert names.count('reply_protocol_rejected') == 1 and 'finished' not in names
    assert calculations == 0


def test_protocol_draft_with_remaining_budget_does_not_get_an_unaccounted_rewrite(env):
    _, item = turn(env, '解释这句话')
    adapter = FakeAdapter([raw_response(SAVED_FAILURE), AssertionError('禁止自动执行文本调用')])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'failed' and len(adapter.calls) == 1
    assert '未完成' in message['content'] and 'DSML' not in message['content']


@pytest.mark.parametrize('final', [raw_response(None), raw_response('{"reply":'),
                                  tool_call_response('late', 'calculate', {'expression': '10-2'})])
def test_exhausted_budget_rejects_missing_final_or_more_structured_calls(env, final):
    _, item = turn(env, '测试本轮查询预算')
    adapter = FakeAdapter([eight_calls(), final, AssertionError('禁止再次请求')])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'failed' and len(adapter.calls) == 2
    assert job['tool_steps'] == 8 and '未完成' in message['content']
    assert '预算已用尽' in message['content']


def test_final_submission_rechecks_rendered_reply(env, monkeypatch):
    _, item = turn(env, '解释这句话')
    # A later rendering/boundary layer must not bypass the final commit gate.
    monkeypatch.setattr(runner, '_apply_investor_boundary', lambda *a, **kw: (SAVED_FAILURE, [], None))
    run(env, item, FakeAdapter([answer('原始草稿是正常文本。')]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'failed' and 'DSML' not in message['content']


def test_model_budget_exhaustion_is_explicitly_incomplete_and_not_retried(env):
    _, item = turn(env, '解释这句话')
    adapter = FakeAdapter([ModelBudgetExceeded('SECRET_BUDGET_DETAIL'), AssertionError('禁止无预算重试')])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'failed' and len(adapter.calls) == 1
    assert '预算已用尽' in message['content'] and '未完成' in message['content']
    assert 'SECRET_BUDGET_DETAIL' not in message['content']


@pytest.mark.parametrize('terminal', ['cancelled', 'timed_out'])
def test_late_protocol_response_keeps_cancellation_and_timeout_precedence(env, terminal):
    _, item = turn(env, '解释这句话')

    def late(messages):
        if terminal == 'cancelled':
            with db_conn(env.db_path) as conn:
                conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (item['job_id'],))
        else:
            time.sleep(0.03)
        return raw_response(SAVED_FAILURE)

    settings = replace(env, total_timeout=0.01) if terminal == 'timed_out' else env
    run(settings, item, FakeAdapter([late]))
    job, message = result(env, item['job_id'])
    assert job['status'] == terminal and 'DSML' not in message['content']
