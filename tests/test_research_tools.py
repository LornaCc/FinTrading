"""研究工具真实能力注册、自动登记与任务范围守卫（供应商均为测试替身）。"""
import json
import time

import pytest

from app.agent.tools import ToolContext, get_tool_schemas, run_tool
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import register_source


class RegistryDouble:
    def has_capability(self, name):
        return name in {"resolve_entities", "get_financial_metrics", "search_filings"}

    def resolve_entities(self, query, market=None):
        return {"provider": "test_double", "results": [{"entity_id": "sec:CIK0000320193", "name": query}]}

    def get_financial_metrics(self, entity_id, metrics, period_start=None, period_end=None, cutoff_date=None):
        return {"provider": "test_double", "records": [{
            "entity_id": entity_id, "metric": metrics[0], "value": 10, "unit": "USD", "currency": "USD",
            "period_start": "2024-01-01", "period_end": "2024-12-31", "announced_at": "2025-02-01",
            "source_url": "https://www.sec.gov/Archives/example", "provider": "test_double"}]}

    def search_filings(self, entity_id=None, query='', limit=5, cutoff_date=None):
        return {"provider": "test_double", "results": [{"url": "https://example.com/report.pdf",
            "published_date": "2025-02-01", "provider": "test_double", "title": "report"}]}


@pytest.fixture
def research_context(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,cutoff_date)"
                     " VALUES ('Jresearch','比较营收','research','[]','running',?,'2025-03-01')", (utcnow_iso(),))
    return ToolContext(env.db_path, "Jresearch", [], 10, settings=env, registry=RegistryDouble())


def test_only_real_provider_capabilities_are_exposed(research_context):
    names = {s["function"]["name"] for s in get_tool_schemas(research_context)}
    assert names == {"search_documents", "read_source", "calculate", "calculate_difference", "resolve_entities",
                     "get_financial_metrics", "search_filings", "acquire_source", 'register_financial_fact', 'read_tool_result'}
    assert run_tool(research_context, "search_news", '{"query":"营收"}')['error']['code'] == 'provider_unavailable'


@pytest.mark.parametrize("name,args", [
    ("resolve_entities", {"query": ""}),
    ("get_financial_metrics", {"entity_id": "sec:CIK1", "metrics": [True]}),
    ("get_financial_metrics", {"entity_id": "sec:CIK1", "metrics": ["revenue"], "period_start": "2024-02-31"}),
    ("search_filings", {}), ("search_filings", {"query": "营收", "limit": True}),
    ("acquire_source", {"url": "https://example.com", "unexpected": 1}),
    ("search_web", {"query": "营收", "domains": ["https://example.com"]}),
])
def test_research_parameters_fail_structurally(research_context, name, args):
    result = run_tool(research_context, name, json.dumps(args))
    assert result["ok"] is False and result["error"]["code"] == "invalid_params"


def test_financial_records_have_data_ids_and_feed_evidenced_calculations(research_context):
    records = run_tool(research_context, "get_financial_metrics", json.dumps(
        {"entity_id": "sec:CIK1", "metrics": ["revenue"]}))
    assert records["ok"] and records["records"][0]["data_id"].startswith("D")
    data_id = records["records"][0]["data_id"]
    calc = run_tool(research_context, "calculate", json.dumps({"expression": "revenue * 2",
        "inputs": {"revenue": {"data_id": data_id}}}))
    assert calc["ok"] and calc["result"] == "20" and calc["unit"] == "USD"
    assert calc["input_evidence"]["revenue"]["data_id"] == data_id
    bad = run_tool(research_context, "calculate", json.dumps({"expression": "revenue * 2",
        "inputs": {"revenue": {"data_id": data_id, "value": 999}}}))
    assert bad["error"]["code"] == "invalid_evidence"


def test_registered_dynamic_source_is_immediately_searchable(research_context):
    source = ingest_upload(research_context.db_path, "report.txt", "营业收入十亿美元。".encode(), max_bytes=10000)
    register_source(research_context.db_path, research_context.job_id, source['source_id'],
                    publish_date="2025-02-01", requested_url="https://example.com/report")
    result = run_tool(research_context, "search_documents", '{"query":"营业收入"}')
    assert result["ok"] and result["results"][0]["source_id"] == source['source_id']
    assert result["results"][0]["publish_date"] == "2025-02-01"
    read = run_tool(research_context, "read_source", json.dumps({"source_id": source['source_id']}))
    assert read["url"] == "https://example.com/report"


def test_acquire_only_trusts_actual_discovery_dates(research_context, monkeypatch):
    from app.agent import research_tools
    source = ingest_upload(research_context.db_path, "report.txt", "营业收入十亿美元。".encode(), max_bytes=10000)
    monkeypatch.setattr(research_tools, "ingest_url", lambda *a, **kw: {
        "source_id": source['source_id'], "url": "https://example.com/report.pdf", "publish_date": None})
    run_tool(research_context, "search_filings", '{"query":"营收"}')
    result = run_tool(research_context, "acquire_source", '{"url":"https://example.com/report.pdf","publish_date":"2024-01-01"}')
    assert result['admitted']
    with db_conn(research_context.db_path) as conn:
        row = conn.execute('SELECT publish_date FROM job_sources WHERE job_id=?', (research_context.job_id,)).fetchone()
    assert row['publish_date'] == '2025-02-01'


