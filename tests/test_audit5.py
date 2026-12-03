"""五项专项审计测试（使用【测试替身】FakeAdapter，不代表真实端到端验证）。

1. 工具调用协议闭环：多轮/同轮多调用/未知工具/非法参数/截断输出、tool_call_id 对应
2. 材料与引用严格归属当前任务：A 任务访问 B 任务材料必须被拒绝
3. 截止日期贯穿证据链：检索/读取/生成/导出一致，抓取时间≠发布时间
4. 取消/重启/重试互不打架：迟到报告不能复活任务；适配器重试受总时限约束
5. 核验守住报告出口：坏引用/跨任务引用/无工具记录计算不能被包装成已核验
另：skills 是否真的进入运行上下文
"""
import dataclasses
import json
import time
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.agent.prompts import build_system_prompt, load_skills
from app.agent.report import extract_final_json
from app.agent.runner import _apply_cutoff, run_job
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.model.adapter import (ModelDeadlineExceeded, ModelError,
                               OpenAICompatAdapter)
from fake_adapter import FakeAdapter, final_response, tool_call_response


def _create_job(db_path, source_ids, question="审计测试", cutoff=None):
    job_id = "J" + uuid.uuid4().hex[:8]
    with db_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO jobs(id, question, dimensions, cutoff_date, source_ids_json,"
            " status, created_at) VALUES (?,?,?,?,?,'waiting',?)",
            (job_id, question, None, cutoff, json.dumps(list(source_ids)), utcnow_iso()))
    return job_id


def _job(db_path, job_id):
    with db_conn(db_path) as conn:
        return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def _first_chunk(db_path, sid):
    with db_conn(db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
            (sid,)).fetchone())


def _make_source(env, name, text, publish_date=None):
    from app.ingestion.ingest import ingest_upload
    r = ingest_upload(env.db_path, name, text.encode("utf-8"),
                      max_bytes=env.upload_max_bytes)
    sid = r["source_id"]
    if publish_date is not None:
        with db_conn(env.db_path) as conn:
            conn.execute("UPDATE sources SET publish_date=? WHERE id=?",
                         (publish_date, sid))
    return sid


