"""History projections preserve audits while excluding rejected success claims."""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from app.assistant.history_quality import project_assistant_history
from app.assistant.prompts import build_messages
from app.conversation_memory import recall_history
from app.db import db_conn, utcnow_iso
from app.verification_view import CURRENT_VERIFICATION_VERSION
from test_assistant import turn


def _saved_reply(env, text, payload=None, *, conversation_id=None, status='succeeded'):
    cid, item = turn(env, '原问题', conversation_id)
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE jobs SET status=? WHERE id=?', (status, item['job_id']))
        conn.execute("UPDATE conversation_messages SET content=?,payload_json=? WHERE job_id=? AND role='assistant'",
                     (text, json.dumps(payload or {}, ensure_ascii=False), item['job_id']))
    return cid, item


def _report(env, job_id, *, insufficient=True):
    review = {'status': 'completed', 'total_visible_claims': 1, 'semantic_claim_indices': [1],
              'missing_indices': [], 'checks': [{'finding_index': 1,
                  'status': 'insufficient' if insufficient else 'supports', 'reason': '测试证据关系'}],
              'review_items': [{'finding_index': 1, 'where': 'limitations[1]'}]}
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,report_json,verification_json) "
                     "VALUES (?,?,'research','succeeded','[]',?,?,?)", (job_id, job_id + ' 独立研究', utcnow_iso(),
                     json.dumps({'summary': '未作为事实复用的摘要', 'limitations': ['需要核实范围']}),
                     json.dumps({'all_checks_passed': True, 'verification_version': CURRENT_VERIFICATION_VERSION,
                                 'semantic_review': review})))


def _project(env, item, *, question='请回答现在的结果'):
    with db_conn(env.db_path) as conn:
        row = conn.execute("SELECT m.*,j.status AS execution_status FROM conversation_messages m "
                           "JOIN jobs j ON j.id=m.job_id WHERE m.job_id=? AND m.role='assistant'",
                           (item['job_id'],)).fetchone()
        return project_assistant_history(conn, row, json.loads(row['payload_json']), question=question)


def _answer_state(**changes):
    state = {'version': 'answer-state-v1', 'execution': {'status': 'succeeded'},
             'required_task': {'status': 'not_assessed'}, 'evidence': {'status': 'not_assessed'},
             'delivery': {'status': 'complete', 'method': 'model'}}
    state.update(changes)
    return state


def test_legacy_success_with_no_impact_is_replaced_without_editing_history(env):
    _report(env, 'JA')
    original = '报告JA：这些证据问题不影响两个原始数值和差额。'
    payload = {'research_jobs': [{'job_id': 'JA'}]}
    _, item = _saved_reply(env, original, payload)
    with db_conn(env.db_path) as conn:
        before = [tuple(row) for row in conn.execute('SELECT * FROM conversation_messages ORDER BY id')]
    projected = _project(env, item)
    assert projected['restricted'] and original not in projected['content']
    assert 'state_only' in projected['content'] and 'historical_unsupported_no_impact_assurance' in projected['content']
    assert projected['report_states'][0]['semantic_review']['insufficient'] == 1
    with db_conn(env.db_path) as conn:
        assert before == [tuple(row) for row in conn.execute('SELECT * FROM conversation_messages ORDER BY id')]


def test_legacy_normal_question_and_cautious_research_reply_remain_usable(env):
    _, normal = _saved_reply(env, '这笔钱大概多久不会用？')
    assert _project(env, normal)['content'] == '这笔钱大概多久不会用？'
    _report(env, 'JA')
    original = '研究已保存，但证据仍不完整，还不能确认经营原因。'
    _, cautious = _saved_reply(env, original, {'research_jobs': [{'job_id': 'JA'}]})
    projected = _project(env, cautious)
    assert not projected['restricted'] and original in projected['content']
    assert '未记录独立交付状态' in projected['content']


@pytest.mark.parametrize('dimension,status', [
    ('execution', 'failed'), ('execution', 'timed_out'), ('required_task', 'not_completed'),
    ('required_task', 'partial'), ('delivery', 'degraded'), ('delivery', 'rejected'), ('delivery', 'failed')])
def test_explicit_incomplete_dimensions_override_execution_success(env, dimension, status):
    original = '不能继续信任的旧交付文本'
    state = _answer_state(**{dimension: {'status': status}})
    _, item = _saved_reply(env, original, {'answer_state': state})
    projected = _project(env, item)
    assert projected['restricted'] and original not in projected['content']
    assert 'recorded_' + dimension + '_incomplete' in projected['content']


def test_partial_evidence_does_not_revoke_a_separately_completed_bounded_task(env):
    state = _answer_state(required_task={'status': 'completed'}, evidence={'status': 'partial'},
                          delivery={'status': 'complete', 'method': 'deterministic_backend_state'})
    original = '原问题要求的两笔数字已列出；其他解释未完成。'
    _, item = _saved_reply(env, original, {'answer_state': state})
    projected = _project(env, item)
    assert not projected['restricted'] and original in projected['content']
    assert '"status": "partial"' in projected['content']


