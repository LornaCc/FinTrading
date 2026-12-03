"""Small reviewed theme map plus bounded, source-matched ETF observations.

The map stores identity and scope, never market values. Definitions were checked
against the index compiler, fund manager/regulator and the board publisher on
2026-10-15. Quotes still come from the ordinary audited MarketHTTP path.
"""
import re
from copy import deepcopy

from ..providers import ProviderError
from .catalog import instrument

_FATAL = {"deadline_exceeded", "provider_budget_exceeded", "cancelled", "job_cancelled"}
_CSI_DRUG = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/931152factsheet.pdf"
_CSI_ROBOT = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/20231208180051-H30590_Index_Methodology_cn.pdf"
_CNI_ROBOT = "https://www.cnindex.com.cn/docs/gz_980022.pdf"


def _proxy(kind, code, exchange, name, role, definition_url, benchmark=None):
    return {**instrument(kind, code, exchange, name, definition_url),
            "role": role, "definition_url": definition_url, "benchmark": benchmark,
            "mapping_reviewed_at": "2026-10-15",
            "selection_basis": "已核验的主题观察样本；未按规模或收益排序，也不是投资产品推荐"}


THEMES = (
    {"id": "innovative_drugs", "name": "创新药", "aliases": ("创新药", "创新医药"),
     "board": _proxy("index", "BK1106", "EM", "创新药", "provider_board",
                     "https://quote.eastmoney.com/bk/90.BK1106.html"),
     "proxies": [
         _proxy("index", "931152", "CSI", "中证创新药产业指数", "representative_index", _CSI_DRUG),
         _proxy("etf", "159992", "SZ", "创新药ETF银华", "observation_etf",
                "https://static.cninfo.com.cn/finalpage/2026-04-21/1225132692.PDF",
                {"code": "931152", "name": "中证创新药产业指数", "definition_url": _CSI_DRUG}),
         _proxy("etf", "515120", "SH", "创新药ETF广发", "observation_etf",
                "https://www.gffunds.com.cn/funds/?fundcode=515120",
                {"code": "931152", "name": "中证创新药产业指数", "definition_url": _CSI_DRUG}),
     ]},
    {"id": "robotics", "name": "机器人", "aliases": ("机器人",),
     "board": _proxy("index", "BK1090", "EM", "机器人概念", "provider_board",
                     "https://quote.eastmoney.com/bk/90.BK1090.html"),
     "proxies": [
         _proxy("index", "980022", "SZ", "国证机器人产业指数", "representative_index", _CNI_ROBOT),
         _proxy("etf", "562500", "SH", "机器人ETF华夏", "observation_etf",
                "https://www.chinaamc.com/fund_en/562500/index.shtml",
                {"code": "H30590", "name": "中证机器人指数", "definition_url": _CSI_ROBOT}),
         _proxy("etf", "159530", "SZ", "机器人ETF易方达", "observation_etf",
                "https://dataclouds.cninfo.com.cn/sjother/fund/2025/20250507/ea863c1d04a54ce980c02da2ad1909d1.pdf",
                {"code": "980022", "name": "国证机器人产业指数", "definition_url": _CNI_ROBOT}),
     ]},
)


def reviewed_instruments():
    return {row["instrument_id"]: deepcopy(row) for theme in THEMES
            for row in [theme["board"], *theme["proxies"]]}


def theme_keyword(query):
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 100:
        raise ProviderError("invalid_params", "主题问题必须为1-100字符")
    # Market must be explicit in the result; never silently substitute mainland
    # instruments for Hong Kong/global questions, even if market was omitted.
    if re.search(r"港股|香港|恒生|美股|美国|全球|纳斯达克|标普|沪港深|QDII|\b(?:HK|US)\b", query, re.I):
        raise ProviderError("unsupported_market", "当前主题行情只覆盖A股；港股、美股和跨境主题尚未接入对应整体行情来源")
    if re.search(r"(?<!\d)\d{6}(?!\d)", query):
        raise ProviderError("invalid_params", "具体证券代码应使用标的检索和行情工具，主题概览不替换用户指定的产品")
    for theme in THEMES:
        if any(alias in query for alias in theme["aliases"]):
            return theme["name"], deepcopy(theme)
    keyword = re.sub(r"(?:A\s*股|大A|沪深京?|国内|中国|CN|ETF|指数|股票|基金|板块|行业|概念|今天|今日|现在|最新|当日|整体|总体|表现|走势|行情|怎么样|如何|怎样|好吗|看一下|看看|请问|帮我|查询|查一下|的|呢|啊|[？?。，,！!\s])", "", query, flags=re.I)
    if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,20}", keyword):
        raise ProviderError("unsupported_theme", "尚未识别到可查询的主题名称；可以直接说板块或行业名称，无需提供代码")
    return keyword, None


