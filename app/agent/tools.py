"""Agent 工具：search_documents / read_source / calculate。

统一的参数（JSON Schema）、返回格式与错误类型：
- 成功：{"ok": true, ...数据}
- 失败：{"ok": false, "error": {"code": "...", "message": "..."}}
"""
import json
import time
import uuid

from ..db import db_conn, utcnow_iso
from ..ingestion.pdf_continuations import resolve_continuation
from ..search import dense
from ..search.bge_m3 import DenseError
from ..search.index import make_snippet
from ..search.retrieval import retrieve_chunks
from .calc import CalcError, evaluate

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": (
                "在当前任务授权的材料中检索相关片段。"
                "返回匹配片段、来源 ID、chunk_id 及位置（页码/段落），供后续 read_source 或引用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题或关键词，1-200 字符",
                              "minLength": 1, "maxLength": 200},
                    "source_id": {"type": "string",
                                  "description": "可选：只在指定来源内检索"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20,
                              "default": 8, "description": "返回条数上限，默认 8"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_source",
            "description": (
                "按来源与位置读取材料原文块。可用 chunk_id 精确定位（来自检索结果），"
                "或用 page 读 PDF 某页起首块；context 控制前后相邻块数量。"
                "引用时请记录所读的 chunk_id 与原文摘录。续表的 table_continuations 标明已确认表头所在页、块、表及列映射。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "chunk_id": {"type": "integer"},
                    "page": {"type": "integer", "minimum": 1,
                             "description": "PDF 页码（无 chunk_id 时使用）"},
                    "context": {"type": "integer", "minimum": 0, "maximum": 3,
                                "default": 1, "description": "前后相邻块数，默认 1"},
                },
                "required": ["source_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": (
                "执行精确十进制受限运算。普通除法不转换单位；金额换算必须显式指定output_unit。"
                "inputs 中提供带可选单位的具名数值。返回 calc_id、公式、输入与结果；"
                "报告中类型为 calculation 的发现必须引用这里的 calc_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string",
                                   "description": "算术表达式，如 (a+b)/c 或 sqrt(x)"},
                    "inputs": {
                        "type": "object",
                        "description": "财务变量优先{fact_id}（已verified原文事实）或{data_id}（供应商记录），复制ID。旧{value,unit,citation}只做原文数字核对，不构成完整财务维度绑定；裸数不能作为财务证据。",
                        "additionalProperties": True,
                    },
                    "output_unit": {"type": "string", "description": "显式金额单位转换，如元→亿元；后端验证同币种。除以一亿仍是普通除法。"},
                    "display_precision": {"type": "integer", "minimum": 0, "maximum": 18,
                                          "description": "展示小数位，精确运算结果独立保存"},
                    "rounding": {"type": "string", "enum": ["ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_DOWN"],
                                 "description": "显式展示舍入规则，默认ROUND_HALF_UP"},
                },
                "required": ["expression"],
                "additionalProperties": False,
            },
        },
    },
]

