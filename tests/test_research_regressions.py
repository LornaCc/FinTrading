"""研究证据与定位回归：测试替身只验证工程守卫，不代表真实模型研究质量。"""
import json

import pytest

from app.agent.report import (build_export_json, extract_final_json,
                              normalize_report, report_to_markdown)
from app.agent.runner import run_job
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, init_db, utcnow_iso
from app.ingestion.chunker import MAX_CHUNK_CHARS, build_chunks, split_paragraphs
from app.ingestion.html import extract_publish_date
from app.ingestion.ingest import _store_source, ingest_upload
from app.ingestion.pdfs import _page_to_paragraphs
from fake_adapter import FakeAdapter, final_response


@pytest.fixture
def evidence(tmp_path):
    path = tmp_path / "evidence.db"
    init_db(path)
    sid = ingest_upload(path, "evidence.md", "营收为4.5亿元。".encode(),
                        max_bytes=10000)["source_id"]
    with db_conn(path) as conn:
        chunk = dict(conn.execute("SELECT * FROM chunks WHERE source_id=?",
                                  (sid,)).fetchone())
    return path, sid, chunk


@pytest.mark.parametrize("content", ['{}', '{"unrelated": 1}',
                                      '{"summary": " ", "key_findings": []}'])
def test_unrelated_json_is_not_a_final_report(content):
    assert extract_final_json(content) is None


def test_insufficient_materials_is_a_valid_report_without_verified_evidence(evidence):
    path, sid, _ = evidence
    raw = {"summary": "材料不足以判断。", "missing": ["缺少另一对象的数据"]}
    report = normalize_report(extract_final_json(json.dumps(raw)), "比较问题")
    checks = verify_report(path, "J1", [sid], report)
    assert checks["has_evidence"] is False
    assert checks["all_citations_verified"] is False
    assert checks["all_checks_passed"] is False


def test_empty_model_report_does_not_succeed(env):
    sid = ingest_upload(env.db_path, "evidence.md", "材料内容足以正常读取。".encode(),
                        max_bytes=10000)["source_id"]
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at)"
                     " VALUES ('Jempty','研究测试问题',?,'waiting',?)",
                     (json.dumps([sid]), utcnow_iso()))
    run_job("Jempty", env, FakeAdapter([final_response({}), final_response({})]))
    with db_conn(env.db_path) as conn:
        row = conn.execute("SELECT status,report_json FROM jobs WHERE id='Jempty'").fetchone()
    assert row["status"] == "failed"
    assert row["report_json"] is None


@pytest.mark.parametrize("broken", [None, "无效引用", {"excerpt": "营收"},
                                    {"source_id": [], "chunk_id": 1, "excerpt": 123}])
def test_malformed_citations_are_retained_and_fail_verification(evidence, broken):
    path, sid, _ = evidence
    report = normalize_report({"summary": "结论", "key_findings": [
        {"type": "inference", "text": "推断", "citations": [broken]}]}, "问题")
    assert len(report["key_findings"][0]["citations"]) == 1
    checks = verify_report(path, "J1", [sid], report)
    assert checks["citations"]["failed"] == 1
    assert checks["all_checks_passed"] is False


@pytest.mark.parametrize("page", ["abc", True, 0, 1.5, 3])
def test_invalid_or_mismatched_page_fails_without_crashing(evidence, page):
    path, sid, chunk = evidence
    with db_conn(path) as conn:
        conn.execute("UPDATE chunks SET page=2 WHERE id=?", (chunk["id"],))
    citation = {"source_id": sid, "chunk_id": chunk["id"],
                "page": page, "excerpt": chunk["text"]}
    report = normalize_report({"summary": "结论", "key_findings": [
        {"type": "fact", "text": "营收", "citations": [citation]}]}, "问题")
    checks = verify_report(path, "J1", [sid], report)
    assert checks["citations"]["failed"] == 1
    assert checks["all_checks_passed"] is False
    # 直接调用核验也须容忍非法模型页码，不依赖规范化先修正。
    checks = verify_report(path, "J1", [sid], {"key_findings": [
        {"type": "fact", "citations": [citation]}]})
    assert checks["citations"]["failed"] == 1


