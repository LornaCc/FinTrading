"""Offline batch/coverage regressions. Model responses below are explicit test doubles."""
import json
import time
from types import SimpleNamespace

import pytest

from app.agent import runner
from app.agent.evidence_review import MAX_CONTEXT_CHARS, build_review_batches, build_review_messages
from app.agent.numeric_chain import visible_claims
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.model.adapter import ModelError
from app.model.budget import ModelBudgetExceeded
from app.research_store import register_source, store_financial_records


@pytest.fixture
def batch_context(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jbatch','核查年度营业收入','research','[]','running',?)", (utcnow_iso(),))
    sid = ingest_upload(env.db_path, 'public.txt', '示例公司2024年度营业收入100元，2023年度营业收入80元。'.encode(),
                        max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jbatch', sid, publish_date='2025-02-01')
    with db_conn(env.db_path) as conn:
        chunk = dict(conn.execute('SELECT * FROM chunks WHERE source_id=?', (sid,)).fetchone())
    citation = {'source_id': sid, 'chunk_id': chunk['id'], 'excerpt': chunk['text']}
    return env, citation


def _report(citation, count=25):
    return {'key_findings': [{'type': 'fact', 'text': f'第{index}个位置：2024年度营业收入100元。',
                             'citations': [citation]} for index in range(1, count + 1)]}


def _all_items(plan):
    return [item for batch in plan['batches'] for item in json.loads(batch['messages'][1]['content'])['findings']]


def _reply(messages, status='supports', omit=()):
    payload = json.loads(messages[-1]['content'])
    checks = [{'finding_index': item['finding_index'], 'status': status, 'reason': '离线测试替身判断'}
              for item in payload['findings'] if item['finding_index'] not in omit]
    return SimpleNamespace(message={'content': json.dumps({'checks': checks})})


def test_all_visible_occurrences_are_batched_without_top20_or_context_deletion(batch_context):
    env, citation = batch_context
    report = _report(citation, 31)
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    assert len(plan['batches']) == 2
    assert plan['semantic_claim_indices'] == list(range(1, 32))
    assert [item['global_finding_index'] for item in _all_items(plan)] == list(range(1, 32))
    assert [item['claim'] for item in _all_items(plan)] == [view['text'] for view in visible_claims(report)]
    assert plan['unbatchable_items'] == []
    for batch in plan['batches']:
        payload = json.loads(batch['messages'][1]['content'])
        assert payload['requested_indices'] == list(range(1, len(payload['findings']) + 1))
        assert {item['kind'] for item in payload['evidence_library'].values()} == {'document', 'same_job_recorded_scope'}
        assert batch['context_chars'] == len(json.dumps(batch['messages'], ensure_ascii=False, separators=(',', ':')))
        assert batch['context_chars'] <= MAX_CONTEXT_CHARS


def test_headers_title_row_and_scope_use_explicit_context_without_auto_support(batch_context):
    env, citation = batch_context
    report = {'summary': '营业收入100元', 'summary_claim_ids': ['revenue'],
              'claims': [{'claim_id': 'revenue', 'text': '2024年度营业收入100元', 'citations': [citation]}],
              'comparison': {'title': '示例公司合并营业收入', 'headers': ['指标', '2099年度', '差额'],
                             'rows': [['营业收入', {'value': '100', 'unit': '元', 'claim_id': 'revenue'},
                                       {'value': '20', 'unit': '元', 'claim_id': 'revenue'}]],
                             'notes': ['两笔数字取自同一份材料。']},
              'limitations': ['本报告未使用外部交叉验证。']}
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    items = {item['where']: item for item in _all_items(plan)}
    excluded = plan['not_applicable_items']
    assert len(excluded) == 1 and excluded[0]['where'] == 'comparison.headers[1]'
    assert excluded[0]['status'] == 'not_applicable'
    assert all('status' not in item for item in items.values())
    for where in ('comparison.title', 'comparison.headers[2]', 'comparison.headers[3]',
                  'comparison.rows[1][1]', 'comparison.notes[1]', 'limitations[1]'):
        assert items[where]['context_evidence_refs'] and not items[where]['evidence_missing']
    assert items['comparison.headers[2]']['claim'] == '2099年度'  # Contradictory header is preserved.
    assert items['comparison.headers[2]']['claim_ids'] == []  # Context is not fabricated binding.
    payload = json.loads(plan['batches'][0]['messages'][1]['content'])
    snapshot = payload['evidence_library'][payload['research_scope_audit']['evidence_ref']]
    assert snapshot['eligible_sources'][0]['name'] == 'public.txt'
    assert snapshot['recorded_tool_event_counts'] == []


@pytest.mark.parametrize('header', ['指标（合并口径）', '指标（母公司口径）'])
def test_qualified_label_header_follows_row_bindings_without_certifying_scope(batch_context, header):
    env, citation = batch_context
    report = {'claims': [{'claim_id': 'revenue', 'text': '2024年度合并营业收入100元', 'citations': [citation]}],
              'comparison': {'headers': [header, '2024年度'],
                             'rows': [['营业收入', {'value': '100', 'unit': '元', 'claim_id': 'revenue'}]]}}
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    assert plan['not_applicable_indices'] == [] and plan['deterministic_checks'] == []
    payload = json.loads(plan['batches'][0]['messages'][1]['content'])
    item = next(item for item in payload['findings'] if item['where'] == 'comparison.headers[1]')
    assert item['claim'] == header and 'status' not in item
    assert item['context_relation'] == 'same_column_with_row_bindings'
    assert any(payload['evidence_library'][ref]['original_snippet'] == citation['excerpt']
               for ref in item['context_evidence_refs'])


@pytest.mark.parametrize('text', [
    '本任务只登记该材料；本报告的收入原值取自该材料。',
    '本任务只使用该材料，未访问其他资料。',
])
def test_mixed_scope_has_distinct_inventory_body_and_original_proof_links(batch_context, text):
    env, citation = batch_context
    report = {'claims': [{'claim_id': 'amount', 'text': '2024年度营业收入100元', 'citations': [citation]}],
              'question_scope': {'scope_notes': [text]}}
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    assert plan['deterministic_checks'] == []
    payload = json.loads(plan['batches'][0]['messages'][1]['content'])
    item = next(item for item in payload['findings'] if item['where'] == 'question_scope.scope_notes[1]')
    proof = item['scope_evidence']; library = payload['evidence_library']
    assert item['claim'] == text and item['review_kind'] == 'mixed_scope' and 'status' not in item
    assert library[proof['registered_inventory']]['coverage']['registered_sources'] == 'complete_same_job_inventory_at_snapshot'
    assert library[proof['registered_inventory']]['coverage']['proves_no_external_data_requests'] is False
    assert any(field['text'] == text for field in library[proof['current_report']]['visible_fields'])
    assert proof['current_report'] not in proof['financial_bindings']
    assert any(library[ref]['original_snippet'] == citation['excerpt'] for ref in proof['financial_bindings'])


def test_nested_calculation_inputs_are_deduplicated_without_dropping_either_input(batch_context):
    env, _ = batch_context
    records = store_financial_records(env.db_path, 'Jbatch', [
        {'entity_id': 'sec:CIK1', 'metric': metric, 'value': value, 'unit': 'USD',
         'source_url': 'https://www.sec.gov/Archives/test', 'announced_at': '2025-02-01'}
        for metric, value in (('revenue', '100.000000000000000001'), ('net_income', '20.000000000000000001'))])
    ctx = ToolContext(env.db_path, 'Jbatch', [], 10)
    calc = run_tool(ctx, 'calculate', json.dumps({'expression': 'ni / rev * 100', 'inputs': {
        'ni': {'data_id': records[1]['data_id']}, 'rev': {'data_id': records[0]['data_id']}}}))
    assert calc['ok']
    report = {'key_findings': [{'type': 'calculation', 'text': f'第{i}处净利率', 'calc_id': calc['calc_id']}
                               for i in range(25)]}
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    for batch in plan['batches']:
        library = json.loads(batch['messages'][1]['content'])['evidence_library']
        calculations = [item for item in library.values() if item['kind'] == 'calculation']
        assert len(calculations) == 1 and not calculations[0]['input_evidence_missing']
        refs = calculations[0]['input_evidence_refs']
        assert {item['input_name'] for item in refs} == {'ni', 'rev'}
        assert {library[item['evidence_id']]['data_id'] for item in refs} == {r['data_id'] for r in records}
        assert {library[item['evidence_id']]['value'] for item in refs} == {r['value'] for r in records}


def test_context_cap_counts_json_escaping_and_oversize_claim_stays_explicitly_missing(batch_context):
    env, citation = batch_context
    report = _report(citation, 2)
    report['key_findings'][0]['text'] = '"\\\n' * 7000
    plan = build_review_batches(env.db_path, 'Jbatch', report)
    assert [item['finding_index'] for item in plan['unbatchable_items']] == [1]
    assert plan['semantic_claim_indices'] == [1, 2]
    assert [item['global_finding_index'] for item in _all_items(plan)] == [2]
    assert all(batch['context_chars'] <= MAX_CONTEXT_CHARS for batch in plan['batches'])


def test_runner_maps_local_indices_and_preserves_insufficient_contradictions_and_missing(batch_context, monkeypatch):
    env, citation = batch_context
    report = _report(citation, 25)
    calls = []

    def model_call(conn, settings, adapter, job_id, messages, tools, started, **kwargs):
        calls.append(kwargs)
        return _reply(messages, 'insufficient', omit=(3,)) if len(calls) == 1 else _reply(messages, 'contradicts')

    monkeypatch.setattr(runner, '_model_call', model_call)
    with db_conn(env.db_path) as conn:
        result = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic())
    assert len(calls) == 2 and all(call['budget_phase'] == 'semantic_review' for call in calls)
    assert result['status'] == 'partial' and result['missing_indices'] == [3]
    assert {c['finding_index'] for c in result['checks'] if c['status'] == 'contradicts'} == set(range(21, 26))
    assert not any(c['status'] == 'supports' for c in result['checks'])
    assert result['coverage']['reviewed_semantic_items'] == 24
    assert result['coverage']['missing_semantic_items'] == 1


@pytest.mark.parametrize('error_type', [ModelError, ModelBudgetExceeded, runner.JobTimeout])
def test_second_batch_failure_retains_first_batch_and_never_retries_whole_task(batch_context, monkeypatch, error_type):
    env, citation = batch_context
    calls = []

    def model_call(conn, settings, adapter, job_id, messages, tools, started, **kwargs):
        calls.append(messages)
        if len(calls) == 2:
            raise error_type('TEST_DOUBLE exhausted budget or deadline')
        return _reply(messages)

    monkeypatch.setattr(runner, '_model_call', model_call)
    with db_conn(env.db_path) as conn:
        result = runner._review_evidence(conn, env, None, 'Jbatch', _report(citation), time.monotonic())
    # Reopen after the failure: the first batch survives even if final report
    # submission is later refused by the job deadline or cancellation rules.
    with db_conn(env.db_path) as conn:
        receipts = [json.loads(row['detail_json']) for row in conn.execute(
            "SELECT detail_json FROM events WHERE job_id='Jbatch' AND name='evidence_review_batch' ORDER BY id")]
    assert len(receipts) == 1 and receipts[0]['status'] == 'completed'
    assert [item['finding_index'] for item in receipts[0]['checks']] == list(range(1, 21))
    assert receipts[0]['missing_indices'] == []
    assert len(calls) == 2
    assert result['status'] == 'partial' and len(result['checks']) == 20
    assert result['missing_indices'] == list(range(21, 26))
    assert result['review_batches'][1]['error_type'] == error_type.__name__


def test_structural_metadata_is_not_counted_as_support_or_missing(batch_context, monkeypatch):
    env, citation = batch_context
    report = _report(citation, 1)
    report['comparison'] = {'headers': ['指标', '2024年度'], 'rows': []}
    monkeypatch.setattr(runner, '_model_call', lambda *args, **kwargs: _reply(args[4], 'insufficient'))
    with db_conn(env.db_path) as conn:
        result = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic())
    assert result['status'] == 'completed'  # Coverage complete, quality still insufficient.
    assert result['missing_indices'] == [] and result['not_applicable_indices'] == [2]
    assert result['semantic_claim_indices'] == [1, 3]
    assert [c['status'] for c in result['checks']] == ['insufficient', 'insufficient']
    assert result['coverage'] == {'visible_items': 3, 'semantic_items': 2, 'reviewed_semantic_items': 2,
                                  'not_applicable_items': 1, 'missing_semantic_items': 0}


