"""Backend receipts replace complete model drafts, including wrong account amounts."""
from copy import deepcopy
from datetime import timedelta
import json
import re
import pytest

from app.assistant.portfolio_delivery import render_portfolio_delivery
from app.business_clock import business_time
from app.db import db_conn
from app.portfolio_review import build_review
from app.portfolio_store import save_account
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import answer, result, run, turn
from test_portfolio_review import account, Market, NOW


def test_actual_runner_replaces_wrong_account_amount_and_trade_draft_without_repair(env):
    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '2000'})
    _, item = turn(env, '查看我的账户')
    raw = answer('账户里现在有100万元可用现金。今天全部买入测试基金。', suggestions=['买入100万元'])
    adapter = FakeAdapter([tool_call_response('read', 'read_portfolio_account', {}), raw])
    run(env, item, adapter)
    job, message = result(env, item['job_id'])
    assert job['status'] == 'succeeded' and len(adapter.calls) == 2
    assert '登记现金：2,000.00 元' in message['content']
    assert '100万元' not in message['content'] and '今天全部买入' not in message['content']
    assert message['payload']['suggestions'] == []
    assert message['payload']['portfolio_delivery']['model_draft_accepted'] is False
    assert message['payload']['answer_state']['delivery']['method'] == 'deterministic_account_receipt'
    assert message['payload']['answer_state']['required_task']['status'] == 'not_assessed'
    assert 'investment_advice' not in message['payload']
    with db_conn(env.db_path) as conn:
        event = conn.execute("SELECT detail_json FROM events WHERE job_id=? AND name='portfolio_draft_replaced'",
                             (item['job_id'],)).fetchone()
    detail = json.loads(event[0])
    assert detail['rejected_reply'] == '账户里现在有100万元可用现金。今天全部买入测试基金。'
    assert detail['raw_model_content'] == raw.message['content']
    assert detail['model_repair_attempted'] is False


def test_account_edit_during_model_draft_is_read_again_before_delivery(env):
    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '2000'})
    _, item = turn(env, '查看我的账户')

    def edited(messages):
        with db_conn(env.db_path) as conn:
            save_account(conn, {'expected_revision': 1, 'cash_amount': '3000'})
        return answer('现金为2000元。')

    adapter = FakeAdapter([tool_call_response('read', 'read_portfolio_account', {}), edited])
    run(env, item, adapter)
    _, message = result(env, item['job_id'])
    assert '登记现金：3,000.00 元' in message['content'] and '版本 2' in message['content']
    assert message['payload']['portfolio_delivery']['account_revision'] == 2


def test_missing_account_cannot_be_filled_by_a_model_draft(env):
    _, item = turn(env, '查看我的账户')
    adapter = FakeAdapter([tool_call_response('read', 'read_portfolio_account', {}),
                           answer('你有100万元基金持仓。')])
    run(env, item, adapter)
    _, message = result(env, item['job_id'])
    assert '还没有保存账户资料' in message['content']
    assert '100万元' not in message['content'] and '/portfolio' in message['content']


def test_without_current_account_tool_read_old_state_or_model_keys_cannot_trigger_receipt(env):
    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '2000'})
    _, item = turn(env, '你好')
    adapter = FakeAdapter([answer('你好。', portfolio_snapshot={'account': {'cash_amount': '1000000'}})])
    run(env, item, adapter)
    _, message = result(env, item['job_id'])
    assert message['content'] == '你好。'
    assert 'portfolio_delivery' not in message['payload']


def test_fresh_backend_review_retains_account_facts_and_execution_limits():
    saved = account()
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False, 'review_id': 'PRtest'})
    assert '登记资产合计：10,000.00 元' in text
    assert '易方达沪深300ETF联接A（110020）' in text
    assert '金额所属日期：2026-10-29' in text
    assert re.search(r'30(?:\.0+)? 个百分点', text)
    assert '费用' in text and '跟踪' in text
    assert metadata['review_stale'] is False and metadata['execution_ready'] is False
    assert '3,000.00' not in text  # Target gap must not become an order amount.


def test_expired_quote_blocks_old_actions_even_if_snapshot_boolean_says_fresh():
    saved = account()
    review = build_review(saved, Market(), NOW)
    review['items'][0]['reasons'] = ['OLD_ACTION_SENTINEL']
    with business_time(NOW + timedelta(minutes=16)):
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert metadata['review_stale'] is True
    assert 'OLD_ACTION_SENTINEL' not in text and '核对后评估再平衡' not in text
    assert '请手动刷新' in text and '登记持有金额 8,000.00 元' in text


