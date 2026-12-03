"""安全测试：文件名净化、SSRF 防护、URL 抓取限制。"""
import pytest

from app.ingestion.security import (SecurityError, ensure_public_host,
                                    safe_display_filename,
                                    validate_upload_filename)
from app.ingestion.urlfetch import UrlFetchError, fetch_public_page


class TestFilenames:
    def test_path_traversal_stripped(self):
        assert safe_display_filename("../../etc/passwd") == "passwd"
        assert safe_display_filename("..\\..\\windows\\system32\\config") == "config"
        assert safe_display_filename("/abs/path/报告.md") == "报告.md"

    def test_control_chars_removed(self):
        assert "\n" not in safe_display_filename("bad\nname\r\n.txt")

    def test_extension_gate(self):
        with pytest.raises(SecurityError):
            validate_upload_filename("shell.exe", {".txt", ".md", ".pdf"})
        with pytest.raises(SecurityError):
            validate_upload_filename("noext", {".txt"})
        assert validate_upload_filename("报告.PDF", {".pdf"}) == "报告.PDF"


class TestHostGuard:
    @pytest.mark.parametrize("host", [
        "127.0.0.1", "0.0.0.0", "10.1.2.3", "192.168.1.1", "172.16.5.5",
        "169.254.169.254", "169.254.0.1", "100.64.1.1", "224.0.0.1",
        "::1", "[::1]", "fe80::1", "fc00::5", "[::ffff:127.0.0.1]",
    ])
    def test_private_rejected(self, host):
        with pytest.raises(SecurityError):
            ensure_public_host(host)

    @pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "93.184.216.34"])
    def test_public_ip_allowed(self, host):
        ensure_public_host(host)

    def test_hostname_resolves_private(self, monkeypatch):
        monkeypatch.setattr(
            "app.ingestion.security.socket.getaddrinfo",
            lambda host, port: [(2, 1, 6, "", ("10.0.0.7", 0))])
        with pytest.raises(SecurityError):
            ensure_public_host("internal.corp")

    def test_hostname_resolves_public(self, monkeypatch):
        monkeypatch.setattr(
            "app.ingestion.security.socket.getaddrinfo",
            lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
        ensure_public_host("example.com")

    def test_unresolvable(self, monkeypatch):
        import socket
        def boom(host, port):
            raise socket.gaierror("no such host")
        monkeypatch.setattr("app.ingestion.security.socket.getaddrinfo", boom)
        with pytest.raises(SecurityError):
            ensure_public_host("nonexistent.invalid")


class _FakeResp:
    def __init__(self, status_code=200, headers=None, content=b""):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content


class _FakeClient:
    """按顺序弹出响应的假 httpx.Client（测试注入用）。"""

    def __init__(self, responses, requests):
        self._responses = list(responses)
        self.requests = requests

    def __call__(self, **kwargs):
        self.kwargs = kwargs
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, headers=None):
        self.requests.append(url)
        return self._responses.pop(0)


def _fetch(url, responses, requests, **kw):
    factory = _FakeClient(responses, requests)
    return fetch_public_page(url, timeout=5, max_bytes=1024 * 100,
                             client_factory=factory, **kw)


PUBLIC_HTML = (
    b"<html><head><title>Test Page</title>"
    b"<meta property='article:published_time' content='2024-06-01T08:00:00Z'></head>"
    b"<body><p>2024 niangen ailai</p></body></html>"
)


class TestUrlFetch:
    def test_normal_page(self):
        reqs = []
        page = _fetch("http://93.184.216.34/a",
                      [_FakeResp(200, {"content-type": "text/html; charset=utf-8"}, PUBLIC_HTML)],
                      reqs)
        assert page.title == "Test Page"
        assert page.publish_date == "2024-06-01"  # 可确认日期才记录
        assert "gen" in page.text

    def test_scheme_rejected(self):
        with pytest.raises(UrlFetchError):
            _fetch("ftp://93.184.216.34/a", [], [])

    def test_private_url_rejected(self):
        with pytest.raises(UrlFetchError):
            _fetch("http://127.0.0.1/x", [], [])
        with pytest.raises(UrlFetchError):
            _fetch("http://169.254.169.254/latest/meta-data", [], [])

    def test_redirect_to_private_rejected(self):
        reqs = []
        with pytest.raises(UrlFetchError):
            _fetch("http://93.184.216.34/a",
                   [_FakeResp(302, {"location": "http://10.0.0.5/secret"}, b"")], reqs)
        assert len(reqs) == 1  # 第二跳未发起

    def test_redirect_chain_public_ok(self):
        reqs = []
        page = _fetch("http://93.184.216.34/a",
                      [_FakeResp(301, {"location": "http://1.1.1.1/b"}, b""),
                       _FakeResp(200, {"content-type": "text/plain"}, b"hello world")],
                      reqs)
        assert page.final_url == "http://1.1.1.1/b" and page.text == "hello world"

    def test_redirect_loop(self):
        reqs = []
        with pytest.raises(UrlFetchError):
            _fetch("http://93.184.216.34/a",
                   [_FakeResp(302, {"location": "http://93.184.216.34/a"}, b"")] * 8, reqs)

    def test_oversize_rejected(self):
        reqs = []
        with pytest.raises(UrlFetchError):
            _fetch("http://93.184.216.34/a",
                   [_FakeResp(200, {"content-type": "text/plain"}, b"x" * 200000)], reqs)

    def test_content_type_rejected(self):
        reqs = []
        with pytest.raises(UrlFetchError):
            _fetch("http://93.184.216.34/a",
                   [_FakeResp(200, {"content-type": "application/pdf"}, b"pdf")], reqs)

    def test_http_error(self):
        reqs = []
        with pytest.raises(UrlFetchError):
            _fetch("http://93.184.216.34/a", [_FakeResp(500, {}, b"err")], reqs)
