"""Confirm ruled PDF continuations and resolve them against stored evidence."""
import hashlib
import json
import re

PARSER_VERSION = 'pdf_layout_v4'
_MISSING_HEADERS = ['column_headers_not_identified']
_CONTINUED = r'(?:续表?|接上页|承上页)'
_MARKER = re.compile(rf'^(?:{_CONTINUED}|[（(]{_CONTINUED}[）)])$')
_STATEMENT = re.compile(rf'^(合并|母公司)(利润表|资产负债表|现金流量表)'
                        rf'(?=$|{_CONTINUED}$|[（(]{_CONTINUED}[）)]$)')
_SECTION = re.compile(r'^([一二三四五六七八九十])、')
_PAGE_NUMBER = re.compile(r'\d+(?:\s*/\s*\d+)?')


def _compact(text):
    return re.sub(r'\s+', '', text or '')


def _heading(table):
    for line in table.get('caption_evidence', []):
        match = _STATEMENT.match(_compact(line['text']))
        if match:
            return match.group()
    return None


def _is_marker(text):
    text = _compact(text)
    heading = _STATEMENT.match(text)
    suffix = text[heading.end():] if heading else text
    return bool(_MARKER.fullmatch(suffix))


def _marker(table):
    return next((item['text'] for item in table.get('caption_evidence', [])
                 if _is_marker(item['text'])), None)


def _mapping(origin, target):
    left, right = origin.get('column_edges', []), target.get('column_edges', [])
    if (origin.get('geometry_source') != 'ruled_lines' or target.get('geometry_source') != 'ruled_lines'
            or len(left) < 3 or len(left) != len(right)
            or len(left) != origin.get('column_count', 0) + 1
            or len(right) != target.get('column_count', 0) + 1
            or any(abs(a-b) > 1 for a, b in zip(left, right))
            or any(b-a <= 2 for edges in (left, right) for a, b in zip(edges, edges[1:]))):
        return {}
    return {str(column): column for column in range(1, len(left))}


def _conflicting_dimensions(origin, target):
    return any(origin.get(key + '_status') == 'conflict'
               or (origin.get(key) and origin[key] != target.get(key))
               for key in ('unit', 'currency'))


def _header_row(table):
    rows = {cell['row'] for cell in table.get('headers', [])}
    return next(iter(rows)) if len(rows) == 1 else None


def _complete_header(table):
    headers = table.get('headers', [])
    return (table.get('structure_status') == 'parsed' and not table.get('warnings')
            and table.get('unit_status') == table.get('currency_status') == 'explicit'
            and _header_row(table) is not None
            and [h['column'] for h in headers] == list(range(1, table['column_count'] + 1))
            and all(h['colspan'] == h['rowspan'] == 1 for h in headers)
            and sum(bool(re.fullmatch(r'(?:19|20)\d{2}年度?', _compact(h['text'])))
                    for h in headers) >= 2)


def _sequential_sections(previous_rows, next_rows):
    def sections(rows):
        return ['一二三四五六七八九十'.index(match[1]) for row in rows if row['cells']
                and (match := _SECTION.match(row['cells'][0]['text'].lstrip()))]
    before, after = sections(previous_rows), sections(next_rows[:8])
    return bool(before and after and before[-1] + 1 == after[0])


