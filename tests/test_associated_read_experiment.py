"""Offline associated-read harness accounting; synthetic evidence only."""
import json
from pathlib import Path

import pytest

from app.agent.context import encoded
from app.agent.tools import ToolContext
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from evals.associated_read import (
    CONTEXT_CHARS, _displayed_ids, _paired_reason, _score_view,
    _summarize_strategy, append_tool_view, design_manifest, evaluate,
)

ROOT = Path(__file__).resolve().parents[1]


def context(env):
    source = ingest_upload(env.db_path, '软件夹具.txt', '软件夹具材料。'.encode(), max_bytes=10000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,status,source_ids_json,created_at) VALUES "
                     "('Jassociatedtest','软件夹具','running',?,?)", (json.dumps([source['source_id']]), utcnow_iso()))
    return ToolContext(env.db_path, 'Jassociatedtest', [source['source_id']], 20), source['source_id']


def test_predeclared_design_pins_raw_gold_query_k_and_budget_before_retrieval(tmp_path):
    cache = ROOT / 'data/evaluations/seed-preparation-20261021/production-parser'
    if not (cache / 'summary.json').is_file():
        pytest.skip('optional saved production parser cache missing')
    design = design_manifest(ROOT, tmp_path, cache, ROOT / 'evals/versions/evidence-v2')
    assert design['registration_status'] == 'frozen_before_initial_retrieval'
    assert design['initial_k'] == 8 and design['max_extra_read_calls'] == 4
    assert design['serialized_context_char_cap'] == 20000
    assert 'rank1' in design['initial_read_policy'] and 'K8 is not eight' in design['initial_read_policy']
    assert 'search result' in design['context_accounting']
    assert set(design['source_sha256']) >= {'evals/associated_structure.py', 'evals/graders.py'}
    assert design['applicable_complete_evidence_denominator'] == 5


def test_search_and_all_read_wrappers_share_one_exact_tool_body_cap(env):
    ctx, sid = context(env)
    messages = [{'role': 'user', 'content': '固定问题不进入工具正文预算'}]
    search = {'ok': True, 'results': [{'source_id': sid, 'chunk_id': 1, 'page': 1,
                                      'snippet': '初始搜索线索' * 60}]}
    shown = append_tool_view(messages, ctx, 'search_documents', {'query': '收入', 'limit': 8}, search, cap=1500)
    assert shown is not None
    search_characters = len(messages[-1]['content'])
    payload = {'ok': True, 'source_id': sid, 'anchor_chunk_id': 1,
               'chunks': [{'chunk_id': 1, 'page': 1, 'text': '收入原文' * 300,
                           'metadata': {'large_unused_blob': '秘密元数据' * 1000}}]}
    result = append_tool_view(messages, ctx, 'read_source', {'source_id': sid, 'chunk_id': 1, 'context': 1}, payload, cap=1500)
    charged = sum(len(message['content']) for message in messages if message['role'] == 'tool')
    assert charged <= 1500
    assert len(encoded(messages)) <= 1500
    assert charged >= search_characters
    if result:
        assert charged == search_characters + len(messages[-1]['content'])
    else:
        assert charged == search_characters
    assert '秘密元数据' not in encoded(messages)


def test_hidden_metadata_never_counts_as_visible_body_and_ids_are_not_raw_ids(env):
    ctx, sid = context(env)
    payload = {'ok': True, 'source_id': sid, 'anchor_chunk_id': 1,
        'chunks': [{'chunk_id': 1, 'page': 1, 'text': '无关正文',
                    'metadata': {'secret': '营业收入123.45元人民币' * 600}}]}
    messages = [{'role': 'user', 'content': '123.45是金标信息，也不能算原文已见'}]
    outcome = append_tool_view(messages, ctx, 'read_source', {'source_id': sid, 'chunk_id': 1, 'context': 1}, payload)
    assert outcome is not None
    chunks = {'1': {'id': 1, 'source_id': sid, 'page': 1}}
    expected = {'evidence_sets': [[{'anchor_id': 'value', 'document_id': 'd', 'page': 1,
                                  'tokens': ['营业收入', '123.45']}]]}
    score, _ = _score_view(messages, chunks, {sid: 'd'}, expected)
    assert score['complete'] is False and score['recall'] == 0
    summary = _summarize_strategy(messages, [payload], [outcome], chunks, {sid: 'd'}, expected, 1, [])
    assert summary['visible_chunk_ids'] == [1]
    assert summary['serialized_context_characters'] <= CONTEXT_CHARS


def test_displayed_ids_require_real_source_and_page_and_ignore_nested_metadata():
    chunks = {'1': {'id': 1, 'source_id': 'S1', 'page': 10},
              '2': {'id': 2, 'source_id': 'S1', 'page': 11}}
    visible = {'source_id': 'S1', 'preview': {'chunks': [
        {'chunk_id': 1, 'page': 10, 'text': '可见正文', 'metadata': {'chunk_id': 2, 'page': 11, 'text': '隐藏'}},
        {'chunk_id': 2, 'source_id': 'Sout', 'page': 11, 'text': '越界正文'}]}}
    assert _displayed_ids(visible, chunks) == {1}


def test_k8_target_hit_with_only_header_read_is_a_ranking_read_policy_gap():
    before = {'constructed_context_evidence': {'applicable': True, 'complete': False, 'recall': .5},
              'raw_evidence': {'complete': False, 'matched': ['header']}, 'raw_target_first_rank': None}
    after = {**before, 'extra_read_calls': 0}
    result = _paired_reason({'first_target_rank': 5}, before, after)
    assert result['reason'] == 'K8_target_hit_but_fixed_rank1_read_policy_or_ranking_gap'
    assert _paired_reason({'first_target_rank': None}, before, after)['reason'].startswith('frozen_target_initial_K8_miss')


def test_unanswerable_case_is_not_complete_evidence_success():
    record = {'constructed_context_evidence': {'applicable': False, 'complete': None, 'recall': None}}
    assert _paired_reason({'first_target_rank': None}, record, record)['change'] == 'not_applicable'


def test_existing_output_refuses_another_experiment_before_any_source_read(tmp_path):
    output = tmp_path / 'prior'; output.mkdir()
    with pytest.raises(ValueError, match='cannot be overwritten or retried'):
        evaluate(ROOT, output, tmp_path / 'nonexistent-cache')