def test_account_version_mismatch_cannot_reuse_old_review_actions():
    saved = account()
    review = build_review(saved, Market(), NOW)
    saved = {**saved, 'revision': 4}
    with business_time(NOW):
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert metadata['review_stale'] is True
    assert '核对后评估再平衡' not in text and '旧账户版本' in text


def test_unknown_cash_not_zero_and_user_label_cannot_create_markdown_link():
    saved = deepcopy(account())
    saved['cash_amount'] = None
    saved['holdings'][0]['name'] = '[点击](https://example.com) <script>'
    text, _ = render_portfolio_delivery({'account': saved, 'review': None, 'review_stale': True})
    assert '登记现金：未录入' in text and '暂不能计算完整账户合计' in text
    assert '[点击](https://example.com)' not in text and '<script>' not in text
    assert '8,000.00 元' in text


def test_partial_inputs_still_deliver_cost_observations_nav_and_a_plan():
    saved = deepcopy(account())
    saved.update(cash_amount=None, liquidity_reserve=None, purpose='', horizon_months=None,
                 max_loss_percent=5)
    saved['holdings'][0].update(nav_date=None, index_id=None, target_weight=None,
                                cost_amount='10000.00', shares=None)
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert metadata['review_stale'] is False
    assert metadata['analysis_capabilities']['snapshot_analysis'] is True
    assert metadata['analysis_capabilities']['fund_monitoring'] is True
    assert metadata['analysis_capabilities']['target_rebalance'] is False
    assert metadata['analysis_capabilities']['account_drawdown'] is False
    assert '已录入基金金额合计：8,000.00 元' in text
    assert '成本盈亏 -2000.00 元' in text
    assert '单位净值 1.6 元' in text and '2026-10-29' in text
    assert '逐基金建议与原因' in text
    assert '先补齐信息' not in text and '暂停加仓' not in text
    assert '亏损承受偏好，不能作为每只基金的成本止损线' in text
    assert '无法计算账户最大回撤' in text


def test_missing_one_fund_quote_preserves_other_fund_observations():
    from app.providers import ProviderError
    from test_portfolio_review import FUND

    saved, market = deepcopy(account()), Market()
    saved['holdings'].append({'id': 'H2', 'code': '000002', 'name': '另一只登记基金',
                              'amount': '2000.00', 'cost_amount': '2500.00',
                              'nav_date': None, 'index_id': None, 'target_weight': None})
    market.quotes['cn:fund:000002.OF'] = ProviderError('no_data', '测试替身缺少行情')
    with business_time(NOW):
        review = build_review(saved, market, NOW)
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert review['status'] == 'partial' and metadata['review_stale'] is False
    assert '易方达沪深300ETF联接A（110020）' in text
    assert '另一只登记基金（000002）' in text
    assert '单位净值 1.6 元' in text
    assert '成本盈亏 -500.00 元' in text
    assert '近期基金披露净值未通过可用性核对' in text
    assert metadata['analysis_capabilities']['fund_monitoring'] is True
    assert market.quotes[FUND]['ok'] is True


@pytest.mark.parametrize('version', ['portfolio-review-v1', 'portfolio-review-v2', 'portfolio-review-v3'])
def test_legacy_review_keeps_account_amounts_without_old_global_blocker_or_actions(version):
    saved = account()
    old_review = {'version': version, 'account_revision': saved['revision'],
                  'as_of': NOW.isoformat(), 'summary': '旧版分析结果',
                  'items': [{'code': '110020', 'name': saved['holdings'][0]['name'],
                             'action': 'pause_additions', 'reasons': ['OLD_SINGLE_FUND_STOP_LOSS']} ]}
    with business_time(NOW):
        text, metadata = render_portfolio_delivery({'account': saved, 'review': old_review,
                                                   'review_stale': False})
    assert metadata['review_stale'] is True
    assert '登记持有金额 8,000.00 元' in text
    assert 'OLD_SINGLE_FUND_STOP_LOSS' not in text and '暂缓新增' not in text
    assert '请手动刷新' in text


