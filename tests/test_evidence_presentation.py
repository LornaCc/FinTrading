"""Saved real failure payload → production tool display, without model calls.

The compressed fixture embeds exact original payloads and old visible responses,
plus original trace/database/artifact SHA-256 and message indices. It is a
presentation regression, not a fresh Agent quality result or new gold label.
"""
import copy
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from app.agent.context import (READ_CHARS, RESULT_CHARS, ContextError, _preview,
                               encoded, model_result, read_result)
from app.agent.presentation import chunk_view
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso
from app.research_store import seed_job_sources


@pytest.fixture
def saved_reads():
    path = Path(__file__).parent / 'fixtures/evidence_read_source_moutai_2024.json.gz'
    fixture = json.loads(gzip.decompress(path.read_bytes()))
    assert len(fixture['reads']) == 2
    for read in fixture['reads']:
        assert hashlib.sha256(encoded(read['original_payload']).encode()).hexdigest() == read['original_payload_sha256']
        assert read['trace_line_1based'] > 0 and read['tool_message_index'] > 0
    return fixture['reads']


@pytest.fixture
def real_chunks_ctx(env, saved_reads):
    payload = saved_reads[1]['original_payload']
    source_id = payload['source_id']
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO sources(id,kind,name,url,publish_date,fetched_at,content_hash,status,created_at)'
                     " VALUES (?,'url',?,?,?,?,?,'ready',?)", (
                         source_id, payload['source_name'], payload['url'], payload['publish_date'],
                         utcnow_iso(), 'saved-regression', utcnow_iso()))
        for chunk in payload['chunks']:
            start, end = map(int, chunk['paragraph'].split('-'))
            conn.execute('INSERT INTO chunks(id,source_id,seq,page,para_start,para_end,char_start,char_end,text,metadata_json)'
                         ' VALUES (?,?,?,?,?,?,?,?,?,?)', (
                             chunk['chunk_id'], source_id, chunk['chunk_id'], chunk['page'], start, end,
                             0, len(chunk['text']), chunk['text'], encoded(chunk['metadata'])))
        for job_id in ('Jpresentation', 'Jother'):
            conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES (?,?,'[]','running',?)",
                         (job_id, '保存的真实失败响应展示回归', utcnow_iso()))
        seed_job_sources(conn, 'Jpresentation', [source_id])
    return ToolContext(env.db_path, 'Jpresentation', [source_id], 20, settings=env)


@pytest.mark.parametrize('index', [0, 1])
def test_first_real_read_now_shows_target_text_and_revenue_same_budget(real_chunks_ctx, saved_reads, index):
    saved = saved_reads[index]
    old = saved['visible_payload']
    assert [item['chunk_id'] for item in old['preview']['chunks']] == [318, 319]
    assert '170,899,152,276.34' not in encoded(old)
    raw = run_tool(real_chunks_ctx, 'read_source', encoded(saved['arguments']))
    anchor = saved['arguments']['chunk_id']
    assert raw['anchor_chunk_id'] == anchor
    assert raw['read_count'] == len(raw['chunks']) and raw['read_budget'] == 20
    assert [item['chunk_id'] for item in raw['chunks']] == [item['chunk_id'] for item in saved['original_payload']['chunks']]
    shown = model_result(real_chunks_ctx, 'read_source', raw)
    assert len(encoded(shown)) <= RESULT_CHARS
    preview = shown['preview']
    assert preview['chunks'][0]['chunk_id'] == anchor
    assert preview['shown_chunks'] == preview['total_chunks'] == len(raw['chunks'])
    for item in preview['chunks']:
        original = raw['chunks'][int(item['original_path'].split('/')[-1])]
        assert item['text'] == original['text']
        assert item['page'] == original['page'] and item['source_id'] == raw['source_id']
    assert '170,899,152,276.34' in encoded(preview)
    assert '147,693,604,994.14' in encoded(preview)
    assert '表头第1行：项目 | 附注 | 2024 年度 | 2023 年度' in encoded(preview)
    assert '单位：元' in encoded(preview) and '币种：CNY' in encoded(preview)
    # Full metadata/cells remain byte-identical under the stored original.
    with db_conn(real_chunks_ctx.db_path) as conn:
        stored = conn.execute('SELECT payload_json FROM tool_result_payloads WHERE result_id=?',
                              (shown['stored_result']['result_id'],)).fetchone()[0]
    assert json.loads(stored) == raw
    assert real_chunks_ctx.read_count == len(raw['chunks'])  # Display never charges an extra material read.


def test_selected_oversized_chunk_and_scalar_keep_real_location(real_chunks_ctx, saved_reads):
    raw = copy.deepcopy(saved_reads[0]['original_payload'])
    raw['anchor_chunk_id'] = 320
    shown = model_result(real_chunks_ctx, 'read_source', raw)
    result_id = shown['stored_result']['result_id']
    projected = read_result(real_chunks_ctx, {'result_id': result_id, 'path': '/chunks/2'})
    assert projected['context_truncated']
    assert projected['value']['text'] == raw['chunks'][2]['text']
    assert '170,899,152,276.34' in projected['value']['text']
    assert projected['value']['metadata_path'] == '/chunks/2/metadata'
    assert len(encoded(projected)) <= READ_CHARS
    scalar = read_result(real_chunks_ctx, {'result_id': result_id, 'path': '/chunks/2/text'})
    assert scalar['value'] == raw['chunks'][2]['text']
    assert scalar['source_location'] == {'source_id': raw['source_id'], 'chunk_id': 320,
                                        'page': 63, 'paragraph': '11-15', 'original_path': '/chunks/2'}
    # Projected reordering is explicit; original pointer /chunks/0 still means 318.
    first = read_result(real_chunks_ctx, {'result_id': result_id, 'path': '/chunks/0'})
    assert first['value']['chunk_id'] == 318
    cells = read_result(real_chunks_ctx, {'result_id': result_id,
                       'path': '/chunks/2/metadata/tables/0/cells', 'offset': 1, 'limit': 2})
    assert cells['value'] == raw['chunks'][2]['metadata']['tables'][0]['cells'][1:3]


