"""Offline regression for real HTML boundaries and conservative table evidence."""
import hashlib
import json
import time

import pytest

from app.db import db_conn
from app.ingestion.chunker import MAX_CHUNK_CHARS, build_chunks
from app.ingestion.html import html_to_text
from app.ingestion.html_tables import HtmlParseError, parse_html_source
from app.ingestion.ingest import IngestError, ingest_fetched_document, ingest_upload
from app.ingestion.pdfs import _page_to_paragraphs
from app.ingestion.urlfetch import FetchedPage
from app.search.index import search_chunks
from conftest import build_pdf


def parse(html):
    return parse_html_source(html.encode())


def table(document, table_id='T1'):
    return next(t for chunk in build_chunks(document.paragraphs) for t in chunk.metadata.get('tables', [])
                if t['table_id'] == table_id)


def cell(model, row, column):
    return next(c for c in model['cells'] if c['row'] == row and c['column'] == column)


COMPACT = '<p>单位：万元</p><table><caption>星澜科技利润表</caption><tr><th>指标</th><th>2024年</th><th>2023年</th></tr><tr><td>营业收入</td><td>100</td><td>80</td></tr></table>'


def test_compact_cells_have_true_boundaries_and_locators():
    doc = parse(COMPACT)
    assert '营业收入 | 100 | 80' in doc.text
    assert '营业收入10080' not in doc.text
    assert '指标2024年2023年' not in doc.text
    model = table(doc)
    assert model['structure_status'] == 'parsed'
    assert model['unit'] == '万元'
    assert model['caption'] == '星澜科技利润表'
    assert cell(model, 2, 2)['value_text'] == '100'
    assert cell(model, 2, 2)['header_ids'] == ['T1-R1-C2']
    assert model['row_count'] == 2 and model['column_count'] == 3
    for paragraph in doc.paragraphs:
        assert doc.text[paragraph.char_start:paragraph.char_end] == paragraph.text
        assert paragraph.metadata['parser_version'] == 'html_table_v1'
        assert paragraph.metadata['content_sha256'] == hashlib.sha256(COMPACT.encode()).hexdigest()
        assert paragraph.metadata['raw_snapshot_saved'] is False


def test_html_optional_end_tags_inside_inline_nodes_do_not_glue():
    doc = parse('<table><tr><th><b>指标<th>2024<tr><td><i>收入<td>100</table>')
    model = table(doc)
    assert model['structure_status'] == 'parsed'
    assert cell(model, 2, 1)['text'] == '收入'
    assert cell(model, 2, 2)['text'] == '100'
    assert '收入 | 100' in doc.text


def test_multilevel_headers_rowspan_and_row_header_are_real_cells():
    doc = parse('<table><thead><tr><th rowspan="2">指标</th><th colspan="2">年度（万元）</th></tr>'
                '<tr><th>2024年</th><th>2023年</th></tr></thead><tbody>'
                '<tr><th scope="row">营业收入</th><td>100</td><td>80</td></tr></tbody></table>')
    model = table(doc)
    assert model['structure_status'] == 'parsed'
    assert cell(model, 1, 1)['rowspan'] == 2
    assert cell(model, 1, 2)['colspan'] == 2
    value = cell(model, 3, 2)
    assert value['header_ids'] == ['T1-R1-C2', 'T1-R2-C2', 'T1-R3-C1']
    assert value['unit'] == '万元' and value['unit_origin'] == 'header'
    assert len({c['cell_id'] for c in model['cells']}) == 7


def test_linked_footnote_is_not_a_digit_in_negative_number():
    doc = parse('<p>单位：人民币万元</p><table aria-describedby="note1"><tr><th>指标</th><th>2024年</th></tr>'
                '<tr><td>净利润</td><td>(1,234.50)<sup><a href="#note1">1</a></sup></td></tr></table>'
                '<p id="note1">1：括号表示负数。</p>')
    model = table(doc)
    value = cell(model, 2, 2)
    assert value['text'] == '(1,234.50) [注:1]'
    assert value['value_text'] == '(1,234.50)'
    assert value['footnote_refs'] == ['note1']
    assert model['footnotes'] == [{'id': 'note1', 'text': '1：括号表示负数。', 'origin': 'linked_id', 'status': 'resolved'}]
    assert model['structure_status'] == 'parsed'
    assert value['unit'] == '人民币万元'


def test_unlinked_superscript_and_unresolved_footnote_are_conservative():
    unlinked = parse('<table><tr><td>100<sup>1</sup></td></tr></table>')
    assert cell(table(unlinked), 1, 1)['value_text'] == '100 [上标:1]'
    doc = parse('<table><tr><td>100<sup><a href="#missing">1</a></sup></td></tr></table>')
    assert table(doc)['structure_status'] == 'unknown'
    assert 'unresolved_or_ambiguous_footnote' in table(doc)['warnings']