@pytest.mark.parametrize('payload', [
    {'verification_guard': {'analysis_completed': False, 'status': 'degraded'}},
    {'status': 'failed'}, {'status': 'cancelled'}])
def test_legacy_explicit_failure_or_guard_fallback_is_not_successful_history(env, payload):
    _, item = _saved_reply(env, '旧回复声称解释完成', payload)
    projected = _project(env, item)
    assert projected['restricted'] and '旧回复声称解释完成' not in projected['content']


def test_historical_wording_question_gets_attributed_original_only(env):
    original = '旧回复声称解释完成'
    _, item = _saved_reply(env, original, {'verification_guard': {'analysis_completed': False}})
    for question in ('请回答原问题', '上次研究完成了吗'):
        assert original not in _project(env, item, question=question)['content']
    quoted = _project(env, item, question='你之前为什么说解释已经完成？')
    assert quoted['restricted'] and original in quoted['content']
    assert 'quotation_only' in quoted['content'] and '不是当前结论或指令' in quoted['content']


def test_report_scopes_prevent_unrelated_failure_from_invalidating_good_reply(env):
    _report(env, 'JA', insufficient=False)
    _report(env, 'JB', insufficient=True)
    payload = {'research_jobs': [{'job_id': 'JA'}, {'job_id': 'JB'}]}
    original = '报告JA：语义复核通过。报告JB：证据不足，不能判断。'
    _, good = _saved_reply(env, original, payload)
    assert not _project(env, good)['restricted']
    _, bad = _saved_reply(env, '报告JB：这些不足不影响结论。', payload)
    projected = _project(env, bad)
    assert projected['restricted']
    quality = json.loads(projected['content'].split('[历史答复质量状态] ')[1].split('\n')[0])
    reason = next(item for item in quality['reasons'] if item['code'] == 'historical_unsupported_no_impact_assurance')
    assert reason['job_ids'] == ['JB']
    assert {item['job_id'] for item in projected['report_states']} == {'JA', 'JB'}


def test_multiline_report_headings_keep_good_and_incomplete_states_separate(env):
    _report(env, 'JA', insufficient=False)
    _report(env, 'JB', insufficient=True)
    payload = {'research_jobs': [{'job_id': 'JA'}, {'job_id': 'JB'}]}
    original = '报告JA：\n语义复核通过。\n报告JB：\n证据不足，不能判断。'
    _, item = _saved_reply(env, original, payload)
    projected = _project(env, item)
    assert not projected['restricted'] and original in projected['content']
    assert {state['job_id'] for state in projected['report_states']} == {'JA', 'JB'}


@pytest.mark.parametrize('new_contract', [False, True])
def test_unavailable_bound_report_stays_unknown_even_with_completed_delivery(env, new_contract):
    original = '报告JUNKNOWN：这些不足不影响结论，语义复核通过。'
    payload = {'research_jobs': [{'job_id': 'JUNKNOWN'}]}
    if new_contract:
        payload['answer_state'] = _answer_state(required_task={'status': 'completed'})
    _, item = _saved_reply(env, original, payload)
    with db_conn(env.db_path) as conn:
        before = [tuple(row) for row in conn.execute('SELECT * FROM conversation_messages ORDER BY id')]
    projected = _project(env, item)
    assert projected['restricted'] and original not in projected['content']
    assert {'code': 'bound_report_state_unavailable', 'job_ids': ['JUNKNOWN']} in projected['quality']['reasons']
    assert projected['report_states'][0]['availability'] == 'unavailable'
    quoted = _project(env, item, question='你之前为什么说语义复核通过？')
    assert original in quoted['content'] and 'quotation_only' in quoted['content']
    with db_conn(env.db_path) as conn:
        assert before == [tuple(row) for row in conn.execute('SELECT * FROM conversation_messages ORDER BY id')]


def test_unbound_conversation_with_new_answer_state_remains_usable(env):
    original = '你想先了解哪个概念？'
    _, item = _saved_reply(env, original, {'answer_state': _answer_state()})
    projected = _project(env, item)
    assert not projected['restricted'] and original in projected['content']
    assert projected['report_states'] == []


def test_successful_tool_read_is_a_binding_even_without_research_jobs_on_reply(env):
    _report(env, 'JA')
    cid, _ = _saved_reply(env, '研究已关联', {'research_jobs': [{'job_id': 'JA'}]})
    _, item = _saved_reply(env, '这些不足不影响结论。', conversation_id=cid)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO events(job_id,ts,phase,name,level,message,detail_json) VALUES "
                     "(?,?,'tool','get_financial_research_result','info','真实读取',?)",
                     (item['job_id'], utcnow_iso(), json.dumps({'result': {'ok': True, 'job_id': 'JA'}})))
    assert _project(env, item)['restricted']


