"""Public market TEST DOUBLES: never contact real quote endpoints in pytest."""
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.market import DomesticMarketProvider
from app.market.http import MarketHTTP
from app.providers import ProviderError
from app.providers.http import ProviderHTTP, RequestBudget


def settings(**kwargs):
    return SimpleNamespace(**{"provider_retries": 0, "provider_max_requests": 30,
                              "provider_max_bytes": 100000, "provider_cache_ttl": 300, **kwargs})


def tencent(code="600519", exchange="sh", name="TEST DOUBLE Corp", value="10.5", timestamp="20241014143000", category="GP-A"):
    fields = [""] * 90
    fields[1], fields[2], fields[3], fields[4] = name, code, value, "10.0"
    fields[30], fields[31], fields[32], fields[61] = timestamp, "0.5", "5.0", category
    return httpx.Response(200, content=(f'v_{exchange}{code}="' + "~".join(fields) + '";\n').encode("gb18030"),
                          headers={"content-type": "text/html; charset=GBK"})


def provider(handler, **kwargs):
    return DomesticMarketProvider(settings(), transport=httpx.MockTransport(handler), **kwargs)


def suggest(code, name, kind, market="1"):
    return {"Code": code, "Name": name, "Classify": kind, "MktNum": market}


def empty_suggest():
    return httpx.Response(200, json={"QuotationCodeTable": {"Data": []}})


def test_capability_is_public_and_declares_fund_and_latency_limits():
    cap = DomesticMarketProvider(settings()).capability()
    assert cap["available"] and cap["markets"] == ["CN", "US"]
    assert cap["limits"]["authentication"] == "none"
    assert "money-market" in cap["limits"]["fund_value"]
    assert "not guaranteed" in cap["limits"]["latency"]


def test_numeric_code_keeps_stock_index_and_fund_ambiguity():
    p = provider(lambda request: httpx.Response(200, json={"QuotationCodeTable": {"Data": [
        suggest("000001", "平安银行", "AStock", "0"), suggest("000001", "上证指数", "Index"),
        suggest("000001", "华夏成长混合", "OTCFUND", "150")]}}))
    r = p.search_instruments("000001")
    assert r["requires_clarification"] and {row["asset_type"] for row in r["matches"]} == {"stock", "index", "fund"}
    assert p.search_instruments("000001", asset_type="fund")["matches"][0]["instrument_id"] == "cn:fund:000001.OF"
    assert p.search_instruments("000001", limit=1)["requires_clarification"]


def test_same_hs300_index_quote_aliases_are_canonical_only_for_name_query():
    p = provider(lambda request: httpx.Response(200, json={"QuotationCodeTable": {"Data": [
        suggest("000300", "沪深300", "Index"), suggest("399300", "沪深300", "Index", "0")]}}))
    named = p.search_instruments("沪深300", asset_type="index")
    assert not named["requires_clarification"] and len(named["matches"]) == 1
    assert named["matches"][0]["alternate_codes"] == ["399300.SZ"]
    literal = p.search_instruments("399300", asset_type="index")
    assert not literal["requires_clarification"] and literal["matches"][0]["instrument_id"] == "cn:index:399300.SZ"


def test_explicit_code_filters_unrelated_suggestions_but_preserves_cross_asset_ambiguity():
    p = provider(lambda request: httpx.Response(200, json={"QuotationCodeTable": {"Data": [
        suggest("000001", "平安银行", "AStock", "0"), suggest("000001", "上证指数", "Index"),
        suggest("000001", "华夏成长混合", "OTCFUND", "150"), suggest("000002", "万科A", "AStock", "0")]}}))
    assert p.search_instruments("000001")["total_matches"] == 3
    literal = p.search_instruments("000001.SZ")
    assert not literal["requires_clarification"] and literal["matches"][0]["asset_type"] == "stock"


