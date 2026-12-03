"""Changed v7 condition retains original calls, caps and failed artifacts."""
import json
from types import SimpleNamespace

import pytest

from evals import harness_execution_patch as patch
from evals import harness_execution_trial as current
from evals import harness_fresh_trial as fresh


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    def put(name, value):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    code = put('app/agent/evidence_review.py', 'old evidence scope')
    put('evals/agent_checks.py', 'unchanged scoring')
    gold = put('evals/versions/agent-repair-v2/agent-gold.json', '{"frozen": true}')
    put(patch.BASELINE + '/condition-receipt.json', json.dumps({'source_hashes': current.source_hashes(tmp_path)}))
    put(patch.BASELINE + '/manifest.json', json.dumps({'input_hashes': {str(gold.relative_to(tmp_path)): fresh._digest(gold)}}))
    put(patch.BASELINE + '/model.json', json.dumps({'provider': 'fake', 'model': 'offline'}))
    put(patch.BASELINE + '/' + fresh.CASE_ID + '/result.json', json.dumps({'run_validity': 'valid', 'task_success': False}))
    records = [{'phase': phase, 'status': 'known'} for phase, count in
               {'main': 3, 'research': 6, 'report_repair': 2, 'semantic_review': 3, 'final_reply': 1}.items()
               for _ in range(count)]
    ledger = {'campaign_id': current.CAMPAIGN, 'records': records, 'limits': {'max_requests': 30},
              'cancelled': False, 'breached': False}
    put(current.LEDGER, json.dumps(ledger))
    put(patch.BASELINE + '/budget.json', json.dumps(ledger))
    for name, count in zip(current.PRIOR, current.EXPECTED_COUNTS):
        put(name, json.dumps({'campaign_id': name, 'records': [{'status': 'known'} for _ in range(count)]}))
    code.write_text('fixed evidence scope')
    monkeypatch.setattr(fresh, '_preflight', lambda root: None)
    monkeypatch.setattr(fresh, 'get_settings', lambda: SimpleNamespace(
        model_provider='fake', model_name='offline', model_configured=True))
    return tmp_path


def test_new_campaign_preserves_all_prior_usage_and_unused_capacity(baseline):
    receipt = patch.preflight(baseline)
    assert receipt['historical_requests'] == 93
    assert receipt['preserved_v7_requests'] == receipt['unused_previous_campaign_capacity'] == 15
    assert receipt['maximum_new_requests'] == 30
    assert sum(receipt['new_campaign_phase_caps'].values()) == 30
    assert 'not an equal-budget comparison' in receipt['quota_note']
    assert receipt['facts_preseeded'] is receipt['calculations_preseeded'] is receipt['old_job_database_copied'] is False


@pytest.mark.parametrize('name, error', [
    ('evals/agent_checks.py', 'evaluation code changed'),
    ('app/agent/runner.py', 'unexpected or absent production'),
    ('evals/versions/agent-repair-v2/agent-gold.json', 'frozen dataset or gold'),
])
def test_outside_patch_contract_is_rejected(baseline, name, error):
    path = baseline / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('unrelated condition change')
    with pytest.raises(ValueError, match=error):
        patch.preflight(baseline)


@pytest.mark.parametrize('change', ['record', 'limit', 'unknown'])
def test_original_ledger_must_match_saved_first_trial(baseline, change):
    path = baseline / current.LEDGER
    saved = json.loads(path.read_text())
    if change == 'record':
        saved['records'][0]['phase'] = 'judge'
    elif change == 'limit':
        saved['limits']['max_requests'] = 31
    else:
        saved['records'][0]['status'] = 'unknown'
    path.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match='ledger differs'):
        patch.preflight(baseline)


def test_successful_baseline_cannot_be_retried(baseline):
    path = baseline / patch.BASELINE / fresh.CASE_ID / 'result.json'
    path.write_text(json.dumps({'run_validity': 'valid', 'task_success': True}))
    with pytest.raises(ValueError, match='valid failed'):
        patch.preflight(baseline)


def test_dry_run_never_opens_budget_or_changes_first_trial(baseline, monkeypatch):
    before = patch.preserved_files(baseline)
    ledger = (baseline / current.LEDGER).read_bytes()
    monkeypatch.setattr(patch, 'run_supervised', lambda *args, **kwargs: pytest.fail('no live worker'))
    monkeypatch.setattr(fresh, 'PersistentModelBudget', lambda *args, **kwargs: pytest.fail('no model budget'))
    result = patch.run(baseline / 'preflight', root=baseline)
    assert result['real_model_calls'] == 0
    assert before == patch.preserved_files(baseline)
    assert (baseline / current.LEDGER).read_bytes() == ledger
    assert not (baseline / patch.MARKER).exists()
    config = json.loads((baseline / 'preflight/preflight.json').read_text())['configuration']
    assert config['separate_verification_campaign'] is True
    assert config['request_ledger'] == patch.LEDGER
    assert config['historical_requests'] == 93
    assert config['condition_receipt']['ledger_sha256_before'] == fresh._digest(baseline / current.LEDGER)
    assert not (baseline / patch.LEDGER).exists()


def test_started_patch_marker_blocks_all_new_outputs(baseline, monkeypatch):
    marker = baseline / patch.MARKER
    marker.write_text('previous attempted condition')
    monkeypatch.setattr(patch, 'preflight', lambda root: pytest.fail('no preflight after launch'))
    with pytest.raises(ValueError, match='already started'):
        patch.run(baseline / 'another', root=baseline, enable_model_calls=True)
    assert not (baseline / 'another').exists()


def test_phase_allocation_cannot_expand_global_limit(baseline, monkeypatch):
    monkeypatch.setattr(patch, 'QUOTAS', {**patch.QUOTAS, 'report_repair': 5})
    with pytest.raises(ValueError, match='phase allocation exceeds'):
        patch.preflight(baseline)
