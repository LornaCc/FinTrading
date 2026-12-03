"""Unified optional AKShare/BaoStock datasets with SQLite source snapshots.

An injected backend implements fetch(request: dict, timeout: float) -> dict with
{rows: list[dict], provider: str, adjust?: str}. This is for offline tests, not a
model-facing arbitrary execution hook. Production always uses the SDK worker.
"""
import copy
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from ..business_clock import now as business_now
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

from ..providers import ProviderError
from ..providers.http import RequestBudget
from .backend import SubprocessSDKBackend, sdk_installed
from .normalize import (ANNOUNCEMENT_KEYS, DATASETS, FINANCIAL, filter_rows, normalize_code, numeric_records,
                        parse_date, report_date, source_url)

_SCHEMA_VERSION = 1
_MAX_RECORDS = 400
_QUERY_CALLS = ContextVar("domestic_data_query_calls", default=None)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _safe(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, list):
        return [_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _safe(item) for key, item in value.items()}
    return None


def _positive_setting(settings, name, default, minimum, maximum):
    value = getattr(settings, name, default)
    try:
        value = float(value)
        if not math.isfinite(value):
            return default
        return max(minimum, min(maximum, value))
    except (TypeError, ValueError):
        return default


class DomesticDataService:
    def __init__(self, settings, deadline=None, on_event=None, backend=None, request_budget=None):
        self.settings, self.deadline, self.on_event = settings, deadline, on_event
        self.enabled = bool(getattr(settings, "domestic_data_enabled", False))
        self._injected = backend is not None
        self.max_bytes = int(_positive_setting(settings, "provider_max_bytes", 10 * 1024 * 1024, 1024, 50 * 1024 * 1024))
        self.timeout = _positive_setting(settings, "domestic_data_timeout", getattr(settings, "provider_timeout", 30), 0.01, 120)
        self.cache_ttl = _positive_setting(settings, "domestic_data_cache_ttl", getattr(settings, "provider_cache_ttl", 300), 0, 86400)
        self.retries = int(_positive_setting(settings, "provider_retries", 2, 0, 2))
        self.backend = backend if backend is not None else SubprocessSDKBackend(
            self.max_bytes, proxy=getattr(settings, "outbound_proxy_url", None))
        self.budget = request_budget if request_budget is not None else RequestBudget(getattr(settings, "provider_max_requests", 30))
        self.db_path = getattr(settings, "db_path", None)

    def capability(self):
        dependencies = {name: sdk_installed(name) for name in ("akshare", "baostock")}
        # Injected offline test backends do not import or impersonate SDKs.
        ak_available = self._injected or dependencies["akshare"]
        bs_available = self._injected or dependencies["baostock"]
        datasets = list(DATASETS) if ak_available else ["price_history"] if bs_available else []
        available = self.enabled and bool(datasets)
        reason = ("AKShare/BaoStock 数据适配已启用；以每次返回的来源、日期和缺失信息为准" if available
                  else "国内扩展数据未启用（DOMESTIC_DATA_ENABLED）" if not self.enabled
                  else "未安装国内数据依赖，请安装 requirements-data.txt")
        return {"provider": "domestic_data", "available": available, "reason": reason,
                "markets": ["CN"], "tools": ["get_domestic_dataset"] if available else [],
                "datasets": datasets if available else [], "dependencies": dependencies,
                "limits": {"datasets": datasets if available else [], "authentication": "none",
                           "limit_max": 120, "records_max": _MAX_RECORDS,
                           "historical_point_in_time": False,
                           "request_accounting": "logical SDK query calls; BaoStock login/logout and internal HTTP count are not observable",
                           "fund_nav": "off-exchange disclosed NAV only; no ETF quotes, money-market yields or intraday estimates",
                           "holdings": "reported equity holdings only; not guaranteed complete portfolio or current holdings",
                           "snapshot": "raw SDK tables, not underlying HTTP payloads; full response stored before result limits",
                           "fees": "operating, front-end purchase and redemption tables; conditions retained, no personalised fee quote",
                           "data_cost": "public SDK datasets; no token; availability and third-party website access not guaranteed"}}

    def _remaining(self):
        if self.deadline is None:
            return self.timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("deadline_exceeded", "国内数据查询超过任务总时限")
        return min(self.timeout, remaining)

    def _event(self, **fields):
        if self.on_event:
            self.on_event({"provider": "domestic_data", **fields})

    @staticmethod
    def _date_param(value, name):
        if value is None:
            return None
        if not isinstance(value, str) or len(value) != 10 or parse_date(value) != value:
            raise ProviderError("invalid_params", name + " 必须为 YYYY-MM-DD 日期")
        return value

    def _params(self, dataset, code, start_date, end_date, adjust, limit, cutoff_date):
        if not isinstance(dataset, str) or dataset not in DATASETS:
            raise ProviderError("invalid_params", "dataset 不在支持的数据集内")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 120:
            raise ProviderError("invalid_params", "limit 必须是 1-120 整数")
        if not isinstance(adjust, str) or adjust not in {"none", "qfq", "hfq"}:
            raise ProviderError("invalid_params", "adjust 仅支持 none、qfq、hfq")
        if dataset != "price_history" and adjust != "none":
            raise ProviderError("invalid_params", "只有股票历史价格支持复权参数")
        start = self._date_param(start_date, "start_date")
        end = self._date_param(end_date, "end_date")
        cutoff = self._date_param(cutoff_date, "cutoff_date")
        if start and end and start > end:
            raise ProviderError("invalid_params", "start_date 不能晚于 end_date")
        number, exchange, entity_id = normalize_code(dataset, code)
        today = business_now(ZoneInfo("Asia/Shanghai")).date()
        if dataset == "price_history":
            end = min(end or today.isoformat(), cutoff or today.isoformat(), today.isoformat())
            start = start or (date.fromisoformat(end) - timedelta(days=365)).isoformat()
            if start > end:
                raise ProviderError("invalid_params", "历史价格起始日晚于可用截止日")
        if dataset == "fund_holdings" and start and end and int(end[:4]) - int(start[:4]) > 4:
            raise ProviderError("invalid_params", "基金持仓每次最多查询五个年份，请缩小期间")
        return {"dataset": dataset, "code": number, "exchange": exchange, "entity_id": entity_id,
                "start_date": start, "end_date": end, "adjust": adjust,
                "limit": limit, "cutoff_date": cutoff, "schema_version": _SCHEMA_VERSION}

    @contextmanager
    def _connection(self):
        if self.db_path is None:
            raise ProviderError("snapshot_store_unavailable", "国内数据快照需要配置 db_path")
        path = Path(self.db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=min(5, self._remaining()))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS domestic_data_snapshots(
                snapshot_id TEXT PRIMARY KEY, cache_key TEXT NOT NULL, dataset TEXT NOT NULL,
                code TEXT NOT NULL, provider TEXT NOT NULL, params_json TEXT NOT NULL,
                raw_json TEXT NOT NULL, response_hash TEXT NOT NULL, fetched_at TEXT NOT NULL,
                schema_json TEXT NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_domestic_data_cache ON domestic_data_snapshots(cache_key,fetched_at)")
            conn.commit()
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _cached(self, cache_key):
        self._remaining()
        if self.cache_ttl <= 0:
            return None
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM domestic_data_snapshots WHERE cache_key=? ORDER BY fetched_at DESC LIMIT 1", (cache_key,)).fetchone()
        if not row:
            return None
        try:
            age = (business_now(timezone.utc) - datetime.fromisoformat(row["fetched_at"])).total_seconds()
            if not 0 <= age < self.cache_ttl or len(row["raw_json"].encode()) > self.max_bytes:
                return None
            raw = json.loads(row["raw_json"])
            if hashlib.sha256(_canonical(raw).encode()).hexdigest() != row["response_hash"]:
                return None
        except (TypeError, ValueError):
            return None
        return {"snapshot_id": row["snapshot_id"], "fetched_at": row["fetched_at"],
                "response_hash": row["response_hash"], "raw": raw, "cache_hit": True}

    def _save(self, params, cache_key, raw):
        self._remaining()
        serialised = _canonical(raw)
        if len(serialised.encode()) > self.max_bytes:
            raise ProviderError("response_too_large", "国内数据原始快照超过字节预算，未保存部分结果")
        fetched_at = business_now(timezone.utc).isoformat()
        response_hash = hashlib.sha256(serialised.encode()).hexdigest()
        snapshot_id = "DS" + uuid.uuid4().hex
        schema = {"version": _SCHEMA_VERSION, "columns": sorted({key for row in raw["rows"] for key in row}),
                  "raw_kind": "SDK table JSON; underlying HTTP body not captured"}
        with self._connection() as conn:
            self._remaining()
            conn.execute("INSERT INTO domestic_data_snapshots VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (snapshot_id, cache_key, params["dataset"], params["code"], raw["provider"],
                          _canonical(params), serialised, response_hash, fetched_at, _canonical(schema)))
            self._remaining()
        return {"snapshot_id": snapshot_id, "fetched_at": fetched_at, "response_hash": response_hash,
                "raw": raw, "cache_hit": False}

    def _invoke(self, operation, params, **extra):
        # BaoStock's TCP endpoint may be unreachable even when the HTTPS
        # fallback works. Its one short probe must not consume the entire turn
        # by repeating long connection attempts before switching providers.
        retries = 0 if operation == "baostock_history" else self.retries
        for attempt in range(1, retries + 2):
            try:
                return self._attempt(operation, params, attempt=attempt, **extra)
            except ProviderError as exc:
                if not exc.retryable or attempt > retries:
                    raise
                delay = min(1, 0.2 * 2 ** (attempt - 1))
                if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                    raise ProviderError("deadline_exceeded", "剩余时限不足以重试国内数据查询") from None
                time.sleep(delay)
                self._remaining()
        raise AssertionError("unreachable")

    def _attempt(self, operation, params, *, attempt, **extra):
        timeout = self._remaining()
        if operation == "baostock_history":
            timeout = min(timeout, 8.0)
            if self.deadline is not None:
                # Reserve at least two thirds of the current remaining wall
                # time for the fallback and downstream work. Never reset the
                # caller's absolute deadline when switching providers.
                timeout = min(timeout, (self.deadline - time.monotonic()) / 3)
                if timeout <= 0:
                    self._remaining()
        self.budget.consume()
        calls = _QUERY_CALLS.get()
        if calls is not None:
            calls[0] += 1
        call_id, started = "DSC" + uuid.uuid4().hex, time.monotonic()
        self._event(call_id=call_id, operation=operation, dataset=params["dataset"], status="started",
                    usage_unit="logical_sdk_query", attempt=attempt, timeout_seconds=timeout, cost=None)
        request = {**params, **extra, "operation": operation}
        try:
            if isinstance(self.backend, SubprocessSDKBackend):
                last_tick = [time.monotonic()]

                def checkpoint():
                    self._remaining()
                    if time.monotonic() - last_tick[0] >= 1:
                        self._event(call_id=call_id, operation=operation, status="running")
                        last_tick[0] = time.monotonic()

                result = self.backend.fetch(request, timeout=timeout, checkpoint=checkpoint)
            else:
                result = self.backend.fetch(request, timeout=timeout)
            self._remaining()
            result = _safe(result)
            if (not isinstance(result, dict) or not isinstance(result.get("rows"), list)
                    or any(not isinstance(row, dict) for row in result["rows"])):
                raise ProviderError("invalid_response", "SDK 返回内容必须为带字段名的行表")
            if result.get("provider") not in {"baostock", "akshare_eastmoney"}:
                raise ProviderError("invalid_response", "SDK 返回了未知数据来源")
            expected_provider = "baostock" if operation == "baostock_history" else "akshare_eastmoney"
            if result["provider"] != expected_provider:
                raise ProviderError("invalid_response", "SDK 返回来源与实际操作不一致")
            if operation in {"baostock_history", "akshare_history"}:
                if result.get("adjust") != params["adjust"]:
                    raise ProviderError("adjust_mismatch", "实际复权方式不明或与请求不一致，已拒绝混用价格")
                flag = {"none": "3", "qfq": "2", "hfq": "1"}[params["adjust"]]
                if operation == "baostock_history" and any(str(row.get("adjustflag", flag)) != flag for row in result["rows"]):
                    raise ProviderError("adjust_mismatch", "BaoStock 行级复权标记与请求不一致")
            if len(_canonical(result).encode()) > self.max_bytes:
                raise ProviderError("response_too_large", "SDK 返回内容超过字节预算")
            self._event(call_id=call_id, operation=operation, status="succeeded", logical_sdk_calls=1,
                        response_rows=len(result["rows"]), elapsed_ms=round((time.monotonic() - started) * 1000, 1), cost=None)
            return result
        except Exception as exc:
            self._event(call_id=call_id, operation=operation, status="failed",
                        error_code=getattr(exc, "code", "provider_error"), logical_sdk_calls=1,
                        elapsed_ms=round((time.monotonic() - started) * 1000, 1))
            if isinstance(exc, ProviderError):
                raise
            raise ProviderError("provider_error", "国内数据 SDK 查询失败", True) from None

    def _fetch(self, params):
        dataset, parts, warnings = params["dataset"], [], []

        def fetch(operation, **extra):
            result = self._invoke(operation, params, **extra)
            parts.append({"operation": operation, "arguments": extra, "response": result})
            return result

        if dataset == "price_history":
            try:
                result = fetch("baostock_history")
                if not result["rows"]:
                    raise ProviderError("no_data", "BaoStock 未返回价格数据")
            except ProviderError as exc:
                if exc.code in {"deadline_exceeded", "provider_budget_exceeded", "adjust_mismatch", "response_too_large"}:
                    raise
                warnings.append("BaoStock 不可用（" + exc.code + "），已整体改用 AKShare 东财；没有拼接两个来源或混用复权。")
                result = fetch("akshare_history")
        elif dataset == "fund_nav":
            profile = fetch("fund_profile")
            if len(profile["rows"]) != 1:
                raise ProviderError("instrument_not_found", "无法唯一核实基金名称与类型，未查询净值")
            info = profile["rows"][0]
            # Reject known exchange traded, closed and money-market products.
            classification = str(info.get("基金简称", "")) + str(info.get("基金类型", ""))
            if str(info.get("基金代码", "")) != params["code"]:
                raise ProviderError("instrument_not_found", "返回基金代码与查询不一致，未查询净值")
            is_exchange_traded = "ETF" in classification.upper() and "联接" not in classification
            if (not info.get("基金类型") or is_exchange_traded
                    or any(term in classification.upper() for term in ("LOF", "封闭", "货币", "交易型"))):
                raise ProviderError("unsupported_asset", "此数据集仅提供场外开放式基金披露净值，不提供 ETF/LOF 现价、货币基金收益或盘中估值")
            unit_result = fetch("fund_nav", indicator="单位净值走势")
            accumulated = fetch("fund_nav", indicator="累计净值走势")
            indexed = {}
            for part in (unit_result, accumulated):
                for row in part["rows"]:
                    day = parse_date(row.get("净值日期"))
                    if day:
                        indexed.setdefault(day, {"净值日期": day, "基金代码": params["code"],
                                                  "基金简称": info.get("基金简称", ""), "基金类型": info["基金类型"]}).update(row)
            result = {"provider": "akshare_eastmoney", "rows": list(indexed.values()), "adjust": "none"}
            warnings.append("仅提供单位/累计净值序列，不提供复权总收益、排名或收益率。累计净值比值不是含分红再投资总收益；净值日期不是公告时间，当前序列可能包含后来更正。币种未知时不猜人民币。")
        elif dataset == "fund_holdings":
            last = params["end_date"] or params["cutoff_date"]
            years = ([str(year) for year in range(int(params["start_date"][:4]), int(last[:4]) + 1)]
                     if params["start_date"] and last else [last[:4] if last else ""])
            if len(years) > 5:
                raise ProviderError("invalid_params", "基金持仓每次最多五个年份")
            rows = []
            for year in years:
                rows.extend(fetch("fund_holdings", year=year)["rows"])
            result = {"provider": "akshare_eastmoney", "rows": rows, "adjust": "none"}
            warnings.append("基金持仓为已披露股票持仓，报告期末与公告日分开；不代表全部或当前持仓。")
        elif dataset == "fund_fees":
            rows = []
            def fee_table(indicator):
                try:
                    table = fetch("fund_fees", indicator=indicator)
                    if table["rows"]:
                        rows.extend({**row, "_fee_table": indicator} for row in table["rows"])
                        return True
                    missing = "no_data"
                except ProviderError as exc:
                    if exc.code in {"deadline_exceeded", "provider_budget_exceeded", "response_too_large"}:
                        raise
                    missing = exc.code
                warnings.append(indicator + "未能取得（" + missing + "），不按零费用处理。")
                self._event(operation="fund_fees", indicator=indicator, status="missing", error_code=missing)
                return False if missing == "no_data" else None

            for indicator in ("运作费用", "申购费率（前端）"):
                fee_table(indicator)
            # Generic first, then exactly labelled alternatives only if the
            # section was absent. Stop at the first available redemption table.
            for indicator in ("赎回费率", "赎回费率（前端）", "赎回费率（后端）"):
                if fee_table(indicator) is not False:
                    break
            result = {"provider": "akshare_eastmoney", "rows": rows, "adjust": "none"}
            warnings.append("费率保留金额、渠道和持有期条件；原始数值和按笔费用不转换成统一费率，不保证历史生效日。")
        else:
            result = fetch(dataset)
        return {**result, "raw_parts": parts, "warnings": warnings}

    def query(self, dataset, code, start_date=None, end_date=None, adjust="none", limit=60, cutoff_date=None):
        # Shared budgets may also be consumed by concurrently running search or
        # market tools. Count only this query's SDK attempts in its usage result.
        token = _QUERY_CALLS.set([0])
        try:
            return self._query(dataset, code, start_date, end_date, adjust, limit, cutoff_date)
        finally:
            _QUERY_CALLS.reset(token)

    def _query(self, dataset, code, start_date, end_date, adjust, limit, cutoff_date):
        params = self._params(dataset, code, start_date, end_date, adjust, limit, cutoff_date)
        cap = self.capability()
        if not cap["available"] or dataset not in cap["datasets"]:
            raise ProviderError("provider_unavailable", cap["reason"] if not cap["available"] else "该数据集需要安装 AKShare")
        self._remaining()
        # Limit is presentation-only: a later smaller request reuses the full snapshot.
        cache_params = {key: value for key, value in params.items() if key != "limit"}
        cache_key = hashlib.sha256(_canonical(cache_params).encode()).hexdigest()
        snapshot = self._cached(cache_key)
        if snapshot is None:
            snapshot = self._save(params, cache_key, self._fetch(params))
        raw = snapshot["raw"]
        rows, omissions = filter_rows(dataset, raw["rows"], params["code"], params["exchange"],
                                      params["start_date"], params["end_date"], params["cutoff_date"])
        row_count = len(rows)
        if dataset == "fund_holdings":
            # Stable sorting preserves the upstream order within a report
            # (typically largest positions first). A tail slice would discard
            # those positions whenever one report contains more than limit.
            rows = sorted(rows, key=lambda row: report_date(row) or "", reverse=True)[:limit]
        else:
            rows = rows[-limit:]
        provider = raw["provider"]
        url = source_url(dataset, params["code"], params["exchange"], provider)
        records, missing = numeric_records(dataset, rows, params["code"], params["entity_id"], provider, url, snapshot["snapshot_id"])
        if dataset == "fund_nav":
            # The SDK's unit-NAV table also carries a daily return column. The
            # full snapshot remains unchanged, but this service exposes only
            # the explicitly supported NAV series and identity/date fields.
            allowed = {"净值日期", "单位净值", "累计净值", "基金代码", "基金简称", "基金名称", "基金类型", "CURRENCY", "币种", *ANNOUNCEMENT_KEYS}
            rows = [{key: value for key, value in row.items() if key in allowed} for row in rows]
        record_count = len(records)
        if dataset == "price_history":
            for record in records:
                record["adjust"] = adjust
                record["metric_scope"] += ";adjust=" + adjust
        records = records[:_MAX_RECORDS]
        warnings = list(raw.get("warnings", []))
        if dataset in FINANCIAL:
            warnings.append("利润及现金流为年初累计至报告期末；资产负债表为期末时点。报告期末不等于公告日，取到的是当前接口版本，不能保证历史修订前口径。")
        if dataset == "price_history":
            warnings.append("按交易日过滤历史行情；复权使用查询时提供的因子，不保证历史时点可得，也不把交易日当公告时间。")
        if omissions["unknown_announcement_date"]:
            warnings.append("因公告/发布日期未知，有 " + str(omissions["unknown_announcement_date"]) + " 行未进入截止日证据范围；未用报告期或净值日期替代。")
        if row_count > len(rows) or record_count > len(records):
            warnings.append("返回结果已受行数/数值记录上限截断，完整 SDK 表保存在原始快照。")
        if not rows:
            warnings.append("没有符合对象、期间和截止日期要求的可用行；空结果不代表数值为零。")
        missing_fields = {"currency": sum(record.get("currency") is None for record in records),
                          "unit": sum(not record.get("unit") for record in records),
                          "publish_date": sum(not record.get("publish_date") for record in records)}
        if missing_fields["unit"]:
            warnings.append("部分数值的币种或单位无法从来源确定，已保留未知，不能直接与其他计价的指标混算。")
        if dataset in {"fund_profile", "fund_fees"} and (start_date or end_date):
            warnings.append("基本信息/费率为当前页面快照，日期参数不产生历史版本。")
        metadata = {"snapshot_id": snapshot["snapshot_id"], "source_url": url,
                    "source_url_kind": "upstream_dataset_page; raw values traceable through snapshot_id",
                    "provider": provider, "fetched_at": snapshot["fetched_at"], "cache_hit": snapshot["cache_hit"],
                    "adjust": raw.get("adjust", "none"), "requested_adjust": adjust,
                    "response_hash": snapshot["response_hash"], "schema_version": _SCHEMA_VERSION,
                    "raw_row_count": len(raw["rows"]), "eligible_row_count": row_count,
                    "returned_row_count": len(rows), "rowcount": len(rows),
                    "record_count_before_limit": record_count, "returned_record_count": len(records),
                    "rows_truncated": row_count > len(rows), "records_truncated": record_count > len(records),
                    "rows_order": "latest report first; original upstream order within each report" if dataset == "fund_holdings" else "chronological where dated; latest rows retained",
                    "truncated": row_count > len(rows) or record_count > len(records),
                    "announcement_date": "only actual NOTICE_DATE/公告日期/发布日期; unknown remains null",
                    "report_period": "financial/holdings period end, NAV valuation date, or price trading date; never announcement date",
                    "historical_point_in_time": False, "omissions": omissions, "missing_metrics": missing,
                    "missing_fields": missing_fields,
                    "logical_sdk_calls": _QUERY_CALLS.get()[0],
                    "usage_unit": "logical SDK query calls; internal HTTP and BaoStock session calls not counted",
                    "warnings": warnings, "cost": None}
        if dataset == "price_history":
            metadata["history_source_policy"] = {
                "primary": "baostock", "primary_attempts_max": 1,
                "primary_timeout_cap_seconds": 8,
                "primary_remaining_deadline_fraction_max": 1 / 3,
                "fallback": "akshare_eastmoney", "fallback_retries_max": self.retries,
                "deadline_policy": "shared absolute deadline; no reset or source splicing",
            }
        self._remaining()
        self._event(status="succeeded", dataset=dataset, snapshot_id=snapshot["snapshot_id"],
                    cache_hit=snapshot["cache_hit"], returned_rows=len(rows), returned_records=len(records),
                    logical_sdk_calls=metadata["logical_sdk_calls"], response_hash=snapshot["response_hash"], cost=None)
        return {"ok": True, "dataset": dataset, "code": params["code"], "entity_id": params["entity_id"],
                "provider": provider, "rows": copy.deepcopy(rows), "records": records, "metadata": metadata}
