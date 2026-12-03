"""TEST DOUBLES only: fixed mock SEC/Tavily payloads never access real services."""
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.providers import ProviderError, build_provider_registry
from app.providers.http import ProviderHTTP
from app.providers.registry import ProviderRegistry
from app.providers.sec import FACTS_BASE, SUBMISSIONS_BASE, TICKERS_URL, SECProvider
from app.providers.tavily import CN_FILING_DOMAINS, TavilyProvider

CONTACT = "Research integration test engineering@unit-testing.org"
CIK = "0000320193"
ENTITY = "sec:CIK" + CIK
ACCESSION = "0000320193-25-000079"


def registry(handler, *, search=True, **options):
    transport = httpx.MockTransport(handler)
    defaults = dict(retries=0, min_interval=0)
    defaults.update(options)
    sec = SECProvider(CONTACT, ProviderHTTP("sec_edgar", transport=transport, **defaults))
    tavily = TavilyProvider("TEST_DOUBLE_SEARCH_KEY" if search else "", ProviderHTTP("tavily", transport=transport, **defaults))
    return ProviderRegistry(sec, tavily)


def fact(value, *, filed="2025-02-01", start="2024-01-01", end="2024-12-31", **kwargs):
    data = {"val": value, "filed": filed, "start": start, "end": end,
            "form": "10-K", "accn": ACCESSION, "fp": "FY", **kwargs}
    if start is None:
        data.pop("start")
    return data


def payload(tag, facts, unit="USD"):
    return {"entityName": "TEST DOUBLE Corp", "facts": {"us-gaap": {tag: {"units": {unit: facts}}}}}


def test_capabilities_are_honest_sanitized_and_wind_unavailable():
    r = build_provider_registry(SimpleNamespace(sec_user_agent="", search_api_key="", search_provider="tavily"))
    assert all(not cap["available"] for cap in r.capabilities())
    assert not r.has_capability("search_web")
    r = build_provider_registry(SimpleNamespace(sec_user_agent=CONTACT, search_api_key="TEST_DOUBLE_PRIVATE_KEY", search_provider="tavily"))
    assert r.has_capability("get_financial_metrics") and r.has_capability("search_news")
    serialized = json.dumps(r.capabilities())
    assert "TEST_DOUBLE_PRIVATE_KEY" not in serialized and "engineering@" not in serialized
    assert not r.capabilities()[-1]["available"]


@pytest.mark.parametrize("kind", ["provider", "market"])
@pytest.mark.parametrize("injected_transport", [False, True])
def test_explicit_proxy_keeps_tls_and_environment_isolation_without_overriding_mock_transport(monkeypatch, kind, injected_transport):
    from app.market.http import MarketHTTP
    proxy = "http://127.0.0.1:7890"
    configured = build_provider_registry(SimpleNamespace(outbound_proxy_url=proxy))
    assert configured.sec.http.proxy == configured.search.http.proxy == configured.cninfo.http.proxy == proxy
    requests, client_options = [], []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"test_double": True})
    mock_transport = httpx.MockTransport(handle)
    real_client = httpx.Client
    def isolated_client(**options):
        client_options.append(dict(options))
        # The spy observes production options; every actual test request uses a
        # mock, so even the configured-proxy case can never access the network.
        options.update(proxy=None, transport=mock_transport)
        return real_client(**options)
    monkeypatch.setattr("app.providers.http.httpx.Client", isolated_client)
    transport = mock_transport if injected_transport else None
    if kind == "provider":
        http = ProviderHTTP("tavily", retries=0, proxy=proxy, transport=transport)
        http.request_json("POST", "https://api.tavily.com/search", payload={"query": "TEST DOUBLE"})
    else:
        http = MarketHTTP(SimpleNamespace(outbound_proxy_url=proxy, provider_retries=0), transport=transport)
        http.request("quote", code="600519", exchange="SH")
    assert len(requests) == len(client_options) == 1
    options = client_options[0]
    assert options["proxy"] == (None if injected_transport else proxy)
    assert options["transport"] is transport
    assert options["trust_env"] is False and options["follow_redirects"] is False
    assert options.get("verify", True) is True