def test_units_are_not_guessed_and_conflicts_are_retained():
    unknown = table(parse('<h2>金额情况</h2><table><tr><th>2024年</th></tr><tr><td>100</td></tr></table>'))
    assert unknown['unit'] is None and unknown['unit_status'] == 'unknown'
    conflicting = table(parse('<p>单位：万元</p><table><caption>金额（亿元）</caption><tr><td>100</td></tr></table>'))
    assert conflicting['unit'] is None and conflicting['unit_status'] == 'conflict'
    explicit = table(parse('<p>单位：万元</p><table><tr><td>100元</td></tr></table>'))
    assert cell(explicit, 1, 1)['unit'] == '元'
    assert cell(explicit, 1, 1)['unit_origin'] == 'cell'


def test_previous_table_unit_is_not_inherited():
    doc = parse('<table><caption>单位：万元</caption><tr><td>100</td></tr></table><table><tr><td>80</td></tr></table>')
    assert table(doc, 'T2')['unit_status'] == 'unknown'


def test_common_separate_unit_currency_labels_do_not_mix_dimensions():
    model = table(parse('<p>单位：元 币种：人民币</p><table><tr><td>100</td></tr></table>'))
    assert model['unit'] == '元' and model['unit_status'] == 'explicit'
    assert model['currency'] == 'CNY' and model['currency_status'] == 'explicit'
    assert model['currency_evidence'][0]['text'] == '币种：人民币'
    no_currency = table(parse('<p>单位：元</p><table><tr><td>100</td></tr></table>'))
    assert no_currency['currency'] is None and no_currency['currency_status'] == 'unknown'
    conflict = table(parse('<p>单位：人民币元</p><table><caption>币种：美元</caption><tr><td>100</td></tr></table>'))
    assert conflict['currency'] is None and conflict['currency_status'] == 'conflict'


@pytest.mark.parametrize('html,warning', [
    ('<table><tr><td rowspan="3">1</td></tr></table>', 'span_outside_table_grid'),
    ('<table><tr><td rowspan="0">1</td></tr></table>', 'invalid_or_unsupported_span'),
    ('<table><tr><td>1</td><td>2</td></tr><tr><td>3</td></tr></table>', 'non_rectangular_grid'),
    ('<table><thead><tr><th rowspan="2">2024</th></tr></thead><tbody><tr></tr></tbody></table>', 'span_crosses_row_group'),
    ('<table><tr><td headers="missing">1</td></tr></table>', 'unresolved_or_ambiguous_header'),
])
def test_unreliable_grid_is_unknown(html, warning):
    model = table(parse(html))
    assert model['structure_status'] == 'unknown'
    assert warning in model['warnings']


def test_nested_table_separates_ids_and_marks_parent_uncertain():
    doc = parse('<table><tr><th>汇总</th></tr><tr><td>收入<table><tr><th>2024年</th></tr><tr><td>100</td></tr></table></td></tr></table>')
    outer, inner = table(doc), table(doc, 'T2')
    assert outer['structure_status'] == 'unknown'
    assert inner['structure_status'] == 'parsed'
    assert inner['parent_table_id'] == 'T1'
    assert cell(outer, 2, 1)['nested_table_ids'] == ['T2']
    assert '[嵌套表格 T2]' in cell(outer, 2, 1)['text']
    assert cell(inner, 2, 1)['value_text'] == '100'
    assert inner['unit_status'] == 'unknown'


def test_long_table_row_fragment_is_never_advertised_as_parsed():
    doc = parse('<table><tr><th>说明</th><th>2024年</th></tr><tr><td>' + '很长的文本' * 500 + '</td><td>100</td></tr></table>')
    chunks = build_chunks(doc.paragraphs)
    fragments = [c for c in chunks if c.metadata.get('table_fragment')]
    assert fragments
    assert all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
    assert all(c.metadata['table_structure'] == 'unknown' for c in fragments)
    assert all('row_text_fragmented' in c.metadata['tables'][0]['warnings'] for c in fragments)


def test_skip_hidden_content_and_compatibility_wrapper():
    raw = b'<head><title>A &amp; B</title><style>hidden</style></head><p>Visible</p><script>secret</script><table><tr><td>1</td><td>2</td></tr></table>'
    doc = parse_html_source(raw)
    assert doc.title == 'A & B'
    assert 'hidden' not in doc.text and 'secret' not in doc.text
    assert '1 | 2' in doc.text
    assert html_to_text(raw) == (doc.text, doc.title)


