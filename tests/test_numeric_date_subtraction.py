"""Narrow year-subtraction grammar, using the immutable saved real report."""
import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest

from app.agent.numeric_chain import _entity_prefix, _year_subtraction_order, _check_year_subtraction_order
from app.agent.verify import verify_report
from app.agent.report import normalize_report
from app.agent.tools import run_tool
from app.db import db_conn
from evals.numeric_replay import _copy_database
from test_numeric_decimal_pipeline import bound_decimal_pipeline, calculate, verified
from evals.numeric_replay import build_numeric_report
from test_numeric_chain import citation_context, _fact


ROOT = Path(__file__).resolve().parents[1]
SAVED = ROOT / 'data/evaluations/background-numeric-v3-20261022/background-v2-001'


@pytest.mark.parametrize('text', [
    '2024年度减2023年度营业收入差额为232.055472822亿元。',
    '2024年减2023年营业收入差额为232.055472822亿元。',
    '2024年减去2023年营业收入差额为232.055472822亿元。',
    '2024 年 减去 2023 年 的营业收入差额为232.06亿元。',
    '合并2024年度减去2023年度营业收入差额为232.06亿元。',
])
def test_only_complete_leading_year_subtractions_are_temporal_labels(text):
    assert _entity_prefix(text) == ''


@pytest.mark.parametrize('name', ['五粮液', '减科技股份有限公司', '减去科技股份有限公司',
                                  '合并科技股份有限公司', '母公司科技股份有限公司'])
def test_issuer_before_year_subtraction_is_never_removed(name):
    assert _entity_prefix(name + '2024年减去2023年营业收入232.06亿元。') == name


@pytest.mark.parametrize('text,expected', [
    ('2024年减去2023年五粮液营业收入差额232.06亿元。', '五粮液'),
    ('2024年减五粮液2023年营业收入差额232.06亿元。', '减五粮液'),
    ('2024年减去营业收入差额232.06亿元。', '减去'),
    ('减去2023年营业收入差额232.06亿元。', '减去'),
])
def test_names_inside_or_after_years_and_incomplete_comparisons_stay_visible(text, expected):
    assert _entity_prefix(text) == expected


@pytest.fixture
def saved_report_copy(tmp_path):
    if not (SAVED / 'artifacts.json').exists() or not (SAVED / 'evaluation.sqlite').exists():
        pytest.skip('optional immutable saved public trial is not present')
    paths = [SAVED / 'artifacts.json', SAVED / 'evaluation.sqlite']
    wal = SAVED / 'evaluation.sqlite-wal'
    if wal.exists():
        paths.append(wal)
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    artifact = json.loads((SAVED / 'artifacts.json').read_text(), parse_float=str)
    job = next(j for j in artifact['jobs'] if j.get('report') and j['mode'] != 'chat')
    database = tmp_path / 'copied.sqlite'
    _copy_database(SAVED, database)
    yield database, job
    assert {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths} == before


def _verify(database, job, report):
    return verify_report(database, job['id'], json.loads(job['source_ids_json']), report)


def test_saved_real_report_has_no_numeric_prefix_false_positives_and_stays_unchanged(saved_report_copy):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    unchanged = copy.deepcopy(report)
    historical = job['verification']
    assert [(p['where'], p['reason']) for p in historical['problems']] == [
        ('key_findings[3]', '可见文本的实体简称无法与绑定事实实体对应'),
        ('summary', '可见文本的实体简称无法与绑定事实实体对应')]
    checked = _verify(database, job, report)
    assert checked['numeric_claims']['unverified'] == 0, checked['problems']
    assert not checked['problems']
    assert report == unchanged
    # A deterministic numeric replay does not complete machine semantics.
    assert report['semantic_review']['status'] == 'partial'
    assert report['semantic_review']['missing_indices'] == [3, 4, 21, 22, 23, 24, 25]


@pytest.mark.parametrize('wording', [
    '2024年度减2023年度营业收入差额为232.055472822亿元。',
    '2024年减去2023年营业收入差额为232.055472822亿元。',
])
def test_real_bound_positive_subtraction_supports_both_narrow_wordings(saved_report_copy, wording):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    report['key_findings'][2]['text'] = wording
    assert _verify(database, job, report)['numeric_claims']['unverified'] == 0


