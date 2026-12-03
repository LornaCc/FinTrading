"""FinancialFact consumer-contract tests for PDF layout evidence, without a model.

The synthetic metadata below exercises the persisted parser/chunker boundary;
real PDF extraction is covered separately by parser and ingestion integration tests.
"""
import copy
import io
import json

import pytest

from app.agent.tools import ToolContext, run_tool
from app.agent.report import normalize_report
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.financial_facts import _annual_period_problem, register_financial_fact, verify_financial_fact
from app.ingestion.ingest import ingest_fetched_document, ingest_upload
from app.ingestion.urlfetch import FetchedPage
from app.research_store import seed_job_sources


def _layout_context(env, *, header='2024年', number='100', raw_number=None):
    row_text = f'第2行：营业收入 | {number}'
    other_row = '第3行：净利润 | 100'
    text = f'示例公司\n单位：人民币元\n表头第1行：指标 | {header}\n{row_text}\n{other_row}'
    # The source is ingested normally; only the parser output at this test seam
    # is synthetic, so no handcrafted PDF is passed off as real layout evidence.
    source = ingest_upload(env.db_path, '示例公司.txt', text.encode(), max_bytes=10000)
    label = {'cell_id': 'P2-T1-R2-C1', 'row': 2, 'column': 1, 'text': '营业收入',
             'page': 2, 'bbox': [40, 130, 180, 160]}
    selected = {'cell_id': 'P2-T1-R2-C2', 'row': 2, 'column': 2, 'text': number,
                'value_text': number, 'header_ids': ['P2-T1-R1-C2'], 'page': 2,
                'bbox': [180, 130, 300, 160], 'unit': '元', 'unit_status': 'explicit'}
    table = {'table_id': 'P2-T1', 'structure_status': 'parsed', 'warnings': [],
             'caption': '示例公司财务表', 'page': 2, 'bbox': [40, 100, 300, 190],
             'coordinate_system': 'pdf_points_top_left',
             'unit': '元', 'unit_status': 'explicit', 'currency': 'CNY', 'currency_status': 'explicit',
             'headers': [{'cell_id': 'P2-T1-R1-C2', 'row': 1, 'column': 2, 'text': header,
                          'page': 2, 'bbox': [180, 100, 300, 130]}],
             'cells': [label, selected], 'row_indices': [2, 3],
             'row_texts': {'2': row_text, '3': other_row}}
    metadata = {'format': 'pdf', 'parser_version': 'pdf_layout_v1', 'page_width': 600,
                'page_height': 800, 'coordinate_system': 'pdf_points_top_left',
                'char_offset_basis': 'page_serialized_text', 'tables': [table]}
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jpdfbinding','核对PDF财务表','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jpdfbinding', [source['source_id']])
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        conn.execute('UPDATE chunks SET page=2,metadata_json=? WHERE id=?',
                     (json.dumps(metadata, ensure_ascii=False), chunk['id']))
    payload = {'entity': '示例公司', 'metric': '营业收入', 'period_start': '2024-01-01',
               'period_end': '2024-12-31', 'raw_number': raw_number or number, 'unit': '元', 'currency': 'CNY',
               'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'],
                            'page': 2, 'excerpt': row_text},
               'cell': {'table_id': table['table_id'], 'cell_id': selected['cell_id']}}
    return payload, metadata, ToolContext(env.db_path, 'Jpdfbinding', [source['source_id']], 10)


def _save_metadata(env, payload, metadata):
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET metadata_json=? WHERE id=?',
                     (json.dumps(metadata, ensure_ascii=False), payload['citation']['chunk_id']))


@pytest.mark.parametrize('text,raw,value', [('100', '100', 100), ('(100)', '(100)', -100), ('−100', '-100', -100)])
def test_pdf_quoted_row_with_valid_layout_can_feed_calculation(env, text, raw, value):
    payload, _, ctx = _layout_context(env, number=text, raw_number=raw)
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'verified', result
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'x * 2',
        'inputs': {'x': {'fact_id': result['fact_id']}}}))
    assert calculation['ok'] and calculation['result'] == str(value * 2)
    with db_conn(env.db_path) as conn:
        assert verify_financial_fact(conn, ctx.job_id, result['fact_id'])[0] == 'verified'


