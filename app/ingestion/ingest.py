"""摄取服务：上传文件 / URL 导入 → sources + chunks + FTS 索引。"""
import hashlib
import json
import time
import uuid

from ..db import db_conn, utcnow_iso
from ..search.index import index_chunk
from ..search.dense import enqueue_source
from . import pdfs, texts
from .chunker import build_chunks, split_paragraphs
from .html_tables import HtmlParseError, parse_html_source
from .security import ALLOWED_URL_CONTENT_TYPES, validate_upload_filename
from .urlfetch import FetchedPage, fetch_public_page


class IngestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _new_source_id() -> str:
    return "S" + uuid.uuid4().hex[:10]


def _stamp_paragraphs(paragraphs, *, raw_data=None, parser_version='text_v1'):
    raw_hash = hashlib.sha256(raw_data).hexdigest() if raw_data is not None else None
    for paragraph in paragraphs:
        metadata = paragraph.metadata
        metadata.setdefault('parser_version', metadata.get('parser', parser_version))
        metadata['content_sha256'] = raw_hash
        metadata['identity_kind'] = 'raw_material' if raw_data is not None else 'text_identity'
        metadata['raw_snapshot_saved'] = False
        metadata.setdefault('table_structure', 'parsed' if metadata.get('tables') and all(
            table.get('structure_status') == 'parsed' for table in metadata['tables'])
            else 'unknown' if metadata.get('tables') or metadata.get('format') == 'pdf' else 'not_present')


def _store_source(conn, *, source_id, kind, name, url, publish_date,
                  content_hash, status, error, size_bytes, paragraphs) -> int:
    chunks = build_chunks(paragraphs)
    conn.execute(
        "INSERT INTO sources(id, kind, name, url, publish_date, fetched_at, content_hash,"
        " status, error, size_bytes, chunk_count, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_id, kind, name, url, publish_date, utcnow_iso(), content_hash,
         status, error, size_bytes, len(chunks), utcnow_iso()),
    )
    for seq, ch in enumerate(chunks, 1):
        cur = conn.execute(
            "INSERT INTO chunks(source_id, seq, page, para_start, para_end,"
            " char_start, char_end, text, metadata_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (source_id, seq, ch.page, ch.para_start, ch.para_end,
             ch.char_start, ch.char_end, ch.text, json.dumps(ch.metadata, ensure_ascii=False)),
        )
        index_chunk(conn, cur.lastrowid, ch.text)
    return len(chunks)


def _find_by_hash(conn, content_hash: str):
    return conn.execute(
        "SELECT * FROM sources WHERE content_hash=? AND status='ready' LIMIT 1",
        (content_hash,),
    ).fetchone()


def _index_ingested(db_path, result, settings):
    if settings and (getattr(settings, 'document_search_backend', 'fts5') == 'dense'
                     or getattr(settings, 'bge_m3_model_dir', '')):
        state = enqueue_source(db_path, result['source_id'], settings)
        result['embedding_index'] = state
    return result


def ingest_upload(db_path, filename: str, data: bytes, *, max_bytes: int, settings=None) -> dict:
    result = _ingest_upload(db_path, filename, data, max_bytes=max_bytes)
    return _index_ingested(db_path, result, settings)


def _ingest_upload(db_path, filename: str, data: bytes, *, max_bytes: int) -> dict:
    """处理一份上传材料。解析失败也会落一条 status=failed 的来源记录，便于展示处理状态。"""
    try:
        clean = validate_upload_filename(
            filename, texts.SUPPORTED_EXTS | {".pdf"})
    except Exception as e:
        raise IngestError("unsupported_type", str(e))

    if len(data) == 0:
        raise IngestError("empty_file", "上传文件为空")
    if len(data) > max_bytes:
        raise IngestError("too_large", f"文件超过大小限制（{max_bytes // 1024 // 1024}MB）")

    is_pdf = clean.lower().endswith('.pdf')
    content_hash = hashlib.sha256(pdfs.PARSER_VERSION.encode() + b'\0' + data if is_pdf else data).hexdigest()
    with db_conn(db_path) as conn:
        existing = _find_by_hash(conn, content_hash)
        if existing:
            return {"source_id": existing["id"], "name": existing["name"],
                    "status": "ready", "deduplicated": True}

        source_id = _new_source_id()
        try:
            if is_pdf:
                paragraphs = pdfs.parse_pdf_source(data)
            else:
                paragraphs = texts.parse_text_source(data)
            _stamp_paragraphs(paragraphs, raw_data=data,
                              parser_version=pdfs.PARSER_VERSION if is_pdf else 'text_v1')
            n = _store_source(conn, source_id=source_id, kind="upload", name=clean,
                              url=None, publish_date=None, content_hash=content_hash,
                              status="ready", error=None, size_bytes=len(data),
                              paragraphs=paragraphs)
            return {"source_id": source_id, "name": clean, "status": "ready",
                    "chunk_count": n, "deduplicated": False}
        except (pdfs.ScannedPdfError, pdfs.PdfParseError,
                texts.TextDecodeError, TimeoutError) as e:
            conn.execute(
                "INSERT INTO sources(id, kind, name, url, publish_date, fetched_at,"
                " content_hash, status, error, size_bytes, chunk_count, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, "upload", clean, None, None, utcnow_iso(), content_hash,
                 "failed", str(e), len(data), 0, utcnow_iso()),
            )
            # The error leaves this context via an exception, so persist the
            # visible failure explicitly before db_conn closes its transaction.
            conn.commit()
            raise IngestError("parse_failed", str(e)) from e


