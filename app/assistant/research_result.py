"""读取本会话实际关联的研究结果；只返回有限报告投影和真实证据元数据。"""
import json

from ..research_store import get_financial_record, get_job_scope
from ..financial_facts import get_financial_fact
from ..verification_view import present_verification
from ..agent.verification_summary import calculation_counts, semantic_review_summary, verification_summary

MAX_RESULT_CHARS = 20_000


def _json(raw, default):
    try:
        return json.loads(raw, parse_float=str) if isinstance(raw, str) else default
    except (ValueError, TypeError):
        return default


def _text(value, limit=600):
    return value[:limit] if isinstance(value, str) else ''


def _list(value):
    return value if isinstance(value, list) else []


def _citations(value):
    keys = ('source_id', 'chunk_id', 'page', 'format_error', 'fact_id')
    return [{**{key: citation[key] for key in keys if key in citation},
             'excerpt': _text(citation.get('excerpt'), 220),
             'excerpt_truncated': isinstance(citation.get('excerpt'), str) and len(citation['excerpt']) > 220}
            for citation in _list(value)[:3] if isinstance(citation, dict)]


def _data_refs(value):
    return [{'data_id': citation.get('data_id')} for citation in _list(value)[:6] if isinstance(citation, dict)]


def _finding(finding):
    keys = ('type', 'calc_id', 'result_value', 'result_unit', 'result_data_id', 'fact_id', 'claim_id',
            'value_text', 'number_version', 'numeric_version', 'display_value', 'display_unit')
    return {**{key: finding[key] if isinstance(finding[key], (str, int, float, bool, type(None))) else None for key in keys if key in finding},
            'text': _text(finding.get('text'), 700), 'basis': _text(finding.get('basis'), 300),
            'assumptions': [_text(item, 150) for item in _list(finding.get('assumptions'))[:3]],
            'citations': _citations(finding.get('citations')), 'data_citations': _data_refs(finding.get('data_citations')),
            'claim_ids': [item for item in _list(finding.get('claim_ids'))[:20] if isinstance(item, str)]}


def _cell(cell):
    if not isinstance(cell, dict):
        return _text(cell, 200) if isinstance(cell, str) else cell
    keys = ('value', 'value_text', 'number_version', 'numeric_version', 'unit', 'calc_id', 'fact_id', 'claim_id',
            'display_value', 'display_unit')
    return {**{key: cell[key] if isinstance(cell[key], (str, int, float, bool, type(None))) else None for key in keys if key in cell},
            'citations': _citations(cell.get('citations')), 'data_citations': _data_refs(cell.get('data_citations')),
            'claim_ids': [item for item in _list(cell.get('claim_ids'))[:20] if isinstance(item, str)]}