def test_read_chunks_page_is_useful_without_changing_original_offsets(real_chunks_ctx, saved_reads):
    raw = saved_reads[1]['original_payload']
    result_id = model_result(real_chunks_ctx, 'read_source', raw)['stored_result']['result_id']
    page = read_result(real_chunks_ctx, {'result_id': result_id, 'path': '/chunks', 'offset': 2, 'limit': 2})
    assert [item['chunk_id'] for item in page['value']] == [320, 321]
    assert page['next_offset'] == 4 and page['total'] == 7
    assert page['value'][0]['text'] == raw['chunks'][2]['text']
    assert len(encoded(page)) <= READ_CHARS
    entire_page = read_result(real_chunks_ctx, {'result_id': result_id, 'path': '/chunks', 'limit': 20})
    assert [item['chunk_id'] for item in entire_page['value']] == [item['chunk_id'] for item in raw['chunks']]
    assert all(item['text'] == original['text'] for item, original in zip(entire_page['value'], raw['chunks']))
    assert entire_page['next_offset'] is None
    root = read_result(real_chunks_ctx, {'result_id': result_id})
    assert root['value']['source_id'] == raw['source_id']
    assert '170,899,152,276.34' in encoded(root)
    other = ToolContext(real_chunks_ctx.db_path, 'Jother', [], 20)
    with pytest.raises(ContextError, match='不属于'):
        read_result(other, {'result_id': result_id, 'path': '/chunks/2/text'})


def test_exact_table_context_is_bound_to_its_own_metadata(saved_reads):
    chunk = saved_reads[0]['original_payload']['chunks'][2]
    projected = chunk_view(chunk, '/chunks/2', 'Seval_moutai_2024')
    table = projected['table_context'][0]
    original = chunk['metadata']['tables'][0]
    assert table['table_id'] == original['table_id']
    assert table['unit_evidence'] == original['unit_evidence']
    assert table['currency_evidence'] == original['currency_evidence']
    assert all(item['page'] == 63 for item in table['headers'])
    assert table['headers'][2]['text'] == '2024 年度'
    assert table['headers'][2]['original_path'] == '/chunks/2/metadata/tables/0/headers/2'
    unrelated = copy.deepcopy(chunk)
    unrelated['metadata']['tables'] = [{'table_id': 'unknown', 'unit': None, 'headers': []}]
    view = chunk_view(unrelated, '/chunks/2')
    assert view['table_context'][0]['unit'] is None
    assert 'headers' not in view['table_context'][0] and 'currency' not in view['table_context'][0]


def test_huge_text_is_explicit_and_recoverable_not_cut_mid_number(real_chunks_ctx):
    payload = {'ok': True, 'source_id': 'Slarge', 'anchor_chunk_id': 1,
               'chunks': [{'chunk_id': 1, 'page': 1, 'text': '123456789.012345' * 3000,
                           'metadata': {'raw': 'x' * 5000}}]}
    shown = model_result(real_chunks_ctx, 'read_source', payload)
    item = shown['preview']['chunks'][0]
    assert 'text' not in item and item['needs_narrower_path']
    assert item['text_path'] == '/chunks/0/text'
    assert len(encoded(shown)) <= RESULT_CHARS
    read = read_result(real_chunks_ctx, {'result_id': shown['stored_result']['result_id'],
                                       'path': item['text_path']})
    assert read['value'] == payload['chunks'][0]['text'][:READ_CHARS]
    assert read['next_offset'] == READ_CHARS


def test_generic_preview_never_prioritizes_metadata_over_evidence():
    payload = {'metadata': {'raw': 'x' * 9000}, 'text': '营业收入 100 元',
               'chunks': [{'chunk_id': 1, 'text': '目标 200 元'}]}
    preview = _preview(payload, 1000)
    assert preview['text'] == payload['text'] and preview['chunks'] == payload['chunks']
    assert 'metadata' not in preview


def test_small_neighboring_text_also_puts_target_first_without_reordering_raw(real_chunks_ctx):
    payload = {'ok': True, 'source_id': 'Ssmall', 'anchor_chunk_id': 2,
               'chunks': [{'chunk_id': 1, 'page': 1, 'text': '前文'},
                          {'chunk_id': 2, 'page': 1, 'text': '目标 100 元'}]}
    shown = model_result(real_chunks_ctx, 'read_source', payload)
    assert [item['chunk_id'] for item in shown['preview']['chunks']] == [2, 1]
    assert shown['preview']['chunks'][0]['original_path'] == '/chunks/1'
    raw = read_result(real_chunks_ctx, {'result_id': shown['stored_result']['result_id'], 'path': '/chunks/0/text'})
    assert raw['value'] == '前文'


def test_original_read_budget_is_enforced_before_display(real_chunks_ctx, saved_reads):
    real_chunks_ctx.read_budget = 4
    result = run_tool(real_chunks_ctx, 'read_source', encoded(saved_reads[0]['arguments']))
    assert result['error']['code'] == 'read_budget_exceeded'
    assert real_chunks_ctx.read_count == 0
