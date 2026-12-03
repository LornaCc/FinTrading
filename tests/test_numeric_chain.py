"""P0数字链反例：真实引用不能支持替换后的输入、表格或摘要数字。"""
import json

import pytest

from app.agent.calc import CalcError, evaluate
from app.agent.report import normalize_report
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload


@pytest.fixture
def citation_context(env):
    sid = ingest_upload(env.db_path, '示例公司.txt', '示例公司2024年营业收入100元。币种人民币。'.encode(), max_bytes=10000)['source_id']
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) VALUES"
                     " ('Jnumeric','示例公司2024年营业收入','research',?,'running',?)", (json.dumps([sid]), utcnow_iso()))
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (sid,)).fetchone()
    citation = {'source_id': sid, 'chunk_id': chunk['id'], 'excerpt': '示例公司2024年营业收入100元。'}
    return env, ToolContext(env.db_path, 'Jnumeric', [sid], 10), citation


def test_citation_cannot_turn_100_into_999_calculation_input(citation_context):
    _, ctx, citation = citation_context
    result = run_tool(ctx, 'calculate', json.dumps({'expression': 'revenue * 2', 'inputs': {
        'revenue': {'value': 999, 'unit': '元', 'citation': citation}}}))
    assert not result['ok'] and result['error']['code'] == 'invalid_evidence'


@pytest.mark.parametrize('location', ['summary', 'table'])
def test_real_citation_cannot_verify_999_visible_amount(citation_context, location):
    env, ctx, citation = citation_context
    raw = {'summary': '研究结果', 'key_findings': [{'type': 'fact', 'text': '营业收入100元',
        'result_value': 100, 'result_unit': '元', 'citations': [citation]}]}
    if location == 'summary':
        raw['summary'] = '营业收入999元。'
    else:
        raw['comparison'] = {'headers': ['指标', '金额'], 'rows': [['收入', {
            'value': 999, 'unit': '元', 'citations': [citation]}]]}
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, normalize_report(raw, '问题'))
    assert not checks['all_checks_passed']


def test_reciprocal_unit_is_rejected():
    with pytest.raises(CalcError) as error:
        evaluate('1 / amount', {'amount': {'value': 2, 'unit': 'USD'}})
    assert error.value.code == 'unit_mismatch'


def _fact(ctx, citation, **updates):
    payload = {'entity': '示例公司', 'metric': '营业收入', 'raw_number': '100', 'unit': '元', 'currency': 'CNY',
               'period_start': '2024-01-01', 'period_end': '2024-12-31', 'citation': citation, **updates}
    return run_tool(ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False))


def _bound_report(fact_id):
    return normalize_report({'schema_version': '2', 'summary': '2024年营业收入100元。', 'summary_claim_ids': ['revenue'],
        'claims': [{'claim_id': 'revenue', 'type': 'fact', 'text': '2024年营业收入100元。', 'value': 100, 'unit': '元', 'fact_id': fact_id}],
        'key_findings': [{'type': 'fact', 'text': '营业收入100元。', 'claim_ids': ['revenue']}],
        'comparison': {'headers': ['指标', '2024年'], 'rows': [['营业收入', {'value': 100, 'unit': '元', 'claim_id': 'revenue'}]]}}, '研究')


def test_verified_fact_binds_summary_finding_table_and_calculation(citation_context):
    env, ctx, citation = citation_context
    fact = _fact(ctx, citation)
    assert fact['ok'] and fact['status'] == 'verified'
    report = _bound_report(fact['fact_id'])
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checks['verification_version'] == 'numeric-chain-v3' and checks['all_checks_passed']
    assert checks['financial_facts']['verified'] == 1
    calc = run_tool(ctx, 'calculate', json.dumps({'expression': 'revenue * 2', 'inputs': {'revenue': {'fact_id': fact['fact_id']}}}))
    assert calc['ok'] and calc['result'] == '200' and calc['unit'] == '元'
    bad = run_tool(ctx, 'calculate', json.dumps({'expression': 'revenue * 2', 'inputs': {
        'revenue': {'fact_id': fact['fact_id'], 'value': 999}}}))
    assert bad['error']['code'] == 'invalid_evidence'
    report['summary'] = '营业收入999元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


