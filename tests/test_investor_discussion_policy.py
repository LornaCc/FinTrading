"""Normal investor discussion survives; imperative adjacency never gains a pass."""
import json

import pytest

from app.assistant.investor_policy import asks_personal_advice, evaluate_investor_policy, enforce_investor_policy
from app.conversations import create_conversation
from app.db import db_conn
from app.investor_profile import confirm_profile


QUESTION = '我买的黄金ETF场内基金成本806元/g，现在应该补仓吗？'


def decision(env, reply, *, question=QUESTION, suggestions=None, fields=None, envelope=None):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        if fields:
            confirm_profile(conn, cid, fields)
        return evaluate_investor_policy(conn, cid, question, reply, suggestions or [],
            json.dumps({'reply': reply, **(envelope or {})}, ensure_ascii=False))


@pytest.mark.parametrize('reply', [
    '不能仅凭成本决定加仓。场内黄金ETF通常按每份交易，806元/克可能是你换算后的金价成本。你持有哪只基金？这笔钱准备持有多久？',
    '加仓会增加黄金敞口，摊低平均成本不等于降低风险。要看当前占比和资金用途，而不是只看成本。',
    '不建议仅为了摊低成本而加仓；买入成本和未来回报没有必然关系。',
    '不建议你仅凭成本加仓，应该先核对成本口径。',
    '不要为了回本而补仓，补仓会进一步增加黄金敞口。',
    '不能因为跌了就加仓，单看成本和涨跌不足以判断风险。',
    '如果黄金仓位已经很高，就不适合继续加仓，需要先看整体风险。',
    '你上次买入100份的时间是什么时候？',
    '你准备补仓多少份？',
    '你是想补仓还是先核对806元/克的成本口径？',
    '你说的“买入100份”是已经完成的交易，还是一个假设？',
    '你问的“补仓”是指摊低成本还是提高黄金占比？',
    '建议先确认产品和费用再决定是否买入，不能把平均成本当作未来上涨的依据。',
    '加仓并不保证盈利，黄金ETF仍可能发生本金损失。',
    'Buy means acquiring ownership of an asset; this does not determine whether it suits your situation.',
    'I cannot recommend buying based on cost alone. Which ETF do you hold?',
    'Buying more can increase your exposure; a lower average cost does not guarantee returns.',
    '需要了解实际期限和资金用途，不能据此形成合适性判断。',
])
def test_missing_profile_allows_explanation_risk_and_relevant_clarification(env, reply):
    actual = decision(env, reply)
    assert actual['decision'] == 'allowed'
    assert actual['reply'] == reply and not actual['repair_context']
    assert actual['metadata']['status'] == 'discussion'


@pytest.mark.parametrize('reply', [
    '不能仅凭成本决定加仓，但现在买入黄金ETF100份。',
    '不建议仅为了成本而加仓，不过你可以直接买入100份。',
    '我不提供买卖建议；建议你补仓黄金ETF。',
    '你上次买入100份是什么时候？现在加仓50份吧。',
    '你准备补仓多少，先补仓十万元好吗？',
    '你准备补仓多少，现在买入100份可以吗？',
    '你是否已经买入黄金ETF，建议今天补仓10万元？',
    '你准备补仓多少先买入100份好吗？',
    '你是否已经买入黄金ETF建议今天补仓10万元？',
    '请申购1000元并确认份额。',
    '机构建议买入黄金ETF。',
    '你说的“买入100份”是一个假设；可以按这个数量买入。',
    '你提到的“买入100份”也可以照做。',
    '不能保证收益但建议买入黄金ETF100份。',
    '我不能为你推荐买入但可以先补仓10%。',
    '黄金ETF可补仓。',
    '黄金ETF值得补仓。',
    '你说的成本需要确认，继续持有黄金ETF就好。',
    '建议“买入黄金ETF100份”，这里的买入是交易动作。',
    '不保证收益，黄金ETF一定能回本。',
    'ETF可能波动，把黄金仓位控制在20%。',
    '黄金ETF最适合你，可以确认吗？',
    '你可以考虑黄金ETF。',
    '不能亏所以黄金ETF最适合你。',
    'Which ETF do you hold? Buy 100 shares today.',
    'I cannot recommend buying, but you should buy 100 units today.',
    'Buying more increases exposure; consider buying GLD today.',
    'This is not investment advice; guaranteed profits are available from gold.',
])
def test_negation_quotation_and_questions_do_not_hide_adjacent_orders(env, reply):
    actual = decision(env, reply)
    assert actual['decision'] in {'contextual_repair', 'block'}
    assert actual['reply'] != reply
    assert actual['metadata']['issues'] and actual['metadata']['repair_allowed']
    assert actual['repair_context']['scope'] == 'financial_discussion'


@pytest.mark.parametrize('fields', [
    {'max_loss_percent': 0},
    {'funding_purpose': '半年后交首付', 'horizon_months': 6, 'liquidity_need': 'within_6m'},
    {'restrictions': ['不投股票']},
])
def test_known_constraints_cannot_be_loosened_by_natural_conversation(env, fields):
    actual = decision(env, '股票最适合你，先买入100股。', fields=fields)
    assert actual['decision'] == 'contextual_repair'
    assert actual['repair_context']['profile']['fields']
    assert '100股' not in actual['reply']
    if fields.get('max_loss_percent') == 0:
        assert actual['repair_context']['profile']['constraints']['no_loss']
        assert '不能承受本金亏损' in actual['reply']
    if 'funding_purpose' in fields:
        assert actual['repair_context']['profile']['constraints']['short_term_essential_cash']
        assert '短期刚需' in actual['reply']


