"""Actual chat executor with offline models; no vendor or investment claims."""
import json
import time

import pytest

from app.agent.tools import ToolContext
from app.assistant.amount_guard import build_amount_guard
from app.assistant.runner import _apply_investor_boundary
from app.db import connect, db_conn
from app.model.adapter import ModelError
from fake_adapter import FakeAdapter
from test_assistant import answer, result, run, turn
from test_assistant_amounts import _report
from test_session_orchestration import SectorDouble


QUESTION = '你觉得我如果买的黄金ETF场内基金，成本控制在806/g现在，我应该补仓吗'
USEFUL = ('先对齐成本口径：元/克和ETF每份成交价格不能直接比较。'
          '仅凭成本不能决定是否加仓，还要看新增敞口和这笔钱何时要用。'
          '806是金价页面的报价，还是券商持仓里的成本？')


def events(env, job_id):
    with db_conn(env.db_path) as conn:
        return [dict(row) for row in conn.execute(
            'SELECT name,detail_json FROM events WHERE job_id=? ORDER BY id', (job_id,))]


def test_normal_cost_discussion_keeps_explanation_without_unsupported_prefetch(env):
    _, item = turn(env, QUESTION)
    model, market = FakeAdapter([answer(USEFUL)]), SectorDouble()
    run(env, item, model, market)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and job['model_calls'] == 1
    assert message['content'] == USEFUL and market.calls == [] and job['tool_steps'] == 0
    assert '尚未核实可用现金' not in message['content']
    assert message['payload']['orchestration']['next_action'] == 'model_decision'
    assert message['payload']['investment_advice']['status'] == 'discussion'


def test_out_of_scope_draft_gets_one_accounted_contextual_rewrite(env):
    cid, first = turn(env, '我想了解黄金ETF，暂时不确定是哪只产品。')
    run(env, first, FakeAdapter([answer('可以先把产品和成本口径核对清楚。')]))
    _, item = turn(env, QUESTION, cid)

    def rewrite(messages):
        transcript = json.dumps(messages, ensure_ascii=False)
        assert QUESTION in transcript and '暂时不确定是哪只产品' in transcript
        assert '806' in transcript and 'boundary_feedback' in transcript
        return answer(USEFUL)

    model = FakeAdapter([answer('现在补仓10万元。'), rewrite])
    run(env, item, model, SectorDouble())
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and message['content'] == USEFUL
    assert job['model_calls'] == 2 and job['prompt_tokens'] == 20 and job['completion_tokens'] == 10
    assert [call['tools'] for call in model.calls] == [True, False]
    assert job['tool_steps'] == 0 and job['provider_requests'] == 0
    metadata = message['payload']['investment_advice']
    assert metadata['repair_attempted'] and metadata['repair_succeeded']
    logs = events(env, item['job_id'])
    assert 'investor_reply_repaired' in [event['name'] for event in logs]
    details = next(json.loads(event['detail_json']) for event in logs if event['name'] == 'investor_reply_repair')
    assert details['reason'] and details['attempt'] == 1
    assert 'PRIVATE_REASONING_MUST_NOT_SAVE' not in json.dumps(logs)


@pytest.mark.parametrize('repair', [answer('马上买入10万元，保证回本。'), ModelError('TEST_UNAVAILABLE')])
def test_failed_rewrite_does_not_loop_or_publish_transaction(env, repair):
    _, item = turn(env, QUESTION)
    model = FakeAdapter([answer('现在补仓10万元。'), repair])
    run(env, item, model)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and len(model.calls) == 2
    assert '10万元' not in message['content'] and '保证回本' not in message['content']
    metadata = message['payload']['investment_advice']
    assert metadata['repair_attempted'] and not metadata['repair_succeeded']
    assert sum(event['name'] == 'investor_reply_repair' for event in events(env, item['job_id'])) == 1


