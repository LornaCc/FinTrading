"""Bounded financial query fallback over the existing lexical index.

The strict index API is unchanged. This layer returns retrieval candidates, not
verified financial facts. It never edits chunks, inherits table headers, or reads
evaluation answers. Original queries and all additional database work are traced.
"""
import json
import re

from .index import search_chunks
from .tokenizer import build_match_query, tokenize


VERSION = 'financial-lexical-fallback-v1'
CANDIDATE_LIMIT = 64
CONTEXT_PER_CANDIDATE = 2
MAX_METRICS = 4
_METRICS = (
    '归属于母公司股东的净利润', '归属于上市公司股东的净利润',
    '归属于母公司所有者的净利润', '扣除非经常性损益的净利润',
    '经营活动产生的现金流量净额', '投资活动产生的现金流量净额',
    '筹资活动产生的现金流量净额', '营业总收入', '营业收入',
    '营业成本', '营业利润', '利润总额', '净利润', '资产总额',
    '负债总额', '资产负债率', '基本每股收益', '稀释每股收益',
    '研发费用', '销售费用', '管理费用', '财务费用', '毛利率',
)
_STATEMENTS = ('合并及公司利润表', '合并利润表', '母公司利润表', '公司利润表',
               '合并现金流量表', '母公司现金流量表', '现金流量表',
               '合并资产负债表', '母公司资产负债表', '资产负债表', '利润表')
_ANCILLARY = re.compile(r'请注明|请区分|请注意|请给出|需核查|注意|不要|不能|不应|而非|而不是|[？?。!！]')
_YEARS = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')
_EXPLICIT_YEARS = re.compile(r'(?<![\d.,])((?:19|20)\d{2})\s*年')
_HEADER_YEARS = re.compile(r'(?<![\d.,])((?:19|20)\d{2})(?![\d.,])(?!\s*(?:元|万元|千元|亿元|美元|%|％|股|倍))')
_NUMBER = re.compile(r'\d[\d,.]*')
_CJK = r'\u3400-\u9fff'
_ENTITY_PREFIX = re.compile(r'^(?:(?:请|仅|只)?(?:根据|依据|查询|查一下|查|比较|对比|分析|研究|告诉我|给出|获取|读取|问一下|问|看一下|看看|看))+')
_GENERIC_ENTITIES = {'这份', '两份', '这两份', '两家', '这两家', '公司', '集团', '合并',
                     '母公司', '年度', '报告', '年报', '其中', '以及', '分别', '截至',
                     '请比较', '请查询', '相比', '相较', '相对', '比', '与', '和', '及',
                     '该公司', '本公司', '该集团', '本集团', '这家公司', '年合并', '年母公司',
                     '去年', '今年', '本期', '上期', '当期'}


def _normal(text):
    return re.sub(r'\s+', '', str(text or '')).lower()


def _entity_terms(question):
    """Conservative explicit names before a year or with a company suffix.

    This is a narrow query grammar, not a general NER model. Unknown names are
    not replaced with a convenient in-scope company.
    """
    values = []
    metric_names = '|'.join(re.escape(name) for name in sorted(_METRICS, key=len, reverse=True))
    patterns = (rf'([{_CJK}A-Za-z]{{2,40}})(?=\s*(?:19|20)\d{{2}})',
                rf'([{_CJK}A-Za-z]{{1,30}}(?:股份有限公司|有限公司|公司|集团|银行))',
                rf'([{_CJK}A-Za-z]{{2,40}}?)(?=(?:{metric_names}))')
    for pattern in patterns:
        for match in re.finditer(pattern, question):
            term = match.group(1).strip()
            # A conversational request may have several instruction clauses
            # before the entity. Only their explicit command delimiters are
            # discarded; an unmatched company name itself is never substituted.
            term = re.split(r'根据|依据|告诉我|核对|查找|查询|比较|对比|分析|研究|读取|获取|帮我|请', term)[-1]
            term = _ENTITY_PREFIX.sub('', term).removesuffix('的')
            # Attribution and statement scopes are not corporate entity names.
            if any(word in term for word in ('归属', '股东', '所有者', '利润表', '年度报告')):
                continue
            for part in re.split(r'以及|和|与|、|及', term):
                part = part.strip()
                if (len(part) >= 2 and part not in _GENERIC_ENTITIES
                        and not re.fullmatch(r'(?:年|年度)?(?:合并|母公司|公司|全年|本期|上期|当年|上年|本年)', part)
                        and not any(word in part for word in ('营业', '净利润', '现金流', '年度', '报告', '财务'))):
                    if part not in values:
                        values.append(part)
    # Prefer the short explicit name when another extraction merely adds a
    # generic legal suffix. Do not merge independent company requests.
    return [value for value in values if not any(
        value != other and value.startswith(other) and
        value[len(other):] in ('公司', '集团', '股份有限公司', '有限公司') for other in values)]


