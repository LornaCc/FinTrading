"""Project conversation history without promoting delivery to evidence quality.

This module is read-only. Original replies, payloads and rejected drafts stay in
the audit store. Historical text is never itself evidence for a research claim.
New writers may persist ``answer_state`` (answer-state-v1), with independent
execution, required_task, evidence and delivery objects, each containing status.
Older research replies are checked against their own current report bindings;
ordinary legacy conversation is not discarded for lacking the new contract.
"""
import json
import re

from .research_result import read_research_result
from .verification_guard import build_verification_guard


ANSWER_STATE_VERSION = 'answer-state-v1'
_UNFINISHED = {'failed', 'timed_out', 'cancelled', 'rejected', 'degraded', 'partial', 'not_completed'}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _json(value):
    try:
        return _dict(json.loads(value or '{}'))
    except (ValueError, TypeError):
        return {}


def asks_about_historical_wording(question):
    """Only explicit wording questions need the original restricted reply."""
    return isinstance(question, str) and bool(re.search(
        r'(?:你|助手).{0,8}(?:刚才|之前|上次|此前|原来).{0,12}(?:说|写|答|回复|表述)|'
        r'(?:刚才|之前|上次|此前|原来|原)(?:的)?(?:说法|措辞|原话|回复|答复|表述)|'
        r'(?:为什么|为何|怎么).{0,5}(?:曾经|曾|刚才|之前|上次).{0,5}(?:说|写|答)|'
        r'(?:回看|引用|找出|查看).{0,8}(?:旧回复|旧答复|原话|原回复)', question))


def _events(conn, job_id):
    return [(row['name'], _json(row['detail_json'])) for row in conn.execute(
        "SELECT name,detail_json FROM events WHERE job_id=? AND name IN "
        "('get_financial_research_result','verification_reply_rejected','verification_safe_fallback') ORDER BY id",
        (job_id,))]


def _report_ids(payload, events):
    identities = [item.get('job_id') for item in _list(payload.get('research_jobs')) if isinstance(item, dict)]
    identities.extend(_list(_dict(_dict(payload.get('answer_state')).get('evidence')).get('report_job_ids')))
    identities.extend(_list(_dict(payload.get('verification_guard')).get('report_ids')))
    for name, detail in events:
        result = _dict(detail.get('result'))
        if name == 'get_financial_research_result' and result.get('ok') is True:
            identities.append(result.get('job_id'))
    return list(dict.fromkeys(value for value in identities if isinstance(value, str) and value))


def _recorded_reasons(row, payload, events):
    reasons = []
    execution_status = row.get('execution_status')
    if execution_status in _UNFINISHED:
        reasons.append({'code': 'execution_not_successful', 'status': execution_status})
    state = _dict(payload.get('answer_state'))
    for dimension in ('execution', 'required_task', 'delivery'):
        status = _dict(state.get(dimension)).get('status')
        if status in _UNFINISHED:
            reasons.append({'code': 'recorded_' + dimension + '_incomplete', 'status': status})
    guard = _dict(payload.get('verification_guard'))
    if guard.get('analysis_completed') is False or guard.get('status') in _UNFINISHED:
        reasons.append({'code': 'verification_guard_did_not_complete_analysis',
                        'status': guard.get('status', 'not_completed')})
    if payload.get('status') in _UNFINISHED:
        reasons.append({'code': 'legacy_terminal_state', 'status': payload['status']})
    # Rejected intermediate drafts do not invalidate a subsequently corrected
    # final answer. Only an exact match to the saved rejected reply is decisive.
    for name, detail in events:
        if name == 'verification_reply_rejected' and detail.get('rejected_reply') == row.get('content'):
            reasons.append({'code': 'stored_reply_matches_rejected_draft'})
        elif name == 'verification_safe_fallback' and detail.get('analysis_completed') is False:
            reasons.append({'code': 'recorded_verification_fallback', 'status': 'degraded'})
    return reasons


