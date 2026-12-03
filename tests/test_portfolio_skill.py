"""The independently authored account skill is actually loaded on relevant turns."""
from fake_adapter import FakeAdapter
from test_assistant import answer, run, turn


def test_account_analysis_skill_is_loaded_only_for_account_topic(env):
    _, account_turn = turn(env, '查看我的持仓账户')
    account_adapter = FakeAdapter([answer('请先在我的账户中填写基金代码和持仓金额。')])
    run(env, account_turn, account_adapter)
    prompt = account_adapter.calls[0]['messages'][0]['content']
    assert '# Skill: 场外基金账户分析' in prompt
    assert '目标差额只是静态配置算术' in prompt
    assert '缺失信息按能力处理，不作为所有分析的前置条件' in prompt
    assert '缺指数仍可观察基金披露净值' in prompt
    assert '账户风险偏好不可转换成单只基金的止损线' in prompt
    assert '先交付已经有依据的操作建议和理由' in prompt
    assert '分析由 agent 完成' in prompt
    assert '建议怎么做—为什么—什么情况下调整' in prompt
    assert '不要用统一 action 标签覆盖不同结论' in prompt
    assert '成本亏损不证明趋势恶化' in prompt
    assert 'strategy_validated=false 表示尚无收益回测验证' in prompt
    assert '缺少有效历史行情时要直说该项方向无法判断' in prompt
    assert '20/60 披露期指标不是“今日涨跌”' in prompt
    _, general_turn = turn(env, '你好')
    general_adapter = FakeAdapter([answer('你好。')])
    run(env, general_turn, general_adapter)
    assert '# Skill: 场外基金账户分析' not in general_adapter.calls[0]['messages'][0]['content']
