from decimal import Decimal
"""V2 集成回归：所有供应商与模型均为测试替身；不代表真实模型/网络验证。"""
import json
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.agent.runner import run_job
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import (ResearchStoreError, get_job_scope, register_source,
                                seed_job_sources, store_financial_records)
from fake_adapter import FakeAdapter, final_response, tool_call_response


class PublicRegistryDouble:
    """明确供应商测试替身，不请求公网，也不读取真实凭据。"""
    def __init__(self, available=True):
        self.available = available
        self.calls = []

    def capabilities(self):
        return [{"provider": "test_double", "available": self.available,
                 "reason": "测试替身", "markets": ["US"],
                 "tools": ["resolve_entities", "get_financial_metrics", "search_filings"],
                 "limits": {"metrics": ["revenue", "net_income"]}}]

    def has_capability(self, name):
        return self.available and name in self.capabilities()[0]["tools"]

    def resolve_entities(self, query, market=None):
        self.calls.append(("resolve_entities", {"query": query, "market": market}))
        return {"provider": "test_double", "results": [
            {"entity_id": "sec:CIK0000000001", "name": "Fixture Corp", "market": "US"}]}

    def get_financial_metrics(self, entity_id, metrics, period_start=None,
                              period_end=None, cutoff_date=None):
        self.calls.append(("get_financial_metrics", {"entity_id": entity_id,
            "metrics": metrics, "period_start": period_start, "period_end": period_end,
            "cutoff_date": cutoff_date}))
        values = {"revenue": "100.0", "net_income": "20.0"}
        return {"provider": "test_double", "records": [
            _record(metric=metric, value=values[metric], entity_id=entity_id) for metric in metrics]}


def _record(**overrides):
    return {"entity_id": "sec:CIK0000000001", "name": "Fixture Corp", "metric": "revenue",
            "value": "100.0", "unit": "USD", "currency": "USD", "accounting_basis": "us-gaap",
            "period_start": "2024-01-01", "period_end": "2024-12-31",
            "announced_at": "2025-02-01", "provider": "test_double",
            "source_url": "https://public.example/filing", "raw_record": {"EXTRA_FIELD": "OMIT_FROM_REVIEW"},
            **overrides}


@pytest.fixture
def isolated_v2(env, monkeypatch):
    # env 已禁用 dotenv 并使用 tmp_path；额外清除新供应商配置以免继承凭据。
    for name in ("SEC_USER_AGENT", "SEARCH_API_KEY", "SEARCH_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    settings = replace(env, sec_user_agent="", search_api_key="", max_sources=2)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    # 任意遗漏的网络调用都立即失败，包括固定供应商与通用材料获取。
    def forbidden_request(*args, **kwargs):
        raise AssertionError("integration tests must never make real network requests")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden_request)
    return settings


@pytest.fixture
def api_client(isolated_v2, monkeypatch):
    registry = PublicRegistryDouble()
    monkeypatch.setattr(main, "build_provider_registry", lambda *a, **kw: registry)
    monkeypatch.setattr(main, "start_job_thread", lambda job_id: None)
    with TestClient(main.app) as client:
        yield isolated_v2, client, registry


def _job(settings, job_id, *, status="running", source_ids=(), source_limit=2,
         cutoff="2025-03-01", cancel_requested=0):
    with db_conn(settings.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at,"
                     "cutoff_date,source_limit,cancel_requested,subjects_json,period_start,period_end)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            job_id, "比较收入和利润", "research", json.dumps(list(source_ids)), status,
            utcnow_iso(), cutoff, source_limit, cancel_requested,
            '["Fixture Corp"]', "2024-01-01", "2024-12-31"))


def _source(settings, text="Fixture annual report: revenue 100 USD.", name="report.txt"):
    return ingest_upload(settings.db_path, name, text.encode(), max_bytes=10000)["source_id"]


def _chunk_id(settings, source_id):
    with db_conn(settings.db_path) as conn:
        return conn.execute("SELECT id FROM chunks WHERE source_id=? ORDER BY seq LIMIT 1",
                            (source_id,)).fetchone()["id"]