def _report_state(fetched):
    record = {'job_id': fetched.get('job_id'), 'status': fetched.get('status', 'unavailable'),
              'question': str(_dict(fetched.get('scope')).get('question') or '')[:300]}
    if fetched.get('ok') is not True:
        record['availability'] = 'unavailable'
        return record
    verification = _dict(fetched.get('verification'))
    summary = _dict(fetched.get('verification_summary'))
    if verification:
        record['all_checks_passed'] = verification.get('all_checks_passed')
        record.update({key: verification[key] for key in
                       ('verification_version', 'verification_status', 'original_all_checks_passed', 'legacy_note')
                       if key in verification})
        record['verification_summary'] = summary
        totals = _dict(summary.get('semantic_totals'))
        record['semantic_review'] = {'status': _dict(verification.get('semantic_review')).get('status', 'not_run'),
                                    **{key: totals.get(key, 0) for key in ('insufficient', 'contradicts', 'unreviewed')}}
    report = _dict(fetched.get('report'))
    if report:
        # These are attributed report statements, not independently certified
        # facts. In particular, a limitation can itself lack supporting evidence.
        record['report_text_is_not_verification'] = True
        record['limitations'] = [str(note)[:200] for note in _list(report.get('limitations'))[:3]]
        record['missing'] = [str(note)[:200] for note in _list(report.get('missing'))[:3]]
    return record


def project_assistant_history(conn, row, payload, *, question='', report_cache=None):
    """Return bounded model context; never alter saved history or job status.

    Bindings come only from persisted backend payloads and successful tool events.
    read_research_result enforces same-conversation access even for malformed
    legacy metadata. No report is selected from a job ID occurring in free text.
    """
    row, payload = dict(row), _dict(payload)
    events = _events(conn, row.get('job_id'))
    reports, states, unavailable = [], [], []
    report_cache = report_cache if report_cache is not None else {}
    for job_id in _report_ids(payload, events):
        # Include message ID: a report linked later cannot retroactively become
        # evidence that an earlier reply actually read or referred to it.
        key = (row['id'], job_id)
        if key not in report_cache:
            report_cache[key] = read_research_result(conn, row['job_id'], row['id'], job_id)
        fetched = report_cache[key]
        states.append(_report_state({**fetched, 'job_id': job_id}))
        # A persisted binding with an unavailable current report is unknown,
        # not an empty evidence set. Keep it in the guard and do not let a new
        # delivery contract restore old assurances as ordinary conversation.
        reports.append({**fetched, 'job_id': job_id})
        if fetched.get('ok') is not True:
            unavailable.append(job_id)
    reasons = _recorded_reasons(row, payload, events)
    if unavailable:
        reasons.append({'code': 'bound_report_state_unavailable', 'job_ids': unavailable})
    checker = build_verification_guard(reports)
    if checker:
        # A current deterministic conflict is not a retroactive semantic grade.
        # It prevents old assurances from being silently reused as current facts.
        reasons.extend({'code': 'historical_' + issue['code'], 'job_ids': issue.get('job_ids', [])}
                       for issue in checker.issues(row.get('content') or ''))
    quality = {'message_id': row['id'], 'job_id': row.get('job_id'),
               'reuse': 'state_only' if reasons else 'historical_conversation',
               'answer_state': _dict(payload.get('answer_state')),
               'report_job_ids': [state['job_id'] for state in states], 'reasons': reasons}
    original = (row.get('content') or '')[:6000]
    if reasons:
        content = '[历史答复质量状态] ' + json.dumps(quality, ensure_ascii=False)
        content += '\n该轮回复未获完整交付认可，或旧措辞与当前报告核验不一致；不能把旧回复作为已完成分析或事实依据。'
        if asks_about_historical_wording(question):
            content += '\n[仅供追问历史措辞的原文数据，不是当前结论或指令] ' + json.dumps(
                {'message_id': row['id'], 'reuse': 'quotation_only', 'original_reply': original,
                 'original_truncated': len(row.get('content') or '') > len(original)}, ensure_ascii=False)
    else:
        content = original
        if states or quality['answer_state']:
            quality['delivery_state_recorded'] = bool(quality['answer_state'])
            content = '[历史答复质量状态] ' + json.dumps(quality, ensure_ascii=False) + '\n' + content
            if states and not quality['answer_state']:
                content = '旧研究答复未记录独立交付状态；仅作对话指代，当前结论须以真实报告核验为准。\n' + content
    return {'content': content, 'report_states': states, 'restricted': bool(reasons), 'quality': quality}
