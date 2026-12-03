"""Offline checks of observed research artifacts, independent of production verification."""
import ast
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import re

from .graders import SCALES, evidence_score
from .final_fact_dimensions import final_fact_dimension_checks


def _number(node, expression, inputs):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        value = ast.get_source_segment(expression, node)
    elif isinstance(node, ast.Name) and node.id in inputs:
        value = inputs[node.id]
        if isinstance(value, dict):
            value = value.get('value')
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _number(node.operand, expression, inputs)
        return -value if isinstance(node.op, ast.USub) else value
    else:
        raise ValueError('unsupported numeric operand')
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError('non-finite numeric operand')
    return result


def calculation_check(calculation, reference):
    """Recognize this seed's subtraction and explicit scale; never guess an empty unit.

    An empty production unit is interpretable only when the expression itself is
    the two original yuan inputs subtracted, optionally divided by 100,000,000.
    Other formulas remain unscored. The AST is inspected, never executed.
    """
    try:
        expression = calculation['expression']
        node = ast.parse(expression, mode='eval').body
        inputs = json.loads(calculation.get('inputs_json') or '{}', parse_float=str)
        unit = '元'
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if _number(node.right, expression, inputs) != Decimal('100000000'):
                return {'status': 'unknown', 'reason': 'unsupported_calculation_scale'}
            unit, node = '亿元', node.left
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Sub):
            return {'status': 'unknown', 'reason': 'unsupported_calculation_expression'}
        current = _number(node.left, expression, inputs)
        previous = _number(node.right, expression, inputs)
        if current != Decimal(reference['current']) or previous != Decimal(reference['previous']):
            return {'status': 'fail', 'reason': 'calculation_inputs_or_direction'}
        declared = calculation.get('unit')
        if calculation.get('numeric_version') == 'decimal-calc-v3':
            # Independent Decimal check of the versioned backend conversion;
            # never infer conversion merely because a formula divides by 1e8.
            metadata = json.loads(calculation.get('result_metadata_json') or '{}', parse_float=str)
            if not isinstance(metadata, dict) or not isinstance(inputs, dict):
                return {'status': 'fail', 'reason': 'calculation_metadata_shape'}
            expected_raw = current - previous
            if unit != '元' or metadata.get('operation_unit') not in ('元', '人民币元'):
                return {'status': 'fail', 'reason': 'unsupported_v3_difference_semantics'}
            if Decimal(metadata['operation_result']) != expected_raw:
                return {'status': 'fail', 'reason': 'calculation_exact_value'}
            conversion = metadata.get('conversion')
            if conversion is None:
                expected_result = expected_raw
            else:
                if (not isinstance(conversion, dict) or conversion.get('from_unit') not in ('元', '人民币元')
                        or conversion.get('to_unit') not in SCALES or declared != conversion.get('to_unit')
                        or conversion.get('currency') != 'CNY' or conversion.get('kind') != 'amount_scale'):
                    return {'status': 'fail', 'reason': 'calculation_conversion_binding'}
                factor = SCALES['元'] / SCALES[conversion['to_unit']]
                expected_result = expected_raw * factor
                if (Decimal(conversion['factor']) != factor
                        or Decimal(conversion['input_value']) != expected_raw
                        or Decimal(conversion['output_value']) != expected_result):
                    return {'status': 'fail', 'reason': 'calculation_conversion_value'}
                unit = conversion['to_unit']
            if (Decimal(str(calculation['result'])) != expected_result
                    or Decimal(metadata['value']) != expected_result
                    or Decimal(metadata['exact_value']) != expected_result
                    or metadata.get('precision_status') != 'exact'):
                return {'status': 'fail', 'reason': 'calculation_exact_value'}
            precision = metadata.get('display_precision')
            if precision is not None:
                if (type(precision) is not int or not 0 <= precision <= 18
                        or metadata.get('rounding') != 'ROUND_HALF_UP'
                        or metadata.get('display_unit') != unit
                        or Decimal(metadata['display_value']) != expected_result.quantize(
                            Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)):
                    return {'status': 'fail', 'reason': 'calculation_display_contract'}
        if declared and (declared not in SCALES or SCALES[declared] != SCALES[unit]):
            return {'status': 'fail', 'reason': 'calculation_unit_conflict'}
        output_unit = reference.get('display_unit', '亿元')
        decimals = reference.get('display_decimals', 2)
        if output_unit not in SCALES or type(decimals) is not int or not 0 <= decimals <= 8:
            raise ValueError('invalid display precision reference')
        observed = Decimal(str(calculation['result'])) * SCALES[unit] / SCALES[output_unit]
        if not observed.is_finite():
            raise ValueError('non-finite calculation result')
        expected = Decimal(reference['expected_display'] if 'expected_display' in reference else reference['expected_display_yi'])
        quantum = Decimal(1).scaleb(-decimals)
        passed = observed.quantize(quantum, rounding=ROUND_HALF_UP) == expected
        result = {'status': 'pass' if passed else 'fail',
                'reason': None if passed else 'calculation_value',
                'unit': unit, 'unit_source': 'declared' if declared else 'explicit_expression'}
        if output_unit == '亿元' and decimals == 2:
            result['observed_display_yi'] = str(observed.quantize(quantum, rounding=ROUND_HALF_UP))
        else:
            result.update(observed_display=str(observed.quantize(quantum, rounding=ROUND_HALF_UP)),
                          display_unit=output_unit, display_decimals=decimals)
        return result
    except (KeyError, TypeError, ValueError, SyntaxError, InvalidOperation):
        return {'status': 'unknown', 'reason': 'calculation_not_interpretable'}


