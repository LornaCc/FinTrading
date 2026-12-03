"""研究收尾时间窗：只用模型/来源替身，不读取凭据或请求网络。"""
import dataclasses
import json
import uuid

import pytest

from app.agent import runner
from app.db import db_conn, utcnow_iso
from app.model.adapter import ModelResponse
from fake_adapter import FakeAdapter, final_response, tool_call_response


class RegistryDouble:
    def capabilities(self):
        return [{'provider': 'test_double', 'available': True, 'markets': ['CN'],
                 'tools': ['search_web'], 'limits': {}}]

    def has_capability(self, name):
        return name == 'search_web'

    def search_web(self, **kwargs):
        raise AssertionError('预留窗内不能再发外部查询')


def _job(settings, sources=()):
    job_id = 'J' + uuid.uuid4().hex[:10]
    with db_conn(settings.db_path) as conn:
        conn.execute('INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)'
                     " VALUES (?,?,'research',?,'waiting',?)",
                     (job_id, '分析年度摘要并解释变化', json.dumps(list(sources)), utcnow_iso()))
    return job_id


def _row(settings, job_id):
    with db_conn(settings.db_path) as conn:
        return dict(conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())


def _clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(runner.time, 'monotonic', lambda: now[0])
    return now


@pytest.mark.parametrize('batch', [False, True])
def test_existing_evidence_finishes_without_more_tools(seeded, monkeypatch, batch):
    settings, sources = seeded
    settings = dataclasses.replace(settings, total_timeout=300, max_steps=32)
    source_id = sources[0]['id']
    job_id = _job(settings, [source_id])
    now = _clock(monkeypatch)
    with db_conn(settings.db_path) as conn:
        chunk = dict(conn.execute('SELECT * FROM chunks WHERE source_id=? LIMIT 1',
                                  (source_id,)).fetchone())
    calls = [tool_call_response('read', 'read_source', {'source_id': source_id}).message['tool_calls'][0]]
    if batch:
        calls.extend(tool_call_response(name, 'search_web', {'query': name}).message['tool_calls'][0]
                     for name in ('full_report', 'causes'))
    executed = []
    original_tool = runner.run_tool

    def tool(ctx, name, args):
        assert ctx.deadline == 225
        executed.append(name)
        result = original_tool(ctx, name, args)
        now[0] = 225  # 本次读取已完成，接下来应留 75 秒收尾。
        return result

    monkeypatch.setattr(runner, 'run_tool', tool)
    report = {'summary': '已有材料记载年度经营数据，尚不能解释变化原因。', 'key_findings': [
        {'type': 'fact', 'text': '已取得材料包含年度经营数据。', 'citations': [
            {'source_id': source_id, 'chunk_id': chunk['id'], 'excerpt': chunk['text'][:25]}]}],
        'missing': ['尚未取得完整年报，经营变化原因缺少原文证据。'],
        'limitations': ['仅基于当前取得的材料进行分析。']}
    review = ModelResponse(message={'role': 'assistant', 'content': json.dumps({'checks': [
        {'finding_index': 1, 'status': 'supports', 'reason': '引用材料记载年度业务数据。'}]})},
        usage={'prompt_tokens': 5, 'completion_tokens': 5})
    adapter = FakeAdapter([ModelResponse(message={'role': 'assistant', 'content': None,
                           'tool_calls': calls}), final_response(report), review])
    runner.run_job(job_id, settings, adapter, RegistryDouble())
    row = _row(settings, job_id)
    saved = json.loads(row['report_json'])
    assert row['status'] == 'succeeded' and row['tool_steps'] == 1
    assert executed == ['read_source']
    assert [call['tools'] for call in adapter.calls] == [True, False, False]
    assert saved['semantic_review']['status'] == 'partial'
    assert saved['semantic_review']['missing_indices']
    assert any(item['where'] == 'summary' for item in saved['semantic_review']['review_items'])
    assert json.loads(row['verification_json'])['all_checks_passed'] is True
    assert any('完整年报' in missing for missing in saved['missing'])
    assert any('检索时间预算' in limitation for limitation in saved['limitations'])
    transcript = adapter.calls[1]['messages']
    replies = [message for message in transcript if message['role'] == 'tool']
    assert [message['tool_call_id'] for message in replies] == [call['id'] for call in calls]
    assert all(json.loads(message['content'])['error']['code'] == 'TIME_BUDGET_EXCEEDED'
               for message in replies[1:])
    # 批量 tool_call 的所有回应完整返回以后，才能追加收尾指令。
    if batch:
        first_reply = next(i for i, message in enumerate(transcript) if message['role'] == 'tool')
        assert all(message['role'] == 'tool' for message in transcript[first_reply:first_reply + len(calls)])


