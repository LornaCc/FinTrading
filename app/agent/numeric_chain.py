"""所有可见数字主张共享同一事实/数据/计算绑定，旧无绑定数字保持未核验。"""
import ast
import json
import re
from decimal import Decimal, localcontext, InvalidOperation, ROUND_HALF_UP, ROUND_HALF_EVEN, ROUND_DOWN
from datetime import date

from ..financial_facts import decimal_number, normalize_unit, verify_financial_fact
from .calc import CalcError, evaluate

VERIFICATION_VERSION = 'numeric-chain-v3'
_NUM = re.compile(r'(?<![A-Za-z_\d.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z_\d.])')
_UNITS = re.compile(r'\s*(人民币亿元|人民币万元|人民币元|(?:亿|万|千)?(?:港元|港币|美元|欧元|日元)|亿元|万元|千元|元|USD|CNY|RMB|HKD|EUR|JPY|%|％|‰|亿|万|块钱|块|成|倍|次)', re.I)
_CHINESE_NUMBER = re.compile(r'(?:百分之|千分之)?[负正]?[零〇一二两三四五六七八九十百千][零〇一二两三四五六七八九十百千万亿点]*\s*(?:亿元|万元|千元|元|美元|亿|万|块钱|块|成|倍|次)|(?:百分之|千分之)[负正]?[零〇一二两三四五六七八九十百千][零〇一二两三四五六七八九十百千万亿点]*')
_SCALE = {'元': ('CNY', Decimal(1)), '万元': ('CNY', Decimal(10000)), '亿元': ('CNY', Decimal(100000000)),
          '千元': ('CNY', Decimal(1000)), '亿': ('CNY', Decimal(100000000)), '万': ('CNY', Decimal(10000)),
          'USD': ('USD', Decimal(1)), '千美元': ('USD', Decimal(1000)),
          '万美元': ('USD', Decimal(10000)), '亿美元': ('USD', Decimal(100000000)), '块': ('CNY', Decimal(1)), '块钱': ('CNY', Decimal(1)),
          '%': ('percent', Decimal(1)), '': ('', Decimal(1))}
for _currency, _base in (('USD', '美元'), ('HKD', '港元'), ('EUR', '欧元'), ('JPY', '日元')):
    _SCALE[_currency] = (_currency, Decimal(1))
    for _prefix, _power in (('', 0), ('千', 3), ('万', 4), ('亿', 8)):
        _SCALE[normalize_unit(_prefix + _base)] = (_currency, Decimal(10) ** _power)

_METRIC_GROUPS = {'attributable_profit': r'归属于(?:母公司(?:所有者|股东)|上市公司股东)的?净利润|归母净利润',
                  'operating_profit': r'营业利润|operating.?profit',
                  'net_profit': r'净利润|净利|net.?income',
                  'profit': r'利润|profit', 'total_revenue': r'营业总收入',
                  'revenue': r'营业收入|营收|收入|revenue|net.?sales',
                  'total_assets': r'总资产|total.?assets', 'net_assets': r'净资产|net.?assets',
                  'assets': r'assets', 'liabilities': r'负债|liabilities',
                  'cashflow': r'现金流|cash.?flow', 'total_operating_cost': r'营业总成本',
                  'operating_cost': r'营业成本', 'cost': r'成本|cost', 'expense': r'费用|expense'}
_METRIC_PATTERN = re.compile('|'.join(f'(?P<{key}>{pattern})' for key, pattern in _METRIC_GROUPS.items()), re.I)
_STATEMENT_TITLE = r'(?:合并|母公司)?(?:利润表|资产负债表|现金流量表|财务报表)'
_DERIVED_AMOUNT_LABEL = r'差额|差值|增减额|变动额|变动金额|增量'
_STATEMENT_TITLE_MENTION = re.compile(_STATEMENT_TITLE +
    r'(?=$|[\s，,。；;：:！？!?（）()\[\]【】“”"「」『』]|'
    r'(?:列示|披露|显示|载明|记载|中|内|里|上|的|表头|项目|科目)|'
    r'(?:' + '|'.join(_METRIC_GROUPS.values()) + r')|'
    r'第\s*\d+\s*(?:行|列|页)|(?:19|20)\d{2}\s*年)')
_STATEMENT_LEAD = re.compile(r'^(?:(?:同一|上述|该|本|此|这)(?:份|张)?\s*)?'
    + _STATEMENT_TITLE + r'(?:中|内)?\s*(?:列示|披露|显示|载明|记载)(?:的)?[\s：:]*')
_ANNUAL_COLUMN_LABEL = r'(?:19|20)\d{2}\s*年(?:度)?'
_ROW_COLUMN_LEAD = re.compile(r'^(?:同一|上述|该|本|此)行(?:的)?\s*(?:'
    + '|'.join(re.escape(left) + _ANNUAL_COLUMN_LABEL + re.escape(right)
               for left, right in (('“', '”'), ('"', '"'), ('「', '」'), ('『', '』')))
    + r')\s*列(?:中|内)?\s*(?:显示|列示|披露|载明|记载)(?:的)?[\s：:]*')
_YEAR_SUBTRACTION = (r'(?<!\d)((?:19|20)\d{2})\s*年(?:度)?\s*'
                     r'减(?:去)?\s*((?:19|20)\d{2})\s*年(?:度)?')
_YEAR_COMPARISON = (r'(?<!\d)((?:19|20)\d{2})\s*年(?:度)?\s*'
                    r'(?:相较于?|相比于?|较|比)\s*((?:19|20)\d{2})\s*年(?:度)?')
_CHANGE_PREFIX = re.compile(r'(?P<verb>增加|增长|上升|上涨|提高|减少|下降|下滑|降低|下跌|缩减)'
    r'(?:(?:大约|约为|约|了|为)\s*){0,3}(?:人民币|美元|港元|欧元|日元)?\s*$')