def ingest_url(db_path, url: str, *, timeout: float, max_bytes: int,
               deadline: float | None = None, sec_user_agent: str | None = None, settings=None) -> dict:
    """自动获取公开 HTML/文本/PDF，返回本次获取的元数据及存储来源 ID。

    重复内容复用索引；URL 和发布日期仍属于本次获取，调用者应单独记下来源
    获取记录，避免把第二个 URL 的元数据误归给原存储来源。
    """
    try:
        fetch_options = {"timeout": timeout, "max_bytes": max_bytes}
        if deadline is not None:
            fetch_options["deadline"] = deadline
        if sec_user_agent:
            fetch_options["sec_user_agent"] = sec_user_agent
        page = fetch_public_page(url, **fetch_options)
    except Exception as e:
        raise IngestError("fetch_failed", str(e)) from e
    return ingest_fetched_document(db_path, page, max_bytes=max_bytes, deadline=deadline, settings=settings)


def ingest_fetched_document(db_path, page: FetchedPage, *, max_bytes: int,
                            deadline: float | None = None, settings=None) -> dict:
    result = _ingest_fetched_document(db_path, page, max_bytes=max_bytes, deadline=deadline)
    return _index_ingested(db_path, result, settings)


def _ingest_fetched_document(db_path, page: FetchedPage, *, max_bytes: int,
                             deadline: float | None = None) -> dict:
    """只解析与保存已由受限供应商获取的材料；本函数不发网络请求。

    供应商固定域名策略与公开 URL 的 SSRF 策略分别由各自获取层负责，解析、
    去重和获取元数据使用相同逻辑。可选 deadline 约束 PDF 解析及保存入口。
    """
    source_id = _new_source_id()
    if page.content_type not in ALLOWED_URL_CONTENT_TYPES:
        raise IngestError("unsupported_type", "不支持的材料内容类型")

    if deadline is not None and time.monotonic() >= deadline:
        raise IngestError("fetch_failed", "公开材料获取已超过任务总时限")
    data = page.raw_content or page.text.encode("utf-8")
    if max_bytes <= 0 or len(data) > max_bytes or len(page.text.encode("utf-8")) > max_bytes:
        raise IngestError("too_large", "材料超过大小限制")
    # 原始 HTML/PDF 以解析版本隔离去重，防止复用旧版缺少结构的证据。
    is_pdf = page.content_type in {"application/pdf", "application/x-pdf"}
    is_raw_html = page.content_type in {'text/html', 'application/xhtml+xml'} and bool(page.raw_content)
    html_document = None
    if is_raw_html:
        try:
            html_document = parse_html_source(page.raw_content, deadline=deadline)
        except (HtmlParseError, TimeoutError) as e:
            raise IngestError('parse_failed', str(e)) from e
    document_text = html_document.text if html_document else page.text
    if not is_pdf and not document_text.strip():
        raise IngestError("parse_failed", "材料没有可提取的文本")
    identity = pdfs.PARSER_VERSION.encode() + b'\0' + data if is_pdf else b'html_table_v1\0' + page.raw_content if is_raw_html else document_text.encode('utf-8')
    content_hash = hashlib.sha256(identity).hexdigest()
    name = page.title or (html_document.title if html_document else None) or page.final_url
    acquisition = {"name": name, "url": page.final_url,
                   "fetched_url": page.final_url, "publish_date": page.publish_date,
                   "content_type": page.content_type, "status": "ready"}
    with db_conn(db_path) as conn:
        existing = _find_by_hash(conn, content_hash)
        if existing:
            return {**acquisition, "source_id": existing["id"],
                    "stored_name": existing["name"],
                    "chunk_count": existing["chunk_count"], "deduplicated": True}
        try:
            if is_pdf:
                paragraphs = pdfs.parse_pdf_source(data, deadline=deadline)
            elif html_document:
                paragraphs = html_document.paragraphs
            else:
                paragraphs = split_paragraphs(page.text, page=None)
                if page.content_type in {'text/html', 'application/xhtml+xml'}:
                    for paragraph in paragraphs:
                        paragraph.metadata = {'format': 'html', 'parser': 'plain_text_fallback',
                                              'table_structure': 'unknown', 'tables': []}
            _stamp_paragraphs(paragraphs, raw_data=page.raw_content or None,
                              parser_version=pdfs.PARSER_VERSION if is_pdf else 'text_v1')
        except (pdfs.ScannedPdfError, pdfs.PdfParseError, HtmlParseError, TimeoutError) as e:
            raise IngestError("parse_failed", str(e)) from e
        if deadline is not None and time.monotonic() >= deadline:
            raise IngestError("fetch_failed", "公开材料解析已超过任务总时限")
        n = _store_source(conn, source_id=source_id, kind="url", name=name,
                          url=page.final_url, publish_date=page.publish_date,
                          content_hash=content_hash, status="ready", error=None,
                          size_bytes=len(data),
                          paragraphs=paragraphs)
        return {**acquisition, "source_id": source_id,
                "chunk_count": n, "deduplicated": False}


def delete_source(db_path, source_id: str) -> bool:
    with db_conn(db_path) as conn:
        rows = conn.execute("SELECT id FROM chunks WHERE source_id=?", (source_id,)).fetchall()
        if rows:
            conn.execute(
                f"DELETE FROM chunks_fts WHERE chunk_id IN ({','.join('?' * len(rows))})",
                [r["id"] for r in rows])
        cur = conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
        return cur.rowcount > 0


def source_overview(db_path) -> list[dict]:
    with db_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT id, kind, name, url, publish_date, fetched_at, status, error,"
            " size_bytes, chunk_count, substr(content_hash,1,12) AS hash12, created_at"
            " FROM sources ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