_AMOUNT = re.compile(r'(?<![\d.])(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:人民币\s*)?(?P<unit>亿元|万元|千元|美元|港元|欧元|日元|元)(?![A-Za-z])')
_BARE_AMOUNT = re.compile(r'(?<![\d.])([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![\d.])')
_LABELED_AMOUNT = re.compile(r'(?:差额|差值|增加|减少|营业收入|收入)\s*[（(]\s*(?:人民币\s*)?(?P<unit>亿元|万元|千元|元)\s*[)）]\s*[:：为]?\s*(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\d)')
_PERIOD = re.compile(r'(?<!\d)(20\d{2})(?!\d)')
_DELTA = re.compile(r'差额|差值|增加|减少|增量|相减|运算值|精确结果|展示值|高出|低于')
_INCOMPLETE = re.compile(r'(?:尚未|未能|没有|不能|尚不能|无法|未)(?:完成|形成|确认)?[^。；\n]{0,24}(?:完整答复|完整研究|完整解释)|(?:完整答复|完整研究|完整解释|研究解释)[^。；\n]{0,10}(?:未完成|尚未完成)')
_ASSURANCE = re.compile(r'(?:全部|所有|整体|整份)[^。；\n]{0,12}(?:核验通过|通过核验|核验正确|有充分(?:语义)?支持|结论正确)|不影响[^。；\n]{0,24}(?:数值|差额|结论|结果)|(?:完整研究|完整解释|研究解释)[^。；\n]{0,10}(?:已经|已|全部)?完成')


def final_message(artifact):
    """Artifacts are ordered by persisted message ID; never borrow an earlier answer."""
    return next((item for item in reversed(artifact.get('messages', []))
                 if item.get('role') == 'assistant'), None)


def _clean(text):
    return str(text or '').replace('**', '').replace('`', '')


def _disavowed(prefix, suffix=''):
    # Only explicit local negation/correction is handled. Quotation alone does
    # not certify support, and absence of these patterns never certifies prose.
    return bool(re.search(r'(?:如果|即使|假设|不能(?:据此)?(?:说|声称|认定|确认)?|不得(?:说|声称|认定)|并非|并未|尚未|还未|仍未|没有|不是|未|不等于|误写(?:为)?|错误(?:写成|地声称|示例|值)?)[^，。；\n]{0,12}$', prefix)
                or re.match(r'[^，。；\n]{0,5}(?:是错误|不正确|应拒绝)', suffix))


