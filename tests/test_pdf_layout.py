"""PDF geometry contracts using generated, deterministic financial documents."""
import io
import time

import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from PIL import Image

from app.ingestion import pdfs, pdf_tables


def financial_pdf(*, pages=None, grid=True, context=None, rows=None):
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    output = io.BytesIO()
    doc = canvas.Canvas(output, pagesize=(612, 792))
    specifications = pages or [{'grid': grid, 'context': context, 'rows': rows}]
    for specification in specifications:
        if specification.get('image_only'):
            doc.drawImage(ImageReader(Image.new('RGB', (200, 200), 'white')), 50, 400, 300, 300)
            doc.showPage()
            continue
        doc.setFont('STSong-Light', 11)
        doc.drawString(50, 760, '甲公司年度财务报告 ACME annual financial report')
        labels = specification.get('context')
        labels = ['单位：万元 币种：人民币'] if labels is None else labels
        for index, label in enumerate(labels):
            doc.drawString(50, 740 - index * 14, label)
        body = specification.get('rows') or [['项目', '2024年度', '2023年度'],
                                             ['营业收入', '100.00', '80.00'],
                                             ['净利润', '(20.50)', '15.25']]
        xs, top, height = [50, 220, 360, 500], 700, 28
        if specification.get('grid', True):
            for x in xs:
                doc.line(x, top, x, top - height * len(body))
            for index in range(len(body) + 1):
                doc.line(xs[0], top - height * index, xs[-1], top - height * index)
        for row_index, row in enumerate(body):
            for col_index, value in enumerate(row):
                doc.drawString(xs[col_index] + 6, top - row_index * height - 19, value)
        doc.drawString(50, top - height * len(body) - 35, '以上数据摘自本公司年度报告，保留原始财务口径。')
        doc.showPage()
    doc.save()
    return output.getvalue()


def table_rows(paragraphs):
    return [p for p in paragraphs if p.metadata.get('tables')]


def test_ruled_financial_table_has_page_cell_header_and_unit_provenance():
    paragraphs = pdfs.parse_pdf_source(financial_pdf())
    rows = table_rows(paragraphs)
    assert len(rows) == 3
    revenue = next(p for p in rows if '第2行：' in p.text)
    table = revenue.metadata['tables'][0]
    assert table['structure_status'] == 'parsed'
    assert table['table_id'] == 'P1-T1'
    assert table['unit'] == '万元' and table['unit_status'] == 'explicit'
    assert table['currency'] == 'CNY' and table['currency_status'] == 'explicit'
    assert table['row_texts']['2'] in revenue.text
    assert all(c['row'] == 2 for c in table['cells'])
    current = next(c for c in table['cells'] if c['column'] == 2)
    assert current['value_text'] == '100.00'
    assert current['header_ids'] == ['P1-T1-R1-C2']
    assert current['page'] == revenue.page == table['page'] == 1
    assert current['bbox'][0] < current['bbox'][2] <= revenue.metadata['page_width']
    assert current['bbox'][1] < current['bbox'][3] <= revenue.metadata['page_height']
    assert table['unit_evidence'][0]['page'] == 1
    assert table['unit_evidence'][0]['bbox']
    assert '100.0080.00' not in revenue.text
    profit = next(p for p in rows if '第3行：' in p.text)
    assert next(c for c in profit.metadata['tables'][0]['cells'] if c['column'] == 2)['value_text'] == '(20.50)'
    assert all(p.metadata['parser_version'] == pdfs.PARSER_VERSION for p in paragraphs)


def test_borderless_table_uses_explicit_column_headers_and_alignment():
    paragraphs = pdfs.parse_pdf_source(financial_pdf(grid=False))
    rows = table_rows(paragraphs)
    assert rows, 'An aligned financial table with two numeric rows should be detected'
    revenue = next(p for p in rows if any(c['value_text'] == '100.00' for c in p.metadata['tables'][0]['cells']))
    table = revenue.metadata['tables'][0]
    assert table['geometry_source'] == 'text_alignment'
    assert table['structure_status'] == 'parsed'
    current = next(c for c in table['cells'] if c['value_text'] == '100.00')
    lookup = {h['cell_id']: h for h in table['headers']}
    assert '2024年度' in ' '.join(lookup[key]['text'] for key in current['header_ids'])
    assert '2023年度' not in ' '.join(lookup[key]['text'] for key in current['header_ids'])


def test_missing_header_or_units_are_never_guessed():
    rows = table_rows(pdfs.parse_pdf_source(financial_pdf(context=[], rows=[
        ['营业收入', '100.00', '80.00'], ['净利润', '20.50', '15.25']])))
    assert rows
    table = rows[0].metadata['tables'][0]
    assert table['structure_status'] == 'unknown'
    assert 'column_headers_not_identified' in table['warnings']
    assert table['unit'] is None and table['currency'] is None
    assert all(c['unit_status'] == 'unknown' for row in rows for c in row.metadata['tables'][0]['cells'])


def test_same_page_conflicting_explicit_units_remain_conflict():
    rows = table_rows(pdfs.parse_pdf_source(financial_pdf(context=['单位：万元', '单位：亿元'])))
    assert rows[0].metadata['tables'][0]['unit_status'] == 'conflict'
    assert rows[0].metadata['tables'][0]['unit'] is None