@pytest.mark.parametrize("user_agent", ["", "research-agent", "me@example.com", "your_name me@yourcompany.com", "me@localhost", "me@site.test", "Agent me@unit-testing.org\r\nX: foo"])
def test_sec_template_or_missing_contact_is_unavailable(user_agent):
    called = []
    http = ProviderHTTP("sec_edgar", transport=httpx.MockTransport(lambda request: called.append(request)))
    provider = SECProvider(user_agent, http)
    assert not provider.capability().available
    with pytest.raises(ProviderError, match="User-Agent"):
        provider.resolve_entities("AAPL")
    assert not called


def test_ticker_resolution_matches_exact_before_partial_and_preserves_ambiguity():
    data = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
            "1": {"cik_str": 123456, "ticker": "AP", "title": "Apple TEST DOUBLE Holdings"}}
    r = registry(lambda request: httpx.Response(200, json=data))
    result = r.resolve_entities("aapl.US")
    assert result["results"][0]["entity_id"] == ENTITY
    assert not result["ambiguous"]
    assert r.resolve_entities("Apple")["ambiguous"]
    assert len(r.resolve_entities("Apple Inc.")["results"]) == 1
    with pytest.raises(ProviderError) as exc:
        r.resolve_entities("600519", market="CN")
    assert exc.value.code == "unsupported_market"


def test_direct_cik_is_verified_through_submissions():
    requests = []
    def handle(request):
        requests.append(str(request.url))
        return httpx.Response(200, json={"name": "TEST DOUBLE Corp", "tickers": ["TEST"]})
    result = registry(handle).resolve_entities("CIK320193")
    assert requests == [SUBMISSIONS_BASE + "CIK" + CIK + ".json"]
    assert result["results"][0]["entity_id"] == ENTITY


def test_unnamespaced_numeric_code_requires_market_before_cik_guess():
    r = registry(lambda request: pytest.fail("ambiguous numeric code must not cause requests"))
    with pytest.raises(ProviderError) as exc:
        r.resolve_entities("600519")
    assert exc.value.code == "ambiguous_entity"


def test_metrics_filter_by_publication_not_period_and_use_latest_asof():
    data = payload("NetIncomeLoss", [
        fact(10, filed="2025-02-01"), fact(11, filed="2025-05-01"),
        fact(12, filed="2025-08-01"),
        fact(999, start="2024-10-01", form="10-K"),
        fact(888, start="2024-01-01", end="2024-03-31", form="10-Q"),
        fact(777, start="2023-01-01", end="2023-12-31")])
    r = registry(lambda request: httpx.Response(200, json=data))
    result = r.get_financial_metrics(ENTITY, ["net_income", "assets"], "2024-01-01", "2024-12-31", "2025-06-01")
    assert len(result["records"]) == 1 and result["records"][0]["value"] == '11'
    record = result["records"][0]
    assert record["announced_at"] == "2025-05-01" and record["accounting_basis"] == "us-gaap"
    assert record["raw_record"]["val"] == 11 and record["accession"] == ACCESSION
    assert record["source_url"].endswith(ACCESSION + "-index.html")
    assert record["unit"] == "USD" and record["acquisition_method"] == "structured_api"
    assert result["missing_metrics"] == ["assets"]
    assert not r.get_financial_metrics(ENTITY, ["net_income"], cutoff_date="2024-12-31")["records"]


def test_revenue_tag_priority_currency_preservation_and_53_week_year():
    annual = fact(20, start="2023-12-25", end="2024-12-29")
    data = payload("Revenues", [annual])
    data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [dict(annual, val=21)], "EUR": [dict(annual, val=19)]}}
    rows = registry(lambda request: httpx.Response(200, json=data)).get_financial_metrics(ENTITY, ["revenue"])["records"]
    assert {(row["value"], row["currency"]) for row in rows} == {('20', "USD"), ('19', "EUR")}
    total = next(row for row in rows if row["currency"] == "USD")
    assert total["raw_tag"] == "Revenues" and total["metric_scope"] == "total_revenue"
    assert total["alternative_concepts"][0]["value"] == '21'
    assert "收入概念口径不同" in total["comparability_note"]


def test_assets_are_instant_with_no_invented_period_start():
    data = payload("Assets", [fact(50, start=None)])
    row = registry(lambda request: httpx.Response(200, json=data)).get_financial_metrics(ENTITY, ["assets"])["records"][0]
    assert row["period_type"] == "instant" and row["period_start"] is None


