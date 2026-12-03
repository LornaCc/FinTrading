from decimal import Decimal
"""Domestic SDK routing contracts. All datasets below are fictional test doubles."""
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.tools import ToolContext, get_tool_schemas, run_tool
from app.assistant import tools as chat_tools
from app.conversations import create_conversation, create_turn
from app.db import connect, db_conn, utcnow_iso
from app.providers.base import ProviderError
from app.providers.http import ProviderHTTP
from app.providers.registry import ProviderRegistry, build_provider_registry
from app.providers.sec import SECProvider
from app.providers.tavily import TavilyProvider
from app.schemas import ConversationMessageRequest


DATASETS = ['income', 'balance', 'cashflow', 'price_history',
            'fund_profile', 'fund_nav', 'fund_holdings', 'fund_fees']


class DomesticDouble:
    def __init__(self, available=True, datasets=None, response=None):
        self.available = available
        self.datasets = DATASETS if datasets is None else datasets
        self.calls = []
        self.response = response

    def capability(self):
        return {'provider': 'domestic_data', 'available': self.available, 'reason': 'TEST DOUBLE',
                'markets': ['CN'], 'tools': ['get_domestic_dataset'], 'datasets': self.datasets,
                'limits': {'datasets': self.datasets}}

    def query(self, **kwargs):
        self.calls.append(kwargs)
        if self.response is not None:
            return self.response
        metadata = {'snapshot_id': 'S-fixture-not-real', 'provider': 'test_double',
                    'source_url': 'https://example.com/fictional-domestic-data',
                    'cache_hit': False, 'adjust': kwargs.get('adjust', 'none')}
        return {'ok': True, 'provider': 'test_double', 'rows': [{'revenue': 100}],
                'metadata': metadata, 'records': [{
                    'entity_id': 'cn:stock:600519.SH', 'metric': 'revenue', 'value': 100,
                    'unit': '元', 'currency': 'CNY', 'period_start': '2024-01-01',
                    'period_end': '2024-12-31', 'publish_date': '2025-03-01',
                    'provider': metadata['provider'], 'source_url': metadata['source_url'],
                    'snapshot_id': metadata['snapshot_id'], 'adjust': metadata['adjust']}]}


def registry(domestic=None):
    return ProviderRegistry(SECProvider('', ProviderHTTP('sec_edgar', retries=0)),
                            TavilyProvider('', ProviderHTTP('tavily', retries=0)), domestic=domestic)


@pytest.fixture
def context(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,"
                     "period_start,period_end,cutoff_date) VALUES "
                     "('Jdomestic','TEST DOUBLE','research','[]','running',?,'2024-01-01','2024-12-31','2025-04-30')",
                     (utcnow_iso(),))
    return ToolContext(env.db_path, 'Jdomestic', [], 10, settings=env,
                       registry=registry(DomesticDouble()))


def invoke(ctx, **kwargs):
    return run_tool(ctx, 'get_domestic_dataset', json.dumps({'dataset': 'income', 'code': '600519', **kwargs}))


def test_only_available_domestic_service_exposes_tool_and_keeps_provider_order(context):
    for service in (None, DomesticDouble(available=False)):
        context.registry = registry(service)
        assert [cap['provider'] for cap in context.registry.capabilities()] == ['sec_edgar', 'tavily', 'wind']
        assert 'get_domestic_dataset' not in {schema['function']['name'] for schema in get_tool_schemas(context)}
        assert invoke(context)['error']['code'] == 'provider_unavailable'
    context.registry = registry(DomesticDouble(datasets=['fund_nav', 'price_history']))
    caps = context.registry.capabilities()
    assert [cap['provider'] for cap in caps] == ['sec_edgar', 'tavily', 'wind', 'domestic_data']
    schema = next(item for item in get_tool_schemas(context) if item['function']['name'] == 'get_domestic_dataset')
    assert schema['function']['parameters']['properties']['dataset']['enum'] == ['fund_nav', 'price_history']
    assert invoke(context)['error']['code'] == 'invalid_params'  # Dataset not actually available.


@pytest.mark.parametrize('changed', [
    {'dataset': 'unknown'}, {'code': 600519}, {'code': 'sh600519'}, {'code': '６００５１９'},
    {'code': '60051'}, {'code': '6005197'}, {'start_date': '2024-02-31'},
    {'end_date': '2024-1-01'}, {'start_date': '2024-12-31', 'end_date': '2024-01-01'},
    {'adjust': 'forward'}, {'limit': True}, {'limit': 0}, {'limit': 121}, {'extra': 'ignored'},
])
def test_domestic_parameters_reject_before_query(context, changed):
    result = invoke(context, **changed)
    assert result['ok'] is False and result['error']['code'] == 'invalid_params'
    assert context.registry.domestic.calls == []


