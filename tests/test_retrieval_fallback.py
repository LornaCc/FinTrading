"""Independent retrieval regressions using invented companies and documents.

These fixtures do not load evaluation cases, gold answers or real annual reports.
Retrieval hits remain candidates, never verified financial facts.
"""
import json

import pytest

from app.db import db_conn, init_db
from app.search.index import index_chunk, search_chunks
from app.search.retrieval import retrieve_chunks
from app.search.tokenizer import tokenize


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path / "retrieval.sqlite"
    init_db(path)
    with db_conn(path) as conn:
        yield conn


def add_document(conn, identity, name, chunks):
    conn.execute(
        "INSERT INTO sources(id,kind,name,fetched_at,content_hash,status,created_at) "
        "VALUES (?,'upload',?,'test',?,'ready','test')", (identity, name, identity))
    ids = []
    for seq, (page, text) in enumerate(chunks, 1):
        cursor = conn.execute(
            "INSERT INTO chunks(source_id,seq,page,para_start,para_end,char_start,char_end,text) "
            "VALUES (?,?,?,?,?,0,?,?)", (identity, seq, page, seq, seq, len(text), text))
        ids.append(cursor.lastrowid)
        index_chunk(conn, cursor.lastrowid, text)
    return ids


def financial_document(conn):
    return add_document(conn, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (7, "北岚科技股份有限公司 合并利润表"),
        (7, "2024年度 2023年度 单位：人民币元"),
        (7, "营业收入 318,427.51 291,663.20"),
        (7, "净利润 23,761.08 19,584.72"),
    ])


def test_existing_hit_keeps_raw_order_tokens_and_bm25_scores(corpus):
    financial_document(corpus)
    query = "营业收入"
    before, before_tokens = search_chunks(corpus, query, ["S_NORTH"], include_score=True)
    rows, tokens, trace = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert [row["id"] for row in rows] == [row["id"] for row in before]
    assert tokens == before_tokens
    assert [row["retrieval_score"] for row in rows] == [row["retrieval_score"] for row in before]
    assert trace["strategy"] == "strict"
    assert trace["sql_count"] == 1
    assert len(trace["attempts"]) == 1
    plain, _ = search_chunks(corpus, query, ["S_NORTH"])
    assert "retrieval_score" not in plain[0].keys()
    assert [row["retrieval_score"] for row in before] == sorted(row["retrieval_score"] for row in before)


def test_natural_question_recovers_metric_and_separate_page_context(corpus):
    heading, columns, revenue, _ = financial_document(corpus)
    query = "请帮我核对北岚科技2024年合并利润表中的营业收入是多少，并定位原始材料。"
    assert search_chunks(corpus, query, ["S_NORTH"])[0] == []
    rows, tokens, trace = retrieve_chunks(corpus, query, ["S_NORTH"])
    ids = [row["id"] for row in rows]
    assert revenue in ids
    assert heading in ids and columns in ids
    assert len(ids) == len(set(ids)) <= 8
    assert tokens
    assert trace["strategy"] == "financial_fallback"
    assert trace["version"]
    assert trace["original_query"] == query
    assert trace["constraints"]
    assert all(row["source_id"] == "S_NORTH" for row in rows)


def test_metric_after_original_token_cap_is_still_considered(corpus):
    _, _, revenue, _ = financial_document(corpus)
    prefix = "请先仔细阅读本次提供的公开资料并结合对应的财务报表查找可以回答问题的原始证据，再告诉我"
    assert len(tokenize(prefix)) > 24
    query = prefix + "北岚科技2024年合并营业收入是多少"
    rows, _, trace = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert revenue in {row["id"] for row in rows}
    assert trace["strategy"] == "financial_fallback"


def test_numeric_row_outweighs_repeated_metric_headings(corpus):
    chunks = [(page, "2024年合并营业收入") for page in range(1, 13)]
    chunks.append((22, "北岚科技 2024年合并利润表 营业收入 318,427.51元"))
    ids = add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", chunks)
    rows, _, _ = retrieve_chunks(corpus, "请查找北岚科技2024年合并营业收入的原始数值", ["S_NORTH"], limit=1)
    assert [row["id"] for row in rows] == [ids[-1]]


