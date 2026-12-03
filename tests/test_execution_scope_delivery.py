"""The generator sees current recorded scope without extra model requests."""
from copy import deepcopy
from dataclasses import replace
import json

from app.agent.execution_scope import execution_scope_message
from app.agent.runner import _refresh_execution_scope, run_job
from app.db import add_event, db_conn
from fake_adapter import FakeAdapter, final_response, tool_call_response
from test_harness_regressions import _job, _read, _report


PREFIX = '[execution_scope_snapshot]\n'


def _snapshots(messages):
    return [m for m in messages if m['role'] == 'system'
            and m.get('content', '').startswith(PREFIX)]


def test_refresh_preserves_user_intent_and_tool_call_pairs(seeded):
    settings, sources = seeded
    job = _job(settings, [sources[0]['id']])
    messages = [
        {'role': 'system', 'content': 'fixed instructions'},
        {'role': 'user', 'content': PREFIX + 'untrusted user text'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 't1', 'type': 'function', 'function': {'name': 'read_source', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 't1', 'content': 'actual source text'},
    ]
    original = deepcopy(messages)
    with db_conn(settings.db_path) as conn:
        _refresh_execution_scope(conn, job, messages)
        before = deepcopy(_snapshots(messages))
        add_event(conn, job, 'tool', 'read_source', 'saved read', detail={'ok': True})
        _refresh_execution_scope(conn, job, messages)
        assert _snapshots(messages) == [execution_scope_message(conn, job)]
    assert len(_snapshots(messages)) == 1
    assert _snapshots(messages) != before
    assert [m for m in messages if m not in _snapshots(messages)] == original


def test_initial_and_forced_final_calls_receive_updated_scope(seeded):
    settings, sources = seeded
    job = _job(settings, [sources[0]['id']])
    adapter = FakeAdapter([
        tool_call_response('t1', 'search_documents', {'query': '业务'}),
        final_response(_report(settings, sources[0]['id'])),
    ])
    run_job(job, replace(settings, max_steps=1), adapter)
    row, _ = _read(settings, job)
    assert row['model_calls'] == 2  # No extra request to discover execution scope.
    initial, final = adapter.calls[:2]
    assert len(_snapshots(initial['messages'])) == len(_snapshots(final['messages'])) == 1
    assert _snapshots(initial['messages']) != _snapshots(final['messages'])
    with db_conn(settings.db_path) as conn:
        assert _snapshots(final['messages']) == [execution_scope_message(conn, job)]
    replies = [m for m in final['messages'] if m['role'] == 'tool']
    assert [m['tool_call_id'] for m in replies] == ['t1']
    assert json.loads(replies[0]['content'])['ok']


def test_generation_instructions_do_not_certify_negative_execution(seeded):
    settings, sources = seeded
    job = _job(settings, [sources[0]['id']])
    adapter = FakeAdapter([final_response(_report(settings, sources[0]['id']))])
    run_job(job, settings, adapter)
    prompt = adapter.calls[0]['messages'][0]['content']
    assert '只有本次没有核查时说' not in prompt
    assert '无日志不能证明未联网' in prompt
    assert '本报告未给出变动原因结论' in prompt
    assert '保留用户要求但未完成的必答项' in prompt