@pytest.mark.parametrize('excerpt', ['示例公司', '表头第1行：指标 | 2024年'])
def test_pdf_metadata_cannot_supply_number_absent_from_excerpt(env, excerpt):
    payload, _, ctx = _layout_context(env)
    payload['citation']['excerpt'] = excerpt
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'rejected' and '原始数字' in result['reason']


def test_pdf_equal_number_in_different_row_does_not_quote_selected_cell(env):
    payload, _, ctx = _layout_context(env)
    payload['citation']['excerpt'] = '第3行：净利润 | 100'
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'pending' and '完整原文行' in result['reason']
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'x',
        'inputs': {'x': {'fact_id': result['fact_id']}}}))
    assert not calculation['ok']


def test_pdf_optional_citation_page_is_canonicalized_from_the_real_chunk(env):
    payload, _, ctx = _layout_context(env)
    del payload['citation']['page']
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'verified', result
    with db_conn(env.db_path) as conn:
        status, _, fact = verify_financial_fact(conn, ctx.job_id, result['fact_id'])
    assert status == 'verified' and fact['page'] == 2


@pytest.mark.parametrize('location', ['table', 'cell', 'header', 'row_label'])
def test_pdf_cell_headers_and_labels_cannot_borrow_another_page(env, location):
    payload, metadata, ctx = _layout_context(env)
    table = metadata['tables'][0]
    target = {'table': table, 'cell': table['cells'][1], 'header': table['headers'][0],
              'row_label': table['cells'][0]}[location]
    target['page'] = 1
    _save_metadata(env, payload, metadata)
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'pending' and '不能跨页借用' in result['reason']


@pytest.mark.parametrize('bbox', [None, [1, 2, 3], [True, 100, 300, 130],
    [float('nan'), 100, 300, 130], [180, 100, float('inf'), 130],
    [300, 100, 180, 130], [180, 100, 180, 130], [-10, 100, 300, 130], [180, 100, 601, 130]])
@pytest.mark.parametrize('location', ['cell', 'header'])
def test_pdf_invalid_coordinates_never_verify(env, bbox, location):
    payload, metadata, ctx = _layout_context(env)
    table = metadata['tables'][0]
    target = table['cells'][1] if location == 'cell' else table['headers'][0]
    target['bbox'] = bbox
    _save_metadata(env, payload, metadata)
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'pending' and '坐标' in result['reason']


@pytest.mark.parametrize('key,value', [('page_width', None), ('page_height', 0),
    ('coordinate_system', 'bottom_left'), ('char_offset_basis', 'raw_pdf_bytes')])
def test_pdf_missing_or_mixed_coordinate_contract_never_verifies(env, key, value):
    payload, metadata, ctx = _layout_context(env)
    metadata[key] = value
    _save_metadata(env, payload, metadata)
    assert register_financial_fact(env.db_path, ctx.job_id, payload)['status'] == 'pending'


def test_pdf_missing_linked_header_and_unreplayable_layout_are_rejected(env):
    payload, metadata, ctx = _layout_context(env)
    registered = register_financial_fact(env.db_path, ctx.job_id, payload)
    metadata['tables'][0]['headers'] = []
    _save_metadata(env, payload, metadata)
    assert register_financial_fact(env.db_path, ctx.job_id, payload)['status'] == 'pending'
    with db_conn(env.db_path) as conn:
        status, reason, _ = verify_financial_fact(conn, ctx.job_id, registered['fact_id'])
    assert status == 'failed' and '证据已改变' in reason


