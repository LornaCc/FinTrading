"""Account arithmetic and bounded public-data monitoring, never an order engine.

Account values are the user's dated records. Disclosed fund NAV and a user-chosen
watch index remain separate observations; neither becomes an executable price.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, time as daytime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .business_clock import now as business_now
from .config import get_settings
from .market import DomesticMarketProvider
from .providers import ProviderError
from .providers.http import RequestBudget
from .portfolio_decisions import enrich_decisions
from .portfolio_trends import analyze_history

SHANGHAI = ZoneInfo('Asia/Shanghai')
REVIEW_VERSION = 'portfolio-review-v4'
MAX_REQUESTS = 150
MAX_SECONDS = 45
MAX_SNAPSHOT_AGE = timedelta(minutes=15)
_INDEX = re.compile(r'^cn:index:\d{6}\.(?:SH|SZ)$')


def _decimal(value, *, maximum=Decimal('10000000000000000')):
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if len(str(value)) > 50:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and abs(result) <= maximum else None


def _nonnegative(value):
    number = _decimal(value)
    return number if number is not None and number >= 0 else None


def _money(value):
    with localcontext() as context:
        context.prec = 64
        return format(value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP), 'f') if value is not None else None


def _percent(value):
    return float(value.quantize(Decimal('.0001'), rounding=ROUND_HALF_UP)) if value is not None else None


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(SHANGHAI) if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _public_url(value):
    if not isinstance(value, str) or len(value) > 2000:
        return None
    try:
        parsed = urlsplit(value)
        return value if (parsed.scheme in {'https', 'http'} and parsed.hostname
                         and parsed.username is None and parsed.password is None) else None
    except ValueError:
        return None


def _quote(result, instrument_id, now):
    bad = {'status': 'invalid', 'instrument_id': instrument_id, 'error': '行情身份、数值或时间未通过核对'}
    raw = result.get('quote') if isinstance(result, dict) and result.get('ok') is True else None
    if not isinstance(raw, dict):
        return {'status': 'missing', 'instrument_id': instrument_id, 'error': '未取得可用行情'}
    fund = instrument_id.startswith('cn:fund:')
    kind, asset_type, unit = ('disclosed_nav', 'fund', 'CNY') if fund else ('index_level', 'index', 'points')
    value = _decimal(raw.get('value'))
    if (raw.get('instrument_id') != instrument_id or raw.get('code') != instrument_id.split(':')[-1][:6]
            or raw.get('asset_type') != asset_type or raw.get('kind') != kind or raw.get('unit') != unit
            or value is None or value <= 0 or not isinstance(raw.get('name'), str) or not raw['name'].strip()
            or not isinstance(raw.get('source_name'), str) or not raw['source_name'].strip()
            or _public_url(raw.get('source_url')) is None):
        return bad
    fetched = _timestamp(raw.get('fetched_at'))
    if fetched is None or fetched > now:
        return bad
    result = {key: raw.get(key) for key in ('instrument_id', 'name', 'code', 'asset_type', 'kind',
              'unit', 'as_of', 'fetched_at', 'source_name', 'freshness_note', 'time_kind')}
    result.update(value=float(value), change_percent=_percent(_decimal(raw.get('change_percent'))),
                  source_url=_public_url(raw.get('source_url')))
    if fund:
        observed = _date(raw.get('as_of'))
        if observed is None or observed > now.date() or observed > fetched.date():
            return bad
        result.update(status='disclosed', nav_date=observed.isoformat(), published_at=None,
                      freshness_note='已披露单位净值，日期为净值所属日；公告时刻未知，不是盘中价格或申赎成交价。')
        if (now.date() - observed).days > 7 or now - fetched > MAX_SNAPSHOT_AGE:
            result.update(status='stale', error='净值或获取记录较旧，仅供核对历史记录')
    else:
        observed = _timestamp(raw.get('as_of'))
        if observed is None or observed > now or observed > fetched + timedelta(seconds=60):
            return bad
        local_time = now.time().replace(tzinfo=None)
        session = (now.weekday() < 5 and (daytime(9, 30) <= local_time <= daytime(11, 30)
                                        or daytime(13) <= local_time <= daytime(15)))
        result['status'] = 'available'
        if (not session or observed.date() != now.date() or now - observed > MAX_SNAPSHOT_AGE
                or now - fetched > MAX_SNAPSHOT_AGE):
            result.update(status='stale', error='非盘中监测时段或指数快照不够新，不作为今日操作触发')
    return result


def _index_valuation(holdings, amounts, dates, cash, market, now, deadline):
    """Roll each reported end-of-day amount using the selected index's close ratio."""
    cutoff = now.date() - timedelta(days=now.time() < daytime(15))
    earliest = {}
    for row, amount, base in zip(holdings, amounts, dates):
        index_id = row.get('index_id')
        if (amount is not None and base and base <= cutoff
                and isinstance(index_id, str) and _INDEX.fullmatch(index_id)):
            earliest[index_id] = min(base, earliest.get(index_id, base))
    histories = {}
    get_closes = getattr(market, 'get_index_closes', None)
    if callable(get_closes):
        for index_id, base in earliest.items():
            if time.monotonic() >= deadline:
                break
            try:
                start = base - timedelta(days=min(14, (base - date.min).days))
                histories[index_id] = get_closes(index_id, start, cutoff)
            except (ProviderError, ValueError, TypeError):
                continue

    estimates, values = [], []
    for row, amount, input_date in zip(holdings, amounts, dates):
        index_id = row.get('index_id')
        item = {'id': row.get('id'), 'code': row.get('code'), 'name': row.get('name'),
                'registered_amount': _money(amount), 'registered_date': input_date.isoformat() if input_date else None}
        estimates.append(item)
        if amount is None or not input_date:
            item['reason'] = '请填写持仓金额和金额所属日。'
            continue
        if input_date > cutoff:
            item['reason'] = '金额所属日尚未有可用的当日收盘基准。'
            continue
        if not isinstance(index_id, str) or not _INDEX.fullmatch(index_id):
            item['reason'] = '请为这只基金选择估算指数。'
            continue
        history = histories.get(index_id) or {}
        closes = history.get('closes') if history.get('instrument_id') == index_id else None
        if not closes:
            item['reason'] = '本轮未取得该指数的有效日线。'
            continue
        valuation_date = max(closes)
        if valuation_date < input_date:
            item['reason'] = '日线尚未覆盖你登记金额的日期。'
            continue
        base_date = max((day for day in closes if 0 <= (input_date - day).days <= 14), default=None)
        if base_date is None:
            item['reason'] = '日线未覆盖金额所属日附近的收盘基准。'
            continue
        with localcontext() as context:
            context.prec = 48
            multiplier = closes[valuation_date] / closes[base_date]
            value = (amount * multiplier).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            item.update(index_id=index_id, index_name=history['name'], base_date=base_date.isoformat(),
                        valuation_date=valuation_date.isoformat(), base_close=str(closes[base_date]),
                        close=str(closes[valuation_date]), return_percent=_percent((multiplier - 1) * 100),
                        estimated_value=_money(value), estimated_change=_money(value - amount),
                        source_name=history['source_name'], source_url=_public_url(history['source_url']))
        values.append((valuation_date, value, amount))

    latest = max((day for day, _, _ in values), default=None)
    covered = [(value, amount) for day, value, amount in values if day == latest]
    subtotal = sum((value for value, _ in covered), Decimal(0)) if covered else None
    change = sum((value - amount for value, amount in covered), Decimal(0)) if covered else None
    complete = bool(covered) and len(covered) == len(holdings)
    return {'status': 'complete' if complete else 'partial' if covered else 'unavailable',
            'valuation_date': latest.isoformat() if latest else None, 'covered_count': len(covered),
            'holding_count': len(holdings), 'covered_value': _money(subtotal), 'covered_change': _money(change),
            'estimated_account_value': _money(subtotal + cash) if complete and cash is not None else None,
            'rows': estimates}


