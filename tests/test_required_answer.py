"""Dependency delivery is distinct from whole-report success; no live requests."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import time

import pytest

from app.agent.runner import _review_evidence
from app.agent.verify import verify_report
from app.assistant.required_answer import _entity_in_question, build_required_answer
from app.assistant.research_result import read_research_result
from app.assistant.verification_guard import build_verification_guard
from app.db import db_conn
from app.model.adapter import ModelResponse
from evals.numeric_replay import build_numeric_report
from evals.review_repair import copy_saved_database
from fake_adapter import FakeAdapter
from test_numeric_decimal_pipeline import bound_decimal_pipeline, calculate

QUESTION = '核对贵州茅台酒股份有限公司2024年与2023年合并营业收入，计算差额（亿元、两位小数），给出两笔原始元数值和原文页码。'


@pytest.mark.parametrize('subject', ['贵州茅台集团', '贵州茅台子公司', '贵州茅台酒股份有限公司子公司',
                                      '贵州茅台 集团', '贵州茅台 子公司', '“贵州茅台”集团',
                                      '贵州茅台营业部', '贵州茅台酒股份有限公司营业部',
                                      '贵州茅台合并集团', '贵州茅台年报公司',
                                      '贵州茅台，五粮液', '请不要核对贵州茅台',
                                      '不是贵州茅台', '排除贵州茅台', '其他公司而非贵州茅台', '贵州茅台和其他公司'])
def test_entity_task_ownership_is_not_a_name_substring_or_rejected_alternative(subject):
    record = {'entity': '贵州茅台酒股份有限公司', 'source_bound_aliases': [
        {'alias': '贵州茅台', 'entity': '贵州茅台酒股份有限公司'}]}
    assert not _entity_in_question(record, '核对' + subject + '2024年与2023年合并营业收入差额')


@pytest.mark.parametrize('subject', ['贵州茅台', '贵州茅台酒股份有限公司'])
def test_entity_task_ownership_accepts_only_bound_name_with_a_subject_boundary(subject):
    record = {'entity': '贵州茅台酒股份有限公司', 'source_bound_aliases': [
        {'alias': '贵州茅台', 'entity': '贵州茅台酒股份有限公司'}]}
    assert _entity_in_question(record, '请研究' + subject + '2024年年报，核对2024年与2023年合并营业收入差额')
    assert not _entity_in_question({**record, 'source_bound_aliases': []}, '请研究贵州茅台2024年年报')


def _review_double(messages):
    payload = json.loads(messages[1]['content'])
    return ModelResponse(message={'content': json.dumps({'checks': [
        {'finding_index': item['finding_index'],
         'status': 'insufficient' if item['where'].startswith('limitations[') else 'supports',
         'reason': '仅为离线测试替身的显式意见，不代表模型验证'} for item in payload['findings']]}, ensure_ascii=False)},
        finish_reason='stop', usage={'prompt_tokens': 1, 'completion_tokens': 1})


@pytest.fixture
def required_context(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    calc = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    report = build_numeric_report(facts, calc, question=QUESTION)
    # An ancillary, unbound execution count fails the full program check and
    # has insufficient semantic support. It is not a financial dependency.
    report['limitations'] = ['本次未查询任何外部网络。', '存在2条未经核对的执行范围说明。']
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE jobs SET question=? WHERE id=?', (QUESTION, ctx.job_id))
    with db_conn(env.db_path) as conn:
        report['semantic_review'] = _review_evidence(conn, env, FakeAdapter([_review_double] * 20),
                                                    ctx.job_id, report, time.monotonic())
    verification = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id=?",
                     (json.dumps(report, ensure_ascii=False), json.dumps(verification), ctx.job_id))
    return env, ctx, report, verification, facts, calc


def _build(context, report=None, verification=None):
    env, ctx, original, checked, _, _ = context
    with db_conn(env.db_path) as conn:
        return build_required_answer(conn, ctx.job_id, report or original, verification or checked)


def _items(receipt):
    return {item['id']: item for item in receipt['items']}


def test_nonrequired_failure_does_not_hide_proven_originals_and_difference(required_context):
    _, _, report, verification, _, _ = required_context
    old = deepcopy(report)
    assert not verification['all_checks_passed']
    receipt = _build(required_context)
    assert receipt['status'] == 'complete', receipt
    assert receipt['delivered_count'] == 3
    assert all(item['dependencies'] for item in receipt['items'])
    assert '2024年度合并营业收入原值：170,899,152,276.34 元' in receipt['text']
    assert '2023年度合并营业收入原值：147,693,604,994.14 元' in receipt['text']
    assert '2024年减2023年' in receipt['text'] and '232.06 亿元' in receipt['text']
    assert receipt['text'].count('PDF第63页') == 2
    assert receipt['full_task_completed'] is False and receipt['execution_constraints'] == 'not_assessed'
    assert report == old


@pytest.mark.parametrize('status', ['insufficient', 'contradicts'])
def test_one_original_core_semantic_gap_blocks_it_and_its_difference_only(required_context, status):
    report = deepcopy(required_context[2])
    next(item for item in report['semantic_review']['checks'] if item['where'] == 'key_findings[2]')['status'] = status
    receipt = _build(required_context, report)
    items = _items(receipt)
    assert items['original_2024']['status'] == 'deliverable'
    assert items['original_2023']['status'] == items['difference']['status'] == 'unavailable'
    assert '147,693,604,994.14' not in receipt['text'] and '232.06' not in receipt['text']
    assert 'key_findings[2]:core_semantic_not_supported' in items['original_2023']['reasons']


def test_difference_semantic_gap_does_not_run_backwards_and_hide_its_inputs(required_context):
    report = deepcopy(required_context[2])
    next(item for item in report['semantic_review']['checks'] if item['where'] == 'claims[3]')['status'] = 'insufficient'
    items = _items(_build(required_context, report))
    assert items['original_2024']['status'] == items['original_2023']['status'] == 'deliverable'
    assert items['difference']['status'] == 'unavailable'


@pytest.mark.parametrize('change', [
    lambda report: report['key_findings'][1].update(text='其他公司2023年度合并营业收入147693604994.14元。'),
    lambda report: report['key_findings'][1].update(text='贵州茅台酒股份有限公司2023年度母公司营业收入147693604994.14元。'),
    lambda report: report['key_findings'][1].update(text='贵州茅台酒股份有限公司2022年度合并营业收入147693604994.14元。'),
    lambda report: report['key_findings'][1].update(text='贵州茅台酒股份有限公司2023年度合并营业总收入147693604994.14元。'),
    lambda report: report['key_findings'][1].update(text='贵州茅台酒股份有限公司2023年度合并营业收入147693604994.14亿元。'),
    lambda report: report['key_findings'][1].update(data_citations=[{'data_id': report['claims'][1]['fact_id']}]),
])
def test_wrong_core_dimensions_or_reference_types_still_block(required_context, change):
    report = deepcopy(required_context[2])
    change(report)
    receipt = _build(required_context, report)
    assert _items(receipt)['original_2023']['status'] == 'unavailable'
    assert _items(receipt)['difference']['status'] == 'unavailable'
    assert any('program_check_failed' in reason for reason in _items(receipt)['original_2023']['reasons'])


@pytest.mark.parametrize('mutation', ['duplicate', 'missing', 'wrong_where', 'wrong_claim_ids', 'fingerprint', 'registry'])
def test_core_semantic_receipts_must_be_current_unique_and_position_bound(required_context, mutation):
    report = deepcopy(required_context[2])
    review = report['semantic_review']
    check = next(item for item in review['checks'] if item['where'] == 'key_findings[1]')
    if mutation == 'duplicate':
        review['checks'].append(dict(check))
    elif mutation == 'missing':
        review['checks'].remove(check)
    elif mutation == 'wrong_where':
        check['where'] = 'key_findings[2]'
    elif mutation == 'wrong_claim_ids':
        check['claim_ids'] = ['revenue_2023']
    elif mutation == 'fingerprint':
        review['evidence_fingerprints'][str(check['finding_index'])] = 'invented'
    else:
        next(item for item in review['review_items'] if item['where'] == 'key_findings[1]')['claim_ids'] = []
    receipt = _build(required_context, report)
    assert _items(receipt)['original_2024']['status'] == _items(receipt)['difference']['status'] == 'unavailable'


def test_changed_source_cannot_reuse_support_or_stored_verified_status(required_context):
    env, ctx, report, _, _, _ = required_context
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE chunks SET text=text||' changed' WHERE id=320")
    receipt = _build(required_context)
    assert receipt['status'] == 'unavailable' and receipt['text'] == ''


def test_wrong_stored_fact_page_is_not_trusted(required_context):
    env, _, _, _, facts, _ = required_context
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE financial_facts SET page=64 WHERE id=?', (facts['2023']['fact_id'],))
    receipt = _build(required_context)
    assert _items(receipt)['original_2023']['status'] == 'unavailable'
    assert 'source_page_not_verified' in _items(receipt)['original_2023']['reasons']


@pytest.mark.parametrize('replacement', [
    '其他公司2024年与2023年合并营业收入差额，亿元两位小数及页码',
    '贵州茅台酒股份有限公司2024年与2023年母公司营业收入差额，亿元两位小数及页码',
    '贵州茅台酒股份有限公司2024年与2023年合并营业总收入差额，亿元两位小数及页码',
    '贵州茅台酒股份有限公司2023年与2024年合并营业收入差额，亿元两位小数及页码',
    '贵州茅台酒股份有限公司2024年与2023年合并营业收入差额，亿元三位小数及页码',
    '贵州茅台酒股份有限公司2024年与2023年合并营业收入差额，万元两位小数及页码',
])
def test_actual_task_dimensions_and_calculation_order_cannot_be_changed(required_context, replacement):
    env, ctx, _, _, _, _ = required_context
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE jobs SET question=? WHERE id=?', (replacement, ctx.job_id))
    receipt = _build(required_context)
    assert _items(receipt)['difference']['status'] == 'unavailable'


def test_program_pass_alone_does_not_create_semantic_support(required_context):
    report = deepcopy(required_context[2])
    report.pop('semantic_review')
    receipt = _build(required_context, report)
    assert receipt['status'] == 'unavailable' and receipt['text'] == ''


def test_reversed_real_calculation_is_rejected_even_with_fresh_supporting_test_review(required_context):
    env, ctx, _, _, facts, _ = required_context
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (ctx.job_id,))
    reversed_calc = calculate(ctx, facts, expression='previous-current', output_unit='亿元', display_precision=2)
    report = build_numeric_report(facts, reversed_calc, question=QUESTION)
    with db_conn(env.db_path) as conn:
        report['semantic_review'] = _review_evidence(conn, env, FakeAdapter([_review_double] * 20),
                                                    ctx.job_id, report, time.monotonic())
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (ctx.job_id,))
    verification = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    receipt = _build(required_context, report, verification)
    assert _items(receipt)['original_2024']['status'] == _items(receipt)['original_2023']['status'] == 'deliverable'
    assert _items(receipt)['difference']['status'] == 'unavailable'
    assert _items(receipt)['difference']['reasons'] == ['unique_exact_ordered_bound_calculation_required']


def test_nonstandard_rounding_is_not_silently_accepted_by_the_narrow_contract(required_context):
    env, ctx, _, _, facts, _ = required_context
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (ctx.job_id,))
    rounded = calculate(ctx, facts, output_unit='亿元', display_precision=2, rounding='ROUND_DOWN')
    report = build_numeric_report(facts, rounded, question=QUESTION)
    with db_conn(env.db_path) as conn:
        report['semantic_review'] = _review_evidence(conn, env, FakeAdapter([_review_double] * 20),
                                                    ctx.job_id, report, time.monotonic())
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (ctx.job_id,))
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    receipt = _build(required_context, report, checked)
    assert _items(receipt)['difference']['status'] == 'unavailable'


def test_guard_keeps_whole_draft_rejection_and_uncertified_overall_state(required_context):
    _, ctx, report, verification, _, _ = required_context
    receipt = _build(required_context)
    fetched = {'ok': True, 'completed': True, 'job_id': ctx.job_id, 'report': report,
               'verification': {**verification, 'semantic_review': report['semantic_review']}, 'required_answer': receipt}
    checker = build_verification_guard([fetched])
    assert checker.state_only_reasons()
    assert checker.issues('这些不足不会影响数值，全部核验通过。')
    text = checker.safe_reply()
    assert '170,899,152,276.34' in text and '147,693,604,994.14' in text and '232.06' in text
    assert '完整报告与执行范围说明仍未认证完成' in text
    assert 'limitations[1]' in text and 'limitations[2]' in text
    assert '本轮原值答复未完成' not in text


@pytest.mark.parametrize('broken', ['core_semantics', 'changed_source', 'stale_review'])
def test_applicable_rejected_receipt_cannot_fall_back_to_stored_inventory_even_if_program_passed(required_context, broken):
    env, ctx, original, verification, facts, calc = required_context
    report = deepcopy(original)
    if broken == 'core_semantics':
        for check in report['semantic_review']['checks']:
            if check['where'] in {'claims[1]', 'claims[2]'}:
                check['status'] = 'insufficient'
    elif broken == 'changed_source':
        with db_conn(env.db_path) as conn:
            conn.execute("UPDATE chunks SET text=text||' changed' WHERE id=320")
    else:
        report['semantic_review']['evidence_fingerprints'] = {}
    receipt = _build(required_context, report)
    assert receipt['applicable'] and receipt['status'] == 'unavailable'
    # This inventory is deliberately tempting and still carries old verified
    # statuses. The current item-level rejection must be authoritative.
    fetched = {'ok': True, 'completed': True, 'job_id': ctx.job_id, 'report': report,
               'financial_facts': [{**fact, 'status': 'verified', 'period_end': year + '-12-31',
                                    'page': 63} for year, fact in facts.items()],
               'calculations': [calc], 'required_answer': receipt,
               'verification': {**verification, 'all_checks_passed': True,
                                'semantic_review': report['semantic_review']}}
    text = build_verification_guard([fetched]).safe_reply()
    for amount in ('170,899,152,276.34', '170899152276.34', '147,693,604,994.14', '147693604994.14', '232.06'):
        assert amount not in text
    assert '依赖核对尚未完成' in text


def test_saved_v6_review_does_not_survive_changed_evidence_contract_or_reenter_inventory_renderer(tmp_path, monkeypatch):
    from app.agent.evidence_review import REVIEW_BATCH_VERSION
    source_dir = Path(__file__).resolve().parents[1] / 'data/evaluations/harness-live-v6-20261022/current-live/background-v2-001'
    source = source_dir / 'evaluation.sqlite'
    if not source.exists():
        pytest.skip('saved v6 development trial unavailable')
    files = [path for path in source_dir.iterdir() if path.is_file()]
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    db = tmp_path / 'v6-replay.sqlite'
    copy_saved_database(db, source)
    monkeypatch.setattr('app.agent.runner._model_call', lambda *args, **kwargs: pytest.fail('no model calls in required-answer replay'))
    with db_conn(db) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE mode='materials' AND report_json IS NOT NULL").fetchone()
        original = job['report_json'], job['verification_json']
        report, verification = json.loads(original[0]), json.loads(original[1])
        assert verification['all_checks_passed'] is False  # Retain the historical parser failure.
        assert report['semantic_review']['version'] != REVIEW_BATCH_VERSION
        receipt = build_required_answer(conn, job['id'], report, verification)
        # The new typed-origin/system contract requires an actual new review.
        # Fresh numeric verification alone cannot relabel saved v6 opinions as
        # support under the current evidence identity.
        assert receipt['applicable'] and receipt['status'] == 'unavailable', receipt
        assert receipt['text'] == '' and receipt['full_task_completed'] is False
        assert all('semantic_registry_unknown_or_stale' in item['reasons']
                   for item in receipt['items'] if item['id'].startswith('original_'))
        assert receipt['current_program_all_checks_passed'] is True  # Current parser independently rechecked.
        parent = conn.execute("SELECT * FROM conversation_messages WHERE role='assistant' AND job_id IN "
                              "(SELECT id FROM jobs WHERE mode='chat') ORDER BY id DESC LIMIT 1").fetchone()
        fetched = read_research_result(conn, parent['job_id'], parent['id'], job['id'])
        assert fetched['ok'] and fetched['required_answer']['status'] == 'unavailable'
        assert fetched['verification']['all_checks_passed'] is False
        for global_program_pass in (False, True):
            projected = deepcopy(fetched)
            projected['verification']['all_checks_passed'] = global_program_pass
            reply = build_verification_guard([projected]).safe_reply()
            for amount in ('170,899,152,276.34', '170899152276.34', '147,693,604,994.14', '147693604994.14', '232.06'):
                assert amount not in reply
            assert '依赖核对尚未完成' in reply and '完整答复' in reply
            for issue in build_verification_guard([fetched]).states[job['id']]['issues']:
                assert issue['where'] in reply
        assert tuple(conn.execute('SELECT report_json,verification_json FROM jobs WHERE id=?', (job['id'],)).fetchone()) == original
    assert before == {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
