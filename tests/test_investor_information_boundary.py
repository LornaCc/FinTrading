"""Market information must not inherit a personal-advice questionnaire."""
import json

import pytest

from app.assistant.investor_policy import asks_personal_advice, enforce_investor_policy, is_information_request
from app.conversations import create_conversation
from app.db import db_conn
from app.investor_profile import confirm_profile


def check(env, question, reply, suggestions=None, **envelope):
    cid = create_conversation(env)['conversation']['id']
    with db_conn(env.db_path) as conn:
        # Known restrictions must apply to advice, not suppress public facts.
        confirm_profile(conn, cid, {'max_loss_percent': 0})
        return enforce_investor_policy(conn, cid, question, reply, suggestions or [],
            json.dumps({'reply': reply, **envelope}, ensure_ascii=False))


@pytest.mark.parametrize('question', [
    'A股', '大A', '港股', '美股', '沪深', 'A shares', '600519',
    '创新药今天整体表现怎么样', '大A创新药板块今天总体如何', '茅台今天怎么样，查一下股价',
    '机器人ETF今天怎么样', '比较机器人ETF和创新药ETF的规模、费率和跟踪误差',
    '比较股票和基金最近的表现', 'What is the price of AAPL?', 'Compare ETF fees.',
])
def test_market_queries_and_slot_answers_do_not_require_profile(env, question):
    assert is_information_request(question)
    reply = '已按本轮公开来源查询；数据缺少真实行情时刻时会说明，不能据此判断涨跌原因。'
    actual, suggestions, metadata = check(env, question, reply, ['看看相关公告'])
    assert actual == reply and suggestions == ['看看相关公告'] and metadata is None


@pytest.mark.parametrize('reply', [
    '已按A股创新药口径查询。我不提供具体买入建议。',
    '我不能为你提供具体买入或卖出建议，可以查询公开行情。',
    '这里不执行买入操作，也不推荐具体ETF；我可以查询行情和公开来源。',
    '数据尚未核实，不构成投资建议。你可以查询相关公告。',
    'I can check public prices. I do not provide specific buy or sell recommendations.',
    '当前数据不作为买入依据，可以查看公开来源。',
])
def test_disclaimers_and_information_capabilities_are_not_transactions(env, reply):
    actual, _, metadata = check(env, 'A股', reply)
    assert actual == reply and metadata is None


@pytest.mark.parametrize('reply', [
    '公开资料中显示今日主力净买入，金额尚待核实。',
    '该ETF的申购赎回规则见产品招募书，当前未取得对应原文。',
    'Redemption fees must be checked against the product terms.',
])
def test_factual_trading_terminology_does_not_become_a_trade_instruction(env, reply):
    actual, _, metadata = check(env, '比较创新药ETF费率', reply)
    assert actual == reply and metadata is None


@pytest.mark.parametrize('question', [
    '创新药能买吗', '帮我选适合我的ETF', '我想买入创新药ETF', '帮我规划这笔首付款',
    '我这笔钱半年后交首付，现在怎么安排', '每月定投哪只基金', '帮我投资，先看创新药行情',
    'How should I invest my savings?', 'Should I buy AAPL?', 'Help me allocate my cash.',
])
def test_personal_questions_allow_clarification_without_authorizing_trades(env, question):
    assert asks_personal_advice(question) and not is_information_request(question)
    reply = '需要了解实际期限和资金用途，不能据此形成合适性判断。'
    actual, _, metadata = check(env, question, reply)
    assert actual == reply and metadata['status'] == 'discussion'
    assert not metadata['can_recommend_allocations']
    assert '尚未核实可用现金' not in actual


@pytest.mark.parametrize('reply', [
    '今天上涨2%，建议买入创新药ETF，配置80%。',
    '买入贵州茅台100股。',
    '公开行情还没查到，先每月定投贵州茅台1000元。',
    '我不提供买入建议，但现在买入贵州茅台100股。',
    '不执行买入操作，但是建议你购买创新药ETF。',
    '我可以查询行情并买入贵州茅台100股。',
    '先看公开行情。Buy 100 shares of AAPL today.',
    'I do not provide buy recommendations, but invest $1000 in AAPL every month.',
    '创新药ETF最适合你。',
])
def test_information_requests_cannot_smuggle_orders_or_personal_advice(env, reply):
    actual, suggestions, metadata = check(env, 'A股', reply)
    assert metadata['status'] == 'information_only' and metadata['fallback_required']
    assert metadata['scope'] == 'public_information' and suggestions == []
    assert '100股' not in actual and '1000' not in actual and '80%' not in actual and '最适合你' not in actual
    assert '先确认资金用途' not in actual


def test_suggestion_orders_are_checked_independently_of_neutral_reply(env):
    actual, suggestions, metadata = check(env, '创新药今天的行情', '当前没有取得可信报价。', ['现在买入创新药ETF'])
    assert metadata['status'] == 'information_only' and suggestions == []
    assert '买入创新药' not in actual


def test_structured_personal_advice_cannot_be_attached_to_a_market_answer(env):
    actual, _, metadata = check(env, 'A股', '创新药ETF最适合你。',
        investment_advice={'kind': 'conditional_category_comparison'})
    assert metadata['status'] == 'information_only' and '最适合你' not in actual


def test_information_source_recommendation_is_not_a_product_recommendation(env):
    question = '推荐查询行情的网站'
    assert not asks_personal_advice(question) and is_information_request(question)
    # No model recommendation is necessary to return a provider-neutral capability.
    actual, _, metadata = check(env, question, '可以查询行情工具支持的公开来源，并标注原始时间。')
    assert metadata is None and actual.startswith('可以查询')
