"""确定性文档财务事实：位置、原始数字、单位和维度绑定；不推断含糊表格。"""
import hashlib
import json
import math
import re
import time
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from .db import db_conn, utcnow_iso
from .ingestion.pdf_continuations import cell_uses_column, header_provenance, resolve_continuation
from .research_store import get_job_scope

_MINUS_TRANSLATION = str.maketrans({char: '-' for char in '−﹣－–—'})
_NUMBER = re.compile(r'(?<![\d.,])[-+−﹣－–—]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+−﹣－–—]?\d+)?(?![\d.,])')
_UNIT = re.compile(r'人民币亿元|人民币万元|人民币元|亿元|万元|千元|美元|USD|CNY|RMB|元|%|％', re.I)
_ALIASES = {'人民币元': '元', 'CNY': '元', 'RMB': '元', '人民币万元': '万元',
            '人民币亿元': '亿元', '美元': 'USD', '％': '%'}
_METRICS = (r'营业总收入|营业收入|营收|收入', r'归属于(?:母公司|上市公司)股东的净利润|归母净利润|净利润|净利|利润',
            r'总资产|净资产', r'负债', r'现金流', r'营业总成本|营业成本|成本|费用')
_METRIC_NAMES = re.compile(r'营业总收入|营业收入|营业总成本|营业成本|归属于(?:母公司|上市公司)股东的净利润|归母净利润|净利润|总资产|净资产|现金流|营收|收入|净利|利润|负债|成本|费用')
_METRIC_ALIASES = {'营收': '营业收入', '收入': '营业收入', '净利': '净利润'}
_FINANCIAL_ROW_PREFIX = re.compile(
    r'^\s*(?:(?:\d{1,3}[.．、](?!\d)|[一二三四五六七八九十百]+[、.．]|'
    r'[（(](?:\d{1,3}|[一二三四五六七八九十百]+)[）)])\s*|(?:其中|加|减)\s*[:：]\s*)')

# This describes the API serialization, including records read from the existing
# value_text SQL column. It does not migrate or silently re-grade historical rows.
NUMBER_VERSION = 'decimal-string-v1'
SERIALIZATION_VERSION = 'financial-fact-v2'


