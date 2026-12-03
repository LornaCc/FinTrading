"""Fresh trial isolation and accounting; every execution here is offline."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from app.db import db_conn, utcnow_iso
from evals import harness_fresh_trial as trial


def test_fresh_budget_is_separate_finite_and_has_completion_slots():
    config = trial.CONFIG
    assert sum(config['phase_quotas'].values()) == config['budget']['max_requests'] == 30
    assert config['phase_quotas']['report_repair'] == 2
    assert config['phase_quotas']['final_reply'] == 3
    assert config['phase_quotas']['judge'] == 1
    assert config['old_campaign_is_not_reset'] is True
    assert trial.LEDGER != trial.OLD_LEDGER
    assert config['case_ids'] == ['background-v2-001'] and config['repeats'] == 1


def test_enable_requires_recorded_authorization_before_files_or_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, 'get_settings', lambda: pytest.fail('must not load model configuration'))
    output = tmp_path / 'not-created'
    with pytest.raises(ValueError, match='authorization'):
        trial.run(output, enable_model_calls=True, root=tmp_path)
    assert not output.exists()


def test_dry_run_does_not_claim_campaign_or_read_model_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, '_preflight', lambda root: ({'allowed_document_ids': [], 'case_id': trial.CASE_ID}, {}, {}))
    monkeypatch.setattr(trial, 'get_settings', lambda: pytest.fail('dry run cannot load model configuration'))
    result = trial.run(tmp_path / 'preflight', root=tmp_path)
    assert result['real_model_calls'] == 0
    assert not (tmp_path / trial.LEDGER).exists() and not (tmp_path / trial.MARKER).exists()
    saved = json.loads((tmp_path / 'preflight/preflight.json').read_text())
    assert saved['new_empty_database_required'] and saved['production_prompt_unchanged']


@pytest.mark.parametrize('existing', [trial.LEDGER, trial.MARKER])
def test_any_started_campaign_prevents_a_new_output_or_budget_reset(tmp_path, monkeypatch, existing):
    path = tmp_path / existing
    path.parent.mkdir(parents=True)
    path.write_text('existing immutable failure')
    monkeypatch.setattr(trial, 'get_settings', lambda: pytest.fail('must stop before configuration'))
    with pytest.raises(ValueError, match='already started'):
        trial.run(tmp_path / 'second', root=tmp_path, enable_model_calls=True,
                  authorization_id=trial.AUTHORIZATION)
    assert path.read_text() == 'existing immutable failure'
    assert not (tmp_path / 'second').exists()


def test_atomic_marker_is_shared_across_output_directories(tmp_path):
    trial._claim(tmp_path, tmp_path / 'one')
    marker = tmp_path / trial.MARKER
    before = marker.read_bytes()
    with pytest.raises(ValueError, match='already started'):
        trial._claim(tmp_path, tmp_path / 'two')
    assert marker.read_bytes() == before
    assert json.loads(before)['automatic_trial_retry_allowed'] is False


def test_worker_starts_empty_then_runs_main_child_readback_and_judge(env, tmp_path, monkeypatch):
    settings = replace(env, model_api_key='software-test-only', model_api_base='https://example.invalid',
                       model_name='offline-software-test')
    monkeypatch.setattr(trial, 'get_settings', lambda: settings)
    case = {'case_id': trial.CASE_ID, 'allowed_document_ids': [], 'primary_category': '完整研究',
            'as_of': '2026-10-17T12:00:00+08:00', 'turns': ['软件夹具：启动后台研究'],
            'completion_followup': '软件夹具：读取完成结果', 'scenario_mode': 'background_research'}
    gold = {trial.CASE_ID: {'rubric': ['软件测试替身'], 'evidence_sets': []}}
    monkeypatch.setattr(trial, '_preflight', lambda root: (case, gold, {}))
    output = tmp_path / 'output'
    output.mkdir()
    seen = []

    def execute(job_id, configured, *, runtime):
        seen.append((runtime.phase, runtime.budget))
        with db_conn(configured.db_path) as conn:
            if runtime.phase == 'main':
                assert conn.execute('SELECT count(*) FROM financial_facts').fetchone()[0] == 0
                assert conn.execute('SELECT count(*) FROM calculations').fetchone()[0] == 0
                assert conn.execute("SELECT count(*) FROM jobs WHERE mode!='chat'").fetchone()[0] == 0
                conn.execute('INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,report_json,verification_json) '
                    'VALUES (?,?,?,?,?,?,?,?)', ('Jnewchild', 'software-only', 'materials', 'succeeded', '[]',
                    utcnow_iso(), json.dumps({'schema_version': '3', 'summary': '软件夹具'}),
                    json.dumps({'all_checks_passed': True, 'verification_version': 'numeric-chain-v3'})))
            conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job_id,))
            conn.execute("UPDATE conversation_messages SET content='software-test' WHERE job_id=? AND role='assistant'", (job_id,))

    def grade_after_flow(settings, case, gold, artifact, runtime, mapping):
        assert [phase for phase, _ in seen] == ['main', 'final_reply']
        assert runtime.phase == 'final_reply'
        return {'quality_status': 'unscored', 'reason_codes': ['software_test_double'], 'task_success': False, 'judge': None}

    monkeypatch.setattr(trial, 'run_conversation_job', execute)
    monkeypatch.setattr(trial, 'grade', grade_after_flow)
    trial._worker(str(tmp_path), str(output), trial.CONFIG, None)
    assert seen[0][1] is seen[1][1]
    case_dir = output / trial.CASE_ID
    result = json.loads((case_dir / 'result.json').read_text())
    assert result['execution_status'] == 'succeeded' and result['quality_status'] == 'unscored'
    assert result['new_full_background_trial'] is True
    assert json.loads((output / 'budget.json').read_text())['requests'] == 0
    assert (tmp_path / trial.LEDGER).exists() and not (tmp_path / trial.OLD_LEDGER).exists()
    receipt = json.loads((case_dir / 'source-receipts.json').read_text())
    assert receipt['facts_preseeded'] is receipt['calculations_preseeded'] is receipt['old_job_database_copied'] is False
    assert (case_dir / 'first-final-draft.json').read_text().strip() == 'null'
    assert (case_dir / 'final-reply.txt').read_text() == 'software-test\n'


def test_draft_and_delivered_text_are_kept_separate(tmp_path):
    artifact = {'jobs': [{'id': 'Jfinal', 'mode': 'chat'}],
                'messages': [{'id': 2, 'job_id': 'Jfinal', 'role': 'assistant', 'content': '诚实降级'}],
                'events': [{'name': 'verification_reply_rejected', 'detail_json': '{"rejected_reply":"越界首稿"}'}]}
    records = [{'kind': 'model_response', 'job_id': 'Jfinal', 'message': {'content': '越界首稿'}},
               {'kind': 'model_response', 'job_id': 'judge:case', 'message': {'content': 'judge结果'}}]
    trial._save_delivery(tmp_path, artifact, records, 'Jfinal')
    assert json.loads((tmp_path / 'first-final-draft.json').read_text())['message']['content'] == '越界首稿'
    assert (tmp_path / 'final-reply.txt').read_text() == '诚实降级\n'
    assert len(json.loads((tmp_path / 'assistant-model-drafts.json').read_text())) == 1
