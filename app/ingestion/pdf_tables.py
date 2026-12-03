"""Conservative, page-local financial table extraction from PDF geometry.

Coordinates use PDF points from the top-left of the page. Cell text is never
parsed into a number, repaired, or filled from a neighbouring cell/page.
"""
import re
import time
from bisect import bisect_right

from .html_tables import (_currency_evidence, _resolve_units, _unit_evidence,
                          INLINE_UNIT)

MAX_PAGE_CHARS = 150000
MAX_PAGE_EDGES = 4000
MAX_TABLES_PER_PAGE = 40
MAX_ROWS = 1000
MAX_COLUMNS = 40
MAX_CELLS = 10000
MAX_CELL_CHARS = 10000
MAX_HEADERS = 160
PERIOD = re.compile(r'(?:19|20)\d{2}(?:\s*年(?:度)?)?|本期|上期|本年|上年|当期|期末|期初|current\s+year|prior\s+year', re.I)
LABEL = re.compile(r'^(?:项目|科目|指标|项目名称|item|items|metric|description|particulars)$', re.I)
NUMBER = re.compile(r'^[（(]?[+\-−]?\d[\d,，]*(?:\.\d+)?(?:\s*[%％])?[）)]?$')
PER_SHARE_UNIT = re.compile(r'[（(]\s*((?:人民币|CNY|RMB|USD|美元)?\s*元\s*/\s*股)\s*[）)]', re.I)


class PdfLayoutLimitError(Exception):
    pass


def check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError('PDF 解析已超过任务总时限')


def box(value):
    return [round(float(v), 3) for v in value]


def _inside(obj, bbox):
    x, y = (obj['x0'] + obj['x1']) / 2, (obj['top'] + obj['bottom']) / 2
    return bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]


def _clean(value):
    # Preserve line boundaries inside cells: "1\n00" must not become "100".
    return re.sub(r'[ \t\r\f\v\u3000]+', ' ', value or '').strip()


def _units(text, origin):
    evidence = _unit_evidence(text, origin)
    evidence.extend({'unit': re.sub(r'\s+', '', match.group(1)), 'text': match.group(0), 'origin': origin}
                    for match in PER_SHARE_UNIT.finditer(text))
    return evidence


def _lines(words):
    lines = []
    for word in sorted(words, key=lambda w: (w['top'], w['x0'])):
        if not lines or abs(word['top'] - lines[-1]['top']) > 3:
            lines.append({'top': word['top'], 'words': [word]})
        else:
            lines[-1]['words'].append(word)
    result = []
    for line in lines:
        items = sorted(line['words'], key=lambda w: w['x0'])
        result.append({'text': ' '.join(w['text'] for w in items),
                       'words': items,
                       'bbox': box((min(w['x0'] for w in items), min(w['top'] for w in items),
                                    max(w['x1'] for w in items), max(w['bottom'] for w in items))),
                       'wide_gap': any(b['x0'] - a['x1'] > 120 for a, b in zip(items, items[1:]))})
    return result


