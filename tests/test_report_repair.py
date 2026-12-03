"""报告修正不会改变真实工具记录；验证调用预算、取消和失败保留。"""
import json
import time

import pytest

from app.agent.report import normalize_report
from app.agent.runner import JobCancelled, JobTimeout, _repair_report, _append_record_scope_notes, _finish_with_report
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.model.adapter import ModelError
from app.research_store import store_financial_records
from fake_adapter import FakeAdapter, final_response


def evidence(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,period_start,period_end)"
                     " VALUES ('Jrepair','比较营收','research','running','[]',?,'2024-01-01','2024-12-31')", (utcnow_iso(),))
    record = store_financial_records(env.db_path, 'Jrepair', [{
        'entity_id': 'test:1', 'metric': 'revenue', 'value': 100, 'unit': 'USD',
        'period_start': '2023-01-01', 'period_end': '2023-12-31',
        'provider': 'test_double', 'source_url': 'https://example.com/filing',
    }])[0]
    def report(value):
        return normalize_report({'summary': '营收研究', 'key_findings': [{
            'type': 'fact', 'text': f'营收{value}美元', 'result_value': value,
            'result_unit': 'USD', 'data_citations': [{'data_id': record['data_id']}],
        }]}, '比较营收')
    return record, report


def test_repair_reports_real_value_and_records_usage(env):
    record, report = evidence(env)
    adapter = FakeAdapter([final_response(report(100))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, 'Jrepair', report(999), time.monotonic())
        row = conn.execute("SELECT * FROM jobs WHERE id='Jrepair'").fetchone()
        assert row['model_calls'] == 1 and row['prompt_tokens'] == 20
    assert verify_report(env.db_path, 'Jrepair', [], repaired)['all_checks_passed']
    request = json.loads(adapter.calls[0]['messages'][1]['content'])
    assert request['financial_records'][0]['value'] == '100'
    assert request['verification_problems']
    assert adapter.calls[0]['tools'] is False and adapter.calls[0]['deadline'] is not None


def test_repair_has_two_call_limit_and_keeps_failed_verification(env):
    _, report = evidence(env)
    adapter = FakeAdapter([final_response(report(999)), final_response(report(998))])
    with db_conn(env.db_path) as conn:
        result = _repair_report(conn, env, adapter, 'Jrepair', report(997), time.monotonic())
    assert len(adapter.calls) == 2
    assert not verify_report(env.db_path, 'Jrepair', [], result)['all_checks_passed']


def test_repair_failure_preserves_original_report(env):
    _, report = evidence(env)
    original = report(999)
    adapter = FakeAdapter([ModelError('test failure')])
    with db_conn(env.db_path) as conn:
        assert _repair_report(conn, env, adapter, 'Jrepair', original, time.monotonic()) == original


def test_repair_skips_valid_or_near_deadline_report(env):
    _, report = evidence(env)
    adapter = FakeAdapter([])
    with db_conn(env.db_path) as conn:
        _repair_report(conn, env, adapter, 'Jrepair', report(100), time.monotonic())
        _repair_report(conn, env, adapter, 'Jrepair', report(999), time.monotonic() - env.total_timeout + 1)
    assert not adapter.calls


def test_repair_cancelled_before_call(env):
    _, report = evidence(env)
    adapter = FakeAdapter([])
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id='Jrepair'")
        with pytest.raises(JobCancelled):
            _repair_report(conn, env, adapter, 'Jrepair', report(999), time.monotonic())
    assert not adapter.calls


def test_outside_period_cited_baseline_is_disclosed(env):
    record, report = evidence(env)
    result = report(100)
    with db_conn(env.db_path) as conn:
        _append_record_scope_notes(conn, 'Jrepair', result)
    assert any(record['data_id'] in note and '同比基期' in note for note in result['question_scope']['scope_notes'])


def test_combined_second_repair_cannot_drop_backend_period_disclosure(env, monkeypatch):
    from app.agent import runner, semantic_feedback
    from app.agent.tools import ToolContext
    record, report = evidence(env)
    original = report(999)
    original['summary'] = '营收888美元'
    adapter = FakeAdapter([final_response(report(999)), final_response(report(100))])
    reviewed_notes = []

    def reviewer(conn, settings, adapter, job_id, value, started, **kwargs):
        reviewed_notes.append(list(value['question_scope']['scope_notes']))
        return {'status': 'completed', 'checks': []}

    monkeypatch.setattr(runner, '_review_evidence', reviewer)
    monkeypatch.setattr(semantic_feedback, 'refine_report', lambda conn, settings, adapter, job_id, value, ctx, started:
                        (value, {'changed': False}))
    with db_conn(env.db_path) as conn:
        result = runner._review_and_repair_report(conn, env, adapter, 'Jrepair', original,
            ToolContext(env.db_path, 'Jrepair', [], 10), time.monotonic())
    assert len(adapter.calls) == len(reviewed_notes) == 2
    assert all(any(record['data_id'] in note and '同比基期' in note for note in notes) for notes in reviewed_notes)
    assert result['question_scope']['scope_notes'] == reviewed_notes[-1]


def test_report_commit_rejects_expired_deadline(env):
    _, report = evidence(env)
    with db_conn(env.db_path) as conn:
        with pytest.raises(JobTimeout):
            _finish_with_report(conn, env, 'Jrepair', report(100), deadline=time.monotonic() - 1)
        row = conn.execute("SELECT status,report_json FROM jobs WHERE id='Jrepair'").fetchone()
        assert row['status'] == 'running' and row['report_json'] is None


def test_normalized_comparison_survives_model_repair_round_trip(env):
    record, report = evidence(env)
    original = report(999)
    original['comparison'] = {'title': '比较表', 'headers': ['指标', 'A'], 'rows': [
        ['营收', {'value': 100, 'unit': 'USD', 'data_citations': [{'data_id': record['data_id']}], 'citations': []}]], 'notes': []}
    corrected = report(100)
    corrected['comparison'] = original['comparison']
    adapter = FakeAdapter([final_response(corrected)])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, 'Jrepair', original, time.monotonic())
    assert repaired['comparison']['rows'] == original['comparison']['rows']
    assert verify_report(env.db_path, 'Jrepair', [], repaired)['all_checks_passed']
    assert normalize_report(repaired, '比较营收')['comparison'] == repaired['comparison']