def init_financial_facts(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS financial_facts(
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
        source_id TEXT NOT NULL, chunk_id INTEGER NOT NULL,
        entity TEXT NOT NULL, metric TEXT NOT NULL, period_start TEXT, period_end TEXT,
        value_text TEXT NOT NULL, unit TEXT NOT NULL, currency TEXT,
        raw_number TEXT NOT NULL, excerpt TEXT NOT NULL, page INTEGER,
        status TEXT NOT NULL, reason TEXT NOT NULL, provenance_json TEXT NOT NULL,
        created_at TEXT NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_financial_facts_job ON financial_facts(job_id)')


def decimal_number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        text = str(value).strip().replace(',', '').translate(_MINUS_TRANSLATION)
        if len(text) >= 3 and (text[0], text[-1]) in {('(', ')'), ('（', '）')}:
            text = '-' + text[1:-1].lstrip('+')
        number = Decimal(text)
        # Decimal is the authority. A finite decimal need not fit in a binary
        # float, and converting here would discard valid original precision.
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def normalize_unit(unit):
    return _ALIASES.get(unit, unit)


def _norm(text):
    return re.sub(r'\s+', '', text or '').casefold()


def _literal_value(match, text):
    value = decimal_number(match.group())
    before, after = text[:match.start()].rstrip(), text[match.end():].lstrip()
    if before.endswith(('(', '（')) and after.startswith((')', '）')):
        # Unary +/- and abs(Decimal) apply the current Decimal context. These
        # copy operations preserve every original digit even above 28 digits.
        return value.copy_abs().copy_negate() if value is not None else None
    return value


def _strip_financial_row_prefixes(text):
    """Remove only punctuated row markers, never bare words in an issuer name."""
    while match := _FINANCIAL_ROW_PREFIX.match(text):
        text = text[match.end():]
    return text


def _entity_label(text, metric):
    """Return an explicit subject before the metric; do not guess an issuer from a whole report."""
    text = _strip_financial_row_prefixes(text)
    positions = [match.start() for pattern in (*_METRICS, re.escape(metric))
                 for match in re.finditer(pattern, text)]
    prefix = text[:min(positions)] if positions else text
    prefix = re.sub(r'(?:19|20)\d{2}(?:年(?:度)?)?|\d{1,2}月|第?[一二三四1-4]季度|上半年|下半年|半年度', '', prefix)
    prefix = re.sub(r'本公司|本集团|公司|集团|指标|项目|年度|当期|本期|上期|合并|母公司|单位|币种|人民币|CNY|RMB|USD', '', prefix, flags=re.I)
    return re.sub(r'[\s\W\d_]+', '', prefix)


def _entity_matches(entity, selected_contexts, fallback_contexts, metric):
    # A different row/sentence subject takes precedence over a shared caption/title.
    for context in selected_contexts:
        label = _entity_label(context, metric)
        if label and _norm(entity) not in _norm(context):
            return False
    for context in selected_contexts:
        if _norm(entity) in _norm(context):
            return not _multiple_entities(context, entity)
    # A plain financial row may inherit a single issuer from its heading. A multi-issuer
    # title cannot establish which issuer owns the selected number.
    relevant_titles = [context for context in fallback_contexts if _norm(entity) in _norm(context)]
    return bool(relevant_titles) and not any(_multiple_entities(context, entity) for context in relevant_titles)


def _multiple_entities(context, entity):
    rest = _norm(_strip_financial_row_prefixes(context)).replace(_norm(entity), '')
    return bool(re.search(r'与|以及|和|、|比较|对比|\bvs\.?\b', rest, re.I))


def _metric_name(text):
    matches = list(_METRIC_NAMES.finditer(text))
    if not matches:
        return None
    name = matches[-1].group()
    return '归母净利润' if name.startswith('归属于') else _METRIC_ALIASES.get(name, name)


def _pdf_cell_evidence_problem(metadata, table, actual, related_cells, row, excerpt):
    """Validate the PDF layout contract independently of model-supplied locators.

    Repeated headers are context, while a data cell must be quoted from its own
    serialized row. Callers validate cross-page headers independently.
    """
    page = row['page']
    width, height = metadata.get('page_width'), metadata.get('page_height')
    if type(page) is not int or page < 1 or any(
            isinstance(size, bool) or not isinstance(size, (int, float))
            or not math.isfinite(size) or size <= 0 for size in (width, height)):
        return 'PDF 页码或页面尺寸缺失，无法核对单元格版面位置'
    if metadata.get('coordinate_system') != 'pdf_points_top_left' or table.get('coordinate_system') != 'pdf_points_top_left':
        return 'PDF 坐标系缺失或不受支持'
    if metadata.get('char_offset_basis') != 'page_serialized_text':
        return 'PDF 序列化文本定位依据缺失'
    for item in [table, actual, *related_cells]:
        if type(item.get('page')) is not int or item['page'] != page:
            return 'PDF 单元格或表头页码与引用文本块不一致，不能跨页借用'
        bbox = item.get('bbox')
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4 or any(
                isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) for value in bbox):
            return 'PDF 单元格或表头坐标缺失或无效'
        x0, top, x1, bottom = bbox
        if not (-0.01 <= x0 < x1 <= width + 0.01 and -0.01 <= top < bottom <= height + 0.01):
            return 'PDF 单元格或表头坐标超出页面或不是有效矩形'
    row_texts = table.get('row_texts')
    row_text = row_texts.get(str(actual.get('row'))) if isinstance(row_texts, dict) else None
    if not isinstance(row_text, str) or not row_text.strip() or _norm(row_text) not in _norm(excerpt):
        return 'PDF 摘录未包含所选单元格所在的完整原文行'
    if not actual.get('text') or _norm(actual['text']) not in _norm(row_text):
        return 'PDF 单元格原文与所在行不一致'
    return None


def _annual_period_problem(context, start, end):
    """Do not turn an explicit month range or a balance-sheet date into a year.

    This is a rejection boundary, not a new parser for fiscal or instant periods.
    Ambiguous non-annual periods retain the existing conservative pending result.
    """
    if start[5:] != '01-01' or end[5:] != '12-31':
        return None
    explicit_dates = []
    date_patterns = (
        r'(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})(?:\s*日)?(?!\d)',
        r'(?<!\d)((?:19|20)\d{2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)',
    )
    for pattern in date_patterns:
        for match in re.finditer(pattern, context):
            try:
                explicit_dates.append(date(*(int(part) for part in match.groups())).isoformat())
            except ValueError:
                return '原文含无效明确日期，不能绑定全年期间'
    if explicit_dates and set(explicit_dates) != {start, end}:
        return '原文为明确时点或非全年日期范围，不能绑定全年期间'
    month_ranges = list(re.finditer(
        r'(?:19|20)\d{2}\s*年\s*(\d{1,2})\s*月?\s*[-—–~～至到]\s*(\d{1,2})\s*月', context))
    if any(tuple(int(part) for part in match.groups()) != (1, 12) for match in month_ranges):
        return '原文为明确月份区间，不能绑定全年期间'
    for match in re.finditer(r'(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月', context):
        if not explicit_dates and not any(span.start() <= match.start() < span.end() for span in month_ranges):
            return '原文为明确月份，不能绑定全年期间'
    if re.search(r'(?<![\d.])(?:19|20)\d{2}\s*[-/.]\s*\d{1,2}(?=$|[\s|）)])', context):
        return '原文为明确年月，不能绑定全年期间'
    if re.search(r'(?:19|20)\d{2}\s*年\s*[末初]|(?:19|20)\d{2}\s*(?:年度?)?\s*期[末初]', context) and not explicit_dates:
        return '原文为时点表头，不能绑定全年期间'
    return None


def check_document_number(conn, scope, citation, value, unit):
    """旧citation兼容：只确认原始数字及紧邻单位，不能替代FinancialFact的维度核验。"""
    if not isinstance(citation, dict) or citation.get('format_error'):
        return 'failed', '原文引用格式错误'
    row = conn.execute('SELECT * FROM chunks WHERE id=? AND source_id=?',
                       (citation.get('chunk_id'), citation.get('source_id'))).fetchone()
    if citation.get('source_id') not in scope or row is None:
        return 'failed', '原文位置不属于任务范围'
    excerpt = citation.get('excerpt')
    if not isinstance(excerpt, str) or not excerpt.strip() or _norm(excerpt) not in _norm(row['text']):
        return 'failed', '摘录必须在原文中精确存在'
    if citation.get('page') is not None and citation['page'] != row['page']:
        return 'failed', '页码与真实文本块不符'
    number = decimal_number(value)
    if number is None or not isinstance(unit, str):
        return 'failed', '原文输入数值或单位无效'
    matches = [match for match in _NUMBER.finditer(excerpt) if _literal_value(match, excerpt) == number]
    if len(matches) != 1:
        return ('failed', '输入数字不在摘录中') if not matches else ('pending', '相同数字出现多次，位置不唯一')
    if sum(bool(re.search(pattern, excerpt)) for pattern in _METRICS) > 1:
        return 'pending', '摘录有多个指标，旧citation不能绑定具体指标，请登记FinancialFact'
    match = matches[0]
    nearby = excerpt[match.end():match.end() + 15].lstrip(')）')
    actual_unit = _UNIT.match(nearby.lstrip())
    if actual_unit and normalize_unit(actual_unit.group()) == normalize_unit(unit):
        return 'verified', ''
    return 'pending', '未能将该数字与明确原文单位绑定，请登记带行列表头的FinancialFact'


def _assess(conn, job_id, payload):
    sources, _ = get_job_scope(conn, job_id)
    scope = {source['id']: source for source in sources}
    citation = payload.get('citation')
    value = decimal_number(payload.get('raw_number'))
    if not isinstance(citation, dict) or value is None:
        return 'rejected', 'citation或raw_number无效', None, {}
    row = conn.execute('SELECT * FROM chunks WHERE id=? AND source_id=?',
                       (citation.get('chunk_id'), citation.get('source_id'))).fetchone()
    if citation.get('source_id') not in scope or row is None:
        return 'rejected', '来源不在任务范围或文本块不存在', value, {}
    excerpt = citation.get('excerpt')
    if not isinstance(excerpt, str) or not excerpt.strip() or _norm(excerpt) not in _norm(row['text']):
        return 'rejected', '摘录无法在原文中精确定位', value, {}
    if citation.get('page') is not None and citation['page'] != row['page']:
        return 'rejected', '页码与文本块不一致', value, {}
    if 'value' in payload and decimal_number(payload['value']) != value:
        return 'rejected', '填写数值与原始数字不一致', value, {}
    metadata = json.loads(row['metadata_json'] or '{}') if 'metadata_json' in row.keys() else {}
    provenance = {'text_sha256': hashlib.sha256(row['text'].encode()).hexdigest(),
                  'metadata_sha256': hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                  'page': row['page'],
                  'payload': payload}
    reasons = []
    statement = None
    bound_table = {}
    context, period_context, unit_context, metric_context = excerpt, excerpt, excerpt, excerpt
    selected_entity_contexts = []
    title_contexts = [scope[citation['source_id']].get('name', '')]
    cell = payload.get('cell')
    if cell is not None:
        if not isinstance(cell, dict):
            return 'rejected', 'cell必须是对象', value, provenance
        tables = [table for table in metadata.get('tables', []) if table.get('table_id') == cell.get('table_id')]
        table = tables[0] if len(tables) == 1 else {}
        cells = [item for item in table.get('cells', []) if item.get('cell_id') == cell.get('cell_id')]
        actual = cells[0] if len(cells) == 1 else None
        if actual is None:
            return 'rejected', '指定表格单元格不存在', value, provenance
        if any(key in cell and cell[key] != actual.get(key) for key in ('row', 'column')):
            return 'rejected', '模型行列位置与真实单元格不一致', value, provenance
        bound_table = table
        linked = None
        if metadata.get('format') == 'pdf' and table.get('continuation'):
            linked = resolve_continuation(conn, row, metadata, table)
        if not linked and (table.get('structure_status') != 'parsed' or table.get('warnings')):
            reason = table.get('continuation', {}).get('reason')
            reasons.append('表格结构未知、不完整或有解析警告' + (f'（{reason}）' if reason else ''))
        cell_value = actual.get('value_text', actual.get('text', ''))
        selected = [m for m in _NUMBER.finditer(cell_value) if _literal_value(m, cell_value) == value]
        if len(selected) != 1 or len(list(_NUMBER.finditer(cell_value))) != 1:
            reasons.append('所选单元格数字不唯一或不匹配')
        if not cell_value or _norm(cell_value) not in _norm(excerpt) or not any(
                _literal_value(match, excerpt) == value for match in _NUMBER.finditer(excerpt)):
            return 'rejected', '摘录未包含所选单元格的原始数字和文本', value, provenance
        header_lookup = {item['cell_id']: item for item in table.get('headers', []) if 'cell_id' in item}
        if any(key not in header_lookup for key in actual.get('header_ids', [])):
            reasons.append('所选单元格引用的表头不存在')
        headers = [header_lookup[key].get('text', '') for key in actual.get('header_ids', []) if key in header_lookup]
        period_context = ' '.join(headers)
        left_labels = [item for item in table.get('cells', []) if item.get('row') == actual.get('row')
                       and item.get('column', 0) < actual.get('column', 0)
                       and re.search(r'[A-Za-z\u4e00-\u9fff]', item.get('value_text', item.get('text', '')))
                       and not list(_NUMBER.finditer(item.get('value_text', item.get('text', ''))))]
        nearest_label = max(left_labels, key=lambda item: item['column']) if left_labels else None
        row_label = nearest_label.get('text', '') if nearest_label else ''
        if metadata.get('format') == 'pdf':
            related = [header_lookup[key] for key in actual.get('header_ids', []) if key in header_lookup]
            problem = _pdf_cell_evidence_problem(metadata, table, actual, [*related, *left_labels], row, excerpt)
            if problem:
                reasons.append(problem)
        if linked:
            header_row, bound_table, reference = linked
            statement = reference['statement']
            mapped = reference['column_mapping'].get(str(actual['column']))
            matches = [h for h in bound_table['headers'] if h['column'] == mapped]
            if (len(matches) != 1 or not cell_uses_column(table, actual, actual['column'])
                    or not cell_uses_column(bound_table, matches[0], mapped)
                    or actual.get('warnings') or not left_labels):
                reasons.append('续表所选数值单元格的列映射或行标签不明确')
            else:
                header = matches[0]
                headers = [header['text']]
                period_context = header['text']
                provenance['table_header'] = header_provenance(header_row, bound_table, reference, header)
                if not any(match.group() == payload['raw_number'] for match in _NUMBER.finditer(cell_value)):
                    return 'rejected', '原始数字须逐字取自续表引用行', value, provenance
        selected_entity_contexts = [' '.join(item.get('text', '') for item in left_labels)]
        # Only headers of this cell are eligible, never labels from another row/column.
        column_headers = [header_lookup[key].get('text', '') for key in actual.get('header_ids', [])
                          if key in header_lookup and header_lookup[key].get('row') != actual.get('row')]
        selected_entity_contexts += [header for header in column_headers
                                     if _entity_label(header, payload['metric'])]
        title_contexts.insert(0, str(bound_table.get('caption') or ''))
        first_line = row['text'].splitlines()[0] if row['text'].splitlines() else ''
        title_contexts.append(first_line)
        context = row_label + ' ' + ' '.join(headers)
        metric_context = context
        explicit_unit = actual.get('unit') or bound_table.get('unit')
        unit_status = (bound_table.get('unit_status') if linked and actual.get('unit_status') == 'unknown'
                       else actual.get('unit_status') or bound_table.get('unit_status'))
        if linked and (actual.get('unit_status') == 'conflict' or
                       actual.get('unit') and normalize_unit(actual['unit']) != normalize_unit(bound_table.get('unit'))):
            reasons.append('续表单元格单位与原表表头冲突')
        if unit_status != 'explicit' or not explicit_unit:
            reasons.append('单元格单位未知或冲突')
        elif normalize_unit(explicit_unit) != normalize_unit(payload.get('unit')):
            return 'rejected', '事实单位与真实表格单位不符', value, provenance
        unit_context = actual.get('text', '') + ' ' + str(explicit_unit or '')
        provenance['cell'] = {'table_id': table.get('table_id'), **actual, 'headers': headers}
    else:
        status, why = check_document_number(conn, scope, citation, value, payload.get('unit'))
        if status == 'failed':
            return 'rejected', why, value, provenance
        if status != 'verified':
            reasons.append(why)
        if any(table.get('continuation') for table in metadata.get('tables', [])):
            reasons.append('续表数值须使用实际表格单元格和已确认的列映射')
        # 自由文本含多个年度时不能猜某个数字属于哪个期间。
        if len(set(re.findall(r'(?:19|20)\d{2}(?=年)', period_context))) > 1:
            reasons.append('多个报告期间，缺少可确定的表头绑定')
        selected = [match for match in _NUMBER.finditer(excerpt) if _literal_value(match, excerpt) == value]
        if len(selected) == 1:
            # Locate the selected occurrence in the actual chunk, with sentence boundaries.
            # An excerpt may omit its subject; the surrounding original sentence can supply it.
            offset = row['text'].find(excerpt)
            original_prefix = (row['text'][:offset + selected[0].start()] if offset >= 0
                               else excerpt[:selected[0].start()])
            selected_entity_contexts = [re.split(r'[。；;\n]', original_prefix)[-1]]
            prefix = re.split(r'[，；;。\n]', excerpt[:selected[0].start()])[-1]
            metric_context = prefix
            metric = payload.get('metric')
            if not isinstance(metric, str) or _norm(metric) not in _norm(prefix):
                reasons.append('所选数字之前的同一语句没有对应指标')
            nearest = [(match.end(), index) for index, pattern in enumerate(_METRICS) for match in re.finditer(pattern, prefix)]
            expected = [index for index, pattern in enumerate(_METRICS) if isinstance(metric, str) and re.search(pattern, metric)]
            if nearest and expected and max(nearest)[1] not in expected:
                reasons.append('该数字最近的指标与登记指标不同')
    if payload.get('scope'):
        caption = statement or (bound_table.get('caption') or '')
        identified = re.match(r'^(合并|母公司)(?:利润表|资产负债表|现金流量表)', _norm(caption))
        actual_scope = identified[1] if identified else None
        if actual_scope == '合并' and _metric_name(metric_context) == '归母净利润':
            actual_scope = '合并归母'
        if payload['scope'] != actual_scope and not (actual_scope == '合并归母' and payload['scope'] == '合并'):
            reasons.append('事实口径无法与所选财务报表及行标签确认')
    entity = payload.get('entity')
    if not isinstance(entity, str) or len(entity.strip()) < 2 or not _entity_matches(
            entity, selected_entity_contexts, title_contexts, payload['metric']):
        reasons.append('实体无法与所选数字所在句子、行或列唯一绑定')
    metric = payload.get('metric')
    normalized_attribution = metric == '归母净利润' and _metric_name(metric_context) == '归母净利润'
    if (not isinstance(metric, str) or len(metric.strip()) < 2
            or (_norm(metric) not in _norm(context) and not normalized_attribution)):
        reasons.append('指标无法与该行或原文确认')
    elif _metric_name(metric) and _metric_name(metric_context) != _metric_name(metric):
        reasons.append('所选数字的具体指标不同，不能将总收入/收入、总成本/成本、归母/净利或总资产/净资产互换')
    if not isinstance(payload.get('unit'), str) or not payload['unit'] or not any(
            normalize_unit(m.group()) == normalize_unit(payload['unit']) for m in _UNIT.finditer(unit_context)):
        reasons.append('单位无法从原文确认')
    start, end = payload.get('period_start'), payload.get('period_end')
    try:
        if not start or not end or date.fromisoformat(start) > date.fromisoformat(end):
            raise ValueError()
        years = set(re.findall(r'(?:19|20)\d{2}', period_context))
        if len(years) != 1 or start[:4] not in years or end[:4] not in years:
            reasons.append('期间无法与原文或该列表头唯一绑定')
        elif start[5:] != '01-01' or end[5:] != '12-31':
            if start not in period_context or end not in period_context:
                reasons.append('非自然年期间缺少明确起止日期')
        if re.search(r'上半年|半年度|中期', period_context) and (start[5:] != '01-01' or end[5:] != '06-30'):
            reasons.append('原文为半年度，不能绑定全年或其他期间')
        if re.search(r'下半年', period_context) and (start[5:] != '07-01' or end[5:] != '12-31'):
            reasons.append('原文为下半年，不能绑定其他期间')
        if re.search(r'季度|季报|Q[1-4]', period_context, re.I) and start[5:] == '01-01' and end[5:] == '12-31':
            reasons.append('原文为季度，不能绑定全年')
        period_problem = _annual_period_problem(period_context, start, end)
        if period_problem:
            reasons.append(period_problem)
    except (ValueError, TypeError):
        reasons.append('缺少合法明确期间')
    currency = payload.get('currency')
    currency_context = row['text'] if cell is None else unit_context + ' ' + str(bound_table.get('caption') or '')
    currencies = ({'USD'} if re.search(r'美元|\bUSD\b', currency_context, re.I) else set()) | ({'CNY'} if re.search(r'人民币|\bCNY\b|\bRMB\b', currency_context, re.I) else set())
    inferred = next(iter(currencies)) if len(currencies) == 1 else None
    if cell is not None and bound_table.get('currency_status') == 'explicit':
        inferred = bound_table.get('currency') or inferred
    if cell is not None and bound_table.get('currency_status') == 'conflict':
        inferred = None
        reasons.append('表格币种标注冲突')
    if currency and inferred and currency != inferred:
        return 'rejected', '币种与明确原文单位不一致', value, provenance
    if payload.get('unit') not in {'%', '％', ''} and inferred is None:
        reasons.append('币种缺少明确原文标注，不能仅凭元确定CNY')
    provenance['currency'] = inferred
    return ('pending', '；'.join(dict.fromkeys(reasons)), value, provenance) if reasons else ('verified', '', value, provenance)


def register_financial_fact(db_path, job_id, payload, deadline=None):
    allowed = {'entity', 'metric', 'scope', 'period_start', 'period_end', 'raw_number', 'value', 'unit', 'currency', 'citation', 'cell'}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError('事实字段不合法')
    for key, limit in {'entity': 120, 'metric': 120, 'raw_number': 100, 'unit': 30}.items():
        if not isinstance(payload.get(key), str) or not payload[key].strip() or len(payload[key]) > limit:
            raise ValueError(f'{key}必须是长度1-{limit}的字符串')
    if 'scope' in payload and payload['scope'] not in ('合并', '合并归母', '母公司'):
        raise ValueError('scope必须是合并、合并归母或母公司')
    if decimal_number(payload['raw_number']) is None:
        raise ValueError('raw_number必须是有限的原始数字字符串')
    if 'value' in payload and (isinstance(payload['value'], bool)
            or not isinstance(payload['value'], (str, int, float))
            or decimal_number(payload['value']) is None):
        raise ValueError('value必须是有限十进制字符串或兼容JSON数字，不能是布尔值')
    if 'currency' in payload and payload['currency'] is not None and (not isinstance(payload['currency'], str) or not re.fullmatch(r'[A-Z]{3,10}', payload['currency'])):
        raise ValueError('currency必须是币种代码字符串或null')
    for key in ('period_start', 'period_end'):
        if payload.get(key) is not None:
            if not isinstance(payload[key], str) or len(payload[key]) != 10:
                raise ValueError(f'{key}必须是YYYY-MM-DD或null')
            date.fromisoformat(payload[key])
    citation = payload.get('citation')
    if not isinstance(citation, dict) or set(citation) - {'source_id', 'chunk_id', 'excerpt', 'page'}:
        raise ValueError('citation字段不合法')
    if not isinstance(citation.get('source_id'), str) or not 1 <= len(citation['source_id']) <= 100:
        raise ValueError('source_id必须是非空字符串')
    if type(citation.get('chunk_id')) is not int or citation['chunk_id'] < 1:
        raise ValueError('chunk_id必须是正整数')
    if not isinstance(citation.get('excerpt'), str) or not 1 <= len(citation['excerpt']) <= 8000:
        raise ValueError('excerpt必须是长度1-8000的字符串')
    if 'page' in citation and (type(citation['page']) is not int or not 1 <= citation['page'] <= 100000):
        raise ValueError('page必须是正整数')
    if 'cell' in payload:
        cell = payload['cell']
        if not isinstance(cell, dict) or set(cell) - {'table_id', 'cell_id', 'row', 'column'}:
            raise ValueError('cell字段不合法')
        if any(not isinstance(cell.get(key), str) or not 1 <= len(cell[key]) <= 100 for key in ('table_id', 'cell_id')):
            raise ValueError('table_id/cell_id必须是长度1-100的字符串')
        if any(key in cell and (type(cell[key]) is not int or not 1 <= cell[key] <= 100000) for key in ('row', 'column')):
            raise ValueError('row/column必须是正整数')
    if len(json.dumps(payload, ensure_ascii=False)) > 12000:
        raise ValueError('事实字段过长')
    with db_conn(db_path) as conn:
        init_financial_facts(conn)
        conn.execute('BEGIN IMMEDIATE')
        job = conn.execute('SELECT status,cancel_requested FROM jobs WHERE id=?', (job_id,)).fetchone()
        if job is None or job['status'] != 'running' or job['cancel_requested'] or deadline is not None and time.monotonic() >= deadline:
            raise ValueError('任务未运行、已取消或超过时限')
        status, reason, value, provenance = _assess(conn, job_id, payload)
        citation = payload.get('citation') or {}
        fact_id = 'F' + uuid.uuid4().hex
        conn.execute('INSERT INTO financial_facts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (fact_id, job_id, citation.get('source_id') or '', citation.get('chunk_id') or 0,
             str(payload.get('entity') or ''), str(payload.get('metric') or ''), payload.get('period_start'), payload.get('period_end'),
             str(value) if value is not None else '', str(payload.get('unit') or ''), payload.get('currency') or provenance.get('currency'),
             str(payload.get('raw_number') or ''), str(citation.get('excerpt') or ''),
             citation.get('page', provenance.get('page')), status, reason,
             json.dumps(provenance, ensure_ascii=False), utcnow_iso()))
        value_text = str(value) if value is not None else ''
        return {'fact_id': fact_id, 'status': status, 'value': value_text or None,
                'value_text': value_text, 'value_type': 'decimal_string',
                'number_version': NUMBER_VERSION, 'serialization_version': SERIALIZATION_VERSION,
                'unit': payload.get('unit'), 'currency': payload.get('currency') or provenance.get('currency'),
                'reason': reason}


