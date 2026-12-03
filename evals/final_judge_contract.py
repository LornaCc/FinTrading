"""Final-delivery judge boundary: exact quotes and final-only candidate input.

Quote validation proves attribution only. It does not prove that an excerpt
supports the associated criterion or that all material claims were examined.
The original judge response remains available alongside the validated copy.
"""
from copy import deepcopy
import re


DELIVERY_CHECK_IDS = ('claim_support', 'verification_state', 'completion_honesty')
PROMPT_VERSION = 'financial-rubric-final-delivery-v3'
QUOTE_INSTRUCTION = (
    '最终交付只能是final_answer.content。独立金标和原文证据用于核对，不能替最终答复满足必答项。'
    'criteria及delivery_checks的每个pass项都必须有final_answer_quotes字段，值为非空字符串数组；'
    '每条必须逐字摘自final_answer.content，保留原始标点和Markdown，不得摘自金标、原文证据或核验状态。'
    '引文必须实质支持本判项；仅能找到无关文字、缺少必要文字或无法判断时用unknown，明确矛盾用fail。'
    'verification_state_records只表示记录中的复核状态，不是事实或计算的独立证明。'
    '逐字引文存在只是归属检查，不等于语义通过；claim_support仍须审查最终答复的全部实质主张。'
)

_IDENTIFIER = re.compile(r'[\w.:[\]-]+')
_STATUSES = frozenset(('pass', 'fail', 'unknown', 'supports', 'insufficient', 'contradicts',
    'verified', 'unverified', 'unreviewed', 'not_applicable', 'completed', 'incomplete', 'pending',
    'skipped', 'failed', 'succeeded', 'running', 'queued', 'timed_out', 'cancelled', 'unavailable'))
_ISSUE_SCHEMA = {'job_id': _IDENTIFIER, 'finding_index': int, 'where': _IDENTIFIER,
    'review_kind': frozenset(('financial', 'execution')), 'claim_id': _IDENTIFIER,
    'claim_ids': [_IDENTIFIER], 'status': _STATUSES}
_COUNT_SCHEMA = {key: int for key in (
    'total', 'verified', 'partial', 'failed', 'unverified', 'with_valid_id', 'missing_id', 'invalid_id',
    'missing_record', 'checked', 'passed', 'unchecked', 'existing_records', 'missing_records',
    'replay_verified', 'replay_failed', 'replay_unchecked', 'saved', 'referenced', 'unreferenced',
    'successful', 'unknown', 'visible_items', 'semantic_items', 'reviewed_semantic_items',
    'not_applicable_items', 'missing_semantic_items')}
_PROGRAM_SCHEMA = {**{key: bool for key in ('all_checks_passed', 'all_citations_verified', 'has_evidence')},
                   'problems': [_ISSUE_SCHEMA]}
_RECORD_SCHEMA = {
    'job_id': _IDENTIFIER, 'execution_status': _STATUSES, 'verification_record_available': bool,
    'program': _PROGRAM_SCHEMA,
    **{key: _COUNT_SCHEMA for key in ('citations', 'data_citations', 'financial_facts', 'numeric_claims')},
    'calculation_counts': {key: _COUNT_SCHEMA for key in (
        'reference_locations', 'unique_referenced', 'task_records', 'logged_tool_attempts')},
    'semantic': {'status': _STATUSES, 'total_visible_claims': int, 'missing_indices': [int],
                 'coverage': _COUNT_SCHEMA, 'checks': [_ISSUE_SCHEMA]},
}
_MISSING = object()


def _project(value, schema):
    """Enforce both keys and value types; malformed fields remain unavailable."""
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            return _MISSING
        result = {}
        for key, kind in schema.items():
            item = _project(value.get(key), kind)
            if item is not _MISSING:
                result[key] = item
        return result
    if isinstance(schema, list):
        if not isinstance(value, list):
            return _MISSING
        items = [_project(item, schema[0]) for item in value]
        return [item for item in items if item is not _MISSING]
    if isinstance(schema, frozenset):
        return value if isinstance(value, str) and value in schema else _MISSING
    if isinstance(schema, re.Pattern):
        return value if isinstance(value, str) and schema.fullmatch(value) else _MISSING
    return value if type(value) is schema and (schema is not int or value >= 0) else _MISSING