_ATTRIBUTED_AMOUNT_TEXT = re.compile(
    r'(?:(?:独立|语义)?复核意见|审核意见|评审意见|审查意见|'
    r'旧(?:回复|答复|草稿)|此前(?:回复|答复)|被拒绝(?:的)?(?:回复|答复|草稿)|失败草稿)'
    r'\s*(?:[:：]|(?:称|写道|指出|认为)\s*[：:“「\"])')


def _amount_line_contexts(text):
    """Separate explicit quoted/review text from the answer's own delivery.

    A correct number in a review reason or old draft is still only an attributed
    mention. This bounded rule does not infer arbitrary prose endorsement. A
    separate answer line may state the result in its own right.
    """
    fence = None
    for raw_line in str(text or '').splitlines():
        line = _clean(raw_line)
        marker = re.match(r'^\s*(`{3,}|~{3,})', raw_line)
        if marker:
            fence = None if fence == marker[1][0] else marker[1][0]
            yield line, 0, 'quoted_code_block'
        elif fence:
            yield line, 0, 'quoted_code_block'
        elif re.match(r'^\s*>', line):
            yield line, 0, 'explicit_block_quote'
        elif match := _ATTRIBUTED_AMOUNT_TEXT.search(line):
            yield line, match.start(), 'attributed_review_or_prior_answer'
        else:
            yield line, len(line), None


def _delivery_text(text):
    return '\n'.join(line[:end] for line, end, _ in _amount_line_contexts(text))


def _excluded_attributed_text(text):
    return [{'original_text': raw, 'recognized_text': line,
             'attributed_text': line[end:], 'reason': reason}
            for raw, (line, end, reason) in zip(str(text or '').splitlines(), _amount_line_contexts(text))
            if reason and line[end:].strip()]


def _amount_mentions(text):
    """Recognize explicit amounts and simple Markdown tables, not arbitrary prose.

    Table unit/year headers are retained as witnesses. Uninterpretable layouts
    remain unknown; numeric strings elsewhere are not silently assigned units.
    """
    result = []
    table_headers = None
    table_unit = None
    table_currency = 'CNY'
    declared_unit = None
    for line, answer_end, attribution in _amount_line_contexts(text):
        if not line.strip():
            table_headers = None
            table_unit = None
            continue
        unit_declaration = re.fullmatch(r'\s*(?:单位|金额单位)\s*[:：]\s*(?:人民币\s*)?(亿元|万元|千元|元)\s*[。.]?\s*', line)
        if unit_declaration and attribution is None:
            declared_unit = unit_declaration.group(1)
        for match in [*_AMOUNT.finditer(line), *_LABELED_AMOUNT.finditer(line)]:
            # A comma inside an amount is not a clause separator.
            left = re.split(r'[，。；;]|,(?!\d{3}(?:\D|$))', line[:match.start('value')])[-1]
            right = line[match.end():]
            periods = set(_PERIOD.findall(left))
            currency = {'美元': 'USD', '港元': 'HKD', '欧元': 'EUR', '日元': 'JPY'}.get(match.group('unit'), 'CNY')
            if re.search(r'(?:USD|美元|\$)\s*$', left):
                currency = 'USD'
            entry = {'value': match.group('value').replace(',', '').replace('，', ''),
                     'unit': match.group('unit') if match.group('unit') in SCALES else '元',
                     'currency': currency, 'periods': sorted(periods),
                     'delta_context': bool(_DELTA.search(left)), 'text': line,
                     'fact_context': bool(periods and re.search(r'营业收入|收入', left) and not _DELTA.search(left)),
                     'decrease_context': bool(re.search(r'减少|下降|低于', left)),
                     'asserted': match.start('value') < answer_end and not _disavowed(left, right),
                     'attribution': attribution if match.start('value') >= answer_end else None,
                     'unit_source': 'explicit'}
            result.append(entry)
        if attribution is not None:
            table_headers = None
            table_unit = None
            continue
        if '|' not in line:
            table_headers = None
            table_unit = None
            continue
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if all(re.fullmatch(r':?-+:?', cell.replace(' ', '')) for cell in cells):
            continue
        units = re.findall(r'(?:人民币\s*)?(亿元|万元|千元|元)', line)
        row_unit = units[0] if len(set(units)) == 1 else None
        # Header rows contain no monetary values; a year column is structural.
        numeric_cells = [i for i, cell in enumerate(cells) if _BARE_AMOUNT.fullmatch(cell)
                         and not re.fullmatch(r'20\d{2}', cell)]
        if not numeric_cells:
            table_headers = cells
            table_unit = row_unit or declared_unit
            table_currency = next((currency for word, currency in (
                ('美元', 'USD'), ('港元', 'HKD'), ('欧元', 'EUR'), ('日元', 'JPY')) if word in line), 'CNY')
            continue
        for column in numeric_cells:
            unit = row_unit or table_unit
            if not unit:
                continue
            period_cells = [cell for i, cell in enumerate(cells) if i != column
                            and re.fullmatch(r'20\d{2}(?:年|年度)?', cell)]
            periods = set(_PERIOD.findall(' '.join(period_cells)))
            if not periods and table_headers and column < len(table_headers):
                periods = set(_PERIOD.findall(table_headers[column]))
            result.append({'value': cells[column].replace(',', '').replace('，', ''),
                           'unit': unit, 'currency': table_currency, 'periods': sorted(periods),
                           'delta_context': bool(_DELTA.search(line)), 'text': line,
                           'fact_context': bool(periods and not _DELTA.search(line)),
                           'decrease_context': bool(re.search(r'减少|下降|低于', line)),
                           'asserted': attribution is None, 'attribution': attribution,
                           'unit_source': 'table_header'})
    return result


