"""Real production thread/state machine with test models; not Agent quality scores."""
import json
import time
from pathlib import Path

from app.assistant.runner import run_conversation_job
from app.business_clock import now, business_time
from app.conversations import create_conversation, create_turn
from app.db import db_conn
from app.model.budget import SharedModelBudget
from app.schemas import ConversationMessageRequest
from evals.runtime import FrozenRuntime, PublicTrace
from fake_adapter import FakeAdapter, final_response, tool_call_response


def test_child_thread_inherits_runtime_and_completed_report_is_read_via_production_tool(seeded, monkeypatch, tmp_path):
    settings, sources = seeded
    seen = []
    from app.model.adapter import ModelResponse
    def answer(text):
        return ModelResponse({'role':'assistant','content':json.dumps({'reply':text,'suggestions':[]})})
    main_scripts = [
        [tool_call_response('start','start_financial_research',{'question':'核对所选材料中的财务信息','subjects':['星澜科技']}),
         answer('研究已开始。')],
        [answer('已读取完成的研究；资料不足的部分保留说明。')],
    ]
    def make_adapter(runtime, configured, event):
        seen.append((runtime.job_id, runtime.parent_id, runtime.budget, now().isoformat()))
        if runtime.parent_id:
            return FakeAdapter([final_response({'summary':'材料测试研究完成，未核实项目保留缺失。',
                'key_findings':[], 'limitations':['软件测试替身，不是质量结论']})])
        return FakeAdapter(main_scripts.pop(0))
    def forbidden(*args, **kwargs):
        raise AssertionError('child escaped frozen runtime')
    monkeypatch.setattr('app.agent.runner.build_adapter', forbidden)
    monkeypatch.setattr('app.agent.runner.build_provider_registry', forbidden)
    monkeypatch.setattr('app.assistant.runner.build_adapter', forbidden)
    monkeypatch.setattr('app.assistant.runner.build_provider_registry', forbidden)
    shared = SharedModelBudget(max_requests=30,max_input_tokens=1000000,
        max_output_tokens=100000,output_per_request=4096,seconds=60)
    trace = PublicTrace(tmp_path/'trace.jsonl')
    with business_time('2025-01-01T12:00:00+08:00'):
        cid = create_conversation(settings)['conversation']['id']
        first = create_turn(settings,cid,ConversationMessageRequest(content='请研究所选材料的财报。',
            source_ids=[source['id'] for source in sources]))
    runtime = FrozenRuntime(first['job_id'],'2025-01-01T12:00:00+08:00',shared,trace,Path.cwd(),
                             adapter_factory=make_adapter)
    run_conversation_job(first['job_id'],settings,runtime=runtime)
    runtime.wait_children(time.monotonic()+15)
    with db_conn(settings.db_path) as conn:
        message = conn.execute("SELECT payload_json FROM conversation_messages WHERE job_id=? AND role='assistant'",
                               (first['job_id'],)).fetchone()
        child = json.loads(message['payload_json'])['research_jobs'][0]['job_id']
        assert conn.execute('SELECT status FROM jobs WHERE id=?',(child,)).fetchone()[0] == 'succeeded'
    with business_time(runtime.business_time):
        follow = create_turn(settings,cid,ConversationMessageRequest(content='研究完成了吗？请读回结果。'))
    follow_runtime = FrozenRuntime(follow['job_id'],runtime.business_time,shared,trace,Path.cwd(),
                                    adapter_factory=make_adapter)
    run_conversation_job(follow['job_id'],settings,runtime=follow_runtime)
    with db_conn(settings.db_path) as conn:
        results = [json.loads(row[0]) for row in conn.execute(
            "SELECT detail_json FROM events WHERE job_id=? AND name='get_financial_research_result' AND detail_json LIKE '%result%'",
            (follow['job_id'],))]
        assert any(item.get('result',{}).get('completed') for item in results)
    assert any(item[0] == child and item[1] == first['job_id'] for item in seen)
    assert all(item[2] is shared and item[3].startswith('2025-01-01') for item in seen)
