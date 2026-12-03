"""Validate disclosed history and calculate transparent, unbacktested indicators.

The path compounds source-reported daily percentage changes, not raw unit NAV:
raw NAV can drop mechanically on distributions. This is not an account return,
an executable price, a verified total-return index, or an intraday forecast.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit


def _number(value):
    if value is None or isinstance(value, bool) or len(str(value)) > 40:
        raise ValueError('invalid number')
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError('invalid number') from None
    if not number.is_finite():
        raise ValueError('invalid number')
    return number


def analyze_history(response, identity, quote, now):
    unavailable = {'status': 'unavailable', 'instrument_id': identity,
                   'reason': '历史净值不足或数据校验未通过，暂不能判断近期走势。'}
    try:
        if (not isinstance(response, dict) or response.get('ok') is not True
                or response.get('instrument_id') != identity or response.get('code') != identity.split(':')[-1][:6]
                or response.get('name') != quote.get('name') or quote.get('status') != 'disclosed'
                or quote.get('instrument_id') != identity or quote.get('code') != response.get('code')
                or quote.get('kind') != 'disclosed_nav' or quote.get('asset_type') != 'fund'):
            return unavailable
        source = urlsplit(response['source_url'])
        if (source.scheme != 'https' or source.hostname != 'fund.eastmoney.com'
                or source.path != '/pingzhongdata/' + response['code'] + '.js' or source.username or source.password):
            return unavailable
        fetched = datetime.fromisoformat(response['fetched_at'].replace('Z', '+00:00'))
        if fetched.tzinfo is None or fetched > now or now - fetched > timedelta(minutes=15):
            return unavailable
        rows = response['rows']
        if not isinstance(rows, list) or not 61 <= len(rows) <= 80:
            return {**unavailable, 'reason': '当前未取得至少 61 个披露日的数据，无法比较短期与中期走势。'}
        parsed = []
        for raw in rows:
            day = date.fromisoformat(raw['date'])
            nav = _number(raw['nav'])
            if nav <= 0 or nav > 1000000 or day > now.date() or day > fetched.astimezone(now.tzinfo).date():
                return unavailable
            parsed.append((day, nav, raw['change_percent']))
        if any(a[0] >= b[0] for a, b in zip(parsed, parsed[1:])):
            return unavailable
        parsed = parsed[-61:]
        if len({r[0] for r in parsed}) != 61:
            return unavailable
        if any((b[0] - a[0]).days > 20 for a, b in zip(parsed, parsed[1:])):
            return {**unavailable, 'reason': '历史披露日期存在较长中断，不能按连续走势分析。'}
        latest_date, latest_nav, _ = parsed[-1]
        if now.date() - latest_date > timedelta(days=7):
            return {**unavailable, 'status': 'stale', 'latest_date': latest_date.isoformat(),
                    'reason': '历史数据距本次分析超过 7 天，不用旧走势生成本次买卖倾向。'}
        if quote.get('nav_date') != latest_date.isoformat() or abs(_number(quote['value']) - latest_nav) > Decimal('0.000001'):
            return {**unavailable, 'reason': '历史序列与最新净值快照不一致，本次不使用该走势。'}
        path = [Decimal(100)]
        for _, _, raw_change in parsed[1:]:
            change = _number(raw_change)
            if not -30 <= change <= 30:
                return {**unavailable, 'reason': '历史日增长率有缺失或异常，未用单位净值变化替代。'}
            path.append(path[-1] * (1 + change / 100))
        latest = path[-1]
        ma20, ma60 = sum(path[-20:]) / 20, sum(path[-60:]) / 60
        def pct(value):
            return float(value.quantize(Decimal('.0001')))
        momentum20, momentum60 = latest / path[-21] - 1, latest / path[0] - 1
        signal = ('weak' if latest < ma20 < ma60 and momentum20 < 0 and momentum60 < 0 else
                  'strong' if latest > ma20 > ma60 and momentum20 > 0 and momentum60 > 0 else 'mixed')
        return {'status': 'available', 'instrument_id': identity, 'latest_date': latest_date.isoformat(),
                'first_date': parsed[0][0].isoformat(), 'observations': 61, 'signal': signal,
                'return_20d': pct(momentum20 * 100), 'return_60d': pct(momentum60 * 100),
                'ma20_gap_percent': pct((latest / ma20 - 1) * 100),
                'ma60_gap_percent': pct((latest / ma60 - 1) * 100),
                'source_name': response.get('source_name') or '天天基金历史披露数据',
                'source_url': response['source_url'], 'fetched_at': response['fetched_at'],
                'basis': 'source_reported_daily_changes_compounded',
                'method': '以来源披露的日增长率串联计算 20/60 个披露期间变化及均线；不是日内预测，也不是已验证的总回报或账户收益。',
                'strategy_validated': False}
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return unavailable
