"""Background-only campaign wiring; every worker/model is an offline test double."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from app.db import db_conn, utcnow_iso
from app.model.persistent_budget import PersistentModelBudget
from evals.agent import _claim_campaign_trial, _worker, run_supervised
from evals.dataset import (BACKGROUND_LEDGER, BACKGROUND_NUMERIC_CAMPAIGN,
                          BACKGROUND_TRIAL_MARKER, load_config)
from evals.runtime import FrozenRuntime, atomic_json

ROOT = Path(__file__).resolve().parents[1]
CONFIG = 'evals/configs/background_numeric_v3.json'


def campaign_root(tmp_path):
    for relative in [CONFIG, 'evals/versions/agent-repair-v2/agent.jsonl',
                     'evals/versions/agent-repair-v2/agent-gold.json',
                     'evals/versions/agent-repair-v2/manifest.json',
                     'evals/corpus/manifest.json', 'evals/gold/grader_calibration.json']:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    (tmp_path / 'app').mkdir()
    return load_config(tmp_path, CONFIG)


def completed_software_worker(root_string, output_string, config, cache_string):
    output = Path(output_string)
    folder = output / config['case_ids'][0]
    folder.mkdir()
    atomic_json(folder / 'result.json', {'case_id': config['case_ids'][0], 'trial_id': 1,
        'run_validity': 'valid', 'execution_status': 'succeeded', 'quality_status': 'unscored',
        'reason_codes': ['software_test_double'], 'stages': {
            'execution': {'status': 'succeeded'}, 'report': {'status': 'not_verified'},
            'final_reply': {'status': 'not_triggered'}, 'judge': {'status': 'not_called'}}})


def test_background_config_preserves_exact_frozen_scenario_and_fixed_phase_budget():
    config = load_config(ROOT, CONFIG)
    assert config['campaign'] == BACKGROUND_NUMERIC_CAMPAIGN
    assert config['case_ids'] == ['background-v2-001'] and config['repeats'] == 1
    assert config['request_ledger'] == BACKGROUND_LEDGER
    assert sum(config['phase_quotas'].values()) == config['budget']['max_requests'] == 30
    assert config['protected_input_tokens'] == {'final_reply': 65536, 'judge': 16384}
    # The existing five-case configuration keeps its old independent branch.
    assert len(load_config(ROOT, 'evals/configs/agent_repair_v2.json')['case_ids']) == 5


@pytest.mark.parametrize('change', [
    {'case_ids': ['direct-v2-001']}, {'repeats': 2}, {'request_ledger': 'data/evaluations/other.json'},
    {'trial_start_marker': 'data/evaluations/other-start.json'},
    {'phase_quotas': {'main': 30}}, {'protected_input_tokens': {'final_reply': 0, 'judge': 0}},
])
def test_background_config_cannot_swap_task_or_reset_budget_location(tmp_path, change):
    config = campaign_root(tmp_path)
    config.update(change)
    path = tmp_path / 'evals/configs/changed.json'
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        load_config(tmp_path, 'evals/configs/changed.json')


def test_single_campaign_trial_marker_blocks_new_output_without_model_calls(tmp_path):
    config = campaign_root(tmp_path)
    result = run_supervised(tmp_path, tmp_path / 'first-output', config,
                            worker_target=completed_software_worker)
    assert result['planned_trials'] == 1 and result['scored_trials'] == 0
    assert (tmp_path / BACKGROUND_TRIAL_MARKER).is_file()
    with pytest.raises(ValueError, match='already started'):
        run_supervised(tmp_path, tmp_path / 'second-output', config,
                       worker_target=completed_software_worker)
    assert not (tmp_path / 'second-output').exists()


def test_existing_ledger_alone_also_forbids_a_new_trial(tmp_path):
    config = campaign_root(tmp_path)
    ledger = tmp_path / BACKGROUND_LEDGER
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{}')
    with pytest.raises(ValueError, match='already started'):
        run_supervised(tmp_path, tmp_path / 'output', config,
                       worker_target=completed_software_worker)


def test_runtime_phase_binding_keeps_one_global_budget_for_children(tmp_path, monkeypatch):
    class Budget:
        def check(self):
            pass
        def bind_phase(self, phase):
            return 'phase:' + phase
    budget = Budget()
    monkeypatch.setattr('evals.runtime.build_adapter', lambda settings, on_attempt, **kwargs: kwargs['budget'])
    settings = SimpleNamespace(model_api_base='https://example.invalid/v1')
    runtime = FrozenRuntime('Jmain', '2026-10-17T12:00:00+08:00', budget,
                            lambda *args: None, tmp_path)
    child = runtime.child('Jresearch')
    assert child.budget is runtime.budget is budget
    assert runtime.make_adapter(settings, None) == 'phase:main'
    assert child.make_adapter(settings, None) == 'phase:research'
    final = FrozenRuntime('Jfinal', runtime.business_time, budget, runtime.trace, tmp_path, phase='final_reply')
    judge = FrozenRuntime('judge:background-v2-001', runtime.business_time, budget, runtime.trace, tmp_path)
    assert final.make_adapter(settings, None) == 'phase:final_reply'
    assert judge.make_adapter(settings, None) == 'phase:judge'


def test_offline_worker_waits_for_child_then_final_reply_and_closes_ledger(env, tmp_path, monkeypatch):
    config = campaign_root(tmp_path)
    output = tmp_path / 'worker-output'
    output.mkdir()
    _claim_campaign_trial(tmp_path, output, config)
    settings = replace(env, model_api_key='software-test-only', model_api_base='https://example.invalid',
                       model_name='offline-software-test')
    monkeypatch.setattr('evals.agent.get_settings', lambda: settings)
    case = {'case_id': 'background-v2-001', 'allowed_document_ids': [], 'primary_category': '完整研究',
            'as_of': '2026-10-17T12:00:00+08:00', 'turns': ['软件夹具：启动后台研究'],
            'completion_followup': '软件夹具：完成后读回', 'scenario_mode': 'background_research'}
    gold = {'background-v2-001': {'rubric': ['软件测试，不是质量判分'], 'evidence_sets': []}}
    monkeypatch.setattr('evals.agent.load_cases', lambda *args: ([case], gold, {}))
    seen = []
    def execute(job_id, configured, *, runtime):
        seen.append((runtime.phase, runtime.budget))
        with db_conn(configured.db_path) as conn:
            conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job_id,))
            conn.execute("UPDATE conversation_messages SET content='software-test' WHERE job_id=? AND role='assistant'", (job_id,))
            if runtime.phase == 'main':
                conn.execute('INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,report_json,verification_json) '
                    'VALUES (?,?,?,?,?,?,?,?)', ('Jsoftwarechild', 'software-only', 'materials', 'succeeded', '[]',
                    utcnow_iso(), json.dumps({'schema_version': '3', 'summary': '软件夹具'}),
                    json.dumps({'all_checks_passed': True, 'verification_version': 'numeric-chain-v3'})))
    monkeypatch.setattr('evals.agent.run_conversation_job', execute)
    def grade_after_flow(settings, case, gold, artifact, runtime, mapping):
        assert runtime.phase == 'final_reply'
        assert [phase for phase, _ in seen] == ['main', 'final_reply']
        return {'quality_status': 'unscored', 'reason_codes': ['software_test_double'], 'judge': None}
    monkeypatch.setattr('evals.agent.grade', grade_after_flow)
    _worker(str(tmp_path), str(output), config, None)
    assert seen[0][1] is seen[1][1]
    result = json.loads((output / 'background-v2-001/result.json').read_text())
    assert result['stages']['execution']['status'] == 'succeeded'
    assert result['stages']['report']['status'] == 'verified'
    assert result['stages']['final_reply']['execution_status'] == 'succeeded'
    assert result['stages']['final_reply']['quality_status'] == 'not_assessed_here'
    assert result['quality_status'] == 'unscored'
    assert json.loads((output / 'budget.json').read_text())['requests'] == 0
    # Reopening for read-only/offline recovery succeeds only after worker close;
    # the saved original deadline and record count remain unchanged.
    before = json.loads((tmp_path / BACKGROUND_LEDGER).read_text())
    limits = {key: value for key, value in config['budget'].items() if key != 'case_seconds'}
    recovered = PersistentModelBudget(campaign_id=config['campaign'], ledger_path=tmp_path / BACKGROUND_LEDGER,
        phase_quotas=config['phase_quotas'], protected_input_tokens=config['protected_input_tokens'], **limits)
    try:
        assert recovered.snapshot()['requests'] == 0
        assert json.loads((tmp_path / BACKGROUND_LEDGER).read_text())['deadline_epoch'] == before['deadline_epoch']
    finally:
        recovered.close()