def read_research_result(conn, parent_job_id, pending_id, job_id):
    pending = conn.execute("SELECT conversation_id FROM conversation_messages WHERE id=? AND job_id=? AND role='assistant'",
                           (pending_id, parent_job_id)).fetchone()
    if pending is None:
        return {'ok': False, 'error': {'code': 'conversation_not_found', 'message': '当前对话不存在'}}
    associated = set()
    rows = conn.execute("SELECT payload_json FROM conversation_messages WHERE conversation_id=? AND role='assistant' AND id<=?",
                        (pending['conversation_id'], pending_id)).fetchall()
    for row in rows:
        payload = _json(row['payload_json'], {})
        if isinstance(payload, dict):
            associated.update(item['job_id'] for item in _list(payload.get('research_jobs'))
                              if isinstance(item, dict) and isinstance(item.get('job_id'), str))
    if job_id not in associated:
        return {'ok': False, 'error': {'code': 'research_not_in_conversation', 'message': '只能读取当前会话已关联的研究任务'}}
    job = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if job is None or job['mode'] not in {'research', 'materials'}:
        return {'ok': False, 'error': {'code': 'research_unavailable', 'message': '关联的研究任务不存在或类型不正确'}}
    result = {'ok': True, 'job_id': job_id, 'status': job['status'], 'completed': job['status'] == 'succeeded',
        'scope': {'question': _text(job['question'], 1200), 'subjects': _json(job['subjects_json'], []),
                  'period_start': job['period_start'], 'period_end': job['period_end'], 'cutoff_date': job['cutoff_date']},
        'progress': {'started_at': job['started_at'], 'finished_at': job['finished_at'], 'tool_steps': job['tool_steps'],
                     'provider_requests': job['provider_requests']},
        'scope_is_fixed': True, 'note': '读取已有研究，不修改任务问题范围。研究执行完成不等于证据核验通过。'}
    if job['status'] != 'succeeded':
        result['note'] += ' 当前尚无完成的研究报告，勿据此报研究数字或承诺结论。'
        return result
    report, verification = _json(job['report_json'], None), _json(job['verification_json'], {})
    if not isinstance(report, dict):
        return {'ok': False, 'job_id': job_id, 'status': job['status'],
                'error': {'code': 'report_unavailable', 'message': '该任务没有可读取的完整报告'}}
    comparison = report.get('comparison') if isinstance(report.get('comparison'), dict) else None
    projected_comparison = None
    if comparison:
        projected_comparison = {'title': _text(comparison.get('title'), 150),
            'headers': [_text(header, 100) for header in _list(comparison.get('headers'))[:8]],
            'rows': [[_cell(cell) for cell in _list(row)[:8]] for row in _list(comparison.get('rows'))[:12]],
            'notes': [_text(note, 350) for note in _list(comparison.get('notes'))[:6]]}
    result['report'] = {'summary': _text(report.get('summary'), 1800),
        'schema_version': report.get('schema_version'),
        'summary_claim_ids': [item for item in _list(report.get('summary_claim_ids'))[:40] if isinstance(item, str)],
        'claims': [{**{key: claim[key] for key in ('claim_id', 'type', 'value', 'value_text', 'number_version', 'numeric_version',
                                                'unit', 'fact_id', 'data_id', 'calc_id', 'display_value', 'display_unit') if key in claim},
                    'text': _text(claim.get('text'), 700), 'citations': _citations(claim.get('citations')),
                    'data_citations': _data_refs(claim.get('data_citations'))}
                   for claim in _list(report.get('claims'))[:40] if isinstance(claim, dict)],
        'field_claim_ids': {str(key)[:150]: [item for item in _list(ids)[:20] if isinstance(item, str)]
                            for key, ids in list((report.get('field_claim_ids') or {}).items())[:40]}
                            if isinstance(report.get('field_claim_ids'), dict) else {},
        'question_scope': {'question': _text((report.get('question_scope') or {}).get('question'), 600),
                          'scope_notes': [_text(note, 250) for note in _list((report.get('question_scope') or {}).get('scope_notes'))[:8]]},
        'key_findings': [_finding(finding) for finding in _list(report.get('key_findings'))[:20] if isinstance(finding, dict)],
        'comparison': projected_comparison, 'missing': [_text(note, 400) for note in _list(report.get('missing'))[:10]],
        'limitations': [_text(note, 400) for note in _list(report.get('limitations'))[:10]]}
    # Derive from the saved task question, never a model-supplied completion flag.
    from ..agent.task_contract import task_contract
    result['task_contract'] = task_contract(job['question'])
    verification = present_verification(verification if isinstance(verification, dict) else {})
    # Compute from the complete saved task/report and current evidence before
    # trimming any checks or records. Model report fields cannot supply receipts.
    from .required_answer import build_required_answer
    result['required_answer'] = build_required_answer(conn, job_id, report, verification)
    result['verification'] = {key: verification.get(key) for key in
        ('all_checks_passed', 'all_citations_verified', 'has_evidence', 'citations', 'data_citations', 'calculations',
         'verification_version', 'verification_status', 'original_all_checks_passed', 'legacy_note')}
    result['verification']['problems'] = [{key: _text(problem[key], 350) if isinstance(problem[key], str) else problem[key]
        for key in ('where', 'reason', 'status', 'source_id', 'chunk_id', 'data_id') if key in problem}
        for problem in _list(verification.get('problems'))[:20] if isinstance(problem, dict)]
    result['verification']['comparison_warnings'] = [{key: warning[key] for key in ('row', 'column', 'field', 'blocking') if key in warning}
        | {'reason': _text(warning.get('reason'), 350)} for warning in _list(verification.get('comparison_warnings'))[:12] if isinstance(warning, dict)]
    review = verification.get('semantic_review') or report.get('semantic_review') or {}
    review = review if isinstance(review, dict) else {}
    counts = calculation_counts(conn, job_id, report, recorded_counts=verification.get('calculation_counts'))
    result['verification']['calculation_counts'] = counts
    result['verification_summary'] = verification_summary(verification, counts, review)
    semantic = semantic_review_summary(review)
    result['verification']['semantic_review'] = {'status': review.get('status', 'not_run'),
        'checks': [{'finding_index': check.get('finding_index'), 'status': check.get('status'), 'reason': _text(check.get('reason'), 300),
                    **{key: check[key] for key in ('review_kind', 'method', 'reused_unchanged_evidence') if key in check}}
                   for check in _list(review.get('checks'))[:20] if isinstance(check, dict)],
        'checks_truncated': len(_list(review.get('checks'))) > 20,
        'missing_indices': semantic['missing_indices'][:60],
        'total_visible_claims': review.get('total_visible_claims'),
        'semantic_claim_indices': _list(review.get('semantic_claim_indices'))[:60],
        'not_applicable_indices': _list(review.get('not_applicable_indices'))[:60],
        'not_applicable_items': [{key: _text(item[key], 180) if isinstance(item[key], str) else item[key]
                                  for key in ('finding_index', 'where', 'classification', 'reason') if key in item}
                                 for item in _list(review.get('not_applicable_items'))[:60] if isinstance(item, dict)],
        'coverage': semantic['coverage'], 'totals': semantic['totals'],
        'registry_warnings': semantic['registry_warnings'],
        'issues': semantic['issues'][:60], 'issue_count': len(semantic['issues']),
        'registry_truncated': any(len(_list(review.get(key))) > 60 for key in
                                  ('missing_indices', 'semantic_claim_indices', 'not_applicable_indices')) or len(semantic['issues']) > 60,
        'note': '汇总来自完整已保存复核；checks为有限投影。completed仅表示复核覆盖完成；结构元数据不计为支持或缺失，不提供整体正确性保证。'}
    feedback = report.get('semantic_feedback') if isinstance(report.get('semantic_feedback'), dict) else {}
    result['semantic_feedback'] = {key: feedback.get(key)
                                   for key in ('changed', 'reason', 'model_calls', 'local_tool_steps')}
    sources, scope_notes = get_job_scope(conn, job_id)
    result['sources'] = [{key: source[key] for key in ('id', 'name', 'url', 'publish_date', 'publisher', 'origin_provider') if key in source}
                         for source in sources[:30]]
    result['source_scope_notes'] = [_text(note, 250) for note in scope_notes[:5]]
    data_ids, calc_ids, fact_ids = set(), set(), set()
    items = result['report']['key_findings'] + result['report']['claims'] + [cell for row in (projected_comparison or {}).get('rows', []) for cell in row if isinstance(cell, dict)]
    for item in items:
        data_ids.update(citation['data_id'] for citation in item.get('data_citations', []) if isinstance(citation.get('data_id'), str))
        if isinstance(item.get('calc_id'), str):
            calc_ids.add(item['calc_id'])
        if isinstance(item.get('data_id'), str):
            data_ids.add(item['data_id'])
        if isinstance(item.get('fact_id'), str):
            fact_ids.add(item['fact_id'])
        fact_ids.update(citation['fact_id'] for citation in item.get('citations', []) if isinstance(citation.get('fact_id'), str))
    result['calculations'] = []
    for calc_id in sorted(calc_ids)[:20]:
        row = conn.execute('SELECT * FROM calculations WHERE job_id=? AND id=?', (job_id, calc_id)).fetchone()
        if row:
            evidence = _json(row['input_evidence_json'], {})
            inputs = _json(row['inputs_json'], {})
            if not isinstance(evidence, dict) or not isinstance(inputs, dict):
                continue
            origins = {}
            for name, origin in list(evidence.items())[:12]:
                if isinstance(origin, dict):
                    origins[name] = {'data_id': origin.get('data_id'), 'fact_id': origin.get('fact_id'),
                                     **{key: origin[key] for key in ('source_number_version', 'source_precision_status') if key in origin},
                                     'citations': _citations([origin['citation']]) if 'citation' in origin else []}
                    if isinstance(origin.get('data_id'), str):
                        data_ids.add(origin['data_id'])
                    if isinstance(origin.get('fact_id'), str):
                        fact_ids.add(origin['fact_id'])
            metadata = _json(row['result_metadata_json'], {}) if 'result_metadata_json' in row.keys() else {}
            result['calculations'].append({'calc_id': calc_id, 'expression': _text(row['expression'], 200),
                'inputs': {name: {**{key: value[key] for key in ('value', 'value_text', 'number_version', 'currency') if key in value},
                                  'unit': _text(value.get('unit'), 30)}
                           for name, value in list(inputs.items())[:12] if isinstance(value, dict)},
                'result': row['result'], 'value_text': row['result'], 'unit': row['unit'], 'input_evidence': origins,
                'value_type': 'decimal_string', 'number_version': 'decimal-string-v1',
                'numeric_version': row['numeric_version'] if 'numeric_version' in row.keys() else 'legacy-float-v1',
                'result_metadata': metadata,
                **{key: metadata[key] for key in ('exact_value', 'display_value', 'display_unit', 'display_precision',
                                                'rounding', 'precision_status', 'currency')
                   if isinstance(metadata, dict) and key in metadata}})
    result['financial_records'] = []
    record_keys = ('data_id', 'entity_id', 'name', 'metric', 'value', 'value_text', 'value_type',
                   'number_version', 'precision_status', 'unit', 'currency', 'period_start', 'period_end',
                   'publish_date', 'provider', 'source_url', 'raw_tag', 'metric_scope', 'accounting_basis', 'outside_requested_period')
    for data_id in sorted(data_ids)[:40]:
        record = get_financial_record(conn, job_id, data_id)
        if record:
            result['financial_records'].append({key: record[key] for key in record_keys if key in record})
    result['financial_facts'] = []
    fact_keys = ('fact_id', 'source_id', 'chunk_id', 'entity', 'metric', 'period_start', 'period_end', 'value',
                 'value_text', 'value_type', 'number_version', 'serialization_version',
                 'unit', 'currency', 'raw_number', 'page', 'status', 'reason')
    for fact_id in sorted(fact_ids)[:40]:
        record = get_financial_fact(conn, job_id, fact_id)
        if record:
            result['financial_facts'].append({**{key: record[key] for key in fact_keys if key in record},
                                               'excerpt': _text(record.get('excerpt'), 350)})
    result['projection_truncated'] = (len(_list(report.get('key_findings'))) > 20
                                      or len(_list(report.get('claims'))) > 40 or len(fact_ids) > 40
                                      or comparison is not None and len(_list(comparison.get('rows'))) > 12
                                      or result['verification']['semantic_review']['checks_truncated']
                                      or result['verification']['semantic_review']['registry_truncated'])
    result['original_counts'] = {'key_findings': len(_list(report.get('key_findings'))),
                                 'comparison_rows': len(_list((comparison or {}).get('rows'))), 'sources': len(sources)}
    # 先压缩重复证据摘录和补充记录，保留报告的数字、经营解释、核验限制和来源URL。
    compressed = False
    while len(json.dumps(result, ensure_ascii=False, allow_nan=False)) > MAX_RESULT_CHARS:
        result['projection_truncated'] = True
        projected = result['report']
        if not compressed:
            for item in items:
                for citation in item.get('citations', []):
                    citation['excerpt_truncated'] = len(citation['excerpt']) > 90
                    citation['excerpt'] = citation['excerpt'][:90]
            for check in result['verification']['semantic_review']['checks']:
                check['reason'] = _text(check['reason'], 150)
            compressed = True
        elif result['financial_records']:
            result['financial_records'].pop()
        elif result['financial_facts']:
            result['financial_facts'].pop()
        elif result['calculations']:
            result['calculations'].pop()
        elif projected['comparison'] and projected['comparison']['rows']:
            projected['comparison']['rows'].pop()
        elif len(projected['claims']) > 1:
            projected['claims'].pop()
        elif len(projected['key_findings']) > 1:
            projected['key_findings'].pop()
        elif len(result['sources']) > 1:
            result['sources'].pop()
        elif len(result['verification']['semantic_review']['checks']) > 1:
            result['verification']['semantic_review']['checks'].pop()
            result['verification']['semantic_review']['checks_truncated'] = True
        elif any('reason' in issue for issue in result['verification']['semantic_review']['issues']):
            # Retain every issue position/status and the full counts when trimming prose.
            for issue in result['verification']['semantic_review']['issues']:
                issue.pop('reason', None)
        elif result['verification']['problems']:
            result['verification']['problems'].pop()
        else:
            return {'ok': False, 'job_id': job_id, 'status': job['status'],
                    'error': {'code': 'result_too_large', 'message': '报告投影仍超过读取预算，请在研究详情查看完整结果'}}
    return result
