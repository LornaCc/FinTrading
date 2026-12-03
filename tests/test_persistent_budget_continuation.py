"""A new human instruction can extend time, never the campaign's usage caps."""
import hashlib
import json

import pytest

from app.model.adapter import ModelDeadlineExceeded
from app.model.budget import ModelBudgetExceeded
from app.model.persistent_budget import PersistentBudgetError, PersistentModelBudget


PAYLOAD = {'messages': [{'role': 'user', 'content': 'offline'}], 'max_tokens': 100}
QUOTAS = {'main': 1, 'research': 0, 'report_repair': 0,
          'semantic_review': 1, 'final_reply': 1, 'judge': 0}


def budget(path, **kwargs):
    return PersistentModelBudget(campaign_id='continuation-test', ledger_path=path,
        max_requests=3, phase_quotas=kwargs.pop('phase_quotas', QUOTAS),
        protected_input_tokens={'final_reply': 100}, seconds=10, **kwargs)


def authorize(owner, **kwargs):
    return owner.authorize_continuation(authorization_id=kwargs.pop('authorization_id', 'user-followup-1'),
        reason=kwargs.pop('reason', 'Human explicitly requested continued saved-case experiments'),
        seconds=kwargs.pop('seconds', 60), phase_quotas=kwargs.pop('phase_quotas', QUOTAS), **kwargs)


def test_expired_budget_requires_explicit_authorization_and_preserves_history(tmp_path, monkeypatch):
    clock = [1000.]
    monkeypatch.setattr('app.model.persistent_budget.time.time', lambda: clock[0])
    path = tmp_path / 'ledger.json'
    with budget(path) as first:
        first.settle(first.reserve(PAYLOAD), {'prompt_tokens': 13, 'completion_tokens': 7})
        original = first.snapshot()
    before = path.read_bytes()
    clock[0] = 1011.
    with budget(path) as continued:
        with pytest.raises(ModelDeadlineExceeded):
            continued.bind_phase('semantic_review').reserve(PAYLOAD)
        current = authorize(continued)
        assert current['records'] == original['records']
        assert current['events'][:-1] == original['events']
        assert current['requests'] == 1 and current['input_charged'] == 13
        assert current['output_charged'] == 7 and current['limits'] == original['limits']
        event = current['events'][-1]
        assert event['previous_ledger_sha256'] == hashlib.sha256(before).hexdigest()
        assert event['previous_deadline_epoch'] == 1010 and current['deadline_epoch'] == 1071
        ticket = continued.bind_phase('semantic_review').reserve(PAYLOAD)
        assert ticket == 1
        continued.unknown(ticket)
        current = continued.snapshot()
        clock[0] = 1020.
        assert authorize(continued) == current  # Retry cannot extend time.
        with pytest.raises(PersistentBudgetError, match='different arguments'):
            authorize(continued, seconds=120)
    with budget(path) as restarted:
        assert restarted.snapshot()['deadline_epoch'] == 1071
        assert restarted.snapshot()['requests'] == 2


def test_reallocate_only_unused_slots_and_enforce_original_global_cap(tmp_path):
    path = tmp_path / 'ledger.json'
    reassigned = {**QUOTAS, 'semantic_review': 0, 'final_reply': 2}
    with budget(path) as owner:
        owner.settle(owner.reserve(PAYLOAD), {'prompt_tokens': 10, 'completion_tokens': 1})
        with pytest.raises(PersistentBudgetError, match='already charged'):
            authorize(owner, phase_quotas={**QUOTAS, 'main': 0})
        with pytest.raises(ValueError, match='original global'):
            authorize(owner, phase_quotas={**QUOTAS, 'final_reply': 2})
        before = owner.snapshot()['records']
        authorize(owner, phase_quotas=reassigned)
        assert owner.snapshot()['records'] == before
        for _ in range(2):
            child = owner.bind_phase('final_reply')
            child.settle(child.reserve(PAYLOAD), {'prompt_tokens': 10, 'completion_tokens': 1})
        with pytest.raises(ModelBudgetExceeded):
            child.reserve(PAYLOAD)
        with pytest.raises(PersistentBudgetError, match='exhausted'):
            authorize(owner, authorization_id='new-request', phase_quotas=reassigned)
    with budget(path, phase_quotas=reassigned) as reopened:
        assert reopened.snapshot()['requests'] == 3
    with pytest.raises(PersistentBudgetError, match='not reset'):
        budget(path)  # The old phase assignment cannot silently replace the authorization.


@pytest.mark.parametrize('seconds', [0, -1, 1801, float('inf'), True])
def test_invalid_time_window_never_changes_ledger(tmp_path, seconds):
    path = tmp_path / 'ledger.json'
    with budget(path) as owner:
        before = path.read_bytes()
        with pytest.raises(ValueError):
            authorize(owner, seconds=seconds)
        assert path.read_bytes() == before


@pytest.mark.parametrize('reason', ['', '  ', 'x' * 501, None])
def test_explicit_nonsecret_reason_required(tmp_path, reason):
    with budget(tmp_path / 'ledger.json') as owner:
        with pytest.raises(ValueError):
            authorize(owner, reason=reason)


def test_continuation_cannot_override_cancel_breach_or_pending_reservation(tmp_path):
    with budget(tmp_path / 'pending.json') as owner:
        ticket = owner.reserve(PAYLOAD)
        with pytest.raises(PersistentBudgetError, match='outstanding'):
            authorize(owner)
        owner.unknown(ticket)
        original = owner.snapshot()
        authorize(owner)
        assert owner.snapshot()['unknown_requests'] == 1
        assert owner.snapshot()['records'] == original['records']
    for stop in ('cancel', 'breach'):
        with budget(tmp_path / (stop + '.json')) as owner:
            if stop == 'cancel':
                owner.cancel()
            else:
                owner.settle(owner.reserve(PAYLOAD), {'prompt_tokens': 999999, 'completion_tokens': 1})
            before = json.loads(owner.ledger_path.read_text())
            with pytest.raises(PersistentBudgetError, match='cannot override'):
                authorize(owner)
            assert json.loads(owner.ledger_path.read_text()) == before
