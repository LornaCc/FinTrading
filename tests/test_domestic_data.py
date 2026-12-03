"""Offline test doubles only: these tests never contact a financial data service."""
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from app.domestic_data import DomesticDataService
from app.domestic_data.backend import SubprocessSDKBackend
from app.domestic_data.normalize import parse_date
from app.providers import ProviderError
from app.providers.http import RequestBudget


class Backend:
    def __init__(self, callback):
        self.callback, self.calls, self.timeouts = callback, [], []

    def fetch(self, request, timeout):
        self.calls.append(dict(request))
        self.timeouts.append(timeout)
        rows = self.callback(request)
        if isinstance(rows, Exception):
            raise rows
        if isinstance(rows, dict) and "rows" in rows:
            return rows
        return {"rows": rows, "provider": "baostock" if request["operation"] == "baostock_history" else "akshare_eastmoney",
                "adjust": request["adjust"]}


def settings(tmp_path, **kwargs):
    return SimpleNamespace(**{"db_path": tmp_path / "data.db", "domestic_data_enabled": True,
                              "provider_cache_ttl": 300, "provider_max_requests": 30,
                              "provider_timeout": 5, "provider_retries": 0, "provider_max_bytes": 1024 * 1024, **kwargs})


def service(tmp_path, callback, **kwargs):
    backend = Backend(callback)
    return DomesticDataService(settings(tmp_path), backend=backend, **kwargs), backend


def financial(**extra):
    return {"SECURITY_CODE": "600519", "SECURITY_NAME_ABBR": "TEST DOUBLE 贵州茅台",
            "REPORT_DATE": "2024-06-30T00:00:00", "NOTICE_DATE": "2024-08-08 00:00:00",
            "CURRENCY": "CNY", "OPERATE_INCOME": 100.0, "NETPROFIT": 30.0,
            "OPERATE_PROFIT": 40.0, "PARENT_NETPROFIT": 28.0,
            "TOTAL_ASSETS": 250.0, "TOTAL_LIABILITIES": 80.0,
            "TOTAL_EQUITY": 170.0, "MONETARYFUNDS": 20.0,
            "NETCASH_OPERATE": 23.0, "NETCASH_INVEST": -5.0,
            "NETCASH_FINANCE": -6.0, "CCE_ADD": 12.0, **extra}


def test_defaults_disabled_and_dependencies_do_not_import_sdks(tmp_path, monkeypatch):
    import app.domestic_data.service as module
    monkeypatch.setattr(module, "sdk_installed", lambda name: False)
    disabled = DomesticDataService(SimpleNamespace(db_path=tmp_path / "no.db"))
    assert not disabled.capability()["available"]
    enabled = DomesticDataService(settings(tmp_path))
    assert not enabled.capability()["available"]
    assert "requirements-data" in enabled.capability()["reason"]
    assert not (tmp_path / "no.db").exists()


def test_baostock_only_capability_is_not_all_datasets(tmp_path, monkeypatch):
    import app.domestic_data.service as module
    monkeypatch.setattr(module, "sdk_installed", lambda name: name == "baostock")
    cap = DomesticDataService(settings(tmp_path)).capability()
    assert cap["available"] and cap["datasets"] == ["price_history"]
    assert "logical SDK" in cap["limits"]["request_accounting"]


@pytest.mark.parametrize("override", [
    {"dataset": "unknown"}, {"limit": True}, {"limit": 0}, {"limit": 121},
    {"adjust": "bfq"}, {"adjust": "qfq"}, {"code": "https://127.0.0.1/"},
    {"code": "510300.SH"}, {"code": "000001.SH"}, {"code": "600519.SZ"},
    {"start_date": "2024-2-01"}, {"end_date": "2024-02-30"},
    {"start_date": "2025-01-01", "end_date": "2024-01-01"}, {"cutoff_date": "bad"},
])
def test_invalid_params_never_invoke_backend(tmp_path, override):
    p, backend = service(tmp_path, lambda req: pytest.fail("invalid query must not call SDK"))
    with pytest.raises(ProviderError):
        p.query(**{"dataset": "income", "code": "600519.SH", **override})
    assert backend.calls == []


