"""引用与计算核验测试。"""
import json

from app.agent.report import (extract_final_json, normalize_report,
                              report_to_markdown)
from app.agent.verify import verify_report
from app.db import db_conn


def _first_chunk(db_path, source_id):
    with db_conn(db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
            (source_id,)).fetchone())


class TestExtractJson:
    def test_fence(self):
        content = "分析如下：\n```json\n{\"summary\": \"x\", \"key_findings\": []}\n```\n完"
        assert extract_final_json(content)["summary"] == "x"

    def test_plain_json(self):
        assert extract_final_json('{"summary": "y"}')["summary"] == "y"

    def test_invalid(self):
        assert extract_final_json("这不是 JSON") is None
        assert extract_final_json("") is None

    def test_last_fence_wins(self):
        content = '```json\n{"summary": "a"}\n```\n中间文本\n```json\n{"summary": "b"}\n```'
        assert extract_final_json(content)["summary"] == "b"


class TestNormalize:
    def test_defaults_and_confidence_drop(self):
        r = normalize_report(
            {"summary": "s", "confidence": "87%", "key_findings": [
                {"type": "fact", "text": "t",
                 "citations": [{"source_id": "S1", "chunk_id": 1, "excerpt": "e"}]},
                {"type": "weird", "text": "t2"},
            ]}, question="q")
        assert r["key_findings"][0]["type"] == "fact"
        assert r["key_findings"][1]["type"] == "inference"  # 未知类型回落
        assert any("自报" in l for l in r["limitations"])

    def test_chunk_id_string_coerced(self):
        r = normalize_report({"summary": "s", "key_findings": [
            {"type": "fact", "text": "t",
             "citations": [{"source_id": "S1", "chunk_id": "12", "excerpt": "e"}]}]},
            question="q")
        assert r["key_findings"][0]["citations"][0]["chunk_id"] == 12


class TestVerify:
    def test_verified_partial_failed(self, seeded):
        settings, sources = seeded
        sid = sources[0]["id"]
        chunk = _first_chunk(settings.db_path, sid)
        # 造一个带页码的块（模拟 PDF），用于页码不符检查
        with db_conn(settings.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO chunks(source_id, seq, page, para_start, para_end,"
                " char_start, char_end, text) VALUES (?,99,5,1,1,0,10,?)",
                (sid, "第5页的PDF内容：营业收入四点五亿元。"))
            paged_chunk_id = cur.lastrowid
        excerpt_ok = chunk["text"][:20]
        # 构造近似摘录：插入错字
        excerpt_partial = excerpt_ok[:10] + "错" + excerpt_ok[11:]
        report = normalize_report({
            "summary": "s",
            "key_findings": [
                {"type": "fact", "text": "好引用",
                 "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                                "page": chunk["page"], "excerpt": excerpt_ok}]},
                {"type": "fact", "text": "近似引用",
                 "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                                "excerpt": excerpt_partial}]},
                {"type": "fact", "text": "坏引用-不存在块",
                 "citations": [{"source_id": sid, "chunk_id": 999999,
                                "excerpt": excerpt_ok}]},
                {"type": "fact", "text": "坏引用-范围外来源",
                 "citations": [{"source_id": "S_OUT", "chunk_id": 1,
                                "excerpt": excerpt_ok}]},
            ],
            "conflicts": [{
                "topic": "页码", "description": "d",
                "citations": [{"source_id": sid, "chunk_id": paged_chunk_id,
                               "page": 99, "excerpt": "第5页的PDF内容：营业收入四点五亿元。"}]}],
        }, question="q")

        v = verify_report(settings.db_path, "J1", [s["id"] for s in sources], report)
        assert v["citations"]["total"] == 5
        assert v["citations"]["verified"] == 1
        assert v["citations"]["partial"] == 1
        assert v["citations"]["failed"] == 3
        assert not v["all_citations_verified"]

    def test_calculation_verification(self, seeded):
        settings, sources = seeded
        sid = sources[0]["id"]
        chunk = _first_chunk(settings.db_path, sid)
        with db_conn(settings.db_path) as conn:
            conn.execute(
                "INSERT INTO calculations(id, job_id, expression, inputs_json,"
                " result, unit, created_at) VALUES ('C1','J1','1+1','{}','2','','t')")
        report = normalize_report({
            "summary": "s",
            "key_findings": [
                {"type": "calculation", "text": "增长 40%", "calc_id": "C1",
                 "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                                "excerpt": chunk["text"][:20]}]},
                {"type": "calculation", "text": "无工具记录", "calc_id": "C9"},
            ]}, question="q")
        v = verify_report(settings.db_path, "J1", [s["id"] for s in sources], report)
        assert v["calculations"] == {"total": 2, "ok": 1, "missing": 1}

    def test_markdown_export(self, seeded):
        settings, sources = seeded
        sid = sources[0]["id"]
        chunk = _first_chunk(settings.db_path, sid)
        report = normalize_report({
            "summary": "两家公司营收均增长。",
            "key_findings": [{"type": "fact", "text": "星澜营收 4.5 亿元",
                              "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                                             "excerpt": chunk["text"][:20]}]}],
            "comparison": {"title": "营收对比", "table": {
                "headers": ["维度", "星澜", "云谷"], "rows": [["2024 营收", "4.5 亿元", "3.9 亿元"]]},
                "notes": ["口径：公司自述"]},
            "missing": ["无同行业毛利率第三方数据"],
            "limitations": ["仅基于用户提供材料"],
        }, question="比较两家公司")
        v = verify_report(settings.db_path, "J1", [sid], report)
        md = report_to_markdown(report, {"status": "succeeded", "id": "J1",
                                         "cutoff_date": None}, sources, v)
        assert "# 研究报告" in md and "星澜营收" in md
        assert "| 维度 | 星澜 | 云谷 |" in md
        assert "不构成对分析结论真实性的保证" in md
