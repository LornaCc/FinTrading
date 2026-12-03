"""Exercise the public document tool, including scope and raw-source readback."""
import json

from app.agent.tools import ToolContext, run_tool
from app.ingestion.ingest import ingest_upload


def test_natural_query_uses_production_retrieval_and_returns_readable_source(env):
    text = '曜石科技\n\n合并利润表\n2024年度 2023年度 单位：元 币种：人民币\n营业收入 | 120 | 100'
    source = ingest_upload(env.db_path, '曜石科技2024年度报告.txt', text.encode(), max_bytes=10000)
    ctx = ToolContext(env.db_path, 'Jretrieval-tool', [source['source_id']], 10)
    question = '根据曜石科技2024年度报告合并利润表，2024年营业收入是多少？请注明原文位置。'
    result = run_tool(ctx, 'search_documents', json.dumps({'query': question, 'limit': 3}))
    assert result['ok'] and 0 < result['total'] <= 3
    assert result['search_trace']['original_query'] == question
    assert all(row['source_id'] == source['source_id'] for row in result['results'])
    hit = result['results'][0]
    read = run_tool(ctx, 'read_source', json.dumps({
        'source_id': hit['source_id'], 'chunk_id': hit['chunk_id'], 'context': 0,
    }))
    assert read['ok'] and '营业收入 | 120 | 100' in read['chunks'][0]['text']
    # Retrieval does not invent a verified fact or alter the source text.
    assert 'fact_id' not in result and 'calc_id' not in result


def test_production_fallback_cannot_search_unselected_source(env):
    selected = ingest_upload(env.db_path, '曜石科技说明.txt',
                             '仅有产品介绍，没有财务数字。'.encode(), max_bytes=10000)
    foreign = ingest_upload(env.db_path, '远帆集团2024年度报告.txt',
                            '远帆集团 2024年度 营业收入 999 元。'.encode(), max_bytes=10000)
    ctx = ToolContext(env.db_path, 'Jretrieval-scope', [selected['source_id']], 10)
    result = run_tool(ctx, 'search_documents', json.dumps({
        'query': '根据曜石科技2024年度报告，营业收入是多少元？',
    }))
    assert result['ok'] and result['results'] == []
    rejected = run_tool(ctx, 'search_documents', json.dumps({
        'query': '营业收入', 'source_id': foreign['source_id'],
    }))
    assert not rejected['ok'] and rejected['error']['code'] == 'invalid_params'
