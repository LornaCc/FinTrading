"""最终报告的解析、规范化与导出（Markdown / JSON）。"""
import json
import re
from copy import deepcopy

from .report_schema import REPORT_SCHEMA_VERSION, validate_report_schema

_JSON_FENCE_RE = re.compile(r"```json\s*(.*?)```", re.DOTALL)
_FORBIDDEN_KEYS = {"confidence", "置信度"}

MIN_KEY_FINDINGS = "key_findings"


class ReportParseError(Exception):
    pass


def extract_final_json(content: str) -> dict | None:
    """从模型最终输出中提取 JSON：优先最后一个 ```json 代码块，其次整段。"""
    if not content or not content.strip():
        return None
    candidates = [m.group(1).strip() for m in _JSON_FENCE_RE.finditer(content)]
    if not candidates:
        candidates = [content.strip()]
    for text in reversed(candidates):
        try:
            # JSON decimal lexemes must reach the binding chain before any
            # binary-float conversion. Python integers are already lossless.
            data = json.loads(text, parse_float=str)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and _has_report_content(data):
            return data
    return None


def _has_report_content(data: dict) -> bool:
    """JSON 对象还须包含研究内容；资料不足的摘要仍是有效报告。"""
    summary = data.get("summary")
    if isinstance(summary, str) and summary.strip():
        return True
    return any(isinstance(f, dict) and isinstance(f.get("text"), str)
               and f["text"].strip() for f in _as_list(data.get(MIN_KEY_FINDINGS)))


def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _norm_citation(c) -> dict:
    """保留格式错误的引用，由核验明确标记，避免清洗后出现假通过。"""
    if not isinstance(c, dict):
        return {"source_id": None, "chunk_id": None, "excerpt": "",
                "format_error": "引用必须是对象"}
    errors = []
    source_id = c.get("source_id")
    if not isinstance(source_id, str):
        source_id = None
        errors.append("source_id 必须是字符串")
    chunk_id = c.get("chunk_id")
    if isinstance(chunk_id, str) and chunk_id.strip().isdigit():
        chunk_id = int(chunk_id.strip())
    if isinstance(chunk_id, bool) or not isinstance(chunk_id, int):
        chunk_id = None
        errors.append("chunk_id 必须是整数")
    excerpt = c.get("excerpt")
    if not isinstance(excerpt, str):
        excerpt = ""
        errors.append("excerpt 必须是非空字符串")
    out = {
        "source_id": source_id,
        "chunk_id": chunk_id,
        "excerpt": excerpt.strip(),
    }
    if c.get("page") is not None:
        page = c.get("page")
        if isinstance(page, str) and page.strip().isdigit():
            page = int(page.strip())
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            out["page"] = None
            errors.append("page 必须是大于零的整数")
        else:
            out["page"] = page
    if errors:
        out["format_error"] = "；".join(errors)
    return out


def _norm_data_citation(c) -> dict:
    if not isinstance(c, dict):
        return {"data_id": None, "format_error": "数据引用必须是对象"}
    out = {"data_id": c.get("data_id")}
    if not isinstance(out["data_id"], str) or not out["data_id"].strip():
        out["format_error"] = "data_id 必须是非空字符串"
    return out


def _norm_cell(cell):
    if not isinstance(cell, dict):
        return str(cell)
    out = {"value": cell.get("value", ""),
           "citations": [_norm_citation(c) for c in _as_list(cell.get("citations"))],
           "data_citations": [_norm_data_citation(c) for c in _as_list(cell.get("data_citations"))]}
    if "unit" in cell:
        out["unit"] = cell["unit"]
    for key in ('calc_id', 'fact_id', 'claim_id', 'claim_ids'):
        if key in cell:
            out[key] = deepcopy(cell[key])
    return out


