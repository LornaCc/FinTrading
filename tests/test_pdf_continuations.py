"""Reparse the frozen PDF and exercise the FTS5 production tool payload."""
from copy import deepcopy
import json
from pathlib import Path

import pdfplumber
import pytest

from app.agent.context import encoded, model_result
from app.agent.evidence_review import _fact_evidence
from app.agent.numeric_chain import source_bound_aliases
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, init_db, utcnow_iso
from app.financial_facts import _assess, verify_financial_fact
from app.ingestion.ingest import ingest_upload
from app.ingestion.pdf_continuations import annotate_continuations
from app.ingestion.pdf_tables import extract_page_layout
from app.research_store import seed_job_sources

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'data/eval-corpus/raw/moutai-2024.pdf'

pytestmark = pytest.mark.skipif(
    not RAW.is_file(), reason='optional public PDF missing; run scripts/prepare_eval_corpus.py --download'
)
QUESTION = '根据贵州茅台2024年年报合并利润表，2024年归属于母公司股东的净利润是多少元？需核查续页的年份、单位与合并口径。'
NUMBER = '86,228,146,421.62'


@pytest.fixture(scope='module')
def original_pages():
    with pdfplumber.open(RAW) as pdf:
        return [extract_page_layout(pdf.pages[i-1], i)[0] for i in (63, 64)]


def numeric_table(pieces):
    return next(m['tables'][0] for text, m, _ in pieces if NUMBER in text)


@pytest.mark.parametrize('scenario,reason', [
    ('unit', 'unit_or_currency_conflict'),
    ('wrong_table', 'table_boundary_identity_or_columns_unconfirmed'),
    ('columns', 'table_boundary_identity_or_columns_unconfirmed'),
    ('adjacent_only', 'layout_or_statement_sequence_unconfirmed'),
    ('multiple', 'multiple_compatible_header_tables'),
    ('explicit', None),
])
def test_parser_rejects_unproven_relations(original_pages, scenario, reason):
    before, after = deepcopy(original_pages)
    target = [m['tables'][0] for _, m, _ in before if m['tables'] and m['tables'][0]['table_id'] == 'P63-T2']
    origin = [m['tables'][0] for _, m, _ in after if m['tables']]
    if scenario == 'unit':
        origin[0].update(unit='万元', unit_status='explicit')
    elif scenario == 'wrong_table':
        origin[0]['caption_evidence'][0]['text'] = '母公司利润表（续）'
    elif scenario == 'columns':
        origin[0]['column_edges'][2] += 12
    elif scenario == 'adjacent_only':
        for row in origin[:8]:
            row['cells'][0]['text'] = '普通财务项目'
    elif scenario == 'multiple':
        duplicate = dict(target[0], table_id='P63-OTHER')
        before.insert(2, ('表头', {'tables': [duplicate]}, duplicate['bbox']))
    elif scenario == 'explicit':
        origin[0]['caption_evidence'].append({'text': '合并利润表（续）'})
        for row in origin[:8]:
            row['cells'][0]['text'] = '普通财务项目'
    annotate_continuations(before, after, previous_height=841.92, height=841.92)
    reference = numeric_table(after)['continuation']
    if reason:
        assert reference == {'status': 'pending', 'reason': reason}
    else:
        assert reference['method'] == 'explicit_marker'


