"""Public market snapshots: Eastmoney discovery, Tencent quotes, disclosed NAV.

NAV endpoint/field names follow AKShare's official fund_em.py; no JavaScript eval,
SDK credentials or intraday fund-estimate service is used. These are third-party
website adapters, not a licensed exchange feed or a promised latency service.
"""
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..providers import ProviderError
from .catalog import US_MARKET_IDS, US_SYMBOL, fallback_catalog, instrument
from .http import MarketHTTP
from .sectors import get_sector_overview, reviewed_instruments

_TYPES = {"stock", "index", "etf", "fund"}
_ID = re.compile(r"^cn:(stock|index|etf|fund):(\d{6})\.(SH|SZ|BJ|OF)$")
_US_EXCHANGES = "|".join(US_MARKET_IDS)
_US_ID = re.compile(rf"^us:(stock|etf):({US_SYMBOL.pattern})\.({_US_EXCHANGES})$")
_US_QUALIFIED = re.compile(rf"({US_SYMBOL.pattern})\.(US|{_US_EXCHANGES})")
_US_NAMES = re.compile(r"[A-Za-z][A-Za-z0-9 ._'&-]{0,99}")
_US_SUGGEST_MARKETS = {market_id: exchange for exchange, market_id in US_MARKET_IDS.items()}
_US_TENCENT_LISTINGS = {"NASDAQ": "OQ", "NYSE": "N", "AMEX": "AM"}
_NASDAQ_MARKETS = {"NASDAQ-GS": "NASDAQ", "NASDAQ-GM": "NASDAQ", "NASDAQ-CM": "NASDAQ", "PSE": "AMEX"}
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_NEW_YORK = ZoneInfo("America/New_York")


def number(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def parse_json(response):
    try:
        data = json.loads(response["body"])
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeDecodeError):
        raise ProviderError("invalid_response", "行情来源未返回有效 JSON 对象") from None