def normalize_report(data: dict, question: str) -> dict:
    """补默认结构、清洗不允许的字段（如自报置信度）。返回规范化报告。"""
    schema_errors = list(data.get('_schema_errors') or []) + validate_report_schema(data)
    dropped = []
    for key in _FORBIDDEN_KEYS:
        if key in data:
            dropped.append(key)
            data.pop(key)

    scope = data.get("question_scope") if isinstance(data.get("question_scope"), dict) else {}
    findings = []
    for f in _as_list(data.get(MIN_KEY_FINDINGS)):
        if not isinstance(f, dict):
            continue
        citations = [c for c in (_norm_citation(x) for x in _as_list(f.get("citations"))) if c]
        finding = {
            "type": f.get("type") if f.get("type") in ("fact", "calculation", "inference") else "inference",
            "text": str(f.get("text") or "").strip(),
            "citations": citations,
            "data_citations": [_norm_data_citation(c) for c in _as_list(f.get("data_citations"))],
        }
        if finding["type"] == "calculation" and isinstance(f.get("calc_id"), str):
            finding["calc_id"] = f["calc_id"]
        for key in ("result_value", "result_unit", "result_data_id", 'fact_id', 'claim_id', 'claim_ids'):
            if key in f:
                finding[key] = f[key]
        assessment = f.get("evidence_assessment")
        if isinstance(assessment, dict):
            finding["evidence_assessment"] = {
                "status": assessment.get("status") if isinstance(assessment.get("status"), str) and assessment.get("status") in
                          {"supports", "contradicts", "insufficient"} else "insufficient",
                "reason": str(assessment.get("reason") or "").strip(),
                "origin": "model_reported",
            }
        if finding["type"] == "inference":
            finding["basis"] = str(f.get("basis") or "").strip()
            finding["assumptions"] = [str(a) for a in _as_list(f.get("assumptions"))]
        if finding["text"]:
            findings.append(finding)

    comparison = None
    comp = data.get("comparison")
    if isinstance(comp, dict) and (isinstance(comp.get("table"), dict)
                                   or isinstance(comp.get("rows"), list)):
        # 修正上下文与JSON导出使用规范化headers/rows；重复规范化不得丢失比较表。
        table = comp["table"] if isinstance(comp.get("table"), dict) else comp
        comparison = {
            "title": str(comp.get("title") or "比较结果"),
            "headers": [str(h) for h in _as_list(table.get("headers"))],
            "rows": [[_norm_cell(cell) for cell in _as_list(r)] for r in _as_list(table.get("rows"))],
            "notes": [str(n) for n in _as_list(comp.get("notes"))],
        }

    conflicts = []
    for c in _as_list(data.get("conflicts")):
        if not isinstance(c, dict):
            continue
        citations = [x for x in (_norm_citation(y) for y in _as_list(c.get("citations"))) if x]
        conflicts.append({"topic": str(c.get("topic") or "").strip(),
                          "description": str(c.get("description") or "").strip(),
                          "citations": citations,
                          "data_citations": [_norm_data_citation(x) for x in _as_list(c.get("data_citations"))]})

    report = {
        'schema_version': REPORT_SCHEMA_VERSION,
        "question_scope": {
            "question": str(scope.get("question") or question),
            "scope_notes": [str(n) for n in _as_list(scope.get("scope_notes"))],
        },
        "summary": str(data.get("summary") or "").strip(),
        "key_findings": findings,
        "comparison": comparison,
        "conflicts": conflicts,
        "missing": [str(m) for m in _as_list(data.get("missing"))],
        "limitations": [str(l) for l in _as_list(data.get("limitations"))],
    }
    for key in ('schema_version', 'claims', 'summary_claim_ids', 'field_claim_ids'):
        if key in data:
            report[key] = deepcopy(data[key])
    if schema_errors:
        report['_schema_errors'] = list(dict.fromkeys(str(error) for error in schema_errors))[:100]
    if dropped:
        report["limitations"] = list(dict.fromkeys(
            report["limitations"] + [f"已移除模型自报字段：{', '.join(dropped)}"]))
    return report


