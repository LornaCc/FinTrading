from contextlib import nullcontext
"""任务执行 Harness：单 Agent 工具调用循环 + 状态机 + 事件 + 限额。

状态：waiting → running → succeeded | failed | cancelled | timed_out | interrupted（重启遗留）
取消是协作式的：在每次模型调用与工具调用前检查取消标记，取消后不再发起新调用。
"""
import json
from copy import deepcopy
import threading
import time
import traceback

from ..config import Settings, get_settings
from ..db import add_event, connect, db_conn, utcnow_iso
from ..providers import build_provider_registry
from ..research_store import get_job_scope, list_financial_records
from ..model.adapter import (ModelAdapter, ModelError, ModelDeadlineExceeded,
                             ModelNotConfigured, TransientModelError,
                             build_adapter)
from . import prompts as prompts_mod
from . import report as report_mod
from . import verify as verify_mod
from .accounting import account_usage, pricing_snapshot
from .evidence_review import build_review_messages, parse_review_response
from .execution_scope import execution_scope_message
from .numeric_chain import visible_claims
from .context import ContextError, compact_tools, model_result
from .tools import TOOL_SCHEMAS, ToolContext, run_tool, summarize_tool_result, get_tool_schemas


class JobCancelled(Exception):
    pass


class JobTimeout(Exception):
    pass


class JobFatal(Exception):
    pass


def _set_status(conn, job_id: str, status: str, **fields) -> None:
    sets = ["status=?"]
    vals = [status]
    for k, v in fields.items():
        sets.append(f"{k}=?")
        vals.append(v)
    conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", (*vals, job_id))


def _load_job(conn, job_id):
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def _check_cancel(conn, job_id) -> None:
    row = conn.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row and row["cancel_requested"]:
        raise JobCancelled()


def _cancel_requested(conn, job_id) -> bool:
    row = conn.execute("SELECT cancel_requested FROM jobs WHERE id=?",
                       (job_id,)).fetchone()
    return bool(row and row["cancel_requested"])


def _mark_cancelled(conn, job_id) -> None:
    _set_status(conn, job_id, "cancelled", finished_at=utcnow_iso(), error="用户取消")
    add_event(conn, job_id, "job", "cancelled",
              "任务已取消（取消优先于调用报错）")
    conn.commit()


def _apply_cutoff(conn, job) -> tuple[list, list[str]]:
    """按信息截止日期过滤来源；返回（可用来源行, 范围提示）。"""
    return get_job_scope(conn, job['id'])


def _report_time_reserve(settings) -> float:
    """研究取证留出四分之一总时限收尾，长任务最多预留 90 秒。"""
    return min(90.0, max(0.0, settings.total_timeout) * 0.25)


def _refresh_execution_scope(conn, job_id, messages):
    """Replace one backend snapshot; preserve user intent and tool-call pairs."""
    snapshot = execution_scope_message(conn, job_id)
    prefix = '[execution_scope_snapshot]\n'
    messages[:] = [message for message in messages
                   if not (message.get('role') == 'system'
                           and str(message.get('content') or '').startswith(prefix))]
    # Keep the fixed system instructions first. The data envelope must not
    # interrupt an assistant tool-call batch and its corresponding tool replies.
    position = 1 if messages and messages[0].get('role') == 'system' else 0
    messages.insert(position, snapshot)


def compute_scope(conn, source_ids: list[str], cutoff_date: str | None):
    """按信息截止日期过滤来源；返回（ready 来源行, 范围提示）。"""
    rows = [r for r in (
        conn.execute(
            f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(source_ids))})",
            source_ids).fetchall()
    )]
    notes: list[str] = []
    ready = [r for r in rows if r["status"] == "ready"]
    if cutoff_date:
        kept, excluded = [], []
        for r in ready:
            if r["publish_date"] and r["publish_date"] > cutoff_date:
                excluded.append(r)
            else:
                kept.append(r)
        if excluded:
            notes.append("已排除明确晚于截止日期的材料：" +
                         "、".join(f"{r['id']}（{r['name']}，{r['publish_date']}）" for r in excluded))
        unknown = [r for r in kept if not r["publish_date"]]
        if unknown:
            notes.append("以下材料发布日期未知，无法按截止日期过滤，引用时需在限制中说明：" +
                         "、".join(r["id"] for r in unknown))
        ready = kept
    return ready, notes


from ..business_clock import runtime_clock


