"""按真实供应商能力暴露问题驱动研究工具，发现结果必须摄取后才能引用。"""
import re
import time
from copy import deepcopy
from datetime import date
from urllib.parse import urlparse

from ..db import db_conn
from ..ingestion.ingest import ingest_url, ingest_fetched_document
from ..ingestion.urlfetch import FetchedPage
from ..ingestion.html import html_to_text
from .tools import ToolError


def _schema(name, description, properties, required=()):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(required), "additionalProperties": False}}}


_QUERY = {"type": "string", "minLength": 1, "maxLength": 300}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 20, "default": 5}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_DOMESTIC_DATASETS = ['income', 'balance', 'cashflow', 'price_history',
                      'fund_profile', 'fund_nav', 'fund_holdings', 'fund_fees']
_SCHEMAS = [
    _schema("resolve_entities", "将美国公司名称或股票代码解析为SEC实体；启用国内数据时仅规范化已由真实标的检索核对的六位A股代码，不证明证券存在或名称，不做国内名称猜测。", {
        "query": _QUERY, "market": {"type": "string", "enum": ["US", "CN", "HK"]}}, ["query"]),
    _schema("get_financial_metrics", "按实体与期间获取结构化财务数据。记录含 data_id、币种、单位、会计口径和原始出处；直接引用 data_id，计算输入可用 {data_id}。不要自行改写供应商期间或口径。", {
        "entity_id": _QUERY, "metrics": {"type": "array", "minItems": 1, "maxItems": 12,
            "items": {"type": "string", "minLength": 1}},
        "period_start": _DATE, "period_end": _DATE}, ["entity_id", "metrics"]),
    _schema('get_domestic_dataset',
            '查询国内结构化财务报表、股票历史价格或基金资料。先用search_instruments核对名称与真实六位代码；不能臆造代码。'
            '财务income/balance/cashflow必须在深入研究任务中核验，基金资料和历史价格可直接查询。'
            '返回真实来源、快照、期间/公告日及复权口径；records含登记data_id，计算使用{data_id}，不可将裸数直接当核验结论。'
            '研究默认沿用任务期间和信息截止日；未知公告日不能视为已满足历史截止。', {
                'dataset': {'type': 'string', 'enum': _DOMESTIC_DATASETS},
                'code': {'type': 'string', 'minLength': 6, 'maxLength': 6, 'pattern': r'^[0-9]{6}$'},
                'start_date': _DATE, 'end_date': _DATE,
                'adjust': {'type': 'string', 'enum': ['none', 'qfq', 'hfq'], 'default': 'none'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 120, 'default': 60}},
            ['dataset', 'code']),
    _schema("search_filings", "发现官方公告/报告。SEC 实体直接查官方提交记录；Tavily按公司名 query 在上交所、深交所和巨潮发现A股公告。搜索摘要是线索，必须 acquire_source 再读取原文。", {
        "entity_id": _QUERY, "query": _QUERY, "limit": _LIMIT}),
    _schema("search_news", "发现相关新闻。标题和摘要仅用于发现，不能直接作为原文证据；使用 acquire_source 与 read_source。", {
        "query": _QUERY, "limit": _LIMIT}, ["query"]),
    _schema("search_web", "公开网页检索；domains可限定网站。搜索片段仅为线索，使用 acquire_source 获取原文后引用。", {
        "query": _QUERY, "limit": _LIMIT,
        "domains": {"type": "array", "minItems": 1, "maxItems": 10,
                    "items": {"type": "string", "minLength": 1}}}, ["query"]),
    _schema("acquire_source", "获取公开 URL（网页或文本 PDF），去重并登记到本任务；随后使用 search_documents/read_source。晚于截止日的材料不进入证据范围；发布日期未知须明确研究限制。", {
        "url": {"type": "string", "minLength": 1, "maxLength": 2048},
        "provider": {"type": "string", "maxLength": 100},
        "publisher": {"type": "string", "maxLength": 200},
        "publish_date": _DATE}, ["url"]),
]
RESEARCH_TOOL_NAMES = {s["function"]["name"] for s in _SCHEMAS}