def test_live_candidates_extend_small_catalog_without_foreign_or_lof_guess():
    p = provider(lambda request: httpx.Response(200, json={"QuotationCodeTable": {"Data": [
        suggest("600000", "浦发银行", "AStock"), suggest("00700", "腾讯控股", "HK", "116"),
        suggest("501075", "LOF基金", "Fund"), suggest("159919", "沪深300ETF嘉实", "Fund", "0")]}}))
    r = p.search_instruments("沪深300ETF")
    assert "cn:etf:159919.SZ" in {row["instrument_id"] for row in r["matches"]}
    assert all(row["name"] not in {"腾讯控股", "LOF基金"} for row in r["matches"])


@pytest.mark.parametrize("query", ["英伟达", "NVDA", "nvda.us", "NVDA.NASDAQ"])
def test_us_equity_discovery_and_nasdaq_fallback_preserve_listing_price_in_usd(query):
    def handler(request):
        if request.url.host == "searchapi.eastmoney.com":
            return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
                suggest("NVDA", "英伟达", "UsStock", "105"),
                suggest("NVD", "英伟达公司", "XETR", "185"),
                suggest("NVDL", "二倍做多英伟达ETF", "UsStock", "105"),
            ]}})
        if request.url.host == "qt.gtimg.cn":
            assert request.url.path == "/q=usNVDA"
            return httpx.Response(503)
        assert request.url.host == "api.nasdaq.com"
        assert request.url.path == "/api/quote/NVDA/info" and request.url.params["assetclass"] == "stocks"
        return httpx.Response(200, json={"data": {
            "symbol": "NVDA", "exchange": "NASDAQ-GS", "assetClass": "STOCKS",
            "primaryData": {"lastSalePrice": "$150.49", "netChange": "+1.19", "percentageChange": "+0.80%",
                            "lastTradeTimestamp": "Jan 27, 2026", "isRealTime": False, "currency": None},
        }})

    p = provider(handler)
    result = p.search_instruments(query)
    assert not result["requires_clarification"]
    assert [row["instrument_id"] for row in result["matches"]] == ["us:stock:NVDA.NASDAQ"]
    quote = p.get_quote(result["matches"][0]["instrument_id"])["quote"]
    assert (quote["kind"], quote["value"], quote["unit"], quote["market"]) == ("price", 150.49, "USD", "US")
    assert (quote["change"], quote["change_percent"]) == (1.19, 0.8)
    assert quote["as_of"] == "2026-01-27" and quote["time_kind"] == "quote_date"
    assert "此前交易日" in quote["freshness_note"]
    assert "本次使用 Nasdaq" in quote["freshness_note"] and "非实时" in quote["freshness_note"]


def test_tencent_us_quote_has_explicit_listing_currency_and_eastern_time():
    def handler(request):
        if request.url.host == "searchapi.eastmoney.com":
            return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
                suggest("NVDA", "英伟达", "UsStock", "105"),
            ]}})
        assert request.url.host == "qt.gtimg.cn" and request.url.path == "/q=usNVDA"
        fields = [""] * 57
        fields[1:4] = ["英伟达", "NVDA.OQ", "150.49"]
        fields[30:33] = ["2026-07-02 16:00:01", "1.19", "0.80"]
        fields[35], fields[56] = "USD", "GP"
        return httpx.Response(200, content=('v_usNVDA="' + "~".join(fields) + '";').encode("gb18030"))

    quote = provider(handler).get_quote("us:stock:NVDA.NASDAQ")["quote"]
    assert (quote["name"], quote["exchange"], quote["unit"]) == ("英伟达", "NASDAQ", "USD")
    assert (quote["value"], quote["change"], quote["change_percent"]) == (150.49, 1.19, 0.8)
    assert quote["as_of"] == "2026-07-02T16:00:01-04:00"
    assert quote["source_url"] == "https://qt.gtimg.cn/q=usNVDA"


