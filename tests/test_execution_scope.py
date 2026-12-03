"""Bounded, same-job execution receipts do not certify absent activity."""
import json

import pytest

from app.agent.evidence_review import build_review_batches, review_evidence_fingerprint
from app.agent.execution_scope import build_execution_scope, execution_scope_message, SCOPE_MESSAGE_PREFIX
from app.db import add_event, db_conn, utcnow_iso
from app.research_store import seed_job_sources


@pytest.fixture
def scope_context(seeded):
    env, sources = seeded
    with db_conn(env.db_path) as conn:
        for job_id in ('Jscope', 'Jother'):
            conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                         " VALUES (?,?,'materials',?,'running',?)",
                         (job_id, '核对收入', json.dumps([sources[0]['id']]), utcnow_iso()))
            seed_job_sources(conn, job_id, [sources[0]['id']])
    return env, sources


def test_scope_counts_only_same_job_saved_events_without_claiming_network_coverage(scope_context):
    env, sources = scope_context
    with db_conn(env.db_path) as conn:
        add_event(conn, 'Jscope', 'tool', 'read_source', 'read started')
        add_event(conn, 'Jscope', 'tool', 'read_source', 'read finished')
        add_event(conn, 'Jscope', 'provider', 'failed', 'private detail', level='error',
                  detail={'url': 'https://example.test/?token=secret', 'error': 'secret'})
        add_event(conn, 'Jother', 'tool', 'web_search', 'not this job')
        add_event(conn, 'Jother', 'provider', 'succeeded', 'not this job')
        snapshot = build_execution_scope(conn, 'Jscope')
    assert [source['id'] for source in snapshot['registered_sources']] == [sources[0]['id']]
    assert snapshot['recorded_tool_event_counts'] == [{'name': 'read_source', 'level': 'info', 'count': 2}]
    assert snapshot['recorded_provider_event_counts'] == [{'name': 'failed', 'level': 'error', 'count': 1}]
    assert 'secret' not in json.dumps(snapshot)
    assert snapshot['coverage']['network_attempts'] == 'not_available'
    assert snapshot['coverage']['analysis_actions'] == 'not_available'
    assert snapshot['coverage']['proves_no_external_data_requests'] is False
    assert snapshot['coverage']['proves_no_unrecorded_analysis'] is False
    assert '事件数不等于请求成功数' in snapshot['limitations']


def _first_fingerprint(env):
    plan = build_review_batches(env.db_path, 'Jscope', {'limitations': ['本次未访问外部网络。']})
    batch = plan['batches'][0]
    payload = json.loads(batch['messages'][1]['content'])
    return review_evidence_fingerprint(payload['findings'][0], payload, plan['version'],
                                       batch['messages'][0]['content'])


def test_scope_and_review_identity_ignore_review_bookkeeping_but_track_actual_saved_events(scope_context):
    env, _ = scope_context
    with db_conn(env.db_path) as conn:
        before = build_execution_scope(conn, 'Jscope')
    before_fingerprint = _first_fingerprint(env)
    with db_conn(env.db_path) as conn:
        add_event(conn, 'Jscope', 'model', 'chat', 'review call')
        add_event(conn, 'Jscope', 'research', 'evidence_review_batch', 'saved verdict')
        add_event(conn, 'Jother', 'tool', 'read_source', 'unrelated')
        assert build_execution_scope(conn, 'Jscope') == before
    assert _first_fingerprint(env) == before_fingerprint
    with db_conn(env.db_path) as conn:
        add_event(conn, 'Jscope', 'tool', 'read_source', 'new saved activity')
    after_tool = _first_fingerprint(env)
    assert after_tool != before_fingerprint
    with db_conn(env.db_path) as conn:
        add_event(conn, 'Jscope', 'provider', 'failed', 'new failed request', level='error')
    assert _first_fingerprint(env) != after_tool


def _message_payload(message):
    assert message['role'] == 'system'
    assert message['content'].startswith(SCOPE_MESSAGE_PREFIX)
    return json.loads(message['content'].split('\n', 2)[2])


def test_generation_projection_uses_same_scope_and_limits_with_explicit_omissions(scope_context):
    env, sources = scope_context
    with db_conn(env.db_path) as conn:
        small = build_execution_scope(conn, 'Jscope')
        projected = _message_payload(execution_scope_message(conn, 'Jscope'))
        assert projected['coverage'] == small['coverage']
        assert projected['registered_sources'] == small['registered_sources']
        assert projected['projection']['collections']['registered_sources'] == {'total': 1, 'included': 1, 'omitted': 0}
        assert projected['projection']['complete'] is True
        conn.execute('UPDATE sources SET name=? WHERE id=?', ('完全同名' * 6000, sources[0]['id']))
        message = execution_scope_message(conn, 'Jscope', max_chars=4000)
        full = build_execution_scope(conn, 'Jscope')
    assert len(message['content']) <= 4000
    partial = _message_payload(message)
    for key in ('eligible_sources', 'registered_sources'):
        assert partial[key] == []
        assert partial['projection']['collections'][key] == {'total': 1, 'included': 0, 'omitted': 1}
        assert full[key][0]['name'] == '完全同名' * 6000
    assert partial['projection']['complete'] is False
    assert partial['coverage'] == full['coverage']