def research_tool_schemas(ctx):
    if ctx.registry is None:
        return []
    schemas = deepcopy([s for s in _SCHEMAS
                        if s["function"]["name"] == "acquire_source"
                        or ctx.registry.has_capability(s["function"]["name"])])
    capabilities = ctx.registry.capabilities() if hasattr(ctx.registry, "capabilities") else []
    metrics = sorted({metric for cap in capabilities if cap.get("available")
                      for metric in cap.get("limits", {}).get("metrics", [])})
    datasets = sorted({dataset for cap in capabilities if cap.get('available')
                       and 'get_domestic_dataset' in cap.get('tools', [])
                       for dataset in cap.get('datasets') or cap.get('limits', {}).get('datasets', [])
                       if dataset in _DOMESTIC_DATASETS})
    if metrics:
        for schema in schemas:
            if schema["function"]["name"] == "get_financial_metrics":
                metric_schema = schema["function"]["parameters"]["properties"]["metrics"]
                metric_schema["items"]["enum"] = metrics
                metric_schema["maxItems"] = len(metrics)
                schema["function"]["description"] += " 支持指标：" + ", ".join(metrics)
    if datasets:
        for schema in schemas:
            if schema['function']['name'] == 'get_domestic_dataset':
                schema['function']['parameters']['properties']['dataset']['enum'] = datasets
    return schemas


def _validate(args, schema):
    properties = schema["function"]["parameters"]["properties"]
    extra = set(args) - set(properties)
    if extra:
        raise ToolError("invalid_params", "不支持的工具参数：" + ", ".join(sorted(extra)))
    for name in schema["function"]["parameters"]["required"]:
        if name not in args:
            raise ToolError("invalid_params", f"缺少参数 {name}")
    for name, value in args.items():
        rule = properties[name]
        if rule["type"] == "string":
            if not isinstance(value, str) or not value.strip():
                raise ToolError("invalid_params", f"{name} 必须是非空字符串")
            if len(value) > rule.get("maxLength", 300):
                raise ToolError("invalid_params", f"{name} 超过最大长度")
            if rule.get("enum") and value not in rule["enum"]:
                raise ToolError("invalid_params", f"{name} 不在允许范围内")
            if rule.get('pattern') and not re.fullmatch(rule['pattern'], value):
                raise ToolError('invalid_params', f'{name} 不符合规定格式')
            if name in {"period_start", "period_end", "publish_date", 'start_date', 'end_date'}:
                try:
                    if date.fromisoformat(value).isoformat() != value:
                        raise ValueError()
                except ValueError:
                    raise ToolError("invalid_params", f"{name} 必须是有效 YYYY-MM-DD 日期")
        elif rule["type"] == "integer":
            minimum, maximum = rule.get('minimum', 1), rule.get('maximum', 20)
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ToolError("invalid_params", f"{name} 必须是 {minimum}-{maximum} 的整数")
        elif rule["type"] == "array":
            if (not isinstance(value, list) or not 1 <= len(value) <= rule["maxItems"]
                    or any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in value)):
                raise ToolError("invalid_params", f"{name} 必须是限定长度的非空字符串数组")
    if (args.get("period_start") and args.get("period_end")
            and args["period_start"] > args["period_end"]):
        raise ToolError("invalid_params", "period_start 不能晚于 period_end")
    if args.get('start_date') and args.get('end_date') and args['start_date'] > args['end_date']:
        raise ToolError('invalid_params', 'start_date 不能晚于 end_date')
    for domain in args.get("domains", []):
        if not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}", domain):
            raise ToolError("invalid_params", "domains 仅接受域名，不接受 URL/路径")
    if schema["function"]["name"] == "search_filings" and not (args.get("entity_id") or args.get("query")):
        raise ToolError("invalid_params", "search_filings 至少提供 entity_id 或 query")


def _deadline(ctx):
    if ctx.deadline is not None and time.monotonic() >= ctx.deadline:
        raise ToolError("deadline_exceeded", "任务总超时已达到，停止获取材料")


