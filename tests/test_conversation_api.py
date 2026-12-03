"""会话API工程测试：隔离凭据和网络，不替代真实行情或模型验收。"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import db_conn, utcnow_iso


@pytest.fixture
def client(env, monkeypatch):
    import app.assistant as assistant
    from app.main import app
    starts = []
    monkeypatch.setattr(assistant, 'start_conversation_thread', lambda job_id, settings=None: starts.append(job_id))
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', lambda *args: (_ for _ in ()).throw(AssertionError('unexpected network')))
    with TestClient(app) as api:
        yield env, api, starts


def new(api):
    response = api.post('/api/conversations', json={})
    assert response.status_code == 200
    return response.json()['conversation']['id']


def test_short_followups_and_order_persist_across_requests(client):
    settings, api, starts = client
    cid = new(api)
    first = api.post(f'/api/conversations/{cid}/messages', json={'content': '茅台'}).json()
    assert first['job_id'] in starts
    detail = api.get(f'/api/conversations/{cid}').json()
    assert [message['role'] for message in detail['messages']] == ['user', 'assistant']
    assert detail['messages'][0]['content'] == '茅台'
    assert detail['conversation']['title'] == '茅台'
    api.post(f"/api/jobs/{first['job_id']}/cancel")
    second = api.post(f'/api/conversations/{cid}/messages', json={'content': '为什么'})
    assert second.status_code == 200
    detail = api.get(f'/api/conversations/{cid}').json()
    assert [m['content'] for m in detail['messages'] if m['role'] == 'user'] == ['茅台', '为什么']
    assert detail['messages'][1]['job']['status'] == 'cancelled'
    assert detail['messages'][1]['content'] == '这次回答已取消。'


def test_busy_turn_has_single_runner_and_idempotent_recovery(client):
    settings, api, starts = client
    cid = new(api)
    request = {'content': '沪深300', 'request_id': 'request-0001'}
    first = api.post(f'/api/conversations/{cid}/messages', json=request)
    again = api.post(f'/api/conversations/{cid}/messages', json=request)
    assert again.status_code == 200 and again.json()['deduplicated']
    assert first.json()['job_id'] == again.json()['job_id']
    assert len(starts) == 1
    assert api.post(f'/api/conversations/{cid}/messages', json={'content': '再查茅台'}).status_code == 409
    assert api.post(f'/api/conversations/{cid}/messages', json={**request, 'content': '不一样'}).status_code == 409
    with db_conn(settings.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM conversation_messages WHERE conversation_id=?', (cid,)).fetchone()[0] == 2


def test_conversation_history_is_separate(client):
    _, api, _ = client
    first, second = new(api), new(api)
    api.post(f'/api/conversations/{first}/messages', json={'content': '半年'})
    other = api.get(f'/api/conversations/{second}').json()
    assert other['messages'] == []
    assert len(api.get('/api/conversations').json()['conversations']) == 2
    assert api.get('/api/conversations/unknown').status_code == 404
    assert api.post('/api/conversations/unknown/messages', json={'content': '为什么'}).status_code == 404


@pytest.mark.parametrize('content', ['', ' \n ', 'a' * 4001])
def test_message_validation_keeps_empty_and_huge_inputs_out(client, content):
    _, api, starts = client
    cid = new(api)
    assert api.post(f'/api/conversations/{cid}/messages', json={'content': content}).status_code == 422
    assert not starts


def test_material_scope_is_inherited_and_can_be_cleared(client):
    settings, api, _ = client
    source = api.post('/api/sources/upload', files={'files': ('test.txt', b'Company revenue 100 USD', 'text/plain')}).json()['results'][0]['source_id']
    cid = new(api)
    first = api.post(f'/api/conversations/{cid}/messages', json={'content': '看看', 'source_ids': [source]}).json()
    api.post(f"/api/jobs/{first['job_id']}/cancel")
    second = api.post(f'/api/conversations/{cid}/messages', json={'content': '利润呢'}).json()
    with db_conn(settings.db_path) as conn:
        row = conn.execute('SELECT source_ids_json FROM jobs WHERE id=?', (second['job_id'],)).fetchone()
        assert json.loads(row['source_ids_json']) == [source]
    api.post(f"/api/jobs/{second['job_id']}/cancel")
    third = api.post(f'/api/conversations/{cid}/messages', json={'content': '换个话题', 'source_ids': []}).json()
    assert api.get(f'/api/conversations/{cid}').json()['conversation']['source_ids'] == []
    with db_conn(settings.db_path) as conn:
        assert json.loads(conn.execute('SELECT source_ids_json FROM jobs WHERE id=?', (third['job_id'],)).fetchone()[0]) == []


def test_unknown_material_is_rejected_before_job_creation(client):
    settings, api, starts = client
    cid = new(api)
    assert api.post(f'/api/conversations/{cid}/messages', json={'content': '看看', 'source_ids': ['missing']}).status_code == 422
    assert not starts and not api.get(f'/api/conversations/{cid}').json()['messages']


def test_restart_marks_queued_chat_as_interrupted(client):
    settings, api, _ = client
    cid = new(api)
    result = api.post(f'/api/conversations/{cid}/messages', json={'content': '半年'}).json()
    from app.main import app
    with TestClient(app):
        detail = api.get(f'/api/conversations/{cid}').json()
        assert detail['messages'][1]['job']['status'] == 'interrupted'
        assert '重启' in detail['messages'][1]['content']


def test_cancel_chat_immediately_blocks_child_research_writes(client):
    from app.research_store import ResearchStoreError, store_financial_records
    settings, api, _ = client
    cid = new(api)
    parent = api.post(f'/api/conversations/{cid}/messages', json={'content': '研究茅台年报'}).json()
    children = [{'job_id': 'Jchild-running'}, {'job_id': 'Jchild-waiting'}, {'job_id': 'Jchild-done'}]
    with db_conn(settings.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (parent['job_id'],))
        for child, status in zip(children, ('running', 'waiting', 'succeeded')):
            conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) VALUES (?,?,?,'[]',?,?)",
                         (child['job_id'], '查财报', 'research', status, utcnow_iso()))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE id=?",
                     (json.dumps({'research_jobs': children}), parent['message_id']))
    assert api.post(f"/api/jobs/{parent['job_id']}/cancel").json()['status'] == 'cancelling'
    with db_conn(settings.db_path) as conn:
        running = conn.execute("SELECT status,cancel_requested FROM jobs WHERE id='Jchild-running'").fetchone()
        waiting = conn.execute("SELECT status,cancel_requested FROM jobs WHERE id='Jchild-waiting'").fetchone()
        done = conn.execute("SELECT status,cancel_requested FROM jobs WHERE id='Jchild-done'").fetchone()
        assert tuple(running) == ('running', 1)
        assert tuple(waiting) == ('cancelled', 1)
        assert tuple(done) == ('succeeded', 0)
    with pytest.raises(ResearchStoreError) as error:
        store_financial_records(settings.db_path, 'Jchild-running', [])
    assert error.value.code == 'job_cancelled'


def test_completed_research_card_includes_real_evidence_limits(client):
    settings, api, _ = client
    cid = new(api)
    parent = api.post(f'/api/conversations/{cid}/messages', json={'content': '查财报'}).json()
    report = {'summary': '收入下降，原因证据不足。', 'missing': ['缺少经营解释'], 'limitations': ['仅有年报摘要'],
              'semantic_review': {'status': 'partial', 'checks': [
                  {'index': 1, 'status': 'insufficient'}, {'index': 2, 'status': 'contradicts'}], 'missing_indices': [3]}}
    with db_conn(settings.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,report_json,verification_json)"
                     " VALUES ('Jcard','年报','research','[]','succeeded',?,?,?)", (utcnow_iso(), json.dumps(report),
                         json.dumps({'all_checks_passed': False})))
        conn.execute('UPDATE conversation_messages SET payload_json=? WHERE id=?',
                     (json.dumps({'research_jobs': [{'job_id': 'Jcard'}]}), parent['message_id']))
    card = api.get(f'/api/conversations/{cid}').json()['messages'][1]['payload']['research_jobs'][0]
    assert card['status'] == 'succeeded' and card['summary'] == report['summary']
    assert card['verification']['all_checks_passed'] is False
    assert card['verification']['semantic_review'] == {'status': 'partial', 'insufficient': 1, 'contradicts': 1, 'unreviewed': 1}
    assert card['verification']['verification_status'] == 'legacy_unchecked'
    assert card['verification']['original_all_checks_passed'] is False and card['verification']['legacy_note']
    assert card['missing'] == ['缺少经营解释'] and card['limitations'] == ['仅有年报摘要']
    assert 'report_json' not in card and 'verification_json' not in card


def test_legacy_start_endpoint_keeps_chat_on_bounded_chat_runner(client, monkeypatch):
    _, api, starts = client
    from app import main
    monkeypatch.setattr(main, 'start_job_thread', lambda *args: (_ for _ in ()).throw(AssertionError('wrong runner')))
    cid = new(api)
    parent = api.post(f'/api/conversations/{cid}/messages', json={'content': '茅台'}).json()
    assert api.post(f"/api/jobs/{parent['job_id']}/start").status_code == 200
    assert starts == [parent['job_id'], parent['job_id']]
