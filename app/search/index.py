"""FTS5 索引与检索：面向当前任务的材料集合过滤。"""
from .tokenizer import tokenize


def index_chunk(conn, chunk_id: int, text: str) -> None:
    tokens = " ".join(tokenize(text))
    if tokens:
        conn.execute("INSERT INTO chunks_fts(tokens, chunk_id) VALUES (?,?)",
                     (tokens, chunk_id))


def search_chunks(conn, query: str, source_ids: list[str], limit: int = 8, *, include_score=False):
    """在给定来源范围内做关键词检索，按 bm25 排序返回 chunks 行。"""
    from .tokenizer import build_match_query

    match = build_match_query(query)
    if match is None or not source_ids:
        return [], []
    placeholders = ",".join("?" * len(source_ids))
    rows = conn.execute(
        f"""SELECT c.* {', f.rank AS retrieval_score' if include_score else ''} FROM chunks_fts f
            JOIN chunks c ON c.id = f.chunk_id
            WHERE chunks_fts MATCH ? AND c.source_id IN ({placeholders})
            ORDER BY rank LIMIT ?""",
        (match, *source_ids, limit),
    ).fetchall()
    return rows, tokenize(query)


def make_snippet(text: str, query_tokens: list[str], width: int = 140) -> str:
    """围绕首个命中的 query token 截取窗口片段。"""
    if not text:
        return ""
    lowered = text
    positions = []
    for tok in query_tokens:
        idx = lowered.find(tok)
        if idx >= 0:
            positions.append(idx)
    if not positions:
        start = 0
    else:
        pos = min(positions)
        start = max(0, pos - width // 2)
    end = min(len(text), start + width)
    snippet = text[start:end].replace("\n", " ")
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{snippet}{suffix}"
