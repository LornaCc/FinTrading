"""Synthetic parser contracts for a structure-only, answer-independent selector.

Optional explicit continuation/section fields are tested as contracts, not
claimed to exist in the present PDF parser. No financial gold or cases are read.
"""
import copy
import json
import sqlite3

import pytest

from evals.associated_structure import candidates, column_signature, select_associated_chunks


def cell(identity, row, column, *, header=False, header_ids=()):
    return {'cell_id': identity, 'row': row, 'column': column,
            'is_header': header, 'header_ids': list(header_ids),
            **({'text': 'Label' if column == 1 else 'Period'} if header else {})}


HEADERS = [cell('H1', 1, 1, header=True), cell('H2', 1, 2, header=True)]


def chunk(identity, *, page=7, source='source-a', table_id='table-a', cells=(),
          owned_rows=(), headers=None, name='Named table', status='parsed', seq=None):
    table = {'table_id': table_id, 'page': page, 'caption': name, 'structure_status': status,
             'headers': copy.deepcopy(HEADERS if headers is None else headers),
             'cells': list(cells), 'row_indices': list(owned_rows)}
    return {'id': identity, 'source_id': source, 'page': page, 'seq': identity if seq is None else seq,
            'metadata': {'format': 'pdf', 'tables': [table]}}


def origin(identity=20, **kwargs):
    return chunk(identity, cells=[cell('D2', 4, 2, header_ids=['H2'])], owned_rows=[4], **kwargs)


def heading(identity=10, **kwargs):
    return chunk(identity, cells=copy.deepcopy(HEADERS), owned_rows=[1], **kwargs)


def select(rows, hits=(20,), read=(20,), **kwargs):
    return select_associated_chunks(rows, hit_chunk_ids=hits, read_chunk_ids=read,
                                     source_scope={'source-a'}, **kwargs)


def test_header_link_requires_explicit_reference_and_actual_owned_header_cell():
    repeated_only = chunk(15, cells=[cell('other-row', 3, 2)], owned_rows=[3])
    result = select([origin(), heading(), repeated_only])
    assert [edge['chunk_id'] for edge in result['candidates']] == [10]
    edge = result['candidates'][0]
    assert edge['relation'] == 'explicit_header_cell' and edge['from_chunk_ids'] == [20]
    assert edge['evidence'][0]['header_cell_id'] == 'H2'
    assert edge['evidence'][0]['same_table_and_page']
    assert edge['evidence'][0]['provider_path'] == '/metadata/tables/0/cells'


def test_same_row_only_adds_explicit_complementary_columns():
    label = chunk(21, cells=[cell('row-label', 4, 1)], owned_rows=[4])
    overlapping = chunk(22, cells=[cell('same-column', 4, 2)], owned_rows=[4])
    adjacent = chunk(23, cells=[cell('next-row', 5, 1)], owned_rows=[5])
    result = select([origin(), heading(), label, overlapping, adjacent])
    assert [edge['chunk_id'] for edge in result['candidates']] == [10, 21]
    assert result['candidates'][1]['relation'] == 'same_table_row_columns'
    assert result['candidates'][1]['evidence'][0]['target_columns'] == [1]


@pytest.mark.parametrize('target', [heading(page=8), heading(source='source-b'),
                                  heading(table_id='other-table'), heading(status='unknown')])
def test_same_header_spelling_does_not_cross_page_source_or_table(target):
    result = select([origin(), target])
    assert result['candidates'] == []
    assert any(item['reason'] == 'header_owner_missing_or_nonunique' for item in result['rejected'])


def test_unknown_or_fragmented_origin_never_drives_table_inference():
    unknown = origin(status='unknown')
    assert select([unknown, heading()])['candidates'] == []
    fragmented = origin()
    fragmented['metadata']['table_fragment'] = True
    assert select([fragmented, heading()])['candidates'] == []


def test_repeated_metadata_is_not_an_owned_header_and_duplicate_owner_is_rejected():
    no_owner = chunk(10, cells=[cell('data-only', 9, 2)], owned_rows=[9])
    assert select([origin(), no_owner])['candidates'] == []
    result = select([origin(), heading(10), heading(11)])
    assert result['candidates'] == []
    assert any(item['reason'] == 'header_owner_missing_or_nonunique' for item in result['rejected'])


def test_same_table_id_with_conflicting_name_or_signature_is_ambiguous():
    for changed in ('name', 'signature'):
        target = heading()
        if changed == 'name':
            target['metadata']['tables'][0]['caption'] = 'Unrelated named table'
        else:
            target['metadata']['tables'][0]['headers'][1]['text'] = 'Different column'
        result = select([origin(), target])
        assert result['candidates'] == []
        assert any(item['reason'] == 'same_table_identity_ambiguous' for item in result['rejected'])


def continuation_rows():
    current = origin(page=12, table_id='continued')
    previous = heading(page=3, table_id='prior')
    current['metadata']['tables'][0]['continuation'] = {
        'explicit': True, 'relation': 'continues_table', 'target_table_id': 'prior',
        'target_page': 3, 'table_name': 'Named table',
        'column_signature': [{'row': 1, 'column': 1, 'rowspan': 1, 'colspan': 1, 'text': 'label'},
                             {'row': 1, 'column': 2, 'rowspan': 1, 'colspan': 1, 'text': 'period'}]}
    return current, previous


def test_explicit_named_continuation_can_link_nonadjacent_pages_with_same_signature():
    current, previous = continuation_rows()
    result = select([current, previous])
    assert len(result['candidates']) == 1
    edge = result['candidates'][0]
    assert edge['chunk_id'] == 10 and edge['relation'] == 'explicit_named_continuation'
    assert edge['evidence'][0]['target_page'] == 3
    assert edge['evidence'][0]['column_signature'] == column_signature(previous['metadata']['tables'][0])