@pytest.mark.parametrize('total', [1, 300])
def test_no_evidence_reports_missing_even_with_short_budget(env, monkeypatch, total):
    settings = dataclasses.replace(env, total_timeout=total)
    job_id = _job(settings)
    now = _clock(monkeypatch)

    def slow_planning(messages):
        now[0] = total * 0.75
        return tool_call_response('search', 'search_web', {'query': '年度报告'})

    adapter = FakeAdapter([slow_planning, final_response({
        'summary': '尚未取得可核对材料，无法判断经营数据或变化原因。', 'key_findings': [],
        'missing': ['年度报告原文及可核对财务数据。'], 'limitations': ['检索时限不足。']})])
    runner.run_job(job_id, settings, adapter, RegistryDouble())
    row = _row(settings, job_id)
    report = json.loads(row['report_json'])
    assert row['status'] == 'succeeded' and row['tool_steps'] == 0
    assert report['key_findings'] == [] and report['missing']
    assert json.loads(row['verification_json'])['has_evidence'] is False
    assert report['semantic_review']['status'] == 'skipped'
    assert adapter.calls[-1]['tools'] is False
    assert adapter.calls[-1]['deadline'] == total
    assert row['model_calls'] == 2 and row['completion_tokens'] == 55


@pytest.mark.parametrize('terminal', ['cancelled', 'timed_out'])
def test_forced_final_cannot_commit_after_cancel_or_hard_deadline(env, monkeypatch, terminal):
    settings = dataclasses.replace(env, total_timeout=300)
    job_id = _job(settings)
    now = _clock(monkeypatch)

    def planning(messages):
        now[0] = 225
        return tool_call_response('search', 'search_web', {'query': '年度报告'})

    def final(messages):
        if terminal == 'cancelled':
            with db_conn(settings.db_path) as conn:
                conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (job_id,))
        else:
            now[0] = 300
        return final_response({'summary': '资料不足，无法判断。', 'missing': ['年度报告原文。']})

    adapter = FakeAdapter([planning, final])
    runner.run_job(job_id, settings, adapter, RegistryDouble())
    row = _row(settings, job_id)
    assert row['status'] == terminal
    assert row['report_json'] is None and row['verification_json'] is None
    assert row['model_calls'] == 2 and row['completion_tokens'] == 55
    assert adapter.calls[-1]['tools'] is False


def test_real_runner_compacts_accumulated_results_during_report_reserve(env, monkeypatch):
    from app.agent.context import encoded
    settings = dataclasses.replace(env, total_timeout=300, max_steps=32)
    job_id = _job(settings)
    now = _clock(monkeypatch)
    calls = [tool_call_response(str(index), 'search_web', {'query': str(index)}).message['tool_calls'][0]
             for index in range(7)]
    executed = []

    def tool(ctx, name, args):
        assert ctx.deadline == 225 and ctx.context_deadline == 300
        executed.append(name)
        failed = len(executed) == 1
        payload = {'ok': not failed, 'records': [{'raw': 'x' * 19000}]}
        if failed:
            payload['error'] = {'code': 'test_failure', 'message': '首个查询失败，不能改成成功'}
        if len(executed) == 7:
            now[0] = 225
        return payload

    monkeypatch.setattr(runner, 'run_tool', tool)

    def closing(messages):
        assert len(encoded(messages)) <= 120000
        replies = [message for message in messages if message['role'] == 'tool']
        assert [reply['tool_call_id'] for reply in replies] == [str(index) for index in range(7)]
        first = json.loads(replies[0]['content'])
        assert first['stored_result'] and first['ok'] is False
        assert first['error']['code'] == 'test_failure'
        return final_response({'summary': '目前没有足够原文证据，无法判断。', 'key_findings': [],
                               'missing': ['财报原文。'], 'limitations': ['资料缺失。']})

    adapter = FakeAdapter([ModelResponse(message={'role': 'assistant', 'content': None, 'tool_calls': calls}), closing])
    runner.run_job(job_id, settings, adapter, RegistryDouble())
    row = _row(settings, job_id)
    assert row['status'] == 'succeeded' and row['tool_steps'] == 7
    assert len(adapter.calls) == 2 and adapter.calls[-1]['tools'] is False
    with db_conn(settings.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE job_id=? AND name='tool_context_compacted'",
                            (job_id,)).fetchone()[0] >= 1
