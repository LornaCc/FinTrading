"""Offline output constraints, including the saved real no-impact failure."""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from app.assistant.research_result import read_research_result
from app.assistant.runner import _protect_report_verification
from app.assistant.verification_guard import build_verification_guard
from app.db import connect, db_conn, utcnow_iso
from app.verification_view import CURRENT_VERIFICATION_VERSION
from fake_adapter import FakeAdapter, tool_call_response
from test_assistant import answer, result, run, turn


def fetched(job_id='JA', *, program=True, completed=True, insufficient=1):
    review = {'status': 'completed', 'total_visible_claims': 3, 'semantic_claim_indices': [1, 2],
              'not_applicable_indices': [3], 'missing_indices': [],
              'checks': [{'finding_index': 1, 'status': 'supports'},
                         {'finding_index': 2, 'status': 'insufficient' if insufficient else 'supports', 'reason': '没有足够的口径证据'}],
              'review_items': [{'finding_index': 2, 'where': 'limitations[2]'}]}
    return {'ok': True, 'job_id': job_id, 'status': 'succeeded' if completed else 'running', 'completed': completed,
            'report': {'summary': '已保存的测试报告'},
            'verification': {'all_checks_passed': program, 'verification_version': CURRENT_VERIFICATION_VERSION,
                             'semantic_review': review,
                             'calculation_counts': {'unique_referenced': {'existing_records': 1},
                                                    'task_records': {'saved': 2}}}}


@pytest.mark.parametrize('text', [
    '这些不影响上面的两个数值和差额。', '这些问题不会影响结论。', '结论不受这些问题影响。',
    '所有核验均通过。', '全部核验通过。', '核验全部通过。', '语义复核通过。',
    '三项独立计算均已完成。', '共有3项计算。', '不能解释原因，但这些不影响数值。'])
def test_pending_review_rejects_unfounded_assurances_and_inflated_counts(text):
    checker = build_verification_guard([fetched()])
    assert checker.issues(text), text


@pytest.mark.parametrize('text', [
    '不能保证这些问题不影响上面的两个数值和差额。',
    '不能据此认定结论不受影响。', '不代表全部核验通过。',
    '程序核验通过；语义复核仍有1处证据不足。',
    '旧答复声称“这些不影响上面的两个数值和差额”，该说法不成立。',
    '此前的旧回复“这些不影响上面的两个数值和差额。”已被拒绝。',
    '原句‘三项独立计算。’是不准确的说法，不应沿用。',
    '共有3处计算引用，涉及1条不同的计算记录。', '共有3条计算引用。', '共有3项计算引用位置。',
    '任务共保存2条计算记录，其中1条未引用。'])
def test_explicit_denials_and_rejected_old_quotes_are_not_assurances(text):
    checker = build_verification_guard([fetched()])
    assert not checker.issues(text), (text, checker.issues(text))


@pytest.mark.parametrize('prefix', ['尚未', '并未', '还未', '仍未', '未', '没有', '并没有', '还没有', '仍没有'])
def test_explicit_unpassed_prefix_is_not_recorded_as_a_pass_assurance(prefix):
    checker = build_verification_guard([fetched()])
    assert checker.issues(prefix + '全部核验通过。') == []
    assert checker.issues(prefix + '核验全部通过。') == []


def test_future_word_starting_with_wei_is_not_a_negative_prefix():
    checker = build_verification_guard([fetched()])
    assert checker.issues('未来全部核验会通过。')
    assert checker.issues('未来全部核验通过。')


def test_latest_unfinished_or_failed_read_replaces_old_success_across_reports():
    good = fetched('JA', insufficient=0)
    latest = fetched('JA', completed=False)
    checker = build_verification_guard([good, fetched('JB', insufficient=0), latest])
    assert checker.states['JA']['completed'] is False
    assert checker.issues('报告JA：程序核验通过。')
    assert checker.issues('报告JA：这些问题不影响数值。')
    assert not checker.issues('报告JB：程序核验通过。')
    assert checker.issues('全部核验通过。')
    failed = build_verification_guard([good, {'ok': False, 'job_id': 'JA', 'error': {'code': 'unavailable'}}])
    assert failed.issues('程序核验通过。')
    assert '尚未完成' in failed.safe_reply()