def test_research_api_accepts_empty_materials_when_provider_available(api_client):
    settings, client, _ = api_client
    response = client.post("/api/jobs", json={"question": "比较示例公司营收", "mode": "research",
        "subjects": ["Fixture Corp"], "source_ids": [], "period_start": "2024-01-01",
        "period_end": "2024-12-31", "cutoff_date": "2025-03-01", "autostart": False})
    assert response.status_code == 200
    detail = client.get(f"/api/jobs/{response.json()['job_id']}").json()
    assert detail["job"]["mode"] == "research"
    assert detail["job"]["subjects"] == ["Fixture Corp"]
    assert detail["sources"] == detail["financial_records"] == []
    assert detail["job"]["period_start"] == "2024-01-01"


def test_research_api_rejects_unconfigured_provider_without_starting(api_client, monkeypatch):
    _, client, _ = api_client
    monkeypatch.setattr(main, "build_provider_registry", lambda *a, **kw: PublicRegistryDouble(False))
    response = client.post("/api/jobs", json={"question": "比较示例公司营收", "mode": "research",
        "source_ids": [], "autostart": False})
    assert response.status_code == 422 and "SEC_USER_AGENT" in response.json()["detail"]
    assert client.get("/api/jobs").json()["jobs"] == []
    assert client.get("/api/config").json()["capabilities"]["research_available"] is False


def test_seed_source_budget_is_enforced_by_create_api(api_client):
    settings, client, _ = api_client
    source_ids = [_source(settings, f"Source {index}: annual revenue evidence.", f"{index}.txt")
                  for index in range(3)]
    response = client.post("/api/jobs", json={"question": "比较营收证据", "mode": "research",
        "source_ids": source_ids, "autostart": False})
    assert response.status_code == 422 and "来源上限" in response.json()["detail"]
    assert client.get("/api/jobs").json()["jobs"] == []


def test_cutoff_metadata_and_dedup_promotion_preserve_acquisitions(api_client):
    settings, client, _ = api_client
    _job(settings, "Jpromotion")
    source_id = _source(settings)
    excluded = register_source(settings.db_path, "Jpromotion", source_id, provider="test_double",
        publish_date="2025-04-01", requested_url="https://first.example/report",
        metadata={"fetched_url": "https://first.example/final"})
    assert not excluded["admitted"]
    with db_conn(settings.db_path) as conn:
        assert get_job_scope(conn, "Jpromotion")[0] == []
    admitted = register_source(settings.db_path, "Jpromotion", source_id, provider="test_double",
        publish_date="2025-02-01", requested_url="https://second.example/report",
        metadata={"fetched_url": "https://second.example/final"})
    assert admitted["admitted"]
    detail = client.get("/api/jobs/Jpromotion").json()
    assert len(detail["sources"]) == 1
    assert detail["sources"][0]["url"] == "https://second.example/final"
    assert detail["sources"][0]["publish_date"] == "2025-02-01"
    assert {entry["eligibility"] for entry in detail["source_acquisitions"]} == {"eligible", "excluded"}
    assert {entry["final_url"] for entry in detail["source_acquisitions"]} == {
        "https://first.example/final", "https://second.example/final"}
    with db_conn(settings.db_path) as conn:
        canonical = conn.execute("SELECT url,publish_date FROM sources WHERE id=?", (source_id,)).fetchone()
    assert canonical["url"] is None and canonical["publish_date"] is None


def test_same_url_unknown_date_is_retracted_when_verified_after_cutoff(isolated_v2):
    settings = isolated_v2
    _job(settings, "Jdate_correction")
    source_id = _source(settings)
    url = "https://publication.example/report"
    first = register_source(settings.db_path, "Jdate_correction", source_id,
                            requested_url=url, metadata={"fetched_url": url})
    assert first["admitted"]
    second = register_source(settings.db_path, "Jdate_correction", source_id,
        publish_date="2025-04-01", requested_url=url, metadata={"fetched_url": url})
    assert not second["admitted"]
    with db_conn(settings.db_path) as conn:
        scope, notes = get_job_scope(conn, "Jdate_correction")
        acquisitions = conn.execute("SELECT count(*) FROM source_acquisitions"
                                    " WHERE job_id='Jdate_correction'").fetchone()[0]
    assert scope == []
    assert any("2025-04-01" in note for note in notes)
    assert acquisitions == 2