def test_pending_dimensions_and_cross_job_fact_cannot_be_used(citation_context):
    env, ctx, citation = citation_context
    pending = _fact(ctx, citation, period_start=None, period_end=None)
    assert pending['status'] == 'pending'
    result = run_tool(ctx, 'calculate', json.dumps({'expression': 'x*2', 'inputs': {'x': {'fact_id': pending['fact_id']}}}))
    assert not result['ok']
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, _bound_report(pending['fact_id']))['all_checks_passed']
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jforeign','其他','[]','running',?)", (utcnow_iso(),))
    foreign = ToolContext(env.db_path, 'Jforeign', [], 10)
    fact = _fact(ctx, citation)
    assert not run_tool(foreign, 'calculate', json.dumps({'expression': 'x', 'inputs': {'x': {'fact_id': fact['fact_id']}}}))['ok']


@pytest.mark.parametrize('raw_number,status', [('100', 'rejected'), ('（100）', 'verified')])
def test_parentheses_negative_is_not_positive_fact(citation_context, raw_number, status):
    env, ctx, citation = citation_context
    text = '示例公司2024年营业收入（100）元。币种人民币。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, citation['chunk_id']))
    fact = _fact(ctx, {**citation, 'excerpt': text}, raw_number=raw_number)
    assert fact['status'] == status
    if status == 'verified':
        assert fact['value'] == '-100'


def test_currency_and_multiple_metric_ambiguity_remain_pending(citation_context):
    env, ctx, citation = citation_context
    text = '示例公司2024年营业收入100元。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, citation['chunk_id']))
    assert _fact(ctx, {**citation, 'excerpt': text})['status'] == 'pending'
    text = '示例公司2024年营业收入100元，净利润20元。币种人民币。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, citation['chunk_id']))
    assert _fact(ctx, {**citation, 'excerpt': text}, metric='净利润')['status'] == 'pending'


def test_schema_errors_and_unbound_notes_are_not_silently_cleaned(citation_context):
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    report['limitations'] = ['营业收入999元尚待解释。']
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']
    raw = {'summary': '研究', 'key_findings': '非法发现字段', 'comparison': {'headers': ['指标'], 'rows': [['文本']]}}
    normalized = normalize_report(raw, '问题')
    assert normalized['_schema_errors']
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, normalized)['schema_errors']


@pytest.mark.parametrize('field', ['summary_metric', 'summary_year', 'table_metric', 'table_year',
                                   'claim_metric', 'claim_period', 'claim_entity'])
def test_fact_value_cannot_be_restated_under_wrong_dimensions(citation_context, field):
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    if field == 'summary_metric':
        report['summary'] = '2024年净利润100元。'
    elif field == 'summary_year':
        report['summary'] = '2023年营业收入100元。'
    elif field == 'table_metric':
        report['comparison']['rows'][0][0] = '净利润'
    elif field == 'table_year':
        report['comparison']['headers'][1] = '2023年'
    elif field == 'claim_metric':
        report['claims'][0]['metric'] = '净利润'
    elif field == 'claim_period':
        report['claims'][0]['period_start'] = '2023-01-01'
    else:
        report['claims'][0]['entity'] = '其他公司'
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert not checks['all_checks_passed'] and any('不一致' in problem['reason'] for problem in checks['problems'])


@pytest.mark.parametrize('kind', ['correct', 'cross_metric', 'half_year', 'cross_entity', 'currency_conflict'])
def test_real_html_cell_fact_binding_is_conservative(env, kind):
    from app.ingestion.ingest import ingest_fetched_document
    from app.ingestion.urlfetch import FetchedPage
    from app.research_store import register_source
    header, row, caption = '2024年', '<td>营业收入</td><td>100</td>', '示例公司年度财务表 单位：人民币元'
    metric, entity = '营业收入', '示例公司'
    if kind == 'cross_metric':
        row = '<td>营业收入</td><td>100</td><td>净利润</td><td>20</td>'
        metric = '净利润'
    elif kind == 'half_year':
        header = '2024年上半年'
    elif kind == 'cross_entity':
        row = '<td>示例公司营业收入</td><td>100</td>'
        caption = '示例公司及其他公司 单位：人民币元'
        entity = '其他公司'
    elif kind == 'currency_conflict':
        caption += ' 币种：美元'
    columns = 4 if kind == 'cross_metric' else 2
    html = f'<table><caption>{caption}</caption><tr>' + ''.join(f'<th>{header}</th>' for _ in range(columns)) + '</tr><tr>' + row + '</tr></table>'
    page = FetchedPage('https://example.com/report.html', 'text/html', '', '示例公司', '2025-01-01', html.encode())
    source = ingest_fetched_document(env.db_path, page, max_bytes=100000)
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) VALUES"
                     " ('Jhtmlfact','研究','research','[]','running',?)", (utcnow_iso(),))
    register_source(env.db_path, 'Jhtmlfact', source['source_id'])
    with db_conn(env.db_path) as conn:
        chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
    ctx = ToolContext(env.db_path, 'Jhtmlfact', [source['source_id']], 10)
    result = run_tool(ctx, 'register_financial_fact', json.dumps({'entity': entity, 'metric': metric,
        'raw_number': '100', 'unit': '元', 'currency': 'CNY', 'period_start': '2024-01-01', 'period_end': '2024-12-31',
        'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': chunk['text']},
        'cell': {'table_id': 'T1', 'cell_id': 'T1-R2-C2', 'row': 2, 'column': 2}}, ensure_ascii=False))
    assert result['ok']
    assert (result['status'] == 'verified') is (kind == 'correct')