def get_sector_overview(provider, query, market="CN"):
    if not isinstance(market, str) or market.upper() != "CN":
        raise ProviderError("unsupported_market", "当前主题行情只覆盖A股；不能用A股ETF替代港股或海外板块")
    provider.http.remaining()
    keyword, theme = theme_keyword(query)
    candidates, errors = [], []
    if theme:
        candidates = [theme["board"], *theme["proxies"]]
    else:
        # Unknown themes have no invented mapping or assumed tracking index.
        # Names are returned by discovery, not written by the language model.
        found = provider.search_instruments(keyword + "ETF", "etf", limit=10, market="CN")
        for row in found["matches"]:
            cross_border = re.search(r"港股|香港|恒生|H股|美股|美国|纳指|纳斯达克|标普|QDII|全球|海外|中概|日经|德国|法国|沙特|东南亚", row.get("name", ""), re.I)
            if row.get("market") == "CN" and row.get("asset_type") == "etf" and keyword.casefold() in row["name"].casefold() and not cross_border:
                candidates.append({**row, "role": "observation_etf", "benchmark": None,
                                   "definition_url": row["source_url"], "mapping_reviewed_at": None,
                                   "underlying_market_status": "unverified",
                                   "selection_basis": "公开检索返回名称匹配主题的前两只观察样本；未核验跟踪指数，未按规模排序"})
            if len(candidates) == 2:
                break
        if not candidates:
            raise ProviderError("unsupported_theme", "本次未检索到名称匹配且可核查的主题观察标的；可换用更常见的板块名称，无需提供代码")
    quotes, proxies = [], []
    for row in candidates:
        provider.http.remaining()
        provider._instruments[row["instrument_id"]] = dict(row)
        try:
            quote = provider.get_quote(row["instrument_id"])["quote"]
            if quote.get("value") is None:
                raise ProviderError("no_data", "该观察标的本次没有有效最新值")
            quote = {**quote, "overview_role": row["role"], "proxy_for": keyword,
                     "is_proxy": row["role"] != "provider_board"}
            quotes.append(quote)
            proxies.append({**row, "available": True})
        except ProviderError as exc:
            if exc.code in _FATAL:
                raise
            errors.append({"instrument_id": row["instrument_id"], "code": exc.code,
                           "message": exc.message})
            proxies.append({**row, "available": False, "error_code": exc.code})
    provider.http.remaining()
    if not quotes:
        raise ProviderError("no_data", "本次板块与代表观察标的行情均不可用；不能据此给出板块涨跌")
    has_board = any(row["overview_role"] == "provider_board" for row in quotes)
    scope = (f"A股{keyword}，以东方财富概念板块分类为整体观察口径，同时列示代表指数及ETF"
             if has_board else f"A股{keyword}，使用明确列出的代表指数或ETF作为走势观察代理")
    if not theme:
        scope = f"{keyword}主题的境内上市ETF观察样本；底层资产市场及成分尚未核验，不能直接当作A股板块整体表现"
    limitations = [
        "概念板块是数据提供方的分类，不代表唯一行业定义；指数样本和ETF持仓也不等于主题内全部公司。",
        "未取得可核验的全板块上涨/下跌家数及领涨跌明细，不从少量ETF推算市场广度或领涨股票。",
        "ETF的交易价格受跟踪误差、折溢价等影响；不同跟踪指数的ETF不合并计算板块涨跌。",
        "使用第三方网页行情快照，实际延迟未知；每项行情保留自身时刻，不能用采集时间冒充行情时间。",
        "观察样本用于说明走势，不构成产品推荐；本工具未核查涨跌原因。",
    ]
    if not theme:
        limitations.append("本主题使用在线名称匹配的ETF样本，跟踪指数及覆盖成分尚未核验；境内上市不等于底层资产全部是A股，检索顺序不等于规模或质量排名。")
    if errors:
        limitations.append("部分板块或观察标的来源本次失败，仅展示成功取得的行情；失败原因保留在errors中。")
    clocks = {quote["as_of"] for quote in quotes}
    return {"ok": True, "partial": bool(errors),
            "sector": {"id": theme["id"] if theme else "search:" + keyword,
                       "name": keyword, "market": "CN", "scope": scope,
                       "coverage_kind": "provider_board_with_proxies" if has_board else "representative_proxies",
                       "requires_user_code": False},
            "quotes": quotes, "proxies": proxies, "breadth": None, "leaders": [],
            "limitations": limitations, "errors": errors,
            "as_of": next(iter(clocks)) if len(clocks) == 1 else None,
            "fetched_at": max(quote["fetched_at"] for quote in quotes)}
