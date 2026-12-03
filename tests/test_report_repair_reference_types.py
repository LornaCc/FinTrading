"""Repair candidates preserve typed evidence and never mutate saved live trials."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import time

import pytest

from app.agent.report import extract_final_json, normalize_report
from app.agent.runner import _repair_problem_context, _repair_reference_type_errors, _repair_report
from app.agent.tools import run_tool
from app.agent.verify import verify_report
from app.db import db_conn
from app.model.adapter import ModelResponse
from app.research_store import store_financial_records
from fake_adapter import FakeAdapter, final_response
from test_numeric_decimal_pipeline import bound_decimal_pipeline


@pytest.fixture
def typed_references(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    record = store_financial_records(env.db_path, ctx.job_id, [{
        'entity_id': 'test:issuer', 'metric': 'revenue', 'value': '170899152276.34', 'unit': '元',
        'currency': 'CNY', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
        'provider': 'test_double', 'source_url': 'https://example.com/filing'}])[0]
    calc = run_tool(ctx, 'calculate_difference', json.dumps({
        'minuend': {'fact_id': facts['2024']['fact_id']},
        'subtrahend': {'fact_id': facts['2023']['fact_id']}, 'output_unit': '亿元'}))
    assert calc['ok']
    ids = {'fact_id': facts['2024']['fact_id'], 'data_id': record['data_id'], 'calc_id': calc['calc_id']}
    return env, ctx, facts, ids


def fact_report(facts):
    text = '2024年度营业收入170899152276.34元。'
    return normalize_report({'schema_version': '3', 'summary': text, 'summary_claim_ids': ['revenue'],
        'claims': [{'claim_id': 'revenue', 'type': 'fact', 'text': text, 'value': '170899152276.34',
                    'unit': '元', 'fact_id': facts['2024']['fact_id']}],
        'key_findings': [{'type': 'fact', 'text': text, 'claim_ids': ['revenue']}]}, '核对年度收入')


def test_repair_feedback_identifies_second_fact_not_third_calculation():
    report = normalize_report({'schema_version': '3', 'key_findings': [
        {'type': 'fact', 'text': '2024年原值', 'claim_ids': ['year24']},
        {'type': 'fact', 'text': '同一行“2023 年度”列显示原值', 'claim_ids': ['year23']},
        {'type': 'calculation', 'text': '两年差额', 'claim_ids': ['delta']},
    ]}, '年度比较')
    problems = [{'where': 'key_findings[2]', 'reason': '实体不匹配'},
                {'where': 'key_findings[2].citations[1]', 'reason': '引用问题'},
                {'where': 'unknown.path', 'reason': '结构问题'}]
    feedback = _repair_problem_context(report, problems)
    for item in feedback[:2]:
        assert item['array_index_base'] == 1
        assert item['target'] == {'where': 'key_findings[2]',
                                 'text': '同一行“2023 年度”列显示原值', 'claim_ids': ['year23']}
    assert feedback[2]['target'] is None


def test_repair_receives_actual_mismatched_subject_and_bound_entities(typed_references):
    env, ctx, facts, _ = typed_references
    original = fact_report(facts)
    original['summary'] = '五粮液2024年度营业收入170899152276.34元。'
    adapter = FakeAdapter([final_response(fact_report(facts))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic())
    payload = json.loads(adapter.calls[0]['messages'][1]['content'])
    problem = next(item for item in payload['verification_problems'] if item['where'] == 'summary')
    observation = next(item for item in problem['observations'] if item['check'] == 'entity_label_mismatch')
    assert observation['observed'] == '五粮液'
    assert observation['amount'] == '170899152276.34'
    assert '贵州茅台酒股份有限公司' in observation['expected']
    assert observation['context_source'] == 'amount_clause'
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']


@pytest.mark.parametrize('actual,field', [
    ('fact_id', 'data_id'), ('fact_id', 'calc_id'), ('data_id', 'fact_id'),
    ('data_id', 'calc_id'), ('calc_id', 'fact_id'), ('calc_id', 'data_id'),
])
def test_gate_rejects_registered_cross_type_references(typed_references, actual, field):
    env, ctx, _, ids = typed_references
    candidate = {'claims': [{'claim_id': 'test', field: ids[actual]}]}
    with db_conn(env.db_path) as conn:
        errors = _repair_reference_type_errors(conn, ctx.job_id, candidate)
    assert errors == [{'where': f'claims[1].{field}', 'reference_id': ids[actual],
                       'expected_field': field, 'registered_fields': [actual],
                       'reason': 'saved_reference_type_mismatch'}]


@pytest.mark.parametrize('shorthand', ['string', 'list'])
def test_gate_checks_raw_data_citation_shorthand_before_normalization(typed_references, shorthand):
    env, ctx, _, ids = typed_references
    value = ids['fact_id'] if shorthand == 'string' else [ids['fact_id']]
    with db_conn(env.db_path) as conn:
        errors = _repair_reference_type_errors(conn, ctx.job_id, {'data_citations': value})
    assert len(errors) == 1 and errors[0]['registered_fields'] == ['fact_id']


def test_gate_uses_registered_types_and_is_not_general_verification(typed_references):
    env, ctx, facts, ids = typed_references
    with db_conn(env.db_path) as conn:
        assert not _repair_reference_type_errors(conn, ctx.job_id, {'claims': [{k: v} for k, v in ids.items()]})
        assert not _repair_reference_type_errors(conn, 'unrelated_job', {'data_id': ids['fact_id']})
        assert not _repair_reference_type_errors(conn, ctx.job_id, {'data_id': 'Fnot_registered'})
    report = fact_report(facts)
    report['key_findings'][0]['data_citations'] = [{'data_id': 'Fnot_registered'}]
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


def test_repair_keeps_previous_report_when_candidate_introduces_new_failure(typed_references):
    env, ctx, facts, _ = typed_references
    original = fact_report(facts)
    original['summary'] = '2024年度营业收入999元。'
    bad = fact_report(facts)
    bad['key_findings'][0]['text'] = '2024年度营业收入888元。'
    adapter = FakeAdapter([final_response(bad), final_response(fact_report(facts))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic())
        event = conn.execute("SELECT detail_json FROM events WHERE name='report_repair_regression_rejected'").fetchone()
    assert event is not None
    saved = json.loads(event[0])
    assert any(problem['where'] == 'key_findings[1]' for problem in saved['new_problems'])
    retry = json.loads(adapter.calls[1]['messages'][1]['content'])
    assert retry['report'] == original
    assert retry['previous_candidate_program_regressions'] == saved['new_problems']
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']


def test_unchanged_program_problems_stop_repair_and_leave_shared_semantic_allowance(typed_references):
    from app.agent.semantic_feedback import _repair_calls, MAX_SHARED_REPAIR_CALLS
    env, ctx, facts, _ = typed_references
    original = fact_report(facts)
    original['summary'] = '五粮液2024年度营业收入170899152276.34元。'
    candidate = deepcopy(original)
    candidate['limitations'] = ['本报告未给出变动原因结论。']
    adapter = FakeAdapter([final_response(candidate), final_response(fact_report(facts))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic())
        event = json.loads(conn.execute("SELECT detail_json FROM events WHERE name='report_repair_no_progress'").fetchone()[0])
        assert _repair_calls(conn, ctx.job_id) == 1 < MAX_SHARED_REPAIR_CALLS
    assert len(adapter.calls) == 1 and repaired == original
    assert event['candidate'] == candidate and event['problems']
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']


def test_second_program_repair_receives_semantic_feedback_before_shared_budget_exhaustion(typed_references, monkeypatch):
    from app.agent import runner, semantic_feedback
    env, ctx, facts, _ = typed_references
    original = fact_report(facts)
    original['summary'] = '2024年度营业收入888元。'
    original['key_findings'][0]['text'] = '2024年度营业收入999元。'
    original['question_scope']['scope_notes'] = ['仅使用所选材料。']
    first = deepcopy(original)
    first['summary'] = fact_report(facts)['summary']
    final = fact_report(facts)
    final['question_scope']['scope_notes'] = ['本任务登记了所选材料。']
    order, reviewed = [], []

    class OrderedAdapter(FakeAdapter):
        def chat(self, *args, **kwargs):
            order.append('repair')
            return super().chat(*args, **kwargs)

    def reviewer(conn, settings, adapter, job_id, report, started, **kwargs):
        order.append('review')
        reviewed.append(deepcopy(report))
        # Deliberately withhold approval of the second candidate, proving the
        # coordinator cannot turn a model repair into semantic supports.
        return {'status': 'completed', 'checks': [{'finding_index': 1,
                'where': 'question_scope.scope_notes[1]', 'status': 'insufficient',
                'reason': '离线复核替身：缺乏执行历史证明'}]}

    def feedback(conn, settings, adapter, job_id, report, ctx, started):
        order.append('feedback')
        assert semantic_feedback._repair_calls(conn, job_id) == 2
        return report, {'changed': False, 'reason': 'shared_report_repair_allowance_exhausted'}

    monkeypatch.setattr(runner, '_review_evidence', reviewer)
    monkeypatch.setattr(semantic_feedback, 'refine_report', feedback)
    adapter = OrderedAdapter([final_response(first), final_response(final)])
    with db_conn(env.db_path) as conn:
        repaired = runner._review_and_repair_report(conn, env, adapter, ctx.job_id, original, ctx, time.monotonic())
        assert semantic_feedback._repair_calls(conn, ctx.job_id) == 2
    assert order == ['repair', 'review', 'repair', 'review', 'feedback']
    second = json.loads(adapter.calls[1]['messages'][1]['content'])
    assert second['verification_problems'][0]['where'] == 'key_findings[1]'
    assert second['semantic_problems'][0]['target']['text'] == '仅使用所选材料。'
    assert '不构造 ID 或数值' in adapter.calls[1]['messages'][0]['content']
    assert repaired['semantic_review']['checks'][0]['status'] == 'insufficient'
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']


def test_program_repair_entry_cannot_reset_persisted_shared_allowance(typed_references):
    from app.db import add_event
    env, ctx, facts, _ = typed_references
    original = fact_report(facts)
    original['summary'] = '2024年度营业收入999元。'
    adapter = FakeAdapter([final_response(fact_report(facts))])
    with db_conn(env.db_path) as conn:
        add_event(conn, ctx.job_id, 'research', 'report_repair', 'first persisted attempt')
        add_event(conn, ctx.job_id, 'research', 'semantic_feedback_model_attempt', 'second persisted attempt')
        assert _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic()) is original
    assert adapter.calls == []


def test_rejected_candidate_is_saved_and_does_not_replace_report(typed_references):
    env, ctx, facts, ids = typed_references
    original = fact_report(facts)
    original['summary'] = '2024年度营业收入999元。'
    original_snapshot = deepcopy(original)
    bad = fact_report(facts)
    bad['key_findings'][0]['data_citations'] = [{'data_id': ids['fact_id']}]
    bad_response = final_response(bad)
    good = fact_report(facts)
    adapter = FakeAdapter([bad_response, final_response(good)])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic())
        events = conn.execute("SELECT detail_json FROM events WHERE name='report_repair_candidate_rejected'").fetchall()
        saved = json.loads(events[0][0])
    assert len(adapter.calls) == 2 and len(events) == 1
    assert original == original_snapshot
    assert saved['candidate'] == bad and saved['raw_model_content'] == bad_response.message['content']
    assert saved['attempt'] == 1 and saved['reasons'][0]['registered_fields'] == ['fact_id']
    second_input = json.loads(adapter.calls[1]['messages'][1]['content'])
    assert second_input['execution_scope_snapshot'].startswith('[execution_scope_snapshot]\n')
    assert 'proves_no_external_data_requests' in second_input['execution_scope_snapshot']
    assert second_input['report'] == original
    assert second_input['previous_candidate_reference_errors'] == saved['reasons']
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']
    prompt = adapter.calls[0]['messages'][0]['content']
    assert 'FinancialFact 使用 claims[].fact_id' in prompt
    assert '三类ID禁止互换' in prompt
    assert '数值单元格附 data_citations 或 calc_id' not in prompt


@pytest.mark.parametrize('binding_error', ['wrong_namespace', 'wrong_fact'])
def test_gate_allows_correction_of_an_invalid_existing_binding(typed_references, binding_error):
    env, ctx, facts, ids = typed_references
    original = fact_report(facts)
    claim = original['claims'][0]
    if binding_error == 'wrong_namespace':
        claim['data_id'] = claim.pop('fact_id')
    else:
        claim['fact_id'] = facts['2023']['fact_id']
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, original)['all_checks_passed']
    adapter = FakeAdapter([final_response(fact_report(facts))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, ctx.job_id, original, time.monotonic())
        assert not conn.execute("SELECT 1 FROM events WHERE name='report_repair_candidate_rejected'").fetchone()
    assert len(adapter.calls) == 1
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, repaired)['all_checks_passed']


def test_saved_live_repair_candidates_are_rejected_without_touching_trial(env, tmp_path):
    from evals.review_repair import copy_saved_database
    trial = Path(__file__).resolve().parents[1] / 'data/evaluations/harness-contract-v5-20261022/numeric-patch-live/background-v2-001'
    source = trial / 'evaluation.sqlite'
    if not source.exists():
        pytest.skip('saved real trial is not shipped with the source distribution')
    files = [Path(str(source) + suffix) for suffix in ('', '-wal', '-shm') if Path(str(source) + suffix).exists()]
    files += [trial / 'model-trace.jsonl', trial / 'artifacts.json']
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    database = tmp_path / 'copied-live.sqlite'
    copy_saved_database(database, source)
    settings = replace(env, db_path=database)
    trace = [json.loads(line) for line in (trial / 'model-trace.jsonl').read_text().splitlines()]
    responses = {item['request_id']: item for item in trace if item['kind'] == 'model_response'}
    original = normalize_report(extract_final_json(responses[18]['message']['content']), '核对年度收入')
    original_snapshot = deepcopy(original)
    adapter = FakeAdapter([ModelResponse(message=deepcopy(responses[i]['message']), finish_reason='stop', usage={})
                           for i in (19, 20)])
    job_id = responses[18]['job_id']
    with db_conn(database) as conn:
        saved_job = conn.execute('SELECT report_json,model_calls FROM jobs WHERE id=?', (job_id,)).fetchone()
        event_count = conn.execute('SELECT count(*) FROM events').fetchone()[0]
        reasons = [_repair_reference_type_errors(conn, job_id, extract_final_json(responses[i]['message']['content']))
                   for i in (19, 20)]
        repaired = _repair_report(conn, settings, adapter, job_id, original, time.monotonic())
        assert conn.execute('SELECT count(*) FROM events').fetchone()[0] == event_count
        after_job = conn.execute('SELECT report_json,model_calls FROM jobs WHERE id=?', (job_id,)).fetchone()
    assert len(adapter.calls) == 0 and [len(item) for item in reasons] == [2, 4]
    assert repaired == original_snapshot == original
    assert after_job['report_json'] == saved_job['report_json']
    assert after_job['model_calls'] == saved_job['model_calls']
    # Rejection preserves the original incomplete state; it never manufactures green.
    checked = verify_report(database, job_id, ['Seval_moutai_2024'], repaired)
    assert not checked['all_checks_passed']
    assert len(checked['problems']) == 4
    assert not any('不属于当前任务' in item['reason'] for item in checked['problems'])
    assert before == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
