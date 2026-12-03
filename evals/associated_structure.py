"""One-hop structure-only follow-up reads, independent of questions and gold.

Rules are fixed before evaluation: explicit header-cell references, complementary
columns in an explicitly shared table row, named explicit section references,
and named explicit table continuations with an identical column signature.
No body/value text, neighboring-page heuristic, query or answer field is read.

Optional future parser contracts (absent metadata produces no inferred link):
* metadata.section={section_id,name,role:'heading'} and metadata.section_refs
  entries {explicit:true,relation:'section_header',section_id,section_name}.
* table.continuation={explicit:true,relation:'continues_table',target_table_id,
  target_page,table_name,column_signature:<column_signature(table)>}.
Those references must point to unique parsed structures in the same source.
"""
from collections import defaultdict
import json
import unicodedata


SELECTOR_VERSION = 'structure-association-v1'
RULE_PRIORITY = {'explicit_header_cell': 0, 'same_table_row_columns': 1,
                 'explicit_named_section': 2, 'explicit_named_continuation': 3}


def _name(value):
    return ''.join(unicodedata.normalize('NFKC', value).split()).casefold() if isinstance(value, str) else ''


def _positive(value):
    return type(value) is int and value > 0


def _cell(cell):
    return (isinstance(cell, dict) and isinstance(cell.get('cell_id'), str)
            and bool(cell['cell_id']) and _positive(cell.get('row')) and _positive(cell.get('column'))
            and _positive(cell.get('rowspan', 1)) and _positive(cell.get('colspan', 1)))


def column_signature(table):
    """Only column-header structure/labels, never any data-cell values."""
    headers = table.get('headers')
    if not isinstance(headers, list) or not headers or any(not _cell(header) for header in headers):
        return None
    result = [{'row': header['row'], 'column': header['column'],
               'rowspan': header.get('rowspan', 1), 'colspan': header.get('colspan', 1),
               'text': _name(header.get('text'))} for header in headers]
    if any(not header['text'] for header in result):
        return None
    return sorted(result, key=lambda header: (header['row'], header['column'], header['text']))


def _owned_cells(node):
    table = node['table']
    cells = table.get('cells')
    if not isinstance(cells, list):
        return []
    rows = table.get('row_indices')
    return [cell for cell in cells if _cell(cell) and
            (rows is None or (isinstance(rows, list) and cell['row'] in rows))
            and cell.get('page', node['page']) == node['page']]


def _header_cells(node):
    headers = node['table'].get('headers')
    known = {header['cell_id'] for header in headers if _cell(header)} if isinstance(headers, list) else set()
    return [cell for cell in _owned_cells(node) if cell.get('is_header') is True or cell['cell_id'] in known]


def _data_cells(node):
    headers = {cell['cell_id'] for cell in _header_cells(node)}
    return [cell for cell in _owned_cells(node) if cell['cell_id'] not in headers and not cell.get('is_header')]