def test_standalone_multiline_headings_inherit_only_their_report_scope():
    checker = build_verification_guard([fetched('JA', insufficient=0), fetched('JB')])
    good = '报告JA：\n语义复核通过。\n报告JB：\n证据不足，不能判断。'
    assert checker.issues(good) == []
    bad = '报告JA：\n语义复核通过。\n报告JB：\n语义复核通过。'
    assert checker.issues(bad) == [
        {'code': 'unsupported_pass_assurance', 'text': '语义复核通过', 'job_ids': ['JB']}]


def test_global_conclusion_and_unknown_heading_do_not_inherit_good_scope():
    checker = build_verification_guard([fetched('JA', insufficient=0), fetched('JB')])
    issues = checker.issues('报告JA：\n语义复核通过。\n综上，全部核验通过。')
    assert issues and all(issue['job_ids'] == ['JB'] for issue in issues)
    issues = checker.issues('报告JA：\n语义复核通过。\n报告JUNKNOWN：\n语义复核通过。')
    assert issues == [
        {'code': 'unsupported_pass_assurance', 'text': '语义复核通过', 'job_ids': ['JUNKNOWN']}]
    # An inline reference overrides a heading only for that sentence; it does
    # not silently make later sentences belong to a different report.
    issues = checker.issues('报告JB：\nJA语义复核通过。\n语义复核通过。')
    assert issues == [
        {'code': 'unsupported_pass_assurance', 'text': '语义复核通过', 'job_ids': ['JB']}]


def test_full_support_and_program_pass_still_are_not_truth_guarantees_in_fallback():
    checker = build_verification_guard([fetched(insufficient=0)])
    assert not checker.issues('程序核验通过；两处语义主张均获得支持。')
    # A fallback is a state display, never a truth guarantee.
    assert '完整答复' in checker.safe_reply()
    assert checker.issues('因此报告整体正确。')
    assert checker.state_only_reasons() == []


def test_explicit_unresolved_registry_is_state_only_without_inventing_a_phrase_violation(env):
    checker = build_verification_guard([fetched()])
    draft = '数字见原报告，营业收入不等于营业总收入。'
    assert not checker.issues(draft)  # No speculative finance-language classifier.
    assert checker.state_only_reasons() == [{'job_id': 'JA', 'reason': 'explicit_semantic_registry_has_unresolved_claims'}]
    conn = connect(env.db_path)
    try:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jstateonly','核验状态','[]','running',?)", (utcnow_iso(),))
        conn.commit()
        reply, _, metadata = _protect_report_verification(conn, 'Jstateonly', {'JA': fetched()}, draft, [], lambda: None)
        assert draft not in reply and '营业收入不等于营业总收入' not in reply
        assert metadata['rejected_issue_count'] == 0 and metadata['policy_reasons']
        detail = json.loads(conn.execute("SELECT detail_json FROM events WHERE name='verification_reply_rejected'").fetchone()[0])
        assert detail['issues'] == [] and detail['policy_reasons']
    finally:
        conn.close()


def test_zero_additional_request_fallback_preserves_rejected_raw_reply_and_all_issues(env, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('verification fallback must not call a model')
    monkeypatch.setattr('app.assistant.runner._model_call', forbidden)
    conn = connect(env.db_path)
    try:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jguard','核验状态','[]','running',?)", (utcnow_iso(),))
        conn.commit()
        original = '这些不影响上面的两个数值和差额。其他未经核对的结论也可信。'
        reply, suggestions, metadata = _protect_report_verification(
            conn, 'Jguard', {'JA': fetched()}, original, ['全部核验通过吗'], lambda: None, raw_content=original)
        assert original not in reply and suggestions == []
        assert '本轮未能形成符合实际核验状态的完整答复' in reply
        assert 'limitations[2]' in reply and '没有足够的口径证据' in reply
        assert metadata['analysis_completed'] is False and metadata['model_repair_attempted'] is False
        event = json.loads(conn.execute("SELECT detail_json FROM events WHERE job_id='Jguard' AND name='verification_reply_rejected'").fetchone()[0])
        assert event['rejected_reply'] == original and event['raw_model_content'] == original
    finally:
        conn.close()


def _linked_review(env):
    cid, initial = turn(env, '继续跟进年度研究')
    run(env, initial, FakeAdapter([answer('研究已关联。')]))
    record = fetched('Jverification')
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at,report_json,verification_json) "
                     "VALUES ('Jverification','测试公司年度研究','research','succeeded','[]',?,?,?)",
                     (utcnow_iso(), json.dumps(record['report'], ensure_ascii=False), json.dumps(record['verification'], ensure_ascii=False)))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': 'Jverification'}]}), initial['job_id']))
    return cid


