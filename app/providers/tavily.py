"""Optional real Tavily API. Search snippets are discovery leads, never final evidence.

Official protocol: https://docs.tavily.com/documentation/api-reference/endpoint/search
"""
import re
import math
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .base import Capability, ProviderError, valid_date, valid_limit
from .http import ProviderHTTP

TAVILY_URL = "https://api.tavily.com/search"
CN_FILING_DOMAINS = ("sse.com.cn", "szse.cn", "cninfo.com.cn")


def _published_date(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(value).date().isoformat()
        except (ValueError, TypeError):
            return None


def _domains(values: list[str] | None) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 10:
        raise ProviderError("invalid_params", "domains 必须为最多 10 个公开域名组成的列表")
    result = []
    for value in values:
        if (not isinstance(value, str) or len(value) > 253
                or not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}", value)
                or value.lower().endswith((".local", ".internal", ".localhost", ".test", ".invalid"))):
            raise ProviderError("invalid_params", "domains 只接受公开域名，不接受 URL、IP 或内网域名")
        result.append(value.lower())
    return list(dict.fromkeys(result))


class TavilyProvider:
    def __init__(self, api_key: str, http: ProviderHTTP, selected_provider: str = "tavily"):
        self._api_key = api_key
        self.http = http
        self.available = selected_provider == "tavily" and bool(api_key.strip())
        self._selected_provider = selected_provider

    def capability(self) -> Capability:
        reason = "已配置 Tavily 搜索凭据；搜索摘要仅用于发现原文"
        if not self.available:
            reason = ("请配置 SEARCH_API_KEY（Tavily）" if self._selected_provider == "tavily"
                      else "SEARCH_PROVIDER 暂只支持 tavily")
        return Capability("tavily", self.available, reason, ("global",),
                          ("search_web", "search_news", "search_filings"),
                          {"max_results": 20, "filing_domains": list(CN_FILING_DOMAINS),
                           "authentication": "api_key", "cost": "unknown until provider usage/price is known",
                           "date_unknown": "not eligible as dated evidence without verification"})

    def _search(self, query: str, limit: int, domains: list[str] | None,
                cutoff_date: str | None, topic: str) -> dict:
        if not self.available:
            raise ProviderError("provider_unavailable", "Tavily 搜索尚未配置")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ProviderError("invalid_params", "query 必须为 1-500 字符的字符串")
        limit = valid_limit(limit)
        cutoff = valid_date(cutoff_date, "cutoff_date")
        domains = _domains(domains)
        payload = {"query": query.strip(), "max_results": limit,
                   "topic": topic, "search_depth": "basic", "include_answer": False,
                   "include_raw_content": False, "include_usage": True,
                   "include_published_date": True, "auto_parameters": False}
        if domains:
            payload["include_domains"] = domains
            payload["include_domains_mode"] = "restrict"
        if cutoff:
            payload["end_date"] = cutoff
            payload["filter_by_published_date"] = True
        data = self.http.request_json("POST", TAVILY_URL,
                                      headers={"Authorization": "Bearer " + self._api_key}, payload=payload)
        raw_results = data.get("results")
        if not isinstance(raw_results, list):
            raise ProviderError("invalid_response", "Tavily 响应缺少 results 列表")
        results = []
        seen = set()
        for raw in raw_results:
            if not isinstance(raw, dict) or not isinstance(raw.get("url"), str):
                continue
            url = raw["url"]
            try:
                parsed = urlsplit(url)
                if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                        or parsed.username or parsed.password or len(url) > 4096):
                    continue
                host = parsed.hostname.lower()
            except ValueError:
                continue
            # Enforce domain filters locally too: provider bugs must not widen official filing scope.
            if domains and not any(host == domain or host.endswith("." + domain) for domain in domains):
                continue
            published = _published_date(raw.get("published_date"))
            if cutoff and published and published > cutoff:
                continue
            if url in seen:
                continue
            seen.add(url)
            results.append({"provider": "tavily", "title": str(raw.get("title", ""))[:1000],
                            "url": url, "source_url": url, "published_date": published,
                            "announced_at": published, "date_status": "known" if published else "unknown",
                            "snippet": str(raw.get("content", ""))[:4000],
                            "source_type": "news" if topic == "news" else "web",
                            "evidence_status": "discovery_only"})
            if len(results) >= limit:
                break
        usage = data.get("usage")
        credits = usage.get("credits") if isinstance(usage, dict) else None
        return {"provider": "tavily", "query": query, "results": results,
                "usage": {"credits": credits if isinstance(credits, (int, float))
                          and not isinstance(credits, bool) and math.isfinite(credits) and credits >= 0 else None},
                "cost": None, "note": "摘要是原文发现线索，需 acquire_source 并阅读；日期未知须核实，不能视为截止前已公开。"}

    def search_web(self, query: str, limit: int = 5, domains: list[str] | None = None,
                   cutoff_date: str | None = None) -> dict:
        return self._search(query, limit, domains, cutoff_date, "general")

    def search_news(self, query: str, limit: int = 5, cutoff_date: str | None = None) -> dict:
        return self._search(query, limit, None, cutoff_date, "news")

    def search_filings(self, entity_id: str | None = None, query: str = "", limit: int = 5,
                       cutoff_date: str | None = None) -> dict:
        # No guessed exchange internal endpoint; actual search over publicly hosted originals.
        domains = ["sec.gov"] if entity_id and entity_id.lower().startswith("sec:") else list(CN_FILING_DOMAINS)
        text = " ".join(part for part in (entity_id, query, "annual report filing" if domains == ["sec.gov"] else "公告 年报") if part)
        data = self._search(text, limit, domains, cutoff_date, "general")
        for result in data["results"]:
            result["source_type"] = "regulatory_filing_candidate"
            result["entity_id"] = entity_id
        data["note"] += " 公告发现限制官方交易所/披露站；公司 IR 可通过 search_web 显式指定经核实域名。"
        return data
