"""Deliver a narrow requested answer from a freshly checked dependency closure.

This is not approval of a report or of an arbitrary model draft. Only the
annual, single-metric FinancialFact subtraction contract is implemented. Every
financial item also needs an unchanged, supporting semantic review of its own
core claims. Missing proof stays missing; execution assertions are never inferred.
"""
from collections import Counter
from decimal import Decimal
import hashlib
import json
import re

from ..agent.evidence_review import build_review_batches, review_evidence_fingerprint
from ..agent.numeric_chain import source_bound_aliases, verified_calculation, visible_claims
from ..agent.task_contract import task_contract
from ..agent.verify import _check_citation, verify_report
from ..financial_facts import verify_financial_fact
from ..research_store import get_job_scope
from ..verification_view import CURRENT_VERIFICATION_VERSION

VERSION = 'required-answer-v1'


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _fingerprints(plan):
    """Same evidence identity as runner._review_evidence, without a model call."""
    result = {}
    for batch in plan['batches']:
        payload = json.loads(batch['messages'][1]['content'])
        for item in payload['findings']:
            result[str(item['global_finding_index'])] = review_evidence_fingerprint(
                item, payload, plan.get('version'), batch['messages'][0]['content'])
    return result


def _closure(views, definitions, *, kind, record_id):
    """Follow proof dependencies, not reverse links from every derived consumer.

    A difference depends on its two originals. An original does not depend on a
    downstream difference or mixed summary. Direct single-fact displays remain
    part of the original's contract, including their row/column labels.
    """
    selected = set()
    for view in views:
        related = [view['item'], *[definitions[cid] for cid in view['claim_ids'] if cid in definitions]]
        facts = {item['fact_id'] for item in related if isinstance(item.get('fact_id'), str)}
        calcs = {item['calc_id'] for item in related if isinstance(item.get('calc_id'), str)}
        if kind == 'fact':
            matched = facts == {record_id} and not calcs
        else:
            matched = calcs == {record_id}
        if matched:
            selected.add(view['where'])
    # Never assume that a numeric table's headings are cosmetic.
    for where in list(selected):
        match = re.fullmatch(r'comparison\.rows\[(\d+)\]\[(\d+)\]', where)
        if match:
            selected.update({f'comparison.rows[{match[1]}][1]', f'comparison.headers[{match[2]}]', 'comparison.title'})
    available = {view['where'] for view in views}
    return selected & available


def _semantic_gate(where_set, views, review, plan, current_hashes, program):
    if not where_set:
        return ['core_claim_missing'], []
    positions = {view['where']: index for index, view in enumerate(views, 1)}
    checks = [item for item in review.get('checks', []) if isinstance(item, dict)]
    counts = Counter(item.get('finding_index') for item in checks if type(item.get('finding_index')) is int)
    by_index = {item.get('finding_index'): item for item in checks if type(item.get('finding_index')) is int}
    registry = [item for item in review.get('review_items', []) if isinstance(item, dict)]
    reg_counts = Counter(item.get('finding_index') for item in registry if type(item.get('finding_index')) is int)
    reg = {item.get('finding_index'): item for item in registry if type(item.get('finding_index')) is int}
    expected_na = set(plan['not_applicable_indices'])
    saved_semantic = review.get('semantic_claim_indices')
    if (review.get('status') not in {'completed', 'partial'} or review.get('version') != plan['version']
            or not isinstance(saved_semantic, list)
            or saved_semantic != plan['semantic_claim_indices']
            or review.get('total_visible_claims') != len(views)):
        return ['semantic_registry_unknown_or_stale'], []
    failures, receipts = [], []
    for where in sorted(where_set, key=positions.get):
        index = positions[where]
        view = views[index - 1]
        if (reg_counts[index] != 1 or reg.get(index, {}).get('where') != where
                or reg.get(index, {}).get('claim_ids') != view['claim_ids']):
            failures.append(where + ':semantic_registry_mismatch')
            continue
        errors = [item for item in program.get('problems', []) if isinstance(item.get('where'), str)
                  and (item['where'] == where or item['where'].startswith(where + '.') or item['where'].startswith(where + '['))]
        if errors:
            failures.append(where + ':program_check_failed')
        if index in expected_na:
            if index not in review.get('not_applicable_indices', []):
                failures.append(where + ':structural_classification_changed')
            continue
        check = by_index.get(index, {})
        if (counts[index] != 1 or check.get('where') != where or check.get('claim_ids') != view['claim_ids']
                or check.get('status') != 'supports'):
            failures.append(where + ':core_semantic_not_supported')
        fingerprint = current_hashes.get(str(index))
        if not fingerprint or review.get('evidence_fingerprints', {}).get(str(index)) != fingerprint:
            failures.append(where + ':semantic_evidence_changed_or_unrecorded')
        receipts.append({'where': where, 'finding_index': index, 'claim_ids': view['claim_ids'],
                         'semantic_status': check.get('status', 'unknown'), 'evidence_fingerprint': fingerprint,
                         'program_status': 'failed' if errors else 'verified'})
    return failures, receipts


