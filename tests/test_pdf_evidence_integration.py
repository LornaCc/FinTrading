"""Real PDF bytes → page/table chunks → facts → calculations → report (no model)."""
import copy
import hashlib
import io
import json
import pytest

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

from app.agent.report import normalize_report, report_to_markdown
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.ingestion.chunker import MAX_CHUNK_CHARS
from app.ingestion.ingest import IngestError, ingest_fetched_document, ingest_upload
from app.ingestion.pdfs import PARSER_VERSION
from app.ingestion.urlfetch import FetchedPage
from app.research_store import seed_job_sources


def financial_pdf(*, extra_rows=0):
    """Explicitly synthetic Chinese table; an empty cover tests physical page IDs."""
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    output = io.BytesIO()
    doc = canvas.Canvas(output, pagesize=(595, 842))
    doc.showPage()
    doc.setFont('STSong-Light', 12)
    doc.drawString(50, 800, '测试公司合并利润表（测试用虚构数据）')
    doc.drawString(50, 780, '单位：元 币种：人民币')
    rows = [['项目', '2024年度', '2023年度'], ['营业收入', '100', '80'],
            ['净利润', '25', '20']]
    rows += [[f'测试费用{i}项目', str(200 + i), str(150 + i)] for i in range(extra_rows)]
    table = Table(rows, colWidths=[250, 115, 115], rowHeights=20)
    table.setStyle(TableStyle([('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
                              ('FONTSIZE', (0, 0), (-1, -1), 10),
                              ('GRID', (0, 0), (-1, -1), .6, (0, 0, 0))]))
    _, height = table.wrap(480, 700)
    table.drawOn(doc, 50, 765 - height)
    doc.save()
    return output.getvalue()


def seed_pdf_job(env, raw):
    source = ingest_upload(env.db_path, '测试公司2024年报.pdf', raw, max_bytes=1000000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jpdf','比较营业收入','research','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jpdf', [source['source_id']])
        chunks = [dict(row) for row in conn.execute('SELECT * FROM chunks WHERE source_id=? ORDER BY seq',
                                                  (source['source_id'],))]
    return source, chunks, ToolContext(env.db_path, 'Jpdf', [source['source_id']], 30)


def select_value(chunks, value):
    for chunk in chunks:
        for table in json.loads(chunk['metadata_json']).get('tables', []):
            for cell in table['cells']:
                if cell['text'] == str(value) and not cell['is_header']:
                    return chunk, table, cell
    raise AssertionError(f'No parsed cell for {value}')


def fact_payload(source, chunk, table, cell, year):
    return {'entity': '测试公司', 'metric': '营业收入', 'period_start': f'{year}-01-01',
            'period_end': f'{year}-12-31', 'raw_number': cell['text'], 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'],
                         'page': chunk['page'], 'excerpt': chunk['text']},
            'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}}


def test_pdf_search_read_fact_calculation_and_visible_report(env):
    source, chunks, ctx = seed_pdf_job(env, financial_pdf())
    result = run_tool(ctx, 'search_documents', json.dumps({'query': '营业收入'}))
    assert result['ok'] and result['total']
    hit = next(hit for hit in result['results'] if '营业收入' in hit['snippet'])
    assert hit['page'] == 2
    reading = run_tool(ctx, 'read_source', json.dumps({'source_id': source['source_id'],
                                                    'chunk_id': hit['chunk_id'], 'context': 0}))
    assert reading['ok'] and reading['chunks'][0]['page'] == 2
    metadata = reading['chunks'][0]['metadata']
    assert metadata['parser_version'] == PARSER_VERSION
    assert metadata['content_sha256'] and metadata['raw_snapshot_saved'] is False
    facts = []
    for year, value in [(2024, 100), (2023, 80)]:
        chunk, table, cell = select_value(chunks, value)
        assert table['structure_status'] == 'parsed' and table['unit'] == '元'
        assert cell['page'] == 2 and len(cell['bbox']) == 4
        payload = fact_payload(source, chunk, table, cell, year)
        fact = run_tool(ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False))
        assert fact['ok'] and fact['status'] == 'verified', fact
        facts.append(fact)
    calc = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous', 'inputs': {
        'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}}}))
    assert calc['ok'] and calc['result'] == '20' and calc['unit'] == '元'
    claims = [{'claim_id': f'y{year}', 'type': 'fact', 'text': f'测试公司{year}年营业收入{value}元。',
               'value': value, 'unit': '元', 'fact_id': fact['fact_id']}
              for year, value, fact in [(2024, 100, facts[0]), (2023, 80, facts[1])]]
    claims.append({'claim_id': 'diff', 'type': 'calculation', 'text': '两年营业收入相差20元。',
                   'value': 20, 'unit': '元', 'calc_id': calc['calc_id']})
    report = normalize_report({'schema_version': '2', 'summary': ''.join(c['text'] for c in claims),
        'summary_claim_ids': [c['claim_id'] for c in claims], 'claims': claims,
        'key_findings': [{'type': c['type'], 'text': c['text'], 'claim_ids': [c['claim_id']],
                         **({'calc_id': calc['calc_id'], 'result_value': 20, 'result_unit': '元'}
                            if c['type'] == 'calculation' else {})} for c in claims]}, '比较营业收入')
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert verified['all_checks_passed'], verified['problems']
    from app.financial_facts import get_financial_fact
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (ctx.job_id,)).fetchone())
        sources = [dict(conn.execute('SELECT * FROM sources WHERE id=?', (source['source_id'],)).fetchone())]
        registered = [get_financial_fact(conn, ctx.job_id, fact['fact_id']) for fact in facts]
        calculations = [dict(row) for row in conn.execute('SELECT * FROM calculations WHERE job_id=?', (ctx.job_id,))]
    provenance = json.loads(registered[0]['provenance_json'])
    assert provenance['cell']['page'] == 2 and provenance['cell']['bbox']
    markdown = report_to_markdown(report, job, sources, verified, calculations, financial_facts=registered)
    assert f"[事实·{facts[0]['fact_id']}]" in markdown and '原始数字：100' in markdown
    bad = copy.deepcopy(report)
    bad['summary'] = '测试公司营业收入999元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, bad)['all_checks_passed']


