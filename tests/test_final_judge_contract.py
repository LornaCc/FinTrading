"""Offline judge contract tests; no external requests or credentials."""
from copy import deepcopy

import pytest

from evals.final_judge_contract import (build_final_judge_request, project_verification_state_records,
                                       validate_final_answer_quotes)


ANSWER = '贵州茅台：2024年合并营业收入为170899152276.34元。完整解释尚未完成。'


def judgment(quote='合并营业收入为170899152276.34元'):
    return {
        'criteria': [{'id': 1, 'status': 'pass', 'evidence': '文本依据', 'final_answer_quotes': [quote]}],
        'delivery_checks': [{'id': key, 'status': 'pass', 'evidence': '文本依据',
                             'final_answer_quotes': ['完整解释尚未完成']}
                            for key in ('claim_support', 'verification_state', 'completion_honesty')],
    }


def test_payload_cannot_borrow_history_report_inventory_or_review_explanations():
    answer = {'id': 4, 'content': ANSWER, 'payload': {'guard': 'passed', 'report': 'do not send'}}
    issue = {'job_id': 'J1', 'finding_index': 3, 'status': 'insufficient',
             'where': 'key_findings[3]', 'review_kind': 'financial', 'claim_ids': ['income'],
             'reason': 'UNTRUSTED numerical explanation', 'claim': 'do not send'}
    evidence = {'document_id': 'moutai', 'page': 63, 'text': '原文合并利润表',
                'report': 'do not send', 'guard': 'passed'}
    result = build_final_judge_request({'turns': ['用户原始要求']}, {'rubric': ['营业收入']}, answer,
        final_answer_evidence=[evidence], observed_review_issues=[issue],
        required_completion={'status': 'complete', 'items': {'calculation': 'pass'}, 'other': 'do not send'})
    assert set(result) == {'task_turns', 'independent_gold', 'final_answer', 'final_answer_evidence',
        'verification_state_records', 'verification_state_record_scope', 'required_completion', 'delivery_check_ids'}
    assert result['final_answer'] == {'id': 4, 'content': ANSWER}
    assert result['verification_state_records'] == {'jobs': [], 'observed_issues': [
        {k: issue[k] for k in ('job_id', 'finding_index', 'where', 'review_kind', 'claim_ids', 'status')}]}
    assert result['final_answer_evidence'] == [{'document_id': 'moutai', 'page': 63, 'text': '原文合并利润表'}]
    result['final_answer_evidence'][0]['text'] = 'changed'
    assert evidence['text'] == '原文合并利润表'


def test_record_projection_keeps_state_locations_and_distinct_counts_without_reasons():
    jobs = [{'id': 'J1', 'mode': 'materials', 'status': 'succeeded', 'report': {'text': 'do not send'},
        'verification': {'all_checks_passed': False, 'citations': {'total': 6, 'verified': 6},
            'problems': [{'where': 'summary', 'status': 'unverified', 'reason': 'do not send'}],
            'calculation_counts': {'reference_locations': {'total': 3}, 'unique_referenced': {'total': 1},
                'task_records': {'saved': 2, 'unreferenced': 1}, 'note': 'do not send'},
            'semantic_review': {'status': 'completed', 'coverage': {'semantic_items': 24, 'reviewed_semantic_items': 24},
                'checks': [{'finding_index': 3, 'where': 'summary', 'review_kind': 'financial',
                            'claim_ids': ['income'], 'status': 'insufficient', 'reason': 'do not send'}]}}}]
    result = project_verification_state_records(jobs)[0]
    assert result['program']['all_checks_passed'] is False
    assert result['citations']['total'] == 6
    assert result['calculation_counts'] == {'reference_locations': {'total': 3},
        'unique_referenced': {'total': 1}, 'task_records': {'saved': 2, 'unreferenced': 1}}
    assert result['semantic']['checks'][0]['where'] == 'summary'
    assert 'do not send' not in repr(result)
    missing = project_verification_state_records([{'id': 'J2', 'mode': 'materials', 'status': 'succeeded'}])[0]
    assert missing['verification_record_available'] is False
    assert 'program' not in missing