@pytest.mark.parametrize('header', ['2024年1—6月', '2024年1-6月', '2024年1月至6月',
    '2024年9月30日', '2024-09-30', '2024/09/30', '2024年9月', '2024-09', '2024/09',
    '2024年末', '2024年12月31日'])
def test_pdf_explicit_month_ranges_and_instants_cannot_be_annual_facts(env, header):
    payload, _, ctx = _layout_context(env, header=header)
    result = register_financial_fact(env.db_path, ctx.job_id, payload)
    assert result['status'] == 'pending' and '全年' in result['reason']


@pytest.mark.parametrize('header', ['2024年1-12月', '2024年1月至12月', '2024-01-01至2024-12-31'])
def test_annual_boundary_does_not_misread_a_full_year_range_as_a_single_date(header):
    assert _annual_period_problem(header, '2024-01-01', '2024-12-31') is None


@pytest.mark.parametrize('header,expected', [('2024年', 'verified'), ('2024年1—6月', 'pending'),
                                         ('2024年9月30日', 'pending')])
def test_html_layout_contract_stays_compatible_and_period_guard_applies(env, header, expected):
    html = ('<h1>示例公司</h1><p>单位：元 币种：人民币</p><table><tr><th>指标</th>'
            f'<th>{header}</th></tr><tr><th>营业收入</th><td>100</td></tr></table>').encode()
    source = ingest_fetched_document(env.db_path, FetchedPage('https://example.org/report',
        'text/html', '', '示例公司', '2025-03-01', html), max_bytes=10000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jhtmlbinding','核验','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jhtmlbinding', [source['source_id']])
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        table = json.loads(chunk['metadata_json'])['tables'][0]
    cell = next(item for item in table['cells'] if item['text'] == '100')
    payload = {'entity': '示例公司', 'metric': '营业收入', 'period_start': '2024-01-01',
               'period_end': '2024-12-31', 'raw_number': '100', 'unit': '元', 'currency': 'CNY',
               'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': chunk['text']},
               'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}}
    result = register_financial_fact(env.db_path, 'Jhtmlbinding', payload)
    assert result['status'] == expected, result
    unrelated = copy.deepcopy(payload)
    unrelated['citation']['excerpt'] = '示例公司'
    assert register_financial_fact(env.db_path, 'Jhtmlbinding', unrelated)['status'] == 'rejected'


def _real_pdf_with_optional_numeric_footnote(rise, *, row_label='营业收入', number='100'):
    """Real PDF bytes: a visible 100 amount followed by a smaller raised 1.

    This fixture is separate from the synthetic metadata consumer contracts above.
    The footnote cases use an original 11pt amount of 100, regardless of extracted text order.
    """
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    output = io.BytesIO()
    document = canvas.Canvas(output, pagesize=(612, 792))
    document.setFont('STSong-Light', 11)
    document.drawString(50, 740, '示例公司年度财务报告')
    document.drawString(50, 720, '单位：万元 币种：人民币')
    xs, ys = [50, 220, 360, 500], [700, 672, 644, 616]
    for x in xs:
        document.line(x, ys[0], x, ys[-1])
    for y in ys:
        document.line(xs[0], y, xs[-1], y)
    for row_index, row in enumerate([['项目', '2024年度', '2023年度'],
                                     [row_label, number, '80'], ['净利润', '20', '15']]):
        for column, text in enumerate(row):
            document.setFont('STSong-Light', 11)
            document.drawString(xs[column] + 6, 681 - row_index * 28, text)
    if rise is not None:
        document.setFont('STSong-Light', 6)
        document.drawString(243, 653 + rise, '1')
    document.save()
    return output.getvalue()


@pytest.mark.parametrize('rise', [None, 2, 3, 4, 5])
def test_real_pdf_superscript_cannot_turn_100_into_verified_1001(env, rise):
    source = ingest_upload(env.db_path, '示例公司.pdf', _real_pdf_with_optional_numeric_footnote(rise),
                           max_bytes=100000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jpdffootnote','核对带脚注的财务金额','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jpdffootnote', [source['source_id']])
        chunks = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchall()
    matches = [(chunk, table, cell) for chunk in chunks
               for table in json.loads(chunk['metadata_json']).get('tables', [])
               for cell in table['cells'] if cell['row'] == 2 and cell['column'] == 2]
    assert len(matches) == 1
    chunk, table, cell = matches[0]
    result = register_financial_fact(env.db_path, 'Jpdffootnote', {
        'entity': '示例公司', 'metric': '营业收入', 'period_start': '2024-01-01',
        'period_end': '2024-12-31', 'raw_number': '100' if rise is None else '1001',
        'unit': '万元', 'currency': 'CNY',
        'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'],
                     'page': chunk['page'], 'excerpt': chunk['text']},
        'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}})
    assert (result['status'] == 'verified') is (rise is None), result
    ctx = ToolContext(env.db_path, 'Jpdffootnote', [source['source_id']], 10)
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'x * 2',
        'inputs': {'x': {'fact_id': result['fact_id']}}}))
    assert calculation['ok'] is (rise is None)
    if rise is None:
        assert calculation['result'] == '200'


