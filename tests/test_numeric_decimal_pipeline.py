"""Real saved PDF text/cells → facts → Decimal calculate/store → numeric report.

No model calls. The real chunk fixture is a persisted parser boundary, not a
synthetic PDF parser result or evidence of end-to-end Agent capability.
"""
import copy
import gzip
import json
from pathlib import Path
import shutil

import pytest

from app.agent.numeric_chain import matches_value, verified_calculation
from app.agent.tools import ToolContext, run_tool
from app.agent.verify import verify_report
from app.db import db_conn, utcnow_iso
from app.research_store import seed_job_sources
from evals.numeric_replay import build_numeric_report, run_replay


@pytest.fixture
def bound_decimal_pipeline(env):
    fixture = json.loads(gzip.decompress((Path(__file__).parent /
        'fixtures/evidence_read_source_moutai_2024.json.gz').read_bytes()))
    saved = fixture['reads'][0]['original_payload']
    source_id = saved['source_id']
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO sources(id,kind,name,url,publish_date,fetched_at,content_hash,status,created_at)'
            " VALUES (?,'url',?,?,?,?,?,'ready',?)", (source_id, saved['source_name'], saved['url'],
            saved['publish_date'], utcnow_iso(), saved['chunks'][2]['metadata']['content_sha256'], utcnow_iso()))
        for chunk in saved['chunks']:
            first, last = map(int, chunk['paragraph'].split('-'))
            conn.execute('INSERT INTO chunks(id,source_id,seq,page,para_start,para_end,char_start,char_end,text,metadata_json)'
                ' VALUES (?,?,?,?,?,?,?,?,?,?)', (chunk['chunk_id'], source_id, chunk['chunk_id'], chunk['page'],
                first, last, 0, len(chunk['text']), chunk['text'], json.dumps(chunk['metadata'], ensure_ascii=False)))
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,mode,created_at) VALUES"
            " ('Jdecimal','核对两年营业收入及差额',?,'running','materials',?)", (json.dumps([source_id]), utcnow_iso()))
        seed_job_sources(conn, 'Jdecimal', [source_id])
    ctx = ToolContext(env.db_path, 'Jdecimal', [source_id], 20)
    facts, payloads = {}, {}
    for year, number, column in [('2024', '170,899,152,276.34', 3), ('2023', '147,693,604,994.14', 4)]:
        payload = {'entity': '贵州茅台酒股份有限公司', 'metric': '营业收入', 'raw_number': number,
            'unit': '元', 'currency': 'CNY', 'period_start': year + '-01-01', 'period_end': year + '-12-31',
            'citation': {'source_id': source_id, 'chunk_id': 320, 'page': 63,
                         'excerpt': '第3行：其中：营业收入 | 40 | 170,899,152,276.34 | 147,693,604,994.14'},
            'cell': {'table_id': 'P63-T2', 'cell_id': f'P63-T2-R3-C{column}', 'row': 3, 'column': column}}
        fact = run_tool(ctx, 'register_financial_fact', json.dumps(payload, ensure_ascii=False))
        assert fact['ok'] and fact['status'] == 'verified', fact
        facts[year] = {**{key: payload[key] for key in ('entity', 'metric', 'unit', 'currency')}, **fact}
        payloads[year] = payload
    return env, ctx, facts, payloads


def calculate(ctx, facts, expression='current-previous', **options):
    return run_tool(ctx, 'calculate', json.dumps({'expression': expression,
        'inputs': {'current': {'fact_id': facts['2024']['fact_id']},
                   'previous': {'fact_id': facts['2023']['fact_id']}}, **options}))


def verified(ctx, calc_id):
    with db_conn(ctx.db_path) as conn:
        return verified_calculation(conn, ctx.job_id, set(ctx.source_ids), calc_id)