FACT_TOOL_SCHEMA = {'type': 'function', 'function': {'name': 'register_financial_fact',
    'description': '将原文数字登记为FinancialFact。raw_number逐字取自原文，单位不换算；entity/metric/期间必须可从原文或真实表头确定。HTML及文本型PDF表格使用read_source中真实的cell.table_id/cell_id；PDF引用保留page，excerpt必须包含目标数值所在行。返回verified才可用于计算/报告；pending说明含糊，不能当已核验。',
    'parameters': {'type': 'object', 'properties': {
        'entity': {'type': 'string'}, 'metric': {'type': 'string'}, 'raw_number': {'type': 'string'},
        'unit': {'type': 'string'}, 'currency': {'type': 'string'},
        'period_start': {'type': 'string'}, 'period_end': {'type': 'string'},
        'scope': {'type': 'string', 'enum': ['合并', '合并归母', '母公司']},
        'citation': {'type': 'object', 'properties': {'source_id': {'type': 'string'},
            'chunk_id': {'type': 'integer'}, 'excerpt': {'type': 'string'}, 'page': {'type': 'integer'}},
            'required': ['source_id', 'chunk_id', 'excerpt'], 'additionalProperties': False},
        'cell': {'type': 'object', 'properties': {'table_id': {'type': 'string'}, 'cell_id': {'type': 'string'},
            'row': {'type': 'integer'}, 'column': {'type': 'integer'}}, 'required': ['table_id', 'cell_id'], 'additionalProperties': False}},
        'required': ['entity', 'metric', 'raw_number', 'unit', 'citation'], 'additionalProperties': False}}}


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ToolContext:
    """单个任务的工具执行上下文：材料范围、读取预算、计算记录。"""

    def __init__(self, db_path, job_id: str, source_ids: list[str],
                 read_budget: int, *, settings=None, registry=None, deadline=None,
                 context_deadline=None, runtime=None):
        self.db_path = db_path
        self.job_id = job_id
        self.source_ids = source_ids
        self.read_budget = read_budget
        self.read_count = 0
        self.settings = settings
        self.registry = registry
        self.runtime = runtime
        self.deadline = deadline
        # Local context persistence may remain available in a report reserve
        # after evidence acquisition has stopped. None follows deadline.
        self.context_deadline = context_deadline
        self.discovered_sources = {}

    def scope(self) -> list[str]:
        return [s["id"] for s in self.sources()]

    def sources(self) -> list[dict]:
        """任务登记是唯一材料范围；工具上下文不缓存动态材料。"""
        with db_conn(self.db_path) as conn:
            if conn.execute("SELECT id FROM jobs WHERE id=?", (self.job_id,)).fetchone():
                from ..research_store import get_job_scope
                sources, _ = get_job_scope(conn, self.job_id)
                return sources
        # 保留独立工具测试/尚未建立任务的旧调用兼容。
        with db_conn(self.db_path) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(self.source_ids))})",
                self.source_ids).fetchall()]

    def record_calculation(self, result, input_evidence=None) -> str:
        # calculations.id 是全库主键，不能在每个任务中重新从 C1 计数。
        calc_id = "C" + uuid.uuid4().hex
        with db_conn(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise ToolError("deadline_exceeded", "任务总时限已到，不保存迟到计算")
            job = conn.execute("SELECT status,cancel_requested FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            if job and (job["cancel_requested"] or job["status"] != "running"):
                raise ToolError("job_not_running", "任务已取消或结束，不保存迟到计算")
            conn.execute(
                "INSERT INTO calculations(id, job_id, expression, inputs_json,"
                " result, unit, created_at, input_evidence_json, numeric_version, result_metadata_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (calc_id, self.job_id, result.expression,
                 json.dumps(result.evaluated_inputs, ensure_ascii=False),
                 result.text, result.unit, utcnow_iso(),
                 json.dumps(input_evidence or {}, ensure_ascii=False), 'decimal-calc-v3',
                 json.dumps(result.to_record(), ensure_ascii=False)),
            )
        return calc_id


def _source_row(conn, source_id: str):
    return conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()


def _tool_search_documents(ctx: ToolContext, args: dict) -> dict:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ToolError("invalid_params", "query 必须是非空字符串")
    if len(query) > 200:
        raise ToolError("invalid_params", "query 最多 200 字符")
    limit = args.get("limit", 8)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 20):
        raise ToolError("invalid_params", "limit 必须是 1-20 的整数")
    scope_sources = ctx.sources()
    scope = [s["id"] for s in scope_sources]
    if args.get("source_id") is not None:
        sid = args["source_id"]
        if not isinstance(sid, str) or sid not in scope:
            raise ToolError("invalid_params",
                            f"source_id 不在当前任务材料范围内：{sid!r}")
        scope = [sid]

    backend = getattr(ctx.settings, 'document_search_backend', 'fts5')
    started = time.monotonic()
    with db_conn(ctx.db_path) as conn:
        if backend == 'dense':
            try:
                rows, search_trace = dense.search(conn, query, scope, limit, ctx.settings, ctx.deadline)
            except DenseError as error:
                return {'ok': False, 'error': {'code': error.code, 'message': str(error)}, 'search_trace': error.trace}
            tokens = []
        else:
            rows, tokens, search_trace = retrieve_chunks(conn, query, scope, limit)
            search_trace.update(backend='fts5', model_version=None,
                                candidate_count=search_trace.get('candidate_count', len(rows)),
                                elapsed_ms=round((time.monotonic() - started) * 1000, 2))
        sources = {r["id"]: r for r in scope_sources}
        results = []
        for r in rows:
            src = sources.get(r["source_id"])
            results.append({
                "source_id": r["source_id"],
                "source_name": src["name"] if src else "",
                "publish_date": src["publish_date"] if src else None,
                "chunk_id": r["id"],
                "page": r["page"],
                "paragraph": f"{r['para_start']}-{r['para_end']}",
                "snippet": make_snippet(r["text"], tokens),
            })
    return {"ok": True, "total": len(results), "results": results,
            "search_trace": search_trace,
            "note": "结果仅为候选，实体、期间、单位和表头须继续回读核对。"}


