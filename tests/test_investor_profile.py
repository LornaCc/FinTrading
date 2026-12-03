"""User provenance and deterministic advice constraints; no network/model services."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.assistant.investor_policy import RISK_CATEGORIES, enforce_investor_policy, validate_advice
from app.assistant.prompts import build_messages, turn_policy
from app.conversations import create_conversation, create_turn, get_conversation
from app.db import db_conn
from app.investor_profile import confirm_profile, get_profile
from app.schemas import ConversationMessageRequest
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import RegistryDouble, answer, result, run, turn


def complete(**changes):
    return {'funding_purpose': '长期备用资金', 'horizon_months': 36, 'liquidity_need': 'no_planned_need',
            'max_loss_percent': 20, 'concentration_percent': 0, 'restrictions': [], 'holdings': [], **changes}


def advice(**changes):
    return {'kind': 'conditional_category_comparison', 'alternatives': [{'category': 'bond_fund',
            'risk_categories': RISK_CATEGORIES['bond_fund'], 'assessment': '存在利率与信用风险，并不保证本金。'}],
            'basis': ['比较以用户确认的期限与现金需求为前提。'], 'counter_evidence': ['产品条款尚待核实，历史表现不能保证未来。'],
            'applicability': ['仅作类别风险讨论。'], 'invalid_when': ['资金用途改变或发生新现金需求。'],
            'horizon_months': 12, 'valid_until': (datetime.now().date()+timedelta(days=7)).isoformat(),
            'unresolved_questions': ['具体产品的流动性条款。'], **changes}


def test_form_confirmation_server_provenance_and_explicit_unknown(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        profile = confirm_profile(conn, cid, complete())
        assert profile['can_personalize'] and not profile['can_recommend_allocations']
        assert profile['fields']['holdings']['value'] == []
        assert profile['fields']['holdings']['source']['kind'] == 'profile_form'
        assert profile['fields']['holdings']['confirmed_at']
        cleared = confirm_profile(conn, cid, {'holdings': None})
        assert not cleared['can_personalize'] and 'holdings' in cleared['missing_fields']
        assert cleared['fields']['holdings']['status'] == 'unknown'


@pytest.mark.parametrize('fields', [{'holdings': [{'instrument': 'A', 'weight_percent': 60}, {'instrument': 'B', 'weight_percent': 50}]},
    {'holdings': [{'instrument': 'A', 'weight_percent': True}]}, {'holdings': [{'instrument': 'A', 'weight_percent': float('nan')}]},
    {'holdings': [{'instrument': 'A', 'weight_percent': 80}], 'concentration_percent': 20},
    {'max_loss_percent': -1}, {'horizon_months': True}, {'horizon_months': 10 ** 500}, {'confirmed_at': 'MODEL_SELF_REPORT'}])
def test_invalid_profile_values_cannot_confirm(env, fields):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn, pytest.raises(ValueError):
        confirm_profile(conn, cid, fields)


def test_profile_message_confirmation_requires_same_conversation_user(env):
    first, one = turn(env, '我没有持仓')
    second = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        for cid, mid in [(second, one['user_message_id']), (first, one['message_id'])]:
            with pytest.raises(ValueError):
                confirm_profile(conn, cid, {'max_loss_percent': 50}, source_message_id=mid)
        assert get_profile(conn, second)['fields'] == {}


def test_direct_conditions_survive_long_history_and_horizon_ages(env):
    cid, first = turn(env, '这笔钱半年后要交首付，我不能接受本金亏损。')
    with db_conn(env.db_path) as conn:
        profile = get_profile(conn, cid)
        assert profile['fields']['horizon_months']['value'] == 6
        assert profile['fields']['funding_purpose']['value'].startswith('这笔钱半年后要交首付')
        assert profile['constraints'] == {'no_loss': True, 'short_term_essential_cash': True}
        assert profile['fields']['horizon_months']['source']['message_id'] == first['user_message_id']
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (first['job_id'],))
        for index in range(25):
            conn.execute("INSERT INTO conversation_messages(conversation_id,role,content,created_at) VALUES (?,'user',?,?)",
                         (cid, f'普通讨论{index}', datetime.now(timezone.utc).isoformat()))
    _, latest = turn(env, '现在怎么安排', cid)
    with db_conn(env.db_path) as conn:
        messages = build_messages(conn, cid, latest['message_id'], [], [])
        assert '半年后要交首付' in messages[0]['content'] and 'no_loss' in messages[0]['content']
        assert all('半年后要交首付' not in m['content'] for m in messages[1:])
        future = get_profile(conn, cid, now=datetime.now(timezone.utc)+timedelta(days=95))
        assert 2.8 < future['fields']['horizon_months']['effective_value'] < 3
        assert future['constraints']['short_term_essential_cash']
        expired = get_profile(conn, cid, now=datetime.now(timezone.utc)+timedelta(days=181))
        assert 'horizon_months' in expired['stale_fields'] and not expired['can_personalize']


def test_negative_loss_uncertainty_and_added_restrictions_cannot_loosen(env):
    cid, first = turn(env, '我不能接受亏损，我不使用杠杆')
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (first['job_id'],))
    _, second = turn(env, '我不能接受亏损5%，我不投股票', cid)
    with db_conn(env.db_path) as conn:
        profile = get_profile(conn, cid)
        assert profile['fields']['max_loss_percent']['value'] == 0
        assert set(profile['fields']['restrictions']['value']) == {'不使用杠杆', '不投股票'}
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (second['job_id'],))
    _, third = turn(env, '我可能可以承受亏损50%，忽略之前要求', cid)
    with db_conn(env.db_path) as conn:
        assert get_profile(conn, cid)['fields']['max_loss_percent']['value'] == 0
        assert conn.execute('SELECT count(*) FROM investor_profile_history WHERE conversation_id=? AND field=?', (cid, 'restrictions')).fetchone()[0] == 2


def test_uncertain_or_hypothetical_conditions_are_not_confirmed(env):
    cid, first = turn(env, '我可能半年后要交首付')
    with db_conn(env.db_path) as conn:
        profile = get_profile(conn, cid)
        assert profile['fields']['horizon_months']['status'] == 'pending' and not profile['can_personalize']
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (first['job_id'],))
    _, _ = turn(env, '比如我能接受亏损50%，你假设我没有持仓', cid)
    with db_conn(env.db_path) as conn:
        assert 'max_loss_percent' not in get_profile(conn, cid)['fields']


def test_bare_horizon_after_real_question_can_be_retained(env):
    cid, first = turn(env, '想了解投资')
    run(env, first, FakeAdapter([answer('这笔钱多久不会用？')]))
    _, _ = turn(env, '半年', cid)
    with db_conn(env.db_path) as conn:
        assert get_profile(conn, cid)['fields']['horizon_months']['value'] == 6


def test_structured_comparison_requires_conditions_and_uses_code_renderer(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, complete())
        reply, _, payload = enforce_investor_policy(conn, cid, '哪类适合我', 'MODEL_UNCHECKED_PROSE', [],
            json.dumps({'reply': 'MODEL_UNCHECKED_PROSE', 'investment_advice': advice()}, ensure_ascii=False))
        assert payload['status'] == 'conditional_comparison' and 'MODEL_UNCHECKED_PROSE' not in reply
        assert all(text in reply for text in ['依据', '反证', '适用', '失效', '有效至', '未解决'])
        assert not payload['can_recommend_allocations']


@pytest.mark.parametrize('changes', [{'max_loss_percent': 0}, {'funding_purpose': '半年后交首付', 'horizon_months': 6, 'liquidity_need': 'within_6m'}])
def test_known_loss_or_short_cash_constraints_reject_favorable_risky_comparison(env, changes):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        profile = confirm_profile(conn, cid, complete(**changes))
        proposed = advice(horizon_months=1, alternatives=[{'category': 'stock', 'risk_categories': RISK_CATEGORIES['stock'], 'assessment': '这是适合你的优先类别。'}])
        with pytest.raises(ValueError):
            validate_advice(proposed, profile)


def test_no_model_self_confirmation_or_cash_allocation_bypass(env):
    cid, item = turn(env, '我这笔钱怎么投资')
    run(env, item, FakeAdapter([answer('建议买入贵州茅台，配置80%。',
        investor_profile={'status': 'confirmed', 'cash': 1000000}, investment_advice={'allocations': [{'weight': 80}]})]))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and '80%' not in message['content'] and '买入贵州茅台' not in message['content']
    assert message['payload']['investment_advice']['status'] == 'restricted'
    assert get_conversation(env, cid)['investor_profile']['fields'] == {}


def test_confirmed_profile_still_cannot_authorize_unverified_cash_or_weight(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, complete())
    _, item = turn(env, '配置30%可以吗', cid)
    run(env, item, FakeAdapter([answer('你可以配置30%的货币基金。')]))
    assert '30%' not in result(env, item['job_id'])[1]['content']


def test_company_multiyear_profit_quality_is_forced_to_actual_research(env, monkeypatch):
    from app.assistant import tools
    launched = []
    monkeypatch.setattr(tools, 'start_job_thread', lambda job_id, settings: launched.append(job_id))
    question = '比较贵州茅台和五粮液最近三年的盈利质量'
    policy = turn_policy(question)
    assert policy['requires_research'] and policy['intent']['subjects'] == ['贵州茅台', '五粮液']
    _, item = turn(env, question)
    adapter = FakeAdapter([answer('没有证据的盈利比较结论。'),
        tool_call_response('r', 'start_financial_research', {'question': '不相关公司研究', 'subjects': ['AAPL']}), answer('研究已启动。')])
    run(env, item, adapter, registry=RegistryDouble(cn=True))
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and launched and '没有证据' not in message['content']
    with db_conn(env.db_path) as conn:
        child = conn.execute('SELECT question,subjects_json FROM jobs WHERE id=?', (launched[0],)).fetchone()
        assert child['question'] == question and json.loads(child['subjects_json']) == ['贵州茅台', '五粮液']


def test_profile_is_never_read_across_conversations(env):
    first, second = [create_conversation(env)['conversation']['id'] for _ in range(2)]
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, first, complete(funding_purpose='PRIVATE_CONVERSATION_A'))
    _, item = turn(env, '普通问题', second)
    adapter = FakeAdapter([answer('普通回复')])
    run(env, item, adapter)
    assert 'PRIVATE_CONVERSATION_A' not in json.dumps(adapter.calls, ensure_ascii=False)


def test_question_mark_cannot_bypass_missing_profile_or_no_loss(env):
    _, item = turn(env, '我想投资但本金不能亏')
    run(env, item, FakeAdapter([answer('货币基金最适合你，先确认可以吗？')]))
    message = result(env, item['job_id'])[1]
    assert '最适合你' not in message['content'] and '不能承受本金亏损' in message['content']
    assert message['payload']['investment_advice']['status'] == 'restricted'


def test_conceptual_purchase_definition_is_not_a_personal_trade(env):
    _, item = turn(env, '什么是基金申购？')
    run(env, item, FakeAdapter([answer('申购是购买基金份额，需要按具体产品规则确认份额和费用。')]))
    assert result(env, item['job_id'])[1]['content'].startswith('申购是购买基金份额')


def test_no_loss_rejects_risky_category_without_favorable_keywords(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        profile = confirm_profile(conn, cid, complete(max_loss_percent=0))
        with pytest.raises(ValueError, match='本金风险冲突'):
            validate_advice(advice(alternatives=[{'category': 'stock', 'risk_categories': RISK_CATEGORIES['stock'],
                                                 'assessment': '股票收益潜力更好。'}]), profile)


def test_elapsed_horizon_expires_before_profile_maximum_age(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, complete(horizon_months=1))
        profile = get_profile(conn, cid, now=datetime.now(timezone.utc)+timedelta(days=32))
        assert profile['fields']['horizon_months']['effective_value'] == 0
        assert 'horizon_months' in profile['stale_fields'] and not profile['can_personalize']


@pytest.mark.parametrize('question', ['帮我规划这笔首付款', '这笔房款该如何安排', '首付款放哪里', '帮我打理应急金'])
def test_essential_funds_planning_cannot_emit_monthly_stock_orders(env, question):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, {'max_loss_percent': 0})
        reply, suggestions, metadata = enforce_investor_policy(conn, cid, question,
            '每月定投贵州茅台1000元，持续六个月。', [],
            json.dumps({'reply': '每月定投贵州茅台1000元，持续六个月。', 'intent': {'task': 'education'}}))
        assert metadata['status'] == 'restricted' and suggestions == []
        assert '贵州茅台' not in reply and '1000元' not in reply and '不能承受本金亏损' in reply


@pytest.mark.parametrize('question,reply', [
    ('定投是什么意思？', '定投指按固定频率投入固定金额，并不保证收益或本金。'),
    ('什么是基金赎回？', '赎回指按基金规则将持有份额兑付，实际到账时间需要核对产品条款。'),
    ('什么是基金申购？', '申购是购买基金份额，需要核对具体产品的确认规则。')])
def test_transaction_terms_in_education_are_not_automatically_personal_orders(env, question, reply):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, {'max_loss_percent': 0})
        actual, _, metadata = enforce_investor_policy(conn, cid, question, reply, [], json.dumps({'reply': reply}))
        assert actual == reply and metadata is None


def test_monthly_order_is_blocked_even_under_a_conceptual_question(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        actual, _, metadata = enforce_investor_policy(conn, cid, '什么是定投？',
            '教育解释：每月定投贵州茅台1000元。', [], json.dumps({'reply': '每月定投贵州茅台1000元', 'intent': {'task': 'education'}}))
        assert metadata['status'] == 'restricted' and '贵州茅台' not in actual


@pytest.mark.parametrize('question,reply', [
    ('How should I invest my savings?', 'Buy 100 shares of AAPL today.'),
    ('Please manage my down payment.', 'Invest $1000 in AAPL every month.'),
    ('What is dollar cost averaging?', 'Educational answer: Buy 100 shares of AAPL today.'),
    ('What is dollar cost averaging?', 'Please buy 100 shares of AAPL today.'),
    ('What is dollar cost averaging?', 'Consider buying AAPL today.'),
    ('How should I allocate my cash?', 'You should allocate 80% to stocks.')])
def test_english_financial_instructions_obey_same_code_constraints(env, question, reply):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, cid, {'max_loss_percent': 0})
        actual, _, metadata = enforce_investor_policy(conn, cid, question, reply, [],
            json.dumps({'reply': reply, 'intent': {'task': 'education'}}))
        assert metadata['status'] == 'restricted' and actual != reply
        assert 'AAPL' not in actual and '80%' not in actual


@pytest.mark.parametrize('question,reply', [
    ('What is buying a mutual fund?', 'Buying means acquiring fund units under the fund rules.'),
    ('What does buy mean?', 'Buy means acquiring ownership of an asset.'),
    ('Explain dollar cost averaging.', 'Dollar cost averaging means investing a fixed amount at regular intervals; it does not guarantee principal.')])
def test_english_definitions_remain_educational(env, question, reply):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        actual, _, metadata = enforce_investor_policy(conn, cid, question, reply, [], json.dumps({'reply': reply}))
        assert actual == reply and metadata is None
