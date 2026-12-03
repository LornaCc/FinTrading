"""Read-only inventories for verification presentation; never replay or regrade a report.

Reference locations, distinct records and logged tool attempts are different units.
In particular, an unused calculation record is neither a failed report reference nor
evidence that the business operation requested by the user was performed correctly.
"""
import hashlib
import json


COUNT_VERSION = 'calculation-counts-v1'
_LIST_LIMIT = 30


def _list(value):
    return value if isinstance(value, list) else []


def _index(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def calculation_reference_locations(report):
    """Enumerate direct calc_id positions, not indirect claim_id reuse."""
    locations = []

    def add(item, where):
        if not isinstance(item, dict) or not ('calc_id' in item or item.get('type') == 'calculation'):
            return
        calc_id = item.get('calc_id')
        status = ('missing' if calc_id is None or calc_id == '' else
                  'valid' if isinstance(calc_id, str) and calc_id.strip() else 'invalid')
        locations.append({'where': where, 'calc_id': calc_id if status == 'valid' else None,
                          'id_status': status})

    for name in ('key_findings', 'claims'):
        for index, item in enumerate(_list(report.get(name)), 1):
            add(item, f'{name}[{index}]')
    comparison = report.get('comparison') or {}
    if isinstance(comparison, dict):
        table = comparison.get('table') or {}
        rows = comparison.get('rows', table.get('rows', []) if isinstance(table, dict) else [])
        for ri, row in enumerate(_list(rows), 1):
            for ci, item in enumerate(_list(row), 1):
                add(item, f'comparison.rows[{ri}][{ci}]')
    return locations


def _signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def calculation_counts(conn, job_id, report, *, location_checks=None,
                       replay_statuses=None, recorded_counts=None):
    """Count the complete report and same-job DB inventory, with bounded ID lists.

    A historical verification's location/replay outcomes may be displayed only when
    its inventory signature still matches. This function does no verification.
    """
    locations = calculation_reference_locations(report)
    referenced = {item['calc_id'] for item in locations if item['id_status'] == 'valid'}
    saved_rows = [dict(row) for row in conn.execute('SELECT * FROM calculations WHERE job_id=? ORDER BY id', (job_id,))]
    saved = {row['id'] for row in saved_rows}
    existing, missing = referenced & saved, referenced - saved
    signature = _signature({'report': {key: value for key, value in report.items() if key != 'semantic_review'},
                            'locations': locations, 'saved_records': saved_rows})
    matching = (isinstance(recorded_counts, dict) and recorded_counts.get('version') == COUNT_VERSION
                and recorded_counts.get('inventory_signature') == signature)
    checks = location_checks if location_checks is not None else []
    replay = replay_statuses or {}
    reference = {'total': len(locations),
                 'with_valid_id': sum(item['id_status'] == 'valid' for item in locations),
                 'missing_id': sum(item['id_status'] == 'missing' for item in locations),
                 'invalid_id': sum(item['id_status'] == 'invalid' for item in locations),
                 'missing_record': sum(item['calc_id'] in missing for item in locations),
                 'checked': len(checks), 'passed': sum(item.get('passed') is True for item in checks),
                 'failed': sum(item.get('passed') is False for item in checks),
                 'unchecked': max(0, len(locations) - len(checks))}
    unique = {'total': len(referenced), 'existing_records': len(existing), 'missing_records': len(missing),
              'replay_verified': sum(replay.get(calc_id) == 'verified' for calc_id in existing),
              'replay_failed': sum(calc_id in replay and replay[calc_id] != 'verified' for calc_id in existing),
              'replay_unchecked': sum(calc_id not in replay for calc_id in existing),
              'ids': sorted(referenced)[:_LIST_LIMIT], 'missing_ids': sorted(missing)[:_LIST_LIMIT]}
    checks_origin = 'current_verification' if location_checks is not None else 'not_replayed'
    if matching and location_checks is None:
        for key in ('checked', 'passed', 'failed', 'unchecked'):
            reference[key] = recorded_counts.get('reference_locations', {}).get(key, reference[key])
        for key in ('replay_verified', 'replay_failed', 'replay_unchecked'):
            unique[key] = recorded_counts.get('unique_referenced', {}).get(key, unique[key])
        checks_origin = 'stored_verification'
    events = conn.execute("SELECT detail_json FROM events WHERE job_id=? AND phase='tool' AND name IN ('calculate','calculate_difference')",
                          (job_id,)).fetchall()
    event_statuses = []
    for row in events:
        try:
            detail = json.loads(row['detail_json'] or '{}')
        except (ValueError, TypeError):
            detail = {}
        event_statuses.append(detail.get('ok') if isinstance(detail, dict) else None)
    return {'version': COUNT_VERSION, 'inventory_signature': signature,
            'scope': 'complete_report_and_same_job_saved_records', 'checks_origin': checks_origin,
            'reference_locations': reference, 'unique_referenced': unique,
            'task_records': {'saved': len(saved), 'referenced': len(existing), 'unreferenced': len(saved - referenced),
                             'unreferenced_ids': sorted(saved - referenced)[:_LIST_LIMIT]},
            'logged_tool_attempts': {'total': len(events), 'successful': sum(value is True for value in event_statuses),
                                    'failed': sum(value is False for value in event_statuses),
                                    'unknown': sum(value is not True and value is not False for value in event_statuses),
                                    'scope': 'saved_calculate_tool_events_only'},
            'lists_truncated': len(referenced) > _LIST_LIMIT or len(saved - referenced) > _LIST_LIMIT,
            'legacy_stats_semantics': 'calculations.total/ok/missing count reference checks; ok means record replay succeeded before display/input checks',
            'note': '位置数不等于独立计算数；未引用记录不自动判错。日志尝试数不代表缺失日志的历史调用；可重放不证明业务运算符合问题。'}


def semantic_review_summary(review):
    """Summarize the full review before bounded projection; N/A is not support."""
    checks = [item for item in _list(review.get('checks')) if isinstance(item, dict)]
    explicit = isinstance(review.get('semantic_claim_indices'), list)
    indices = {item for item in _list(review.get('semantic_claim_indices')) if _index(item)}
    na = {item for item in _list(review.get('not_applicable_indices')) if _index(item)}
    missing = {item for item in _list(review.get('missing_indices')) if _index(item)}
    warnings = []
    for name in ('semantic_claim_indices', 'not_applicable_indices', 'missing_indices'):
        invalid = sum(not _index(item) for item in _list(review.get(name)))
        if invalid:
            warnings.append({'field': name, 'invalid_index_count': invalid})
    if indices & na:
        warnings.append({'field': 'semantic_claim_indices', 'overlap_with_not_applicable': len(indices & na)})
    valid = {}
    for check in checks:
        index, status = check.get('finding_index'), check.get('status')
        if _index(index) and status in {'supports', 'insufficient', 'contradicts'} and index not in na:
            if not explicit or index in indices:
                valid[index] = check
    if explicit:
        missing |= indices - set(valid)
    # Old reviews have no explicit semantic registry; do not invent a total denominator.
    coverage = {'visible_items': review.get('total_visible_claims'),
                'semantic_items': len(indices) if explicit else None,
                'reviewed_semantic_items': len(valid), 'not_applicable_items': len(na),
                'missing_semantic_items': len(missing), 'denominator_explicit': explicit}
    totals = {status: sum(check['status'] == status for check in valid.values())
              for status in ('supports', 'insufficient', 'contradicts')}
    totals.update(unreviewed=len(missing), not_applicable=len(na))
    registry = {item.get('finding_index'): item for item in _list(review.get('review_items'))
                if isinstance(item, dict) and _index(item.get('finding_index'))}
    issues = []
    for index in sorted(set(valid) | missing):
        status = valid[index]['status'] if index in valid else 'unreviewed'
        if status == 'supports':
            continue
        item = {'finding_index': index, 'status': status}
        where = registry.get(index, {}).get('where') or valid.get(index, {}).get('where')
        if isinstance(where, str):
            item['where'] = where[:180]
        if index in valid and isinstance(valid[index].get('reason'), str):
            item['reason'] = valid[index]['reason'][:200]
        issues.append(item)
    return {'coverage': coverage, 'totals': totals, 'issues': issues, 'missing_indices': sorted(missing),
            'registry_warnings': warnings,
            'full_claim_support': (explicit and bool(indices) and not warnings and not missing and len(valid) == len(indices)
                                   and totals['supports'] == len(indices))}


def verification_summary(verification, counts, review):
    """A precise backend-written statement; program success is not overall quality."""
    references, unique, records = (counts[key] for key in ('reference_locations', 'unique_referenced', 'task_records'))
    text = (f"报告有{references['total']}处直接计算引用位置，涉及{unique['total']}个不同calc_id"
            f"（其中{unique['existing_records']}条属于本任务已保存记录）；"
            f"任务共保存{records['saved']}条计算记录，其中{records['unreferenced']}条未被本报告直接引用。")
    if references['missing_id'] or references['invalid_id'] or references['missing_record']:
        text += (f"缺少ID {references['missing_id']}处、无效ID {references['invalid_id']}处、"
                 f"引用记录不存在{references['missing_record']}处。")
    legacy = verification.get('verification_status') == 'legacy_unchecked'
    program = verification.get('all_checks_passed') is True and not legacy
    text += '程序核验' + ('尚未按当前版本重新执行。' if legacy else '通过。' if program else '未通过。')
    semantic = semantic_review_summary(review)
    coverage, totals = semantic['coverage'], semantic['totals']
    if coverage['denominator_explicit']:
        text += (f"语义复核覆盖{coverage['reviewed_semantic_items']}/{coverage['semantic_items']}个需复核位置；"
                 f"支持{totals['supports']}处、证据不足{totals['insufficient']}处、矛盾{totals['contradicts']}处、"
                 f"未复核{totals['unreviewed']}处；另有{totals['not_applicable']}处结构元数据不适用。")
    else:
        text += (f"语义复核状态为{review.get('status', 'not_run')}；已记录支持{totals['supports']}处、"
                 f"证据不足{totals['insufficient']}处、矛盾{totals['contradicts']}处、未复核{totals['unreviewed']}处，"
                 '历史记录未提供完整语义分母。')
    text += '计算可重放不证明业务运算符合问题；程序通过或复核完成均不等于报告整体结论正确。'
    return {'text': text, 'program_checks_passed': program,
            'semantic_status': review.get('status', 'not_run'),
            'semantic_coverage': coverage, 'semantic_totals': totals,
            'semantic_registry_warnings': semantic['registry_warnings'],
            'full_claim_support': semantic['full_claim_support'], 'overall_quality_assessed': False}
