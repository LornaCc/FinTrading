"""FastAPI 入口：材料、任务（创建/启动/查看/取消）、报告导出、静态页面。

安全要点：
- 密钥只在服务端（环境变量/.env），任何接口不回传 API Key。
- 上传在服务端强制大小上限；文件名只作展示（净化后），存储路径由服务端生成。
- 默认只监听 127.0.0.1。
"""
import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .agent import report as report_mod
from .agent.runner import start_job_thread
from .config import get_settings
from .db import add_event, db_conn, init_db, mark_interrupted_jobs, utcnow_iso
from .verification_view import CURRENT_VERIFICATION_VERSION, present_verification
from .ingestion.ingest import (IngestError, delete_source, ingest_upload,
                               ingest_url, source_overview)
from .schemas import (JobCreateRequest, UrlImportRequest, ConversationMessageRequest,
                      InvestorProfileUpdateRequest, WorkspaceOpenRequest)
from . import conversations as conversation_store
from .providers import build_provider_registry
from .research_store import (get_job_scope, seed_job_sources, list_financial_records,
                             get_financial_record)

WEB_DIR = Path(__file__).resolve().parent / "web"


def _fact_records(conn, job_id):
    from .financial_facts import get_financial_fact
    rows = conn.execute('SELECT id FROM financial_facts WHERE job_id=? ORDER BY created_at,id LIMIT 200',
                        (job_id,)).fetchall()
    return [get_financial_fact(conn, job_id, row['id']) for row in rows]


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    init_db(settings.db_path)
    if settings.document_search_backend == 'dense' or settings.bge_m3_model_dir:
        from .search.dense import resume_builds
        resume_builds(settings)
    n = mark_interrupted_jobs(settings.db_path)
    with db_conn(settings.db_path) as conn:
        waiting = conn.execute("SELECT id FROM jobs WHERE mode='chat' AND status='waiting'").fetchall()
        for row in waiting:
            conn.execute("UPDATE jobs SET status='interrupted',finished_at=?,error=? WHERE id=? AND status='waiting'",
                         (utcnow_iso(), '服务重启中断了尚未开始的回答', row['id']))
            add_event(conn, row['id'], 'job', 'interrupted', '服务重启中断了尚未开始的回答')
    if n:
        print(f"[startup] 已将 {n} 个重启前遗留的运行中任务标记为 interrupted")
    yield


