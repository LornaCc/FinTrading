"""Capability-based routing. Unconfigured adapters never appear available."""
import re

from .base import ProviderError, WindProvider
from .http import ProviderHTTP, RequestBudget
from .sec import SECProvider
from .tavily import TavilyProvider
from .cninfo import CNInfoProvider
from .sse import SSEProvider


class ProviderRegistry:
    def __init__(self, sec: SECProvider, search: TavilyProvider, wind=None, cninfo=None, sse=None,
                 domestic=None):
        self.sec = sec
        self.search = search
        self.wind = wind or WindProvider()
        self.domestic = domestic
        self.cninfo = cninfo or CNInfoProvider(ProviderHTTP(
            "cninfo", timeout=sec.http.timeout, retries=sec.http.retries,
            max_requests=sec.http.max_requests, max_bytes=sec.http.max_bytes,
            cache_ttl=sec.http.cache_ttl, deadline=sec.http.deadline,
            on_event=sec.http.on_event, transport=sec.http.transport,
            request_budget=sec.http.request_budget, proxy=sec.http.proxy))
        self.sse = sse or SSEProvider(ProviderHTTP(
            "sse", timeout=sec.http.timeout, retries=sec.http.retries,
            max_requests=sec.http.max_requests, max_bytes=sec.http.max_bytes,
            cache_ttl=sec.http.cache_ttl, deadline=sec.http.deadline,
            on_event=sec.http.on_event, transport=sec.http.transport,
            request_budget=sec.http.request_budget, proxy=sec.http.proxy))

    def capabilities(self) -> list[dict]:
        capabilities = [provider.capability().as_dict() for provider in (self.sec, self.search, self.wind)]
        # Preserve the existing providers' positions and legacy fixtures when the
        # optional SDK service is off or unavailable. Never advertise absent SDKs.
        if self.domestic is not None:
            capability = self.domestic.capability()
            if hasattr(capability, 'as_dict'):
                capability = capability.as_dict()
            if isinstance(capability, dict) and capability.get('available'):
                capability = {**capability, 'tools': list(capability.get('tools') or [])}
                if 'resolve_entities' not in capability['tools']:
                    capability['tools'].append('resolve_entities')
                capabilities.append(capability)
        return capabilities

    def has_capability(self, name: str) -> bool:
        return any(cap["available"] and name in cap["tools"] for cap in self.capabilities())

    def resolve_entities(self, query: str, market: str | None = None) -> dict:
        domestic_available = self.domestic is not None and self.has_capability('get_domestic_dataset')
        code = query.strip() if isinstance(query, str) else ''
        if domestic_available and (market == 'CN' or market is None and re.fullmatch(r'\d{6}', code)):
            # This is a code normalizer, not a name search or proof that a
            # security exists. Names must be resolved by real market discovery.
            if not re.fullmatch(r'\d{6}', code):
                raise ProviderError('invalid_params', '国内公司识别需要真实检索得到的六位股票代码；名称请先用search_instruments查询')
            exchange = ('SH' if re.fullmatch(r'(?:600|601|603|605|688|689)\d{3}', code)
                        else 'SZ' if re.fullmatch(r'(?:000|001|002|003|300|301)\d{3}', code)
                        else 'BJ' if re.fullmatch(r'(?:43|83|87|88|92)\d{4}', code) else None)
            if exchange is None:
                raise ProviderError('invalid_params', '代码不属于本工具支持的A股公司号段；基金资料请使用get_domestic_dataset的基金数据集')
            return {'provider': 'domestic_data', 'results': [{
                'entity_id': f'cn:{code}.{exchange}', 'code': code, 'market': 'CN',
                'name': None, 'resolution_kind': 'code_normalization', 'identity_verified': False}],
                'ambiguous': False,
                'note': '仅规范化明确股票代码，不证明证券存在或公司名称；请先根据真实标的检索核对代码，再查询国内数据。'}
        return self.sec.resolve_entities(query, market)

    def get_domestic_dataset(self, dataset: str, code: str, start_date: str | None = None,
                             end_date: str | None = None, adjust: str = 'none', limit: int = 60,
                             cutoff_date: str | None = None) -> dict:
        if not self.has_capability('get_domestic_dataset'):
            raise ProviderError('provider_unavailable', '当前没有可用国内结构化数据服务')
        return self.domestic.query(dataset=dataset, code=code, start_date=start_date,
                                   end_date=end_date, adjust=adjust, limit=limit, cutoff_date=cutoff_date)

    def get_financial_metrics(self, entity_id: str, metrics: list[str],
                              period_start: str | None = None, period_end: str | None = None,
                              cutoff_date: str | None = None) -> dict:
        return self.sec.get_financial_metrics(entity_id, metrics, period_start, period_end, cutoff_date)

    def search_filings(self, entity_id: str | None = None, query: str = "", limit: int = 5,
                       cutoff_date: str | None = None) -> dict:
        if entity_id is not None and not isinstance(entity_id, str):
            raise ProviderError("invalid_params", "entity_id 必须为字符串")
        if entity_id and (entity_id.lower().startswith("sec:") or entity_id.upper().startswith("CIK")) and self.sec.available:
            return self.sec.search_filings(entity_id, query, limit, cutoff_date)
        if self.search.available:
            return self.search.search_filings(entity_id, query, limit, cutoff_date)
        if entity_id:
            return self.sec.search_filings(entity_id, query, limit, cutoff_date)
        raise ProviderError("provider_unavailable", "公告发现需 SEC 公司标识与有效 User-Agent，或 Tavily 搜索凭据")

    def search_web(self, query: str, limit: int = 5, domains: list[str] | None = None,
                   cutoff_date: str | None = None) -> dict:
        return self.search.search_web(query, limit, domains, cutoff_date)

    def search_news(self, query: str, limit: int = 5, cutoff_date: str | None = None) -> dict:
        return self.search.search_news(query, limit, cutoff_date)

    def fetch_filing(self, url: str) -> dict:
        """Only previously discovered URLs; callers enforce discovery admission."""
        if isinstance(url, str) and url.startswith("https://static.cninfo.com.cn/"):
            return self.cninfo.fetch_filing(url)
        if isinstance(url, str) and url.startswith("https://static.sse.com.cn/"):
            return self.sse.fetch_filing(url)
        return self.sec.fetch_filing(url)


def build_provider_registry(settings, deadline=None, on_event=None) -> ProviderRegistry:
    from ..domestic_data import DomesticDataService

    budget = RequestBudget(getattr(settings, "provider_max_requests", 30))
    kwargs = dict(
        timeout=getattr(settings, "provider_timeout", 20),
        retries=getattr(settings, "provider_retries", 2),
        max_requests=getattr(settings, "provider_max_requests", 30),
        max_bytes=getattr(settings, "provider_max_bytes", 10 * 1024 * 1024),
        cache_ttl=getattr(settings, "provider_cache_ttl", 300),
        deadline=deadline, on_event=on_event,
        request_budget=budget,
        proxy=getattr(settings, "outbound_proxy_url", None),
    )
    return ProviderRegistry(
        SECProvider(getattr(settings, "sec_user_agent", ""), ProviderHTTP("sec_edgar", **kwargs)),
        TavilyProvider(getattr(settings, "search_api_key", ""), ProviderHTTP("tavily", **kwargs),
                       getattr(settings, "search_provider", "tavily")),
        domestic=DomesticDataService(settings, deadline=deadline, on_event=on_event, request_budget=budget),
    )
