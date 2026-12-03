"""Evidence projection/typed review contracts; no live model or data requests."""
import hashlib
import json
from pathlib import Path

import pytest

from app.agent.evidence_review import (_document_evidence, _table_context, build_review_batches,
                                       MAX_CONTEXT_CHARS)
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import get_job_scope, register_source, store_financial_records


@pytest.fixture
def typed_context(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jtyped','核对两年营业收入及差额','materials','[]','running',?)", (utcnow_iso(),))
    sid = ingest_upload(env.db_path, 'report.txt', '营业收入100元。'.encode(), max_bytes=10000)['source_id']
    register_source(env.db_path, 'Jtyped', sid, publish_date='2025-02-01')
    with db_conn(env.db_path) as conn:
        chunk = dict(conn.execute('SELECT * FROM chunks WHERE source_id=?', (sid,)).fetchone())
    return env, sid, chunk['id']


def _payloads(plan):
    return [json.loads(batch['messages'][1]['content']) for batch in plan['batches']]


def _calculation(env):
    records = store_financial_records(env.db_path, 'Jtyped', [
        {'entity_id': 'sec:CIK1', 'metric': 'revenue', 'value': value, 'unit': '元', 'currency': 'CNY',
         'source_url': 'https://www.sec.gov/Archives/test', 'announced_at': '2025-02-01'}
        for value in ('170899152276.34', '147693604994.14')])
    result = run_tool(ToolContext(env.db_path, 'Jtyped', [], 10), 'calculate', json.dumps({
        'expression': 'a-b', 'inputs': {'a': {'data_id': records[0]['data_id']},
                                        'b': {'data_id': records[1]['data_id']}},
        'output_unit': '亿元', 'display_precision': 2}))
    assert result['ok']
    return result['calc_id']


def test_complete_source_rows_survive_both_sides_of_excerpt(typed_context):
    env, sid, cid = typed_context
    excerpt = '第3行：营业收入 | 100 | 80'
    text = '第2行：营业总收入 | 110 | 90\n' + '完整行的说明' * 200 + '\n' + excerpt + '\n' + '完整后置说明' * 200
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, cid))
    citation = {'source_id': sid, 'chunk_id': cid, 'excerpt': excerpt}
    plan = build_review_batches(env.db_path, 'Jtyped', {'key_findings': [{'text': '收入', 'citations': [citation]}]})
    doc = next(item for item in _payloads(plan)[0]['evidence_library'].values() if item['kind'] == 'document')
    assert doc['original_snippet'] == text
    assert doc['original_truncated'] is False
    assert doc['source_chars'] == doc['projected_chars'] == len(text)
    assert doc['document_coverage'] == 'cited_chunk_only_not_entire_document'


def test_table_relations_do_not_resolve_headers_from_a_different_table():
    tables = [
        {'table_id': 'A', 'structure_status': 'parsed', 'row_count': 2, 'column_count': 1,
         'headers': [{'cell_id': 'A-H', 'row': 1, 'column': 1, 'text': '2024'}],
         'cells': [{'cell_id': 'A-C', 'row': 2, 'column': 1, 'text': '100', 'header_ids': ['B-H']}]},
        {'table_id': 'B', 'structure_status': 'parsed', 'row_count': 1, 'column_count': 1,
         'headers': [{'cell_id': 'B-H', 'row': 1, 'column': 1, 'text': '2099'}],
         'cells': [{'cell_id': 'B-H', 'row': 1, 'column': 1, 'text': '2099'}]},
    ]
    first, second = _table_context({'tables': tables}, 8)
    assert first['unresolved_header_ids'] == ['B-H'] and not first['relation_complete']
    assert first['headers'][0]['text'] == '2024'
    assert all(header['cell_id'] != 'B-H' for header in first['headers'])
    assert first['rows'][0]['complete'] is True and not first['full_table_present']
    assert second['full_table_present'] is True


def test_partial_or_ambiguous_structure_is_explicit_not_silently_completed():
    table = {'table_id': 'A', 'row_count': 1, 'column_count': 2,
             'headers': [{'cell_id': 'H', 'text': '2024'}, {'cell_id': 'H', 'text': '2023'}],
             'cells': [{'cell_id': 'C', 'row': 1, 'column': 1, 'text': '100',
                        'header_ids': ['H'], 'footnote_refs': ['not-present']}]}
    projected = _table_context({'tables': [table]}, 1)[0]
    assert projected['ambiguous_header_ids'] == ['H']
    assert projected['unresolved_footnote_ids'] == ['not-present']
    assert not projected['relation_complete'] and not projected['rows'][0]['complete']
    assert not projected['full_table_present']


