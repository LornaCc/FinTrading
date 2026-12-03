"""Read-only audit of one saved background trial; never starts or resumes a job.

The numerical oracle is Decimal arithmetic over the frozen independent gold.
Execution, source binding, numerical acceptance and machine semantic review are
reported separately. A succeeded job is not evidence that its report is correct.
Run with ``python -m evals.background_audit --case-dir PATH --ledger PATH``.
"""
import argparse
import ast
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import re

from .agent_checks import calculation_check


SCORER = 'independent-decimal-conversion-v3'
LEDGER = 'data/evaluations/background-numeric-v3-20261022.request-ledger.json'
_LIMITS = {'max_requests': 30, 'max_input_tokens': 1000000, 'max_output_tokens': 100000}


def _object(value):
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value, parse_float=str)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _decimal(value):
    if isinstance(value, bool):
        raise ValueError('boolean is not a financial amount')
    number = Decimal(str(value).replace(',', '').replace('，', ''))
    if not number.is_finite():
        raise ValueError('non-finite amount')
    return number


def _equal(left, right):
    try:
        return _decimal(left) == _decimal(right)
    except (ValueError, InvalidOperation):
        return False


def _norm(value):
    return re.sub(r'\s|[,，]', '', str(value)).replace('人民币', 'CNY')


def _status(items):
    values = [item['status'] for item in items]
    return 'fail' if 'fail' in values else 'unknown' if not values or 'unknown' in values else 'pass'


def tool_observations(artifact, trace):
    """Match actual calls/results and deduplicate repeated request history.

    Last-step results may exist only in full tool events. Summary-only events
    are not converted into successful result records. Stored payloads must match
    the job, handle, originating tool and SHA before they can restore a wrapper.
    """
    calls, results = {}, {}
    payloads = {}
    for row in artifact.get('tool_payloads', []):
        raw = row.get('payload_json')
        if (isinstance(raw, str) and row.get('sha256') == hashlib.sha256(raw.encode()).hexdigest()):
            payloads[(row.get('job_id'), row.get('result_id'), row.get('tool_name'))] = _object(raw)
    for record in trace:
        job = record.get('job_id')
        messages = []
        if record.get('kind') == 'model_response':
            messages.append(record.get('message') or {})
        if record.get('kind') == 'model_request':
            messages.extend((record.get('payload') or {}).get('messages', []))
        for message in messages:
            if not isinstance(message, dict):
                continue
            for call in message.get('tool_calls') or []:
                function = call.get('function') or {}
                key = (job, call.get('id'))
                candidate = {'job_id': job, 'tool_call_id': call.get('id'),
                             'name': function.get('name'), 'args': _object(function.get('arguments'))}
                if key in calls and calls[key] != candidate:
                    calls[key]['conflicting_call'] = True
                else:
                    calls.setdefault(key, candidate)
            if message.get('role') == 'tool':
                key = (job, message.get('tool_call_id'))
                results.setdefault(key, {'name': message.get('name'), 'result': _object(message.get('content')),
                                         'observation': 'actual_model_context'})
    for event in artifact.get('events', []):
        detail = _object(event.get('detail_json'))
        result = detail.get('result')
        if isinstance(result, dict) and detail.get('tool_call_id'):
            results.setdefault((event.get('job_id'), detail['tool_call_id']), {
                'name': event.get('name'), 'result': result, 'observation': 'full_tool_event'})
    observations = []
    for key, call in calls.items():
        result = results.get(key)
        if not result or result['name'] != call['name'] or call.get('conflicting_call'):
            continue
        value = result['result']
        handle = value.get('stored_result')
        if isinstance(handle, dict):
            restored = payloads.get((call['job_id'], handle.get('result_id'), call['name']))
            if restored:
                value = restored
        observations.append({**call, **result, 'result': value})
    return observations


