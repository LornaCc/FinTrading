"""公开材料获取：每一跳校验公网主机，流式限量读取，整个获取共用 deadline。"""
from contextlib import contextmanager
from dataclasses import dataclass
import time
from urllib.parse import urljoin, urlparse

import httpx

from .html import extract_publish_date, html_to_text
from .security import ALLOWED_URL_CONTENT_TYPES, SecurityError, ensure_public_host

MAX_REDIRECTS = 5
USER_AGENT = "research-agent-mvp/0.2 (study tool; local only)"


class UrlFetchError(Exception):
    pass


@dataclass
class FetchedPage:
    final_url: str
    content_type: str
    text: str
    title: str | None
    publish_date: str | None
    raw_content: bytes = b""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UrlFetchError("公开材料获取已超过总时限")
    return remaining


@contextmanager
def _response(client, url: str, timeout: float, user_agent: str):
    # 正式 httpx 路径始终流式读取；保留原有只实现 get 的测试替身兼容性。
    if hasattr(client, "stream"):
        with client.stream("GET", url, headers={"User-Agent": user_agent},
                           timeout=timeout) as response:
            yield response
    else:
        yield client.get(url, headers={"User-Agent": user_agent})


def _read_body(response, *, max_bytes: int, deadline: float) -> bytes:
    content_length = response.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > max_bytes:
        raise UrlFetchError(f"响应过大（>{max_bytes // 1024}KB），已拒绝")
    parts: list[bytes] = []
    total = 0
    iterator = (response.iter_bytes(chunk_size=64 * 1024)
                if hasattr(response, "iter_bytes") else [response.content])
    for part in iterator:
        _remaining(deadline)
        total += len(part)
        if total > max_bytes:
            raise UrlFetchError(f"响应过大（>{max_bytes // 1024}KB），已拒绝")
        parts.append(part)
    _remaining(deadline)
    return b"".join(parts)


def fetch_public_page(url: str, *, timeout: float, max_bytes: int,
                      client_factory=httpx.Client, deadline: float | None = None,
                      retries: int = 1, sec_user_agent: str | None = None) -> FetchedPage:
    """读取 HTML、文本或文本型 PDF；deadline 使用 time.monotonic() 绝对值。

    timeout 是本次获取的总预算，重定向与最多一次网络重试共享预算；连接与
    每次读取也受剩余预算约束。HTTP 错误直接返回，由调用层决定是否再次获取。
    """
    current = url.strip()
    if not current:
        raise UrlFetchError("URL 为空")
    if timeout <= 0 or max_bytes <= 0:
        raise UrlFetchError("获取时限和大小限制必须大于零")
    local_deadline = time.monotonic() + timeout
    deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
    seen_urls: set[str] = set()
    try:
        _remaining(deadline)
        with client_factory(follow_redirects=False, timeout=timeout,
                            trust_env=False) as client:
            for _hop in range(MAX_REDIRECTS + 1):
                _remaining(deadline)
                parsed = urlparse(current)
                if parsed.scheme not in ("http", "https"):
                    raise UrlFetchError(f"仅支持 http/https，收到：{parsed.scheme or '空'}")
                if not parsed.hostname:
                    raise UrlFetchError("URL 缺少主机名")
                if parsed.username is not None or parsed.password is not None:
                    raise UrlFetchError("公开材料 URL 不允许包含登录凭据")
                if current in seen_urls:
                    raise UrlFetchError("检测到重定向循环")
                seen_urls.add(current)
                for attempt in range(max(0, min(retries, 1)) + 1):
                    # 重新校验每次请求的全部 DNS 解析结果，包括重试和重定向。
                    _remaining(deadline)
                    ensure_public_host(parsed.hostname)
                    request_timeout = min(timeout, _remaining(deadline))
                    user_agent = (sec_user_agent if sec_user_agent and parsed.hostname.lower()
                                  in {"www.sec.gov", "data.sec.gov"} else USER_AGENT)
                    try:
                        with _response(client, current, request_timeout, user_agent) as response:
                            _remaining(deadline)
                            if response.status_code in (301, 302, 303, 307, 308):
                                location = response.headers.get("location")
                                if not location:
                                    raise UrlFetchError("重定向缺少 Location 头")
                                current = urljoin(current, location)
                                break
                            if response.status_code >= 400:
                                raise UrlFetchError(f"目标返回 HTTP {response.status_code}")
                            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                            if content_type not in ALLOWED_URL_CONTENT_TYPES:
                                raise UrlFetchError(f"不支持的内容类型：{content_type or '未知'}")
                            body = _read_body(response, max_bytes=max_bytes, deadline=deadline)
                            if content_type in {"application/pdf", "application/x-pdf"}:
                                if not body.lstrip().startswith(b"%PDF-"):
                                    raise UrlFetchError("PDF 响应缺少有效 PDF 文件头")
                                # PDF 日期由来源提供的出版元数据确定，不使用文件修改时间。
                                return FetchedPage(current, content_type, "", None, None, body)
                            if content_type in {"text/html", "application/xhtml+xml"}:
                                text, title = html_to_text(body)
                                publish_date = extract_publish_date(body.decode("utf-8", errors="replace"))
                            else:
                                text = body.decode("utf-8", errors="replace")
                                title = None
                                publish_date = None
                            _remaining(deadline)
                            if not text.strip():
                                raise UrlFetchError("页面没有可提取的文本")
                            return FetchedPage(current, content_type, text, title, publish_date, body)
                    except httpx.TransportError as error:
                        if attempt >= max(0, min(retries, 1)):
                            raise UrlFetchError(f"请求失败：{type(error).__name__}: {error}") from error
                        # 小幅退避也计入共享时限；不在一个工具内部重复长时间等待。
                        delay = 0.1
                        if _remaining(deadline) <= delay:
                            raise UrlFetchError("公开材料获取剩余时限不足以重试") from error
                        time.sleep(delay)
            raise UrlFetchError(f"重定向次数超过 {MAX_REDIRECTS}")
    except SecurityError as error:
        raise UrlFetchError(str(error)) from error
    except httpx.HTTPError as error:
        raise UrlFetchError(f"请求失败：{type(error).__name__}: {error}") from error
