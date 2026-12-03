"""Decimal kernel, explicit unit conversion, and separately audited display."""
import json
from decimal import Decimal, Inexact, getcontext, localcontext

import pytest

from app.agent.calc import CalcError, evaluate


AMOUNTS = {'current': {'value': '170899152276.34', 'unit': '元', 'currency': 'CNY'},
           'previous': {'value': '147693604994.14', 'unit': '元', 'currency': 'CNY'}}


def test_exact_financial_subtraction_conversion_and_display_are_separate():
    result = evaluate('current - previous', AMOUNTS, output_unit='亿元', display_precision=2)
    assert type(result.value) is Decimal
    assert result.value == Decimal('232.055472822')
    assert result.operation_result == '23205547282.20'
    assert result.operation_unit == '元' and result.operation_currency == 'CNY'
    assert result.exact_value == result.text == '232.055472822'
    assert result.display_value == '232.06' and result.display_unit == '亿元'
    assert result.display_precision == 2 and result.rounding == 'ROUND_HALF_UP'
    assert result.precision_status == 'exact' and result.approximation_reasons == []
    assert result.conversion == {'from_unit': '元', 'to_unit': '亿元', 'currency': 'CNY',
        'factor': '0.00000001', 'input_value': '23205547282.20',
        'output_value': '232.055472822', 'kind': 'amount_scale'}
    record = json.loads(json.dumps(result.to_record(), allow_nan=False))
    assert record['value'] == '232.055472822' and record['exact_value'] == '232.055472822'
    assert record['evaluated_inputs']['current']['value'] == '170899152276.34'
    assert record['display_value'] != record['value'] and result.formatted == '232.06 亿元'


def test_mathematical_division_does_not_infer_unit_conversion():
    result = evaluate('(current - previous) / 100000000', AMOUNTS, display_precision=2)
    assert result.value == Decimal('232.055472822')
    assert result.unit == result.display_unit == result.operation_unit == '元'
    assert result.conversion is None
    assert result.display_value == '232.06'


@pytest.mark.parametrize('expression, expected', [
    ('0.1 + 0.2', '0.3'),
    ('170899152276.34 - 147693604994.14', '23205547282.20'),
    ('9007199254740993 + 2', '9007199254740995'),
    ('9007199254740993.01 - 9007199254740993', '0.01'),
    ('0.000000000000000000000001 + 1e-24', '0.000000000000000000000002'),
    ('0x10 + 1_000', '1016'),
])
def test_ast_numeric_literals_are_taken_from_source_not_binary_float(expression, expected):
    result = evaluate(expression)
    assert result.value == Decimal(expected)
    assert result.precision_status == 'exact'


def test_decimal_string_and_integer_inputs_preserve_more_than_float_precision():
    result = evaluate('a - b', {'a': '9007199254740993.01', 'b': 9007199254740993})
    assert result.exact_value == '0.01'
    assert result.evaluated_inputs['b']['value'] == '9007199254740993'


@pytest.mark.parametrize('source, target, amount, expected, currency', [
    ('千元', '元', '407149600', '407149600000', 'CNY'),
    ('元', '万元', '12345.67', '1.234567', 'CNY'),
    ('人民币千元', 'CNY亿元', '407149600', '4071.496', 'CNY'),
    ('USD', '亿美元', '100000001.23', '1.0000000123', 'USD'),
    ('万美元', '美元', '1.2345', '12345', 'USD'),
    ('港元', '亿港元', '123456789', '1.23456789', 'HKD'),
])
def test_explicit_same_currency_amount_scale_conversion(source, target, amount, expected, currency):
    result = evaluate('amount', {'amount': {'value': amount, 'unit': source}}, output_unit=target)
    assert result.value == Decimal(expected) and result.exact_value == expected
    assert result.unit == target and result.currency == currency
    assert result.conversion['currency'] == currency


@pytest.mark.parametrize('inputs, output', [
    ({'a': {'value': '10', 'unit': 'USD'}}, '元'),
    ({'a': {'value': '10', 'unit': '美元'}}, '亿元'),
    ({'a': {'value': '10', 'unit': '元'}}, 'USD'),
    ({'a': {'value': '10', 'unit': '元', 'currency': 'USD'}}, '亿元'),
    ({'a': {'value': '10', 'unit': '人'}}, '亿元'),
    ({'a': '10'}, '亿元'),
])
def test_currency_exchange_and_invented_unit_are_rejected(inputs, output):
    with pytest.raises(CalcError) as error:
        evaluate('a', inputs, output_unit=output)
    assert error.value.code == 'unit_mismatch'


