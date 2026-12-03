"""Restricted Decimal arithmetic, with explicit monetary conversion and display.

The AST evaluator never uses eval/exec. Ordinary division retains its input
unit. Only output_unit invokes an amount-scale conversion; no currency exchange.
"""
import ast
import math
import re
from dataclasses import dataclass
from decimal import (Context, Decimal, DecimalException, Inexact, ROUND_05UP, ROUND_CEILING,
                     ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_DOWN, ROUND_HALF_EVEN,
                     ROUND_HALF_UP, ROUND_UP, Underflow, localcontext)

MAX_EXPR_LEN = 200
MAX_NODES = 120
MAX_DEPTH = 40
DECIMAL_PRECISION = 256
MAX_DECIMAL_EXPONENT = 1000
MAX_INPUT_CHARS = 1000
MAX_DISPLAY_PRECISION = 28
_ALLOWED_FUNCS = {'abs', 'round', 'min', 'max', 'sqrt', 'log', 'pow', 'floor', 'ceil'}
_NAME_OK = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,30}$')
_DECIMAL_TEXT = re.compile(r'^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$')
_ROUNDINGS = {ROUND_05UP, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_DOWN,
              ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP}
# Bare Chinese 元 is CNY, not an unspecified currency. Explicit spellings only.
_AMOUNT_UNITS = {}
for _currency, _base, _aliases in (
        ('CNY', '元', ('人民币', 'CNY')), ('USD', '美元', ('USD',)),
        ('HKD', '港元', ('HKD',)), ('EUR', '欧元', ('EUR',)), ('JPY', '日元', ('JPY',))):
    for _prefix, _power in (('', 0), ('千', 3), ('万', 4), ('亿', 8)):
        _AMOUNT_UNITS[_prefix + _base] = (_currency, _power)
        for _alias in _aliases:
            _AMOUNT_UNITS[_alias + _prefix + '元'] = (_currency, _power)
    for _alias in _aliases:
        _AMOUNT_UNITS[_alias] = (_currency, 0)


class CalcError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _text(value, *, trim=False):
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if trim and '.' in text else text


@dataclass
class CalcResult:
    value: Decimal
    unit: str
    expression: str
    evaluated_inputs: dict
    operation_result: str
    operation_unit: str
    operation_currency: str | None
    currency: str | None
    exact_value: str | None
    text: str
    display_value: str
    display_unit: str
    display_precision: int | None
    rounding: str
    conversion: dict | None
    precision_status: str
    approximation_reasons: list[str]

    @property
    def formatted(self) -> str:
        return f'{Decimal(self.display_value):,} {self.display_unit}'.strip()

    def to_record(self) -> dict:
        """JSON-safe audit record; no Decimal is serialized as a JSON float."""
        return {'value': self.text, 'unit': self.unit, 'currency': self.currency,
                'expression': self.expression, 'evaluated_inputs': self.evaluated_inputs,
                'operation_result': self.operation_result, 'operation_unit': self.operation_unit,
                'operation_currency': self.operation_currency, 'exact_value': self.exact_value,
                'text': self.text, 'display_value': self.display_value,
                'display_unit': self.display_unit, 'display_precision': self.display_precision,
                'rounding': self.rounding, 'conversion': self.conversion,
                'precision_status': self.precision_status,
                'approximation_reasons': list(self.approximation_reasons),
                'decimal_precision': DECIMAL_PRECISION}


@dataclass(frozen=True)
class _Quantity:
    value: Decimal
    unit: str = ''
    currency: str | None = None


def _check_finite(value, *, code='domain_error'):
    if (not value.is_finite() or abs(value.adjusted()) > MAX_DECIMAL_EXPONENT
            or abs(value.as_tuple().exponent) > MAX_DECIMAL_EXPONENT):
        raise CalcError(code, '数值不是有限数或超出允许的十进制范围')
    return value


def _input_decimal(name, value):
    if isinstance(value, bool):
        raise CalcError('invalid_expression', f'输入 {name} 不能是布尔值')
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CalcError('missing_value', f'输入 {name} 不是有限数')
        # Compatibility input only: recover its decimal spelling, never Decimal(float).
        result = Decimal(str(value))
    elif isinstance(value, (Decimal, int)):
        result = Decimal(value)
    elif isinstance(value, str) and len(value) <= MAX_INPUT_CHARS and _DECIMAL_TEXT.fullmatch(value):
        result = Decimal(value)
    else:
        raise CalcError('missing_value', f'输入 {name} 缺少有效十进制数值')
    return _check_finite(result, code='missing_value')


