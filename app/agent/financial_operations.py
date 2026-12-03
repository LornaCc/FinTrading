"""Small financial operations whose arithmetic is selected by the backend.

The operation proves an ordered difference of two comparable registered facts.
It does not establish a cause of change or certify every accounting policy.
Free expression calculation remains a separate compatibility tool.
"""
from datetime import date

from ..db import db_conn
from ..financial_facts import verify_financial_fact
from .numeric_chain import source_bound_aliases


_FACT_REF = {'type': 'object', 'properties': {'fact_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}},
             'required': ['fact_id'], 'additionalProperties': False}
DIFFERENCE_TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': 'calculate_difference',
    'description': '计算两个已核验原文事实的有序差额：minuend减subtrahend。只传fact_id，'
                   '后端生成减法并按output_unit转换一次；不接收expression、裸数或缩放因子。'
                   '只支持同实体、指标、明确合并/母公司范围、币种、原单位及对应期间的比较；'
                   '未知范围或不同比较期间类型返回错误。反向顺序如实返回负差额，不自动取绝对值。',
    'parameters': {'type': 'object', 'properties': {
        'minuend': _FACT_REF, 'subtrahend': _FACT_REF,
        'output_unit': {'type': 'string', 'minLength': 1, 'maxLength': 20,
                        'description': '输出金额单位，可省略保留原单位；不在输入中自行缩放'},
        'display_precision': {'type': 'integer', 'minimum': 0, 'maximum': 18, 'default': 2,
                              'description': '仅展示舍入，固定ROUND_HALF_UP；精确差额独立保存'}},
        'required': ['minuend', 'subtrahend'], 'additionalProperties': False}}}


def _period_shape(record):
    from .tools import ToolError
    try:
        start, end = date.fromisoformat(record['period_start']), date.fromisoformat(record['period_end'])
    except (KeyError, ValueError, TypeError):
        raise ToolError('incomparable_facts', '差额输入缺少可确定的起止期间') from None
    if start > end:
        raise ToolError('incomparable_facts', '差额输入的期间起止无效')
    # Compare the same calendar interval across years, allowing leap years.
    # Matching day counts alone would confuse Q1 with Q2 or cumulative periods.
    kind = 'instant' if start == end else 'duration'
    return (kind, start.month, start.day, end.month, end.day, end.year - start.year)


def calculate_difference(ctx, args):
    from .tools import ToolError, _tool_calculate
    allowed = DIFFERENCE_TOOL_SCHEMA['function']['parameters']['properties']
    if not isinstance(args, dict) or set(args) - set(allowed) or any(key not in args for key in ('minuend', 'subtrahend')):
        raise ToolError('invalid_params', '差额仅接受minuend、subtrahend事实引用及output_unit/display_precision，不接受公式或缩放因子')
    refs = {}
    for name in ('minuend', 'subtrahend'):
        reference = args[name]
        if (not isinstance(reference, dict) or set(reference) != {'fact_id'}
                or not isinstance(reference['fact_id'], str) or not 1 <= len(reference['fact_id']) <= 100
                or not reference['fact_id'].strip()):
            raise ToolError('invalid_params', name + '必须只包含一个真实fact_id')
        refs[name] = {'fact_id': reference['fact_id']}
    if 'output_unit' in args and (not isinstance(args['output_unit'], str) or not 1 <= len(args['output_unit']) <= 20):
        raise ToolError('invalid_params', 'output_unit必须是明确的金额单位字符串')
    precision = args.get('display_precision', 2)
    if type(precision) is not int or not 0 <= precision <= 18:
        raise ToolError('invalid_params', 'display_precision必须是0-18的整数')
    records = {}
    with db_conn(ctx.db_path) as conn:
        for name, reference in refs.items():
            status, reason, fact = verify_financial_fact(conn, ctx.job_id, reference['fact_id'])
            if status != 'verified':
                raise ToolError('invalid_evidence', name + '：' + reason)
            records[name] = source_bound_aliases(conn, fact)
    left, right = records['minuend'], records['subtrahend']
    for dimension, label in (('entity', '实体'), ('metric', '指标'), ('currency', '币种'), ('unit', '原单位')):
        if not left.get(dimension) or not right.get(dimension) or left[dimension] != right[dimension]:
            raise ToolError('incomparable_facts', '差额输入的' + label + '不一致或未知，不能比较')
    scopes = [record.get('source_bound_scope') for record in (left, right)]
    if any(scope not in {'consolidated', 'parent'} for scope in scopes) or scopes[0] != scopes[1]:
        raise ToolError('incomparable_facts', '差额输入的合并/母公司范围不一致或未由原文明确绑定')
    shape = _period_shape(left)
    if shape != _period_shape(right):
        raise ToolError('incomparable_facts', '差额输入不是对应起止区间的同类期间，不能混用全年、季度、累计或时点值')
    generated = {'expression': 'minuend - subtrahend', 'inputs': refs,
                 'display_precision': precision, 'rounding': 'ROUND_HALF_UP'}
    if 'output_unit' in args:
        generated['output_unit'] = args['output_unit']
    # Use the existing fact replay, Decimal evaluator, cancellation/deadline
    # guard and persistence. This is one tool call and one calculation record.
    result = _tool_calculate(ctx, generated)
    result['operation_contract'] = {
        'version': 'financial-difference-v1', 'operation': 'difference', 'expression_generated_by': 'backend',
        'minuend': {**refs['minuend'], 'period_start': left['period_start'], 'period_end': left['period_end']},
        'subtrahend': {**refs['subtrahend'], 'period_start': right['period_start'], 'period_end': right['period_end']},
        'entity': left['entity'], 'metric': left['metric'], 'currency': left['currency'],
        'input_unit': left['unit'], 'accounting_scope': scopes[0],
        'period_comparison': 'same_calendar_interval', 'period_kind': shape[0],
        'note': '仅证明指定顺序、绑定维度与一次单位转换；不解释经营原因，也不自动证明其他会计政策或重述口径一致。'}
    return result
