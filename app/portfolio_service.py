"""Local account review orchestration; network calls never hold a DB transaction."""
from dataclasses import replace
from datetime import datetime
import threading
import time
from zoneinfo import ZoneInfo

from .business_clock import now
from .db import db_conn
from .market import DomesticMarketProvider
from .portfolio_store import get_account, latest_review, save_review, PortfolioConflict
from .portfolio_review import build_review, _quote, MAX_SECONDS, MAX_REQUESTS, REVIEW_VERSION

_REFRESH_LOCK = threading.Lock()


class ReviewBusy(ValueError):
    pass


def review_is_stale(review, revision):
    if (not isinstance(review, dict) or review.get('account_revision') != revision
            or review.get('version') != REVIEW_VERSION):
        return True
    try:
        as_of = datetime.fromisoformat(review['as_of'].replace('Z', '+00:00'))
        current = now(ZoneInfo('Asia/Shanghai'))
        if (as_of.tzinfo is None or as_of.astimezone(current.tzinfo).date() != current.date()
                or as_of > current or (current - as_of).total_seconds() > 900):
            return True
        # A fresh review may contain an index already near the age limit.
        # Recheck observation time and trading-session boundaries on each read.
        for item in review.get('items', []):
            for key in ('fund_quote', 'index_quote'):
                quote = item.get(key) or {}
                if quote.get('status') in {'disclosed', 'available'}:
                    checked = _quote({'ok': True, 'quote': quote}, quote['instrument_id'], current)
                    if checked['status'] != quote['status']:
                        return True
        return False
    except (ValueError, KeyError, TypeError, AttributeError):
        return True


def account_snapshot(settings):
    with db_conn(settings.db_path) as conn:
        account = get_account(conn)
        saved = latest_review(conn, current_only=False)
    review = saved['review'] if saved else None
    stale = review_is_stale(review, account['revision'])
    return {'account': account, 'review': review, 'review_stale': stale,
            'review_id': saved['id'] if saved else None,
            'note': '账户为用户录入记录；监测指数为自选观察对象，不代表已核实的跟踪关系。'}


def make_market(settings, *, deadline=None, on_event=None):
    bounded = replace(settings, provider_timeout=min(settings.provider_timeout, 3),
                      provider_retries=0, provider_max_requests=MAX_REQUESTS, provider_cache_ttl=0)
    review_deadline = time.monotonic() + MAX_SECONDS
    if deadline is not None:
        review_deadline = min(review_deadline, deadline)
    return DomesticMarketProvider(bounded, deadline=review_deadline, on_event=on_event)


def refresh_review(settings, expected_revision, *, market=None, guard=lambda: None):
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('请提供有效的账户版本')
    if not _REFRESH_LOCK.acquire(blocking=False):
        raise ReviewBusy('账户正在刷新，请稍后查看结果')
    try:
        guard()
        with db_conn(settings.db_path) as conn:
            account = get_account(conn)
        if expected_revision != account['revision']:
            raise PortfolioConflict('账户已更新，请重新读取后刷新')
        if account['revision'] == 0:
            raise ValueError('请先保存账户资料，再刷新监测')
        review = build_review(account, market=market if market is not None else make_market(settings))
        guard()
        with db_conn(settings.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            guard()  # Cancellation may have arrived while waiting for the writer lock.
            saved = save_review(conn, expected_revision, review)
            guard()
        return {'review': saved['review'], 'account_revision': expected_revision,
                'review_id': saved['id'], 'review_stale': review_is_stale(saved['review'], expected_revision)}
    finally:
        _REFRESH_LOCK.release()