def test_saved_actions_lead_holdings_and_each_decision_keeps_its_change_conditions():
    saved = account()
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        review['summary'] = '今天暂不新增投入，原因和调整条件如下。'
        review['priorities'] = [{'id': 'cash', 'title': '今天暂不新增投入',
                                 'summary': '这里是后端保存的独立资金约束。',
                                 'next_step': '先保留现有现金。',
                                 'trigger': '现金足以覆盖预留后，再判断新增配置。',
                                 'evidence': ['登记现金 2000.00 元。'],
                                 'scope_codes': ['110020'], 'priority': 'high', 'kind': 'cash'}]
        review['items'][0]['decision'] = {'title': '保持当前持仓，暂不加仓',
                                         'summary': '仅比较登记金额和你保存的目标。',
                                         'next_step': '本次不新增申购。',
                                         'trigger': '下一次有效行情改变趋势条件时调整。',
                                         'basis': ['后端保存的偏离依据。']}
        review['items'][0]['reasons'] = ['OLD_WATCH_FALLBACK']
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert text.index('今天暂不新增投入') < text.index('登记持有金额')
    assert '本次操作建议' in text and '优先复核事项' not in text
    assert '保持当前持仓，暂不加仓' in text and '后端保存的偏离依据' in text
    assert '怎么做：本次不新增申购' in text
    assert '什么情况下调整：现金足以覆盖预留后' in text
    assert '什么情况下调整：下一次有效行情改变趋势条件时调整' in text
    assert 'OLD_WATCH_FALLBACK' not in text
    assert '观察披露净值，复核持仓变化' not in text
    assert metadata['priorities_delivered'] == 1
    assert metadata['execution_ready'] is False


@pytest.mark.parametrize('status, displayed', [('available', True), ('stale', False), ('unavailable', False)])
def test_historical_trend_keeps_actual_period_and_date_without_claiming_today_return(status, displayed):
    saved = account()
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        review['items'][0]['trend'] = {'status': status, 'latest_date': '2026-10-29',
                                     'return_20d': 2.5, 'return_60d': -1.2,
                                     'ma20_gap_percent': '0.82', 'ma60_gap_percent': float('nan')}
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review, 'review_stale': False})
    assert ('近 20 个披露期变化 +2.50%' in text) is displayed
    if displayed:
        assert '趋势数据截至 2026-10-29' in text
        assert '近 60 个披露期变化 -1.20%' in text
        assert '相对 20 期均线 +0.82%' in text
        assert '不是账户收益或今日涨跌' in text
        assert 'nan' not in text.lower()
    assert metadata['execution_ready'] is False


def test_distinct_decisions_preserve_the_actual_cash_constraint():
    saved = deepcopy(account())
    saved['liquidity_reserve'] = '3000.00'
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert review['items'][0]['action'] == 'pause_additions'
    assert '登记现金不足以覆盖预留资金' in text
    assert '暂缓新增投资' in text
    assert '登记现金：2,000.00 元' in text
    assert metadata['execution_ready'] is False


def test_stale_review_cannot_deliver_saved_priorities_or_decision_titles():
    saved = account()
    review = build_review(saved, Market(), NOW)
    review['priorities'] = [{'title': 'STALE_PRIORITY', 'next_step': 'OLD_NEXT_STEP'}]
    review['items'][0]['decision'] = {'title': 'STALE_DECISION', 'summary': 'OLD_SUMMARY'}
    with business_time(NOW + timedelta(minutes=16)):
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert metadata['review_stale'] is True
    assert all(marker not in text for marker in ('STALE_PRIORITY', 'OLD_NEXT_STEP',
                                                'STALE_DECISION', 'OLD_SUMMARY'))
    assert '登记持有金额 8,000.00 元' in text


def test_saved_priority_text_is_escaped_and_excess_entries_are_bounded():
    saved = account()
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        review['priorities'] = [{'title': '[点击](https://example.com) <script>',
                                 'summary': '已有记录', 'evidence': ['**记录**'],
                                 'scope_codes': ['110020', '<script>']}] * 8 + [{'title': 'EXCESS_PRIORITY'}]
        review['items'][0]['decision'] = {'title': '<script>基金记录', 'basis': ['[外链](https://example.com)']}
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review,
                                                   'review_stale': False})
    assert metadata['priorities_delivered'] == 8
    assert 'EXCESS_PRIORITY' not in text and '<script>' not in text
    assert '另有 1 组建议，请在账户页查看完整结果' in text
    assert '[点击](https://example.com)' not in text and '[外链](https://example.com)' not in text
    assert '涉及基金：110020' in text


def test_a_sixth_data_unavailable_group_cannot_disappear_behind_other_actions():
    saved = account()
    with business_time(NOW):
        review = build_review(saved, Market(), NOW)
        review['priorities'] = [{'title': f'后端建议第 {i + 1} 组', 'summary': '已保存的方向与理由。'}
                                for i in range(5)] + [{'title': '最后一组暂不给买卖方向',
                                                     'summary': '该基金历史数据缺失。'}]
        text, metadata = render_portfolio_delivery({'account': saved, 'review': review, 'review_stale': False})
    assert metadata['priorities_delivered'] == 6
    assert text.index('最后一组暂不给买卖方向') < text.index('持仓记录：')
    assert '该基金历史数据缺失' in text