def _constraints(query):
    primary = _ANCILLARY.split(query, maxsplit=1)[0]
    normalized = _normal(primary)
    matches = []
    for phrase in sorted(_METRICS, key=len, reverse=True):
        for match in re.finditer(re.escape(phrase), normalized):
            if not any(start <= match.start() and end >= match.end() for start, end, _ in matches):
                matches.append((match.start(), match.end(), phrase))
    metrics = list(dict.fromkeys(phrase for _, _, phrase in sorted(matches)))
    statement = next((name for name in _STATEMENTS if name in normalized), None)
    scope = ('both' if '合并及公司' in normalized or '合并与公司' in normalized else
             'parent' if '母公司利润表' in normalized or '母公司资产负债表' in normalized or
             '母公司现金流量表' in normalized or '公司营业收入' in normalized and '母公司股东' not in normalized else
             'consolidated' if '合并' in normalized else None)
    currencies = [name for name, forms in (('CNY', ('人民币', 'cny')), ('USD', ('美元', 'usd')))
                  if any(form in normalized for form in forms)]
    return {'metrics': metrics, 'years': list(dict.fromkeys(_YEARS.findall(primary))),
            'entities': _entity_terms(primary), 'statement': statement, 'scope': scope,
            'currencies': currencies, 'primary_request': primary}


def _metadata(row):
    try:
        value = json.loads(row.get('metadata_json') or '{}')
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _data_metrics(row, metrics):
    # Looking at original data lines avoids rewarding a repeated table header
    # simply because the serializer repeats it for every row.
    text = str(row['text'])
    lines = text.splitlines()
    # A serialized PDF data row may span physical text lines. Rejoin only its
    # own paragraph after excluding repeated caption/header/unit boilerplate;
    # this uses the stored original text, not synthesized table metadata.
    for paragraph in text.split('\n\n'):
        if re.search(r'^第\d+行[:：]', paragraph, re.M):
            for group in re.split(r'(?=^第\d+行[:：])', paragraph, flags=re.M):
                if re.match(r'^第\d+行[:：]', group):
                    lines.append(''.join(line for line in group.splitlines()
                                         if not line.startswith(('[表格', '表头', '单位', '币种'))))
    found = []
    for metric in metrics:
        for line in lines:
            normalized = _normal(line)
            if normalized.startswith(('[表格', '表头', '单位', '币种')):
                continue
            normalized = re.sub(r'^第\d+行[:：]', '', normalized).lstrip('| :：')
            position = normalized.find(metric)
            if not 0 <= position <= 24:
                continue
            tail = normalized[position + len(metric):]
            number = _NUMBER.search(tail)
            if number and not re.search(r'增长|同比|占比|变动|比上年', tail[:number.start()]):
                found.append(metric)
                break
    return found


def _visible_years(text):
    """Read year markers/column labels, never an amount that resembles a year."""
    years = set(_EXPLICIT_YEARS.findall(text))
    for line in text.splitlines():
        # Bare four-digit values are years only in a header-like line without
        # a financial data label; 2026, 2026.55元 and 12026.55元 are not dates.
        normalized = _normal(line)
        header_like = (line.lstrip().startswith('表头') or
                       any(word in normalized for word in ('项目', '年份', '年度', '期间', '利润表', '现金流量表', '资产负债表')))
        if header_like and not any(metric in normalized for metric in _METRICS):
            years.update(_HEADER_YEARS.findall(line))
    return years


def _is_header(row):
    raw = str(row['text'])
    text = _normal(raw)
    # Evidence remains an independent chunk. This identifies a possible header
    # for retrieval only; it does not assign columns or inherit a table schema.
    return (any(word in text for word in ('利润表', '资产负债表', '现金流量表')) or
            bool(_visible_years(raw)) and '单位' in text and ('项目' in text or '年度' in text))


def _caption(row):
    metadata = _metadata(row)
    tables = metadata.get('tables')
    tables = tables if isinstance(tables, list) else []
    captions = [table['caption'] for table in tables
                if isinstance(table, dict) and isinstance(table.get('caption'), str) and table['caption']]
    if not captions and _is_header(row):
        captions = [row['text']]
    return _normal(' '.join(captions))


