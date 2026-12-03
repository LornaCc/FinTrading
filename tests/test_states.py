"""Harness 状态机测试（使用【测试替身】FakeAdapter，不代表真实端到端验证）。"""
import dataclasses
import json
import time
import uuid

import httpx
import pytest

from app.agent.runner import run_job
from app.db import db_conn, mark_interrupted_jobs, utcnow_iso
from app.model.adapter import ModelError, ModelNotConfigured, ModelResponse, OpenAICompatAdapter
from fake_adapter import FakeAdapter, final_response, tool_call_response


def _create_job(db_path, source_ids, question="比较两家公司 2024 年的营收与毛利率"):
    job_id = "J" + uuid.uuid4().hex[:8]
    with db_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO jobs(id, question, source_ids_json, status, created_at)"
            " VALUES (?,?,?,'waiting',?)",
            (job_id, question, json.dumps(list(source_ids)), utcnow_iso()))
    return job_id


def _job_row(db_path, job_id):
    with db_conn(db_path) as conn:
        return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def _events(db_path, job_id):
    with db_conn(db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()]


def _first_chunk(db_path, source_id):
    with db_conn(db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
            (source_id,)).fetchone())


def _settings(env, **over):
    return dataclasses.replace(env, **over)


def _ok_report(db_path, source):
    chunk = _first_chunk(db_path, source["id"])
    return {
        "question_scope": {"question": "q", "scope_notes": ["仅用户材料"]},
        "summary": "两家公司营收均增长，星澜毛利率更高。",
        "key_findings": [
            {"type": "fact", "text": "星澜 2024 年营收 4.5 亿元",
             "citations": [{"source_id": source["id"], "chunk_id": chunk["id"],
                            "excerpt": chunk["text"][:25]}]},
            {"type": "calculation", "text": "营收增长约 41%",
             "calc_id": "C1",
             "citations": [{"source_id": source["id"], "chunk_id": chunk["id"],
                            "excerpt": chunk["text"][:25]}]},
        ],
        "limitations": ["仅基于用户提供的材料", "关键词检索的局限"],
    }