@pytest.mark.parametrize('wording,reason_fragment', [
    ('五粮液2024年度减2023年度营业收入差额为232.055472822亿元。', '实体'),
    ('2024年减去2023年五粮液营业收入差额为232.055472822亿元。', '实体'),
    ('2024年减五粮液2023年营业收入差额为232.055472822亿元。', '实体'),
    ('2024年度减2022年度营业收入差额为232.055472822亿元。', '期间'),
    ('2025年减去2023年营业收入差额为232.055472822亿元。', '期间'),
    ('2024年度减2023年度净利润差额为232.055472822亿元。', '指标'),
    ('2024年减去2023年母公司营业收入差额为232.055472822亿元。', '范围'),
    ('母公司2024年减去2023年营业收入差额为232.055472822亿元。', '范围'),
    ('2024年减去2023年营业收入差额为232.055472821亿元。', '数字'),
    ('2024年减去2023年营业收入差额为-232.055472822亿元。', '数字'),
])
def test_grammar_fix_never_relaxes_real_fact_dimensions_scope_or_amount(saved_report_copy, wording, reason_fragment):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    report['key_findings'][2]['text'] = wording
    checked = _verify(database, job, report)
    problems = [p for p in checked['problems'] if p['where'] == 'key_findings[3]']
    assert problems and any(reason_fragment in p['reason'] for p in problems), checked['problems']


@pytest.mark.parametrize('wording', [
    '2023年度减2024年度营业收入差额为232.055472822亿元。',
    '2023年减去2024年营业收入差额为232.055472822亿元。',
])
def test_reverse_year_wording_cannot_borrow_the_positive_saved_calculation(saved_report_copy, wording):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    report['key_findings'][2]['text'] = wording
    checked = _verify(database, job, report)
    assert any(p['where'] == 'key_findings[3]' and '年度减法顺序' in p['reason'] for p in checked['problems'])


def test_table_column_order_is_checked_against_its_numeric_cell_binding(saved_report_copy):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    report['comparison']['headers'][-1] = '2023年度减2024年度营业收入差额'
    checked = _verify(database, job, report)
    assert any(p['where'] == 'comparison.rows[1][4]' and '年度减法顺序' in p['reason'] for p in checked['problems'])


def test_order_description_before_a_comma_still_uses_the_same_bound_calculation(saved_report_copy):
    database, job = saved_report_copy
    report = copy.deepcopy(job['report'])
    report['comparison']['notes'][1] = '差额按2023年度减2024年度，精确结果为232.055472822亿元。'
    checked = _verify(database, job, report)
    assert any(p['where'] == 'comparison.notes[2]' and '年度减法顺序' in p['reason'] for p in checked['problems'])


def test_actual_ast_order_is_distinct_from_sorted_variable_names():
    records = {'a_previous': {'period_start': '2023-01-01', 'period_end': '2023-12-31'},
               'z_current': {'period_start': '2024-01-01', 'period_end': '2024-12-31'}}
    order = _year_subtraction_order(ast.parse('z_current-a_previous', mode='eval'), records)
    assert order == {'minuend_year': '2024', 'subtrahend_year': '2023'}
    reverse = _year_subtraction_order(ast.parse('a_previous-z_current', mode='eval'), records)
    assert reverse == {'minuend_year': '2023', 'subtrahend_year': '2024'}
    assert not _check_year_subtraction_order('2024年减去2023年营业收入差额20元。', [{'calc_id': 'C', 'year_subtraction_order': order}])
    assert _check_year_subtraction_order('2023年减2024年营业收入差额20元。', [{'calc_id': 'C', 'year_subtraction_order': order}])


@pytest.mark.parametrize('expression', ['(current-previous)*1', 'abs(previous-current)',
                                      '(current-previous)/100000000', '100-80', 'current'])
def test_complex_or_unbound_expressions_do_not_invent_order_evidence(expression):
    records = {'current': {'period_start': '2024-01-01', 'period_end': '2024-12-31'},
               'previous': {'period_start': '2023-01-01', 'period_end': '2023-12-31'}}
    order = _year_subtraction_order(ast.parse(expression, mode='eval'), records)
    assert order is None
    assert _check_year_subtraction_order('2024年度减2023年度营业收入差额20元。', [{'calc_id': 'C', 'year_subtraction_order': order}])


@pytest.mark.parametrize('period', [None, '2024-06-30', '2025-12-31', 'not-a-date'])
def test_annual_operands_need_exact_source_period_boundaries(period):
    records = {'current': {'period_start': '2024-01-01', 'period_end': period},
               'previous': {'period_start': '2023-01-01', 'period_end': '2023-12-31'}}
    assert _year_subtraction_order(ast.parse('current-previous', mode='eval'), records) is None