def _cutoff(ctx):
    with db_conn(ctx.db_path) as conn:
        row = conn.execute("SELECT cutoff_date FROM jobs WHERE id=?", (ctx.job_id,)).fetchone()
        return row["cutoff_date"] if row else None


def _cninfo_fixed_url(url):
    """检索可返回HTTP公告链接；同一官方路径仅升级为校验TLS的HTTPS请求。"""
    parsed = urlparse(url)
    if (parsed.scheme in {'http', 'https'} and parsed.hostname == 'static.cninfo.com.cn'
            and re.fullmatch(r'/finalpage/\d{4}-\d{2}-\d{2}/\d{1,20}\.PDF', parsed.path)
            and not parsed.query and not parsed.fragment and not parsed.username and not parsed.password
            and parsed.port is None):
        return 'https://static.cninfo.com.cn' + parsed.path
    return None


def _acquire(ctx, args):
    if ctx.settings is None:
        raise ToolError("provider_unavailable", "未配置材料获取参数")
    from ..research_store import register_source
    discovered = ctx.discovered_sources.get(args['url'], {})
    if not discovered and urlparse(args['url']).hostname in {'static.cninfo.com.cn', 'static.sse.com.cn'}:
        raise ToolError('source_not_discovered', '该公告URL尚未出现在真实检索结果中。请检索取得准确原文链接，不猜测文件编号；无法取得全文时用已有证据收尾并注明缺失。')
    discovered_cninfo = _cninfo_fixed_url(args['url']) if discovered else None
    parsed = urlparse(args['url'])
    discovered_sse = bool(discovered) and parsed.scheme == 'https' and parsed.hostname == 'static.sse.com.cn'
    acquisition_options = {"timeout": ctx.settings.url_fetch_timeout,
                           "max_bytes": ctx.settings.url_fetch_max_bytes, "deadline": ctx.deadline,
                           "settings": ctx.settings}
    if urlparse(args["url"]).hostname in {"www.sec.gov", "data.sec.gov"}:
        acquisition_options["sec_user_agent"] = getattr(ctx.settings, "sec_user_agent", None)
    if ctx.runtime is not None or ((discovered.get('provider') == 'sec_edgar' or discovered_cninfo or discovered_sse) and hasattr(ctx.registry, 'fetch_filing')):
        # 工具真实发现的官方公告走受限固定路径适配器，共享供应商限流和预算。
        document = (ctx.runtime.fetch_document(args['url'], discovered) if ctx.runtime is not None
                    else ctx.registry.fetch_filing(discovered_cninfo or args['url']))
        body, content_type = document['body'], document['content_type']
        if content_type in {'application/pdf', 'application/x-pdf'}:
            text = ''
        elif content_type in {'text/html', 'application/xhtml+xml'}:
            text, _ = html_to_text(body)
        else:
            text = body.decode('utf-8', errors='replace')
        page = FetchedPage(document['url'], content_type, text, discovered.get('title'), None, body)
        acquired = ingest_fetched_document(ctx.db_path, page,
                                          max_bytes=ctx.settings.url_fetch_max_bytes, deadline=ctx.deadline, settings=ctx.settings)
    else:
        acquired = ingest_url(ctx.db_path, args["url"], **acquisition_options)
    _deadline(ctx)
    # 日期可来自下载原文或本次工具实际返回的供应商记录，不信模型自行填写的日期。
    actual_date = acquired.get("publish_date")
    discovery_date = discovered.get("published_date") or discovered.get("publish_date")
    is_sec = discovered.get('provider') == 'sec_edgar'
    # SEC 的 filed 是公开日，正文内的财年末日期不能将其回拨；未知 filed 时保留未知。
    if urlparse(args['url']).hostname in {'www.sec.gov', 'data.sec.gov'}:
        effective_date = discovery_date if is_sec else None
        date_origin = 'SEC filed' if is_sec and discovery_date else 'unknown'
    else:
        known_dates = [d for d in (actual_date, discovery_date) if d]
        effective_date = max(known_dates) if known_dates else None
        date_origin = 'document/provider' if known_dates else 'unknown'
    registration = register_source(
        ctx.db_path, ctx.job_id, acquired["source_id"], provider=discovered.get("provider") or "public_web",
        requested_url=args["url"], publisher=args.get("publisher"),
        publish_date=effective_date,
        metadata={"discovery_publish_date": discovery_date,
                  "discovery_url": discovered.get('url') or discovered.get('source_url'),
                  "claimed_publish_date": args.get("publish_date"),
                  "claimed_provider": args.get("provider"),
                  "fetched_url": acquired.get("url"),
                  "document_publish_date": actual_date,
                  "date_conflict": bool(actual_date and discovery_date and actual_date != discovery_date),
                  "date_origin": date_origin},
        deadline=ctx.deadline)
    return {"ok": True, **acquired, **registration,
            "note": "来源已加入任务，读取原文后引用" if registration.get("admitted")
                    else "来源未进入任务证据范围，详见登记原因"}


