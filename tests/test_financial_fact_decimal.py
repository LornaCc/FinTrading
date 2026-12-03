"""Lossless original decimal facts through registration, persistence and replay.

Only local synthetic evidence is used; no model or network calls occur.
"""
from decimal import Decimal, localcontext
import json

import pytest

from app.db import db_conn, utcnow_iso
import app.financial_facts as financial_facts
from app.financial_facts import (
    decimal_number, get_financial_fact, register_financial_fact, verify_financial_fact,
)
from app.ingestion.ingest import ingest_upload
from app.research_store import seed_job_sources


def prepare(env, raw_number, *, source_number=None, currency='人民币元'):
    text = f'精确示例公司2024年营业收入{source_number or raw_number}{currency}。'
    source = ingest_upload(env.db_path, '精确示例公司.txt', text.encode(), max_bytes=10000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) "
                     "VALUES ('Jdecimalfact','逐位核验原文财务事实','[]','running',?)", (utcnow_iso(),))
        seed_job_sources(conn, 'Jdecimalfact', [source['source_id']])
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
    return {'entity': '精确示例公司', 'metric': '营业收入',
            'period_start': '2024-01-01', 'period_end': '2024-12-31',
            'raw_number': raw_number, 'unit': '元', 'currency': 'CNY',
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': text}}


@pytest.mark.parametrize('raw,expected', [
    ('1000000000000000001', '1000000000000000001'),
    ('170,899,152,276.34', '170899152276.34'),
    ('123456789012345678901234567890.1234567890123456789',
     '123456789012345678901234567890.1234567890123456789'),
    ('（123456789012345678901234567890.123456789）',
     '-123456789012345678901234567890.123456789'),
])
def test_original_decimal_never_converts_to_float_or_rounds_to_context(env, monkeypatch, raw, expected):
    payload = prepare(env, raw)

    class ForbiddenFloat(float):
        def __new__(cls, *args, **kwargs):
            raise AssertionError('original financial decimal must never pass through float')

    # Retain a numeric type for isinstance checks while catching any conversion.
    monkeypatch.setattr(financial_facts, 'float', ForbiddenFloat, raising=False)
    with localcontext() as ctx:
        ctx.prec = 6
        registered = register_financial_fact(env.db_path, 'Jdecimalfact', payload)
        assert registered['status'] == 'verified', registered
        assert registered['value'] == registered['value_text'] == expected
        assert registered['value_type'] == 'decimal_string'
        assert registered['number_version'] == 'decimal-string-v1'
        with db_conn(env.db_path) as conn:
            row = dict(conn.execute('SELECT * FROM financial_facts WHERE id=?', (registered['fact_id'],)).fetchone())
            record = get_financial_fact(conn, 'Jdecimalfact', registered['fact_id'])
            status, reason, replayed = verify_financial_fact(conn, 'Jdecimalfact', registered['fact_id'])
        assert row['value_text'] == record['value'] == replayed['value'] == expected
        assert status == 'verified', reason
        assert json.loads(json.dumps(record))['value'] == expected
        assert record['currency'] == 'CNY'


def test_decimal_finiteness_is_independent_of_float_range():
    assert decimal_number('1e400') == Decimal('1e400')
    assert decimal_number('1e-400') == Decimal('1e-400')
    for invalid in ('NaN', 'Infinity', '-Infinity', True, None, {}):
        assert decimal_number(invalid) is None


def test_exact_string_value_is_accepted_and_rounded_float_substitute_is_rejected(env):
    payload = prepare(env, '1000000000000000001')
    matching = register_financial_fact(env.db_path, 'Jdecimalfact', dict(payload, value='1000000000000000001'))
    assert matching['status'] == 'verified'
    wrong = register_financial_fact(env.db_path, 'Jdecimalfact', dict(payload, value=float('1000000000000000001')))
    assert wrong['status'] == 'rejected' and '原始数字不一致' in wrong['reason']
    assert wrong['value'] == '1000000000000000001'


@pytest.mark.parametrize('updates', [
    {'entity': '其他公司'}, {'metric': '净利润'}, {'currency': 'USD'},
    {'period_start': '2023-01-01', 'period_end': '2023-12-31'},
    {'raw_number': '1000000000000000002'}, {'unit': '万元'},
])
def test_decimal_upgrade_does_not_relax_evidence_dimensions(env, updates):
    payload = prepare(env, '1000000000000000001')
    result = register_financial_fact(env.db_path, 'Jdecimalfact', dict(payload, **updates))
    assert result['status'] != 'verified', result


def test_reading_legacy_pending_fact_preserves_sql_and_does_not_promote_status(env):
    payload = prepare(env, '1000000000000000001')
    fact = register_financial_fact(env.db_path, 'Jdecimalfact', payload)
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE financial_facts SET status=?,reason=? WHERE id=?',
                     ('pending', '旧版float精度限制，保留原始value_text', fact['fact_id']))
        before = dict(conn.execute('SELECT * FROM financial_facts WHERE id=?', (fact['fact_id'],)).fetchone())
        read = get_financial_fact(conn, 'Jdecimalfact', fact['fact_id'])
        status, _, replayed = verify_financial_fact(conn, 'Jdecimalfact', fact['fact_id'])
        after = dict(conn.execute('SELECT * FROM financial_facts WHERE id=?', (fact['fact_id'],)).fetchone())
    assert before == after
    assert read['value'] == replayed['value'] == '1000000000000000001'
    assert status == read['status'] == 'pending'


def test_lossless_fact_replay_rejects_changed_original_evidence(env):
    payload = prepare(env, '12345678901234567890.123456789')
    fact = register_financial_fact(env.db_path, 'Jdecimalfact', payload)
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?',
                     (payload['citation']['excerpt'].replace('12345678901234567890', '12345678901234567891'),
                      payload['citation']['chunk_id']))
        status, reason, _ = verify_financial_fact(conn, 'Jdecimalfact', fact['fact_id'])
    assert status == 'failed' and '证据已改变' in reason