@pytest.mark.parametrize("dataset,metric,expected_start", [
    ("income", "revenue", "2024-01-01"),
    ("balance", "assets", "2024-06-30"),
    ("cashflow", "operating_cash_flow", "2024-01-01"),
])
def test_financial_scope_and_actual_announcements(tmp_path, dataset, metric, expected_start):
    p, _ = service(tmp_path, lambda req: [financial()])
    result = p.query(dataset, "600519", start_date="2024-01-01", end_date="2024-12-31", cutoff_date="2024-08-10")
    record = next(row for row in result["records"] if row["metric"] == metric)
    assert record["entity_id"] == "cn:600519.SH"
    assert record["period_start"] == expected_start and record["period_end"] == "2024-06-30"
    assert record["publish_date"] == "2024-08-08" and record["unit"] == "元" and record["currency"] == "CNY"
    assert record["snapshot_id"] == result["metadata"]["snapshot_id"]
    assert not result["metadata"]["historical_point_in_time"]


def test_cutoff_filters_unknown_publication_late_publication_and_wrong_entity(tmp_path):
    rows = [financial(NOTICE_DATE=None), financial(NOTICE_DATE="2024-08-11"),
            financial(SECURITY_CODE="000001"), financial()]
    p, _ = service(tmp_path, lambda req: rows)
    result = p.query("income", "600519", cutoff_date="2024-08-10")
    assert len(result["rows"]) == 1 and len(result["records"]) == 4
    assert result["metadata"]["omissions"] == {"outside_period": 0, "after_cutoff": 1,
        "unknown_announcement_date": 1, "unknown_observation_date": 0, "identity_mismatch": 1}


def test_conflicting_secondary_entity_code_is_excluded(tmp_path):
    p, _ = service(tmp_path, lambda req: [financial(SECUCODE="000001.SZ")])
    result = p.query("income", "600519")
    assert not result["rows"] and result["metadata"]["omissions"]["identity_mismatch"] == 1


def test_missing_fields_and_nonfinite_never_become_zero_or_total_revenue(tmp_path):
    p, _ = service(tmp_path, lambda req: [financial(OPERATE_INCOME=None, TOTAL_OPERATE_INCOME=200,
                       NETPROFIT=float("nan"), OPERATE_PROFIT="--", PARENT_NETPROFIT=0, CURRENCY=None)])
    result = p.query("income", "600519")
    assert [record["metric"] for record in result["records"]] == ["parent_net_income"]
    assert result["records"][0]["value"] == '0'
    assert result["records"][0]["currency"] is None and result["records"][0]["unit"] == ""
    assert result["rows"][0]["NETPROFIT"] is None
    assert "revenue" in result["metadata"]["missing_metrics"]


def test_full_snapshot_hash_cache_preserves_data_beyond_row_limit(tmp_path):
    rows = [financial(REPORT_DATE=f"{year}-12-31", NOTICE_DATE=f"{year+1}-03-01", EXTRA_RAW_FIELD="kept") for year in range(2020, 2025)]
    p, backend = service(tmp_path, lambda req: rows)
    first = p.query("income", "SH600519", limit=1)
    second = p.query("income", "600519.SH", limit=3)
    assert len(backend.calls) == 1 and second["metadata"]["cache_hit"]
    assert len(second["rows"]) == 3 and first["metadata"]["raw_row_count"] == 5
    assert second["metadata"]["snapshot_id"] == first["metadata"]["snapshot_id"]
    assert second["metadata"]["fetched_at"] == first["metadata"]["fetched_at"]
    assert second["metadata"]["logical_sdk_calls"] == 0
    with sqlite3.connect(tmp_path / "data.db") as conn:
        saved = conn.execute("SELECT raw_json,response_hash,schema_json FROM domestic_data_snapshots").fetchone()
    raw = json.loads(saved[0])
    assert len(raw["rows"]) == 5 and raw["rows"][0]["EXTRA_RAW_FIELD"] == "kept"
    assert len(saved[1]) == 64 and "EXTRA_RAW_FIELD" in json.loads(saved[2])["columns"]
    # Caller mutation cannot corrupt persisted cache.
    second["rows"][0]["NETPROFIT"] = 999
    assert p.query("income", "600519", limit=3)["rows"][0]["NETPROFIT"] == 30


