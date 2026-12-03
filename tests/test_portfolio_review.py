"""Offline observation doubles; none of these are real investment conclusions."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import json

import pytest

from app.portfolio_review import build_review, REVIEW_VERSION
from app.providers import ProviderError


NOW = datetime.fromisoformat('2026-10-30T14:30:00+08:00')
FUND = 'cn:fund:110020.OF'
INDEX = 'cn:index:000300.SH'


def account():
    return {'revision': 3, 'cash_amount': '2000.00', 'liquidity_reserve': '1000.00',
            'horizon_months': 24, 'max_loss_percent': 20, 'purpose': '长期投资',
            'band_percent': 5, 'max_daily_trade_amount': '100.00', 'holdings': [
                {'id': 'H1', 'code': '110020', 'name': '易方达沪深300ETF联接A', 'amount': '8000.00',
                 'cost_amount': '7000.00', 'shares': '5000.000000', 'nav_date': '2026-10-29',
                 'index_id': INDEX, 'target_weight': 50, 'buy_date': '2026-09-01'}]}


class Market:
    def __init__(self):
        self.calls = []
        self.history_calls = []
        self.histories = {}
        self.quotes = {
            FUND: {'ok': True, 'quote': {'instrument_id': FUND, 'code': '110020', 'asset_type': 'fund',
                'name': '易方达沪深300ETF联接A', 'kind': 'disclosed_nav', 'unit': 'CNY',
                'value': 1.6, 'change_percent': -1.2, 'as_of': '2026-10-29',
                'fetched_at': '2026-10-30T14:29:00+08:00', 'source_name': '测试公开来源',
                'source_url': 'https://example.com/fund/110020'}},
            INDEX: {'ok': True, 'quote': {'instrument_id': INDEX, 'code': '000300', 'asset_type': 'index',
                'name': '沪深300', 'kind': 'index_level', 'unit': 'points', 'value': 4000,
                'change_percent': -1.8, 'as_of': '2026-10-30T14:29:00+08:00',
                'fetched_at': '2026-10-30T14:29:00+08:00', 'source_name': '测试公开来源',
                'source_url': 'https://example.com/index/000300'}},
        }

    def get_quote(self, identity):
        self.calls.append(identity)
        value = self.quotes[identity]
        if isinstance(value, Exception):
            raise value
        return deepcopy(value)

    def get_fund_history(self, identity):
        self.history_calls.append(identity)
        value = self.histories.get(identity)
        if isinstance(value, Exception):
            raise value
        return deepcopy(value) if value is not None else history(self.quotes[identity]['quote'])


def history(quote, daily_change='0'):
    """Synthetic 61-day source history; NAV and growth agree for this double."""
    end = datetime.fromisoformat(quote['as_of']).date()
    rate = Decimal(1) + Decimal(daily_change) / 100
    latest = Decimal(str(quote['value']))
    rows = [{'date': (end - timedelta(days=60 - i)).isoformat(),
             'nav': str(latest / rate ** (60 - i)), 'change_percent': daily_change}
            for i in range(61)]
    return {'ok': True, 'instrument_id': quote['instrument_id'], 'code': quote['code'],
            'name': quote['name'], 'fetched_at': quote['fetched_at'],
            'source_name': 'TEST DOUBLE historical disclosure',
            'source_url': f'https://fund.eastmoney.com/pingzhongdata/{quote["code"]}.js', 'rows': rows}


def test_arithmetic_separates_user_values_nav_and_non_executable_target_gap():
    saved, market = account(), Market()
    before = deepcopy(saved)
    market.quotes[FUND]['quote']['value'] = 2.2
    review = build_review(saved, market, NOW)
    item = review['items'][0]
    assert saved == before
    assert review['total_assets'] == '10000.00' and review['holdings_value'] == '8000.00'
    assert review['available_cash'] == '1000.00'
    assert item['value'] == '8000.00' and item['nav_estimated_value'] == '11000.00'
    assert item['value_date'] == item['nav_estimated_value_date'] == '2026-10-29'
    assert item['weight'] == 80 and item['target'] == 50 and item['deviation'] == 30
    assert item['target_gap_amount'] == '-3000.00' and item['pnl'] == '1000.00'
    assert item['observation_action'] == 'check_rebalance'
    assert item['action'] == 'consider_reduce' and item['conditional_amount'] is None
    assert any('费率' in text for text in item['requirements'])
    assert review['execution_ready'] is False and review['model_calls'] == 0
    assert review['account_revision'] == 3 and review['as_of'] == NOW.isoformat()
    assert market.calls == [FUND, INDEX]
    assert market.history_calls == [FUND]
    json.dumps(review, allow_nan=False)


def test_index_move_is_not_a_buy_signal_and_never_becomes_nav():
    saved, market = account(), Market()
    saved['holdings'][0]['target_weight'] = 80
    market.quotes[INDEX]['quote']['change_percent'] = -25
    first = build_review(saved, market, NOW)
    market.quotes[INDEX]['quote']['change_percent'] = 25
    second = build_review(saved, market, NOW)
    for review in (first, second):
        assert review['items'][0]['action'] == 'hold'
        assert review['items'][0]['nav_estimated_value'] == '8000.00'
        assert review['items'][0]['fund_quote']['value'] == 1.6
    assert first['items'][0]['target_gap_amount'] == second['items'][0]['target_gap_amount'] == '0.00'


def test_index_close_valuation_rolls_from_saved_amount_once_and_keeps_actual_amounts():
    saved, market = account(), Market()
    saved['holdings'][0]['nav_date'] = '2026-10-27'
    before = deepcopy(saved)
    dates = [date(2026, 10, day) for day in (27, 29, 30)]
    requests = []

    def index_closes(identity, start, end):
        requests.append((identity, start, end))
        return {'instrument_id': identity, 'name': '沪深300', 'source_name': '测试日线',
                'source_url': 'https://example.com/index',
                'closes': {day: Decimal(close) for day, close in zip(dates, (4000, 3800, 4100)) if day <= end}}

    market.get_index_closes = index_closes
    closed = NOW.replace(hour=16)
    review = build_review(saved, market, closed)
    valuation = review['index_valuation']
    assert saved == before and review['total_assets'] == '10000.00'
    assert valuation['covered_value'] == '8200.00'
    assert valuation['estimated_account_value'] == '10200.00'
    assert valuation['rows'][0]['base_date'] == '2026-10-27'
    assert valuation['rows'][0]['valuation_date'] == '2026-10-30'
    assert valuation['rows'][0]['estimated_change'] == '200.00'
    assert requests == [(INDEX, date(2026, 10, 13), date(2026, 10, 30))]
    assert build_review(saved, market, closed)['index_valuation'] == valuation
    intraday = build_review(saved, market, NOW)['index_valuation']
    assert intraday['valuation_date'] == '2026-10-29' and intraday['covered_value'] == '7600.00'


def test_index_close_valuation_rebases_an_operation_and_does_not_fill_missing_holdings():
    saved, market = account(), Market()
    saved['holdings'][0].update(amount='5000.00', nav_date='2026-10-29')
    saved['holdings'].append(dict(saved['holdings'][0], id='H2', nav_date=None))
    market.get_index_closes = lambda identity, start, end: {
        'instrument_id': identity, 'name': '沪深300', 'source_name': '测试日线',
        'source_url': 'https://example.com/index',
        'closes': {date(2026, 10, 29): Decimal(4000), date(2026, 10, 30): Decimal(3920)}}
    valuation = build_review(saved, market, NOW.replace(hour=16))['index_valuation']
    assert valuation['status'] == 'partial' and valuation['covered_count'] == 1
    assert valuation['covered_value'] == '4900.00' and valuation['estimated_account_value'] is None
    assert '金额所属日' in valuation['rows'][1]['reason']


def test_absent_account_has_no_market_requests_or_model_calls():
    market = Market()
    result = build_review({'revision': 0, 'holdings': []}, market, NOW)
    assert result['status'] == 'empty' and result['total_assets'] is None
    assert result['items'] == [] and market.calls == [] and market.history_calls == [] and result['model_calls'] == 0


@pytest.mark.parametrize('field', ['cash_amount', 'liquidity_reserve', 'horizon_months', 'max_loss_percent', 'purpose'])
def test_missing_account_information_only_limits_dependent_capability(field):
    saved = account(); saved[field] = None
    result = build_review(saved, Market(), NOW)
    assert result['status'] == 'ready' and result['missing']
    assert result['capabilities']['snapshot_analysis'] is True
    assert result['capabilities']['fund_monitoring'] is True
    assert result['capabilities']['target_rebalance'] is (field != 'cash_amount')
    assert result['items'][0]['observation_action'] == ('watch' if field == 'cash_amount' else 'check_rebalance')
    assert result['items'][0]['action'] == ('hold' if field == 'cash_amount' else 'consider_reduce')
    assert result['capabilities']['fund_trends'] is True
    assert result['items'][0]['conditional_amount'] is None
    if field == 'cash_amount':
        assert result['total_assets'] is None and result['items'][0]['weight'] is None


@pytest.mark.parametrize('field,value', [('max_loss_percent', 0), ('horizon_months', 3), ('cash_amount', '500.00')])
def test_confirmed_constraints_take_priority_over_index_and_target_gap(field, value):
    saved = account(); saved[field] = value
    saved['holdings'][0]['target_weight'] = 95
    result = build_review(saved, Market(), NOW)
    assert result['items'][0]['observation_action'] == 'pause_additions'
    assert result['items'][0]['action'] == ('consider_reduce' if field == 'max_loss_percent' else 'pause_additions')
    assert result['items'][0]['conditional_amount'] is None


@pytest.mark.parametrize('value', [None, '2026-10-01', '2026-10-31'])
def test_missing_old_or_future_account_valuation_date_is_not_current(value):
    saved = account(); saved['holdings'][0]['nav_date'] = value
    result = build_review(saved, Market(), NOW)
    assert result['status'] == 'ready'
    assert result['items'][0]['observation_action'] == 'watch'
    assert result['items'][0]['action'] == 'hold'
    assert result['items'][0]['target_review_available'] is False
    assert result['items'][0]['observations'] and result['items'][0]['reasons']
    assert result['capabilities']['snapshot_analysis'] is True


@pytest.mark.parametrize('field,value', [
    ('instrument_id', 'cn:index:000001.SH'), ('code', '000001'), ('asset_type', 'stock'),
    ('kind', 'price'), ('unit', 'CNY'), ('value', float('nan')), ('value', 0),
    ('value', float('inf')), ('as_of', '2026-10-30T14:31:00+08:00'),
    ('as_of', '2026-10-30T14:29:00'), ('fetched_at', '2026-10-30T14:31:00+08:00'),
    ('source_name', ''), ('source_url', None), ('source_url', 'javascript:alert(1)'),
    ('source_url', 'https://:secret@example.com/fund'),
])
def test_invalid_index_metadata_is_not_accepted(field, value):
    market = Market(); market.quotes[INDEX]['quote'][field] = value
    result = build_review(account(), market, NOW)
    assert result['items'][0]['index_quote']['status'] == 'invalid'
    assert result['status'] == 'partial'
    assert result['items'][0]['observation_action'] == 'check_rebalance'
    assert result['items'][0]['action'] == 'consider_reduce'  # User's verified target remains analyzable.
    assert any('不作为当日交易触发' in note for note in result['items'][0]['limitations'])
    assert not any('点位' in note for note in result['items'][0]['observations'])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('moment,quote_time', [
    ('2026-10-30T14:30:00+08:00', '2026-10-29T15:00:00+08:00'),
    ('2026-10-30T14:30:00+08:00', '2026-10-30T14:00:00+08:00'),
    ('2026-10-31T14:30:00+08:00', '2026-10-31T14:29:00+08:00'),
    ('2026-10-30T16:00:00+08:00', '2026-10-30T15:59:00+08:00'),
    ('2026-10-30T12:00:00+08:00', '2026-10-30T11:59:00+08:00'),
])
def test_stale_weekend_and_outside_session_indices_never_trigger_today(moment, quote_time):
    now = datetime.fromisoformat(moment)
    market = Market(); market.quotes[INDEX]['quote'].update(as_of=quote_time, fetched_at=moment)
    market.quotes[FUND]['quote']['fetched_at'] = moment
    result = build_review(account(), market, now)
    assert result['items'][0]['index_quote']['status'] == 'stale'
    assert result['items'][0]['observation_action'] == 'check_rebalance' and result['status'] == 'partial'
    assert result['items'][0]['action'] == 'consider_reduce'
    assert any('不作为当日交易触发' in note for note in result['items'][0]['limitations'])
    assert not any('点位' in note for note in result['items'][0]['observations'])
    assert result['items'][0]['conditional_amount'] is None


@pytest.mark.parametrize('mutation', ['future_nav', 'unknown_fund', 'wrong_code', 'wrong_name', 'money_fund'])
def test_fund_identity_and_nav_are_not_assumed(mutation):
    market = Market()
    if mutation == 'future_nav':
        market.quotes[FUND]['quote']['as_of'] = '2026-10-31'
    elif mutation == 'unknown_fund':
        market.quotes[FUND] = ProviderError('instrument_not_found', 'unknown')
    elif mutation == 'wrong_code':
        market.quotes[FUND]['quote']['code'] = '110021'
    elif mutation == 'wrong_name':
        market.quotes[FUND]['quote']['name'] = '易方达沪深300ETF联接C'
    else:
        market.quotes[FUND]['quote']['kind'] = 'seven_day_yield'
    result = build_review(account(), market, NOW)
    assert result['items'][0]['observation_action'] == 'watch'
    assert result['items'][0]['action'] == 'data_unavailable'
    assert market.history_calls == []
    assert result['items'][0]['conditional_amount'] is None


def test_unset_target_is_not_replaced_by_an_automatic_allocation():
    saved = account(); saved['holdings'][0]['target_weight'] = None
    result = build_review(saved, Market(), NOW)
    assert result['items'][0]['target'] is None
    assert result['items'][0]['target_gap_amount'] is None
    assert result['items'][0]['observation_action'] == 'watch' and result['status'] == 'ready'
    assert result['items'][0]['action'] == 'hold'
    assert result['capabilities']['target_rebalance'] is False
    assert result['capabilities']['fund_monitoring'] is True


def test_shared_index_is_fetched_once_and_missing_cost_stays_unknown():
    saved, market = account(), Market()
    second = deepcopy(saved['holdings'][0]);second.update(id='H2', code='110021', name='另一份额', target_weight=10, cost_amount=None)
    saved['holdings'].append(second)
    other = deepcopy(market.quotes[FUND]); other['quote'].update(instrument_id='cn:fund:110021.OF',code='110021',name='另一份额')
    market.quotes['cn:fund:110021.OF'] = other
    result = build_review(saved, market, NOW)
    assert market.calls.count(INDEX) == 1
    assert result['total_assets'] == '18000.00'  # Cash is counted once.
    assert result['items'][1]['pnl'] is None


def test_cost_loss_does_not_use_account_preference_as_individual_stop_loss():
    saved = account(); saved['holdings'][0]['cost_amount'] = '12000.00'
    result = build_review(saved, Market(), NOW)
    item = result['items'][0]
    assert item['observation_action'] == 'check_rebalance' and item['pnl'] == '-4000.00'
    assert item['action'] == 'consider_reduce'
    assert '目标' in item['decision']['summary']  # Allocation, not cost loss, supplies the reason.
    assert any('不能作为每只基金的成本止损线' in note for note in result['account_observations'])
    assert result['capabilities']['account_drawdown'] is False


def test_clock_advances_while_live_fetch_is_not_mistaken_for_future_data(monkeypatch):
    market = Market()
    for quote in market.quotes.values():
        quote['quote']['fetched_at'] = (NOW + timedelta(seconds=2)).isoformat()
    market.quotes[INDEX]['quote']['as_of'] = (NOW + timedelta(seconds=1)).isoformat()
    ticks = iter([NOW, NOW + timedelta(seconds=3), NOW + timedelta(seconds=4),
                  NOW + timedelta(seconds=5), NOW + timedelta(seconds=6)])
    monkeypatch.setattr('app.portfolio_review.business_now', lambda tz: next(ticks))
    result = build_review(account(), market)
    assert result['items'][0]['fund_quote']['status'] == 'disclosed'
    assert result['items'][0]['index_quote']['status'] == 'available'
    assert result['items'][0]['trend']['status'] == 'available'
    assert result['as_of'] == (NOW + timedelta(seconds=6)).isoformat()


def test_default_provider_has_request_and_time_bounds(env, monkeypatch):
    market = Market()
    def make(settings, *, deadline, request_budget):
        assert settings.provider_timeout == 3 and settings.provider_retries == 0
        assert settings.provider_cache_ttl == 0
        assert request_budget.maximum == 150 and deadline > 0
        return market
    monkeypatch.setattr('app.portfolio_review.DomesticMarketProvider', make)
    build_review(account(), now=NOW)
    assert len(market.calls) == 2


def test_code_and_amount_alone_gets_market_analysis_and_direct_guidance():
    saved = {'holdings': [{'code': '110020', 'amount': '8000.00'}]}
    market = Market()
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert market.calls == [FUND]
    assert result['status'] == 'ready'
    assert result['version'] == REVIEW_VERSION
    assert result['capabilities'] == {'snapshot_analysis': True, 'fund_monitoring': True,
        'target_rebalance': False, 'account_drawdown': False, 'trade_sizing': False, 'fund_trends': True}
    assert item['name'] == market.quotes[FUND]['quote']['name']
    assert item['value_time_status'] == 'undated' and item['value_date'] is None
    assert item['weight'] is None and item['holding_weight'] == 100
    assert item['pnl'] is None and item['nav_estimated_value'] is None
    assert any('8000.00' in note and '快照' in note for note in item['observations'])
    assert any('2026-10-29' in note and '1.6' in note for note in item['observations'])
    assert any('后续披露更新' in reason for reason in item['reasons'])
    assert item['observation_action'] == 'watch'
    assert item['action'] == 'hold' and item['conditional_amount'] is None
    assert item['trend']['status'] == 'available' and item['decision']['trigger']
    assert not any('先补齐' in reason for reason in item['reasons'])


def test_optional_target_index_purpose_shares_do_not_block_other_capabilities():
    saved, market = account(), Market()
    saved['purpose'] = None
    saved['holdings'][0].update(target_weight=None, index_id=None, shares=None)
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert result['status'] == 'ready' and result['missing']
    assert result['capabilities']['snapshot_analysis'] and result['capabilities']['fund_monitoring']
    assert not result['capabilities']['target_rebalance']
    assert market.calls == [FUND]
    assert item['pnl'] == '1000.00' and item['weight'] == 80
    assert item['target_gap_amount'] is None and item['deviation'] is None
    assert item['nav_estimated_value'] is None
    assert any('未选择监测指数' in note for note in item['limitations'])
    assert not any('资金用途' in note or '目标仓位' in note for note in item['requirements'])


@pytest.mark.parametrize('other_change,action', [('0', 'hold'), ('0.5', 'hold'), ('-0.5', 'consider_reduce')])
def test_undated_account_denominator_allows_target_arithmetic_but_only_trend_can_give_direction(other_change, action):
    saved, market = account(), Market()
    saved['holdings'][0]['nav_date'] = None
    other_id = 'cn:fund:110021.OF'
    second = deepcopy(saved['holdings'][0])
    second.update(id='H2', code='110021', name='另一份额', nav_date='2026-10-29',
                  target_weight=10, index_id=None)
    saved['holdings'].append(second)
    market.quotes[other_id] = deepcopy(market.quotes[FUND])
    market.quotes[other_id]['quote'].update(instrument_id=other_id, code='110021', name='另一份额')
    market.histories[other_id] = history(market.quotes[other_id]['quote'], other_change)
    result = build_review(saved, market, NOW)
    first, second = result['items']
    assert result['status'] == 'ready' and result['capabilities']['target_rebalance']
    assert first['observation_action'] == 'watch' and not first['target_review_available']
    assert second['observation_action'] == 'check_rebalance' and second['target_review_available']
    assert first['target_action_available'] is False and second['target_action_available'] is False
    assert first['action'] == 'hold' and second['action'] == action
    assert '高于你设定的目标' not in second['decision']['summary']
    if action == 'consider_reduce':
        assert second['trend']['signal'] == 'weak' and '走势同时偏弱' in second['decision']['summary']
    assert second['target_gap_amount'] == '-6200.00'
    assert any('录入金额汇总' in note for note in second['limitations'])
    assert any('不是今日市值' in note for note in result['account_observations'])


def test_different_recent_account_dates_cannot_supply_a_target_trade_direction():
    saved, market = account(), Market()
    other_id = 'cn:fund:110021.OF'
    other = deepcopy(saved['holdings'][0])
    other.update(id='H2', code='110021', name='另一份额', nav_date='2026-10-28', target_weight=10)
    saved['holdings'].append(other)
    market.quotes[other_id] = deepcopy(market.quotes[FUND])
    market.quotes[other_id]['quote'].update(instrument_id=other_id, code='110021', name='另一份额')
    result = build_review(saved, market, NOW)
    assert all(item['target_review_available'] for item in result['items'])
    assert not any(item['target_action_available'] for item in result['items'])
    assert all(item['action'] == 'hold' for item in result['items'])


def test_thirteen_synthetic_funds_with_high_cash_and_five_percent_preference_are_not_stop_losses():
    # Synthetic fixtures reproduce the account shape without retaining private positions.
    saved, market = account(), Market()
    saved.update(cash_amount='60000.00', liquidity_reserve=None, max_loss_percent=5,
                 horizon_months=24, purpose=None, holdings=[])
    for i in range(13):
        code = str(900000 + i)
        identity = f'cn:fund:{code}.OF'
        name = f'合成测试基金{i}C'
        saved['holdings'].append({'id': str(i), 'code': code, 'name': name,
            'amount': '900.00' if i < 12 else '1074.18',
            'cost_amount': '1000.00' if i < 12 else '1500.00'})
        market.quotes[identity] = deepcopy(market.quotes[FUND])
        market.quotes[identity]['quote'].update(instrument_id=identity, code=code, name=name)
    result = build_review(saved, market, NOW)
    assert result['holdings_value'] == '11874.18' and result['total_assets'] == '71874.18'
    assert result['status'] == 'ready' and len(market.calls) == 13
    assert all(item['observation_action'] == 'watch' and item['pnl_percent'] < -5 for item in result['items'])
    assert all(item['action'] == 'hold' for item in result['items'])
    assert len(market.history_calls) == 13
    assert all(item['conditional_amount'] is None and item['observations'] and item['reasons'] for item in result['items'])
    assert result['capabilities']['account_drawdown'] is False
    assert any('5.0%' in note and '不能作为每只基金' in note for note in result['account_observations'])
    assert any('现金占账户' in note for note in result['account_observations'])
    assert any('合成测试基金12C 1074.18' in note for note in result['account_observations'])
    json.dumps(result, allow_nan=False)


def test_unavailable_fund_preserves_snapshot_analysis_without_using_stale_nav():
    saved, market = account(), Market()
    saved['holdings'][0].update(index_id=None, target_weight=None, nav_date=None)
    market.quotes[FUND]['quote']['as_of'] = '2026-10-01'
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert result['status'] == 'partial'
    assert result['capabilities']['snapshot_analysis'] is True
    assert result['capabilities']['fund_monitoring'] is False
    assert item['fund_quote']['status'] == 'stale'
    assert item['nav_estimated_value'] is None and item['target_review_available'] is False
    assert any('8000.00' in reason and '复核基准' in reason for reason in item['reasons'])
    assert not any('已披露' in note for note in item['observations'])


def test_mismatched_fund_name_does_not_supply_nav_value_or_monitoring():
    saved, market = account(), Market()
    market.quotes[FUND]['quote']['name'] = '错误份额C'
    result = build_review(saved, market, NOW)
    assert result['status'] == 'partial'
    assert result['capabilities']['fund_monitoring'] is False
    assert result['items'][0]['nav_estimated_value'] is None
    assert result['items'][0]['target_review_available'] is False


@pytest.mark.parametrize('daily_change,signal,action', [
    ('0.5', 'strong', 'hold'), ('-0.5', 'weak', 'consider_reduce'), ('0', 'mixed', 'hold'),
])
def test_history_drives_direct_guidance_without_optional_account_inputs(daily_change, signal, action):
    saved = {'revision': 1, 'holdings': [{'code': '110020', 'amount': '8000.00'}]}
    market = Market()
    market.histories[FUND] = history(market.quotes[FUND]['quote'], daily_change)
    before = deepcopy(saved)
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert saved == before and market.history_calls == [FUND]
    assert result['status'] == 'ready'
    assert item['trend']['status'] == 'available' and item['trend']['signal'] == signal
    assert item['action'] == action == item['decision']['action']
    assert item['decision']['summary'] and item['decision']['trigger'] and item['decision']['next_step']
    assert all('复核' not in item['decision'][key] for key in ('title', 'summary', 'next_step', 'trigger'))
    assert item['conditional_amount'] is None and result['execution_ready'] is False
    assert result['strategy']['validated'] is False
    assert item['trend']['return_20d'] == pytest.approx(((1 + float(daily_change) / 100) ** 20 - 1) * 100, abs=.00005)
    assert result['priorities'][0]['action'] == action


def test_strong_trend_can_support_adding_only_with_user_target_and_funding_conditions():
    saved, market = account(), Market()
    saved['holdings'][0]['target_weight'] = 95
    market.histories[FUND] = history(market.quotes[FUND]['quote'], '0.5')
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert item['observation_action'] == 'check_rebalance'
    assert item['trend']['signal'] == 'strong'
    assert item['action'] == 'consider_add' and '低于你的目标 15.00 个百分点' in item['decision']['summary']
    assert item['conditional_amount'] is None and result['execution_ready'] is False
    saved['holdings'][0]['target_weight'] = None
    without_target = build_review(saved, market, NOW)
    assert without_target['items'][0]['action'] == 'hold'
    assert without_target['items'][0]['target'] is None


@pytest.mark.parametrize('mutation', ['wrong_code', 'wrong_name', 'missing_growth', 'too_short',
                                    'nav_mismatch', 'future_date', 'timeout', 'malformed'])
def test_invalid_history_never_creates_a_direction_from_raw_nav_or_cost(mutation):
    saved, market = account(), Market()
    saved['holdings'][0].update(target_weight=None, cost_amount='20000.00')
    body = history(market.quotes[FUND]['quote'], '-0.5')
    if mutation == 'wrong_code':
        body['code'] = '110021'
    elif mutation == 'wrong_name':
        body['name'] = '另一份额C'
    elif mutation == 'missing_growth':
        body['rows'][-3]['change_percent'] = None
    elif mutation == 'too_short':
        body['rows'] = body['rows'][1:]
    elif mutation == 'nav_mismatch':
        body['rows'][-1]['nav'] = '2.0'
    elif mutation == 'future_date':
        body['rows'][-1]['date'] = '2026-10-31'
    elif mutation == 'timeout':
        body = ProviderError('deadline_exceeded', 'TEST DOUBLE timeout')
    else:
        body = []
    market.histories[FUND] = body
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert item['fund_monitoring_available'] is True
    assert item['trend']['status'] == 'unavailable'
    assert result['status'] == 'partial'
    assert item['action'] == 'data_unavailable'
    assert result['capabilities']['snapshot_analysis'] is True and item['pnl'] == '-12000.00'
    assert item['conditional_amount'] is None
    assert '这不是看好或看空' in item['decision']['summary']


@pytest.mark.parametrize('field,value,action', [('cash_amount', '500.00', 'pause_additions'),
                                              ('horizon_months', 3, 'pause_additions'),
                                              ('max_loss_percent', 0, 'consider_reduce')])
def test_known_funding_constraints_survive_failed_history_with_partial_status(field, value, action):
    saved, market = account(), Market()
    saved[field] = value
    saved['holdings'][0]['target_weight'] = None
    market.histories[FUND] = ProviderError('no_data', 'TEST DOUBLE unavailable')
    result = build_review(saved, market, NOW)
    item = result['items'][0]
    assert item['trend']['status'] == 'unavailable'
    assert result['status'] == 'partial'
    assert item['action'] == action
    assert item['conditional_amount'] is None and result['execution_ready'] is False
