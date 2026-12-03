"""Source-bound names/scopes and month-period metadata; no model or network."""
import copy
import json
import sqlite3

import pytest

from app.agent.numeric_chain import (_check_temporal_dimensions, _entity_labels,
                                     _entity_prefix, _tokens, source_bound_aliases)


COMPANY = '贵州茅台酒股份有限公司'


@pytest.fixture
def source_record():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE sources(id TEXT PRIMARY KEY,name TEXT)')
    conn.execute('CREATE TABLE chunks(id INTEGER PRIMARY KEY,source_id TEXT,page INTEGER,text TEXT,metadata_json TEXT)')
    conn.execute('INSERT INTO sources VALUES (?,?)', ('S1', COMPANY+'2024年度报告'))
    conn.execute('INSERT INTO sources VALUES (?,?)', ('S2', '其他来源'))
    table = {'table_id': 'T3', 'page': 3, 'caption': '合并利润表 2024年1—12月',
        'headers': [{'cell_id': 'h2024', 'page': 3, 'text': '2024年度'}],
        'cells': [{'cell_id': 'T3-R3-C3', 'header_ids': ['h2024']}]}
    conn.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
        (10, 'S1', 3, '营业收入100元。', json.dumps({'tables': [table]})))
    conn.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
        (11, 'S1', 4, f'公司的中文名称 {COMPANY}\n公司的中文简称 贵州茅台', '{}'))
    record = {'entity': COMPANY, 'source_id': 'S1', 'chunk_id': 10, 'metric': '营业收入',
        'value_text': '100', 'unit': '元', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
        'provenance_json': json.dumps({'cell': {'table_id': 'T3', 'cell_id': 'T3-R3-C3'},
            'payload': {'citation': {'source_id': 'S1', 'chunk_id': 10, 'excerpt': '营业收入100元。'}}})}
    yield conn, record, table
    conn.close()


def test_alias_is_attached_only_with_same_source_explicit_full_name_and_short_name(source_record):
    conn, record, _ = source_record
    original = copy.deepcopy(record)
    enriched = source_bound_aliases(conn, record)
    assert _entity_labels(enriched) == {COMPANY, '贵州茅台'}
    assert record == original
    assert enriched['source_bound_aliases'] == [{'alias': '贵州茅台', 'entity': COMPANY,
        'source_id': 'S1', 'chunk_id': 11, 'page': 4}]


@pytest.mark.parametrize('bad', ['foreign_source', 'no_full_name', 'unlabelled_alias', 'different_full_name', 'ambiguous_owner'])
def test_alias_cannot_be_borrowed_or_guessed_from_a_name_substring(source_record, bad):
    conn, record, _ = source_record
    if bad == 'foreign_source':
        conn.execute("UPDATE chunks SET source_id='S2' WHERE id=11")
    elif bad == 'no_full_name':
        conn.execute("UPDATE chunks SET text='公司简称：贵州茅台' WHERE id=11")
    elif bad == 'unlabelled_alias':
        conn.execute('UPDATE chunks SET text=? WHERE id=11', (COMPANY+' 与 贵州茅台',))
    elif bad == 'different_full_name':
        conn.execute("UPDATE chunks SET text='公司的中文名称 五粮液股份有限公司\n公司的中文简称 贵州茅台' WHERE id=11")
    else:
        conn.execute('INSERT INTO chunks VALUES (?,?,?,?,?)',
            (12, 'S1', 5, '公司的中文名称 五粮液股份有限公司\n公司的中文简称 贵州茅台', '{}'))
    assert _entity_labels(source_bound_aliases(conn, record)) == {COMPANY}


@pytest.mark.parametrize('wording', [
    COMPANY+'2024年度报告\n公司代码：600519 公司简称：贵州茅台',
    COMPANY+'（以下简称贵州茅台公司）财务报表',
])
def test_first_page_issuer_heading_and_explicit_immediate_alias_are_supported(source_record, wording):
    conn, record, _ = source_record
    conn.execute('UPDATE chunks SET text=? WHERE id=11', (wording,))
    expected = '贵州茅台公司' if '以下简称' in wording else '贵州茅台'
    assert expected in _entity_labels(source_bound_aliases(conn, record))


def test_foreign_alias_evidence_and_plain_model_alias_lists_are_ignored():
    record = {'entity': COMPANY, 'source_id': 'S1', 'source_bound_aliases': [
        '五粮液', {'alias': '五粮液', 'entity': COMPANY, 'source_id': 'S2', 'chunk_id': 1}]}
    assert _entity_labels(record) == {COMPANY}


