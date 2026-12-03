"""独立语义复核上下文守卫和覆盖率；模型回复为明确测试替身。"""
import json

import pytest

from app.agent.evidence_review import MAX_CONTEXT_CHARS, build_review_messages, parse_review_response
from app.agent.report import normalize_report, report_to_markdown
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import register_source, store_financial_records


@pytest.fixture
def review_evidence(env):
    with db_conn(env.db_path) as conn:
        for job_id in ('Jreview', 'Jother'):
            conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,cutoff_date)"
                         " VALUES (?,'研究营收','research','[]','running',?,'2025-03-01')", (job_id, utcnow_iso()))
    good = ingest_upload(env.db_path, 'good.txt', '公开报告：营业收入100美元。'.encode(), max_bytes=10000)['source_id']
    outside = ingest_upload(env.db_path, 'outside.txt', 'OTHER_JOB_PRIVATE_SOURCE_CONTENT'.encode(), max_bytes=10000)['source_id']
    future = ingest_upload(env.db_path, 'future.txt', 'FUTURE_EXCLUDED_SOURCE_CONTENT'.encode(), max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jreview', good, publish_date='2025-02-01')
    register_source(env.db_path, 'Jother', outside, publish_date='2025-02-01')
    register_source(env.db_path, 'Jreview', future, publish_date='2025-04-01')
    with db_conn(env.db_path) as conn:
        chunks = {sid: dict(conn.execute('SELECT * FROM chunks WHERE source_id=?', (sid,)).fetchone())
                  for sid in (good, outside, future)}
    record = store_financial_records(env.db_path, 'Jreview', [{
        'entity_id': 'sec:CIK1', 'metric': 'revenue', 'value': 100, 'unit': 'USD', 'announced_at': '2025-02-01',
        'source_url': 'https://www.sec.gov/Archives/report', 'raw_record': {'SECRET_UNUSED_FIELD': 'DO_NOT_INCLUDE_RAW'}}])[0]
    return env, good, outside, future, chunks, record


def _citation(sid, chunks):
    return {'source_id': sid, 'chunk_id': chunks[sid]['id'], 'excerpt': chunks[sid]['text']}


def test_context_only_reads_task_scope_and_excludes_future_sources(review_evidence):
    env, good, outside, future, chunks, record = review_evidence
    report = {'key_findings': [{'type': 'fact', 'text': '营收100美元',
        'citations': [_citation(sid, chunks) for sid in (good, outside, future)],
        'data_citations': [{'data_id': record['data_id']}]}]}
    messages = build_review_messages(env.db_path, 'Jreview', report)
    text = messages[1]['content']
    assert chunks[good]['text'] in text
    assert 'OTHER_JOB_PRIVATE_SOURCE_CONTENT' not in text and 'FUTURE_EXCLUDED_SOURCE_CONTENT' not in text
    assert 'DO_NOT_INCLUDE_RAW' not in text
    payload = json.loads(text)
    assert payload['findings'][0]['finding_index'] == 1
    assert sum(e.get('availability') == 'unavailable' for e in payload['findings'][0]['evidence']) == 2


def test_calculations_bind_input_evidence_without_loading_foreign_calculation(review_evidence):
    env, _, _, _, _, record = review_evidence
    calculation = run_tool(ToolContext(env.db_path, 'Jreview', [], 10), 'calculate', json.dumps(
        {'expression': 'revenue * 2', 'inputs': {'revenue': {'data_id': record['data_id']}}}))
    foreign = run_tool(ToolContext(env.db_path, 'Jother', [], 10), 'calculate', '{"expression":"87654321 * 2"}')
    messages = build_review_messages(env.db_path, 'Jreview', {'key_findings': [
        {'type': 'calculation', 'text': '双倍营收200美元', 'calc_id': calculation['calc_id']},
        {'type': 'calculation', 'text': '外部计算', 'calc_id': foreign['calc_id']} ]})
    payload = json.loads(messages[1]['content'])
    evidence = payload['findings'][0]['evidence'][0]
    assert evidence['calc_id'] == calculation['calc_id'] and evidence['input_evidence'][0]['data_id'] == record['data_id']
    assert payload['findings'][1]['evidence'][0]['availability'] == 'unavailable'
    assert '87654321' not in messages[1]['content']


def test_context_budget_and_finding_limit_are_explicit(review_evidence):
    env, good, _, _, chunks, _ = review_evidence
    report = {'key_findings': [{'type': 'fact', 'text': '超长结论' * 5000,
        'citations': [_citation(good, chunks)] * 10} for _ in range(30)]}
    messages = build_review_messages(env.db_path, 'Jreview', report)
    assert sum(len(message['content']) for message in messages) <= MAX_CONTEXT_CHARS
    payload = json.loads(messages[1]['content'])
    assert payload['requested_indices'] == list(range(1, 21))
    assert payload['total_findings'] == 30 and all(f['evidence_truncated'] for f in payload['findings'])


def test_complete_review_discards_private_reasoning_fields():
    content = json.dumps({'status': 'completed', 'reasoning_content': 'PRIVATE_CHAIN', 'checks': [
        {'finding_index': 2, 'status': 'contradicts', 'reason': '原文数值不同', 'reasoning_content': 'PRIVATE_CHAIN'},
        {'finding_index': 1, 'status': 'supports', 'reason': '所引数据与表述一致'}]})
    parsed = parse_review_response(content, 2)
    assert parsed['status'] == 'completed' and [c['finding_index'] for c in parsed['checks']] == [1, 2]
    assert 'PRIVATE_CHAIN' not in json.dumps(parsed)
    assert '不保证' in parsed['note']


def test_missing_indices_cannot_be_declared_completed():
    parsed = parse_review_response('{"status":"completed","checks":[{"finding_index":1,"status":"supports","reason":"有证据"}]}', 3)
    assert parsed['status'] == 'partial' and parsed['missing_indices'] == [2, 3]
    assert parse_review_response('{"checks":[]}', 3)['status'] == 'failed'


@pytest.mark.parametrize('checks', [
    [{'finding_index': 1, 'status': 'supports', 'reason': 'x'}] * 2,
    [{'finding_index': 0, 'status': 'supports', 'reason': 'x'}],
    [{'finding_index': True, 'status': 'supports', 'reason': 'x'}],
    [{'finding_index': '1', 'status': 'supports', 'reason': 'x'}],
    [{'finding_index': 3, 'status': 'supports', 'reason': 'x'}],
    [{'finding_index': 1, 'status': 'verified', 'reason': 'x'}],
    [{'finding_index': 1, 'status': {}, 'reason': 'x'}],
    [{'finding_index': 1, 'status': 'supports', 'reason': ''}],
    [None],
])
def test_invalid_or_duplicate_review_items_fail_without_partial_pass(checks):
    parsed = parse_review_response(json.dumps({'checks': checks}), 2)
    assert parsed['status'] == 'failed' and parsed['checks'] == []


@pytest.mark.parametrize('content', [None, '', '不是JSON', '{}', '[]', '{"checks":true}'])
def test_malformed_review_responses_are_structured_failures(content):
    assert parse_review_response(content, 2)['status'] == 'failed'


def test_json_fence_and_public_reason_length():
    parsed = parse_review_response('解释\n```json\n' + json.dumps({'checks': [
        {'finding_index': 1, 'status': 'insufficient', 'reason': '证据不足。' * 1000}]}) + '\n```', 1)
    assert parsed['status'] == 'completed' and len(parsed['checks'][0]['reason']) == 600


def test_markdown_displays_independent_review_and_comparison_warnings(review_evidence):
    env, _, _, _, _, _ = review_evidence
    report = normalize_report({'summary': '比較报告', 'key_findings': [{'type': 'inference', 'text': '营收判断'}],
        'comparison': {'table': {'headers': ['公司', '收入'], 'rows': [['公司A', '100美元']]}}}, '比较')
    report['semantic_review'] = {'status': 'partial', 'checks': [
        {'finding_index': 1, 'status': 'contradicts', 'reason': '财务记录与结论不同'}], 'missing_indices': [2],
        'raw_model_response': 'PRIVATE_RAW_RESPONSE'}
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id='Jreview'").fetchone())
    md = report_to_markdown(report, job, [], {'comparison_warnings': [
        {'row': 1, 'field': 'currency', 'blocking': True, 'reason': '币种USD与CNY不同'}]})
    assert '独立模型证据复核' in md and '证据矛盾' in md and '未复核发现：2' in md
    assert '币种USD与CNY不同' in md and '阻断可比性核验' in md
    assert 'PRIVATE_RAW_RESPONSE' not in md and '不保证结论真实或完整' in md


@pytest.mark.parametrize('status,label', [('failed', '复核失败'), ('skipped', '未执行复核')])
def test_markdown_keeps_review_failure_or_skip_visible(review_evidence, status, label):
    env, _, _, _, _, _ = review_evidence
    report = normalize_report({'summary': '报告'}, '研究')
    report['semantic_review'] = {'status': status, 'checks': [], 'error': '预算不足'}
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id='Jreview'").fetchone())
    md = report_to_markdown(report, job, [], {})
    assert label in md and '预算不足' in md


def test_twelve_findings_keep_all_calculation_inputs_before_document_snippets(review_evidence):
    env, good, _, _, chunks, base = review_evidence
    records = store_financial_records(env.db_path, 'Jreview', [
        {**base, 'entity_id': 'sec:CIK2', 'metric': metric, 'value': value, 'value_text': str(value), 'name': '示例上市公司',
         'provider': 'sec_edgar', 'raw_tag': tag, 'accounting_basis': 'us-gaap',
         'period_start': '2024-01-01', 'period_end': '2024-12-31',
         'comparability_note': '存在不同会计概念口径，应结合报告核查。' * 8}
        for metric, value, tag in [('revenue', 100, 'RevenueFromContractWithCustomerExcludingAssessedTax'),
                                  ('net_income', 20, 'NetIncomeLoss')]])
    revenue, income = records
    calc = run_tool(ToolContext(env.db_path, 'Jreview', [], 10), 'calculate', json.dumps(
        {'expression': 'ni / rev * 100', 'inputs': {'ni': {'data_id': income['data_id']},
                                                 'rev': {'data_id': revenue['data_id']}}}))
    report = {'key_findings': [{'type': 'calculation', 'text': '示例公司净利润除以收入的比率。',
        'calc_id': calc['calc_id'], 'citations': [_citation(good, chunks)]} for _ in range(12)]}
    messages = build_review_messages(env.db_path, 'Jreview', report)
    payload = json.loads(messages[1]['content'])
    assert sum(len(message['content']) for message in messages) <= MAX_CONTEXT_CHARS
    for finding in payload['findings']:
        calculation = next(candidate for candidate in finding['evidence'] if candidate['kind'] == 'calculation')
        assert {candidate['data_id'] for candidate in calculation['input_evidence']} == {income['data_id'], revenue['data_id']}
        assert {candidate['input_name'] for candidate in calculation['input_evidence']} == {'ni', 'rev'}


def test_multi_record_fact_retains_both_records_with_twelve_findings(review_evidence):
    env, good, _, _, chunks, base = review_evidence
    second = store_financial_records(env.db_path, 'Jreview', [{**base, 'entity_id': 'sec:CIK2',
        'metric_scope': 'customer_contract_revenue_excluding_assessed_tax',
        'raw_tag': 'RevenueFromContractWithCustomerExcludingAssessedTax'}])[0]
    report = {'key_findings': [{'type': 'fact', 'text': '两家公司均有收入记录',
        'data_citations': [{'data_id': base['data_id']}, {'data_id': second['data_id']}],
        'citations': [_citation(good, chunks)]} for _ in range(12)]}
    payload = json.loads(build_review_messages(env.db_path, 'Jreview', report)[1]['content'])
    assert len(payload['findings']) == 12
    for finding in payload['findings']:
        assert {candidate['data_id'] for candidate in finding['evidence'] if candidate['kind'] == 'financial_record'} == {base['data_id'], second['data_id']}
