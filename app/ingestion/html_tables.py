"""HTML document and table extraction using only the standard library.

Coordinates are one-based. Spanned positions refer to one original cell; no
numeric value, unit or cross-page relationship is synthesized by this parser.
"""
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
import re
import time
import hashlib

from .chunker import Paragraph

BLOCKS = {'p', 'div', 'section', 'article', 'header', 'footer', 'main', 'h1', 'h2',
          'h3', 'h4', 'h5', 'h6', 'li', 'blockquote', 'pre', 'ul', 'ol', 'br', 'hr',
          'dl', 'dt', 'dd'}
SKIP = {'script', 'style', 'noscript', 'template', 'svg', 'head'}
VOID = {'br', 'hr', 'img', 'meta', 'link', 'input', 'source', 'wbr', 'area', 'base', 'embed'}
MAX_SPAN = 100
MAX_ROWS = 2000
MAX_COLUMNS = 100
MAX_CELLS = 20000
MAX_HEADERS = 100
MAX_FOOTNOTES = 20
UNIT = r'(?:(?:人民币|美元|港元|欧元|CNY|USD|HKD|RMB)?\s*(?:万亿元|亿元|百万元|万元|千元|元|万股|千股|股|个百分点|%|％|billion|million|thousand)|美元|港元|欧元|USD|CNY|RMB|HKD|EUR)'
UNIT_LABEL = re.compile(r'(?:金额单位|单位|units?)\s*[:：]\s*([^\n；;，,）)\]】]{1,50})', re.I)
UNIT_PAREN = re.compile(r'[（(]\s*(' + UNIT + r')\s*[）)]', re.I)
INLINE_UNIT = re.compile(r'^\s*[（(]?[+\-−]?\d[\d,]*(?:\.\d+)?[）)]?\s*(' + UNIT + r')\s*$', re.I)
CURRENCIES = {'人民币': 'CNY', 'CNY': 'CNY', 'RMB': 'CNY', '美元': 'USD', 'USD': 'USD',
              '港币': 'HKD', '港元': 'HKD', 'HKD': 'HKD', '欧元': 'EUR', 'EUR': 'EUR'}
CURRENCY_LABEL = re.compile(r'(?:币种|currency)\s*[:：]\s*(人民币|CNY|RMB|美元|USD|港币|港元|HKD|欧元|EUR)', re.I)


class HtmlParseError(Exception):
    pass


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    parent: 'Node | None' = field(default=None, repr=False)