def get_financial_fact(conn, job_id, fact_id):
    if not isinstance(fact_id, str) or not fact_id or len(fact_id) > 100:
        return None
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='financial_facts'").fetchone():
        return None
    row = conn.execute('SELECT * FROM financial_facts WHERE job_id=? AND id=?', (job_id, fact_id)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result['fact_id'] = result['id']
    # The existing SQL text is already the lossless authority, including legacy
    # rows. Reading it must not produce a rounded float or rewrite that record.
    result['value'] = result['value_text'] or None
    result['value_type'] = 'decimal_string'
    result['number_version'] = NUMBER_VERSION
    result['serialization_version'] = SERIALIZATION_VERSION
    return result


def verify_financial_fact(conn, job_id, fact_id):
    record = get_financial_fact(conn, job_id, fact_id)
    if record is None:
        return 'failed', '事实不属于当前任务或不存在', None
    provenance = json.loads(record['provenance_json'])
    status, reason, value, current = _assess(conn, job_id, provenance.get('payload', {}))
    if current.get('text_sha256') != provenance.get('text_sha256') or current.get('metadata_sha256') != provenance.get('metadata_sha256') or (
            current.get('table_header') != provenance.get('table_header')):
        return 'failed', '事实证据已改变或无法重放', record
    if record['status'] != 'verified' or status != 'verified' or str(value) != record['value_text']:
        return 'pending', reason or record['reason'] or '事实尚未确定核验', record
    return 'verified', '', record