def test_original_pdf_reparse_fts_model_body_and_fact(tmp_path):
    from hashlib import sha256
    db = tmp_path / 'reparse.db'
    init_db(db)
    data = RAW.read_bytes()
    old_hash = sha256(b'pdf_layout_v3\0' + data).hexdigest()
    with db_conn(db) as conn:
        conn.execute("INSERT INTO sources(id, kind, name, fetched_at, created_at, content_hash, status)"
                     " VALUES ('legacy','upload','历史来源',?,?,?,'ready')", (utcnow_iso(), utcnow_iso(), old_hash))
        legacy_id = conn.execute("INSERT INTO chunks(source_id,seq,page,para_start,para_end,char_start,char_end,text) VALUES ('legacy',1,64,1,1,0,4,'历史引用')").lastrowid
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at)"
                     " VALUES ('pdf-check','跨页测试','[]','running',?)", (utcnow_iso(),))
    sid = ingest_upload(db, '贵州茅台酒股份有限公司2024年年度报告.pdf', data, max_bytes=len(data))['source_id']
    assert sid != 'legacy'
    with db_conn(db) as conn:
        assert conn.execute('SELECT text FROM chunks WHERE id=?', (legacy_id,)).fetchone()[0] == '历史引用'
        seed_job_sources(conn, 'pdf-check', [sid])
    legacy_view = run_tool(ToolContext(db, 'historical-report', ['legacy'], 1), 'read_source',
                           json.dumps({'source_id': 'legacy', 'chunk_id': legacy_id, 'context': 0}))
    assert legacy_view['chunks'][0]['text'] == '历史引用'
    ctx = ToolContext(db, 'pdf-check', [], 400)
    hits = run_tool(ctx, 'search_documents', json.dumps({'query': QUESTION}))
    with db_conn(db) as conn:
        target_id = conn.execute("SELECT id FROM chunks WHERE source_id=? AND page=64 AND text LIKE ?",
                                 (sid, f'%{NUMBER}%')).fetchone()[0]
    hit = next(result for result in hits['results'] if result['chunk_id'] == target_id)
    args = {'source_id': sid, 'chunk_id': hit['chunk_id'], 'context': 0}
    read = run_tool(ctx, 'read_source', json.dumps(args))
    body = json.loads(encoded(model_result(ctx, 'read_source', read)))
    preview = body.get('preview', body)
    anchor, header = preview['chunks'][:2]
    assert anchor['page'] == 64 and NUMBER in anchor['text']
    assert header['page'] == 63 and all(s in header['text'] for s in ('合并利润表', '2024 年度', '人民币', '元'))
    assert anchor['table_context'][0]['table_id'] == 'P64-T1'
    assert header['table_context'][0]['table_id'] == 'P63-T2'
    assert preview['table_continuations'][0]['column_mapping']['3'] == 3
    assert ctx.read_count == 2

    table = read['chunks'][0]['metadata']['tables'][0]
    actual = next(cell for cell in table['cells'] if cell['text'] == NUMBER)
    payload = {'entity': '贵州茅台酒股份有限公司', 'metric': '归属于母公司股东的净利润',
               'scope': '合并归母', 'raw_number': NUMBER, 'unit': '元', 'currency': 'CNY',
               'period_start': '2024-01-01', 'period_end': '2024-12-31',
               'citation': {'source_id': sid, 'page': 64, 'chunk_id': anchor['chunk_id'],
                            'excerpt': table['row_texts'][str(actual['row'])]},
               'cell': {'table_id': table['table_id'], 'cell_id': actual['cell_id']}}
    fact = run_tool(ctx, 'register_financial_fact', json.dumps(payload))
    assert fact.get('status') == 'verified', fact
    with db_conn(db) as conn:
        check = lambda change: _assess(conn, 'pdf-check', {**payload, **change})[0]
        assert check({'period_start': '2023-01-01', 'period_end': '2023-12-31'}) == 'pending'
        assert check({'metric': '净利润'}) == 'pending'
        assert check({'scope': '母公司'}) == 'pending'
        assert check({'unit': '万元'}) == 'rejected'
        assert check({'citation': {**payload['citation'], 'excerpt': NUMBER}}) == 'pending'
        assert check({'raw_number': '86228146421.62'}) == 'rejected'
        state, _, record = verify_financial_fact(conn, 'pdf-check', fact['fact_id'])
        assert state == 'verified'
        bound = source_bound_aliases(conn, record)
        assert bound['source_bound_scope'] == 'consolidated'
        assert bound['source_bound_scope_evidence']['chunk_id'] == header['chunk_id']
        review = _fact_evidence(conn, 'pdf-check', {sid: {}}, fact['fact_id'])
        assert review['original_evidence']['page'] == 64
        assert review['table_header_evidence']['page'] == 63
        assert review['table_header_evidence']['table_id'] == 'P63-T2'

        conn.execute('SAVEPOINT tamper_mapping')
        modified = deepcopy(read['chunks'][0]['metadata'])
        modified['tables'][0]['continuation']['column_mapping']['3'] = 4
        conn.execute('UPDATE chunks SET metadata_json=? WHERE id=?', (json.dumps(modified), anchor['chunk_id']))
        assert check({}) == 'pending'
        conn.execute('ROLLBACK TO tamper_mapping')
        conn.execute('RELEASE tamper_mapping')
        conn.execute("UPDATE chunks SET text=replace(text, '2024 年度', '2022 年度') WHERE id=?", (header['chunk_id'],))
        assert verify_financial_fact(conn, 'pdf-check', fact['fact_id'])[0] == 'failed'
    one_left = ToolContext(db, 'pdf-check', [], 1)
    assert len(run_tool(one_left, 'read_source', json.dumps(args))['chunks']) == 1
