"""Local, user-declared fund account with immutable versions and review receipts.

The caller owns commit/rollback. Saving a snapshot does not verify a fund's
identity, NAV, fees, index tracking or the completeness of an investor's assets.
"""
from contextlib import contextmanager
from datetime import date, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import re
import uuid
from zoneinfo import ZoneInfo

from .business_clock import now as business_now


MAX_HOLDINGS = 40
_MAX_AMOUNT = Decimal('1000000000000')
_MONEY = {'cash_amount', 'liquidity_reserve', 'max_daily_trade_amount'}
_FIELDS = _MONEY | {'horizon_months', 'max_loss_percent', 'purpose', 'band_percent', 'holdings'}
_HOLDING_FIELDS = {'id', 'code', 'name', 'amount', 'cost_amount', 'shares', 'nav_date',
                   'index_id', 'target_weight', 'buy_date'}


class PortfolioValidationError(ValueError):
    pass


class PortfolioConflict(ValueError):
    pass


def init_portfolio_schema(conn):
    statements = (
        '''CREATE TABLE IF NOT EXISTS portfolio_accounts(
            id TEXT PRIMARY KEY CHECK(id='primary'), revision INTEGER NOT NULL CHECK(revision>0),
            state_json TEXT NOT NULL, updated_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS portfolio_account_history(
            account_id TEXT NOT NULL, revision INTEGER NOT NULL,
            state_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(account_id,revision))''',
        '''CREATE TABLE IF NOT EXISTS portfolio_reviews(
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL, account_revision INTEGER NOT NULL,
            review_json TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(account_id,account_revision)
                REFERENCES portfolio_account_history(account_id,revision))''',
        '''CREATE INDEX IF NOT EXISTS idx_portfolio_reviews_version
            ON portfolio_reviews(account_id,account_revision,created_at)''',
    )
    for statement in statements:
        conn.execute(statement)


def _empty():
    return {'id': 'primary', 'revision': 0, 'updated_at': None,
            'cash_amount': None, 'liquidity_reserve': None,
            'horizon_months': None, 'max_loss_percent': None, 'purpose': '',
            'band_percent': 5, 'max_daily_trade_amount': None, 'holdings': []}


def get_account(conn):
    row = conn.execute("SELECT state_json FROM portfolio_accounts WHERE id='primary'").fetchone()
    return json.loads(row[0]) if row else _empty()


def _timestamp():
    return business_now(timezone.utc).isoformat(timespec='microseconds')


@contextmanager
def _write(conn):
    # Starting a savepoint without an outer transaction would commit on release.
    # Keep the transaction explicitly caller-owned in either case.
    if not conn.in_transaction:
        conn.execute('BEGIN')
    name = 'portfolio_' + uuid.uuid4().hex
    conn.execute('SAVEPOINT ' + name)
    try:
        # Acquire SQLite's writer lock before reading the expected version. This
        # also serializes a first save, when the primary row does not yet exist.
        conn.execute("UPDATE portfolio_accounts SET revision=revision WHERE id='primary'")
        yield
    except BaseException:
        conn.execute('ROLLBACK TO SAVEPOINT ' + name)
        conn.execute('RELEASE SAVEPOINT ' + name)
        raise
    else:
        conn.execute('RELEASE SAVEPOINT ' + name)


def _decimal(value, field, *, places=2, nullable=False, positive=False, maximum=_MAX_AMOUNT):
    if value is None and nullable:
        return None
    # Currency JSON numbers may already have lost precision in a browser. Only
    # strings or exact integer inputs are accepted for stored monetary amounts.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise PortfolioValidationError(f'{field}须为十进制字符串，最多{places}位小数')
    raw = str(value).strip()
    if len(raw) > 40 or not re.fullmatch(r'\d+(?:\.\d{1,' + str(places) + r'})?', raw):
        raise PortfolioValidationError(f'{field}须为非负十进制数，最多{places}位小数')
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise PortfolioValidationError(f'{field}数值无效') from None
    if not number.is_finite() or number > maximum or positive and number <= 0:
        raise PortfolioValidationError(f'{field}数值超出允许范围')
    return format(number.quantize(Decimal(1).scaleb(-places)), 'f')


