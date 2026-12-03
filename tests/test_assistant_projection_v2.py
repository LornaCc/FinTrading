"""Current fact/claim projection and explicit legacy downgrade, offline only."""
import json

from app.assistant.prompts import build_messages
from app.assistant.research_result import read_research_result
from app.conversations import get_conversation
from app.db import db_conn, utcnow_iso
from app.financial_facts import register_financial_fact
from app.ingestion.ingest import ingest_upload
from app.research_store import register_source
from app.verification_view import CURRENT_VERIFICATION_VERSION
from test_assistant import turn


def linked(env, report, verification):
    cid, parent = turn(env, '查看已有研究')
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,report_json,verification_json)"
                     " VALUES ('Jprojection','测试年报','research','running','[]',?,?,?)",
                     (utcnow_iso(), json.dumps(report, ensure_ascii=False), json.dumps(verification)))
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (parent['job_id'],))
        conn.execute("UPDATE conversation_messages SET content='关联测试研究',payload_json=? WHERE id=?",
                     (json.dumps({'research_jobs': [{'job_id': 'Jprojection'}]}), parent['message_id']))
    return cid, parent


def test_legacy_pass_is_downgraded_in_card_tool_and_model_history(env):
    cid, parent = linked(env, {'summary': '历史报告'}, {'all_checks_passed': True})
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id='Jprojection'")
    _, follow = turn(env, '报告完成了吗', cid)
    with db_conn(env.db_path) as conn:
        fetched = read_research_result(conn, follow['job_id'], follow['message_id'], 'Jprojection')
        verification = fetched['verification']
        assert verification['all_checks_passed'] is False and verification['original_all_checks_passed'] is True
        assert verification['verification_status'] == 'legacy_unchecked' and verification['legacy_note']
        messages = build_messages(conn, cid, follow['message_id'], [], [])
        history = next(item['content'] for item in messages if item['role'] == 'assistant')
        assert 'legacy_unchecked' in history and '"all_checks_passed": false' in history
    card = get_conversation(env, cid)['messages'][1]['payload']['research_jobs'][0]
    assert card['verification']['all_checks_passed'] is False
    assert card['verification']['original_all_checks_passed'] is True


def test_current_projection_keeps_fact_claim_and_calculation_evidence_ids(env):
    cid, parent = linked(env, {}, {'all_checks_passed': False, 'verification_version': CURRENT_VERIFICATION_VERSION})
    source_id = ingest_upload(env.db_path, '测试年报.txt', '测试公司2024年营业收入100元。'.encode(), max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jprojection', source_id)
    with db_conn(env.db_path) as conn:
        chunk_id = conn.execute('SELECT id FROM chunks WHERE source_id=?', (source_id,)).fetchone()['id']
    fact = register_financial_fact(env.db_path, 'Jprojection', {'entity': '测试公司', 'metric': '营业收入', 'period_end': '2024-12-31',
        'value': 100, 'raw_number': '100', 'unit': '元', 'currency': 'CNY',
        'citation': {'source_id': source_id, 'chunk_id': chunk_id, 'excerpt': '测试公司2024年营业收入100元。'}})
    fact_id = fact['fact_id']
    report = {'schema_version': '2', 'summary': '营业收入100元。', 'summary_claim_ids': ['claim1'],
        'claims': [{'claim_id': 'claim1', 'type': 'fact', 'text': '营业收入100元', 'fact_id': fact_id, 'value': 100, 'unit': '元'}],
        'key_findings': [{'type': 'fact', 'text': '营业收入100元', 'fact_id': fact_id, 'claim_id': 'claim1', 'claim_ids': ['claim1'],
                          'calc_id': 'Cprojection'}],
        'comparison': {'headers': ['指标', '数值'], 'rows': [['收入', {'value': 100, 'fact_id': fact_id, 'claim_ids': ['claim1']}]]},
        'field_claim_ids': {'comparison.notes[1]': ['claim1']}}
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO calculations(id,job_id,expression,inputs_json,result,unit,created_at,input_evidence_json)"
                     " VALUES ('Cprojection','Jprojection','income',?,'100','元',?,?)",
                     (json.dumps({'income': {'value': 100, 'unit': '元'}}), utcnow_iso(), json.dumps({'income': {'fact_id': fact_id}})))
        conn.execute("UPDATE jobs SET status='succeeded',report_json=? WHERE id='Jprojection'", (json.dumps(report, ensure_ascii=False),))
    _, follow = turn(env, '读取报告', cid)
    with db_conn(env.db_path) as conn:
        fetched = read_research_result(conn, follow['job_id'], follow['message_id'], 'Jprojection')
    assert fetched['report']['summary_claim_ids'] == ['claim1']
    assert fetched['report']['claims'][0]['fact_id'] == fact_id
    assert fetched['report']['comparison']['rows'][0][1]['claim_ids'] == ['claim1']
    assert fetched['financial_facts'][0]['fact_id'] == fact_id and fetched['financial_facts'][0]['raw_number'] == '100'
    assert fetched['financial_facts'][0]['value_text'] == '100'
    assert fetched['calculations'][0]['input_evidence']['income']['fact_id'] == fact_id
    assert fetched['verification']['verification_version'] == CURRENT_VERIFICATION_VERSION
    assert fetched['verification']['verification_status'] is None