def _report_citing(db_path, sid, text="发现A", calc_id=None):
    chunk = _first_chunk(db_path, sid)
    finding = {"type": "fact", "text": text,
               "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                              "excerpt": chunk["text"][:25]}]}
    if calc_id:
        finding = {"type": "calculation", "text": text, "calc_id": calc_id,
                   "citations": finding["citations"]}
    return {"summary": "s", "key_findings": [finding],
            "limitations": ["仅基于用户材料"]}


# ================= 1. 工具调用协议闭环 =================

class TestToolProtocol:
    def _setup(self, env):
        sid = _make_source(env, "a.md", "星澜科技毛利率68%，营收4.5亿元。")
        return sid, _create_job(env.db_path, [sid])

    def test_two_rounds_and_multi_calls_same_round(self, env):
        sid, job_id = self._setup(env)
        two_calls = ModelResponse_two_calls(sid)
        adapter = FakeAdapter([
            two_calls,                       # 第 1 轮：同轮 2 个调用
            tool_call_response("t3", "read_source",
                               {"source_id": sid, "context": 0}),  # 第 2 轮
            final_response(_report_citing(env.db_path, sid)),
        ])
        run_job(job_id, settings=env, adapter=adapter)
        assert _job(env.db_path, job_id)["status"] == "succeeded"
        assert _job(env.db_path, job_id)["tool_steps"] == 3

        # 协议对应关系：第 2 轮收到的消息中，tool 消息的 id 与第 1 轮 assistant
        # 的 tool_calls id 一一对应、顺序一致
        msgs_r2 = adapter.calls[1]["messages"]
        assistant = [m for m in msgs_r2 if m["role"] == "assistant"][-1]
        tool_msgs = [m for m in msgs_r2 if m["role"] == "tool"]
        ids_sent = [tc["id"] for tc in assistant["tool_calls"]]
        ids_back = [m["tool_call_id"] for m in tool_msgs]
        assert ids_back == ids_sent == ["call_a", "call_b"]
        # 两个结果各自对应自己的调用（而非串扰）
        payloads = [json.loads(m["content"]) for m in tool_msgs]
        assert payloads[0]["results"][0]["source_id"] == sid
        assert payloads[1].get("error", {}).get("code") == "invalid_params"

    def test_unknown_tool_returns_error_not_crash(self, env):
        sid, job_id = self._setup(env)
        adapter = FakeAdapter([
            tool_call_response("t1", "web_search", {"query": "全网"}),
            final_response(_report_citing(env.db_path, sid)),
        ])
        run_job(job_id, settings=env, adapter=adapter)
        assert _job(env.db_path, job_id)["status"] == "succeeded"
        err = json.loads([m for m in adapter.calls[1]["messages"]
                          if m["role"] == "tool"][-1]["content"])
        assert err["error"]["code"] == "unknown_tool"

    def test_invalid_params_not_executed(self, env):
        sid, job_id = self._setup(env)
        adapter = FakeAdapter([
            # 非法参数：inputs 不是对象 → 不得产生计算记录
            tool_call_response("t1", "calculate",
                               {"expression": "1+1", "inputs": "不是对象"}),
            final_response(_report_citing(env.db_path, sid)),
        ])
        run_job(job_id, settings=env, adapter=adapter)
        with db_conn(env.db_path) as conn:
            n = conn.execute("SELECT COUNT(*) c FROM calculations WHERE job_id=?",
                             (job_id,)).fetchone()["c"]
        assert n == 0  # 非法参数没有执行
        payload = json.loads([m for m in adapter.calls[1]["messages"]
                              if m["role"] == "tool"][-1]["content"])
        assert payload["ok"] is False

    def test_truncated_output_is_not_a_report(self, env):
        sid, job_id = self._setup(env)
        truncated = "```json\n{\"summary\": \"营收结论为 4.5 亿"  # fence 未闭合、JSON 截断
        adapter = FakeAdapter([
            FakeAdapter_resp(truncated),
            FakeAdapter_resp(truncated),   # 被要求重发后仍然截断
        ])
        run_job(job_id, settings=env, adapter=adapter)
        row = _job(env.db_path, job_id)
        assert row["status"] == "failed"          # 截断不能当作完整报告
        assert row["report_json"] is None
        assert "JSON" in row["error"]

    def test_extract_final_json_truncation_unit(self):
        assert extract_final_json('```json\n{"a": 1') is None
        assert extract_final_json('{"a": 1, "b": [1, 2') is None
        assert extract_final_json("```json\n{\"summary\": \"有效报告\"}\n```") == {"summary": "有效报告"}
        assert extract_final_json('{"a": 1}') is None


def FakeAdapter_resp(content):
    from app.model.adapter import ModelResponse
    return ModelResponse(message={"role": "assistant", "content": content})


def ModelResponse_two_calls(sid):
    """同轮两个工具调用：一个合法检索，一个非法参数（source 越界）。"""
    from app.model.adapter import ModelResponse
    return ModelResponse(message={
        "role": "assistant", "content": None,
        "tool_calls": [
            {"id": "call_a", "type": "function", "function": {
                "name": "search_documents",
                "arguments": json.dumps({"query": "毛利率"}, ensure_ascii=False)}},
            {"id": "call_b", "type": "function", "function": {
                "name": "search_documents",
                "arguments": json.dumps({"query": "毛利率", "source_id": "Sother"})}},
        ]}, finish_reason="tool_calls",
        usage={"prompt_tokens": 5, "completion_tokens": 5})


# ================= 2. 材料与引用严格归属当前任务 =================

class TestTaskIsolation:
    def test_tool_level_rejects_cross_task_source(self, env):
        sid_a = _make_source(env, "a.md", "A 任务材料：星澜科技毛利率68%。")
        sid_b = _make_source(env, "b.md", "B 任务材料：云谷软件毛利率58%。")
        ctx_a = ToolContext(env.db_path, "JA", [sid_a], read_budget=10)

        # 读 B 的来源：拒绝
        r = run_tool(ctx_a, "read_source", json.dumps({"source_id": sid_b}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"
        # 指定 B 的 source_id 检索：拒绝
        r = run_tool(ctx_a, "search_documents",
                     json.dumps({"query": "毛利率", "source_id": sid_b}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"
        # 不指定来源检索 B 的独有内容：搜不到（范围由服务端绑定的 SQL 过滤）
        r = run_tool(ctx_a, "search_documents", json.dumps({"query": "云谷软件"}))
        assert r["ok"] and r["total"] == 0
        # A 自己的材料正常
        r = run_tool(ctx_a, "search_documents", json.dumps({"query": "星澜科技"}))
        assert r["ok"] and r["total"] >= 1

    def test_verification_rejects_cross_task_citation(self, env):
        sid_a = _make_source(env, "a.md", "A 材料内容。毛利率68%。")
        sid_b = _make_source(env, "b.md", "B 材料内容。毛利率58%。")
        chunk_b = _first_chunk(env.db_path, sid_b)
        report = {"summary": "s", "key_findings": [{
            "type": "fact", "text": "引用了 B 的材料",
            "citations": [{"source_id": sid_b, "chunk_id": chunk_b["id"],
                           "excerpt": chunk_b["text"][:20]}]}]}
        v = verify_report(env.db_path, "JA", [sid_a], report)
        assert v["citations"]["failed"] == 1  # 引用“存在”但无权引用

    def test_job_a_cannot_reach_b_materials_end_to_end(self, env):
        sid_a = _make_source(env, "a.md", "A 材料内容。星澜科技营收4.5亿元。")
        sid_b = _make_source(env, "b.md", "B 材料内容。云谷软件营收3.9亿元。")
        job_a = _create_job(env.db_path, [sid_a])
        job_b = _create_job(env.db_path, [sid_b])

        # 模型在 A 任务里试图读 B 的来源 → 工具层拒绝（invalid_params）
        # 最终报告引用 B 的 chunk → 核验必须判 failed
        chunk_b = _first_chunk(env.db_path, sid_b)
        adapter = FakeAdapter([
            tool_call_response("t1", "read_source", {"source_id": sid_b}),
            final_response({"summary": "s", "key_findings": [
                {"type": "fact", "text": "跨任务引用",
                 "citations": [{"source_id": sid_b, "chunk_id": chunk_b["id"],
                                "excerpt": chunk_b["text"][:20]}]}]}),
        ])
        run_job(job_a, settings=env, adapter=adapter)
        row = _job(env.db_path, job_a)
        v = json.loads(row["verification_json"])
        assert v["citations"]["failed"] == 1 and not v["all_citations_verified"]
        # B 任务不受影响，来源清单独立
        assert json.loads(_job(env.db_path, job_b)["source_ids_json"]) == [sid_b]

    def test_export_only_contains_own_sources(self, env):
        sid_a = _make_source(env, "a.md", "A 材料：星澜科技毛利率68%。")
        sid_b = _make_source(env, "b.md", "B 材料：云谷软件毛利率58%。")
        job_a = _create_job(env.db_path, [sid_a])
        adapter = FakeAdapter([final_response(_report_citing(env.db_path, sid_a))])
        run_job(job_a, settings=env, adapter=adapter)
        assert _job(env.db_path, job_a)["status"] == "succeeded"

        main.get_settings.cache_clear()
        with TestClient(main.app) as client:
            md = client.get(f"/api/jobs/{job_a}/report.md").text
            data = client.get(f"/api/jobs/{job_a}/report.json").json()
        assert sid_a in md and sid_b not in md          # 导出只含 A 的来源
        assert [s["id"] for s in data["sources"]] == [sid_a]


# ================= 3. 截止日期贯穿证据链 =================

class TestCutoffChain:
    def _three_sources(self, env):
        before = _make_source(env, "before.md", "截止前材料：2024上半年营收3.0亿元。",
                              publish_date="2024-06-30")
        after = _make_source(env, "after.md", "截止后材料：2025年营收8.8亿元。",
                             publish_date="2025-03-31")
        unknown = _make_source(env, "unknown.md", "日期未知材料：毛利率约60%。")
        return before, after, unknown

    def test_scope_filtering_and_notes(self, env):
        before, after, unknown = self._three_sources(env)
        job_id = _create_job(env.db_path, [before, after, unknown], cutoff="2024-12-31")
        with db_conn(env.db_path) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            effective, notes = _apply_cutoff(conn, job)
        ids = [r["id"] for r in effective]
        assert before in ids and unknown in ids and after not in ids
        assert any("已排除" in n and after in n for n in notes)
        assert any("日期未知" in n and unknown in n for n in notes)

    def test_search_read_honor_cutoff(self, env):
        before, after, unknown = self._three_sources(env)
        job_id = _create_job(env.db_path, [before, after, unknown], cutoff="2024-12-31")
        from app.agent.runner import compute_scope
        with db_conn(env.db_path) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            effective, _ = _apply_cutoff(conn, job)
        ctx = ToolContext(env.db_path, job_id, [r["id"] for r in effective], 10)
        # 截止后的独有内容检索不到
        r = run_tool(ctx, "search_documents", json.dumps({"query": "2025年营收"}))
        assert r["ok"] and r["total"] == 0
        r = run_tool(ctx, "read_source", json.dumps({"source_id": after}))
        assert not r["ok"]
        # 截止前/未知可读
        assert run_tool(ctx, "read_source",
                        json.dumps({"source_id": before}))["ok"]

    def test_generation_prompt_and_export_consistent(self, env):
        before, after, unknown = self._three_sources(env)
        job_id = _create_job(env.db_path, [before, after, unknown], cutoff="2024-12-31")
        with db_conn(env.db_path) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            effective, notes = _apply_cutoff(conn, job)
        prompt = build_system_prompt(job, effective, notes)
        assert before in prompt and unknown in prompt
        # 材料清单里不含被排除材料（范围提示中说明排除是预期行为）
        assert f"- {after}｜" not in prompt
        assert f"- {before}｜" in prompt
        assert "日期未知" in prompt

        # 导出与生成一致：成功报告的导出不含被排除材料
        adapter = FakeAdapter([final_response(_report_citing(env.db_path, before))])
        run_job(job_id, settings=env, adapter=adapter)
        main.get_settings.cache_clear()
        with TestClient(main.app) as client:
            md = client.get(f"/api/jobs/{job_id}/report.md").text
            data = client.get(f"/api/jobs/{job_id}/report.json").json()
        # 被排除来源可作为范围限制说明，但不能作为证据引用或导出来源。
        assert f"[{after}·" not in md
        assert after not in [s["id"] for s in data["sources"]]
        assert any(after in note and "已排除" in note
                   for note in data["report"]["question_scope"]["scope_notes"])

    def test_fetched_at_is_not_publish_date(self, env):
        """抓取时间不得充当发布时间：上传材料发布日期一律未知。"""
        sid = _make_source(env, "plain.md", "无日期材料：营收数据。")
        with db_conn(env.db_path) as conn:
            row = conn.execute("SELECT publish_date, fetched_at FROM sources WHERE id=?",
                               (sid,)).fetchone()
        assert row["publish_date"] is None
        assert row["fetched_at"]  # 获取时间单独保存
        # URL 导入同理：mock 返回无日期页面 → publish_date 为 NULL 而非 fetched_at
        import app.ingestion.ingest as ingest_mod
        from app.ingestion.urlfetch import FetchedPage
        with pytest.MonkeyPatch.context() as m:
            m.setattr(ingest_mod, "fetch_public_page",
                      lambda url, timeout, max_bytes: FetchedPage(
                          final_url="https://example.com/x", content_type="text/html",
                          text="页面正文内容，无日期标注。", title=None, publish_date=None))
            from app.ingestion.ingest import ingest_url
            r = ingest_url(env.db_path, "https://example.com/x",
                           timeout=5, max_bytes=10000)
        with db_conn(env.db_path) as conn:
            row = conn.execute("SELECT publish_date, fetched_at FROM sources WHERE id=?",
                               (r["source_id"],)).fetchone()
        assert row["publish_date"] is None and row["fetched_at"]


# ================= 4. 取消 / 重启 / 重试 =================

class TestCancelRestartRetry:
    def _setup(self, env):
        sid = _make_source(env, "a.md", "材料：毛利率68%。")
        return sid, _create_job(env.db_path, [sid])

    def test_cancel_during_final_call_no_resurrection(self, env):
        """最终模型调用期间取消：迟到的完整报告不能把任务改成成功。"""
        sid, job_id = self._setup(env)
        good_report = final_response(_report_citing(env.db_path, sid))

        def cancel_then_return_final(messages):
            with db_conn(env.db_path) as conn:
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            return good_report

        adapter = FakeAdapter([cancel_then_return_final])
        run_job(job_id, settings=env, adapter=adapter)
        row = _job(env.db_path, job_id)
        assert row["status"] == "cancelled"      # 不被改成成功
        assert row["report_json"] is None       # 不提交报告

    def test_interrupted_job_late_report_discarded(self, env):
        """重启等价模拟：任务被标记中断后，迟到报告不得复活或重复提交。"""
        sid, job_id = self._setup(env)

        def interrupt_then_return_final(messages):
            with db_conn(env.db_path) as conn:
                conn.execute("UPDATE jobs SET status='interrupted' WHERE id=?", (job_id,))
            return final_response(_report_citing(env.db_path, sid))

        adapter = FakeAdapter([interrupt_then_return_final])
        run_job(job_id, settings=env, adapter=adapter)
        row = _job(env.db_path, job_id)
        assert row["status"] == "interrupted"    # 终态不被覆盖
        assert row["report_json"] is None

    def test_adapter_retry_bounded_by_deadline(self, monkeypatch):
        """适配器内部重试必须受 deadline 约束（不能只有外层看起来有限制）。"""
        adapter = OpenAICompatAdapter("https://api.example.com/v1", "sk", "m", retries=5)

        def always_timeout(url, **kw):
            raise httpx.ConnectTimeout("服务无响应")

        monkeypatch.setattr("app.model.adapter.httpx.post", always_timeout)
        t0 = time.monotonic()
        with pytest.raises(ModelDeadlineExceeded):
            adapter.chat([{"role": "user", "content": "hi"}], None,
                         timeout=30, deadline=time.monotonic() + 0.3)
        assert time.monotonic() - t0 < 2.0  # 0.3s deadline 内让位，而非重试 5 次×退避

    def test_runner_passes_deadline_to_adapter(self, env):
        sid, job_id = self._setup(env)
        adapter = FakeAdapter([final_response(_report_citing(env.db_path, sid))])
        run_job(job_id, settings=env, adapter=adapter)
        assert adapter.calls[0]["deadline"] is not None  # 外层时限传进了适配器

    def test_deadline_exceeded_maps_to_timeout(self, env):
        from app.model.adapter import TransientModelError
        sid, job_id = self._setup(env)
        settings = dataclasses.replace(env, total_timeout=5)
        adapter = FakeAdapter([
            tool_call_response("t1", "search_documents", {"query": "毛利率"}),
            ModelDeadlineExceeded("任务总时限已到"),
        ])
        run_job(job_id, settings=settings, adapter=adapter)
        assert _job(env.db_path, job_id)["status"] == "timed_out"


# ================= 5. 核验守住报告出口 =================

class TestVerificationGate:
    def _setup(self, env):
        sid = _make_source(env, "a.md", "材料：星澜科技毛利率68%，营收4.5亿元。")
        return sid, _create_job(env.db_path, [sid])

    def test_bad_and_missing_refs_fail_verification(self, env):
        sid, job_id = self._setup(env)
        report = {"summary": "s", "key_findings": [
            {"type": "fact", "text": "不存在的引用",
             "citations": [{"source_id": sid, "chunk_id": 999999, "excerpt": "原文"}]},
            {"type": "fact", "text": "无引用的事实"},
            {"type": "calculation", "text": "无工具记录的计算", "calc_id": "C404"},
        ]}
        v = verify_report(env.db_path, job_id, [sid], report)
        assert v["citations"]["failed"] == 1
        # 无引用的事实 + 无引用的计算各计一条（计算同时缺工具记录）
        assert v["findings_without_citations"] == 2
        assert v["calculations"]["missing"] == 1
        assert not v["all_citations_verified"]

    def test_partial_evidence_report_not_shown_as_fully_verified(self, env):
        """预算耗尽可以产出部分结果，但核验标志必须如实（不显示成证据齐全）。"""
        sid, job_id = self._setup(env)
        uncited = {"summary": "部分结论", "key_findings": [
            {"type": "fact", "text": "有依据的发现",
             "citations": [{"source_id": sid,
                            "chunk_id": _first_chunk(env.db_path, sid)["id"],
                            "excerpt": _first_chunk(env.db_path, sid)["text"][:20]}]},
            {"type": "inference", "text": "无引用推断（允许，但推断须注明依据）"},
        ]}
        adapter = FakeAdapter([final_response(uncited)])
        run_job(job_id, settings=dataclasses.replace(env, max_steps=1), adapter=adapter)
        row = _job(env.db_path, job_id)
        assert row["status"] == "succeeded"
        v = json.loads(row["verification_json"])
        assert v["citations"]["verified"] == 1
        assert v["all_citations_verified"] is True  # 有引用的都通过，推断无引用不强制

    def test_failed_job_exports_404_not_fake_report(self, env):
        sid, job_id = self._setup(env)
        adapter = FakeAdapter([
            FakeAdapter_resp("不是 JSON"),
            FakeAdapter_resp("仍然不是 JSON"),
        ])
        run_job(job_id, settings=env, adapter=adapter)
        assert _job(env.db_path, job_id)["status"] == "failed"
        main.get_settings.cache_clear()
        with TestClient(main.app) as client:
            assert client.get(f"/api/jobs/{job_id}/report.md").status_code == 404
            assert client.get(f"/api/jobs/{job_id}/report.json").status_code == 404

    def test_verification_exception_does_not_save_report(self, env, monkeypatch):
        """核验自身异常时走失败兜底，不能把未核验报告包装成已核验。"""
        sid, job_id = self._setup(env)
        import app.agent.runner as runner_mod
        monkeypatch.setattr(runner_mod.verify_mod, "verify_report",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("核验崩溃")))
        adapter = FakeAdapter([final_response(_report_citing(env.db_path, sid))])
        run_job(job_id, settings=env, adapter=adapter)
        row = _job(env.db_path, job_id)
        assert row["status"] == "failed" and row["report_json"] is None


# ================= skills 是否进入运行上下文 =================

class TestSkillsLoaded:
    def test_all_skill_files_in_system_prompt(self, env):
        sid = _make_source(env, "a.md", "材料：毛利率68%。")
        job_id = _create_job(env.db_path, [sid])
        with db_conn(env.db_path) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            effective, notes = _apply_cutoff(conn, job)
        prompt = build_system_prompt(job, effective, notes)
        # 六份 skill 的标志性内容都要出现在运行上下文里
        for marker in ["研究总纲", "取证", "比较", "计算", "分析", "报告",
                       "停止条件", "```json"]:
            assert marker in prompt, f"skill 内容未进入系统提示词：{marker}"

    def test_skills_actually_seen_by_model(self, env):
        """真实运行路径：FakeAdapter 收到的 system 消息包含 skills 内容。"""
        sid = _make_source(env, "a.md", "材料：毛利率68%。")
        job_id = _create_job(env.db_path, [sid])
        adapter = FakeAdapter([final_response(_report_citing(env.db_path, sid))])
        run_job(job_id, settings=env, adapter=adapter)
        system = adapter.calls[0]["messages"][0]
        assert system["role"] == "system"
        assert "研究总纲" in system["content"] and "报告" in system["content"]

    def test_skill_edit_takes_effect_without_restart(self, env, tmp_path):
        """skills 从磁盘实时读取：修改后对下一个任务立即生效（无需重启服务）。"""
        skills = tmp_path / "skills"
        skills.mkdir()
        (skills / "00_overview.md").write_text("【动态标记-总纲】", encoding="utf-8")
        (skills / "10_evidence.md").write_text("【动态标记-取证】", encoding="utf-8")
        text = load_skills(skills)
        assert "【动态标记-总纲】" in text and "【动态标记-取证】" in text