def _locate_chunk(conn, source_id: str, args: dict):
    chunk_id = args.get("chunk_id")
    if chunk_id is not None:
        if isinstance(chunk_id, bool) or not isinstance(chunk_id, int):
            raise ToolError("invalid_params", "chunk_id 必须是整数")
        row = conn.execute(
            "SELECT * FROM chunks WHERE id=? AND source_id=?",
            (chunk_id, source_id)).fetchone()
        if row is None:
            raise ToolError("invalid_params",
                            f"chunk_id={chunk_id} 不存在或不属于来源 {source_id}")
        return row
    page = args.get("page")
    if page is not None:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ToolError("invalid_params", "page 必须是 ≥1 的整数")
        row = conn.execute(
            "SELECT * FROM chunks WHERE source_id=? AND page=? ORDER BY seq LIMIT 1",
            (source_id, page)).fetchone()
        if row is None:
            raise ToolError("invalid_params", f"来源 {source_id} 没有第 {page} 页")
        return row
    row = conn.execute(
        "SELECT * FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
        (source_id,)).fetchone()
    if row is None:
        raise ToolError("invalid_params", f"来源 {source_id} 没有可读内容")
    return row


def _tool_read_source(ctx: ToolContext, args: dict) -> dict:
    source_id = args.get("source_id")
    scope_sources = {s["id"]: s for s in ctx.sources()}
    if not isinstance(source_id, str) or source_id not in scope_sources:
        raise ToolError("invalid_params",
                        f"source_id 缺失或不在当前任务材料范围内：{source_id!r}")
    context = args.get("context", 1)
    if isinstance(context, bool) or not isinstance(context, int) or not (0 <= context <= 3):
        raise ToolError("invalid_params", "context 必须是 0-3 的整数")

    with db_conn(ctx.db_path) as conn:
        src = scope_sources.get(source_id)
        if src is None:
            raise ToolError("invalid_params", f"来源不存在：{source_id}")
        anchor = _locate_chunk(conn, source_id, args)
        rows = conn.execute(
            "SELECT * FROM chunks WHERE source_id=? AND seq BETWEEN ? AND ?"
            " ORDER BY seq",
            (source_id, anchor["seq"] - context, anchor["seq"] + context)).fetchall()

        remaining = ctx.read_budget - ctx.read_count
        links, headers = [], {}
        ordered = sorted(rows, key=lambda row: row['id'] != anchor['id'])
        for row in ordered:
            metadata = json.loads(row['metadata_json'] or '{}')
            for table in metadata.get('tables', []):
                ref = table.get('continuation')
                if not ref:
                    continue
                link = {'chunk_id': row['id'], 'page': row['page'], 'table_id': table['table_id']}
                resolved = resolve_continuation(conn, row, metadata, table)
                if resolved:
                    header, header_table, ref = resolved
                    if header['id'] in headers or len(headers) < min(max(1, len(rows) - 1), remaining - 1):
                        headers[header['id']] = header
                        links.append({**link, 'status': 'confirmed', 'header_chunk_id': header['id'],
                                      'header_page': header['page'], 'header_table_id': header_table['table_id'],
                                      'statement': ref['statement'], 'column_mapping': ref['column_mapping']})
                    else:
                        links.append({**link, 'status': 'pending', 'reason': 'read_budget_exceeded'})
                else:
                    links.append({**link, 'status': 'pending',
                                  'reason': ref.get('reason', 'stored_reference_unconfirmed')})
        if headers:
            priority = {anchor['id']: anchor, **headers}
            priority.update((row['id'], row) for row in rows)
            rows = list(priority.values())[:min(remaining, max(2, len(rows)))]

    if ctx.read_count + len(rows) > ctx.read_budget:
        raise ToolError(
            "read_budget_exceeded",
            f"材料读取量已达上限（{ctx.read_budget} 块）。请基于已获取的信息完成报告，"
            "并在缺失材料/限制中说明未能继续核查的内容。")
    ctx.read_count += len(rows)

    chunks = [{
        "chunk_id": r["id"], "page": r["page"],
        "paragraph": f"{r['para_start']}-{r['para_end']}", "text": r["text"],
        'metadata': json.loads(r['metadata_json'] or '{}') if 'metadata_json' in r.keys() else {},
    } for r in rows]
    visible_ids = {row["id"] for row in rows}
    links = [link for link in links if link["chunk_id"] in visible_ids]
    return {"ok": True, "source_id": source_id, "source_name": src["name"],
            "publish_date": src["publish_date"], "url": src["url"],
            "anchor_chunk_id": anchor["id"], "chunks": chunks, "read_count": ctx.read_count,
            "read_budget": ctx.read_budget,
            **({"table_continuations": links} if links else {})}