_DECREASE_WORDS = {'减少', '下降', '下滑', '降低', '下跌', '缩减'}
_ISO_DATE = r'(?<!\d)(?:19|20)\d{2}-\d{2}-\d{2}(?!\d)'
_PUBLICATION_DATE = re.compile(r'(?:公告|披露|发布|公布)(?:日期|时间|日)?\s*(?:[:：]|为|是|于)?\s*(?P<day>' + _ISO_DATE + ')')
_PERIOD_START_DATE = re.compile(r'(?:报告期(?:开始|起始)(?:日期|日)?|期间起点|期初|period_start)\s*(?:[:：]|为|是|于)?\s*(?P<day>' + _ISO_DATE + ')')
_PERIOD_END_DATE = re.compile(r'(?:报告期末|报告期(?:结束|终止)(?:日期|日)?|期间终点|期末|period_end)\s*(?:[:：]|为|是|于)?\s*(?P<day>' + _ISO_DATE + ')')
_PERIOD_RANGE = re.compile(r'(?P<start>' + _ISO_DATE + r')\s*(?:至|到|~|～|—|–|to)\s*(?P<end>' + _ISO_DATE + ')', re.I)


def _metric_group(text):
    # Longest specific terms are consumed once: 净资产 is not 总资产; 归母净利润 is not 净利润.
    # A statement title identifies the source document, not the metric of the
    # amount that follows it. Keep every metric outside those complete titles.
    # Match a complete title followed by a delimiter or source-reference
    # grammar. In particular, 利润表现/利润表述 still assert the 利润 metric.
    text = _STATEMENT_TITLE_MENTION.sub(' ', str(text))
    return {match.lastgroup for match in _METRIC_PATTERN.finditer(text)}


def source_bound_aliases(conn, record):
    """Attach only same-source declared issuer aliases and selected-row scope.

    This runs after fact/data verification. It does not mutate a stored fact,
    infer an alias from a name substring, or borrow a different table's scope.
    """
    enhanced = dict(record)
    enhanced.update(source_bound_aliases=[], source_bound_scope=None, source_bound_scope_evidence=None)
    source_id, entity = record.get('source_id'), record.get('entity') or record.get('entity_name')
    if not isinstance(source_id, str) or not isinstance(entity, str) or not entity.strip():
        return enhanced
    entity = entity.strip()
    source = conn.execute('SELECT name FROM sources WHERE id=?', (source_id,)).fetchone()
    if source is None:
        return enhanced
    compact = lambda text: re.sub(r'\s+', '', str(text))
    canonical = compact(entity)
    rows = conn.execute('SELECT id,page,text,metadata_json FROM chunks WHERE source_id=?', (source_id,)).fetchall()
    aliases = []
    declared_owners = {}
    for row in rows:
        text = row['text'] or ''
        names = re.findall(r'(?:公司的?中文名称|公司全称)\s*[:：]?\s*([A-Za-z\u4e00-\u9fff][A-Za-z\u4e00-\u9fff0-9（）()·.&\-]{1,100})', text)
        if len(set(map(compact, names))) != 1:
            continue
        for alias in re.findall(r'(?:公司的?中文简称|公司简称)\s*[:：]?\s*([A-Za-z\u4e00-\u9fff*＊][A-Za-z\u4e00-\u9fff0-9*＊·.\-]{1,39})(?=\s|$|[，,;；。])', text):
            declared_owners.setdefault(alias, set()).add(compact(names[0]))
    for row in rows:
        text = row['text'] or ''
        if canonical not in compact(text):
            continue
        names = re.findall(r'(?:公司的?中文名称|公司全称)\s*[:：]?\s*([A-Za-z\u4e00-\u9fff][A-Za-z\u4e00-\u9fff0-9（）()·.&\-]{1,100})', text)
        explicit = len(set(map(compact, names))) == 1 and compact(names[0]) == canonical if names else False
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        issuer_heading = (not names and canonical in compact(source['name']) and lines
                          and compact(lines[0]).startswith(canonical))
        declared = []
        if explicit or issuer_heading:
            declared.extend(re.findall(r'(?:公司的?中文简称|公司简称)\s*[:：]?\s*([A-Za-z\u4e00-\u9fff*＊][A-Za-z\u4e00-\u9fff0-9*＊·.\-]{1,39})(?=\s|$|[，,;；。])', text))
        # The complete canonical name must immediately introduce this alias.
        declared.extend(re.findall(re.escape(canonical) + r'[（(](?:以下简称|下称|简称)[“\"\']?([^）)”\"\']{2,40})[”\"\']?[）)]', compact(text)))
        for alias in declared:
            alias = alias.strip(' “”\"\'')
            if alias in {'公司','本公司','集团','本集团','集团公司','母公司','子公司'} or alias == entity:
                continue
            if declared_owners.get(alias, {canonical}) != {canonical}:
                continue
            evidence = {'alias': alias, 'entity': entity, 'source_id': source_id,
                        'chunk_id': row['id'], 'page': row['page']}
            if evidence not in aliases:
                aliases.append(evidence)
    enhanced['source_bound_aliases'] = aliases

    try:
        provenance = json.loads(record.get('provenance_json') or '{}')
    except (TypeError, ValueError):
        provenance = {}
    if not isinstance(provenance, dict):
        return enhanced
    payload = provenance.get('payload')
    payload = payload if isinstance(payload, dict) else {}
    citation = payload.get('citation')
    citation = citation if isinstance(citation, dict) else {}
    chunk_id = record.get('chunk_id', citation.get('chunk_id'))
    selected = next((row for row in rows if row['id'] == chunk_id), None)
    if selected is None or citation.get('source_id', source_id) != source_id:
        return enhanced
    try:
        metadata = json.loads(selected['metadata_json'] or '{}')
    except (TypeError, ValueError):
        metadata = {}
    cell = provenance.get('cell') if isinstance(provenance.get('cell'), dict) else {}
    tables = [table for table in metadata.get('tables', []) if isinstance(table, dict)
              and table.get('table_id') == cell.get('table_id')]
    contexts = []
    header_evidence = None
    if len(tables) == 1:
        table = tables[0]
        actual = next((item for item in table.get('cells', []) if item.get('cell_id') == cell.get('cell_id')), None)
        if actual is not None and table.get('page', selected['page']) == selected['page']:
            headers = {header.get('cell_id'): header for header in table.get('headers', [])}
            contexts.extend(headers[key].get('text', '') for key in actual.get('header_ids', [])
                if key in headers and headers[key].get('page', selected['page']) == selected['page'])
            contexts.append(str(table.get('caption') or ''))
            verified_header = provenance.get('table_header')
            if isinstance(verified_header, dict) and verified_header.get('source_id') == source_id:
                contexts.append(verified_header['statement'])
                header_evidence = {key: verified_header[key] for key in ('source_id', 'chunk_id', 'page', 'table_id')}
    else:
        # A verified free-text fact may bind scope in its own quoted sentence.
        contexts.append(str(record.get('excerpt') or citation.get('excerpt') or ''))
    scopes = set()
    for context in contexts:
        normalized = compact(context)
        if re.search(r'合并(?:及|与|和|、)母公司(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债|$)', normalized):
            scopes.update({'consolidated', 'parent'})
        if re.search(r'合并(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债)|^合并(?=(?:19|20)\d{2}年|$)', normalized):
            scopes.add('consolidated')
        if re.search(r'母公司(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债)|^母公司(?=(?:19|20)\d{2}年|$)', normalized):
            scopes.add('parent')
    if len(scopes) == 1:
        enhanced['source_bound_scope'] = next(iter(scopes))
        location = header_evidence or {'source_id': source_id, 'chunk_id': selected['id'],
                                       'page': selected['page'], 'table_id': cell.get('table_id')}
        enhanced['source_bound_scope_evidence'] = {**location, 'contexts': contexts}
    return enhanced