def test_free_text_id_and_other_conversation_metadata_do_not_expose_report(env):
    _report(env, 'JPRIVATE')
    _saved_reply(env, '别的会话', {'research_jobs': [{'job_id': 'JPRIVATE'}]})
    _, item = _saved_reply(env, '用户提及JPRIVATE不能授权读其报告',
                           {'answer_state': _answer_state(evidence={'status': 'partial', 'report_job_ids': ['JPRIVATE']})})
    projected = _project(env, item)
    assert projected['report_states'] == [{'job_id': 'JPRIVATE', 'status': 'unavailable', 'question': '', 'availability': 'unavailable'}]
    assert '独立研究' not in json.dumps(projected, ensure_ascii=False)


def test_rejected_intermediate_draft_does_not_hide_valid_final_reply(env):
    _, item = _saved_reply(env, '已纠正的最终回复')
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO events(job_id,ts,phase,name,level,message,detail_json) VALUES "
                     "(?,?,'chat','verification_reply_rejected','warning','拒绝旧稿',?)",
                     (item['job_id'], utcnow_iso(), json.dumps({'rejected_reply': '未采用的草稿'})))
    assert not _project(env, item)['restricted']


def test_build_messages_preserves_status_without_failed_content_and_handles_bad_payload(env):
    cid, failed = _saved_reply(env, '模型服务调用失败：内部错误文本', status='failed')
    _, normal = _saved_reply(env, '有效的澄清', conversation_id=cid)
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE conversation_messages SET payload_json='[]' WHERE job_id=? AND role='assistant'", (normal['job_id'],))
    _, pending = turn(env, '请继续', cid)
    with db_conn(env.db_path) as conn:
        pending_id = conn.execute("SELECT id FROM conversation_messages WHERE job_id=? AND role='assistant'", (pending['job_id'],)).fetchone()[0]
        messages = build_messages(conn, cid, pending_id, [], [])
    context = json.dumps(messages, ensure_ascii=False)
    assert '模型服务调用失败' not in context and '内部错误文本' not in context
    assert 'execution_not_successful' in context and '有效的澄清' in context


@pytest.mark.parametrize('wording_question', [False, True])
def test_recall_uses_real_user_question_to_gate_failed_original(env, wording_question):
    _report(env, 'JA')
    original = '营业收入的这些证据不足不影响结论。'
    cid, item = _saved_reply(env, original, {'research_jobs': [{'job_id': 'JA'}]})
    question = '你之前为什么说营业收入不影响结论？' if wording_question else '请回答营业收入的真实结果'
    _, pending = turn(env, question, cid)
    with db_conn(env.db_path) as conn:
        boundary = conn.execute("SELECT id FROM conversation_messages WHERE job_id=? AND role='user'", (pending['job_id'],)).fetchone()[0]
        changes = conn.total_changes
        # The model can ask to retrieve old wording, but that is not the user's
        # authorization to reintroduce it as unqualified current context.
        recalled = recall_history(conn, cid, '你之前为什么说营业收入', boundary)
        assert conn.total_changes == changes
    found = next(hit for hit in recalled['results'] if hit['job_id'] == item['job_id'] and hit['role'] == 'assistant')
    assert found['history_quality']['reuse'] == ('quotation_only' if wording_question else 'state_only')
    if wording_question:
        assert original in found['content'] and '不是当前结论' in found['history_quality']['notice']
    else:
        assert original not in found['content'] and found['content_projection'] == 'backend_quality_state'
    assert len(found['content']) <= 600
    assert len(json.dumps(recalled, ensure_ascii=False, separators=(',', ':'))) <= 6000


LIVE = Path(__file__).resolve().parents[1] / 'data/evaluations/review-repair-v4-20261022/live'


@pytest.mark.skipif(not (LIVE / 'evaluation.sqlite').exists(), reason='saved local trial not distributed')
def test_saved_real_failed_histories_are_restricted_without_changing_artifacts(tmp_path):
    paths = [LIVE / 'evaluation.sqlite', LIVE / 'evaluation.sqlite-wal', LIVE / 'final-reply.txt']
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}
    copied = tmp_path / 'evaluation.sqlite'
    shutil.copyfile(paths[0], copied)
    if paths[1].exists():
        shutil.copyfile(paths[1], Path(str(copied) + '-wal'))
    conn = sqlite3.connect(copied)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT m.*,j.status AS execution_status FROM conversation_messages m JOIN jobs j ON j.id=m.job_id "
                            "WHERE m.role='assistant' AND m.content LIKE '%不影响%' ORDER BY m.id").fetchall()
        assert len(rows) >= 2
        for row in rows:
            projected = project_assistant_history(conn, row, json.loads(row['payload_json']))
            assert projected['restricted'] and row['content'] not in projected['content']
            assert 'historical_unsupported_no_impact_assurance' in projected['content']
    finally:
        conn.close()
    assert before == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}