def test_invalid_utf8_table_and_expired_deadline():
    doc = parse_html_source(b'<table><tr><td>100\xff</td></tr></table>')
    assert table(doc)['structure_status'] == 'unknown'
    assert 'invalid_utf8_text' in table(doc)['warnings']
    with pytest.raises(TimeoutError):
        parse_html_source(b'<p>x</p>', deadline=time.monotonic() - 1)


def test_repeated_large_headers_have_bounded_expansion():
    raw = ('<table><tr><th>' + 'header ' * 400 + '</th></tr>' + '<tr><td>1</td></tr>' * 200 + '</table>').encode()
    with pytest.raises(HtmlParseError, match='展开'):
        parse_html_source(raw)


def page(raw, url='https://example.org/report', text='legacy glued text'):
    return FetchedPage(url, 'text/html', text, None, '2025-01-01', raw)


def test_ingestion_keeps_metadata_search_and_raw_hash_distinct_from_identity(env):
    raw = COMPACT.encode()
    result = ingest_fetched_document(env.db_path, page(raw), max_bytes=100000)
    with db_conn(env.db_path) as conn:
        source = conn.execute('SELECT * FROM sources WHERE id=?', (result['source_id'],)).fetchone()
        row = conn.execute('SELECT * FROM chunks WHERE source_id=?', (result['source_id'],)).fetchone()
        found, _ = search_chunks(conn, '营业收入', [result['source_id']])
    metadata = json.loads(row['metadata_json'])
    assert found and found[0]['id'] == row['id']
    assert cell(metadata['tables'][0], 2, 2)['value_text'] == '100'
    assert metadata['parser_version'] == 'html_table_v1'
    assert metadata['content_sha256'] == hashlib.sha256(raw).hexdigest()
    assert source['content_hash'] == hashlib.sha256(b'html_table_v1\0' + raw).hexdigest()
    assert metadata['content_sha256'] != source['content_hash']
    assert metadata['raw_snapshot_saved'] is False
    duplicate = ingest_fetched_document(env.db_path, page(raw, 'https://example.org/second'), max_bytes=100000)
    assert duplicate['source_id'] == result['source_id'] and duplicate['deduplicated']
    assert duplicate['fetched_url'] == 'https://example.org/second'


def test_new_raw_html_does_not_reuse_legacy_flattened_text_source(env):
    legacy = ingest_upload(env.db_path, 'old.txt', b'legacy glued text', max_bytes=100000)
    fresh = ingest_fetched_document(env.db_path, page(COMPACT.encode()), max_bytes=100000)
    assert fresh['source_id'] != legacy['source_id']
    assert fresh['deduplicated'] is False


def test_no_raw_material_reports_text_identity_and_unknown_html_structure(env):
    result = ingest_fetched_document(env.db_path, page(b'', text='Company 2024 revenue 100 million'), max_bytes=100000)
    with db_conn(env.db_path) as conn:
        metadata = json.loads(conn.execute('SELECT metadata_json FROM chunks WHERE source_id=?', (result['source_id'],)).fetchone()[0])
    assert metadata['identity_kind'] == 'text_identity'
    assert metadata['content_sha256'] is None
    assert metadata['raw_snapshot_saved'] is False
    assert metadata['table_structure'] == 'unknown'
    assert metadata['tables'] == []


def test_pdf_preserves_text_lines_pages_and_refuses_structural_claim(env):
    original = '  指标  2024  2023\n收入  100  80\n\n单位：万元 '
    paragraphs = _page_to_paragraphs(4, original)
    assert paragraphs[0].text == '指标  2024  2023\n收入  100  80'
    for paragraph in paragraphs:
        assert paragraph.page == 4
        assert original[paragraph.char_start:paragraph.char_end] == paragraph.text
        assert paragraph.metadata['table_structure'] == 'unknown'
        assert paragraph.metadata['tables'] == []
    raw = build_pdf('Company 2024 revenue 100 million. Annual audited report.')
    result = ingest_upload(env.db_path, 'report.pdf', raw, max_bytes=100000)
    with db_conn(env.db_path) as conn:
        row = conn.execute('SELECT * FROM chunks WHERE source_id=?', (result['source_id'],)).fetchone()
    metadata = json.loads(row['metadata_json'])
    assert row['page'] == 1
    from app.ingestion.pdfs import PARSER_VERSION
    assert metadata['parser_version'] == PARSER_VERSION
    assert metadata['content_sha256'] == hashlib.sha256(raw).hexdigest()
    assert metadata['table_structure'] == 'unknown'