def _norm_input(name, raw):
    if not isinstance(name, str) or not _NAME_OK.fullmatch(name):
        raise CalcError('invalid_expression', f'非法的输入变量名：{name!r}')
    value, unit, currency = raw, '', None
    if isinstance(raw, dict):
        value, unit, currency = raw.get('value'), raw.get('unit', ''), raw.get('currency')
        if not isinstance(unit, str) or len(unit) > 20:
            raise CalcError('unit_mismatch', f'输入 {name} 的单位不合法')
        if currency is not None and (not isinstance(currency, str) or not re.fullmatch('[A-Z]{3}', currency)):
            raise CalcError('unit_mismatch', f'输入 {name} 的币种不合法')
    known = _AMOUNT_UNITS.get(unit)
    if known:
        if currency is not None and currency != known[0]:
            raise CalcError('unit_mismatch', f'输入 {name} 的单位与币种冲突：{unit}/{currency}')
        currency = known[0]
    elif currency is not None:
        raise CalcError('unit_mismatch', f'输入 {name} 的币种无法与金额单位绑定')
    return _Quantity(_input_decimal(name, value), unit, currency), isinstance(value, float)


def _require_units_eq(left, right, operator):
    if left.unit != right.unit or left.currency != right.currency:
        raise CalcError('unit_mismatch', f'“{operator}”两侧单位不兼容：'
                        f'{left.unit or "无量纲"} 与 {right.unit or "无量纲"}（补查口径/单位后再计算）')


