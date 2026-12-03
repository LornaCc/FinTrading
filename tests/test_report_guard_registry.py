"""Report amounts remain scoped to actual reads; fictional, offline fixtures."""
from app.assistant.amount_guard import build_amount_guard, build_amount_guards, ReportAmountGuard


def fetched(job_id, value, *, prior=None, verified=True):
    rows = [['营业收入', {'value': value, 'unit': '元'}]]
    headers = ['指标', '本期']
    if prior is not None:
        rows[0].append({'value': prior, 'unit': '元'})
        headers.append('对照期')
    return {'ok': True, 'job_id': job_id, 'completed': True,
            'verification': {'all_checks_passed': verified},
            'report': {'comparison': {'headers': headers, 'rows': rows},
                       'key_findings': [], 'missing': [], 'limitations': []}}


def test_single_report_retains_existing_behavior_and_unit_conversion():
    result = fetched('JA', 10000, prior=8000)
    guard = build_amount_guards([result])
    assert isinstance(guard, ReportAmountGuard)
    assert guard.issues('营业收入1万元，增加2000元。') == []
    assert guard.safe_reply() == build_amount_guard(result).safe_reply()


def test_multiple_reports_require_unique_explicit_scope_for_each_amount_sentence():
    guard = build_amount_guards([fetched('JA', 100), fetched('JB', 240)])
    assert not guard.issues('报告JA：营业收入100元；报告JB：营业收入240元。')
    assert guard.issues('营业收入100元。')
    assert guard.issues('报告JA：营业收入240元。')  # Correct number, wrong report.
    assert guard.issues('报告JA和JB：营业收入100元。')
    assert guard.issues('报告Junknown：营业收入100元。')


def test_only_each_reports_own_registered_differences_are_candidates():
    guard = build_amount_guards([fetched('JA', 100, prior=80), fetched('JB', 240, prior=200)])
    assert not guard.issues('报告JA：营业收入增加20元；报告JB：营业收入增加40元。')
    assert guard.issues('报告JA：营业收入增加140元。')  # 240 - 100 is cross-report.
    assert guard.issues('报告JA：营业收入增加40元。')   # JB difference cannot be borrowed.
    assert {item['value_yuan'] for item in guard.differences} == {'20', '40'}
    assert {item['job_id'] for item in guard.differences} == {'JA', 'JB'}


def test_duplicate_id_uses_latest_read_and_does_not_keep_stale_amounts():
    guard = build_amount_guards([fetched('JA', 100), fetched('JB', 240), fetched('JA', 120)])
    assert not guard.issues('报告JA：营业收入120元。')
    assert guard.issues('报告JA：营业收入100元。')
    assert guard.fetched['reports']['JA']['report']['comparison']['rows'][0][1]['value'] == 120
    single = build_amount_guards([fetched('JA', 100), fetched('JA', 120)])
    assert isinstance(single, ReportAmountGuard) and single.issues('营业收入100元。')


def test_unverified_latest_report_never_contributes_trusted_values_or_differences():
    guard = build_amount_guards([fetched('JA', 100), fetched('JB', 240), fetched('JA', 999, prior=500, verified=False)])
    assert guard.issues('报告JA：营业收入999元。')
    assert guard.issues('报告JA：营业收入100元。')
    assert guard.issues('报告JB：营业收入999元。')
    assert not guard.issues('报告JB：营业收入240元。')
    assert all(item['job_id'] == 'JB' for item in guard.amounts)
    assert guard.repair_context()['reports']['JA']['status'] == 'not_trusted'
    reply = guard.safe_reply()
    assert '报告 JA' in reply and '报告 JB' in reply
    assert '999' not in reply and '500' not in reply
    assert build_amount_guards([fetched('JA', 100), fetched('JA', 999, verified=False)]) is None


def test_context_and_fallback_remain_separate_by_real_report_id():
    guard = build_amount_guards([fetched('JA', 100), fetched('JB', 240)])
    context = guard.repair_context()
    assert set(context['reports']) == {'JA', 'JB'}
    assert context['reports']['JA']['allowed_amounts'][0]['value_yuan'] == '100'
    assert context['reports']['JB']['allowed_amounts'][0]['value_yuan'] == '240'
    assert '禁止自行计算跨报告差额' in context['rule']
    reply = guard.safe_reply()
    assert reply.index('报告 JA') < reply.index('100 元') < reply.index('报告 JB') < reply.index('240 元')
    assert '不证明实体归属' in reply


def test_empty_invalid_or_uncompleted_reads_do_not_create_trusted_guard():
    assert build_amount_guards([]) is None
    assert build_amount_guards([{'job_id': 'JA', 'ok': False}]) is None
    assert build_amount_guards([{**fetched('JA', 100), 'completed': False}]) is None
    assert build_amount_guards([None, {'job_id': '../../bad'}]) is None


def test_large_multi_report_repair_uses_registered_fallback_without_model_call(env):
    import time
    from app.assistant.runner import _protect_report_amounts
    from app.db import connect, utcnow_iso
    from fake_adapter import FakeAdapter

    reports = [fetched('JA', 100), fetched('JB', 240)]
    for item in reports:
        item['report']['summary'] = '原始报告内容' * 30000
    checker = build_amount_guards(reports)
    adapter = FakeAdapter([])
    conn = connect(env.db_path)
    try:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jlargeguard','多报告金额追问','[]','running',?)", (utcnow_iso(),))
        conn.commit()
        reply, suggestions = _protect_report_amounts(
            conn, env, adapter, 'Jlargeguard', time.monotonic(),
            [{'role': 'system', 'content': '保留用户条件与来源'}], '对比金额', checker,
            '报告JA：营业收入1000元。', [], lambda: None)
        assert adapter.calls == [] and suggestions == []
        assert reply == checker.safe_reply() and '1000元' not in reply
        event = conn.execute("SELECT detail_json FROM events WHERE job_id='Jlargeguard' "
                             "AND name='amount_safe_fallback'").fetchone()
        assert 'repair_context_budget' in event['detail_json']
    finally:
        conn.close()