def annotate_continuations(previous, current, *, previous_height, height):
    """Write references only. Each serialized row keeps its local text and geometry."""
    def groups(pieces):
        tables = {}
        for _, metadata, _ in pieces:
            for table in metadata['tables']:
                tables.setdefault(table['table_id'], []).append(table)
        return list(tables.values())

    prior_tables, tables = groups(previous), groups(current)
    for position, rows in enumerate(tables):
        origin = rows[0]
        if origin.get('headers'):
            continue
        marker = _marker(origin)
        reason = 'no_previous_page_table'
        if prior_tables:
            target_rows = prior_tables[-1]
            target = target_rows[0]
            name = _heading(target)
            mapping = _mapping(origin, target)
            leading = [text for text, metadata, bbox in current if not metadata['tables']
                       and bbox[3] <= origin['bbox'][1] and not _is_marker(text)
                       and not _PAGE_NUMBER.fullmatch(text)
                       and not (bbox[1] < height * .08 and any(
                           old_text == text and old_bbox[1] < previous_height * .08
                           for old_text, _, old_bbox in previous))
                       and text not in {item['text'] for item in origin['unit_evidence'] + origin['currency_evidence']}]
            trailing = [text for text, metadata, bbox in previous if not metadata['tables']
                        and bbox[1] >= target['bbox'][3] and not _PAGE_NUMBER.fullmatch(text)]
            plausible = [candidate[0] for candidate in prior_tables if _complete_header(candidate[0])
                         and _mapping(origin, candidate[0]) and _heading(candidate[0])
                         and (not _heading(origin) or _heading(origin) == _heading(candidate[0]))]
            if _conflicting_dimensions(origin, target):
                reason = 'unit_or_currency_conflict'
            elif len(plausible) > 1:
                reason = 'multiple_compatible_header_tables'
            elif (position or leading or trailing or not mapping or not name or not plausible
                  or plausible[0]['table_id'] != target['table_id']
                  or origin['warnings'] != _MISSING_HEADERS or (_heading(origin) and _heading(origin) != name)):
                reason = 'table_boundary_identity_or_columns_unconfirmed'
            elif not marker and (origin['bbox'][1] > height * .15 or target['bbox'][3] < previous_height * .85
                                 or not _sequential_sections(target_rows, rows)):
                reason = 'layout_or_statement_sequence_unconfirmed'
            else:
                reference = {'status': 'confirmed', 'method': 'explicit_marker' if marker else 'ruled_statement_sequence',
                             'statement': name, 'target_page': target['page'], 'target_table_id': target['table_id'],
                             'target_row': _header_row(target), 'column_mapping': mapping}
                if marker:
                    reference['marker'] = marker
                for row in rows:
                    row['continuation'] = reference
                continue
        for row in rows:
            row['continuation'] = {'status': 'pending', 'reason': reason}


def resolve_continuation(conn, row, metadata, table):
    """Recheck a unique DB header owner, same document, and exact column mapping."""
    ref = table.get('continuation', {})
    if ref.get('status') != 'confirmed' or table.get('warnings') != _MISSING_HEADERS:
        return None
    if (metadata.get('parser_version') != PARSER_VERSION or not metadata.get('content_sha256')
            or metadata.get('table_fragment') or table.get('page') != row['page']
            or ref.get('target_page') != row['page'] - 1):
        return None
    candidates = []
    for header_row in conn.execute('SELECT * FROM chunks WHERE source_id=? AND page=?',
                                   (row['source_id'], ref['target_page'])):
        header_meta = json.loads(header_row['metadata_json'] or '{}')
        if (header_meta.get('content_sha256') != metadata['content_sha256']
                or header_meta.get('parser_version') != PARSER_VERSION or header_meta.get('table_fragment')):
            continue
        for target in header_meta.get('tables', []):
            if (target.get('table_id') != ref.get('target_table_id') or target.get('page') != header_row['page']
                    or not _complete_header(target) or _header_row(target) != ref.get('target_row')):
                continue
            physical = {cell['cell_id']: cell for cell in target['cells'] if cell.get('is_header')}
            header_line = target.get('row_texts', {}).get(str(ref['target_row']))
            mapping = _mapping(table, target)
            name = _heading(target)
            if (not mapping or mapping != ref.get('column_mapping') or not name or name != ref.get('statement')
                    or (_heading(table) and _heading(table) != name) or _conflicting_dimensions(table, target)
                    or not header_line or header_line not in header_row['text']
                    or not all(physical.get(cell['cell_id']) == cell for cell in target['headers'])
                    or name not in _compact(header_row['text'])
                    or not all(_compact(item['text']) in _compact(header_row['text'])
                               for item in target['headers'])):
                continue
            if ref.get('method') == 'explicit_marker':
                if not _marker(table) or _marker(table) != ref.get('marker'):
                    continue
            elif ref.get('method') != 'ruled_statement_sequence':
                continue
            candidates.append((header_row, target, ref))
    return candidates[0] if len(candidates) == 1 else None


def cell_uses_column(table, cell, column):
    """Verify the selected locator uses a single physical grid column."""
    edges = table['column_edges']
    bbox = cell.get('bbox', [])
    return (type(column) is int and 1 <= column < len(edges) and cell.get('column') == column
            and cell.get('colspan') == cell.get('rowspan') == 1 and len(bbox) == 4
            and abs(bbox[0] - edges[column - 1]) <= .01
            and abs(bbox[2] - edges[column]) <= .01)


def header_provenance(row, table, ref, header):
    return {'chunk_id': row['id'], 'source_id': row['source_id'], 'page': row['page'],
            'table_id': table['table_id'], 'cell_id': header['cell_id'],
            'excerpt': table['row_texts'][str(ref['target_row'])],
            'column_mapping': ref['column_mapping'], 'statement': ref['statement'], 'method': ref['method'],
            'text_sha256': hashlib.sha256(row['text'].encode()).hexdigest(),
            'metadata_sha256': hashlib.sha256(row['metadata_json'].encode()).hexdigest()}