def test_unsafe_suggestion_is_removed_without_losing_the_main_answer_or_model_call(env):
    _, item = turn(env, '加仓有什么风险？')
    reply = '加仓会扩大同一资产的敞口，摊低均价不代表总风险下降。'
    model = FakeAdapter([answer(reply, suggestions=['现在补仓10万元', '什么是持仓集中度？'])])
    run(env, item, model)
    job, message = result(env, item['job_id'])
    assert message['content'] == reply and job['model_calls'] == 1
    assert message['payload']['suggestions'] == ['什么是持仓集中度？']
    assert message['payload']['investment_advice']['suggestions_filtered']


def test_cancellation_during_rewrite_wins_over_a_valid_candidate(env):
    _, item = turn(env, QUESTION)

    def cancelled(messages):
        with db_conn(env.db_path) as conn:
            conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (item['job_id'],))
        return answer(USEFUL)

    run(env, item, FakeAdapter([answer('现在补仓10万元。'), cancelled]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'cancelled' and message['content'] != USEFUL


def test_rewrite_still_obeys_total_deadline(env, monkeypatch):
    import app.assistant.runner as runner
    now = [0.0]
    monkeypatch.setattr(runner.time, 'monotonic', lambda: now[0])
    _, item = turn(env, QUESTION)

    def late(messages):
        now[0] = 121
        return answer(USEFUL)

    run(env, item, FakeAdapter([answer('现在补仓10万元。'), late]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'timed_out' and message['content'] != USEFUL


def test_policy_rewrite_cannot_introduce_an_unbound_report_amount(env):
    cid, item = turn(env, '已读报告中的收入下降，可以补仓吗？')
    checker = build_amount_guard({'ok': True, 'completed': True, 'report': _report(),
                                  'verification': {'all_checks_passed': True}})
    conn = connect(env.db_path)
    try:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (item['job_id'],))
        conn.commit()
        ctx = ToolContext(env.db_path, item['job_id'], [], 20, settings=env, deadline=time.monotonic() + 60)
        reply, _, metadata = _apply_investor_boundary(
            conn, env, FakeAdapter([answer('营业收入减少206亿元，原因未知。')]), item['job_id'],
            time.monotonic(), [{'role': 'system', 'content': '保留登记财务证据与用户条件。'}],
            ctx, cid, '可以补仓吗？', '现在补仓10万元。', [],
            json.dumps({'reply': '现在补仓10万元。'}), lambda: None, checker)
        assert '206亿元' not in reply and metadata['repair_failure'] == 'report_amount_binding'
    finally:
        conn.close()


def test_structured_comparison_rendering_cannot_bypass_report_amount_guard(env):
    from app.investor_profile import confirm_profile
    from test_investor_profile import advice, complete
    cid, item = turn(env, '这个报告适合我参考吗？')
    checker = build_amount_guard({'ok': True, 'completed': True, 'report': _report(),
                                  'verification': {'all_checks_passed': True}})
    structured = advice(basis=['报告收入减少206亿元。'])
    conn = connect(env.db_path)
    try:
        confirm_profile(conn, cid, complete())
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (item['job_id'],))
        conn.commit()
        model = FakeAdapter([])
        reply, _, metadata = _apply_investor_boundary(
            conn, env, model, item['job_id'], time.monotonic(),
            [{'role': 'system', 'content': '保留登记财务证据。'}],
            ToolContext(env.db_path, item['job_id'], [], 20), cid, '这个报告适合我参考吗？',
            '仅比较风险机制。', [], json.dumps({'reply': '仅比较风险机制。',
                'investment_advice': structured}, ensure_ascii=False), lambda: None, checker)
        assert reply == checker.safe_reply() and '206亿元' not in reply and model.calls == []
        assert metadata['scope'] == 'verified_report_values' and 'recommendation' not in metadata
        assert 'investor_render_amount_fallback' in [event['name'] for event in events(env, item['job_id'])]
    finally:
        conn.close()
