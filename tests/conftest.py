"""测试公共设施。

FakeAdapter 是【测试替身 TEST DOUBLE】，只用于 pytest 软件测试，
绝不用于生成真实研究结果，也不代表端到端验证通过。
"""
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="module")
def public_eval_corpus():
    from evals.corpus import load_manifest

    manifest = load_manifest(ROOT / 'evals/corpus/manifest.json', ROOT)
    if any(not (ROOT / doc['path']).is_file() for doc in manifest['documents']):
        pytest.skip('optional public PDFs missing; run scripts/prepare_eval_corpus.py --download')


@pytest.fixture
def env(tmp_path, monkeypatch):
    """独立的数据目录 + 无模型凭据的配置，并初始化数据库。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    for key in ("MODEL_API_KEY", "MODEL_API_BASE", "MODEL_NAME"):
        monkeypatch.delenv(key, raising=False)
    # 测试不得读取用户的 .env，也不得继承真实模型服务/计费配置。
    import app.config as config
    monkeypatch.setattr(config, "load_dotenv", None)
    monkeypatch.setenv("MODEL_PROVIDER", "openai_compatible")
    # Existing offline fixtures use the reproducible FTS5 baseline.
    monkeypatch.setenv("DOCUMENT_SEARCH_BACKEND", "fts5")
    monkeypatch.delenv("BGE_M3_MODEL_DIR", raising=False)
    for key in ("MODEL_PRICE_INPUT_PER_MILLION", "MODEL_PRICE_CACHED_INPUT_PER_MILLION",
                "MODEL_PRICE_OUTPUT_PER_MILLION", "MODEL_PRICE_CURRENCY", "MODEL_PRICE_NOTE",
                "SEC_USER_AGENT", "SEARCH_API_KEY", "SEARCH_PROVIDER", "OUTBOUND_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    from app.config import get_settings, reset_settings_cache
    from app.db import init_db

    reset_settings_cache()
    settings = get_settings()
    init_db(settings.db_path)
    return settings


@pytest.fixture
def sample_texts():
    return {
        "a.md": (
            "# 星澜科技 2024 年度业务概述\n\n"
            "【示例材料·虚构】星澜科技 2024 年营业收入 4.5 亿元，毛利率 68%，"
            "净利润 0.6 亿元，研发费用 1.1 亿元。\n\n"
            "2023 年营业收入 3.2 亿元，毛利率 64%。订阅收入占比 79%。\n\n"
            "公司员工 680 人，研发人员 260 人，客户续费率 92%。\n"
        ).encode("utf-8"),
        "b.md": (
            "# 云谷软件 2024 年经营情况简报\n\n"
            "【示例材料·虚构】云谷软件 2024 年营业收入 3.9 亿元，毛利率 58%，"
            "净利润 0.45 亿元，研发费用 0.8 亿元。\n\n"
            "2023 年营业收入 3.7 亿元。客户续费率 88%，付费客户约 400 家。\n"
        ).encode("utf-8"),
    }


@pytest.fixture
def seeded(env, sample_texts):
    """摄取两份示例材料，返回 (settings, [source_row_dict])。"""
    from app.db import db_conn
    from app.ingestion.ingest import ingest_upload

    ids = []
    for name, data in sample_texts.items():
        r = ingest_upload(env.db_path, name, data, max_bytes=env.upload_max_bytes)
        ids.append(r["source_id"])
    with db_conn(env.db_path) as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(ids))})", ids)]
    return env, rows


def build_pdf(text: str) -> bytes:
    """手工构造单页文本型 PDF（含正确 xref），供解析测试使用。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
         b" /Resources << /Font << /F1 5 0 R >> >> >>"),
        (b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
            + str(xref_pos).encode() + b"\n%%EOF\n")
    return bytes(out)


def build_empty_pdf() -> bytes:
    """无文本内容的单页 PDF（模拟扫描版/图片型）。"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 4\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n"
            + str(xref_pos).encode() + b"\n%%EOF\n")
    return bytes(out)