@runtime_clock
def run_job(job_id: str, settings: Settings | None = None,
            adapter: ModelAdapter | None = None, registry=None, *, runtime=None) -> None:
    """在独立线程中执行一个研究任务。adapter 仅供测试注入，生产走 build_adapter。"""
    settings = settings or get_settings()
    conn = connect(settings.db_path)
    try:
        job = _load_job(conn, job_id)
        if job is None:
            return
        started = time.monotonic()
        # SQLite 原子领取；并发启动或正在运行的任务只能有一个执行者。
        claim = conn.execute(
            "UPDATE jobs SET status='running', started_at=?, error=NULL"
            " WHERE id=? AND status='waiting' AND cancel_requested=0",
            (utcnow_iso(), job_id))
        conn.commit()
        if claim.rowcount != 1:
            return
        add_event(conn, job_id, "job", "started",
                  f"任务启动：{job['question'][:80]}")
        conn.commit()

        try:
            def record_attempt(event):
                if event["name"] == "request_started":
                    _check_cancel(conn, job_id)
                name = event["name"]
                descriptions = {
                    "request_started": f"模型请求第 {event.get('attempt')} 次尝试",
                    "attempt_failed": f"模型请求第 {event.get('attempt')} 次尝试失败",
                    "retry": f"将在 {event.get('backoff_seconds', 0):g} 秒后重试模型请求",
                }
                add_event(conn, job_id, "model", name, descriptions[name],
                          level="warning" if name == "attempt_failed" else "info",
                          detail=event, duration_ms=event.get("duration_ms"))
                conn.commit()

            if runtime is not None:
                runtime.check()
                if runtime.job_id != job_id:
                    raise JobFatal('runtime job identity mismatch')
                if adapter is not None or registry is not None:
                    raise JobFatal('runtime factories cannot be mixed with direct dependency injection')
                adapter = runtime.make_adapter(settings, record_attempt)
            if adapter is None:
                adapter = build_adapter(settings, record_attempt)
            job = _load_job(conn, job_id)
            research_mode = job['mode'] == 'research'
            report_reserve = _report_time_reserve(settings)
            tool_deadline = started + settings.total_timeout - report_reserve

            def provider_event(event):
                _check_cancel(conn, job_id)
                if time.monotonic() >= started + settings.total_timeout:
                    raise JobTimeout()
                status = event.get('status', 'unknown')
                if status == 'started':
                    conn.execute('UPDATE jobs SET provider_requests=provider_requests+1 WHERE id=?', (job_id,))
                credits = (event.get('usage') or {}).get('credits')
                if isinstance(credits, (int, float)) and not isinstance(credits, bool):
                    conn.execute('UPDATE jobs SET search_credits=search_credits+? WHERE id=?', (credits, job_id))
                add_event(conn, job_id, 'provider', status,
                          f"{event.get('provider')} 请求{status}（第 {event.get('attempt', 0)} 次尝试）",
                          level='error' if status == 'failed' else 'info', detail=event,
                          duration_ms=int(event.get('elapsed_ms') or 0))
                conn.commit()

            if research_mode and registry is None:
                registry = (runtime.make_registry(settings, tool_deadline, provider_event) if runtime is not None
                            else build_provider_registry(settings, deadline=tool_deadline, on_event=provider_event))
            if research_mode and not any(c['available'] for c in registry.capabilities()):
                raise JobFatal('研究来源未配置：请设置 SEC_USER_AGENT、SEARCH_API_KEY，或安装并启用国内数据扩展')
            sources, scope_notes = _apply_cutoff(conn, job)
            if not sources and not research_mode:
                raise JobFatal(
                    "任务没有可用材料（缺失、不可读，或全部被截止日期排除）。"
                    "请先在“材料”页上传/导入可读材料后重新创建任务。")

            snapshot = pricing_snapshot(settings)
            conn.execute("UPDATE jobs SET scope_note=?, model_name=?, price_snapshot_json=?,"
                         " cost_currency=?, cost_note=? WHERE id=?",
                         ("\n".join(scope_notes),
                          settings.model_name or getattr(adapter, "name", ""),
                          json.dumps(snapshot, ensure_ascii=False) if snapshot else None,
                          snapshot["currency"] if snapshot else None,
                          "尚无 API 用量记录" if snapshot else "未配置完整价目，不生成费用数字",
                          job_id))
            conn.commit()

            system_prompt = prompts_mod.build_system_prompt(job, sources, scope_notes,
                                                           settings=settings, registry=registry)
            user_prompt = job["question"]
            if job["dimensions"]:
                user_prompt += f"\n\n请重点比较以下维度：{job['dimensions']}"
            messages: list[dict] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            ctx = ToolContext(settings.db_path, job_id,
                              [s["id"] for s in sources], settings.read_budget,
                              settings=settings, registry=registry if research_mode else None,
                              deadline=tool_deadline, context_deadline=started + settings.total_timeout,
                              runtime=runtime)
            add_event(conn, job_id, 'research', 'planning',
                      '确认研究对象、期间与可用来源；按缺口选择工具' if research_mode else '在所选材料中定位证据',
                      detail={'mode': job['mode'], 'subjects': json.loads(job['subjects_json']),
                              'period_start': job['period_start'], 'period_end': job['period_end'],
                              'budgets': {'max_steps': settings.max_steps, 'max_sources': settings.max_sources,
                                          'read_chunks': settings.read_budget, 'total_seconds': settings.total_timeout,
                                          'report_reserve_seconds': report_reserve,
                                          'provider_requests': settings.provider_max_requests,
                                          'provider_response_bytes': settings.provider_max_bytes}})
            conn.commit()

            report = _agent_loop(conn, settings, adapter, job_id, messages, ctx, started)
            report = _review_and_repair_report(conn, settings, adapter, job_id, report, ctx, started)
            _finish_with_report(conn, settings, job_id, report, deadline=started + settings.total_timeout,
                                runtime=runtime)
        except JobCancelled:
            _set_status(conn, job_id, "cancelled", finished_at=utcnow_iso(),
                        error="用户取消")
            add_event(conn, job_id, "job", "cancelled", "任务已取消", level="info")
            conn.commit()
        except JobTimeout:
            _set_status(conn, job_id, "timed_out", finished_at=utcnow_iso(),
                        error=f"超过任务总时限 {settings.total_timeout:.0f} 秒")
            add_event(conn, job_id, "job", "timed_out", "任务超时结束", level="error")
            conn.commit()
        except ModelNotConfigured as e:
            _set_status(conn, job_id, "failed", finished_at=utcnow_iso(), error=str(e))
            add_event(conn, job_id, "job", "failed", str(e), level="error")
            conn.commit()
        except (ModelError, JobFatal) as e:
            if _cancel_requested(conn, job_id):
                _mark_cancelled(conn, job_id)
            else:
                _set_status(conn, job_id, "failed", finished_at=utcnow_iso(), error=str(e))
                add_event(conn, job_id, "job", "failed", str(e)[:300], level="error")
                conn.commit()
        except TransientModelError as e:
            msg = f"模型服务临时不可用（已重试仍失败）：{e}"
            if _cancel_requested(conn, job_id):
                _mark_cancelled(conn, job_id)
            else:
                _set_status(conn, job_id, "failed", finished_at=utcnow_iso(), error=msg)
                add_event(conn, job_id, "job", "failed", msg, level="error")
                conn.commit()
        except Exception as e:  # 兜底：任何异常都让任务落到 failed 而不是悬挂
            if _cancel_requested(conn, job_id):
                _mark_cancelled(conn, job_id)
            else:
                _set_status(conn, job_id, "failed", finished_at=utcnow_iso(),
                            error=f"{type(e).__name__}: {e}")
                add_event(conn, job_id, "job", "failed",
                          f"未预期异常：{type(e).__name__}: {e}",
                          level="error", detail={"trace": traceback.format_exc()[-2000:]})
                conn.commit()
    finally:
        conn.close()