def test_filings_fetch_history_for_old_cutoff_and_reject_path_injection():
    calls = []
    accession_old = "0000320193-23-000055"
    def handle(request):
        calls.append(str(request.url))
        if str(request.url).endswith("-001.json"):
            return httpx.Response(200, json={"accessionNumber": [accession_old], "filingDate": ["2023-02-01"],
                                           "reportDate": ["2022-12-31"], "form": ["10-K"],
                                           "primaryDocument": ["test-double.htm"]})
        return httpx.Response(200, json={"name": "TEST DOUBLE Corp", "filings": {
            "recent": {"accessionNumber": [ACCESSION], "filingDate": ["2025-02-01"], "form": ["10-K"]},
            "files": [{"name": "https://127.0.0.1/steal.json"},
                      {"name": "CIK0000320193-submissions-001.json", "filingFrom": "2022-01-01"}]}})
    result = registry(handle).search_filings(ENTITY, "annual", 5, "2024-01-01")
    assert len(calls) == 2
    assert result["results"][0]["accession"] == accession_old
    assert result["results"][0]["url"].endswith("test-double.htm")


def test_filings_query_report_year_reads_history_even_with_many_recent_results():
    calls = []
    def handle(request):
        calls.append(str(request.url))
        if str(request.url).endswith("-001.json"):
            return httpx.Response(200, json={"accessionNumber": ["0000320193-20-000001"],
                                           "filingDate": ["2020-02-01"], "reportDate": ["2019-12-31"],
                                           "form": ["10-K"], "primaryDocument": ["test-2019.htm"]})
        return httpx.Response(200, json={"name": "TEST DOUBLE Corp", "filings": {
            "recent": {"accessionNumber": [ACCESSION], "filingDate": ["2025-02-01"],
                       "reportDate": ["2024-12-31"], "form": ["10-K"]},
            "files": [{"name": "CIK0000320193-submissions-001.json"}]}})
    result = registry(handle).search_filings(ENTITY, "2019 annual", limit=1)
    assert len(calls) == 2 and result["results"][0]["report_date"] == "2019-12-31"


def test_tavily_real_protocol_domain_filter_cutoff_and_unknown_date():
    events, requests = [], []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"usage": {"credits": 1}, "results": [
            {"url": "https://www.sse.com.cn/report.pdf", "title": "TEST DOUBLE", "content": "lead", "published_date": "Tue, 11 Mar 2025 17:00:00 GMT"},
            {"url": "https://www.sse.com.cn/future.pdf", "published_date": "2026-01-01"},
            {"url": "https://www.sse.com.cn/unknown.pdf"},
            {"url": "https://sse.com.cn.evil.test/report.pdf"}]})
    result = registry(handle, on_event=events.append).search_filings(query="600519", cutoff_date="2025-12-31")
    request = requests[0]
    assert str(request.url) == "https://api.tavily.com/search"
    body = json.loads(request.content)
    assert body["include_domains"] == list(CN_FILING_DOMAINS) and body["end_date"] == "2025-12-31"
    assert body["filter_by_published_date"] and not body["include_answer"]
    assert len(result["results"]) == 2 and result["results"][1]["date_status"] == "unknown"
    assert result["results"][0]["evidence_status"] == "discovery_only"
    assert result["cost"] is None and result["usage"] == {"credits": 1}
    assert "TEST_DOUBLE_SEARCH_KEY" not in json.dumps(events)


def test_news_uses_news_topic_and_key_absence_never_fakes_results():
    bodies = []
    def handle(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": []})
    assert registry(handle).search_news("TEST DOUBLE Company")["results"] == []
    assert bodies[0]["topic"] == "news"
    with pytest.raises(ProviderError) as exc:
        registry(handle, search=False).search_web("Company")
    assert exc.value.code == "provider_unavailable"
    assert len(bodies) == 1


def test_http_finite_retries_budget_cache_and_no_secret_logs(monkeypatch):
    responses = [httpx.Response(429), httpx.Response(200, json={"ok": True})]
    calls, events = [], []
    def handle(request):
        calls.append(request)
        return responses.pop(0)
    http = ProviderHTTP("tavily", retries=2, max_requests=2, on_event=events.append,
                        transport=httpx.MockTransport(handle))
    monkeypatch.setattr(http, "_pause", lambda seconds: None)
    assert http.request_json("POST", "https://api.tavily.com/search", headers={"Authorization": "Bearer TEST_PRIVATE"}, payload={"query": "q"}) == {"ok": True}
    assert http.request_json("POST", "https://api.tavily.com/search", payload={"query": "q"}) == {"ok": True}
    assert len(calls) == 2 and events[-1]["cache_hit"]
    assert "TEST_PRIVATE" not in json.dumps(events)
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", "https://api.tavily.com/search", payload={"query": "different"})
    assert exc.value.code == "provider_budget_exceeded"


def test_registry_shares_request_budget_across_sec_and_search():
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"0": {"cik_str": 320193, "ticker": "TEST", "title": "TEST DOUBLE"}})
    r = build_provider_registry(SimpleNamespace(sec_user_agent=CONTACT, search_api_key="TEST KEY", provider_max_requests=1))
    for provider in (r.sec, r.search):
        provider.http.transport = httpx.MockTransport(handle)
        provider.http.min_interval = 0
    assert r.resolve_entities("TEST")["results"]
    with pytest.raises(ProviderError) as exc:
        r.search_web("TEST")
    assert exc.value.code == "provider_budget_exceeded" and len(calls) == 1