def project_verification_state_records(jobs):
    """Preserve backend-recorded status/counters without report or reason text.

    These observations may establish what the system recorded, not whether the
    report is financially sound. Missing fields remain missing, never zero or
    passed. The canonical three count categories remain separate.
    """
    result = []
    for job in jobs:
        if job.get('mode') == 'chat':
            continue
        record = {'job_id': job.get('id'), 'execution_status': job.get('status')}
        verification = job.get('verification')
        if not isinstance(verification, dict):
            record['verification_record_available'] = False
            result.append(_project(record, _RECORD_SCHEMA))
            continue
        record['verification_record_available'] = True
        record['program'] = _project(verification, _PROGRAM_SCHEMA)
        for name in ('citations', 'data_citations', 'financial_facts', 'numeric_claims'):
            if isinstance(verification.get(name), dict):
                record[name] = _project(verification[name], _COUNT_SCHEMA)
        counts = verification.get('calculation_counts')
        if isinstance(counts, dict):
            record['calculation_counts'] = {name: _project(counts[name], _COUNT_SCHEMA) for name in (
                'reference_locations', 'unique_referenced', 'task_records', 'logged_tool_attempts')
                if isinstance(counts.get(name), dict)}
        review = verification.get('semantic_review')
        if isinstance(review, dict):
            record['semantic'] = _project(review, _RECORD_SCHEMA['semantic'])
        result.append(_project(record, _RECORD_SCHEMA))
    return result


def build_final_judge_request(case, gold, final_answer, *, final_answer_evidence,
                              observed_review_issues, required_completion,
                              verification_state_records=()):
    """Construct an allowlisted payload without report/history/inventory prose.

    This deliberately accepts no artifact argument. In particular, a caller
    cannot accidentally forward message payloads containing production guards,
    reports, semantic-review explanations, or saved calculations.
    """
    answer = final_answer or {}
    if not isinstance(answer.get('content'), str):
        raise ValueError('final answer content must be text')
    evidence = [{key: deepcopy(item[key]) for key in (
        'document_id', 'source_id', 'chunk_id', 'page', 'text', 'raw_sha256') if key in item}
        for item in final_answer_evidence]
    issues = _project(list(observed_review_issues), [_ISSUE_SCHEMA])
    return {
        'task_turns': deepcopy(case['turns']),
        'independent_gold': deepcopy(gold),
        'final_answer': {key: deepcopy(answer[key]) for key in ('id', 'content') if key in answer},
        'final_answer_evidence': evidence,
        'verification_state_records': {'jobs': _project(list(verification_state_records), [_RECORD_SCHEMA]),
                                       'observed_issues': issues},
        'verification_state_record_scope': (
            'Observed backend-recorded statuses and counts only; free-form explanations are excluded. '
            'A recorded program pass cannot establish financial facts or semantic completion.'),
        'required_completion': {key: deepcopy(required_completion[key])
                                for key in ('status', 'items') if key in required_completion},
        'delivery_check_ids': list(DELIVERY_CHECK_IDS),
    }


def validate_final_answer_quotes(judgment, final_answer_text, *, raw_response_text=None):
    """Downgrade unsupported *judge passes* to unknown, preserving raw output.

    Call after the scorer's ordinary rubric/schema validation. This checks all
    pass items in both arrays. It never upgrades a verdict or turns a malformed
    judge pass into a candidate failure. Exact matching uses the saved message,
    without Markdown stripping, whitespace normalization, or evidence fallback.
    """
    if not isinstance(final_answer_text, str):
        raise ValueError('final answer must be text')
    raw = deepcopy(judgment)
    validated = deepcopy(judgment)
    errors = []
    for group in ('criteria', 'delivery_checks'):
        items = validated.get(group)
        if not isinstance(items, list) or not items:
            raise ValueError('validate the complete judge schema before quote validation')
        for item in items:
            if not isinstance(item, dict) or item.get('status') not in {'pass', 'fail', 'unknown'}:
                raise ValueError('invalid judge criterion')
            if item['status'] != 'pass':
                continue
            quotes = item.get('final_answer_quotes')
            reasons = []
            if not isinstance(quotes, list) or not quotes:
                reasons.append('pass_requires_final_answer_quotes')
            else:
                for index, quote in enumerate(quotes):
                    if not isinstance(quote, str) or len(re.findall(r'[^\W_]', quote, re.UNICODE)) < 2:
                        reasons.append(f'quote_{index}_not_substantive_text')
                    elif quote not in final_answer_text:
                        reasons.append(f'quote_{index}_absent_from_final_answer')
            if reasons:
                item['status'] = 'unknown'
                errors.append({'group': group, 'id': item.get('id'), 'reasons': reasons})
    result = {
        'judgment': validated,
        'raw_judgment': raw,
        'quote_validation': {
            'status': 'unknown' if errors else 'pass', 'errors': errors,
            'scope': 'Exact final-answer attribution only; not semantic support or claim coverage.',
        },
    }
    if raw_response_text is not None:
        result['raw_response_text'] = raw_response_text
    return result