@pytest.mark.parametrize('change', ['implicit', 'wrong_name', 'wrong_signature', 'missing_page',
                                   'cross_source', 'duplicate_owner'])
def test_continuation_must_be_explicit_unique_named_and_column_compatible(change):
    current, previous = continuation_rows()
    reference = current['metadata']['tables'][0]['continuation']
    rows = [current, previous]
    if change == 'implicit':
        reference['explicit'] = False
    elif change == 'wrong_name':
        reference['table_name'] = 'Other table'
    elif change == 'wrong_signature':
        reference['column_signature'][1]['text'] = 'Unrelated period'
    elif change == 'missing_page':
        del reference['target_page']
    elif change == 'cross_source':
        previous['source_id'] = 'source-b'
    else:
        rows.append(heading(11, page=3, table_id='prior'))
    result = select(rows)
    assert result['candidates'] == []
    assert any(item['reason'].startswith('continuation_') for item in result['rejected'])


def test_adjacent_page_or_repeated_caption_alone_cannot_create_continuation():
    assert select([origin(page=2), heading(page=1)])['candidates'] == []


@pytest.mark.parametrize('field,value', [('target_table_id', []), ('target_table_id', ''),
    ('target_page', True), ('target_page', 0), ('target_page', -1), ('target_page', None)])
def test_malformed_explicit_continuation_ref_is_rejected_without_lookup_error(field, value):
    current, previous = continuation_rows()
    current['metadata']['tables'][0]['continuation'][field] = value
    result = select([current, previous])
    assert result['candidates'] == []
    assert any(item['reason'] == 'continuation_not_explicit_and_named' for item in result['rejected'])


def section_rows():
    current = {'id': 20, 'source_id': 'source-a', 'page': 12, 'seq': 20,
               'metadata': {'section_refs': [{'explicit': True, 'relation': 'section_header',
                    'section_id': 'section-a', 'section_name': 'Accounting policies'}]}}
    target = {'id': 10, 'source_id': 'source-a', 'page': 3, 'seq': 10,
              'metadata': {'section': {'section_id': 'section-a', 'name': 'Accounting policies', 'role': 'heading'}}}
    return current, target


def test_section_header_requires_unique_named_explicit_reference():
    current, target = section_rows()
    result = select([current, target])
    assert result['candidates'][0]['relation'] == 'explicit_named_section'
    current['metadata']['section_refs'][0]['explicit'] = False
    assert select([current, target])['candidates'] == []
    current['metadata']['section_refs'][0]['explicit'] = True
    duplicate = {**target, 'id': 11}
    assert select([current, target, duplicate])['candidates'] == []


def test_retrieved_anchor_does_not_falsely_imply_its_body_was_read():
    result = select([origin(), heading()], hits=(20, 10), read=(20,))
    assert [edge['chunk_id'] for edge in result['candidates']] == [10]
    already = select([origin(), heading()], read=(20, 10))
    assert already['candidates'] == []
    assert already['already_satisfied'][0]['chunk_id'] == 10


def test_fixed_budget_order_and_cap_have_explicit_unselected_audit():
    headers = [cell('H' + str(column), 1, column, header=True) for column in range(1, 7)]
    current = chunk(20, cells=[cell('D' + str(column), 4, column, header_ids=['H' + str(column)])
                    for column in range(2, 7)], owned_rows=[4], headers=headers)
    providers = [chunk(100 + column, cells=[headers[column - 1]], owned_rows=[1], headers=headers,
                       seq=column) for column in range(2, 7)]
    result = select([current, *reversed(providers)], max_extra_reads=4)
    assert [edge['chunk_id'] for edge in result['candidates']] == [102, 103, 104, 105]
    assert [edge['chunk_id'] for edge in result['unselected_due_to_cap']] == [106]
    assert select([current, *providers], max_extra_reads=0)['candidates'] == []


def test_body_text_and_data_values_are_never_inspected():
    class NotReadable:
        def __str__(self):
            raise AssertionError('body/data value must not be inspected')
    current, target = origin(), heading()
    current['text'] = NotReadable()
    current['metadata']['tables'][0]['cells'][0]['value_text'] = NotReadable()
    result = select([current, target])
    assert result['candidates'][0]['chunk_id'] == 10
    assert 'data_cell_values' in result['not_used'] and 'body_text' in result['not_used']


def test_sqlite_wrapper_loads_metadata_only_and_enforces_whitelist():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE chunks(id INTEGER,source_id TEXT,seq INTEGER,page INTEGER,metadata_json TEXT)')
    for row in (origin(), heading(), heading(30, source='source-b')):
        conn.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
                     (row['id'], row['source_id'], row['seq'], row['page'], json.dumps(row['metadata'])))
    statements = []
    conn.set_trace_callback(statements.append)
    result = candidates(conn, [{'chunk_id': 20}], ['source-a'], read_chunk_ids=[20], max_extra_reads=4)
    assert [edge['chunk_id'] for edge in result['candidates']] == [10]
    assert all(edge['source_id'] == 'source-a' for edge in result['candidates'])
    assert statements[0].startswith('SELECT id,source_id,seq,page,metadata_json')
    assert 'source-a' in statements[0] and 'source-b' not in statements[0]
    conn.close()


def test_missing_hit_bad_metadata_and_invalid_budget_fail_conservatively():
    broken = {'id': 20, 'source_id': 'source-a', 'metadata_json': '{broken'}
    result = select([broken])
    assert not result['candidates']
    assert result['rejected'][0]['reason'] == 'invalid_parser_metadata'
    assert select([], hits=(99,))['rejected'][0]['reason'] == 'hit_not_in_scoped_snapshot'
    with pytest.raises(ValueError):
        select([origin()], max_extra_reads=True)
