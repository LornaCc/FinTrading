"""Changed-condition verification cannot reset the existing campaign."""
from copy import deepcopy
import hashlib
import json

import pytest

from app.model.persistent_budget import PersistentModelBudget
from evals import harness_fresh_trial as fresh
from evals import harness_patch_trial as patch


PAYLOAD = {'messages': [{'role': 'user', 'content': 'offline accounting test double'}], 'max_tokens': 100}


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    root = tmp_path
    code = root / patch.TARGET
    code.parent.mkdir(parents=True)
    code.write_text('old numeric parser')
    prompts = root / 'app/agent/prompts.py'
    prompts.write_text('unchanged production prompt')
    folder = root / patch.BASELINE
    (folder / fresh.CASE_ID).mkdir(parents=True)
    (folder / 'manifest.json').write_text(json.dumps({'source_hashes': {
        patch.TARGET: fresh._digest(code), 'app/agent/prompts.py': fresh._digest(prompts)}}))
    (folder / fresh.CASE_ID / 'result.json').write_text(json.dumps({
        'run_validity': 'valid', 'task_success': False, 'quality_status': 'fail'}))
    limits = {key: value for key, value in fresh.CONFIG['budget'].items() if key != 'case_seconds'}
    with PersistentModelBudget(campaign_id=fresh.CAMPAIGN, ledger_path=root / fresh.LEDGER,
            phase_quotas=fresh.CONFIG['phase_quotas'], protected_input_tokens=fresh.CONFIG['protected_input_tokens'],
            **limits) as owner:
        ticket = owner.reserve(PAYLOAD, job_id='Jold')
        owner.settle(ticket, {'prompt_tokens': 12, 'completion_tokens': 4})
        (folder / 'budget.json').write_text(json.dumps(owner.snapshot()))
    code.write_text('fixed numeric parser')
    monkeypatch.setattr(fresh, '_preflight', lambda root: None)
    return root


def test_patch_requires_changed_numeric_parser_valid_failure_and_unchanged_other_code(baseline):
    receipt = patch._preflight(baseline)
    assert receipt['preserved_requests'] == 1
    assert receipt['before_sha256'] != receipt['after_sha256']
    (baseline / patch.TARGET).write_text('old numeric parser')
    with pytest.raises(ValueError, match='unchanged'):
        patch._preflight(baseline)
    (baseline / patch.TARGET).write_text('fixed numeric parser')
    (baseline / 'app/agent/prompts.py').write_text('different prompt')
    with pytest.raises(ValueError, match='unrelated production'):
        patch._preflight(baseline)


def test_successful_baseline_cannot_be_retried_under_patch_entry(baseline):
    result = baseline / patch.BASELINE / fresh.CASE_ID / 'result.json'
    result.write_text(json.dumps({'run_validity': 'valid', 'task_success': True, 'quality_status': 'pass'}))
    with pytest.raises(ValueError, match='valid failed baseline'):
        patch._preflight(baseline)


def test_patch_dry_run_has_no_ledger_or_marker_mutation(baseline, monkeypatch):
    monkeypatch.setattr(fresh, 'get_settings', lambda: pytest.fail('dry run cannot read model configuration'))
    ledger = baseline / fresh.LEDGER
    before = ledger.read_bytes()
    result = patch.run(baseline / 'preflight', root=baseline)
    assert result['real_model_calls'] == 0 and ledger.read_bytes() == before
    assert not (baseline / patch.MARKER).exists()
    config = json.loads((baseline / 'preflight/preflight.json').read_text())['configuration']
    assert config['continued_existing_v5_campaign'] and not config['separate_verification_campaign']
    assert sum(config['phase_quotas'].values()) == 30


def test_patch_fixed_marker_prevents_another_output(baseline):
    receipt = patch._preflight(baseline)
    patch._claim(baseline, baseline / 'first', receipt)
    marker = baseline / patch.MARKER
    before = marker.read_bytes()
    with pytest.raises(ValueError, match='already started'):
        patch.run(baseline / 'second', root=baseline, enable_model_calls=True, authorization_id=patch.AUTHORIZATION)
    assert marker.read_bytes() == before and not (baseline / 'second').exists()


def test_continuation_keeps_prior_records_and_charges_only_new_delta(baseline):
    ledger = baseline / fresh.LEDGER
    saved = json.loads(ledger.read_text())
    config = deepcopy(fresh.CONFIG)
    config['phase_quotas'] = patch.QUOTAS
    config['continuation'] = {'ledger_sha256_before': fresh._digest(ledger),
        'authorization_id': patch.AUTHORIZATION, 'reason': 'Offline test of authorized parser-fix continuation.'}
    output = baseline / 'continued'
    output.mkdir()
    with fresh._budget(baseline, output, config) as owner:
        assert owner.snapshot()['records'] == saved['records']
        assert owner.snapshot()['limits'] == saved['limits']
        ticket = owner.bind_phase('final_reply').reserve(PAYLOAD, job_id='Jnew')
        assert ticket == 1
        owner.settle(ticket, {'prompt_tokens': 11, 'completion_tokens': 3})
    delta = json.loads((output / 'request-delta.json').read_text())
    assert delta['before_requests'] == 1 and delta['after_requests'] == 2 and delta['new_http_attempts'] == 1
    assert delta['old_records_unchanged'] and delta['global_limits_unchanged']
    assert delta['new_input_charged'] == 11 and delta['new_output_charged'] == 3
    assert json.loads(ledger.read_text())['records'][0] == saved['records'][0]


def test_ledger_change_between_preflight_and_worker_is_rejected(baseline):
    ledger = baseline / fresh.LEDGER
    before = ledger.read_bytes()
    config = deepcopy(fresh.CONFIG)
    config['continuation'] = {'ledger_sha256_before': '0' * 64}
    output = baseline / 'stale'
    output.mkdir()
    with pytest.raises(ValueError, match='ledger changed'):
        with fresh._budget(baseline, output, config):
            pytest.fail('changed ledger must never yield an owner')
    assert ledger.read_bytes() == before