def _rank(row, contexts, constraints, bm25_order):
    visible = _normal(' '.join([row['text'], *(item['text'] for item in contexts)]))
    captions = _caption(row) + ' '.join(_caption(item) for item in contexts)
    data_metrics = _data_metrics(row, constraints['metrics'])
    visible_years = _visible_years('\n'.join([row['text'], *(item['text'] for item in contexts)]))
    years = [year for year in constraints['years'] if year in visible_years]
    scope = constraints['scope']
    consolidated = '合并' in captions
    parent = '母公司' in captions or '公司利润表' in captions and '合并及公司' not in captions
    both = '合并及公司' in captions or bool(re.search(r'合并(?:合并)?公司(?:公司)?', captions))
    scope_match = (consolidated if scope == 'consolidated' else parent or both if scope == 'parent'
                   else both if scope == 'both' else True)
    scope_conflict = (scope == 'consolidated' and parent and not consolidated or
                      scope == 'parent' and consolidated and not parent and not both)
    statement = constraints['statement']
    statement_match = statement is not None and _normal(statement) in captions
    report_match = any(word in captions for word in ('利润表', '资产负债表', '现金流量表'))
    present_currencies = {name for name, forms in (('CNY', ('人民币', '币种:cny', '币种：cny')),
                                                  ('USD', ('美元', '币种:usd', '币种：usd')))
                          if any(form in visible for form in forms)}
    currency_conflict = bool(constraints['currencies'] and present_currencies
                             and not present_currencies.intersection(constraints['currencies']))
    eligible = bool(data_metrics) and not scope_conflict and not currency_conflict
    if set(constraints['years']) - set(years):
        eligible = False
    details = {'chunk_id': row['id'], 'source_id': row['source_id'], 'unverified': True,
               'metrics_in_data_rows': data_metrics, 'years_visible': years,
               'requested_years_missing': [year for year in constraints['years'] if year not in years],
               'scope_match': bool(scope_match), 'scope_conflict': bool(scope_conflict),
               'currency_conflict': currency_conflict, 'kind': 'metric', 'eligible': eligible}
    return ((int(scope_match), int(statement_match), int(report_match), len(data_metrics), len(years),
             int(bool(present_currencies)), -bm25_order), details)