def test_dividing_same_amount_unit_cancels_currency_and_cannot_readd_money():
    inputs = {'a': {'value': '12', 'unit': '美元'}, 'b': {'value': '3', 'unit': '美元'}}
    result = evaluate('a/b', inputs)
    assert result.value == 4 and result.unit == '' and result.currency is None
    with pytest.raises(CalcError, match='金额单位'):
        evaluate('a/b', inputs, output_unit='美元')


def test_display_rounding_and_precision_never_modify_exact_value():
    upward = evaluate('1.005', display_precision=2)
    even = evaluate('1.005', display_precision=2, rounding='ROUND_HALF_EVEN')
    assert upward.display_value == '1.01' and even.display_value == '1.00'
    assert upward.value == even.value == Decimal('1.005')
    assert upward.exact_value == even.exact_value == '1.005'
    assert upward.precision_status == even.precision_status == 'exact'
    assert evaluate('-1.005', display_precision=2).display_value == '-1.01'
    assert evaluate('10', display_precision=2).display_value == '10.00'


@pytest.mark.parametrize('kwargs, code', [
    ({'display_precision': True}, 'invalid_precision'),
    ({'display_precision': -1}, 'invalid_precision'),
    ({'display_precision': 29}, 'invalid_precision'),
    ({'display_precision': 2.0}, 'invalid_precision'),
    ({'rounding': 'guess'}, 'invalid_rounding'),
    ({'output_unit': 123}, 'unit_mismatch'),
])
def test_display_and_unit_contracts_are_validated(kwargs, code):
    with pytest.raises(CalcError) as error:
        evaluate('1', **kwargs)
    assert error.value.code == code


@pytest.mark.parametrize('expression, expected', [
    ('-5//2', '-3'), ('5//-2', '-3'), ('-5//-2', '2'),
    ('-5%2', '-1'), ('5%-2', '1'), ('floor(-2.1)', '-3'),
    ('ceil(-2.1)', '-2'), ('round(2.565,2)', '2.56'),
    ('0**0', '1'),
])
def test_existing_math_meanings_use_decimal(expression, expected):
    result = evaluate(expression)
    assert result.value == Decimal(expected)
    assert result.precision_status == 'exact'


def test_nonterminating_and_transcendental_results_do_not_claim_exact_money():
    division = evaluate('a/3', {'a': {'value': '1', 'unit': '元'}})
    assert division.exact_value is None and division.precision_status == 'approximate'
    assert 'decimal_precision_limit' in division.approximation_reasons
    assert evaluate('sqrt(16)').exact_value == '4'
    assert evaluate('sqrt(2)').exact_value is None
    logarithm = evaluate('log(100,10)')
    assert logarithm.value == 2 and logarithm.exact_value is None
    assert 'transcendental_log' in logarithm.approximation_reasons
    with pytest.raises(CalcError) as error:
        evaluate('sqrt(a)', {'a': {'value': '4', 'unit': '元'}})
    assert error.value.code == 'unit_mismatch'


def test_legacy_float_input_is_accepted_but_source_precision_not_claimed():
    result = evaluate('a+1', {'a': 0.1})
    assert result.value == Decimal('1.1')
    assert result.exact_value is None and result.precision_status == 'approximate'
    assert result.approximation_reasons == ['legacy_float_input:a']


@pytest.mark.parametrize('value', [True, 'NaN', 'Infinity', '1,000', '', '1e100000000', None])
def test_invalid_decimal_inputs_and_unbounded_exponents_fail_closed(value):
    with pytest.raises(CalcError):
        evaluate('a', {'a': value})


@pytest.mark.parametrize('expression', [
    '1e100000000', '2**10000000', 'sqrt()', 'ceil()', 'floor(1,2)',
    "__import__('os').system('id')", 'a.__class__', '[x for x in (1,2)]',
])
def test_restricted_ast_and_resource_bounds(expression):
    with pytest.raises(CalcError):
        evaluate(expression)


def test_kernel_does_not_change_the_callers_decimal_context():
    before = getcontext().copy()
    evaluate('1/3', display_precision=2)
    after = getcontext()
    assert after.prec == before.prec and after.rounding == before.rounding
    assert after.flags == before.flags
    with localcontext() as external:
        external.traps[Inexact] = True
        assert evaluate('1/3').precision_status == 'approximate'