@pytest.mark.parametrize("url", ["http://api.tavily.com/search", "https://127.0.0.1/search", "https://api.tavily.com.evil.org/search", "https://fake-user:fake-password@api.tavily.com/search", "https://api.tavily.com:8000/search", "https://api.tavily.com:invalid/search"])
def test_http_rejects_nonfixed_provider_hosts(url):
    http = ProviderHTTP("tavily", transport=httpx.MockTransport(lambda request: pytest.fail("network forbidden")))
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", url)
    assert exc.value.code == "unsafe_provider_url"


@pytest.mark.parametrize("response,code", [(httpx.Response(302, headers={"location": "http://127.0.0.1"}), "provider_redirect"),
                                        (httpx.Response(200, content=b"x" * 21), "response_too_large"),
                                        (httpx.Response(200, content=b"not json"), "invalid_response"),
                                        (httpx.Response(401, json={"error": "PRIVATE CONTENT"}), "unauthorized")])
def test_http_rejects_redirect_size_invalid_payload_and_unauthorized_without_echo(response, code):
    http = ProviderHTTP("tavily", max_bytes=20, transport=httpx.MockTransport(lambda request: response))
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", "https://api.tavily.com/search")
    assert exc.value.code == code and "PRIVATE CONTENT" not in str(exc.value)


def test_deadline_checked_before_request_and_after_response():
    http = ProviderHTTP("tavily", deadline=time.monotonic() - 1,
                        transport=httpx.MockTransport(lambda request: pytest.fail("expired network")))
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", "https://api.tavily.com/search")
    assert exc.value.code == "deadline_exceeded"
    def delayed(request):
        http.deadline = time.monotonic() - 1
        return httpx.Response(200, json={"ok": True})
    http.deadline = time.monotonic() + 20
    http.transport = httpx.MockTransport(delayed)
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", "https://api.tavily.com/search")
    assert exc.value.code == "deadline_exceeded" and not http._cache


def test_date_format_and_metric_validation_precede_network():
    r = registry(lambda request: pytest.fail("bad params must not make requests"))
    for arguments in [dict(cutoff_date="2026-W01-1"), dict(period_start="2025-01-01", period_end="2024-01-01")]:
        with pytest.raises(ProviderError) as exc:
            r.get_financial_metrics(ENTITY, ["assets"], **arguments)
        assert exc.value.code == "invalid_params"
    with pytest.raises(ProviderError) as exc:
        r.get_financial_metrics(ENTITY, ["invented_metric"])
    assert exc.value.code == "unsupported_metric"


def test_malformed_companyfacts_is_classified():
    with pytest.raises(ProviderError) as exc:
        registry(lambda request: httpx.Response(200, json={"facts": []})).get_financial_metrics(ENTITY, ["assets"])
    assert exc.value.code == "invalid_response"


def test_nonfinite_provider_json_is_rejected_before_records_or_events():
    http = ProviderHTTP("tavily", transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b'{"usage":{"credits":NaN}}')))
    with pytest.raises(ProviderError) as exc:
        http.request_json("POST", "https://api.tavily.com/search")
    assert exc.value.code == "invalid_response"


