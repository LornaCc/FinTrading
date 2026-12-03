"""Finite feedback uses real local tools with explicit offline model doubles."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
import time

import pytest

from app.agent import runner
from app.agent.context import store_result
from app.agent.evidence_review import build_review_batches
from app.agent.numeric_chain import visible_claims
from app.agent.semantic_feedback import refine_report
from app.agent.tools import ToolContext
from app.db import add_event, db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.model.adapter import ModelResponse
from app.model.budget import ModelBudgetExceeded
from app.research_store import register_source


class BudgetDouble:
    def __init__(self):
        self.phases = []

    @contextmanager
    def phase(self, name):
        self.phases.append(name)
        yield self

    def snapshot(self):
        return {'cancelled': False}


class ScriptedAdapter:
    """Offline test double: never sends HTTP."""
    def __init__(self, responses):
        self.responses = list(responses)
        self.messages = []
        self.tools = []
        self.budget = BudgetDouble()

    def chat(self, messages, tools, timeout, deadline=None):
        self.messages.append(deepcopy(messages))
        self.tools.append(tools)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return ModelResponse(message=response, finish_reason='stop', usage={'prompt_tokens': 10, 'completion_tokens': 5})


@pytest.fixture
def feedback_context(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jfeedback','说明材料记录的经营情况','materials','[]','running',?)", (utcnow_iso(),))
    text = '公开材料仅记录经营概况，未列增长原因的分项数据。'
    sid = ingest_upload(env.db_path, 'public.txt', text.encode(), max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jfeedback', sid, publish_date='2025-02-01')
    with db_conn(env.db_path) as conn:
        chunk = dict(conn.execute('SELECT * FROM chunks WHERE source_id=?', (sid,)).fetchone())
    citation = {'source_id': sid, 'chunk_id': chunk['id'], 'excerpt': text}
    report = {'schema_version': '3', 'key_findings': [{'type': 'fact', 'text': '原文记载经营信息。', 'citations': [citation]}],
              'limitations': ['原文足以说明增长原因。']}
    _review(report)
    ctx = ToolContext(env.db_path, 'Jfeedback', [sid], 8, settings=env,
                      deadline=time.monotonic() + 90, context_deadline=time.monotonic() + 120)
    return env, ctx, report, citation


def _review(report):
    views = visible_claims(report)
    report['semantic_review'] = {'status': 'completed', 'total_visible_claims': len(views),
        'semantic_claim_indices': list(range(1, len(views) + 1)), 'missing_indices': [], 'not_applicable_indices': [],
        'review_items': [{'finding_index': index, 'where': view['where']} for index, view in enumerate(views, 1)],
        'checks': [{'finding_index': index, 'where': view['where'],
                    'status': 'insufficient' if view['where'].startswith('limitations') else 'supports',
                    'reason': '离线测试替身：缺少原因证据' if view['where'].startswith('limitations') else '离线测试替身：原文支持'}
                   for index, view in enumerate(views, 1)]}


def _patch(text='当前所引段落未列增长原因的分项数据，完整原因尚待核查。', *, where='limitations[1]', citations=None):
    item = {'where': where, 'text': text, 'reason': '限定为实际可见材料范围'}
    if citations is not None:
        item['citations'] = citations
    return {'content': json.dumps({'patches': [item]}, ensure_ascii=False)}


def _tool(name, arguments, identity='tool-1'):
    return {'id': identity, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arguments)}}


def _run(context, adapter, *, settings=None, started=None):
    env, ctx, report, _ = context
    with db_conn(env.db_path) as conn:
        return refine_report(conn, settings or env, adapter, 'Jfeedback', report, ctx, started or time.monotonic())


def test_local_read_then_patch_is_accounted_and_old_report_review_survive(feedback_context):
    env, ctx, report, citation = feedback_context
    original = deepcopy(report)
    first = {'content': '', 'tool_calls': [_tool('read_source', {'source_id': citation['source_id'],
                                                               'chunk_id': citation['chunk_id'], 'context': 0})]}
    adapter = ScriptedAdapter([first, _patch(citations=[citation])])
    candidate, metadata = _run(feedback_context, adapter)
    assert metadata['changed'] and metadata['requires_semantic_review']
    assert metadata['model_calls'] == 2 and metadata['local_tool_steps'] == 1
    assert metadata['review_citations'] == {'limitations[1]': [citation]}
    assert report == original and 'semantic_review' not in candidate
    assert candidate['key_findings'] == original['key_findings']
    assert ctx.read_count == 1
    assert adapter.budget.phases == ['report_repair', 'report_repair']
    assert {tool['function']['name'] for tool in adapter.tools[0]} == {'search_documents', 'read_source', 'read_tool_result'}
    assert adapter.tools[1] is None
    snapshots = [[m for m in messages if m['role'] == 'system'
                  and m.get('content', '').startswith('[execution_scope_snapshot]\n')]
                 for messages in adapter.messages]
    assert all(len(items) == 1 for items in snapshots)
    assert snapshots[0] != snapshots[1]  # The successful local read is now recorded.
    with db_conn(env.db_path) as conn:
        job = conn.execute("SELECT tool_steps,model_calls FROM jobs WHERE id='Jfeedback'").fetchone()
        assert tuple(job) == (1, 2)
        receipt = json.loads(conn.execute("SELECT detail_json FROM events WHERE name='semantic_feedback_started'").fetchone()[0])
        assert receipt['original_report'] == original and receipt['original_review'] == original['semantic_review']
        assert conn.execute("SELECT count(*) FROM tool_result_payloads WHERE job_id='Jfeedback'").fetchone()[0] == 1
    plan = build_review_batches(env.db_path, 'Jfeedback', candidate, supplemental_citations=metadata['review_citations'])
    assert plan['supplemental_citations'] == metadata['review_citations']


def test_report_patch_without_tools_uses_one_shared_request(feedback_context):
    adapter = ScriptedAdapter([_patch()])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is not feedback_context[2] and metadata['model_calls'] == 1
    assert metadata['local_tool_steps'] == 0 and not metadata['review_citations']


@pytest.mark.parametrize('path', ['/chunks/0/text', '/chunks/0'])
def test_read_tool_result_can_supply_only_the_returned_text(feedback_context, path):
    env, ctx, report, citation = feedback_context
    handle = store_result(ctx, 'read_source', {'ok': True, 'source_id': citation['source_id'],
        'chunks': [{'chunk_id': citation['chunk_id'], 'page': None, 'text': citation['excerpt']}]})
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('read_tool_result', {
        'result_id': handle['result_id'], 'path': path})]}, _patch(citations=[citation])])
    _, metadata = _run(feedback_context, adapter)
    assert metadata['changed'] and metadata['review_citations'] == {'limitations[1]': [citation]}
    assert ctx.read_count == 0  # Existing result paging does not reset/acquire source reads.


def test_runner_reviewer_receives_validated_feedback_citations(feedback_context, monkeypatch):
    env, _, report, citation = feedback_context
    original = deepcopy(report)
    original.pop('semantic_review')
    monkeypatch.setattr(runner, '_agent_loop', lambda *args: deepcopy(original))
    monkeypatch.setattr(runner, '_repair_report', lambda *args: args[4])
    review_payloads = []

    class IntegrationAdapter(ScriptedAdapter):
        def chat(self, messages, tools, timeout, deadline=None):
            payload = json.loads(next(message['content'] for message in messages
                                      if message['role'] == 'user'))
            if 'findings' not in payload:
                return super().chat(messages, tools, timeout, deadline)
            review_payloads.append(payload)
            checks = [{'finding_index': item['finding_index'],
                       'status': 'insufficient' if len(review_payloads) == 1 and item['where'] == 'limitations[1]' else 'supports',
                       'reason': '离线集成测试替身'} for item in payload['findings']]
            return ModelResponse(message={'content': json.dumps({'checks': checks})}, finish_reason='stop', usage={})

    first = {'content': '', 'tool_calls': [_tool('read_source', {'source_id': citation['source_id'],
                                                               'chunk_id': citation['chunk_id'], 'context': 0})]}
    adapter = IntegrationAdapter([first, _patch(citations=[citation])])
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='waiting',source_ids_json=? WHERE id='Jfeedback'", (json.dumps([citation['source_id']]),))
    runner.run_job('Jfeedback', env, adapter=adapter)
    with db_conn(env.db_path) as conn:
        job = conn.execute("SELECT status,report_json,error FROM jobs WHERE id='Jfeedback'").fetchone()
    assert job['status'] == 'succeeded', job['error']
    saved = json.loads(job['report_json'])
    assert saved['semantic_feedback']['changed'] is True
    assert saved['semantic_review']['supplemental_citations'] == {'limitations[1]': [citation]}
    finding = next(item for item in review_payloads[-1]['findings'] if item['where'] == 'limitations[1]')
    assert finding['evidence_refs']
    assert saved['semantic_review']['status'] == 'completed'
    assert all(check['status'] == 'supports' for check in saved['semantic_review']['checks'])


def test_search_excerpt_is_not_accepted_as_successful_source_read(feedback_context):
    _, _, report, citation = feedback_context
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('search_documents', {'query': '经营概况'})]},
                               _patch(citations=[citation])])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and not metadata['changed']
    assert metadata['reason'] == 'citation_not_in_successful_visible_local_read'


@pytest.mark.parametrize('mutation', [
    lambda citation: {**citation, 'source_id': 'Sforeign'},
    lambda citation: {**citation, 'chunk_id': citation['chunk_id'] + 999},
    lambda citation: {**citation, 'page': 63},
    lambda citation: {**citation, 'excerpt': '原文没有提供的解释'},
])
def test_invented_supplemental_location_is_rejected(feedback_context, mutation):
    _, _, report, citation = feedback_context
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('read_source', {
        'source_id': citation['source_id'], 'chunk_id': citation['chunk_id'], 'context': 0})]},
        _patch(citations=[mutation(citation)])])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['status'] == 'rejected'


@pytest.mark.parametrize('name', ['search_web', 'calculate', 'calculate_difference', 'register_financial_fact', 'start_financial_research'])
def test_external_or_mutating_tools_are_never_executed(feedback_context, name):
    env, ctx, report, _ = feedback_context
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool(name, {})]}])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['local_tool_steps'] == 0
    with db_conn(env.db_path) as conn:
        assert conn.execute("SELECT tool_steps FROM jobs WHERE id='Jfeedback'").fetchone()[0] == 0


def test_existing_repair_requests_are_never_reset(feedback_context):
    env, _, report, _ = feedback_context
    with db_conn(env.db_path) as conn:
        for index in range(2):
            add_event(conn, 'Jfeedback', 'research', 'report_repair', '离线历史修复尝试', detail={'attempt': index + 1})
    adapter = ScriptedAdapter([])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['reason'] == 'shared_report_repair_allowance_exhausted'
    assert adapter.messages == []


def test_one_remaining_repair_request_cannot_open_a_tool_loop(feedback_context):
    env, _, _, _ = feedback_context
    with db_conn(env.db_path) as conn:
        add_event(conn, 'Jfeedback', 'research', 'report_repair', '离线历史修复尝试')
    adapter = ScriptedAdapter([_patch()])
    _, metadata = _run(feedback_context, adapter)
    assert metadata['changed'] and adapter.tools == [None]


def test_shared_tool_budget_prevents_local_read_without_resetting_counter(feedback_context):
    env, ctx, report, citation = feedback_context
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET tool_steps=? WHERE id='Jfeedback'", (env.max_steps,))
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('read_source', {
        'source_id': citation['source_id'], 'chunk_id': citation['chunk_id'], 'context': 0})]}])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['reason'] == 'shared_tool_step_allowance_exhausted'
    assert ctx.read_count == 0 and metadata['local_tool_steps'] == 0


def test_shared_read_budget_remains_exhausted(feedback_context):
    _, ctx, report, citation = feedback_context
    ctx.read_count = ctx.read_budget
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('read_source', {
        'source_id': citation['source_id'], 'chunk_id': citation['chunk_id'], 'context': 0})]}])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['reason'] == 'shared_local_read_allowance_exhausted'
    assert ctx.read_count == ctx.read_budget


def test_expired_local_tool_deadline_is_not_extended(feedback_context):
    _, ctx, report, citation = feedback_context
    ctx.deadline = time.monotonic() - 1
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [_tool('read_source', {
        'source_id': citation['source_id'], 'chunk_id': citation['chunk_id'], 'context': 0})]}])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['reason'] == 'local_tool_deadline_exhausted'
    assert metadata['local_tool_steps'] == 0


def test_expired_total_deadline_does_not_send_a_model_request(feedback_context):
    env, _, report, _ = feedback_context
    adapter = ScriptedAdapter([])
    candidate, metadata = _run(feedback_context, adapter, started=time.monotonic() - env.total_timeout - 1)
    assert candidate is report and metadata['reason'] == 'JobTimeout' and not adapter.messages


def test_cancellation_propagates_instead_of_becoming_original_report_success(feedback_context):
    env, _, _, _ = feedback_context
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id='Jfeedback'")
    with pytest.raises(runner.JobCancelled):
        _run(feedback_context, ScriptedAdapter([]))


def test_model_budget_failure_preserves_original_and_cannot_restart_round(feedback_context):
    _, _, report, _ = feedback_context
    candidate, metadata = _run(feedback_context, ScriptedAdapter([ModelBudgetExceeded('offline budget exhausted')]))
    assert candidate is report and metadata['status'] == 'unavailable'
    retry = ScriptedAdapter([])
    candidate, metadata = _run(feedback_context, retry)
    assert candidate is report and metadata['reason'] == 'same_report_feedback_already_attempted'
    assert not retry.messages


def test_changed_re_reviewed_report_can_use_last_shared_request_but_not_restart_budget(feedback_context):
    env, ctx, report, citation = feedback_context
    candidate, first = _run(feedback_context, ScriptedAdapter([_patch()]))
    assert first['model_calls'] == 1
    _review(candidate)  # A new independent verdict still finds an issue.
    adapter = ScriptedAdapter([_patch('所引段落记录经营概况；增长原因分项数据仍不足。')])
    repaired, second = _run((env, ctx, candidate, citation), adapter)
    assert second['changed'] and second['model_calls'] == 1 and adapter.tools == [None]
    assert '正向登记描述' in adapter.messages[0][0]['content']
    _review(repaired)
    extra = ScriptedAdapter([])
    last, third = _run((env, ctx, repaired, citation), extra)
    assert last is repaired and third['reason'] == 'shared_report_repair_allowance_exhausted'
    assert extra.messages == []


def test_review_metadata_alone_cannot_make_same_report_eligible_again(feedback_context):
    env, ctx, report, citation = feedback_context
    _run(feedback_context, ScriptedAdapter([{'content': '{"patches":[]}'}]))
    report['semantic_review']['note'] = 'metadata changed'
    report['semantic_feedback'] = {'changed': False}
    candidate, metadata = _run((env, ctx, report, citation), ScriptedAdapter([]))
    assert candidate is report and metadata['reason'] == 'same_report_feedback_already_attempted'


@pytest.mark.parametrize('response', [
    {'content': '{"patches":[{"where":"limitations[1]","text":""}]}'},
    {'content': '{"patches":[{"where":"summary","text":"替换不在问题清单的字段"}]}'},
    {'content': '{"patches":[{"where":"limitations[1]","text":"保留","calc_id":"Cnew"}]}'},
    {'content': '{"patches":[],"semantic_review":{"status":"completed"}}'},
])
def test_destructive_or_status_forging_patch_is_rejected(feedback_context, response):
    _, _, report, _ = feedback_context
    before = deepcopy(report)
    candidate, metadata = _run(feedback_context, ScriptedAdapter([response]))
    assert candidate is report and report == before and metadata['status'] == 'rejected'


def test_existing_numbers_cannot_be_removed_by_a_patch(feedback_context):
    _, _, report, _ = feedback_context
    report['limitations'][0] = '2024年是否披露增长原因尚待核查。'
    _review(report)
    candidate, metadata = _run(feedback_context, ScriptedAdapter([_patch('增长原因尚待核查。')]))
    assert candidate is report and metadata['reason'] == 'patch_removed_or_changed_existing_number'


def test_program_gate_rejects_new_unbound_amount(feedback_context):
    _, _, report, _ = feedback_context
    candidate, metadata = _run(feedback_context, ScriptedAdapter([_patch('报告营业收入为999亿元。')]))
    assert candidate is report and metadata['reason'] == 'patch_introduced_program_verification_problems'


def test_partial_review_does_not_enter_feedback(feedback_context):
    _, _, report, _ = feedback_context
    report['semantic_review']['status'] = 'partial'
    adapter = ScriptedAdapter([])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['reason'] == 'review_not_completed' and not adapter.messages


def test_more_than_two_local_tools_are_rejected_as_a_batch(feedback_context):
    _, _, report, _ = feedback_context
    adapter = ScriptedAdapter([{'content': '', 'tool_calls': [
        _tool('search_documents', {'query': '经营'}, f'call-{index}') for index in range(3)]}])
    candidate, metadata = _run(feedback_context, adapter)
    assert candidate is report and metadata['local_tool_steps'] == 0


def test_supplement_only_attaches_to_its_explicit_visible_location(feedback_context):
    env, _, report, citation = feedback_context
    report['limitations'].append('第二个独立限制。')
    report['key_findings'][0].pop('citations')
    plan = build_review_batches(env.db_path, 'Jfeedback', report,
                                supplemental_citations={'limitations[1]': [citation]})
    findings = [item for batch in plan['batches'] for item in json.loads(batch['messages'][1]['content'])['findings']]
    by_where = {item['where']: item for item in findings}
    assert by_where['limitations[1]']['evidence_refs']
    library = {key: value for batch in plan['batches']
               for key, value in json.loads(batch['messages'][1]['content'])['evidence_library'].items()}
    assert all(library[ref]['kind'] in {'same_job_recorded_scope', 'report_artifact_inventory'}
               for ref in by_where['limitations[2]']['evidence_refs'])
    assert any(library[ref]['kind'] == 'document' for ref in by_where['limitations[1]']['evidence_refs'])
    assert by_where['limitations[2]']['context_evidence_refs'] == []


def test_report_cannot_self_supply_supplemental_citations(feedback_context):
    env, _, report, citation = feedback_context
    report['key_findings'][0].pop('citations')
    report['supplemental_citations'] = {'limitations[1]': [citation]}
    plan = build_review_batches(env.db_path, 'Jfeedback', report)
    assert plan['supplemental_citations'] == {}
    assert all(item['kind'] in {'same_job_recorded_scope', 'report_artifact_inventory'}
               for batch in plan['batches']
               for item in json.loads(batch['messages'][1]['content'])['evidence_library'].values())
