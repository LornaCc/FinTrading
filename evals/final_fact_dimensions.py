"""Bounded final-answer dimension checks independent of production verification.

Numeric witnesses must already pass the independent amount/period/unit check.
Only their final-answer clauses and adjacent, explicit headers supply dimensions.
This is not an unrestricted financial-language parser: unfamiliar layouts and
missing dimensions stay unknown. No report, source, or historical answer enters
this API. Entity aliases require an explicit provenance record from the caller.
"""
from decimal import Decimal, InvalidOperation
import re


_NUMBER = re.compile(r'(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.])')
_SEPARATOR = re.compile(r'[，。；;]|,(?!\d{3}(?:\D|$))')
_NEGATED = re.compile(r'(?:而非|并非|不是|不等于|不属于|非|未|没有|不含|不包含|不采用|不使用|不得当作|不能等同)[^，。；:：\n]{0,5}$')
_LEGAL_ENTITY = re.compile(r'[A-Za-z\u4e00-\u9fff]{2,60}?(?:股份有限公司|有限责任公司|有限公司|集团公司)')
_SCOPE_TERMS = {'合并': ('合并利润表', '合并报表', '合并口径', '合并'),
                '公司': ('母公司利润表', '公司利润表', '母公司报表', '公司口径', '母公司')}
_METRICS = ('营业总收入', '营业收入', '归属于上市公司股东的净利润', '归母净利润', '净利润',
            '利润总额', '营业利润', '资产总额', '总资产', '经营活动产生的现金流量净额')
_DIMENSION_HEADERS = {'entity': {'公司', '公司名称', '实体', '主体', '企业', '企业名称'},
                      'scope': {'口径', '报表口径'}, 'metric': {'指标', '项目', '科目'}}


def _clean(text):
    return text.replace('**', '').replace('`', '')


def _aggregate(statuses):
    return 'fail' if 'fail' in statuses else 'unknown' if not statuses or 'unknown' in statuses else 'pass'


def _amount_positions(line, value):
    try:
        expected = Decimal(value)
        return [match for match in _NUMBER.finditer(line)
                if Decimal(match.group().replace(',', '')) == expected]
    except (InvalidOperation, TypeError):
        return []


def _has_monetary_number(line):
    return any(len(match.group().replace(',', '').split('.')[0]) > 4 or '.' in match.group()
               for match in _NUMBER.finditer(line))


def _context(lines, line_index, amount):
    """Keep comma clauses local; only explicit headings have inherited scope."""
    line = lines[line_index]
    separators = list(_SEPARATOR.finditer(line))
    start = max([m.end() for m in separators if m.end() <= amount.start()] or [0])
    end = min([m.start() for m in separators if m.start() >= amount.end()] or [len(line)])
    local = line[start:end]
    headers, explicit_fields = [], set()
    colon = re.search(r'[:：]', line)
    if colon and colon.start() < amount.start() and not _has_monetary_number(line[:colon.start()]):
        headers.append(line[:colon.start()])
        local = line[max(start, colon.end()):end]
    if '|' in line:
        cells = line.strip().strip('|').split('|')
        column = line[:amount.start()].count('|') - int(line.lstrip().startswith('|'))
        local = cells[column] if 0 <= column < len(cells) else ''
        # Only explicitly labeled row metadata can govern another column.
        # Adjacent metric/value cells may contain text such as "not disclosed".
        metadata_columns = set()
        prior = line_index - 1
        while prior >= 0 and '|' in lines[prior]:
            if not _has_monetary_number(lines[prior]):
                header_cells = lines[prior].strip().strip('|').split('|')
                if 0 <= column < len(header_cells):
                    headers.append(header_cells[column])
                for i, label in enumerate(header_cells):
                    if i < len(cells) and cells[i].strip():
                        declared_fields = {field for field, labels in _DIMENSION_HEADERS.items()
                                           if label.strip() in labels}
                        explicit_fields.update(declared_fields)
                        if declared_fields:
                            metadata_columns.add(i)
            prior -= 1
        local = ' '.join(cell for i, cell in enumerate(cells) if i == column or i in metadata_columns)
        if prior >= 0 and lines[prior].strip() and not _has_monetary_number(lines[prior]):
            headers.append(lines[prior])
            if re.fullmatch(r'\s*(?:单位|金额单位)\s*[:：].+', lines[prior]) and prior > 0:
                title = lines[prior - 1]
                if title.strip() and not _has_monetary_number(title):
                    headers.append(title)
    elif line_index > 0:
        prior = line_index - 1
        while prior >= 0 and lines[prior].strip():
            previous = lines[prior]
            if previous.strip().endswith(('：', ':')) and not _has_monetary_number(previous):
                headers.append(previous)
                break
            if not _has_monetary_number(previous):
                break
            prior -= 1
    return local, headers, explicit_fields