def test_corrupt_cache_is_not_silently_reused(tmp_path):
    p, backend = service(tmp_path, lambda req: [financial()])
    first = p.query("income", "600519")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("UPDATE domestic_data_snapshots SET raw_json='{}'")
    second = p.query("income", "600519")
    assert len(backend.calls) == 2 and second["metadata"]["snapshot_id"] != first["metadata"]["snapshot_id"]


def test_record_limit_is_explicit_and_does_not_truncate_snapshot(tmp_path):
    rows = [{"date": (date(2024, 1, 1).fromordinal(date(2024, 1, 1).toordinal() + offset)).isoformat(),
             "code": "sh.600519", "close": "10", "open": "9", "high": "11", "low": "8", "adjustflag": "3"}
            for offset in range(120)]
    p, _ = service(tmp_path, lambda req: rows)
    result = p.query("price_history", "600519", start_date="2024-01-01", end_date="2024-12-31", limit=120)
    assert len(result["rows"]) == 120 and len(result["records"]) == 400
    assert result["metadata"]["records_truncated"] and result["metadata"]["record_count_before_limit"] == 480
    assert result["metadata"]["raw_row_count"] == 120


@pytest.mark.parametrize("adjust,flag", [("none", "3"), ("qfq", "2"), ("hfq", "1")])
def test_history_fallback_preserves_adjustment_and_source(tmp_path, adjust, flag):
    def response(req):
        if req["operation"] == "baostock_history":
            raise ProviderError("provider_error", "TEST DOUBLE unavailable")
        return [{"日期": "2024-01-02", "股票代码": "600519", "收盘": "10", "开盘": "9", "最高": "11", "最低": "8"}]
    p, backend = service(tmp_path, response)
    result = p.query("price_history", "600519", "2024-01-01", "2024-01-03", adjust)
    assert result["provider"] == "akshare_eastmoney" and result["metadata"]["adjust"] == adjust
    assert len(backend.calls) == 2 and result["metadata"]["logical_sdk_calls"] == 2
    assert all(record["adjust"] == adjust for record in result["records"])
    assert "整体改用" in " ".join(result["metadata"]["warnings"])


def test_adjustment_mismatch_never_silently_falls_back(tmp_path):
    p, backend = service(tmp_path, lambda req: {"provider": "baostock", "adjust": "qfq", "rows": []})
    with pytest.raises(ProviderError) as exc:
        p.query("price_history", "600519", "2024-01-01", "2024-01-03")
    assert exc.value.code == "adjust_mismatch" and len(backend.calls) == 1


def test_row_adjustment_flag_and_provider_are_verified(tmp_path):
    for response in ({"provider": "baostock", "adjust": "none", "rows": [{"adjustflag": "2"}]},
                     {"provider": "other", "adjust": "none", "rows": []}):
        p, _ = service(tmp_path, lambda req: response)
        with pytest.raises(ProviderError):
            p.query("price_history", "600519", "2024-01-01", "2024-01-03")


def test_history_primary_is_one_short_probe_but_fallback_keeps_retries_and_shared_budget(tmp_path):
    attempts = []
    def response(request):
        attempts.append(request["operation"])
        if request["operation"] == "baostock_history" or attempts.count("akshare_history") == 1:
            raise ProviderError("provider_timeout", "TEST DOUBLE transient transport failure", True)
        return [{"日期": "2024-01-02", "股票代码": "600519", "收盘": 10}]
    backend, budget, events = Backend(response), RequestBudget(3), []
    deadline = time.monotonic() + 120
    p = DomesticDataService(settings(tmp_path, provider_retries=2, domestic_data_timeout=30),
                            backend=backend, request_budget=budget, deadline=deadline, on_event=events.append)
    result = p.query("price_history", "600519", "2024-01-01", "2024-01-03", adjust="qfq")
    assert attempts == ["baostock_history", "akshare_history", "akshare_history"]
    assert backend.timeouts[0] <= 8 and backend.timeouts[1:] == [30, 30]
    assert budget.used == result["metadata"]["logical_sdk_calls"] == 3
    assert result["provider"] == "akshare_eastmoney" and result["metadata"]["adjust"] == "qfq"
    assert result["metadata"]["history_source_policy"]["primary_attempts_max"] == 1
    assert p.deadline == deadline
    assert [(event["operation"], event["attempt"]) for event in events if event["status"] == "started"] == [
        ("baostock_history", 1), ("akshare_history", 1), ("akshare_history", 2)]


