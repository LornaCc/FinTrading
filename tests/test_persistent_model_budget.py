"""Offline durability, restart, phase headroom and pre-HTTP retry accounting."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import stat
import time

import httpx
import pytest

from app.model.adapter import ModelDeadlineExceeded, OpenAICompatAdapter
from app.model.budget import ModelBudgetExceeded
from app.model.persistent_budget import (BudgetLedgerLocked, PersistentBudgetError,
                                         PersistentModelBudget, PHASE_QUOTAS)


def payload(text='offline test', output=4096):
    return {'messages': [{'role': 'user', 'content': text}], 'max_tokens': output}


def make(path, **overrides):
    return PersistentModelBudget(campaign_id='campaign-offline-v1', ledger_path=path,
                                 seconds=60, **overrides)


def _try_other_process(path, queue):
    try:
        with make(path):
            queue.put('opened')
    except BudgetLedgerLocked:
        queue.put('locked')


def _crash_after_reservation(path):
    budget = make(path)
    budget.reserve(payload(), job_id='crashed-before-usage')
    os._exit(0)  # Exercise crash recovery without calling close/settle.


def test_pre_send_reservation_is_atomic_and_fsynced_before_return(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    with make(path) as budget:
        events = []
        original_sync, original_replace = os.fsync, os.replace
        def fsync(fd):
            events.append('directory_fsync' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file_fsync')
            return original_sync(fd)
        def replace(source, destination):
            events.append('replace')
            return original_replace(source, destination)
        monkeypatch.setattr('app.model.persistent_budget.os.fsync', fsync)
        monkeypatch.setattr('app.model.persistent_budget.os.replace', replace)
        ticket = budget.reserve(payload(), job_id='Jmain')
        assert events == ['file_fsync', 'replace', 'directory_fsync']
        stored = json.loads(path.read_text())
        record = stored['records'][ticket]
        assert record['status'] == 'reserved' and record['phase'] == 'main'
        assert record['attempt_ticket'] == 'campaign-offline-v1:0' and record['job_id'] == 'Jmain'
        assert record['reserved_at'].endswith('+00:00')


def test_ledger_never_contains_payload_or_credentials(tmp_path):
    path = tmp_path / 'ledger.json'
    value = payload('PRIVATE_FINANCIAL_PROMPT')
    value['Authorization'] = 'FAKE_SECRET_KEY'
    with make(path) as budget:
        budget.reserve(value)
        text = path.read_text()
        assert 'PRIVATE_FINANCIAL_PROMPT' not in text and 'FAKE_SECRET_KEY' not in text
        assert 'Authorization' not in text
        serialized = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
        assert json.loads(text)['records'][0]['payload_sha256'] == hashlib.sha256(serialized).hexdigest()


def test_known_usage_and_unknown_usage_are_persisted_conservatively(tmp_path):
    path = tmp_path / 'ledger.json'
    with make(path) as budget:
        first = budget.reserve(payload())
        budget.settle(first, {'prompt_tokens': 100, 'completion_tokens': 20})
        second = budget.reserve(payload())
        budget.settle(second, {})
        state = budget.snapshot()
        assert state['requests'] == 2 and state['output_charged'] == 4116
        assert state['unknown_requests'] == 1 and state['phase_totals']['main']['requests'] == 2
        assert json.loads(path.read_text())['records'][1]['status'] == 'unknown'
        with pytest.raises(ModelBudgetExceeded, match='already settled'):
            budget.settle(first, {'prompt_tokens': 1, 'completion_tokens': 1})


def test_restart_keeps_tickets_counts_charges_and_unknowns(tmp_path):
    path = tmp_path / 'ledger.json'
    with make(path) as original:
        original.settle(original.reserve(payload()), {'prompt_tokens': 10, 'completion_tokens': 20})
        pending = original.reserve(payload(), job_id='Jchild')
        before = original.snapshot()
    with make(path) as restarted:
        loaded = restarted.snapshot()
        assert loaded['requests'] == 2 and loaded['records'][pending]['status'] == 'unknown'
        assert loaded['input_charged'] == before['input_charged']
        assert loaded['output_charged'] == before['output_charged']
        assert loaded['deadline_epoch'] == before['deadline_epoch']
        assert any(event['kind'] == 'recovered_unknown' for event in loaded['events'])
        assert restarted.reserve(payload()) == 2
        with pytest.raises(ModelBudgetExceeded, match='phase'):
            restarted.reserve(payload())


def test_saved_wallclock_deadline_cannot_be_reset_on_restart(tmp_path, monkeypatch):
    wall = [1000.0]
    monkeypatch.setattr('app.model.persistent_budget.time.time', lambda: wall[0])
    path = tmp_path / 'ledger.json'
    with PersistentModelBudget(campaign_id='time-test', ledger_path=path, seconds=100) as first:
        assert first.snapshot()['deadline_epoch'] == 1100
    wall[0] = 1050
    with PersistentModelBudget(campaign_id='time-test', ledger_path=path, seconds=9999) as second:
        assert second.snapshot()['deadline_epoch'] == 1100
        assert 49 <= second.deadline - time.monotonic() <= 51
        wall[0] = 1101
        with pytest.raises(ModelDeadlineExceeded):
            second.reserve(payload())


def test_cancel_and_provider_breach_survive_restart(tmp_path):
    cancel_path = tmp_path / 'cancelled.json'
    with make(cancel_path) as first:
        first.cancel()
    with make(cancel_path) as second:
        with pytest.raises(ModelBudgetExceeded, match='cancelled'):
            second.check()
    breach_path = tmp_path / 'breach.json'
    with make(breach_path) as first:
        first.settle(first.reserve(payload()), {'prompt_tokens': 10, 'completion_tokens': 4097})
    with make(breach_path) as second:
        assert second.snapshot()['breached']
        with pytest.raises(ModelBudgetExceeded, match='provider usage'):
            second.check()


def test_phase_caps_sum_to_global_cap_and_final_and_judge_slots_survive(tmp_path):
    with make(tmp_path / 'ledger.json') as budget:
        for phase in ('main', 'research', 'report_repair', 'semantic_review'):
            bound = budget.bind_phase(phase)
            for _ in range(PHASE_QUOTAS[phase]):
                bound.settle(bound.reserve(payload(), job_id=phase), {'prompt_tokens': 1, 'completion_tokens': 1})
            with pytest.raises(ModelBudgetExceeded, match='phase'):
                bound.reserve(payload())
        assert budget.snapshot()['requests'] == 25
        for phase in ('final_reply', 'judge'):
            bound = budget.bind_phase(phase)
            for _ in range(PHASE_QUOTAS[phase]):
                bound.settle(bound.reserve(payload()), {'prompt_tokens': 1, 'completion_tokens': 1})
        state = budget.snapshot()
        assert state['requests'] == 30
        assert state['phase_totals']['final_reply']['requests'] == 4
        assert state['phase_totals']['judge']['requests'] == 1
        with pytest.raises(ModelBudgetExceeded):
            budget.reserve(payload())


def test_unknown_early_outputs_cannot_steal_completion_output_reserves(tmp_path):
    with make(tmp_path / 'ledger.json', max_requests=4, max_output_tokens=12288,
              phase_quotas={'main': 2, 'final_reply': 1, 'judge': 1}) as budget:
        budget.unknown(budget.reserve(payload()))
        with pytest.raises(ModelBudgetExceeded, match='protected'):
            budget.reserve(payload())
        final = budget.bind_phase('final_reply')
        final.unknown(final.reserve(payload()))
        judge = budget.bind_phase('judge')
        judge.unknown(judge.reserve(payload()))
        assert budget.snapshot()['requests'] == 3
        assert budget.snapshot()['output_charged'] == 12288


def test_early_inputs_cannot_steal_declared_completion_input_reserves(tmp_path):
    with make(tmp_path / 'ledger.json', max_requests=3, max_input_tokens=4096,
              phase_quotas={'main': 1, 'final_reply': 1, 'judge': 1},
              protected_input_tokens={'final_reply': 1024, 'judge': 1024}) as budget:
        with pytest.raises(ModelBudgetExceeded, match='protected'):
            budget.reserve(payload('x' * 1500))
        assert budget.snapshot()['requests'] == 0
        budget.bind_phase('final_reply').reserve(payload('final'))
        budget.bind_phase('judge').reserve(payload('judge'))
        assert budget.snapshot()['phase_totals']['main']['requests'] == 0


def test_context_phase_override_is_scoped_and_wins_over_bound_default(tmp_path):
    with make(tmp_path / 'ledger.json') as budget:
        research, main = budget.bind_phase('research'), budget.bind_phase('main')
        with research.phase('report_repair'):
            research.reserve(payload())
            with budget.phase('semantic_review'):
                main.reserve(payload())
            main.reserve(payload())
        research.reserve(payload())
        main.reserve(payload())
        assert [record['phase'] for record in budget.snapshot()['records']] == [
            'report_repair', 'semantic_review', 'report_repair', 'research', 'main']
        assert research.deadline == budget.deadline and research.limits == budget.limits
        assert research.bind_phase('judge').name == 'judge'


def test_phase_context_does_not_cross_ledgers_or_threads(tmp_path):
    with make(tmp_path / 'one.json') as one, make(tmp_path / 'two.json') as two:
        with one.phase('judge'):
            two.reserve(payload())
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(one.bind_phase('research').reserve, payload()).result()
        assert two.snapshot()['records'][0]['phase'] == 'main'
        assert one.snapshot()['records'][0]['phase'] == 'research'


def test_shared_atomic_phase_quota_under_parent_child_threads(tmp_path):
    with make(tmp_path / 'ledger.json') as budget:
        main = budget.bind_phase('main')
        def attempt(index):
            try:
                return main.reserve(payload(), job_id=str(index))
            except ModelBudgetExceeded:
                return None
        with ThreadPoolExecutor(max_workers=12) as pool:
            tickets = list(pool.map(attempt, range(30)))
        assert sum(ticket is not None for ticket in tickets) == 3
        assert budget.snapshot()['requests'] == 3


def test_second_object_and_other_process_cannot_own_same_ledger(tmp_path):
    path = tmp_path / 'ledger.json'
    with make(path):
        with pytest.raises(BudgetLedgerLocked):
            make(path)
        context = multiprocessing.get_context('spawn')
        queue = context.Queue()
        process = context.Process(target=_try_other_process, args=(path, queue))
        process.start()
        process.join(10)
        try:
            assert not process.is_alive() and process.exitcode == 0
            assert queue.get(timeout=2) == 'locked'
        finally:
            if process.is_alive():
                process.terminate()
                process.join(2)
            queue.close()
    with make(path) as available:
        assert available.snapshot()['requests'] == 0


def test_process_crash_leaves_durable_unknown_charge(tmp_path):
    path = tmp_path / 'crash.json'
    context = multiprocessing.get_context('spawn')
    process = context.Process(target=_crash_after_reservation, args=(path,))
    process.start()
    process.join(10)
    try:
        assert not process.is_alive() and process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(2)
    with make(path) as restarted:
        state = restarted.snapshot()
        assert state['requests'] == state['unknown_requests'] == 1
        assert state['records'][0]['status'] == 'unknown'
        assert state['output_charged'] == 4096 and state['input_charged'] > 1024


def test_internal_adapter_retries_each_have_durable_ticket_before_http(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    calls = []
    with make(path) as budget:
        def failing(url, **kwargs):
            state = json.loads(path.read_text())
            assert state['records'][-1]['status'] == 'reserved'
            assert len(state['records']) == len(calls) + 1
            calls.append(kwargs['json'])
            raise httpx.ReadTimeout('offline simulated timeout')
        monkeypatch.setattr('app.model.adapter.httpx.post', failing)
        monkeypatch.setattr('app.model.adapter.time.sleep', lambda _: None)
        adapter = OpenAICompatAdapter('https://offline.invalid', 'FAKE', 'test', retries=5,
                                     budget=budget.bind_phase('main'))
        with pytest.raises(ModelBudgetExceeded):
            adapter.chat([{'role': 'user', 'content': 'offline'}], None, 5)
        assert len(calls) == 3 and budget.snapshot()['unknown_requests'] == 3
        assert [record['request_id'] for record in budget.snapshot()['records']] == [0, 1, 2]


def test_fsync_failure_blocks_http_and_further_work(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    with make(path) as budget:
        calls = []
        def fail_sync(_):
            raise OSError('offline disk failure')
        monkeypatch.setattr('app.model.persistent_budget.os.fsync', fail_sync)
        monkeypatch.setattr('app.model.adapter.httpx.post', lambda *args, **kwargs: calls.append(1))
        adapter = OpenAICompatAdapter('https://offline.invalid', 'FAKE', 'test', budget=budget)
        with pytest.raises(PersistentBudgetError, match='fsynced'):
            adapter.chat([{'role': 'user', 'content': 'offline'}], None, 5)
        assert calls == []
        with pytest.raises(PersistentBudgetError, match='persistence failed'):
            budget.check()


def test_changed_campaign_or_limits_and_invalid_ledger_never_reset_original(tmp_path):
    path = tmp_path / 'ledger.json'
    with make(path) as budget:
        budget.reserve(payload())
    before = path.read_bytes()
    with pytest.raises(PersistentBudgetError):
        PersistentModelBudget(campaign_id='another-campaign', ledger_path=path)
    with pytest.raises(PersistentBudgetError):
        make(path, max_input_tokens=999999)
    assert path.read_bytes() == before
    damaged = tmp_path / 'damaged.json'
    damaged.write_text('{"schema_version":1}')
    original = damaged.read_bytes()
    with pytest.raises(PersistentBudgetError):
        make(damaged)
    assert damaged.read_bytes() == original


@pytest.mark.parametrize('ticket', [-1, 999, True, '0'])
def test_invalid_tickets_cannot_settle_another_attempt(tmp_path, ticket):
    with make(tmp_path / 'ledger.json') as budget:
        budget.reserve(payload())
        with pytest.raises(ModelBudgetExceeded):
            budget.unknown(ticket)
        with pytest.raises(ModelBudgetExceeded):
            budget.settle(ticket, {})
        assert budget.snapshot()['records'][0]['status'] == 'reserved'


@pytest.mark.parametrize('overrides', [
    {'max_requests': 31}, {'max_input_tokens': 1000001}, {'max_output_tokens': 100001},
    {'output_per_request': 4097}, {'max_requests': True},
    {'phase_quotas': {'unknown_phase': 1}}, {'seconds': -1},
])
def test_authorized_hard_ceilings_and_phase_contract(tmp_path, overrides):
    values = dict(campaign_id='test', ledger_path=tmp_path / 'ledger.json', seconds=60)
    values.update(overrides)
    with pytest.raises(ValueError):
        PersistentModelBudget(**values)
    assert not (tmp_path / 'ledger.json').exists()
