"""公开获取回归：流式限量、共用时限、逐跳 DNS、防止元数据去重丢失与 PDF 页码。"""
import io
import time

import httpx
import pytest
from pypdf import PdfReader, PdfWriter

from app.db import db_conn
from app.ingestion.ingest import IngestError, ingest_fetched_document, ingest_url
from app.ingestion.urlfetch import FetchedPage, UrlFetchError, fetch_public_page
from conftest import build_empty_pdf, build_pdf


class StreamResponse:
    def __init__(self, chunks=(), *, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {"content-type": "text/plain"}
        self.chunks = chunks
        self.consumed = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def iter_bytes(self, chunk_size):
        assert chunk_size <= 64 * 1024
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk


class StreamClient:
    def __init__(self, responses, *, on_request=None):
        self.responses = iter(responses)
        self.requests = []
        self.user_agents = []
        self.on_request = on_request

    def __call__(self, **kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def stream(self, method, url, **kwargs):
        assert method == "GET"
        self.requests.append((url, kwargs["timeout"]))
        self.user_agents.append(kwargs["headers"]["User-Agent"])
        if self.on_request:
            self.on_request()
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def fetch(client, **kwargs):
    return fetch_public_page("https://93.184.216.34/document", timeout=10,
                             max_bytes=100, client_factory=client, **kwargs)


def test_stream_oversize_stops_without_reading_remaining_body():
    response = StreamResponse([b"x" * 60, b"x" * 60, b"not read"])
    with pytest.raises(UrlFetchError, match="响应过大"):
        fetch(StreamClient([response]))
    assert response.consumed == 2
    assert response.closed


def test_content_length_limit_rejects_before_body_read():
    response = StreamResponse([b"not read"], headers={
        "content-type": "text/plain", "content-length": "101"})
    with pytest.raises(UrlFetchError, match="响应过大"):
        fetch(StreamClient([response]))
    assert response.consumed == 0


def test_redirects_share_deadline_and_shrink_request_timeout(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("app.ingestion.urlfetch.time.monotonic", lambda: now[0])
    first = StreamResponse(status=302, headers={"location": "https://1.1.1.1/final"})
    client = StreamClient([first, StreamResponse([b"body"])], on_request=lambda: now.__setitem__(0, now[0] + 1))
    page = fetch(client, deadline=103)
    assert page.final_url == "https://1.1.1.1/final"
    assert [timeout for _, timeout in client.requests] == [3, 2]


def test_redirect_deadline_stops_before_next_request(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("app.ingestion.urlfetch.time.monotonic", lambda: now[0])
    first = StreamResponse(status=302, headers={"location": "https://1.1.1.1/final"})
    client = StreamClient([first], on_request=lambda: now.__setitem__(0, 104))
    with pytest.raises(UrlFetchError, match="总时限"):
        fetch(client, deadline=103)
    assert len(client.requests) == 1


def test_expired_deadline_does_not_request():
    client = StreamClient([])
    with pytest.raises(UrlFetchError, match="总时限"):
        fetch(client, deadline=time.monotonic() - 1)
    assert client.requests == []


def test_each_redirect_checks_all_dns_addresses(monkeypatch):
    def resolve(host, port):
        if host == "first.example":
            return [(2, 1, 6, "", ("93.184.216.34", 0))]
        return [(2, 1, 6, "", ("1.1.1.1", 0)), (2, 1, 6, "", ("10.0.0.5", 0))]
    monkeypatch.setattr("app.ingestion.security.socket.getaddrinfo", resolve)
    client = StreamClient([StreamResponse(status=302, headers={"location": "https://second.example/private"})])
    with pytest.raises(UrlFetchError, match="非公网"):
        fetch_public_page("https://first.example/document", timeout=10,
                          max_bytes=100, client_factory=client)
    assert len(client.requests) == 1


def test_network_retry_is_limited_and_rechecks_dns(monkeypatch):
    checked = []
    monkeypatch.setattr("app.ingestion.urlfetch.ensure_public_host", lambda host: checked.append(host))
    monkeypatch.setattr("app.ingestion.urlfetch.time.sleep", lambda _: None)
    client = StreamClient([httpx.ConnectError("temporary"), StreamResponse([b"body"])])
    assert fetch(client, retries=20).text == "body"
    assert len(client.requests) == len(checked) == 2


def test_network_retry_never_bypasses_host_guard(monkeypatch):
    from app.ingestion.security import SecurityError
    checked = []
    def host_guard(host):
        checked.append(host)
        if len(checked) == 2:
            raise SecurityError("拒绝访问非公网地址")
    monkeypatch.setattr("app.ingestion.urlfetch.ensure_public_host", host_guard)
    monkeypatch.setattr("app.ingestion.urlfetch.time.sleep", lambda _: None)
    client = StreamClient([httpx.ConnectError("temporary")])
    with pytest.raises(UrlFetchError, match="非公网"):
        fetch(client)
    assert len(client.requests) == 1


def test_last_modified_never_becomes_publication_date():
    response = StreamResponse([b"<p>Report content</p>"], headers={
        "content-type": "text/html", "last-modified": "Wed, 14 Oct 2026 12:00:00 GMT"})
    assert fetch(StreamClient([response])).publish_date is None


def test_pdf_fetch_returns_binary_without_text_decode():
    data = build_pdf("Revenue 2024 100 million and operating earnings 20 million.")
    client = StreamClient([StreamResponse([data], headers={"content-type": "application/pdf"})])
    page = fetch_public_page("https://93.184.216.34/annual.pdf", timeout=10,
                             max_bytes=len(data), client_factory=client)
    assert page.raw_content == data
    assert page.text == ""
    assert page.publish_date is None


def test_public_pdf_ingestion_keeps_original_page_numbers(env, monkeypatch):
    writer = PdfWriter()
    writer.add_page(PdfReader(io.BytesIO(build_empty_pdf())).pages[0])
    writer.add_page(PdfReader(io.BytesIO(build_pdf(
        "Revenue 2024 100 million, net profit 20 million, operating cash flow 30 million."
    ))).pages[0])
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", lambda url, **kw: FetchedPage(
        url, "application/pdf", "", None, None, data))
    result = ingest_url(env.db_path, "https://public.example/annual.pdf", timeout=5, max_bytes=10000)
    with db_conn(env.db_path) as conn:
        chunks = conn.execute("SELECT page, text FROM chunks WHERE source_id=?", (result["source_id"],)).fetchall()
        source = conn.execute("SELECT size_bytes FROM sources WHERE id=?", (result["source_id"],)).fetchone()
    assert {chunk["page"] for chunk in chunks} == {2}
    assert "Revenue 2024" in chunks[0]["text"]
    assert source["size_bytes"] == len(data)


def test_scanned_public_pdf_returns_parse_error(env, monkeypatch):
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", lambda url, **kw: FetchedPage(
        url, "application/pdf", "", None, None, build_empty_pdf()))
    with pytest.raises(IngestError) as error:
        ingest_url(env.db_path, "https://public.example/scan.pdf", timeout=5, max_bytes=10000)
    assert error.value.code == "parse_failed"
    assert "扫描" in str(error.value)