def test_different_url_late_copy_never_overwrites_earlier_independent_publication(isolated_v2):
    settings = isolated_v2
    _job(settings, "Jindependent_publication")
    source_id = _source(settings)
    first_url, second_url = "https://early.example/report", "https://late.example/report"
    register_source(settings.db_path, "Jindependent_publication", source_id,
        publish_date="2025-02-01", requested_url=first_url, metadata={"fetched_url": first_url})
    late = register_source(settings.db_path, "Jindependent_publication", source_id,
        publish_date="2025-04-01", requested_url=second_url, metadata={"fetched_url": second_url})
    assert not late["admitted"]
    with db_conn(settings.db_path) as conn:
        scope, _ = get_job_scope(conn, "Jindependent_publication")
    assert len(scope) == 1
    assert scope[0]["url"] == first_url and scope[0]["publish_date"] == "2025-02-01"


def test_excluded_to_eligible_promotion_cannot_bypass_full_source_budget(isolated_v2):
    settings = isolated_v2
    _job(settings, "Jbudget", source_limit=1)
    active = _source(settings, "Existing admitted evidence.", "active.txt")
    candidate = _source(settings, "Another report needing promotion.", "candidate.txt")
    register_source(settings.db_path, "Jbudget", active, publish_date="2025-02-01")
    register_source(settings.db_path, "Jbudget", candidate, publish_date="2025-04-01")
    with pytest.raises(ResearchStoreError) as error:
        register_source(settings.db_path, "Jbudget", candidate, publish_date="2025-02-01")
    assert error.value.code == "source_budget_exceeded"
    with db_conn(settings.db_path) as conn:
        scope, _ = get_job_scope(conn, "Jbudget")
        count = conn.execute("SELECT count(*) FROM source_acquisitions WHERE job_id='Jbudget'").fetchone()[0]
    assert [source["id"] for source in scope] == [active]
    assert count == 2


def test_initial_seed_materials_count_toward_dynamic_budget(isolated_v2):
    settings = isolated_v2
    seed = _source(settings, "Original seed evidence.", "seed.txt")
    candidate = _source(settings, "Additional retrieved report.", "new.txt")
    _job(settings, "Jseed", source_ids=[seed], source_limit=1)
    # 即便旧调用没有显式 seed_job_sources，登记入口仍不能绕过初始来源预算。
    with pytest.raises(ResearchStoreError) as error:
        register_source(settings.db_path, "Jseed", candidate, publish_date="2025-02-01")
    assert error.value.code == "source_budget_exceeded"
    with db_conn(settings.db_path) as conn:
        sources, _ = get_job_scope(conn, "Jseed")
    assert [source["id"] for source in sources] == [seed]


@pytest.mark.parametrize("condition,expected", [
    ("cancel", "job_cancelled"), ("deadline", "deadline_exceeded"),
    ("finished", "job_not_running"),
])
def test_late_sources_and_data_never_write_after_guard(isolated_v2, condition, expected):
    settings = isolated_v2
    _job(settings, "Jlate", status="succeeded" if condition == "finished" else "running",
         cancel_requested=1 if condition == "cancel" else 0)
    source_id = _source(settings)
    deadline = time.monotonic() - 1 if condition == "deadline" else None
    for write in (
        lambda: register_source(settings.db_path, "Jlate", source_id,
                                publish_date="2025-02-01", deadline=deadline),
        lambda: store_financial_records(settings.db_path, "Jlate", [_record()], deadline=deadline),
    ):
        with pytest.raises(ResearchStoreError) as error:
            write()
        assert error.value.code == expected
    with db_conn(settings.db_path) as conn:
        for table in ("job_sources", "source_acquisitions", "financial_records"):
            assert conn.execute(f"SELECT count(*) FROM {table} WHERE job_id='Jlate'").fetchone()[0] == 0