def _positive_terms(text, terms, *, metric=False, scope=False):
    """Longest recognized metric wins; a negated alternative is not an assertion."""
    matches, occupied = [], []
    for canonical, term, source in sorted(terms, key=lambda item: len(item[1]), reverse=True):
        for match in re.finditer(re.escape(term), text):
            if any(match.start() < end and match.end() > start for start, end in occupied):
                continue
            occupied.append(match.span())
            prefix, suffix = text[:match.start()], text[match.end():]
            boundary = (not metric or (
                (not prefix or bool(re.search(r'[\s|：:，,。；;（(]$|(?:年度|年|合并|母公司|其中)$', prefix)))
                and (not suffix or bool(re.match(
                    r'[\s|：:，,。；;）)（(\d]|(?:为|是|人民币)|原值(?=$|[\s|：:，,。；;）)（(\d]|为|是)', suffix)))))
            if scope:
                # Bare 合并 in 合并前/未合并子公司 is not a statement scope.
                boundary = not suffix or bool(re.match(r'[\s|/：:，,。；;）)（(\d]|第|列示|中', suffix)) or any(
                    suffix.startswith(name) for name in _METRICS)
            if boundary and not _NEGATED.search(prefix):
                matches.append({'value': canonical, 'text': term, 'source': source})
    return matches


def _entity_boundary(text, start, end):
    before, after = text[:start], text[end:]
    left = not before or bool(re.search(r'[\s|#：:，,。；;（(]$', before)) or before.endswith(('根据', '来自', '主体为'))
    right = not after or bool(re.match(r'[\s|：:，,。；;）)\d]|(?:年度报告|年报|合并|母公司|公司利润表|公司报表|公司口径)', after))
    right = right or any(after.startswith(metric) and (not after[len(metric):] or bool(
        re.match(r'[\s|：:，,。；;）)（(\d]|为|是|人民币', after[len(metric):]))) for metric in _METRICS)
    return left and right


def _entities(text, entity, aliases):
    terms = [(entity, entity, 'independent_gold.financial_facts.entity')]
    for canonical, records in aliases.items():
        for record in records:
            alias, source = record.get('alias'), record.get('source')
            if not isinstance(alias, str) or not alias.strip() or not isinstance(source, str) or not source.strip():
                raise ValueError('each entity alias requires nonempty alias and source')
            terms.append((canonical, alias, source))
    found = []
    for canonical, term, source in terms:
        for match in re.finditer(re.escape(term), text):
            if _entity_boundary(text, *match.span()) and not _NEGATED.search(text[:match.start()]):
                found.append({'value': canonical, 'text': term, 'source': source})
    for match in _LEGAL_ENTITY.finditer(text):
        candidate = match.group()
        start = match.start()
        for introduction in ('根据', '来自', '主体为'):
            if candidate.startswith(introduction):
                candidate = candidate[len(introduction):]
                start += len(introduction)
                break
        if _entity_boundary(text, start, match.end()) and not _NEGATED.search(text[:start]):
            if candidate not in {item['text'] for item in found}:
                found.append({'value': candidate, 'text': candidate, 'source': 'explicit_legal_entity_in_final_answer'})
    return found


