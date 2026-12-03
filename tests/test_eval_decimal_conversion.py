"""Independent checker accepts the explicit v3 conversion and rejects tampering."""
import copy
import json
from pathlib import Path

import pytest

from evals.agent_checks import calculation_check

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = json.loads((ROOT/'evals/versions/agent-repair-v2/agent-gold.json').read_text())['background-v2-001']['calculation_reference']


def observation():
    value = '232.055472822'
    metadata = {'value': value, 'exact_value': value, 'operation_result': '23205547282.20',
        'operation_unit': '元', 'precision_status': 'exact', 'display_precision': 2,
        'rounding': 'ROUND_HALF_UP', 'display_value': '232.06', 'display_unit': '亿元',
        'conversion': {'kind': 'amount_scale', 'from_unit': '元', 'to_unit': '亿元', 'currency': 'CNY',
            'factor': '0.00000001', 'input_value': '23205547282.20', 'output_value': value}}
    return {'numeric_version': 'decimal-calc-v3', 'expression': 'current - previous',
        'inputs_json': json.dumps({'current': {'value': '170899152276.34'},
                                  'previous': {'value': '147693604994.14'}}),
        'result': value, 'unit': '亿元', 'result_metadata_json': json.dumps(metadata)}


def test_explicit_backend_conversion_is_recognized_without_changing_frozen_gold():
    result = calculation_check(observation(), REFERENCE)
    assert result['status'] == 'pass' and result['observed_display_yi'] == '232.06'


@pytest.mark.parametrize('field,value', [('operation_result','23205547282.21'),
    ('display_value','232.05'), ('exact_value','232.055472823'), ('rounding','ROUND_DOWN')])
def test_wrong_exact_value_cannot_hide_inside_the_correct_two_digit_rounding(field,value):
    item = observation()
    metadata = json.loads(item['result_metadata_json']); metadata[field] = value
    item['result_metadata_json'] = json.dumps(metadata)
    assert calculation_check(item, REFERENCE)['status'] == 'fail'


@pytest.mark.parametrize('field,value', [('currency','USD'), ('factor','100000000'), ('from_unit','亿元'),
                                      ('output_value','232.055472823')])
def test_conversion_direction_currency_and_original_result_are_checked(field,value):
    item=observation(); metadata=json.loads(item['result_metadata_json'])
    metadata['conversion'][field]=value; item['result_metadata_json']=json.dumps(metadata)
    assert calculation_check(item,REFERENCE)['status']=='fail'
