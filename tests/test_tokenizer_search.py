"""中文分词（bigram）与 FTS 检索测试。"""
import pytest

from app.db import db_conn, init_db
from app.search.index import index_chunk, make_snippet, search_chunks
from app.search.tokenizer import build_match_query, tokenize


class TestTokenizer:
    def test_cjk_bigrams(self):
        assert tokenize("云计算") == ["云计", "计算"]
        assert tokenize("云") == ["云"]

    def test_latin_kept_whole(self):
        assert tokenize("SaaS Revenue 2024") == ["saas", "revenue", "2024"]

    def test_mixed(self):
        tokens = tokenize("星澜科技2024年营收4.5亿元")
        assert "星澜" in tokens and "澜科" in tokens
        assert "2024" in tokens and "4" in tokens and "5" in tokens

    def test_match_query_and_injection_safety(self):
        q = build_match_query("毛利率 OR *")
        assert '"' in q  # token 被引号包裹，不会成为 FTS 语法注入

    def test_empty_query(self):
        assert build_match_query("。！？") is None


class TestSearch:
    @pytest.fixture(autouse=True)
    def setup_db(self, tmp_path):
        self.db_path = tmp_path / "t.db"
        init_db(self.db_path)
        with db_conn(self.db_path) as conn:
            conn.execute(
                "INSERT INTO sources(id, kind, name, fetched_at, content_hash,"
                " status, created_at) VALUES ('S1','upload','甲','t','h','ready','t')")
            for i, text in enumerate([
                "2024年营业收入4.5亿元，毛利率68%，净利润0.6亿元。",
                "公司主要产品为企业数据协作SaaS软件，客户续费率92%。",
                "Revenue grew to 4.5 billion with gross margin 68%.",
            ], 1):
                cur = conn.execute(
                    "INSERT INTO chunks(source_id, seq, para_start, para_end,"
                    " char_start, char_end, text) VALUES ('S1',?,?,?,0,10,?)",
                    (i, i, i, text))
                index_chunk(conn, cur.lastrowid, text)

    def _search(self, query, source_ids=("S1",), limit=5):
        with db_conn(self.db_path) as conn:
            rows, tokens = search_chunks(conn, query, list(source_ids), limit)
        return [r["text"] for r in rows], tokens

    def test_chinese_query_hit(self):
        rows, _ = self._search("毛利率")
        assert any("毛利率" in r for r in rows)

    def test_multi_term_and(self):
        rows, _ = self._search("毛利率 净利润")
        assert len(rows) == 1 and "净利润" in rows[0]

    def test_latin_prefix(self):
        rows, _ = self._search("revenue")
        assert any("Revenue" in r for r in rows)

    def test_no_hit(self):
        rows, _ = self._search("量子计算机")
        assert rows == []

    def test_source_scope_filter(self):
        rows, _ = self._search("毛利率", source_ids=("S999",))
        assert rows == []

    def test_snippet(self):
        text = "开头。" * 40 + "关键数据：营业收入4.5亿元。" + "结尾。" * 40
        s = make_snippet(text, ["营业收入"])
        assert "营业收入" in s and "…" in s and len(s) < 200