class _Evaluator:
    def __init__(self, env, expression):
        self.env, self.expression = env, expression
        self.approximation_reasons = []

    def visit(self, node, depth=0):
        if depth > MAX_DEPTH:
            raise CalcError('invalid_expression', '表达式嵌套过深')
        method = getattr(self, f'_eval_{type(node).__name__}', None)
        if method is None:
            raise CalcError('invalid_expression', f'不支持的语法元素：{type(node).__name__}')
        result = method(node, depth)
        _check_finite(result.value)
        return result

    def _eval_Expression(self, node, depth):
        return self.visit(node.body, depth)

    def _eval_Constant(self, node, depth):
        if isinstance(node.value, bool) or type(node.value) not in (int, float):
            raise CalcError('invalid_expression', '仅允许数字字面量')
        # node.value for a decimal literal can already have lost binary precision.
        spelling = ast.get_source_segment(self.expression, node)
        if spelling is None:
            raise CalcError('invalid_expression', '无法核对数字字面量原文')
        spelling = spelling.replace('_', '')
        value = (Decimal(int(spelling, 0)) if spelling.lower().startswith(('0x', '0o', '0b'))
                 else Decimal(spelling))
        return _Quantity(value)

    def _eval_Name(self, node, depth):
        if node.id in _ALLOWED_FUNCS:
            raise CalcError('invalid_expression', f'函数名 {node.id} 不能作为值使用，需带括号调用')
        if node.id not in self.env:
            raise CalcError('missing_value', f'未知变量 {node.id}：请在 inputs 中提供其数值与单位')
        return self.env[node.id]

    def _eval_UnaryOp(self, node, depth):
        if not isinstance(node.op, (ast.USub, ast.UAdd)):
            raise CalcError('invalid_expression', '不支持的一元运算')
        value = self.visit(node.operand, depth + 1)
        return _Quantity(-value.value if isinstance(node.op, ast.USub) else value.value,
                         value.unit, value.currency)

    def _power(self, left, right):
        if left.unit or right.unit:
            raise CalcError('unit_mismatch', '幂运算要求底数与指数均无量纲')
        if abs(right.value) > Decimal('10000'):
            raise CalcError('domain_error', '幂指数超出允许范围')
        if not left.value and not right.value:
            return _Quantity(Decimal(1))  # Existing Python pow(0, 0) convention.
        if right.value != right.value.to_integral_value():
            self.approximation_reasons.append('fractional_power')
        return _Quantity(left.value ** right.value)

    def _eval_BinOp(self, node, depth):
        left, right = self.visit(node.left, depth + 1), self.visit(node.right, depth + 1)
        op = type(node.op)
        names = {ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/',
                 ast.FloorDiv: '//', ast.Mod: '%', ast.Pow: '**'}
        if op not in names:
            raise CalcError('invalid_expression', '不支持的二元运算')
        if op in (ast.Add, ast.Sub):
            _require_units_eq(left, right, names[op])
            value = left.value + right.value if op is ast.Add else left.value - right.value
            return _Quantity(value, left.unit, left.currency)
        if op is ast.Mult:
            if left.unit and right.unit:
                raise CalcError('unit_mismatch', '两侧都带单位的乘法无法推导复合单位（本工具不做单位代数）')
            return _Quantity(left.value * right.value, left.unit or right.unit, left.currency or right.currency)
        if op in (ast.Div, ast.FloorDiv):
            if not right.value:
                raise CalcError('division_by_zero', '除数为 0')
            if left.unit and right.unit:
                _require_units_eq(left, right, names[op])
            if right.unit and not left.unit:
                raise CalcError('unit_mismatch', '无量纲数除以带单位数产生倒数单位，本工具不支持单位代数')
            unit = '' if left.unit == right.unit else left.unit
            currency = left.currency if unit else None
            if op is ast.Div:
                return _Quantity(left.value / right.value, unit, currency)
            # Decimal // truncates toward zero; preserve the established Python
            # floor-division meaning for negative operands without float math.
            quotient = left.value // right.value
            if left.value % right.value and ((left.value < 0) != (right.value < 0)):
                quotient -= 1
            return _Quantity(quotient, unit, currency)
        if op is ast.Mod:
            if not right.value:
                raise CalcError('division_by_zero', '取模的除数为 0')
            _require_units_eq(left, right, '%')
            return _Quantity(left.value % right.value)  # Existing fmod sign semantics.
        return self._power(left, right)

    def _eval_Call(self, node, depth):
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
            raise CalcError('invalid_expression', '只允许调用白名单函数：' + ', '.join(sorted(_ALLOWED_FUNCS)))
        if node.keywords:
            raise CalcError('invalid_expression', '不支持关键字参数')
        name = node.func.id
        args = [self.visit(arg, depth + 1) for arg in node.args]
        arities = {'abs': (1,), 'round': (1, 2), 'sqrt': (1,), 'log': (1, 2),
                   'pow': (2,), 'floor': (1,), 'ceil': (1,)}
        if name in arities and len(args) not in arities[name]:
            raise CalcError('invalid_expression', f'{name} 参数数量不正确')
        if name in ('min', 'max') and len(args) < 2:
            raise CalcError('invalid_expression', f'{name} 至少 2 个参数')
        if name == 'abs':
            return _Quantity(abs(args[0].value), args[0].unit, args[0].currency)
        if name == 'round':
            nd = 0
            if len(args) == 2:
                if args[1].unit or args[1].value != args[1].value.to_integral_value():
                    raise CalcError('invalid_expression', 'round 精度必须为无量纲整数')
                nd = int(args[1].value)
                if abs(nd) > MAX_DECIMAL_EXPONENT:
                    raise CalcError('domain_error', 'round 精度超出允许范围')
            # Mathematical round retains Python half-even behavior; the explicit
            # display rounding parameter affects only display_value.
            with localcontext():
                # An explicitly requested round operation is well-defined; its
                # discarded digits are not an accidental arithmetic precision loss.
                value = args[0].value.quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_EVEN)
            return _Quantity(value, args[0].unit, args[0].currency)
        if name in ('min', 'max'):
            for value in args[1:]:
                _require_units_eq(args[0], value, name)
            return (min if name == 'min' else max)(args, key=lambda arg: arg.value)
        if any(arg.unit for arg in args):
            raise CalcError('unit_mismatch', f'{name} 要求无量纲参数')
        values = [arg.value for arg in args]
        if name == 'sqrt':
            if values[0] < 0:
                raise CalcError('domain_error', 'sqrt 的参数不能为负')
            return _Quantity(values[0].sqrt())
        if name == 'log':
            if values[0] <= 0 or (len(values) == 2 and (values[1] <= 0 or values[1] == 1)):
                raise CalcError('domain_error', 'log 参数或底数不在定义域')
            self.approximation_reasons.append('transcendental_log')
            value = values[0].ln()
            return _Quantity(value if len(values) == 1 else value / values[1].ln())
        if name == 'pow':
            return self._power(args[0], args[1])
        if name == 'floor':
            return _Quantity(values[0].to_integral_value(rounding=ROUND_FLOOR))
        if name == 'ceil':
            return _Quantity(values[0].to_integral_value(rounding=ROUND_CEILING))
        raise CalcError('invalid_expression', f'未知函数 {name}')


