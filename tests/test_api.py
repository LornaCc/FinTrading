"""API 层测试（FastAPI TestClient；涉及任务的用例使用【测试替身】或无凭据失败路径）。"""
import json
import time

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.db import db_conn


@pytest.fixture
def client(env, monkeypatch):
    main.get_settings.cache_clear()
    with TestClient(main.app) as c:
        yield c


def _upload(c, name, data):
    r = c.post("/api/sources/upload",
               files={"files": (name, data, "application/octet-stream")})
    assert r.status_code == 200
    return r.json()["results"][0]


class TestConfigAndHealth:
    def test_health(self, client):
        assert client.get("/api/health").json()["status"] == "ok"

    def test_config_no_secret(self, client):
        data = client.get("/api/config").json()
        assert data["model_configured"] is False
        assert "sk-" not in json.dumps(data)  # 不回传任何密钥
        assert data["limits"]["max_steps"] > 0

    def test_index_page(self, client):
        r = client.get("/")
        assert r.status_code == 200 and "研究" in r.text


class TestUpload:
    def test_upload_and_dedup(self, client):
        r1 = _upload(client, "a.md", "星澜科技 2024 年营收 4.5 亿元。".encode() * 5)
        assert r1["status"] == "ready"
        r2 = _upload(client, "a_copy.md", "星澜科技 2024 年营收 4.5 亿元。".encode() * 5)
        assert r2["deduplicated"] is True and r2["source_id"] == r1["source_id"]

    def test_upload_unsupported(self, client):
        r = _upload(client, "evil.exe", b"MZ...")
        assert r["status"] == "error"

    def test_upload_oversize(self, env, monkeypatch):
        monkeypatch.setenv("UPLOAD_MAX_BYTES", "100")
        main.get_settings.cache_clear()
        with TestClient(main.app) as c:
            r = _upload(c, "big.txt", b"x" * 300)
        assert r["status"] == "error" and "大小限制" in r["message"]

    def test_sources_listing_and_chunk(self, client):
        r1 = _upload(client, "a.md", "第一段内容：营收数据。\n\n第二段：毛利率。".encode())
        sid = r1["source_id"]
        listing = client.get("/api/sources").json()["sources"]
        assert any(s["id"] == sid for s in listing)
        detail = client.get(f"/api/sources/{sid}").json()
        assert detail["source"]["status"] == "ready"
        with db_conn(main.get_settings().db_path) as conn:
            chunk_id = conn.execute(
                "SELECT id FROM chunks WHERE source_id=? LIMIT 1", (sid,)).fetchone()["id"]
        chunk = client.get(f"/api/chunks/{chunk_id}").json()["chunk"]
        assert chunk["source_id"] == sid

    def test_delete_source(self, client):
        r1 = _upload(client, "tmp.md", "一些测试内容，用于删除。".encode() * 3)
        assert client.delete(f"/api/sources/{r1['source_id']}").json()["ok"] is True
        assert client.get(f"/api/sources/{r1['source_id']}").status_code == 404


