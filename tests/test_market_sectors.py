"""Offline theme observations; every price here is an explicit test double."""
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.market import DomesticMarketProvider
from app.market.http import MarketHTTP
from app.market.sectors import THEMES
from app.providers import ProviderError
from app.providers.http import RequestBudget


def settings(**kwargs):
    return SimpleNamespace(**{"provider_retries": 0, "provider_max_requests": 30,
                              "provider_max_bytes": 100000, "provider_cache_ttl": 300, **kwargs})


def quote(code, name, exchange="sh", category="ETF", value="1.23"):
    fields = [""] * 90
    fields[1], fields[2], fields[3] = name, code, value
    fields[30], fields[31], fields[32], fields[61] = "20261015150000", "0.03", "2.50", category
    return httpx.Response(200, content=(f'v_{exchange}{code}="' + "~".join(fields) + '";').encode("gb18030"))


def eastmoney(code, name, **updates):
    return httpx.Response(200, json={"rc": 0, "data": {
        "f57": code, "f58": name, "f43": 123456, "f59": 2,
        "f86": 1792047600, "f169": -321, "f170": -26, **updates}})


def handler(request):
    if request.url.host == "push2.eastmoney.com":
        code = request.url.params["secid"].split(".")[1]
        return eastmoney(code, {"BK1106": "创新药", "BK1090": "机器人概念", "931152": "CS创新药"}[code])
    symbol = request.url.path.split("q=", 1)[1]
    code, exchange = symbol[2:], symbol[:2]
    names = {"159992": "创新药ETF银华", "515120": "创新药ETF广发",
             "980022": "机器人产业", "562500": "机器人ETF华夏", "159530": "机器人ETF易方达"}
    return quote(code, names[code], exchange, "ZS" if code == "980022" else "ETF")


def provider(mock=handler, **kwargs):
    return DomesticMarketProvider(settings(), transport=httpx.MockTransport(mock), **kwargs)


def test_drug_question_needs_no_code_and_returns_real_board_plus_distinct_proxies():
    calls = []
    p = provider(lambda request: (calls.append(request), handler(request))[1])
    result = p.get_sector_overview("大A创新药板块今天总体如何")
    assert result["ok"] and not result["partial"] and len(calls) == 4
    assert result["sector"]["coverage_kind"] == "provider_board_with_proxies"
    assert result["sector"]["market"] == "CN" and not result["sector"]["requires_user_code"]
    assert "东方财富概念板块" in result["sector"]["scope"]
    assert result["breadth"] is None and result["leaders"] == []
    assert [r["instrument_id"] for r in result["quotes"]] == [
        "cn:index:BK1106.EM", "cn:index:931152.CSI", "cn:etf:159992.SZ", "cn:etf:515120.SH"]
    board, index = result["quotes"][:2]
    assert board["value"] == 1234.56 and board["change"] == -3.21 and board["change_percent"] == -.26
    assert not board["is_proxy"] and index["is_proxy"]
    assert index["as_of"].startswith("2026-10-15T15:00") and index["as_of"] != index["fetched_at"]
    assert "secid=2.931152" in index["source_url"]
    assert all(row["definition_url"].startswith("https://") for row in result["proxies"])
    assert all(row["benchmark"] is None or row["benchmark"]["code"] == "931152" for row in result["proxies"])
    assert any("不从少量ETF推算" in note for note in result["limitations"])


def test_robot_etf_category_observations_do_not_choose_one_product_or_merge_indices():
    result = provider().get_sector_overview("机器人ETF今天怎么样", market="cn")
    assert len(result["quotes"]) == 4
    etfs = [row for row in result["proxies"] if row["asset_type"] == "etf"]
    assert {row["benchmark"]["code"] for row in etfs} == {"H30590", "980022"}
    assert all(row["code"] != "930697" for row in result["proxies"])
    assert "最大" not in json.dumps(result, ensure_ascii=False)


def test_failed_board_is_transparently_proxy_only_and_does_not_erase_error():
    def partial(request):
        if request.url.params.get("secid") == "90.BK1106":
            return httpx.Response(503)
        return handler(request)
    result = provider(partial).get_sector_overview("创新药今天整体表现怎么样")
    assert result["partial"] and len(result["quotes"]) == 3
    assert result["sector"]["coverage_kind"] == "representative_proxies"
    assert result["proxies"][0]["available"] is False
    assert result["errors"][0]["code"] == "provider_http_error"
    assert result["breadth"] is None and any("部分" in note for note in result["limitations"])


@pytest.mark.parametrize("query,market,code", [
    ("港股创新药", "CN", "unsupported_market"), ("创新药", "HK", "unsupported_market"),
    ("创新药", None, "unsupported_market"), ("沪港深创新药", "CN", "unsupported_market"),
    ("美股机器人", "CN", "unsupported_market"), ("全球机器人", "CN", "unsupported_market"),
    ("159992创新药", "CN", "invalid_params"), ("", "CN", "invalid_params"),
    (42, "CN", "invalid_params"), ("?", "CN", "unsupported_theme"),
])
def test_incoherent_markets_explicit_codes_and_invalid_topics_never_request(query, market, code):
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: pytest.fail("must not request")).get_sector_overview(query, market)
    assert exc.value.code == code