def _entity_labels(record):
    """Use only names supplied by the bound evidence, never model-made aliases.

    Document facts, domestic datasets and SEC records use different label keys.
    A supplier ID remains a separate dimension and is never inferred from names.
    """
    labels = {value.strip() for key in ('entity', 'entity_name', 'name')
              if isinstance((value := record.get(key)), str) and value.strip()}
    for evidence in record.get('source_bound_aliases') or []:
        if (isinstance(evidence, dict) and evidence.get('entity') in labels and
                evidence.get('source_id') == record.get('source_id') and
                type(evidence.get('chunk_id')) is int and isinstance(evidence.get('alias'), str)
                and len(evidence['alias'].strip()) >= 2):
            labels.add(evidence['alias'].strip())
    return labels


def _temporal_text(text):
    """Remove explicit date metadata from entity/period-year candidates only.

    Actual date values are checked separately against the bound record; removal
    here must never make an unsupported or incorrect date pass verification.
    """
    text = _PUBLICATION_DATE.sub(' ', str(text))
    text = re.sub(_ISO_DATE, ' ', text)
    return text


def _check_temporal_dimensions(text, records):
    """Check typed periods and source-bound report scope without changing values."""
    reasons, consumed = [], []
    # A quoted annual column is source narration, but still asserts a period.
    # Check it before clause splitting, including a space before 年 or a comma
    # between the column reference and the amount that follows.
    column_lead = _ROW_COLUMN_LEAD.match(text.strip())
    if column_lead and records:
        column_year = re.search(r'(?:19|20)\d{2}', column_lead.group()).group()
        source_years = {str(record[key])[:4] for record in records
                        for key in ('period_start', 'period_end') if record.get(key)}
        if column_year not in source_years:
            reasons.append('可见年度列标题与绑定记录期间不一致或无法确定')
    month_range = re.compile(r'(?<![\d.])(?:(?P<year>(?:19|20)\d{2})\s*年\s*)?'
        r'(?P<first>\d{1,2})\s*(?:月\s*)?(?:[-—–~～]|至|到)\s*(?P<last>\d{1,2})\s*月')
    from calendar import monthrange
    for match in month_range.finditer(text):
        first, last = int(match['first']), int(match['last'])
        if not 1 <= first <= last <= 12:
            reasons.append('可见报告月份范围无效')
            continue
        matched = False
        for record in records:
            try:
                begin = date.fromisoformat(record.get('period_start', ''))
                end = date.fromisoformat(record.get('period_end', ''))
                year = int(match['year']) if match['year'] else begin.year
                if (begin == date(year, first, 1) and
                        end == date(year, last, monthrange(year, last)[1])):
                    matched = True
            except (TypeError, ValueError):
                continue
        if records and not matched:
            reasons.append('可见报告月份范围与绑定记录期间不一致或无法确定')
    # Scope words are not issuer names. They still must match the selected
    # original table/header/quoted sentence, including for calculated inputs.
    normalized = re.sub(r'\s+', '', text)
    mentioned_scopes = set()
    if re.search(r'合并(?:及|与|和|、)母公司(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债)', normalized):
        mentioned_scopes.update({'consolidated', 'parent'})
    if re.search(r'合并(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债|(?:19|20)\d{2}年)', normalized):
        mentioned_scopes.add('consolidated')
    if re.search(r'母公司(?=利润表|资产负债表|现金流量表|财务报表|报表|口径|营业|营收|收入|净利润|总资产|净资产|现金流|负债|(?:19|20)\d{2}年)', normalized):
        mentioned_scopes.add('parent')
    if mentioned_scopes and records:
        bound_scopes = {record.get('source_bound_scope') for record in records}
        if None in bound_scopes or len(bound_scopes) != 1 or mentioned_scopes != bound_scopes:
            reasons.append('可见合并/母公司报表范围与原文绑定范围不一致或无法确定')

    def overlaps(start, end):
        return any(start < other_end and end > other_start for other_start, other_end in consumed)

    def valid(day):
        try:
            return date.fromisoformat(day).isoformat() == day
        except ValueError:
            return False

    def dates(field):
        return {str(record[field])[:10] for record in records if record.get(field)}

    for pattern, field, label in ((_PUBLICATION_DATE, 'publication', '公告/披露日期'),
                                  (_PERIOD_START_DATE, 'period_start', '报告期开始日期'),
                                  (_PERIOD_END_DATE, 'period_end', '报告期结束日期')):
        for match in pattern.finditer(text):
            consumed.append(match.span('day'))
            known = ({str(value)[:10] for record in records
                      if (value := record.get('publish_date') or record.get('announced_at'))}
                     if field == 'publication' else dates(field))
            if not valid(match['day']) or match['day'] not in known:
                reasons.append(f'可见{label}与绑定记录不一致或无法确定')
    for match in _PERIOD_RANGE.finditer(text):
        if overlaps(*match.span()):
            continue
        consumed.append(match.span())
        if (not valid(match['start']) or not valid(match['end'])
                or not any(match['start'] == record.get('period_start')
                           and match['end'] == record.get('period_end') for record in records)):
            reasons.append('可见报告期间起止日期与绑定记录不一致或无法确定')
    for match in re.finditer(_ISO_DATE, text):
        if overlaps(*match.span()):
            continue
        # An unlabelled date is not silently reinterpreted as an announcement.
        # It must identify an actual report boundary; other semantics need a label.
        if not valid(match.group()) or match.group() not in dates('period_start') | dates('period_end'):
            reasons.append('可见日期未明确标注公告含义，且与绑定报告期间边界不一致或无法确定')
    return reasons