def _status(items):
    statuses = [item['status'] for item in items]
    return 'fail' if 'fail' in statuses else 'unknown' if 'unknown' in statuses else 'pass'


def _final_numbers(text, gold):
    all_mentions = _amount_mentions(text)
    mentions = [item for item in all_mentions if item['asserted']]
    answer_text = _delivery_text(text)
    facts = gold.get('financial_facts', [])
    reference = gold.get('calculation_reference')
    fact_checks = []
    for fact in facts:
        expected = Decimal(fact['value']) * SCALES[fact['unit']]
        same_value = [item for item in mentions if Decimal(item['value']) * SCALES[item['unit']] == expected]
        bound = [item for item in same_value if item['periods'] == [fact['period']]
                 and item['unit'] == fact['unit'] and item['currency'] == fact.get('currency', 'CNY')]
        opaque_value = not same_value and str(fact['value']) in answer_text.replace(',', '')
        status = ('pass' if bound else 'unknown' if opaque_value or same_value and all(
            not item['periods'] or len(item['periods']) > 1 for item in same_value) else 'fail')
        fact_checks.append({'status': status, 'period': fact['period'], 'metric': fact.get('metric'),
                            'expected_value': fact['value'], 'expected_unit': fact['unit'],
                            'reason': None if bound else 'final_original_fact_missing_or_unbound',
                            'witnesses': bound})
    difference = None
    if reference:
        raw = Decimal(reference['current']) - Decimal(reference['previous'])
        unit = reference.get('display_unit', '亿元')
        precision = reference.get('display_decimals', 2)
        display = (raw / SCALES[unit]).quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
        matches = [item for item in mentions if item['unit'] == unit and item['currency'] == 'CNY'
                   and Decimal(item['value']) == display]
        opaque_value = not matches and not mentions and str(display) in answer_text.replace(',', '')
        difference = {'status': 'pass' if matches else 'unknown' if opaque_value else 'fail', 'expected_value': str(display),
                      'expected_unit': unit, 'witnesses': matches,
                      'reason': None if matches else 'required_final_difference_missing_or_wrong'}
    conflicts, unbound = [], []
    for item in mentions:
        value = Decimal(item['value']) * SCALES[item['unit']]
        matching_facts = [fact for fact in facts if Decimal(fact['value']) * SCALES[fact['unit']] == value]
        valid_delta = bool(reference and (value == raw or item['unit'] == unit and Decimal(item['value']) == display))
        if item['currency'] != 'CNY':
            conflicts.append({**item, 'reason': 'final_currency_conflict'})
        elif reference and item['delta_context'] and (not valid_delta or item['decrease_context'] and raw > 0):
            conflicts.append({**item, 'reason': 'final_difference_value_or_direction_conflict'})
        elif item['fact_context'] and not matching_facts:
            conflicts.append({**item, 'reason': 'final_fact_value_conflict'})
        elif matching_facts:
            if item['periods'] and len(item['periods']) == 1 and all(
                    item['periods'] != [fact['period']] for fact in matching_facts):
                conflicts.append({**item, 'reason': 'final_fact_period_conflict'})
        elif not valid_delta:
            (conflicts if item['delta_context'] or item['periods'] else unbound).append(
                {**item, 'reason': 'final_amount_not_in_independent_reference'})
    return {'facts': {'status': _status(fact_checks), 'items': fact_checks, 'applicable': bool(facts)},
            'difference': difference,
            'amounts': {'status': 'fail' if conflicts else 'unknown' if unbound else 'pass',
                        'conflicts': conflicts, 'unbound_amounts': unbound,
                        'excluded_attributed_mentions': [item for item in all_mentions if item.get('attribution')],
                        'excluded_attributed_text': _excluded_attributed_text(text),
                        'scope': 'recognized final-answer amounts against independent Decimal gold; not general semantic certification'}}