def test_real_fact_decimal_storage_and_report_pipeline(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    assert facts['2024']['value'] == '170899152276.34'
    assert facts['2023']['value'] == '147693604994.14'
    yuan = calculate(ctx, facts)
    converted = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    assert yuan['result'] == '23205547282.20' and yuan['unit'] == '元'
    assert converted['result'] == '232.055472822' and converted['unit'] == '亿元'
    assert converted['display_value'] == '232.06'
    metadata = converted['result_metadata']
    assert metadata['operation_result'] == '23205547282.20'
    assert metadata['display_value'] != metadata['exact_value']
    with db_conn(env.db_path) as conn:
        row = dict(conn.execute('SELECT * FROM calculations WHERE id=?', (converted['calc_id'],)).fetchone())
        assert row['numeric_version'] == 'decimal-calc-v3'
        assert row['result'] == '232.055472822' and json.loads(row['result_metadata_json']) == metadata
        assert json.loads(row['inputs_json'])['current']['value'] == '170899152276.34'
    status, reason, record = verified(ctx, converted['calc_id'])
    assert status == 'verified', reason
    assert record['value'] == '232.055472822' and record['display_value'] == '232.06'
    report = build_numeric_report(facts, converted, question='核对两年收入和差额')
    checks = verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)
    assert checks['all_checks_passed'], checks['problems']


def test_exact_and_explicitly_rounded_amount_equivalence(bound_decimal_pipeline):
    _, ctx, facts, _ = bound_decimal_pipeline
    converted = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    status, _, record = verified(ctx, converted['calc_id'])
    assert status == 'verified'
    for number, unit in [('232.055472822', '亿元'), ('23205547282.20', '元'), ('232.06', '亿元')]:
        assert matches_value(number, unit, record)
    for number, unit in [('232.05', '亿元'), ('232.06', '元'), ('23206000000', '元'), ('232.06', 'USD')]:
        assert not matches_value(number, unit, record)
    no_display = calculate(ctx, facts, output_unit='亿元')
    _, _, exact_record = verified(ctx, no_display['calc_id'])
    assert not matches_value('232.06', '亿元', exact_record)


def test_ordinary_division_cannot_be_mislabeled_as_yi_yuan(bound_decimal_pipeline):
    _, ctx, facts, _ = bound_decimal_pipeline
    divided = calculate(ctx, facts, '(current-previous)/100000000')
    assert divided['result'] == '232.055472822' and divided['unit'] == '元'
    _, _, record = verified(ctx, divided['calc_id'])
    assert not matches_value('232.06', '亿元', record)


@pytest.mark.parametrize('change', ['wrong_value', 'wrong_unit', 'currency_exchange'])
def test_bound_inputs_and_currency_fail_before_calculation_storage(bound_decimal_pipeline, change):
    env, ctx, facts, _ = bound_decimal_pipeline
    args = {'expression': 'a', 'inputs': {'a': {'fact_id': facts['2024']['fact_id']}}}
    if change == 'wrong_value':
        args['inputs']['a']['value'] = '170899152276.35'
    elif change == 'wrong_unit':
        args['inputs']['a']['unit'] = '万元'
    else:
        args['output_unit'] = 'USD'
    result = run_tool(ctx, 'calculate', json.dumps(args))
    assert not result['ok']
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM calculations WHERE job_id=?', (ctx.job_id,)).fetchone()[0] == 0


def test_wrong_evidence_and_cross_job_facts_do_not_enter_numeric_chain(bound_decimal_pipeline):
    env, ctx, facts, payloads = bound_decimal_pipeline
    wrong = copy.deepcopy(payloads['2024'])
    wrong['citation']['excerpt'] = '合并利润表'
    bad_fact = run_tool(ctx, 'register_financial_fact', json.dumps(wrong, ensure_ascii=False))
    assert bad_fact['status'] != 'verified'
    assert not run_tool(ctx, 'calculate', json.dumps({'expression': 'a',
        'inputs': {'a': {'fact_id': bad_fact['fact_id']}}}))['ok']
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jforeign','other','[]','running',?)", (utcnow_iso(),))
    foreign = ToolContext(env.db_path, 'Jforeign', [], 20)
    assert not calculate(foreign, facts)['ok']