def _dimension(text, headers, field, expected, aliases, *, explicit=False):
    canonical_expected = '公司' if field == 'scope' and expected == '母公司' else expected
    if field == 'scope' and canonical_expected not in _SCOPE_TERMS:
        return {'status': 'unknown', 'expected': expected, 'witnesses': [],
                'reason': 'independent_scope_not_supported_by_bounded_parser'}
    if field == 'entity':
        recognize = lambda content: _entities(content, expected, aliases)
    else:
        catalog = (_SCOPE_TERMS if field == 'scope' else {metric: (metric,) for metric in (*_METRICS, expected)})
        terms = [(canonical, term, 'explicit_final_answer_term')
                 for canonical, forms in catalog.items() for term in forms]
        recognize = lambda content: _positive_terms(content, terms, metric=field == 'metric', scope=field == 'scope')
    witnesses = recognize(text)
    origin = 'local_clause'
    if not witnesses and not explicit:
        witnesses = [item for header in headers for item in recognize(header)]
        origin = 'explicit_header'
    values = {item['value'] for item in witnesses}
    status = ('pass' if values == {canonical_expected} else 'fail' if values and canonical_expected not in values else 'unknown')
    return {'status': status, 'expected': expected, 'witnesses': witnesses, 'origin': origin,
            'reason': None if status == 'pass' else 'explicit_dimension_conflict' if status == 'fail'
                      else 'dimension_ambiguous' if values else 'dimension_missing_or_unrecognized'}


def final_fact_dimension_checks(final_text, gold, numeric_fact_checks, *, entity_aliases=None):
    """Check entity/metric/scope for every final numeric witness, without repair.

    ``numeric_fact_checks`` is the existing final-financial-facts result, not a
    production fact registry. A nonpassing or unlocatable numeric witness cannot
    establish dimensions. All recognized duplicates are checked so one correct
    mention cannot rescue an explicit contradiction elsewhere in the answer.
    """
    lines = _clean(final_text).splitlines()
    aliases = entity_aliases or {}
    if not gold.get('financial_facts'):
        return {'status': 'pass', 'items': [], 'applicable': False}
    checks = []
    for fact, numeric in zip(gold.get('financial_facts', []), numeric_fact_checks.get('items', [])):
        missing = [field for field in ('entity', 'metric', 'scope')
                   if not isinstance(fact.get(field), str) or not fact[field].strip()]
        identity = {field: fact.get(field) for field in ('period', 'entity', 'metric', 'scope')}
        if missing:
            checks.append({**identity, 'status': 'unknown', 'contexts': [],
                           'reason': 'independent_gold_dimension_missing', 'missing_dimensions': missing})
            continue
        contexts = []
        if numeric.get('status') == 'pass':
            for witness in numeric.get('witnesses', []):
                for index, line in enumerate(lines):
                    if line != witness.get('text'):
                        continue
                    for amount in _amount_positions(line, witness.get('value')):
                        local, headers, explicit = _context(lines, index, amount)
                        fields = {field: _dimension(local, headers, field, fact[field], aliases,
                                                    explicit=field in explicit)
                                  for field in ('entity', 'metric', 'scope')}
                        contexts.append({'line': index + 1, 'local_text': local, 'headers': headers,
                                         'dimensions': fields, 'status': _aggregate(
                                             [item['status'] for item in fields.values()])})
        checks.append({**identity, 'status': _aggregate([item['status'] for item in contexts]),
                       'contexts': contexts})
    if len(checks) != len(gold.get('financial_facts', [])):
        return {'status': 'unknown', 'items': checks, 'reason': 'numeric_fact_coverage_incomplete'}
    return {'status': _aggregate([item['status'] for item in checks]), 'items': checks,
            'scope': 'Final-answer local clauses and explicit adjacent headers only; missing dimensions stay unknown.'}
