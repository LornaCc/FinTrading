"""材料模式同样修正数字协议并复核全部可见主张；完全离线的模型替身。"""
import dataclasses
import json

import pytest

from app.agent import runner
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from fake_adapter import FakeAdapter, final_response, tool_call_response


def _setup(settings):
    text = '示例公司2024年营业收入100人民币元。'
    source = ingest_upload(settings.db_path, '虚构验收材料.txt', text.encode(), max_bytes=10000)
    with db_conn(settings.db_path) as conn:
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                     " VALUES ('Jmaterialsreview','核对所选材料','materials',?,'waiting',?)",
                     (json.dumps([source['source_id']]), utcnow_iso()))
    call = tool_call_response('fact', 'register_financial_fact', {'entity': '示例公司',
        'metric': '营业收入', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
        'raw_number': '100', 'unit': '元', 'currency': 'CNY', 'citation': {
            'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': text}})
    return call


def _report(fact_id, *, broken=False):
    return {'schema_version': '2', 'summary': '2024年营业收入999元。' if broken else '2024年营业收入100元。',
        'summary_claim_ids': [] if broken else ['revenue'], 'claims': [{'claim_id': 'revenue',
            'type': 'fact', 'text': '2024年营业收入100元。', 'value': 100, 'unit': '元', 'fact_id': fact_id}],
        'key_findings': [{'type': 'fact', 'text': '营业收入100元。', 'claim_ids': ['revenue']}],
        'comparison': {'headers': ['指标', '2024年'], 'rows': [['营业收入',
            {'value': 100, 'unit': '元', 'claim_id': 'revenue'}]]}}


def _saved(settings):
    with db_conn(settings.db_path) as conn:
        return dict(conn.execute("SELECT * FROM jobs WHERE id='Jmaterialsreview'").fetchone())


def test_materials_repairs_missing_summary_binding_then_reviews_every_visible_field(env):
    fact_call, saved = _setup(env), {}

    def initial(messages):
        payload = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        assert payload['status'] == 'verified'
        saved['fact_id'] = payload['fact_id']
        return final_response(_report(saved['fact_id'], broken=True))

    def repair(messages):
        context = json.loads(messages[1]['content'])
        assert any(problem['where'] == 'summary' for problem in context['verification_problems'])
        assert context['financial_facts'][0]['fact_id'] == saved['fact_id']
        return final_response(_report(saved['fact_id']))

    def review(messages):
        context = json.loads(messages[1]['content'])
        fields = {item['where'] for item in context['findings']}
        assert {'summary', 'key_findings[1]', 'comparison.rows[1][2]', 'claims[1]'} <= fields
        return final_response({'checks': [{'finding_index': item['finding_index'], 'status': 'supports',
            'reason': '测试替身只验证完整发送与索引对应'} for item in context['findings']]})

    adapter = FakeAdapter([fact_call, initial, repair, review])
    runner.run_job('Jmaterialsreview', env, adapter)
    row = _saved(env)
    assert row['status'] == 'succeeded' and row['model_calls'] == 4 and row['tool_steps'] == 1
    assert json.loads(row['verification_json'])['all_checks_passed']
    report = json.loads(row['report_json'])
    assert report['summary_claim_ids'] == ['revenue']
    assert report['semantic_review']['status'] == 'completed'
    assert report['semantic_review']['review_scope'] == 'all_visible_claims'
    assert not report['semantic_review']['missing_indices']
    assert [call['tools'] for call in adapter.calls] == [True, True, False, False]


def test_materials_without_scripted_repair_or_review_keeps_failed_checks_visible(env):
    fact_call = _setup(env)

    def initial(messages):
        payload = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        return final_response(_report(payload['fact_id'], broken=True))

    adapter = FakeAdapter([fact_call, initial])
    runner.run_job('Jmaterialsreview', env, adapter)
    row = _saved(env)
    assert row['status'] == 'succeeded' and row['model_calls'] == 2
    report = json.loads(row['report_json'])
    assert report['summary'] == '2024年营业收入999元。'
    assert not json.loads(row['verification_json'])['all_checks_passed']
    assert report['semantic_review']['status'] == 'failed'
    assert report['semantic_review']['checks'] == [] and report['semantic_review']['missing_indices']
    assert len(adapter.calls) == 4  # 两次不可用的后处理调用不会伪造成功响应或用量。


@pytest.mark.parametrize('stage', ['repair', 'review'])
@pytest.mark.parametrize('terminal', ['cancelled', 'timed_out'])
def test_materials_postprocessing_still_obeys_cancel_and_hard_deadline(env, monkeypatch, stage, terminal):
    settings = dataclasses.replace(env, total_timeout=60)
    fact_call, saved, now = _setup(settings), {}, [0.0]
    monkeypatch.setattr(runner.time, 'monotonic', lambda: now[0])

    def initial(messages):
        payload = json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))
        saved['fact_id'] = payload['fact_id']
        return final_response(_report(saved['fact_id'], broken=stage == 'repair'))

    def postprocess(messages):
        if terminal == 'cancelled':
            with db_conn(settings.db_path) as conn:
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id='Jmaterialsreview'")
        else:
            now[0] = 60.0
        return final_response(_report(saved['fact_id']))

    adapter = FakeAdapter([fact_call, initial, postprocess])
    runner.run_job('Jmaterialsreview', settings, adapter)
    row = _saved(settings)
    assert row['status'] == terminal
    assert row['report_json'] is None and row['verification_json'] is None
    assert row['model_calls'] == 3 and adapter.calls[-1]['tools'] is False