def test_us_english_company_lookup_prefers_verified_company_to_unrelated_fuzzy_results():
    def handler(request):
        if request.url.host == "searchapi.eastmoney.com":
            return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
                suggest("SMSI", "Smith Micro Software Inc", "UsStock", "105"),
                suggest("0QYP", "MICROSOFT CORP", "LSE", "155"),
            ]}})
        assert request.url.host == "api.nasdaq.com" and request.url.params["search"] == "Microsoft"
        return httpx.Response(200, json={"data": [
            {"symbol": "MSFT", "name": "Microsoft Corporation Common Stock", "exchange": "NASDAQ-GS", "asset": "STOCKS"},
            {"symbol": "MSFH", "name": "Microsoft Linked Fund", "exchange": "NASDAQ-GS", "asset": "MUTUALFUNDS"},
        ]})

    result = provider(handler).search_instruments("Microsoft", market="US")
    assert not result["requires_clarification"]
    assert [row["instrument_id"] for row in result["matches"]] == ["us:stock:MSFT.NASDAQ"]


def test_us_quotes_reject_market_mismatch_and_qualify_share_class_symbols():
    def handler(request):
        if request.url.host == "searchapi.eastmoney.com":
            assert request.url.params["input"] == "BRK_B"
            return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
                suggest("BRK_B", "伯克希尔哈撒韦-B", "UsStock", "106"),
            ]}})
        if request.url.host == "qt.gtimg.cn":
            assert request.url.path == "/q=usBRK.B"
            return httpx.Response(503)
        assert request.url.path == "/api/quote/BRK.B/info"
        return httpx.Response(200, json={"data": {
            "symbol": "BRK.B", "exchange": "NASDAQ-GS", "assetClass": "STOCKS", "primaryData": {},
        }})

    with pytest.raises(ProviderError) as exc:
        provider(handler).get_quote("us:stock:BRK.B.NYSE")
    assert exc.value.code == "instrument_type_mismatch"


def test_failed_discovery_can_only_return_declared_finite_catalog():
    def fail(request):
        raise httpx.ConnectError("TEST DOUBLE unavailable")
    p = provider(fail)
    r = p.search_instruments("茅台")
    assert r["matches"][0]["code"] == "600519" and "有限目录" in r["note"]
    with pytest.raises(ProviderError):
        p.search_instruments("Unknown nonexistent company")


@pytest.mark.parametrize("args", [dict(query=""), dict(query=42), dict(query="x", asset_type=[]),
                                 dict(query="x", asset_type="crypto"), dict(query="x", limit=True), dict(query="x", limit=0)])
def test_invalid_search_parameters_never_call_network(args):
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: pytest.fail("invalid params network")).search_instruments(**args)
    assert exc.value.code == "invalid_params"


def test_stock_quote_preserves_actual_provider_clock_and_source():
    p = provider(lambda request: tencent(name="贵州茅台"))
    q = p.get_quote("cn:stock:600519.SH")["quote"]
    assert q["value"] == 10.5 and q["unit"] == "CNY" and q["kind"] == "price"
    assert q["as_of"] == "2024-10-14T14:30:00+08:00" and q["as_of"] != q["fetched_at"]
    assert q["change"] == 0.5 and q["change_percent"] == 5
    assert q["source_url"] == "https://qt.gtimg.cn/q=sh600519"


@pytest.mark.parametrize("iid,code,category,kind,unit", [
    ("cn:index:000300.SH", "000300", "ZS", "index_level", "points"),
    ("cn:etf:510300.SH", "510300", "ETF", "price", "CNY")])
def test_index_and_etf_do_not_use_nav_or_iopv(iid, code, category, kind, unit):
    q = provider(lambda request: tencent(code=code, category=category)).get_quote(iid)["quote"]
    assert q["kind"] == kind and q["unit"] == unit and q["value"] == 10.5


def test_missing_clock_never_uses_fetched_time_as_quote_time():
    q = provider(lambda request: tencent(timestamp="" )).get_quote("cn:stock:600519.SH")["quote"]
    assert q["as_of"] is None and q["fetched_at"] and "未提供" in q["freshness_note"]


