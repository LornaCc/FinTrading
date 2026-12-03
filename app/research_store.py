"""任务来源与结构化证据的共同范围；写入受任务状态、截止日和预算约束。"""
import hashlib
import json
import re
import time
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from .db import add_event, db_conn, utcnow_iso


class ResearchStoreError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _decimal_record(record, *, historical=False):
    """Serialize authoritative text without claiming to recover old float digits."""
    result = dict(record)
    value = result.get('value', result.get('value_text'))
    if (isinstance(value, bool) or not isinstance(value, (str, int, float))
            or isinstance(value, str) and (len(value) > 1000 or not re.fullmatch(
                r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?', value))):
        raise ResearchStoreError('invalid_record', '财务数值必须是有限十进制字符串或兼容数字')
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation()
        if 'value_text' in result and (not isinstance(result['value_text'], str)
                or Decimal(result['value_text']) != number):
            raise InvalidOperation()
    except (InvalidOperation, ValueError):
        raise ResearchStoreError('invalid_record', '财务原值和value_text必须有限且精确一致') from None
    legacy = (isinstance(value, float) or historical and not result.get('number_version')
              or str(result.get('number_version', '')).startswith('legacy')
              or result.get('precision_status') == 'legacy_precision_unknown')
    result.update(value=str(number), value_text=str(number), value_type='decimal_string',
                  number_version='legacy-float-v1' if legacy else 'decimal-string-v1',
                  precision_status='legacy_precision_unknown' if legacy else 'exact')
    return result


def _date(value):
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise ResearchStoreError('invalid_date', '来源日期必须是 YYYY-MM-DD')
    value = value[:10]
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ResearchStoreError('invalid_date', '来源日期不是有效日历日期') from exc
    return value


def _write_guard(conn, job_id, deadline):
    row = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise ResearchStoreError('job_not_found', '任务不存在')
    if row['cancel_requested']:
        raise ResearchStoreError('job_cancelled', '任务已请求取消，不接受迟到来源')
    if row['status'] != 'running':
        raise ResearchStoreError('job_not_running', '任务已结束或尚未启动，不接受新来源')
    if deadline is not None and time.monotonic() >= deadline:
        raise ResearchStoreError('deadline_exceeded', '任务总时限已到，不接受迟到来源')
    return row


def seed_job_sources(conn, job_id, source_ids, cutoff_date=None):
    for source_id in source_ids:
        row = conn.execute('SELECT * FROM sources WHERE id=?', (source_id,)).fetchone()
        if row is None:
            continue
        excluded = bool(cutoff_date and row['publish_date'] and row['publish_date'] > cutoff_date)
        conn.execute(
            'INSERT OR IGNORE INTO job_sources(job_id,source_id,url,publish_date,eligibility,added_at)'
            ' VALUES (?,?,?,?,?,?)',
            (job_id, source_id, row['url'], row['publish_date'],
             'excluded' if excluded else 'eligible', utcnow_iso()))


def get_job_scope(conn, job_id):
    job = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if job is None:
        return [], []
    rows = conn.execute(
        'SELECT s.*, j.provider AS origin_provider, j.url AS origin_url,'
        ' j.publisher, j.publish_date AS origin_date, j.eligibility,'
        ' j.acquisition_id FROM job_sources j JOIN sources s ON s.id=j.source_id'
        ' WHERE j.job_id=? ORDER BY j.added_at,s.id', (job_id,)).fetchall()
    # 老测试及外部导入任务尚未迁移时，仍严格按该任务的初始来源集合处理。
    if not rows:
        ids = json.loads(job['source_ids_json'])
        if ids:
            rows = conn.execute(
                f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    kept, excluded, unknown = [], [], []
    for raw in rows:
        row = dict(raw)
        if 'origin_date' in row:
            row['publish_date'] = row.pop('origin_date')
            row['url'] = row.pop('origin_url') or row['url']
        if row['status'] != 'ready':
            continue
        if (row.get('eligibility') == 'excluded'
                or (job['cutoff_date'] and row['publish_date']
                    and row['publish_date'] > job['cutoff_date'])):
            excluded.append(row)
            continue
        kept.append(row)
        if job['cutoff_date'] and not row['publish_date']:
            unknown.append(row['id'])
    notes = []
    if excluded:
        notes.append('已排除明确晚于截止日期的材料：' + '、'.join(
            f"{r['id']}（{r['name']}，{r['publish_date']}）" for r in excluded))
    if unknown:
        notes.append('以下材料发布日期未知，无法按截止日期过滤，引用时需在限制中说明：' + '、'.join(unknown))
    return kept, notes


def register_source(db_path, job_id, source_id, provider='web', requested_url=None,
                    publisher=None, publish_date=None, metadata=None, deadline=None):
    metadata = metadata or {}
    published = _date(publish_date)
    with db_conn(db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        job = _write_guard(conn, job_id, deadline)
        source = conn.execute('SELECT * FROM sources WHERE id=?', (source_id,)).fetchone()
        if source is None or source['status'] != 'ready':
            raise ResearchStoreError('source_unavailable', '新来源没有可读内容')
        seed_job_sources(conn, job_id, json.loads(job['source_ids_json']), job['cutoff_date'])
        final_url = metadata.get('fetched_url') or metadata.get('url') or requested_url or source['url']
        acquired_published = published
        present = conn.execute('SELECT eligibility,url,publish_date FROM job_sources WHERE job_id=? AND source_id=?',
                               (job_id, source_id)).fetchone()
        same_origin = bool(present and final_url and present['url'] == final_url)
        if same_origin and present['publish_date']:
            # 同一发布地址的后续日期不能被未知值/更早值回退；异址的独立早期发布仍可保留。
            published = max(present['publish_date'], published or present['publish_date'])
        eligibility = ('excluded' if job['cutoff_date'] and published
                       and published > job['cutoff_date'] else 'eligible')
        count = conn.execute("SELECT count(*) FROM job_sources WHERE job_id=? AND eligibility='eligible'",
                             (job_id,)).fetchone()[0]
        promotes = bool(present and present['eligibility'] != 'eligible')
        if eligibility == 'eligible' and (not present or promotes) and count >= job['source_limit']:
            raise ResearchStoreError('source_budget_exceeded', '已达任务来源数量上限，请收敛报告')
        acquisition_id = 'A' + uuid.uuid4().hex
        conn.execute(
            'INSERT INTO source_acquisitions(id,job_id,source_id,provider,requested_url,final_url,'
            ' publisher,publish_date,fetched_at,eligibility,metadata_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (acquisition_id, job_id, source_id, provider, requested_url, final_url, publisher,
             acquired_published, utcnow_iso(), eligibility, json.dumps(metadata, ensure_ascii=False)))
        conn.execute(
            'INSERT OR IGNORE INTO job_sources(job_id,source_id,origin,provider,url,publisher,'
            ' publish_date,eligibility,acquisition_id,added_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
            (job_id, source_id, 'retrieved', provider, final_url, publisher, published,
             eligibility, acquisition_id, utcnow_iso()))
        refreshes_date = bool(same_origin and published and
                              (published != present['publish_date'] or eligibility != present['eligibility']))
        if (eligibility == 'eligible' and promotes) or refreshes_date:
            conn.execute('UPDATE job_sources SET origin=?,provider=?,url=?,publisher=?,publish_date=?,'
                         ' eligibility=?,acquisition_id=?,added_at=? WHERE job_id=? AND source_id=?',
                         ('retrieved', provider, final_url, publisher, published, eligibility,
                          acquisition_id, utcnow_iso(), job_id, source_id))
        add_event(conn, job_id, 'source', 'admitted' if eligibility == 'eligible' else 'excluded',
                  f"来源{'进入任务' if eligibility == 'eligible' else '晚于截止日期已排除'}：{source_id}",
                  detail={'source_id': source_id, 'acquisition_id': acquisition_id,
                          'provider': provider, 'url': final_url, 'publish_date': published})
        _write_guard(conn, job_id, deadline)
        return {'admitted': eligibility == 'eligible', 'source_id': source_id,
                'acquisition_id': acquisition_id, 'eligibility': eligibility}


def store_financial_records(db_path, job_id, records, deadline=None):
    saved = []
    with db_conn(db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        job = _write_guard(conn, job_id, deadline)
        for incoming in records:
            record = _decimal_record(incoming)
            entity, metric, value = record.get('entity_id'), record.get('metric'), record.get('value')
            if not isinstance(entity, str) or not entity or not isinstance(metric, str) or not metric:
                raise ResearchStoreError('invalid_record', '数据记录缺少实体或指标')
            published = _date(record.get('publish_date') or record.get('announced_at'))
            if job['cutoff_date'] and published and published > job['cutoff_date']:
                continue
            if record.get('source_url') and urlparse(record['source_url']).scheme not in ('http', 'https'):
                raise ResearchStoreError('invalid_record', '数据来源必须使用 http/https')
            start, end = _date(record.get('period_start')), _date(record.get('period_end'))
            if start and end and start > end:
                raise ResearchStoreError('invalid_record', '数据期间起止不一致')
            record.update(publish_date=published, period_start=start, period_end=end)
            record['outside_requested_period'] = bool(end and (
                (job['period_start'] and end < job['period_start'])
                or (job['period_end'] and end > job['period_end'])))
            record.setdefault('unit', '')
            identity = [job_id, entity, metric, value, record['unit'], start, end,
                        published, record.get('accession'), record.get('source_url')]
            data_id = 'D' + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:28]
            record['data_id'] = data_id
            existing = conn.execute('SELECT 1 FROM financial_records WHERE data_id=?', (data_id,)).fetchone()
            if not existing:
                count = conn.execute('SELECT count(*) FROM financial_records WHERE job_id=?', (job_id,)).fetchone()[0]
                if count >= 500:
                    raise ResearchStoreError('data_budget_exceeded', '已达任务金融记录数量上限')
                conn.execute(
                    'INSERT INTO financial_records(data_id,job_id,entity_id,metric,value_json,unit,currency,'
                    ' period_start,period_end,publish_date,provider,source_url,accession,record_json,created_at)'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (data_id, job_id, entity, metric, json.dumps(value), record['unit'], record.get('currency'),
                     start, end, published, record.get('provider'), record.get('source_url'), record.get('accession'),
                     json.dumps(record, ensure_ascii=False), utcnow_iso()))
            saved.append(record)
        _write_guard(conn, job_id, deadline)
        return saved


def get_financial_record(conn, job_id, data_id):
    row = conn.execute('SELECT record_json,publish_date FROM financial_records WHERE job_id=? AND data_id=?',
                       (job_id, data_id)).fetchone()
    job = conn.execute('SELECT cutoff_date FROM jobs WHERE id=?', (job_id,)).fetchone()
    if row is None or job is None:
        return None
    if job['cutoff_date'] and row['publish_date'] and row['publish_date'] > job['cutoff_date']:
        return None
    # Reading an existing record does not update SQL or recover digits lost
    # before it was saved. The stored lexeme is retained and marked explicitly.
    return _decimal_record(json.loads(row['record_json'], parse_float=str), historical=True)


def list_financial_records(conn, job_id):
    rows = conn.execute('SELECT data_id FROM financial_records WHERE job_id=? ORDER BY created_at,data_id',
                        (job_id,)).fetchall()
    return [record for row in rows if (record := get_financial_record(conn, job_id, row['data_id']))]
