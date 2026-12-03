"""Bounded requests to fixed public market endpoints; no caller supplied URL."""
import copy
import hashlib
import json
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx

from ..providers import ProviderError
from ..providers.http import RequestBudget
from .catalog import US_SYMBOL


class MarketHTTP:
    def __init__(self, settings, deadline=None, on_event=None, transport=None, request_budget=None):
        self.deadline = deadline
        self.on_event = on_event
        self.transport = transport
        self.proxy = getattr(settings, "outbound_proxy_url", None)
        self.timeout = max(0.1, float(getattr(settings, "provider_timeout", 20)))
        self.retries = max(0, min(3, int(getattr(settings, "provider_retries", 2))))
        self.max_bytes = max(1, int(getattr(settings, "provider_max_bytes", 10 * 1024 * 1024)))
        self.budget = (request_budget if request_budget is not None
                       else RequestBudget(getattr(settings, "provider_max_requests", 30)))
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.cache_ttl = max(0, float(getattr(settings, "provider_cache_ttl", 300)))

    def remaining(self):
        if self.deadline is None:
            return self.timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("deadline_exceeded", "行情查询超过任务时限")
        return min(self.timeout, remaining)

    def event(self, **detail):
        if self.on_event:
            self.on_event({"provider": "domestic_public", **detail})

    def request(self, endpoint: str, *, query=None, code=None, exchange=None, asset_type=None, start=None, end=None):
        import re
        headers = {"User-Agent": "Mozilla/5.0 (compatible; FinancialAssistant/0.1)"}
        if endpoint == "suggest":
            if not isinstance(query, str) or not 1 <= len(query) <= 100:
                raise ProviderError("invalid_params", "检索词长度必须为 1-100")
            url = "https://searchapi.eastmoney.com/api/suggest/get?" + urlencode({"input": query, "type": "14", "count": "20"})
            ttl = min(300, self.cache_ttl)
        elif endpoint == "us_suggest":
            if not isinstance(query, str) or not 1 <= len(query) <= 100:
                raise ProviderError("invalid_params", "检索词长度必须为 1-100")
            url = "https://api.nasdaq.com/api/autocomplete/slookup/10?" + urlencode({"search": query})
            ttl = min(300, self.cache_ttl)
        elif endpoint == "quote":
            if exchange not in {"SH", "SZ", "BJ"} or not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
                raise ProviderError("invalid_params", "行情只接受已明确市场的六位国内代码")
            url = "https://qt.gtimg.cn/q=" + exchange.lower() + code
            ttl = min(30, self.cache_ttl)
        elif endpoint == "us_quote":
            if not isinstance(code, str) or not US_SYMBOL.fullmatch(code):
                raise ProviderError("invalid_params", "美股行情需要有效的挂牌代码")
            url = f"https://qt.gtimg.cn/q=us{code}"
            ttl = min(30, self.cache_ttl)
        elif endpoint == "nasdaq_quote":
            if not isinstance(code, str) or not US_SYMBOL.fullmatch(code) or asset_type not in ("stock", "etf"):
                raise ProviderError("invalid_params", "Nasdaq 行情需要有效代码和资产类型")
            asset = "stocks" if asset_type == "stock" else "etf"
            url = f"https://api.nasdaq.com/api/quote/{code}/info?assetclass={asset}"
            ttl = min(30, self.cache_ttl)
        elif endpoint == "fund_history":
            if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
                raise ProviderError("invalid_params", "基金只接受六位基金代码")
            url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
            ttl = min(300, self.cache_ttl)
        elif endpoint == "nav":
            if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
                raise ProviderError("invalid_params", "基金只接受六位基金代码")
            url = "https://api.fund.eastmoney.com/f10/lsjz?" + urlencode({"fundCode": code, "pageIndex": "1", "pageSize": "2"})
            headers["Referer"] = f"https://fundf10.eastmoney.com/jjjz_{code}.html"
            ttl = min(300, self.cache_ttl)
        elif endpoint == "eastmoney_quote":
            # CSI identifiers are not Shanghai listing codes. Board identifiers
            # belong to Eastmoney's classification, not an exchange industry feed.
            valid = (exchange == "EM" and isinstance(code, str) and re.fullmatch(r"BK\d{4}", code)
                     or exchange == "CSI" and isinstance(code, str) and re.fullmatch(r"(?:\d{6}|H\d{5})", code))
            if not valid:
                raise ProviderError("invalid_params", "板块或中证指数标识格式不正确")
            secid = ("90." if exchange == "EM" else "2.") + code
            url = "https://push2.eastmoney.com/api/qt/stock/get?" + urlencode({
                "secid": secid, "fields": "f43,f57,f58,f59,f86,f169,f170"})
            ttl = min(30, self.cache_ttl)
        elif endpoint == "index_history":
            if (exchange not in {"SH", "SZ"} or not isinstance(code, str) or not re.fullmatch(r"\d{6}", code)
                    or any(not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in (start, end))):
                raise ProviderError("invalid_params", "指数收盘数据需要明确的市场、代码和日期区间")
            url = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline?" + urlencode({
                "param": f"{exchange.lower()}{code},day,{start},{end},640",
            })
            ttl = min(300, self.cache_ttl)
        else:
            raise ProviderError("unsafe_provider_url", "不支持任意行情网址或自定义端点")
        self.remaining()
        call_id = "M" + uuid.uuid4().hex
        cached = self.cache.get(url)
        if cached and time.monotonic() - cached[0] < ttl:
            self.cache.move_to_end(url)
            self.event(call_id=call_id, url=url, attempt=0, status="succeeded", cache_hit=True,
                       response_bytes=len(cached[1]["body"]), elapsed_ms=0, cost=None)
            return {**copy.deepcopy(cached[1]), "cache_hit": True}
        for attempt in range(1, self.retries + 2):
            self.remaining()
            self.budget.consume()
            started = time.monotonic()
            self.event(call_id=call_id, url=url, attempt=attempt, status="started", cache_hit=False)
            try:
                with httpx.Client(trust_env=False, follow_redirects=False, timeout=self.remaining(),
                                  transport=self.transport,
                                  proxy=self.proxy if self.transport is None else None) as client:
                    with client.stream("GET", url, headers=headers) as response:
                        status = response.status_code
                        if 300 <= status < 400:
                            raise ProviderError("provider_redirect", "行情来源返回重定向，已拒绝")
                        if status >= 400:
                            retryable = status in {408, 429, 500, 502, 503, 504}
                            raise ProviderError("rate_limited" if status == 429 else "provider_http_error",
                                                f"行情来源返回 HTTP {status}", retryable)
                        length = response.headers.get("content-length", "")
                        if length.isdigit() and int(length) > self.max_bytes:
                            raise ProviderError("response_too_large", "行情响应超过字节预算")
                        body = bytearray()
                        for part in response.iter_bytes(chunk_size=65536):
                            self.remaining()
                            if len(body) + len(part) > self.max_bytes:
                                raise ProviderError("response_too_large", "行情响应超过字节预算")
                            body.extend(part)
                        self.remaining()
                        result = {"body": bytes(body), "url": url,
                                  "content_type": response.headers.get("content-type", ""),
                                  "fetched_at": datetime.now(timezone.utc).isoformat(), "cache_hit": False}
                self.event(call_id=call_id, url=url, attempt=attempt, status="succeeded", cache_hit=False,
                           response_bytes=len(body), response_hash=hashlib.sha256(body).hexdigest(),
                           elapsed_ms=round((time.monotonic() - started) * 1000, 1), cost=None)
                old = self.cache.pop(url, None)
                if old:
                    self.cache_bytes -= len(old[1]["body"])
                self.cache[url] = (time.monotonic(), result)
                self.cache_bytes += len(body)
                while len(self.cache) > 64 or self.cache_bytes > self.max_bytes * 4:
                    _, evicted = self.cache.popitem(last=False)
                    self.cache_bytes -= len(evicted[1]["body"])
                return copy.deepcopy(result)
            except httpx.TimeoutException:
                error = ProviderError("provider_timeout", "行情来源请求超时", True)
            except httpx.HTTPError:
                error = ProviderError("provider_network_error", "行情来源网络请求失败", True)
            except ProviderError as exc:
                error = exc
            self.event(call_id=call_id, url=url, attempt=attempt, status="failed", cache_hit=False,
                       elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                       error_code=error.code, retryable=error.retryable)
            if not error.retryable or attempt > self.retries:
                raise error
            delay = min(2, 0.25 * 2 ** (attempt - 1))
            if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                raise ProviderError("deadline_exceeded", "剩余时限不足以重试行情查询")
            time.sleep(delay)
        raise AssertionError("unreachable")
