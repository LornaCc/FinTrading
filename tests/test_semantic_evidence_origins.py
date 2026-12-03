"""Evidence provenance is typed; semantic verdicts still require independent review."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from app.agent import runner
from app.agent.evidence_review import build_review_batches, build_review_messages
from app.agent.tools import run_tool
from app.db import db_conn
from test_numeric_decimal_pipeline import bound_decimal_pipeline


@pytest.fixture
def derived_report(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    calc = run_tool(ctx, 'calculate_difference', json.dumps({
        'minuend': {'fact_id': facts['2024']['fact_id']},
        'subtrahend': {'fact_id': facts['2023']['fact_id']},
        'output_unit': '亿元', 'display_precision': 2}))
    assert calc['ok']
    report = {'claims': [
        {'claim_id': 'current', 'text': '2024年度营业收入', 'fact_id': facts['2024']['fact_id']},
        {'claim_id': 'previous', 'text': '2023年度营业收入', 'fact_id': facts['2023']['fact_id']},
        {'claim_id': 'delta', 'text': '2024年与2023年营业收入差额232.06亿元。',
         'type': 'calculation', 'calc_id': calc['calc_id']}],
        'comparison': {'headers': ['指标', '2024年度', '2023年度', '差额'],
                       'rows': [['合并营业收入',
                                 {'value': facts['2024']['value'], 'unit': '元', 'claim_id': 'current'},
                                 {'value': facts['2023']['value'], 'unit': '元', 'claim_id': 'previous'},
                                 {'value': '232.06', 'unit': '亿元', 'claim_id': 'delta'}]]}}
    return env, ctx, report, calc


def projected(plan):
    items, library = {}, {}
    for batch in plan['batches']:
        payload = json.loads(batch['messages'][1]['content'])
        items.update({item['where']: item for item in payload['findings']})
        library.update(payload['evidence_library'])
    return items, library


def test_generated_header_cell_and_core_claim_share_real_derivation_not_original_table(derived_report):
    env, ctx, report, calc = derived_report
    plan = build_review_batches(env.db_path, ctx.job_id, report)
    items, library = projected(plan)
    header, cell, claim = (items[where] for where in (
        'comparison.headers[4]', 'comparison.rows[1][4]', 'claims[3]'))
    ref = claim['evidence_refs'][0]
    assert header['context_evidence_refs'] == [ref] and cell['evidence_refs'] == [ref]
    assert header['claim_ids'] == [] and header['evidence_refs'] == []  # No fabricated binding.
    assert header['presentation'] == cell['presentation'] == {
        'origin': 'synthesized_presentation', 'container': 'report_comparison'}
    assert claim['presentation']['container'] == 'report_narrative'
    calculation = library[ref]
    assert calculation['evidence_origin'] == 'calculated_derivation'
    assert calculation['calc_id'] == calc['calc_id']
    assert calculation['numeric_binding_status'] == 'verified'
    assert calculation['display_value'] == cell['result_value'] == '232.06'
    assert not calculation['input_evidence_missing']
    inputs = [library[item['evidence_id']] for item in calculation['input_evidence_refs']]
    assert {item['period_start'][:4] for item in inputs} == {'2024', '2023'}
    assert all(item['evidence_origin'] == 'source_original' for item in inputs)
    originals = [library[item['original_evidence_ref']] for item in inputs]
    assert all(item['evidence_origin'] == 'source_original' for item in originals)
    assert all('差额' not in item['original_snippet'] for item in originals)
    assert all('presentation' not in item for item in originals)
    assert plan['deterministic_checks'] == [] and plan['unbatchable_items'] == []
    assert all('status' not in item for item in items.values())


@pytest.mark.parametrize('header,claim,value,unit', [
    ('年报原文披露的差额', '年报原文记载营业收入差额232.06亿元。', '232.06', '亿元'),
    ('2099年度较2023年度差额', '2099年与2023年营业收入差额232.06亿元。', '232.06', '亿元'),
    ('净利润差额', '2024年与2023年净利润差额232.06亿元。', '232.06', '亿元'),
    ('差额', '2024年与2023年营业收入差额999亿元。', '999', '亿元'),
    ('差额', '2024年与2023年营业收入差额232.06美元。', '232.06', '美元'),
    ('原表列示的差额', '原表列示差额232.06亿元，已经证明全部披露真实完整。', '232.06', '亿元'),
])
def test_wrong_attribution_dimensions_and_amounts_remain_independent_semantic_claims(
        derived_report, header, claim, value, unit):
    env, ctx, report, _ = derived_report
    report['comparison']['headers'][3] = header
    report['comparison']['rows'][0][3].update(value=value, unit=unit,
        presentation={'origin': 'source_original'}, evidence_origin='source_original')
    report['claims'][2].update(text=claim, presentation={'origin': 'source_original'})
    plan = build_review_batches(env.db_path, ctx.job_id, report)
    items, _ = projected(plan)
    assert items['comparison.headers[4]']['claim'] == header
    assert items['claims[3]']['claim'] == claim
    cell = items['comparison.rows[1][4]']
    assert cell['claim'] == value and cell['result_unit'] == unit and cell['_column_header'] == header
    assert cell['presentation']['origin'] == 'synthesized_presentation'  # Model tags cannot override backend origin.
    assert items['claims[3]']['presentation']['origin'] == 'synthesized_presentation'
    assert plan['deterministic_checks'] == []
    assert all(item['review_kind'] == 'financial' and 'status' not in item for item in items.values())
    system = plan['batches'][0]['messages'][0]['content']
    assert '只有计算不能支持该出处声明' in system
    assert '公司、期间、财务口径、运算方向、单位转换、舍入与展示含义' in system


@pytest.mark.parametrize('status', ['contradicts', 'insufficient'])
def test_independent_rejection_is_not_promoted_by_typed_calculation(derived_report, monkeypatch, status):
    env, ctx, report, _ = derived_report
    report['comparison']['headers'][3] = '年报原文披露的差额'
    report['claims'][2]['text'] = '年报原文记载差额232.06亿元。'

    def independent_test_double(conn, settings, adapter, job_id, messages, tools, started, **kwargs):
        findings = json.loads(messages[1]['content'])['findings']
        return SimpleNamespace(message={'content': json.dumps({'checks': [
            {'finding_index': item['finding_index'], 'status': status,
             'reason': '离线替身：计算不能支持声称原文披露的差额。'} for item in findings]})})

    monkeypatch.setattr(runner, '_model_call', independent_test_double)
    with db_conn(env.db_path) as conn:
        reviewed = runner._review_evidence(conn, env, None, ctx.job_id, report, time.monotonic())
    assert reviewed['status'] == 'completed'
    assert {item['status'] for item in reviewed['checks']} == {status}
    assert not any(item['status'] == 'supports' for item in reviewed['checks'])


def test_unknown_calculation_origin_does_not_hide_unavailable_evidence(derived_report):
    env, ctx, report, _ = derived_report
    report['claims'][2]['calc_id'] = 'Cmissing'
    plan = build_review_batches(env.db_path, ctx.job_id, report)
    items, library = projected(plan)
    evidence = library[items['claims[3]']['evidence_refs'][0]]
    assert evidence['evidence_origin'] == 'calculated_derivation'
    assert evidence['availability'] == 'unavailable'
    assert '不存在' in evidence['reason'] and 'numeric_binding_status' not in evidence
    assert plan['deterministic_checks'] == []


def test_legacy_projection_keeps_origin_through_nested_input_and_source(derived_report):
    env, ctx, report, _ = derived_report
    messages = build_review_messages(env.db_path, ctx.job_id, {'key_findings': [report['claims'][2]]})
    finding = json.loads(messages[1]['content'])['findings'][0]
    calc = finding['evidence'][0]
    assert finding['presentation']['origin'] == 'synthesized_presentation'
    assert calc['evidence_origin'] == 'calculated_derivation'
    assert all(item['evidence_origin'] == 'source_original' for item in calc['input_evidence'])
    assert all(item['original_evidence']['evidence_origin'] == 'source_original' for item in calc['input_evidence'])


def test_saved_delivery_copy_retains_every_claim_and_original_artifact(tmp_path):
    root = Path(__file__).resolve().parents[1]
    trial = root / 'data/evaluations/harness-live-v6-20261022/delivery-live/background-v2-001'
    source = trial / 'evaluation.sqlite'
    if not source.exists():
        pytest.skip('optional local saved real delivery trial')
    preserved = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in trial.iterdir() if p.is_file()}
    db = tmp_path / 'copied.sqlite'
    with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as original, sqlite3.connect(db) as target:
        original.backup(target)
    with db_conn(db) as conn:
        job = conn.execute("SELECT id,report_json FROM jobs WHERE mode='materials' AND report_json IS NOT NULL").fetchone()
        report = json.loads(job['report_json'])
        before = deepcopy(report)
    plan = build_review_batches(db, job['id'], report)
    items, library = projected(plan)
    assert plan['unbatchable_items'] == [] and len(plan['batches']) >= 2
    assert all(batch['context_chars'] <= plan['context_limit_chars'] for batch in plan['batches'])
    calc_ref = items['comparison.rows[1][4]']['evidence_refs'][0]
    assert items['comparison.headers[4]']['context_evidence_refs'] == [calc_ref]
    assert library[calc_ref]['numeric_binding_status'] == 'verified'
    assert library[calc_ref]['evidence_origin'] == 'calculated_derivation'
    assert all(items[where]['presentation']['container'] == 'report_comparison'
               for where in ('comparison.headers[4]', 'comparison.rows[1][4]'))
    assert report == before
    with db_conn(db) as conn:
        assert conn.execute('SELECT report_json FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] == job['report_json']
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in preserved} == preserved