def _agent_loop(conn, settings, adapter, job_id, messages, ctx, started) -> dict:
    final_forced = False
    time_final_forced = False
    time_prompt_added = False
    tool_count = 0
    reserve = _report_time_reserve(settings)
    deadline = started + settings.total_timeout

    def reserve_reached():
        return reserve > 0 and deadline - time.monotonic() <= reserve

    def force_time_final():
        nonlocal final_forced, time_final_forced
        final_forced = True
        if time_final_forced:
            return
        time_final_forced = True
        add_event(conn, job_id, 'research', 'report_time_reserve',
                  '检索时限已到，停止工具调用，整理已有证据并核验部分报告', level='warning',
                  detail={'remaining_seconds': max(0.0, deadline - time.monotonic()),
                          'report_reserve_seconds': reserve, 'tool_steps': tool_count})
        conn.commit()

    def append_time_prompt():
        nonlocal time_prompt_added
        if time_prompt_added:
            return
        time_prompt_added = True
        messages.append({'role': 'user', 'content':
            '检索时间预算已用尽，剩余时间保留给报告生成与核验。立即基于已有登记原文、金融数据及真实计算记录'
            '输出最终报告 JSON，不再调用任何工具。资料不足也须输出真实的部分报告：未获得的全文、尚无原文支持的'
            '经营变化原因、未执行的计算分别列入 missing，检索失败或时限原因列入 limitations。'
            '只有摘要时明确说明仅分析摘要，不能把摘要当作已阅读全文；没有证据时明确无法判断，不编造数字、来源或原因。'})

    def finish_report(data):
        report = report_mod.normalize_report(data, _question(conn, job_id))
        if time_final_forced:
            report['limitations'].append('检索时间预算已用尽，本报告基于截止时已取得的证据收尾。')
            report['missing'].append('未完成的补充取证因检索时限已到而停止，尚未取得的材料和未执行的计算仍不能补全。')
        return report

    for step in range(settings.max_steps):
        _check_cancel(conn, job_id)
        if time.monotonic() >= deadline:
            raise JobTimeout()
        if reserve_reached():
            force_time_final()
        if time_final_forced:
            append_time_prompt()

        tools = None if final_forced else get_tool_schemas(ctx)
        _refresh_execution_scope(conn, job_id, messages)
        try:
            compact_tools(ctx, messages)
        except ContextError as error:
            raise JobFatal(str(error)) from None
        resp = _model_call(conn, settings, adapter, job_id, messages, tools, started,
                           final_forced=final_forced)
        tool_calls = resp.message.get("tool_calls") or []

        if tool_calls:
            messages.append({"role": "assistant",
                             "content": resp.message.get("content") or "",
                             "tool_calls": tool_calls})
            for tc in tool_calls:
                _check_cancel(conn, job_id)
                if time.monotonic() >= deadline:
                    raise JobTimeout()
                if reserve_reached():
                    force_time_final()
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args_json = fn.get("arguments")
                phase = ('analyzing' if name in {'calculate', 'calculate_difference'} else 'retrieving')
                add_event(conn, job_id, 'research', phase, f'执行 {name}', detail={'tool': name})
                conn.commit()
                t0 = time.monotonic()
                if time_final_forced:
                    payload = {"ok": False, "error": {
                        "code": "TIME_BUDGET_EXCEEDED",
                        "message": "检索时间预算已用尽，停止工具调用并基于已有证据输出部分报告"},
                        "budget": {"remaining_seconds": max(0.0, deadline - time.monotonic()),
                                   "report_reserve_seconds": reserve}}
                elif tool_count >= settings.max_steps or final_forced:
                    payload = {"ok": False, "error": {
                        "code": "STEP_BUDGET_EXCEEDED",
                        "message": "工具调用预算已用尽，请基于已有信息输出最终报告"}}
                else:
                    payload = run_tool(ctx, name, args_json)
                    tool_count += 1
                    conn.execute("UPDATE jobs SET tool_steps = tool_steps + 1 WHERE id=?",
                                 (job_id,))
                dur = int((time.monotonic() - t0) * 1000)
                add_event(conn, job_id, "tool", name, summarize_tool_result(payload),
                          level="info" if payload.get("ok") else "error",
                          duration_ms=dur,
                          detail={"args": (args_json or "")[:4000],
                                  "tool_call_id": tc.get('id'),
                                  "source_ids": [r.get('source_id') for r in payload.get('results', [])
                                                 if isinstance(r, dict) and r.get('source_id')],
                                  "data_ids": [r.get('data_id') for r in payload.get('records', [])
                                               if isinstance(r, dict)],
                                  "ok": bool(payload.get("ok")),
                                  **({"search_trace": payload["search_trace"]}
                                     if name == "search_documents" and "search_trace" in payload else {})})
                conn.commit()
                try:
                    visible_result = model_result(ctx, name, payload)
                except ContextError as error:
                    raise JobFatal(str(error)) from None
                messages.append({"role": "tool", "tool_call_id": tc.get("id"), 'name': name,
                                 "content": json.dumps(visible_result, ensure_ascii=False)})
            if time_final_forced:
                # All tool_call IDs above receive a reply, including a batch cut short at the reserve boundary.
                append_time_prompt()
            elif tool_count >= settings.max_steps:
                final_forced = True
                messages.append({"role": "user", "content":
                                 "工具调用预算已用尽。请立即输出最终报告 JSON，不要再调用工具。"})
            elif ctx.registry is not None:
                remaining = settings.max_steps - tool_count
                messages.append({'role': 'user', 'content':
                    f'执行预算提示：已用 {tool_count}/{settings.max_steps} 个工具调用，还剩 {remaining} 个。'
                    '研究问题要求的比率、同比等派生数值应在取到输入后立即 calculate，优先于重复检索。'
                    '最后几步留给必要计算；已经有可引用原文时不要继续重复读取。'
                    '未执行计算的结果只能标为缺失，不能自行推算数字写进表格或摘要。'})
            if ctx.read_count >= settings.read_budget:
                messages.append({"role": "user",
                                 "content": "系统提示：材料读取量已接近/达到上限。"
                                            "请停止继续检索，基于已有信息输出最终报告 JSON。"})
            continue

        content = resp.message.get("content") or ""
        report = report_mod.extract_final_json(content)
        if report is not None:
            # 取消可能发生在本次模型调用期间：接受报告前再查一次
            _check_cancel(conn, job_id)
            return finish_report(report)
        if final_forced:
            raise JobFatal("模型最终输出无法解析为报告 JSON，任务失败")
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user",
                         "content": "以上内容不是合法的最终报告 JSON。请立即输出最终报告："
                                    "只输出一个 ```json 代码块，结构遵循 reporting skill，"
                                    "不要再调用工具。"})
        final_forced = True

    # 工具步数耗尽：给一次不带工具的收尾机会
    _check_cancel(conn, job_id)
    add_event(conn, job_id, "job", "budget",
              f"已达最大工具步数（{settings.max_steps}），要求模型立即输出最终报告")
    conn.commit()
    messages.append({"role": "user",
                     "content": f"已达最大工具步数（{settings.max_steps}）。请立即基于已有信息"
                                "输出最终报告 JSON，不要再调用工具；资料不足之处写入 missing/limitations。"})
    _refresh_execution_scope(conn, job_id, messages)
    try:
        compact_tools(ctx, messages)
    except ContextError as error:
        raise JobFatal(str(error)) from None
    resp = _model_call(conn, settings, adapter, job_id, messages, None, started,
                       final_forced=True)
    report = report_mod.extract_final_json(resp.message.get("content") or "")
    if report is None:
        raise JobFatal(f"工具步数耗尽且模型未能在收尾轮产出合法报告 JSON")
    _check_cancel(conn, job_id)
    return finish_report(report)


