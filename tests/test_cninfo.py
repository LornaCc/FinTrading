"""Already discovered CNinfo PDF download guards; all HTTP requests are doubles."""
from types import SimpleNamespace

import httpx
import pytest

from app.providers import build_provider_registry, ProviderError
from app.providers.cninfo import CNInfoProvider
from app.providers.http import ProviderHTTP

URL = "https://static.cninfo.com.cn/finalpage/2025-03-26/1222885619.PDF"


@pytest.mark.parametrize("url", [URL + "?x=1", URL + "#page=1", URL.replace("https:", "http:"),
    URL.replace("static.cninfo.com.cn", "evil.cninfo.com.cn"), URL.replace("static.cninfo.com.cn", "static.cninfo.com.cn:443"),
    URL.replace("static.cninfo.com.cn", "user@static.cninfo.com.cn"), URL.replace("2025-03-26", "2025-02-31"),
    URL.replace("1222885619.PDF", "../private.PDF"), URL.replace("1222885619.PDF", "%31.PDF"),
    URL.replace("1222885619.PDF", "report.PDF"), URL.replace("finalpage", "private")])
def test_cninfo_rejects_any_unapproved_pdf_route(url):
    provider = CNInfoProvider(ProviderHTTP("cninfo", transport=httpx.MockTransport(lambda request: pytest.fail("unsafe request"))))
    with pytest.raises(ProviderError) as exc:
        provider.fetch_filing(url)
    assert exc.value.code == "unsafe_provider_url"


def test_document_only_adapter_does_not_claim_search_or_make_research_available():
    r = build_provider_registry(SimpleNamespace())
    assert not any(cap["available"] for cap in r.capabilities())
    assert not r.has_capability("search_filings")


def test_cninfo_registry_route_and_shared_budget():
    r = build_provider_registry(SimpleNamespace(provider_max_requests=1))
    r.cninfo.http.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"%PDF-1.4 TEST DOUBLE", headers={"content-type": "application/pdf"}))
    d = r.fetch_filing(URL)
    assert d["url"] == URL and d["body"].startswith(b"%PDF-")
    assert r.sec.http.request_budget is r.cninfo.http.request_budget
    assert r.fetch_filing(URL) == d
    with pytest.raises(ProviderError) as exc:
        r.fetch_filing(URL.replace("1222885619", "1222885620"))
    assert exc.value.code == "provider_budget_exceeded"


@pytest.mark.parametrize("response,code", [
    (httpx.Response(302, headers={"location": "http://127.0.0.1"}), "provider_redirect"),
    (httpx.Response(200, content=b"%PDF-" + b"x" * 30, headers={"content-type": "application/pdf"}), "response_too_large"),
    (httpx.Response(200, content=b"<html>error</html>", headers={"content-type": "text/html"}), "unsupported_content_type"),
    (httpx.Response(200, content=b"not PDF", headers={"content-type": "application/pdf"}), "invalid_response")])
def test_cninfo_rejects_redirect_size_mime_and_bad_header(response, code):
    provider = CNInfoProvider(ProviderHTTP("cninfo", max_bytes=25, retries=0, transport=httpx.MockTransport(lambda request: response)))
    with pytest.raises(ProviderError) as exc:
        provider.fetch_filing(URL)
    assert exc.value.code == code