def test_cancellation_is_never_swallowed_as_a_review_failure(batch_context, monkeypatch):
    env, citation = batch_context

    def cancel(*args, **kwargs):
        raise runner.JobCancelled()

    monkeypatch.setattr(runner, '_model_call', cancel)
    with db_conn(env.db_path) as conn, pytest.raises(runner.JobCancelled):
        runner._review_evidence(conn, env, None, 'Jbatch', _report(citation, 1), time.monotonic())


def test_empty_or_duplicate_batch_response_cannot_fabricate_coverage(batch_context, monkeypatch):
    env, citation = batch_context
    monkeypatch.setattr(runner, '_model_call', lambda *args, **kwargs: SimpleNamespace(message={'content':
        '{"checks":[{"finding_index":1,"status":"supports","reason":"x"},'
        '{"finding_index":1,"status":"supports","reason":"x"}]}'}))
    with db_conn(env.db_path) as conn:
        result = runner._review_evidence(conn, env, None, 'Jbatch', _report(citation, 2), time.monotonic())
    assert result['status'] == 'failed' and result['checks'] == [] and result['missing_indices'] == [1, 2]



def test_legacy_single_request_exposes_incomplete_coverage_and_every_omitted_index(batch_context):
    env, citation = batch_context
    report = _report(citation, 25)
    payload = json.loads(build_review_messages(env.db_path, 'Jbatch', report)[1]['content'])
    assert payload['coverage_complete'] is False
    assert payload['total_visible_claims'] == 25
    assert payload['omitted_global_indices'] == sorted(set(range(1, 26)) - set(payload['requested_indices']))
    assert set(payload['omitted_global_indices']) >= set(range(21, 26))
