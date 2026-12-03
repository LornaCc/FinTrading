"""A healthy finite readback must not lose entity/period/scope during paraphrase."""
from copy import deepcopy
import json
import time

import pytest

from app.agent.runner import _review_evidence
from app.agent.verify import verify_report
from app.assistant.required_answer import build_required_answer
from app.assistant.required_delivery import is_result_readback, required_result_delivery
from app.assistant.research_result import read_research_result
from app.db import db_conn
from evals.numeric_replay import build_numeric_report
from fake_adapter import FakeAdapter
from test_assistant import answer, result, run, turn
from test_numeric_decimal_pipeline import bound_decimal_pipeline, calculate
from test_required_answer import QUESTION, _review_double


@pytest.mark.parametrize('question', [
    '该研究任务已经实际完成，请读取其真实报告与核验结果，回答原问题并注明原文页码。',
    '请读回报告结果', '查看研究结果和原文出处', '结果呢？', '请回答原问题',
])
def test_finite_readback_intents(question):
    assert is_result_readback(question)


@pytest.mark.parametrize('question', [
    '读取报告并解释收入增长原因', '请读取五粮液报告结果', '查看2022年结果',
    '回答原问题并给出投资建议', '读取结果，不要展示金额', '结果不对，请修正',
    '结果用美元给出', '核验结果如何？为什么？', '报告是什么', '请删除研究结果',
    '回答原问题，只用英文', '请重新研究并给出结果', '读取报告，比较其他公司',
])
def test_new_intent_or_constraint_keeps_conversation_path(question):
    assert not is_result_readback(question)


@pytest.fixture
def complete_delivery_context(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    calc = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    report = build_numeric_report(facts, calc, question=QUESTION)
    report['limitations'] = []
    cid, initial = turn(env, '跟进已有研究')
    run(env, initial, FakeAdapter([answer('研究已关联。')]))
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE jobs SET question=? WHERE id=?', (QUESTION, ctx.job_id))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': ctx.job_id}]}), initial['job_id']))
    with db_conn(env.db_path) as conn:
        report['semantic_review'] = _review_evidence(conn, env, FakeAdapter([_review_double] * 20),
                                                    ctx.job_id, report, time.monotonic())
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed']
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?",
                     (json.dumps(report, ensure_ascii=False), json.dumps(checked), ctx.job_id))
    return env, ctx, cid, report, checked


def test_full_runner_delivers_all_proven_fields_without_another_model_draft(complete_delivery_context):
    env, ctx, cid, _, _ = complete_delivery_context
    _, follow = turn(env, '请读取研究结果，回答原问题并注明原文页码。', cid)
    adapter = FakeAdapter([])  # A free model draft could omit or contradict the subject.
    run(env, follow, adapter)
    job, message = result(env, follow['job_id'])
    assert job['status'] == 'succeeded' and job['model_calls'] == 0 and not adapter.calls
    text = message['content']
    assert text.count('贵州茅台酒股份有限公司') == 3
    assert '2024年度合并营业收入原值：170,899,152,276.34 元' in text
    assert '2023年度合并营业收入原值：147,693,604,994.14 元' in text
    assert text.count('PDF第63页') == 2
    assert '2024年减2023年' in text and '232.06 亿元' in text and '非原文披露值' in text
    assert 'ROUND_HALF_UP' not in text
    payload = message['payload']
    assert 'verification_guard' not in payload
    assert payload['required_answer_delivery']['model_draft_requested'] is False
    assert payload['required_answer_delivery']['full_task_completed'] is False
    assert payload['answer_state']['delivery'] == {'status': 'complete', 'method': 'deterministic_required_items'}
    assert payload['answer_state']['required_task']['status'] == 'not_assessed'


@pytest.mark.parametrize('mutation', ['wrong_job', 'partial', 'program_failed', 'semantic_gap', 'stale', 'multiple'])
def test_incomplete_or_unscoped_receipt_never_uses_healthy_delivery(complete_delivery_context, mutation):
    env, ctx, cid, _, _ = complete_delivery_context
    _, follow = turn(env, '请读取研究结果', cid)
    with db_conn(env.db_path) as conn:
        fetched = read_research_result(conn, follow['job_id'], follow['message_id'], ctx.job_id)
    receipt = fetched['required_answer']
    assert receipt['status'] == 'complete' and receipt['current_report_semantic_complete']
    reports = {ctx.job_id: fetched}
    if mutation == 'wrong_job':
        receipt['job_id'] = 'Jother'
    elif mutation == 'partial':
        receipt['status'] = 'partial'
    elif mutation == 'program_failed':
        receipt['current_program_all_checks_passed'] = False
    elif mutation == 'semantic_gap':
        fetched['verification']['semantic_review']['totals']['insufficient'] = 1
    elif mutation == 'stale':
        receipt['current_report_semantic_complete'] = False
    else:
        reports['Jother'] = deepcopy(fetched)
    assert required_result_delivery('请读取研究结果', reports) is None


def test_changed_ancillary_claim_cannot_borrow_a_healthy_stored_review(complete_delivery_context):
    env, ctx, _, original, checked = complete_delivery_context
    report = deepcopy(original)
    report['limitations'] = ['尚未核对其他附注。']
    with db_conn(env.db_path) as conn:
        receipt = build_required_answer(conn, ctx.job_id, report, checked)
    assert receipt['current_report_semantic_complete'] is False