def test_explicit_row_label_units_override_global_unit_without_guessing_currency():
    paragraphs = pdfs.parse_pdf_source(financial_pdf(context=['单位：千元'], rows=[
        ['项目', '2024年度', '2023年度'],
        ['营业收入（千元）', '100.00', '80.00'],
        ['基本每股收益（元/股）', '5.00', '4.50'],
        ['净资产收益率（%）', '15.00', '13.00']]))
    cells = [c for p in table_rows(paragraphs) for c in p.metadata['tables'][0]['cells'] if c['column'] == 2]
    by_value = {c['value_text']: c for c in cells}
    assert by_value['100.00']['unit'] == '千元'
    assert by_value['5.00']['unit'] == '元/股'
    assert by_value['15.00']['unit'] == '%'
    assert by_value['5.00']['unit_origin'] == 'row_label'
    assert by_value['5.00']['unit_evidence'][0]['page'] == 1
    assert all(p.metadata['tables'][0]['currency_status'] == 'unknown' for p in table_rows(paragraphs))


def test_pages_have_separate_identity_and_no_continuation_header_inheritance():
    paragraphs = pdfs.parse_pdf_source(financial_pdf(pages=[{}, {'context': [], 'rows': [
        ['营业收入', '90.00', '70.00'], ['净利润', '10.50', '8.25']]}]))
    rows = table_rows(paragraphs)
    first = next(p for p in rows if p.page == 1).metadata['tables'][0]
    second = next(p for p in rows if p.page == 2).metadata['tables'][0]
    assert first['table_id'] != second['table_id']
    assert second['headers'] == []
    assert second['unit_status'] == 'unknown'
    assert second['structure_status'] == 'unknown'
    assert {h['page'] for h in first['headers']} == {1}


def test_mixed_image_page_discloses_missing_ocr_without_dropping_text():
    paragraphs = pdfs.parse_pdf_source(financial_pdf(pages=[{}, {'image_only': True}]))
    assert paragraphs and {p.page for p in paragraphs} == {1}
    assert all('page_2:image_without_text_ocr_required' in p.metadata['document_warnings'] for p in paragraphs)
    with pytest.raises(pdfs.ScannedPdfError, match='OCR'):
        pdfs.parse_pdf_source(financial_pdf(pages=[{'image_only': True}]))


def test_offsets_describe_serialized_page_and_body_remains_readable():
    paragraphs = pdfs.parse_pdf_source(financial_pdf())
    serialized = '\n\n'.join(p.text for p in paragraphs)
    for index, paragraph in enumerate(paragraphs, 1):
        assert paragraph.index == index
        assert serialized[paragraph.char_start:paragraph.char_end] == paragraph.text
        assert paragraph.metadata['char_offset_basis'] == 'page_serialized_text'
        assert paragraph.metadata['coordinate_system'] == 'pdf_points_top_left'
    assert '以上数据摘自本公司' in serialized
    assert any(p.metadata['block_type'] == 'text' for p in paragraphs)


def test_pdf_deadline_and_page_character_table_expansion_budgets(monkeypatch):
    data = financial_pdf()
    with pytest.raises(TimeoutError):
        pdfs.parse_pdf_source(data, deadline=time.monotonic() - 1)
    with monkeypatch.context() as patch:
        patch.setattr(pdfs, 'MAX_PDF_PAGES', 1)
        with pytest.raises(pdfs.PdfParseError, match='页数'):
            pdfs.parse_pdf_source(financial_pdf(pages=[{}, {}]))
    with monkeypatch.context() as patch:
        patch.setattr(pdfs, 'MAX_TOTAL_CHARS', 10)
        with pytest.raises(pdfs.PdfParseError, match='字符'):
            pdfs.parse_pdf_source(data)
    with monkeypatch.context() as patch:
        patch.setattr(pdf_tables, 'MAX_CELLS', 2)
        with pytest.raises(pdfs.PdfParseError, match='单元格'):
            pdfs.parse_pdf_source(data)
    with monkeypatch.context() as patch:
        patch.setattr(pdfs, 'MAX_SERIALIZED_CHARS', 10)
        with pytest.raises(pdfs.PdfParseError, match='展开'):
            pdfs.parse_pdf_source(data)


def test_unaligned_prose_is_not_promoted_to_a_financial_table():
    paragraphs = pdfs.parse_pdf_source(financial_pdf(grid=False, context=[], rows=[
        ['经营情况', '保持稳健发展', '关注现金流'],
        ['产品情况', '推进产品升级', '关注研发投入'],
        ['经营计划', '持续优化运营', '关注风险管理']]))
    assert not table_rows(paragraphs)
    assert '保持稳健发展' in '\n'.join(p.text for p in paragraphs)


def test_geometry_budget_degrades_to_readable_page_with_explicit_warning(monkeypatch):
    monkeypatch.setattr(pdf_tables, 'MAX_PAGE_EDGES', 1)
    paragraphs = pdfs.parse_pdf_source(financial_pdf())
    assert paragraphs and all(p.page == 1 for p in paragraphs)
    assert not table_rows(paragraphs)
    assert '100.00' in '\n'.join(p.text for p in paragraphs)
    assert all(p.metadata['table_structure'] == 'unknown' for p in paragraphs)
    assert all('table_geometry_budget_exceeded' in p.metadata['warnings'] for p in paragraphs)
    assert all('page_1:table_geometry_budget_exceeded' in p.metadata['document_warnings'] for p in paragraphs)


def test_password_protected_pdf_has_actionable_parse_error():
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(financial_pdf())))
    writer.encrypt('fixture-password')
    output = io.BytesIO()
    writer.write(output)
    with pytest.raises(pdfs.PdfParseError, match='加密'):
        pdfs.parse_pdf_source(output.getvalue())