def evaluate(expression: str, inputs: dict | None = None, *, output_unit=None,
             display_precision=None, rounding=ROUND_HALF_UP) -> CalcResult:
    if not isinstance(expression, str) or not expression.strip():
        raise CalcError('invalid_expression', '表达式为空')
    if len(expression) > MAX_EXPR_LEN:
        raise CalcError('invalid_expression', f'表达式过长（>{MAX_EXPR_LEN} 字符）')
    if inputs is not None and not isinstance(inputs, dict):
        raise CalcError('invalid_expression', 'inputs 必须是对象')
    if output_unit is not None and (not isinstance(output_unit, str) or len(output_unit) > 20):
        raise CalcError('unit_mismatch', '输出单位不合法')
    if display_precision is not None and (type(display_precision) is not int
            or not 0 <= display_precision <= MAX_DISPLAY_PRECISION):
        raise CalcError('invalid_precision', f'展示精度必须为0-{MAX_DISPLAY_PRECISION}的整数')
    if not isinstance(rounding, str) or rounding not in _ROUNDINGS:
        raise CalcError('invalid_rounding', '不支持的展示舍入模式')
    expression = expression.strip()
    try:
        tree = ast.parse(expression, mode='eval')
    except SyntaxError as error:
        raise CalcError('invalid_expression', f'表达式语法错误：{error.msg}') from error
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise CalcError('invalid_expression', '表达式过于复杂')
    env, reasons = {}, []
    for name, raw in (inputs or {}).items():
        if isinstance(name, str) and name in _ALLOWED_FUNCS:
            raise CalcError('invalid_expression', f'输入名 {name} 与内置函数冲突')
        env[name], legacy_float = _norm_input(name, raw)
        if legacy_float:
            reasons.append('legacy_float_input:' + name)
    evaluator = _Evaluator(env, expression)
    try:
        with localcontext(Context(prec=DECIMAL_PRECISION, Emax=MAX_DECIMAL_EXPONENT,
                                  Emin=-MAX_DECIMAL_EXPONENT, rounding=ROUND_HALF_EVEN)) as context:
            context.traps[Underflow] = True
            context.clear_flags()
            operation = evaluator.visit(tree)
            value, unit, currency = operation.value, operation.unit, operation.currency
            conversion = None
            if output_unit is not None:
                source, destination = _AMOUNT_UNITS.get(unit), _AMOUNT_UNITS.get(output_unit)
                if source is None or destination is None or source[0] != destination[0]:
                    raise CalcError('unit_mismatch', '仅允许已知同币种金额单位显式换算，不能换汇或给无量纲结果添加金额单位')
                factor = Decimal(1).scaleb(source[1] - destination[1])
                value = _check_finite(value * factor)
                conversion = {'from_unit': unit, 'to_unit': output_unit, 'currency': source[0],
                              'factor': _text(factor), 'input_value': _text(operation.value),
                              'output_value': _text(value, trim=True), 'kind': 'amount_scale'}
                unit, currency = output_unit, destination[0]
            reasons.extend(evaluator.approximation_reasons)
            if context.flags[Inexact]:
                reasons.append('decimal_precision_limit')
            text = _text(value, trim=conversion is not None)
            # Display quantization must never contaminate the operation's exactness.
            context.clear_flags()
            display = (value if display_precision is None else
                       value.quantize(Decimal(1).scaleb(-display_precision), rounding=rounding))
            display_text = text if display_precision is None else _text(display)
    except CalcError:
        raise
    except (DecimalException, ZeroDivisionError, ValueError, OverflowError, TypeError) as error:
        raise CalcError('domain_error', f'运算未定义或超出十进制范围：{type(error).__name__}') from error
    reasons = list(dict.fromkeys(reasons))
    return CalcResult(value=value, unit=unit, currency=currency, expression=expression,
        evaluated_inputs={name: {'value': _text(item.value), 'unit': item.unit,
                                 **({'currency': item.currency} if item.currency else {})}
                          for name, item in env.items()},
        operation_result=_text(operation.value), operation_unit=operation.unit,
        operation_currency=operation.currency, exact_value=None if reasons else text, text=text,
        display_value=display_text, display_unit=unit, display_precision=display_precision,
        rounding=rounding, conversion=conversion,
        precision_status='approximate' if reasons else 'exact', approximation_reasons=reasons)