def test_repair_cannot_erase_unverified_comparison(env):
    record, report = evidence(env)
    original = report(100)
    original['comparison'] = {'title': '比较表', 'headers': ['指标', 'A'], 'rows': [
        ['营收', {'value': 999, 'unit': 'USD', 'data_citations': [{'data_id': record['data_id']}], 'citations': []}]], 'notes': []}
    adapter = FakeAdapter([final_response(report(100)), final_response(report(100))])
    with db_conn(env.db_path) as conn:
        repaired = _repair_report(conn, env, adapter, 'Jrepair', original, time.monotonic())
    assert len(adapter.calls) == 1 and repaired == original
    assert not verify_report(env.db_path, 'Jrepair', [], repaired)['all_checks_passed']


def test_calculation_detail_scopes_inputs_to_the_owning_job(env):
    from app.agent.tools import ToolContext, run_tool
    from app.main import get_calculation_evidence
    from fastapi import HTTPException
    record, _ = evidence(env)
    calc = run_tool(ToolContext(env.db_path, 'Jrepair', [], 10), 'calculate', json.dumps({
        'expression': 'revenue / revenue * 100', 'inputs': {'revenue': {'data_id': record['data_id']}}}))
    assert calc['ok']
    result = get_calculation_evidence('Jrepair', calc['calc_id'])
    assert result['calculation']['inputs']['revenue']['value'] == '100'
    assert result['calculation']['input_evidence']['revenue']['data_id'] == record['data_id']
    assert [r['data_id'] for r in result['input_records']] == [record['data_id']]
    with pytest.raises(HTTPException) as error:
        get_calculation_evidence('Jelsewhere', calc['calc_id'])
    assert error.value.status_code == 404


@pytest.mark.parametrize('value,valid', [('2023-12-31', True), ('2023-01-01 至 2023-12-31', True),
                                       ('2024-12-31', False), ('2022-01-01 至 2023-12-31', False)])
def test_period_cells_match_actual_record_metadata(env, value, valid):
    record, report = evidence(env)
    result = report(100)
    result['comparison'] = {'headers': ['期间', 'A'], 'rows': [['实际期间', {
        'value': value, 'data_citations': [{'data_id': record['data_id']}]}]]}
    assert verify_report(env.db_path, 'Jrepair', [], result)['all_checks_passed'] is valid
