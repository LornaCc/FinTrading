"""Conservative mappings from SDK tables to traceable numeric records.

Unrecognised columns remain in the snapshot and bounded rows, never receive a
guessed metric or unit. Report end, announcement date and retrieval time differ.
"""
import calendar
from datetime import date
import hashlib
import json
import math
import re
from decimal import Decimal, InvalidOperation

from ..providers import ProviderError

DATASETS = ("income", "balance", "cashflow", "price_history", "fund_profile", "fund_nav", "fund_holdings", "fund_fees")
FINANCIAL = {"income", "balance", "cashflow"}
ANNOUNCEMENT_KEYS = ("NOTICE_DATE", "ANNOUNCE_DATE", "公告日期", "公告日", "发布日期", "publish_date")
REPORT_KEYS = ("REPORT_DATE", "报告期", "报告日期", "报告期末", "period_end")

# Four principal measures per statement keep output bounded. No fallback from
# operating revenue to total revenue (banking/insurance scopes differ).
FINANCIAL_FIELDS = {
    "income": (
        ("revenue", ("OPERATE_INCOME", "营业收入"), "operating_revenue"),
        ("net_income", ("NETPROFIT", "净利润"), "consolidated_net_profit"),
        ("operating_income", ("OPERATE_PROFIT", "营业利润"), "operating_profit"),
        ("parent_net_income", ("PARENT_NETPROFIT", "归属于母公司所有者的净利润", "归母净利润"), "parent_net_profit"),
    ),
    "balance": (
        ("assets", ("TOTAL_ASSETS", "资产总计"), "total_assets"),
        ("liabilities", ("TOTAL_LIABILITIES", "负债合计"), "total_liabilities"),
        ("equity", ("TOTAL_EQUITY", "所有者权益合计"), "total_equity_including_minority"),
        ("monetary_funds", ("MONETARYFUNDS", "货币资金"), "monetary_funds_not_cash_equivalents"),
    ),
    "cashflow": (
        ("operating_cash_flow", ("NETCASH_OPERATE", "经营活动产生的现金流量净额"), "operating_cash_flow"),
        ("investing_cash_flow", ("NETCASH_INVEST", "投资活动产生的现金流量净额"), "investing_cash_flow"),
        ("financing_cash_flow", ("NETCASH_FINANCE", "筹资活动产生的现金流量净额"), "financing_cash_flow"),
        ("net_change_cash", ("CCE_ADD", "现金及现金等价物净增加额"), "net_change_cash_equivalents"),
    ),
}


def parse_date(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, date):
        return value.isoformat()[:10]
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        text = text[:4] + "-" + text[4:6] + "-" + text[6:]
    match = re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})(?:日|$|[ T])", text)
    if not match:
        return None
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return None


def date_field(row, keys):
    for key in keys:
        value = parse_date(row.get(key))
        if value:
            return value
    return None


def report_date(row):
    direct = date_field(row, REPORT_KEYS)
    if direct:
        return direct
    quarter = str(row.get("季度", ""))
    match = re.search(r"(20\d{2})年?\s*(?:第)?([1-4一二三四])季度", quarter)
    if match:
        year, quarter_number = match.groups()
        q = int(quarter_number) if quarter_number.isdigit() else "一二三四".index(quarter_number) + 1
        month = q * 3
        return date(int(year), month, calendar.monthrange(int(year), month)[1]).isoformat()
    return None