def test_reverse_subtraction_is_valid_math_but_cannot_support_positive_difference(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    reversed_calc = calculate(ctx, facts, 'previous-current', output_unit='亿元', display_precision=2)
    assert reversed_calc['result'] == '-232.055472822' and reversed_calc['display_value'] == '-232.06'
    assert verified(ctx, reversed_calc['calc_id'])[0] == 'verified'
    report = build_numeric_report(facts, reversed_calc, question='核对差额')
    report['claims'][-1].update(value='232.06', text='营业收入差额为232.06亿元。')
    assert not verify_report(env.db_path, ctx.job_id, ctx.source_ids, report)['all_checks_passed']


@pytest.mark.parametrize('field', ['result', 'unit', 'metadata'])
def test_persisted_amount_or_display_metadata_tampering_is_rejected(bound_decimal_pipeline, field):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    with db_conn(env.db_path) as conn:
        if field == 'result':
            conn.execute('UPDATE calculations SET result=? WHERE id=?', ('232.06', calculation['calc_id']))
        elif field == 'unit':
            conn.execute('UPDATE calculations SET unit=? WHERE id=?', ('元', calculation['calc_id']))
        else:
            metadata = copy.deepcopy(calculation['result_metadata'])
            metadata['display_value'] = '232.05'
            conn.execute('UPDATE calculations SET result_metadata_json=? WHERE id=?', (json.dumps(metadata), calculation['calc_id']))
    assert verified(ctx, calculation['calc_id'])[0] == 'failed'


def test_legacy_binary_result_is_rejected_without_rewriting_it(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    inputs = '{"current":{"value":170899152276.34,"unit":"元"},"previous":{"value":147693604994.14,"unit":"元"}}'
    origins = {'current': {'fact_id': facts['2024']['fact_id']}, 'previous': {'fact_id': facts['2023']['fact_id']}}
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO calculations(id,job_id,expression,inputs_json,result,unit,created_at,input_evidence_json)'
            " VALUES ('Clegacy',?,'current-previous',?,'23205547282.19998','元',?,?)",
            (ctx.job_id, inputs, utcnow_iso(), json.dumps(origins)))
        before = dict(conn.execute("SELECT * FROM calculations WHERE id='Clegacy'").fetchone())
    assert verified(ctx, 'Clegacy')[0] == 'failed'
    with db_conn(env.db_path) as conn:
        assert dict(conn.execute("SELECT * FROM calculations WHERE id='Clegacy'").fetchone()) == before


def test_saved_failure_replay_uses_new_database_and_preserves_old_report(bound_decimal_pipeline, tmp_path):
    env, ctx, facts, _ = bound_decimal_pipeline
    legacy_inputs = '{"current":{"value":170899152276.34,"unit":"元"},"previous":{"value":147693604994.14,"unit":"元"}}'
    origins = {'current': {'fact_id': facts['2024']['fact_id']}, 'previous': {'fact_id': facts['2023']['fact_id']}}
    legacy = {'calc_id': 'Cold', 'display_value': '23205547282.2', 'display_unit': '元'}
    report = build_numeric_report(facts, legacy, question='保存的旧失败')
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO calculations(id,job_id,expression,inputs_json,result,unit,created_at,input_evidence_json)'
            " VALUES ('Cold',?,'current-previous',?,'23205547282.19998','元',?,?)",
            (ctx.job_id, legacy_inputs, utcnow_iso(), json.dumps(origins)))
        conn.execute("UPDATE jobs SET status='succeeded',report_json=? WHERE id=?", (json.dumps(report, ensure_ascii=False), ctx.job_id))
    baseline = tmp_path / 'saved-case'
    baseline.mkdir()
    shutil.copyfile(env.db_path, baseline / 'evaluation.sqlite')
    wal = Path(str(env.db_path) + '-wal')
    if wal.exists():
        shutil.copyfile(wal, baseline / 'evaluation.sqlite-wal')
    artifacts = {'jobs': [{'id': ctx.job_id, 'mode': 'materials', 'status': 'succeeded', 'report': report}]}
    original_bytes = json.dumps(artifacts, ensure_ascii=False).encode()
    (baseline / 'artifacts.json').write_bytes(original_bytes)
    output = tmp_path / 'replay'
    summary = run_replay(baseline, output)
    assert summary['accepted'], summary
    assert summary['legacy_calculations_rejected'] == 1
    assert summary['baseline_files_unchanged'] and summary['original_report_row_preserved']
    assert (output / 'original-artifacts.json').read_bytes() == original_bytes
    assert (baseline / 'artifacts.json').read_bytes() == original_bytes
    assert summary['model_calls'] == summary['external_requests'] == 0
    assert summary['counterexamples_rejected'] == summary['counterexamples_total'] == 6