class DomesticMarketProvider:
    def __init__(self, settings, deadline=None, on_event=None, transport=None, request_budget=None):
        self.http = MarketHTTP(settings, deadline, on_event, transport, request_budget=request_budget)
        self._catalog = fallback_catalog()
        self._instruments = dict(self._catalog)
        self._instruments.update(reviewed_instruments())

    def capability(self):
        return {"provider": "domestic_public", "available": True,
                "reason": "已实现无需 Key 的公开网页适配；来源故障、限流或缺值会明确返回",
                "markets": ["CN", "US"], "tools": ["search_instruments", "get_quote", "get_sector_overview"],
                "asset_types": sorted(_TYPES), "limits": {
                    "coverage": "A股、国内指数、ETF和场外公募；美国上市股票与ETF的美元公开行情快照",
                    "fallback_catalog_size": len(self._catalog), "authentication": "none",
                    "latency": "not guaranteed; use actual provider timestamps",
                    "fund_value": "disclosed NAV only; money-market yield and intraday estimates unsupported",
                    "quote_cache_seconds_max": min(30, self.http.cache_ttl),
                    "sector_overview": "reviewed CN innovative-drug/robotics board and proxy snapshots; other themes use bounded name-matched ETF observations; breadth/leaders unknown",
                    "max_requests": self.http.budget.maximum}}

    def get_sector_overview(self, query, market="CN"):
        return get_sector_overview(self, query, market)

    def search_instruments(self, query, asset_type=None, limit=5, *, market=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 100:
            raise ProviderError("invalid_params", "请输入 1-100 字符的证券名称或代码")
        if asset_type is not None and (not isinstance(asset_type, str) or asset_type not in _TYPES):
            raise ProviderError("invalid_params", "asset_type 仅支持 stock、index、etf、fund")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ProviderError("invalid_params", "limit 必须为 1-20 整数")
        if market is not None and market not in ("CN", "US"):
            raise ProviderError("unsupported_market", "标的检索支持 CN 和 US 市场")
        query = query.strip()
        us_id = _US_ID.fullmatch(query)
        us_qualified = _US_QUALIFIED.fullmatch(query.upper())
        us_symbol = us_id[2] if us_id else us_qualified[1] if us_qualified else None
        if market is None and us_symbol:
            market = "US"
        lookup = us_symbol or query
        normalized_symbol = lookup.upper().replace("_", ".").replace("-", ".")
        class_symbol = US_SYMBOL.fullmatch(normalized_symbol) and "." in normalized_symbol
        eastmoney_query = normalized_symbol.replace(".", "_") if class_symbol else lookup
        candidates, note = {}, ""
        for iid, row in self._catalog.items():
            if market != "US" and (asset_type is None or row["asset_type"] == asset_type) and (
                    query.casefold() in (iid.casefold(), row["code"].casefold(),
                                         (row["code"] + "." + row["exchange"]).casefold())
                    or query in row["aliases"] or query in row["name"]):
                candidates[iid] = dict(row)
        try:
            data = parse_json(self.http.request("suggest", query=eastmoney_query))
            table = data.get("QuotationCodeTable")
            if not isinstance(table, dict) or not isinstance(table.get("Data"), list):
                raise ProviderError("invalid_response", "东财检索响应缺少候选表")
            for raw in table["Data"][:100]:
                row = self._suggest_instrument(raw)
                if (row and (market is None or row["market"] == market)
                        and (asset_type is None or row["asset_type"] == asset_type)):
                    candidates[row["instrument_id"]] = row
            self.http.remaining()
        except ProviderError as exc:
            if exc.code in {"deadline_exceeded", "provider_budget_exceeded"}:
                raise
            if not candidates:
                raise
            note = f"在线名称检索不可用（{exc.code}），仅返回已声明的有限目录候选。"
        if (market != "CN" and asset_type in (None, "stock", "etf") and _US_NAMES.fullmatch(lookup)
                and not any(row["code"] == normalized_symbol or row["name"].casefold() == lookup.casefold()
                            for row in candidates.values())):
            try:
                us_matches = self._search_us_names(normalized_symbol if class_symbol else lookup, asset_type)
                candidates.update((row["instrument_id"], row) for row in us_matches)
            except ProviderError as exc:
                if exc.code in {"deadline_exceeded", "provider_budget_exceeded"}:
                    raise
                note = f"美股英文标的补充检索未完成（{exc.code}）。"
        # A code may identify three asset types; provider order never selects one.
        rows = list(candidates.values())
        self._instruments.update(candidates)
        literal_id = _ID.fullmatch(query) or us_id
        literal_code = re.fullmatch(r"(\d{6})(?:\.(SH|SZ|BJ|OF))?", query.upper())
        if literal_id:
            rows = [row for row in rows if row["instrument_id"] == query]
        elif literal_code:
            rows = [row for row in rows if row["code"] == literal_code.group(1)
                    and (not literal_code.group(2) or row["exchange"] == literal_code.group(2))]
        elif us_qualified:
            rows = [row for row in rows if row["market"] == "US" and row["code"] == us_qualified[1]
                    and us_qualified[2] in ("US", row["exchange"])]
        # A curated equivalence for one benchmark's SH/SZ quote identifiers.
        # Literal codes remain literal; unrelated funds/ETFs are never merged.
        if not literal_id and not literal_code:
            canonical = next((r for r in rows if r["instrument_id"] == "cn:index:000300.SH"), None)
            alternate = next((r for r in rows if r["instrument_id"] == "cn:index:399300.SZ"
                              and r["name"] == "沪深300"), None)
            if canonical and alternate and canonical["name"] == "沪深300":
                canonical["alternate_codes"] = ["399300.SZ"]
                canonical["alias_group"] = "沪深300指数"
                rows = [r for r in rows if r is not alternate]
        exact = [row for row in rows if query == row["name"] or query in row.get("aliases", ())
                 or row["market"] == "US" and row["code"] == normalized_symbol]
        # Named exact matches beat fuzzy suggestions, but numeric ambiguity remains.
        if exact and not re.fullmatch(r"\d{6}", query):
            rows = exact
        for row in rows:
            row.pop("aliases", None)
        return {"ok": True, "matches": rows[:limit], "requires_clarification": len(rows) > 1,
                "total_matches": len(rows), "note": note or (
                    "名称或代码存在多个资产候选时，先确认具体标的；股票、指数和基金代码可能相同。"
                    if rows else "该名称或代码在所查市场没有匹配标的。")}

    @staticmethod
    def _us_instrument(kind, code, exchange, name):
        url = f"https://quote.eastmoney.com/us/{code.replace('.', '_')}.html"
        return instrument(kind, code, exchange, name[:200], url, market="US")

    def _search_us_names(self, query, asset_type):
        response = parse_json(self.http.request("us_suggest", query=query))
        rows = response.get("data")
        status = response.get("status")
        if rows is None and isinstance(status, dict) and status.get("rCode") == 200:
            return []
        if not isinstance(rows, list):
            raise ProviderError("invalid_response", "纳斯达克标的搜索返回格式无效")
        matches = []
        for raw in rows[:10]:
            if not isinstance(raw, dict):
                continue
            exchange = str(raw.get("exchange", ""))
            exchange = _NASDAQ_MARKETS.get(exchange, exchange)
            code, name = raw.get("symbol"), raw.get("name")
            kind = {"STOCKS": "stock", "ETF": "etf"}.get(str(raw.get("asset")))
            if (exchange not in US_MARKET_IDS or not kind or asset_type not in (None, kind)
                    or not isinstance(code, str) or not US_SYMBOL.fullmatch(code)
                    or not isinstance(name, str) or not name.strip()):
                continue
            name_lower, query_lower = name.casefold(), query.casefold()
            if code.casefold() == query_lower or name_lower == query_lower or name_lower.startswith(query_lower + " "):
                row = self._us_instrument(kind, code, exchange, name.strip())
                row["aliases"] = (query,)
                matches.append(row)
        return matches

    @staticmethod
    def _suggest_instrument(raw):
        if not isinstance(raw, dict):
            return None
        code, name, classify = raw.get("Code"), raw.get("Name"), raw.get("Classify")
        if not isinstance(code, str) or not isinstance(name, str) or not name.strip():
            return None
        market = str(raw.get("MktNum", ""))
        if classify == "UsStock":
            exchange = _US_SUGGEST_MARKETS.get(market)
            code = code.replace("_", ".")
            if exchange and US_SYMBOL.fullmatch(code):
                kind = "etf" if "ETF" in name.upper() else "stock"
                return DomesticMarketProvider._us_instrument(kind, code, exchange, name.strip())
            return None
        if not re.fullmatch(r"\d{6}", code):
            return None
        exchange = {"1": "SH", "0": "SZ", "90": "BJ"}.get(market)
        if classify == "OTCFUND":
            kind, exchange = "fund", "OF"
        elif classify == "AStock" and exchange:
            kind = "stock"
        elif classify == "Index" and exchange in {"SH", "SZ"}:
            kind = "index"
        elif classify == "Fund" and exchange in {"SH", "SZ"} and "ETF" in name.upper():
            kind = "etf"
        else:
            return None
        source_url = (f"https://fund.eastmoney.com/{code}.html" if kind == "fund" else
                      f"https://quote.eastmoney.com/{exchange.lower()}{code}.html")
        return instrument(kind, code, exchange, name[:200], source_url)

    def get_quote(self, instrument_id):
        # Non-exchange CSI indices and publisher-defined boards have their own
        # identifiers. Only previously verified/discovered rows can use this path.
        special = self._instruments.get(instrument_id) if isinstance(instrument_id, str) else None
        if special is not None and special.get("exchange") in {"EM", "CSI"}:
            return {"ok": True, "quote": self._eastmoney_quote(special)}
        us_match = _US_ID.fullmatch(instrument_id) if isinstance(instrument_id, str) else None
        if us_match:
            row = special
            if row is None:
                matches = self.search_instruments(instrument_id, us_match[1], limit=1)["matches"]
                if not matches:
                    raise ProviderError("instrument_not_found", "无法核实该美股标的及其挂牌市场")
                row = matches[0]
            try:
                quote = self._quote(row)
                if quote["value"] is not None:
                    return {"ok": True, "quote": quote}
            except ProviderError as exc:
                if exc.code not in {"provider_timeout", "provider_network_error", "provider_http_error",
                                    "rate_limited", "no_data"}:
                    raise
            return {"ok": True, "quote": self._nasdaq_quote(row)}
        match = _ID.fullmatch(instrument_id) if isinstance(instrument_id, str) else None
        if not match:
            raise ProviderError("invalid_params", "instrument_id 必须是检索返回的证券标的 ID")
        kind, code, exchange = match.groups()
        if (kind == "fund") != (exchange == "OF") or (kind in {"index", "etf"} and exchange not in {"SH", "SZ"}):
            raise ProviderError("invalid_params", "资产类型与市场不一致")
        row = self._instruments.get(instrument_id)
        if row is None:
            found = self.search_instruments(code, kind, limit=20)["matches"]
            row = next((candidate for candidate in found if candidate["instrument_id"] == instrument_id), None)
            if row is None:
                raise ProviderError("instrument_not_found", "无法核实该市场和资产类型的标的，请先搜索并确认")
        return {"ok": True, "quote": self._nav(row) if kind == "fund" else self._quote(row)}

    def get_fund_history(self, instrument_id):
        """At most 80 disclosed NAV rows; public identity only, no account data."""
        if not isinstance(instrument_id, str) or not re.fullmatch(r"cn:fund:\d{6}\.OF", instrument_id):
            raise ProviderError("invalid_params", "基金历史只接受明确的六位场外基金代码")
        row = self._instruments.get(instrument_id)
        if row is None:
            matches = self.search_instruments(instrument_id.split(':')[-1][:6], "fund", limit=20)["matches"]
            row = next((r for r in matches if r["instrument_id"] == instrument_id), None)
        if row is None:
            raise ProviderError("instrument_not_found", "无法确认基金份额身份")
        response = self.http.request("fund_history", code=row["code"])
        # The endpoint is a JavaScript wrapper. Extract JSON literals only;
        # never evaluate or execute provider code, including malformed fields.
        try:
            body = response["body"].decode("utf-8-sig")
            code_match = re.search(r'\bvar\s+fS_code\s*=\s*("[^"\\]*")\s*;', body)
            series_match = re.search(r'\bvar\s+Data_netWorthTrend\s*=\s*(\[.*?\])\s*;', body, re.S)
            if not code_match or json.loads(code_match[1]) != row["code"] or not series_match:
                raise ValueError
            def invalid_constant(value):
                raise ValueError("non-finite value")
            records = json.loads(series_match[1], parse_constant=invalid_constant)
            if not isinstance(records, list) or len(records) > 20000:
                raise ValueError
            normalized = []
            for record in records[-80:]:
                if not isinstance(record, dict) or isinstance(record.get("x"), bool):
                    raise ValueError
                stamp = number(record.get("x"))
                if stamp is None:
                    raise ValueError
                day = datetime.fromtimestamp(stamp / 1000, _SHANGHAI).date().isoformat()
                normalized.append({"date": day, "nav": record.get("y"), "change_percent": record.get("equityReturn")})
        except (ValueError, TypeError, OverflowError, OSError, UnicodeDecodeError):
            raise ProviderError("invalid_response", "历史净值代码或 JSON 数据无效，未执行来源脚本") from None
        return {"ok": True, "instrument_id": instrument_id, "code": row["code"], "name": row["name"],
                "source_name": "天天基金历史披露净值与日增长率", "source_url": response["url"],
                "fetched_at": response["fetched_at"], "rows": normalized}

    def get_index_closes(self, instrument_id, start, end):
        match = _ID.fullmatch(instrument_id) if isinstance(instrument_id, str) else None
        if (not match or match[1] != "index" or match[3] not in {"SH", "SZ"}
                or type(start) is not date or type(end) is not date or start > end):
            raise ProviderError("invalid_params", "指数收盘数据需要已选的沪深指数和有效日期区间")
        row = self._instruments.get(instrument_id)
        if row is None:
            matches = self.search_instruments(match[2], "index", limit=20)["matches"]
            row = next((item for item in matches if item["instrument_id"] == instrument_id), None)
        if row is None:
            raise ProviderError("instrument_not_found", "无法核对估算指数")
        response = self.http.request("index_history", code=match[2], exchange=match[3],
                                     start=start.isoformat(), end=end.isoformat())
        payload = parse_json(response)
        data = payload.get("data")
        symbol = match[3].lower() + match[2]
        series = data.get(symbol) if isinstance(data, dict) else None
        records = series.get("day") if isinstance(series, dict) else None
        if payload.get("code") != 0 or not isinstance(records, list) or len(records) > 640:
            raise ProviderError("invalid_response", "指数日线身份或格式未通过核对")
        closes = {}
        for record in records:
            if (not isinstance(record, list) or len(record) < 6
                    or any(not isinstance(record[index], str) for index in (0, 2))
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", record[0])
                    or not re.fullmatch(r"\d{1,12}(?:\.\d{1,8})?", record[2])):
                raise ProviderError("invalid_response", "指数日线缺少有效日期或收盘点位")
            try:
                day = date.fromisoformat(record[0])
            except ValueError:
                raise ProviderError("invalid_response", "指数日线日期无效") from None
            close = Decimal(record[2])
            if day in closes or not start <= day <= end or close <= 0:
                raise ProviderError("invalid_response", "指数日线日期越界、重复或收盘点位无效")
            closes[day] = close
        self.http.remaining()
        return {"instrument_id": instrument_id, "name": row["name"], "closes": closes,
                "source_name": "腾讯财经指数日线", "source_url": response["url"],
                "fetched_at": response["fetched_at"]}

    def _eastmoney_quote(self, row):
        response = self.http.request("eastmoney_quote", code=row["code"], exchange=row["exchange"])
        payload = parse_json(response)
        data = payload.get("data")
        if payload.get("rc", 0) not in (0, "0") or not isinstance(data, dict):
            raise ProviderError("no_data", "东方财富未返回有效板块或指数行情")
        if data.get("f57") != row["code"] or not isinstance(data.get("f58"), str) or not data["f58"].strip():
            raise ProviderError("invalid_response", "板块或指数行情标识与请求不一致")
        # The identity must agree with the reviewed mapping, including an
        # explicit short name for CSI931152. A recycled board code cannot pass.
        allowed_names = {row["name"], "CS创新药" if row["code"] == "931152" else row["name"]}
        if data["f58"] not in allowed_names:
            raise ProviderError("instrument_type_mismatch", "板块或指数名称与已核验映射不同，请重新核验来源映射")
        decimals = data.get("f59")
        if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 8:
            raise ProviderError("invalid_response", "板块或指数行情缺少明确的小数精度")
        scale = 10 ** decimals
        value = number(data.get("f43"))
        value = value / scale if value is not None and value > 0 else None
        change, percent = number(data.get("f169")), number(data.get("f170"))
        timestamp, as_of = number(data.get("f86")), None
        if timestamp is not None and timestamp.is_integer() and 946684800 <= timestamp <= 4102444800:
            as_of = datetime.fromtimestamp(timestamp, _SHANGHAI).isoformat()
        note = "第三方网页行情快照，实际延迟未知；每项行情时刻与获取时刻分别记录。"
        if row["exchange"] == "EM":
            note += " 这是东方财富概念分类的板块指数，不是交易所统一行业定义。"
        if as_of is None:
            note += " 来源未提供可解析的行情时刻。"
        elif datetime.fromisoformat(as_of).date() != datetime.fromisoformat(response["fetched_at"]).astimezone(_SHANGHAI).date():
            note += " 这是此前交易日的最近可用行情。"
        if response["cache_hit"]:
            note += " 本次使用短时缓存，保留原始获取时间。"
        if value is None:
            note += " 最新值缺失，未用昨收或零值替代。"
        self.http.remaining()
        return {**{key: row[key] for key in ("instrument_id", "name", "code", "asset_type")},
                "kind": "index_level", "value": value, "unit": "points",
                "change": change / scale if value is not None and change is not None else None,
                "change_percent": percent / 100 if value is not None and percent is not None else None,
                "as_of": as_of, "fetched_at": response["fetched_at"], "source_name": "东方财富公开行情",
                "source_url": response["url"], "freshness_note": note,
                "time_kind": "quote_time", "cache_hit": response["cache_hit"]}

    def _nasdaq_quote(self, row):
        response = self.http.request("nasdaq_quote", code=row["code"], asset_type=row["asset_type"])
        data = parse_json(response).get("data")
        if not isinstance(data, dict) or not isinstance(data.get("primaryData"), dict):
            raise ProviderError("no_data", "Nasdaq 未返回该标的有效行情")
        exchange = str(data.get("exchange", ""))
        expected_class = "STOCKS" if row["asset_type"] == "stock" else "ETF"
        if (data.get("symbol") != row["code"] or data.get("assetClass") != expected_class
                or _NASDAQ_MARKETS.get(exchange, exchange) != row["exchange"]):
            raise ProviderError("instrument_type_mismatch", "Nasdaq 返回的挂牌代码、市场或类型与请求不一致")

        quote = data["primaryData"]
        price = quote.get("lastSalePrice")
        if not isinstance(price, str) or not price.startswith("$") or quote.get("currency") not in (None, "", "USD"):
            raise ProviderError("no_data", "Nasdaq 未返回可核实的美元报价")
        value = number(price[1:].replace(",", ""))
        if value is None or value <= 0:
            raise ProviderError("no_data", "Nasdaq 未返回可核实的美元报价")

        fetched = datetime.fromisoformat(response["fetched_at"]).astimezone(_NEW_YORK)
        stamp = quote.get("lastTradeTimestamp")
        as_of, time_kind, day = None, "quote_time", None
        if isinstance(stamp, str):
            for fmt in ("%b %d, %Y %I:%M:%S %p ET", "%b %d, %Y %I:%M %p ET", "%b %d, %Y"):
                try:
                    at = datetime.strptime(stamp.strip(), fmt).replace(tzinfo=_NEW_YORK)
                except ValueError:
                    continue
                if at <= fetched:
                    day = at.date()
                    time_kind = "quote_time" if "ET" in fmt else "quote_date"
                    as_of = at.isoformat() if time_kind == "quote_time" else day.isoformat()
                break
        note = "腾讯报价未取得，本次使用 Nasdaq 公开行情快照。"
        note += " 来源标记为非实时。" if quote.get("isRealTime") is False else " 实际延迟以来源为准。"
        if as_of is None:
            note += " 本次未取得可核实的美东行情时间。"
        elif time_kind == "quote_date":
            note += " 来源只提供美东交易日期。"
        if day is not None and day < fetched.date():
            note += " 这是此前交易日的最近可用行情。"
        percent = str(quote.get("percentageChange", ""))
        self.http.remaining()
        return {**{key: row[key] for key in ("instrument_id", "name", "code", "asset_type", "market", "exchange")},
                "kind": "price", "unit": "USD", "value": value,
                "change": number(str(quote.get("netChange", "")).replace(",", "")),
                "change_percent": number(percent[:-1]) if percent.endswith("%") else None,
                "as_of": as_of, "fetched_at": response["fetched_at"], "source_name": "Nasdaq 公开行情",
                "source_url": response["url"], "freshness_note": note, "time_kind": time_kind,
                "cache_hit": response["cache_hit"]}

    def _quote(self, row):
        is_us = row["market"] == "US"
        response = self.http.request("us_quote" if is_us else "quote", code=row["code"], exchange=row["exchange"])
        try:
            text = response["body"].decode("gb18030")
        except UnicodeDecodeError:
            raise ProviderError("invalid_response", "腾讯行情编码无法解析") from None
        symbol = ("us" if is_us else row["exchange"].lower()) + row["code"]
        matched = re.fullmatch(r'\s*v_' + re.escape(symbol) + r'="([^"\r\n]*)";?\s*', text)
        if not matched:
            raise ProviderError("no_data", "腾讯未返回该标的有效行情")
        fields = matched.group(1).split("~")
        quoted_code = f"{row['code']}.{_US_TENCENT_LISTINGS[row['exchange']]}" if is_us else row["code"]
        if len(fields) < (57 if is_us else 33) or fields[2] != quoted_code or not fields[1]:
            raise ProviderError("invalid_response", "行情代码或字段与查询标的不一致")
        # Observed provider category field, not a guess from name/code prefixes.
        if is_us:
            if fields[35] != "USD":
                raise ProviderError("invalid_response", "美股行情未确认美元单位")
            reported_type = {"GP": "stock", "GP-ETF": "etf"}.get(fields[56])
        else:
            reported_type = {"ZS": "index", "ETF": "etf", "GP-A": "stock"}.get(fields[61] if len(fields) > 61 else None)
        if reported_type != row["asset_type"]:
            raise ProviderError("instrument_type_mismatch", "返回行情的资产类型与请求不同，不能混用股票、指数或基金")
        value = number(fields[3])
        value = value if value is not None and value > 0 else None
        market_zone = _NEW_YORK if is_us else _SHANGHAI
        fetched = datetime.fromisoformat(response["fetched_at"]).astimezone(market_zone)
        observed = None
        try:
            if is_us:
                observed = datetime.strptime(fields[30], "%Y-%m-%d %H:%M:%S").replace(tzinfo=market_zone)
                if observed > fetched:
                    observed = None
            elif re.fullmatch(r"\d{14}", fields[30]):
                observed = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=market_zone)
        except ValueError:
            pass
        note = "第三方网页行情快照，实际延迟未知；行情时刻与获取时刻分别记录。"
        if is_us:
            note = "美东时间的公开行情快照，实际延迟未知。"
        if observed is None:
            note += " 来源未提供可解析的行情时刻。"
        elif observed.date() != fetched.date():
            note += " 这是此前交易日的最近可用行情。"
        if response["cache_hit"]:
            note += " 本次使用短时缓存，获取时刻保留原始请求时间。"
        if value is None:
            note += " 最新成交价缺失，未用昨收或零值替代。"
        self.http.remaining()
        return {**{key: row[key] for key in ("instrument_id", "name", "code", "asset_type")},
                **({"market": "US", "exchange": row["exchange"]} if is_us else {}),
                "name": fields[1], "kind": "index_level" if row["asset_type"] == "index" else "price",
                "value": value, "unit": "USD" if is_us else "points" if row["asset_type"] == "index" else "CNY",
                "change": number(fields[31]) if value is not None else None,
                "change_percent": number(fields[32]) if value is not None else None,
                "as_of": observed.isoformat() if observed else None, "fetched_at": response["fetched_at"],
                "source_name": "腾讯财经公开行情", "source_url": response["url"],
                "freshness_note": note, "time_kind": "quote_time", "cache_hit": response["cache_hit"]}

    def _nav(self, row):
        response = self.http.request("nav", code=row["code"])
        data = parse_json(response)
        details = data.get("Data")
        if data.get("ErrCode", 0) not in (0, "0") or not isinstance(details, dict) or not isinstance(details.get("LSJZList"), list):
            raise ProviderError("no_data", "天天基金没有返回已披露净值数据")
        # DWJZ means per-N-share yield for some monetary funds. Never label it NAV.
        if details.get("SYType") not in (None, "", "单位净值") or details.get("FundType") == "货币型":
            raise ProviderError("unsupported_fund_type", "货币基金收益不能当作单位净值；本阶段尚未接入万份收益或七日年化")
        records = []
        for fact in details["LSJZList"][:20]:
            if not isinstance(fact, dict) or not isinstance(fact.get("FSRQ"), str):
                continue
            try:
                nav_date = date.fromisoformat(fact["FSRQ"]).isoformat()
            except ValueError:
                continue
            value = number(fact.get("DWJZ"))
            if value is not None and value > 0:
                records.append((nav_date, value, fact))
        if not records:
            raise ProviderError("no_data", "没有可用的有限单位净值，不以估算或空值代替")
        records.sort(key=lambda item: item[0], reverse=True)
        nav_date, value, fact = records[0]
        previous = next((item for item in records[1:] if item[0] < nav_date), None)
        note = "最近已披露单位净值；as_of 是净值所属日期，并非盘中价格。实际公告时刻未知，不能把获取时间当披露时间。"
        if response["cache_hit"]:
            note += " 本次使用缓存，获取时刻保留原始请求时间。"
        self.http.remaining()
        return {**{key: row[key] for key in ("instrument_id", "name", "code", "asset_type")},
                "kind": "disclosed_nav", "value": value, "unit": "CNY",
                "change": value - previous[1] if previous else None,
                "change_percent": number(fact.get("JZZZL")), "as_of": nav_date,
                "nav_date": nav_date, "published_at": None, "time_kind": "nav_date",
                "fetched_at": response["fetched_at"], "source_name": "天天基金公开披露净值",
                "source_url": response["url"], "freshness_note": note, "cache_hit": response["cache_hit"]}
