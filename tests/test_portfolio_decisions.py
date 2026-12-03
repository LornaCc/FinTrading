"""Daily guidance must respond to history, not cosmetic loss ranking."""
from copy import deepcopy
import pytest
from app.portfolio_decisions import enrich_decisions, DECISION_SCOPE


def fixture(signals=('strong', 'weak', 'mixed', None)):
    account = {'cash_amount': '1000', 'liquidity_reserve': '100', 'horizon_months': 24,
               'max_loss_percent': 5, 'holdings': []}
    review = {'items': []}
    for index, signal in enumerate(signals):
        code = str(900000 + index)
        review['items'].append({'code': code, 'name': '合成基金' + code, 'pnl': '-999',
            'value': '100', 'action': 'watch', 'fund_monitoring_available': True,
            'trend': {'status': 'available' if signal else 'unavailable', 'signal': signal,
                'latest_date': '2026-10-30', 'return_20d': -2 if signal == 'weak' else 2,
                'return_60d': -5 if signal == 'weak' else 5, 'ma20_gap_percent': -1,
                'ma60_gap_percent': -2, 'reason': '历史数据未取得'}})
    return review, account


def test_actions_answer_user_without_assigning_research_tasks():
    review, account = fixture()
    before = deepcopy(account)
    enrich_decisions(review, account)
    assert [i['action'] for i in review['items']] == ['hold', 'consider_reduce', 'hold', 'data_unavailable']
    assert account == before
    assert review['decision_scope'] == DECISION_SCOPE
    for item in review['items']:
        assert item['decision']['trigger'] and item['decision']['basis'] and item['decision']['next_step']
        assert '复核' not in item['decision']['title']
        assert '检查购买理由' not in item['decision']['next_step']
    assert review['strategy']['validated'] is False
    assert review['status'] == 'partial'


def test_cost_losses_alone_do_not_produce_buy_or_sell_direction():
    review, account = fixture((None, None))
    review['items'][1]['pnl'] = '99999'
    enrich_decisions(review, account)
    assert {i['action'] for i in review['items']} == {'data_unavailable'}
    assert all('不代表已经确认应继续持有' in i['decision']['summary'] for i in review['items'])


@pytest.mark.parametrize('patch,expected', [({'cash_amount': '0'}, 'pause_additions'),
    ({'max_loss_percent': 0}, 'consider_reduce'), ({'horizon_months': 6}, 'pause_additions')])
def test_known_constraints_dominate_strong_trend(patch, expected):
    review, account = fixture(('strong',))
    account.update(patch)
    enrich_decisions(review, account)
    assert review['items'][0]['action'] == expected


def test_missing_fields_do_not_block_history_based_direction():
    review, account = fixture(('strong', 'weak'))
    for key in account:
        if key != 'holdings': account[key] = None
    enrich_decisions(review, account)
    assert [i['action'] for i in review['items']] == ['hold', 'consider_reduce']


def test_increase_requires_positive_trend_confirmed_underweight_and_known_funding():
    review, account = fixture(('strong',))
    item = review['items'][0]
    item.update(action='check_rebalance', target_review_available=True, target_action_available=True, deviation=-10)
    enrich_decisions(review, account)
    assert item['action'] == 'consider_add'
    for change in ('cash', 'target', 'trend'):
        copy, acc = fixture(('strong',))
        copy['items'][0].update(action='check_rebalance', target_review_available=True, target_action_available=True, deviation=-10)
        if change == 'cash': acc['cash_amount'] = None
        if change == 'target': copy['items'][0]['target_action_available'] = False
        if change == 'trend': copy['items'][0]['trend']['status'] = 'stale'
        enrich_decisions(copy, acc)
        assert copy['items'][0]['action'] != 'consider_add'


def test_user_target_can_support_reduction_without_making_up_market_signal():
    review, account = fixture((None,))
    review['items'][0].update(action='check_rebalance', target_review_available=True, target_action_available=True, deviation=10)
    enrich_decisions(review, account)
    assert review['items'][0]['action'] == 'consider_reduce'
    assert '你设定的目标' in review['items'][0]['decision']['summary']
    assert '走势偏弱' not in review['items'][0]['decision']['summary']


def test_identity_failure_overrides_even_plausible_trend_data():
    review, account = fixture(('strong',))
    review['items'][0]['fund_monitoring_available'] = False
    enrich_decisions(review, account)
    assert review['items'][0]['action'] == 'data_unavailable'


def test_groups_keep_every_fund_and_stable_different_actions():
    review, account = fixture(('strong', 'weak', 'mixed', None, 'weak'))
    enrich_decisions(review, account)
    saved = deepcopy(review)
    enrich_decisions(review, account)
    assert review == saved
    assert sorted(code for p in review['priorities'] for code in p['scope_codes']) == sorted(i['code'] for i in review['items'])
    assert review['priorities'][0]['action'] == 'consider_reduce'
    assert all('scope_codes' in p and p['trigger'] for p in review['priorities'])


def test_empty_account_does_not_invent_advice():
    review, account = fixture(())
    enrich_decisions(review, account)
    assert review['priorities'] == [] and review['status'] == 'empty'