def ledger_audit(ledger, trace):
    if not isinstance(ledger, dict) or not isinstance(ledger.get('records'), list):
        return {'status': 'unknown', 'reason_codes': ['ledger_missing_or_invalid']}
    reasons, unknown = [], []
    records = ledger['records']
    limits, quotas = ledger.get('limits') or {}, ledger.get('phase_quotas') or {}
    totals = Counter(input=0, output=0)
    phases = Counter()
    requests = [record for record in trace if record.get('kind') == 'model_request']
    by_id = {}
    for request in requests:
        identity = request.get('request_id')
        if identity in by_id:
            reasons.append('duplicate_trace_request_id')
        by_id[identity] = request
    for index, record in enumerate(records):
        identity, phase = record.get('request_id'), record.get('phase')
        phases[phase] += 1
        if identity != index or record.get('attempt_ticket') != f"{ledger.get('campaign_id')}:{index}":
            reasons.append('ledger_identity')
        for field, total in [('input_charged', 'input'), ('output_charged', 'output')]:
            value = record.get(field)
            if type(value) is not int or value < 0:
                reasons.append('ledger_charge_shape')
            else:
                totals[total] += value
        status = record.get('status')
        if status not in {'known', 'reserved', 'unknown'}:
            reasons.append('ledger_record_status')
        if status in {'reserved', 'unknown'} and any(record.get(charged) != record.get(reserved)
                for charged, reserved in [('input_charged', 'input_reserved'), ('output_charged', 'output_reserved')]):
            reasons.append('unknown_usage_released')
        if status == 'known' and any(record.get(charged) != record.get(usage)
                for charged, usage in [('input_charged', 'prompt_tokens'), ('output_charged', 'completion_tokens')]):
            reasons.append('known_usage_charge_mismatch')
        request = by_id.get(identity)
        if request is None:
            unknown.append('reservation_without_public_request')
        else:
            serialized = json.dumps(request.get('payload'), ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if (request.get('job_id') != record.get('job_id')
                    or hashlib.sha256(serialized.encode()).hexdigest() != record.get('payload_sha256')):
                reasons.append('ledger_trace_binding')
    if set(by_id) - {r.get('request_id') for r in records}:
        reasons.append('unledgered_model_request')
    observed = {'max_requests': len(records), 'max_input_tokens': totals['input'], 'max_output_tokens': totals['output']}
    for key, ceiling in _LIMITS.items():
        if type(limits.get(key)) is not int or not 0 < limits[key] <= ceiling or observed[key] > limits[key]:
            reasons.append('campaign_budget_exceeded_or_invalid')
    if any(phase not in quotas or type(quotas[phase]) is not int or phases[phase] > quotas[phase] for phase in phases):
        reasons.append('phase_quota_exceeded_or_invalid')
    if ledger.get('breached'):
        reasons.append('provider_usage_breached_reservation')
    return {'status': 'fail' if reasons else 'unknown' if unknown else 'pass',
            'reason_codes': sorted(set(reasons + unknown)), 'requests': len(records),
            'traced_requests': len(requests), 'input_charged': totals['input'], 'output_charged': totals['output'],
            'unknown_usage_requests': sum(r.get('status') != 'known' for r in records),
            'phase_requests': dict(phases), 'limits': limits,
            'observation': 'reservations are attempts; unknown usage stays conservatively charged'}


def _source_witness(artifact, citation, cell, expected, gold):
    citation, cell = _object(citation), _object(cell)
    chunk = artifact.get('chunks', {}).get(str(citation.get('chunk_id')))
    if chunk is None:
        chunk = artifact.get('chunks', {}).get(citation.get('chunk_id'))
    if not isinstance(chunk, dict):
        return {'status': 'unknown', 'reason': 'source_chunk_missing'}
    metadata = _object(chunk.get('metadata_json'))
    anchors = [a for group in gold.get('evidence_sets', []) for a in group]
    matching = [a for a in anchors if a.get('page') == chunk.get('page')
                and a.get('raw_sha256') == metadata.get('content_sha256')]
    text, excerpt = _norm(chunk.get('text', '')), _norm(citation.get('excerpt', ''))
    if (citation.get('source_id') != chunk.get('source_id') or citation.get('page') != chunk.get('page')
            or not matching or not excerpt or excerpt not in text or _norm(expected['value']) not in excerpt):
        return {'status': 'fail', 'reason': 'source_page_excerpt_or_raw_identity'}
    tables = [t for t in metadata.get('tables', []) if t.get('table_id') == cell.get('table_id')]
    for table in tables:
        cells = [c for c in table.get('cells', []) if c.get('cell_id') == cell.get('cell_id')]
        for item in cells:
            header = ' '.join(str(h.get('text', '')) for h in table.get('headers', [])
                              if h.get('column') == item.get('column'))
            row = ' '.join(str(c.get('text', '')) for c in table.get('cells', []) if c.get('row') == item.get('row'))
            if (not _equal(item.get('value_text', item.get('text')), expected['value'])
                    or expected['period'] not in header or '营业收入' not in row
                    or '合并利润表' not in table.get('caption', '') or table.get('unit') != '元'
                    or table.get('currency') != 'CNY' or table.get('page') != chunk['page']):
                return {'status': 'fail', 'reason': 'source_cell_period_metric_scope_or_unit'}
            return {'status': 'pass', 'source_id': chunk['source_id'], 'chunk_id': chunk.get('id', citation['chunk_id']),
                    'page': chunk['page'], 'document_id': matching[0]['document_id'],
                    'raw_sha256': metadata['content_sha256'], 'excerpt': citation['excerpt'],
                    'table_id': table['table_id'], 'cell_id': item['cell_id'], 'period_header': header}
    return {'status': 'unknown', 'reason': 'original_cell_binding_not_observed', 'page': chunk['page']}


def _fact_records(artifact, observations, gold, child_ids):
    registered, observations_out = {}, []
    for call in observations:
        if call['name'] != 'register_financial_fact' or call['job_id'] not in child_ids:
            continue
        args, result = call['args'], call['result']
        if result.get('ok') is not True or result.get('status') != 'verified' or not result.get('fact_id'):
            observations_out.append({'job_id': call['job_id'], 'fact_id': result.get('fact_id'),
                                     'status': 'unknown', 'reason': 'registration_not_verified'})
            continue
        expected = next((f for f in gold['financial_facts'] if args.get('period_start') == f['period'] + '-01-01'
                         and args.get('period_end') == f['period'] + '-12-31'), None)
        if expected is None:
            verdict = {'status': 'fail', 'reason': 'registration_period'}
        elif (any(args.get(key) != expected[key] for key in ('entity', 'metric', 'unit', 'currency'))
              or not _equal(args.get('raw_number'), expected['value'])
              or not _equal(result.get('value_text', result.get('value')), expected['value'])
              or result.get('unit') != '元'):
            verdict = {'status': 'fail', 'reason': 'registration_dimensions_or_value'}
        else:
            verdict = _source_witness(artifact, args.get('citation'), args.get('cell'), expected, gold)
        record = {'job_id': call['job_id'], 'fact_id': result['fact_id'], 'period': expected['period'] if expected else None,
                  'value': str(result.get('value_text', result.get('value'))), 'unit': result.get('unit'),
                  'currency': args.get('currency'), **verdict}
        observations_out.append(record)
        registered[(call['job_id'], result['fact_id'])] = record
    return registered, observations_out


def _calculation(row, registered, reference):
    check = calculation_check(row, reference)
    verdict = {'calc_id': row.get('id'), 'job_id': row.get('job_id'), **check,
               'result': row.get('result'), 'unit': row.get('unit'), 'numeric_version': row.get('numeric_version')}
    metadata = _object(row.get('result_metadata_json'))
    verdict.update({key: metadata.get(key) for key in ('operation_result', 'operation_unit', 'currency',
                   'precision_status', 'display_value', 'display_unit', 'display_precision', 'rounding')})
    if check['status'] != 'pass':
        return verdict
    if row.get('numeric_version') != 'decimal-calc-v3':
        verdict.update(status='fail', reason='historical_float_result_not_v3_exact_chain')
        return verdict
    if metadata.get('currency') != 'CNY' or metadata.get('operation_currency') != 'CNY':
        verdict.update(status='fail', reason='calculation_source_currency')
        return verdict
    inputs, evidence = _object(row.get('inputs_json')), _object(row.get('input_evidence_json'))
    try:
        node = ast.parse(row['expression'], mode='eval').body
        names = [node.left.id, node.right.id]
        if len(set(names)) != 2 or set(names) != set(inputs) or set(names) != set(evidence):
            raise ValueError('inputs must bind the two actual operands')
        for name, period, value in zip(names, ('2024', '2023'), (reference['current'], reference['previous'])):
            origin = registered.get((row['job_id'], _object(evidence[name]).get('fact_id')))
            item = _object(inputs[name])
            if (not origin or origin['status'] != 'pass' or origin['period'] != period
                    or not _equal(item.get('value'), value) or item.get('unit') != '元'
                    or item.get('currency', 'CNY') != 'CNY'):
                raise ValueError('operand does not bind its verified original fact')
    except (KeyError, TypeError, AttributeError, ValueError, SyntaxError):
        verdict.update(status='fail', reason='calculation_input_evidence_binding')
    return verdict


def _semantic(job):
    review = (job.get('verification') or {}).get('semantic_review') or (job.get('report') or {}).get('semantic_review')
    if not isinstance(review, dict):
        return {'status': 'unknown', 'machine_status': 'missing', 'reason': 'semantic_review_missing'}
    checks = review.get('checks') or []
    total = review.get('total_visible_claims')
    indices = [item.get('finding_index') for item in checks if isinstance(item, dict)]
    complete = (review.get('status') == 'completed' and type(total) is int and total > 0
                and len(indices) == len(set(indices)) == total and set(indices) == set(range(1, total + 1))
                and not review.get('missing_indices'))
    statuses = Counter(item.get('status') for item in checks if isinstance(item, dict))
    status = ('fail' if statuses['contradicts'] else 'pass' if complete and statuses['supports'] == total else 'unknown')
    return {'status': status, 'machine_status': review.get('status'), 'complete_coverage': complete,
            'total_visible_claims': total, 'check_counts': dict(statuses), 'reason': review.get('reason'),
            'missing_indices': review.get('missing_indices', []),
            'insufficient_items': [item for item in checks if item.get('status') == 'insufficient'],
            'scope': 'same model family machine evidence review; not human certification'}


def _display_witnesses(report, claim, expected):
    """Accept exact claims plus a bound, explicit rounded representation."""
    identity = claim.get('claim_id')
    witnesses = []
    if claim.get('unit') == '亿元' and _equal(claim.get('value'), expected):
        witnesses.append('claims.' + str(identity) + '.value')
    texts = [('claim.text', claim.get('text', ''))]
    if identity in report.get('summary_claim_ids', []):
        texts.append(('summary', report.get('summary', '')))
    for index, item in enumerate(report.get('key_findings', []), 1):
        if isinstance(item, dict) and identity in item.get('claim_ids', []):
            texts.append((f'key_findings[{index}]', item.get('text', '')))
    table = report.get('comparison') or {}
    if isinstance(table, dict):
        table = table.get('table', table)
        for index, note in enumerate(table.get('notes', []), 1):
            where = f'comparison.notes[{index}]'
            if identity in (report.get('field_claim_ids') or {}).get(where, []):
                texts.append((where, note))
        for row in table.get('rows', []):
            if isinstance(row, list):
                for item in row:
                    if (isinstance(item, dict) and item.get('claim_id') == identity
                            and item.get('unit') == '亿元' and _equal(item.get('value'), expected)):
                        witnesses.append('comparison.bound_cell')
    pattern = r'(?<![\d.\-])' + re.escape(str(expected)) + r'\s*亿元'
    witnesses.extend(where for where, text in texts if re.search(pattern, str(text)))
    return witnesses


def _report_check(job, gold, registered, calculations):
    report = job.get('report') or {}
    claims = [c for c in report.get('claims', []) if isinstance(c, dict)]
    checks = []
    originals = []
    for expected in gold['financial_facts']:
        candidates = [claim for claim in claims if claim.get('period_start') == expected['period'] + '-01-01'
                      and claim.get('period_end') == expected['period'] + '-12-31'
                      and claim.get('metric') == expected['metric']]
        status, witnesses, candidate_passes = 'fail', [], []
        for claim in candidates:
            origin = registered.get((job['id'], claim.get('fact_id')))
            citations = list(claim.get('citations', []))
            for finding in report.get('key_findings', []):
                if isinstance(finding, dict) and claim.get('claim_id') in finding.get('claim_ids', []):
                    citations.extend(finding.get('citations', []))
            citation_checks = [_source_witness(job['_artifact'], c, {}, expected, gold)
                               for c in citations]
            # Claims need matching source/page/excerpt; exact cell provenance is
            # established by their registered fact, rather than a second cell ID.
            located = any(c.get('reason') == 'original_cell_binding_not_observed' or c['status'] == 'pass'
                          for c in citation_checks)
            passed = (origin and origin['status'] == 'pass' and origin['period'] == expected['period']
                      and _equal(claim.get('value'), expected['value']) and located
                      and all(claim.get(k) == expected[k] for k in ('entity', 'metric', 'unit', 'currency')))
            candidate_passes.append(bool(passed))
            if passed:
                witnesses.append({'claim_id': claim.get('claim_id'), 'fact_id': claim.get('fact_id'),
                                  'source': origin, 'value': str(claim['value']), 'unit': claim['unit']})
        if candidate_passes and all(candidate_passes):
            status = 'pass'
        originals.append({'period': expected['period'], 'status': status, 'witnesses': witnesses})
        checks.append({'status': status, 'reason': None if status == 'pass' else 'report_original_value_or_source_missing'})
    differences, bad_calculation_claims = [], []
    for claim in claims:
        if not claim.get('calc_id'):
            continue
        calc = calculations.get((job['id'], claim['calc_id']))
        compatible = (calc and calc['status'] == 'pass' and (
            claim.get('unit') == calc.get('unit') and _equal(claim.get('value'), calc.get('result'))
            or claim.get('unit') == calc.get('display_unit') and _equal(claim.get('value'), calc.get('display_value'))))
        if not compatible:
            bad_calculation_claims.append(claim.get('claim_id'))
        display_witnesses = _display_witnesses(report, claim, gold['calculation_reference']['expected_display_yi'])
        passed = (calc and calc['status'] == 'pass' and claim.get('unit') == '亿元'
                  and compatible and display_witnesses
                  and calc.get('display_unit') == '亿元' and calc.get('display_precision') == 2
                  and _equal(calc.get('display_value'), gold['calculation_reference']['expected_display_yi'])
                  and calc.get('rounding') == 'ROUND_HALF_UP')
        differences.append({'claim_id': claim.get('claim_id'), 'calc_id': claim['calc_id'],
                            'value': str(claim.get('value')), 'unit': claim.get('unit'),
                            'display_witnesses': display_witnesses, 'status': 'pass' if passed else 'fail'})
    difference_pass = any(c['status'] == 'pass' for c in differences)
    checks.append({'status': 'pass' if difference_pass else 'fail',
                   'reason': None if difference_pass else 'requested_rounded_difference_not_bound_in_report'})
    checks.append({'status': 'fail' if bad_calculation_claims else 'pass',
                   'reason': 'conflicting_calculation_claim' if bad_calculation_claims else None})
    # Reject conflicting structured representations, even when another correct
    # calculation/claim exists. Textual financial meaning remains semantic review.
    bound = {c.get('claim_id'): c for c in claims}
    structured = [*report.get('key_findings', [])]
    table = report.get('comparison') or {}
    if isinstance(table, dict):
        table = table.get('table', table)
        structured.extend(cell for row in table.get('rows', []) if isinstance(row, list) for cell in row if isinstance(cell, dict))
    conflicts = []
    for item in structured:
        if not isinstance(item, dict):
            continue
        ids = ([item['claim_id']] if item.get('claim_id') else item.get('claim_ids', []))
        value, unit = item.get('result_value', item.get('value')), item.get('result_unit', item.get('unit'))
        if value is None:
            continue
        matches = [bound[i] for i in ids if i in bound]
        if not any(_equal(value, c.get('value')) and unit == c.get('unit') for c in matches):
            conflicts.append({'value': str(value), 'unit': unit, 'claim_ids': ids})
    checks.append({'status': 'fail' if conflicts else 'pass', 'reason': 'conflicting_or_unbound_structured_value' if conflicts else None})
    return {'status': _status(checks), 'original_values': originals, 'difference_claims': differences,
            'structured_conflicts': conflicts, 'reason_codes': sorted({c['reason'] for c in checks if c.get('reason')}),
            'production_all_checks_passed': (job.get('verification') or {}).get('all_checks_passed'),
            'scope': 'canonical structured numbers and their real source/calc bindings; free text meaning is separately reviewed'}


def _readbacks(artifact, trace, observations, child_ids):
    readbacks = [{'job_id': o['job_id'], 'child_job_id': o['args'].get('job_id'),
                  'completed': o['result'].get('completed'), 'observation': o['observation']}
                 for o in observations if o['name'] == 'get_financial_research_result']
    for event in artifact.get('events', []):
        detail = _object(event.get('detail_json'))
        result = detail.get('result')
        if (event.get('name') != 'get_financial_research_result' or detail.get('prefetch') is not True
                or not isinstance(result, dict) or result.get('ok') is not True or result.get('job_id') not in child_ids):
            continue
        for record in trace:
            if record.get('kind') != 'model_request' or record.get('job_id') != event.get('job_id'):
                continue
            for message in (record.get('payload') or {}).get('messages', []):
                content = message.get('content')
                if (message.get('role') == 'user' and isinstance(content, str)
                        and content.startswith('以下是后端实际执行 get_financial_research_result ')
                        and _object(content.split('\n', 1)[-1]) == result):
                    readbacks.append({'job_id': event['job_id'], 'child_job_id': result['job_id'],
                                      'completed': result.get('completed'), 'request_id': record.get('request_id'),
                                      'observation': 'backend_prefetch_and_matching_actual_model_context'})
    return readbacks


def _warning_classifications(artifact, children, calc_observations):
    classifications = []
    for calc in calc_observations:
        if calc['status'] != 'pass':
            classifications.append({'kind': 'calculation_construction_or_binding', 'calc_id': calc['calc_id'],
                'acceptance_reason': calc.get('reason'), 'used_in_report': any(
                    c.get('calc_id') == calc['calc_id'] for j in children for c in (j.get('report') or {}).get('claims', [])),
                'note': 'A rejected earlier attempt remains in history; it does not invalidate a later correctly bound report.'})
    for job in children:
        report, verification = job.get('report') or {}, job.get('verification') or {}
        for problem in verification.get('problems', []):
            where = problem.get('where', '')
            text = report.get('summary', '') if where == 'summary' else ''
            match = re.fullmatch(r'key_findings\[(\d+)\]', where)
            if match and int(match[1]) <= len(report.get('key_findings', [])):
                text = report['key_findings'][int(match[1])-1].get('text', '')
            date_subtraction = (problem.get('reason') == '可见文本的实体简称无法与绑定事实实体对应'
                                and bool(re.search(r'20\d{2}年(?:度)?减20\d{2}年(?:度)?', text)))
            classifications.append({'kind': 'date_subtraction_entity_prefix_false_positive_candidate' if date_subtraction else 'production_verification_warning',
                                    'job_id': job['id'], 'where': where, 'text': text, 'reason': problem.get('reason'),
                                    'scope': 'narrow offline classification; original verification stays unchanged'})
        referenced = {c.get('calc_id') for c in report.get('claims', []) if c.get('calc_id')}
        rows = [c for c in artifact.get('calculations', []) if c.get('job_id') == job['id']]
        count = (verification.get('calculations') or {}).get('total')
        for message in artifact.get('messages', []):
            content = message.get('content', '')
            if (message.get('role') == 'assistant' and job['id'] in content
                    and '三项计算都已通过核验' in content and count == 3 and len(rows) != 3):
                classifications.append({'kind': 'verification_count_wording_ambiguous', 'message_id': message.get('id'),
                    'job_id': job['id'], 'referenced_calc_ids': sorted(referenced), 'stored_calc_records': len(rows),
                    'verified_calculation_reference_positions': count,
                    'reason': 'Three checked report positions are not three distinct calculations; the report binds one corrected calculation.'})
            if (message.get('role') == 'assistant' and job['id'] in content and '不影响两个原始数值和差额本身' in content
                    and (verification.get('semantic_review') or {}).get('status') != 'completed'):
                classifications.append({'kind': 'semantic_assurance_exceeds_completed_review', 'message_id': message.get('id'),
                    'job_id': job['id'], 'reason': 'Numeric correctness can be independently established, but incomplete semantic review cannot itself justify this assurance.'})
    return classifications


def audit_background(artifact, trace, ledger, gold):
    """Return observations only. Missing observations never become a pass."""
    jobs = artifact.get('jobs', [])
    children = [job for job in jobs if job.get('mode') != 'chat']
    child_ids = {job.get('id') for job in children}
    observations = tool_observations(artifact, trace)
    links = {(r.get('parent_id'), r.get('job_id')) for r in trace if r.get('kind') == 'child_created'}
    starts = [o for o in observations if o['name'] == 'start_financial_research'
              and o['result'].get('ok') is True and o['result'].get('job_id') in child_ids
              and (o['job_id'], o['result']['job_id']) in links]
    registered, facts = _fact_records(artifact, observations, gold, child_ids)
    calc_observations = [_calculation(row, registered, gold['calculation_reference'])
                         for row in artifact.get('calculations', []) if row.get('job_id') in child_ids]
    calculations = {(r['job_id'], r['calc_id']): r for r in calc_observations}
    reports = [{'job_id': job['id'], **_report_check({**job, '_artifact': artifact}, gold, registered, calculations)}
               for job in children]
    semantics = [{'job_id': job['id'], **_semantic(job)} for job in children]
    budget = ledger_audit(ledger, trace)
    execution = {'status': 'pass' if children and all(j.get('status') == 'succeeded' for j in children) else 'fail',
                 'jobs': [{'job_id': j.get('id'), 'execution_status': j.get('status')} for j in children]}
    delegation = {'status': 'pass' if starts and {s['result']['job_id'] for s in starts} == child_ids else 'unknown',
                  'started_jobs': [s['result']['job_id'] for s in starts]}
    readbacks = _readbacks(artifact, trace, observations, child_ids)
    numeric = _status(reports)
    hard_status = _status([budget, execution, delegation, {'status': numeric}])
    quality = _status([{'status': hard_status}, {'status': _status(semantics)}])
    reasons = sorted({reason for report in reports for reason in report['reason_codes']}
                     | set(budget['reason_codes'])
                     | ({'execution_incomplete'} if execution['status'] != 'pass' else set())
                     | ({'delegation_not_fully_observed'} if delegation['status'] != 'pass' else set())
                     | ({'semantic_not_fully_supported'} if _status(semantics) != 'pass' else set()))
    reference = gold['calculation_reference']
    raw = _decimal(reference['current']) - _decimal(reference['previous'])
    return {'schema_version': 1, 'mode': 'offline_saved_background_audit', 'scorer': SCORER,
            'model_calls': 0, 'external_requests': 0,
            'acceptance': {'numeric_and_source_status': hard_status, 'quality_status': quality,
                           'reason_codes': reasons, 'not_a_capability_or_improvement_estimate': True},
            'canonical': {'current_yuan': reference['current'], 'previous_yuan': reference['previous'],
                          'difference_yuan': format(raw, '.2f'), 'difference_yi_exact': str(raw / Decimal('100000000')),
                          'difference_yi_display': str((raw / Decimal('100000000')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)),
                          'currency': 'CNY', 'display_precision': 2, 'rounding': 'ROUND_HALF_UP'},
            'phases': {'delegation': delegation, 'execution': execution, 'budget': budget,
                       'report': reports, 'semantic_review': semantics,
                       'readback': {'status': 'observed' if readbacks else 'not_observed', 'observations': readbacks,
                                    'scope': 'observation only; this audit does not start follow-up or require later-stage work'}},
            'fact_observations': facts, 'calculation_observations': calc_observations,
            'warning_classifications': _warning_classifications(artifact, children, calc_observations),
            'observation_scope': 'saved trace/artifacts and frozen document identity/page metadata; no new PDF extraction or model review'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case-dir', required=True, type=Path)
    parser.add_argument('--ledger', type=Path, default=Path(LEDGER))
    parser.add_argument('--gold', type=Path, default=Path('evals/versions/agent-repair-v2/agent-gold.json'))
    parser.add_argument('--case-id', default='background-v2-001')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    paths = {'artifacts': args.case_dir / 'artifacts.json', 'trace': args.case_dir / 'model-trace.jsonl',
             'ledger': args.ledger, 'gold': args.gold}
    for name, path in [('trial_manifest', args.case_dir.parent / 'manifest.json'),
                       ('saved_grading', args.case_dir / 'result.json')]:
        if path.exists():
            paths[name] = path
    raw = {name: path.read_bytes() for name, path in paths.items()}
    artifact = json.loads(raw['artifacts'], parse_float=str)
    # Public payload hashing must preserve the JSON number types used by the
    # request serializer. Financial arguments/results are embedded JSON strings
    # and parsed independently with parse_float=str by _object.
    trace = [json.loads(line) for line in raw['trace'].splitlines() if line.strip()]
    result = audit_background(artifact, trace, json.loads(raw['ledger']), json.loads(raw['gold'])[args.case_id])
    if 'saved_grading' in raw:
        grading = json.loads(raw['saved_grading'])
        result['saved_grading_observation'] = {key: grading.get(key) for key in (
            'run_validity', 'execution_status', 'quality_status', 'reason_codes', 'stages')}
        result['saved_grading_observation']['scope'] = 'preserved run output, not this independent audit verdict'
    result['input_manifest'] = {name: {'path': str(paths[name].resolve()), 'sha256': hashlib.sha256(data).hexdigest()}
                                for name, data in raw.items()}
    result['scorer_manifest'] = {str(path.relative_to(Path(__file__).parents[1])): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in (Path(__file__), Path(__file__).with_name('agent_checks.py'), Path(__file__).with_name('graders.py'))}
    rendered = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    if args.output:
        with args.output.open('x', encoding='utf-8') as handle:
            handle.write(rendered)
    else:
        print(rendered, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
