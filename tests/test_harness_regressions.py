"""Harness、模型协议与计费的回归测试；所有模型响应均为测试替身。"""
import dataclasses
import json
import sqlite3
import threading
import time
import uuid

import httpx
import pytest

from app.agent.accounting import account_usage, pricing_snapshot
from app.agent.runner import run_job
from app.db import db_conn, init_db, utcnow_iso
from app.model.adapter import OpenAICompatAdapter, ModelDeadlineExceeded, ModelResponse
from fake_adapter import FakeAdapter, final_response, tool_call_response


def _job(settings, source_ids, cutoff=None):
    job_id = "J" + uuid.uuid4().hex[:10]
    with db_conn(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO jobs(id, question, source_ids_json, status, cutoff_date, created_at)"
            " VALUES (?,? ,?,'waiting',?,?)",
            (job_id, "分析已提供的材料", json.dumps(source_ids), cutoff, utcnow_iso()))
    return job_id


def _read(settings, job_id):
    with db_conn(settings.db_path) as conn:
        row = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        events = [dict(r) for r in conn.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,))]
    return row, events


def _report(settings, source_id):
    with db_conn(settings.db_path) as conn:
        chunk = conn.execute("SELECT * FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
                             (source_id,)).fetchone()
    return {"summary": "材料中的业务情况", "key_findings": [
        {"type": "fact", "text": "材料给出了业务数据", "citations": [
            {"source_id": source_id, "chunk_id": chunk["id"], "excerpt": chunk["text"][:25]}]}]}


def _priced(settings, **extra):
    return dataclasses.replace(settings, model_provider="deepseek",
                               model_api_base="https://api.deepseek.com",
                               model_api_key="test-double-only", model_name="user-chosen-model",
                               input_price_per_million=1.0,
                               cached_input_price_per_million=0.1,
                               output_price_per_million=2.0, **extra)


def test_forced_final_accounts_for_all_responses(seeded):
    settings, sources = seeded
    job_id = _job(settings, [sources[0]["id"]])
    adapter = FakeAdapter([
        tool_call_response("t1", "search_documents", {"query": "营收"}),
        final_response(_report(settings, sources[0]["id"]))])
    run_job(job_id, dataclasses.replace(settings, max_steps=1), adapter)
    row, events = _read(settings, job_id)
    assert row["status"] == "succeeded"
    assert (row["prompt_tokens"], row["completion_tokens"], row["model_calls"]) == (30, 55, 2)
    model_events = [json.loads(e["detail_json"]) for e in events if e["name"] == "chat"]
    assert len(model_events) == 2 and model_events[-1]["final_forced"] is True
    assert row["estimated_cost"] is None and row["price_snapshot_json"] is None


def test_concurrent_workers_claim_job_once(seeded):
    settings, sources = seeded
    job_id = _job(settings, [sources[0]["id"]])
    start = threading.Barrier(2)
    entered = threading.Event()
    release = threading.Event()

    def respond(messages):
        entered.set()
        assert release.wait(3)
        return final_response(_report(settings, sources[0]["id"]))

    adapters = [FakeAdapter([respond]), FakeAdapter([respond])]

    def worker(adapter):
        start.wait()
        run_job(job_id, settings, adapter)

    workers = [threading.Thread(target=worker, args=(adapter,)) for adapter in adapters]
    for worker_thread in workers:
        worker_thread.start()
    try:
        assert entered.wait(3)
        # 即使第一次执行未结束，第二个执行者也必须退出。
        for worker_thread in workers:
            if not worker_thread.is_alive():
                worker_thread.join()
    finally:
        release.set()
        for worker_thread in workers:
            worker_thread.join(3)
    assert all(not worker_thread.is_alive() for worker_thread in workers)
    # 一个执行者处理正文并尝试独立复核，另一个执行者完全没有模型调用。
    assert sorted(len(adapter.calls) for adapter in adapters) == [0, 2]
    row, events = _read(settings, job_id)
    assert row["status"] == "succeeded" and row['model_calls'] == 1
    assert json.loads(row['report_json'])['semantic_review']['status'] == 'failed'
    assert len([e for e in events if e["name"] == "started"]) == 1


