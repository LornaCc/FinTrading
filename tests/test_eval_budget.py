"""Pre-send accounting, retry and clock/network boundary checks, using no real endpoints."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import socket
import subprocess
import time

import httpx
import pytest

from app.business_clock import business_time, now
from app.model.adapter import OpenAICompatAdapter, ModelDeadlineExceeded
from app.model.budget import SharedModelBudget, ModelBudgetExceeded
from evals.network import frozen_network, model_network, FrozenNetworkError
from evals.runtime import PublicTrace


def budget(**overrides):
    return SharedModelBudget(**dict(max_requests=3, max_input_tokens=100000,
        max_output_tokens=300, output_per_request=100, seconds=60, **overrides))


def payload():
    return {'messages': [{'role':'user','content':'test'}], 'max_tokens':100}


def test_known_usage_releases_unused_reservation_and_unknown_retains_it():
    shared = budget()
    a = shared.reserve(payload(), job_id='parent')
    shared.settle(a, {'prompt_tokens':10,'completion_tokens':20})
    b = shared.reserve(payload(), job_id='child')
    shared.settle(b, {})
    record = shared.snapshot()
    assert record['requests'] == 2 and record['output_charged'] == 120
    assert record['unknown_requests'] == 1
    assert record['records'][1]['prompt_tokens'] is None


def test_budget_blocks_before_request_and_counts_internal_retry(monkeypatch):
    shared = budget()
    calls = []
    def failing(url, **kwargs):
        calls.append(kwargs['json'])
        raise httpx.ReadTimeout('test timeout')
    monkeypatch.setattr('app.model.adapter.httpx.post', failing)
    monkeypatch.setattr('app.model.adapter.time.sleep', lambda delay: None)
    adapter = OpenAICompatAdapter('https://example.com', 'fake', 'model', retries=5, budget=shared)
    with pytest.raises(ModelBudgetExceeded):
        adapter.chat([{'role':'user','content':'hello'}], None, 5)
    assert len(calls) == 3
    assert all(call['max_tokens'] == 100 for call in calls)
    assert shared.snapshot()['unknown_requests'] == 3


def test_concurrent_parent_and_child_share_one_atomic_limit():
    shared = budget()
    def request(index):
        try:
            return shared.reserve(payload(), job_id=str(index))
        except ModelBudgetExceeded:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(request, range(30)))
    assert sum(item is not None for item in results) == 3


def test_cancel_and_deadline_prevent_new_reservation():
    shared = budget()
    shared.cancel()
    with pytest.raises(ModelBudgetExceeded):
        shared.reserve(payload())
    shared = budget()
    shared.deadline = time.monotonic() - 1
    with pytest.raises(ModelDeadlineExceeded):
        shared.reserve(payload())


def test_provider_ignoring_cap_blocks_subsequent_work():
    shared = budget()
    ticket = shared.reserve(payload())
    shared.settle(ticket, {'prompt_tokens':10,'completion_tokens':101})
    assert shared.snapshot()['breached'] is True
    with pytest.raises(ModelBudgetExceeded):
        shared.check()


def test_network_guard_blocks_tools_and_subprocesses_and_does_not_leak_scope():
    with frozen_network():
        with pytest.raises(FrozenNetworkError):
            socket.getaddrinfo('example.com', 443)
        with pytest.raises(FrozenNetworkError):
            subprocess.run(['true'])
        with pytest.raises(FrozenNetworkError):
            with model_network('https://wrong.example', 'https://configured.example'):
                pass
        with model_network('https://configured.example', 'https://configured.example'):
            pass
        with pytest.raises(FrozenNetworkError):
            socket.getaddrinfo('example.com', 443)


def test_business_clock_preserves_monotonic_clock_and_restores():
    before = time.monotonic()
    with business_time('2025-01-01T12:00:00+08:00'):
        assert now().year == 2025
        assert time.monotonic() >= before
    assert abs((now() - datetime.now(timezone.utc)).total_seconds()) < 2


def test_public_trace_excludes_private_reasoning_and_known_secrets(tmp_path):
    trace = PublicTrace(tmp_path/'trace.jsonl', secrets=['FAKE_SECRET'])
    trace('test', {'reasoning_content':'PRIVATE','content':'FAKE_SECRET',
                   'nested':{'Authorization':'FAKE_SECRET','reasoning':'PRIVATE'}})
    text = trace.path.read_text()
    assert 'PRIVATE' not in text and 'FAKE_SECRET' not in text
    assert json.loads(text)['content'] == '[REDACTED]'
