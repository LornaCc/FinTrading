"""Account/API concurrency and freshness; all reviews here are test doubles."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.business_clock import business_time, now
from app.db import db_conn
from app.portfolio_store import save_account, save_review, get_account
from app.portfolio_review import REVIEW_VERSION
from app import portfolio_service as service
from app.main import app


@pytest.fixture
def client(env):
    with TestClient(app) as client:
        yield client


def review(account, **kwargs):
    return {'version': REVIEW_VERSION, 'account_revision': account['revision'], 'as_of': now().isoformat(),
            'status': 'empty' if not account['holdings'] else 'partial',
            'summary': 'TEST DOUBLE', 'items': [], 'missing': [], 'warnings': []}


def test_account_api_starts_empty_and_rejects_lost_update(client):
    initial = client.get('/api/portfolio').json()
    assert initial['account']['holdings'] == [] and initial['review'] is None
    response = client.put('/api/portfolio', json={'expected_revision': 0, 'cash_amount': '1000'})
    assert response.status_code == 200
    assert response.json()['account']['cash_amount'] == '1000.00'
    assert client.put('/api/portfolio', json={'expected_revision': 0, 'cash_amount': '0'}).status_code == 409
    assert client.get('/api/portfolio').json()['account']['cash_amount'] == '1000.00'
    assert client.put('/api/portfolio', json={'expected_revision': 1, 'cash_amount': '-1'}).status_code == 422
    assert client.post('/api/portfolio/review', json={'expected_revision': True}).status_code == 422


def test_refresh_is_version_bound_and_old_review_survives_account_changes(client, monkeypatch):
    client.put('/api/portfolio', json={'expected_revision': 0, 'cash_amount': '1000'})
    monkeypatch.setattr(service, 'build_review', review)
    monkeypatch.setattr(service, 'make_market', lambda settings: object())
    saved = client.post('/api/portfolio/review', json={'expected_revision': 1})
    assert saved.status_code == 200
    assert client.get('/api/portfolio').json()['review_stale'] is False
    edited = client.put('/api/portfolio', json={'expected_revision': 1, 'purpose': '长期储蓄'})
    assert edited.status_code == 200 and edited.json()['review_stale'] is True
    assert edited.json()['review']['summary'] == 'TEST DOUBLE'
    assert client.post('/api/portfolio/review', json={'expected_revision': 0}).status_code == 409


def test_edit_during_network_read_does_not_publish_wrong_version(env, client, monkeypatch):
    client.put('/api/portfolio', json={'expected_revision': 0, 'cash_amount': '1000'})
    def changed(account, **kwargs):
        with db_conn(env.db_path) as conn:
            save_account(conn, {'expected_revision': account['revision'], 'purpose': '新账户条件'})
        return review(account)
    monkeypatch.setattr(service, 'build_review', changed)
    monkeypatch.setattr(service, 'make_market', lambda settings: object())
    assert client.post('/api/portfolio/review', json={'expected_revision': 1}).status_code == 409
    snapshot = client.get('/api/portfolio').json()
    assert snapshot['review'] is None and snapshot['account']['revision'] == 2


def test_parallel_refresh_does_not_start_another_fetch(client, monkeypatch):
    monkeypatch.setattr(service, 'make_market', lambda settings: pytest.fail('no extra network'))
    with service._REFRESH_LOCK:
        assert client.post('/api/portfolio/review', json={'expected_revision': 0}).status_code == 409


@pytest.mark.parametrize('age_minutes,stale', [(0, False), (16, True), (-1, True), (1440, True)])
def test_review_freshness_uses_shanghai_time_and_age(env, age_minutes, stale):
    with business_time('2026-10-30T14:30:00+08:00'):
        with db_conn(env.db_path) as conn:
            account = save_account(conn, {'expected_revision': 0, 'cash_amount': '1000'})
            body = review(account)
            body['as_of'] = (now() - timedelta(minutes=age_minutes)).isoformat()
            save_review(conn, 1, body)
        assert service.account_snapshot(env)['review_stale'] is stale


def test_cancelled_refresh_does_not_save_and_releases_lock(env, monkeypatch):
    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '1000'})
    calls = []
    def guard():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('cancelled')
    monkeypatch.setattr(service, 'build_review', review)
    with pytest.raises(RuntimeError, match='cancelled'):
        service.refresh_review(env, 1, market=object(), guard=guard)
    assert service.account_snapshot(env)['review'] is None
    assert not service._REFRESH_LOCK.locked()


def test_chat_can_read_actual_saved_account_without_mutating_it(env):
    from app.agent.tools import ToolContext
    from app.assistant.tools import execute_tool
    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '2000'})
    ctx = ToolContext(env.db_path, 'Jtest', [], 2, settings=env)
    with db_conn(env.db_path) as conn:
        fetched = execute_tool(conn, ctx, None, 'read_portfolio_account', '{}', {}, 0, lambda: None)
        rejected = execute_tool(conn, ctx, None, 'read_portfolio_account',
                                json.dumps({'cash_amount': '0'}), {}, 0, lambda: None)
    assert fetched['ok'] and fetched['account']['cash_amount'] == '2000.00'
    assert rejected['ok'] is False
    assert service.account_snapshot(env)['account']['revision'] == 1


@pytest.mark.parametrize('read_time,quote_time', [('14:31:00', '14:15:05'), ('15:01:00', '14:59:00')])
def test_quote_expires_before_review_age_limit(read_time, quote_time):
    quote = {'instrument_id': 'cn:index:000300.SH', 'code': '000300', 'name': '测试指数',
             'asset_type': 'index', 'kind': 'index_level', 'unit': 'points', 'value': 100,
             'source_name': 'TEST DOUBLE', 'source_url': 'https://example.com/quote',
             'as_of': '2026-10-30T' + quote_time + '+08:00',
             'fetched_at': '2026-10-30T' + quote_time + '+08:00', 'status': 'available'}
    body = {'version': REVIEW_VERSION, 'account_revision': 1, 'as_of': '2026-10-30T' +
            ('14:30:00' if read_time.startswith('14') else '14:59:00') + '+08:00',
            'items': [{'index_quote': quote}]}
    with business_time('2026-10-30T' + read_time + '+08:00'):
        assert service.review_is_stale(body, 1)


def test_cancellation_while_waiting_for_sqlite_writer_does_not_save_review(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.db import connect

    with db_conn(env.db_path) as conn:
        save_account(conn, {'expected_revision': 0, 'cash_amount': '1000'})
    monkeypatch.setattr(service, 'build_review', review)
    before_write, cancelled = Event(), Event()
    checks = []

    def guard():
        checks.append(1)
        if cancelled.is_set():
            raise RuntimeError('cancelled while waiting for writer')
        if len(checks) == 2:
            before_write.set()

    writer = connect(env.db_path)
    writer.execute('BEGIN IMMEDIATE')
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(service.refresh_review, env, 1, market=object(), guard=guard)
        try:
            assert before_write.wait(timeout=5)
            # The account version remains unchanged: revision checks alone do
            # not catch cancellation while the write lock is unavailable.
            cancelled.set()
        finally:
            writer.rollback()
            writer.close()
        with pytest.raises(RuntimeError, match='cancelled while waiting'):
            future.result(timeout=5)
    assert len(checks) == 3
    assert service.account_snapshot(env)['review'] is None
    assert not service._REFRESH_LOCK.locked()


def test_api_provider_uses_the_review_request_and_time_limits(env):
    import time
    from app.portfolio_review import MAX_SECONDS, MAX_REQUESTS

    started = time.monotonic()
    provider = service.make_market(env)
    finished = time.monotonic()
    assert provider.http.budget.maximum == MAX_REQUESTS
    assert started + MAX_SECONDS <= provider.http.deadline <= finished + MAX_SECONDS
    assert provider.http.timeout <= 3 and provider.http.retries == 0


@pytest.mark.parametrize('version', [None, 'portfolio-review-v1', 'portfolio-review-v2', 'portfolio-review-v3'])
def test_previous_rule_version_cannot_keep_old_risk_actions_current(env, version):
    with business_time('2026-10-30T14:30:00+08:00'):
        with db_conn(env.db_path) as conn:
            account = save_account(conn, {'expected_revision': 0, 'cash_amount': '60000'})
            body = review(account)
            body['version'] = version
            body['items'] = [{'action': 'pause_additions', 'reasons': ['旧版错误的单只成本亏损阈值']}]
            save_review(conn, account['revision'], body)
        snapshot = service.account_snapshot(env)
        assert snapshot['review_stale'] is True
        assert snapshot['review']['items'] == body['items']  # Keep the original receipt for audit.


def test_minimal_account_still_gets_snapshot_analysis_when_public_data_is_unavailable(client, monkeypatch):
    class UnavailableMarket:
        def get_quote(self, identity):
            raise RuntimeError('public data unavailable')

    monkeypatch.setattr(service, 'make_market', lambda settings: UnavailableMarket())
    before = client.put('/api/portfolio', json={
        'expected_revision': 0, 'cash_amount': '60000', 'max_loss_percent': 5,
        'holdings': [{'code': '016531', 'name': '鹏华碳中和主题混合C',
                      'amount': '1744.21', 'cost_amount': '2134.67'}],
    }).json()['account']
    response = client.post('/api/portfolio/review', json={'expected_revision': before['revision']})
    assert response.status_code == 200
    body = response.json()['review']
    assert body['capabilities']['snapshot_analysis'] is True
    assert body['capabilities']['account_drawdown'] is False
    assert body['capabilities']['trade_sizing'] is False
    assert body['status'] == 'partial'
    assert body['account_observations'] and body['items'][0]['observations']
    assert body['items'][0]['pnl'] == '-390.46'
    assert body['items'][0]['action'] == 'data_unavailable'
    assert body['items'][0]['conditional_amount'] is None
    assert body['decision_scope'] == 'daily_action_guidance'
    assert 0 < len(body['priorities']) <= 5
    assert body['items'][0]['decision']['basis']
    assert body['items'][0]['decision']['next_step']
    assert client.get('/api/portfolio').json()['account'] == before


@pytest.mark.parametrize('daily_change,action', [('0.5', 'hold'), ('-0.5', 'consider_reduce')])
def test_api_persists_history_based_guidance_without_rewriting_account(client, monkeypatch, daily_change, action):
    from test_portfolio_review import Market, FUND, NOW, history

    market = Market()
    market.histories[FUND] = history(market.quotes[FUND]['quote'], daily_change)
    monkeypatch.setattr(service, 'make_market', lambda settings: market)
    with business_time(NOW):
        created = client.put('/api/portfolio', json={'expected_revision': 0,
            'holdings': [{'code': '110020', 'name': '易方达沪深300ETF联接A', 'amount': '8000.00'}]})
        assert created.status_code == 200
        before = created.json()['account']
        response = client.post('/api/portfolio/review', json={'expected_revision': before['revision']})
        assert response.status_code == 200
        body = response.json()['review']
        readback = client.get('/api/portfolio').json()
    assert body['version'] == REVIEW_VERSION and body['decision_scope'] == 'daily_action_guidance'
    assert body['items'][0]['trend']['status'] == 'available'
    assert body['items'][0]['action'] == body['priorities'][0]['action'] == action
    assert body['items'][0]['decision']['trigger'] and body['items'][0]['conditional_amount'] is None
    assert readback['review_id'] == response.json()['review_id']
    assert readback['review'] == body and readback['review_stale'] is False
    assert readback['account'] == before
    assert market.calls == [FUND] and market.history_calls == [FUND]