def test_semantic_review_includes_actual_summary_and_table_with_fact_evidence(citation_context):
    from app.agent.evidence_review import build_review_messages
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    report['summary'] = '营业收入999元。'
    payload = json.loads(build_review_messages(env.db_path, ctx.job_id, report)[1]['content'])
    summary = next(item for item in payload['findings'] if item['where'] == 'summary')
    cell = next(item for item in payload['findings'] if item['where'] == 'comparison.rows[1][2]')
    assert summary['claim'] == '营业收入999元。'
    assert summary['evidence'][0]['value'] == '100'
    assert cell['claim_ids'] == ['revenue'] and cell['evidence'][0]['kind'] == 'financial_fact'


@pytest.mark.parametrize('updates', [{'currency': {}}, {'raw_number': True}, {'entity': []},
    {'metric': 'x' * 121}, {'value': True}, {'cell': {'table_id': True, 'cell_id': 'x'}}])
def test_fact_invalid_fields_are_structured_errors_without_partial_record(citation_context, updates):
    env, ctx, citation = citation_context
    result = _fact(ctx, citation, **updates)
    assert not result['ok'] and result['error']['code'] in {'invalid_params', 'invalid_evidence'}
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM financial_facts WHERE job_id=?', (ctx.job_id,)).fetchone()[0] == 0


@pytest.mark.parametrize('attack', ['string_unit', 'colloquial', 'scientific', 'chinese_amount', 'chinese_scaled', 'chinese_ratio'])
def test_numeric_text_and_string_values_cannot_bypass_binding(citation_context, attack):
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    if attack == 'string_unit':
        report['comparison']['rows'][0][1] = {'value': '100', 'unit': '万元', 'claim_id': 'revenue'}
    elif attack == 'colloquial':
        report['summary'] = '2024年营业收入999块。'
    elif attack == 'scientific':
        report['summary'] = '2024年营业收入1e9元。'
    elif attack == 'chinese_amount':
        report['summary'] = '2024年营业收入九百九十九元。'
    elif attack == 'chinese_scaled':
        report['summary'] = '2024年营业收入一千万元。'
    else:
        report['summary'] = '2024年营业收入增长三成。'
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, normalize_report(report, '研究'))
    assert not checks['all_checks_passed']


def test_large_fact_preserves_exact_decimal_and_rejects_rounded_float_substitute(citation_context):
    env, ctx, citation = citation_context
    text = '示例公司2024年营业收入1000000000000000001元。币种人民币。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (text, citation['chunk_id']))
    fact = _fact(ctx, {**citation, 'excerpt': text}, raw_number='1000000000000000001')
    assert fact['status'] == 'verified' and fact['value_text'] == '1000000000000000001'
    bad = run_tool(ctx, 'calculate', json.dumps({'expression': 'x', 'inputs': {
        'x': {'fact_id': fact['fact_id'], 'value': float(1000000000000000001)}}}))
    assert not bad['ok'] and bad['error']['code'] == 'invalid_evidence'


@pytest.mark.parametrize('display', ['（100）', '(100)', '−100', '﹣100', '－100'])
def test_visible_negative_sign_must_match_fact_in_both_directions(citation_context, display):
    env, ctx, citation = citation_context
    positive = _bound_report(_fact(ctx, citation)['fact_id'])
    positive['summary'] = f'2024年营业收入{display}元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, positive)['all_checks_passed']

    source = '示例公司2024年营业收入（100）元。币种人民币。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (source, citation['chunk_id']))
    fact = _fact(ctx, {**citation, 'excerpt': source}, raw_number='（100）')
    assert fact['status'] == 'verified'
    negative = _bound_report(fact['fact_id'])
    negative['summary'] = f'2024年营业收入{display}元。'
    negative['claims'][0].update(value=-100, text='2024年营业收入-100元。')
    negative['key_findings'][0]['text'] = '营业收入-100元。'
    negative['comparison']['rows'][0][1]['value'] = -100
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, negative)['all_checks_passed']
    negative['summary'] = '2024年营业收入100元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, negative)['all_checks_passed']