def _percent(value, field, *, maximum=100, nullable=True):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise PortfolioValidationError(f'{field}须为百分比数值')
    if isinstance(value, float) and not math.isfinite(value):
        raise PortfolioValidationError(f'{field}须为有限数值')
    normalized = _decimal(str(value), field, maximum=Decimal(maximum))
    return float(normalized)


def _date(value, field):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise PortfolioValidationError(f'{field}须为YYYY-MM-DD日期或空值')
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise PortfolioValidationError(f'{field}日期无效') from None
    if parsed > business_now(ZoneInfo('Asia/Shanghai')).date():
        raise PortfolioValidationError(f'{field}不能晚于今天')
    return value


def _text(value, field, maximum, *, blank=False):
    if not isinstance(value, str) or len(value) > maximum or not blank and not value.strip():
        raise PortfolioValidationError(f'{field}须为{maximum}字以内的文字')
    if any(ord(char) < 32 and char not in '\n\t' for char in value):
        raise PortfolioValidationError(f'{field}包含无效控制字符')
    return value.strip()


def _holdings(value, current):
    if not isinstance(value, list) or len(value) > MAX_HOLDINGS:
        raise PortfolioValidationError(f'持仓须为最多{MAX_HOLDINGS}项的列表')
    previous = {holding['code']: holding for holding in current}
    found, saved, target_total = set(), [], Decimal(0)
    for raw in value:
        if not isinstance(raw, dict) or set(raw) - _HOLDING_FIELDS or not {'code', 'name', 'amount'} <= set(raw):
            raise PortfolioValidationError('持仓字段无效；每项需要基金代码、名称和持有金额')
        code = raw['code']
        if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
            raise PortfolioValidationError('基金代码须为6位数字字符串')
        if code in found:
            raise PortfolioValidationError('基金代码重复；同一份额请合并为一项')
        found.add(code)
        identity = previous.get(code, {}).get('id')
        if raw.get('id') is not None and (identity is None or raw['id'] != identity):
            raise PortfolioValidationError('持仓ID与原有基金代码不匹配')
        index_id = raw.get('index_id')
        if index_id is not None and (not isinstance(index_id, str)
                or not re.fullmatch(r'cn:index:[0-9]{6}\.(?:SH|SZ)', index_id)):
            raise PortfolioValidationError('监测指数须为cn:index:六位代码.SH或.SZ，未知请留空')
        target = _percent(raw.get('target_weight'), '目标比例')
        if target is not None:
            target_total += Decimal(str(target))
        saved.append({'id': identity or 'H' + uuid.uuid4().hex, 'code': code,
                      'name': _text(raw['name'], '基金名称', 100),
                      'amount': _decimal(raw['amount'], '持有金额'),
                      'cost_amount': _decimal(raw.get('cost_amount'), '持仓成本', nullable=True),
                      'shares': _decimal(raw.get('shares'), '基金份额', places=6, nullable=True),
                      'nav_date': _date(raw.get('nav_date'), '金额所属净值日期'),
                      'buy_date': _date(raw.get('buy_date'), '买入日期'),
                      'index_id': index_id, 'target_weight': target})
    if target_total > 100:
        raise PortfolioValidationError('已填写的基金目标比例合计不能超过100%')
    return saved


