"""Real SQLite tests: complete payload retention, scoped paging and tool pairing."""
import json
import time

import pytest

from app.agent.context import ContextError, compact_tools, encoded, model_result, read_result
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso


@pytest.fixture
def ctx(env):
    with db_conn(env.db_path) as conn:
        for job_id in ('Jcontext', 'Jother'):
            conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES (?,?,'[]','running',?)",
                         (job_id, '上下文验证', utcnow_iso()))
    return ToolContext(env.db_path, 'Jcontext', [], 20, settings=env)


def test_big_payload_keeps_exact_records_and_can_page_back(ctx):
    records = [{'data_id': f'D{i}', 'value': i * -0.125, 'unit': 'CNY',
                'period_end': '2024-12-31', 'raw': 'a' * 500} for i in range(100)]
    payload = {'ok': True, 'records': records, 'metadata': {'publish_date': None},
               'rows': [{'original': 'b' * 9000}] * 20}
    visible = model_result(ctx, 'get_domestic_dataset', payload)
    assert len(encoded(visible)) < 20000 and visible['context_truncated']
    assert 'path相对完整原始payload' in visible['note']
    assert '用/records，不能用/preview/records' in visible['note']
    shown = visible['preview']['records']
    assert shown and shown == records[:len(shown)]  # No partial record or number rewriting.
    rid = visible['stored_result']['result_id']
    result = read_result(ctx, {'result_id': rid, 'path': '/records', 'offset': 20, 'limit': 3})
    assert result['value'] == records[20:23] and result['next_offset'] == 23
    with pytest.raises(ContextError, match='原始records字段用/records'):
        read_result(ctx, {'result_id': rid, 'path': '/preview/records'})
    raw = read_result(ctx, {'result_id': rid, 'path': '/rows/0/original', 'offset': 0})
    assert raw['value'] == payload['rows'][0]['original']


def test_results_are_job_scoped_integrity_checked_and_not_arbitrary_files(ctx):
    visible = model_result(ctx, 'test', {'large': 'x' * 30000})
    rid = visible['stored_result']['result_id']
    other = ToolContext(ctx.db_path, 'Jother', [], 20)
    with pytest.raises(ContextError, match='不属于'):
        read_result(other, {'result_id': rid})
    assert run_tool(ctx, 'read_tool_result', json.dumps({'result_id': '/etc/passwd'}))['ok'] is False
    with db_conn(ctx.db_path) as conn:
        conn.execute('UPDATE tool_result_payloads SET payload_json=? WHERE result_id=?', ('{}', rid))
    with pytest.raises(ContextError, match='校验失败'):
        read_result(ctx, {'result_id': rid})


def test_compaction_preserves_user_system_and_tool_call_pairs(ctx):
    messages = [{'role': 'system', 'content': '投资条件及工具规则'},
                {'role': 'user', 'content': '比较三年数据，保留币种和期间'}]
    for i in range(8):
        messages.extend([{'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(i), 'type': 'function'}]},
                         {'role': 'tool', 'tool_call_id': str(i), 'name': 'test',
                          'content': encoded({'ok': True, 'records': ['x' * 3000] * 10})}])
    original = [dict(item) for item in messages]
    compact_tools(ctx, messages, 45000)
    assert len(encoded(messages)) <= 45000 and messages[:2] == original[:2]
    assert [m.get('tool_call_id') for m in messages if m['role'] == 'tool'] == [str(i) for i in range(8)]
    assert [m for m in messages if m['role'] == 'assistant'] == [m for m in original if m['role'] == 'assistant']
    handle = json.loads(messages[3]['content'])['stored_result']['result_id']
    assert read_result(ctx, {'result_id': handle, 'path': '/records', 'limit': 1})['value'] == ['x' * 3000]
    with db_conn(ctx.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE name='tool_context_compacted'").fetchone()[0] == 1


def test_narrow_path_required_for_oversized_item_and_pointer_escape(ctx):
    payload = {'rows': [{'a/b': {'~key': 'x' * 20000}}]}
    rid = model_result(ctx, 'test', payload)['stored_result']['result_id']
    page = read_result(ctx, {'result_id': rid, 'path': '/rows'})
    assert page['needs_narrower_path'] and page['value'] == []
    text = read_result(ctx, {'result_id': rid, 'path': '/rows/0/a~1b/~0key', 'offset': 12000})
    assert len(text['value']) == 8000 and text['next_offset'] is None
    with pytest.raises(ContextError):
        read_result(ctx, {'result_id': rid, 'path': '/not-found'})


def test_cancelled_jobs_cannot_store_and_small_results_remain_unchanged(ctx):
    small = {'ok': True, 'records': [{'value': 0, 'unit': '%'}]}
    assert model_result(ctx, 'test', small) is small
    with db_conn(ctx.db_path) as conn:
        conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (ctx.job_id,))
    with pytest.raises(ContextError, match='取消'):
        model_result(ctx, 'test', {'large': 'x' * 30000})


def test_input_budget_does_not_silently_drop_user_conditions(ctx):
    messages = [{'role': 'system', 'content': 's' * 5000}, {'role': 'user', 'content': 'u' * 5000}]
    before = encoded(messages)
    with pytest.raises(ContextError, match='字符预算'):
        compact_tools(ctx, messages, 1000)
    assert encoded(messages) == before


def test_report_reserve_can_compact_after_acquisition_deadline_and_preserves_error(ctx):
    ctx.deadline = time.monotonic() - 1
    ctx.context_deadline = time.monotonic() + 60
    messages = [{'role': 'system', 'content': '用户条件不能丢弃'},
                {'role': 'assistant', 'tool_calls': [{'id': 'failed'}]},
                {'role': 'tool', 'tool_call_id': 'failed', 'name': 'search_web',
                 'content': encoded({'ok': False, 'error': {'code': 'provider_timeout', 'message': '测试失败'},
                                     'diagnostic': 'x' * 5000})}]
    compact_tools(ctx, messages, 2000)
    visible = json.loads(messages[-1]['content'])
    assert visible['ok'] is False and visible['error']['code'] == 'provider_timeout'
    assert visible['error']['message'] == '测试失败'
    assert len(encoded(messages)) <= 2000
    stored = read_result(ctx, {'result_id': visible['stored_result']['result_id'], 'path': '/diagnostic'})
    assert stored['value'] == 'x' * 5000


@pytest.mark.parametrize('explicit_context_deadline', [False, True])
def test_context_persistence_rejects_total_deadline_or_default_expired_deadline(ctx, explicit_context_deadline):
    ctx.deadline = time.monotonic() - 1
    if explicit_context_deadline:
        ctx.context_deadline = time.monotonic() - 1
    messages = [{'role': 'tool', 'name': 'test', 'tool_call_id': 'late',
                 'content': encoded({'ok': True, 'data': 'x' * 5000})}]
    with pytest.raises(ContextError, match='超时'):
        compact_tools(ctx, messages, 2000)
    with db_conn(ctx.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM tool_result_payloads WHERE job_id=?', (ctx.job_id,)).fetchone()[0] == 0