def _entity_in_question(record, question):
    names = {record.get('entity')} | {alias.get('alias') for alias in record.get('source_bound_aliases', [])
                                    if alias.get('entity') == record.get('entity')}
    names = {name for name in names if isinstance(name, str) and len(name) >= 2}
    # A name occurring inside a subsidiary/group name or a rejected alternative
    # is not the selected issuer. This finite task grammar deliberately declines
    # ambiguity rather than doing unrestricted natural-language entity inference.
    if re.search(r'不是|而非|排除|(?:不|不要|不得|不应)(?:研究|核对|使用|采用|选取|比较)|(?:和|与|及|、)[^，,。；;]{0,30}公司', question):
        return False
    for name in names:
        for match in re.finditer(re.escape(name), question):
            before, after = question[:match.start()], question[match.end():]
            prefix = re.split(r'[，,。；;：:\n]', before)[-1].strip(' \t\r\n《“"（(')
            left = not prefix or re.fullmatch(r'(?:请)?(?:研究|核对|分析|计算|比较|查看|读取|展示|根据|使用|所选|关于|对|请)', prefix)
            # Whitespace, quotes and punctuation are separators to consume,
            # never proof that a longer group/subsidiary name has ended.
            suffix = re.sub(r'^[\s》”"）)，,：:]+', '', after)
            right = not suffix or re.match(
                r'(?:的)?(?:(?:19|20)\d{2}年|(?:合并|母公司)(?=(?:19|20)\d{2}年)|'
                r'(?:年报|年度报告|财报|财务报表)(?=$|[，,。；;：:]|(?:19|20)\d{2}年)|'
                r'(?:合并|母公司)?(?:营业总收入|营业收入|归母净利润|净利润|总资产|经营活动产生的现金流量净额)'
                r'(?=$|[，,。；;：:]|差额|比较|原值|为|(?:19|20)\d{2}年))', suffix)
            if left and right:
                return True
    return False