def _question(conn, job_id) -> str:
    return _load_job(conn, job_id)["question"]


def _append_record_scope_notes(conn, job_id, report):
    """使用范围外的同比基期必须在报告中披露，不能被默认查询期间遮蔽。"""
    serialized = json.dumps(report, ensure_ascii=False)
    referenced_inputs = set()
    for calc in conn.execute('SELECT id,input_evidence_json FROM calculations WHERE job_id=?', (job_id,)):
        if calc['id'] in serialized:
            for origin in json.loads(calc['input_evidence_json'] or '{}').values():
                if isinstance(origin, dict) and origin.get('data_id'):
                    referenced_inputs.add(origin['data_id'])
    notes = report.setdefault('question_scope', {}).setdefault('scope_notes', [])
    for record in list_financial_records(conn, job_id):
        if record.get('outside_requested_period') and (record['data_id'] in serialized or record['data_id'] in referenced_inputs):
            note = (f"引用记录 {record['data_id']} 的实际期间 {record.get('period_start') or '未知'}"
                    f" 至 {record.get('period_end') or '未知'} 在请求期间之外，作为补充或同比基期使用。")
            if note not in notes:
                notes.append(note)


def _repair_reference_type_errors(conn, job_id, candidate):
    """Reject known cross-type references without guessing from ID prefixes.

    Unknown or foreign IDs still go through ordinary report verification. This
    gate only prevents a repair from relabeling this job's saved evidence.
    """
    registered = {}
    for field, table, column in (('fact_id', 'financial_facts', 'id'),
                                 ('data_id', 'financial_records', 'data_id'),
                                 ('calc_id', 'calculations', 'id')):
        for row in conn.execute(f'SELECT {column} FROM {table} WHERE job_id=?', (job_id,)):
            registered.setdefault(row[0], set()).add(field)
    errors = []

    def check(value, expected, path):
        actual = registered.get(value, set()) if isinstance(value, str) else set()
        if actual and expected not in actual:
            errors.append({'where': path, 'reference_id': value, 'expected_field': expected,
                           'registered_fields': sorted(actual), 'reason': 'saved_reference_type_mismatch'})

    def walk(node, path=''):
        if isinstance(node, dict):
            for field, value in node.items():
                target = f'{path}.{field}' if path else field
                if field in {'fact_id', 'data_id', 'calc_id'}:
                    check(value, field, target)
                elif field == 'data_citations':
                    # Inspect raw shorthand too, before normalization can drop it.
                    if isinstance(value, str):
                        check(value, 'data_id', target)
                    elif isinstance(value, list):
                        for index, item in enumerate(value, 1):
                            if isinstance(item, str):
                                check(item, 'data_id', f'{target}[{index}]')
                walk(value, target)
        elif isinstance(node, list):
            for index, item in enumerate(node, 1):
                walk(item, f'{path}[{index}]')

    walk(candidate)
    return errors


def _repair_problem_context(report, problems, diagnostics=()):
    """Carry actual target text with human-numbered diagnostic locations."""
    views = visible_claims(report)
    result = []
    for problem in problems:
        where = str(problem.get('where') or '')
        candidates = [view for view in views if where == view['where']
                      or where.startswith(view['where'] + '.')]
        view = max(candidates, key=lambda item: len(item['where']), default=None)
        result.append({**problem, 'array_index_base': 1,
                       'target': {key: view.get(key) for key in ('where', 'text', 'claim_ids')}
                                 if view else None})
        observed = [item for item in diagnostics if item.get('where') == where]
        if observed:
            result[-1]['observations'] = observed[:20]
    return result