def test_baostock_probe_reserves_two_thirds_of_remaining_deadline(tmp_path):
    def response(request):
        if request["operation"] == "baostock_history":
            raise ProviderError("provider_timeout", "TEST DOUBLE unreachable", True)
        return [{"日期": "2024-01-02", "股票代码": "600519", "收盘": 10}]
    backend = Backend(response)
    p = DomesticDataService(settings(tmp_path, provider_retries=2, domestic_data_timeout=30),
                            backend=backend, deadline=time.monotonic() + 9)
    result = p.query("price_history", "600519", "2024-01-01", "2024-01-03")
    assert 0 < backend.timeouts[0] <= 3
    assert backend.timeouts[1] > backend.timeouts[0] * 2
    assert result["provider"] == "akshare_eastmoney"


def test_history_fallback_retry_cannot_exceed_shared_request_budget(tmp_path):
    backend = Backend(lambda request: ProviderError("provider_timeout", "TEST DOUBLE unreachable", True))
    budget = RequestBudget(2)
    p = DomesticDataService(settings(tmp_path, provider_retries=2), backend=backend, request_budget=budget)
    with pytest.raises(ProviderError) as exc:
        p.query("price_history", "600519", "2024-01-01", "2024-01-03")
    assert exc.value.code == "provider_budget_exceeded"
    assert [request["operation"] for request in backend.calls] == ["baostock_history", "akshare_history"]
    assert budget.used == 2


def nav_backend(req):
    if req["operation"] == "fund_profile":
        return [{"基金代码": "000001", "基金简称": "TEST DOUBLE 华夏成长混合", "基金类型": "混合型"}]
    if req.get("indicator") == "单位净值走势":
        return [{"净值日期": "2024-01-02", "单位净值": 1.1}, {"净值日期": "2024-01-03", "单位净值": 1.2}]
    return [{"净值日期": "2024-01-02", "累计净值": 3.1}, {"净值日期": "2024-01-03", "累计净值": 3.2}]


def test_nav_only_disclosed_series_without_total_return_or_guessed_currency(tmp_path):
    p, backend = service(tmp_path, nav_backend)
    result = p.query("fund_nav", "fund:000001", start_date="2024-01-03")
    assert len(result["rows"]) == 1 and len(backend.calls) == 3
    assert {row["metric"] for row in result["records"]} == {"unit_nav", "accumulated_nav"}
    assert all(row["publish_date"] is None and row["currency"] is None for row in result["records"])
    assert all(row["entity_id"] == "fund:000001" for row in result["records"])
    assert "不是含分红" in " ".join(result["metadata"]["warnings"])


def test_nav_sdk_return_column_only_stays_in_raw_snapshot(tmp_path):
    def response(request):
        rows = nav_backend(request)
        if request.get("indicator") == "单位净值走势":
            return [{**row, "日增长率": 99.9} for row in rows]
        return rows
    p, _ = service(tmp_path, response)
    result = p.query("fund_nav", "000001")
    assert all("日增长率" not in row for row in result["rows"])
    with sqlite3.connect(tmp_path / "data.db") as conn:
        raw = json.loads(conn.execute("SELECT raw_json FROM domestic_data_snapshots").fetchone()[0])
    assert raw["rows"][0]["日增长率"] == 99.9
    assert {row["metric"] for row in result["records"]} == {"unit_nav", "accumulated_nav"}