def test_complete_oversize_evidence_stays_unreviewed_instead_of_cutting_rows(typed_context):
    env, sid, cid = typed_context
    text = '完整单行：' + '1' * 21000
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, cid))
    report = {'key_findings': [{'text': '首项', 'citations': [{'source_id': sid, 'chunk_id': cid, 'excerpt': '完整单行：'}]},
                               {'text': '第二项缺少证据'}]}
    plan = build_review_batches(env.db_path, 'Jtyped', report)
    assert plan['semantic_claim_indices'] == [1, 2]
    assert [item['finding_index'] for item in plan['unbatchable_items']] == [1]
    assert [index for batch in plan['batches'] for index in batch['global_indices']] == [2]
    assert all(batch['context_chars'] <= MAX_CONTEXT_CHARS for batch in plan['batches'])


def test_document_evidence_never_reads_a_source_outside_scope(typed_context):
    env, sid, cid = typed_context
    with db_conn(env.db_path) as conn:
        result = _document_evidence(conn, {}, {'source_id': sid, 'chunk_id': cid, 'excerpt': '营业收入100元。'})
    assert result['availability'] == 'unavailable' and 'original_snippet' not in result


def test_execution_claim_receives_coverage_limits_and_cannot_get_no_network_support_from_absence(typed_context):
    env, _, _ = typed_context
    report = {'limitations': ['本次未查询任何外部网络或供应商数据。',
                              '年报是否披露收入变动原因，本次未检索取证。']}
    plan = build_review_batches(env.db_path, 'Jtyped', report)
    assert not plan['deterministic_checks']
    for payload in _payloads(plan):
        snapshot = payload['evidence_library'][payload['research_scope_audit']['evidence_ref']]
        assert snapshot['recorded_tool_event_counts'] == []
        assert sum(e['kind'] == 'same_job_recorded_scope' for e in payload['evidence_library'].values()) == 1
        for item in payload['findings']:
            assert item['review_kind'] == 'mixed_scope'
            receipts = [payload['evidence_library'][ref] for ref in item['evidence_refs']]
            audit = next(e for e in receipts if e['kind'] == 'same_job_recorded_scope')
            assert audit['coverage']['network_attempts'] == 'not_available'
            assert audit['coverage']['proves_no_external_data_requests'] is False


def test_finite_artifact_grammar_checks_counts_and_conversion_without_model(typed_context):
    env, _, _ = typed_context
    calc_id = _calculation(env)
    report = {'key_findings': [{'text': '差额', 'calc_id': calc_id}],
              'limitations': ['本报告包含1处直接计算引用。', '本报告引用1个不同计算记录。',
                              '本任务保存了2条计算记录。', f'计算记录{calc_id}已从元换算为亿元。',
                              f'计算记录{calc_id}未进行单位换算。', '本任务已登记的来源共1个。']}
    plan = build_review_batches(env.db_path, 'Jtyped', report)
    checks = plan['deterministic_checks']
    assert [check['status'] for check in checks] == ['supports', 'supports', 'contradicts', 'supports', 'contradicts', 'supports']
    assert {check['finding_index'] for check in checks} == set(range(2, 8))
    model_indices = {index for batch in plan['batches'] for index in batch['global_indices']}
    assert model_indices == {1}
    assert model_indices | {c['finding_index'] for c in checks} == set(plan['semantic_claim_indices'])
    assert all(c['method'].startswith('deterministic_finite_') for c in checks)


@pytest.mark.parametrize('text', [
    '此前说“本任务保存了1条计算记录”不准确。',
    '本任务保存了1条计算记录，全部计算都正确。',
    '如果本任务保存了1条计算记录，便可以通过。',
    '本报告未另行换算两笔原值。',
    '计算记录Cunknown已从元换算为亿元且保证正确。',
])
def test_unknown_artifact_prose_is_never_auto_supported(typed_context, text):
    env, _, _ = typed_context
    plan = build_review_batches(env.db_path, 'Jtyped', {'limitations': [text]})
    assert plan['deterministic_checks'] == []
    assert plan['semantic_claim_indices'] == [1]
    assert sum(len(batch['global_indices']) for batch in plan['batches']) == 1