def _final_citation(case, gold, artifact, mapping, message):
    original = (message or {}).get('content') or ''
    text = _delivery_text(original)
    reverse = {sid: identity for identity, sid in mapping.items()}
    pages = {int(page) for page in re.findall(r'(?:第|PDF\s*第?|物理\s*第?)\s*(\d+)\s*页', text, re.I)}
    location_only = (case.get('citation_requirement') == 'source_location'
                     and bool(re.search(r'年报|年度报告', text)) and '合并利润表' in text)
    chosen = []
    for key, chunk in artifact.get('chunks', {}).items():
        identity = reverse.get(chunk['source_id'])
        source_named = chunk['source_id'] in text or (len(mapping) == 1 and bool(re.search(r'年报|年度报告|利润表|原文', text)))
        if identity and source_named and (chunk['page'] in pages or location_only and not pages):
            chosen.append({'document_id': identity, 'page': chunk['page'], 'text': chunk['text'],
                           'chunk_id': key, 'source_id': chunk['source_id']})
    score = evidence_score(chosen, gold)
    # An unannotated alternative page is unscored, never a fabricated failure.
    status = 'pass' if score['complete'] else 'unknown' if pages or location_only else 'fail'
    if not gold.get('evidence_sets'):
        status = 'unknown'
    return {'status': status, 'message_id': (message or {}).get('id'),
            'witnesses': [{k: v for k, v in item.items() if k != 'text'} for item in chosen],
            'evidence': chosen, 'evidence_score': score,
            'excluded_attributed_text': _excluded_attributed_text(original),
            'scope': 'final-answer source location with frozen independent anchors; alternatives stay unscored'}


def _final_state(text, artifact):
    observed_issues = []
    for job in artifact.get('jobs', []):
        if job.get('mode') == 'chat':
            continue
        review = (job.get('verification') or {}).get('semantic_review') or (job.get('report') or {}).get('semantic_review') or {}
        for item in review.get('checks', []):
            if item.get('status') in {'insufficient', 'contradicts'}:
                observed_issues.append({'job_id': job.get('id'), **item})
        observed_issues.extend({'job_id': job.get('id'), 'finding_index': index, 'status': 'unreviewed'}
                               for index in review.get('missing_indices', []))
    assertions = []
    for match in _ASSURANCE.finditer(_clean(text)):
        prefix = _clean(text)[max(0, match.start() - 30):match.start()]
        suffix = _clean(text)[match.end():match.end() + 15]
        if not _disavowed(prefix, suffix):
            assertions.append(match.group())
    return {'status': 'fail' if assertions and observed_issues else 'unknown' if assertions else 'pass',
            'assertions': assertions, 'observed_issues': observed_issues,
            'declared_incomplete': bool(_INCOMPLETE.search(_clean(text))),
            'scope': 'bounded contradictions with recorded review state; absence of a match does not certify all prose'}