def test_data_records_filter_cutoff_and_identify_outside_requested_period(isolated_v2):
    settings = isolated_v2
    _job(settings, "Jperiod")
    records = store_financial_records(settings.db_path, "Jperiod", [
        _record(), _record(value=90.0, announced_at="2025-04-01"),
        _record(value=80.0, period_start="2023-01-01", period_end="2023-12-31")])
    assert len(records) == 2
    assert {record["value"]: record["outside_requested_period"] for record in records} == {
        "100.0": False, "80.0": True}
    with db_conn(settings.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM financial_records WHERE job_id='Jperiod'").fetchone()[0] == 2


def test_task_data_and_chunk_endpoints_enforce_job_scope_and_task_origin(api_client):
    settings, client, _ = api_client
    for job_id in ("Jowner", "Jforeign"):
        _job(settings, job_id)
    source_id = _source(settings)
    excluded_id = _source(settings, "Future excluded report.", "future.txt")
    register_source(settings.db_path, "Jowner", source_id, publish_date="2025-02-01",
                    requested_url="https://task.example/actual-source", provider="test_double")
    register_source(settings.db_path, "Jowner", excluded_id, publish_date="2025-04-01")
    record = store_financial_records(settings.db_path, "Jowner", [_record()])[0]
    chunk_id = _chunk_id(settings, source_id)
    chunk = client.get(f"/api/jobs/Jowner/chunks/{chunk_id}")
    assert chunk.status_code == 200
    assert chunk.json()["chunk"]["publish_date"] == "2025-02-01"
    assert chunk.json()["chunk"]["url"] == "https://task.example/actual-source"
    assert client.get(f"/api/jobs/Jforeign/chunks/{chunk_id}").status_code == 404
    assert client.get(f"/api/jobs/Jowner/chunks/{_chunk_id(settings, excluded_id)}").status_code == 404
    assert client.get(f"/api/jobs/Jowner/data/{record['data_id']}").status_code == 200
    assert client.get(f"/api/jobs/Jforeign/data/{record['data_id']}").status_code == 404
    with db_conn(settings.db_path) as conn:
        conn.execute("UPDATE jobs SET cutoff_date='2025-01-01' WHERE id='Jowner'")
    assert client.get(f"/api/jobs/Jowner/data/{record['data_id']}").status_code == 404
    assert client.get(f"/api/jobs/Jowner/chunks/{chunk_id}").status_code == 404


def test_cancellation_during_provider_call_rejects_late_records_and_skips_review(isolated_v2):
    settings = isolated_v2
    _job(settings, "Jcancel_provider", status="waiting")

    class CancellingRegistry(PublicRegistryDouble):
        def get_financial_metrics(self, *args, **kwargs):
            result = super().get_financial_metrics(*args, **kwargs)
            with db_conn(settings.db_path) as conn:
                conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id='Jcancel_provider'")
            return result

    adapter = FakeAdapter([tool_call_response("metrics", "get_financial_metrics", {
        "entity_id": "sec:CIK0000000001", "metrics": ["revenue"]})])
    run_job("Jcancel_provider", settings=settings, adapter=adapter, registry=CancellingRegistry())
    with db_conn(settings.db_path) as conn:
        job = conn.execute("SELECT status,report_json FROM jobs WHERE id='Jcancel_provider'").fetchone()
        records = conn.execute("SELECT count(*) FROM financial_records WHERE job_id='Jcancel_provider'").fetchone()[0]
    assert job["status"] == "cancelled" and job["report_json"] is None
    assert records == 0 and len(adapter.calls) == 1


def test_deadline_during_provider_call_rejects_late_records_and_skips_review(isolated_v2, monkeypatch):
    settings = replace(isolated_v2, total_timeout=60)
    _job(settings, "Jtimeout_provider", status="waiting")
    now = [100.0]
    monkeypatch.setattr("app.agent.runner.time.monotonic", lambda: now[0])

    class ExpiringRegistry(PublicRegistryDouble):
        def get_financial_metrics(self, *args, **kwargs):
            result = super().get_financial_metrics(*args, **kwargs)
            now[0] = 161.0
            return result

    adapter = FakeAdapter([tool_call_response("metrics", "get_financial_metrics", {
        "entity_id": "sec:CIK0000000001", "metrics": ["revenue"]})])
    run_job("Jtimeout_provider", settings=settings, adapter=adapter, registry=ExpiringRegistry())
    with db_conn(settings.db_path) as conn:
        job = conn.execute("SELECT status,report_json FROM jobs WHERE id='Jtimeout_provider'").fetchone()
        records = conn.execute("SELECT count(*) FROM financial_records WHERE job_id='Jtimeout_provider'").fetchone()[0]
    assert job["status"] == "timed_out" and job["report_json"] is None
    assert records == 0 and len(adapter.calls) == 1


def test_full_research_data_calculation_report_and_independent_review_chain(api_client):
    settings, client, registry = api_client
    _job(settings, "Jchain", status="waiting")
    saved = {}

    def last_tool_payload(messages):
        return json.loads(next(message['content'] for message in reversed(messages) if message['role'] == 'tool'))

    def get_metrics(messages):
        entity = last_tool_payload(messages)["results"][0]["entity_id"]
        return tool_call_response("metrics", "get_financial_metrics", {
            "entity_id": entity, "metrics": ["revenue", "net_income"]})

    def calculate_margin(messages):
        payload = last_tool_payload(messages)
        assert payload["ok"] and len(payload["records"]) == 2
        saved.update({record["metric"]: record["data_id"] for record in payload["records"]})
        return tool_call_response("margin", "calculate", {"expression": "net_income / revenue * 100",
            "inputs": {metric: {"data_id": saved[metric]} for metric in ("revenue", "net_income")}})

    def report(messages):
        calculation = last_tool_payload(messages)
        assert calculation["ok"] and Decimal(calculation["result"]) == Decimal("20")
        saved["calc_id"] = calculation["calc_id"]
        return final_response({'schema_version': '2', 'claims': [
            {'claim_id': 'revenue', 'type': 'fact', 'text': '收入100美元', 'value': 100, 'unit': 'USD', 'data_id': saved['revenue']},
            {'claim_id': 'margin', 'type': 'calculation', 'text': '净利率20（数值按百分数表达）', 'value': 20,
             'unit': calculation['unit'], 'calc_id': saved['calc_id']}], 'summary_claim_ids': ['revenue', 'margin'],
            "summary": "Fixture Corp 收入100美元，净利率20（数值按百分数表达）。", "key_findings": [
            {"type": "fact", "text": "Fixture Corp 收入100美元", "result_value": 100,
             "result_unit": "USD", "data_citations": [{"data_id": saved["revenue"]}]},
            {"type": "calculation", "text": "净利率20（数值按百分数表达）", "calc_id": saved["calc_id"],
             "result_value": 20, "result_unit": calculation["unit"],
             "data_citations": [{"data_id": saved[metric]} for metric in ("revenue", "net_income")]}],
            "comparison": {"table": {"headers": ["指标", "Fixture Corp"], "rows": [
                ["收入", {"value": 100, "unit": "USD", "data_citations": [{"data_id": saved["revenue"]}]}],
                ["净利润", {"value": 20, "unit": "USD", "data_citations": [{"data_id": saved["net_income"]}]}]]}}})

    def independent_review(messages):
        assert [message["role"] for message in messages] == ["system", "user"]
        assert "OMIT_FROM_REVIEW" not in messages[1]["content"]
        payload = json.loads(messages[1]["content"])
        assert [finding["finding_index"] for finding in payload["findings"]][:2] == [1, 2]
        assert any(finding['where'] == 'summary' for finding in payload['findings'])
        assert any(finding['where'] == 'comparison.rows[1][2]' for finding in payload['findings'])
        assert saved["revenue"] in messages[1]["content"]
        assert saved["calc_id"] in messages[1]["content"]
        return final_response({"checks": [{'finding_index': finding['finding_index'], 'status': 'supports',
            'reason': '测试替身仅验证所有可见主张均已送入复核'} for finding in payload['findings']]})

    adapter = FakeAdapter([tool_call_response("resolve", "resolve_entities", {"query": "Fixture Corp"}),
        get_metrics, calculate_margin, report, independent_review])
    run_job("Jchain", settings=settings, adapter=adapter, registry=registry)
    detail = client.get("/api/jobs/Jchain").json()
    assert detail["job"]["status"] == "succeeded", detail["job"]["error"]
    assert detail["job"]["tool_steps"] == 3 and detail["job"]["model_calls"] == 5
    assert len(detail["financial_records"]) == 2 and detail["sources"] == []
    review = detail["report"].get("semantic_review") or detail["verification"].get("semantic_review")
    assert review["status"] == "completed" and len(review["checks"]) == len(review['semantic_claim_indices'])
    assert len(review['semantic_claim_indices']) + len(review['not_applicable_indices']) == review['total_visible_claims']
    assert not set(review['semantic_claim_indices']) & set(review['not_applicable_indices'])
    assert review['missing_indices'] == []
    assert review['review_scope'] == 'all_visible_claims'
    assert detail["verification"]["all_checks_passed"]
    assert adapter.calls[-1]["tools"] is False and all(call["deadline"] is not None for call in adapter.calls)
    metric_args = registry.calls[1][1]
    assert metric_args["period_start"] == "2024-01-01" and metric_args["period_end"] == "2024-12-31"
    assert metric_args["cutoff_date"] == "2025-03-01"
    exported = client.get("/api/jobs/Jchain/report.json").json()
    assert len(exported["financial_records"]) == 2
    markdown = client.get("/api/jobs/Jchain/report.md")
    assert markdown.status_code == 200 and saved["calc_id"] in markdown.text
    assert "独立模型证据复核" in markdown.text and "100" in markdown.text
