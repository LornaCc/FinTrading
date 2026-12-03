"""Fixed public-history adapter tests. All requests use offline MockTransport."""
import builtins
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.market import DomesticMarketProvider
from app.market.http import MarketHTTP
from app.providers import ProviderError


IDENTITY = 'cn:fund:000001.OF'
NOW = datetime(2026, 10, 30, tzinfo=ZoneInfo('Asia/Shanghai'))


def settings(**overrides):
    return SimpleNamespace(**{'provider_retries': 0, 'provider_max_requests': 30,
                              'provider_max_bytes': 4_000_000,
                              'provider_cache_ttl': 300, **overrides})


def records(count=81):
    return [{'x': int((NOW - timedelta(days=count - 1 - i)).timestamp() * 1000),
             'y': 1.0 + i / 1000, 'equityReturn': .1, 'unitMoney': ''}
            for i in range(count)]


def script(rows=None, code='000001'):
    return ('var fS_code = ' + json.dumps(code) + ';\n'
            'var fS_name = "TEST DOUBLE source name";\n'
            'var Data_netWorthTrend = ' + json.dumps(records() if rows is None else rows) + ';\n')


def provider_with_body(body, requests=None, **overrides):
    def handler(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(200, content=body.encode('utf-8') if isinstance(body, str) else body,
                              headers={'Content-Type': 'application/javascript'})
    return DomesticMarketProvider(settings(**overrides), transport=httpx.MockTransport(handler))


def test_history_uses_one_fixed_endpoint_and_keeps_only_latest_eighty_rows_in_china_time():
    calls = []
    result = provider_with_body(script(), calls).get_fund_history(IDENTITY)
    assert len(calls) == 1
    assert str(calls[0].url) == 'https://fund.eastmoney.com/pingzhongdata/000001.js'
    assert calls[0].method == 'GET'
    assert not calls[0].content
    assert result['ok'] and result['instrument_id'] == IDENTITY and result['code'] == '000001'
    assert len(result['rows']) == 80
    assert result['rows'][0]['date'] == (NOW.date() - timedelta(days=79)).isoformat()
    assert result['rows'][-1] == {'date': '2026-10-30', 'nav': 1.08, 'change_percent': .1}
    assert result['source_url'] == str(calls[0].url)
    assert datetime.fromisoformat(result['fetched_at']).tzinfo is not None


def test_source_code_confirms_exact_fund_share_class():
    with pytest.raises(ProviderError) as exc:
        provider_with_body(script(code='000002')).get_fund_history(IDENTITY)
    assert exc.value.code == 'invalid_response'


@pytest.mark.parametrize('identity', [None, 123, 'cn:stock:000001.SZ', 'cn:fund:000001.SH',
                                      'cn:fund:000001.OF?url=http://localhost',
                                      'https://fund.eastmoney.com/000001'])
def test_nonfund_or_malformed_identity_never_calls_network(identity):
    provider = DomesticMarketProvider(settings(), transport=httpx.MockTransport(
        lambda request: pytest.fail('invalid identity must not call network')))
    with pytest.raises(ProviderError) as exc:
        provider.get_fund_history(identity)
    assert exc.value.code == 'invalid_params'


@pytest.mark.parametrize('code', ['../000001', '000001.js?other=1', '', '12345', None, 123456])
def test_history_http_rejects_non_code_paths_before_network(code):
    http = MarketHTTP(settings(), transport=httpx.MockTransport(
        lambda request: pytest.fail('invalid code must not call network')))
    with pytest.raises(ProviderError) as exc:
        http.request('fund_history', code=code)
    assert exc.value.code == 'invalid_params'


def test_unknown_fund_is_discovered_before_history_and_cannot_guess_identity():
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.host == 'searchapi.eastmoney.com'
        return httpx.Response(200, json={'QuotationCodeTable': {'Data': []}})
    provider = DomesticMarketProvider(settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as exc:
        provider.get_fund_history('cn:fund:999999.OF')
    assert exc.value.code == 'instrument_not_found'
    assert len(calls) == 1


@pytest.mark.parametrize('array_literal', [
    '{}', 'null', '[undefined]', '[NaN]', '[Infinity]', '[{"x": NaN}]',
    '[{"x": 1, "y": 1, "equityReturn": NaN}]',
    '(() => { throw new Error("never run"); })()',
    '[__import__("os").getcwd()]',
])
def test_non_json_expressions_and_bad_arrays_are_rejected(array_literal):
    body = 'var fS_code="000001"; var Data_netWorthTrend=' + array_literal + ';'
    with pytest.raises(ProviderError) as exc:
        provider_with_body(body).get_fund_history(IDENTITY)
    assert exc.value.code == 'invalid_response'


def test_unrelated_script_code_is_never_evaluated(monkeypatch):
    body = script() + '\nthrow new Error("TEST DOUBLE executable code must remain inert");'
    provider = provider_with_body(body)
    with monkeypatch.context() as context:
        context.setattr(builtins, 'eval', lambda *args, **kwargs: pytest.fail('provider must not eval'))
        context.setattr(builtins, 'exec', lambda *args, **kwargs: pytest.fail('provider must not exec'))
        result = provider.get_fund_history(IDENTITY)
    assert result['ok'] is True and len(result['rows']) == 80


@pytest.mark.parametrize('row', [[], None, 42, {'x': True}, {'x': None}, {'x': 'NaN'}, {'x': 10 ** 40}])
def test_bad_rows_or_timestamps_are_explicit_provider_errors(row):
    with pytest.raises(ProviderError) as exc:
        provider_with_body(script([row])).get_fund_history(IDENTITY)
    assert exc.value.code == 'invalid_response'


def test_oversized_series_is_rejected_even_under_http_byte_budget():
    with pytest.raises(ProviderError) as exc:
        provider_with_body(script([{'x': 1}] * 20001)).get_fund_history(IDENTITY)
    assert exc.value.code == 'invalid_response'


def test_invalid_utf8_is_rejected():
    with pytest.raises(ProviderError) as exc:
        provider_with_body(b'\xff\xfe').get_fund_history(IDENTITY)
    assert exc.value.code == 'invalid_response'


def test_missing_nav_or_growth_is_preserved_for_downstream_rejection_not_filled():
    source_rows = records()
    source_rows[-2].pop('equityReturn')
    source_rows[-1].pop('y')
    result = provider_with_body(script(source_rows)).get_fund_history(IDENTITY)
    assert result['rows'][-2]['change_percent'] is None
    assert result['rows'][-1]['nav'] is None


def test_shared_cache_retains_original_fetch_and_does_not_make_extra_requests():
    calls = []
    provider = provider_with_body(script(), calls)
    first = provider.get_fund_history(IDENTITY)
    second = provider.get_fund_history(IDENTITY)
    assert len(calls) == 1
    assert first['fetched_at'] == second['fetched_at']
    assert first['rows'] == second['rows']