def test_nav_date_does_not_prove_historical_disclosure(tmp_path):
    p, _ = service(tmp_path, nav_backend)
    result = p.query("fund_nav", "000001", cutoff_date="2024-01-04")
    assert result["rows"] == [] and result["records"] == []
    assert result["metadata"]["omissions"]["unknown_announcement_date"] == 2


@pytest.mark.parametrize("name,kind", [("TEST DOUBLE ETF", "指数型"), ("TEST DOUBLE LOF", "混合型"),
                                     ("TEST DOUBLE", "货币型"), ("TEST DOUBLE", "")])
def test_nav_rejects_exchange_quotes_and_money_market_yields(tmp_path, name, kind):
    p, backend = service(tmp_path, lambda req: [{"基金代码": "000001", "基金简称": name, "基金类型": kind}])
    with pytest.raises(ProviderError) as exc:
        p.query("fund_nav", "000001")
    assert exc.value.code == "unsupported_asset" and len(backend.calls) == 1


def test_etf_feeder_is_off_exchange_nav_not_etf_price(tmp_path):
    def response(req):
        if req["operation"] == "fund_profile":
            return [{"基金代码": "000001", "基金简称": "TEST DOUBLE ETF联接A", "基金类型": "指数型-股票"}]
        return nav_backend(req)
    p, _ = service(tmp_path, response)
    assert p.query("fund_nav", "000001")["records"]


def test_holdings_quarter_end_is_not_announcement_date(tmp_path):
    row = {"股票代码": "600519", "股票名称": "TEST DOUBLE", "占净值比例": 8.5,
           "持股数": 50, "持仓市值": 10000, "季度": "2024年2季度股票投资明细"}
    p, backend = service(tmp_path, lambda req: [row])
    live = p.query("fund_holdings", "000001", start_date="2024-01-01", end_date="2024-12-31")
    assert backend.calls[0]["year"] == "2024"
    assert live["records"][0]["period_end"] == "2024-06-30"
    assert live["records"][0]["publish_date"] is None
    historical = p.query("fund_holdings", "000001", cutoff_date="2024-12-31")
    assert historical["rows"] == [] and historical["metadata"]["omissions"]["unknown_announcement_date"] == 1


def test_holdings_limit_keeps_first_positions_within_large_report_and_full_snapshot(tmp_path):
    rows = [{"序号": rank, "股票代码": f"600{rank:03d}", "股票名称": f"TEST DOUBLE position {rank}",
             "占净值比例": 10 - rank, "季度": "2024年2季度股票投资明细"} for rank in range(1, 6)]
    p, _ = service(tmp_path, lambda req: rows)
    result = p.query("fund_holdings", "000001", end_date="2024-12-31", limit=2)
    assert [row["序号"] for row in result["rows"]] == [1, 2]
    assert result["metadata"]["rows_truncated"] and result["metadata"]["eligible_row_count"] == 5
    with sqlite3.connect(tmp_path / "data.db") as conn:
        raw = json.loads(conn.execute("SELECT raw_json FROM domestic_data_snapshots").fetchone()[0])
    assert raw["rows"] == rows


def test_holdings_newest_report_first_and_stable_order_across_quarters(tmp_path):
    rows = [{"股票代码": "600001", "序号": 1, "季度": "2024年1季度股票投资明细"},
            {"股票代码": "600002", "序号": 1, "季度": "2024年2季度股票投资明细"},
            {"股票代码": "600003", "序号": 2, "季度": "2024年1季度股票投资明细"},
            {"股票代码": "600004", "序号": 2, "季度": "2024年2季度股票投资明细"}]
    p, _ = service(tmp_path, lambda req: rows)
    result = p.query("fund_holdings", "000001", end_date="2024-12-31", limit=3)
    assert [row["股票代码"] for row in result["rows"]] == ["600002", "600004", "600001"]
    assert "latest report first" in result["metadata"]["rows_order"]