def _fmt_citation(c: dict, names: dict) -> str:
    page = f"第{c['page']}页·" if c.get("page") else ""
    name = names.get(c["source_id"], c["source_id"] or "无效来源")
    return f"[{c['source_id']}·{page}块{c['chunk_id']}｜{name}]"


def _fmt_evidence(item, names, claims=None):
    parts = [" " + _fmt_citation(c, names) for c in item.get("citations", [])]
    parts += [f" [数据·{c.get('data_id') or '无效'}]" for c in item.get("data_citations", [])]
    for kind, label in (("fact_id", "事实"), ("data_id", "数据"), ("calc_id", "计算")):
        if item.get(kind):
            parts.append(f" [{label}·{item[kind]}]")
    ids = [value for value in _as_list(item.get("claim_ids")) if isinstance(value, str)]
    if isinstance(item.get("claim_id"), str):
        ids = [*ids, item["claim_id"]]
    for claim_id in dict.fromkeys(ids):
        parts.append(f" [主张·{claim_id}]")
        claim = (claims or {}).get(claim_id)
        if claim:
            # Claim references are resolved once; never follow model-created cycles.
            parts.append(_fmt_evidence({key: value for key, value in claim.items()
                                        if key not in {"claim_id", "claim_ids"}}, names))
    return "".join(dict.fromkeys(parts))


def _fmt_cell(cell, names, claims=None):
    if isinstance(cell, dict):
        rendered = f"{cell.get('value', '')} {cell.get('unit', '')}".strip() + _fmt_evidence(cell, names, claims)
    else:
        rendered = str(cell)
    return rendered.replace("|", "\\|").replace("\n", "<br>")


