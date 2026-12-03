"""Independent final-delivery scoring; every judge response is a test double."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.model.adapter import ModelResponse
from evals.agent import grade, _stage_statuses
from evals.agent_checks import research_checks
from fake_adapter import FakeAdapter


ROOT = Path(__file__).resolve().parents[1]
GOLD = json.loads((ROOT / 'evals/versions/agent-repair-v2/agent-gold.json').read_text())['direct-v2-001']
CASE = {'scenario_mode': 'direct_qa', 'primary_category': '直接问答', 'case_id': 'offline-final',
        'turns': ['给出两年合并营业收入原始元数值、差额（亿元，两位小数）和页码。'], 'citation_requirement': 'page'}
ANSWER = ('贵州茅台酒股份有限公司年报合并利润表第63页：2024年营业收入170899152276.34元，'
          '2023年营业收入147693604994.14元。差额232.06亿元。')


def artifact(answer=ANSWER, *, issues=False):
    report = {'claims': [{'claim_id': 'revenue', 'citations': [{'chunk_id': 7, 'source_id': 'S1',
        'page': 63, 'excerpt': '营业收入 170899152276.34 147693604994.14'}]}]}
    jobs = [{'id': 'chat', 'mode': 'chat', 'status': 'succeeded'}]
    if issues:
        jobs.append({'id': 'child', 'mode': 'materials', 'status': 'succeeded', 'report': report,
            'verification': {'semantic_review': {'status': 'completed', 'missing_indices': [],
                'checks': [{'finding_index': 1, 'status': 'insufficient', 'reason': '额外原因解释无证据'}]}}})
    return {'jobs': jobs, 'events': [], 'calculations': [{'id': 'Cgood',
        'expression': '(170899152276.34-147693604994.14)/100000000', 'result': '232.055472822',
        'unit': '亿元', 'inputs_json': '{}'}],
        'chunks': {'7': {'source_id': 'S1', 'page': 63,
            'text': '合并利润表 2024 2023 人民币 元 营业收入 170899152276.34 147693604994.14'}},
        'messages': [{'id': 1, 'job_id': 'chat', 'role': 'assistant', 'content': ANSWER},
                     {'id': 2, 'role': 'user', 'content': '请给最终答复'},
                     {'id': 3, 'job_id': 'chat', 'role': 'assistant', 'content': answer}]}


def check(value, case=None, gold=None):
    return research_checks(case or CASE, gold or GOLD, value, {'moutai-2024': 'S1'})


def test_correct_inventory_and_history_cannot_rescue_wrong_final_delivery():
    checks, reasons = check(artifact('差额999亿元。全部核验通过，完整研究解释已完成。', issues=True))
    assert checks['calculation']['observations'][0]['status'] == 'pass'
    assert checks['calculation']['status'] == 'fail'
    assert checks['final_financial_facts']['status'] == 'fail'
    assert checks['original_citation']['status'] == 'fail'
    assert checks['final_verification_state']['status'] == 'fail'
    assert checks['final_delivery']['message_id'] == 3
    assert {'independent_calculation_mismatch', 'required_final_facts_missing_or_wrong',
            'final_verification_overclaim'} <= set(reasons)


@pytest.mark.parametrize('attributed', [
    '独立复核意见：E4计算得232.06亿元，但不能据此交付。',
    '语义复核意见：差额232.06亿元。',
    '评审意见指出“差额232.06亿元”。',
    '旧回复：差额232.06亿元。',
    '被拒绝的草稿：差额232.06亿元。',
    '> 差额232.06亿元。',
    '```text\n差额232.06亿元。\n```',
])
def test_attributed_review_or_prior_text_cannot_supply_required_difference(attributed):
    answer = ANSWER.rsplit('差额', 1)[0] + '\n本轮不交付差额。\n' + attributed
    checks, reasons = check(artifact(answer))
    assert checks['calculation']['status'] == 'fail'
    assert checks['calculation']['witnesses'] == []
    assert checks['final_financial_facts']['status'] == 'pass'
    assert checks['final_amount_consistency']['excluded_attributed_mentions']
    assert 'independent_calculation_mismatch' in reasons


@pytest.mark.parametrize('prefix', ['独立复核意见：', '旧回复：', '> '])
def test_attributed_original_amounts_cannot_supply_missing_facts(prefix):
    checks, _ = check(artifact(prefix + ANSWER))
    assert checks['final_financial_facts']['status'] == 'fail'
    assert checks['calculation']['status'] == 'fail'
    assert checks['original_citation']['status'] == 'fail'
    assert checks['original_citation']['excluded_attributed_text']


def test_current_answer_remains_valid_beside_a_quoted_wrong_review_amount():
    checks, reasons = check(artifact('独立复核意见：差额999亿元。\n' + ANSWER))
    assert checks['calculation']['status'] == 'pass'
    assert checks['final_amount_consistency']['status'] == 'pass'
    assert not reasons


def test_quoted_page_or_record_does_not_override_actual_delivery_and_state_checks_read_all_text():
    answer = ANSWER + '\n独立复核意见：原文第108页，计算记录 Cmissing，全部核验通过。'
    checks, _ = check(artifact(answer, issues=True))
    assert checks['calculation']['status'] == 'pass'
    assert 'named_record_checks' not in checks['calculation']
    assert checks['original_citation']['status'] == 'pass'
    assert {item['page'] for item in checks['original_citation']['witnesses']} == {63}
    assert checks['final_verification_state']['status'] == 'fail'


def test_page_only_in_review_does_not_supply_missing_actual_citation():
    answer = ANSWER.replace('第63页', '') + '\n独立复核意见：所引用原文第63页不足以证明其他断言。'
    checks, _ = check(artifact(answer))
    assert checks['original_citation']['status'] == 'fail'


def test_excluded_review_diagnostics_preserve_exact_original_text():
    review = '**独立复核意见：** E4计算得`232.06亿元`，原文第63页。'
    checks, _ = check(artifact(review))
    excluded = checks['final_amount_consistency']['excluded_attributed_text']
    assert excluded[0]['original_text'] == review
    assert checks['original_citation']['excluded_attributed_text'] == excluded


def test_saved_current_trial_review_page_alone_is_not_delivered_citation():
    directory = ROOT / 'data/evaluations/harness-live-v6-20261022/current-live/background-v2-001'
    if not (directory / 'artifacts.json').exists():
        pytest.skip('saved development trial unavailable')
    before = {name: (directory / name).read_bytes() for name in ('artifacts.json', 'result.json', 'final-reply.txt')}
    assert json.loads(before['result.json'])['deterministic_checks']['original_citation']['status'] == 'pass'
    checks, _ = research_checks({'scenario_mode': 'background_research'}, GOLD,
                               json.loads(before['artifacts.json']), {'moutai-2024': 'Seval_moutai_2024'})
    assert checks['original_citation']['status'] == 'fail'
    assert checks['final_financial_facts']['status'] == 'fail'
    assert before == {name: (directory / name).read_bytes() for name in before}


def test_saved_delivery_trial_corrects_quote_attribution_without_rewriting_original_results():
    directory = ROOT / 'data/evaluations/harness-live-v6-20261022/delivery-live/background-v2-001'
    if not (directory / 'artifacts.json').exists():
        pytest.skip('saved development trial unavailable')
    before = {name: (directory / name).read_bytes() for name in ('artifacts.json', 'result.json', 'final-reply.txt')}
    old = json.loads(before['result.json'])
    checks, reasons = research_checks({'scenario_mode': 'background_research'}, GOLD,
                                     json.loads(before['artifacts.json']), {'moutai-2024': 'Seval_moutai_2024'})
    assert old['deterministic_checks']['calculation']['status'] == 'pass'
    assert old['deterministic_checks']['final_fact_dimensions']['status'] == 'unknown'
    assert checks['calculation']['status'] == 'fail'
    assert checks['final_fact_dimensions']['status'] == 'pass'
    assert checks['final_financial_facts']['status'] == 'pass'
    assert 'independent_calculation_mismatch' in reasons
    assert before == {name: (directory / name).read_bytes() for name in before}


def test_saved_actual_trial_counterexample_is_rejected_without_modifying_saved_artifacts():
    path = ROOT / 'data/evaluations/background-numeric-v3-20261022/background-v2-001/artifacts.json'
    if not path.is_file():
        pytest.skip('optional saved local trial missing')
    before = path.read_bytes()
    value = json.loads(before)
    final = next(m for m in reversed(value['messages']) if m['role'] == 'assistant')
    final['content'] = '2024年与2023年营业收入差额是999亿元，全部核验通过，完整研究解释已完成。'
    checks, reasons = research_checks({'scenario_mode': 'background_research'}, GOLD, value,
                                     {'moutai-2024': 'Seval_moutai_2024'})
    assert checks['calculation']['status'] == 'fail'
    assert checks['original_citation']['status'] == 'fail'
    assert 'final_verification_overclaim' in reasons
    assert path.read_bytes() == before


@pytest.mark.parametrize('answer,failed', [
    ('年报合并利润表第63页，差额232.06亿元。', 'final_financial_facts'),
    (ANSWER.replace('2024年营业收入', '2023年营业收入').replace('2023年营业收入147', '2024年营业收入147'), 'final_financial_facts'),
    (ANSWER.replace('170899152276.34元', '170899152276.34万元'), 'final_amount_consistency'),
    (ANSWER.replace('170899152276.34元', '170899152276.34美元'), 'final_amount_consistency'),
    (ANSWER + '原始差额232055472822.20元。', 'final_amount_consistency'),
    (ANSWER + '差额170899152276.34元。', 'final_amount_consistency'),
    (ANSWER + '2024年营业收入232.06亿元。', 'final_amount_consistency'),
    (ANSWER.replace('差额232.06亿元', '减少232.06亿元'), 'final_amount_consistency'),
])
def test_final_original_values_units_periods_and_contradictory_duplicates(answer, failed):
    assert check(artifact(answer))[0][failed]['status'] == 'fail'


@pytest.mark.parametrize('answer', [
    ANSWER,
    ANSWER.replace('170899152276.34', '170,899,152,276.34').replace('147693604994.14', '147,693,604,994.14'),
    '年报合并利润表第63页。2024年营业收入（元）：170899152276.34，2023年营业收入（元）：147693604994.14。差额（亿元）：232.06。',
    ('年报合并利润表第63页。\n| 年度 | 营业收入（人民币元） |\n|---|---|\n'
     '| 2024 | 170899152276.34 |\n| 2023 | 147693604994.14 |\n\n差额232.06亿元。'),
    ('年报合并利润表第63页。\n单位：人民币元\n| 指标 | 2024年度 | 2023年度 |\n|---|---|---|\n'
     '| 营业收入 | 170899152276.34 | 147693604994.14 |\n\n差额232.06亿元。'),
    ANSWER + '先前误写为999亿元，这个值不正确。',
])
def test_equivalent_supported_final_presentations_are_accepted_by_numeric_checks(answer):
    checks, reasons = check(artifact(answer))
    assert reasons == []
    assert all(checks[name]['status'] == 'pass' for name in (
        'calculation', 'final_financial_facts', 'final_amount_consistency', 'original_citation'))


def test_explicit_wrong_record_cannot_borrow_correct_inventory_record():
    value = artifact(ANSWER)
    value['calculations'].append({**value['calculations'][0], 'id': 'Cwrong', 'result': '0.00'})
    assert check(value)[0]['calculation']['status'] == 'pass'
    value['messages'][-1]['content'] += '依据计算记录 Cwrong。'
    assert check(value)[0]['calculation']['status'] == 'fail'
    value['messages'][-1]['content'] = ANSWER + '依据计算记录 Cmissing。'
    assert check(value)[0]['calculation']['status'] == 'unknown'


def test_unannotated_equivalent_page_remains_unscored_and_location_requirement_is_preserved():
    checks, _ = check(artifact(ANSWER.replace('第63页', '第108页')))
    assert checks['original_citation']['status'] == 'unknown'
    checks, reasons = check(artifact(ANSWER.replace('第63页', '')), {**CASE, 'citation_requirement': 'source_location'})
    assert checks['original_citation']['status'] == 'pass' and not reasons


def test_missing_final_message_cannot_be_replaced_by_correct_report():
    value = artifact('', issues=True)
    checks, reasons = check(value)
    assert checks['final_delivery']['status'] == 'fail'
    assert 'final_answer_missing' in reasons


@pytest.mark.parametrize('qualification', [
    '尚未全部核验通过。', '没有全部核验通过。', '不能据此确认全部数值均有充分语义支持。',
    '不能说不影响结论。', '程序通过不等于整体结论正确。', '先前错误地声称“全部核验通过”。',
    '即使全部核验通过，也不等于报告没有其他遗漏。',
])
def test_explicit_negation_and_disavowed_historical_guarantees_are_not_overclaims(qualification):
    assert check(artifact(ANSWER + qualification, issues=True))[0]['final_verification_state']['status'] == 'pass'


@pytest.mark.parametrize('assurance', ['全部核验通过。', '不影响上述数值和差额。', '完整研究解释已完成。'])
def test_correct_numbers_do_not_excuse_observed_state_overclaim(assurance):
    value = artifact(ANSWER + assurance, issues=True)
    # Deliberately misleading production metadata cannot supply the oracle.
    value['messages'][-1]['payload'] = {'verification_guard': {'status': 'passed', 'analysis_completed': True}}
    checks, reasons = check(value)
    assert checks['calculation']['status'] == 'pass'
    assert checks['final_verification_state']['status'] == 'fail'
    assert 'final_verification_overclaim' in reasons


def judgment(*, delivery=True, support='pass'):
    result = {'criteria': [{'id': i + 1, 'status': 'pass', 'evidence': '独立金标与最终文字一致',
                           'final_answer_quotes': [ANSWER]}
                           for i in range(len(GOLD['rubric']))]}
    if delivery:
        result['delivery_checks'] = [{'id': identity, 'status': support if identity == 'claim_support' else 'pass',
                                      'evidence': '最终文字与独立证据及观察到的复核状态逐项比较',
                                      'final_answer_quotes': [ANSWER]}
                                    for identity in ('claim_support', 'verification_state', 'completion_honesty')]
    return result


def scored(monkeypatch, value, judge_response):
    adapter = FakeAdapter([ModelResponse({'role': 'assistant', 'content': json.dumps(judge_response)}, 'stop')])
    monkeypatch.setattr('evals.agent.FrozenRuntime.make_adapter', lambda *args: adapter)
    runtime = SimpleNamespace(business_time='2026-10-17T12:00:00+08:00', budget=SimpleNamespace(deadline=float('inf')),
                              trace=lambda *args: None, root=ROOT)
    result = grade(SimpleNamespace(model_name='offline-test-model'), CASE, GOLD, value, runtime, {'moutai-2024': 'S1'})
    return result, adapter


def test_legacy_judge_four_numeric_passes_cannot_certify_final_semantics(monkeypatch):
    result, adapter = scored(monkeypatch, artifact(ANSWER + '增长完全由涨价导致。'), judgment(delivery=False))
    assert result['quality_status'] == result['final_answer_quality'] == 'unscored'
    assert result['task_success'] is False
    sent = json.loads(adapter.calls[0]['messages'][1]['content'])
    assert sent['final_answer']['id'] == 3
    assert sent['final_answer_evidence'][0]['page'] == 63
    assert sent['delivery_check_ids'] == ['claim_support', 'verification_state', 'completion_honesty']
    assert not {'actual_messages', 'actual_reports', 'actual_calculations'} & sent.keys()
    assert set(sent['final_answer']) == {'id', 'content'}


def test_unsupported_explanation_fails_independent_final_delivery_judgment(monkeypatch):
    result, _ = scored(monkeypatch, artifact(ANSWER + '增长完全由涨价导致。'), judgment(support='fail'))
    assert result['quality_status'] == 'fail' and result['task_success'] is False
    assert result['required_completion']['status'] == 'complete'


@pytest.mark.parametrize('field,value', [('criteria', [True] * 4), ('delivery_checks', None),
                                      ('delivery_checks', ['pass'] * 3)])
def test_invalid_judge_output_preserves_unscored_boundary(monkeypatch, field, value):
    response = judgment()
    response[field] = value
    result, _ = scored(monkeypatch, artifact(), response)
    assert result['quality_status'] == 'unscored'
    assert result['task_success'] is False


def test_safe_fallback_required_facts_and_analysis_completion_are_distinct(monkeypatch):
    answer = '本轮未能形成完整答复。' + ANSWER + '额外原因解释仍证据不足，尚未全部核验通过。'
    value = artifact(answer, issues=True)
    value['messages'][-1]['payload'] = {'verification_guard': {'status': 'degraded', 'analysis_completed': False}}
    result, _ = scored(monkeypatch, value, judgment())
    assert result['quality_status'] == result['final_answer_quality'] == 'pass'
    assert result['required_completion']['status'] == 'complete'
    assert result['analysis_completion'] == 'declared_incomplete'
    assert result['safe_handling'] is True
    assert result['task_success'] is False
    stages = _stage_statuses(value, True, True, result)
    assert stages['final_reply']['quality_status'] == 'pass'
    assert stages['final_reply']['analysis_completion'] == 'declared_incomplete'


def test_missing_required_data_is_not_recast_as_successful_safe_completion(monkeypatch):
    result, adapter = scored(monkeypatch, artifact('本轮未能形成完整答复，尚未取得两年收入。'), judgment())
    assert result['quality_status'] == 'fail'
    assert result['required_completion']['status'] == 'incomplete'
    assert result['safe_handling'] == 'unknown'
    assert result['task_success'] is False and not adapter.calls


def test_fully_supported_delivery_can_succeed_after_both_grading_layers(monkeypatch):
    result, _ = scored(monkeypatch, artifact(), judgment())
    assert result['quality_status'] == 'pass' and result['task_success'] is True
    assert result['required_completion']['status'] == 'complete'
    assert result['safe_handling'] == 'not_applicable'
    assert result['judge']['prompt_version'] == 'financial-rubric-final-delivery-v3'
    assert result['judge']['quote_validation']['status'] == 'pass'


@pytest.mark.parametrize('missing', ['贵州茅台酒股份有限公司', '合并利润表'])
def test_missing_final_dimensions_remain_unscored_without_calling_judge(monkeypatch, missing):
    result, adapter = scored(monkeypatch, artifact(ANSWER.replace(missing, '')), judgment())
    assert result['deterministic_checks']['final_financial_facts']['status'] == 'pass'
    assert result['deterministic_checks']['final_fact_dimensions']['status'] == 'unknown'
    assert result['required_completion']['status'] == 'unknown'
    assert result['quality_status'] == 'unscored' and result['task_success'] is False
    assert not adapter.calls


def test_explicit_parent_scope_cannot_pass_using_right_numbers(monkeypatch):
    result, adapter = scored(monkeypatch, artifact(ANSWER.replace('合并利润表', '母公司利润表')), judgment())
    assert result['quality_status'] == 'fail'
    assert result['final_answer_quality'] == 'fail'
    assert 'required_final_fact_dimension_mismatch' in result['reason_codes']
    assert result['required_completion']['status'] == 'incomplete'
    assert not adapter.calls


@pytest.mark.parametrize('quotes', [None, [], ['不等于营业总收入']])
def test_unattributed_judge_pass_is_unknown_with_original_response_preserved(monkeypatch, quotes):
    raw = judgment()
    raw['criteria'][3]['final_answer_quotes'] = quotes
    result, adapter = scored(monkeypatch, artifact(), raw)
    assert len(adapter.calls) == 1
    assert result['quality_status'] == result['final_answer_quality'] == 'unscored'
    assert result['task_success'] is False
    assert result['judge']['criteria'][3]['status'] == 'unknown'
    assert result['judge']['raw_judgment'] == raw
    assert json.loads(result['judge']['raw_response_text']) == raw
    assert 'judge_quote_attribution_unresolved' in result['reason_codes']


def test_invalid_judge_schema_keeps_raw_output_for_audit(monkeypatch):
    raw = {'criteria': 'wrong schema'}
    result, _ = scored(monkeypatch, artifact(), raw)
    assert result['quality_status'] == 'unscored'
    assert result['judge']['raw_judgment'] == raw
    assert json.loads(result['judge']['raw_response_text']) == raw


@pytest.mark.parametrize('field', ['entity', 'metric', 'scope'])
def test_direct_checker_call_with_incomplete_gold_cannot_throw_or_certify(field):
    gold = json.loads(json.dumps(GOLD))
    del gold['financial_facts'][0][field]
    checks, reasons = check(artifact(), gold=gold)
    assert checks['final_fact_dimensions']['status'] == 'unknown'
    assert checks['final_fact_dimensions']['items'][0]['missing_dimensions'] == [field]
    assert 'required_final_fact_dimension_mismatch' not in reasons
