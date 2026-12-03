from decimal import Decimal
"""工具参数校验与错误类型测试（含读取预算）。"""
import json

import pytest

from app.agent.tools import ToolContext, run_tool, summarize_tool_result
from app.db import db_conn


@pytest.fixture
def ctx(seeded):
    settings, sources = seeded
    return ToolContext(settings.db_path, "Jtest", [s["id"] for s in sources],
                       read_budget=1), settings, sources


class TestSearchDocuments:
    def test_ok(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "search_documents", json.dumps({"query": "毛利率"}))
        assert r["ok"] and r["total"] >= 1
        first = r["results"][0]
        assert first["source_id"] in c.source_ids
        assert isinstance(first["chunk_id"], int) and first["snippet"]

    def test_empty_query(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "search_documents", json.dumps({"query": "   "}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"

    def test_limit_out_of_range(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "search_documents", json.dumps({"query": "营收", "limit": 99}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"

    def test_source_out_of_scope(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "search_documents",
                     json.dumps({"query": "营收", "source_id": "Snotexist"}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"

    def test_bad_json(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "search_documents", "{not json")
        assert not r["ok"] and r["error"]["code"] == "invalid_params"

    @pytest.mark.parametrize("arguments", [42, '{"query":"营收","unexpected":true}',
                                           json.dumps({"query": "字" * 201})])
    def test_tool_contract_errors_are_structured(self, ctx, arguments):
        c, _, _ = ctx
        result = run_tool(c, "search_documents", arguments)
        assert not result["ok"] and result["error"]["code"] == "invalid_params"

    def test_unknown_tool(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "web_search", "{}")
        assert not r["ok"] and r["error"]["code"] == "unknown_tool"


class TestReadSource:
    def test_read_by_chunk_id(self, ctx):
        c, settings, sources = ctx
        with db_conn(settings.db_path) as conn:
            chunk_id = conn.execute(
                "SELECT id FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
                (sources[0]["id"],)).fetchone()["id"]
        r = run_tool(c, "read_source",
                     json.dumps({"source_id": sources[0]["id"], "chunk_id": chunk_id,
                                 "context": 0}))
        assert r["ok"] and len(r["chunks"]) == 1 and r["chunks"][0]["text"]

    def test_read_bad_chunk(self, ctx):
        c, _, sources = ctx
        r = run_tool(c, "read_source",
                     json.dumps({"source_id": sources[0]["id"], "chunk_id": 999999}))
        assert not r["ok"] and r["error"]["code"] == "invalid_params"

    def test_read_chunk_of_other_source(self, ctx):
        c, settings, sources = ctx
        with db_conn(settings.db_path) as conn:
            other = conn.execute(
                "SELECT id FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
                (sources[1]["id"],)).fetchone()["id"]
        r = run_tool(c, "read_source",
                     json.dumps({"source_id": sources[0]["id"], "chunk_id": other}))
        assert not r["ok"]

    def test_read_budget_exceeded(self, ctx):
        c, _, sources = ctx
        # 预算 1：读一次（1 块）后即达上限，第二次触发预算错误
        r1 = run_tool(c, "read_source",
                      json.dumps({"source_id": sources[0]["id"], "context": 0}))
        r2 = run_tool(c, "read_source",
                      json.dumps({"source_id": sources[0]["id"], "context": 0}))
        assert r1["ok"] and len(r1["chunks"]) == 1
        assert not r2["ok"] and r2["error"]["code"] == "read_budget_exceeded"
        # 预算错误提示模型收敛而非继续扩张
        assert "完成报告" in r2["error"]["message"]


class TestCalculateTool:
    def test_calculations_do_not_collide_across_jobs_or_contexts(self, seeded):
        settings, sources = seeded
        ids = []
        for job_id in ("Jone", "Jtwo", "Jone"):
            context = ToolContext(settings.db_path, job_id,
                                  [s["id"] for s in sources], 10)
            result = run_tool(context, "calculate", '{"expression":"1+1"}')
            assert result["ok"] and result["result"] == "2"
            ids.append(result["calc_id"])
        assert len(set(ids)) == 3
        with db_conn(settings.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM calculations").fetchone()[0] == 3

    def test_ok_and_recorded(self, ctx):
        c, settings, _ = ctx
        r = run_tool(c, "calculate", json.dumps({
            "expression": "(a - b) / b * 100",
            "inputs": {"a": {"value": 4.5, "unit": "亿元"},
                       "b": {"value": 3.2, "unit": "亿元"}}}))
        assert r["ok"] and r["calc_id"].startswith("C")
        with db_conn(settings.db_path) as conn:
            row = conn.execute("SELECT * FROM calculations WHERE id=?",
                               (r["calc_id"],)).fetchone()
        assert row is not None and row["job_id"] == "Jtest"
        assert Decimal(r["result"]) == Decimal("40.625")

    def test_error_passthrough(self, ctx):
        c, _, _ = ctx
        r = run_tool(c, "calculate", json.dumps({"expression": "1/0"}))
        assert not r["ok"] and r["error"]["code"] == "division_by_zero"

    def test_summarize(self):
        assert "错误" in summarize_tool_result({"ok": False, "error": {"code": "x", "message": "y"}})
        assert "检索命中" in summarize_tool_result({"ok": True, "total": 2, "results": []})
        assert "=" in summarize_tool_result(
            {"ok": True, "calc_id": "C1", "expression": "1+1", "formatted": "2"})
