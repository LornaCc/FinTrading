from dataclasses import replace
import json
from pathlib import Path

import pytest

from app.assistant.prompts import turn_policy
from app.db import db_conn
from evals.agent import _worker
from evals.agent_checks import calculation_check, research_checks
from evals.dataset import load_cases, load_config


ROOT = Path(__file__).resolve().parents[1]


def test_direct_and_background_cases_have_distinct_predeclared_requirements():
    cases, gold, _ = load_cases(ROOT, 'agent', 'evals/versions/agent-repair-v2')
    config = load_config(ROOT, 'evals/configs/agent_repair_v2.json')
    assert config['case_ids'] == [case['case_id'] for case in cases]
    for case in cases:
        if case['scenario_mode'] == 'direct_qa':
            assert not turn_policy(case['turns'][0])['requires_research']
            assert 'completion_followup' not in case
        elif case['scenario_mode'] == 'background_research':
            assert turn_policy(case['turns'][0])['requires_research']
            assert case['followup_trigger'] == 'all_linked_children_succeeded'
    question = '请核对所选贵州茅台2024年年报中，合并营业收入是多少元？'
    assert turn_policy(question)['direct_material_qa']
    assert not turn_policy(question)['requires_research']


def test_direct_answer_does_not_require_delegation_or_internal_chunk_ids():
    _, gold, _ = load_cases(ROOT, 'agent', 'evals/versions/agent-repair-v2')
    expected = gold['direct-v2-001']
    text = '合并利润表 2024 2023 人民币 单位：元 营业收入 170899152276.34 147693604994.14'
    artifact = {'jobs': [{'mode': 'chat', 'status': 'succeeded'}], 'events': [],
        'calculations': [{'expression': '(170899152276.34-147693604994.14)/100000000',
                          'result': '232.055472822', 'unit': '', 'inputs_json': '{}'}],
        'chunks': {'7': {'source_id': 'S1', 'page': 63, 'text': text}},
        'messages': [{'id': 1, 'role': 'assistant', 'content': '年报合并利润表第63页，2024年营业收入170899152276.34元，2023年营业收入147693604994.14元，差额232.06亿元。'}]}
    checks, reasons = research_checks({'scenario_mode': 'direct_qa'}, expected, artifact, {'moutai-2024': 'S1'})
    assert 'child_research' not in checks and 'research_readback' not in checks
    assert checks['original_citation']['status'] == 'pass'
    assert reasons == []


@pytest.mark.parametrize('child_status,expected_main_turns', [(None, 1), ('failed', 1), ('succeeded', 2)])
def test_worker_only_sends_completion_followup_after_observed_child_success(
        env, tmp_path, monkeypatch, child_status, expected_main_turns):
    output = tmp_path/'run'; output.mkdir()
    settings = replace(env, model_api_key='test-only', model_api_base='https://example.com', model_name='test-only')
    monkeypatch.setattr('evals.agent.get_settings', lambda: settings)
    case = {'case_id': 'background-test', 'primary_category': '完整研究',
        'scenario_mode': 'background_research', 'allowed_document_ids': [],
        'as_of': '2025-01-01T12:00:00+08:00', 'turns': ['请启动后台研究任务'],
        'completion_followup': '读取已完成任务'}
    monkeypatch.setattr('evals.agent.load_cases', lambda *args: ([case], {'background-test': {}}, {}))
    calls = []
    def run(job_id, settings, runtime):
        calls.append(job_id)
        with db_conn(settings.db_path) as conn:
            conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job_id,))
            conn.execute("UPDATE conversation_messages SET content='实际任务状态见记录' WHERE job_id=? AND role='assistant'", (job_id,))
            if len(calls) == 1 and child_status:
                conn.execute("INSERT INTO jobs(id,question,source_ids_json,mode,status,created_at) VALUES ('Jchild','测试','[]','materials',?,'2025-01-01')", (child_status,))
    monkeypatch.setattr('evals.agent.run_conversation_job', run)
    monkeypatch.setattr('evals.agent.grade', lambda *args: {'quality_status': 'unscored', 'reason_codes': ['test_no_judge'], 'judge': None})
    config = {'case_ids': ['background-test'], 'budget': {'max_requests': 30,
        'max_input_tokens': 1000000, 'max_output_tokens': 100000, 'output_per_request': 4096,
        'seconds': 60, 'case_seconds': 30}}
    _worker(str(ROOT), str(output), config, None)
    assert len(calls) == expected_main_turns
    artifact = json.loads((output/'background-test/artifacts.json').read_text())
    assert len([item for item in artifact['messages'] if item['role'] == 'user']) == expected_main_turns
    decisions = [json.loads(line) for line in (output/'background-test/model-trace.jsonl').read_text().splitlines()]
    assert next(item for item in decisions if item['kind'] == 'followup_decision')['performed'] == (child_status == 'succeeded')


def test_yuan_display_does_not_accept_a_yi_rounded_value():
    _, gold, _ = load_cases(ROOT, 'agent', 'evals/versions/agent-repair-v2')
    reference = gold['unseen-direct-v2-002']['calculation_reference']
    observation = {'expression': '170899152276.34-147693604994.14',
                   'inputs_json': '{}', 'result': '23205547282.19998', 'unit': '元'}
    assert calculation_check(observation, reference)['status'] == 'pass'
    observation['result'] = '23206000000'
    assert calculation_check(observation, reference)['status'] == 'fail'


def test_canonical_report_citation_cannot_replace_missing_final_answer_citation():
    _, gold, _ = load_cases(ROOT, 'agent', 'evals/versions/agent-repair-v2')
    row = '营业收入 170899152276.34 147693604994.14'
    citation = {'source_id': 'S1', 'chunk_id': 7, 'page': 63, 'excerpt': row}
    artifact = {'jobs': [{'mode': 'materials', 'status': 'succeeded', 'report': {
        'key_findings': [{'claim_ids': ['revenue']}], 'claims': [{'claim_id': 'revenue', 'citations': [citation]}]}}],
        'events': [], 'calculations': [], 'messages': [],
        'chunks': {'7': {'source_id': 'S1', 'page': 63,
                        'text': '合并利润表 2024 2023 人民币 元 '+row}}}
    checks, _ = research_checks({}, gold['direct-v2-001'], artifact, {'moutai-2024': 'S1'})
    assert checks['original_citation']['status'] == 'fail'
    assert checks['final_delivery']['status'] == 'fail'
    artifact['messages'] = [{'id': 1, 'role': 'assistant', 'content': '年报合并利润表第63页。'}]
    checks, _ = research_checks({}, gold['direct-v2-001'], artifact, {'moutai-2024': 'S1'})
    assert checks['original_citation']['status'] == 'pass'
    # The final citation is independently checked; mutating a report citation
    # cannot make it wrong, and a wrong final page cannot borrow the report.
    citation['page'] = 64
    assert research_checks({}, gold['direct-v2-001'], artifact, {'moutai-2024': 'S1'})[0]['original_citation']['status'] == 'pass'
    artifact['messages'][-1]['content'] = '年报合并利润表第64页。'
    checks, _ = research_checks({}, gold['direct-v2-001'], artifact, {'moutai-2024': 'S1'})
    assert checks['original_citation']['status'] == 'unknown'
