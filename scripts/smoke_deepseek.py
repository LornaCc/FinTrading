#!/usr/bin/env python3
"""Run a bounded, real DeepSeek smoke test using only fictional demo materials.

Usage, from the project root:
    .venv/bin/python scripts/smoke_deepseek.py --output /tmp/deepseek-smoke

The project's .env / environment provides MODEL_PROVIDER, MODEL_API_BASE,
MODEL_API_KEY and MODEL_NAME. No adapter is injected: run_job builds the actual
configured HTTP adapter. This validates the uploaded-material research path,
not online discovery or model quality. The application database is never used.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.report import build_export_json, report_to_markdown
from app.agent.runner import run_job
from app.config import Settings, get_settings, reset_settings_cache
from app.db import db_conn, init_db, utcnow_iso
from app.ingestion.ingest import ingest_upload

DEFAULT_QUESTION = (
    "仅基于这三份明确虚构的示例材料，比较星澜科技和云谷软件 2024 年的经营情况。"
    "请检索并阅读原文，至少引用两份不同来源的精确原文摘录；"
    "使用 calculate 工具计算两家公司营收同比增长率和净利率，并引用工具生成的 calc_id；"
    "提供有表头和数据行的比较表，说明公司材料与行业笔记的收入口径差异、"
    "风险和缺失信息。明确这些是虚构演示数据，禁止补充网上信息。"
)
DEMO_FILENAMES = (
    "示例A公司_虚构.md",
    "示例B公司_虚构.md",
    "行业笔记_虚构.txt",
)
SCOPE_NOTE = (
    "仅验证三份虚构材料的摄取、真实模型工具调用、比较报告和引用/计算记录核验；"
    "不验证联网检索，也不是模型质量评测。引用核验不保证分析结论正确。"
)


class SmokeConfigError(ValueError):
    pass


def _bounded_int(low: int, high: int):
    def parse(value: str) -> int:
        try:
            result = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("必须为整数") from exc
        if not low <= result <= high:
            raise argparse.ArgumentTypeError(f"必须在 {low} 到 {high} 之间")
        return result
    return parse


def _bounded_seconds(low: float, high: float):
    def parse(value: str) -> float:
        try:
            result = float(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("必须为秒数") from exc
        if not math.isfinite(result) or not low <= result <= high:
            raise argparse.ArgumentTypeError(f"必须在 {low:g} 到 {high:g} 秒之间")
        return result
    return parse


def _question(value: str) -> str:
    value = value.strip()
    if not 4 <= len(value) <= 2000:
        raise argparse.ArgumentTypeError("研究问题需为 4 到 2000 个字符")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--question", type=_question, default=DEFAULT_QUESTION)
    parser.add_argument("--output", type=Path,
                        help="结果目录；默认创建并保留一个独立临时结果目录")
    parser.add_argument("--max-steps", type=_bounded_int(1, 48), default=16,
                        help="工具调用条数与模型循环轮数上限，1–48；默认 16")
    parser.add_argument("--timeout", type=_bounded_seconds(5, 900), default=300.0,
                        help="任务总时限，5–900 秒；默认 300")
    parser.add_argument("--call-timeout", type=_bounded_seconds(1, 180), default=60.0,
                        help="单次模型调用时限，1–180 秒；默认 60")
    parser.add_argument("--retries", type=_bounded_int(1, 5), default=2,
                        help="每次模型调用最多尝试次数，1–5；默认 2")
    return parser.parse_args(argv)


def load_isolated_settings(data_dir: Path, args: argparse.Namespace) -> Settings:
    """Load the existing local model config without creating its normal data dir."""
    previous = os.environ.get("DATA_DIR")
    os.environ["DATA_DIR"] = str(data_dir)
    reset_settings_cache()
    try:
        settings = get_settings()
    finally:
        if previous is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = previous
        reset_settings_cache()
    return replace(
        settings,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        upload_dir=data_dir / "uploads",
        max_steps=args.max_steps,
        call_timeout=min(args.call_timeout, args.timeout),
        total_timeout=args.timeout,
        model_retries=args.retries,
        read_budget=min(max(settings.read_budget, 10), 400),
    )


def validate_config(settings: Settings) -> None:
    if not settings.model_configured:
        raise SmokeConfigError(
            "缺少真实模型配置：请在 research-agent/.env 或环境变量中设置 "
            "MODEL_API_BASE、MODEL_API_KEY、MODEL_NAME。未发起模型请求。"
        )
    hostname = urlsplit(settings.model_api_base).hostname
    if (settings.model_provider.strip().lower() != "deepseek"
            and hostname != "api.deepseek.com"):
        raise SmokeConfigError(
            "该脚本仅验证 DeepSeek：MODEL_PROVIDER 需为 deepseek，"
            "或 MODEL_API_BASE 的 hostname 需为 api.deepseek.com。未发起模型请求。"
        )


def _safe_events(events: list[dict]) -> list[dict]:
    """Export an allowlist, never raw HTTP bodies, traces or private reasoning."""
    result = []
    for event in events:
        raw = event.get("detail_json")
        try:
            detail = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        item = {key: event.get(key) for key in (
            "id", "ts", "phase", "name", "level", "duration_ms")}
        item["detail"] = {key: detail[key] for key in (
            "usage", "finish_reason", "tool_calls", "ok", "cost", "accounting",
            "price_snapshot", "attempt", "next_attempt", "backoff_seconds",
            "status_code", "retryable") if key in detail}
        result.append(item)
    return result


def _failure_summary(job: dict) -> dict | None:
    if job.get("status") == "succeeded":
        return None
    # The adapter may include an HTTP response body in its error string. Extract
    # only its status code; never copy the original error into output or stdout.
    match = re.search(r"\bHTTP\s+(\d{3})\b", job.get("error") or "")
    if match:
        return {"category": "model_http_error", "http_status": int(match.group(1))}
    return {"category": "job_" + str(job.get("status") or "unknown")}


def validate_result(job: dict, report: dict, verification: dict,
                    events: list[dict], calculations: list[dict]) -> dict:
    findings = report.get("key_findings") or []
    conflicts = report.get("conflicts") or []
    cited_sources = sorted({
        citation.get("source_id")
        for entry in [*findings, *conflicts]
        for citation in entry.get("citations", [])
        if isinstance(citation.get("source_id"), str)
    })
    tool_events = [event for event in events if event.get("phase") == "tool"
                   and event.get("detail", {}).get("ok") is True]
    comparison = report.get("comparison") or {}
    headers = comparison.get("headers") or []
    rows = comparison.get("rows") or []
    citation_stats = verification.get("citations") or {}
    calc_stats = verification.get("calculations") or {}
    checks = {
        "job_succeeded": job.get("status") == "succeeded",
        "real_model_response_recorded": any(
            e.get("phase") == "model" and e.get("name") == "chat" for e in events),
        "at_least_two_sources_cited": len(cited_sources) >= 2,
        "successful_tool_call_recorded": len(tool_events) >= 1,
        "successful_calculate_recorded": bool(calculations) and any(
            e.get("name") == "calculate" for e in tool_events),
        "comparison_table_present": len(headers) >= 2 and bool(rows)
            and all(len(row) == len(headers) for row in rows),
        "citation_verification_passed": bool(verification.get("all_citations_verified"))
            and citation_stats.get("total", 0) > 0,
        "reported_calculations_verified": calc_stats.get("total", 0) > 0
            and calc_stats.get("ok", 0) == calc_stats.get("total", 0)
            and calc_stats.get("missing", 0) == 0,
    }
    return {
        "passed": all(checks.values()),
        "all_checks_passed": all(checks.values()),
        "scope": SCOPE_NOTE,
        "adapter": "run_job → build_adapter；未注入测试替身",
        "job_id": job.get("id"),
        "status": job.get("status"),
        "model": job.get("model_name"),
        "checks": checks,
        "cited_source_ids": cited_sources,
        "successful_tool_calls": len(tool_events),
        "calculation_records": len(calculations),
        "usage": {
            "prompt_tokens": job.get("prompt_tokens", 0),
            "completion_tokens": job.get("completion_tokens", 0),
            "prompt_cache_hit_tokens": job.get("prompt_cache_hit_tokens", 0),
            "prompt_cache_miss_tokens": job.get("prompt_cache_miss_tokens", 0),
        },
        "model_calls": job.get("model_calls", sum(
            e.get("phase") == "model" and e.get("name") == "chat" for e in events)),
        "cost": {
            "estimated_cost": job.get("estimated_cost"),
            "currency": job.get("cost_currency"),
            "note": job.get("cost_note"),
        },
        "error": _failure_summary(job),
    }


def run_smoke(settings: Settings, args: argparse.Namespace, output: Path) -> dict:
    init_db(settings.db_path)
    source_ids = []
    for name in DEMO_FILENAMES:
        path = ROOT / "demo_materials" / name
        data = path.read_bytes()
        if "虚构" not in data.decode("utf-8"):
            raise SmokeConfigError("示例材料必须明确标记为虚构")
        source = ingest_upload(settings.db_path, name, data,
                               max_bytes=settings.upload_max_bytes)
        if source.get("status") != "ready":
            raise RuntimeError("示例材料未成功摄取")
        source_ids.append(source["source_id"])
    job_id = "Jsmoke" + uuid.uuid4().hex[:10]
    with db_conn(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO jobs(id, question, dimensions, source_ids_json, status, created_at)"
            " VALUES (?,?,?,?,'waiting',?)",
            (job_id, args.question, "收入增长、盈利能力、客户结构、风险、来源口径冲突",
             json.dumps(source_ids), utcnow_iso()),
        )

    # Intentionally no adapter argument. This must make real configured calls.
    run_job(job_id, settings=settings)

    with db_conn(settings.db_path) as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        sources = [dict(row) for row in conn.execute("SELECT * FROM sources ORDER BY id")]
        calculations = [dict(row) for row in conn.execute(
            "SELECT * FROM calculations WHERE job_id=? ORDER BY created_at, id", (job_id,))]
        events = _safe_events([dict(row) for row in conn.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,))])
    report = json.loads(job.get("report_json") or "{}")
    verification = json.loads(job.get("verification_json") or "{}")
    summary = validate_result(job, report, verification, events, calculations)
    summary["limits"] = {
        "max_steps": settings.max_steps,
        "total_timeout_seconds": settings.total_timeout,
        "call_timeout_seconds": settings.call_timeout,
        "model_attempts_per_call": settings.model_retries,
    }

    # Both exports contain report/usage metadata, not conversation history.
    if report:
        exported = build_export_json(job, report, verification, sources, calculations)
        (output / "report.json").write_text(
            json.dumps(exported, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (output / "report.md").write_text(
            report_to_markdown(report, job, sources, verification, calculations),
            encoding="utf-8")
        export_job = exported.get("job", {})
        summary["cost"] = export_job.get("cost") or {
            "estimated_cost": export_job.get("estimated_cost", job.get("estimated_cost")),
            "currency": export_job.get("cost_currency", job.get("cost_currency")),
            "note": export_job.get("cost_note", job.get("cost_note")),
            "price_snapshot": export_job.get("price_snapshot"),
        }
    (output / "events.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8")
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="research-agent-smoke-data-") as temporary:
            settings = load_isolated_settings(Path(temporary), args)
            validate_config(settings)
            output = (args.output.expanduser().resolve() if args.output else
                      Path(tempfile.mkdtemp(prefix="research-agent-deepseek-smoke-")))
            if any((output / name).exists() for name in (
                    "report.json", "report.md", "events.jsonl", "summary.json")):
                raise SmokeConfigError(
                    "结果目录已有 smoke 产物，请通过 --output 指定新目录，避免混入旧报告。"
                    "未发起模型请求。")
            output.mkdir(parents=True, exist_ok=True)
            print(SCOPE_NOTE, flush=True)
            print(f"调用真实模型；总时限 {settings.total_timeout:g} 秒。结果目录：{output}",
                  flush=True)
            summary = run_smoke(settings, args, output)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            print(f"结果已保存：{output}")
            return 0 if summary["passed"] else 1
    except SmokeConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        # Never stringify exceptions that may contain keys or response bodies.
        print(f"Smoke 执行失败（{type(exc).__name__}）；未输出原始模型响应。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
