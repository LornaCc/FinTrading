"""Account persistence tests use declared inputs, not real investor positions."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import sqlite3
import threading

import pytest

from app.business_clock import business_time
from app.db import connect
from app.portfolio_store import (PortfolioConflict, PortfolioValidationError, get_account,
    init_portfolio_schema, latest_review, save_account, save_review)


@pytest.fixture
def portfolio_db(tmp_path):
    path = tmp_path / 'portfolio.sqlite'
    with connect(path) as conn:
        init_portfolio_schema(conn)
    return path


def holding(code='000001', **changes):
    return {'code': code, 'name': '测试基金（软件测试输入）', 'amount': '10000.12', **changes}


def test_unknown_fields_stay_unknown_and_empty_read_does_not_create_account(portfolio_db):
    with connect(portfolio_db) as conn:
        account = get_account(conn)
        assert account['revision'] == 0 and account['holdings'] == []
        assert account['cash_amount'] is account['liquidity_reserve'] is None
        assert account['max_loss_percent'] is account['horizon_months'] is None
        assert latest_review(conn) is None
        assert not conn.execute('SELECT 1 FROM portfolio_accounts').fetchall()
        account['holdings'].append(holding())
        assert get_account(conn)['holdings'] == []


def test_exact_amounts_stable_ids_partial_patch_and_version_history(portfolio_db):
    with connect(portfolio_db) as conn:
        first = save_account(conn, {'expected_revision': 0, 'cash_amount': '0',
            'holdings': [holding(shares='123.456789', target_weight='75.25')]})
        assert first['cash_amount'] == '0.00'
        assert first['holdings'][0]['amount'] == '10000.12'
        assert first['holdings'][0]['nav_date'] is first['holdings'][0]['index_id'] is None
        second = save_account(conn, {'expected_revision': 1, 'purpose': '退休资金'})
        assert second['holdings'] == first['holdings']
        third = save_account(conn, {'expected_revision': 2,
            'holdings': [holding(amount='10001.13', nav_date='2024-12-31')]})
        assert third['holdings'][0]['id'] == first['holdings'][0]['id']
        history = conn.execute('SELECT revision,state_json FROM portfolio_account_history ORDER BY revision').fetchall()
        assert [row[0] for row in history] == [1, 2, 3]
        assert json.loads(history[0][1]) == first
        assert json.loads(history[1][1]) == second
        assert json.loads(history[2][1]) == get_account(conn) == third


@pytest.mark.parametrize('changes', [
    {'cash_amount': True}, {'cash_amount': 'NaN'}, {'cash_amount': 'Infinity'},
    {'cash_amount': '-1'}, {'cash_amount': 100.1}, {'cash_amount': '1e3'},
    {'cash_amount': '0.001'}, {'cash_amount': '1000000000001'},
    {'max_daily_trade_amount': '0'}, {'max_daily_trade_amount': '-0.01'},
    {'horizon_months': True}, {'horizon_months': 1.5}, {'horizon_months': 1201},
    {'max_loss_percent': float('nan')}, {'max_loss_percent': True}, {'max_loss_percent': 101},
    {'band_percent': None}, {'band_percent': '5.001'}, {'band_percent': 51},
    {'purpose': 'x' * 301}, {'api_key': 'fake-portfolio-key'}, {'revision': 99},
])
def test_invalid_account_input_does_not_write_versions(portfolio_db, changes):
    with connect(portfolio_db) as conn:
        with pytest.raises(PortfolioValidationError):
            save_account(conn, {'expected_revision': 0, **changes})
        assert get_account(conn)['revision'] == 0
        assert conn.execute('SELECT COUNT(*) FROM portfolio_account_history').fetchone()[0] == 0


@pytest.mark.parametrize('rows', [
    [holding(code=1)], [holding(code='00001')], [holding(code='０００００１')],
    [holding(name='')], [holding(amount=None)], [holding(shares='1.0000001')],
    [holding(nav_date='2026-02-30')], [holding(nav_date='2026-1-1')],
    [holding(nav_date='9999-12-31')], [holding(buy_date='9999-12-31')],
    [holding(index_id='cn:fund:000001.OF')], [holding(index_id='cn:index:123456.US')],
    [holding(target_weight=-1)], [holding(target_weight=101)],
    [holding(), holding()], [holding(), holding(code='000002', id='Hfake')],
    [holding(target_weight=60), holding(code='000002', target_weight=40.01)],
    [holding(code=f'{n:06}') for n in range(41)],
])
def test_invalid_holding_fields_fail_without_partial_updates(portfolio_db, rows):
    with connect(portfolio_db) as conn:
        original = save_account(conn, {'expected_revision': 0, 'purpose': '原有用途'})
        with pytest.raises(PortfolioValidationError):
            save_account(conn, {'expected_revision': 1, 'purpose': '不得被保存', 'holdings': rows})
        assert get_account(conn) == original
        assert conn.execute('SELECT COUNT(*) FROM portfolio_account_history').fetchone()[0] == 1


def test_identity_cannot_be_transferred_to_different_fund(portfolio_db):
    with connect(portfolio_db) as conn:
        account = save_account(conn, {'expected_revision': 0, 'holdings': [holding()]})
        with pytest.raises(PortfolioValidationError, match='ID'):
            save_account(conn, {'expected_revision': 1,
                'holdings': [holding('000002', id=account['holdings'][0]['id'])]})
        assert get_account(conn) == account


def test_unknown_cash_and_dates_are_not_filled_from_holdings(portfolio_db):
    with connect(portfolio_db) as conn, business_time('2026-10-30T12:00:00+08:00'):
        account = save_account(conn, {'expected_revision': 0, 'horizon_months': 0,
            'max_loss_percent': 0, 'band_percent': 0, 'holdings': [holding(target_weight=75)]})
        assert account['cash_amount'] is None
        assert account['holdings'][0]['nav_date'] is None
        assert account['holdings'][0]['buy_date'] is None
        assert account['holdings'][0]['target_weight'] == 75
        with pytest.raises(PortfolioValidationError, match='今天'):
            save_account(conn, {'expected_revision': 1, 'holdings': [holding(nav_date='2026-10-31')]})


def test_explicit_null_clears_optional_value_but_omission_preserves_it(portfolio_db):
    with connect(portfolio_db) as conn:
        account = save_account(conn, {'expected_revision': 0, 'cash_amount': '100',
            'liquidity_reserve': '200', 'max_loss_percent': 5})
        changed = save_account(conn, {'expected_revision': 1, 'cash_amount': None})
        assert changed['cash_amount'] is None
        assert changed['liquidity_reserve'] == account['liquidity_reserve'] == '200.00'
        assert changed['max_loss_percent'] == 5


@pytest.mark.parametrize('version', [None, True, -1, '0', 0.0])
def test_expected_revision_must_be_present_and_integer(portfolio_db, version):
    with connect(portfolio_db) as conn:
        payload = {'purpose': '用途'}
        if version is not None:
            payload['expected_revision'] = version
        with pytest.raises(PortfolioValidationError):
            save_account(conn, payload)


def test_simultaneous_first_saves_cannot_overwrite_each_other(portfolio_db):
    barrier = threading.Barrier(2)

    def write(purpose):
        with connect(portfolio_db) as conn:
            barrier.wait(timeout=5)
            try:
                return save_account(conn, {'expected_revision': 0, 'purpose': purpose})
            except PortfolioConflict:
                return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(write, purpose) for purpose in ('退休', '教育')]
        results = [future.result(timeout=10) for future in futures]
    assert results.count('conflict') == 1
    saved = next(result for result in results if isinstance(result, dict))
    with connect(portfolio_db) as conn:
        assert get_account(conn) == saved
        assert conn.execute('SELECT COUNT(*) FROM portfolio_account_history').fetchone()[0] == 1


def test_save_does_not_commit_callers_transaction(portfolio_db):
    conn = connect(portfolio_db)
    try:
        save_account(conn, {'expected_revision': 0, 'purpose': '尚未提交'})
        assert conn.in_transaction
        with connect(portfolio_db) as observer:
            assert get_account(observer)['revision'] == 0
        conn.rollback()
        assert get_account(conn)['revision'] == 0
        assert conn.execute('SELECT COUNT(*) FROM portfolio_account_history').fetchone()[0] == 0
    finally:
        conn.close()


def test_failed_history_insert_rolls_back_account_but_preserves_callers_work(portfolio_db):
    with connect(portfolio_db) as conn:
        conn.execute('CREATE TABLE unrelated(value TEXT)')
        conn.execute("CREATE TRIGGER fail_history BEFORE INSERT ON portfolio_account_history "
                     "BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        conn.execute("INSERT INTO unrelated VALUES('keep me')")
        with pytest.raises(sqlite3.IntegrityError):
            save_account(conn, {'expected_revision': 0, 'purpose': '不会写入'})
        assert get_account(conn)['revision'] == 0
        assert conn.execute('SELECT value FROM unrelated').fetchone()[0] == 'keep me'


def test_stale_review_does_not_certify_new_account_but_history_remains_visible(portfolio_db):
    with connect(portfolio_db) as conn:
        account = save_account(conn, {'expected_revision': 0, 'holdings': [holding()]})
        first = save_review(conn, account['revision'], {'status': 'test_snapshot', 'positions': []})
        assert latest_review(conn) == first
        save_account(conn, {'expected_revision': 1, 'holdings': [holding(amount='20000')]})
        assert latest_review(conn) is None
        assert latest_review(conn, current_only=False) == first
        with pytest.raises(PortfolioConflict):
            save_review(conn, 1, {'status': 'delayed_old_analysis'})
        assert conn.execute('SELECT COUNT(*) FROM portfolio_reviews').fetchone()[0] == 1
        second = save_review(conn, 2, {'status': 'new_test_snapshot'})
        assert latest_review(conn) == second
        assert conn.execute('SELECT COUNT(*) FROM portfolio_reviews').fetchone()[0] == 2


@pytest.mark.parametrize('review', [None, [], {}, {'value': float('nan')}, {'value': object()}, {'text': 'x' * 250_001}])
def test_invalid_review_json_not_saved(portfolio_db, review):
    with connect(portfolio_db) as conn:
        save_account(conn, {'expected_revision': 0, 'purpose': '用途'})
        with pytest.raises(PortfolioValidationError):
            save_review(conn, 1, review)
        assert latest_review(conn) is None


def test_review_insertion_order_with_frozen_clock_and_return_values_are_detached(portfolio_db):
    with connect(portfolio_db) as conn, business_time('2026-10-30T12:00:00+08:00'):
        save_account(conn, {'expected_revision': 0, 'purpose': '用途'})
        first = save_review(conn, 1, {'value': [1]})
        last = save_review(conn, 1, {'value': [2]})
        assert first['created_at'] == last['created_at']
        assert latest_review(conn) == last
        clean = deepcopy(last)
        last['review']['value'].append(3)
        assert latest_review(conn) == clean