def test_conditional_fee_sections_remain_raw_and_missing_is_not_free(tmp_path):
    def response(req):
        if req["indicator"] == "申购费率（前端）":
            raise ProviderError("no_data", "TEST DOUBLE no subscription fee section")
        return [{"适用期限": "小于7天", "费率": "1.5%", "其他原始列": "每笔1000元"}]
    p, backend = service(tmp_path, response)
    result = p.query("fund_fees", "000001")
    assert len(backend.calls) == 3 and len(result["rows"]) == 2
    assert result["records"] == [] and result["rows"][0]["费率"] == "1.5%"
    assert "不按零费用" in " ".join(result["metadata"]["warnings"])


@pytest.mark.parametrize("generic_result", [[], ProviderError("no_data", "TEST DOUBLE missing generic table")])
def test_redemption_fee_fallback_keeps_exact_table_label_and_stops(tmp_path, generic_result):
    events = []
    def response(request):
        if request["indicator"] == "赎回费率":
            return generic_result
        return [{"适用期限": "小于7天", "费率": "1.5%"}]
    p, backend = service(tmp_path, response, on_event=events.append)
    result = p.query("fund_fees", "000001")
    assert [request["indicator"] for request in backend.calls] == ["运作费用", "申购费率（前端）", "赎回费率", "赎回费率（前端）"]
    assert result["rows"][-1]["_fee_table"] == "赎回费率（前端）"
    assert any(event["status"] == "missing" and event.get("indicator") == "赎回费率" for event in events)
    assert result["records"] == []


def test_redemption_network_failure_does_not_try_other_table_names(tmp_path):
    def response(request):
        if request["indicator"] == "赎回费率":
            raise ProviderError("provider_timeout", "TEST DOUBLE network timeout", True)
        return []
    p, backend = service(tmp_path, response)
    p.query("fund_fees", "000001")
    assert [request["indicator"] for request in backend.calls] == ["运作费用", "申购费率（前端）", "赎回费率"]


def test_shared_budget_deadline_and_events_do_not_expose_raw_rows(tmp_path):
    events, budget = [], RequestBudget(1)
    p, _ = service(tmp_path, lambda req: [financial()], request_budget=budget, on_event=events.append)
    p.query("income", "600519")
    assert budget.used == 1 and "TEST DOUBLE" not in json.dumps(events, ensure_ascii=False)
    with pytest.raises(ProviderError) as exc:
        p.query("balance", "600519")
    assert exc.value.code == "provider_budget_exceeded"
    expired, backend = service(tmp_path, lambda req: pytest.fail("expired deadline"), deadline=time.monotonic() - 1)
    with pytest.raises(ProviderError) as exc:
        expired.query("income", "600519")
    assert exc.value.code == "deadline_exceeded" and backend.calls == []


def test_worker_protocol_is_independent_of_sdk_stdout(tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text("import json,sys\nprint('TEST DOUBLE noisy SDK output')\nrequest=json.load(sys.stdin)\nopen(sys.argv[1],'w').write(json.dumps({'ok':True,'result':{'rows':[], 'provider':'akshare_eastmoney'}}))\n")
    backend = SubprocessSDKBackend(command=[sys.executable, str(script)])
    assert backend.fetch({"operation": "income"}, 2)["rows"] == []


@pytest.mark.skipif(os.name != "posix", reason="process-group kill verification uses POSIX")
def test_sdk_timeout_kills_and_reaps_child(tmp_path):
    script, pid_path = tmp_path / "hung_worker.py", tmp_path / "pid"
    script.write_text("import os,sys,time\nopen(" + repr(str(pid_path)) + ",'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    backend = SubprocessSDKBackend(command=[sys.executable, str(script)])
    started = time.monotonic()
    with pytest.raises(ProviderError) as exc:
        backend.fetch({}, 0.3)
    assert exc.value.code == "provider_timeout" and time.monotonic() - started < 2
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_path.read_text()), 0)


