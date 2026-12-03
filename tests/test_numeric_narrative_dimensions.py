"""Source-document narration must not become an invented issuer or metric."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from app.agent.numeric_chain import _annual_order_pairs, _entity_prefix, _metric_group, _tokens, visible_claims
from app.agent.report import extract_final_json, normalize_report
from app.agent.tools import run_tool
from app.agent.verify import verify_report
from app.db import db_conn
from test_numeric_decimal_pipeline import bound_decimal_pipeline


def report_with_text(facts, text, *, year='2024'):
    fact = facts[year]
    return normalize_report({'schema_version': '3', 'summary': text, 'summary_claim_ids': ['amount'],
        'claims': [{'claim_id': 'amount', 'type': 'fact', 'text': f'{year}年营业收入{fact["value_text"]}元。',
                    'value': fact['value_text'], 'unit': '元', 'fact_id': fact['fact_id']}],
        'key_findings': [{'type': 'fact', 'text': text, 'claim_ids': ['amount']}]}, '核对年度营业收入')


@pytest.mark.parametrize('title', ['合并利润表', '母公司利润表', '资产负债表', '合并现金流量表', '财务报表'])
def test_statement_titles_are_not_financial_metrics(title):
    assert _metric_group(title + '列示营业收入') == {'revenue'}
    assert _metric_group(title + '列示营业总收入及净利润') == {'total_revenue', 'net_profit'}
    assert _metric_group(title + '列示净资产和负债') == {'net_assets', 'liabilities'}


@pytest.mark.parametrize('suffix', ['表现为', '表述为', '表明为', '表现达到', '表述成'])
def test_metric_words_are_not_removed_as_title_prefixes(suffix):
    assert _metric_group('2024年利润' + suffix + '170899152276.34元') == {'profit'}
    assert _metric_group('2024年净利润' + suffix + '170899152276.34元') == {'net_profit'}


@pytest.mark.parametrize('text', [
    '合并利润表列示营业收入', '合并利润表中营业收入', '合并利润表的营业收入',
    '合并利润表“营业收入”', '合并利润表第3行营业收入', '合并利润表：营业收入',
    '合并利润表2024年度营业收入',
    '合并利润表营业收入', '母公司利润表营业收入', '资产负债表营业收入',
])
def test_complete_statement_title_boundaries_preserve_the_real_metric(text):
    assert _metric_group(text) == {'revenue'}


@pytest.mark.parametrize('title,metric,reason', [
    ('合并利润表', '营业收入', None),
    ('合并利润表', '营业总收入', '指标'),
    ('合并利润表', '净利润', '指标'),
    ('母公司利润表', '营业收入', '范围'),
])
def test_statement_title_directly_before_metric_keeps_true_dimensions(bound_decimal_pipeline, title, metric, reason):
    env, ctx, facts, _ = bound_decimal_pipeline
    text = f'贵州茅台酒股份有限公司2024年度{title}{metric}为170,899,152,276.34元。'
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report_with_text(facts, text))
    assert check['all_checks_passed'] is (reason is None), check['problems']
    if reason:
        assert any(reason in item['reason'] for item in check['problems'])


@pytest.mark.parametrize('prefix', [
    '同一合并利润表列示', '该合并利润表中披露', '上述合并利润表载明',
    '本合并利润表显示', '这张合并利润表记载', '原文显示同一合并利润表列示',
    '贵州茅台酒股份有限公司2024年年报合并利润表列示',
])
def test_statement_reference_is_not_an_entity_or_profit_claim(bound_decimal_pipeline, prefix):
    env, ctx, facts, _ = bound_decimal_pipeline
    text = prefix + '2024年度“其中：营业收入”为170,899,152,276.34元，原文第63页。'
    report = report_with_text(facts, text)
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert check['all_checks_passed'], check['problems']


@pytest.mark.parametrize('prefix', [
    '同一行“2023 年度”列显示', '该行“2023年度”列中显示', '上述行的"2023年度"列披露',
    '本行「2023 年」列中载明', '此行『2023年度』列内记载',
])
@pytest.mark.parametrize('issuer', ['', '贵州茅台酒股份有限公司'])
def test_annual_column_narration_preserves_the_actual_subject(bound_decimal_pipeline, prefix, issuer):
    env, ctx, facts, _ = bound_decimal_pipeline
    text = prefix + issuer + '2023年度合并营业收入为147,693,604,994.14元。'
    assert _entity_prefix(text) == issuer
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report_with_text(facts, text, year='2023'))
    assert checked['all_checks_passed'], checked['problems']


@pytest.mark.parametrize('text,reason', [
    ('同一行“2023 年度”列显示五粮液2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('五粮液同一行“2023 年度”列显示2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('五粮液2023年，同一行“2023 年度”列显示营业收入为147,693,604,994.14元。', '实体'),
    ('五粮液2023年；同一行“2023 年度”列显示营业收入为147,693,604,994.14元。', '实体'),
    ('同一行“五粮液2023 年度”列显示2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('同一行“2023 年度五粮液”列显示2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('同一行有限公司“2023 年度”列显示2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('同一行“2023 年度」列显示2023年度合并营业收入为147,693,604,994.14元。', '实体'),
    ('同一行“2022 年度”列显示2023年度合并营业收入为147,693,604,994.14元。', '期间'),
    ('同一行“2022 年度”列显示，2023年度合并营业收入为147,693,604,994.14元。', '期间'),
    ('同一行“2023 年度”列显示2022年度合并营业收入为147,693,604,994.14元。', '期间'),
    ('同一行“2023 年度”列显示2023年度合并净利润为147,693,604,994.14元。', '指标'),
    ('同一行“2023 年度”列显示2023年度母公司营业收入为147,693,604,994.14元。', '范围'),
    ('同一行“2023 年度”列显示2023年度合并营业收入为147,693,604,994.14美元。', '没有绑定'),
    ('同一行“2023 年度”列显示另有999元，2023年度合并营业收入为147,693,604,994.14元。', '没有绑定'),
])
def test_column_reference_cannot_hide_wrong_dimensions(bound_decimal_pipeline, text, reason):
    env, ctx, facts, _ = bound_decimal_pipeline
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report_with_text(facts, text, year='2023'))
    assert not checked['all_checks_passed']
    assert any(reason in item['reason'] for item in checked['problems']), checked['problems']


@pytest.mark.parametrize('text,reason', [
    ('五粮液合并利润表列示2024年度营业收入170899152276.34元。', '实体'),
    ('同一合并利润表列示五粮液2024年度营业收入170899152276.34元。', '实体'),
    ('同一合并利润表列示其他公司2024年度营业收入170899152276.34元。', '实体'),
    ('同一合并利润表列示2024年度营业总收入170899152276.34元。', '指标'),
    ('同一合并利润表列示2024年度净利润170899152276.34元。', '指标'),
    ('同一合并利润表列示2024年度利润170899152276.34元。', '指标'),
    ('贵州茅台酒股份有限公司2024年度利润表现为170899152276.34元。', '指标'),
    ('贵州茅台酒股份有限公司2024年度利润表述为170899152276.34元。', '指标'),
    ('贵州茅台酒股份有限公司2024年度净利润表现为170899152276.34元。', '指标'),
    ('贵州茅台酒股份有限公司2024年度净利润表述为170899152276.34元。', '指标'),
    ('同一母公司利润表列示2024年度营业收入170899152276.34元。', '范围'),
    ('同一合并利润表列示2022年度营业收入170899152276.34元。', '期间'),
])
def test_source_narration_cannot_hide_wrong_entity_metric_scope_or_period(bound_decimal_pipeline, text, reason):
    env, ctx, facts, _ = bound_decimal_pipeline
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report_with_text(facts, text))
    assert not check['all_checks_passed']
    assert any(reason in item['reason'] for item in check['problems']), check['problems']


@pytest.mark.parametrize('connector', ['较', '比', '相较', '相较于', '相比', '相比于'])
@pytest.mark.parametrize('reverse', [False, True])
def test_complete_year_comparison_has_no_fake_issuer_but_retains_bound_order(bound_decimal_pipeline, connector, reverse):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculated = run_tool(ctx, 'calculate_difference', json.dumps({
        'minuend': {'fact_id': facts['2024']['fact_id']}, 'subtrahend': {'fact_id': facts['2023']['fact_id']},
        'output_unit': '亿元', 'display_precision': 2}))
    assert calculated['ok']
    first, second = ('2023', '2024') if reverse else ('2024', '2023')
    text = f'{first}年{connector}{second}年增加232.06亿元。'
    assert _entity_prefix(text) == ''
    report = normalize_report({'schema_version': '3', 'summary': text,
        'summary_claim_ids': ['difference'], 'claims': [{'claim_id': 'difference', 'type': 'calculation',
            'text': '营业收入差额232.06亿元。', 'calc_id': calculated['calc_id'], 'value': '232.06', 'unit': '亿元'}]}, '比较年度收入')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed'] is not reverse, checked['problems']
    if reverse:
        assert any('顺序' in item['reason'] for item in checked['problems'])


@pytest.mark.parametrize('text', ['2024年较五粮液2023年收入为100元。', '五粮液2024年较2023年收入为100元。'])
def test_comparison_prefix_never_discards_an_inserted_issuer(text):
    assert '五粮液' in _entity_prefix(text)


@pytest.mark.parametrize('label', ['差额', '差值', '增减额', '变动额', '变动金额', '增量'])
@pytest.mark.parametrize('lead', ['', '两年', '两个年度'])
def test_derived_amount_label_is_not_issuer_before_a_postfixed_year_note(label, lead):
    assert _entity_prefix(f'{lead}{label}为232.06亿元（2024年减2023年') == ''
    assert '五粮液' in _entity_prefix(f'五粮液{label}为232.06亿元（2024年减2023年')
    assert '五粮液' in _entity_prefix(f'{label}五粮液2024年为232.06亿元')


@pytest.mark.parametrize('reverse,issuer', [(False, ''), (True, ''), (False, '五粮液')])
def test_postfixed_difference_years_still_check_direction_and_issuer(bound_decimal_pipeline, reverse, issuer):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculated = run_tool(ctx, 'calculate_difference', json.dumps({
        'minuend': {'fact_id': facts['2024']['fact_id']}, 'subtrahend': {'fact_id': facts['2023']['fact_id']},
        'output_unit': '亿元', 'display_precision': 2}))
    first, second = ('2023', '2024') if reverse else ('2024', '2023')
    text = f'{issuer}两年差额为232.06亿元（{first}年减{second}年，两位小数）。'
    report = normalize_report({'schema_version': '3', 'summary': text, 'summary_claim_ids': ['difference'],
        'claims': [{'claim_id': 'difference', 'text': '营业收入差额232.06亿元。',
                    'value': '232.06', 'unit': '亿元', 'calc_id': calculated['calc_id']}]}, '比较年度收入')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed'] is (not reverse and not issuer), checked['problems']
    if issuer:
        observations = checked['numeric_claims']['diagnostics']
        assert any(item['check'] == 'entity_label_mismatch' and issuer in item['observed']
                   and '贵州茅台酒股份有限公司' in item['expected'] for item in observations)


def test_post_amount_source_note_is_not_an_issuer(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    text = '2023年度为147,693,604,994.14元（年报第63页合并利润表）。'
    assert _entity_prefix(text) == ''
    assert verify_report(env.db_path, ctx.job_id, ctx.source_ids,
                         report_with_text(facts, text, year='2023'))['all_checks_passed']
    # An actual issuer before the amount cannot be discarded with the note.
    for bad in ['五粮液为147,693,604,994.14元（年报第63页合并利润表）。',
                '五粮液2023年度为147,693,604,994.14元（年报第63页合并利润表）。']:
        assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids,
                                 report_with_text(facts, bad, year='2023'))['all_checks_passed']


@pytest.mark.parametrize('coordinate', ['第3行', '第 3 行', '第4列', '第 4 列'])
def test_explicit_source_coordinates_are_preserved_for_review_not_financial_amounts(bound_decimal_pipeline, coordinate):
    env, ctx, facts, _ = bound_decimal_pipeline
    text = f'贵州茅台酒股份有限公司2024年度合并营业收入为170,899,152,276.34元，见年报第63页{coordinate}。'
    report = report_with_text(facts, text)
    check = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert check['all_checks_passed'], check['problems']
    assert [raw for _, _, raw, _ in _tokens(text)] == ['170,899,152,276.34']
    assert next(v for v in visible_claims(report) if v['where'] == 'summary')['text'] == text


@pytest.mark.parametrize('text', ['收入3元', '第3亿元', '共3行', '第3.5行', '3列', '增加3%'])
def test_unbound_amounts_and_nonordinal_counts_are_not_source_coordinates(text):
    assert list(_tokens(text)), text


@pytest.mark.parametrize('swap', [False, True])
def test_conjoined_annual_amounts_keep_individual_year_bindings(bound_decimal_pipeline, swap):
    env, ctx, facts, _ = bound_decimal_pipeline
    first, second = ('2023', '2024') if swap else ('2024', '2023')
    text = f'年报第63页合并利润表“其中：营业收入”一行同时列示{first}年度列170,899,152,276.34元与{second}年度列147,693,604,994.14元。'
    report = normalize_report({'schema_version': '3', 'summary': text, 'summary_claim_ids': ['new', 'old'],
        'claims': [{'claim_id': name, 'type': 'fact', 'text': f'{year}年度营业收入{facts[year]["value_text"]}元。',
                    'value': facts[year]['value_text'], 'unit': '元', 'fact_id': facts[year]['fact_id']}
                   for name, year in [('new', '2024'), ('old', '2023')]]}, '核对两年收入')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed'] is not swap, checked['problems']


@pytest.mark.parametrize('reverse,predicate,amount,accepted', [
    (False, '差额为', '232.06', True),
    (False, '增加', '232.06', True),
    (False, '增长了约', '232.06', True),
    (False, '上升约为', '232.06', True),
    (False, '减少', '232.06', False),
    (False, '下降了', '232.06', False),
    (False, '下滑约', '232.06', False),
    (False, '降低', '232.06', False),
    (False, '减少', '-232.06', False),
    (True, '差额为', '-232.06', True),
    (True, '增加', '-232.06', False),
    (True, '增长了', '-232.06', False),
    (True, '减少', '-232.06', False),
    (True, '下降', '-232.06', False),
    (True, '下滑约为', '-232.06', False),
    (True, '减少', '232.06', False),
])
def test_change_direction_cannot_override_signed_calculation(bound_decimal_pipeline, reverse, predicate, amount, accepted):
    env, ctx, facts, _ = bound_decimal_pipeline
    first, second = ('2023', '2024') if reverse else ('2024', '2023')
    calculated = run_tool(ctx, 'calculate_difference', json.dumps({
        'minuend': {'fact_id': facts[first]['fact_id']}, 'subtrahend': {'fact_id': facts[second]['fact_id']},
        'output_unit': '亿元', 'display_precision': 2}))
    assert calculated['ok']
    signed_amount = '-232.06' if reverse else '232.06'
    text = f'{first}年较{second}年营业收入{predicate}{amount}亿元。'
    report = normalize_report({'schema_version': '3', 'summary': text,
        'summary_claim_ids': ['difference'], 'claims': [{'claim_id': 'difference', 'type': 'calculation',
            'text': f'{first}年减{second}年营业收入差额{signed_amount}亿元。',
            'calc_id': calculated['calc_id'], 'value': signed_amount, 'unit': '亿元'}]}, '比较年度收入')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed'] is accepted, checked['problems']
    if not accepted and amount == signed_amount:
        assert any('减少类' in item['reason'] or '增加类' in item['reason'] for item in checked['problems'])


@pytest.mark.parametrize('connector', ['较', '比', '相较于', '相比'])
def test_annual_comparison_ratio_is_not_forced_into_subtraction(bound_decimal_pipeline, connector):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculated = run_tool(ctx, 'calculate', json.dumps({'expression': 'current / previous', 'inputs': {
        'current': {'fact_id': facts['2024']['fact_id']}, 'previous': {'fact_id': facts['2023']['fact_id']}}}))
    assert calculated['ok']
    amount = str(calculated['result'])
    report = normalize_report({'schema_version': '3',
        'summary': f'贵州茅台酒股份有限公司2024年{connector}2023年营业收入比值为{amount}。',
        'summary_claim_ids': ['ratio'], 'claims': [{'claim_id': 'ratio', 'type': 'calculation',
            'text': f'营业收入比值为{amount}。', 'calc_id': calculated['calc_id'],
            'value': amount, 'unit': calculated.get('unit', '')}]}, '比较年度收入')
    checked = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checked['all_checks_passed'], checked['problems']


@pytest.mark.parametrize('predicate', ['增长至', '下降到', '增加达到', '减少至', '上涨达'])
def test_endpoint_amount_is_not_interpreted_as_a_change_magnitude(predicate):
    assert not _annual_order_pairs(f'2024年比2023年营业收入{predicate}1708.99亿元。', [])


def test_copied_real_report_loses_only_false_narrative_dimension_problems(tmp_path):
    from evals.review_repair import copy_saved_database
    root = Path(__file__).resolve().parents[1]
    source = root / 'data/evaluations/harness-contract-v5-20261022/fresh-live/background-v2-001/evaluation.sqlite'
    if not source.exists():
        pytest.skip('saved real trial is not shipped with the source distribution')
    files = [Path(str(source) + suffix) for suffix in ('', '-wal', '-shm') if Path(str(source) + suffix).exists()]
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    database = tmp_path / 'fresh-trial.sqlite'
    copy_saved_database(database, source)
    with db_conn(database) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE mode='materials' AND report_json IS NOT NULL").fetchone()
        report = json.loads(job['report_json'])
        old_problems = json.loads(job['verification_json'])['problems']
        assert len(old_problems) == 4
        saved = job['report_json']
    checked = verify_report(database, job['id'], json.loads(job['source_ids_json']), report)
    assert checked['all_checks_passed'], checked['problems']
    for text in ('五粮液2024年营业收入170,899,152,276.34元。',
                 '同一合并利润表列示2024年营业总收入170,899,152,276.34元。'):
        bad = deepcopy(report)
        bad['key_findings'][0]['text'] = text
        assert not verify_report(database, job['id'], json.loads(job['source_ids_json']), bad)['all_checks_passed']
    with db_conn(database) as conn:
        assert conn.execute('SELECT report_json FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] == saved
    assert before == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def test_v6_column_narration_replay_preserves_all_saved_drafts(tmp_path):
    from evals.review_repair import copy_saved_database
    root = Path(__file__).resolve().parents[1]
    trial = root / 'data/evaluations/harness-live-v6-20261022/current-live/background-v2-001'
    source = trial / 'evaluation.sqlite'
    if not source.exists():
        pytest.skip('saved real trial is not shipped with the source distribution')
    files = [Path(str(source) + suffix) for suffix in ('', '-wal', '-shm') if Path(str(source) + suffix).exists()]
    files += [trial / 'model-trace.jsonl', trial / 'artifacts.json']
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    database = tmp_path / 'v6-column-trial.sqlite'
    copy_saved_database(database, source)
    with db_conn(database) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE mode='materials' AND report_json IS NOT NULL").fetchone()
        saved = job['report_json']
        assert json.loads(job['verification_json'])['problems'] == [{
            'where': 'key_findings[2]', 'status': 'unverified', 'reason': '可见文本的实体简称无法与绑定事实实体对应'}]
    trace = [json.loads(line) for line in (trial / 'model-trace.jsonl').read_text().splitlines()]
    for request_id in (7, 8, 9):
        response = next(item for item in trace if item['kind'] == 'model_response' and item['request_id'] == request_id)
        report = normalize_report(extract_final_json(response['message']['content']), job['question'])
        checked = verify_report(database, job['id'], json.loads(job['source_ids_json']), report)
        assert not any(item['where'] == 'key_findings[2]' for item in checked['problems']), checked['problems']
        if request_id in (8, 9):
            assert checked['all_checks_passed'], checked['problems']
    final = json.loads(saved)
    assert verify_report(database, job['id'], json.loads(job['source_ids_json']), final)['all_checks_passed']
    for text in (
        '同一行“2023 年度”列显示五粮液2023年度合并营业收入为147,693,604,994.14元。',
        '同一行“2022 年度”列显示贵州茅台2023年度合并营业收入为147,693,604,994.14元。',
    ):
        bad = deepcopy(final)
        bad['key_findings'][1]['text'] = text
        assert not verify_report(database, job['id'], json.loads(job['source_ids_json']), bad)['all_checks_passed']
    with db_conn(database) as conn:
        assert conn.execute('SELECT report_json FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] == saved
    assert before == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