def _tool_calculate(ctx: ToolContext, args: dict) -> dict:
    expression = args.get("expression")
    if not isinstance(expression, str):
        raise ToolError("invalid_params", "expression 必须是字符串")
    inputs = args.get("inputs")
    if inputs is not None and not isinstance(inputs, dict):
        raise ToolError("invalid_params", "inputs 必须是对象（变量名→数值）")
    if 'display_precision' in args and (type(args['display_precision']) is not int or not 0 <= args['display_precision'] <= 18):
        raise ToolError('invalid_params', 'display_precision必须是0-18的整数')
    if not isinstance(args.get('rounding', 'ROUND_HALF_UP'), str) or args.get('rounding', 'ROUND_HALF_UP') not in {'ROUND_HALF_UP', 'ROUND_HALF_EVEN', 'ROUND_DOWN'}:
        raise ToolError('invalid_params', 'rounding不在工具支持的展示规则中')
    input_evidence = {}
    values = {}
    for name, raw in (inputs or {}).items():
        if not isinstance(raw, dict):
            values[name] = raw
            continue
        extra = set(raw) - {"value", "unit", "data_id", "fact_id", "citation"}
        if extra:
            raise ToolError("invalid_params", "不支持的计算输入字段：" + ", ".join(sorted(extra)))
        if raw.get('fact_id') and raw.get('data_id'):
            raise ToolError('invalid_evidence', '每个计算变量只能绑定一个fact_id或data_id')
        value, unit = raw.get("value"), raw.get("unit", "")
        evidence = {}
        currency = None
        if 'fact_id' in raw:
            from ..financial_facts import verify_financial_fact
            with db_conn(ctx.db_path) as conn:
                status, why, fact = verify_financial_fact(conn, ctx.job_id, raw['fact_id'])
            if status != 'verified':
                raise ToolError('invalid_evidence', why)
            if value is None:
                value = fact.get('value_text', fact['value'])
            if 'unit' not in raw:
                unit = fact['unit']
            if not _number_equal(value, fact['value']) or unit != fact['unit']:
                raise ToolError('invalid_evidence', f'输入 {name} 与fact_id数值/单位不一致')
            currency = fact.get('currency')
            evidence['fact_id'] = raw['fact_id']
        if "data_id" in raw:
            from .verify import _check_data_citation
            with db_conn(ctx.db_path) as conn:
                status, why, record = _check_data_citation(
                    conn, ctx.job_id, {"data_id": raw["data_id"]}, set(ctx.scope()))
            if status != "verified":
                raise ToolError("invalid_evidence", why)
            if value is None:
                value = record.get("value_text", record["value"])
            if "unit" not in raw:
                unit = record.get("unit") or ""
            if not _number_equal(value, record["value"]) or unit != (record.get("unit") or ""):
                raise ToolError("invalid_evidence", f"输入 {name} 与 data_id 的数值或单位不一致")
            currency = record.get('currency')
            # Typed legacy providers may already have used binary floats. Their
            # stored decimal spelling remains a compatibility value, not proof
            # that the original source precision can be recovered.
            evidence['source_number_version'] = record.get('number_version', 'legacy-source-precision-unknown')
            from ..financial_facts import decimal_number
            value = format(decimal_number(value), 'f')
            evidence["data_id"] = raw["data_id"]
        if "citation" in raw:
            from .verify import _check_citation
            with db_conn(ctx.db_path) as conn:
                status, why = _check_citation(conn, set(ctx.scope()), raw["citation"])
            if status != "verified":
                raise ToolError("invalid_evidence", why)
            from ..financial_facts import check_document_number
            with db_conn(ctx.db_path) as conn:
                numeric_status, why = check_document_number(conn, set(ctx.scope()), raw['citation'], value, unit)
            if numeric_status != 'verified':
                raise ToolError('invalid_evidence', why)
            evidence["citation"] = raw["citation"]
            evidence['binding_status'] = 'legacy_numeric_only'
        values[name] = {"value": value, "unit": unit, **({'currency': currency} if currency else {})}
        if evidence:
            input_evidence[name] = evidence
    try:
        result = evaluate(expression, values, **{key: args[key] for key in
                          ('output_unit', 'display_precision', 'rounding') if key in args})
    except CalcError as e:
        raise ToolError(e.code, e.message)
    except (OverflowError, ValueError) as e:
        raise ToolError("invalid_params", "计算输入必须为可表示的有限数值") from e
    calc_id = ctx.record_calculation(result, input_evidence)
    return {
        "ok": True, "calc_id": calc_id, "expression": result.expression,
        "inputs": result.evaluated_inputs,
        "result": result.text, "unit": result.unit, "formatted": result.formatted,
        "numeric_version": "decimal-calc-v3", "number_version": "decimal-string-v1",
        "result_metadata": result.to_record(),
        "display_value": result.display_value, "display_unit": result.display_unit,
        "display_precision": result.display_precision, "rounding": result.rounding,
        "exact_value": result.exact_value, "precision_status": result.precision_status,
        "input_evidence": input_evidence,
    }