def _entity_prefix(text, *, allow_column_lead=True):
    """Only explicit subject+period/metric labels, with common temporal lead-ins removed."""
    text = _temporal_text(text).strip()
    # A monetary value ends its subject prefix. Source notes occurring after
    # that value cannot become an issuer (e.g. “2023年度为147...元（年报...）”).
    for amount in _NUM.finditer(text):
        preamble = text[:amount.start()]
        if (_UNITS.match(text[amount.end():]) and re.fullmatch(
                r'(?:(?:19|20)\d{2}\s*年(?:度)?\s*)?(?:为|是|达(?:到)?|约为)?\s*', preamble)):
            text = text[:amount.start()]
            break
    text = re.sub(r'^(?:年报|报告|原文)第\s*\d+\s*页(?:的)?\s*' + _STATEMENT_TITLE, '', text)
    # Only a complete source-reference construction is removed. An issuer name
    # before or after this construction remains available for entity validation.
    # Quoted labels here contain only a year, never arbitrary entity/metric text.
    if allow_column_lead:
        text = _ROW_COLUMN_LEAD.sub('', text)
    text = _STATEMENT_LEAD.sub('', text)
    text = re.sub(r'^(?:合并|母公司)(?:口径)?(?=(?:19|20)\d{2}\s*年)', '', text)
    # Complete month ranges are typed periods, not abbreviated company names.
    text = re.sub(r'^(?:(?:19|20)\d{2}\s*年\s*)?\d{1,2}\s*(?:月\s*)?(?:[-—–~～]|至|到)\s*\d{1,2}\s*月[\s的：:]*', '', text)
    year = r'(?:19|20)\d{2}\s*年(?:度)?'
    # A complete leading year subtraction is a temporal expression. Require
    # both years before removing it; never strip 减 from an issuer name or a
    # malformed/incomplete comparison. Bound years/scope are checked separately.
    text = re.sub(rf'^{year}\s*(?:减(?:去)?|相较于?|相比于?|较|比)\s*{year}[\s的：:]*', '', text)
    # Consume a complete leading period list, not just its first year (leaving “与”).
    # Names before/within the list remain present for the ordinary entity check.
    text = re.sub(rf'^{year}(?:\s*(?:与|和|及|、|至|到|[-—～])\s*{year})*[\s的：:]*', '', text)
    text = re.sub(r'^(?:(?:19|20)\d{2}\s*年(?:度)?|两年(?:度)?|两个年度|本年|上年|当年|其中|同比|环比|本期|上期|该公司|本公司|公司|上述公司|原文(?:显示)?|材料(?:显示)?|报告(?:显示)?|数据显示|已核验|所选材料)[\s的：:]*', '', text)
    text = _STATEMENT_LEAD.sub('', text)
    text = re.sub(rf'^{year}[\s的：:]*', '', text)
    text = re.sub(r'^[“"「『]?(?:其中[：:]\s*)?', '', text)
    # Only a scope immediately qualifying a metric is removed here. Its
    # legitimacy is checked separately against source_bound_scope above.
    text = re.sub(r'^(?:合并|母公司)(?:口径)?(?=营业总收入|营业收入|营业总成本|营业成本|营收|收入|归母|净利|利润|总资产|净资产|现金流|负债)', '', text)
    # A metric at the beginning has no explicit entity; never split 营业收入 at 收入.
    if _METRIC_PATTERN.match(text) or re.match(r'^(?:经营|投资|筹资)活动(?:产生的)?现金流(?:量)?净额', text):
        return ''
    # A derived-amount label is also a metric position. Without this boundary,
    # a year in a trailing calculation note makes "差额为232.06亿元（" look
    # like an issuer. Names before/inside the label remain subject candidates.
    if re.match(r'^(?:' + _DERIVED_AMOUNT_LABEL + r')(?=为|是|达|约|[:：]|\s*[-+]?\d)', text):
        return ''
    named = re.match(r'^(.{1,40}?)(?=(?<![\d.])(?:19|20)\d{2}(?!\d)(?:年)?|营业总收入|营业收入|营业总成本|营业成本|营收|收入|归母|净利|利润|总资产|净资产|现金流|负债|' + _DERIVED_AMOUNT_LABEL + ')', text)
    return named.group(1).strip(' 的：:，,。') if named else ''


def _year_subtraction_order(tree, operand_records):
    """Prove an ordered annual subtraction from the actual AST and sources.

    Output-unit conversion is outside the expression and preserves this order.
    Arbitrary arithmetic equivalence is deliberately not inferred here.
    """
    node = tree.body if isinstance(tree, ast.Expression) else tree
    if (not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Sub)
            or not isinstance(node.left, ast.Name) or not isinstance(node.right, ast.Name)):
        return None
    years = []
    for operand in (node.left, node.right):
        record = operand_records.get(operand.id)
        if not isinstance(record, dict):
            return None
        try:
            begin, end = date.fromisoformat(record['period_start']), date.fromisoformat(record['period_end'])
        except (KeyError, TypeError, ValueError):
            return None
        if begin != date(begin.year, 1, 1) or end != date(begin.year, 12, 31):
            return None
        years.append(str(begin.year))
    return {'minuend_year': years[0], 'subtrahend_year': years[1]}


def _amount_direction_words(text, raw):
    """Recognize an adjacent change predicate, not every verb in the sentence."""
    verbs = set()
    for match in _NUM.finditer(text):
        if match.group() != raw:
            continue
        prefix = text[:match.start()].rstrip(' \t*（(')
        change = _CHANGE_PREFIX.search(prefix)
        if change:
            verbs.add(change['verb'])
    return verbs