def _review_and_repair_report(conn, settings, adapter, job_id, report, ctx, started):
    """Get semantic feedback before spending the last shared repair request."""
    from .task_contract import task_contract
    from .semantic_feedback import refine_report, _repair_calls, MAX_SHARED_REPAIR_CALLS
    report = _repair_report(conn, settings, adapter, job_id, report, started, 1)
    _append_record_scope_notes(conn, job_id, report)
    report['task_contract'] = task_contract(_question(conn, job_id))
    report['semantic_review'] = _review_evidence(conn, settings, adapter, job_id, report, started)
    sources, _ = get_job_scope(conn, job_id)
    program = verify_mod.verify_report(settings.db_path, job_id, [source['id'] for source in sources], report)
    if not program.get('all_checks_passed') and report['semantic_review'].get('status') == 'completed':
        revised = _repair_report(conn, settings, adapter, job_id, report, started, 1, report['semantic_review'])
        if revised is not report:
            _append_record_scope_notes(conn, job_id, revised)
            revised['task_contract'] = report['task_contract']
            revised['semantic_review'] = _review_evidence(
                conn, settings, adapter, job_id, revised, started, previous_review=report['semantic_review'])
            report = revised
    rounds = []
    for _ in range(MAX_SHARED_REPAIR_CALLS):
        revised, feedback = refine_report(conn, settings, adapter, job_id, report, ctx, started)
        rounds.append(feedback)
        if not feedback.get('changed'):
            break
        revised['task_contract'] = report['task_contract']
        revised['semantic_review'] = _review_evidence(
            conn, settings, adapter, job_id, revised, started,
            previous_review=report['semantic_review'],
            supplemental_citations={**report['semantic_review'].get('supplemental_citations', {}),
                                    **feedback.get('review_citations', {})})
        report = revised
        if (report['semantic_review'].get('status') != 'completed'
                or not any(check.get('status') in {'insufficient', 'contradicts'}
                           for check in report['semantic_review'].get('checks', []))
                or _repair_calls(conn, job_id) >= MAX_SHARED_REPAIR_CALLS):
            break
    report['semantic_feedback'] = {**rounds[-1], 'rounds': rounds,
        'changed': any(item.get('changed') for item in rounds),
        'model_calls': sum(item.get('model_calls', 0) for item in rounds),
        'local_tool_steps': sum(item.get('local_tool_steps', 0) for item in rounds),
        'applied_paths': list(dict.fromkeys(path for item in rounds for path in item.get('applied_paths', []))),
        'review_citations': {path: citations for item in rounds for path, citations in item.get('review_citations', {}).items()}}
    return report