def test_total_revenue_is_not_replaced_by_newer_customer_contract_component():
    # Mirrors the observed BRK case, still a clearly labeled test double.
    data = payload("Revenues", [fact(371433000000)])
    data["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [fact(249714000000, filed="2025-03-01")]}}
    row = registry(lambda request: httpx.Response(200, json=data)).get_financial_metrics(ENTITY, ["revenue"], cutoff_date="2025-04-01")["records"][0]
    assert row["value"] == '371433000000' and row["metric_scope"] == "total_revenue"
    assert row["alternative_concepts"][0]["value"] == '249714000000'


DOCUMENT_URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/test-20241231.htm"


@pytest.mark.parametrize("url", [
    "https://www.sec.gov/files/test.htm", "https://data.sec.gov/Archives/edgar/data/320193/000032019325000079/test.htm",
    "http://www.sec.gov/Archives/edgar/data/320193/000032019325000079/test.htm",
    DOCUMENT_URL + "?x=1", DOCUMENT_URL + "#section", DOCUMENT_URL + "?",
    DOCUMENT_URL.replace("www.sec.gov", "www.sec.gov:443"),
    DOCUMENT_URL.replace("www.sec.gov", "user@www.sec.gov"),
    DOCUMENT_URL.replace("test-20241231.htm", "../test.htm"),
    DOCUMENT_URL.replace("test-20241231.htm", "%2e%2e%2ftest.htm"),
    DOCUMENT_URL.replace("000032019325000079", "123"),
    DOCUMENT_URL.replace("test-20241231.htm", "test.exe"),
])
def test_sec_document_fixed_archive_policy_rejects_arbitrary_routes(url):
    http = ProviderHTTP("sec_edgar", transport=httpx.MockTransport(lambda request: pytest.fail("unsafe document must never request")))
    with pytest.raises(ProviderError) as exc:
        http.request_document(url)
    assert exc.value.code == "unsafe_provider_url"


def test_document_interface_is_not_available_on_search_provider():
    http = ProviderHTTP("tavily", transport=httpx.MockTransport(lambda request: pytest.fail("wrong provider")))
    with pytest.raises(ProviderError) as exc:
        http.request_document(DOCUMENT_URL)
    assert exc.value.code == "unsafe_provider_url"


def test_sec_document_reuses_cache_budget_and_sanitized_audit():
    calls, events = [], []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, content=b"<html>TEST DOUBLE annual filing</html>", headers={"content-type": "text/html; charset=utf-8"})
    r = registry(handle, max_requests=1, on_event=events.append)
    document = r.fetch_filing(DOCUMENT_URL)
    assert document == {"url": DOCUMENT_URL, "content_type": "text/html", "body": b"<html>TEST DOUBLE annual filing</html>"}
    assert r.fetch_filing(DOCUMENT_URL) == document and len(calls) == 1
    assert events[-1]["cache_hit"]
    assert "engineering@" not in json.dumps(events) and "TEST DOUBLE annual filing" not in json.dumps(events)
    assert r.sec.http.request_count == 1
    with pytest.raises(ProviderError) as exc:
        r.fetch_filing(DOCUMENT_URL.replace("test-20241231.htm", "other.htm"))
    assert exc.value.code == "provider_budget_exceeded"


@pytest.mark.parametrize("response,code", [
    (httpx.Response(302, headers={"location": "https://www.sec.gov/files/test.htm"}), "provider_redirect"),
    (httpx.Response(200, content=b"x" * 21, headers={"content-type": "text/plain"}), "response_too_large"),
    (httpx.Response(200, content=b"{\"x\":1}", headers={"content-type": "application/json"}), "unsupported_content_type"),
])
def test_document_redirect_size_and_mime_are_rejected(response, code):
    http = ProviderHTTP("sec_edgar", retries=0, min_interval=0, max_bytes=20,
                        transport=httpx.MockTransport(lambda request: response))
    with pytest.raises(ProviderError) as exc:
        http.request_document(DOCUMENT_URL)
    assert exc.value.code == code


def test_document_stream_rechecks_deadline_before_admitting_body():
    http = ProviderHTTP("sec_edgar", min_interval=0, deadline=time.monotonic() + 5)
    def handle(request):
        http.deadline = time.monotonic() - 1
        return httpx.Response(200, content=b"TEST DOUBLE", headers={"content-type": "text/plain"})
    http.transport = httpx.MockTransport(handle)
    with pytest.raises(ProviderError) as exc:
        http.request_document(DOCUMENT_URL)
    assert exc.value.code == "deadline_exceeded" and not http._cache
