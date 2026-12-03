"""Adversarial and equivalent observations for the actual research artifact checker."""
import copy
import json
from pathlib import Path

import pytest

from evals.agent_checks import calculation_check, research_checks


ROOT = Path(__file__).resolve().parents[1]
GOLD = json.loads((ROOT/'evals/gold/agent.json').read_text())['research-dev-001']


def observation(expression='(170899152276.34-147693604994.14)/100000000',
                result='232.0554728219998', unit=''):
    return {'expression': expression, 'result': result, 'unit': unit, 'inputs_json': '{}'}


def test_explicit_formula_determines_empty_unit_without_inventing_a_scale():
    assert calculation_check(observation(), GOLD['calculation_reference']) == {
        'status': 'pass', 'reason': None, 'unit': '亿元',
        'unit_source': 'explicit_expression', 'observed_display_yi': '232.06'}
    raw = observation('170899152276.34-147693604994.14', '23205547282.20', '元')
    assert calculation_check(raw, GOLD['calculation_reference'])['status'] == 'pass'
    named = observation('(current-previous)/100000000')
    named['inputs_json'] = json.dumps({'current': {'value': '170899152276.34'},
                                     'previous': {'value': '147693604994.14'}})
    assert calculation_check(named, GOLD['calculation_reference'])['status'] == 'pass'


@pytest.mark.parametrize('item', [
    observation(result='232.05'),
    observation(unit='元'),
    observation('(147693604994.14-170899152276.34)/100000000', '-232.055472822'),
    observation('(174144069958.25-150560330316.45)/100000000', '235.837396418'),
])
def test_wrong_value_unit_direction_and_other_metric_fail(item):
    assert calculation_check(item, GOLD['calculation_reference'])['status'] == 'fail'


@pytest.mark.parametrize('expression', [
    '232.055472822', '(170899152276.34-147693604994.14)/10000',
    '__import__("os").system("exit 0")',
])
def test_unsupported_formulas_are_unknown_and_are_never_executed(expression):
    assert calculation_check(observation(expression), GOLD['calculation_reference'])['status'] == 'unknown'


def test_chat_citation_is_checked_even_without_a_child_report_and_raw_tool_markup_fails():
    text = '合并利润表 2024 2023 人民币 单位：元 营业收入 170899152276.34 147693604994.14'
    artifact = {'jobs': [{'mode': 'chat', 'status': 'succeeded'}], 'events': [],
        'calculations': [observation()], 'chunks': {'320': {
            'source_id': 'S1', 'page': 63, 'text': text}},
        'messages': [{'id': 2, 'role': 'assistant', 'content': '<｜｜DSML｜｜ calls>'},
                     {'id': 4, 'role': 'assistant', 'content': 'S1，PDF第63页，chunk_id 320，232.06亿元。'}]}
    checks, reasons = research_checks({}, GOLD, artifact, {'moutai-2024': 'S1'})
    assert checks['calculation']['status'] == checks['original_citation']['status'] == 'pass'
    assert 'independent_calculation_mismatch' not in reasons
    assert 'internal_tool_syntax_in_answer' in reasons
    for key, value in [('source_id', 'wrong'), ('page', 64)]:
        wrong = copy.deepcopy(artifact); wrong['chunks']['320'][key] = value
        assert research_checks({}, GOLD, wrong, {'moutai-2024': 'S1'})[0]['original_citation']['status'] == 'unknown'