def test_long_pdf_table_retains_headers_but_does_not_leak_other_chunks_cells(env):
    source, chunks, ctx = seed_pdf_job(env, financial_pdf(extra_rows=22))
    table_chunks = [ch for ch in chunks if json.loads(ch['metadata_json']).get('tables')]
    assert len(table_chunks) >= 3
    seen = set()
    for chunk in table_chunks:
        assert len(chunk['text']) <= MAX_CHUNK_CHARS
        assert chunk['char_end'] - chunk['char_start'] == len(chunk['text'])
        metadata = json.loads(chunk['metadata_json'])
        assert metadata['regions'] and metadata['bbox']
        for table in metadata['tables']:
            assert table['headers'] and '2024年度' in chunk['text'] and '单位：元' in chunk['text']
            for cell in table['cells']:
                if not cell['is_header']:
                    assert cell['cell_id'] not in seen
                    seen.add(cell['cell_id'])
                    assert table['row_texts'][str(cell['row'])] in chunk['text']
    chunk, table, cell = select_value(chunks, 100)
    payload = fact_payload(source, chunk, table, cell, 2024)
    wrong = next(ch for ch in table_chunks if ch['id'] != chunk['id'] and '营业收入' not in ch['text'])
    payload['citation'].update(chunk_id=wrong['id'], excerpt=wrong['text'])
    fact = run_tool(ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False))
    assert fact['ok'] and fact['status'] != 'verified'


def test_pdf_parser_upgrade_reindexes_old_identity_and_url_upload_share_new_identity(env):
    raw = financial_pdf()
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO sources(id,kind,name,content_hash,status,created_at,fetched_at) VALUES (?,?,?,?,?,?,?)",
                     ('Sold', 'upload', '测试公司2024年报.pdf', hashlib.sha256(b'pypdf_text_v2\0' + raw).hexdigest(),
                      'ready', utcnow_iso(), utcnow_iso()))
    upload = ingest_upload(env.db_path, '测试公司2024年报.pdf', raw, max_bytes=1000000)
    assert not upload['deduplicated'] and upload['source_id'] != 'Sold'
    fetched = ingest_fetched_document(env.db_path, FetchedPage(
        'https://example.com/report.pdf', 'application/pdf', '', '测试公司2024年度报告', '2025-03-01', raw),
        max_bytes=1000000)
    assert fetched['deduplicated'] and fetched['source_id'] == upload['source_id']


def test_pdf_timeout_keeps_visible_failure_without_partially_indexed_evidence(env, monkeypatch):
    from app.ingestion import pdfs

    def timed_out(*args, **kwargs):
        raise TimeoutError('PDF 解析已超过任务总时限')

    monkeypatch.setattr(pdfs, 'parse_pdf_source', timed_out)
    with pytest.raises(IngestError, match='总时限'):
        ingest_upload(env.db_path, 'timeout.pdf', b'%PDF-fixture', max_bytes=10000)
    with db_conn(env.db_path) as conn:
        source = conn.execute('SELECT * FROM sources WHERE name=?', ('timeout.pdf',)).fetchone()
        assert source is not None and source['status'] == 'failed' and '总时限' in source['error']
        assert conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0] == 0