def test_artifact_scope_receipt_binds_current_calculation_inputs_and_keeps_conflicting_report_claims(typed_context):
    env, _, _ = typed_context
    calc_id = _calculation(env)
    report = {'key_findings': [{'text': '营业总收入是另一科目。'},
                               {'text': '营业收入差额', 'calc_id': calc_id}],
              'limitations': ['本报告未给出营业收入变动原因结论，也未对营业总收入作出断言。',
                              '本报告未用营业总收入进行差额计算。']}
    plan = build_review_batches(env.db_path, 'Jtyped', report)
    assert plan['deterministic_checks'] == []
    for payload in _payloads(plan):
        for item in payload['findings']:
            if item['where'].startswith('limitations['):
                artifact = next(payload['evidence_library'][ref] for ref in item['evidence_refs']
                                if payload['evidence_library'][ref]['kind'] == 'report_artifact_inventory')
                assert any(field['text'] == '营业总收入是另一科目。' for field in artifact['visible_fields'])
                assert artifact['coverage']['execution_history'] == 'not_available'
                calc_refs = artifact['referenced_calculation_evidence_refs']
                assert len(calc_refs) == 1
                calculation = payload['evidence_library'][calc_refs[0]]
                assert calculation['calc_id'] == calc_id and calculation['numeric_binding_status'] == 'verified'
                assert calculation['input_evidence_missing'] is False
                inputs = [payload['evidence_library'][ref['evidence_id']] for ref in calculation['input_evidence_refs']]
                assert len(inputs) == 2
                assert {e['metric'] for e in inputs} == {'revenue'}
    assert all(batch['context_chars'] <= MAX_CONTEXT_CHARS for batch in plan['batches'])


def test_scope_and_source_attribution_instructions_do_not_turn_mixed_claims_into_automatic_support(typed_context):
    env, _, _ = typed_context
    texts = ['仅使用所选年报。',
             '本报告未给出变动原因结论，也从未使用其他科目。',
             '执行范围仅限于已保存工具事件。',
             '原值与计算差额均取自年报。']
    plan = build_review_batches(env.db_path, 'Jtyped', {'limitations': texts})
    assert plan['deterministic_checks'] == []
    assert len(plan['semantic_claim_indices']) == len(texts)
    messages = plan['batches'][0]['messages']
    system = messages[0]['content']
    assert '唯一登记来源不证明“仅使用该来源”' in system
    assert '混合原值与计算差额' in system
    assert '不能把待审否定句自身当证据' in system
    assert '未对其他科目作任何断言' in system
    claims = [item['claim'] for payload in _payloads(plan) for item in payload['findings']]
    assert claims == texts


def test_saved_failure_projection_keeps_total_revenue_row_without_regrading_history(tmp_path):
    from evals.review_repair import copy_saved_database
    root = Path(__file__).resolve().parents[1]
    source = root / 'data/evaluations/review-repair-v4-20261022/live/evaluation.sqlite'
    if not source.exists():
        pytest.skip('historical saved trial is unavailable in this checkout')
    files = [Path(str(source) + suffix) for suffix in ('', '-wal', '-shm') if Path(str(source) + suffix).exists()]
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    database = tmp_path / 'saved-replay.sqlite'
    copy_saved_database(database, source)
    with db_conn(database) as conn:
        row = conn.execute("SELECT id,report_json FROM jobs WHERE mode='materials' AND report_json IS NOT NULL").fetchone()
        report_before = row['report_json']
        report = json.loads(report_before)
    old_review = json.dumps(report.get('semantic_review'), sort_keys=True)
    plan = build_review_batches(database, row['id'], report)
    assert plan['total_visible_claims'] == 25 and len(plan['semantic_claim_indices']) == 24
    assert plan['unbatchable_items'] == [] and plan['deterministic_checks'] == []
    assert set(index for batch in plan['batches'] for index in batch['global_indices']) == set(plan['semantic_claim_indices'])
    for payload in _payloads(plan):
        docs = [item for item in payload['evidence_library'].values() if item['kind'] == 'document']
        assert any('第2行：一、营业总收入 |  | 174,144,069,958.25 | 150,560,330,316.45' in item['original_snippet']
                   for item in docs)
        assert all(item['original_truncated'] is False for item in docs)
        assert any(table['table_id'] == 'P63-T2' and table['projected_rows'] == [1, 2, 3, 4, 5]
                   and not table['full_table_present'] for item in docs for table in item['structured_context'])
    assert all(batch['context_chars'] <= MAX_CONTEXT_CHARS for batch in plan['batches'])
    assert json.dumps(report.get('semantic_review'), sort_keys=True) == old_review
    with db_conn(database) as conn:
        assert conn.execute('SELECT report_json FROM jobs WHERE id=?', (row['id'],)).fetchone()[0] == report_before
    assert before == {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
