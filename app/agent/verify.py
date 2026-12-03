"""运行时核验：引用 ID / 位置 / 摘录对应原文；计算结果来自工具。

注意：这只核验“引用可定位、摘录真实存在、计算有工具记录”，
不代表分析结论正确——不宣称真实性保证。
"""
import difflib
import ast
import json
import re
from datetime import date

from ..db import db_conn
from ..financial_facts import decimal_number
from .verification_summary import calculation_counts


def _number_equal(a, b) -> bool:
    left, right = decimal_number(a), decimal_number(b)
    return left is not None and right is not None and left == right


def _is_temporal_metadata(value):
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r"\s*(\d{4}-\d{2}-\d{2})(?:\s*(?:至|到|~|～|–|—|to)\s*(\d{4}-\d{2}-\d{2}))?\s*", value)
    if not match:
        return False
    try:
        for part in match.groups():
            if part:
                date.fromisoformat(part)
        return not match.group(2) or match.group(1) <= match.group(2)
    except ValueError:
        return False


def _record_value_matches(value, record, unit):
    if _is_temporal_metadata(value):
        if unit not in (None, ''):
            return False
        dates = re.findall(r'\d{4}-\d{2}-\d{2}', value)
        if len(dates) == 2:
            return dates == [record.get('period_start'), record.get('period_end')]
        return dates[0] in {record.get('period_start'), record.get('period_end'),
                           record.get('publish_date'), record.get('announced_at')}
    from .numeric_chain import matches_value
    effective_unit = (record.get('unit') or '') if unit is None else unit
    return matches_value(value, effective_unit, record)


def _check_data_citation(conn, job_id, citation, source_ids):
    """核验 typed 数据归属、日期和原始出处；返回状态、原因、记录。"""
    if not isinstance(citation, dict) or citation.get("format_error"):
        return "failed", "数据引用格式错误", None
    data_id = citation.get("data_id")
    if not isinstance(data_id, str) or not data_id:
        return "failed", "缺少合法 data_id", None
    from ..research_store import get_financial_record
    record = get_financial_record(conn, job_id, data_id)
    if record is None:
        return "failed", f"数据 {data_id} 不属于当前任务或不存在", None
    record = dict(record)
    if record.get("source_id") and record["source_id"] not in source_ids:
        return "failed", "数据原文来源不在任务证据范围", record
    if not record.get("source_url"):
        return "failed", "数据记录缺少原始出处", record
    row = conn.execute("SELECT cutoff_date FROM jobs WHERE id=?", (job_id,)).fetchone()
    cutoff = row["cutoff_date"] if row else None
    announced = record.get("publish_date") or record.get("announced_at")
    announced = str(announced)[:10] if announced else None
    if cutoff and (not announced or announced > cutoff):
        return "failed", "数据发布日期未知或晚于信息截止日", record
    if not _number_equal(record.get("value"), record.get("value")):
        return "failed", "数据记录不是有限数值", record
    return "verified", "", record


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").casefold()


def _check_citation(conn, source_ids: set[str], citation: dict) -> tuple[str, str]:
    """返回 (status, 说明)：verified / partial / failed。"""
    if not isinstance(citation, dict):
        return "failed", "引用必须是对象"
    if citation.get("format_error"):
        return "failed", str(citation["format_error"])
    sid = citation.get("source_id")
    cid = citation.get("chunk_id")
    excerpt = citation.get("excerpt") or ""
    if not isinstance(sid, str) or sid not in source_ids:
        return "failed", f"来源 {sid} 不在任务范围内"
    if isinstance(cid, bool) or not isinstance(cid, int):
        return "failed", "缺少合法 chunk_id"
    row = conn.execute(
        "SELECT * FROM chunks WHERE id=? AND source_id=?", (cid, sid)).fetchone()
    if row is None:
        return "failed", f"chunk {cid} 不存在或不属于来源 {sid}"

    page = citation.get("page")
    if page is not None:
        if isinstance(page, str) and page.strip().isdigit():
            page = int(page.strip())
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            return "failed", "页码必须是大于零的整数"
        if row["page"] is None:
            return "failed", "引用标注了页码，但该文本块没有 PDF 页码"
        if page != row["page"]:
            return "failed", f"页码不符：引用标注第 {page} 页，实际为第 {row['page']} 页"

    if not isinstance(excerpt, str):
        return "failed", "摘录必须是字符串"
    n_excerpt = _norm(excerpt)
    n_chunk = _norm(row["text"])
    if not n_excerpt:
        return "failed", "摘录为空"
    if n_excerpt in n_chunk:
        return "verified", ""
    # 模糊匹配：摘录字符被原文匹配块覆盖的比例（容忍少量错字/空格差异）
    sm = difflib.SequenceMatcher(None, n_excerpt, n_chunk, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks())
    if len(n_excerpt) > 0 and matched / len(n_excerpt) >= 0.8:
        return "partial", "摘录与原文近似但不完全一致"
    return "failed", "摘录无法在对应原文中找到"