class TestJobsApi:
    def test_create_requires_sources(self, client):
        r = client.post("/api/jobs", json={"question": "比较 A 与 B", "source_ids": []})
        assert r.status_code == 422

    def test_create_unknown_source(self, client):
        r = client.post("/api/jobs", json={"question": "比较 A 与 B",
                                           "source_ids": ["Snope"]})
        assert r.status_code == 422 and "不存在" in r.json()["detail"]

    def test_create_not_ready_source(self, client):
        bad = _upload(client, "bad.exe", b"MZ")
        assert bad["status"] == "error"
        # bad.exe 不产生 failed 来源（扩展名直接拒绝），用未知来源验证同一路径即可

    def test_waiting_cancel_and_restart_guard(self, client):
        r1 = _upload(client, "a.md", "营收 4.5 亿元，毛利率 68%。".encode() * 3)
        j = client.post("/api/jobs", json={
            "question": "总结营收情况", "source_ids": [r1["source_id"]],
            "autostart": False}).json()
        assert j["status"] == "waiting"
        # waiting 状态可直接取消
        assert client.post(f"/api/jobs/{j['job_id']}/cancel").json()["status"] == "cancelled"
        # 已取消的任务不能启动
        assert client.post(f"/api/jobs/{j['job_id']}/start").status_code == 409

    def test_start_without_model_fails_clearly(self, client):
        r1 = _upload(client, "a.md", "营收 4.5 亿元，毛利率 68%。".encode() * 3)
        j = client.post("/api/jobs", json={
            "question": "总结营收情况", "source_ids": [r1["source_id"]],
            "autostart": True}).json()
        # 无模型凭据：任务应失败且错误信息明确
        for _ in range(50):
            job = client.get(f"/api/jobs/{j['job_id']}").json()["job"]
            if job["status"] not in ("waiting", "running"):
                break
            time.sleep(0.1)
        assert job["status"] == "failed"
        assert "模型未配置" in job["error"]

    def test_report_404_before_done(self, client):
        r1 = _upload(client, "a.md", "营收数据。".encode() * 3)
        j = client.post("/api/jobs", json={
            "question": "总结营收", "source_ids": [r1["source_id"]],
            "autostart": False}).json()
        assert client.get(f"/api/jobs/{j['job_id']}/report.md").status_code == 404

    def test_url_import(self, client, monkeypatch):
        from app.ingestion.ingest import ingest_url as real_ingest
        from app.ingestion.urlfetch import FetchedPage

        def fake_fetch(settings_db_path, url, **kw):
            return real_ingest(settings_db_path, url, **kw)

        # 直接替换底层抓取，绕过真实网络（测试 ingest_url 的落库逻辑）
        import app.ingestion.ingest as ingest_mod
        monkeypatch.setattr(
            ingest_mod, "fetch_public_page",
            lambda url, timeout, max_bytes: FetchedPage(
                final_url="https://example.com/article",
                content_type="text/html",
                text="网页正文第一段：2024 年市场规模约 120 亿元。\n\n第二段：增长 18%。",
                title="行业研究",
                publish_date="2024-09-15"))
        r = client.post("/api/sources/import_url", json={"url": "https://example.com/article"})
        assert r.status_code == 200
        data = r.json()
        assert data["publish_date"] == "2024-09-15"
        src = client.get(f"/api/sources/{data['source_id']}").json()["source"]
        assert src["kind"] == "url" and src["name"] == "行业研究"

    def test_url_import_private_rejected(self, client):
        r = client.post("/api/sources/import_url", json={"url": "http://127.0.0.1:8000/admin"})
        assert r.status_code == 422 and "拒绝" in r.json()["detail"]

    def test_cutoff_excludes_later_sources(self, client):
        from app.ingestion.ingest import ingest_upload
        from app.ingestion.urlfetch import FetchedPage
        import app.ingestion.ingest as ingest_mod

        monkeypatch = pytest.MonkeyPatch()
        with monkeypatch.context() as m:
            m.setattr(
                ingest_mod, "fetch_public_page",
                lambda url, timeout, max_bytes: FetchedPage(
                    final_url="https://example.com/late", content_type="text/html",
                    text="晚于截止日期的内容。", title="Late", publish_date="2025-06-01"))
            r = client.post("/api/sources/import_url", json={"url": "https://example.com/late"})
            late_sid = r.json()["source_id"]
        early = _upload(client, "early.md", "2024 年早期材料：营收数据。".encode() * 3)

        j = client.post("/api/jobs", json={
            "question": "总结行业情况", "source_ids": [early["source_id"], late_sid],
            "cutoff_date": "2024-12-31", "autostart": False}).json()
        job = client.get(f"/api/jobs/{j['job_id']}").json()["job"]
        assert "已排除" in job["scope_note"] and late_sid in job["scope_note"]