@pytest.mark.parametrize('prefetch', [True, False])
def test_runner_prefetch_and_explicit_tool_reads_both_protect_final_output(env, prefetch):
    cid = _linked_review(env)
    _, follow = turn(env, '研究完成了吗？核验状态如何？' if prefetch else '你好', cid)
    script = [] if prefetch else [tool_call_response('read-result', 'get_financial_research_result', {'job_id': 'Jverification'})]
    script.append(answer('这些问题不影响数值和差额。', suggestions=['三项独立计算都通过']))
    adapter = FakeAdapter(script)
    run(env, follow, adapter)
    job, message = result(env, follow['job_id'])
    assert job['status'] == 'succeeded'
    assert len(adapter.calls) == (1 if prefetch else 2)
    assert '这些问题不影响数值和差额' not in message['content']
    assert message['payload']['suggestions'] == []
    assert message['payload']['verification_guard']['analysis_completed'] is False
    assert '本轮未能形成' in message['content'] and 'limitations[2]' in message['content']


LIVE = Path(__file__).resolve().parents[1] / 'data/evaluations/review-repair-v4-20261022/live'


@pytest.mark.skipif(not (LIVE / 'evaluation.sqlite').exists(), reason='local saved trial artifacts not in source distribution')
def test_saved_real_failure_preserves_all_six_issues_without_bypassing_missing_current_core_receipts(tmp_path):
    source = LIVE / 'evaluation.sqlite'
    originals = [source, Path(str(source) + '-wal'), Path(str(source) + '-shm'), LIVE / 'final-reply.txt']
    def hashes():
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in originals if path.exists()}
    before = hashes()
    copied = tmp_path / 'evaluation.sqlite'
    shutil.copyfile(source, copied)
    wal = Path(str(source) + '-wal')
    if wal.exists():
        shutil.copyfile(wal, Path(str(copied) + '-wal'))
    conn = sqlite3.connect(copied)
    conn.row_factory = sqlite3.Row
    try:
        original = (LIVE / 'final-reply.txt').read_text()
        associated = []
        for row in conn.execute("SELECT * FROM conversation_messages WHERE role='assistant' ORDER BY id"):
            for item in json.loads(row['payload_json'] or '{}').get('research_jobs', []):
                if isinstance(item, dict) and isinstance(item.get('job_id'), str):
                    associated.append((row, item['job_id']))
        pending, research_job = associated[-1]
        projected = read_research_result(conn, pending['job_id'], pending['id'], research_job)
        checker = build_verification_guard([projected])
        assert checker.issues(original)
        safe = checker.safe_reply()
        assert original not in safe and '这些不影响上面的两个数值和差额' not in safe
        # Historical v4 support did not record the current evidence identity.
        # Current required-item gates may not fall back to the older inventory
        # renderer to bypass that missing proof. The old report and six opinions
        # below remain untouched; this is a renderer contract, not a regrade.
        assert projected['required_answer']['applicable'] is True
        assert projected['required_answer']['status'] == 'unavailable'
        assert '170899152276.34 元' not in safe and '147693604994.14 元' not in safe
        assert '232.055472822 亿元' not in safe and '232.06 亿元' not in safe
        assert '依赖核对尚未完成' in safe
        assert '3处直接计算引用位置' in safe and '1个不同calc_id' in safe and '保存2条计算记录' in safe
        issues = checker.states[research_job]['issues']
        assert len(issues) == 6
        for issue in issues:
            assert issue['where'] in safe and issue['reason'] in safe
        referenced = {item['calc_id'] for item in projected['calculations']}
        all_saved = {row['id'] for row in conn.execute('SELECT id FROM calculations WHERE job_id=?', (research_job,))}
        assert all(unused not in safe for unused in all_saved - referenced)
    finally:
        conn.close()
    assert hashes() == before