def test_dynamic_theme_observations_require_actual_name_match_and_do_not_invent_benchmark():
    calls = []
    def dynamic(request):
        calls.append(request)
        if request.url.host == "searchapi.eastmoney.com":
            assert request.url.params["input"] == "半导体ETF"
            return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
                {"Code": "159911", "Name": "TEST DOUBLE 其他ETF", "Classify": "Fund", "MktNum": "0"},
                {"Code": "159912", "Name": "TEST DOUBLE 半导体ETF甲", "Classify": "Fund", "MktNum": "0"},
                {"Code": "159913", "Name": "TEST DOUBLE 半导体ETF乙", "Classify": "Fund", "MktNum": "0"},
                {"Code": "159914", "Name": "TEST DOUBLE 半导体ETF丙", "Classify": "Fund", "MktNum": "0"}]}})
        code = request.url.path.split("q=", 1)[1][2:]
        return quote(code, "TEST DOUBLE 半导体ETF", "sz")
    result = provider(dynamic).get_sector_overview("A股半导体板块今天怎么样")
    assert len(calls) == 3 and len(result["quotes"]) == 2
    assert {row["code"] for row in result["proxies"]} == {"159912", "159913"}
    assert all(row["benchmark"] is None for row in result["proxies"])
    assert result["sector"]["coverage_kind"] == "representative_proxies"
    assert any("跟踪指数及覆盖成分尚未核验" in note for note in result["limitations"])


def test_no_dynamic_name_match_returns_unsupported_theme_without_requesting_arbitrary_ticker():
    calls = []
    def missing(request):
        calls.append(request)
        return httpx.Response(200, json={"QuotationCodeTable": {"Data": [
            {"Code": "159911", "Name": "TEST DOUBLE 不相关ETF", "Classify": "Fund", "MktNum": "0"}]}})
    with pytest.raises(ProviderError) as exc:
        provider(missing).get_sector_overview("半导体")
    assert exc.value.code == "unsupported_theme" and len(calls) == 1


def test_all_sources_unavailable_never_returns_ok_or_fabricated_price():
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: httpx.Response(403)).get_sector_overview("创新药")
    assert exc.value.code == "no_data"


def test_shared_budget_and_deadline_are_fatal_even_after_partial_success():
    p = provider(request_budget=RequestBudget(2))
    with pytest.raises(ProviderError) as exc:
        p.get_sector_overview("创新药")
    assert exc.value.code == "provider_budget_exceeded" and p.http.budget.used == 2
    with pytest.raises(ProviderError) as exc:
        provider(lambda request: pytest.fail("expired"), deadline=time.monotonic() - 1).get_sector_overview("机器人")
    assert exc.value.code == "deadline_exceeded"


def test_cancellation_from_guard_is_not_downgraded_to_partial_or_source_failure():
    class Cancelled(RuntimeError):
        pass
    def on_event(event):
        raise Cancelled("test cancellation")
    with pytest.raises(Cancelled):
        provider(on_event=on_event).get_sector_overview("创新药")


def test_repeated_overviews_use_audited_short_cache_and_keep_first_fetch_time():
    calls, events = [], []
    p = provider(lambda request: (calls.append(request), handler(request))[1], on_event=events.append)
    first = p.get_sector_overview("创新药")
    second = p.get_sector_overview("创新药")
    assert len(calls) == 4 and p.http.budget.used == 4
    assert first["fetched_at"] == second["fetched_at"]
    assert all(quote["cache_hit"] for quote in second["quotes"])
    assert len([e for e in events if e.get("cache_hit")]) == 4
    assert all("body" not in event for event in events)


@pytest.mark.parametrize("updates,error", [
    ({"f57": "BK9999"}, "invalid_response"), ({"f58": "不相关板块"}, "instrument_type_mismatch"),
    ({"f59": None}, "invalid_response"), ({"f59": True}, "invalid_response"),
    ({"f59": 9}, "invalid_response"),
])
def test_eastmoney_identity_and_decimal_precision_checked(updates, error):
    p = provider(lambda request: eastmoney("BK1106", "创新药", **updates))
    with pytest.raises(ProviderError) as exc:
        p.get_quote("cn:index:BK1106.EM")
    assert exc.value.code == error


@pytest.mark.parametrize("updates", [{"f43": 0}, {"f43": "-"}, {"f43": "NaN"}])
def test_missing_board_latest_value_never_becomes_zero_or_previous_close(updates):
    result = provider(lambda request: eastmoney("BK1106", "创新药", **updates)).get_quote("cn:index:BK1106.EM")
    assert result["quote"]["value"] is None and result["quote"]["change_percent"] is None


def test_missing_board_clock_stays_unknown_and_unregistered_special_id_is_refused():
    p = provider(lambda request: eastmoney("BK1106", "创新药", f86="-"))
    q = p.get_quote("cn:index:BK1106.EM")["quote"]
    assert q["as_of"] is None and q["fetched_at"] and "未提供" in q["freshness_note"]
    with pytest.raises(ProviderError) as exc:
        p.get_quote("cn:index:BK9999.EM")
    assert exc.value.code == "invalid_params"


@pytest.mark.parametrize("code,exchange", [("BK1106?url=http://127.0.0.1", "EM"),
                                         ("931152", "SH"), ("https://x", "CSI")])
def test_new_fixed_quote_endpoint_rejects_injected_or_wrong_market_ids(code, exchange):
    http = MarketHTTP(settings(), transport=httpx.MockTransport(lambda request: pytest.fail("unsafe request")))
    with pytest.raises(ProviderError):
        http.request("eastmoney_quote", code=code, exchange=exchange)