def _annual_order_pairs(text, records):
    pairs = set(re.findall(_YEAR_SUBTRACTION, text))
    # 比/较 describes ratios as well as differences. Only explicit difference
    # nouns or a change amount use the new subtraction-order interpretation.
    difference = bool(re.search(r'(?:差额|差值|增减额|变动额)(?!率|比例|比值|占比)', text))
    for _, unit, raw, clause in _tokens(text):
        if not _amount_direction_words(clause, raw):
            continue
        units = [unit] if unit is not None else [record.get('unit') for record in records]
        if any(_SCALE.get(normalize_unit(value or ''), ('',))[0] in {'CNY', 'USD', 'HKD', 'EUR', 'JPY'} for value in units):
            difference = True
    if difference:
        pairs.update(re.findall(_YEAR_COMPARISON, text))
    return pairs


def _check_amount_direction(number, raw, text, records):
    """Keep signed result binding; never reinterpret an absolute decrease.

    A negative delta is safely stated as 差额-20.  Decrease predicates with a
    signed number require magnitude semantics that this numeric contract does
    not implement, so they remain unverified instead of silently double-negating.
    """
    if not any(record.get('calc_id') for record in records):
        return []
    words = _amount_direction_words(text, raw)
    if not words:
        return []
    if words & _DECREASE_WORDS:
        return ['可见减少类金额描述与有符号计算结果不一致或需要未支持的绝对幅度解释']
    if number is None or number <= 0:
        return ['可见增加类金额描述要求正向计算结果，不能使用负数或零值作为增加额']
    return []


def _check_year_subtraction_order(text, records):
    """Match explicit year-minus-year wording to the amount's bound calc only."""
    pairs = _annual_order_pairs(text, records)
    if not pairs:
        return []
    calculations = [record for record in records if record.get('calc_id')]
    orders = [record.get('year_subtraction_order') for record in calculations]
    if not orders or any(not isinstance(order, dict) for order in orders):
        return ['可见年度减法顺序无法由绑定计算的简单减法及原始年度事实确认']
    known = {(order.get('minuend_year'), order.get('subtrahend_year')) for order in orders}
    if any(known != {pair} for pair in pairs):
        return ['可见年度减法顺序与绑定计算实际操作数的年度顺序不一致']
    return []


def _check_view_year_subtraction_order(text, records):
    """Bind comma-separated order descriptions without conflating calculations.

    Amount clauses are checked separately against their matching records. Only
    an otherwise unhandled order description needs this sentence-level fallback.
    """
    reasons = []
    for sentence in re.split(r'[。！？!?\n；;]', text):
        pairs = _annual_order_pairs(sentence, records)
        if not pairs:
            continue
        covered, matching = set(), {}
        for number, unit, _, clause in _tokens(sentence):
            candidates = [record for record in records if _same(
                number, unit if unit is not None else record.get('unit'), record)]
            if candidates:
                covered.update(_annual_order_pairs(clause, candidates))
            for record in candidates:
                if record.get('calc_id'):
                    matching[record['calc_id']] = record
        if pairs <= covered:
            continue
        if not matching:
            matching = {record['calc_id']: record for record in records if record.get('calc_id')}
        if len(pairs) == 1 and len(matching) == 1:
            reasons.extend(_check_year_subtraction_order(sentence, list(matching.values())))
        else:
            reasons.append('可见年度减法描述无法唯一关联到同句金额的绑定计算')
    return reasons


def claim_ids(item):
    result = []
    if isinstance(item, dict):
        if isinstance(item.get('claim_id'), str):
            result.append(item['claim_id'])
        if isinstance(item.get('claim_ids'), list):
            result.extend(value for value in item['claim_ids'] if isinstance(value, str))
    return list(dict.fromkeys(result))


def visible_claims(report):
    """可见正文视图；主张和展示位置分开，错误文本不能被正确claim文本掩盖。"""
    result = []
    fields = report.get('field_claim_ids') if isinstance(report.get('field_claim_ids'), dict) else {}

    def add(where, text, item=None, ids=None):
        if isinstance(text, str) and text.strip():
            bound_ids = ids if isinstance(ids, list) else claim_ids(item) or fields.get(where, [])
            result.append({'where': where, 'text': text, 'item': item or {},
                           'claim_ids': [value for value in bound_ids if isinstance(value, str)] if isinstance(bound_ids, list) else []})

    for index, item in enumerate(report.get('key_findings') or [], 1):
        if not isinstance(item, dict):
            continue
        add(f'key_findings[{index}]', item.get('text'), item)
        for key in ('basis',):
            add(f'key_findings[{index}].{key}', item.get(key), item)
        for pos, text in enumerate(item.get('assumptions') or [], 1):
            add(f'key_findings[{index}].assumptions[{pos}]', text, item)
    add('summary', report.get('summary'), ids=report.get('summary_claim_ids'))
    comparison = report.get('comparison') or {}
    if isinstance(comparison, dict):
        table = comparison.get('table') or comparison
        add('comparison.title', comparison.get('title'))
        for index, text in enumerate(table.get('headers') or [], 1):
            add(f'comparison.headers[{index}]', text)
        for ri, row in enumerate(table.get('rows') or [], 1):
            if not isinstance(row, list):
                continue
            for ci, item in enumerate(row, 1):
                if isinstance(item, dict):
                    label = row[0] if row and isinstance(row[0], str) else ''
                    headers = table.get('headers') or []
                    column = headers[ci - 1] if ci <= len(headers) else ''
                    add(f'comparison.rows[{ri}][{ci}]', str(item.get('value', '')),
                        {**item, '_display_context': str(label) + ' ' + str(column), '_column_header': str(column)})
                else:
                    add(f'comparison.rows[{ri}][{ci}]', str(item))
        for index, text in enumerate(comparison.get('notes') or [], 1):
            add(f'comparison.notes[{index}]', text)
    for key in ('missing', 'limitations'):
        for index, text in enumerate(report.get(key) or [], 1):
            add(f'{key}[{index}]', text)
    for index, conflict in enumerate(report.get('conflicts') or [], 1):
        if isinstance(conflict, dict):
            for field in ('topic', 'description'):
                add(f'conflicts[{index}].{field}', conflict.get(field), conflict)
    for index, text in enumerate((report.get('question_scope') or {}).get('scope_notes') or [], 1):
        add(f'question_scope.scope_notes[{index}]', text)
    for index, item in enumerate(report.get('claims') or [], 1):
        if isinstance(item, dict):
            add(f'claims[{index}]', item.get('text'), item, [item.get('claim_id')])
    return result


