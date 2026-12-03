"""Bounded, cached HTTP requests to fixed provider hosts only; redirects are rejected."""
import copy
import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from urllib.parse import urlsplit

import httpx

from .base import ProviderError

_SEC_LOCK = threading.Lock()
_SEC_LAST_REQUEST = 0.0
_FIXED_HOSTS = {
    "sec_edgar": frozenset({"www.sec.gov", "data.sec.gov"}),
    "tavily": frozenset({"api.tavily.com"}),
    "cninfo": frozenset({"static.cninfo.com.cn"}),
    "sse": frozenset({"static.sse.com.cn"}),
}


def _reject_json_constant(value):
    raise ValueError("non-finite JSON value")


class RequestBudget:
    """Shared across all adapters in one job, including retries."""
    def __init__(self, maximum: int):
        self.maximum = max(0, int(maximum))
        self.used = 0
        self._lock = threading.Lock()

    def consume(self):
        with self._lock:
            if self.used >= self.maximum:
                raise ProviderError("provider_budget_exceeded", "供应商请求次数已达任务预算")
            self.used += 1


class ProviderHTTP:
    def __init__(self, provider: str, *, timeout: float = 20,
                 retries: int = 2, max_requests: int = 30,
                 max_bytes: int = 10 * 1024 * 1024, cache_ttl: float = 300,
                 deadline: float | None = None, on_event=None,
                 transport=None, min_interval: float = 0.2, request_budget=None, proxy=None):
        if provider not in _FIXED_HOSTS:
            raise ValueError("provider must have a fixed host policy")
        self.provider = provider
        self.timeout = max(0.05, float(timeout))
        self.retries = min(3, max(0, int(retries)))
        self.max_requests = max(0, int(max_requests))
        self.max_bytes = max(1, int(max_bytes))
        self.cache_ttl = max(0, float(cache_ttl))
        self.deadline = deadline
        self.on_event = on_event
        self.transport = transport
        self.proxy = proxy
        self.min_interval = max(0, min_interval) if provider == "sec_edgar" else 0
        self.request_count = 0
        self.request_budget = request_budget or RequestBudget(self.max_requests)
        self._cache = OrderedDict()
        self._cache_size = 0

    def remaining(self) -> float:
        if self.deadline is None:
            return self.timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("deadline_exceeded", "数据查询超过任务总时限")
        return min(self.timeout, remaining)

    def _event(self, **fields):
        if self.on_event:
            # Do not swallow task cancellation propagated by the callback.
            self.on_event({"provider": self.provider, **fields})

    def _pause(self, seconds: float):
        if seconds <= 0:
            return
        if self.deadline is not None and time.monotonic() + seconds >= self.deadline:
            raise ProviderError("deadline_exceeded", "数据查询剩余时限不足")
        time.sleep(seconds)
        self.remaining()

    def _rate_limit(self):
        global _SEC_LAST_REQUEST
        if not self.min_interval:
            return
        # A process-wide limiter protects SEC's fair-access limit across jobs.
        with _SEC_LOCK:
            self._pause(max(0, self.min_interval - (time.monotonic() - _SEC_LAST_REQUEST)))
            _SEC_LAST_REQUEST = time.monotonic()

    def request_json(self, method: str, url: str, *, headers=None, payload=None) -> dict:
        return self._request(method, url, headers=headers, payload=payload, response_kind="json")

    def request_document(self, url: str, headers=None) -> dict:
        """Only registered SEC archives or official CNinfo/SSE PDFs.

        This method is an internal provider operation, never an arbitrary URL tool.
        The caller must additionally require a URL returned by actual discovery.
        """
        valid = False
        if isinstance(url, str):
            if self.provider == "sec_edgar":
                valid = bool(re.fullmatch(
                    r"https://www\.sec\.gov/Archives/edgar/data/[1-9]\d{0,9}/\d{18}/"
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}\.(?i:htm|html|txt|pdf)", url))
            elif self.provider == "cninfo":
                match = re.fullmatch(r"https://static\.cninfo\.com\.cn/finalpage/(\d{4}-\d{2}-\d{2})/\d{1,20}\.(?i:pdf)", url)
                if match:
                    from datetime import date
                    try:
                        date.fromisoformat(match.group(1))
                        valid = True
                    except ValueError:
                        pass
            elif self.provider == "sse":
                match = re.fullmatch(
                    r"https://static\.sse\.com\.cn/disclosure/listedinfo/announcement/c/new/"
                    r"([0-9]{4}-[0-9]{2}-[0-9]{2})/[0-9]{6}_([0-9]{8})_"
                    r"[A-Za-z0-9_-]{1,128}\.(?i:pdf)", url)
                if match:
                    from datetime import date
                    try:
                        directory_date = date.fromisoformat(match.group(1))
                        filename_date = match.group(2)
                        file_date = date.fromisoformat(
                            f"{filename_date[:4]}-{filename_date[4:6]}-{filename_date[6:]}")
                        valid = directory_date == file_date
                    except ValueError:
                        pass
        if not valid:
            raise ProviderError("unsafe_provider_url", "原文获取仅支持已发现的 SEC 档案或巨潮、上交所固定 PDF 路径")
        return self._request("GET", url, headers=headers, response_kind="document")

    def _request(self, method: str, url: str, *, headers=None, payload=None,
                 response_kind: str) -> dict:
        try:
            parsed = urlsplit(url)
            valid_url = (parsed.scheme == "https" and parsed.hostname in _FIXED_HOSTS[self.provider]
                         and not parsed.username and not parsed.password and parsed.port in (None, 443)
                         and not parsed.query and not parsed.fragment)
        except (TypeError, ValueError):
            valid_url = False
        if not valid_url:
            raise ProviderError("unsafe_provider_url", "供应商请求地址不符合固定 HTTPS 域名策略")
        self.remaining()
        # Credentials are excluded: cache is local to one provider instance/key.
        key = hashlib.sha256((response_kind + method + url + json.dumps(payload, sort_keys=True)).encode()).hexdigest()
        entry = self._cache.get(key)
        call_id = "P" + uuid.uuid4().hex
        if entry and time.monotonic() - entry[0] < self.cache_ttl:
            self._cache.move_to_end(key)
            self._event(call_id=call_id, url=url, attempt=0, status="succeeded",
                        elapsed_ms=0, cache_hit=True, response_bytes=entry[2])
            return copy.deepcopy(entry[1])
        for attempt in range(1, self.retries + 2):
            self.remaining()
            if self.request_count >= self.max_requests:
                raise ProviderError("provider_budget_exceeded", "供应商请求次数已达任务预算")
            self._rate_limit()
            self.request_budget.consume()
            self.request_count += 1
            started = time.monotonic()
            self._event(call_id=call_id, url=url, attempt=attempt, status="started", cache_hit=False)
            retry_after = 0
            try:
                with httpx.Client(timeout=self.remaining(), follow_redirects=False,
                                  trust_env=False, transport=self.transport,
                                  proxy=self.proxy if self.transport is None else None) as client:
                    with client.stream(method, url, headers=headers, json=payload) as response:
                        status = response.status_code
                        if 300 <= status < 400:
                            raise ProviderError("provider_redirect", "供应商 API 返回重定向，已拒绝")
                        if status >= 400:
                            retryable = status in (408, 429, 500, 502, 503, 504)
                            code = "rate_limited" if status == 429 else (
                                "unauthorized" if status in (401, 403) else "provider_http_error")
                            try:
                                retry_after = min(5, max(0, float(response.headers.get("retry-after", 0))))
                            except ValueError:
                                retry_after = 0
                            raise ProviderError(code, f"供应商 API 返回 HTTP {status}", retryable)
                        size = response.headers.get("content-length", "")
                        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if response_kind == "document" and content_type not in {
                                "text/html", "application/xhtml+xml", "text/plain",
                                "application/pdf", "application/x-pdf"}:
                            raise ProviderError("unsupported_content_type", "SEC 原文响应不属于 HTML、文本或 PDF")
                        if size.isdigit() and int(size) > self.max_bytes:
                            raise ProviderError("response_too_large", "供应商响应超过字节预算")
                        body = bytearray()
                        for chunk in response.iter_bytes(chunk_size=65536):
                            self.remaining()
                            if len(body) + len(chunk) > self.max_bytes:
                                raise ProviderError("response_too_large", "供应商响应超过字节预算")
                            body.extend(chunk)
                        self.remaining()
                if response_kind == "document":
                    data = {"url": url, "content_type": content_type, "body": bytes(body)}
                else:
                    try:
                        # SEC companyfacts monetary decimals must retain their
                        # original JSON spelling. Search scores/usage stay on the
                        # existing non-financial provider contract.
                        options = {'parse_float': str} if self.provider == 'sec_edgar' else {}
                        data = json.loads(body, parse_constant=_reject_json_constant, **options)
                    except (ValueError, UnicodeDecodeError):
                        raise ProviderError("invalid_response", "供应商未返回有效 JSON") from None
                    if not isinstance(data, dict):
                        raise ProviderError("invalid_response", "供应商 JSON 根节点应为对象")
                digest = hashlib.sha256(body).hexdigest()
                usage = data.get("usage")
                # Only explicitly recognized numeric counters may enter telemetry.
                usage = {"credits": usage["credits"]} if (
                    isinstance(usage, dict) and isinstance(usage.get("credits"), (int, float))
                    and not isinstance(usage.get("credits"), bool)
                    and math.isfinite(usage["credits"]) and usage["credits"] >= 0) else None
                self._event(call_id=call_id, url=url, attempt=attempt, status="succeeded",
                            elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                            cache_hit=False, response_bytes=len(body), response_hash=digest,
                            usage=usage, cost=None)
                old = self._cache.pop(key, None)
                if old:
                    self._cache_size -= old[2]
                self._cache[key] = (time.monotonic(), copy.deepcopy(data), len(body))
                self._cache_size += len(body)
                while len(self._cache) > 64 or self._cache_size > self.max_bytes * 4:
                    _, evicted = self._cache.popitem(last=False)
                    self._cache_size -= evicted[2]
                return data
            except httpx.TimeoutException:
                error = ProviderError("provider_timeout", "供应商请求超时", True)
            except httpx.HTTPError:
                error = ProviderError("provider_network_error", "供应商网络请求失败", True)
            except ProviderError as exc:
                error = exc
            self._event(call_id=call_id, url=url, attempt=attempt, status="failed",
                        elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                        cache_hit=False, error_code=error.code, retryable=error.retryable)
            if not error.retryable or attempt > self.retries:
                raise error
            self._pause(max(retry_after, min(2, 0.25 * (2 ** (attempt - 1)))))
        raise AssertionError("unreachable")