def select_associated_chunks(chunk_rows, *, hit_chunk_ids, read_chunk_ids=(),
                             source_scope=None, max_extra_reads=4):
    if type(max_extra_reads) is not int or not 0 <= max_extra_reads <= 20:
        raise ValueError('max_extra_reads must be an integer from 0 to 20')
    rows = [dict(row) for row in chunk_rows]
    scope = set(source_scope) if source_scope is not None else {row.get('source_id') for row in rows}
    # Retrieval hits/structure anchors do not prove that a body was read. The
    # caller supplies the actual read set separately (the SQLite wrapper's
    # convenience default is appropriate only for its initial read anchors).
    hits, read = set(hit_chunk_ids), set(read_chunk_ids)
    rejected, satisfied, edges = [], [], {}
    chunks, nodes, groups = {}, [], defaultdict(list)

    def reject(reason, origin=None, target=None, evidence=None):
        rejected.append({'from_chunk_id': origin, 'chunk_id': target,
                         'reason': reason, 'evidence': evidence or {}})

    for row in rows:
        chunk_id = row.get('chunk_id', row.get('id'))
        if type(chunk_id) is not int or row.get('source_id') not in scope:
            if chunk_id in hits:
                reject('hit_outside_source_scope', chunk_id)
            continue
        if chunk_id in chunks:
            raise ValueError('chunk IDs must be unique in the scoped snapshot')
        try:
            metadata = row.get('metadata')
            if metadata is None:
                metadata = json.loads(row.get('metadata_json') or '{}')
            if not isinstance(metadata, dict):
                raise ValueError('metadata must be an object')
        except (TypeError, ValueError):
            metadata = {}
            reject('invalid_parser_metadata', chunk_id)
        chunks[chunk_id] = {**row, 'chunk_id': chunk_id, 'metadata': metadata}
        tables = metadata.get('tables')
        for index, table in enumerate(tables if isinstance(tables, list) else []):
            if not isinstance(table, dict) or not isinstance(table.get('table_id'), str):
                continue
            identity = {'source_id': row['source_id'], 'table_id': table['table_id'], 'page': row.get('page')}
            if (metadata.get('table_fragment') or table.get('structure_status') != 'parsed'
                    or table.get('page', row.get('page')) != row.get('page')):
                if chunk_id in hits:
                    reject('table_structure_unknown_or_page_mismatch', chunk_id, evidence=identity)
                continue
            node = {'chunk_id': chunk_id, 'source_id': row['source_id'], 'page': row.get('page'),
                    'table': table, 'path': f'/metadata/tables/{index}'}
            nodes.append(node)
            groups[(node['source_id'], table['table_id'], node['page'])].append(node)

    def add(origin, target, relation, evidence):
        if target['source_id'] != origin['source_id'] or target['source_id'] not in scope:
            reject('association_crosses_source_scope', origin['chunk_id'], target['chunk_id'], evidence)
            return
        if target['chunk_id'] in read:
            satisfied.append({'from_chunk_id': origin['chunk_id'], 'chunk_id': target['chunk_id'],
                              'relation': relation, 'evidence': evidence})
            return
        key = target['chunk_id']
        edge = edges.setdefault(key, {'chunk_id': key, 'source_id': target['source_id'], 'page': target.get('page'),
            'from_chunk_ids': [], 'relation': relation, 'evidence': [], 'relations': []})
        edge['from_chunk_ids'] = sorted(set(edge['from_chunk_ids']) | {origin['chunk_id']})
        edge['relations'] = sorted(set(edge['relations']) | {relation}, key=RULE_PRIORITY.get)
        edge['relation'] = edge['relations'][0]
        if evidence not in edge['evidence']:
            edge['evidence'].append(evidence)

    for origin in nodes:
        if origin['chunk_id'] not in hits:
            continue
        table = origin['table']
        group = groups[(origin['source_id'], table['table_id'], origin['page'])]
        names = {_name(node['table'].get('name', node['table'].get('caption'))) for node in group}
        signatures = {json.dumps(signature, sort_keys=True) for node in group
                      if (signature := column_signature(node['table'])) is not None}
        if len(names - {''}) > 1 or len(signatures) > 1:
            reject('same_table_identity_ambiguous', origin['chunk_id'], evidence={
                'table_id': table['table_id'], 'source_id': origin['source_id'], 'page': origin['page']})
            continue
        # Metadata headers are repeated in many fragments. A provider must own
        # the actual header row/cell; repeating a headers array is insufficient.
        for selected in _data_cells(origin):
            references = selected.get('header_ids')
            for header_id in references if isinstance(references, list) else []:
                providers = [node for node in group if any(cell['cell_id'] == header_id for cell in _header_cells(node))]
                evidence = {'table_id': table['table_id'], 'data_cell_id': selected['cell_id'],
                    'header_cell_id': header_id, 'reference_path': origin['path'] + '/cells',
                    'source_page': origin['page'], 'same_source': True, 'same_table_and_page': True}
                if len(providers) == 1:
                    evidence['provider_path'] = providers[0]['path'] + '/cells'
                    add(origin, providers[0], 'explicit_header_cell', evidence)
                else:
                    reject('header_owner_missing_or_nonunique', origin['chunk_id'], evidence=evidence)
            for target in group:
                if target['chunk_id'] == origin['chunk_id']:
                    continue
                own_columns = {column for cell in _data_cells(origin) if cell['row'] == selected['row']
                               for column in range(cell['column'], cell['column'] + cell.get('colspan', 1))}
                complementary = [cell for cell in _data_cells(target) if cell['row'] == selected['row']
                    and not own_columns.intersection(range(cell['column'], cell['column'] + cell.get('colspan', 1)))]
                if complementary:
                    add(origin, target, 'same_table_row_columns', {'table_id': table['table_id'],
                        'row': selected['row'], 'from_columns': sorted(own_columns),
                        'target_cell_ids': sorted(cell['cell_id'] for cell in complementary),
                        'target_columns': sorted(cell['column'] for cell in complementary),
                        'from_path': origin['path'] + '/cells', 'target_path': target['path'] + '/cells',
                        'same_source': True, 'same_table_and_page': True})
        reference = table.get('continuation')
        if reference is not None:
            evidence = {'reference_path': origin['path'] + '/continuation'}
            if (not isinstance(reference, dict) or reference.get('explicit') is not True
                    or reference.get('relation') != 'continues_table'
                    or not _name(reference.get('table_name'))
                    or not isinstance(reference.get('target_table_id'), str) or not reference['target_table_id']
                    or not _positive(reference.get('target_page'))):
                reject('continuation_not_explicit_and_named', origin['chunk_id'], evidence=evidence)
                continue
            target_group = groups.get((origin['source_id'], reference.get('target_table_id'), reference['target_page']), [])
            signatures = [column_signature(node['table']) for node in target_group]
            origin_signature = column_signature(table)
            matching = (bool(target_group) and origin_signature is not None
                and reference.get('column_signature') == origin_signature
                and all(signature == origin_signature for signature in signatures)
                and all(_name(node['table'].get('name', node['table'].get('caption'))) == _name(reference['table_name']) for node in target_group)
                and _name(table.get('name', table.get('caption'))) == _name(reference['table_name'])
                and reference['target_page'] != origin['page'])
            providers = [node for node in target_group if _header_cells(node)]
            if not matching or len(providers) != 1:
                reject('continuation_table_name_signature_or_owner_not_unique', origin['chunk_id'], evidence={**evidence,
                    'target_table_id': reference.get('target_table_id'), 'target_page': reference.get('target_page')})
                continue
            add(origin, providers[0], 'explicit_named_continuation', {**evidence,
                'target_table_id': reference['target_table_id'], 'target_page': reference['target_page'],
                'table_name': reference['table_name'], 'column_signature': origin_signature,
                'target_path': providers[0]['path'], 'same_source': True})

    for chunk_id in sorted(hits):
        origin = chunks.get(chunk_id)
        if origin is None:
            reject('hit_not_in_scoped_snapshot', chunk_id)
            continue
        refs = origin['metadata'].get('section_refs')
        for index, ref in enumerate(refs if isinstance(refs, list) else []):
            evidence = {'reference_path': f'/metadata/section_refs/{index}'}
            if (not isinstance(ref, dict) or ref.get('explicit') is not True
                    or ref.get('relation') != 'section_header' or not ref.get('section_id')
                    or not _name(ref.get('section_name'))):
                reject('section_reference_not_explicit_and_named', chunk_id, evidence=evidence)
                continue
            providers = []
            for target in chunks.values():
                section = target['metadata'].get('section')
                if (target['source_id'] == origin['source_id'] and isinstance(section, dict)
                        and section.get('role') == 'heading' and section.get('section_id') == ref['section_id']
                        and _name(section.get('name')) == _name(ref['section_name'])):
                    providers.append(target)
            if len(providers) != 1:
                reject('section_heading_missing_or_nonunique', chunk_id, evidence=evidence)
                continue
            add(origin, providers[0], 'explicit_named_section', {**evidence,
                'section_id': ref['section_id'], 'section_name': ref['section_name'],
                'target_path': '/metadata/section', 'same_source': True})

    ordered = sorted(edges.values(), key=lambda edge: (RULE_PRIORITY[edge['relation']], edge['source_id'],
                     chunks[edge['chunk_id']].get('seq', edge['chunk_id']), edge['chunk_id']))
    return {'selector_version': SELECTOR_VERSION, 'candidates': ordered[:max_extra_reads],
        'unselected_due_to_cap': ordered[max_extra_reads:], 'rejected': rejected, 'already_satisfied': satisfied,
        'limits': {'max_extra_reads': max_extra_reads, 'one_hop': True, 'source_scope': sorted(scope),
                   'hit_chunk_ids': sorted(hits), 'read_chunk_ids': sorted(read)},
        'ordering': 'relation_priority_then_source_seq_chunk_id',
        'not_used': ['question', 'query', 'gold', 'targets', 'data_cell_values', 'body_text', 'page_adjacency']}


def candidates(conn, initial_chunks, source_scope, *, read_chunk_ids=None, max_extra_reads=4):
    """SQLite convenience wrapper; only the explicit source whitelist is loaded."""
    scope = sorted(set(source_scope))
    initial = [dict(chunk) for chunk in initial_chunks]
    hits = [chunk.get('chunk_id', chunk.get('id')) for chunk in initial]
    if not scope:
        return select_associated_chunks([], hit_chunk_ids=hits,
            read_chunk_ids=read_chunk_ids or (), source_scope=(), max_extra_reads=max_extra_reads)
    rows = conn.execute('SELECT id,source_id,seq,page,metadata_json FROM chunks WHERE source_id IN (' +
                        ','.join('?' for _ in scope) + ') ORDER BY source_id,seq,id', scope).fetchall()
    return select_associated_chunks(rows, hit_chunk_ids=hits,
        read_chunk_ids=hits if read_chunk_ids is None else read_chunk_ids,
        source_scope=scope, max_extra_reads=max_extra_reads)