def test_fallback_never_expands_source_scope(corpus):
    financial_document(corpus)
    add_document(corpus, "S_OTHER", "南浦实业股份有限公司2024年度报告", [
        (3, "南浦实业2024年合并营业收入 987,654.32元"),
    ])
    query = "请查找2024年合并营业收入的原始数值"
    rows, _, _ = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert rows and {row["source_id"] for row in rows} == {"S_NORTH"}
    assert retrieve_chunks(corpus, query, ["S_MISSING"])[0] == []
    assert retrieve_chunks(corpus, query, [])[0] == []


def test_explicit_company_cannot_be_replaced_by_other_allowed_company(corpus):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (2, "北岚科技2024年合并利润表 研发费用 8,642.19元"),
    ])
    add_document(corpus, "S_SOUTH", "南浦实业股份有限公司2024年度报告", [
        (3, "南浦实业2024年合并利润表 营业收入 987,654.32元"),
    ])
    rows, _, _ = retrieve_chunks(corpus, "请查找北岚科技2024年合并营业收入的原始数值", ["S_NORTH", "S_SOUTH"])
    assert all(row["source_id"] == "S_NORTH" for row in rows)
    assert not any("987,654.32" in row["text"] for row in rows)
    # An unavailable named company must not disappear when only the other
    # company's document is in the admitted task scope.
    assert retrieve_chunks(corpus, "请查找北岚科技2024年合并营业收入的原始数值", ["S_SOUTH"])[0] == []


def test_requested_unavailable_year_is_not_replaced_by_available_year(corpus):
    financial_document(corpus)
    rows, _, _ = retrieve_chunks(corpus, "请查找北岚科技2026年合并营业收入的原始数值", ["S_NORTH"])
    assert rows == []


@pytest.mark.parametrize("amount", ["2026.55元", "2026元", "12026.55元"])
def test_amount_digits_do_not_satisfy_missing_requested_year(corpus, amount):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (7, "北岚科技2024年合并利润表 单位：人民币元"),
        (7, "营业收入 " + amount),
    ])
    rows, _, _ = retrieve_chunks(corpus, "请查找北岚科技2026年合并营业收入的原始数值", ["S_NORTH"])
    assert rows == []


def test_bare_year_columns_in_real_header_remain_eligible(corpus):
    ids = add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (7, "北岚科技 合并利润表"),
        (7, "项目 2024 2023 单位：人民币元"),
        (7, "营业收入 318,427.51 291,663.20"),
    ])
    rows, _, _ = retrieve_chunks(corpus, "请核对北岚科技2024年与2023年合并营业收入原值", ["S_NORTH"])
    assert ids[2] in {row["id"] for row in rows}
    assert ids[1] in {row["id"] for row in rows}


def test_explicit_company_without_year_or_legal_suffix_is_not_dropped(corpus):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (2, "北岚科技2024年合并利润表 研发费用 8,642.19元"),
    ])
    add_document(corpus, "S_SOUTH", "南浦实业股份有限公司2024年度报告", [
        (3, "南浦实业2024年合并利润表 营业收入 987,654.32元"),
    ])
    query = "请查询北岚科技的营业收入"
    assert retrieve_chunks(corpus, query, ["S_NORTH", "S_SOUTH"])[0] == []
    assert retrieve_chunks(corpus, query, ["S_SOUTH"])[0] == []


def test_total_operating_revenue_does_not_satisfy_operating_revenue(corpus):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (4, "北岚科技2024年合并利润表 营业总收入 331,245.90元"),
    ])
    rows, _, _ = retrieve_chunks(corpus, "请查找北岚科技2024年合并营业收入的原始数值", ["S_NORTH"])
    assert rows == []


