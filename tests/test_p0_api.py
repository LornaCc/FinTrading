"""P0 integration: human profile confirmation, scoped evidence and legacy checks; offline only."""
import json

from fastapi.testclient import TestClient

from app.db import db_conn, utcnow_iso
from app.main import app
from app.verification_view import CURRENT_VERIFICATION_VERSION, present_verification


def test_verification_projection_never_upgrades_old_cached_pass():
    old = {'all_checks_passed': True, 'problems': []}
    projected = present_verification(old)
    assert old == {'all_checks_passed': True, 'problems': []}
    assert projected['all_checks_passed'] is False
    assert projected['original_all_checks_passed'] is True
    assert projected['verification_status'] == 'legacy_unchecked'
    assert present_verification(projected) == projected
    assert present_verification({**old, 'verification_version': CURRENT_VERIFICATION_VERSION})['all_checks_passed'] is True


def test_human_profile_confirmation_is_validated_and_conversation_scoped(env):
    with TestClient(app) as client:
        first = client.post('/api/conversations', json={}).json()['conversation']['id']
        other = client.post('/api/conversations', json={}).json()['conversation']['id']
        path = f'/api/conversations/{first}/investor-profile'
        assert client.get('/api/conversations/absent/investor-profile').status_code == 404
        assert client.get(path).json()['profile']['can_personalize'] is False
        fields = {'funding_purpose': '半年后必须交首付', 'horizon_months': 6,
                  'liquidity_need': 'within_6m', 'max_loss_percent': 0, 'concentration_percent': 0,
                  'holdings': [], 'restrictions': ['不得动用首付款']}
        response = client.put(path, json={'fields': fields})
        assert response.status_code == 200, response.text
        profile = response.json()['profile']
        assert profile['can_personalize'] is True
        assert profile['constraints']['no_loss'] is True
        assert profile['constraints']['short_term_essential_cash'] is True
        assert profile['can_recommend_allocations'] is False
        assert profile['fields']['horizon_months']['confirmed_at']
        assert profile['fields']['funding_purpose']['source']['kind'] == 'profile_form'
        assert client.get(f'/api/conversations/{other}/investor-profile').json()['profile']['fields'] == {}
        assert client.put(path, json={'fields': {'max_loss_percent': True}}).status_code == 422
        assert client.put(path, json={'fields': fields, 'confirmed_at': '2030-01-01'}).status_code == 422
        assert client.put(path, json={'fields': {'holdings': [{'instrument': 'A', 'weight_percent': 80},
                                                            {'instrument': 'B', 'weight_percent': 30}]}}).status_code == 422
        with db_conn(env.db_path) as conn:
            message = conn.execute("INSERT INTO conversation_messages(conversation_id,role,content,created_at)"
                                   " VALUES (?,'user','我是另一个会话',?)", (other, utcnow_iso())).lastrowid
        assert client.put(path, json={'fields': fields, 'source_message_id': message}).status_code == 422
        cleared = client.put(path, json={'fields': {'max_loss_percent': None}}).json()['profile']
        assert 'max_loss_percent' in cleared['missing_fields']
        assert cleared['can_personalize'] is False


def test_legacy_job_and_exports_show_version_gap_without_rewriting_history(env):
    with TestClient(app) as client:
        original = {'all_checks_passed': True, 'all_citations_verified': True, 'problems': []}
        report = {'question_scope': {'question': '旧研究', 'scope_notes': []}, 'summary': '旧摘要',
                  'key_findings': [], 'comparison': None, 'conflicts': [], 'missing': [], 'limitations': []}
        with db_conn(env.db_path) as conn:
            conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at,report_json,verification_json)"
                         " VALUES ('Jold','旧研究','[]','succeeded',?,?,?)",
                         (utcnow_iso(), json.dumps(report), json.dumps(original)))
        detail = client.get('/api/jobs/Jold').json()
        assert detail['verification']['all_checks_passed'] is False
        assert detail['verification']['verification_status'] == 'legacy_unchecked'
        exported = client.get('/api/jobs/Jold/report.json').json()
        assert exported['verification']['all_checks_passed'] is False
        assert exported['financial_facts'] == []
        assert '历史核验记录' in client.get('/api/jobs/Jold/report.md').text
        with db_conn(env.db_path) as conn:
            assert json.loads(conn.execute("SELECT verification_json FROM jobs WHERE id='Jold'").fetchone()[0]) == original


def test_chunk_metadata_and_registered_fact_remain_bound_to_job(env):
    from app.financial_facts import register_financial_fact
    from app.ingestion.ingest import ingest_upload
    from app.research_store import seed_job_sources
    with TestClient(app) as client:
        text = '测试公司2024年营业收入100人民币元。'
        source = ingest_upload(env.db_path, '事实.txt', text.encode(), max_bytes=10000)
        with db_conn(env.db_path) as conn:
            for job_id in ('Jfact', 'Jother'):
                conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES (?,?,'[]','running',?)",
                             (job_id, '验证事实', utcnow_iso()))
            seed_job_sources(conn, 'Jfact', [source['source_id']])
            chunk = conn.execute('SELECT id FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()['id']
            metadata = {'format': 'text', 'table_structure': 'unknown'}
            conn.execute('UPDATE chunks SET metadata_json=? WHERE id=?', (json.dumps(metadata), chunk))
        fact = register_financial_fact(env.db_path, 'Jfact', {
            'entity': '测试公司', 'metric': '营业收入', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
            'raw_number': '100', 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk, 'excerpt': text}})
        assert fact['status'] == 'verified', fact
        assert client.get(f'/api/chunks/{chunk}').json()['chunk']['metadata'] == metadata
        assert client.get(f'/api/jobs/Jfact/chunks/{chunk}').json()['chunk']['metadata'] == metadata
        evidence = client.get(f"/api/jobs/Jfact/facts/{fact['fact_id']}")
        assert evidence.status_code == 200
        assert evidence.json()['current_check']['status'] == 'verified'
        assert evidence.json()['fact']['value'] == '100'
        assert client.get(f"/api/jobs/Jother/facts/{fact['fact_id']}").status_code == 404
        assert client.get('/api/jobs/Jfact').json()['financial_facts'][0]['fact_id'] == fact['fact_id']
        with db_conn(env.db_path) as conn:
            conn.execute('UPDATE chunks SET text=? WHERE id=?', ('原文变了', chunk))
        assert client.get(f"/api/jobs/Jfact/facts/{fact['fact_id']}").json()['current_check']['status'] == 'failed'