def verified_calculation(conn, job_id, scope, calc_id):
    from .verify import _check_data_citation
    if not isinstance(calc_id, str) or not calc_id:
        return 'failed', 'calc_id必须是非空字符串', None
    row = conn.execute('SELECT * FROM calculations WHERE job_id=? AND id=?', (job_id, calc_id)).fetchone()
    if row is None:
        return 'failed', '计算不属于当前任务或不存在', None
    try:
        # Legacy JSON tokens are read as their stored decimal spelling. History
        # stays immutable; any old binary-rounding error fails exact replay.
        inputs = json.loads(row['inputs_json'], parse_float=str)
        origins = json.loads(row['input_evidence_json'] or '{}')
        if not isinstance(inputs, dict) or not isinstance(origins, dict):
            return 'failed', '计算输入或证据记录不是对象', None
        tree = ast.parse(row['expression'], mode='eval')
        functions = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and id(node) not in functions}
        input_records, operand_records = [], {}
        for name in sorted(names):
            value, origin = inputs.get(name), origins.get(name, {})
            if not isinstance(value, dict) or not isinstance(origin, dict):
                return 'failed', f'计算输入{name}格式错误或缺失证据', None
            if bool(origin.get('fact_id')) + bool(origin.get('data_id')) != 1:
                return 'pending', f'计算输入{name}必须唯一绑定已核验fact_id/data_id', None
            if origin.get('fact_id'):
                status, reason, record = verify_financial_fact(conn, job_id, origin['fact_id'])
            else:
                status, reason, record = _check_data_citation(conn, job_id, {'data_id': origin['data_id']}, scope)
            if status != 'verified':
                return status, f'计算输入{name}：{reason}', None
            expected = record.get('value_text', record.get('value'))
            if (decimal_number(value.get('value')) != decimal_number(expected)
                    or value.get('unit', '') != (record.get('unit') or '')
                    or (value.get('currency') and value['currency'] != record.get('currency'))):
                return 'failed', f'计算输入{name}与登记证据数值/单位/币种不一致', None
            bound_record = source_bound_aliases(conn, record)
            input_records.append(bound_record)
            operand_records[name] = bound_record
        metadata = json.loads(row['result_metadata_json'] or '{}') if 'result_metadata_json' in row.keys() else {}
        version = row['numeric_version'] if 'numeric_version' in row.keys() else 'legacy-float-v1'
        options = {}
        if version == 'decimal-calc-v3':
            if not isinstance(metadata, dict):
                return 'failed', '计算展示元数据不是对象', None
            if metadata.get('conversion') is not None and not isinstance(metadata['conversion'], dict):
                return 'failed', '计算转换元数据不是对象', None
            precision = metadata.get('display_precision')
            if ((precision is not None and (type(precision) is not int or not 0 <= precision <= 18))
                    or not isinstance(metadata.get('rounding'), str)
                    or metadata['rounding'] not in {'ROUND_HALF_UP', 'ROUND_HALF_EVEN', 'ROUND_DOWN'}):
                return 'failed', '计算展示规则不符合记录版本契约', None
            if metadata.get('conversion') is not None:
                options['output_unit'] = metadata['conversion']['to_unit']
            options.update(display_precision=metadata.get('display_precision'), rounding=metadata.get('rounding'))
        elif version != 'legacy-float-v1':
            return 'failed', '未知计算记录版本', None
        actual = evaluate(row['expression'], inputs, **options)
        if decimal_number(actual.text) != decimal_number(row['result']) or actual.unit != row['unit']:
            return 'failed', '存储计算结果与精确输入重算不一致（历史结果不自动修写）', None
        if version == 'decimal-calc-v3' and metadata != actual.to_record():
            return 'failed', '计算的精确值、转换或展示元数据与后端重放不一致', None
        if any(record.get('precision_status') == 'legacy_precision_unknown' for record in input_records):
            return 'pending', '计算输入的原始十进制精度未知；不能由历史float拼写恢复源金额', None
        if actual.currency and actual.precision_status != 'exact':
            return 'pending', '金融金额含近似运算，不能标记为十进制精确核验', None
        return 'verified', '', {'value': actual.text, 'value_text': actual.text, 'unit': actual.unit,
                               'currency': actual.currency, 'calc_id': calc_id, 'numeric_version': version,
                               'display_value': actual.display_value, 'display_unit': actual.display_unit,
                               'display_precision': actual.display_precision, 'rounding': actual.rounding,
                               'precision_status': actual.precision_status,
                               'operation_result': actual.operation_result, 'operation_unit': actual.operation_unit,
                               'exact_value': actual.exact_value, 'conversion': actual.conversion,
                               'number_version': 'decimal-string-v1',
                               'fact_ids': [origins[name]['fact_id'] for name in sorted(names) if origins[name].get('fact_id')],
                               'input_records': input_records,
                               'year_subtraction_order': _year_subtraction_order(tree, operand_records)}
    except (ValueError, TypeError, KeyError, SyntaxError, CalcError, OverflowError, InvalidOperation):
        return 'failed', '计算记录无法按受限求值器重放', None


def _canonical(value, unit):
    number = decimal_number(value)
    if unit is not None and not isinstance(unit, str):
        return None
    unit = normalize_unit(unit or '')
    if number is None:
        return None
    dimension, scale = _SCALE.get(unit, (unit, Decimal(1)))
    with localcontext() as ctx:
        ctx.prec = max(80, len(number.as_tuple().digits) + abs(number.as_tuple().exponent) + 20)
        return number * scale, dimension