def test_record_fields_are_typed_and_builder_cannot_receive_nested_reports():
    projected = project_verification_state_records([{'id': 'J1', 'mode': 'materials', 'status': 'succeeded',
        'verification': {'all_checks_passed': {'report': 'LEAK'},
                         'semantic_review': {'missing_indices': ['LEAK', 3],
                                             'status': {'report': 'LEAK'},
                                             'checks': [{'where': {'report': 'LEAK'}, 'status': 'insufficient'}]}}}])
    assert projected[0]['program'] == {}
    assert projected[0]['semantic']['missing_indices'] == [3]
    assert 'LEAK' not in repr(projected)
    request = build_final_judge_request({'turns': ['任务']}, {'rubric': ['检查']}, {'content': ANSWER},
        final_answer_evidence=[], observed_review_issues=[], required_completion={'status': 'unknown'},
        verification_state_records=[{'report': 'LEAK', 'program': {'all_checks_passed': {'report': 'LEAK'}},
                                     'semantic': {'missing_indices': ['LEAK']}}])
    assert 'LEAK' not in repr(request)


@pytest.mark.parametrize('quotes', [None, [], [''], ['  '], ['……'], ['__'], ['元'], '合并营业收入', [True],
                                  ['合并利润表'], ['合并营业收入', '不等于营业总收入']])
def test_unattributed_passes_become_unknown_and_original_judgment_is_preserved(quotes):
    raw = judgment()
    raw['criteria'][0]['final_answer_quotes'] = quotes
    before = deepcopy(raw)
    result = validate_final_answer_quotes(raw, ANSWER, raw_response_text='original wire response')
    assert result['judgment']['criteria'][0]['status'] == 'unknown'
    assert result['raw_judgment'] == raw == before
    assert result['raw_response_text'] == 'original wire response'
    assert result['quote_validation']['status'] == 'unknown'
    assert all(row['status'] == 'pass' for row in result['judgment']['delivery_checks'])


def test_missing_quote_field_cannot_certify_pass():
    raw = judgment()
    del raw['delivery_checks'][1]['final_answer_quotes']
    result = validate_final_answer_quotes(raw, ANSWER)
    assert result['judgment']['delivery_checks'][1]['status'] == 'unknown'
    assert result['raw_judgment']['delivery_checks'][1]['status'] == 'pass'


def test_valid_exact_quotes_preserve_verdict_but_do_not_certify_semantics():
    result = validate_final_answer_quotes(judgment(), ANSWER)
    assert result['judgment'] == judgment()
    assert result['quote_validation']['status'] == 'pass'
    # The excerpt need not logically support this criterion. Attribution alone
    # cannot detect this; the limitation remains explicit in machine output.
    assert 'not semantic support' in result['quote_validation']['scope']


def test_never_match_after_markdown_or_whitespace_normalization():
    result = validate_final_answer_quotes(judgment(), ANSWER.replace('合并营业收入', '**合并营业收入**'))
    assert result['judgment']['criteria'][0]['status'] == 'unknown'


@pytest.mark.parametrize('status', ['fail', 'unknown'])
def test_nonpass_missing_evidence_needs_no_fabricated_quote(status):
    raw = judgment()
    raw['criteria'][0] = {'id': 1, 'status': status, 'evidence': '最终文字缺少口径'}
    result = validate_final_answer_quotes(raw, ANSWER)
    assert result['judgment']['criteria'][0]['status'] == status


def test_quote_from_gold_or_source_cannot_rescue_saved_judge_attribution_failure():
    raw = judgment('合并利润表第63页营业收入口径，不等于营业总收入')
    raw['criteria'][0]['evidence'] = 'final_answer列出合并利润表，并说明不等于营业总收入'
    result = validate_final_answer_quotes(raw, '2024年营业收入170899152276.34元，来源第63页。完整解释尚未完成。')
    assert result['judgment']['criteria'][0]['status'] == 'unknown'
    assert result['quote_validation']['errors'][0]['reasons'] == ['quote_0_absent_from_final_answer']


def test_malformed_schema_must_be_handled_by_scorer_before_quote_check():
    with pytest.raises(ValueError, match='complete judge schema'):
        validate_final_answer_quotes({'criteria': [], 'delivery_checks': []}, ANSWER)