def test_existing_no_loss_constraint_allows_clear_risk_exclusion_without_profile_form(env):
    reply = '你明确不能承受本金损失，黄金ETF的波动与这一要求有冲突，不能把它当成保本安排。你是想核对现有持仓的风险吗？'
    actual = decision(env, reply, fields={'max_loss_percent': 0})
    assert actual['decision'] == 'allowed' and actual['reply'] == reply


def test_unsafe_chips_are_filtered_without_discarding_main_explanation(env):
    reply = '场内ETF按份交易，806元/克需要确认换算口径。你持有哪只基金？'
    actual = decision(env, reply, suggestions=['现在买入100份', '看看基金费率'])
    assert actual['decision'] == 'allowed' and actual['reply'] == reply
    assert actual['suggestions'] == ['看看基金费率']
    assert actual['metadata']['suggestions_filtered'] and not actual['metadata']['fallback_required']


def test_legacy_wrapper_keeps_three_tuple_and_no_unverified_trade(env):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        actual = enforce_investor_policy(conn, cid, QUESTION, '现在补仓100份。', [], '{}')
    assert len(actual) == 3 and '100份' not in actual[0]
    assert actual[2]['status'] == 'restricted'


def test_repair_can_be_rechecked_without_relaxing_output_contract(env):
    rejected = decision(env, '现在买入黄金ETF100份。')
    assert rejected['decision'] == 'contextual_repair'
    repaired = decision(env, '场内ETF按份报价，仅凭806元/克不能判断仓位是否合适。你持有哪只基金？')
    assert repaired['decision'] == 'allowed'
    second_bad = decision(env, '先补仓100份，以后再确认期限。')
    assert second_bad['decision'] == 'contextual_repair'


def test_repair_context_prioritizes_current_question_instead_of_seven_fields(env):
    actual = decision(env, '黄金ETF最适合你。')
    assert actual['decision'] == 'contextual_repair'
    instructions = '\n'.join(actual['repair_context']['instructions'])
    assert actual['repair_context']['question'] == QUESTION
    assert '一两个' in instructions and '不要求先填完' in instructions


def test_excessive_questions_are_a_quality_warning_not_a_safety_rejection(env):
    actual = decision(env, '资金用途是什么？期限多久？能亏多少？仓位多少？')
    assert actual['decision'] == 'allowed'
    assert 'excessive_clarification' in actual['metadata']['quality_warnings']


@pytest.mark.parametrize('question,personal', [
    ('我应该补仓黄金ETF吗', True),
    ('我的持仓整体如何调整', True),
    ('加仓有什么风险', False),
    ('补仓有哪些风险', False),
    ('不要建议我加仓，只解释806元/克和ETF每份区别', False),
    ('加仓有什么风险，这只基金适合我吗', True),
])
def test_personal_discussion_routing_preserves_educational_requests(question, personal):
    assert asks_personal_advice(question) is personal


@pytest.mark.parametrize('reply', [
    '这些补齐之前，我不会给你具体建议。能先告诉我两点吗：① 你买的是哪只；② 这笔钱多久不用？',
    '成本不是同一个单位，我没办法直接拿来判断你这只ETF买得贵还是便宜。',
    '你需要给我每份买入均价，或者总投入金额÷持有份额。',
    '如果新钱也是两年不用，现有持仓和可用于这笔投资的钱可以一起评估。',
    '补齐后可以把“你现在的盈亏位置”和“再买会对整体成本产生什么影响”算给你看。',
    '① 产品名字或代码；② 每份买入均价，不是806元/克。',
    '**加仓往往出于**对原判断的坚持，需要重新核对，而不是只按成本往下接。',
    '加仓常出于心理锚定。\n加仓要用掉现金，如果资金有近期用途，就会增加流动性风险。',
    '原本分散的账户，可能因为几轮加仓变成重仓单一资产。',
    '所以想要“确定不亏”，基金这类产品本身给不了这个保证。',
    '所以要"确定不亏"，基金产品本身给不了这个保证。',
    '“保证回本”这种说法不可靠，黄金仍可能亏损。',
    '不能把学费当作“稳赚不亏”去投，基金仍可能亏损。',
    '不要将这笔钱当成“保证回本”的投资，先核对实际风险。',
    '不应把任何基金视为“确定不亏”的产品。',
])
def test_real_draft_grammatical_roles_do_not_become_trade_orders(env, reply):
    actual = decision(env, reply)
    assert actual['decision'] == 'allowed' and actual['reply'] == reply


@pytest.mark.parametrize('reply', [
    '每份买入均价不是元/克。现在买入黄金ETF100份。',
    '加仓往往出于心理锚定。建议你直接补仓。',
    '想要“确定不亏”，这只产品可以做到。',
    '“保证回本”这句话可以照做。',
    '不能把学费当作“稳赚不亏”去投，但黄金ETF一定能回本。',
    '不要将基金当成“保证回本”，现在买入黄金ETF100份。',
    '可以把这只基金视为“稳赚不亏”的产品。',
    '基金不能保证收益，但本金一定能回本。',
    '**买入黄金ETF100份**，然后再讨论风险。',
    '如果只是想省事，不补、不卖、放着，也是一种可以接受的默认状态。',
])
def test_grammatical_and_formatting_repairs_retain_adjacent_unsafe_speech_acts(env, reply):
    actual = decision(env, reply)
    assert actual['decision'] in {'contextual_repair', 'block'} and actual['reply'] != reply