def test_reverse_ast_with_honest_negative_wording_is_valid_after_explicit_conversion(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, expression='previous-current', output_unit='亿元', display_precision=2)
    status, reason, record = verified(ctx, calculation['calc_id'])
    assert status == 'verified', reason
    assert record['year_subtraction_order'] == {'minuend_year': '2023', 'subtrahend_year': '2024'}
    report = build_numeric_report(facts, calculation, question='核对两年收入和差额')
    report['key_findings'][2]['text'] = '2023年减去2024年营业收入差额为-232.06亿元。'
    report['claims'][-1]['text'] = report['key_findings'][2]['text']
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['numeric_claims']['unverified'] == 0, checked['problems']
    report['key_findings'][2]['text'] = '2024年减去2023年营业收入差额为-232.06亿元。'
    assert any('年度减法顺序' in p['reason'] for p in verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['problems'])


def test_numerically_equivalent_complex_formula_does_not_claim_proven_year_order(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, expression='(current-previous)*1', output_unit='亿元', display_precision=2)
    status, reason, record = verified(ctx, calculation['calc_id'])
    assert status == 'verified', reason
    assert record['year_subtraction_order'] is None
    report = build_numeric_report(facts, calculation, question='核对两年收入和差额')
    report['key_findings'][2]['text'] = '2024年度减2023年度营业收入差额为232.06亿元。'
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert any('年度减法顺序无法' in p['reason'] for p in checked['problems'])


@pytest.mark.parametrize('summary,expected_verified', [
    ('2024年度减2023年度营业收入差额为20元，2023年度减2022年度营业收入差额为30元。', True),
    ('2024年度减2023年度，营业收入差额为20元。2023年度减2022年度，营业收入差额为30元。', True),
    ('2024年度减2023年度、2023年度减2022年度，营业收入差额分别为20元和30元。', False),
])
def test_multiple_distinct_calculations_bind_each_year_order_to_its_own_amount(citation_context, summary, expected_verified):
    env, ctx, citation = citation_context
    excerpts = {year: f'示例公司{year}年营业收入{value}人民币元。'
                for year, value in [('2024', '100'), ('2023', '80'), ('2022', '50')]}
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (''.join(excerpts.values()), citation['chunk_id']))
    facts = {year: _fact(ctx, {**citation, 'excerpt': text}, raw_number=value, unit='人民币元',
                        period_start=year+'-01-01', period_end=year+'-12-31')
             for (year, value), text in zip([('2024', '100'), ('2023', '80'), ('2022', '50')], excerpts.values())}
    assert all(fact['status'] == 'verified' for fact in facts.values())
    calculations = []
    for current, previous in [('2024', '2023'), ('2023', '2022')]:
        result = run_tool(ctx, 'calculate', json.dumps({'expression': 'z_later-a_earlier', 'inputs': {
            'z_later': {'fact_id': facts[current]['fact_id']}, 'a_earlier': {'fact_id': facts[previous]['fact_id']}}}))
        assert result['ok']
        calculations.append(result)
    claims = [{'claim_id': 'diff'+str(i), 'type': 'calculation', 'text': '营业收入差额'+c['result']+'元。',
               'value': c['result'], 'unit': c['unit'], 'calc_id': c['calc_id']} for i, c in enumerate(calculations)]
    report = normalize_report({'schema_version': '3', 'summary': summary, 'summary_claim_ids': ['diff0', 'diff1'],
        'claims': claims, 'key_findings': [{'type': 'calculation', 'text': claim['text'], 'claim_ids': [claim['claim_id']],
            'calc_id': claim['calc_id'], 'result_value': claim['value'], 'result_unit': claim['unit']} for claim in claims]}, '比较三年收入差额')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    summary_problems = [p for p in checked['problems'] if p['where'] == 'summary']
    if expected_verified:
        assert not summary_problems, summary_problems
        report['summary'] = '2023年度减2024年度营业收入差额为20元，2023年度减2022年度营业收入差额为30元。'
        assert any(p['where'] == 'summary' and '年度减法顺序' in p['reason']
                   for p in verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['problems'])
    else:
        assert any('无法唯一关联' in p['reason'] for p in summary_problems), checked['problems']