def run_research_tool(ctx, name, args):
    schema = next(s for s in _SCHEMAS if s["function"]["name"] == name)
    _validate(args, schema)
    if ctx.registry is None or (name != "acquire_source" and not ctx.registry.has_capability(name)):
        raise ToolError("provider_unavailable", f"当前没有可用 {name} 数据供应商")
    if name == 'get_domestic_dataset':
        advertised = next((item for item in research_tool_schemas(ctx)
                           if item['function']['name'] == name), None)
        if advertised is None:
            raise ToolError('provider_unavailable', '当前没有可用国内数据能力')
        _validate(args, advertised)
    _deadline(ctx)
    try:
        if name == "acquire_source":
            return _acquire(ctx, args)
        kwargs = dict(args)
        if name != "resolve_entities":
            kwargs["cutoff_date"] = _cutoff(ctx)
        if name == "get_financial_metrics":
            with db_conn(ctx.db_path) as conn:
                job = conn.execute("SELECT period_start,period_end FROM jobs WHERE id=?", (ctx.job_id,)).fetchone()
            if job:
                for key in ("period_start", "period_end"):
                    if job[key]:
                        kwargs.setdefault(key, job[key])
        if name == 'get_domestic_dataset':
            with db_conn(ctx.db_path) as conn:
                job = conn.execute('SELECT period_start,period_end FROM jobs WHERE id=?', (ctx.job_id,)).fetchone()
            if job:
                for parameter, job_key in (('start_date', 'period_start'), ('end_date', 'period_end')):
                    if job[job_key]:
                        kwargs.setdefault(parameter, job[job_key])
            if kwargs.get('start_date') and kwargs.get('end_date') and kwargs['start_date'] > kwargs['end_date']:
                raise ToolError('invalid_params', '查询日期与研究默认期间冲突，请明确起止日期')
        result = getattr(ctx.registry, name)(**kwargs)
        _deadline(ctx)
        if not isinstance(result, dict):
            raise ToolError("provider_error", "供应商返回格式错误")
        if result.get('ok') is False:
            return result
        for discovered in result.get("results", []):
            if isinstance(discovered, dict):
                url = discovered.get("url") or discovered.get("source_url")
                if isinstance(url, str):
                    ctx.discovered_sources[url] = dict(discovered)
                    canonical_cninfo = _cninfo_fixed_url(url)
                    if canonical_cninfo:
                        ctx.discovered_sources[canonical_cninfo] = dict(discovered)
                        discovered['acquisition_note'] = '可直接获取官方PDF原文；HTTP链接将按同一路径升级为HTTPS。'
        if name in {'get_financial_metrics', 'get_domestic_dataset'}:
            from ..research_store import store_financial_records
            result = dict(result)
            result["records"] = store_financial_records(
                ctx.db_path, ctx.job_id, result.get("records", []), deadline=ctx.deadline)
        return {**result, "ok": True}
    except ToolError:
        raise
    except Exception as e:
        # 供应商和摄取异常均使用稳定结构。只暴露公开错误，不附堆栈/请求头。
        raise ToolError(getattr(e, "code", "provider_error"),
                        getattr(e, "message", "公开数据获取失败，请查看执行日志")) from e
