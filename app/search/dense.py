"""SQLite float32 embeddings and exact cosine ranking over authorized chunks."""
import hashlib
import json
import logging
from queue import Queue
from threading import Lock, Thread
import time
import uuid

from ..db import db_conn, utcnow_iso
from . import bge_m3
from .bge_m3 import DIMENSION, DenseError, model_version

_LOG = logging.getLogger(__name__)
_QUEUE = Queue()
_QUEUE_LOCK = Lock()
_SCHEDULED = set()
_WORKER = None


def _input(row):
    metadata = json.loads(row['metadata_json'] or '{}')
    section = metadata.get('section') or {}
    names = [section['name']] if section.get('name') and section.get('explicit') is True else []
    for table in metadata.get('tables', []):
        reference = table.get('continuation', {})
        name = reference['statement'] if reference.get('status') == 'confirmed' else (
            table.get('caption') if table.get('structure_status') == 'parsed' else None)
        if name:
            names.append(name)
    return '\n'.join([*dict.fromkeys(names), row['text']])


def _normalized(vectors, count):
    try:
        import numpy as np
    except ImportError as error:
        raise DenseError('dense_model_unavailable', '请安装 requirements-dense.txt') from error
    data = np.asarray(vectors, dtype='<f4')
    if data.shape != (count, DIMENSION) or not np.isfinite(data).all():
        raise DenseError('dense_invalid_vectors', 'BGE-M3 输出维数或数值无效')
    norms = np.linalg.norm(data, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or (norms <= 0).any():
        raise DenseError('dense_invalid_vectors', 'BGE-M3 输出的向量范数无效')
    return data / norms


def _status(conn, source_id, version, attempt, state, *, error=None):
    conn.execute('UPDATE embedding_builds SET status=?, error=?, updated_at=?'
                 ' WHERE source_id=? AND model_version=? AND attempt=?',
                 (state, error, utcnow_iso(), source_id, version, attempt))


def build_source(db_path, source_id, settings, *, deadline=None):
    version = model_version(settings.bge_m3_device)
    attempt = uuid.uuid4().hex
    started = time.monotonic()
    with db_conn(db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if not conn.execute("SELECT 1 FROM sources WHERE id=? AND status='ready'", (source_id,)).fetchone():
            raise DenseError('source_unavailable', '材料不存在或未完成解析')
        conn.execute('INSERT INTO embedding_builds VALUES (?,?,?,?,?,?)'
                     ' ON CONFLICT(source_id,model_version) DO UPDATE SET'
                     ' attempt=excluded.attempt,status=excluded.status,error=NULL,updated_at=excluded.updated_at',
                     (source_id, version, attempt, 'building', None, utcnow_iso()))
    try:
        with db_conn(db_path) as conn:
            chunks = conn.execute('SELECT c.id,c.text,c.metadata_json,e.input_sha256,e.vector_status'
                                  ' FROM chunks c LEFT JOIN (SELECT chunk_id,input_sha256,length(vector) AS vector_status'
                                  ' FROM chunk_embeddings WHERE model_version=?) e ON e.chunk_id=c.id'
                                  ' WHERE c.source_id=? ORDER BY c.id', (version, source_id)).fetchall()
        pending = []
        for chunk in chunks:
            text = _input(chunk)
            fingerprint = hashlib.sha256(text.encode()).hexdigest()
            if chunk['input_sha256'] != fingerprint or chunk['vector_status'] != DIMENSION * 4:
                pending.append((chunk, text, fingerprint))
        # Chunks of similar length share a batch to reduce attention over padding.
        pending.sort(key=lambda item: len(item[1]))
        batch_size = settings.bge_m3_batch_size
        for offset in range(0, len(pending), batch_size):
            bge_m3.ensure_time(deadline)
            batch = pending[offset:offset + batch_size]
            encoded = _normalized(bge_m3.encode(settings, [text for _, text, _ in batch], deadline), len(batch))
            with db_conn(db_path) as conn:
                conn.execute('BEGIN IMMEDIATE')
                own = conn.execute('SELECT attempt FROM embedding_builds WHERE source_id=? AND model_version=?',
                                   (source_id, version)).fetchone()
                if not own or own['attempt'] != attempt:
                    raise DenseError('dense_build_superseded', '材料或当前索引构建已被替换')
                for (chunk, _, fingerprint), vector in zip(batch, encoded):
                    saved = conn.execute('INSERT OR REPLACE INTO chunk_embeddings'
                                         ' SELECT id,?,?,? FROM chunks WHERE id=? AND source_id=?'
                                         ' AND text=? AND metadata_json=?',
                                         (version, fingerprint, vector.astype('<f4', copy=False).tobytes(),
                                          chunk['id'], source_id, chunk['text'], chunk['metadata_json']))
                    if saved.rowcount != 1:
                        raise DenseError('dense_chunk_changed', '编码时材料块已变化，请重新补建')
        with db_conn(db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            missing = _missing(conn, [source_id], version)
            if missing:
                raise DenseError('dense_index_incomplete', '材料发生变化，索引仍有缺块')
            _status(conn, source_id, version, attempt, 'ready')
    except Exception as error:
        code = error.code if isinstance(error, DenseError) else 'dense_index_failed'
        with db_conn(db_path) as conn:
            _status(conn, source_id, version, attempt, 'failed', error=f'{code}: {error}'[:500])
        raise
    return {'source_id': source_id, 'model_version': version, 'chunks': len(chunks),
            'encoded': len(pending), 'elapsed_ms': round((time.monotonic() - started) * 1000, 2)}


def _worker():
    while True:
        key, settings = _QUEUE.get()
        try:
            build_source(key[0], key[1], settings)
        except Exception:
            _LOG.exception('Dense indexing failed for %s', key[1])
        finally:
            with _QUEUE_LOCK:
                _SCHEDULED.remove(key)
            _QUEUE.task_done()


def enqueue_source(db_path, source_id, settings):
    """Called after ingestion commits. Restart resumes queued/in-flight work."""
    global _WORKER
    version = model_version(settings.bge_m3_device)
    key = str(db_path), source_id, version
    with _QUEUE_LOCK:
        if key in _SCHEDULED:
            return "building"
        with db_conn(db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not _missing(conn, [source_id], version):
                return "ready"
            conn.execute("INSERT INTO embedding_builds VALUES (?,?,NULL,'queued',NULL,?)"
                         " ON CONFLICT(source_id,model_version) DO UPDATE SET"
                         " attempt=NULL,status='queued',error=NULL,updated_at=excluded.updated_at",
                         (source_id, version, utcnow_iso()))
        _SCHEDULED.add(key)
        _QUEUE.put((key, settings))
        if _WORKER is None:
            _WORKER = Thread(target=_worker, name='bge-m3-index', daemon=True)
            _WORKER.start()
    return "queued"


def resume_builds(settings):
    version = model_version(settings.bge_m3_device)
    with db_conn(settings.db_path) as conn:
        sources = [row[0] for row in conn.execute(
            "SELECT source_id FROM embedding_builds WHERE model_version=? AND status IN ('queued','building')",
            (version,))]
    for source_id in sources:
        enqueue_source(settings.db_path, source_id, settings)


def _missing(conn, scope, version):
    return conn.execute(
        f'''SELECT c.source_id, count(*) AS missing, b.status, b.error FROM chunks c
            LEFT JOIN chunk_embeddings e ON e.chunk_id=c.id AND e.model_version=?
            LEFT JOIN embedding_builds b ON b.source_id=c.source_id AND b.model_version=?
            WHERE c.source_id IN ({','.join('?' for _ in scope)}) AND (e.chunk_id IS NULL OR length(e.vector)<>?)
            GROUP BY c.source_id''', (version, version, *scope, DIMENSION * 4)).fetchall()


def search(conn, query, scope, limit, settings, deadline=None):
    started = time.monotonic()
    version = model_version(settings.bge_m3_device)
    trace = {'backend': 'dense', 'model_version': version, 'candidate_count': 0}
    try:
        if not scope:
            return [], trace
        bge_m3.ensure_time(deadline)
        conn.execute('BEGIN')
        missing = _missing(conn, scope, version)
        if missing:
            trace['index'] = [dict(row) for row in missing]
            failed = any(row['status'] == 'failed' for row in missing)
            raise DenseError('dense_index_failed' if failed else 'dense_index_incomplete',
                             '任务范围内有材料向量构建失败' if failed else '任务范围内有材料尚未完成向量索引')
        vectors = conn.execute(
            f'''SELECT c.id,e.vector FROM chunks c JOIN chunk_embeddings e ON c.id=e.chunk_id
                WHERE c.source_id IN ({','.join('?' for _ in scope)}) AND e.model_version=?
                ORDER BY c.id''', (*scope, version)).fetchall()
        trace['candidate_count'] = len(vectors)
        if not vectors:
            return [], trace
        query_vector = _normalized(bge_m3.encode(settings, [query], deadline), 1)[0]
        import numpy as np
        ids = np.array([row['id'] for row in vectors], dtype=np.int64)
        matrix = np.frombuffer(b''.join(row['vector'] for row in vectors), dtype='<f4').reshape(-1, DIMENSION)
        norms = np.linalg.norm(matrix, axis=1)
        if not np.isfinite(norms).all() or not np.allclose(norms, 1, atol=1e-4):
            raise DenseError('dense_invalid_vectors', 'SQLite 向量损坏或未归一化')
        scores = matrix @ query_vector
        ranked = ids[np.argsort(-scores, kind='stable')[:limit]].tolist()
        bge_m3.ensure_time(deadline)
        rows = conn.execute(f"SELECT * FROM chunks WHERE id IN ({','.join('?' for _ in ranked)})", ranked)
        by_id = {row['id']: row for row in rows}
        trace['returned_chunk_ids'] = ranked
        return [by_id[chunk_id] for chunk_id in ranked], trace
    except DenseError as error:
        error.trace = trace
        raise
    finally:
        trace['elapsed_ms'] = round((time.monotonic() - started) * 1000, 2)
