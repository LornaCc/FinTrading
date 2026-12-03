"""v7 real-test entry: immutable history and no network in offline preflight."""
import json
from types import SimpleNamespace

import pytest

from evals import harness_execution_trial as trial
from evals import harness_fresh_trial as fresh


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    def put(name, value):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    prompt = put('app/agent/prompts.py', 'old prompt')
    grader = put('evals/agent_checks.py', 'unchanged grader')
    skill = put('app/skills/50_reporting.md', '# Skill: reporting\n\nunchanged skill\n')
    gold = put('evals/versions/agent-repair-v2/agent-gold.json', '{"frozen": true}')
    put(trial.SOURCE_MANIFEST, json.dumps({
        'app/agent/prompts.py': fresh._digest(prompt),
        'evals/agent_checks.py': fresh._digest(grader)}))
    put(trial.SKILL_TRACE, json.dumps({'kind': 'model_request', 'payload': {'messages': [
        {'role': 'system', 'content': skill.read_text().strip() + '\n\n---\n\nRuntime task context'}]}}) + '\n')
    put(trial.BASELINE + '/delivery-live/manifest.json', json.dumps({
        'input_hashes': {str(gold.relative_to(tmp_path)): fresh._digest(gold)}}))
    put(trial.BASELINE + '/delivery-live/model.json', json.dumps({'provider': 'fake', 'model': 'offline'}))
    for name, count in zip(trial.PRIOR, trial.EXPECTED_COUNTS):
        put(name, json.dumps({'campaign_id': name, 'records': [{'status': 'known'} for _ in range(count)]}))
    prompt.write_text('fixed execution scope prompt')
    monkeypatch.setattr(fresh, '_preflight', lambda root: (
        {'case_id': fresh.CASE_ID, 'allowed_document_ids': []}, {}, {}))
    monkeypatch.setattr(fresh, 'get_settings', lambda: SimpleNamespace(
        model_provider='fake', model_name='offline', model_configured=True))
    return tmp_path


def test_finite_new_campaign_preserves_prior_78_requests(baseline):
    receipt = trial.preflight(baseline)
    assert receipt['historical_requests'] == 78
    assert [item['requests'] for item in receipt['prior_campaigns']] == [25, 24, 29]
    assert trial.LEDGER not in trial.PRIOR
    assert sum(trial.QUOTAS.values()) == fresh.CONFIG['budget']['max_requests'] == 30
    assert receipt['new_empty_database_required'] is True
    assert receipt['facts_preseeded'] is receipt['calculations_preseeded'] is receipt['old_job_database_copied'] is False
    assert list(receipt['changed_production_files']) == ['app/agent/prompts.py']


@pytest.mark.parametrize('name, expected', [
    ('evals/agent_checks.py', 'evaluation code changed'),
    ('app/assistant/verification_guard.py', 'unexpected or absent production'),
    ('evals/versions/agent-repair-v2/agent-gold.json', 'frozen dataset or gold changed'),
])
def test_out_of_scope_changes_rejected(baseline, name, expected):
    path = baseline / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('unrelated change')
    with pytest.raises(ValueError, match=expected):
        trial.preflight(baseline)


def test_changed_model_and_missing_old_request_rejected(baseline, monkeypatch):
    monkeypatch.setattr(fresh, 'get_settings', lambda: SimpleNamespace(
        model_provider='other', model_name='offline'))
    with pytest.raises(ValueError, match='model changed'):
        trial.preflight(baseline)
    path = baseline / trial.PRIOR[-1]
    saved = json.loads(path.read_text())
    saved['records'].pop()
    path.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match='prior request count'):
        trial.prior_receipts(baseline)