def _prefixed_row_fact(env, format, row_label, number='100'):
    if format == 'pdf':
        source = ingest_upload(env.db_path, '示例公司.pdf',
            _real_pdf_with_optional_numeric_footnote(None, row_label=row_label, number=number), max_bytes=100000)
    else:
        html = ('<h1>示例公司</h1><p>单位：万元 币种：人民币</p><table>'
                '<tr><th>项目</th><th>2024年度</th></tr>'
                f'<tr><td>{row_label}</td><td>{number}</td></tr></table>').encode()
        source = ingest_fetched_document(env.db_path, FetchedPage('https://example.org/prefixed',
            'text/html', '', '示例公司', '2025-03-01', html), max_bytes=10000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jprefix','核对财报行首标记','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jprefix', [source['source_id']])
        chunks = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchall()
    matches = [(chunk, table, cell) for chunk in chunks
               for table in json.loads(chunk['metadata_json']).get('tables', [])
               for cell in table['cells'] if cell['text'] == number]
    assert len(matches) == 1
    chunk, table, cell = matches[0]
    citation = {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': chunk['text']}
    if chunk['page'] is not None:
        citation['page'] = chunk['page']
    return {'entity': '示例公司', 'metric': '营业收入', 'period_start': '2024-01-01',
            'period_end': '2024-12-31', 'raw_number': number, 'unit': '万元', 'currency': 'CNY',
            'citation': citation, 'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}}


@pytest.mark.parametrize('format', ['pdf', 'html'])
@pytest.mark.parametrize('row_label,owner', [
    ('其中：营业收入', '示例公司'), ('加：营业收入', '示例公司'), ('减：营业收入', '示例公司'),
    ('一、营业收入', '示例公司'), ('1.营业收入', '示例公司'), ('(一)营业收入', '示例公司'),
    ('（二）其中：营业收入', '示例公司'), ('一、其他公司营业收入', '其他公司'),
    ('其中：其他公司营业收入', '其他公司'), ('加：其他公司营业收入', '其他公司'),
    ('减：其他公司营业收入', '其他公司'), ('其中股份有限公司营业收入', '其中股份有限公司'),
    ('加元科技有限公司营业收入', '加元科技有限公司'), ('减税咨询有限公司营业收入', '减税咨询有限公司'),
])
def test_punctuated_financial_prefixes_preserve_real_row_issuer(env, format, row_label, owner):
    payload = _prefixed_row_fact(env, format, row_label)
    payload['entity'] = owner
    result = register_financial_fact(env.db_path, 'Jprefix', payload)
    assert result['status'] == 'verified', result
    payload['entity'] = '其他公司' if owner == '示例公司' else '示例公司'
    wrong_owner = register_financial_fact(env.db_path, 'Jprefix', payload)
    assert wrong_owner['status'] != 'verified' and '实体' in wrong_owner['reason']


@pytest.mark.parametrize('format', ['pdf', 'html'])
@pytest.mark.parametrize('row_label', ['其中营业收入', '加营业收入', '减营业收入', '一营业收入'])
def test_unpunctuated_words_are_not_erased_as_financial_markers(env, format, row_label):
    result = register_financial_fact(env.db_path, 'Jprefix', _prefixed_row_fact(env, format, row_label))
    assert result['status'] != 'verified' and '实体' in result['reason']


@pytest.mark.parametrize('format', ['pdf', 'html'])
@pytest.mark.parametrize('row_label,metric,number,wrong_metrics', [
    ('一、营业总收入', '营业总收入', '174144069958.25', ['营业收入', '收入']),
    ('其中：营业收入', '营业收入', '170899152276.34', ['营业总收入']),
    ('二、营业总成本', '营业总成本', '120', ['营业成本', '成本']),
    ('其中：营业成本', '营业成本', '100', ['营业总成本', '成本']),
])
def test_total_revenue_and_cost_cannot_be_registered_as_component_metrics(
        env, format, row_label, metric, number, wrong_metrics):
    # The two revenue strings are the independently checked official row values;
    # this generated document is a parser/registration regression, not that filing.
    payload = _prefixed_row_fact(env, format, row_label, number)
    payload['metric'] = metric
    result = register_financial_fact(env.db_path, 'Jprefix', payload)
    assert result['status'] == 'verified', result
    for wrong_metric in wrong_metrics:
        payload['metric'] = wrong_metric
        result = register_financial_fact(env.db_path, 'Jprefix', payload)
        assert result['status'] != 'verified' and '指标' in result['reason'], result


@pytest.mark.parametrize('format', ['pdf', 'html'])
@pytest.mark.parametrize('metric,wrong_metric', [
    ('营业总收入', '营业收入'), ('营业收入', '营业总收入'),
    ('营业总成本', '营业成本'), ('营业成本', '成本'),
])
def test_verified_specific_metric_cannot_be_relabelled_in_visible_report(env, format, metric, wrong_metric):
    payload = _prefixed_row_fact(env, format, '其中：' + metric)
    payload['metric'] = metric
    fact = register_financial_fact(env.db_path, 'Jprefix', payload)
    assert fact['status'] == 'verified', fact
    sentence = f'示例公司{metric}100万元。'
    report = normalize_report({'schema_version': '2', 'summary': sentence, 'summary_claim_ids': ['amount'],
        'claims': [{'claim_id': 'amount', 'type': 'fact', 'text': sentence, 'value': 100,
                    'unit': '万元', 'fact_id': fact['fact_id']}],
        'key_findings': [{'type': 'fact', 'text': sentence, 'claim_ids': ['amount']}],
        'comparison': {'headers': ['指标', '2024年'],
                       'rows': [[metric, {'value': 100, 'unit': '万元', 'claim_id': 'amount'}]]}}, '核验指标口径')
    scope = [payload['citation']['source_id']]
    baseline = verify_report(env.db_path, 'Jprefix', scope, report)
    assert baseline['all_checks_passed'], baseline['problems']
    for location in ('summary', 'claim_text', 'claim_metric', 'table_label'):
        changed = copy.deepcopy(report)
        if location == 'summary':
            changed['summary'] = sentence.replace(metric, wrong_metric)
        elif location == 'claim_text':
            changed['claims'][0]['text'] = sentence.replace(metric, wrong_metric)
        elif location == 'claim_metric':
            changed['claims'][0]['metric'] = wrong_metric
        else:
            changed['comparison']['rows'][0][0] = wrong_metric
        checks = verify_report(env.db_path, 'Jprefix', scope, changed)
        expected_reason = '主张metric' if location == 'claim_metric' else '指标'
        assert not checks['all_checks_passed'], (location, checks)
        assert any(expected_reason in p['reason'] for p in checks['problems']), (location, checks)
