"""Dense storage, scope, scheduling, and real runner wiring with an encoder double."""
from dataclasses import replace
import json

import numpy as np
import pytest

from app.agent.runner import run_job
from app.agent.tools import ToolContext, run_tool
from app.assistant import run_conversation_job
from app.conversations import create_conversation, create_turn
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import delete_source, ingest_fetched_document, ingest_upload
from app.ingestion.urlfetch import FetchedPage
from app.research_store import seed_job_sources
from app.schemas import ConversationMessageRequest
from app.search import bge_m3, dense
from fake_adapter import FakeAdapter, final_response, tool_call_response
from test_assistant import MarketDouble, RegistryDouble, answer


@pytest.fixture
def dense_env(env, monkeypatch):
    settings = replace(env, document_search_backend='dense', bge_m3_batch_size=2)
    calls = []

    def encode(_settings, texts, deadline):
        # A separate writer can acquire the DB before we finish encoding.
        with db_conn(env.db_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
        calls.append(texts)
        vectors = np.zeros((len(texts), 1024), dtype=np.float32)
        for row, text in zip(vectors, texts):
            row[:2] = {'目标': (1, 0), '次级证据': (1, 1), '首选证据': (3, 1),
                       '范围外': (1, 0)}.get(text, (0, 1))
        return vectors

    monkeypatch.setattr(bge_m3, 'encode', encode)
    return settings, calls


def source(settings, text, *, automatic=False):
    return ingest_upload(settings.db_path, text + '.txt', text.encode(), max_bytes=1000,
                         settings=settings if automatic else None)


def search(settings, allowed, **arguments):
    args = {'query': '目标', **arguments}
    ctx = ToolContext(settings.db_path, 'test-scope', allowed, 400, settings=settings)
    return run_tool(ctx, 'search_documents', json.dumps(args, ensure_ascii=False))


def test_dense_scores_only_whitelisted_vectors_and_never_falls_back(dense_env):
    settings, calls = dense_env
    second, first, outside = [source(settings, name)['source_id']
                              for name in ('次级证据', '首选证据', '范围外')]
    assert search(settings, [first, second])['error']['code'] == 'dense_index_incomplete'
    assert not calls
    for sid in (first, second, outside):
        assert dense.build_source(settings.db_path, sid, settings)['encoded'] == 1
    assert dense.build_source(settings.db_path, first, settings)['encoded'] == 0
    result = search(settings, [first, second])
    assert [row['source_id'] for row in result['results']] == [first, second]
    assert result['search_trace']['candidate_count'] == 2
    assert result['search_trace']['model_version'].startswith('BAAI/bge-m3@')
    assert search(settings, [], limit=8)['total'] == 0
    assert search(settings, [first], source_id=outside)['error']['code'] == 'invalid_params'
    assert search(replace(settings, document_search_backend='fts5'), [first], query='首选证据')['total'] == 1

    with db_conn(settings.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at)"
                     " VALUES ('test-scope','材料范围','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'test-scope', [second])
    assert [item['source_id'] for item in search(settings, [outside])['results']] == [second]


def test_input_change_invalidates_embedding_and_rebuild_resumes(dense_env, monkeypatch):
    settings, _ = dense_env
    sid = source(settings, '首选证据')['source_id']
    dense.build_source(settings.db_path, sid, settings)
    with db_conn(settings.db_path) as conn:
        before = conn.execute('SELECT chunk_id,input_sha256,vector FROM chunk_embeddings').fetchone()
        assert len(before['vector']) == 4096
        assert np.linalg.norm(np.frombuffer(before['vector'], dtype='<f4')) == pytest.approx(1)
        conn.execute("UPDATE chunks SET text='新资料' WHERE id=?", (before['chunk_id'],))
    assert search(settings, [sid])['error']['code'] == 'dense_index_incomplete'

    def unavailable(*args):
        raise bge_m3.DenseError('dense_model_unavailable', '测试模型不可用')

    with monkeypatch.context() as patch:
        patch.setattr(bge_m3, 'encode', unavailable)
        with pytest.raises(bge_m3.DenseError):
            dense.build_source(settings.db_path, sid, settings)
        failed = search(settings, [sid])
        assert failed['error']['code'] == 'dense_index_failed'
        assert 'dense_model_unavailable' in failed['search_trace']['index'][0]['error']
    assert dense.build_source(settings.db_path, sid, settings)['encoded'] == 1
    with db_conn(settings.db_path) as conn:
        updated = conn.execute('SELECT chunk_id,input_sha256 FROM chunk_embeddings').fetchone()
        assert updated['chunk_id'] == before['chunk_id'] and updated['input_sha256'] != before['input_sha256']
    with monkeypatch.context() as patch:
        patch.setattr(bge_m3, 'encode', unavailable)
        assert search(settings, [sid])['error']['code'] == 'dense_model_unavailable'
    assert delete_source(settings.db_path, sid)
    with db_conn(settings.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM chunk_embeddings').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM embedding_builds').fetchone()[0] == 0


def test_upload_and_fetched_document_enqueue_after_commit(dense_env):
    settings, calls = dense_env
    upload = source(settings, '首选证据', automatic=True)
    page = FetchedPage('https://example.org/report', 'text/plain', '次级证据', '公开材料', None)
    fetched = ingest_fetched_document(settings.db_path, page, max_bytes=1000, settings=settings)
    dense._QUEUE.join()
    for result in (upload, fetched):
        assert result['embedding_index'] == 'queued'
        assert search(settings, [result['source_id']])['total'] == 1
    before = len(calls)
    assert source(settings, '首选证据', automatic=True)['embedding_index'] == 'ready'
    assert len(calls) == before


@pytest.mark.parametrize('mode', ['chat', 'research'])
def test_dense_reaches_actual_model_tool_message(dense_env, mode):
    settings, _ = dense_env
    sid = source(settings, '首选证据')['source_id']
    dense.build_source(settings.db_path, sid, settings)

    def after_search(messages):
        result = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        assert result['ok'] and result['search_trace']['backend'] == 'dense'
        hit = result['results'][0]
        assert hit['source_id'] == sid
        return tool_call_response('read', 'read_source', {'source_id': sid, 'chunk_id': hit['chunk_id'], 'context': 0})

    def after_read(messages):
        result = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        chunk = result.get('preview', result)['chunks'][0]
        assert '首选证据' in chunk['text']
        if mode == 'chat':
            return answer('已回读材料中的首选证据。')
        report = {'summary': '已回读材料证据', 'key_findings': [{'type': 'fact', 'text': '已阅材料',
                   'citations': [{'source_id': sid, 'chunk_id': chunk['chunk_id'], 'excerpt': '首选证据'}]}]}
        return final_response(report)

    adapter = FakeAdapter([tool_call_response('search', 'search_documents', {'query': '目标'}),
                           after_search, after_read])
    if mode == 'chat':
        cid = create_conversation(settings)['conversation']['id']
        job = create_turn(settings, cid, ConversationMessageRequest(content='读取所选材料', source_ids=[sid]))
        job_id = job['job_id']
        run_conversation_job(job_id, settings, adapter, MarketDouble(), RegistryDouble())
    else:
        job_id = 'Jdense'
        with db_conn(settings.db_path) as conn:
            conn.execute("INSERT INTO jobs(id,question,source_ids_json,mode,status,created_at)"
                         " VALUES (?,'读取所选材料',?,'research','waiting',?)",
                         (job_id, json.dumps([sid]), utcnow_iso()))
            seed_job_sources(conn, job_id, [sid])
        run_job(job_id, settings, adapter, registry=RegistryDouble(cn=True))
    with db_conn(settings.db_path) as conn:
        job = conn.execute('SELECT status,tool_steps,error FROM jobs WHERE id=?', (job_id,)).fetchone()
        event = conn.execute("SELECT detail_json FROM events WHERE job_id=? AND phase='tool'"
                             " AND name='search_documents' ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
    detail = json.loads(event[0])
    trace = detail.get('result', detail)['search_trace']
    assert trace['backend'] == 'dense' and trace['candidate_count'] == 1 and trace['elapsed_ms'] >= 0
    assert job['tool_steps'] == 2, dict(job)
    assert job['status'] == 'succeeded', dict(job)


def test_release_default_and_explicit_rollback(env, monkeypatch):
    from app.config import get_settings, reset_settings_cache
    monkeypatch.delenv('DOCUMENT_SEARCH_BACKEND')
    reset_settings_cache()
    assert get_settings().document_search_backend == 'dense'
    monkeypatch.setenv('DOCUMENT_SEARCH_BACKEND', 'fts5')
    reset_settings_cache()
    assert get_settings().document_search_backend == 'fts5'
    reset_settings_cache()