def matches_value(value, unit, record):
    """Exact equivalent amounts, or the backend's explicitly declared display.

    No relative tolerance and no implicit rounding of source values. A rounded
    amount is accepted only in the stored display unit and at the declared scale.
    """
    if not isinstance(record, dict) or record.get('precision_status') == 'legacy_precision_unknown':
        return False
    unit = record.get('unit') if unit is None else unit
    record_unit = record.get('unit') or ''
    if not isinstance(unit, str) or not isinstance(record_unit, str):
        return False
    normalized_record_unit = normalize_unit(record_unit)
    dimension = _SCALE.get(normalized_record_unit, (None, None))[0]
    if dimension in {'CNY', 'USD', 'HKD', 'EUR', 'JPY'} and record.get('currency') not in (None, '', dimension):
        return False
    first, second = _canonical(value, unit), _canonical(record.get('value_text', record.get('value')), record.get('unit'))
    if first is not None and first == second:
        return True
    precision = record.get('display_precision')
    if (not record.get('calc_id') or isinstance(precision, bool) or not isinstance(precision, int)
            or record.get('precision_status') != 'exact'
            or normalize_unit(unit or '') != normalize_unit(record.get('display_unit') or '')):
        return False
    number, exact = decimal_number(value), decimal_number(record.get('value'))
    if number is None or exact is None or not (0 <= precision <= 18):
        return False
    rounding = {'ROUND_HALF_UP': ROUND_HALF_UP, 'ROUND_HALF_EVEN': ROUND_HALF_EVEN, 'ROUND_DOWN': ROUND_DOWN}.get(record.get('rounding'))
    if rounding is None:
        return False
    with localcontext() as ctx:
        ctx.prec = max(80, len(exact.as_tuple().digits) + abs(exact.as_tuple().exponent) + 20)
        expected = exact.quantize(Decimal(1).scaleb(-precision), rounding=rounding)
        return number == expected and decimal_number(record.get('display_value')) == expected


def _same(value, unit, record):
    return matches_value(value, unit, record)


def _tokens(text):
    # 日期/年份、来源ID和URL是定位元数据，不当作金融数值事实。
    text = text.translate(str.maketrans({'−': '-', '－': '-', '﹣': '-', '–': '-', '—': '-', '＋': '+'}))
    # Preserve original date spans for dimension checks in each numeric clause,
    # while masking their digits so dates are not mistaken for financial amounts.
    context_text = re.sub(r'https?://\S+|\b[SCFD][A-Za-z0-9]+\b',
                          lambda match: ' ' * len(match.group()), text)
    text = re.sub(r'\d{4}-\d{2}-\d{2}', lambda match: ' ' * len(match.group()), context_text)
    month_range = re.compile(r'(?<![\d.])(?:(?:19|20)\d{2}\s*年\s*)?'
        r'(?P<first>\d{1,2})\s*(?:月\s*)?(?:[-—–~～]|至|到)\s*(?P<last>\d{1,2})\s*月')
    # Preserve byte/character spans for clause and period validation. A legal
    # month interval is metadata; malformed dates remain visible to rejection.
    text = month_range.sub(lambda match: ' ' * len(match.group()) if
        1 <= int(match['first']) <= int(match['last']) <= 12 else match.group(), text)
    for match in _CHINESE_NUMBER.finditer(text):
        yield None, 'unparsed_chinese_numeric', match.group(), text
    for match in _NUM.finditer(text):
        after = text[match.end():]
        # Explicit source coordinates are semantic provenance, not amounts.
        # Preserve them in the visible claim for independent source review;
        # bare counts ("3行") and financial numbers still require bindings.
        if (text[:match.start()].rstrip().endswith('第') and match.group().isdigit()
                and re.match(r'\s*(?:行|列)', after)):
            continue
        if re.match(r'\s*(?:年|月|日|季度|页|章|个来源)', after):
            continue
        raw = match.group().replace(',', '')
        if raw.isdigit() and 1900 <= int(raw) <= 2100 and (not after.strip() or re.match(r'\s*(?:年度|财年|/|至|到|～|—)', after)):
            continue
        number = decimal_number(raw)
        if text[:match.start()].rstrip().endswith(('(', '（')) and after.lstrip().startswith((')', '）')):
            number = -abs(number) if number is not None else None
            after = after.lstrip().lstrip(')）')
        unit = _UNITS.match(after)
        explicit_unit = normalize_unit(unit.group(1)) if unit else None
        before = text[:match.start()].rstrip()
        if before.endswith('百分之'):
            explicit_unit = '%'
        elif before.endswith('千分之'):
            explicit_unit = '‰'
        delimiters = list(re.finditer(r'[。！？!?\n；;，]|(?<!\d)\.(?!\d)', context_text))
        # A conjunction after a complete amount and before a new annual label
        # starts a separate value-period clause. A year pair before one amount
        # (including subtraction) remains intact for ordered-operation checks.
        delimiters.extend(re.finditer(r'(?<=[元%％])\s*(?:与|和|及|、)\s*(?=(?:19|20)\d{2}\s*年)', context_text))
        start = max((delimiter.end() for delimiter in delimiters if delimiter.end() <= match.start()), default=0)
        end = min((delimiter.start() for delimiter in delimiters if delimiter.start() >= match.end()), default=len(text))
        yield number, explicit_unit, match.group(), context_text[start:end]


