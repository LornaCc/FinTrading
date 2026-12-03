"""Independent final-text dimension checks with explicit ambiguity boundaries."""
from copy import deepcopy

import pytest

from evals.agent_checks import _final_numbers
from evals.final_fact_dimensions import final_fact_dimension_checks


ENTITY = '贵州茅台酒股份有限公司'
GOLD = {'financial_facts': [
    {'entity': ENTITY, 'metric': '营业收入', 'period': '2024', 'scope': '合并',
     'currency': 'CNY', 'value': '170899152276.34', 'unit': '元'},
    {'entity': ENTITY, 'metric': '营业收入', 'period': '2023', 'scope': '合并',
     'currency': 'CNY', 'value': '147693604994.14', 'unit': '元'},
]}
ANSWER = ENTITY + '合并利润表：2024年营业收入170899152276.34元，2023年营业收入147693604994.14元。'


def check(answer, *, aliases=None):
    numeric = _final_numbers(answer, GOLD)['facts']
    return final_fact_dimension_checks(answer, GOLD, numeric, entity_aliases=aliases)


@pytest.mark.parametrize('answer', [
    ANSWER,
    ANSWER.replace('合并利润表：', '合并利润表：\n'),
    ANSWER.replace('合并利润表：', '合并利润表：\n').replace('，2023', '\n2023'),
    '根据' + ANSWER,
    f'{ENTITY}合并利润表\n| 年度 | 营业收入（元） |\n|---|---|\n| 2024 | 170899152276.34 |\n| 2023 | 147693604994.14 |',
    f'{ENTITY}合并利润表\n单位：人民币元\n| 指标 | 2024年度 | 2023年度 |\n|---|---|---|\n| 营业收入 | 170899152276.34 | 147693604994.14 |',
    ANSWER.replace('合并利润表', '合并利润表（而非母公司）').replace('营业收入170', '营业收入（而非营业总收入）170'),
])
def test_explicit_dimensions_in_final_clause_or_local_table_header_pass(answer):
    assert check(answer)['status'] == 'pass'


@pytest.mark.parametrize('answer,field', [
    (ANSWER.replace(ENTITY, ''), 'entity'),
    (ANSWER.replace('合并利润表', '年报'), 'scope'),
    (ANSWER.replace('营业收入', '收入'), 'metric'),
])
def test_current_numeric_pass_does_not_establish_omitted_dimensions(answer, field):
    assert _final_numbers(answer, GOLD)['facts']['status'] == 'pass'
    result = check(answer)
    assert result['status'] == 'unknown'
    assert result['items'][0]['contexts'][0]['dimensions'][field]['status'] == 'unknown'


@pytest.mark.parametrize('answer,field', [
    (ANSWER.replace(ENTITY, '宜宾五粮液股份有限公司'), 'entity'),
    (ANSWER.replace('合并利润表', '母公司利润表'), 'scope'),
    (ANSWER.replace('营业收入', '营业总收入'), 'metric'),
])
def test_explicit_wrong_dimensions_cannot_borrow_correct_numbers(answer, field):
    assert _final_numbers(answer, GOLD)['facts']['status'] == 'pass'
    result = check(answer)
    assert result['status'] == 'fail'
    assert result['items'][0]['contexts'][0]['dimensions'][field]['status'] == 'fail'


def test_entity_alias_requires_explicit_source_and_preserves_it():
    answer = ANSWER.replace(ENTITY, '贵州茅台')
    assert check(answer)['status'] == 'unknown'
    aliases = {ENTITY: [{'alias': '贵州茅台', 'source': 'frozen manual annotation: security 600519'}]}
    result = check(answer, aliases=aliases)
    assert result['status'] == 'pass'
    assert result['items'][0]['contexts'][0]['dimensions']['entity']['witnesses'][0]['source'] == aliases[ENTITY][0]['source']
    with pytest.raises(ValueError, match='alias and source'):
        check(answer, aliases={ENTITY: [{'alias': '贵州茅台'}]})


@pytest.mark.parametrize('name', [f'假{ENTITY}', ENTITY + '子公司', ENTITY + '营业部', '非' + ENTITY])
def test_entity_substrings_are_not_identity_proof(name):
    assert check(ANSWER.replace(ENTITY, name))['status'] != 'pass'


def test_prior_answer_or_unrelated_paragraph_cannot_supply_missing_scope():
    text = f'先前答复为：{ENTITY}合并利润表。\n\n2024年营业收入170899152276.34元，2023年营业收入147693604994.14元。'
    assert check(text)['status'] == 'unknown'


def test_local_wrong_scope_overrides_shared_correct_heading():
    text = ANSWER.replace('2024年营业收入', '2024年母公司营业收入')
    assert check(text)['status'] == 'fail'


def test_positive_and_negative_scope_in_one_uninterpretable_clause_stay_unknown():
    assert check(ANSWER.replace('合并利润表', '合并/母公司利润表'))['status'] == 'unknown'


def test_other_metric_prefix_cannot_establish_exact_metric():
    assert check(ANSWER.replace('营业收入', '其他营业收入'))['status'] == 'unknown'


@pytest.mark.parametrize('suffix', ['原值', '原值：', '原值为'])
def test_explicit_original_value_label_retains_the_full_metric(suffix):
    assert check(ANSWER.replace('营业收入', '营业收入' + suffix))['status'] == 'pass'


