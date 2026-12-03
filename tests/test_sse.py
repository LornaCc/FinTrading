"""Discovered SSE PDF download guards; all requests are isolated test doubles."""
from types import SimpleNamespace

import httpx
import pytest

from app.providers import build_provider_registry, ProviderError
from app.providers.http import ProviderHTTP
from app.providers.sse import SSEProvider

URL = "https://static.sse.com.cn/disclosure/listedinfo/announcement/c/new/2025-04-03/600519_20250403_TEST-double_1.pdf"


@pytest.mark.parametrize("url", [URL + "?x=1", URL + "#page=1", URL.replace("https:", "http:"),
    URL.replace("static.sse.com.cn", "evil.sse.com.cn"), URL.replace("static.sse.com.cn", "static.sse.com.cn:443"),
    URL.replace("static.sse.com.cn", "user@static.sse.com.cn"), URL.replace("2025-04-03", "2025-02-31"),
    URL.replace("20250403", "20250231"), URL.replace("20250403", "20250404"),
    URL.replace("600519_", "60051_"), URL.replace("TEST-double_1.pdf", "../private.pdf"),
    URL.replace("TEST-double_1.pdf", "%31.pdf"), URL.replace(".pdf", ".html"),
    URL.replace("announcement/c/new", "announcement/c/old")])
def test_sse_rejects_unapproved_pdf_routes_without_request(url):
    provider = SSEProvider(ProviderHTTP("sse", transport=httpx.MockTransport(lambda request: pytest.fail("unsafe request"))))
    with pytest.raises(ProviderError) as exc:
        provider.fetch_filing(url)
    assert exc.value.code == "unsafe_provider_url"


def test_sse_route_shares_limits_and_proxy_without_advertising_search():
    events, requests = [], []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=b"%PDF-1.4 TEST DOUBLE", headers={"content-type": "application/pdf"})
    registry = build_provider_registry(SimpleNamespace(provider_max_requests=1, outbound_proxy_url="http://127.0.0.1:7890"), on_event=events.append)
    registry.sse.http.transport = httpx.MockTransport(handle)
    assert registry.sse.http.request_budget is registry.sec.http.request_budget
    assert registry.sse.http.proxy == registry.sec.http.proxy
    assert not registry.has_capability("search_filings")
    document = registry.fetch_filing(URL)
    assert document["url"] == URL and document["body"].startswith(b"%PDF-")
    assert registry.fetch_filing(URL) == document and len(requests) == 1
    assert all(event["provider"] == "sse" for event in events)
    with pytest.raises(ProviderError) as exc:
        registry.fetch_filing(URL.replace("TEST-double_1", "TEST-double_2"))
    assert exc.value.code == "provider_budget_exceeded" and len(requests) == 1


@pytest.mark.parametrize("response,code", [
    (httpx.Response(302, headers={"location": "https://static.sse.com.cn/other.pdf"}), "provider_redirect"),
    (httpx.Response(200, content=b"%PDF-" + b"x" * 30, headers={"content-type": "application/pdf"}), "response_too_large"),
    (httpx.Response(200, content=b"<html>error</html>", headers={"content-type": "text/html"}), "unsupported_content_type"),
    (httpx.Response(200, content=b"not PDF", headers={"content-type": "application/pdf"}), "invalid_response")])
def test_sse_rejects_redirect_size_mime_and_invalid_pdf_header(response, code):
    provider = SSEProvider(ProviderHTTP("sse", max_bytes=25, retries=0, transport=httpx.MockTransport(lambda request: response)))
    with pytest.raises(ProviderError) as exc:
        provider.fetch_filing(URL)
    assert exc.value.code == code