def finite_number(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "")
        if not re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", value):
            return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _amount_number(value):
    """Financial-statement amounts only; quote/NAV/rate parsing is unchanged."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip().replace(',', '')
    if len(text) > 1000 or not re.fullmatch(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?', text):
        return None
    try:
        number = Decimal(text)
        return str(number) if number.is_finite() else None
    except InvalidOperation:
        return None


def normalize_code(dataset, code):
    if not isinstance(code, str) or len(code) > 50:
        raise ProviderError("invalid_params", "code 必须为明确的国内股票或基金代码")
    text = code.strip()
    if dataset.startswith("fund_"):
        match = re.fullmatch(r"(?:(?:cn:)?fund:)?(\d{6})(?:\.OF)?", text, re.I)
        if not match:
            raise ProviderError("invalid_params", "基金数据使用六位场外基金代码或 fund:000001，不接受 ETF 行情标识")
        return match.group(1), "OF", "fund:" + match.group(1)
    text = re.sub(r"^cn:(?:stock:)?", "", text, flags=re.I)
    match = (re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", text, re.I)
             or re.fullmatch(r"(\d{6})", text))
    if match:
        number = match.group(1)
        exchange = match.group(2).upper() if len(match.groups()) > 1 else None
    else:
        prefixed = re.fullmatch(r"(SH|SZ|BJ)\.?(\d{6})", text, re.I)
        if not prefixed:
            raise ProviderError("invalid_params", "股票数据使用六位 A 股代码，可附 SH/SZ/BJ 市场")
        exchange, number = prefixed.group(1).upper(), prefixed.group(2)
    expected = "SH" if number.startswith("6") else "SZ" if number.startswith(("0", "3")) else "BJ" if number.startswith(("4", "8", "9")) else None
    if expected is None or (exchange and exchange != expected):
        raise ProviderError("unsupported_market", "本接口仅接 A 股股票；指数、ETF、境外证券不复用股票财报/历史价格")
    exchange = exchange or expected
    return number, exchange, "cn:" + number + "." + exchange


def source_url(dataset, number, exchange, provider):
    if provider == "baostock":
        return "https://www.baostock.com/mainContent?file=stockKData.md"
    if dataset in FINANCIAL:
        return "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/Index?type=web&code=" + exchange.lower() + number
    if dataset == "price_history":
        return "https://quote.eastmoney.com/" + exchange.lower() + number + ".html"
    if dataset == "fund_holdings":
        return "https://fundf10.eastmoney.com/ccmx_" + number + ".html"
    if dataset == "fund_fees":
        return "https://fundf10.eastmoney.com/jjfl_" + number + ".html"
    return "https://fund.eastmoney.com/" + number + ".html"


def filter_rows(dataset, rows, number, exchange, start, end, cutoff):
    kept = []
    omissions = {"outside_period": 0, "after_cutoff": 0, "unknown_announcement_date": 0,
                 "unknown_observation_date": 0, "identity_mismatch": 0}
    for row in rows:
        identity_keys = (("SECURITY_CODE", "SECUCODE") if dataset in FINANCIAL
                         else ("基金代码",) if dataset.startswith("fund_") else ("code", "股票代码"))
        allowed = {number, number + "." + exchange, exchange.lower() + "." + number}
        if any(row.get(key) is not None and str(row[key]).strip() not in allowed for key in identity_keys):
            omissions["identity_mismatch"] += 1
            continue
        if dataset in FINANCIAL or dataset == "fund_holdings":
            observed = report_date(row)
        elif dataset in {"fund_nav", "price_history"}:
            observed = date_field(row, ("date", "日期", "净值日期"))
        else:
            observed = None
        if dataset in FINANCIAL | {"fund_holdings", "fund_nav", "price_history"} and not observed:
            omissions["unknown_observation_date"] += 1
            continue
        if observed and ((start and observed < start) or (end and observed > end)):
            omissions["outside_period"] += 1
            continue
        if cutoff:
            announced = date_field(row, ANNOUNCEMENT_KEYS)
            if dataset == "price_history":
                if observed > cutoff:
                    omissions["after_cutoff"] += 1
                    continue
            elif not announced:
                # Valuation date and holdings/report end never prove when public.
                omissions["unknown_announcement_date"] += 1
                continue
            elif announced > cutoff or (observed and observed > cutoff):
                omissions["after_cutoff"] += 1
                continue
        kept.append((observed or "", row))
    if dataset in FINANCIAL | {"fund_holdings", "fund_nav", "price_history"}:
        kept.sort(key=lambda item: item[0])
    return [row for _, row in kept], omissions


def numeric_records(dataset, rows, number, entity_id, provider, url, snapshot_id):
    records, missing = [], set()
    for row_index, row in enumerate(rows):
        name = row.get("SECURITY_NAME_ABBR") or row.get("证券简称") or row.get("基金简称") or row.get("基金名称") or ""
        announced = date_field(row, ANNOUNCEMENT_KEYS)
        end = report_date(row) if dataset in FINANCIAL | {"fund_holdings"} else date_field(row, ("date", "日期", "净值日期"))
        start = (end[:4] + "-01-01") if end and dataset in {"income", "cashflow"} else end
        currency_raw = row.get("CURRENCY") or row.get("币种")
        currency = {"CNY": "CNY", "RMB": "CNY", "人民币": "CNY", "USD": "USD", "美元": "USD", "HKD": "HKD", "港元": "HKD"}.get(str(currency_raw))
        # EM monetary table columns use base currency amounts. Missing currency
        # remains unknown; no inference from a stock's listing market.
        unit = {"CNY": "元", "USD": "美元", "HKD": "港元"}.get(currency, "")
        explicit_unit = row.get("金额单位") or row.get("单位")
        if explicit_unit in {"元", "万元", "亿元", "美元", "港元"}:
            unit = explicit_unit
        values = []
        if dataset in FINANCIAL:
            for metric, keys, scope in FINANCIAL_FIELDS[dataset]:
                key = next((key for key in keys if key in row and _amount_number(row[key]) is not None), None)
                if key is None:
                    missing.add(metric)
                    continue
                values.append((metric, key, _amount_number(row[key]), unit, currency,
                               scope + (";year_to_date" if dataset != "balance" else ";point_in_time_balance")))
        elif dataset == "price_history":
            for metric, keys in (("close", ("close", "收盘")), ("open", ("open", "开盘")),
                                 ("high", ("high", "最高")), ("low", ("low", "最低"))):
                key = next((key for key in keys if finite_number(row.get(key)) is not None), None)
                if key:
                    values.append((metric, key, finite_number(row[key]), "元", "CNY", "daily_stock_price"))
                else:
                    missing.add(metric)
        elif dataset == "fund_nav":
            for metric, key in (("unit_nav", "单位净值"), ("accumulated_nav", "累计净值")):
                value = finite_number(row.get(key))
                if value is not None and value > 0:
                    # Some domestic fund codes are USD/HKD share classes. The
                    # name/type catalogue does not provide an authoritative
                    # currency field, so do not guess CNY for every NAV.
                    nav_unit = {"CNY": "元/份", "USD": "美元/份", "HKD": "港元/份"}.get(currency, "")
                    values.append((metric, key, value, nav_unit, currency, "disclosed_nav_not_intraday_estimate;not_total_return"))
                else:
                    missing.add(metric)
        elif dataset == "fund_holdings":
            holding = str(row.get("股票代码", ""))
            if re.fullmatch(r"\d{5,6}", holding):
                for metric, key, measure_unit, measure_currency in (
                    ("holding_weight_" + holding, "占净值比例", "%", None),
                    ("holding_shares_" + holding, "持股数", "万股", None),
                    ("holding_value_" + holding, "持仓市值", "万元", "CNY"),
                ):
                    value = finite_number(row.get(key))
                    if value is not None:
                        values.append((metric, key, value, measure_unit, measure_currency, "reported_holding:" + holding))
        # Profile and conditional fee tables remain qualitative/raw. A rate with
        # amount/holding-period tiers must not be turned into a universal fee.
        for metric, tag, value, measure_unit, measure_currency, scope in values:
            number_metadata = {}
            if dataset in FINANCIAL:
                legacy = isinstance(row.get(tag), float) or row.get('_source_number_version') == 'legacy-sdk-float-v1'
                number_metadata = {'value_text': value, 'value_type': 'decimal_string',
                    'number_version': 'legacy-float-v1' if legacy else 'decimal-string-v1',
                    'precision_status': 'legacy_precision_unknown' if legacy else 'exact'}
            records.append({"entity_id": entity_id, "entity_name": str(name), "metric": metric,
                            "value": value, "unit": measure_unit, "currency": measure_currency,
                            **number_metadata,
                            "period_start": start, "period_end": end, "publish_date": announced,
                            "provider": provider, "source_url": url, "raw_tag": tag,
                            "metric_scope": scope, "acquisition_method": "structured_api",
                            "snapshot_id": snapshot_id, "returned_row_index": row_index,
                            "raw_row_hash": hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
                            "accounting_basis": "PRC GAAP; upstream restatements not point-in-time guaranteed" if dataset in FINANCIAL else None})
    return records, sorted(missing)