def _repair_report(conn, settings, adapter, job_id, report, started, max_attempts=2, semantic_review=None):
    """最多两次修正报告格式/数值/引用；只反馈登记证据，不增加检索权限。"""
    rejected_reference_errors = []
    rejected_program_errors = []
    from .semantic_feedback import _repair_calls, MAX_SHARED_REPAIR_CALLS
    for _ in range(min(max_attempts, MAX_SHARED_REPAIR_CALLS)):
        used = _repair_calls(conn, job_id)
        if used >= MAX_SHARED_REPAIR_CALLS:
            break
        attempt = used + 1
        _check_cancel(conn, job_id)
        if started + settings.total_timeout - time.monotonic() < 5:
            break
        sources, _ = get_job_scope(conn, job_id)
        verification = verify_mod.verify_report(settings.db_path, job_id,
                                                [s['id'] for s in sources], report)
        if verification.get('all_checks_passed'):
            break
        problems = verification.get('problems') or []
        if not problems:
            break
        # Independent of the growing tool transcript: bounded evidence and actual tool records.
        review_context = build_review_messages(settings.db_path, job_id, report)[1]['content']
        calculations = [dict(r) for r in conn.execute(
            'SELECT id,expression,result,unit,numeric_version,result_metadata_json FROM calculations WHERE job_id=?', (job_id,))]
        public_fields = ('data_id', 'entity_id', 'entity_name', 'name', 'metric', 'value', 'unit', 'currency',
                         'period_start', 'period_end', 'publish_date', 'raw_tag', 'metric_scope')
        serialized = json.dumps(report, ensure_ascii=False)
        records = [{key: record[key] for key in public_fields if key in record}
                   for record in list_financial_records(conn, job_id)
                   if record['data_id'] in serialized][:50]
        from ..financial_facts import get_financial_fact
        facts = [get_financial_fact(conn, job_id, row['id']) for row in conn.execute(
            'SELECT id FROM financial_facts WHERE job_id=?', (job_id,)) if row['id'] in serialized]
        facts = [{key: fact[key] for key in ('fact_id', 'value', 'value_text', 'unit', 'currency', 'entity', 'metric',
                  'period_start', 'period_end', 'source_id', 'chunk_id', 'status', 'reason') if key in fact} for fact in facts[:50] if fact]
        add_event(conn, job_id, 'research', 'report_repair',
                  f'报告第 {attempt} 次修正：发现 {len(problems)} 个引用或数值问题',
                  level='warning', detail={'attempt': attempt, 'problems': problems[:50]})
        conn.commit()
        messages = [
            {'role': 'system', 'content': prompts_mod.load_skills() + '''\n请修正给定研究报告，输出完整报告 JSON。
只使用下方登记证据和计算，不调用工具、不构造 ID 或数值。每条数值发现只描述一个可核对的 result_value；多指标拆分为多条发现。
核验where使用从1开始的位置编号：key_findings[2]指第二条发现，不是JSON数组下标2。verification_problems的target给出实际目标原文和claim_ids，按该原文定位修复，不要改错相邻项。
semantic_problems是先前独立语义复核的未解决问题，本次同时修正这些位置及程序问题。保留所问事实、数字和真实缺口；把缺乏执行证明的保证收窄到后端库存或报告实际引用能证明的范围，不把未登记等同从未发生。不能自行将复核意见改成supports；修正后的报告仍需独立复核。
observations列出校验器实际识别的observed与绑定证据expected及对应amount；它是定位诊断，不是新增事实。实体误识别时将目标句写成登记实体、明确期间、指标、金额的简短句，计算说明另句表达；不改证据或数值来迎合解析器。
只修改列出的问题及其直接依赖，保持其他已核验字段，不扩写新发现或把两笔原值合并成新的复合句。missing只说明当前证据不足以完成的所问事项，不叙述修复历史或声称“某结论已删除”；无原文依据的非必答附加结论不得继续保留。
FinancialFact 使用 claims[].fact_id 绑定真实fact_id，展示位置使用 claim_id/claim_ids/summary_claim_ids；不能把fact_id填入data_id或data_citations。FinancialRecord 使用真实data_id/data_citations；计算使用真实calc_id。三类ID禁止互换，即使其数值相同。
FinancialRecord 的 data_citations 必须为 [{"data_id":"真实data_id"}] 对象数组，不能使用字符串数组。金额value/result_value采用精确十进制字符串，不含单位/注释，不经过float。
展示值可用登记计算元数据中display_value/display_unit，精度和舍入必须与记录一致；否则保留精确result/unit或严格等价同币种单位。普通除法不转换单位，不得自行把元改成亿元。
数值单元格保留对应claim_id：文档事实绑定含fact_id的claim即可，不必新增data_citations；供应商记录绑定含data_id的claim或真实data_citations；计算绑定含calc_id的claim并保留真实calc_id。日期和期间沿用其真实事实或记录的绑定类型，不能改换ID类型。文本口径说明用原文citations，不把文本value当作财务数字data值。缺证据的断言删除或写入 missing。
若某比率/同比尚无真实calc_id，将结果改为“—（未计算）”并列入missing；不能保留“未经核验的推算数字”。
不得删掉有效比较数据以规避问题。按schema_version="3"保留claims和summary_claim_ids/claim_ids/cell.claim_id；FinancialFact仅verified可用。不能为pending事实编造替代事实或ID。摘要、表格标题备注、missing/limitations里的数字同样须绑定，无法绑定则去掉数字并明确缺失。不要自填 semantic_review，独立核查由系统完成。'''},
            {'role': 'user', 'content': json.dumps({
                'report': report, 'verification_problems': _repair_problem_context(
                    report, problems[:50], verification.get('numeric_claims', {}).get('diagnostics', [])),
                'semantic_problems': _repair_problem_context(report, [
                    check for check in (semantic_review or {}).get('checks', [])
                    if check.get('status') in {'insufficient', 'contradicts'}][:50]),
                'calculations': calculations[:50], 'financial_records': records, 'financial_facts': facts,
                'registered_evidence': review_context,
                'execution_scope_snapshot': execution_scope_message(conn, job_id)['content'],
                'previous_candidate_reference_errors': rejected_reference_errors,
                'previous_candidate_program_regressions': rejected_program_errors,
            }, ensure_ascii=False)},
        ]
        try:
            response = _model_call(conn, settings, adapter, job_id, messages, None, started,
                                   final_forced=True, budget_phase='report_repair')
        except (ModelError, TransientModelError) as error:
            add_event(conn, job_id, 'research', 'report_repair_failed',
                      '报告修正调用失败，保留报告及未通过的核验', level='warning',
                      detail={'error_type': type(error).__name__})
            conn.commit()
            break
        candidate = report_mod.extract_final_json(response.message.get('content') or '')
        if candidate is None:
            add_event(conn, job_id, 'research', 'report_repair_failed',
                      '修正报告不是有效 JSON，保留原报告', level='warning')
            conn.commit()
            break
        rejected_reference_errors = _repair_reference_type_errors(conn, job_id, candidate)
        if rejected_reference_errors:
            add_event(conn, job_id, 'research', 'report_repair_candidate_rejected',
                      '修正候选混用了已登记证据的ID类型，保留原报告和候选轨迹', level='warning',
                      detail={'attempt': attempt, 'reasons': rejected_reference_errors,
                              'candidate': candidate, 'raw_model_content': response.message.get('content') or ''})
            conn.commit()
            continue
        candidate = report_mod.normalize_report(candidate, _question(conn, job_id))
        if (report.get('comparison') or {}).get('rows') and not (candidate.get('comparison') or {}).get('rows'):
            candidate['comparison'] = report['comparison']
            add_event(conn, job_id, 'research', 'report_repair_incomplete',
                      '修正遗漏比较表，保留原表继续核验', level='warning')
            conn.commit()
        candidate_verification = verify_mod.verify_report(settings.db_path, job_id,
                                                          [source['id'] for source in sources], candidate)
        old_problem_keys = {json.dumps(problem, ensure_ascii=False, sort_keys=True) for problem in problems}
        rejected_program_errors = [problem for problem in candidate_verification.get('problems', [])
                                   if json.dumps(problem, ensure_ascii=False, sort_keys=True) not in old_problem_keys]
        if rejected_program_errors:
            add_event(conn, job_id, 'research', 'report_repair_regression_rejected',
                      '修正候选引入新的程序问题，保留上一份报告与原始候选', level='warning',
                      detail={'attempt': attempt, 'new_problems': rejected_program_errors,
                              'candidate': candidate, 'raw_model_content': response.message.get('content') or ''})
            conn.commit()
            continue
        candidate_problem_keys = {json.dumps(problem, ensure_ascii=False, sort_keys=True)
                                  for problem in candidate_verification.get('problems', [])}
        if candidate_problem_keys == old_problem_keys:
            add_event(conn, job_id, 'research', 'report_repair_no_progress',
                      '修正未减少程序问题，保留原报告并将剩余额度留给独立语义反馈', level='warning',
                      detail={'attempt': attempt, 'problems': problems, 'candidate': candidate,
                              'raw_model_content': response.message.get('content') or ''})
            conn.commit()
            break
        report = candidate
    return report


