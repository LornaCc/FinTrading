"""Backend task/state contracts do not infer success from execution or coverage."""
import pytest

from app.agent.task_contract import answer_state, task_contract
from app.assistant.runner import _known_state_delivery
from app.db import db_conn, utcnow_iso
from test_verification_reply_guard import fetched


def test_difference_contract_preserves_original_question_and_order():
    question = '请计算2024年与2023年合并营业总收入差额，以亿元保留两位小数，给出原值和页码。'
    contract = task_contract(question)
    assert contract['years'] == ['2024', '2023']
    assert contract['display_precision'] == 2 and contract['display_unit'] == '亿元'
    assert contract['accounting_scope'] == '合并'
    assert contract['required_deliverables'][0] == {'id': 'requested_answer', 'description': question}
    assert contract['required_deliverables'][-1]['id'] == 'source_location'
    assert contract['completion_status'] == 'not_assessed'


def test_additional_requirements_never_disappear_from_contract():
    question = '计算2025年与2024年营业总收入差额，并核对毛利率与净利息收入占比'
    contract = task_contract(question)
    assert contract['required_deliverables'][0]['description'] == question
    assert contract['completion_status'] == 'not_assessed'


@pytest.mark.parametrize('suffix,expected', [('12位小数', 12), ('十一位小数', 11), ('0位小数', 0)])
def test_precision_is_not_parsed_from_last_digit(suffix, expected):
    assert task_contract('计算2024年与2023年营业收入差额，保留' + suffix)['display_precision'] == expected


@pytest.mark.parametrize('question', [
    '计算2025年与2024年总资产差额',
    '计算2025年与2024年营业总收入差额，差额按2024减2025',
    '计算2025年与2024年营业总收入差额，保留19位小数',
    '计算2025年与2024年营业收入差额并解释原因',
])
def test_ambiguous_or_unsupported_request_keeps_full_question(question):
    contract = task_contract(question)
    assert contract['kind'] == 'open_research'
    assert contract['required_deliverables'] == [{'id': 'requested_answer', 'description': question}]


def test_execution_success_and_safe_delivery_are_not_task_success():
    state = answer_state(degraded=True, report_ids=['JA'], method='deterministic_backend_state')
    assert state['execution']['status'] == 'succeeded'
    assert state['required_task']['status'] == 'not_completed'
    assert state['evidence']['status'] == 'partial'
    assert state['delivery']['status'] == 'degraded'
    assert answer_state()['required_task']['status'] == 'not_assessed'
    assert answer_state(execution='cancelled')['delivery']['status'] == 'failed'


@pytest.mark.parametrize('question', [
    '读取报告，并计算2025年利润率', '核验结果；同时比较第二份报告',
    '回答原问题，并列出每条缺口需要什么材料', '研究完成了吗？核验状态如何？',
    '读取报告', '回答原问题', '核验状态为什么如此',
])
def test_state_renderer_does_not_short_circuit_compound_tasks(question):
    assert _known_state_delivery(None, 'J', question, {'JA': fetched()}, lambda: None) is None


def test_pure_state_query_uses_backend_with_no_rejected_draft(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jstate','核验状态','[]','running',?)", (utcnow_iso(),))
        reply, metadata = _known_state_delivery(conn, 'Jstate', '请查看该报告的核验状态？', {'JA': fetched()}, lambda: None)
        assert metadata['model_draft_requested'] is False
        assert metadata['analysis_completed'] is False
        assert 'limitations[2]' in reply and '本轮未能形成' in reply
        events = [row['name'] for row in conn.execute("SELECT name FROM events WHERE job_id='Jstate'")]
    assert events == ['verification_state_delivery']
