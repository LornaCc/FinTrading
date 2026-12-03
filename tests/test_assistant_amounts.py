"""已核验报告追问金额保护；所有报告/模型均为测试替身，无网络与凭据。"""
import json

import pytest

from app.assistant.amount_guard import build_amount_guard
from app.assistant.runner import _parse_reply
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import register_source
from app.verification_view import CURRENT_VERIFICATION_VERSION
from fake_adapter import FakeAdapter
from test_assistant import answer, result, run, turn


def _report():
    return {'summary': '测试年度数据，原因仍缺失。', 'key_findings': [
        {'type': 'fact', 'text': '营业收入', 'result_value': 168838102514.79, 'result_unit': '元'}],
        'comparison': {'headers': ['指标', '2025年', '2024年'], 'rows': [
            ['营业收入', {'value': 168838102514.79, 'unit': '元'}, {'value': 170899152276.34, 'unit': '元'}],
            ['归母净利润', {'value': 82320067101.68, 'unit': '元'}, {'value': 86228146421.62, 'unit': '元'}]]},
        'missing': ['摘要未披露下降原因。'], 'limitations': ['只研究摘要。']}


def test_decimal_amount_conversion_rounding_and_same_metric_difference():
    fetched = {'ok': True, 'completed': True, 'report': _report(), 'verification': {'all_checks_passed': True}}
    checker = build_amount_guard(fetched)
    assert checker.issues('营业收入少约206亿元（1709亿降至1688亿）')
    assert checker.issues('收入少1块多，利润少4块半')
    assert checker.issues('净利润减少20.6亿元')  # 不能借用营业收入差额充当净利润差额。
    assert checker.issues('每少1元收入少4.5元利润')
    assert not checker.issues('营业收入1709亿降至1688亿，减少约20.6亿元；归母净利润少39.08亿元。')
    assert not checker.issues('营业收入16883810.251479万元。')
    assert checker.differences[0]['value_yuan'] == '-2061049761.55'
    assert checker.differences[0]['left_yuan'] == '168838102514.79'
    assert build_amount_guard({**fetched, 'completed': False}) is None
    assert build_amount_guard({**fetched, 'verification': {'all_checks_passed': False}}) is None


def test_safe_reply_uses_original_headers_and_precise_yi_differences():
    report = _report()
    report['comparison']['headers'] = ['指标', '本期原列', '对照原列']
    fetched = {'ok': True, 'completed': True, 'report': report, 'verification': {'all_checks_passed': True},
               'scope': {'period_start': '2024-01-01', 'period_end': '2025-12-31', 'cutoff_date': None}}
    reply = build_amount_guard(fetched).safe_reply()
    assert reply.startswith('下面依据已核验的原始数据给出对比（亿元为换算，显示四舍五入）')
    assert '| 本期原列（亿元） | 对照原列（亿元） | 差额（本期原列－对照原列，亿元） |' in reply
    assert '| 营业收入 | 1688.38 | 1708.99 | 减少20.61 |' in reply
    assert '| 归母净利润 | 823.20 | 862.28 | 减少39.08 |' in reply
    assert '168,838,102,514.79 元' in reply and '170,899,152,276.34 元' in reply
    assert '未通过一致性检查' not in reply
    assert '摘要未披露下降原因' in reply and '信息截止日：未设置' in reply


@pytest.mark.parametrize('still_wrong', [False, True])
def test_report_amount_error_gets_one_accounted_repair_then_safe_fallback(env, still_wrong):
    cid, initial = turn(env, '继续跟进年度研究')
    run(env, initial, FakeAdapter([answer('摘要研究已启动。')]))
    source_id = ingest_upload(env.db_path, '测试摘要.txt', '测试替身金额来源。'.encode(), max_bytes=10000)['source_id']
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,period_start,period_end,created_at)"
                     " VALUES ('Jamounts','测试公司年度摘要','research','running','[]','2024-01-01','2025-12-31',?)",
                     (utcnow_iso(),))
    register_source(env.db_path, 'Jamounts', source_id, requested_url='https://example.com/summary.pdf')
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',report_json=?,verification_json=? WHERE id='Jamounts'",
                     (json.dumps(_report(), ensure_ascii=False), json.dumps({'all_checks_passed': True,
                                                                          'verification_version': CURRENT_VERIFICATION_VERSION})))
        conn.execute("UPDATE conversation_messages SET payload_json=? WHERE job_id=? AND role='assistant'",
                     (json.dumps({'research_jobs': [{'job_id': 'Jamounts'}]}), initial['job_id']))
    _, follow = turn(env, '研究完成了吗？具体对比数字和经营原因？', cid)
    corrected = '收入减少206亿元。' if still_wrong else '营业收入1709亿降至1688亿，少约20.6亿元；归母净利润少39.08亿元。原因尚未披露。'
    adapter = FakeAdapter([answer('收入少约206亿元（1709亿降至1688亿）。收入少1块多，利润少4块半。'), answer(corrected)])
    run(env, follow, adapter)
    job, message = result(env, follow['job_id'])
    assert job['status'] == 'succeeded' and job['tool_steps'] == 1 and job['model_calls'] == 2
    assert job['prompt_tokens'] == 20 and job['completion_tokens'] == 10
    assert len(adapter.calls) == 2 and adapter.calls[-1]['tools'] is False
    assert '206亿元' not in message['content'] and '4块半' not in message['content']
    with db_conn(env.db_path) as conn:
        events = [row['name'] for row in conn.execute('SELECT name FROM events WHERE job_id=?', (follow['job_id'],))]
    assert 'amount_consistency' in events
    if still_wrong:
        assert 'amount_safe_fallback' in events and 'amount_corrected' not in events
        assert '168,838,102,514.79 元' in message['content']
        assert '170,899,152,276.34 元' in message['content']
        assert '摘要未披露下降原因' in message['content'] and 'https://example.com/summary.pdf' in message['content']
        assert '信息截止日：未设置' in message['content']
    else:
        assert message['content'] == corrected and 'amount_corrected' in events


@pytest.mark.parametrize('structured', [False, True])
def test_only_known_internal_quote_record_line_is_removed(structured):
    marker = '[历史工具报价，须重新查询才代表当前] '
    record = json.dumps([{'instrument_id': 'cn:fund:000001.OF', 'value': 1.23}])
    public = '净值所属日按实际工具记录表述。\n' + marker + record + '\n普通示例 [{"value":100}] 仍保留。'
    raw = json.dumps({'reply': public, 'suggestions': []}) if structured else public
    reply, _ = _parse_reply(raw)
    assert marker not in reply and 'instrument_id' not in reply
    assert '普通示例 [{"value":100}] 仍保留。' in reply
    inline = '用户示例 ' + marker + record
    assert _parse_reply(inline)[0] == inline  # 不是独立内部记录行，不泛化删除用户引用。