class TestHappyPath:
    def test_success_flow(self, seeded):
        settings, sources = seeded
        report = _ok_report(settings.db_path, sources[0])
        def report_with_tool_id(messages):
            calc = next(json.loads(m["content"]) for m in reversed(messages)
                        if m["role"] == "tool" and "calc_id" in json.loads(m["content"]))
            report["key_findings"][1]["calc_id"] = calc["calc_id"]
            return final_response(report)

        script = [
            tool_call_response("t1", "search_documents", {"query": "营收"}),
            tool_call_response("t2", "calculate",
                               {"expression": "(a-b)/b*100",
                                "inputs": {"a": {"value": 4.5, "unit": "亿元"},
                                           "b": {"value": 3.2, "unit": "亿元"}}}),
            report_with_tool_id,
        ]
        adapter = FakeAdapter(script)
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        run_job(job_id, settings=settings, adapter=adapter)

        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "succeeded"
        assert row["tool_steps"] == 2
        assert row["model_name"]  # 记录了模型名
        assert row["prompt_tokens"] == 40 and row["completion_tokens"] == 60  # API 实报累计
        saved = json.loads(row["report_json"])
        assert saved["summary"].startswith("两家公司")
        v = json.loads(row["verification_json"])
        assert v["citations"]["verified"] == 2 and v["calculations"]["ok"] == 0
        assert not v["all_checks_passed"]  # Naked inputs lack financial evidence binding.
        # 计算被记录且来自工具
        with db_conn(settings.db_path) as conn:
            calc = conn.execute("SELECT * FROM calculations WHERE job_id=?",
                                (job_id,)).fetchone()
        assert calc and calc["id"] == saved["key_findings"][1]["calc_id"]
        # 事件覆盖：启动/模型/工具/报告
        phases = [e["phase"] for e in _events(settings.db_path, job_id)]
        assert "job" in phases and "model" in phases and "tool" in phases and "report" in phases

    def test_bad_final_then_good(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        adapter = FakeAdapter([
            ModelResponse(message={"role": "assistant", "content": "我先想想……"}),
            final_response(_ok_report(settings.db_path, sources[0])),
        ])
        run_job(job_id, settings=_settings(settings, max_steps=6), adapter=adapter)
        assert _job_row(settings.db_path, job_id)["status"] == "succeeded"


class TestFailurePaths:
    def test_model_not_configured(self, seeded):
        settings, sources = seeded  # env fixture 已清除模型凭据
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        run_job(job_id, settings=settings)  # 无 adapter → build_adapter
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "failed"
        assert "模型未配置" in row["error"]

    def test_no_usable_sources(self, seeded):
        settings, _ = seeded
        job_id = _create_job(settings.db_path, ["Sghost"])
        adapter = FakeAdapter([])
        run_job(job_id, settings=settings, adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "failed" and "没有可用材料" in row["error"]

    def test_unparseable_final_fails(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        adapter = FakeAdapter([
            ModelResponse(message={"role": "assistant", "content": "不是 JSON"}),
            ModelResponse(message={"role": "assistant", "content": "仍然不是 JSON"}),
        ])
        run_job(job_id, settings=_settings(settings, max_steps=5), adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "failed" and "JSON" in row["error"]

    def test_model_fatal_error(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        adapter = FakeAdapter([ModelError("HTTP 401: invalid key")])
        run_job(job_id, settings=settings, adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "failed" and "401" in row["error"]


class TestCancelAndTimeout:
    def test_cancel_stops_new_calls(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])

        def cancel_then_tool(messages):
            with db_conn(settings.db_path) as conn:
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            return tool_call_response("t2", "search_documents", {"query": "再查"})

        adapter = FakeAdapter([
            tool_call_response("t1", "search_documents", {"query": "营收"}),
            cancel_then_tool,
        ])
        run_job(job_id, settings=_settings(settings, max_steps=10), adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "cancelled"
        assert len(adapter.calls) == 2  # 取消后不再发起新调用

    def test_cancel_wins_over_transient_error(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])

        def cancel_and_fail(messages):
            with db_conn(settings.db_path) as conn:
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            raise TransientModelError("网络错误")

        adapter = FakeAdapter([cancel_and_fail])
        run_job(job_id, settings=settings, adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "cancelled"  # 取消优先于调用报错

    def test_total_timeout(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])

        def slow(messages):
            time.sleep(0.4)
            return tool_call_response("t1", "search_documents", {"query": "营收"})

        adapter = FakeAdapter([slow])
        run_job(job_id, settings=_settings(settings, total_timeout=0.2, call_timeout=5),
                adapter=adapter)
        assert _job_row(settings.db_path, job_id)["status"] == "timed_out"

    def test_steps_exhausted_forces_final(self, seeded):
        settings, sources = seeded
        job_id = _create_job(settings.db_path, [s["id"] for s in sources])
        adapter = FakeAdapter([
            tool_call_response("t1", "search_documents", {"query": "毛利率"}),
            tool_call_response("t2", "search_documents", {"query": "净利润"}),
            final_response(_ok_report(settings.db_path, sources[0])),
        ])
        run_job(job_id, settings=_settings(settings, max_steps=2), adapter=adapter)
        row = _job_row(settings.db_path, job_id)
        assert row["status"] == "succeeded" and row["tool_steps"] == 2
        # 最后一轮不再携带工具定义
        assert adapter.calls[-1]["tools"] is False


class TestStartupInterruption:
    def test_running_marked_interrupted(self, seeded):
        settings, _ = seeded
        job_id = _create_job(settings.db_path, [])
        with db_conn(settings.db_path) as conn:
            conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
        n = mark_interrupted_jobs(settings.db_path)
        assert n == 1
        assert _job_row(settings.db_path, job_id)["status"] == "interrupted"


class TestAdapterRetry:
    def test_transient_retry_then_ok(self, monkeypatch):
        adapter = OpenAICompatAdapter("https://api.example.com/v1", "sk-test", "test-model",
                                      retries=3)
        calls = {"n": 0}

        class FakeResp:
            status_code = 200
            text = "{}"
            def json(self):
                return {"choices": [{"message": {"role": "assistant", "content": "hi"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2}}

        def flaky_post(url, **kw):
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.ConnectTimeout("网络抖动")
            return FakeResp()

        monkeypatch.setattr("app.model.adapter.httpx.post", flaky_post)
        resp = adapter.chat([{"role": "user", "content": "hi"}], None, timeout=5)
        assert resp.message["content"] == "hi" and calls["n"] == 3

    def test_auth_error_no_retry(self, monkeypatch):
        adapter = OpenAICompatAdapter("https://api.example.com/v1", "sk-bad", "m", retries=3)
        calls = {"n": 0}

        class FakeResp:
            status_code = 401
            text = "invalid api key"

        def post(url, **kw):
            calls["n"] += 1
            return FakeResp()

        monkeypatch.setattr("app.model.adapter.httpx.post", post)
        with pytest.raises(ModelError) as e:
            adapter.chat([{"role": "user", "content": "hi"}], None, timeout=5)
        assert "401" in str(e.value) and calls["n"] == 1  # 参数类错误不重试

    def test_not_configured(self, env):
        with pytest.raises(ModelNotConfigured):
            OpenAICompatAdapter("", "", "")