def report_to_markdown(report: dict, job_row, source_rows, verification: dict | None,
                       calculations: list[dict] | None = None,
                       financial_records: list[dict] | None = None,
                       financial_facts: list[dict] | None = None) -> str:
    names = {s["id"]: s["name"] for s in source_rows}
    claims = {claim['claim_id']: claim for claim in _as_list(report.get('claims'))
              if isinstance(claim, dict) and isinstance(claim.get('claim_id'), str)}
    def field_evidence(path):
        bindings = report.get('field_claim_ids')
        return _fmt_evidence({'claim_ids': bindings.get(path, []) if isinstance(bindings, dict) else []}, names, claims)
    lines: list[str] = []
    lines.append(f"# 研究报告：{report['question_scope']['question']}")
    lines.append("")
    lines.append(f"- 任务 ID：{job_row['id']}")
    lines.append(f"- 状态：{job_row['status']}")
    if job_row.get("cutoff_date"):
        lines.append(f"- 信息截止日期：{job_row['cutoff_date']}")
    if verification:
        if verification.get('legacy_note'):
            lines.append(f"- 历史核验记录：{verification['legacy_note']}")
        if verification.get('verification_version'):
            lines.append(f"- 程序核验版本：{verification['verification_version']}")
        c = verification.get("citations", {})
        no_cite = verification.get("findings_without_citations", 0)
        if c.get("total", 0):
            lines.append(f"- 引用核验：{c.get('verified', 0)}/{c.get('total', 0)} 通过"
                         f"（partial {c.get('partial', 0)}，failed {c.get('failed', 0)}）"
                         + (f"；{no_cite} 条发现缺少引用" if no_cite else ""))
        else:
            lines.append("- 引用核验：没有可核验引用"
                         + (f"；{no_cite} 条发现缺少引用" if no_cite else ""))
        data_checks = verification.get("data_citations", {})
        if data_checks.get("total"):
            lines.append(f"- 数据引用核验：{data_checks.get('verified', 0)}/{data_checks['total']} 通过")
        fact_checks = verification.get('financial_facts') or {}
        if fact_checks.get('verified'):
            lines.append(f"- 文档数值事实核验：{fact_checks['verified']} 条通过（FinancialFact原文定位见下方记录）")
        for problem in verification.get("problems", []):
            lines.append(f"  - 核验未通过（{problem.get('where', '未知位置')}）："
                         f"{problem.get('reason', '未获支持')}")
    cost = _cost_fields(job_row)
    lines.append(f"- 模型用量：输入 {job_row.get('prompt_tokens', 0)} token，"
                 f"输出 {job_row.get('completion_tokens', 0)} token，"
                 f"缓存命中 {job_row.get('prompt_cache_hit_tokens', 0)} token，"
                 f"缓存未命中 {job_row.get('prompt_cache_miss_tokens', 0)} token，"
                 f"调用 {job_row.get('model_calls', 0)} 次")
    if cost["estimated_cost"] is None:
        lines.append(f"- 费用估算：无法估算（{cost['cost_note'] or '未配置价格或用量不足'}）")
    else:
        lines.append(f"- 费用估算：{cost['estimated_cost']} {cost['cost_currency'] or ''}".rstrip())
        if cost["cost_note"]:
            lines.append(f"  - {cost['cost_note']}")
    if cost["price_snapshot"]:
        lines.append("- 价格快照：`" + json.dumps(cost["price_snapshot"], ensure_ascii=False) + "`")
    lines.append("")

    lines.append("## 问题与范围")
    for index, note in enumerate(report["question_scope"]["scope_notes"] or ["（无特别说明）"], 1):
        lines.append(f"- {note}{field_evidence(f'question_scope.scope_notes[{index}]')}")
    lines.append("")

    lines.append("## 摘要")
    lines.append(report["summary"] or "（无）")
    summary_evidence = _fmt_evidence({'claim_ids': report.get('summary_claim_ids', [])}, names, claims)
    if summary_evidence:
        lines.append(f"\n摘要证据：{summary_evidence.strip()}")
    lines.append("")

    lines.append("## 关键发现")
    type_label = {"fact": "事实", "calculation": "计算", "inference": "推断"}
    for i, f in enumerate(report["key_findings"], 1):
        cites = _fmt_evidence(f, names, claims) or " （无引用）"
        lines.append(f"{i}. **[{type_label[f['type']]}]** {f['text']}{cites}")
        if f["type"] == "calculation":
            lines.append(f"   - 计算 ID：{f.get('calc_id', '（缺失）')}")
        if f["type"] == "inference":
            lines.append(f"   - 依据：{f.get('basis') or '（未说明）'}")
            if f.get("assumptions"):
                lines.append(f"   - 假设：{'；'.join(f['assumptions'])}")
        if f.get("evidence_assessment"):
            assessment = f["evidence_assessment"]
            label = {"supports": "支持", "contradicts": "矛盾", "insufficient": "支持不足"}
            lines.append(f"   - 模型证据解释：{label.get(assessment['status'], '支持不足')}；{assessment['reason']}")
    lines.append("")

    semantic_review = report.get("semantic_review") or (verification or {}).get("semantic_review")
    if isinstance(semantic_review, dict):
        lines.append("## 独立模型证据复核")
        scope = '可见主张' if semantic_review.get('review_scope') == 'all_visible_claims' else '发现'
        statuses = {"completed": f"已完成全部{scope}的复核", "partial": f"仅完成部分{scope}的复核",
                    "failed": "复核失败", "skipped": "未执行复核"}
        lines.append(f"- 执行状态：{statuses.get(semantic_review.get('status'), '未知')}")
        public_checks = [check for check in semantic_review.get("checks", []) if isinstance(check, dict)]
        labels = {"supports": "证据支持", "contradicts": "证据矛盾", "insufficient": "证据不足"}
        if public_checks:
            totals = {status: sum(check.get("status") == status for check in public_checks) for status in labels}
            lines.append(f"- 本次判断：支持 {totals['supports']} 条，矛盾 {totals['contradicts']} 条，证据不足 {totals['insufficient']} 条")
            for check in public_checks:
                location = check.get('where') or f"发现 {check.get('finding_index')}"
                lines.append(f"- {location}：{labels.get(check.get('status'), '未获复核')}；{check.get('reason', '')}")
        missing_indices = semantic_review.get("missing_indices") or []
        if missing_indices:
            lines.append(f"- 未复核{scope}：" + "、".join(str(index) for index in missing_indices[:20])
                         + (f" 等共 {len(missing_indices)} 条" if len(missing_indices) > 20 else ""))
        if semantic_review.get("error"):
            lines.append(f"- 执行说明：{semantic_review['error']}")
        lines.append("- 这是独立模型对已登记证据的语义复核；程序引用定位和数值核验另行执行，不保证结论真实或完整。")
        lines.append("")

    if report["comparison"]:
        comp = report["comparison"]
        lines.append(f"## 比较结果：{comp['title']}{field_evidence('comparison.title')}")
        if comp["headers"]:
            lines.append("| " + " | ".join(comp["headers"]) + " |")
            lines.append("|" + "---|" * len(comp["headers"]))
            for row in comp["rows"]:
                lines.append("| " + " | ".join(_fmt_cell(cell, names, claims) for cell in row) + " |")
        for index, note in enumerate(comp["notes"], 1):
            lines.append(f"\n> {note}{field_evidence(f'comparison.notes[{index}]')}")
        comparison_warnings = ((verification or {}).get("comparison_warnings")
                               or report.get("comparison_warnings") or [])
        for warning in comparison_warnings:
            if isinstance(warning, dict):
                label = "阻断可比性核验" if warning.get("blocking") else "可比性提示"
                lines.append(f"\n> {label}（行 {warning.get('row', '?')}）：{warning.get('reason', '')}")
        lines.append("")

    if report["conflicts"]:
        lines.append("## 信息冲突")
        for c in report["conflicts"]:
            cites = _fmt_evidence(c, names, claims)
            lines.append(f"- **{c['topic']}**：{c['description']}{cites}")
        lines.append("")

    if report["missing"]:
        lines.append("## 缺失材料")
        for index, m in enumerate(report["missing"], 1):
            lines.append(f"- {m}{field_evidence(f'missing[{index}]')}")
        lines.append("")

    lines.append("## 限制")
    for index, l in enumerate(report["limitations"] or ["（无）"], 1):
        lines.append(f"- {l}{field_evidence(f'limitations[{index}]')}")
    lines.append("")

    lines.append("## 引用来源")
    for s in source_rows:
        date = s["publish_date"] or "未知"
        origin = s["url"] or "上传文件"
        lines.append(f"- {s['id']}｜{s['name']}｜发布日期：{date}｜{origin}")
    lines.append("")

    if financial_records:
        lines.append("## 结构化数据记录")
        for record in financial_records:
            period = f"{record.get('period_start') or ''}～{record.get('period_end') or ''}"
            lines.append(f"- {record['data_id']}｜{record.get('entity_id', '')}｜{record.get('metric', '')}｜"
                         f"{record.get('value')} {record.get('unit', '')}｜期间：{period}｜"
                         f"披露：{record.get('announced_at') or record.get('publish_date') or '未知'}｜"
                         f"{record.get('source_url') or '缺少出处'}")
            if record.get('precision_status') == 'legacy_precision_unknown':
                lines.append('  - 源数值精度未知：保留已有十进制拼写，不宣称恢复进入系统前可能丢失的原始位数。')
        lines.append("")

    if financial_facts:
        lines.append("## 文档数值事实（FinancialFact）")
        lines.append("状态为登记时的核验结果；引用位置、原文和数值保留如下，当前证据检查以应用内事实详情为准。")
        for fact in financial_facts:
            period = f"{fact.get('period_start') or ''}～{fact.get('period_end') or ''}"
            lines.append(f"- {fact.get('fact_id') or fact.get('id')}｜{fact.get('entity', '')}｜"
                         f"{fact.get('metric', '')}｜{fact.get('value_text', fact.get('value', ''))} "
                         f"{fact.get('unit', '')}｜币种：{fact.get('currency') or '未知'}｜"
                         f"期间：{period}｜状态：{fact.get('status', 'pending')}")
            lines.append(f"  - 原文定位：{_fmt_citation(fact, names)}；原始数字：{fact.get('raw_number', '')}")
            lines.append(f"  - 摘录：{str(fact.get('excerpt') or '').replace(chr(10), ' ')}")
        lines.append("")

    if calculations:
        lines.append("## 计算记录（均来自 calculate 工具）")
        for c in calculations:
            lines.append(f"- {c['id']}：`{c['expression']}`，输入 {c['inputs_json']} →"
                         f" {c['result']} {c['unit']}".rstrip())
            metadata = _json_field(c.get('result_metadata_json'), {})
            if isinstance(metadata, dict) and metadata.get('display_precision') is not None:
                lines.append(f"  - 展示值：{metadata.get('display_value', '')} {metadata.get('display_unit', '')}"
                             f"（{metadata.get('display_precision')}位小数，{metadata.get('rounding', '')}）；"
                             "上方保存精确计算值，展示舍入不改写原值。")
            origins = _json_field(c.get('input_evidence_json'), {})
            if isinstance(origins, dict):
                bindings = [f"{name} → {_fmt_evidence(origin, names, claims).strip()}"
                            for name, origin in origins.items() if isinstance(origin, dict)]
                if bindings:
                    lines.append("  - 输入证据：" + "；".join(bindings))
    lines.append("")

    lines.append("---")
    lines.append("说明：程序核验确认来源定位及登记数值、计算的一致性；独立模型复核评估所提供证据的支持关系。"
                 "两者均不构成对分析结论真实性的保证。")
    return "\n".join(lines)


