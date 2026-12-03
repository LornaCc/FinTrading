"""SQLite 访问层：连接工厂、schema、启动时的中断标记。"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_result_payloads(
  result_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  tool_name TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_result_job ON tool_result_payloads(job_id);

CREATE TABLE IF NOT EXISTS sources(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,               -- upload | url
  name TEXT NOT NULL,
  url TEXT,
  publish_date TEXT,                -- YYYY-MM-DD；未知为 NULL，不猜测
  fetched_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  status TEXT NOT NULL,             -- processing | ready | failed
  error TEXT,
  size_bytes INTEGER,
  chunk_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  page INTEGER,                     -- PDF 页码；纯文本为 NULL
  para_start INTEGER NOT NULL,
  para_end INTEGER NOT NULL,
  char_start INTEGER NOT NULL,
  char_end INTEGER NOT NULL,
  text TEXT NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id, seq);

CREATE INDEX IF NOT EXISTS idx_chunks_source_page ON chunks(source_id, page);
CREATE TABLE IF NOT EXISTS chunk_embeddings(
  chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
  model_version TEXT NOT NULL,
  input_sha256 TEXT NOT NULL,
  vector BLOB NOT NULL,
  PRIMARY KEY(chunk_id, model_version)
);
CREATE TABLE IF NOT EXISTS embedding_builds(
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  model_version TEXT NOT NULL,
  attempt TEXT,
  status TEXT NOT NULL,
  error TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(source_id, model_version)
);
CREATE TRIGGER IF NOT EXISTS invalidate_chunk_embeddings
AFTER UPDATE OF text,metadata_json ON chunks
WHEN NEW.text <> OLD.text OR NEW.metadata_json <> OLD.metadata_json
BEGIN
  DELETE FROM chunk_embeddings WHERE chunk_id=NEW.id;
END;

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(tokens, chunk_id UNINDEXED);

CREATE TABLE IF NOT EXISTS calculations(
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  expression TEXT NOT NULL,
  inputs_json TEXT NOT NULL,
  result TEXT NOT NULL,
  unit TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calc_job ON calculations(job_id);

CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY,
  question TEXT NOT NULL,
  dimensions TEXT,
  cutoff_date TEXT,
  source_ids_json TEXT NOT NULL,
  status TEXT NOT NULL,             -- waiting|running|succeeded|failed|cancelled|timed_out|interrupted
  error TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  tool_steps INTEGER NOT NULL DEFAULT 0,
  model_name TEXT,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  prompt_cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
  prompt_cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
  model_calls INTEGER NOT NULL DEFAULT 0,
  estimated_cost REAL,
  cost_currency TEXT,
  price_snapshot_json TEXT,
  cost_note TEXT,
  report_json TEXT,
  verification_json TEXT,
  scope_note TEXT
);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  phase TEXT NOT NULL,              -- job | model | tool | report
  name TEXT,
  level TEXT NOT NULL DEFAULT 'info',
  message TEXT,
  detail_json TEXT,
  duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, id);

CREATE TABLE IF NOT EXISTS job_sources(
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  origin TEXT NOT NULL DEFAULT 'seed',
  provider TEXT NOT NULL DEFAULT 'user',
  url TEXT,
  publisher TEXT,
  publish_date TEXT,
  eligibility TEXT NOT NULL DEFAULT 'eligible',
  acquisition_id TEXT,
  added_at TEXT NOT NULL,
  PRIMARY KEY(job_id, source_id)
);
CREATE TABLE IF NOT EXISTS source_acquisitions(
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  provider TEXT NOT NULL,
  requested_url TEXT,
  final_url TEXT,
  publisher TEXT,
  publish_date TEXT,
  fetched_at TEXT NOT NULL,
  eligibility TEXT NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_acquisition_job ON source_acquisitions(job_id);
CREATE TABLE IF NOT EXISTS financial_records(
  data_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  entity_id TEXT NOT NULL,
  metric TEXT NOT NULL,
  value_json TEXT NOT NULL,
  unit TEXT,
  currency TEXT,
  period_start TEXT,
  period_end TEXT,
  publish_date TEXT,
  provider TEXT,
  source_url TEXT,
  accession TEXT,
  record_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_financial_job ON financial_records(job_id);

CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '新对话',
  source_ids_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_state(
  key TEXT PRIMARY KEY CHECK(key = 'primary'),
  conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('user','assistant')),
  content TEXT NOT NULL DEFAULT '',
  job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  client_request_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversation_messages ON conversation_messages(conversation_id,id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_assistant_turn_job ON conversation_messages(job_id) WHERE role='assistant';
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_conn(db_path):
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path) -> None:
    with db_conn(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        # 向已有第一版数据库追加字段，保留现有材料与任务。
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
        additions = {
            "prompt_cache_hit_tokens": "INTEGER NOT NULL DEFAULT 0",
            "prompt_cache_miss_tokens": "INTEGER NOT NULL DEFAULT 0",
            "model_calls": "INTEGER NOT NULL DEFAULT 0",
            "estimated_cost": "REAL",
            "cost_currency": "TEXT",
            "price_snapshot_json": "TEXT",
            "cost_note": "TEXT",
            "mode": "TEXT NOT NULL DEFAULT 'materials'",
            "subjects_json": "TEXT NOT NULL DEFAULT '[]'",
            "period_start": "TEXT",
            "period_end": "TEXT",
            "source_limit": "INTEGER NOT NULL DEFAULT 30",
            "provider_requests": "INTEGER NOT NULL DEFAULT 0",
            "search_credits": "REAL NOT NULL DEFAULT 0",
        }
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        calc_columns = {row['name'] for row in conn.execute('PRAGMA table_info(calculations)')}
        if 'input_evidence_json' not in calc_columns:
            conn.execute("ALTER TABLE calculations ADD COLUMN input_evidence_json TEXT NOT NULL DEFAULT '{}'")
        for name, definition in {'numeric_version': "TEXT NOT NULL DEFAULT 'legacy-float-v1'",
                                 'result_metadata_json': "TEXT NOT NULL DEFAULT '{}'"}.items():
            if name not in calc_columns:
                conn.execute(f'ALTER TABLE calculations ADD COLUMN {name} {definition}')
        chunk_columns = {row['name'] for row in conn.execute('PRAGMA table_info(chunks)')}
        if 'metadata_json' not in chunk_columns:
            conn.execute("ALTER TABLE chunks ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'")
        from .financial_facts import init_financial_facts
        from .investor_profile import init_investor_profile_schema
        from .conversation_memory import init_conversation_memory_schema
        init_financial_facts(conn)
        init_investor_profile_schema(conn)
        init_conversation_memory_schema(conn)
        from .portfolio_store import init_portfolio_schema
        init_portfolio_schema(conn)
        message_columns = {row['name'] for row in conn.execute('PRAGMA table_info(conversation_messages)')}
        if 'client_request_id' not in message_columns:
            conn.execute('ALTER TABLE conversation_messages ADD COLUMN client_request_id TEXT')
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_conversation_request"
                     " ON conversation_messages(conversation_id,client_request_id) WHERE role='user'")
        import json
        legacy_jobs = (conn.execute('SELECT id, source_ids_json, cutoff_date FROM jobs').fetchall()
                       if {'source_ids_json', 'cutoff_date'}.issubset(columns) else [])
        for job in legacy_jobs:
            for source_id in json.loads(job['source_ids_json']):
                source = conn.execute('SELECT * FROM sources WHERE id=?', (source_id,)).fetchone()
                if source:
                    excluded = bool(job['cutoff_date'] and source['publish_date']
                                    and source['publish_date'] > job['cutoff_date'])
                    conn.execute(
                        "INSERT OR IGNORE INTO job_sources(job_id,source_id,url,publish_date,eligibility,added_at)"
                        " VALUES (?,?,?,?,?,?)", (job['id'], source_id, source['url'], source['publish_date'],
                                                  'excluded' if excluded else 'eligible', utcnow_iso()))


def mark_interrupted_jobs(db_path) -> int:
    """服务重启后，把遗留的 running 任务明确标记为 interrupted（第一版不续跑）。"""
    with db_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE jobs SET status='interrupted', error='服务重启，任务被中断（第一版不支持断点续跑）',"
            " finished_at=? WHERE status='running'",
            (utcnow_iso(),),
        )
        return cur.rowcount


def add_event(conn, job_id: str, phase: str, name: str | None, message: str,
              level: str = "info", detail: dict | None = None,
              duration_ms: int | None = None) -> None:
    import json

    conn.execute(
        "INSERT INTO events(job_id, ts, phase, name, level, message, detail_json, duration_ms)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (job_id, utcnow_iso(), phase, name, level, message,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None,
         duration_ms),
    )