def check_numeric_chain(conn, job_id, scope, report):
    from .verify import _check_data_citation
    definitions = {claim['claim_id']: claim for claim in report.get('claims') or []
                   if isinstance(claim, dict) and isinstance(claim.get('claim_id'), str)}
    problems, checks, verified_facts = [], [], set()
    diagnostics = []
    cached = {}

    def resolve(item):
        key = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if key in cached:
            return cached[key]
        records, reasons = [], []
        if item.get('fact_id'):
            status, why, record = verify_financial_fact(conn, job_id, item['fact_id'])
            if status == 'verified':
                records.append(source_bound_aliases(conn, record))
                verified_facts.add(item['fact_id'])
            else:
                reasons.append(why)
        citations = item.get('data_citations') or []
        if item.get('data_id'):
            citations = [*citations, {'data_id': item['data_id']}]
        for citation in citations:
            status, why, record = _check_data_citation(conn, job_id, citation, scope)
            if status == 'verified' and record.get('precision_status') != 'legacy_precision_unknown':
                records.append(record)
            else:
                reasons.append(why or '数据来源原始十进制精度未知，不能标记为已核验金额')
        if item.get('calc_id'):
            status, why, record = verified_calculation(conn, job_id, scope, item['calc_id'])
            if status == 'verified':
                # 计算的输出只绑定计算结果；输入不能被拿来冒充输出。
                records = [record]
                verified_facts.update(record.get('fact_ids') or [])
            else:
                records = []
                reasons.append(why)
        for field in ('entity', 'entity_id', 'metric', 'period_start', 'period_end', 'currency'):
            if field not in item:
                continue
            candidates = [origin for record in records for origin in (record.get('input_records') or [record])]
            if field == 'metric':
                compatible = any(item[field] == record.get(field) or bool(_metric_group(item[field]) & _metric_group(record.get(field)))
                                 for record in candidates)
            elif field == 'entity':
                compatible = any(isinstance(item[field], str) and item[field].strip() in _entity_labels(record)
                                 for record in candidates)
            else:
                compatible = any(item[field] == record.get(field) for record in candidates)
            if not compatible:
                reasons.append(f'主张{field}与绑定事实维度不一致或无法确定')
        value = item.get('value', item.get('result_value'))
        unit = item.get('unit', item.get('result_unit'))
        if value is not None and decimal_number(value) is not None and not claim_ids(item) and not any(_same(value, unit if unit is not None else record.get('unit'), record) for record in records):
            reasons.append('主张数值/单位没有匹配已核验事实、数据或重放计算')
        if reasons:
            records = []
        cached[key] = records, reasons
        return records, reasons

    for view in visible_claims(report):
        records, reasons = resolve(view['item'])
        records = list(records)
        for claim_id in view['claim_ids']:
            definition = definitions.get(claim_id)
            if definition is None:
                reasons = [*reasons, f'claim_id {claim_id}未定义']
            else:
                bound, errors = resolve(definition)
                records.extend(bound)
                reasons = [*reasons, *errors]
        if records:
            dimensions = [origin for record in records for origin in (record.get('input_records') or [record])]
            reasons.extend(_check_temporal_dimensions(view['text'], dimensions))
            # The ordered description may precede its amount across a comma,
            # so check the bound view as well as each amount's narrower clause.
            reasons.extend(_check_view_year_subtraction_order(view['text'], records))
        tokens = list(_tokens(view['text']))
        scalar = view['item'].get('value', view['item'].get('result_value'))
        scalar_unit = view['item'].get('unit', view['item'].get('result_unit'))
        if decimal_number(scalar) is not None and not any(
                _same(scalar, scalar_unit if scalar_unit is not None else record.get('unit'), record) for record in records):
            reasons = [*reasons, '展示数值/单位与绑定的主张事实不一致']
        for number, unit, raw, clause in tokens:
            candidates = [record for record in records if _same(number, unit if unit is not None else record.get('unit'), record)]
            if not candidates:
                reasons = [*reasons, f'可见数字{raw}没有绑定到已核验fact_id/data_id/calc_id；普通citation不能单独证明数字']
            else:
                context = clause + ' ' + view['item'].get('_display_context', '')
                reasons.extend(_check_amount_direction(number, raw, context, candidates))
                reasons.extend(_check_year_subtraction_order(context, candidates))
                dimensions = [origin for candidate in candidates for origin in (candidate.get('input_records') or [candidate])]
                reasons.extend(_check_temporal_dimensions(context, dimensions))
                known_metrics = set().union(*(_metric_group(record.get('metric')) for record in dimensions))
                mentioned_metrics = _metric_group(context)
                if mentioned_metrics and known_metrics and not mentioned_metrics <= known_metrics:
                    reasons = [*reasons, '可见主张或表格行指标与该数值绑定的金融指标不一致']
                    diagnostics.append({'where': view['where'], 'check': 'metric_mismatch', 'amount': raw,
                                        'observed': sorted(mentioned_metrics), 'expected': sorted(known_metrics)})
                years = set(re.findall(r'(?:19|20)\d{2}(?=年|年度|财年)', _temporal_text(context)))
                years.update(re.findall(r'(?:19|20)\d{2}(?!\d)', _temporal_text(view['item'].get('_column_header', ''))))
                source_years = {str(record[key])[:4] for record in dimensions for key in ('period_start', 'period_end') if record.get(key)}
                if years and source_years and not years <= source_years:
                    reasons = [*reasons, '可见主张或表格列年份与该数值绑定的期间不一致']
                    diagnostics.append({'where': view['where'], 'check': 'year_mismatch', 'amount': raw,
                                        'observed': sorted(years), 'expected': sorted(source_years)})
                entities = [name for name in re.findall(r'[A-Za-z\u4e00-\u9fff]{2,20}公司', context)
                            if not re.search(r'上市公司|本公司|母公司|子公司', name)]
                source_entities = set().union(*(_entity_labels(record) for record in dimensions))
                if entities and source_entities and any(not any(entity in mention for entity in source_entities) for mention in entities):
                    reasons = [*reasons, '可见主张实体与绑定事实实体不一致']
                if source_entities:
                    # 只处理明确的“名称+期间/指标”格式；不把未知简称凭相同数值当作同一实体。
                    header = view['item'].get('_column_header', '')
                    for index, subject_context in enumerate((clause, view['item'].get('_display_context', ''), header)):
                        # A clause-local column lead must not hide an earlier
                        # subject discarded by comma/semicolon token splitting.
                        prefix = _entity_prefix(subject_context, allow_column_lead=(
                            index != 0 or bool(_ROW_COLUMN_LEAD.match(view['text'].strip()))))
                        if prefix and not any(entity in prefix for entity in source_entities):
                            reasons = [*reasons, '可见文本的实体简称无法与绑定事实实体对应']
                            diagnostics.append({'where': view['where'], 'check': 'entity_label_mismatch',
                                                'amount': raw, 'observed': prefix, 'expected': sorted(source_entities),
                                                'context_source': ('amount_clause', 'row_label', 'column_header')[index]})
                    metadata_header = re.search(r'\d{4}|金额|数值|指标|维度|期间|本期|上期|当期|前期|本年|上年|差额|同比|环比|增减|变动|增长|结果|对照|数据|比例|元|USD|CNY', header, re.I) or _metric_group(header)
                    generic_header = header.strip().casefold() in {'a', 'b', '公司a', '公司b', 'value', 'amount', 'year'}
                    if header and not metadata_header and not generic_header and not any(entity in header for entity in source_entities):
                        reasons = [*reasons, '表格列实体与绑定事实实体不一致或无法确定']
        if reasons:
            for reason in dict.fromkeys(reasons):
                problems.append({'where': view['where'], 'status': 'unverified', 'reason': reason})
        checks.append({'where': view['where'], 'claim_ids': view['claim_ids'],
                       'numeric_tokens': len(tokens), 'status': 'unverified' if reasons else 'verified'})
    return {'problems': problems, 'checks': checks, 'diagnostics': diagnostics,
            'verified_fact_ids': sorted(verified_facts),
            'total': sum(check['numeric_tokens'] for check in checks),
            'unverified': sum(check['numeric_tokens'] for check in checks if check['status'] != 'verified')}