def verify_report(db_path, job_id: str, source_ids: list[str],
                  report: dict) -> dict:
    scope = set(source_ids)
    counts = {"verified": 0, "partial": 0, "failed": 0}
    problems: list[dict] = []
    calc_stats = {"total": 0, "ok": 0, "missing": 0}
    calc_location_checks, calc_replay_statuses = [], {}
    findings_no_cite = 0
    data_counts = {"verified": 0, "failed": 0}
    value_mismatches = 0
    table_without_citations = 0
    model_assessments = []
    comparison_warnings = []
    from .numeric_chain import check_numeric_chain, VERIFICATION_VERSION, verified_calculation, matches_value
    from .report_schema import validate_report_schema
    schema_errors = [str(error) for error in list(report.get('_schema_errors') or [])] + validate_report_schema(report)
    problems.extend({'where': 'report.schema', 'status': 'failed', 'reason': str(error)}
                    for error in dict.fromkeys(schema_errors))

    with db_conn(db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        research_mode = bool(job and "mode" in job.keys() and job["mode"] == "research")
        if job:
            from ..research_store import get_job_scope
            sources, _ = get_job_scope(conn, job_id)
            scope = {s["id"] for s in sources}
        calc_rows = {r["id"]: r for r in conn.execute(
            "SELECT * FROM calculations WHERE job_id=?", (job_id,)).fetchall()}

        def check_all(citations: list[dict], where: str) -> None:
            for c in citations:
                status, why = _check_citation(conn, scope, c)
                counts[status] += 1
                if status != "verified":
                    raw = c if isinstance(c, dict) else {}
                    excerpt = raw.get("excerpt")
                    problems.append({
                        "where": where,
                        "source_id": raw.get("source_id"),
                        "chunk_id": raw.get("chunk_id"),
                        "status": status, "reason": why,
                        "excerpt": excerpt[:60] if isinstance(excerpt, str) else "",
                    })

        def check_data(citations, where, value=None, unit=None, *, match_any=False, result_data_id=None):
            nonlocal value_mismatches
            valid_records = []
            for c in citations:
                status, why, record = _check_data_citation(conn, job_id, c, scope)
                if status == "verified":
                    valid_records.append(record)
                if status == "verified" and value is not None and not match_any:
                    if not _record_value_matches(value, record, unit):
                        status, why = "failed", "报告数值与所引用数据记录不一致"
                        value_mismatches += 1
                data_counts[status] += 1
                if status != "verified":
                    problems.append({"where": where, "data_id": c.get("data_id") if isinstance(c, dict) else None,
                                     "status": status, "reason": why})
            if match_any and (citations or result_data_id is not None) and (value is not None or result_data_id is not None):
                candidates = valid_records
                if result_data_id is not None:
                    candidates = [record for record in valid_records if record['data_id'] == result_data_id]
                if not any(_record_value_matches(value, record, unit) for record in candidates):
                    value_mismatches += 1
                    problems.append({"where": where, "status": "failed", "data_id": result_data_id,
                        "reason": "主要结果数值/单位未匹配任何合法引用记录，或 result_data_id 未指向该发现引用的数据"})

        def _check_calc(item, where, *, cell=False):
            nonlocal value_mismatches
            calc_stats["total"] += 1
            calc_id = item.get("calc_id")
            row = calc_rows.get(calc_id) if isinstance(calc_id, str) else None
            if row is None:
                calc_stats["missing"] += 1
                problems.append({"where": where, "status": "failed",
                                 "reason": f"计算类发现缺少工具记录（calc_id={calc_id!r}），结果未获 calculate 工具支持"})
                return
            status, why, record = verified_calculation(conn, job_id, scope, calc_id)
            calc_replay_statuses[calc_id] = status
            if status != 'verified':
                value_mismatches += 1
                problems.append({'where': where, 'status': 'failed',
                                 'reason': '计算记录无法精确重放或证据未核验：' + why})
                return
            calc_stats["ok"] += 1
            value_key, unit_key = ("value", "unit") if cell else ("result_value", "result_unit")
            if value_key not in item:
                if research_mode:
                    value_mismatches += 1
                    problems.append({"where": where, "status": "failed", "reason": "计算结果缺少可核验数值"})
            elif not matches_value(item[value_key], item.get(unit_key, record.get('unit') or ''), record):
                value_mismatches += 1
                problems.append({"where": where, "status": "failed", "reason": "报告计算结果或单位与工具记录不一致"})
            try:
                evidence = json.loads(row["input_evidence_json"], parse_float=str) if "input_evidence_json" in row.keys() else {}
            except (ValueError, TypeError):
                evidence = {}
            if not isinstance(evidence, dict):
                evidence = {}
            for name, origin in evidence.items():
                if not isinstance(origin, dict):
                    problems.append({"where": f"{where}.inputs[{name}]", "status": "failed", "reason": "计算输入证据记录格式错误"})
                    continue
                check_all([origin["citation"]], f"{where}.inputs[{name}]") if "citation" in origin else None
                check_data([{"data_id": origin["data_id"]}], f"{where}.inputs[{name}]") if "data_id" in origin else None
            if research_mode:
                try:
                    tree = ast.parse(row["expression"], mode="eval")
                    function_nodes = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
                    used_inputs = {node.id for node in ast.walk(tree)
                                   if isinstance(node, ast.Name) and id(node) not in function_nodes}
                except (SyntaxError, ValueError):
                    used_inputs = set()
                    problems.append({"where": where, "status": "failed", "reason": "计算公式记录无法解析"})
                supported_inputs = {name for name, origin in evidence.items() if isinstance(origin, dict)
                                    and ("citation" in origin or "data_id" in origin or 'fact_id' in origin)}
                missing_inputs = used_inputs - supported_inputs
                if missing_inputs:
                    problems.append({"where": where, "status": "failed",
                                     "reason": "以下计算输入缺少登记证据：" + "、".join(sorted(missing_inputs))})

        def check_calc(item, where, *, cell=False):
            before = len(problems)
            _check_calc(item, where, cell=cell)
            calc_location_checks.append({'where': where, 'passed': len(problems) == before})

        for i, f in enumerate(report.get("key_findings", []), 1):
            where = f"key_findings[{i}]"
            if isinstance(f.get("evidence_assessment"), dict):
                model_assessments.append({"where": where, **f["evidence_assessment"],
                                          "origin": "model_reported", "independently_verified": False})
            check_all(f.get("citations", []), where)
            check_data(f.get("data_citations", []), where,
                       f.get("result_value") if f.get("type") != "calculation" else None,
                       f.get("result_unit") if f.get("type") != "calculation" else None,
                       match_any=f.get("type") != "calculation", result_data_id=f.get("result_data_id"))
            calc_record = calc_rows.get(f.get("calc_id")) if isinstance(f.get("calc_id"), str) else None
            has_calc_evidence = (f.get("type") == "calculation" and calc_record
                                 and "input_evidence_json" in calc_record.keys()
                                 and calc_record["input_evidence_json"] not in ("", "{}", None))
            if f.get("type") in ("fact", "calculation") and not (f.get("citations") or f.get("data_citations") or has_calc_evidence
                    or f.get('fact_id') or f.get('claim_id') or f.get('claim_ids')):
                findings_no_cite += 1
                problems.append({
                    "where": where, "status": "failed",
                    "reason": f"{f.get('type')} 类发现没有任何引用，未获原文支持",
                })
            if f.get("type") == "calculation" or 'calc_id' in f:
                check_calc(f, where)

        for i, c in enumerate(report.get("conflicts", []), 1):
            check_all(c.get("citations", []), f"conflicts[{i}]")
            check_data(c.get("data_citations", []), f"conflicts[{i}]")

        for i, claim in enumerate(report.get('claims') or [], 1):
            if not isinstance(claim, dict):
                continue
            where = f'claims[{i}]'
            check_all(claim.get('citations') or [], where)
            citations = claim.get('data_citations') or []
            if claim.get('data_id'):
                citations = [*citations, {'data_id': claim['data_id']}]
            check_data(citations, where, claim.get('value') if not claim.get('calc_id') else None,
                       claim.get('unit') if not claim.get('calc_id') else None, match_any=True)
            if claim.get('type') == 'calculation' or 'calc_id' in claim:
                check_calc({**claim, 'result_value': claim.get('value'), 'result_unit': claim.get('unit', '')}, where)

        comparison = report.get("comparison") or {}
        # 接受规范化后的 rows，也兼容外部直接调用传原始 table。
        rows = comparison.get("rows", (comparison.get("table") or {}).get("rows", []))
        for ri, row in enumerate(rows, 1):
            row_records = []
            for ci, cell in enumerate(row, 1):
                where = f"comparison.rows[{ri}][{ci}]"
                if not isinstance(cell, dict):
                    if research_mode and ci > 1 and _is_temporal_metadata(cell):
                        comparison_warnings.append({"row": ri, "column": ci, "field": "temporal_metadata",
                            "blocking": False, "reason": "日期元数据未挂单独引用；程序未核验该日期，需结合已引用的财务期间或原文复核。"})
                        continue
                    if research_mode and ci > 1 and re.search(r"\d", str(cell)):
                        table_without_citations += 1
                        problems.append({"where": where, "status": "failed", "reason": "数字表格单元格缺少可核验引用"})
                    continue
                check_all(cell.get("citations", []), where)
                check_data(cell.get("data_citations", []), where,
                           cell.get("value") if not cell.get("calc_id") else None,
                           cell.get("unit") if not cell.get("calc_id") else None)
                if not cell.get("calc_id") and _number_equal(cell.get("value"), cell.get("value")):
                    for citation in cell.get("data_citations", []):
                        status, _, record = _check_data_citation(conn, job_id, citation, scope)
                        if status == "verified":
                            row_records.append((ci, record))
                if cell.get('type') == 'calculation' or 'calc_id' in cell:
                    check_calc(cell, where, cell=True)
                if research_mode and ci > 1 and not (cell.get("citations") or cell.get("data_citations") or cell.get("calc_id")) and _is_temporal_metadata(cell.get("value")):
                    comparison_warnings.append({"row": ri, "column": ci, "field": "temporal_metadata",
                        "blocking": False, "reason": "日期元数据未挂单独引用；程序未核验该日期，需结合已引用的财务期间或原文复核。"})
                if research_mode and ci > 1 and not (cell.get("citations") or cell.get("data_citations") or cell.get("calc_id") or cell.get('fact_id') or cell.get('claim_id') or cell.get('claim_ids')) and re.search(r"\d", str(cell.get("value", ""))) and not _is_temporal_metadata(cell.get("value")):
                    table_without_citations += 1
                    problems.append({"where": where, "status": "failed", "reason": "数字表格单元格缺少可核验引用"})
            for field, label, blocking in (("currency", "币种", True), ("unit", "单位", True),
                                           ("metric", "指标", True), ("accounting_basis", "会计口径", False),
                                           ("metric_scope", "指标概念范围", False),
                                           ("period_start", "期间起点", False), ("period_end", "期间终点", False)):
                values = [{"column": column, "data_id": record["data_id"], "value": record.get(field)}
                          for column, record in row_records]
                distinct = {json.dumps(value["value"], ensure_ascii=False, sort_keys=True) for value in values}
                if len(distinct) > 1:
                    period = field in {"period_start", "period_end"}
                    comparison_warnings.append({"row": ri, "field": field, "values": values,
                        "blocking": blocking, "requires_note": period,
                        "reason": f"同一比较行的{label}不同：" + "；".join(
                            f"列{value['column']}={value['value'] if value['value'] is not None else '未记录'}" for value in values)
                            + ("。请在比较备注披露实际财年期间，未进行自然年转换。" if period else "。不应默认具有可比性。")})
            for column, record in row_records:
                for field in ("scope_warning", "alternative_concepts", "comparability_note"):
                    if record.get(field):
                        comparison_warnings.append({"row": ri, "column": column, "field": field,
                            "data_id": record["data_id"], "blocking": False,
                            "reason": f"列{column}的数据供应商提示{field}：" + json.dumps(record[field], ensure_ascii=False)[:800]})

        numeric_chain = check_numeric_chain(conn, job_id, scope, report)
        problems.extend(numeric_chain['problems'])
        calc_inventory = calculation_counts(conn, job_id, report, location_checks=calc_location_checks,
                                             replay_statuses=calc_replay_statuses)

    all_citations_verified = (sum(counts.values()) + sum(data_counts.values()) + len(numeric_chain['verified_fact_ids']) > 0
                              and counts["failed"] == 0 and data_counts["failed"] == 0
                              and counts["partial"] == 0 and findings_no_cite == 0)
    return {
        'verification_version': VERIFICATION_VERSION,
        'schema_errors': list(dict.fromkeys(schema_errors)),
        'numeric_claims': {key: value for key, value in numeric_chain.items() if key != 'problems'},
        'financial_facts': {'verified': len(numeric_chain['verified_fact_ids']), 'fact_ids': numeric_chain['verified_fact_ids']},
        "citations": {"total": sum(counts.values()), **counts},
        "calculations": calc_stats,
        "calculation_counts": calc_inventory,
        "data_citations": {"total": sum(data_counts.values()), **data_counts},
        "result_mismatches": value_mismatches,
        "table_without_citations": table_without_citations,
        "model_evidence_assessments": model_assessments,
        "comparison_warnings": comparison_warnings,
        "findings_without_citations": findings_no_cite,
        "problems": problems,
        "has_evidence": counts["verified"] + data_counts["verified"] + len(numeric_chain['verified_fact_ids']) > 0,
        "all_citations_verified": all_citations_verified,
        "all_checks_passed": all_citations_verified and not problems and calc_stats["missing"] == 0
                             and not any(warning["blocking"] for warning in comparison_warnings),
        "note": "核验确认引用定位、事实数字与维度绑定、计算可重放，以及全部可见数值主张与登记事实一致；"
                "普通引用存在不代表财务数值已核验。未判断证据是否充分支持所有财务含义，不保证分析结论正确",
    }