def test_domestic_schema_limit_inherits_scope_and_records_feed_calculate(context):
    result = invoke(context, limit=120)
    assert result['ok'] is True and result['records'][0]['data_id'].startswith('D')
    assert context.registry.domestic.calls == [{
        'dataset': 'income', 'code': '600519', 'start_date': '2024-01-01',
        'end_date': '2024-12-31', 'adjust': 'none', 'limit': 120, 'cutoff_date': '2025-04-30'}]
    record = result['records'][0]
    calculated = run_tool(context, 'calculate', json.dumps({
        'expression': 'revenue * 2', 'inputs': {'revenue': {'data_id': record['data_id']}}}))
    assert calculated['ok'] and Decimal(calculated['result']) == Decimal('200')
    assert calculated['input_evidence']['revenue']['data_id'] == record['data_id']
    with db_conn(context.db_path) as conn:
        stored = json.loads(conn.execute('SELECT record_json FROM financial_records WHERE data_id=?',
                                         (record['data_id'],)).fetchone()[0])
    assert stored['snapshot_id'] == 'S-fixture-not-real' and stored['adjust'] == 'none'
    assert result['metadata']['source_url'] == stored['source_url']


def test_explicit_domestic_period_overrides_defaults_and_legacy_limit_stays_twenty(context):
    result = invoke(context, start_date='2023-01-01', end_date='2023-12-31', limit=60, adjust='qfq')
    assert result['ok']
    sent = context.registry.domestic.calls[-1]
    assert sent['start_date'] == '2023-01-01' and sent['end_date'] == '2023-12-31'
    assert sent['cutoff_date'] == '2025-04-30' and sent['adjust'] == 'qfq'
    legacy = run_tool(context, 'search_filings', '{"query":"年报","limit":21}')
    assert legacy['error']['code'] == 'invalid_params'


def test_domestic_failed_response_does_not_become_success_or_register_records(context):
    context.registry.domestic.response = {'ok': False, 'error': {'code': 'sdk_unavailable', 'message': 'TEST DOUBLE'}}
    assert invoke(context)['error']['code'] == 'sdk_unavailable'
    with db_conn(context.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM financial_records').fetchone()[0] == 0


def test_domestic_deadline_and_cancel_prevent_evidence_writes(context):
    context.deadline = time.monotonic() - 1
    assert invoke(context)['error']['code'] == 'deadline_exceeded'
    assert context.registry.domestic.calls == []
    context.deadline = None
    with db_conn(context.db_path) as conn:
        conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (context.job_id,))
    assert invoke(context)['error']['code'] == 'job_cancelled'
    with db_conn(context.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM financial_records').fetchone()[0] == 0


def test_invalid_domestic_record_rolls_back_whole_evidence_batch(context):
    response = context.registry.domestic.query(dataset='income', code='600519')
    response['records'].append({**response['records'][0], 'metric': 'profit', 'value': float('nan')})
    context.registry.domestic.response = response
    result = invoke(context)
    assert result['ok'] is False and result['error']['code'] == 'invalid_record'
    with db_conn(context.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM financial_records').fetchone()[0] == 0


def test_build_passes_same_budget_deadline_and_event_callback_to_domestic(monkeypatch):
    calls = []

    class Service(DomesticDouble):
        def __init__(self, settings, **kwargs):
            super().__init__(available=False)
            self.request_budget = kwargs['request_budget']
            calls.append((settings, kwargs))

    monkeypatch.setitem(sys.modules, 'app.domestic_data', SimpleNamespace(DomesticDataService=Service))
    settings = SimpleNamespace(provider_max_requests=7)
    callback = lambda event: None
    built = build_provider_registry(settings, deadline=123, on_event=callback)
    assert calls[0][0] is settings
    assert calls[0][1]['deadline'] == 123 and calls[0][1]['on_event'] is callback
    assert built.domestic.request_budget is built.sec.http.request_budget is built.search.http.request_budget
    assert built.domestic.request_budget.maximum == 7


def test_cn_code_normalization_never_invents_company_name(context):
    resolved = context.registry.resolve_entities('600519', market='CN')
    entity = resolved['results'][0]
    assert entity['entity_id'] == 'cn:600519.SH' and entity['name'] is None
    assert entity['identity_verified'] is False and entity['resolution_kind'] == 'code_normalization'
    for query in ('贵州茅台', '600519.SH', '123456'):
        with pytest.raises(ProviderError):
            context.registry.resolve_entities(query, market='CN')


def test_chat_fund_lookup_keeps_data_ids_but_concrete_research_cannot_bypass_delegate(env):
    cid = create_conversation(env)['conversation']['id']
    turn = create_turn(env, cid, ConversationMessageRequest(content='查这只基金的资料'))
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (turn['job_id'],))
    ctx = ToolContext(env.db_path, turn['job_id'], [], 10, settings=env, registry=registry(DomesticDouble()))
    args = json.dumps({'dataset': 'fund_nav', 'code': '000001'})
    state = {'policy': {}, 'research_jobs': [], 'quotes': [], 'suggestions': []}
    conn = connect(env.db_path)
    try:
        names = {schema['function']['name'] for schema in chat_tools.tool_schemas(ctx, None)}
        assert 'get_domestic_dataset' in names
        result = chat_tools.execute_tool(conn, ctx, None, 'get_domestic_dataset', args,
                                         state, turn['message_id'], lambda: None)
        assert result['ok'] and result['records'][0]['data_id'].startswith('D')
        state['policy'] = {'requires_research': True}
        assert 'get_domestic_dataset' not in {schema['function']['name']
                                              for schema in chat_tools.tool_schemas(ctx, None, state['policy'])}
        blocked = chat_tools.execute_tool(conn, ctx, None, 'get_domestic_dataset', args,
                                          state, turn['message_id'], lambda: None)
        assert blocked['error']['code'] == 'use_financial_research'
        assert len(ctx.registry.domestic.calls) == 1
    finally:
        conn.close()


def test_chat_can_delegate_cn_research_using_domestic_financial_source_without_web(env, monkeypatch):
    starts = []
    monkeypatch.setattr(chat_tools, 'start_job_thread', lambda job_id, settings: starts.append(job_id))
    cid = create_conversation(env)['conversation']['id']
    turn = create_turn(env, cid, ConversationMessageRequest(content='比较贵州茅台和五粮液财报'))
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (turn['job_id'],))
    ctx = ToolContext(env.db_path, turn['job_id'], [], 10, settings=env, registry=registry(DomesticDouble()))
    state = {'policy': {'requires_research': True}, 'research_jobs': [], 'quotes': [], 'suggestions': []}
    conn = connect(env.db_path)
    try:
        result = chat_tools.execute_tool(conn, ctx, None, 'start_financial_research', json.dumps({
            'question': '比较贵州茅台和五粮液财报', 'subjects': ['贵州茅台', '五粮液'],
            'period_start': '2024-01-01', 'period_end': '2024-12-31'}),
            state, turn['message_id'], lambda: None)
        assert result['ok'] and result['mode'] == 'research' and starts == [result['job_id']]
        child = conn.execute('SELECT subjects_json,period_start,period_end FROM jobs WHERE id=?',
                              (result['job_id'],)).fetchone()
        assert json.loads(child['subjects_json']) == ['贵州茅台', '五粮液']
        assert child['period_start'] == '2024-01-01' and child['period_end'] == '2024-12-31'
    finally:
        conn.close()