@pytest.mark.parametrize("value", ["0", "-1", "-", "NaN", "Infinity", ""])
def test_missing_or_nonfinite_last_price_does_not_fall_back_to_previous_close(value):
    q = provider(lambda request: tencent(value=value)).get_quote("cn:stock:600519.SH")["quote"]
    assert q["value"] is None and q["change"] is None and q["change_percent"] is None


def test_wrong_symbol_and_wrong_asset_type_are_rejected():
    for response in [tencent(code="000001"), tencent(category="ETF")]:
        with pytest.raises(ProviderError):
            provider(lambda request: response).get_quote("cn:stock:600519.SH")


@pytest.mark.parametrize("iid", ["https://127.0.0.1", "cn:stock:600519.SH?url=http://127.0.0.1", "cn:fund:000001.SH", "cn:index:000001.OF", "cn:etf:510300.BJ", None])
def test_arbitrary_or_incoherent_instrument_ids_never_request(iid):
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: pytest.fail("unsafe network")).get_quote(iid)
    assert exc.value.code == "invalid_params"


def test_disclosed_nav_date_is_not_intraday_estimate_or_announcement_time():
    data = {"ErrCode": 0, "Data": {"SYType": None, "FundType": "002", "LSJZList": [
        {"FSRQ": "2024-10-12", "DWJZ": "1.25", "JZZZL": "25", "gsz": "9.99"},
        {"FSRQ": "2024-10-11", "DWJZ": "1.0"}]}}
    q = provider(lambda request: httpx.Response(200, json=data)).get_quote("cn:fund:000001.OF")["quote"]
    assert q["kind"] == "disclosed_nav" and q["value"] == 1.25 and q["unit"] == "CNY"
    assert q["as_of"] == q["nav_date"] == "2024-10-12" and q["published_at"] is None
    assert q["change"] == 0.25 and q["change_percent"] == 25
    assert "并非盘中" in q["freshness_note"] and "公告时刻未知" in q["freshness_note"]


def test_bond_fund_type_does_not_get_guessed_as_money_market():
    data = {"Data": {"FundType": "004", "SYType": None, "LSJZList": [{"FSRQ": "2024-10-12", "DWJZ": "1.2"}]}}
    assert provider(lambda request: httpx.Response(200, json=data)).get_quote("cn:fund:000001.OF")["quote"]["value"] == 1.2


@pytest.mark.parametrize("data,code", [
    ({"Data": {"SYType": "每万份收益", "LSJZList": [{"FSRQ": "2024-10-12", "DWJZ": "0.5"}]}}, "unsupported_fund_type"),
    ({"Data": {"LSJZList": []}}, "no_data"),
    ({"Data": {"LSJZList": [{"FSRQ": "not date", "DWJZ": "1.5"}]}}, "no_data"),
    ({"Data": {"LSJZList": [{"FSRQ": "2024-10-12", "DWJZ": "NaN"}]}}, "no_data"),
    ({"ErrCode": 1, "Data": None}, "no_data")])
def test_fund_yield_missing_data_and_invalid_nav_are_explicit(data, code):
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: httpx.Response(200, json=data)).get_quote("cn:fund:000001.OF")
    assert exc.value.code == code


def test_caching_preserves_original_fetch_time_and_audit_has_no_body():
    calls, events = [], []
    def handler(request):
        calls.append(request)
        return tencent(name="PRIVATE TEST BODY")
    p = provider(handler, on_event=events.append)
    first = p.get_quote("cn:stock:600519.SH")["quote"]
    second = p.get_quote("cn:stock:600519.SH")["quote"]
    assert first["fetched_at"] == second["fetched_at"] and second["cache_hit"] and len(calls) == 1
    assert events[-1]["cache_hit"] and "PRIVATE TEST BODY" not in json.dumps(events)