def _overlaps(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _context(lines, bbox, all_boxes, page_no):
    candidates = [line for line in lines if 0 <= bbox[1] - line['bbox'][3] <= 60
                  and line['bbox'][2] >= bbox[0] and line['bbox'][0] <= bbox[2]
                  and not any(_overlaps(line['bbox'], other) for other in all_boxes)]
    # Stop at a large gap; do not reach through a preceding table for its unit.
    selected, bottom = [], bbox[1]
    for line in reversed(candidates):
        if bottom - line['bbox'][3] > (48 if not selected else 28) or len(line['text']) > 250 or len(selected) >= 3:
            break
        if any(other[3] <= bottom and other[3] >= line['bbox'][3]
               and _overlaps((bbox[0], line['bbox'][1], bbox[2], bottom), other)
               for other in all_boxes if other != bbox):
            break
        selected.insert(0, line)
        bottom = line['bbox'][1]
    evidence = [{'text': line['text'], 'page': page_no, 'bbox': line['bbox'],
                 'origin': 'preceding_text_same_page'} for line in selected]
    return evidence


def _is_data_row(cells):
    nonempty = [c for c in cells if c['text']]
    return bool(len(nonempty) >= 2 and re.search(r'[A-Za-z\u4e00-\u9fff]', nonempty[0]['text'])
                and not LABEL.fullmatch(nonempty[0]['text'])
                and not PERIOD.fullmatch(nonempty[0]['text'])
                and any(NUMBER.fullmatch(c['text']) for c in nonempty[1:]))


def _text_candidates(page, lines, deadline):
    """Constrain alignment inference to an explicit financial header and rows.

    Whole-page text inference can merge a title, a label and the first numeric
    column. Cropping first keeps those unrelated aligned words out of the grid.
    """
    candidates = []
    covered_bottom = -1
    for index, line in enumerate(lines):
        if line['bbox'][1] <= covered_bottom:
            continue
        words = line['words']
        has_label = any(LABEL.fullmatch(w['text']) for w in words)
        has_periods = sum(bool(PERIOD.search(w['text'])) for w in words)
        if not ((has_label and has_periods) or has_periods >= 2):
            continue
        region = [line]
        for following in lines[index + 1:]:
            previous = region[-1]['bbox']
            if following['bbox'][1] - previous[3] > max(24, (previous[3] - previous[1]) * 2.5):
                break
            numeric = any(NUMBER.fullmatch(w['text']) for w in following['words'])
            more_header = any(PERIOD.search(w['text']) or LABEL.fullmatch(w['text']) for w in following['words'])
            if not numeric and not more_header:
                break
            region.append(following)
        if len(region) < 3:
            continue
        check_deadline(deadline)
        bbox = (max(float(page.bbox[0]), min(item['bbox'][0] for item in region) - 1),
                max(float(page.bbox[1]), region[0]['bbox'][1] - 1),
                min(float(page.bbox[2]), max(item['bbox'][2] for item in region) + 1),
                min(float(page.bbox[3]), region[-1]['bbox'][3] + 1))
        cropped = page.crop(bbox)
        candidates.extend((table, 'text_alignment') for table in cropped.find_tables({
            'vertical_strategy': 'text', 'horizontal_strategy': 'text',
            'min_words_vertical': 3, 'min_words_horizontal': 1,
            'text_x_tolerance': 2, 'text_y_tolerance': 2,
            'snap_tolerance': 2, 'intersection_tolerance': 2}))
        covered_bottom = bbox[3]
        if len(candidates) > MAX_TABLES_PER_PAGE:
            raise PdfLayoutLimitError('PDF 单页表格数超过解析预算')
    return candidates


def _model(table, page_no, ordinal, strategy, lines, all_boxes, deadline):
    check_deadline(deadline)
    if len(table.cells) > MAX_CELLS:
        raise PdfLayoutLimitError('PDF 单表单元格数超过解析预算')
    matrix = table.extract(x_tolerance=2, y_tolerance=2)
    if len(matrix) < 2 or max((len(row) for row in matrix), default=0) < 2:
        return None
    if len(matrix) > MAX_ROWS or max(len(row) for row in matrix) > MAX_COLUMNS:
        raise PdfLayoutLimitError('PDF 表格行列数超过解析预算')
    xs = sorted({float(b[0]) for b in table.cells} | {float(b[2]) for b in table.cells})
    ys = sorted({float(b[1]) for b in table.cells} | {float(b[3]) for b in table.cells})
    if len(xs) - 1 > MAX_COLUMNS or len(ys) - 1 > MAX_ROWS:
        raise PdfLayoutLimitError('PDF 表格几何网格超过解析预算')
    table_id = f'P{page_no}-T{ordinal}'
    cells, grid, warnings = [], {}, []
    for row_index, row in enumerate(table.rows):
        check_deadline(deadline)
        for col_index, bbox in enumerate(row.cells):
            if bbox is None:
                continue
            text = _clean(matrix[row_index][col_index])
            if len(text) > MAX_CELL_CHARS:
                raise PdfLayoutLimitError('PDF 单元格文本超过解析预算')
            row_no, column = ys.index(bbox[1]) + 1, xs.index(bbox[0]) + 1
            rowspan, colspan = ys.index(bbox[3]) - row_no + 1, xs.index(bbox[2]) - column + 1
            cell_id = f'{table_id}-R{row_no}-C{column}'
            cell = {'cell_id': cell_id, 'row': row_no, 'column': column,
                    'text': text, 'value_text': text, 'rowspan': rowspan, 'colspan': colspan,
                    'tag': 'td', 'scope': 'auto', 'is_header': False, 'header_role': None,
                    'row_group': 'tbody', 'header_ids': [], 'footnote_refs': [],
                    'nested_table_ids': [], 'unit': None, 'unit_status': 'unknown',
                    'page': page_no, 'bbox': box(bbox), 'geometry_source': strategy}
            cells.append(cell)
            for r in range(row_no, row_no + rowspan):
                for c in range(column, column + colspan):
                    if (r, c) in grid:
                        warnings.append('overlapping_cells')
                    grid[r, c] = cell_id
    row_count, column_count = len(ys) - 1, len(xs) - 1
    by_id = {cell['cell_id']: cell for cell in cells}
    # Bucket glyphs through the grid once, rather than scanning the whole page
    # for each cell. This matters on several-hundred-page annual reports.
    numeric_glyphs = {}
    for char in table.page.chars:
        if not re.search(r'\d', char.get('text', '')):
            continue
        x, y = (char['x0'] + char['x1']) / 2, (char['top'] + char['bottom']) / 2
        cell_id = grid.get((bisect_right(ys, y), bisect_right(xs, x)))
        if cell_id:
            numeric_glyphs.setdefault(cell_id, []).append(char)
    # A raised small footnote can be concatenated with an amount (100 -> 1001).
    # Preserve the extraction, but make that table ineligible for verification.
    for cell_id, glyphs in numeric_glyphs.items():
        if len(glyphs) < 2:
            continue
        sizes = [float(char.get('size', 0)) for char in glyphs]
        bottoms = [float(char['bottom']) for char in glyphs]
        if (max(sizes) and min(sizes) < max(sizes) * .85
                or max(bottoms) - min(bottoms) > max(1.5, max(sizes) * .15)):
            by_id[cell_id]['warnings'] = ['unresolved_superscript_or_subscript']
            warnings.append('unresolved_superscript_or_subscript')
    rows = {r: [by_id[key] for key in dict.fromkeys(grid.get((r, c)) for c in range(1, column_count + 1)) if key]
            for r in range(1, row_count + 1)}
    data_rows = [r for r, items in rows.items() if _is_data_row(items)]
    if not data_rows:
        return None
    first_data = data_rows[0]
    header_rows = [r for r in range(1, first_data) if any(LABEL.fullmatch(c['text']) for c in rows[r])
                   or sum(bool(PERIOD.search(c['text'])) for c in rows[r]) >= 2]
    # Text-alignment candidates have no physical borders. Require several
    # numeric rows and explicit column labels before treating one as a table.
    if strategy == 'text_alignment' and (len(data_rows) < 2 or not header_rows):
        return None
    if not header_rows:
        warnings.append('column_headers_not_identified')
    else:
        for cell in cells:
            if min(header_rows) <= cell['row'] < first_data and cell['text']:
                cell.update(tag='th', is_header=True, header_role='column', row_group='thead', scope='col')
    headers = [cell for cell in cells if cell['is_header']]
    if len(headers) > MAX_HEADERS:
        raise PdfLayoutLimitError('PDF 表头数超过解析预算')
    # A global grid can contain extra boundaries from another row. A numerical
    # cell spanning those empty subdivisions is safe only if it does not span
    # distinct column headers (e.g. two reporting periods).
    for cell in cells:
        if not NUMBER.fullmatch(cell['text']) or cell['is_header']:
            continue
        intersecting = [h for h in headers if h['row'] < cell['row']
                        and h['column'] < cell['column'] + cell['colspan']
                        and cell['column'] < h['column'] + h['colspan']]
        last_header_row = max((h['row'] for h in intersecting), default=0)
        leaf_headers = [h for h in intersecting if h['row'] == last_header_row]
        if cell['rowspan'] > 1 or (cell['colspan'] > 1 and len(leaf_headers) > 1):
            warnings.append('numeric_cell_spans_multiple_positions')
    if any((r, c) not in grid for r in range(1, row_count + 1) for c in range(1, column_count + 1)):
        warnings.append('non_rectangular_grid')
    if strategy == 'text_alignment' and any(re.search(r'\d', rows[r][0]['text']) for r in data_rows):
        warnings.append('label_and_numeric_value_share_cell')
    bbox = box(table.bbox)
    context = _context(lines, bbox, all_boxes, page_no)
    caption_lines = [item['text'] for item in context if not _units(item['text'], 'caption')
                     and not _currency_evidence(item['text'], [], 'caption')]
    caption = ' '.join(caption_lines) or None
    unit_evidence, currency_evidence = [], []
    for item in context:
        units = _units(item['text'], item['origin'])
        for evidence in units:
            evidence.update(page=page_no, bbox=item['bbox'])
        unit_evidence.extend(units)
        currency_evidence.extend({**e, 'page': page_no, 'bbox': item['bbox']}
                                 for e in _currency_evidence(item['text'], units, item['origin']))
    # A full-width unit label inside the table is global; a per-column unit is not.
    for header in headers:
        if header['colspan'] == column_count:
            units = _units(header['text'], 'table_header')
            unit_evidence.extend({**e, 'page': page_no, 'bbox': header['bbox']} for e in units)
            currency_evidence.extend({**e, 'page': page_no, 'bbox': header['bbox']}
                                     for e in _currency_evidence(header['text'], units, 'table_header'))
    unit, unit_status = _resolve_units(unit_evidence)
    currencies = sorted({e['currency'] for e in currency_evidence})
    currency = currencies[0] if len(currencies) == 1 else None
    currency_status = 'explicit' if len(currencies) == 1 else 'conflict' if currencies else 'unknown'
    for cell in cells:
        relevant = [h for h in headers if h['cell_id'] != cell['cell_id'] and h['row'] < cell['row']
                    and h['column'] <= cell['column'] < h['column'] + h['colspan']]
        cell['header_ids'] = [h['cell_id'] for h in relevant]
        own_unit = INLINE_UNIT.fullmatch(cell['value_text'])
        header_units = [{**e, 'page': page_no, 'bbox': h['bbox']} for h in relevant for e in _units(h['text'], 'header')]
        row_labels = [c for c in rows[cell['row']] if c['column'] < cell['column']
                      and re.search(r'[A-Za-z\u4e00-\u9fff]', c['text']) and not NUMBER.fullmatch(c['text'])]
        nearest_label = max(row_labels, key=lambda c: c['column']) if row_labels else None
        row_units = ([{**e, 'page': page_no, 'bbox': nearest_label['bbox']}
                      for e in _units(nearest_label['text'], 'row_label')] if nearest_label else [])
        if own_unit:
            cell.update(unit=own_unit.group(1).strip(), unit_status='explicit', unit_origin='cell')
        elif header_units or row_units:
            own, status = _resolve_units(header_units + row_units)
            cell.update(unit=own, unit_status=status, unit_origin='row_label' if row_units else 'header',
                        unit_evidence=header_units + row_units)
        else:
            cell.update(unit=unit, unit_status=unit_status, unit_origin='table' if unit else 'unknown')
    return {'table_id': table_id, 'structure_status': 'unknown' if warnings else 'parsed',
            'caption': caption, 'caption_evidence': context, 'unit': unit, 'unit_status': unit_status,
            'unit_evidence': unit_evidence, 'currency': currency, 'currency_status': currency_status,
            'currency_evidence': currency_evidence, 'headers': headers, 'cells': cells,
            'row_count': row_count, 'column_count': column_count, 'footnotes': [],
            'column_edges': [round(x, 3) for x in xs],
            'warnings': sorted(set(warnings)), 'parent_table_id': None,
            'page': page_no, 'bbox': bbox, 'geometry_source': strategy,
            'coordinate_system': 'pdf_points_top_left', '_rows': rows, '_ys': ys}


def _table_pieces(model):
    headers = []
    for row_no in sorted({h['row'] for h in model['headers']}):
        headers.append(f'表头第{row_no}行：' + ' | '.join(h['text'] for h in model['headers'] if h['row'] == row_no))
    pieces = []
    for row_no, selected in model['_rows'].items():
        if not any(c['text'] for c in selected):
            continue
        context = [f"[表格 {model['table_id']}" + (f"｜{model['caption']}" if model['caption'] else '') + ']']
        if model['unit']:
            context.append(f"单位：{model['unit']}")
        if model['currency']:
            context.append(f"币种：{model['currency']}")
        if any(cell['is_header'] for cell in selected):
            original_dimensions = (*model['unit_evidence'], *model['currency_evidence'])
            context.extend(dict.fromkeys(item['text'] for item in original_dimensions))
        context.extend(headers)
        row_text = f'第{row_no}行：' + ' | '.join(c['text'] for c in selected)
        context.append(row_text)
        # Only data cells physically starting on this row are copied; spanned
        # labels are referenced in text but never duplicated as new data cells.
        row_cells = [c for c in selected if c['row'] == row_no]
        table = {k: v for k, v in model.items() if not k.startswith('_') and k != 'cells'}
        table.update(cells=row_cells, row_indices=[row_no], row_texts={str(row_no): row_text})
        bbox = [model['bbox'][0], round(model['_ys'][row_no - 1], 3), model['bbox'][2], round(model['_ys'][row_no], 3)]
        pieces.append(('\n'.join(context), {'tables': [table], 'bbox': bbox,
                       'table_structure': model['structure_status'], 'warnings': model['warnings'],
                       'block_type': 'table_row'}, bbox))
    return pieces


def extract_page_layout(page, page_no, *, deadline=None):
    """Return (ordered text/metadata pieces, table count, page warnings)."""
    check_deadline(deadline)
    if len(page.chars) > MAX_PAGE_CHARS:
        raise PdfLayoutLimitError('PDF 单页字符数超过解析预算')
    geometry_within_budget = len(page.edges) <= MAX_PAGE_EDGES
    words = page.extract_words(x_tolerance=2, y_tolerance=3, use_text_flow=False)
    check_deadline(deadline)
    lines = _lines(words)
    warnings = []
    if not geometry_within_budget:
        warnings.append('table_geometry_budget_exceeded')
    if not words:
        return [], 0, ['image_without_text_ocr_required' if page.images else 'empty_or_unreadable_page']
    if page.images:
        warnings.append('embedded_images_not_ocr_processed')
    if any(not char.get('upright', True) for char in page.chars):
        warnings.append('rotated_text_layout_not_supported')
    candidates = [(table, 'ruled_lines') for table in page.find_tables({
        'vertical_strategy': 'lines', 'horizontal_strategy': 'lines',
        'snap_tolerance': 2, 'join_tolerance': 2, 'intersection_tolerance': 2,
        'text_x_tolerance': 2, 'text_y_tolerance': 2})] if geometry_within_budget else []
    check_deadline(deadline)
    # Avoid applying inferred separators to a page already containing a ruled
    # table; this prevents the same numbers being parsed twice under two grids.
    if geometry_within_budget and not candidates and len(lines) >= 3:
        candidates = _text_candidates(page, lines, deadline)
    check_deadline(deadline)
    if len(candidates) > MAX_TABLES_PER_PAGE:
        raise PdfLayoutLimitError('PDF 单页表格数超过解析预算')
    all_boxes = [box(t.bbox) for t, _ in candidates]
    models = []
    for table, strategy in sorted(candidates, key=lambda pair: (pair[0].bbox[1], pair[0].bbox[0])):
        model = _model(table, page_no, len(models) + 1, strategy, lines, all_boxes, deadline)
        if model:
            if any(_overlaps(model['bbox'], previous['bbox']) for previous in models):
                warnings.append('overlapping_table_candidate_not_parsed')
                continue
            models.append(model)
        else:
            warnings.append('unconfirmed_text_alignment_table' if strategy == 'text_alignment' else 'table_candidate_not_parsed')
    boxes = [model['bbox'] for model in models]
    body_lines = _lines([word for word in words if not any(_inside(word, bbox) for bbox in boxes)])
    pieces = [piece for model in models for piece in _table_pieces(model)]
    buffer = []
    def flush():
        if buffer:
            bbox = [min(line['bbox'][0] for line in buffer), buffer[0]['bbox'][1],
                    max(line['bbox'][2] for line in buffer), buffer[-1]['bbox'][3]]
            pieces.append(('\n'.join(line['text'] for line in buffer),
                           {'tables': [], 'bbox': bbox, 'table_structure': 'unknown',
                            'warnings': [], 'block_type': 'text'}, bbox))
            buffer.clear()
    for line in body_lines:
        check_deadline(deadline)
        if line['wide_gap']:
            warnings.append('multiple_column_text_order_not_resolved')
        if buffer:
            previous = buffer[-1]['bbox']
            gap = line['bbox'][1] - previous[3]
            crosses_table = any(previous[3] <= bbox[1] < line['bbox'][1] for bbox in boxes)
            if gap > max(8, (previous[3] - previous[1]) * .8) or crosses_table or line['wide_gap'] or buffer[-1]['wide_gap']:
                flush()
        buffer.append(line)
    flush()
    return sorted(pieces, key=lambda piece: (piece[2][1], piece[2][0])), len(models), sorted(set(warnings))
