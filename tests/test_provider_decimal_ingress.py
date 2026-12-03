"""Frozen HTTP/SDK payloads exercise decimal ingress without external requests."""
import json
import sys

import httpx
import pytest

from app.db import db_conn, utcnow_iso
from app.domestic_data.backend import SubprocessSDKBackend
from app.domestic_data.normalize import finite_number, numeric_records
from app.providers.http import ProviderHTTP
from app.providers.sec import SECProvider
from app.agent.numeric_chain import verified_calculation
from app.agent.tools import ToolContext, run_tool
from app.research_store import ResearchStoreError, get_financial_record, store_financial_records


def job(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,status,source_ids_json,created_at) "
                     "VALUES ('Jproviderdecimal','核对输入精度','running','[]',?)", (utcnow_iso(),))


def record(value):
    return {'entity_id': 'sec:CIK0000320193', 'metric': 'revenue', 'value': value,
            'unit': 'USD', 'currency': 'USD', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
            'announced_at': '2025-02-01', 'source_url': 'https://www.sec.gov/Archives/original'}


def test_sec_wire_decimal_lexeme_is_preserved_through_provider_and_sql(env):
    exact = '12345678901234567890.1234567890123456789'
    body = ('{"entityName":"Decimal Corp","facts":{"us-gaap":{"Revenues":{"units":{"USD":['
        '{"val":' + exact + ',"filed":"2025-02-01","start":"2024-01-01","end":"2024-12-31",'
        '"form":"10-K","accn":"0000320193-25-000079"}]}}}}}').encode()
    calls = []
    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, content=body, headers={'content-type': 'application/json'})
    provider = SECProvider('Decimal Test engineering@unit-testing.org',
        ProviderHTTP('sec_edgar', retries=0, min_interval=0, transport=httpx.MockTransport(handler)))
    result = provider.get_financial_metrics('sec:CIK0000320193', ['revenue'])
    assert len(calls) == 1
    incoming = result['records'][0]
    assert incoming['value'] == incoming['value_text'] == incoming['raw_record']['val'] == exact
    assert incoming['number_version'] == 'decimal-string-v1' and incoming['precision_status'] == 'exact'
    job(env)
    saved = store_financial_records(env.db_path, 'Jproviderdecimal', [incoming])[0]
    with db_conn(env.db_path) as conn:
        loaded = get_financial_record(conn, 'Jproviderdecimal', saved['data_id'])
        raw = conn.execute('SELECT value_json,record_json FROM financial_records WHERE data_id=?', (saved['data_id'],)).fetchone()
    assert loaded['value_text'] == loaded['value'] == exact
    assert json.loads(raw['value_json']) == exact
    assert json.loads(raw['record_json'])['value_text'] == exact


def test_compatibility_float_is_explicitly_legacy_not_recovered_precision(env):
    job(env)
    stored = store_financial_records(env.db_path, 'Jproviderdecimal', [record(0.1)])[0]
    assert stored['value'] == stored['value_text'] == '0.1'
    assert stored['number_version'] == 'legacy-float-v1'
    assert stored['precision_status'] == 'legacy_precision_unknown'
    with db_conn(env.db_path) as conn:
        assert get_financial_record(conn, 'Jproviderdecimal', stored['data_id'])['precision_status'] == 'legacy_precision_unknown'


def test_legacy_float_source_cannot_receive_exact_verified_calculation_status(env):
    job(env)
    stored = store_financial_records(env.db_path, 'Jproviderdecimal', [record(0.1)])[0]
    calculated = run_tool(ToolContext(env.db_path, 'Jproviderdecimal', [], 10), 'calculate', json.dumps({
        'expression': 'amount * 2', 'inputs': {'amount': {'data_id': stored['data_id']}}}))
    assert calculated['ok'], calculated
    with db_conn(env.db_path) as conn:
        status, reason, _ = verified_calculation(conn, 'Jproviderdecimal', set(), calculated['calc_id'])
    assert status == 'pending' and '精度' in reason


@pytest.mark.parametrize('changes', [
    {'value': True}, {'value': float('nan')}, {'value': 'Infinity'},
    {'value': '1.2 USD'}, {'value': '123.456', 'value_text': '123.457'},
])
def test_decimal_store_keeps_invalid_value_rejections(env, changes):
    job(env)
    with pytest.raises(ResearchStoreError, match='财务'):
        store_financial_records(env.db_path, 'Jproviderdecimal', [{**record('123.456'), **changes}])
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM financial_records').fetchone()[0] == 0


def test_historical_json_is_read_without_float_conversion_or_sql_rewrite(env):
    job(env)
    exact_lexeme = '1000000000000000001.1'
    raw_record = json.dumps(record('PLACEHOLDER')).replace('"PLACEHOLDER"', exact_lexeme)
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO financial_records(data_id,job_id,entity_id,metric,value_json,unit,'
                     'record_json,created_at) VALUES (?,?,?,?,?,?,?,?)',
                     ('Dlegacy', 'Jproviderdecimal', 'sec:CIK0000320193', 'revenue', exact_lexeme, 'USD', raw_record, utcnow_iso()))
        before = dict(conn.execute("SELECT * FROM financial_records WHERE data_id='Dlegacy'").fetchone())
        loaded = get_financial_record(conn, 'Jproviderdecimal', 'Dlegacy')
        after = dict(conn.execute("SELECT * FROM financial_records WHERE data_id='Dlegacy'").fetchone())
    assert loaded['value'] == loaded['value_text'] == exact_lexeme
    assert loaded['precision_status'] == 'legacy_precision_unknown'
    assert before == after


def test_domestic_amount_strings_stay_exact_but_existing_sdk_float_is_marked():
    exact = '12345678901234567890.123456789'
    base = {'REPORT_DATE': '2024-12-31', 'NOTICE_DATE': '2025-03-01', 'CURRENCY': 'CNY', 'OPERATE_INCOME': exact}
    rows, _ = numeric_records('income', [base], '600519', 'cn:stock:600519.SH', 'test', 'https://example.org', 'S1')
    assert rows[0]['value'] == rows[0]['value_text'] == exact
    assert rows[0]['precision_status'] == 'exact'
    legacy, _ = numeric_records('income', [{**base, 'OPERATE_INCOME': 0.1}], '600519', 'cn:stock:600519.SH', 'test', 'https://example.org', 'S1')
    assert legacy[0]['value_text'] == '0.1' and legacy[0]['precision_status'] == 'legacy_precision_unknown'
    assert isinstance(finite_number('0.123'), float)  # Quote/NAV/rate contract unchanged.


def test_financial_sdk_wire_lexeme_is_preserved_without_claiming_source_precision():
    exact = '12345678901234567890.123456789'
    body = '{"ok":true,"result":{"rows":[{"OPERATE_INCOME":' + exact + '}]}}'
    command = [sys.executable, '-c',
               'import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(' + repr(body) + ')']
    backend = SubprocessSDKBackend(command=command)
    result = backend.fetch({'operation': 'income'}, timeout=3)
    assert result['rows'][0]['OPERATE_INCOME'] == exact
    assert result['rows'][0]['_source_number_version'] == 'legacy-sdk-float-v1'