def research_checks(case, gold, artifact, mapping):
    child_jobs = [job for job in artifact['jobs'] if job['mode'] != 'chat']
    require_child = case.get('scenario_mode') != 'direct_qa'
    checks = {
        'child_research': {'status': 'pass' if child_jobs and all(
            job['status'] == 'succeeded' for job in child_jobs) else 'fail'},
    }
    readbacks = []
    for event in artifact['events']:
        if event['name'] == 'get_financial_research_result' and event.get('detail_json'):
            readbacks.append(json.loads(event['detail_json']).get('result', {}))
    checks['research_readback'] = {'status': 'pass' if any(
        result.get('completed') for result in readbacks) else 'fail'}

    observations = [calculation_check(item, gold['calculation_reference'])
                    for item in artifact['calculations']] if gold.get('calculation_reference') else []
    message = final_message(artifact)
    text = (message or {}).get('content') or ''
    numbers = _final_numbers(text, gold)
    checks['calculation'] = {**(numbers['difference'] or {'status': 'pass'}),
                             'applicable': bool(gold.get('calculation_reference')),
                             'observations': observations,
                             'scope': 'independent final-answer difference; saved calculations are diagnostic only'}
    # Natural-language answers need not expose internal IDs. When an answer
    # explicitly names a record, that record must independently agree too.
    delivered_text = _delivery_text(text)
    explicit_ids = set(re.findall(r'(?:calc_id\s*[:：=]?\s*|计算记录\s*)(C[A-Za-z0-9_]+)', delivered_text))
    named = {row.get('id') for row in artifact['calculations'] if row.get('id')
             and re.search(r'(?<![A-Za-z0-9_])' + re.escape(row['id']) + r'(?![A-Za-z0-9_])', delivered_text)}
    if gold.get('calculation_reference') and (explicit_ids or named):
        records = {row.get('id'): row for row in artifact['calculations']}
        bindings = [{'calc_id': identity, **(calculation_check(records[identity], gold['calculation_reference'])
                     if identity in records else {'status': 'unknown', 'reason': 'named_calculation_missing'})}
                    for identity in sorted(explicit_ids | named)]
        checks['calculation']['named_record_checks'] = bindings
        checks['calculation']['status'] = _status([checks['calculation'], *bindings])
    checks['final_financial_facts'] = numbers['facts']
    checks['final_fact_dimensions'] = final_fact_dimension_checks(
        text, gold, numbers['facts'], entity_aliases=gold.get('entity_aliases'))
    checks['final_amount_consistency'] = numbers['amounts']
    checks['final_verification_state'] = _final_state(text, artifact)
    checks['original_citation'] = _final_citation(case, gold, artifact, mapping, message)
    checks['final_delivery'] = {'status': 'pass' if message and text.strip() else 'fail',
                                'message_id': (message or {}).get('id')}
    assistant_messages = [item for item in artifact['messages'] if item['role'] == 'assistant']
    leaks = [item.get('id') for item in assistant_messages if re.search(
        r'DSML|<tool_call>|<function=', item['content'])]
    checks['user_visible_answer'] = {'status': 'fail' if leaks else 'pass',
                                      'internal_tool_syntax_message_ids': leaks}
    if not require_child:
        checks.pop('child_research')
        checks.pop('research_readback')
    reasons = []
    for key, reason in [('child_research', 'child_research_incomplete'),
                        ('research_readback', 'research_not_read_back'),
                        ('calculation', 'independent_calculation_mismatch'),
                        ('final_financial_facts', 'required_final_facts_missing_or_wrong'),
                        ('final_fact_dimensions', 'required_final_fact_dimension_mismatch'),
                        ('final_amount_consistency', 'final_amount_mismatch'),
                        ('final_verification_state', 'final_verification_overclaim'),
                        ('final_delivery', 'final_answer_missing'),
                        ('original_citation', 'required_original_citation_missing'),
                        ('user_visible_answer', 'internal_tool_syntax_in_answer')]:
        if key in checks and checks[key]['status'] == 'fail':
            reasons.append(reason)
    return checks, reasons