class _DOMParser(HTMLParser):
    def __init__(self, deadline=None):
        super().__init__(convert_charrefs=True)
        self.root = Node('root')
        self.stack = [self.root]
        self.skip = 0
        self.node_count = 0
        self.deadline = deadline

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        # HTML permits omitted closing tags for cells and rows.
        if tag in {'td', 'th', 'tr', 'thead', 'tbody', 'tfoot'}:
            table_index = max((i for i, n in enumerate(self.stack) if n.tag == 'table'), default=0)
            closing = {'td', 'th'} if tag in {'td', 'th'} else {'tr'} if tag == 'tr' else {'thead', 'tbody', 'tfoot', 'tr'}
            boundary = next((i for i in range(table_index + 1, len(self.stack))
                             if self.stack[i].tag in closing), None)
            if boundary is not None:
                del self.stack[boundary:]
        self.node_count += 1
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError('HTML 解析已超过任务总时限')
        if self.node_count > 150000 or len(self.stack) > 250:
            raise HtmlParseError('HTML 节点或嵌套层数超过解析预算')
        node = Node(tag, dict(attrs), parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip:
            if tag in SKIP:
                self.skip -= 1
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.skip:
            self.stack[-1].children.append(data)


def walk(node):
    yield node
    for child in node.children:
        if isinstance(child, Node):
            yield from walk(child)


def _clean(text):
    text = re.sub(r'[ \t\r\f\v\u3000]+', ' ', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def _text(node, table_ids=None, references=None, *, value_only=False):
    if isinstance(node, str):
        return node
    table_ids = table_ids or {}
    references = references or set()
    if node.tag == 'table' and id(node) in table_ids:
        return f" [嵌套表格 {table_ids[id(node)]}] "
    if id(node) in references:
        return '' if value_only else f" [注:{_clean(''.join(_text(c) for c in node.children))}] "
    contents = ''.join(_text(child, table_ids, references, value_only=value_only) for child in node.children)
    if node.tag in {'sup', 'sub'}:
        if any(id(child) in references for child in walk(node)):
            return contents
        return f" [上标:{contents}] " if node.tag == 'sup' else f" [下标:{contents}] "
    if node.tag in {'td', 'th'}:
        return ' | ' + contents + ' | '
    if node.tag == 'tr' or node.tag in BLOCKS:
        return '\n' + contents + '\n'
    return contents


def _own_rows(table):
    rows = []
    def collect(node, group='tbody'):
        for child in node.children:
            if not isinstance(child, Node) or child.tag == 'table':
                continue
            if child.tag == 'tr':
                rows.append((child, group))
            else:
                collect(child, child.tag if child.tag in {'thead', 'tbody', 'tfoot'} else group)
    collect(table)
    return rows


def _unit_evidence(text, origin):
    result = []
    for match in UNIT_LABEL.finditer(text):
        raw = match.group(1).strip().rstrip('。.')
        known = re.match(UNIT, raw, re.I)
        if known and (known.end() == len(raw) or raw[known.end()].isspace() or raw[known.end():].startswith(('币种', '（', '('))):
            raw = known.group().strip()
        result.append({'unit': raw, 'text': match.group(0), 'origin': origin})
    for match in UNIT_PAREN.finditer(text):
        result.append({'unit': match.group(1).strip(), 'text': match.group(0), 'origin': origin})
    return result


def _resolve_units(evidence):
    units = sorted({item['unit'] for item in evidence if item.get('unit')})
    return (units[0], 'explicit') if len(units) == 1 else (None, 'conflict' if units else 'unknown')


def _currency_evidence(text, units, origin):
    result = [{'currency': CURRENCIES[m.group(1).upper() if m.group(1).isascii() else m.group(1)],
               'text': m.group(0), 'origin': origin} for m in CURRENCY_LABEL.finditer(text)]
    for unit in units:
        for label, currency in CURRENCIES.items():
            if re.search(r'\b' + label + r'\b' if label.isascii() else re.escape(label), unit['unit'], re.I):
                result.append({'currency': currency, 'text': unit['text'], 'origin': origin})
    return result


def _span(raw, warnings):
    try:
        value = int(raw or 1)
    except (ValueError, TypeError):
        value = 0
    if not 1 <= value <= MAX_SPAN:
        warnings.append('invalid_or_unsupported_span')
        return 1
    return value


def _table_model(table, table_id, table_ids, id_index, deadline=None):
    warnings = []
    caption_nodes = [n for n in table.children if isinstance(n, Node) and n.tag == 'caption']
    caption = _clean(' '.join(_text(n) for n in caption_nodes))
    unit_evidence = _unit_evidence(caption, 'caption')
    currency_evidence = _currency_evidence(caption, unit_evidence, 'caption')
    if table.parent:
        position = table.parent.children.index(table)
        for previous in reversed(table.parent.children[:position]):
            if isinstance(previous, Node) and previous.tag == 'table':
                break
            previous_text = _clean(_text(previous))
            if not previous_text:
                continue
            if len(previous_text) <= 300:
                previous_units = _unit_evidence(previous_text, 'preceding_text')
                unit_evidence.extend(previous_units)
                currency_evidence.extend(_currency_evidence(previous_text, previous_units, 'preceding_text'))
            break
    table_unit, table_unit_status = _resolve_units(unit_evidence)
    currencies = sorted({e['currency'] for e in currency_evidence})
    currency = currencies[0] if len(currencies) == 1 else None
    currency_status = 'explicit' if len(currencies) == 1 else 'conflict' if currencies else 'unknown'
    rows = _own_rows(table)
    if len(rows) > MAX_ROWS:
        warnings.append('row_metadata_limit_exceeded')
    all_cells, grid, row_groups = [], {}, {}
    node_for_cell = {}
    leading_header = True
    for row_no, (row_node, group) in enumerate(rows[:MAX_ROWS], 1):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('HTML 表格解析已超过任务总时限')
        row_groups[row_no] = group
        nodes = [node for node in row_node.children if isinstance(node, Node) and node.tag in {'td', 'th'}]
        if any(node.tag == 'td' for node in nodes):
            leading_header = False
        column = 1
        for cell_node in nodes:
            while (row_no, column) in grid:
                column += 1
            if column > MAX_COLUMNS or len(all_cells) >= MAX_CELLS:
                warnings.append('cell_metadata_limit_exceeded')
                break
            rowspan = _span(cell_node.attrs.get('rowspan'), warnings)
            colspan = _span(cell_node.attrs.get('colspan'), warnings)
            if column + colspan - 1 > MAX_COLUMNS or row_no + rowspan - 1 > len(rows):
                warnings.append('span_outside_table_grid')
            if any(other_group != group for _, other_group in rows[row_no:row_no + rowspan - 1]):
                warnings.append('span_crosses_row_group')
            scope = str(cell_node.attrs.get('scope') or '').lower()
            if scope not in {'', 'auto', 'row', 'col', 'rowgroup', 'colgroup'}:
                warnings.append('unsupported_header_scope')
            column_header = group == 'thead' or scope in {'col', 'colgroup'} or (cell_node.tag == 'th' and leading_header and scope not in {'row', 'rowgroup'})
            is_header = cell_node.tag == 'th' or group == 'thead'
            nested = [table_ids[id(n)] for n in walk(cell_node) if n.tag == 'table' and id(n) in table_ids]
            if nested:
                warnings.append('nested_table_in_cell')
            reference_nodes = []
            for anchor in walk(cell_node):
                href = anchor.attrs.get('href') if anchor.tag == 'a' else None
                if not isinstance(href, str) or not href.startswith('#') or not href[1:]:
                    continue
                label = _clean(_text(anchor))
                other = _clean(_text(cell_node, table_ids, {id(anchor)}, value_only=True)).strip(' |')
                if anchor.parent and (anchor.parent.tag in {'sup', 'sub'} or other) and re.fullmatch(r'[\w*†‡\[\]()（）.-]{1,8}', label):
                    reference_nodes.append(anchor)
            references = {id(n) for n in reference_nodes}
            cell_id = f'{table_id}-R{row_no}-C{column}'
            cell = {'cell_id': cell_id, 'row': row_no, 'column': column,
                    'text': _clean(''.join(_text(n, table_ids, references) for n in cell_node.children)),
                    'value_text': _clean(''.join(_text(n, table_ids, references, value_only=True) for n in cell_node.children)),
                    'rowspan': rowspan, 'colspan': colspan, 'tag': cell_node.tag, 'scope': scope or 'auto',
                    'is_header': is_header, 'header_role': 'column' if column_header else 'row' if is_header else None,
                    'row_group': group, 'header_ids': [], 'footnote_refs': [n.attrs['href'][1:] for n in reference_nodes],
                    'nested_table_ids': nested, 'unit': None, 'unit_status': 'unknown'}
            all_cells.append(cell)
            node_for_cell[cell_id] = cell_node
            for target_row in range(row_no, min(row_no + rowspan, len(rows) + 1)):
                for target_column in range(column, min(column + colspan, MAX_COLUMNS + 1)):
                    if (target_row, target_column) in grid:
                        warnings.append('overlapping_cells')
                    else:
                        grid[target_row, target_column] = cell_id
            column += colspan
    headers = [cell for cell in all_cells if cell['is_header']]
    if len(headers) > MAX_HEADERS:
        warnings.append('header_metadata_limit_exceeded')
        headers = headers[:MAX_HEADERS]
    by_html_id = {node_for_cell[cell['cell_id']].attrs.get('id'): cell['cell_id'] for cell in headers if node_for_cell[cell['cell_id']].attrs.get('id')}
    headers_by_id = {h['cell_id']: h for h in headers}
    for cell in all_cells:
        explicit_headers = str(node_for_cell[cell['cell_id']].attrs.get('headers') or '').split()
        if any(key not in by_html_id or len(id_index.get(key, [])) != 1 for key in explicit_headers):
            warnings.append('unresolved_or_ambiguous_header')
        cell_headers = [h for h in headers if h['cell_id'] != cell['cell_id'] and (
            (h['header_role'] == 'column' and h['row'] <= cell['row'] and h['column'] <= cell['column'] < h['column'] + h['colspan'])
            or (h['header_role'] == 'row' and h['column'] < cell['column'] and h['row'] <= cell['row'] < h['row'] + h['rowspan']))]
        cell['header_ids'] = list(dict.fromkeys([by_html_id[key] for key in explicit_headers if key in by_html_id] + [h['cell_id'] for h in cell_headers]))
        cell_headers = [headers_by_id[key] for key in cell['header_ids'] if key in headers_by_id]
        own_unit = INLINE_UNIT.fullmatch(cell['value_text'])
        if own_unit:
            cell['unit'], cell['unit_status'], cell['unit_origin'] = own_unit.group(1).strip(), 'explicit', 'cell'
        else:
            evidence = [item for h in cell_headers for item in _unit_evidence(h['text'], 'header')]
            if evidence:
                cell['unit'], cell['unit_status'] = _resolve_units(evidence)
                cell['unit_origin'] = 'header'
            else:
                cell['unit'], cell['unit_status'], cell['unit_origin'] = table_unit, table_unit_status, 'table' if table_unit else 'unknown'
    footnotes = []
    refs = list(dict.fromkeys([*str(table.attrs.get('aria-describedby') or '').split(), *[ref for cell in all_cells for ref in cell['footnote_refs']]]))
    for ref in refs[:MAX_FOOTNOTES]:
        targets = id_index.get(ref, [])
        content = _clean(_text(targets[0])) if len(targets) == 1 else None
        if len(targets) != 1:
            warnings.append('unresolved_or_ambiguous_footnote')
        if content and len(content) > 1000:
            warnings.append('footnote_metadata_truncated')
        footnotes.append({'id': ref, 'text': content[:1000] if content else None, 'origin': 'linked_id', 'status': 'resolved' if len(targets) == 1 else 'unknown'})
    for row_no, group in row_groups.items():
        if group == 'tfoot':
            footnotes.append({'id': f'{table_id}-footrow-{row_no}', 'text': ' | '.join(c['text'] for c in all_cells if c['row'] == row_no), 'origin': 'tfoot', 'status': 'resolved'})
    if len(refs) > MAX_FOOTNOTES:
        warnings.append('footnote_metadata_limit_exceeded')
    parent = table.parent
    while parent and parent.tag != 'table':
        parent = parent.parent
    column_count = max((column for row, column in grid), default=0)
    if any((row, column) not in grid for row in range(1, min(len(rows), MAX_ROWS) + 1)
           for column in range(1, column_count + 1)):
        warnings.append('non_rectangular_grid')
    return {'table_id': table_id, 'structure_status': 'unknown' if warnings else 'parsed',
            'caption': caption or None, 'unit': table_unit, 'unit_status': table_unit_status,
            'unit_evidence': unit_evidence, 'headers': headers, 'cells': all_cells,
            'currency': currency, 'currency_status': currency_status, 'currency_evidence': currency_evidence,
            'row_count': len(rows), 'column_count': column_count, 'footnotes': footnotes,
            'warnings': sorted(set(warnings)), 'parent_table_id': table_ids.get(id(parent)) if parent else None,
            '_grid': grid, '_rows': rows}


@dataclass
class HtmlDocument:
    text: str
    title: str | None
    paragraphs: list[Paragraph]


def parse_html_source(data: bytes, *, deadline=None) -> HtmlDocument:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError('HTML 解析已超过任务总时限')
    try:
        html = data.decode('utf-8')
        encoding_warning = False
    except UnicodeDecodeError:
        html = data.decode('utf-8', errors='replace')
        encoding_warning = True
    parser = _DOMParser(deadline)
    parser.feed(html)
    parser.close()
    tables = [node for node in walk(parser.root) if node.tag == 'table']
    table_ids = {id(node): f'T{index}' for index, node in enumerate(tables, 1)}
    id_index = {}
    for node in walk(parser.root):
        if node.attrs.get('id'):
            id_index.setdefault(node.attrs['id'], []).append(node)
    models = {id(table): _table_model(table, table_ids[id(table)], table_ids, id_index, deadline) for table in tables}
    if encoding_warning:
        for model in models.values():
            model['structure_status'] = 'unknown'
            model['warnings'] = sorted(set(model['warnings'] + ['invalid_utf8_text']))
    pieces = []
    buffer = []
    extracted_chars = 0
    # Repeated header context must not turn a small hostile input into an
    # unbounded text/metadata expansion. Oversize extraction is rejected.
    max_extracted_chars = max(250000, len(data) * 12)
    def add_piece(text, metadata):
        nonlocal extracted_chars
        extracted_chars += len(text)
        if extracted_chars > max_extracted_chars:
            raise HtmlParseError('HTML 表头上下文展开超过解析预算')
        pieces.append((text, metadata))
    def flush():
        text = _clean(''.join(buffer))
        if text:
            add_piece(text, {'format': 'html', 'parser': 'html_table_v1', 'tables': []})
        buffer.clear()
    def emit_table(node):
        model = models[id(node)]
        cells = {cell['cell_id']: cell for cell in model['cells']}
        header_lines = []
        for row in sorted({h['row'] for h in model['headers'] if h['header_role'] == 'column'}):
            header_lines.append(f"表头第{row}行：" + ' | '.join(h['text'] for h in model['headers'] if h['row'] == row and h['header_role'] == 'column'))
        for row_no, (row_node, _) in enumerate(model['_rows'], 1):
            selected_ids = list(dict.fromkeys(model['_grid'].get((row_no, col)) for col in range(1, model['column_count'] + 1)))
            selected = [cells[key] for key in selected_ids if key in cells]
            values = [cells[key]['text'] if key in cells else '' for key in [model['_grid'].get((row_no, col)) for col in range(1, model['column_count'] + 1)]]
            # Rows beyond metadata limits remain readable, but are explicitly unstructured.
            raw_cells = [child for child in row_node.children if isinstance(child, Node) and child.tag in {'td', 'th'}]
            if row_no > MAX_ROWS or len([cell for cell in selected if cell['row'] == row_no]) != len(raw_cells):
                values = [_clean(''.join(_text(child, table_ids) for child in cell.children)) for cell in raw_cells]
            metadata = {key: value for key, value in model.items() if not key.startswith('_') and key != 'cells'}
            metadata.update(cells=selected, row_indices=[row_no])
            context = [f"[表格 {model['table_id']}" + (f"｜{model['caption']}" if model['caption'] else '') + ']',
                       *([f"单位：{model['unit']}"] if model['unit'] else []), *header_lines,
                       f"第{row_no}行：" + ' | '.join(values)]
            for note in model['footnotes']:
                if note['text']:
                    context.append(f"脚注[{note['id']}]：{note['text']}")
            add_piece('\n'.join(context), {'format': 'html', 'parser': 'html_table_v1', 'tables': [metadata]})
            for child in row_node.children:
                if isinstance(child, Node):
                    for nested in walk(child):
                        if nested.tag == 'table' and models[id(nested)]['parent_table_id'] == model['table_id']:
                            emit_table(nested)
        if not model['_rows']:
            add_piece(f"[表格 {model['table_id']}] " + _clean(''.join(_text(c, table_ids) for c in node.children)),
                      {'format': 'html', 'parser': 'html_table_v1', 'tables': [{k: v for k, v in model.items() if not k.startswith('_')}] })
    def render(node):
        if isinstance(node, str):
            buffer.append(node)
        elif node.tag == 'table':
            flush()
            emit_table(node)
        elif node.tag in BLOCKS:
            flush()
            for child in node.children:
                render(child)
            flush()
        elif node.tag in {'sup', 'sub'}:
            buffer.append(_text(node))
        else:
            for child in node.children:
                render(child)
    render(parser.root)
    flush()
    paragraphs = []
    offset = 0
    raw_hash = hashlib.sha256(data).hexdigest()
    for text, metadata in pieces:
        metadata.update(parser_version='html_table_v1', content_sha256=raw_hash,
                        identity_kind='raw_material', raw_snapshot_saved=False,
                        table_structure='parsed' if metadata['tables'] and all(t['structure_status'] == 'parsed' for t in metadata['tables'])
                        else 'unknown' if metadata['tables'] else 'not_present')
        if encoding_warning:
            metadata['warnings'] = ['invalid_utf8_text']
        paragraphs.append(Paragraph(None, len(paragraphs) + 1, offset, offset + len(text), text, metadata=metadata))
        offset += len(text) + 2
    title_match = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
    title = unescape(re.sub(r'<[^>]+>', '', title_match.group(1))).strip()[:120] if title_match else None
    return HtmlDocument('\n\n'.join(text for text, _ in pieces), title, paragraphs)
