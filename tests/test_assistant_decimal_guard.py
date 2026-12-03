"""Final reply rounding is an exact Decimal rule, never a tolerance interval."""
import json

import pytest

from app.assistant.amount_guard import build_amount_guard
from app.assistant.research_result import read_research_result
from app.agent.tools import run_tool
from app.db import db_conn
from app.verification_view import CURRENT_VERIFICATION_VERSION
from test_assistant import turn
from test_report_decimal_contract import fact_context, calculated_report


def guard(value, unit='元'):
    return build_amount_guard({'ok': True, 'completed': True, 'verification': {'all_checks_passed': True},
        'report': {'key_findings': [{'text': '营业收入', 'result_value': value, 'result_unit': unit}]}})


@pytest.mark.parametrize('original,allowed,wrong', [
    ('100.5', '营业收入101元', '营业收入100元'),
    ('-100.5', '营业收入-101元', '营业收入-100元'),
    ('1.235', '营业收入1.24元', '营业收入1.23元'),
    ('-1.235', '营业收入-1.24元', '营业收入-1.23元'),
    ('10050000000', '营业收入101亿元', '营业收入100亿元'),
    ('-10050000000', '营业收入−101亿元', '营业收入−100亿元'),
    ('1234567890123456789012345678901234567890.555',
     '营业收入1234567890123456789012345678901234567890.56元',
     '营业收入1234567890123456789012345678901234567890.55元'),
])
def test_rounding_half_boundary_is_not_a_both_sides_tolerance(original, allowed, wrong):
    checker = guard(original)
    assert not checker.issues(allowed)
    assert checker.issues(wrong)


def test_parenthesized_negative_and_financial_metric_cannot_be_swapped():
    checker = guard('-100.5')
    assert not checker.issues('营业收入（101）元')
    assert checker.issues('营业收入101元')
    assert checker.issues('营业收入（100）元')
    assert checker.issues('净利润-101元')


def test_declared_rounded_display_never_becomes_a_more_precise_source():
    fetched = {'ok': True, 'completed': True, 'verification': {'all_checks_passed': True},
        'report': {'comparison': {'headers': ['指标', '金额'], 'rows': [
            ['营业收入', {'value': '1.23', 'unit': '元', 'calc_id': 'Cexact'}]]}},
        'calculations': [{'calc_id': 'Cexact', 'result': '1.234567', 'value_text': '1.234567', 'unit': '元',
                          'display_value': '1.23', 'display_unit': '元'}]}
    checker = build_amount_guard(fetched)
    assert not checker.issues('营业收入1.23元')
    assert not checker.issues('营业收入1.234567元')
    assert checker.issues('营业收入1.2300元')
    assert checker.amounts[0]['value_yuan'] == '1.234567'


def test_research_projection_preserves_exact_value_and_declared_display(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous',
        'inputs': {'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}},
        'output_unit': '亿元', 'display_precision': 2, 'rounding': 'ROUND_HALF_UP'}))
    assert calculation['ok'], calculation
    # Associate the actual locally created job with a synthetic conversation.
    cid, parent = turn(env, '查看已有精确研究')
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (parent['job_id'],))
        conn.execute('UPDATE conversation_messages SET payload_json=? WHERE id=?',
                     (json.dumps({'research_jobs': [{'job_id': ctx.job_id}]}), parent['message_id']))
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?",
                     (json.dumps(calculated_report(calculation['calc_id'], '232.06', '亿元'), ensure_ascii=False),
                      json.dumps({'all_checks_passed': True, 'verification_version': CURRENT_VERIFICATION_VERSION}), ctx.job_id))
    _, follow = turn(env, '读回研究', cid)
    with db_conn(env.db_path) as conn:
        fetched = read_research_result(conn, follow['job_id'], follow['message_id'], ctx.job_id)
    assert fetched['ok']
    projected = fetched['calculations'][0]
    assert projected['result'] == projected['value_text'] == '232.055472822'
    assert projected['display_value'] == '232.06' and projected['display_unit'] == '亿元'
    assert projected['numeric_version'] == 'decimal-calc-v3'
    assert projected['result_metadata']['exact_value'] == '232.055472822'
    assert projected['result_metadata']['operation_result'] == '23205547282.20'
    assert fetched['financial_facts'][0]['number_version'] == 'decimal-string-v1'
    assert isinstance(fetched['financial_facts'][0]['value'], str)