def _validate(payload, current):
    if not isinstance(payload, dict) or set(payload) - (_FIELDS | {'expected_revision'}):
        raise PortfolioValidationError('账户字段不受支持')
    if type(payload.get('expected_revision')) is not int or payload['expected_revision'] < 0:
        raise PortfolioValidationError('需要有效的expected_revision版本号')
    if payload['expected_revision'] != current['revision']:
        raise PortfolioConflict('账户已更新，请重新读取后再保存')
    if not set(payload) & _FIELDS:
        raise PortfolioValidationError('请至少提供一个账户字段')
    saved = dict(current)
    for key in _MONEY & set(payload):
        saved[key] = _decimal(payload[key], key, nullable=True, positive=key == 'max_daily_trade_amount')
    if 'horizon_months' in payload:
        value = payload['horizon_months']
        if value is not None and (type(value) is not int or not 0 <= value <= 1200):
            raise PortfolioValidationError('投资期限须为0到1200之间的整数月数或空值')
        saved['horizon_months'] = value
    if 'max_loss_percent' in payload:
        saved['max_loss_percent'] = _percent(payload['max_loss_percent'], '账户亏损承受偏好')
    if 'band_percent' in payload:
        saved['band_percent'] = _percent(payload['band_percent'], '再平衡偏离阈值', maximum=50, nullable=False)
    if 'purpose' in payload:
        saved['purpose'] = _text(payload['purpose'], '资金用途', 300, blank=True)
    if 'holdings' in payload:
        saved['holdings'] = _holdings(payload['holdings'], current['holdings'])
    return saved


def _json(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    except (ValueError, TypeError, RecursionError):
        raise PortfolioValidationError('记录必须是有限、可序列化的JSON数据') from None
    if len(encoded) > 250_000:
        raise PortfolioValidationError('记录超出大小上限')
    return encoded


def save_account(conn, payload):
    """Apply explicitly provided fields; caller must commit successful writes."""
    with _write(conn):
        current = get_account(conn)
        account = _validate(payload, current)
        account.update(revision=current['revision'] + 1, updated_at=_timestamp())
        encoded = _json(account)
        if current['revision'] == 0:
            conn.execute('INSERT INTO portfolio_accounts(id,revision,state_json,updated_at) VALUES(?,?,?,?)',
                         ('primary', account['revision'], encoded, account['updated_at']))
        else:
            changed = conn.execute('UPDATE portfolio_accounts SET revision=?,state_json=?,updated_at=? '
                                   'WHERE id=? AND revision=?',
                                   (account['revision'], encoded, account['updated_at'], 'primary', current['revision']))
            if changed.rowcount != 1:
                raise PortfolioConflict('账户已更新，请重新读取后再保存')
        conn.execute('INSERT INTO portfolio_account_history(account_id,revision,state_json,created_at) '
                     'VALUES(?,?,?,?)', ('primary', account['revision'], encoded, account['updated_at']))
    return account


def save_review(conn, account_revision, review):
    """Attach a review to its exact account snapshot; never certify a newer one."""
    if type(account_revision) is not int or account_revision < 1:
        raise PortfolioValidationError('分析记录需要已保存的账户版本')
    if not isinstance(review, dict) or not review:
        raise PortfolioValidationError('分析记录须为非空JSON对象')
    encoded = _json(review)
    with _write(conn):
        if get_account(conn)['revision'] != account_revision:
            raise PortfolioConflict('分析期间账户已更新，请对新版本重新分析')
        identity, timestamp = 'PR' + uuid.uuid4().hex, _timestamp()
        conn.execute('INSERT INTO portfolio_reviews(id,account_id,account_revision,review_json,created_at) '
                     'VALUES(?,?,?,?,?)', (identity, 'primary', account_revision, encoded, timestamp))
    return {'id': identity, 'account_revision': account_revision, 'created_at': timestamp,
            'review': json.loads(encoded)}


def latest_review(conn, *, current_only=True):
    if type(current_only) is not bool:
        raise PortfolioValidationError('current_only须为布尔值')
    query = "SELECT id,account_revision,created_at,review_json FROM portfolio_reviews WHERE account_id='primary'"
    args = ()
    if current_only:
        query += ' AND account_revision=?'
        args = (get_account(conn)['revision'],)
    # Rowid supplies insertion order when the clock is frozen or adjusted.
    row = conn.execute(query + ' ORDER BY rowid DESC LIMIT 1', args).fetchone()
    return {'id': row[0], 'account_revision': row[1], 'created_at': row[2],
            'review': json.loads(row[3])} if row else None
