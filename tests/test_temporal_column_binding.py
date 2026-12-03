"""Report/publication dates stay separate; fictional amounts, no live APIs."""
import json

import pytest

from app.agent.verify import verify_report
from app.db import db_conn
from test_record_entity_binding import fixture_record


@pytest.mark.parametrize('header', [
    '2024年（2024-01-01至2024-12-31，公告日2025-03-01）',
    '2024年（报告期开始日期2024-01-01，报告期末2024-12-31，披露日期2025-03-01）',
    '2024-01-01至2024-12-31（发布日期：2025-03-01）',
    '贵州茅台2024年（2024-01-01至2024-12-31，公告日期为2025-03-01）',
])
def test_explicit_report_period_and_publication_date_both_verify(env, header):
    _, report = fixture_record(env)
    report['comparison']['headers'][1] = header
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert verified['all_checks_passed'], verified['problems']


@pytest.mark.parametrize('header,reason', [
    ('2024年（2024-01-01至2024-12-31，公告日2025-03-02）', '公告/披露日期'),
    ('2024年（2024-01-01至2024-12-31，公告日2024-03-01）', '公告/披露日期'),
    ('2024年（2024-01-01至2024-12-31，公告日2025-02-31）', '公告/披露日期'),
    ('2023年（2024-01-01至2024-12-31，公告日2025-03-01）', '年份'),
    ('2024年（2024-02-01至2024-12-31，公告日2025-03-01）', '期间起止日期'),
    ('2024年（2024-01-01至2024-06-30，公告日2025-03-01）', '期间起止日期'),
    ('2024年（报告期开始日期2024-02-01，报告期末2024-12-31）', '开始日期'),
    ('2024年（2025-03-01）', '未明确标注公告'),
    ('2024年（2024-06-30）', '期间边界'),
    ('五粮液2024年（2024-01-01至2024-12-31，公告日2025-03-01）', '实体'),
])
def test_wrong_dates_years_and_entities_cannot_hide_in_date_header(env, header, reason):
    _, report = fixture_record(env)
    report['comparison']['headers'][1] = header
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert not verified['all_checks_passed']
    assert any(reason in problem['reason'] and problem['where'] == 'comparison.rows[1][2]'
               for problem in verified['problems']), verified['problems']


def test_unknown_publication_date_is_not_replaced_by_period_end(env):
    record, report = fixture_record(env)
    with db_conn(env.db_path) as conn:
        raw = json.loads(conn.execute('SELECT record_json FROM financial_records WHERE data_id=?',
                                      (record['data_id'],)).fetchone()[0])
        raw['publish_date'] = None
        conn.execute('UPDATE financial_records SET publish_date=NULL,record_json=? WHERE data_id=?',
                     (json.dumps(raw), record['data_id']))
    report['comparison']['headers'][1] = '2024年（公告日2024-12-31）'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert not verified['all_checks_passed']
    assert any('公告/披露日期' in problem['reason'] for problem in verified['problems'])


def test_bound_publication_date_in_separate_sentence_is_still_checked(env):
    _, report = fixture_record(env)
    report['summary'] = '公告日2025-03-02。贵州茅台2024年营业收入100元。'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert not verified['all_checks_passed']
    assert any(problem['where'] == 'summary' and '公告/披露日期' in problem['reason']
               for problem in verified['problems'])


def test_legacy_announced_at_is_used_only_when_publish_date_is_missing(env):
    record, report = fixture_record(env)
    with db_conn(env.db_path) as conn:
        raw = json.loads(conn.execute('SELECT record_json FROM financial_records WHERE data_id=?',
                                      (record['data_id'],)).fetchone()[0])
        raw.update(publish_date=None, announced_at='2025-03-01T08:00:00+08:00')
        conn.execute('UPDATE financial_records SET publish_date=NULL,record_json=? WHERE data_id=?',
                     (json.dumps(raw), record['data_id']))
    report['comparison']['headers'][1] = '2024年（2024-01-01至2024-12-31，公告日2025-03-01）'
    verified = verify_report(env.db_path, 'Jentityrecord', [], report)
    assert verified['all_checks_passed'], verified['problems']