def test_fund_only_service_does_not_claim_company_financial_research_capability(env, monkeypatch):
    starts = []
    monkeypatch.setattr(chat_tools, 'start_job_thread', lambda *args: starts.append(args))
    cid = create_conversation(env)['conversation']['id']
    turn = create_turn(env, cid, ConversationMessageRequest(content='研究贵州茅台财报'))
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (turn['job_id'],))
    ctx = ToolContext(env.db_path, turn['job_id'], [], 10, settings=env,
                      registry=registry(DomesticDouble(datasets=['fund_nav', 'fund_profile'])))
    state = {'policy': {'requires_research': True}, 'research_jobs': [], 'quotes': [], 'suggestions': []}
    conn = connect(env.db_path)
    try:
        result = chat_tools.execute_tool(conn, ctx, None, 'start_financial_research', json.dumps({
            'question': '研究贵州茅台财报', 'subjects': ['贵州茅台']}),
            state, turn['message_id'], lambda: None)
        assert result['ok'] is False and result['error']['code'] == 'missing_provider'
        assert state['research_jobs'] == [] and starts == []
    finally:
        conn.close()


def test_actual_service_snapshot_records_and_calculation_integrate_without_network(context):
    from app.domestic_data import DomesticDataService

    class Backend:
        def __init__(self):
            self.calls = []

        def fetch(self, request, timeout):
            self.calls.append(request)
            assert request['operation'] == 'income'
            return {'provider': 'akshare_eastmoney', 'rows': [{
                'SECURITY_CODE': '600519', 'SECURITY_NAME_ABBR': '测试公司，非真实财务',
                'REPORT_DATE': '2024-12-31', 'NOTICE_DATE': '2025-03-01',
                'OPERATE_INCOME': '100', 'NETPROFIT': '20',
                'CURRENCY': 'CNY', '单位': '元'}]}

    backend = Backend()
    settings = replace(context.settings, domestic_data_enabled=True)
    context.registry = registry(DomesticDataService(settings, backend=backend))
    result = invoke(context)
    assert result['ok'] and result['metadata']['snapshot_id']
    revenue = next(record for record in result['records'] if record['metric'] == 'revenue')
    assert revenue['entity_id'] == context.registry.resolve_entities('600519', 'CN')['results'][0]['entity_id']
    calculated = run_tool(context, 'calculate', json.dumps({
        'expression': 'revenue * 2', 'inputs': {'revenue': {'data_id': revenue['data_id']}}}))
    assert calculated['ok'] and Decimal(calculated['result']) == Decimal('200')
    repeated = invoke(context)
    assert repeated['metadata']['cache_hit'] and len(backend.calls) == 1
    assert {record['data_id'] for record in repeated['records']} == {record['data_id'] for record in result['records']}
    with db_conn(context.db_path) as conn:
        raw = conn.execute('SELECT raw_json FROM domestic_data_snapshots WHERE snapshot_id=?',
                           (result['metadata']['snapshot_id'],)).fetchone()[0]
        assert 'OPERATE_INCOME' in raw and '100' in raw
        assert conn.execute('SELECT count(*) FROM financial_records').fetchone()[0] == len(result['records'])