def build_required_answer(conn, job_id, report, verification):
    """Backend only: call with the complete saved report before bounded projection."""
    job = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    result = {'version': VERSION, 'authority': 'backend_current_evidence', 'job_id': job_id,
              'applicable': False, 'status': 'unavailable', 'items': [], 'text': '', 'full_task_completed': False,
              'execution_constraints': 'not_assessed', 'report_overall_status': 'not_certified',
              'scope': 'requested_financial_items_only'}
    if job is None or job['status'] != 'succeeded' or not isinstance(report, dict):
        return {**result, 'reason': 'completed_saved_report_required'}
    contract = task_contract(job['question'])
    if contract['kind'] != 'annual_metric_difference' or report.get('schema_version') != '3':
        return {**result, 'reason': 'task_or_report_contract_not_supported'}
    result['applicable'] = True
    if verification.get('verification_version') != CURRENT_VERIFICATION_VERSION:
        return {**result, 'reason': 'current_verification_version_required'}
    # This first contract does not resolve omitted/ambiguous accounting scope.
    accounting_scope = {'合并': 'consolidated', '母公司': 'parent'}.get(contract.get('accounting_scope'))
    if accounting_scope is None or ('合并' in job['question'] and '母公司' in job['question']):
        return {**result, 'reason': 'requested_accounting_scope_unknown'}
    sources, _ = get_job_scope(conn, job_id)
    scope = {source['id']: source for source in sources}
    db_path = next((row['file'] for row in conn.execute('PRAGMA database_list') if row['name'] == 'main'), None)
    if not db_path:
        return {**result, 'reason': 'persistent_evidence_database_required'}
    result.update(question_sha256=_hash(job['question']), report_sha256=_hash(report),
                  metric=contract['metric'], years=contract['years'], accounting_scope=contract['accounting_scope'])
    try:
        review = report.get('semantic_review') or {}
        if not isinstance(review, dict):
            return {**result, 'reason': 'semantic_review_missing'}
        # Supplements originate in the backend review receipt, never in a model
        # report field. The plan validates current task, chunk and excerpt again.
        plan = build_review_batches(db_path, job_id, report,
                                    supplemental_citations=review.get('supplemental_citations'))
        hashes = _fingerprints(plan)
        program = verify_report(db_path, job_id, list(scope), report)
        views = visible_claims(report)
        # A healthy readback also needs the ancillary review to describe this
        # exact report/evidence snapshot. Core receipts alone do not certify it.
        report_failures, _ = _semantic_gate({view['where'] for view in views}, views,
                                            review, plan, hashes, program)
        result['current_report_semantic_complete'] = (
            not report_failures and review.get('status') == 'completed'
            and not review.get('registry_warnings')
            and review.get('not_applicable_indices') == plan['not_applicable_indices'])
        claim_list = [item for item in report.get('claims', []) if isinstance(item, dict)]
        ids = [item.get('claim_id') for item in claim_list]
        if any(not isinstance(identity, str) or not identity for identity in ids) or len(ids) != len(set(ids)):
            return {**result, 'reason': 'claim_registry_ambiguous'}
        definitions = {item['claim_id']: item for item in claim_list}
        fact_ids = {item['fact_id'] for item in claim_list if isinstance(item.get('fact_id'), str)}
        facts = {}
        for fact_id in fact_ids:
            status, _, record = verify_financial_fact(conn, job_id, fact_id)
            if status == 'verified':
                facts[fact_id] = source_bound_aliases(conn, record)
        originals = {}
        for year in contract['years']:
            item = {'id': 'original_' + year, 'status': 'unavailable', 'reasons': [], 'dependencies': []}
            result['items'].append(item)
            candidates = [fact for fact in facts.values() if fact.get('metric') == contract['metric']
                          and fact.get('period_start') == year + '-01-01' and fact.get('period_end') == year + '-12-31'
                          and fact.get('source_bound_scope') == accounting_scope and fact.get('currency') == 'CNY'
                          and fact.get('unit') in {'元', '万元', '亿元'} and _entity_in_question(fact, job['question'])]
            if len(candidates) != 1:
                item['reasons'] = ['unique_verified_task_fact_required']
                continue
            fact = candidates[0]
            # The source's own original unit must be preserved. Do not call a
            # converted value an original yuan figure.
            if re.search(r'原始元|原始.{0,4}元数值', job['question']) and fact['unit'] != '元':
                item['reasons'] = ['source_original_is_not_yuan']
                continue
            closure = _closure(views, definitions, kind='fact', record_id=fact['fact_id'])
            failures, dependencies = _semantic_gate(closure, views, review, plan, hashes, program)
            citation = {key: fact[key] for key in ('source_id', 'chunk_id', 'page', 'excerpt')}
            location_status, _ = _check_citation(conn, scope, citation)
            if location_status != 'verified' or type(fact.get('page')) is not int or fact['page'] < 1:
                failures.append('source_page_not_verified')
            item.update(reasons=failures, dependencies=dependencies)
            if failures:
                continue
            originals[year] = fact
            item.update(status='deliverable', fact_id=fact['fact_id'], entity=fact['entity'],
                        metric=fact['metric'], accounting_scope=contract['accounting_scope'],
                        period_start=fact['period_start'], period_end=fact['period_end'],
                        value_text=fact['value_text'], unit=fact['unit'], currency=fact['currency'],
                        citation={key: citation[key] for key in ('source_id', 'chunk_id', 'page')},
                        location_method='replayed_fact_provenance_and_current_chunk_page')
        difference = {'id': 'difference', 'status': 'unavailable', 'reasons': [],
                      'depends_on': ['original_' + year for year in contract['years']], 'dependencies': []}
        result['items'].append(difference)
        if len(originals) != 2 or len({fact['entity'] for fact in originals.values()}) != 1:
            difference['reasons'] = ['both_same_entity_originals_must_be_deliverable']
        else:
            expected_facts = {fact['fact_id'] for fact in originals.values()}
            calculations = []
            for calc_id in {item['calc_id'] for item in claim_list if isinstance(item.get('calc_id'), str)}:
                status, _, calc = verified_calculation(conn, job_id, scope, calc_id)
                if (status != 'verified' or calc.get('numeric_version') != 'decimal-calc-v3'
                        or set(calc.get('fact_ids', [])) != expected_facts or len(calc.get('fact_ids', [])) != 2
                        or calc.get('year_subtraction_order') != {'minuend_year': contract['years'][0], 'subtrahend_year': contract['years'][1]}
                        or calc.get('currency') != 'CNY' or calc.get('precision_status') != 'exact'
                        or calc.get('rounding') != 'ROUND_HALF_UP'
                        or (contract.get('display_unit') and calc.get('display_unit') != contract['display_unit'])
                        or (contract.get('display_precision') is not None and calc.get('display_precision') != contract['display_precision'])):
                    continue
                calculations.append(calc)
            if len(calculations) != 1:
                difference['reasons'] = ['unique_exact_ordered_bound_calculation_required']
            else:
                calc = calculations[0]
                closure = _closure(views, definitions, kind='calculation', record_id=calc['calc_id'])
                failures, dependencies = _semantic_gate(closure, views, review, plan, hashes, program)
                difference.update(reasons=failures, dependencies=dependencies)
                if not failures:
                    difference.update(status='deliverable', calc_id=calc['calc_id'],
                        ordered_years=contract['years'], exact_value=calc['exact_value'], unit=calc['unit'],
                        display_value=calc['display_value'] or calc['exact_value'],
                        display_unit=calc['display_unit'] or calc['unit'], display_precision=calc['display_precision'],
                        rounding=calc['rounding'], input_fact_ids=sorted(expected_facts))
        lines = []
        for item in result['items']:
            if item['status'] != 'deliverable':
                continue
            if item['id'].startswith('original_'):
                lines.append(f"- {item['entity']} {item['period_start'][:4]}年度{item['accounting_scope']}{item['metric']}原值："
                             f"{format(Decimal(item['value_text']), ',f')} {item['unit']}（币种人民币）；PDF第{item['citation']['page']}页。")
            else:
                entity = next(iter(originals.values()))['entity']
                display_rule = (f"，四舍五入保留{item['display_precision']}位小数"
                                if item['display_precision'] is not None else '')
                lines.append(f"- {entity} {contract['accounting_scope']}{contract['metric']}计算差额"
                             f"（{contract['years'][0]}年减{contract['years'][1]}年，以两笔原值计算{display_rule}）："
                             f"{item['display_value']} {item['display_unit']}。")
        delivered = sum(item['status'] == 'deliverable' for item in result['items'])
        result.update(status='complete' if delivered == len(result['items']) else 'partial' if delivered else 'unavailable',
                      text='\n'.join(lines), delivered_count=delivered,
                      current_program_all_checks_passed=program['all_checks_passed'],
                      note='仅认证列出的必答金融项目及出处；不认证报告全文、执行否定声明或整体任务完成。')
        return result
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError) as error:
        # An unavailable receipt must never break the pre-existing conservative
        # result path, and may never turn a parser exception into a safe number.
        return {**result, 'status': 'unavailable', 'items': [], 'text': '',
                'reason': 'required_dependency_validation_unavailable', 'error_type': type(error).__name__}