def test_cancellation_callback_kills_child(tmp_path):
    script, pid_path = tmp_path / "cancel_worker.py", tmp_path / "cancel_pid"
    script.write_text("import os,time\nopen(" + repr(str(pid_path)) + ",'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    backend = SubprocessSDKBackend(command=[sys.executable, str(script)])
    def checkpoint():
        if pid_path.exists():
            raise ProviderError("job_cancelled", "TEST DOUBLE cancellation")
    with pytest.raises(ProviderError) as exc:
        backend.fetch({}, 2, checkpoint=checkpoint)
    assert exc.value.code == "job_cancelled"
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)


def test_baostock_worker_uses_official_adjust_flags_and_suppresses_no_results(monkeypatch):
    from app.domestic_data.worker import run
    calls = []
    class Result:
        error_code, fields = "0", ["date", "code", "close", "adjustflag"]
        def next(self):
            return False
    def history(*args, **kwargs):
        calls.append((args, kwargs))
        return Result()
    fake = SimpleNamespace(login=lambda: SimpleNamespace(error_code="0"),
                           logout=lambda: calls.append("logout"), query_history_k_data_plus=history)
    monkeypatch.setitem(sys.modules, "baostock", fake)
    for adjust, flag in (("none", "3"), ("qfq", "2"), ("hfq", "1")):
        result = run({"operation": "baostock_history", "code": "600519", "exchange": "SH",
                      "start_date": "2024-01-01", "end_date": "2024-02-01", "adjust": adjust})
        assert result["ok"] and calls[-2][1]["adjustflag"] == flag
        assert calls[-2][0][0] == "sh.600519" and calls[-1] == "logout"


def test_transient_failures_retry_with_shared_budget_and_distinct_attempt_events(tmp_path):
    backend, events = Backend(lambda req: [financial()]), []
    original = backend.fetch
    attempts = []
    def fetch(request, timeout):
        attempts.append(request)
        if len(attempts) == 1:
            raise ProviderError("provider_error", "TEST DOUBLE transient", True)
        return original(request, timeout)
    backend.fetch = fetch
    budget = RequestBudget(2)
    p = DomesticDataService(settings(tmp_path, provider_retries=1), backend=backend,
                            request_budget=budget, on_event=events.append)
    result = p.query("income", "600519")
    assert len(attempts) == 2 and budget.used == 2 and result["metadata"]["logical_sdk_calls"] == 2
    assert [event["attempt"] for event in events if event["status"] == "started"] == [1, 2]


def test_nonretryable_error_is_not_retried(tmp_path):
    backend = Backend(lambda req: ProviderError("invalid_response", "TEST DOUBLE schema changed"))
    p = DomesticDataService(settings(tmp_path, provider_retries=2), backend=backend)
    with pytest.raises(ProviderError) as exc:
        p.query("income", "600519")
    assert exc.value.code == "invalid_response" and len(backend.calls) == 1


def test_other_provider_budget_use_is_not_counted_as_this_sdk_usage(tmp_path):
    budget = RequestBudget(10)
    def response(request):
        budget.consume()  # TEST DOUBLE for a concurrent tool using the shared budget.
        return [financial()]
    p, _ = service(tmp_path, response, request_budget=budget)
    result = p.query("income", "600519")
    assert budget.used == 2 and result["metadata"]["logical_sdk_calls"] == 1


def test_sdk_worker_proxy_env_is_private_and_keeps_tls_checks(tmp_path):
    script = tmp_path / "proxy_worker.py"
    script.write_text("import json,os,sys\njson.load(sys.stdin)\nresult={'ok':True,'result':{'rows':[{'HTTP_PROXY':os.getenv('HTTP_PROXY'),'HTTPS_PROXY':os.getenv('HTTPS_PROXY'),'VERIFY':os.getenv('PYTHONHTTPSVERIFY')}], 'provider':'akshare_eastmoney'}}\nopen(sys.argv[1],'w').write(json.dumps(result))\n")
    backend = SubprocessSDKBackend(command=[sys.executable, str(script)], proxy="http://127.0.0.1:12345")
    result = backend.fetch({}, 2)
    assert result["rows"][0]["HTTP_PROXY"] == result["rows"][0]["HTTPS_PROXY"] == "http://127.0.0.1:12345"
    assert result["rows"][0]["VERIFY"] != "0"