def build_review(account, market=None, now=None):
    """Read a saved account; return review data without changing its positions.

    The default provider has a shared request budget and a 45-second
    deadline, including identity discovery. No model is called and no arbitrary URL is accepted.
    """
    fixed_time = now is not None
    now = now or business_now(SHANGHAI)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError('review time must include a timezone')
    now = now.astimezone(SHANGHAI)
    holdings = account.get('holdings') or []
    if not isinstance(holdings, list) or len(holdings) > 40 or any(not isinstance(row, dict) for row in holdings):
        raise ValueError('持仓列表无效或超过40项')
    cash, reserve = _nonnegative(account.get('cash_amount')), _nonnegative(account.get('liquidity_reserve'))
    amounts = [_nonnegative(row.get('amount')) for row in holdings]
    holdings_value = sum(amounts, Decimal(0)) if all(value is not None for value in amounts) else None
    total = cash + holdings_value if cash is not None and holdings_value is not None else None
    available_cash = max(Decimal(0), cash - reserve) if cash is not None and reserve is not None else None
    missing, warnings = [], [
        '资产总额、盈亏及仓位按你录入的持仓金额计算；未接入交易账户，不代表完整账户或实时市值。',
        '申赎开放状态、费率、持有期和平台截止时间尚未核实；建议给出操作方向，不直接生成订单或交易金额。',
        '未接入交易日历；只用带时刻的近期指数快照辅助观察，休市或旧快照不产生当日交易触发。',
    ]
    for key, label in (
        ('cash_amount', '补充现金余额可计算账户总额及账户仓位'),
        ('liquidity_reserve', '补充流动性预留可评估新增资金空间'),
        ('horizon_months', '补充投资期限可评估资金使用期限与持仓的匹配'),
        ('max_loss_percent', '补充亏损承受偏好可讨论账户风险安排'),
        ('max_daily_trade_amount', '补充单日额度可约束未来操作规模'),
    ):
        if _nonnegative(account.get(key)) is None:
            missing.append(label)
    if not isinstance(account.get('purpose'), str) or not account['purpose'].strip():
        missing.append('补充资金用途可进一步评估持仓与资金安排的匹配')
    if holdings_value is None:
        missing.append('补充有效持仓金额可计算完整持仓合计')
    dates = [_date(row.get('nav_date')) for row in holdings]
    if any(day is None or day > now.date() or (now.date() - day).days > 7 for day in dates):
        missing.append('补充近期持仓金额所属日期可核对时点及该项的目标仓位偏离')
    mixed_dates = len({day for day in dates if day is not None}) > 1
    if mixed_dates:
        missing.append('补充统一日期的持仓金额可比较同一时点的账户仓位')
    if any(_nonnegative(row.get('target_weight')) is None for row in holdings):
        missing.append('设置自行确认的目标仓位可评估相对目标的偏离')
    if any(not isinstance(row.get('index_id'), str) or not _INDEX.fullmatch(row['index_id']) for row in holdings):
        missing.append('选择监测指数可增加指数观察；基金披露净值观察不受影响')
    if any(_nonnegative(row.get('shares')) is None for row in holdings):
        missing.append('补充持有份额可按披露净值计算独立的估算金额')
    risk_limit = _nonnegative(account.get('max_loss_percent'))
    horizon = _nonnegative(account.get('horizon_months'))
    conservative = []
    if risk_limit == 0:
        conservative.append('你确认不能承受亏损，当前有风险基金不应因指数下跌继续加仓。')
    if horizon is not None and horizon < 12:
        conservative.append('资金使用期限不足一年，先核对资金用途与基金风险的匹配，不把短期反弹作为加仓依据。')
    if cash is not None and reserve is not None and cash < reserve:
        conservative.append('登记现金不足以覆盖预留资金，先处理流动性缺口，暂缓新增投资。')
    account_observations = []
    if holdings_value is not None and holdings:
        account_observations.append(f'已登记 {len(holdings)} 只基金，持仓金额合计 {_money(holdings_value)} 元。')
    if cash is not None:
        account_observations.append(f'已登记现金 {_money(cash)} 元；现金只计入账户总额一次。')
    if total is not None:
        account_observations.append(f'按录入数据计算，账户总额 {_money(total)} 元。')
        if total > 0:
            account_observations.append(f'现金占账户 {_percent(cash / total * 100)}%，基金占账户 {_percent(holdings_value / total * 100)}%。')
    if holdings and any(day is None or day > now.date() for day in dates):
        account_observations.append('部分持仓金额所属日期未知或无效；以上金额和仓位是录入快照，不是今日市值。')
    elif holdings and (mixed_dates or any((now.date() - day).days > 7 for day in dates)):
        account_observations.append('持仓金额日期不一致或较旧；以上合计是登记记录汇总，不代表同一时点的当前市值。')
    if available_cash is not None:
        account_observations.append(f'按登记现金扣除预留资金后的余额为 {_money(available_cash)} 元；这不是建议投入金额。')
    account_observations.extend(conservative)
    if risk_limit is not None:
        account_observations.append(f'你填写的 {_percent(risk_limit)}% 是账户亏损承受偏好，不能作为每只基金的成本止损线。')
    account_observations.append('缺少经过资金进出调整的账户净值历史，无法计算账户最大回撤或判断是否触及账户回撤阈值。')
    band = _nonnegative(account.get('band_percent'))
    band = band if band is not None and band <= 50 else Decimal(5)
    quotes = {}
    deadline = time.monotonic() + MAX_SECONDS
    if market is None and holdings:
        settings = replace(get_settings(), provider_timeout=3, provider_retries=0, provider_cache_ttl=0)
        market = DomesticMarketProvider(settings, deadline=deadline, request_budget=RequestBudget(MAX_REQUESTS))
    valuation = _index_valuation(holdings, amounts, dates, cash, market, now, deadline)

    def fetch(identity):
        if identity in quotes:
            return deepcopy(quotes[identity])
        if time.monotonic() >= deadline:
            observed = {'status': 'missing', 'instrument_id': identity, 'error': '本轮行情时间预算已用完'}
        else:
            try:
                http = getattr(market, 'http', None)
                prior_deadline = getattr(http, 'deadline', None)
                if http is not None:
                    http.deadline = min(prior_deadline, deadline) if prior_deadline is not None else deadline
                try:
                    response = market.get_quote(identity)
                finally:
                    if http is not None:
                        http.deadline = prior_deadline
                # Network fetch timestamps occur after this review started.
                # Explicit test clocks stay fixed; live observations use the
                # clock after receipt, never the pre-request time.
                observed = _quote(response, identity, now if fixed_time else business_now(SHANGHAI))
            except ProviderError as error:
                observed = {'status': 'missing', 'instrument_id': identity,
                            'error': '公开行情暂不可用，请稍后重新核对', 'error_code': error.code}
            except Exception:
                observed = {'status': 'missing', 'instrument_id': identity, 'error': '行情查询未完成'}
        quotes[identity] = observed
        return deepcopy(observed)

    items = []
    for row, amount, value_date in zip(holdings, amounts, dates):
        code = row.get('code')
        fund = (fetch(f'cn:fund:{code}.OF') if isinstance(code, str) and re.fullmatch(r'\d{6}', code)
                else {'status': 'invalid', 'error': '基金代码须为六位数字'})
        index_id = row.get('index_id')
        index = (fetch(index_id) if isinstance(index_id, str) and _INDEX.fullmatch(index_id)
                 else {'status': 'missing', 'error': '尚未指定可核实的监测指数'})
        cost = _nonnegative(row.get('cost_amount'))
        pnl = amount - cost if amount is not None and cost is not None else None
        target = _nonnegative(row.get('target_weight'))
        target = target if target is not None and target <= 100 else None
        weight = amount / total * 100 if amount is not None and total is not None and total > 0 else None
        deviation = weight - target if weight is not None and target is not None else None
        gap = total * target / 100 - amount if total is not None and target is not None and amount is not None else None
        limitations, observations, requirements = [], [], []
        registered_name = str(row.get('name') or '').strip()[:100]
        name = registered_name or str(fund.get('name') or code or '未命名基金')[:100]
        name_ok = bool(fund.get('name') and (not registered_name or
                       re.sub(r'\s+', '', registered_name) == re.sub(r'\s+', '', fund['name'])))
        fund_usable = fund['status'] == 'disclosed' and name_ok
        trend = {'status': 'unavailable', 'reason': '历史净值暂不可用，不能判断近期走势。'}
        history_method = getattr(market, 'get_fund_history', None)
        if fund_usable and callable(history_method) and time.monotonic() < deadline:
            try:
                history = history_method(f'cn:fund:{code}.OF')
                trend = analyze_history(history, f'cn:fund:{code}.OF', fund,
                                        now if fixed_time else business_now(SHANGHAI))
            except ProviderError as error:
                trend = {'status': 'unavailable', 'reason': '本次历史净值查询未完成，系统暂不能判断走势。', 'error_code': error.code}
            except Exception:
                trend = {'status': 'unavailable', 'reason': '本次历史净值解析未完成，系统暂不能判断走势。'}
        if value_date is None:
            value_time_status = 'undated' if not row.get('nav_date') else 'invalid'
        elif value_date > now.date():
            value_time_status = 'invalid'
        elif (now.date() - value_date).days > 7:
            value_time_status = 'stale'
        else:
            value_time_status = 'dated'
        if amount is not None:
            timing = f'{value_date.isoformat()} 的登记金额' if value_date and value_time_status != 'invalid' else '日期未确认的录入金额快照'
            observations.append(f'{timing}为 {_money(amount)} 元。')
        else:
            limitations.append('持仓金额无效，暂不能计算这只基金的金额、成本盈亏或仓位。')
        if pnl is not None:
            observations.append(f'按登记金额与成本计算，成本盈亏 {_money(pnl)} 元'
                                + (f'（{_percent(pnl / cost * 100)}%）。' if cost else '；成本为零，不计算收益率。'))
        else:
            limitations.append('缺少有效成本，成本盈亏未知。')
        holding_weight = amount / holdings_value * 100 if amount is not None and holdings_value and holdings_value > 0 else None
        if weight is not None:
            observations.append(f'占录入账户总额 {_percent(weight)}%。')
        if holding_weight is not None:
            observations.append(f'占已登记基金金额 {_percent(holding_weight)}%；这是基金内的资金集中度，不是行业或风险敞口。')
        if value_time_status != 'dated':
            limitations.append('持仓金额日期未知、较旧或无效；仅分析登记快照，不把它当作今日市值或当前调仓触发。')
            requirements.append('操作前核对该基金持仓金额及所属日期')
        if mixed_dates or any(day is None or day > now.date() for day in dates):
            limitations.append('账户含不同日期或日期未确认的记录；账户仓位与目标差额仅按录入金额汇总计算。')
        if not fund_usable:
            if fund.get('name') and not name_ok:
                limitations.append(f'代码返回名称为“{fund["name"]}”，与登记名称不一致，暂不把该行情归属此持仓。')
                requirements.append('核对基金代码、登记名称及份额类别')
            else:
                limitations.append('近期基金披露净值未通过可用性核对；仍可分析录入金额，净值观察待重新获取。')
                requirements.append('操作前核实基金身份及近期已披露单位净值')
        else:
            observations.append(f'已披露 {fund["nav_date"]} 单位净值 {fund["value"]} 元；属于该净值日，不是盘中申赎价格。')
        index_configured = bool(index_id)
        if index['status'] == 'available':
            observations.append(f'自选观察指数“{index["name"]}”快照时刻 {index["as_of"]}，点位 {index["value"]}；只作为市场观察。')
            limitations.append('自选指数与基金的官方跟踪关系尚未核实；指数变化不能换算为基金净值。')
        elif index_configured:
            limitations.append('自选指数快照缺失、无效或过期，不作为当日交易触发；基金披露净值与录入金额仍可分别观察。')
        else:
            limitations.append('未选择监测指数，当前计划依据持仓记录和基金披露净值。')
        if target is None:
            limitations.append('未设置自行确认的目标仓位，不判断超配或低配，也不生成默认配置。')
        if total is None or total <= 0:
            limitations.append('账户总额未知或为零，无法计算账户仓位及目标金额差额。')
        target_review_available = (deviation is not None and value_time_status == 'dated' and fund_usable)
        target_action_available = (target_review_available and not mixed_dates
                                   and all(day is not None and 0 <= (now.date() - day).days <= 7 for day in dates))
        reasons = []
        action, label = 'watch', '观察披露净值，复核持仓变化'
        if conservative:
            action, label = 'pause_additions', '暂缓新增，优先核对资金安排'
            reasons.extend(conservative)
        elif target_review_available:
            if abs(deviation) > band:
                action, label = 'check_rebalance', '核对后评估再平衡'
                side = '高于' if deviation > 0 else '低于'
                reasons.append(f'按录入金额计算，仓位{side}你设定的目标 {_percent(abs(deviation))} 个百分点，超过 {float(band)} 个百分点的观察带。')
                reasons.append('先复核同一时点的账户金额与申赎成本，再决定是否调整；目标差额不是下单金额。')
                if deviation < 0 and available_cash == 0:
                    reasons.append('扣除预留资金后没有可用现金；不要仅为补足目标仓位新增投入。')
            else:
                action, label = 'hold', '登记仓位未触发目标偏离观察条件'
                reasons.append('按录入金额计算，仓位处于你设定的目标观察带内；继续观察披露净值，不因单日指数涨跌频繁申赎。')
        else:
            if fund_usable:
                reasons.append(f'以 {fund["nav_date"]} 已披露净值为观察起点，后续披露更新时核对基金变化和持仓记录；单个净值点不判断趋势。')
            elif amount is not None:
                reasons.append(f'先保留 {_money(amount)} 元的登记快照作为复核基准，下次更新核对金额与资金进出；行情缺失不影响这项记录分析。')
            else:
                reasons.append('继续核对基金身份和披露记录；当前没有足够的有效金额计算账户仓位。')
            if pnl is not None and pnl < 0:
                reasons.append('记录中的成本亏损可作为复核持有理由与风险敞口的线索，不能单凭它认定应止损或补仓。')
            if target is None:
                reasons.append('目前没有已确认的目标配置，保持观察，不根据单日涨跌临时推导买卖方向。')
        requirements.extend(['操作前核对账户资金、流动性预留及本次可承担金额',
                             '核实平台当日申赎开放状态、截止时间及费率/持有期'])
        nav_value = _decimal(fund.get('value')) if fund_usable else None
        shares = _nonnegative(row.get('shares'))
        estimated = shares * nav_value if shares is not None and nav_value is not None else None
        if shares is None:
            limitations.append('未登记份额，不按披露净值估算持仓金额；继续使用录入金额快照。')
        items.append({'id': row.get('id'), 'code': code, 'name': name, 'value': _money(amount),
            'value_date': value_date.isoformat() if value_date and value_time_status != 'invalid' else None,
            'value_basis': 'user_reported', 'value_time_status': value_time_status,
            'pnl': _money(pnl), 'pnl_percent': _percent(pnl / cost * 100) if pnl is not None and cost else None,
            'weight': _percent(weight), 'holding_weight': _percent(holding_weight),
            'target': _percent(target), 'deviation': _percent(deviation),
            'target_gap_amount': _money(gap), 'target_gap_basis': 'target_allocation_arithmetic_not_order_amount',
            'target_review_available': target_review_available,
            'target_action_available': target_action_available,
            'nav_estimated_value': _money(estimated), 'nav_estimated_value_date': fund.get('nav_date') if estimated is not None else None,
            'fund_quote': fund, 'index_quote': index, 'trend': trend, 'action': action, 'action_label': label,
            'observations': observations, 'limitations': limitations,
            'reasons': reasons, 'requirements': list(dict.fromkeys(requirements)), 'conditional_amount': None,
            'fund_monitoring_available': fund_usable})
    unavailable = any(not item['fund_monitoring_available'] or
                      (row.get('index_id') and item['index_quote']['status'] != 'available')
                      for row, item in zip(holdings, items))
    largest = sorted((item for item in items if item['value'] is not None),
                     key=lambda item: Decimal(item['value']), reverse=True)[:3]
    if largest:
        account_observations.append('登记金额最大的持仓：' + '；'.join(
            f'{item["name"]} {item["value"]} 元'
            + (f'（占基金金额 {item["holding_weight"]}%）' if item['holding_weight'] is not None else '')
            for item in largest) + '。')
    capabilities = {
        'snapshot_analysis': bool(items) and any(amount is not None for amount in amounts),
        'fund_monitoring': any(item['fund_monitoring_available'] for item in items),
        'target_rebalance': any(item['target_review_available'] for item in items),
        'account_drawdown': False, 'trade_sizing': False,
        'fund_trends': any(item['trend']['status'] == 'available' for item in items),
    }
    status = 'empty' if not holdings else 'partial' if unavailable else 'ready'
    summary = ('录入基金代码和持仓金额即可开始账户观察。' if not holdings else
               '已按账户记录整理优先复核事项；部分行情暂不可用，相关判断已单独限制。尚未形成今日买卖信号。' if unavailable else
               '按账户记录列出优先复核事项、依据和下一步；这些事项尚不构成今日买卖信号。')
    finished = now if fixed_time else business_now(SHANGHAI).astimezone(SHANGHAI)
    review = {'version': REVIEW_VERSION, 'as_of': finished.isoformat(), 'review_date': finished.date().isoformat(),
        'account_revision': account.get('revision', 0), 'status': status, 'summary': summary,
        'account_observations': account_observations, 'capabilities': capabilities,
        'total_assets': _money(total), 'holdings_value': _money(holdings_value), 'cash_amount': _money(cash),
        'available_cash': _money(available_cash), 'index_valuation': valuation,
        'items': items, 'missing': list(dict.fromkeys(missing)),
        'warnings': warnings, 'execution_ready': False, 'trading_calendar_verified': False,
        'model_calls': 0, 'data_requests_limit': getattr(getattr(getattr(market, 'http', None), 'budget', None), 'maximum', MAX_REQUESTS),
        'provider_requests': getattr(getattr(getattr(market, 'http', None), 'budget', None), 'used', None)}
    return enrich_decisions(review, account)