app = FastAPI(title="多源研究分析 Agent MVP", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
from .portfolio_api import router as portfolio_router
app.include_router(portfolio_router)


@app.get('/portfolio')
def portfolio_workspace():
    return FileResponse(WEB_DIR / 'portfolio.html')


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get('/research')
def research_workspace():
    return FileResponse(WEB_DIR / 'research.html')


@app.post('/api/workspace/conversation')
def primary_workspace(req: WorkspaceOpenRequest):
    return conversation_store.get_primary_conversation(
        get_settings(), req.preferred_conversation_id)


@app.post('/api/conversations')
def new_conversation():
    return conversation_store.create_conversation(get_settings())


@app.get('/api/conversations')
def conversations():
    return conversation_store.list_conversations(get_settings())


@app.get('/api/conversations/{conversation_id}')
def conversation_detail(conversation_id: str):
    return conversation_store.get_conversation(get_settings(), conversation_id)


@app.get('/api/conversations/{conversation_id}/investor-profile')
def investor_profile(conversation_id: str):
    from .investor_profile import get_profile
    with db_conn(get_settings().db_path) as conn:
        if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
            raise HTTPException(404, '对话不存在')
        return {'profile': get_profile(conn, conversation_id)}


@app.get('/api/conversations/{conversation_id}/memory')
def conversation_memory(conversation_id: str):
    from .conversation_memory import read_memory
    with db_conn(get_settings().db_path) as conn:
        if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
            raise HTTPException(404, '对话不存在')
        return {'memory': read_memory(conn, conversation_id)}


@app.delete('/api/conversations/{conversation_id}/memory')
def clear_conversation_memory(conversation_id: str):
    from .conversation_memory import clear_memory
    with db_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
            raise HTTPException(404, '对话不存在')
        if conn.execute("SELECT 1 FROM conversation_messages m JOIN jobs j ON j.id=m.job_id"
                        " WHERE m.conversation_id=? AND m.role='assistant' AND j.status IN ('waiting','running')",
                        (conversation_id,)).fetchone():
            raise HTTPException(409, '当前回答仍在进行，请结束或取消后再清空话题记忆')
        return {'memory': clear_memory(conn, conversation_id)}


@app.put('/api/conversations/{conversation_id}/investor-profile')
def update_investor_profile(conversation_id: str, req: InvestorProfileUpdateRequest):
    from .investor_profile import confirm_profile
    with db_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
            raise HTTPException(404, '对话不存在')
        busy = conn.execute("SELECT 1 FROM conversation_messages m JOIN jobs j ON j.id=m.job_id"
                            " WHERE m.conversation_id=? AND m.role='assistant' AND j.status IN ('waiting','running')",
                            (conversation_id,)).fetchone()
        if busy:
            raise HTTPException(409, '当前回答仍在进行，请结束或取消后再修改投资条件')
        try:
            profile = confirm_profile(conn, conversation_id, req.fields,
                                      source_message_id=req.source_message_id)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        conn.execute('UPDATE conversations SET updated_at=? WHERE id=?', (utcnow_iso(), conversation_id))
        return {'profile': profile}


@app.post('/api/conversations/{conversation_id}/messages')
def send_conversation_message(conversation_id: str, req: ConversationMessageRequest):
    from .assistant import start_conversation_thread
    settings = get_settings()
    result = conversation_store.create_turn(settings, conversation_id, req)
    if not result.get('deduplicated'):
        start_conversation_thread(result['job_id'], settings)
    return result


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/config")
def config_info():
    """前端需要知道的配置状态。绝不包含任何密钥。"""
    s = get_settings()
    registry = build_provider_registry(s)
    providers = registry.capabilities()
    from .market import DomesticMarketProvider
    return {
        "model_configured": s.model_configured,
        "model_name": s.model_name or None,
        "model_provider": s.model_provider,
        "document_search_backend": s.document_search_backend,
        "providers": providers,
        "market_provider": DomesticMarketProvider(s).capability(),
        "domestic_data": registry.domestic.capability() if getattr(registry, 'domestic', None) else {
            'provider': 'domestic_data', 'available': False, 'reason': '国内结构化数据尚未启用'},
        "capabilities": {
            "research_scope": "public_sources_and_materials",
            "research_available": any(p['available'] for p in providers),
            "web_search": registry.has_capability('search_web'),
            "requires_sources": False,
            "citation_verification": "location_excerpt_structured_data_and_calculations",
            "verification_version": CURRENT_VERIFICATION_VERSION,
            "document_financial_facts": True,
            "structured_investor_conditions": True,
            "conversation_memory": "structured_session_v1",
            "workspace_mode": "single_primary",
            "cost_estimation_configured": (s.input_price_per_million is not None
                                            and s.output_price_per_million is not None),
        },
        "limits": {
            "max_steps": s.max_steps,
            "call_timeout_seconds": s.call_timeout,
            "total_timeout_seconds": s.total_timeout,
            "read_budget_chunks": s.read_budget,
            "upload_max_bytes": s.upload_max_bytes,
            "max_sources": s.max_sources,
            "provider_max_requests": s.provider_max_requests,
        },
        "note": "配置外部模型后，任务材料片段会发送给该模型服务；本服务只监听本地。",
    }


# ---------------- 材料 ----------------

@app.post("/api/sources/upload")
async def upload_sources(files: list[UploadFile] = File(...)):
    settings = get_settings()
    results = []
    for f in files:
        # 分块读取以强制大小上限（防伪造 Content-Length）
        chunks = []
        total = 0
        too_large = False
        while True:
            piece = await f.read(1024 * 1024)
            if not piece:
                break
            total += len(piece)
            if total > settings.upload_max_bytes:
                too_large = True
                break
            chunks.append(piece)
        if too_large:
            results.append({"filename": f.filename or "?", "status": "error",
                            "message": f"文件超过大小限制"
                                       f"（{settings.upload_max_bytes // 1024 // 1024}MB）"})
            continue
        data = b"".join(chunks)
        try:
            r = await asyncio.to_thread(ingest_upload, settings.db_path, f.filename or "file", data,
                                        max_bytes=settings.upload_max_bytes, settings=settings)
            results.append({**r, "filename": f.filename,
                            "message": "已就绪" if not r["deduplicated"]
                                      else "内容哈希重复，复用已有来源"})
        except IngestError as e:
            results.append({"filename": f.filename, "source_id": None,
                            "status": "error", "message": e.message})
    return {"results": results}


@app.post("/api/sources/import_url")
def import_url(req: UrlImportRequest):
    settings = get_settings()
    try:
        r = ingest_url(settings.db_path, req.url,
                       timeout=settings.url_fetch_timeout,
                       max_bytes=settings.url_fetch_max_bytes, settings=settings)
        return r
    except IngestError as e:
        raise HTTPException(status_code=422, detail=e.message)


@app.get("/api/sources")
def list_sources():
    return {"sources": source_overview(get_settings().db_path)}


@app.get("/api/sources/{source_id}")
def get_source(source_id: str):
    with db_conn(get_settings().db_path) as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="来源不存在")
        preview = conn.execute(
            "SELECT id, page, para_start, para_end, substr(text,1,300) AS preview"
            " FROM chunks WHERE source_id=? ORDER BY seq LIMIT 5",
            (source_id,)).fetchall()
        return {"source": dict(row), "preview": [dict(r) for r in preview]}


