"""Offline count units: repeated references are not independent calculations."""
import copy
import json

import pytest

from app.agent.tools import run_tool
from app.agent.verify import verify_report
from app.agent.verification_summary import calculation_counts, semantic_review_summary, verification_summary
from app.db import db_conn, utcnow_iso
from test_report_decimal_contract import fact_context, fact_report, calculated_report


def _calculate(ctx, facts, *, wrong_business=False):
    return run_tool(ctx, 'calculate', json.dumps({
        'expression': '(current - previous)/100000000' if wrong_business else 'current - previous',
        'inputs': {'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}},
        'output_unit': '亿元', 'display_precision': 2, 'rounding': 'ROUND_HALF_UP'}))


def test_three_reference_locations_one_unique_record_two_saved_not_two_failures(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    unused = _calculate(ctx, facts, wrong_business=True)
    used = _calculate(ctx, facts)
    assert used['ok'] and unused['ok']
    report = calculated_report(used['calc_id'], '232.06', '亿元')
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert verified['all_checks_passed'], verified
    assert verified['calculations'] == {'total': 3, 'ok': 3, 'missing': 0}
    counts = verified['calculation_counts']
    assert counts['reference_locations'] == {'total': 3, 'with_valid_id': 3, 'missing_id': 0,
        'invalid_id': 0, 'missing_record': 0, 'checked': 3, 'passed': 3, 'failed': 0, 'unchecked': 0}
    assert counts['unique_referenced']['total'] == 1
    assert counts['unique_referenced']['replay_verified'] == 1
    assert counts['task_records'] == {'saved': 2, 'referenced': 1, 'unreferenced': 1,
                                       'unreferenced_ids': [unused['calc_id']]}
    # Direct run_tool tests do not create runner tool events. Do not invent attempts.
    assert counts['logged_tool_attempts']['total'] == 0
    summary = verification_summary(verified, counts, {})
    assert '3处直接计算引用位置，涉及1个不同calc_id' in summary['text']
    assert '保存2条计算记录，其中1条未被' in summary['text']
    assert summary['program_checks_passed'] is True and summary['overall_quality_assessed'] is False


def test_two_distinct_calc_records_referenced_without_double_counting_reuse(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    first, second = _calculate(ctx, facts), _calculate(ctx, facts)
    report = calculated_report(first['calc_id'], '232.06', '亿元')
    report['comparison']['rows'][0][1]['calc_id'] = second['calc_id']
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert verified['all_checks_passed'], verified
    counts = verified['calculation_counts']
    assert counts['reference_locations']['total'] == 3
    assert counts['unique_referenced']['total'] == 2
    assert counts['unique_referenced']['replay_verified'] == 2
    assert counts['task_records']['unreferenced'] == 0


def test_facts_only_do_not_become_calculation_references(env):
    ctx, facts = fact_context(env)
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, fact_report(facts[0]['fact_id']))
    assert verified['all_checks_passed'], verified
    assert verified['calculation_counts']['reference_locations']['total'] == 0
    assert verified['calculation_counts']['unique_referenced']['total'] == 0


@pytest.mark.parametrize('bad,missing,invalid,missing_record,unique', [
    (None, 1, 0, 0, 0), ('', 1, 0, 0, 0), (17, 0, 1, 0, 0),
    (True, 0, 1, 0, 0), (['Cbad'], 0, 1, 0, 0), ('Cnotmine', 0, 0, 1, 1)])
def test_missing_invalid_and_foreign_ids_are_explicit(env, bad, missing, invalid, missing_record, unique):
    ctx, _ = fact_context(env)
    report = {'summary': '计算尚待核验', 'claims': [{'type': 'calculation', 'text': '结果',
                                                  'value': '1', 'unit': '元', 'calc_id': bad}]}
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    counts = verified['calculation_counts']
    assert not verified['all_checks_passed']
    refs = counts['reference_locations']
    assert (refs['total'], refs['missing_id'], refs['invalid_id'], refs['missing_record']) == (1, missing, invalid, missing_record)
    assert refs['failed'] == 1 and counts['unique_referenced']['total'] == unique


def test_legacy_ok_means_replay_not_passed_display_location(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    used = _calculate(ctx, facts)
    wrong = calculated_report(used['calc_id'], '232.07', '亿元')
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, wrong)
    assert verified['calculations']['ok'] == 3  # preserved historical meaning
    assert verified['calculation_counts']['reference_locations']['passed'] == 0
    assert verified['calculation_counts']['reference_locations']['failed'] == 3
    assert verified['calculation_counts']['unique_referenced']['replay_verified'] == 1


def test_projection_inventory_does_not_replay_old_counts_and_logs_attempts_separately(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    used = _calculate(ctx, facts)
    report = calculated_report(used['calc_id'], '232.06', '亿元')
    with db_conn(env.db_path) as conn:
        for ok in (True, False, None):
            conn.execute("INSERT INTO events(job_id,ts,phase,name,detail_json) VALUES (?,?,'tool','calculate',?)",
                         (ctx.job_id, utcnow_iso(), json.dumps({'ok': ok})))
        counts = calculation_counts(conn, ctx.job_id, report)
    assert counts['checks_origin'] == 'not_replayed'
    assert counts['reference_locations']['unchecked'] == 3
    assert counts['unique_referenced']['replay_unchecked'] == 1
    assert counts['task_records']['saved'] == 1
    assert counts['logged_tool_attempts'] == {'total': 3, 'successful': 1, 'failed': 1, 'unknown': 1,
                                               'scope': 'saved_calculate_tool_events_only'}


def test_stored_outcomes_require_matching_complete_inventory(env):
    ctx, facts = fact_context(env, ('170899152276.34', '147693604994.14'))
    used = _calculate(ctx, facts)
    report = calculated_report(used['calc_id'], '232.06', '亿元')
    old = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['calculation_counts']
    with db_conn(env.db_path) as conn:
        assert calculation_counts(conn, ctx.job_id, report, recorded_counts=old)['checks_origin'] == 'stored_verification'
        edited = copy.deepcopy(report)
        edited['claims'][0]['calc_id'] = 'Cother'
        counts = calculation_counts(conn, ctx.job_id, edited, recorded_counts=old)
        changed_value = copy.deepcopy(report)
        changed_value['claims'][0]['value'] = '232.07'
        assert calculation_counts(conn, ctx.job_id, changed_value, recorded_counts=old)['checks_origin'] == 'not_replayed'
        conn.execute('UPDATE calculations SET result=? WHERE id=?', ('wrong', used['calc_id']))
        assert calculation_counts(conn, ctx.job_id, report, recorded_counts=old)['checks_origin'] == 'not_replayed'
    assert counts['checks_origin'] == 'not_replayed'
    assert counts['reference_locations']['passed'] == 0


def test_semantic_explicit_denominator_excludes_metadata_and_detects_unreported_missing():
    review = {'status': 'completed', 'total_visible_claims': 4, 'semantic_claim_indices': [1, 2, 3],
              'not_applicable_indices': [4], 'missing_indices': [],
              'checks': [{'finding_index': 1, 'status': 'supports'}, {'finding_index': 2, 'status': 'insufficient'},
                         {'finding_index': 4, 'status': 'supports'}],
              'review_items': [{'finding_index': 3, 'where': 'limitations[1]'}]}
    summary = semantic_review_summary(review)
    assert summary['coverage'] == {'visible_items': 4, 'semantic_items': 3, 'reviewed_semantic_items': 2,
                                   'not_applicable_items': 1, 'missing_semantic_items': 1, 'denominator_explicit': True}
    assert summary['totals'] == {'supports': 1, 'insufficient': 1, 'contradicts': 0, 'unreviewed': 1, 'not_applicable': 1}
    assert {'finding_index': 3, 'status': 'unreviewed', 'where': 'limitations[1]'} in summary['issues']
    assert not summary['full_claim_support']


@pytest.mark.parametrize('indices', [[], [0], [True], [-1]])
def test_no_semantic_claims_cannot_vacuously_pass(indices):
    review = {'status': 'completed', 'semantic_claim_indices': indices, 'missing_indices': [],
              'checks': [{'finding_index': 0, 'status': 'supports'}]}
    summary = semantic_review_summary(review)
    assert summary['totals']['supports'] == 0
    assert not summary['full_claim_support']