def _review_evidence(conn, settings, adapter, job_id, report, started, *, previous_review=None,
                     supplemental_citations=None):
    """逐批核查每个真实语义位置；完成覆盖与证据支持是不同结果。"""
    from .evidence_review import build_review_batches, review_evidence_fingerprint
    findings = visible_claims(report)
    note = '模型依据已取得的证据复核论点，不构成外部真实性保证'
    _check_cancel(conn, job_id)
    plan = build_review_batches(settings.db_path, job_id, report,
                                supplemental_citations=supplemental_citations)
    result = {key: value for key, value in plan.items() if key != 'batches'}
    result.update({'status': 'failed', 'checks': list(plan.get('deterministic_checks', [])),
                   'note': note, 'review_batches': [], 'evidence_fingerprints': {}})
    semantic_indices = set(plan['semantic_claim_indices'])
    previous_review = previous_review if isinstance(previous_review, dict) else {}
    previous_checks = {check.get('finding_index'): check for check in previous_review.get('checks', [])
                       if isinstance(check, dict) and check.get('status') == 'supports'}
    # A support can be reused only for identical text, binding and actual visible
    # evidence. Execution inventories changing after a read invalidate their hash.
    batches = []
    reused = []
    for original in plan['batches']:
        batch = deepcopy(original)
        payload = json.loads(batch['messages'][1]['content'])
        pending = []
        for item in payload['findings']:
            fingerprint = review_evidence_fingerprint(
                item, payload, plan.get('version'), batch['messages'][0]['content'])
            index = item['global_finding_index']
            result['evidence_fingerprints'][str(index)] = fingerprint
            previous = previous_checks.get(index)
            if (previous and previous.get('where') == item['where']
                    and previous_review.get('evidence_fingerprints', {}).get(str(index)) == fingerprint):
                retained = {**previous, 'reused_unchanged_evidence': True}
                result['checks'].append(retained)
                reused.append(retained)
            else:
                pending.append(item)
        if not pending:
            continue
        payload['findings'] = [{**item, 'finding_index': pos} for pos, item in enumerate(pending, 1)]
        payload['requested_indices'] = list(range(1, len(pending) + 1))
        batch['global_indices'] = [item['global_finding_index'] for item in pending]
        batch['messages'][1]['content'] = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        batch['context_chars'] = len(json.dumps(batch['messages'], ensure_ascii=False, separators=(',', ':')))
        batches.append(batch)

    def finish(reason=None):
        reviewed = {check['finding_index'] for check in result['checks']}
        result['checks'].sort(key=lambda check: check['finding_index'])
        result['missing_indices'] = sorted(semantic_indices - reviewed)
        result['status'] = ('completed' if not result['missing_indices'] and semantic_indices
                            else 'partial' if reviewed else 'skipped' if not semantic_indices else 'failed')
        result['coverage'] = {'visible_items': len(findings), 'semantic_items': len(semantic_indices),
                              'reviewed_semantic_items': len(reviewed),
                              'not_applicable_items': len(plan['not_applicable_indices']),
                              'missing_semantic_items': len(result['missing_indices'])}
        if reason:
            result['reason'] = reason
        return result

    no_analysis = not report.get('key_findings') and not report.get('claims') and not any(
        __import__('re').search(r'\d', finding['text']) for finding in findings)
    if not findings or (no_analysis and not result['checks']) or (
            started + settings.total_timeout - time.monotonic() < 5 and not result['checks']):
        result = finish('无可复核分析或剩余时限不足，未执行独立复核')
        if not result['checks']:
            result['status'] = 'skipped'
        return result
    if result['checks']:
        add_event(conn, job_id, 'research', 'evidence_review_deterministic',
                  '保存有限结构核对及证据未变化的既有支持；不升级缺失意见',
                  detail={'deterministic_checks': plan.get('deterministic_checks', []), 'reused_checks': reused})
        conn.commit()
    add_event(conn, job_id, 'research', 'evidence_review', '分批独立复核全部语义主张与实际证据的对应关系',
              detail={'visible_items': len(findings), 'semantic_items': len(semantic_indices),
                      'not_applicable_items': len(plan['not_applicable_indices']),
                      'planned_batches': len(batches), 'unbatchable_items': len(plan['unbatchable_items'])})
    conn.commit()
    for batch in batches:
        _check_cancel(conn, job_id)
        if started + settings.total_timeout - time.monotonic() < 5:
            return finish('剩余时限不足，保留已完成批次及全部未复核语义位置')
        batch_result = {'batch_index': batch['batch_index'], 'global_indices': batch['global_indices'],
                        'context_chars': batch['context_chars'], 'status': 'failed',
                        'missing_indices': batch['global_indices'][:]}
        result['review_batches'].append(batch_result)
        try:
            response = _model_call(conn, settings, adapter, job_id, batch['messages'], None, started,
                                   final_forced=True, budget_phase='semantic_review')
            parsed = parse_review_response(response.message.get('content') or '', len(batch['global_indices']))
        except (ModelError, TransientModelError, JobTimeout) as error:
            batch_result['error_type'] = type(error).__name__
            add_event(conn, job_id, 'research', 'evidence_review_failed',
                      '独立模型复核批次未完成，保留已完成判断及未复核位置', level='warning',
                      detail={'batch_index': batch['batch_index'], 'error_type': type(error).__name__})
            conn.commit()
            return finish('模型证据复核调用失败，保留已完成批次；未返回结果不代表证据支持')
        batch_result['status'] = parsed['status']
        batch_result['missing_indices'] = [batch['global_indices'][index - 1] for index in parsed['missing_indices']]
        if parsed.get('error'):
            batch_result['error'] = parsed['error']
        for check in parsed.get('checks') or []:
            global_index = batch['global_indices'][check['finding_index'] - 1]
            result['checks'].append({**check, 'finding_index': global_index,
                                     'where': findings[global_index - 1]['where'],
                                     'review_kind': next((item.get('review_kind') for item in plan['review_items']
                                                          if item['finding_index'] == global_index), 'financial'),
                                     'claim_ids': findings[global_index - 1]['claim_ids']})
        # A later deadline/cancellation may prevent final report submission. Keep
        # each completed batch receipt durably without changing job terminal rules.
        batch_indices = set(batch['global_indices'])
        add_event(conn, job_id, 'research', 'evidence_review_batch',
                  '独立复核批次结果已保存；完成覆盖不代表证据支持',
                  detail={**batch_result, 'checks': [check for check in result['checks']
                                                   if check['finding_index'] in batch_indices]})
        conn.commit()
    return finish()