@app.delete("/api/sources/{source_id}")
def remove_source(source_id: str):
    if not delete_source(get_settings().db_path, source_id):
        raise HTTPException(status_code=404, detail="来源不存在")
    return {"ok": True}


@app.get("/api/chunks/{chunk_id}")
def get_chunk(chunk_id: int):
    with db_conn(get_settings().db_path) as conn:
        row = conn.execute(
            """SELECT c.*, s.name AS source_name, s.publish_date, s.url
               FROM chunks c JOIN sources s ON s.id = c.source_id WHERE c.id=?""",
            (chunk_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="文本块不存在")
        neighbors = conn.execute(
            "SELECT id FROM chunks WHERE source_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (row["source_id"], row["seq"] - 1, row["seq"] + 1)).fetchall()
        chunk = dict(row)
        chunk['metadata'] = json.loads(chunk.pop('metadata_json', '{}'))
        return {"chunk": chunk, "neighbor_ids": [r["id"] for r in neighbors]}


# ---------------- 任务 ----------------

@app.post("/api/jobs")
def create_job(req: JobCreateRequest):
    settings = get_settings()
    if len(req.source_ids) > settings.max_sources:
        raise HTTPException(status_code=422, detail=f'已选材料超过任务来源上限 {settings.max_sources}')
    if req.mode == 'research':
        caps = build_provider_registry(settings).capabilities()
        if not any(p['available'] for p in caps):
            raise HTTPException(status_code=422, detail=
                                '研究模式需要可用公开来源：配置 SEC_USER_AGENT、SEARCH_API_KEY，或安装并启用国内数据扩展；材料模式仍可使用')
    with db_conn(settings.db_path) as conn:
        rows = conn.execute(
            f"SELECT id, status, name FROM sources WHERE id IN"
            f" ({','.join('?' * len(req.source_ids))})",
            req.source_ids).fetchall()
        found = {r["id"]: r for r in rows}
        missing = [sid for sid in req.source_ids if sid not in found]
        if missing:
            raise HTTPException(status_code=422,
                                detail=f"以下来源不存在：{', '.join(missing)}")
        not_ready = [f"{r['id']}（{r['name']}）" for r in rows if r["status"] != "ready"]
        if not_ready:
            raise HTTPException(status_code=422,
                                detail=f"以下材料不可用（解析失败）：{'、'.join(not_ready)}")
        job_id = "J" + uuid.uuid4().hex[:10]
        # 创建时即计算截止日期带来的范围提示（运行时会重新计算）
        from .agent.runner import compute_scope
        _, notes = compute_scope(conn, req.source_ids, req.cutoff_date)
        conn.execute(
            "INSERT INTO jobs(id, question, dimensions, cutoff_date, source_ids_json,"
            " status, scope_note, created_at,mode,subjects_json,period_start,period_end,source_limit)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, req.question.strip(), req.dimensions and req.dimensions.strip(),
             req.cutoff_date, json.dumps(req.source_ids), "waiting",
             "\n".join(notes), utcnow_iso(), req.mode,
             json.dumps(req.subjects, ensure_ascii=False), req.period_start, req.period_end, settings.max_sources))
        seed_job_sources(conn, job_id, req.source_ids, req.cutoff_date)
        add_event(conn, job_id, "job", "created", f"任务创建：{req.question[:80]}")
    if req.autostart:
        start_job_thread(job_id)
    return {"job_id": job_id, "status": "waiting", "autostart": req.autostart}


@app.post("/api/jobs/{job_id}/start")
def start_job(job_id: str):
    with db_conn(get_settings().db_path) as conn:
        row = conn.execute("SELECT status,mode FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if row["status"] != "waiting":
            raise HTTPException(status_code=409,
                                detail=f"任务当前状态 {row['status']}，不能启动")
    if row['mode'] == 'chat':
        from .assistant import start_conversation_thread
        start_conversation_thread(job_id, get_settings())
    else:
        start_job_thread(job_id)
    return {"ok": True, "status": "running"}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    settings = get_settings()
    with db_conn(settings.db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT status,mode FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if row["status"] == "waiting":
            conn.execute(
                "UPDATE jobs SET status='cancelled', cancel_requested=1,"
                " finished_at=?, error='用户取消（启动前）' WHERE id=?",
                (utcnow_iso(), job_id))
            add_event(conn, job_id, "job", "cancelled", "任务在启动前被取消")
            status = 'cancelled'
        elif row["status"] == "running":
            # 置标记；执行线程在下一次模型/工具调用前检查并停止发起新调用
            conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            add_event(conn, job_id, "job", "cancel_requested", "收到取消请求")
            status = 'cancelling'
        else:
            raise HTTPException(status_code=409,
                                detail=f"任务已结束（{row['status']}），无需取消")
        if row['mode'] == 'chat':
            pending = conn.execute("SELECT payload_json FROM conversation_messages WHERE job_id=? AND role='assistant'", (job_id,)).fetchone()
            if pending:
                payload = json.loads(pending['payload_json'] or '{}')
                for child in payload.get('research_jobs', []):
                    child_id = child.get('job_id') if isinstance(child, dict) else None
                    if not isinstance(child_id, str):
                        continue
                    task = conn.execute("SELECT status FROM jobs WHERE id=?", (child_id,)).fetchone()
                    if task and task['status'] in {'waiting', 'running'}:
                        conn.execute("UPDATE jobs SET cancel_requested=1,status=CASE WHEN status='waiting' THEN 'cancelled' ELSE status END,"
                                     " finished_at=CASE WHEN status='waiting' THEN ? ELSE finished_at END WHERE id=? AND status IN ('waiting','running')",
                                     (utcnow_iso(), child_id))
                        add_event(conn, child_id, 'job', 'cancel_requested', '关联对话已取消，停止本研究的新调用')
        return {'ok': True, 'status': status}


@app.get("/api/jobs")
def list_jobs():
    with db_conn(get_settings().db_path) as conn:
        rows = conn.execute(
            """SELECT id, question, status, error, created_at, started_at, finished_at,
                      tool_steps, model_name, prompt_tokens, completion_tokens,
                      model_calls, prompt_cache_hit_tokens, prompt_cache_miss_tokens,
                      estimated_cost, cost_currency, cost_note,mode,provider_requests,search_credits,
                      substr(scope_note, 1, 400) AS scope_note
               FROM jobs ORDER BY created_at DESC LIMIT 100""").fetchall()
        return {"jobs": [dict(r) for r in rows]}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with db_conn(get_settings().db_path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)
        report = json.loads(job.pop("report_json")) if job.get("report_json") else None
        verification = (json.loads(job["verification_json"])
                        if job.get("verification_json") else None)
        if verification is not None:
            job.pop("verification_json")
        sources, notes = get_job_scope(conn, job_id)
        acquisitions = [dict(r) for r in conn.execute(
            'SELECT * FROM source_acquisitions WHERE job_id=? ORDER BY fetched_at,id', (job_id,)).fetchall()]
        job['subjects'] = json.loads(job.get('subjects_json') or '[]')
        return {"job": job, "report": report, "verification": present_verification(verification),
                "sources": sources, "source_acquisitions": acquisitions,
                "financial_records": list_financial_records(conn, job_id), "scope_notes": notes,
                "financial_facts": _fact_records(conn, job_id)}


@app.get('/api/jobs/{job_id}/facts/{fact_id}')
def get_document_fact(job_id: str, fact_id: str):
    from .financial_facts import verify_financial_fact
    with db_conn(get_settings().db_path) as conn:
        status, reason, record = verify_financial_fact(conn, job_id, fact_id)
        if record is None:
            raise HTTPException(404, '文档事实不存在或不属于当前任务')
        return {'fact': record, 'current_check': {'status': status, 'reason': reason}}


@app.get('/api/jobs/{job_id}/data/{data_id}')
def get_data_evidence(job_id: str, data_id: str):
    with db_conn(get_settings().db_path) as conn:
        record = get_financial_record(conn, job_id, data_id)
        if record is None:
            raise HTTPException(status_code=404, detail='数据记录不存在或不在当前任务范围内')
        return {'record': record}


@app.get('/api/jobs/{job_id}/chunks/{chunk_id}')
def get_task_chunk(job_id: str, chunk_id: int):
    with db_conn(get_settings().db_path) as conn:
        sources, _ = get_job_scope(conn, job_id)
        scope = {s['id']: s for s in sources}
        chunk = conn.execute('SELECT * FROM chunks WHERE id=?', (chunk_id,)).fetchone()
        if chunk is None or chunk['source_id'] not in scope:
            raise HTTPException(status_code=404, detail='原文块不存在或不在当前任务证据范围内')
        source = scope[chunk['source_id']]
        neighbors = conn.execute('SELECT id FROM chunks WHERE source_id=? AND seq BETWEEN ? AND ? ORDER BY seq',
                                 (chunk['source_id'], chunk['seq']-1, chunk['seq']+1)).fetchall()
        chunk_data = dict(chunk)
        chunk_data['metadata'] = json.loads(chunk_data.pop('metadata_json', '{}'))
        return {'chunk': {**chunk_data, 'source_name': source['name'], 'url': source['url'],
                          'publish_date': source['publish_date'], 'provider': source.get('origin_provider'),
                          'publisher': source.get('publisher')},
                'neighbor_ids': [n['id'] for n in neighbors]}


@app.get('/api/jobs/{job_id}/calculations/{calc_id}')
def get_calculation_evidence(job_id: str, calc_id: str):
    with db_conn(get_settings().db_path) as conn:
        row = conn.execute('SELECT * FROM calculations WHERE job_id=? AND id=?', (job_id, calc_id)).fetchone()
        if row is None or conn.execute('SELECT 1 FROM jobs WHERE id=?', (job_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail='计算不存在或不在当前任务范围内')
        calculation = dict(row)
        calculation['inputs'] = json.loads(calculation.pop('inputs_json'))
        calculation['input_evidence'] = json.loads(calculation.pop('input_evidence_json') or '{}')
        input_records = []
        input_facts = []
        seen = set()
        for origin in calculation['input_evidence'].values():
            if isinstance(origin, dict) and origin.get('data_id') and origin['data_id'] not in seen:
                record = get_financial_record(conn, job_id, origin['data_id'])
                if record:
                    input_records.append(record)
                    seen.add(origin['data_id'])
            if isinstance(origin, dict) and origin.get('fact_id') and origin['fact_id'] not in seen:
                from .financial_facts import get_financial_fact
                fact = get_financial_fact(conn, job_id, origin['fact_id'])
                if fact:
                    input_facts.append(fact)
                    seen.add(origin['fact_id'])
        return {'calculation': calculation, 'input_records': input_records, 'input_facts': input_facts}


@app.get("/api/jobs/{job_id}/events")
def job_events(job_id: str, after_id: int = 0):
    with db_conn(get_settings().db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE job_id=? AND id>? ORDER BY id LIMIT 500",
            (job_id, after_id)).fetchall()
        return {"events": [dict(r) for r in rows]}


@app.get("/api/jobs/{job_id}/report.md")
def job_report_markdown(job_id: str):
    data = _report_bundle(job_id)
    md = report_mod.report_to_markdown(
        data["report"], data["job"], data["sources"], data["verification"],
        data["calculations"], financial_records=data['financial_records'], financial_facts=data['financial_facts'])
    return Response(
        content=md, media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{job_id}-report.md"'})


@app.get("/api/jobs/{job_id}/report.json")
def job_report_json(job_id: str):
    data = _report_bundle(job_id)
    export = report_mod.build_export_json(
        data["job"], data["report"], data["verification"],
        data["sources"], data["calculations"], financial_records=data['financial_records'],
        acquisitions=data['source_acquisitions'], financial_facts=data['financial_facts'])
    return JSONResponse(
        export,
        headers={"Content-Disposition": f'attachment; filename="{job_id}-report.json"'})


def _report_bundle(job_id: str) -> dict:
    settings = get_settings()
    with db_conn(settings.db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if not job["report_json"]:
            raise HTTPException(status_code=404, detail="任务尚无报告")
        # 导出按任务的有效范围过滤（与运行时一致：截止日期排除、仅 ready），
        # 被排除的材料不会出现在“引用来源”里
        effective, _ = get_job_scope(conn, job_id)
        sources = [dict(r) for r in effective]
        calcs = [dict(r) for r in conn.execute(
            "SELECT * FROM calculations WHERE job_id=? ORDER BY id", (job_id,)).fetchall()]
        verification = (json.loads(job["verification_json"])
                        if job["verification_json"] else None)
        return {"job": dict(job), "report": json.loads(job["report_json"]),
                "sources": sources, "calculations": calcs, "verification": present_verification(verification),
                "financial_records": list_financial_records(conn, job_id),
                "financial_facts": _fact_records(conn, job_id),
                "source_acquisitions": [dict(r) for r in conn.execute(
                    'SELECT * FROM source_acquisitions WHERE job_id=? ORDER BY fetched_at,id', (job_id,)).fetchall()]}