@pytest.mark.parametrize('text', ['2024年营业收入增长百分之100。', '2024年营业收入增长百分之一百。',
    '2024年营业收入增长千分之100。', '2024年营业收入增长千分之一百。', '2024年营业收入增长一百倍。',
    '应收账款周转999次。', '2024年营业收入100港元。'])
def test_explicit_ratio_turnover_and_foreign_currency_cannot_inherit_amount_unit(citation_context, text):
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    report['summary'] = text
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert not checks['all_checks_passed']
    summary = next(check for check in checks['numeric_claims']['checks'] if check['where'] == 'summary')
    assert summary['numeric_tokens'] > 0


@pytest.mark.parametrize('where', ['summary', 'row', 'column', 'column_year'])
def test_short_entity_label_cannot_replace_bound_company(citation_context, where):
    env, ctx, citation = citation_context
    report = _bound_report(_fact(ctx, citation)['fact_id'])
    if where == 'summary':
        report['summary'] = '五粮液2024年营业收入100元。'
    elif where == 'row':
        report['comparison']['rows'][0][0] = '五粮液营业收入'
    elif where == 'column':
        report['comparison']['headers'][1] = '五粮液'
    else:
        report['comparison']['headers'][1] = '五粮液2024年'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


@pytest.mark.parametrize('metric,changed', [('总资产', '净资产'), ('净利润', '归母净利润')])
def test_distinct_financial_metrics_are_not_synonyms(citation_context, metric, changed):
    env, ctx, citation = citation_context
    source = f'示例公司2024年{metric}100元。币种人民币。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (source, citation['chunk_id']))
    fact = _fact(ctx, {**citation, 'excerpt': source}, metric=metric)
    assert fact['status'] == 'verified'
    report = normalize_report({'schema_version': '2', 'summary': f'2024年{metric}100元。',
        'summary_claim_ids': ['amount'], 'claims': [{'claim_id': 'amount', 'type': 'fact',
        'text': f'2024年{metric}100元。', 'value': 100, 'unit': '元', 'fact_id': fact['fact_id']}],
        'key_findings': [{'type': 'fact', 'text': f'{metric}100元。', 'claim_ids': ['amount']}]}, '研究')
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']
    report['summary'] = f'2024年{changed}100元。'
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


def test_two_year_prefix_in_real_calculation_wording_is_not_an_entity(citation_context):
    env, ctx, citation = citation_context
    current_text = '示例公司2024年营业收入100人民币元。'
    previous_text = '示例公司2023年营业收入80人民币元。'
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE chunks SET text=? WHERE id=?', (current_text + previous_text, citation['chunk_id']))
    current = _fact(ctx, {**citation, 'excerpt': current_text}, unit='人民币元')
    previous = _fact(ctx, {**citation, 'excerpt': previous_text}, unit='人民币元', raw_number='80',
                     period_start='2023-01-01', period_end='2023-12-31')
    assert current['status'] == previous['status'] == 'verified'
    calculated = run_tool(ctx, 'calculate', json.dumps({'expression': 'current - previous', 'inputs': {
        'current': {'fact_id': current['fact_id']}, 'previous': {'fact_id': previous['fact_id']}}}))
    assert calculated['ok'] and calculated['result'] == '20'
    exact_text = '2024年与2023年营业收入差额20人民币元，由2024年收入减2023年收入计算得到。'
    report = normalize_report({'schema_version': '2', 'summary': '对比已披露营业收入。', 'claims': [
        {'claim_id': 'current', 'type': 'fact', 'text': current_text, 'value': 100,
         'unit': '人民币元', 'fact_id': current['fact_id']},
        {'claim_id': 'previous', 'type': 'fact', 'text': previous_text, 'value': 80,
         'unit': '人民币元', 'fact_id': previous['fact_id']},
        {'claim_id': 'difference', 'type': 'calculation', 'text': '营业收入差额20人民币元。',
         'value': 20, 'unit': calculated['unit'], 'calc_id': calculated['calc_id']}], 'key_findings': [
        {'type': 'fact', 'text': current_text, 'claim_ids': ['current']},
        {'type': 'fact', 'text': previous_text, 'claim_ids': ['previous']},
        {'type': 'calculation', 'text': exact_text, 'calc_id': calculated['calc_id'],
         'result_value': 20, 'result_unit': calculated['unit'],
         'claim_ids': ['difference', 'current', 'previous']}]}, '比较营业收入')
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checks['all_checks_passed'], checks['problems']
    report['key_findings'][2]['text'] = '五粮液' + exact_text
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']
