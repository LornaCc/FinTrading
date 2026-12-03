"""Evidence views are projections; JSON Pointer always addresses the stored original.

Keep source text ahead of repeated geometry/cell metadata. These views never
infer headers, units, or links across chunks: every table field comes from the
selected chunk's parser metadata and carries its original payload path.
"""
import json


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def is_chunk(value):
    return isinstance(value, dict) and 'chunk_id' in value and isinstance(value.get('text'), str)


def chunk_view(chunk, path, source_id=None):
    """A lossless text view; metadata remains reachable under original_path."""
    view = {key: chunk[key] for key in ('chunk_id', 'page', 'paragraph', 'text') if key in chunk}
    if source_id is not None:
        view['source_id'] = source_id
    elif 'source_id' in chunk:
        view['source_id'] = chunk['source_id']
    view['original_path'] = path
    tables = []
    metadata = chunk.get('metadata')
    raw_tables = metadata.get('tables') if isinstance(metadata, dict) else None
    for index, table in enumerate(raw_tables if isinstance(raw_tables, list) else []):
        if not isinstance(table, dict):
            continue
        table_path = f'{path}/metadata/tables/{index}'
        item = {key: table[key] for key in ('table_id', 'page', 'caption', 'unit',
                'unit_status', 'currency', 'currency_status', 'structure_status') if key in table}
        item['original_path'] = table_path
        # Exact parser records, including their own page/origin; never borrow a
        # neighboring table's heading or promote an unknown unit to explicit.
        for key in ('caption_evidence', 'unit_evidence', 'currency_evidence'):
            if table.get(key):
                item[key] = table[key]
        headers = []
        raw_headers = table.get('headers')
        for header_index, header in enumerate(raw_headers if isinstance(raw_headers, list) else []):
            if isinstance(header, dict):
                record = {key: header[key] for key in ('cell_id', 'row', 'column', 'text', 'page') if key in header}
                record['original_path'] = f'{table_path}/headers/{header_index}'
                headers.append(record)
        if headers:
            item['headers'] = headers
        tables.append(item)
    if tables:
        view['table_context'] = tables
    if metadata:
        view['metadata_path'] = f'{path}/metadata'
        view['metadata_omitted'] = True
    return view


def bounded_chunk_view(chunk, path, budget, source_id=None):
    """Never cut a number or silently represent part of a record as complete."""
    view = chunk_view(chunk, path, source_id)
    if len(_encoded(view)) <= budget:
        return view
    # The body is first priority; rich headers can be read by their real path.
    view.pop('table_context', None)
    if len(_encoded(view)) <= budget:
        return view
    view.pop('text', None)
    view.update(text_path=f'{path}/text', text_characters=len(chunk['text']),
                needs_narrower_path=True,
                note='正文超过本次展示预算；请按text_path分页读取，未返回部分正文。')
    return view if len(_encoded(view)) <= budget else None


def evidence_preview(payload, budget, *, path='', target_first=True, chunk_offset=0):
    """Project a read_source payload without changing its stored chunks order."""
    if not isinstance(payload, dict) or not isinstance(payload.get('chunks'), list):
        return None
    view = {key: payload[key] for key in ('ok', 'source_id', 'source_name', 'publish_date',
            'url', 'anchor_chunk_id', 'read_count', 'read_budget') if key in payload}
    # Text for every selected block takes precedence over supplementary metadata.
    view['chunks'] = []
    indexed = list(enumerate(payload['chunks']))
    originals = {f'{path}/chunks/{index + chunk_offset}': chunk for index, chunk in indexed}
    links = payload.get('table_continuations', [])
    linked_headers = {link['header_chunk_id'] for link in links if link.get('status') == 'confirmed'}
    if target_first:
        anchor = payload.get('anchor_chunk_id')
        def priority(pair):
            chunk_id = pair[1].get('chunk_id') if isinstance(pair[1], dict) else None
            return 0 if chunk_id == anchor else 1 if chunk_id in linked_headers else 2
        indexed.sort(key=priority)
    for index, chunk in indexed:
        if not is_chunk(chunk):
            continue
        original_path = f'{path}/chunks/{index + chunk_offset}'
        body = {key: chunk[key] for key in ('chunk_id', 'page', 'paragraph', 'text') if key in chunk}
        body.update(source_id=payload.get('source_id'), original_path=original_path)
        if chunk.get('metadata'):
            body.update(metadata_path=f'{original_path}/metadata', metadata_omitted=True)
        proposed = {**view, 'chunks': [*view['chunks'], body]}
        if len(_encoded(proposed)) > budget:
            body = bounded_chunk_view(chunk, original_path,
                                      budget - len(_encoded(view)) - 20, payload.get('source_id'))
            if body is None:
                break
        view['chunks'].append(body)
    # Only after all fitting bodies are present do exact headers/units get room.
    for body in view['chunks']:
        full = chunk_view(originals[body['original_path']], body['original_path'], payload.get('source_id'))
        if 'table_context' in full:
            body['table_context'] = full['table_context']
            if len(_encoded(view)) > budget:
                body.pop('table_context')
    view['shown_chunks'] = len(view['chunks'])
    view['total_chunks'] = len(payload['chunks'])
    # Reserve these two counters inside the caller's budget as well.
    while view['chunks'] and len(_encoded(view)) > budget:
        view['chunks'].pop()
        view['shown_chunks'] = len(view['chunks'])
    bodies = {chunk['chunk_id'] for chunk in view['chunks'] if 'text' in chunk}
    for link in links:
        if (link['chunk_id'] in bodies and
                (link.get('status') != 'confirmed' or link.get('header_chunk_id') in bodies)):
            proposed = {**view, 'table_continuations': [*view.get('table_continuations', []), link]}
            if len(_encoded(proposed)) <= budget:
                view = proposed
    return view


def source_location(payload, path):
    """Bind scalar /chunks/N/text reads to the same original chunk identity."""
    parts = path.split('/')
    if (not isinstance(payload, dict) or len(parts) < 3 or parts[1] != 'chunks'
            or not parts[2].isdigit() or not isinstance(payload.get('chunks'), list)):
        return None
    index = int(parts[2])
    if index >= len(payload['chunks']) or not is_chunk(payload['chunks'][index]):
        return None
    chunk = payload['chunks'][index]
    return {**{key: chunk[key] for key in ('chunk_id', 'page', 'paragraph') if key in chunk},
            'source_id': payload.get('source_id'), 'original_path': f'/chunks/{index}'}