def test_scope_comes_from_selected_original_table_not_whole_document(source_record):
    conn, record, table = source_record
    conn.execute('INSERT INTO chunks VALUES (?,?,?,?,?)', (12, 'S1', 9,
        '母公司利润表。', json.dumps({'tables': [{'table_id': 'foreign', 'caption': '母公司利润表'}]})))
    enriched = source_bound_aliases(conn, record)
    assert enriched['source_bound_scope'] == 'consolidated'
    assert enriched['source_bound_scope_evidence']['table_id'] == 'T3'
    assert not _check_temporal_dimensions('2024年度合并营业收入100元。', [enriched])
    assert _check_temporal_dimensions('2024年度母公司营业收入100元。', [enriched])


def test_parent_scope_is_accepted_only_when_original_selected_table_is_parent(source_record):
    conn, record, table = source_record
    table['caption'] = '母公司利润表 2024年1—12月'
    conn.execute('UPDATE chunks SET metadata_json=? WHERE id=10', (json.dumps({'tables': [table]}),))
    enriched = source_bound_aliases(conn, record)
    assert enriched['source_bound_scope'] == 'parent'
    assert not _check_temporal_dimensions('2024年度母公司营业收入100元。', [enriched])
    assert _check_temporal_dimensions('2024年度合并营业收入100元。', [enriched])


@pytest.mark.parametrize('kind', ['unknown', 'conflict', 'mixed_caption', 'foreign_table_page'])
def test_unknown_or_conflicting_source_scope_stays_unverified(source_record, kind):
    conn, record, table = source_record
    if kind == 'unknown':
        table['caption'] = '利润表'
    elif kind == 'conflict':
        table['headers'][0]['text'] = '母公司2024年度'
    elif kind == 'mixed_caption':
        table['caption'] = '合并及母公司利润表'
    else:
        table['page'] = 99
    conn.execute('UPDATE chunks SET metadata_json=? WHERE id=10', (json.dumps({'tables': [table]}),))
    enriched = source_bound_aliases(conn, record)
    assert enriched['source_bound_scope'] is None
    assert _check_temporal_dimensions('合并营业收入100元。', [enriched])


def test_attributable_profit_parent_word_is_not_a_parent_report_scope(source_record):
    conn, record, _ = source_record
    enriched = source_bound_aliases(conn, record)
    assert not _check_temporal_dimensions('2024年度归属于母公司所有者的净利润100元。', [enriched])


@pytest.mark.parametrize('text', ['合并营业收入', '2024年度合并营业收入100元。',
                                  '两年度合并营业收入差额20元。', '2024年度', '2023年度',
                                  '2024年1—12月合并营业收入100元。'])
def test_scopes_period_labels_and_month_ranges_are_not_issuer_aliases(text):
    assert _entity_prefix(text) == ''


@pytest.mark.parametrize('name', ['五粮液', '合并科技股份有限公司', '母公司科技股份有限公司'])
def test_actual_issuer_names_are_not_removed_by_scope_word_handling(name):
    assert _entity_prefix(name+'2024年度营业收入100元。') == name


@pytest.mark.parametrize('text', ['2024年1—12月', '2024 年 1 月—12 月', '1-12月', '2024年1至12月'])
def test_valid_complete_month_ranges_are_metadata_not_financial_amounts(text, source_record):
    conn, record, _ = source_record
    assert list(_tokens(text)) == []
    assert not _check_temporal_dimensions(text, [source_bound_aliases(conn, record)])


@pytest.mark.parametrize('text', ['2024年2—12月', '2023年1—12月', '2024年1—6月',
                                  '2024年13—14月', '2024年12—1月'])
def test_wrong_or_invalid_month_ranges_cannot_restate_an_annual_fact(text, source_record):
    conn, record, _ = source_record
    assert _check_temporal_dimensions(text+'营业收入100元。', [source_bound_aliases(conn, record)])


def test_half_year_requires_its_actual_month_boundaries_and_last_day(source_record):
    _, record, _ = source_record
    record.update(period_start='2024-01-01', period_end='2024-06-30')
    assert not _check_temporal_dimensions('2024年1—6月营业收入100元。', [record])
    assert _check_temporal_dimensions('2024年1—12月营业收入100元。', [record])


@pytest.mark.parametrize('text', ['营业收入1—12亿元', '增长1元', '营业收入1至12万元', '营业收入-12元'])
def test_financial_ranges_and_signed_amounts_are_never_masked_as_month_metadata(text):
    assert list(_tokens(text))


def test_scope_locator_without_binding_has_no_money_but_is_not_a_verified_period():
    text = '年报物理第63页合并利润表（2024年1—12月，单位：元）。'
    assert list(_tokens(text)) == []
    # No record is invented: this is merely the absence of a financial amount.
    assert not _check_temporal_dimensions(text, [])