@pytest.mark.parametrize('suffix', ['原值率', '原值占比', '原值调整额'])
def test_original_value_prefix_does_not_certify_a_different_metric(suffix):
    assert check(ANSWER.replace('营业收入', '营业收入' + suffix))['status'] == 'unknown'


def test_table_value_does_not_borrow_entity_from_another_column():
    text = ('合并利润表\n| 年度 | 贵州茅台酒股份有限公司营业收入（元） | 宜宾五粮液股份有限公司营业收入（元） |\n'
            '|---|---|---|\n| 2024 | 0 | 170899152276.34 |\n| 2023 | 0 | 147693604994.14 |')
    assert check(text)['status'] == 'fail'


@pytest.mark.parametrize('wording', ['未合并子公司', '合并前数据', '未合并利润表', '不采用合并口径'])
def test_merger_or_negated_scope_is_not_consolidated_statement_scope(wording):
    assert check(ANSWER.replace('合并利润表', wording))['status'] == 'unknown'


@pytest.mark.parametrize('label,value,status', [
    ('公司', '宜宾五粮液股份有限公司', 'fail'), ('口径', '母公司', 'fail'),
    ('公司', '五粮液', 'unknown'), ('口径', '不认识的口径', 'unknown'),
])
def test_explicit_middle_column_cannot_borrow_title_dimensions(label, value, status):
    text = (f'{ENTITY}合并利润表\n| 年度 | {label} | 营业收入（元） |\n|---|---|---|\n'
            f'| 2024 | {value} | 170899152276.34 |\n| 2023 | {value} | 147693604994.14 |')
    assert check(text)['status'] == status


def test_current_amount_column_cannot_borrow_undisclosed_other_metric_cell():
    text = (f'{ENTITY}合并利润表\n| 年度 | 营业收入（元） | 营业总收入（元） |\n|---|---|---|\n'
            '| 2024 | 营业收入（未披露） | 170899152276.34 |\n'
            '| 2023 | 营业收入（未披露） | 147693604994.14 |')
    assert check(text)['status'] == 'fail'


def test_one_correct_mention_cannot_rescue_a_duplicate_wrong_metric():
    text = ANSWER + '\n' + ENTITY + '合并利润表：2024年营业总收入170899152276.34元。'
    assert check(text)['status'] == 'fail'


def test_witness_from_outside_final_answer_cannot_rescue_dimensions():
    numeric = _final_numbers(ANSWER, GOLD)['facts']
    assert final_fact_dimension_checks('只有数字，没有主体或口径。', GOLD, numeric)['status'] == 'unknown'


def test_unknown_or_missing_numeric_bindings_cannot_claim_dimension_success():
    numeric = _final_numbers(ANSWER, GOLD)['facts']
    missing = deepcopy(numeric)
    missing['items'][0]['status'] = 'unknown'
    assert final_fact_dimension_checks(ANSWER, GOLD, missing)['status'] == 'unknown'
    missing['items'] = missing['items'][:1]
    assert final_fact_dimension_checks(ANSWER, GOLD, missing)['reason'] == 'numeric_fact_coverage_incomplete'


@pytest.mark.parametrize('field', ['entity', 'metric', 'scope'])
@pytest.mark.parametrize('value', [None, '', '  ', {'untrusted': 'not a dimension'}])
def test_missing_or_invalid_independent_gold_dimension_is_unknown(field, value):
    gold = deepcopy(GOLD)
    gold['financial_facts'][0][field] = value
    numeric = _final_numbers(ANSWER, gold)['facts']
    result = final_fact_dimension_checks(ANSWER, gold, numeric)
    assert result['status'] == 'unknown'
    assert result['items'][0]['reason'] == 'independent_gold_dimension_missing'
    assert result['items'][0]['missing_dimensions'] == [field]
    assert result['items'][0][field] == value


@pytest.mark.parametrize('gold_scope', ['公司', '母公司'])
@pytest.mark.parametrize('wording', ['公司利润表', '母公司利润表'])
def test_company_scope_has_one_explicit_canonical_meaning(gold_scope, wording):
    gold = deepcopy(GOLD)
    for fact in gold['financial_facts']:
        fact['scope'] = gold_scope
    answer = ANSWER.replace('合并利润表', wording)
    result = final_fact_dimension_checks(answer, gold, _final_numbers(answer, gold)['facts'])
    assert result['status'] == 'pass'
    assert result['items'][0]['scope'] == gold_scope
    consolidated = final_fact_dimension_checks(ANSWER, gold, _final_numbers(ANSWER, gold)['facts'])
    assert consolidated['status'] == 'fail'


def test_unimplemented_scope_subdivision_stays_unknown_without_collapsing_it():
    gold = deepcopy(GOLD)
    gold['financial_facts'][0]['scope'] = '合并归母'
    result = final_fact_dimension_checks(ANSWER, gold, _final_numbers(ANSWER, gold)['facts'])
    assert result['status'] == 'unknown'
    scope = result['items'][0]['contexts'][0]['dimensions']['scope']
    assert scope['expected'] == '合并归母'
    assert scope['reason'] == 'independent_scope_not_supported_by_bounded_parser'