def _number_equal(a, b) -> bool:
    from ..financial_facts import decimal_number
    first, second = decimal_number(a), decimal_number(b)
    return first is not None and second is not None and first == second


def get_tool_schemas(ctx: ToolContext) -> list[dict]:
    from .research_tools import research_tool_schemas
    from .financial_operations import DIFFERENCE_TOOL_SCHEMA
    return TOOL_SCHEMAS + [FACT_TOOL_SCHEMA, DIFFERENCE_TOOL_SCHEMA, RESULT_TOOL_SCHEMA] + research_tool_schemas(ctx)


RESULT_TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': 'read_tool_result',
    'description': '分页读取本任务已保存的完整工具结果。result_id来自stored_result；path相对原始结果，例如/records、/rows或/chunks/0/text。preview只是展示包装，不是路径，读取记录用/records而非/preview/records。仅读取当前任务，不查询任意文件；数字仍用真实证据ID。',
    'parameters': {'type': 'object', 'properties': {
        'result_id': {'type': 'string'}, 'path': {'type': 'string', 'maxLength': 300},
        'offset': {'type': 'integer', 'minimum': 0},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20}},
        'required': ['result_id'], 'additionalProperties': False}}}


def run_tool(ctx: ToolContext, name: str, arguments_json: str | None) -> dict:
    """执行一个工具调用；始终返回结构化 dict（含 ok/error），不向模型抛异常。"""
    try:
        from .research_tools import RESEARCH_TOOL_NAMES, run_research_tool
        if name not in {"search_documents", "read_source", "calculate", "calculate_difference", "register_financial_fact", "read_tool_result"} | RESEARCH_TOOL_NAMES:
            raise ToolError("unknown_tool", f"未知工具：{name}")
        if arguments_json is not None and not isinstance(arguments_json, str):
            raise ToolError("invalid_params", "工具参数必须为 JSON 字符串")
        try:
            args = json.loads(arguments_json, **({"parse_float": str} if name == "calculate" else {})) if arguments_json else {}
        except (json.JSONDecodeError, ValueError) as e:
            raise ToolError("invalid_params", f"参数不是合法 JSON：{e}")
        if not isinstance(args, dict):
            raise ToolError("invalid_params", "参数必须是 JSON 对象")
        if name == 'read_tool_result':
            from .context import ContextError, read_result
            try:
                return read_result(ctx, args)
            except ContextError as error:
                raise ToolError('invalid_tool_result', str(error)) from None
        if name in RESEARCH_TOOL_NAMES:
            return run_research_tool(ctx, name, args)
        if name == 'calculate_difference':
            from .financial_operations import calculate_difference
            return calculate_difference(ctx, args)
        if name == 'register_financial_fact':
            from ..financial_facts import register_financial_fact
            schema = FACT_TOOL_SCHEMA['function']['parameters']
            if set(args) - set(schema['properties']) or any(key not in args for key in schema['required']):
                raise ToolError('invalid_params', '事实字段缺失或含未知字段')
            try:
                return {'ok': True, **register_financial_fact(ctx.db_path, ctx.job_id, args, ctx.deadline)}
            except (ValueError, TypeError) as error:
                raise ToolError('invalid_evidence', str(error)) from error
        allowed = {
            "search_documents": {"query", "source_id", "limit"},
            "read_source": {"source_id", "chunk_id", "page", "context"},
            "calculate": {"expression", "inputs", "output_unit", "display_precision", "rounding"},
        }[name]
        extra = set(args) - allowed
        if extra:
            raise ToolError("invalid_params", "不支持的工具参数：" + ", ".join(sorted(extra)))
        if name == "search_documents":
            return _tool_search_documents(ctx, args)
        if name == "read_source":
            return _tool_read_source(ctx, args)
        return _tool_calculate(ctx, args)
    except ToolError as e:
        return {"ok": False, "error": {"code": e.code, "message": e.message}}


