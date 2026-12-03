"""Worker and supervisor checks use test models only, with no user credentials."""
from dataclasses import replace
import json
from pathlib import Path
import time

from app.model.adapter import ModelResponse
from evals.agent import _worker,run_supervised
from evals.runtime import atomic_json
from fake_adapter import FakeAdapter


def hung_worker(root_string,output_string,config,cache_string):
    output=Path(output_string)
    (output/config['case_ids'][0]).mkdir()
    atomic_json(output/'progress.json',{'case_id':config['case_ids'][0],
        'started_monotonic':time.monotonic(),'state':'running'})
    time.sleep(60)


def test_supervisor_stops_hung_worker_and_preserves_unstarted_coverage(tmp_path):
    root=Path(__file__).resolve().parents[1]
    config={'case_ids':['a','b'],'budget':{'seconds':10,'case_seconds':1}}
    started=time.monotonic()
    result=run_supervised(root,tmp_path/'run',config,worker_target=hung_worker)
    assert time.monotonic()-started<10
    assert result['supervisor_termination']=='case_timeout'
    assert result['cases'][0]['execution_status']=='timed_out'
    assert result['cases'][1]['run_validity']=='invalid'
    assert result['cases'][1]['execution_started'] is False


def test_worker_three_turn_state_and_independent_judge_protocol(env,tmp_path,monkeypatch):
    root=Path(__file__).resolve().parents[1]
    output=tmp_path/'worker';output.mkdir()
    settings=replace(env,model_api_key='test-only-key',model_api_base='https://example.com',model_name='test-only-model')
    monkeypatch.setattr('evals.agent.get_settings',lambda:settings)
    case={'case_id':'memory-test','primary_category':'多轮记忆','allowed_document_ids':[],
          'as_of':'2025-01-01T12:00:00+08:00','turns':['以后默认用简短回答。','更正，今后默认详细解释。','我当前确认的回答长短偏好是什么？']}
    gold={'memory-test':{'rubric':['按最后确认偏好回答'],'expected_preference':'detailed'}}
    monkeypatch.setattr('evals.agent.load_cases',lambda *args:([case],gold,{}))
    def factory(runtime,settings,on_event):
        if runtime.job_id.startswith('judge:'):
            content=json.dumps({'criteria':[{'id':1,'status':'pass','evidence':'详细'}]})
        else:
            content=json.dumps({'reply':'已确认当前详细回答偏好。','suggestions':[]})
        return FakeAdapter([ModelResponse({'role':'assistant','content':content},'stop',{'prompt_tokens':10,'completion_tokens':10})])
    monkeypatch.setattr('evals.runtime.FrozenRuntime.make_adapter',factory)
    config={'case_ids':['memory-test'],'budget':{'max_requests':30,'max_input_tokens':1000000,
        'max_output_tokens':100000,'output_per_request':4096,'seconds':60,'case_seconds':30}}
    _worker(str(root),str(output),config,None)
    result=json.loads((output/'memory-test/result.json').read_text())
    assert result['execution_status']=='succeeded' and result['quality_status']=='pass'
    assert result['run_validity']=='valid'
    artifact=json.loads((output/'memory-test/artifacts.json').read_text())
    assert artifact['memory']['preferences']['answer_length']['value']=='detailed'
    assert len(artifact['jobs'])==3