def build_export_json(job_row, report: dict, verification: dict | None,
                      source_rows, calculations: list[dict],
                      financial_records: list[dict] | None = None,
                      acquisitions: list[dict] | None = None,
                      financial_facts: list[dict] | None = None) -> dict:
    return {
        "job": {
            "id": job_row["id"], "question": job_row["question"],
            "dimensions": job_row["dimensions"], "cutoff_date": job_row["cutoff_date"],
            "status": job_row["status"],
            "created_at": job_row["created_at"], "finished_at": job_row["finished_at"],
            "tool_steps": job_row["tool_steps"],
            "model_name": job_row["model_name"],
            "mode": job_row.get("mode", "materials"),
            "subjects": _json_field(job_row.get("subjects_json"), []),
            "period_start": job_row.get("period_start"),
            "period_end": job_row.get("period_end"),
            "usage": {"prompt_tokens": job_row["prompt_tokens"],
                      "completion_tokens": job_row["completion_tokens"],
                      "prompt_cache_hit_tokens": job_row.get("prompt_cache_hit_tokens", 0),
                      "prompt_cache_miss_tokens": job_row.get("prompt_cache_miss_tokens", 0),
                      "model_calls": job_row.get("model_calls", 0)},
            **_cost_fields(job_row),
        },
        "report": report,
        "verification": verification,
        "sources": [dict(s) for s in source_rows],
        "calculations": calculations,
        "financial_records": financial_records or [],
        "financial_facts": financial_facts or [],
        "acquisitions": acquisitions or [],
    }


def _json_field(raw, default):
    try:
        return json.loads(raw, parse_float=str) if isinstance(raw, str) else raw if raw is not None else default
    except (ValueError, TypeError):
        return default


def _cost_fields(job_row) -> dict:
    snapshot = job_row.get("price_snapshot_json")
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot)
        except json.JSONDecodeError:
            snapshot = None
    return {
        "estimated_cost": job_row.get("estimated_cost"),
        "cost_currency": job_row.get("cost_currency"),
        "cost_note": job_row.get("cost_note"),
        "price_snapshot": snapshot if isinstance(snapshot, dict) else None,
    }