def test_url_dedup_keeps_each_acquisition_metadata(env, monkeypatch):
    pages = iter([
        FetchedPage("https://first.example/annual", "text/html", "same report text", "First title", "2024-06-01"),
        FetchedPage("https://second.example/annual", "text/html", "same report text", "Second title", "2025-06-01"),
    ])
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", lambda url, **kw: next(pages))
    first = ingest_url(env.db_path, "https://first.example/annual", timeout=5, max_bytes=10000)
    second = ingest_url(env.db_path, "https://second.example/annual", timeout=5, max_bytes=10000)
    assert second["source_id"] == first["source_id"]
    assert second["deduplicated"]
    assert second["url"] == second["fetched_url"] == "https://second.example/annual"
    assert second["publish_date"] == "2025-06-01"
    assert second["name"] == "Second title"
    with db_conn(env.db_path) as conn:
        source = conn.execute("SELECT * FROM sources WHERE id=?", (first["source_id"],)).fetchone()
    assert source["url"] == "https://first.example/annual"
    assert source["publish_date"] == "2024-06-01"


def test_ingest_passes_task_deadline_to_fetch(env, monkeypatch):
    received = []
    deadline = time.monotonic() + 5
    def fake_fetch(url, **kwargs):
        received.append(kwargs["deadline"])
        return FetchedPage(url, "text/plain", "A public research document.", None, None)
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", fake_fetch)
    ingest_url(env.db_path, "https://public.example/document", timeout=5, max_bytes=10000, deadline=deadline)
    assert received == [deadline]


def test_sec_user_agent_is_selected_per_hop_and_never_leaks(monkeypatch):
    from app.ingestion.urlfetch import USER_AGENT
    monkeypatch.setattr("app.ingestion.urlfetch.ensure_public_host", lambda host: None)
    contact = "Test Agent qa@example.test"
    client = StreamClient([
        StreamResponse(status=302, headers={"location": "https://data.sec.gov/filing"}),
        StreamResponse(status=302, headers={"location": "https://public.example/redirect"}),
        StreamResponse(status=302, headers={"location": "https://www.sec.gov/filing"}),
        StreamResponse([b"filing text"]),
    ])
    fetch_public_page("https://www.sec.gov/start", timeout=10, max_bytes=100,
                      client_factory=client, sec_user_agent=contact)
    assert client.user_agents == [contact, contact, USER_AGENT, contact]