def test_deadline_prevents_provider_call(research_context):
    research_context.deadline = time.monotonic() - 1
    result = run_tool(research_context, "resolve_entities", '{"query":"Apple"}')
    assert result['error']['code'] == 'deadline_exceeded'


def test_cancelled_job_cannot_append_calculations(research_context):
    with db_conn(research_context.db_path) as conn:
        conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (research_context.job_id,))
    result = run_tool(research_context, 'calculate', '{"expression":"1+1"}')
    assert result['error']['code'] == 'job_not_running'
    with db_conn(research_context.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM calculations WHERE job_id=?', (research_context.job_id,)).fetchone()[0] == 0


@pytest.mark.parametrize('discovered,url,expected', [
    (True, 'https://static.cninfo.com.cn/finalpage/2025-02-01/1222885619.PDF', 'fixed'),
    (True, 'http://static.cninfo.com.cn/finalpage/2025-02-01/1222885619.PDF', 'fixed'),
    (False, 'https://static.cninfo.com.cn/finalpage/2025-02-01/1222885619.PDF', 'rejected'),
    (True, 'https://static.cninfo.com.cn/other/1222885619.PDF', 'generic'),
    (True, 'https://static.cninfo.com.cn/finalpage/2025-02-01/1222885619.PDF?redirect=1', 'generic'),
    (True, 'https://static.cninfo.com.cn.evil.example/finalpage/2025-02-01/1222885619.PDF', 'generic'),
])
def test_cninfo_fixed_download_requires_real_discovery_and_official_path(
        research_context, monkeypatch, discovered, url, expected):
    from app.agent import research_tools
    source = ingest_upload(research_context.db_path, 'report.txt', '营业收入十亿美元。'.encode(), max_bytes=10000)
    acquired = {'source_id': source['source_id'], 'url': url, 'publish_date': None}
    calls = []

    def fixed_download(requested_url):
        assert requested_url.startswith('https://static.cninfo.com.cn/')
        calls.append('fixed')
        return {'url': requested_url, 'body': b'%PDF-1.7', 'content_type': 'application/pdf'}

    def generic_download(*args, **kwargs):
        calls.append('generic')
        return acquired

    research_context.registry.fetch_filing = fixed_download
    monkeypatch.setattr(research_tools, 'ingest_url', generic_download)
    monkeypatch.setattr(research_tools, 'ingest_fetched_document', lambda *a, **kw: acquired)
    if discovered:
        research_context.discovered_sources[url] = {'provider': 'tavily', 'published_date': '2025-02-01'}
    result = run_tool(research_context, 'acquire_source', json.dumps({'url': url, 'provider': 'cninfo'}))
    if expected == 'rejected':
        assert result['error']['code'] == 'source_not_discovered' and calls == []
        return
    assert result['ok'] and result['admitted']
    assert calls == [expected]


def test_http_cninfo_discovery_allows_only_same_https_path_and_keeps_lineage(research_context, monkeypatch):
    from app.agent import research_tools
    http_url = 'http://static.cninfo.com.cn/finalpage/2025-02-01/1222885619.PDF'
    https_url = http_url.replace('http:', 'https:', 1)
    source = ingest_upload(research_context.db_path, 'report.txt', '营业收入十亿美元。'.encode(), max_bytes=10000)
    research_context.registry.search_filings = lambda **kwargs: {'results': [
        {'url': http_url, 'provider': 'tavily', 'published_date': '2025-02-01'}]}
    calls = []
    def fixed_download(url):
        calls.append(url)
        return {'url': url, 'body': b'%PDF-1.7', 'content_type': 'application/pdf'}
    research_context.registry.fetch_filing = fixed_download
    monkeypatch.setattr(research_tools, 'ingest_fetched_document', lambda *a, **kw: {
        'source_id': source['source_id'], 'url': https_url, 'publish_date': None})
    monkeypatch.setattr(research_tools, 'ingest_url', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('wrong route')))
    discovered = run_tool(research_context, 'search_filings', '{"query":"公司年报"}')
    assert 'HTTPS' in discovered['results'][0]['acquisition_note']
    result = run_tool(research_context, 'acquire_source', json.dumps({'url': https_url}))
    assert result['ok'] and calls == [https_url]
    with db_conn(research_context.db_path) as conn:
        row = conn.execute('SELECT metadata_json FROM source_acquisitions WHERE job_id=?', (research_context.job_id,)).fetchone()
        assert json.loads(row[0])['discovery_url'] == http_url
