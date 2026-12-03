"""SEC submissions and companyfacts APIs, with filed-date point-in-time filtering.

Official protocol: https://www.sec.gov/search-filings/edgar-application-programming-interfaces
Only annual US-GAAP facts are exposed in this first adapter; custom XBRL tags and
quarterly period inference are deliberately unsupported and reported as missing.
"""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from .base import Capability, ProviderError, valid_date, valid_limit
from .http import ProviderHTTP

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_BASE = "https://data.sec.gov/submissions/"
FACTS_BASE = "https://data.sec.gov/api/xbrl/companyfacts/"
METRIC_TAGS = {
    "revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax"),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "assets": ("Assets",),
    "operating_income": ("OperatingIncomeLoss",),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
}
REVENUE_SCOPES = {
    "Revenues": "total_revenue",
    "RevenueFromContractWithCustomerExcludingAssessedTax": "customer_contract_revenue_excluding_assessed_tax",
    "RevenueFromContractWithCustomerIncludingAssessedTax": "customer_contract_revenue_including_assessed_tax",
    "SalesRevenueNet": "net_sales_revenue",
}
_ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")


def _financial_number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value)
    if len(text) > 1000 or not re.fullmatch(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?', text):
        return None
    try:
        number = Decimal(text)
        if not number.is_finite():
            return None
    except InvalidOperation:
        return None
    return {'value': str(number), 'value_text': str(number), 'value_type': 'decimal_string',
            'number_version': 'legacy-float-v1' if isinstance(value, float) else 'decimal-string-v1',
            'precision_status': 'legacy_precision_unknown' if isinstance(value, float) else 'exact'}


def valid_sec_user_agent(value: str) -> bool:
    """Require a non-template contact; do not claim to verify email ownership."""
    if not isinstance(value, str) or len(value) > 300 or "\n" in value or "\r" in value:
        return False
    match = re.search(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", value)
    if not match:
        return False
    domain = match.group(1).lower()
    return (domain not in {"example.com", "example.org", "example.net", "test.com",
                           "yourdomain.com", "yourcompany.com", "email.com"}
            and not domain.endswith((".invalid", ".example", ".test"))
            and not re.search(r"\b(your[_ -]?name|your[_ -]?email|replace[_ -]?me)\b", value, re.I))


def cik_from_id(value: str) -> str:
    if not isinstance(value, str):
        raise ProviderError("invalid_params", "entity_id 必须为 SEC 公司标识")
    match = re.fullmatch(r"(?:sec:)?(?:CIK)?(\d{1,10})", value, re.I)
    if not match or int(match.group(1)) == 0:
        raise ProviderError("unsupported_entity", "SEC 仅支持 sec:CIKxxxxxxxxxx 公司标识")
    return match.group(1).zfill(10)


def filing_url(cik: str, accession: str, primary: str | None = None) -> str:
    if not _ACCESSION.fullmatch(accession):
        raise ProviderError("invalid_response", "SEC 返回了无效 accession")
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    if primary and re.fullmatch(r"[A-Za-z0-9._-]+\.(?:htm|html|txt|pdf)", primary, re.I):
        return base + primary
    return base + accession + "-index.html"


class SECProvider:
    def __init__(self, user_agent: str, http: ProviderHTTP):
        self._user_agent = user_agent
        self.http = http
        self.available = valid_sec_user_agent(user_agent)

    def capability(self) -> Capability:
        return Capability(
            "sec_edgar", self.available,
            "SEC 公开接口；已配置非模板联系邮箱，联系真实性由配置者负责" if self.available else
            "请设置 SEC_USER_AGENT，包含机构/项目名称和真实联系邮箱（不能使用示例占位邮箱）",
            ("US",), ("resolve_entities", "get_financial_metrics", "search_filings"),
            {"periods": "annual", "accounting_basis": "us-gaap", "metrics": list(METRIC_TAGS),
             "requests_per_second_max": 5, "authentication": "contact_user_agent",
             "coverage": "SEC 公司名/证券代码及 CIK；标准 XBRL 概念，非全部公司自定义指标",
             "data_cost": "public SEC API; no API key"})

    def _json(self, url: str) -> dict:
        if not self.available:
            raise ProviderError("provider_unavailable", "SEC 尚未配置有效联系 User-Agent")
        return self.http.request_json("GET", url, headers={"User-Agent": self._user_agent,
                                                           "Accept": "application/json"})

    def _submissions(self, cik: str) -> dict:
        return self._json(SUBMISSIONS_BASE + "CIK" + cik + ".json")

    def fetch_filing(self, url: str) -> dict:
        if not self.available:
            raise ProviderError("provider_unavailable", "SEC 尚未配置有效联系 User-Agent")
        return self.http.request_document(url, headers={"User-Agent": self._user_agent,
                                                       "Accept": "text/html,text/plain,application/pdf"})

    def resolve_entities(self, query: str, market: str | None = None) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 300:
            raise ProviderError("invalid_params", "query 必须是 1-300 字符的公司名、代码或 CIK")
        if market is not None and not isinstance(market, str):
            raise ProviderError("invalid_params", "market 必须为字符串")
        if market and market.upper() not in {"US", "SEC", "NASDAQ", "NYSE", "AMEX"}:
            raise ProviderError("unsupported_market", "SEC 公司解析仅覆盖美国上市披露公司")
        query = query.strip()
        numeric = re.fullmatch(r"\d{1,10}", query)
        if numeric and len(query) != 10 and not market:
            raise ProviderError("ambiguous_entity", "纯数字标识请明确 market=US 或使用 CIK 前缀，避免误把其他市场证券代码当作 CIK")
        direct_cik = re.fullmatch(r"(?:sec:)?CIK\d{1,10}", query, re.I) or numeric
        if direct_cik:
            cik = cik_from_id(query)
            data = self._submissions(cik)
            results = [{"entity_id": "sec:CIK" + cik, "cik": cik,
                        "name": str(data.get("name", "")),
                        "ticker": (data.get("tickers") or [None])[0],
                        "market": "US", "provider": "sec_edgar", "match_type": "cik"}]
        else:
            data = self._json(TICKERS_URL)
            q = re.sub(r"\s+", " ", query).casefold()
            q_ticker = re.sub(r"(?:\.US|:US)$", "", query, flags=re.I).casefold()
            rows = [row for row in data.values() if isinstance(row, dict)]
            exact = [row for row in rows if str(row.get("ticker", "")).casefold() == q_ticker
                     or str(row.get("title", "")).casefold() == q]
            selected = exact or [row for row in rows if q in str(row.get("title", "")).casefold()]
            results = []
            for row in selected[:20]:
                try:
                    cik = cik_from_id(str(row["cik_str"]))
                except (KeyError, ProviderError):
                    continue
                results.append({"entity_id": "sec:CIK" + cik, "cik": cik,
                                "name": str(row.get("title", "")), "ticker": row.get("ticker"),
                                "market": "US", "provider": "sec_edgar",
                                "match_type": "exact" if exact else "name_contains"})
        return {"provider": "sec_edgar", "query": query, "results": results,
                "ambiguous": len(results) > 1,
                "note": "多个候选必须澄清；公司名使用 SEC 官方英文名称。"}

    def search_filings(self, entity_id: str | None = None, query: str = "", limit: int = 5,
                       cutoff_date: str | None = None) -> dict:
        limit = valid_limit(limit)
        cutoff = valid_date(cutoff_date, "cutoff_date")
        if not entity_id:
            raise ProviderError("invalid_params", "SEC 公告检索需要先解析 entity_id")
        if not isinstance(query, str) or len(query) > 500:
            raise ProviderError("invalid_params", "query 必须为最多 500 字符的字符串")
        cik = cik_from_id(entity_id)
        data = self._submissions(cik)
        filings = data.get("filings", {})
        if not isinstance(filings, dict):
            raise ProviderError("invalid_response", "SEC submissions 缺少 filings 对象")
        # Metadata search is not pretend full-text retrieval. Forms are meaningful filters.
        form_filter = set(re.findall(r"\b(?:10-K|10-Q|8-K|20-F|40-F|6-K)(?:/A)?\b", query.upper()))
        if not form_filter and re.search(r"annual|年报|年度", query, re.I):
            form_filter = {"10-K", "20-F", "40-F", "10-K/A", "20-F/A", "40-F/A"}
        years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", query))
        results = []

        def collect(group):
            if not isinstance(group, dict):
                return
            accessions = group.get("accessionNumber", [])
            if not isinstance(accessions, list):
                return
            for idx, accession in enumerate(accessions):
                def item(key):
                    values = group.get(key, [])
                    return values[idx] if isinstance(values, list) and idx < len(values) else None
                filed, form = item("filingDate"), item("form")
                if not isinstance(filed, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", filed):
                    continue
                if cutoff and filed > cutoff:
                    continue
                if form_filter and form not in form_filter:
                    continue
                report_date = item("reportDate")
                if years and (not isinstance(report_date, str) or report_date[:4] not in years):
                    continue
                if not isinstance(accession, str) or not _ACCESSION.fullmatch(accession):
                    continue
                url = filing_url(cik, accession, item("primaryDocument"))
                results.append({"provider": "sec_edgar", "entity_id": "sec:CIK" + cik,
                                "name": data.get("name"), "accession": accession,
                                "title": f"{data.get('name', 'SEC')} {form} {item('reportDate') or filed}",
                                "form": form, "report_date": item("reportDate"),
                                "announced_at": filed, "published_date": filed,
                                "url": url, "source_url": url, "source_type": "regulatory_filing"})

        collect(filings.get("recent", {}))
        history_read = 0
        truncated = False
        for file in filings.get("files", []) if isinstance(filings.get("files"), list) else []:
            if len(results) >= limit:
                break
            if not isinstance(file, dict):
                continue
            if cutoff and str(file.get("filingFrom", "")) > cutoff:
                continue
            filename = file.get("name", "")
            if not isinstance(filename, str) or not re.fullmatch(r"CIK\d{10}-submissions-\d{3}\.json", filename):
                continue
            if history_read >= 10:
                truncated = True
                break
            collect(self._json(SUBMISSIONS_BASE + filename))
            history_read += 1
        unique = {row["accession"]: row for row in results}
        results = sorted(unique.values(), key=lambda row: row["published_date"], reverse=True)[:limit]
        return {"provider": "sec_edgar", "results": results, "history_truncated": truncated,
                "note": "SEC 申报元数据检索；query 可筛选申报类型、年报和报告期末年份，正文关键词需获取原文后检索。"}

    def get_financial_metrics(self, entity_id: str, metrics: list[str],
                              period_start: str | None = None, period_end: str | None = None,
                              cutoff_date: str | None = None) -> dict:
        start, end = valid_date(period_start, "period_start"), valid_date(period_end, "period_end")
        cutoff = valid_date(cutoff_date, "cutoff_date")
        if start and end and start > end:
            raise ProviderError("invalid_params", "period_start 不能晚于 period_end")
        if (not isinstance(metrics, list) or not metrics or len(metrics) > len(METRIC_TAGS)
                or any(not isinstance(metric, str) or metric not in METRIC_TAGS for metric in metrics)):
            raise ProviderError("unsupported_metric", "支持指标：" + ", ".join(METRIC_TAGS))
        cik = cik_from_id(entity_id)
        data = self._json(FACTS_BASE + "CIK" + cik + ".json")
        namespaces = data.get("facts", {})
        concepts = namespaces.get("us-gaap", {}) if isinstance(namespaces, dict) else None
        if not isinstance(concepts, dict):
            raise ProviderError("invalid_response", "SEC companyfacts 缺少有效 us-gaap facts")
        selected = {}
        concepts_by_period = {}
        for metric in dict.fromkeys(metrics):
            for priority, tag in enumerate(METRIC_TAGS[metric]):
                concept = concepts.get(tag, {})
                units = concept.get("units", {}) if isinstance(concept, dict) else {}
                if not isinstance(units, dict):
                    continue
                for unit, facts in units.items():
                    if not isinstance(facts, list):
                        continue
                    for fact in facts:
                        if not isinstance(fact, dict) or fact.get("form") not in {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}:
                            continue
                        filed, fact_end, fact_start = fact.get("filed"), fact.get("end"), fact.get("start")
                        try:
                            valid_date(filed, "filed")
                            valid_date(fact_end, "end")
                            if not filed or not fact_end:
                                continue
                            if metric != "assets":
                                if not fact_start:
                                    continue
                                valid_date(fact_start, "start")
                                if not 330 <= (date.fromisoformat(fact_end) - date.fromisoformat(fact_start)).days <= 380:
                                    continue
                        except ProviderError:
                            continue
                        # Period bounds select fiscal YEAR END dates (not publication).
                        if (start and fact_end < start) or (end and fact_end > end) or (cutoff and filed > cutoff):
                            continue
                        value, accession = fact.get("val"), fact.get("accn")
                        number = _financial_number(value)
                        if (number is None or not isinstance(accession, str)
                                or not _ACCESSION.fullmatch(accession)):
                            continue
                        value = number['value']
                        period_begin = fact_start if metric != "assets" else None
                        key = (metric, period_begin, fact_end, unit)
                        # These are not semantically identical aliases: total Revenues
                        # may include insurance/investment income absent from ASC 606.
                        # Prefer the broad concept, then its latest available filing.
                        rank = (-priority, filed, accession)
                        candidates = concepts_by_period.setdefault(key, {})
                        prior = candidates.get(tag)
                        if prior is None or (filed, accession) > (prior["announced_at"], prior["accession"]):
                            candidates[tag] = {"raw_tag": tag, **number, "unit": unit,
                                               "announced_at": filed, "accession": accession,
                                               "metric_scope": REVENUE_SCOPES.get(tag, tag)}
                        if key in selected and selected[key][0] >= rank:
                            continue
                        row = {"provider": "sec_edgar", "entity_id": "sec:CIK" + cik,
                               "name": data.get("entityName"), "metric": metric, **number,
                               "unit": unit, "currency": unit if re.fullmatch(r"[A-Z]{3}", unit) else None,
                               "period_start": period_begin, "period_end": fact_end,
                               "period_type": "instant" if metric == "assets" else "annual",
                               "announced_at": filed, "published_date": filed,
                               "accounting_basis": "us-gaap", "accession": accession,
                               "source_url": filing_url(cik, accession), "raw_tag": tag,
                               "raw_record": dict(fact), "acquisition_method": "structured_api",
                               "metric_scope": REVENUE_SCOPES.get(tag, tag),
                               "selection_basis": "prefer broad canonical concept, then latest filing of that concept by cutoff"}
                        selected[key] = (rank, row)
        records = []
        for key, (_, row) in selected.items():
            alternatives = [candidate for tag, candidate in concepts_by_period[key].items() if tag != row["raw_tag"]]
            if alternatives:
                row["alternative_concepts"] = alternatives
            if row["metric"] == "revenue":
                row["comparability_note"] = (
                    "收入概念口径不同；客户合同收入可能不含金融、保险或投资等收入，不能与总收入直接视作同一口径。"
                    if row["metric_scope"] != "total_revenue" or any(Decimal(candidate["value"]) != Decimal(row["value"]) for candidate in alternatives)
                    else "使用标准总收入概念；仍需检查公司财年、业务和披露口径。")
            records.append(row)
        records.sort(key=lambda row: (row["metric"], row["period_end"], row["unit"]))
        missing = [metric for metric in metrics if not any(row["metric"] == metric for row in records)]
        return {"provider": "sec_edgar", "entity_id": "sec:CIK" + cik,
                "records": records, "missing_metrics": missing,
                "note": "年度标准 US-GAAP 指标；period_start/end 筛选财年期末，cutoff_date 按 filed 公开日期过滤；期末资产为时点值。收入优先总收入概念，其他收入概念明确 metric_scope，不能将不同范围当作完全同口径。"}