@pytest.mark.parametrize("host", ["sec.gov.evil.example", "www.sec.gov.evil.example", "other.sec.gov"])
def test_sec_user_agent_not_sent_to_similar_or_unlisted_hosts(monkeypatch, host):
    from app.ingestion.urlfetch import USER_AGENT
    monkeypatch.setattr("app.ingestion.urlfetch.ensure_public_host", lambda host: None)
    client = StreamClient([StreamResponse([b"body"])])
    fetch_public_page(f"https://{host}/document", timeout=10, max_bytes=100,
                      client_factory=client, sec_user_agent="Test Agent qa@example.test")
    assert client.user_agents == [USER_AGENT]


def test_ingest_forwards_optional_sec_contact(env, monkeypatch):
    received = []
    def fake_fetch(url, **kwargs):
        received.append(kwargs["sec_user_agent"])
        return FetchedPage(url, "text/plain", "Public SEC filing content.", None, None)
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", fake_fetch)
    ingest_url(env.db_path, "https://www.sec.gov/filing", timeout=5, max_bytes=10000,
               sec_user_agent="Test Agent qa@example.test")
    assert received == ["Test Agent qa@example.test"]


def test_prefetched_document_ingestion_has_no_network_side_effect(env, monkeypatch):
    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("预取材料摄取不应发起网络请求")
    monkeypatch.setattr("app.ingestion.ingest.fetch_public_page", forbidden_fetch)
    page = FetchedPage("https://www.sec.gov/Archives/edgar/data/1/report.htm", "text/html",
                       "Annual revenue 100 million and net income 20 million.", "Annual report", "2025-02-01")
    result = ingest_fetched_document(env.db_path, page, max_bytes=1000)
    assert result["status"] == "ready"
    assert result["url"] == page.final_url
    assert result["publish_date"] == "2025-02-01"
    with db_conn(env.db_path) as conn:
        chunk = conn.execute("SELECT text FROM chunks WHERE source_id=?", (result["source_id"],)).fetchone()
    assert "Annual revenue" in chunk["text"]


def test_prefetched_dedup_retains_each_url_metadata(env):
    first = ingest_fetched_document(env.db_path,
        FetchedPage("https://www.sec.gov/first.htm", "text/plain", "Annual financial statements.", "First", "2024-02-01"),
        max_bytes=1000)
    second = ingest_fetched_document(env.db_path,
        FetchedPage("https://www.sec.gov/second.htm", "text/plain", "Annual financial statements.", "Second", "2025-02-01"),
        max_bytes=1000)
    assert first["source_id"] == second["source_id"]
    assert second["deduplicated"]
    assert second["name"] == "Second"
    assert second["url"] == "https://www.sec.gov/second.htm"
    assert second["publish_date"] == "2025-02-01"


@pytest.mark.parametrize("page", [
    FetchedPage("https://www.sec.gov/large.htm", "text/plain", "x" * 101, None, None),
    FetchedPage("https://www.sec.gov/large.htm", "text/html", "small body", None, None, b"x" * 101),
])
def test_prefetched_ingestion_enforces_size_independently(env, page):
    with pytest.raises(IngestError) as error:
        ingest_fetched_document(env.db_path, page, max_bytes=100)
    assert error.value.code == "too_large"


def test_prefetched_pdf_preserves_pages_and_original_bytes(env):
    data = build_pdf("Annual revenue 100 million and operating income 20 million.")
    result = ingest_fetched_document(env.db_path,
        FetchedPage("https://www.sec.gov/annual.pdf", "application/pdf", "", None, "2025-02-01", data),
        max_bytes=len(data))
    with db_conn(env.db_path) as conn:
        chunk = conn.execute("SELECT page FROM chunks WHERE source_id=?", (result["source_id"],)).fetchone()
    assert chunk["page"] == 1
    assert result["publish_date"] == "2025-02-01"


def test_prefetched_empty_body_and_expired_deadline_are_rejected(env):
    with pytest.raises(IngestError, match="没有可提取"):
        ingest_fetched_document(env.db_path,
            FetchedPage("https://www.sec.gov/empty.htm", "text/html", "", None, None), max_bytes=100)
    with pytest.raises(IngestError, match="总时限"):
        ingest_fetched_document(env.db_path,
            FetchedPage("https://www.sec.gov/report.htm", "text/html", "body", None, None),
            max_bytes=100, deadline=time.monotonic() - 1)
