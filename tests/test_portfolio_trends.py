"""Offline evidence tests for disclosed-period trend calculation, not performance claims."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.portfolio_trends import analyze_history


NOW = datetime(2026, 10, 30, 23, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
IDENTITY = 'cn:fund:000001.OF'


def history(change='0.5', count=61):
    rows = [{'date': (NOW.date() - timedelta(days=count - 1 - i)).isoformat(),
             'nav': str(Decimal('1') + Decimal(i) / 1000), 'change_percent': change}
            for i in range(count)]
    response = {'ok': True, 'instrument_id': IDENTITY, 'code': '000001',
                'name': 'TEST DOUBLE Fund C',
                'source_name': 'TEST DOUBLE disclosed source',
                'source_url': 'https://fund.eastmoney.com/pingzhongdata/000001.js',
                'fetched_at': (NOW - timedelta(minutes=1)).isoformat(), 'rows': rows}
    quote = {'instrument_id': IDENTITY, 'code': '000001', 'name': response['name'],
             'kind': 'disclosed_nav', 'status': 'disclosed', 'asset_type': 'fund',
             'nav_date': rows[-1]['date'], 'value': rows[-1]['nav']}
    return response, quote


def analyze(response, quote):
    return analyze_history(response, IDENTITY, quote, NOW)


@pytest.mark.parametrize('daily,signal', [('0.5', 'strong'), ('-0.5', 'weak'), ('0', 'mixed')])
def test_compounded_period_returns_and_moving_averages_have_independent_math(daily, signal):
    response, quote = history(daily)
    result = analyze(response, quote)
    assert result['status'] == 'available'
    assert result['signal'] == signal
    rate = 1 + float(daily) / 100
    path = [100 * rate ** i for i in range(61)]
    assert result['return_20d'] == pytest.approx((rate ** 20 - 1) * 100, abs=.00005)
    assert result['return_60d'] == pytest.approx((rate ** 60 - 1) * 100, abs=.00005)
    assert result['ma20_gap_percent'] == pytest.approx((path[-1] / (sum(path[-20:]) / 20) - 1) * 100, abs=.00005)
    assert result['ma60_gap_percent'] == pytest.approx((path[-1] / (sum(path[-60:]) / 60) - 1) * 100, abs=.00005)
    assert result['observations'] == 61
    assert result['strategy_validated'] is False
    assert result['basis'] == 'source_reported_daily_changes_compounded'
    assert '账户收益' in result['method']


def test_distribution_day_uses_adjusted_source_growth_not_raw_nav_drop():
    response, quote = history('0.1')
    response['rows'][-2]['nav'] = '1.0856'
    response['rows'][-1].update(nav='1.0835', change_percent='0.91')
    quote['value'] = '1.0835'
    result = analyze(response, quote)
    assert float(response['rows'][-1]['nav']) < float(response['rows'][-2]['nav'])
    assert result['status'] == 'available' and result['signal'] == 'strong'
    assert result['return_20d'] == pytest.approx((1.001 ** 19 * 1.0091 - 1) * 100, abs=.00005)


def test_latest_sixty_periods_exclude_an_older_different_return_regime():
    response, quote = history('0.1', count=80)
    for row in response['rows'][:19]:
        row['change_percent'] = '-20'
    result = analyze(response, quote)
    assert result['status'] == 'available'
    assert result['first_date'] == response['rows'][-61]['date']
    assert result['return_60d'] == pytest.approx((1.001 ** 60 - 1) * 100, abs=.00005)


@pytest.mark.parametrize('field,value', [
    ('change_percent', None), ('change_percent', ''), ('change_percent', 'NaN'),
    ('change_percent', float('inf')), ('change_percent', True),
    ('change_percent', '30.01'), ('change_percent', '-30.01'),
    ('nav', None), ('nav', 'NaN'), ('nav', 'Infinity'), ('nav', 0), ('nav', -1),
    ('nav', True), ('date', 'not a date'),
])
def test_missing_or_invalid_data_cannot_be_replaced_by_nav_ratio(field, value):
    response, quote = history()
    response['rows'][-5][field] = value
    assert analyze(response, quote)['status'] == 'unavailable'


def test_missing_change_field_is_rejected():
    response, quote = history()
    del response['rows'][-3]['change_percent']
    assert analyze(response, quote)['status'] == 'unavailable'


def test_repeated_date_is_rejected():
    response, quote = history()
    response['rows'][-4]['date'] = response['rows'][-5]['date']
    assert analyze(response, quote)['status'] == 'unavailable'


def test_out_of_order_source_is_rejected_instead_of_silently_repaired():
    response, quote = history()
    response['rows'][-4], response['rows'][-5] = response['rows'][-5], response['rows'][-4]
    assert analyze(response, quote)['status'] == 'unavailable'


def test_future_nav_date_cannot_pass_with_matching_quote():
    response, quote = history()
    future = (NOW.date() + timedelta(days=1)).isoformat()
    response['rows'][-1]['date'] = future
    quote['nav_date'] = future
    assert analyze(response, quote)['status'] == 'unavailable'


def test_eight_day_old_series_is_stale_even_when_fetch_and_quote_are_current():
    response, quote = history()
    for row in response['rows']:
        row['date'] = (datetime.fromisoformat(row['date']).date() - timedelta(days=8)).isoformat()
    quote['nav_date'] = response['rows'][-1]['date']
    result = analyze(response, quote)
    assert result['status'] == 'stale'
    assert 'signal' not in result


@pytest.mark.parametrize('delta', [timedelta(minutes=16), -timedelta(seconds=1)])
def test_expired_or_future_fetch_time_is_unavailable(delta):
    response, quote = history()
    response['fetched_at'] = (NOW - delta).isoformat()
    assert analyze(response, quote)['status'] == 'unavailable'


def test_naive_fetch_timestamp_is_rejected():
    response, quote = history()
    response['fetched_at'] = NOW.replace(tzinfo=None).isoformat()
    assert analyze(response, quote)['status'] == 'unavailable'


def test_twenty_one_day_disclosure_gap_blocks_continuous_trend():
    response, quote = history()
    for row in response['rows'][:20]:
        row['date'] = (datetime.fromisoformat(row['date']).date() - timedelta(days=20)).isoformat()
    result = analyze(response, quote)
    assert result['status'] == 'unavailable'
    assert '中断' in result['reason']


@pytest.mark.parametrize('field,value', [
    ('instrument_id', 'cn:fund:000002.OF'), ('code', '000002'),
    ('name', 'OTHER TEST FUND'), ('ok', False),
    ('source_url', 'https://untrusted.invalid/pingzhongdata/000001.js'),
    ('source_url', 'http://fund.eastmoney.com/pingzhongdata/000001.js'),
    ('source_url', 'https://fund.eastmoney.com/pingzhongdata/000002.js'),
    ('source_url', 'https://user@fund.eastmoney.com/pingzhongdata/000001.js'),
])
def test_wrong_history_identity_and_source_are_rejected(field, value):
    response, quote = history()
    response[field] = value
    assert analyze(response, quote)['status'] == 'unavailable'


@pytest.mark.parametrize('field,value', [
    ('nav_date', '2026-10-29'), ('value', '1.0601'), ('status', 'estimated'),
    ('name', 'OTHER TEST FUND'), ('instrument_id', 'cn:fund:000002.OF'),
    ('code', '000002'), ('kind', 'price'), ('asset_type', 'stock'),
])
def test_quote_mismatch_does_not_create_advice(field, value):
    response, quote = history()
    quote[field] = value
    assert analyze(response, quote)['status'] == 'unavailable'


@pytest.mark.parametrize('count', [0, 60, 81])
def test_insufficient_or_unbounded_history_is_not_accepted(count):
    response, quote = history()
    if count == 0:
        response['rows'] = []
    else:
        response, quote = history(count=count)
    assert analyze(response, quote)['status'] == 'unavailable'


def test_calculation_does_not_modify_evidence():
    response, quote = history()
    before = deepcopy((response, quote))
    analyze(response, quote)
    assert (response, quote) == before