@pytest.mark.parametrize('text,kind', [
    ('本次未分析变动原因，也未核查年报其他部分。', 'execution'),
    ('本次未与其他章节交叉核验。', 'execution'),
    ('本任务当前登记的来源是星澜科技报告。', 'execution'),
    ('本次已保存工具事件包括read_source。', 'execution'),
    ('本报告未给出变动原因结论。', 'artifact'),
    ('本报告没有提供变动原因结论。', 'artifact'),
    ('未访问外部网络，且本报告未给出变动原因结论。', 'execution'),
    ('执行范围以后端记录的同任务登记库存与已保存工具事件为限；该记录不构成完整网络审计，也不记录全部分析活动。', 'execution'),
    ('仅使用所选来源《年报》。', 'execution'),
    ('仅使用这份年报，且本报告未给出变动原因结论。', 'execution'),
    ('此前未使用营业总收入进行核对。', 'execution'),
    ('本报告未用营业总收入进行差额计算。', 'artifact'),
])
def test_scope_claims_receive_appropriate_receipts_without_automatic_support(scope_context, text, kind):
    env, _ = scope_context
    report = {'limitations': [text], 'key_findings': [{'text': '本报告其他主张也必须核对'}]}
    plan = build_review_batches(env.db_path, 'Jscope', report)
    assert plan['deterministic_checks'] == []
    payloads = [json.loads(batch['messages'][1]['content']) for batch in plan['batches']]
    payload = next(payload for payload in payloads if any(item['where'] == 'limitations[1]' for item in payload['findings']))
    item = next(item for item in payload['findings'] if item['where'] == 'limitations[1]')
    from app.agent.evidence_review import _review_kind
    assert _review_kind({'text': text}) == kind
    assert item['review_kind'] == 'mixed_scope'
    assert payload['evidence_library'][item['scope_evidence']['registered_inventory']]['coverage']['proves_no_external_data_requests'] is False
    assert payload['evidence_library'][item['scope_evidence']['current_report']]['coverage']['visible_fields'] == 'complete_current_report_visible_claim_registry'
    evidence = [payload['evidence_library'][ref] for ref in item['evidence_refs']]
    expected = 'same_job_recorded_scope' if kind == 'execution' else 'report_artifact_inventory'
    receipt = next(item for item in evidence if item['kind'] == expected)
    if kind == 'artifact':
        assert {field['text'] for field in receipt['visible_fields']} == {text, '本报告其他主张也必须核对'}
        assert receipt['coverage']['visible_fields'] == 'complete_current_report_visible_claim_registry'
        assert receipt['coverage']['execution_history'] == 'not_available'


def test_missing_job_has_no_available_inventory_or_zero_count_certification(env):
    with db_conn(env.db_path) as conn:
        receipt = build_execution_scope(conn, 'missing')
    assert receipt['availability'] == 'unavailable'
    assert receipt['coverage']['registered_sources'] == 'job_not_found'
    plan = build_review_batches(env.db_path, 'missing', {'limitations': ['本任务已登记的来源共0个。']})
    assert plan['deterministic_checks'][0]['status'] == 'insufficient'


@pytest.mark.parametrize('field,text', [
    ('limitations', '本报告仅就营业收入原值与差额作答，未给出变动原因结论。'),
    ('missing', '附注交叉核对缺少可登记的原文摘录。'),
    ('scope_notes', '证据来自当前任务登记的年报。'),
])
def test_scope_evidence_is_selected_by_field_not_exact_wording(scope_context, field, text):
    env, _ = scope_context
    report = {'question_scope': {'scope_notes': [text]}} if field == 'scope_notes' else {field: [text]}
    plan = build_review_batches(env.db_path, 'Jscope', report)
    assert not plan['deterministic_checks']
    payload = json.loads(plan['batches'][0]['messages'][1]['content'])
    item = payload['findings'][0]
    kinds = {payload['evidence_library'][ref]['kind'] for ref in item['evidence_refs']}
    assert {'same_job_recorded_scope', 'report_artifact_inventory'} <= kinds
    assert item['review_kind'] == 'mixed_scope'
    assert item['scope_evidence']['registered_inventory'] in item['evidence_refs']
    assert item['scope_evidence']['current_report'] in item['evidence_refs']