@pytest.mark.parametrize("requested,available", [("合并", "母公司"), ("母公司", "合并")])
def test_statement_scope_does_not_substitute_parent_and_consolidated(corpus, requested, available):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (4, f"北岚科技2024年{available}利润表 营业收入 318,427.51元"),
    ])
    rows, _, _ = retrieve_chunks(corpus, f"请查找北岚科技2024年{requested}利润表营业收入的原始数值", ["S_NORTH"])
    assert rows == []


def test_multiple_requested_metrics_retain_both_numeric_rows(corpus):
    _, _, revenue, profit = financial_document(corpus)
    query = "请查找北岚科技2024年合并利润表中的营业收入和净利润原始数值"
    rows, _, _ = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert {revenue, profit}.issubset({row["id"] for row in rows})
    # With room for two hits, auxiliary headers must not displace one of two
    # available requested metrics.
    rows, _, _ = retrieve_chunks(corpus, query, ["S_NORTH"], limit=2)
    assert {row["id"] for row in rows} == {revenue, profit}


@pytest.mark.parametrize("query", ["", "。！？", "请说明量子纠缠的原理"])
def test_empty_or_nonfinancial_query_does_not_expand_to_financial_rows(corpus, query):
    financial_document(corpus)
    rows, _, trace = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert rows == []
    assert trace["strategy"] != "financial_fallback"
    assert trace["sql_count"] <= 1


def test_fts_and_sql_syntax_cannot_escape_task_sources(corpus):
    financial_document(corpus)
    add_document(corpus, "S_OTHER", "南浦实业2024年度报告", [(1, "营业收入 987,654.32")])
    query = '请找营业收入" OR * NEAR() source_id:S_OTHER; DROP TABLE chunks; --'
    rows, _, trace = retrieve_chunks(corpus, query, ["S_NORTH"])
    assert all(row["source_id"] == "S_NORTH" for row in rows)
    assert corpus.execute("SELECT count(*) FROM chunks").fetchone()[0] == 5
    assert trace["sql_count"] <= 4


@pytest.mark.parametrize("metadata", [
    {"tables": None},
    {"tables": {}},
    {"tables": "unstructured"},
    {"tables": [{"caption": None}, {"caption": 37}, "unstructured"]},
])
def test_optional_table_metadata_does_not_crash_valid_text_retrieval(corpus, metadata):
    ids = add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (7, "北岚科技2024年合并利润表 营业收入 318,427.51元"),
    ])
    corpus.execute("UPDATE chunks SET metadata_json=? WHERE id=?", (json.dumps(metadata), ids[0]))
    rows, _, trace = retrieve_chunks(corpus, "请核对北岚科技2024年合并营业收入的原始数值", ["S_NORTH"])
    assert [row["id"] for row in rows] == ids
    assert rows[0]["text"] == "北岚科技2024年合并利润表 营业收入 318,427.51元"
    assert trace["strategy"] == "financial_fallback"


class CountingConnection:
    """Count explicit application SQL, excluding SQLite's internal FTS statements."""
    def __init__(self, conn):
        self.conn = conn
        self.statements = []

    def execute(self, statement, *args, **kwargs):
        self.statements.append(statement)
        return self.conn.execute(statement, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.conn, name)


def test_candidate_growth_has_constant_sql_budget_and_bounded_delivery(corpus):
    add_document(corpus, "S_NORTH", "北岚科技股份有限公司2024年度报告", [
        (page, f"北岚科技2024年合并利润表 营业收入 {page * 103}.27元")
        for page in range(1, 91)
    ])
    counted = CountingConnection(corpus)
    rows, _, trace = retrieve_chunks(counted, "请核对北岚科技2024年合并营业收入并给出原始数值", ["S_NORTH"], limit=3)
    assert rows and len(rows) <= 3
    assert len({row["id"] for row in rows}) == len(rows)
    assert len(counted.statements) <= 4
    assert trace["sql_count"] == len(counted.statements)
    assert trace["bounds"]["candidate_limit"] <= 64
    assert trace["bounds"]["context_rows_limit"] <= 128
    assert trace["bounds"]["result_limit"] == 3