def _chat_with_deadline(adapter, messages, tools, settings, started):
    """单次模型调用：适配器内部的重试同样受任务总时限（deadline）约束。"""
    try:
        return adapter.chat(messages, tools, timeout=settings.call_timeout,
                            deadline=started + settings.total_timeout)
    except ModelDeadlineExceeded as e:
        raise JobTimeout() from e


def _model_call(conn, settings, adapter, job_id, messages, tools, started,
                final_forced=False, budget_phase=None):
    """所有模型响应（包括预算耗尽收尾）共用用量与事件记录出口。"""
    t0 = time.monotonic()
    budget = getattr(adapter, 'budget', None)
    phase_context = (budget.phase(budget_phase) if budget_phase and hasattr(budget, 'phase') else nullcontext())
    with phase_context:
        resp = _chat_with_deadline(adapter, messages, tools, settings, started)
    duration_ms = int((time.monotonic() - t0) * 1000)
    row = _load_job(conn, job_id)
    snapshot = json.loads(row["price_snapshot_json"]) if row["price_snapshot_json"] else None
    accounting = account_usage(resp.usage, snapshot)
    call_cost = accounting["estimated_cost"]
    cumulative = call_cost
    note = accounting["note"]
    if row["model_calls"]:
        if row["estimated_cost"] is not None and call_cost is not None:
            cumulative = row["estimated_cost"] + call_cost
        else:
            cumulative = None
            if snapshot and call_cost is not None:
                note = "部分模型调用缺少完整用量，累计费用未知"
    conn.execute(
        "UPDATE jobs SET prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+?,"
        " prompt_cache_hit_tokens=prompt_cache_hit_tokens+?,"
        " prompt_cache_miss_tokens=prompt_cache_miss_tokens+?, model_calls=model_calls+?,"
        " estimated_cost=?, cost_note=? WHERE id=?",
        (accounting["prompt_tokens"], accounting["completion_tokens"],
         max(0, accounting["cache_hit_tokens"] or 0),
         max(0, accounting["cache_miss_tokens"] or 0), 1, cumulative, note, job_id))
    tool_calls = resp.message.get("tool_calls") or []
    add_event(conn, job_id, "model", "chat",
              f"模型响应（finish={resp.finish_reason}，工具调用 {len(tool_calls)} 个）",
              duration_ms=duration_ms,
              detail={"usage": resp.usage, "accounting": accounting,
                      "price_snapshot": snapshot, "final_forced": final_forced,
                      "finish_reason": resp.finish_reason,
                      "tool_calls": [tc.get("function", {}).get("name") for tc in tool_calls]})
    conn.commit()
    _check_cancel(conn, job_id)
    if time.monotonic() >= started + settings.total_timeout:
        raise JobTimeout()
    return resp


def _finish_with_report(conn, settings, job_id, report: dict, deadline=None, *, runtime=None) -> bool:
    """提交报告的唯一出口：取消/中断/重复提交一律拒绝，不覆盖任务终态。"""
    row = _load_job(conn, job_id)
    if row is None:
        return False
    if row["cancel_requested"]:
        if row["status"] == "running":
            _mark_cancelled(conn, job_id)
        add_event(conn, job_id, "report", "discarded",
                  "报告在取消请求之后才返回，已丢弃，不提交")
        conn.commit()
        return False
    if row["status"] != "running":
        add_event(conn, job_id, "report", "discarded",
                  f"任务已处于终态 {row['status']}，丢弃迟到的报告（不重复提交）")
        conn.commit()
        return False
    if deadline is not None and time.monotonic() >= deadline:
        raise JobTimeout()
    if runtime is not None:
        runtime.check()
    sources, scope_notes = get_job_scope(conn, job_id)
    source_ids = [source["id"] for source in sources]
    scope = report.setdefault("question_scope", {})
    notes = scope.setdefault("scope_notes", [])
    for note in scope_notes:
        if note not in notes:
            notes.append(note)
    add_event(conn, job_id, 'research', 'verifying', '核对文档引用、结构化记录、计算与比较表')
    conn.commit()
    verification = verify_mod.verify_report(settings.db_path, job_id, source_ids, report)
    if deadline is not None and time.monotonic() >= deadline:
        raise JobTimeout()
    if report.get('semantic_review'):
        verification['semantic_review'] = report['semantic_review']
    if runtime is not None:
        runtime.check()
    saved = conn.execute(
        "UPDATE jobs SET status='succeeded', finished_at=?, report_json=?, verification_json=?"
        " WHERE id=? AND status='running' AND cancel_requested=0",
        (utcnow_iso(), json.dumps(report, ensure_ascii=False),
         json.dumps(verification, ensure_ascii=False), job_id))
    if saved.rowcount != 1:
        current = _load_job(conn, job_id)
        if current and current["status"] == "running" and current["cancel_requested"]:
            _mark_cancelled(conn, job_id)
        add_event(conn, job_id, "report", "discarded",
                  "核验期间任务被取消或已结束，报告未提交")
        conn.commit()
        return False
    c = verification["citations"]
    extra = (f"，{verification.get('findings_without_citations', 0)} 条发现缺少引用"
             if verification.get("findings_without_citations") else "")
    add_event(conn, job_id, "report", "verified",
              f"报告完成：引用 {c['verified']}/{c['total']} 通过"
              f"（partial {c['partial']}，failed {c['failed']}），"
              f"计算 {verification['calculations']['ok']}/{verification['calculations']['total']} 有工具记录"
              + extra,
              level="info" if verification.get("all_checks_passed",
                                                 verification["all_citations_verified"]) else "error")
    add_event(conn, job_id, "job", "finished", "任务成功完成")
    conn.commit()
    return True


def start_job_thread(job_id: str, settings: Settings | None = None, *, runtime=None) -> threading.Thread:
    t = threading.Thread(target=run_job, args=(job_id, settings, None),
                         kwargs={'runtime': runtime} if runtime is not None else {},
                         daemon=True, name=f"job-{job_id}")
    t.start()
    return t
