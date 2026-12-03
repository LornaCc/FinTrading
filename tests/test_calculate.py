"""受限计算器测试：正确性、错误类型、注入防护、单位规则。"""
import pytest
from decimal import Decimal

from app.agent.calc import CalcError, evaluate


class TestBasics:
    def test_arithmetic(self):
        r = evaluate("(4.5 - 3.2) / 3.2 * 100")
        assert r.value == pytest.approx(40.625)
        assert r.unit == ""

    def test_functions(self):
        assert evaluate("sqrt(16)").value == 4
        assert evaluate("max(3, 5, 4)").value == 5
        assert evaluate("round(2.567, 2)").value == Decimal('2.57')
        assert evaluate("log(100, 10)").value == pytest.approx(2)
        assert evaluate("abs(-3)").value == 3

    def test_inputs_with_units(self):
        r = evaluate("(rev24 - rev23) / rev23 * 100", {
            "rev24": {"value": 4.5, "unit": "亿元"},
            "rev23": {"value": 3.2, "unit": "亿元"}})
        assert r.value == pytest.approx(40.625)
        assert r.evaluated_inputs["rev24"]["unit"] == "亿元"
        assert "%" not in r.unit  # 结果无量纲（比值），单位语义由表达式自述

    def test_unit_cancel_in_division(self):
        r = evaluate("a / b", {"a": {"value": 10, "unit": "万元"},
                               "b": {"value": 5, "unit": "万元"}})
        assert r.unit == ""


class TestErrors:
    def test_division_by_zero(self):
        with pytest.raises(CalcError) as e:
            evaluate("1 / 0")
        assert e.value.code == "division_by_zero"

    def test_mod_zero(self):
        with pytest.raises(CalcError) as e:
            evaluate("10 % 0")
        assert e.value.code == "division_by_zero"

    def test_missing_value(self):
        with pytest.raises(CalcError) as e:
            evaluate("a + 1", {})
        assert e.value.code == "missing_value"

    def test_missing_value_bad_input(self):
        with pytest.raises(CalcError) as e:
            evaluate("a + 1", {"a": {"unit": "亿元"}})
        assert e.value.code == "missing_value"

    def test_unit_mismatch_add(self):
        with pytest.raises(CalcError) as e:
            evaluate("a + b", {"a": {"value": 1, "unit": "亿元"},
                               "b": {"value": 2, "unit": "万元"}})
        assert e.value.code == "unit_mismatch"

    def test_unit_mismatch_add_missing_unit(self):
        with pytest.raises(CalcError) as e:
            evaluate("a + b", {"a": {"value": 1, "unit": "亿元"}, "b": 2})
        assert e.value.code == "unit_mismatch"

    def test_unit_mismatch_div_different_units(self):
        with pytest.raises(CalcError) as e:
            evaluate("a / b", {"a": {"value": 1, "unit": "亿元"},
                               "b": {"value": 2, "unit": "人"}})
        assert e.value.code == "unit_mismatch"

    def test_domain_error_log(self):
        with pytest.raises(CalcError) as e:
            evaluate("log(-1)")
        assert e.value.code == "domain_error"

    def test_domain_error_sqrt(self):
        with pytest.raises(CalcError) as e:
            evaluate("sqrt(-4)")
        assert e.value.code == "domain_error"


class TestSecurity:
    @pytest.mark.parametrize("evil", [
        "__import__('os').system('id')",
        "open('/etc/passwd')",
        "().__class__.__mro__",
        "[x for x in (1,2)]",
        "lambda: 1",
        "1 if True else 2",
        "x := 5",
        "'abc' + 'd'",
        "f'{1+1}'",
    ])
    def test_rejected_expressions(self, evil):
        with pytest.raises(CalcError) as e:
            evaluate(evil)
        assert e.value.code == "invalid_expression"

    def test_unknown_function(self):
        with pytest.raises(CalcError) as e:
            evaluate("eval('1+1')")
        assert e.value.code == "invalid_expression"

    def test_too_long_expression(self):
        with pytest.raises(CalcError) as e:
            evaluate("1+" * 150 + "1")
        assert e.value.code in ("invalid_expression",)

    def test_bool_rejected(self):
        with pytest.raises(CalcError):
            evaluate("1 + True")

    def test_non_finite_input(self):
        with pytest.raises(CalcError) as e:
            evaluate("a + 1", {"a": float("inf")})
        assert e.value.code == "missing_value"
