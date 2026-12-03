"""P0 original evidence must bind a sign and the selected issuer, not a shared title."""
import json

import pytest

from app.db import db_conn, utcnow_iso
from app.financial_facts import register_financial_fact
from app.ingestion.ingest import ingest_fetched_document, ingest_upload
from app.ingestion.urlfetch import FetchedPage
from app.research_store import seed_job_sources


def _prepare(env, text=None, html=None):
    if html:
        source = ingest_fetched_document(env.db_path, FetchedPage(
            'https://example.com/comparison', 'text/html', '', '两家公司比较', '2025-01-01', html.encode()),
            max_bytes=100000)
    else:
        source = ingest_upload(env.db_path, '独立证据.txt', text.encode(), max_bytes=10000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at)"
                     " VALUES ('Jentity','核验实体','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jentity', [source['source_id']])
        chunk = dict(conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone())
    return {'entity': '示例公司', 'metric': '营业收入', 'period_start': '2024-01-01',
            'period_end': '2024-12-31', 'raw_number': '100', 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': chunk['text']}}, chunk


@pytest.mark.parametrize('sign', ['−', '﹣', '－', '–', '—'])
def test_unicode_minus_cannot_be_registered_as_positive(env, sign):
    payload, _ = _prepare(env, f'示例公司2024年营业收入{sign}100人民币元。')
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] != 'verified'
    payload['raw_number'] = '-100'
    result = register_financial_fact(env.db_path, 'Jentity', payload)
    assert result['status'] == 'verified' and result['value'] == '-100', result


def test_whole_chunk_cannot_supply_entity_from_a_different_sentence(env):
    payload, _ = _prepare(env, '示例公司2024年营业收入100人民币元。其他公司2024年营业收入80人民币元。')
    payload['entity'] = '其他公司'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] != 'verified'
    payload['entity'] = '示例公司'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] == 'verified'
    payload['entity'], payload['raw_number'] = '其他公司', '80'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] == 'verified'


def test_comparison_caption_cannot_replace_selected_short_issuer(env):
    payload, chunk = _prepare(env, html=(
        '<table><caption>贵州茅台与五粮液财务表 单位：人民币元</caption>'
        '<tr><th>公司指标</th><th>2024年</th></tr>'
        '<tr><th>贵州茅台营业收入</th><td>100</td></tr>'
        '<tr><th>五粮液营业收入</th><td>80</td></tr></table>'))
    table = json.loads(chunk['metadata_json'])['tables'][0]
    selected = next(cell for cell in table['cells'] if cell['text'] == '100')
    payload['cell'] = {'table_id': table['table_id'], 'cell_id': selected['cell_id']}
    payload['entity'] = '五粮液'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] != 'verified'
    payload['entity'] = '贵州茅台'
    result = register_financial_fact(env.db_path, 'Jentity', payload)
    assert result['status'] == 'verified', result


def test_attributable_profit_cannot_be_registered_as_unspecified_net_profit(env):
    payload, _ = _prepare(env, '示例公司2024年归母净利润100人民币元。')
    payload['metric'] = '净利润'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] != 'verified'
    payload['metric'] = '归母净利润'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] == 'verified'


def test_company_name_containing_conjunction_is_not_mistaken_for_comparison(env):
    payload, _ = _prepare(env, '和邦生物2024年营业收入100人民币元。')
    payload['entity'] = '和邦生物'
    assert register_financial_fact(env.db_path, 'Jentity', payload)['status'] == 'verified'