def summarize_tool_result(payload: dict) -> str:
    """生成给执行事件的结果摘要（不含大段材料原文）。"""
    if not payload.get("ok"):
        err = payload.get("error", {})
        return f"错误[{err.get('code', '?')}] {err.get('message', '')[:120]}"
    if payload.get('fact_id'):
        return f"财务事实{payload.get('status')}：{payload['fact_id']}（{payload.get('reason') or '原文数字与维度已绑定'}）"
    if 'source_id' in payload and 'admitted' in payload:
        return f"来源{'已准入' if payload['admitted'] else '未准入'}：{payload['source_id']}"
    if isinstance(payload.get('records'), list):
        return f"取得金融记录 {len(payload['records'])} 条"
    if isinstance(payload.get('entities'), list):
        return f"解析实体 {len(payload['entities'])} 个"
    if "results" in payload:
        results = payload.get('results') or []
        if results and all(isinstance(result, dict) and result.get('entity_id')
                           and not (result.get('url') or result.get('source_url')) for result in results):
            return f"解析实体 {len(results)} 个"
        return f"检索命中 {payload.get('total', len(results))} 条"
    if "chunks" in payload:
        return f"读取 {len(payload['chunks'])} 块（累计 {payload.get('read_count')}/{payload.get('read_budget')}）"
    if "calc_id" in payload:
        return f"{payload.get('expression')} = {payload.get('formatted')}"
    return "ok"
