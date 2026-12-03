"""Offline parser → cell → fact → calculation → shared visible claim integration."""
import copy
import json

from app.agent.report import normalize_report
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_fetched_document
from app.ingestion.urlfetch import FetchedPage
from app.research_store import seed_job_sources


def test_html_cells_feed_calculation_and_shared_claims_without_model_retyping(env):
    raw = ('<h1>测试公司</h1><p>单位：元 币种：人民币</p>'
           '<table><tr><th>指标</th><th>2024年</th><th>2023年</th></tr>'
           '<tr><th scope="row">营业收入</th><td>100</td><td>80</td></tr></table>').encode()
    source = ingest_fetched_document(env.db_path, FetchedPage(
        'https://example.com/report', 'text/html', 'unused', '测试公司年度报告', '2025-03-01', raw),
        max_bytes=100000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jhtmlnumeric','对比营业收入','research','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jhtmlnumeric', [source['source_id']])
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        table = json.loads(chunk['metadata_json'])['tables'][0]
    assert '10080' not in chunk['text']
    ctx = ToolContext(env.db_path, 'Jhtmlnumeric', [source['source_id']], 20)
    facts = []
    for year, value in [(2024, 100), (2023, 80)]:
        cell = next(cell for cell in table['cells'] if cell['text'] == str(value))
        fact = run_tool(ctx, 'register_financial_fact', json.dumps({
            'entity': '测试公司', 'metric': '营业收入', 'period_start': f'{year}-01-01',
            'period_end': f'{year}-12-31', 'raw_number': str(value), 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': chunk['text']},
            'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}}, ensure_ascii=False))
        assert fact['ok'] and fact['status'] == 'verified', fact
        facts.append(fact)
    calculation = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous', 'inputs': {
        'current': {'fact_id': facts[0]['fact_id']}, 'previous': {'fact_id': facts[1]['fact_id']}}}))
    assert calculation['ok'] and calculation['result'] == '20' and calculation['unit'] == '元'
    claims = [
        {'claim_id': 'current', 'type': 'fact', 'text': '测试公司2024年营业收入100元。',
         'value': 100, 'unit': '元', 'fact_id': facts[0]['fact_id']},
        {'claim_id': 'previous', 'type': 'fact', 'text': '测试公司2023年营业收入80元。',
         'value': 80, 'unit': '元', 'fact_id': facts[1]['fact_id']},
        {'claim_id': 'difference', 'type': 'calculation', 'text': '两年营业收入相差20元。',
         'value': 20, 'unit': '元', 'calc_id': calculation['calc_id']},
    ]
    report = normalize_report({'schema_version': '2', 'summary': ''.join(c['text'] for c in claims),
        'summary_claim_ids': [c['claim_id'] for c in claims], 'claims': claims,
        'key_findings': [{'type': c['type'], 'text': c['text'], 'claim_ids': [c['claim_id']],
                         **({'calc_id': c['calc_id'], 'result_value': c['value'], 'result_unit': c['unit']}
                            if c.get('calc_id') else {})} for c in claims],
        'comparison': {'headers': ['指标', '2024年', '2023年', '差额'], 'rows': [['营业收入',
            {'value': 100, 'unit': '元', 'claim_id': 'current'},
            {'value': 80, 'unit': '元', 'claim_id': 'previous'},
            {'value': 20, 'unit': '元', 'claim_id': 'difference', 'calc_id': calculation['calc_id']}]]}}, '对比营业收入')
    verified = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert verified['all_checks_passed'], verified['problems']
    from app.agent.report import report_to_markdown
    from app.financial_facts import get_financial_fact
    with db_conn(env.db_path) as conn:
        job = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (ctx.job_id,)).fetchone())
        source_row = dict(conn.execute('SELECT * FROM sources WHERE id=?', (source['source_id'],)).fetchone())
        registered = [get_financial_fact(conn, ctx.job_id, fact['fact_id']) for fact in facts]
        calculations = [dict(row) for row in conn.execute('SELECT * FROM calculations WHERE job_id=?', (ctx.job_id,))]
    markdown = report_to_markdown(report, job, [source_row], verified, calculations, financial_facts=registered)
    assert '摘要证据：' in markdown and '[主张·current]' in markdown
    assert f"[事实·{facts[0]['fact_id']}]" in markdown
    assert f"[计算·{calculation['calc_id']}]" in markdown
    assert '文档数值事实（FinancialFact）' in markdown and '原始数字：100' in markdown
    assert '2024-01-01～2024-12-31' in markdown and '币种：CNY' in markdown
    assert f"输入证据：current → [事实·{facts[0]['fact_id']}]" in markdown
    bad = copy.deepcopy(report)
    bad['summary'] = '测试公司营业收入999元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, bad)['all_checks_passed']
    bad = copy.deepcopy(report)
    bad['comparison']['rows'][0][1]['value'] = 999
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, bad)['all_checks_passed']
    bad = copy.deepcopy(report)
    bad['summary'] = '测试公司2024年营业收入100万元。'
    bad['summary_claim_ids'] = ['current']
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, bad)['all_checks_passed']