def retrieve_chunks(conn, query, source_ids, limit=8):
    """Return original chunk dictionaries, snippet tokens, and bounded trace."""
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('limit must be an integer from 1 to 20')
    source_ids = list(dict.fromkeys(source_ids))
    constraints = _constraints(query)
    trace = {'version': VERSION, 'original_query': query, 'strategy': 'strict',
             'attempts': [], 'sql_count': 0, 'constraints': constraints, 'candidates': [],
             'bounds': {'fts_queries': 2, 'candidate_limit': CANDIDATE_LIMIT,
                        'context_rows_limit': CANDIDATE_LIMIT * CONTEXT_PER_CANDIDATE,
                        'result_limit': limit, 'max_sql_count': 4},
             'context_rows': 0, 'verification': 'retrieval_candidates_only'}
    match = build_match_query(query)
    if match is None or not source_ids:
        trace['strategy'] = 'no_fallback'
        trace['reason'] = 'empty_query_or_scope'
        return [], [], trace
    rows, tokens = search_chunks(conn, query, source_ids, limit, include_score=True)
    trace['sql_count'] += 1
    trace['attempts'].append({'kind': 'strict', 'query': query, 'match': match, 'rows': len(rows)})
    if rows:
        rows = [dict(row) for row in rows]
        trace['candidates'] = [{'chunk_id': row['id'], 'source_id': row['source_id'],
                                'kind': 'strict', 'unverified': True} for row in rows]
        return rows, tokens, trace
    metrics = constraints['metrics']
    if not metrics or len(metrics) > MAX_METRICS:
        trace.update(strategy='no_fallback', reason='no_financial_metric' if not metrics else 'too_many_metrics')
        return [], tokens, trace
    placeholders = ','.join('?' for _ in source_ids)
    sources = conn.execute(f'SELECT id,name FROM sources WHERE id IN ({placeholders})', source_ids).fetchall()
    trace['sql_count'] += 1
    allowed = source_ids
    if constraints['entities']:
        matched = {entity: [source['id'] for source in sources
                           if _normal(entity) in _normal(source['name'])]
                   for entity in constraints['entities']}
        trace['entity_source_matches'] = matched
        if any(not ids for ids in matched.values()):
            trace.update(strategy='no_fallback', reason='explicit_entity_not_matched_to_source_name')
            return [], tokens, trace
        allowed = list(dict.fromkeys(sid for ids in matched.values() for sid in ids))
        trace['source_name_match_is_fact_verification'] = False
    terms = list(metrics)
    if constraints['statement']:
        terms.append(constraints['statement'])
    elif constraints['scope']:
        terms.append('合并 利润表' if constraints['scope'] != 'parent' else '母公司 利润表')
    fallback_match = ' OR '.join('(' + build_match_query(term) + ')' for term in terms)
    placeholders = ','.join('?' for _ in allowed)
    candidates = [dict(row) for row in conn.execute(
        f'''SELECT c.*,f.rank AS retrieval_score FROM chunks_fts f
            JOIN chunks c ON c.id=f.chunk_id WHERE chunks_fts MATCH ?
            AND c.source_id IN ({placeholders}) ORDER BY rank,c.id LIMIT ?''',
        (fallback_match, *allowed, CANDIDATE_LIMIT)).fetchall()]
    trace['sql_count'] += 1
    trace['strategy'] = 'financial_fallback'
    trace['attempts'].append({'kind': 'financial_fallback', 'terms': terms,
                              'match': fallback_match, 'rows': len(candidates)})
    contexts = {}
    page_candidates = [row for row in candidates if row['page'] is not None]
    if page_candidates:
        clauses, args = [], []
        for row in page_candidates:
            clauses.append('(source_id=? AND page=? AND seq>=? AND seq<?)')
            args.extend((row['source_id'], row['page'], row['seq'] - CONTEXT_PER_CANDIDATE, row['seq']))
        previous = [dict(row) for row in conn.execute(
            'SELECT * FROM chunks WHERE ' + ' OR '.join(clauses) + ' ORDER BY source_id,seq LIMIT ?',
            (*args, CANDIDATE_LIMIT * CONTEXT_PER_CANDIDATE)).fetchall()]
        trace['sql_count'] += 1
        trace['context_rows'] = len(previous)
        for row in candidates:
            contexts[row['id']] = [item for item in previous if item['source_id'] == row['source_id']
                                   and item['page'] == row['page']
                                   and row['seq'] - CONTEXT_PER_CANDIDATE <= item['seq'] < row['seq']]
    ranked, candidate_details, rejection_counts = [], {}, {}
    for order, row in enumerate(candidates):
        rank, details = _rank(row, contexts.get(row['id'], []), constraints, order)
        candidate_details[row['id']] = details
        if details['eligible']:
            ranked.append((rank, row, details))
        else:
            reasons = []
            if not details['metrics_in_data_rows']:
                reasons.append('no_numeric_metric_row')
            if details['requested_years_missing']:
                reasons.append('requested_year_missing')
            if details['scope_conflict']:
                reasons.append('scope_conflict')
            if details['currency_conflict']:
                reasons.append('currency_conflict')
            for reason in reasons:
                rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
    ranked.sort(key=lambda value: value[0], reverse=True)
    result, seen, covered_metrics = [], set(), set()

    def add(row, kind):
        if row['id'] in seen or len(result) >= limit:
            return False
        item = dict(row)
        item.setdefault('retrieval_score', None)  # Context-only rows have no BM25 score.
        result.append(item)
        seen.add(row['id'])
        if kind == 'context':
            candidate_details[row['id']] = {'chunk_id': row['id'], 'source_id': row['source_id'],
                                            'kind': 'context', 'unverified': True}
        return True

    # Coverage before duplicates: give each requested metric a candidate, when
    # possible, before spending the remaining budget on alternative same rows.
    primary = []
    for metric in metrics:
        item = next((item for item in ranked if metric in item[2]['metrics_in_data_rows']), None)
        if item and item[1]['id'] not in {value[1]['id'] for value in primary}:
            primary.append(item)
    for _, row, details in primary:
        if add(row, 'metric'):
            covered_metrics.update(details['metrics_in_data_rows'])
    for _, row, details in primary:
        if row['id'] not in seen:
            continue
        for header in contexts.get(row['id'], []):
            if _is_header(header):
                add(header, 'context')
    for _, row, details in ranked:
        if add(row, 'metric'):
            covered_metrics.update(details['metrics_in_data_rows'])
    trace['candidate_count'] = len(candidates)
    trace['eligible_candidate_count'] = len(ranked)
    trace['rejection_reason_counts'] = rejection_counts
    # Exposing all 64 candidate diagnostics could crowd out actual evidence.
    # Keep per-item diagnostics only for the bounded, delivered result set.
    trace['candidates'] = [candidate_details[row['id']] for row in result]
    trace['uncovered_metrics'] = [metric for metric in metrics if metric not in covered_metrics]
    trace['returned_chunk_ids'] = [row['id'] for row in result]
    trace['returned_constraints_verified'] = False
    return result, tokenize(' '.join(metrics)), trace