def test_skill_comparison_uses_recorded_model_visible_text_and_rejects_unrelated_skill(baseline):
    assert trial.skill_changes(baseline) == {}
    reporting = baseline / 'app/skills/50_reporting.md'
    reporting.write_text(reporting.read_text().strip() + '\n\n')
    assert trial.skill_changes(baseline) == {}
    reporting.write_text(reporting.read_text() + 'new execution-scope guidance')
    receipt = trial.preflight(baseline)
    assert receipt['changed_production_files']['app/skills/50_reporting.md']['comparison'] == 'stripped_model_visible_skill_text'
    unrelated = baseline / 'app/skills/10_evidence.md'
    unrelated.write_text('# Skill: new unrelated evidence\n\nchanged')
    with pytest.raises(ValueError, match='unexpected or absent production'):
        trial.preflight(baseline)


def test_offline_preflight_cannot_call_worker_or_create_ledger(baseline, monkeypatch):
    before = trial.preserved_files(baseline)
    monkeypatch.setattr(trial, 'run_supervised', lambda *args, **kwargs: pytest.fail('no live worker'))
    monkeypatch.setattr(fresh, 'PersistentModelBudget', lambda *args, **kwargs: pytest.fail('no model budget'))
    result = trial.run(baseline / 'offline', root=baseline)
    assert result['real_model_calls'] == 0
    assert not (baseline / trial.LEDGER).exists() and not (baseline / trial.MARKER).exists()
    assert trial.preserved_files(baseline) == before
    config = json.loads((baseline / 'offline/preflight.json').read_text())['configuration']
    assert config['old_campaign_is_not_reset'] and config['separate_verification_campaign']
    assert config['historical_requests'] == 78


@pytest.mark.parametrize('existing', [trial.LEDGER, trial.MARKER])
def test_started_campaign_cannot_retry_into_another_directory(baseline, monkeypatch, existing):
    path = baseline / existing
    path.write_text('immutable previous attempt')
    monkeypatch.setattr(trial, 'preflight', lambda root: pytest.fail('stop before preflight'))
    with pytest.raises(ValueError, match='already started'):
        trial.run(baseline / 'second', root=baseline, enable_model_calls=True)
    assert path.read_text() == 'immutable previous attempt'
    assert not (baseline / 'second').exists()


def test_claim_marker_is_atomic_and_records_history(baseline):
    receipt = trial.preflight(baseline)
    trial._claim(baseline, baseline / 'one', receipt)
    marker = baseline / trial.MARKER
    before = marker.read_bytes()
    with pytest.raises(ValueError, match='already started'):
        trial._claim(baseline, baseline / 'two', receipt)
    assert marker.read_bytes() == before
    saved = json.loads(before)
    assert saved['historical_requests'] == 78
    assert saved['automatic_same_condition_retry_allowed'] is False


def test_worker_rejects_source_race_before_execution(baseline, monkeypatch):
    receipt = trial.preflight(baseline)
    (baseline / 'app/agent/prompts.py').write_text('changed after preflight')
    monkeypatch.setattr(fresh, '_worker', lambda *args: pytest.fail('no model flow after source race'))
    with pytest.raises(ValueError, match='source changed after preflight'):
        trial.worker(str(baseline), str(baseline / 'out'), {'condition_receipt': receipt}, None)


def test_worker_routes_only_new_campaign_to_existing_empty_database_worker(baseline, monkeypatch):
    receipt = trial.preflight(baseline)
    seen = []
    # Register existing globals for restoration after the wrapper changes them.
    monkeypatch.setattr(fresh, 'CAMPAIGN', fresh.CAMPAIGN)
    monkeypatch.setattr(fresh, 'LEDGER', fresh.LEDGER)
    monkeypatch.setattr(fresh, '_worker', lambda *args: seen.append((fresh.CAMPAIGN, fresh.LEDGER, args)))
    config = {'condition_receipt': receipt}
    trial.worker(str(baseline), str(baseline / 'out'), config, None)
    assert seen == [(trial.CAMPAIGN, trial.LEDGER,
                     (str(baseline), str(baseline / 'out'), config, None))]