def test_deadline_and_shared_budget_stop_requests():
    p = provider(lambda request: pytest.fail("expired"), deadline=time.monotonic() - 1)
    with pytest.raises(ProviderError) as exc:
        p.get_quote("cn:stock:600519.SH")
    assert exc.value.code == "deadline_exceeded"
    p = DomesticMarketProvider(settings(provider_max_requests=1), transport=httpx.MockTransport(lambda request: tencent()))
    p.get_quote("cn:stock:600519.SH")
    with pytest.raises(ProviderError) as exc:
        p.get_quote("cn:index:000300.SH")
    assert exc.value.code == "provider_budget_exceeded"


@pytest.mark.parametrize("first_source", ["market", "sec"])
def test_market_and_provider_http_share_one_request_budget(first_source):
    requests = []
    def handler(request):
        requests.append(request)
        return tencent() if request.url.host == "qt.gtimg.cn" else httpx.Response(200, json={"ok": True})
    transport = httpx.MockTransport(handler)
    budget = RequestBudget(1)
    market = DomesticMarketProvider(settings(), transport=transport, request_budget=budget)
    sec = ProviderHTTP("sec_edgar", retries=0, min_interval=0,
                       transport=transport, request_budget=budget)
    calls = {
        "market": lambda: market.get_quote("cn:stock:600519.SH"),
        "sec": lambda: sec.request_json("GET", "https://www.sec.gov/files/company_tickers.json"),
    }
    assert market.http.budget is sec.request_budget is budget
    calls[first_source]()
    with pytest.raises(ProviderError) as exc:
        calls["sec" if first_source == "market" else "market"]()
    assert exc.value.code == "provider_budget_exceeded"
    assert budget.used == 1 and len(requests) == 1


@pytest.mark.parametrize("response,code", [(httpx.Response(302, headers={"location": "http://127.0.0.1"}), "provider_redirect"),
    (httpx.Response(200, content=b"x" * 21), "response_too_large"), (httpx.Response(403), "provider_http_error")])
def test_http_redirect_and_size_guards(response, code):
    http = MarketHTTP(settings(provider_max_bytes=20), transport=httpx.MockTransport(lambda request: response))
    with pytest.raises(ProviderError) as exc:
        http.request("quote", code="600519", exchange="SH")
    assert exc.value.code == code


def test_http_can_only_build_fixed_endpoints_and_encodes_queries():
    requests = []
    http = MarketHTTP(settings(), transport=httpx.MockTransport(lambda request: (requests.append(request), empty_suggest())[1]))
    http.request("suggest", query="x&url=http://127.0.0.1")
    assert requests[0].url.host == "searchapi.eastmoney.com"
    assert requests[0].url.params["input"] == "x&url=http://127.0.0.1" and "url" not in requests[0].url.params
    with pytest.raises(ProviderError):
        http.request("https://127.0.0.1")


def test_finite_retry_is_audited_and_budgeted(monkeypatch):
    calls, events = [], []
    def handler(request):
        calls.append(request)
        return httpx.Response(429) if len(calls) == 1 else tencent()
    monkeypatch.setattr("app.market.http.time.sleep", lambda seconds: None)
    p = DomesticMarketProvider(settings(provider_retries=1), transport=httpx.MockTransport(handler), on_event=events.append)
    assert p.get_quote("cn:stock:600519.SH")["quote"]["value"] == 10.5
    assert len(calls) == p.http.budget.used == 2
    assert any(e["status"] == "failed" and e["error_code"] == "rate_limited" for e in events)


def test_stream_result_arriving_after_deadline_is_rejected():
    p = provider(lambda request: tencent(), deadline=time.monotonic() + 5)
    def delayed(request):
        p.http.deadline = time.monotonic() - 1
        return tencent()
    p.http.transport = httpx.MockTransport(delayed)
    with pytest.raises(ProviderError) as exc:
        p.get_quote("cn:stock:600519.SH")
    assert exc.value.code == "deadline_exceeded" and not p.http.cache