def test_missing_calculation_record_fails_overall_checks(evidence):
    path, sid, chunk = evidence
    report = normalize_report({"summary": "计算", "key_findings": [
        {"type": "calculation", "text": "计算结果", "calc_id": "Cmissing",
         "citations": [{"source_id": sid, "chunk_id": chunk["id"],
                        "excerpt": chunk["text"]}]}]}, "问题")
    checks = verify_report(path, "J1", [sid], report)
    assert checks["all_citations_verified"] is True
    assert checks["has_evidence"] is True
    assert checks["calculations"]["missing"] == 1
    assert checks["all_checks_passed"] is False


def test_pdf_pages_remain_readable_and_correctly_located(evidence):
    path, _, _ = evidence
    paras = (_page_to_paragraphs(1, "第一页营收为4.5亿元。")
             + _page_to_paragraphs(2, "第二页营收为8.8亿元。"))
    chunks = build_chunks(paras)
    assert [chunk.page for chunk in chunks] == [1, 2]
    with db_conn(path) as conn:
        _store_source(conn, source_id="Spdf", kind="upload", name="两页.pdf", url=None,
                      publish_date=None, content_hash="pdf-hash", status="ready",
                      error=None, size_bytes=100, paragraphs=paras)
    result = run_tool(ToolContext(path, "Jpdf", ["Spdf"], 10), "read_source",
                      json.dumps({"source_id": "Spdf", "page": 2, "context": 0}))
    assert result["ok"] is True
    assert result["chunks"][0]["page"] == 2
    assert "第二页" in result["chunks"][0]["text"]


@pytest.mark.parametrize("text", ["甲" * 3000, "营收增长百分之十。" * 200,
                                  "Revenue rose. Profit fell. " * 100])
def test_long_paragraph_chunks_obey_limit_and_exact_offsets(text):
    source = " \n" + text + "  "
    chunks = build_chunks(split_paragraphs(source))
    assert len(chunks) > 1
    assert all(0 < len(chunk.text) <= MAX_CHUNK_CHARS for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == text.strip()
    assert all(source[chunk.char_start:chunk.char_end] == chunk.text for chunk in chunks)
    assert all(a.char_end == b.char_start for a, b in zip(chunks, chunks[1:]))


def test_modified_dates_never_substitute_for_publication():
    html = '<meta property="article:modified_time" content="2025-03-01">'
    assert extract_publish_date(html, "2025-03-01") is None
    assert extract_publish_date('', 'Wed, 14 Oct 2026 12:00:00 GMT') is None
    # 无论 metadata 的属性顺序如何，明确发布日期优先于更新日期。
    html += '<meta content="2024-06-30T12:00:00Z" property="article:published_time">'
    assert extract_publish_date(html) == "2024-06-30"
    assert extract_publish_date('<meta name="date" content="2024-02-31">') is None


def test_exports_include_cost_and_do_not_claim_zero_citations_passed(evidence):
    path, sid, _ = evidence
    report = normalize_report({"summary": "材料不足。"}, "问题")
    checks = verify_report(path, "J1", [sid], report)
    job = {"id": "J1", "question": "问题", "dimensions": None, "cutoff_date": None,
           "status": "succeeded", "created_at": "t", "finished_at": "t",
           "tool_steps": 0, "model_name": "test", "prompt_tokens": 100,
           "completion_tokens": 10, "prompt_cache_hit_tokens": 60,
           "prompt_cache_miss_tokens": 40, "model_calls": 1,
           "estimated_cost": None, "cost_currency": "CNY", "cost_note": "未配置价格",
           "price_snapshot_json": '{"model": "test", "currency": "CNY"}'}
    exported = build_export_json(job, report, checks, [], [])
    assert exported["job"]["usage"]["prompt_cache_hit_tokens"] == 60
    assert exported["job"]["estimated_cost"] is None
    assert exported["job"]["price_snapshot"]["currency"] == "CNY"
    md = report_to_markdown(report, job, [], checks)
    assert "没有可核验引用" in md and "0/0 通过" not in md
    assert "无法估算（未配置价格）" in md
    job["estimated_cost"] = 0.25
    assert "费用估算：0.25 CNY" in report_to_markdown(report, job, [], checks)