def test_late_final_is_timed_out_after_accounting(seeded):
    settings, sources = seeded
    job_id = _job(settings, [sources[0]["id"]])

    def late_response(messages):
        time.sleep(0.03)
        return final_response(_report(settings, sources[0]["id"]))

    run_job(job_id, dataclasses.replace(settings, total_timeout=0.01),
            FakeAdapter([late_response]))
    row, events = _read(settings, job_id)
    assert row["status"] == "timed_out" and row["report_json"] is None
    assert row["completion_tokens"] == 50
    assert any(e["name"] == "chat" for e in events)


def test_many_tool_calls_cannot_exceed_tool_budget(seeded):
    settings, sources = seeded
    job_id = _job(settings, [sources[0]["id"]])
    calls = [tool_call_response(f"t{i}", "search_documents", {"query": "营收"})
             .message["tool_calls"][0] for i in range(5)]
    adapter = FakeAdapter([
        ModelResponse(message={"role": "assistant", "content": None, "tool_calls": calls}),
        final_response(_report(settings, sources[0]["id"]))])
    run_job(job_id, dataclasses.replace(settings, max_steps=2), adapter)
    row, _ = _read(settings, job_id)
    assert row["tool_steps"] == 2 and row["status"] == "succeeded"
    replies = [m for m in adapter.calls[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in replies] == [f"t{i}" for i in range(5)]
    assert all(json.loads(m["content"])["ok"] for m in replies[:2])
    assert all(json.loads(m["content"])["error"]["code"] == "STEP_BUDGET_EXCEEDED"
               for m in replies[2:])
    assert adapter.calls[1]["tools"] is False
    assert json.loads(row['report_json'])['semantic_review']['status'] == 'failed'


def test_submission_verifies_only_effective_cutoff_sources(seeded):
    settings, sources = seeded
    early, late = [s["id"] for s in sources]
    with db_conn(settings.db_path) as conn:
        conn.execute("UPDATE sources SET publish_date='2024-01-01' WHERE id=?", (early,))
        conn.execute("UPDATE sources SET publish_date='2025-01-01' WHERE id=?", (late,))
    job_id = _job(settings, [early, late], cutoff="2024-12-31")
    run_job(job_id, settings, FakeAdapter([final_response(_report(settings, late))]))
    row, _ = _read(settings, job_id)
    verification = json.loads(row["verification_json"])
    assert verification["citations"]["failed"] == 1
    assert verification["citations"]["verified"] == 0
    report = json.loads(row["report_json"])
    assert any(late in n and "已排除" in n for n in report["question_scope"]["scope_notes"])


@pytest.mark.parametrize("transition", ["cancel", "interrupted"])
def test_state_change_during_verification_cannot_commit_report(seeded, monkeypatch, transition):
    import app.agent.runner as runner
    settings, sources = seeded
    job_id = _job(settings, [sources[0]["id"]])
    verify = runner.verify_mod.verify_report

    def verify_then_change_state(*args):
        result = verify(*args)
        with db_conn(settings.db_path) as conn:
            if transition == "cancel":
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            else:
                conn.execute("UPDATE jobs SET status='interrupted' WHERE id=?", (job_id,))
        return result

    monkeypatch.setattr(runner.verify_mod, "verify_report", verify_then_change_state)
    run_job(job_id, settings, FakeAdapter([final_response(_report(settings, sources[0]["id"]))]))
    row, events = _read(settings, job_id)
    assert row["status"] == ("cancelled" if transition == "cancel" else "interrupted")
    assert row["report_json"] is None and row["verification_json"] is None
    # 材料模式修正前的核验已识别取消，因此可以早于最终提交守卫退出。
    assert any(e["name"] == ('cancelled' if transition == 'cancel' else 'discarded') for e in events)
    assert not any(e["name"] == "finished" for e in events)


def test_deepseek_payload_retry_events_and_cache_cost(seeded, monkeypatch):
    settings, sources = seeded
    settings = _priced(settings, total_timeout=1.0)
    job_id = _job(settings, [sources[0]["id"]])
    requests = []
    usage = {"prompt_tokens": 100, "completion_tokens": 10,
             "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
             "completion_tokens_details": {"reasoning_tokens": 0}}
    response = {"choices": [{"message": {"role": "assistant",
                     "content": json.dumps(_report(settings, sources[0]["id"])),
                     "reasoning_content": "PRIVATE TEST CONTENT"}, "finish_reason": "stop"}],
                "usage": usage}

    def post(url, **kwargs):
        requests.append(kwargs)
        return httpx.Response(429 if len(requests) == 1 else 200, json=response)

    monkeypatch.setattr("app.model.adapter.httpx.post", post)
    monkeypatch.setattr("app.model.adapter.time.sleep", lambda duration: None)
    run_job(job_id, settings)
    row, events = _read(settings, job_id)
    assert row["status"] == "succeeded"
    assert len(requests) == 2
    for request in requests:
        assert request["json"]["thinking"] == {"type": "disabled"}
        assert request["json"]["model"] == "user-chosen-model"
        assert all(0 < getattr(request["timeout"], phase) <= 1.0
                   for phase in ("connect", "read", "write", "pool"))
    assert [e["name"] for e in events if e["name"] in ("request_started", "attempt_failed", "retry")] == [
        "request_started", "attempt_failed", "retry", "request_started"]
    assert row["prompt_cache_hit_tokens"] == 20 and row["prompt_cache_miss_tokens"] == 80
    assert row["estimated_cost"] == pytest.approx(0.000102)
    snapshot = json.loads(row["price_snapshot_json"])
    assert snapshot["model"] == "user-chosen-model" and snapshot["currency"] == "USD"
    detail = json.loads(next(e["detail_json"] for e in events if e["name"] == "chat"))
    assert detail["usage"] == usage
    assert "PRIVATE TEST CONTENT" not in json.dumps(events)
    assert "PRIVATE TEST CONTENT" not in row["report_json"]


def test_cost_unknown_when_cache_usage_or_price_missing(env):
    snapshot = pricing_snapshot(_priced(env))
    usage = {"prompt_tokens": 100, "completion_tokens": 10}
    assert account_usage(usage, snapshot)["estimated_cost"] is None
    usage["prompt_cache_hit_tokens"] = 10
    no_cache_price = pricing_snapshot(dataclasses.replace(_priced(env), cached_input_price_per_million=None))
    assert account_usage(usage, no_cache_price)["estimated_cost"] is None
    assert account_usage(usage, None)["estimated_cost"] is None


def test_incomplete_usage_prevents_partial_cost_being_labeled_total(seeded):
    settings, sources = seeded
    settings = _priced(settings, max_steps=1)
    job_id = _job(settings, [sources[0]["id"]])
    first = tool_call_response("t1", "search_documents", {"query": "营收"})
    first.usage = {"prompt_tokens": 10, "completion_tokens": 5,
                   "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10}
    final = final_response(_report(settings, sources[0]["id"]))
    final.usage = {}  # 请求实际完成，但服务没有实报用量。
    run_job(job_id, settings, FakeAdapter([first, final]))
    row, _ = _read(settings, job_id)
    assert row["status"] == "succeeded" and row["estimated_cost"] is None
    assert "费用未知" in row["cost_note"]


def test_existing_database_adds_accounting_fields_without_losing_jobs(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO jobs VALUES ('Jlegacy','succeeded')")
    init_db(db_path)
    init_db(db_path)  # 迁移可重复执行。
    with db_conn(db_path) as conn:
        row = dict(conn.execute("SELECT * FROM jobs WHERE id='Jlegacy'").fetchone())
    assert row["status"] == "succeeded"
    assert row["model_calls"] == 0 and row["prompt_cache_hit_tokens"] == 0
    assert row["estimated_cost"] is None and row["price_snapshot_json"] is None


def test_adapter_rejects_late_success_even_when_httpx_returns(monkeypatch):
    adapter = OpenAICompatAdapter("https://example.com", "fake-key", "fake-model")

    def late_post(url, **kwargs):
        time.sleep(0.02)
        return httpx.Response(200, json={"choices": []})

    monkeypatch.setattr("app.model.adapter.httpx.post", late_post)
    with pytest.raises(ModelDeadlineExceeded):
        adapter.chat([], None, timeout=5, deadline=time.monotonic() + 0.005)
