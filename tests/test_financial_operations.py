"""Backend-defined differences use real bound facts and one scale conversion."""
import json
import time

import pytest

from app.agent.tools import ToolContext, get_tool_schemas, run_tool
from app.assistant.tools import execute_tool, tool_schemas
from app.db import db_conn, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.research_store import seed_job_sources
from test_numeric_decimal_pipeline import bound_decimal_pipeline, verified


def _args(facts, **options):
    return {'minuend': {'fact_id': facts['2024']['fact_id']},
            'subtrahend': {'fact_id': facts['2023']['fact_id']}, **options}


def _call(ctx, args):
    return run_tool(ctx, 'calculate_difference', json.dumps(args, ensure_ascii=False))


@pytest.mark.parametrize('reverse,sign', [(False, ''), (True, '-')])
def test_real_bound_difference_is_backend_generated_replayable_and_scaled_once(bound_decimal_pipeline, reverse, sign):
    env, ctx, facts, _ = bound_decimal_pipeline
    args = _args(facts, output_unit='亿元', display_precision=2)
    if reverse:
        args['minuend'], args['subtrahend'] = args['subtrahend'], args['minuend']
    result = _call(ctx, args)
    assert result['ok'], result
    assert result['expression'] == 'minuend - subtrahend'
    assert result['result'] == sign + '232.055472822'
    assert result['display_value'] == sign + '232.06'
    assert result['result_metadata']['operation_result'] == sign + '23205547282.20'
    assert result['result_metadata']['conversion']['factor'] == '0.00000001'
    assert result['operation_contract']['accounting_scope'] == 'consolidated'
    assert result['operation_contract']['minuend']['fact_id'] == args['minuend']['fact_id']
    assert verified(ctx, result['calc_id'])[0] == 'verified'
    with db_conn(env.db_path) as conn:
        rows = conn.execute('SELECT * FROM calculations WHERE job_id=?', (ctx.job_id,)).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]['input_evidence_json']) == {'minuend': args['minuend'], 'subtrahend': args['subtrahend']}
    assert json.loads(rows[0]['result_metadata_json']) == result['result_metadata']


def test_difference_without_conversion_preserves_original_unit_and_precision(bound_decimal_pipeline):
    _, ctx, facts, _ = bound_decimal_pipeline
    result = _call(ctx, _args(facts))
    assert result['ok'] and result['unit'] == '元' and result['result'] == '23205547282.20'
    assert result['result_metadata']['conversion'] is None
    assert result['rounding'] == 'ROUND_HALF_UP'


@pytest.mark.parametrize('extra', [
    {'expression': '(minuend-subtrahend)/100000000'}, {'scale': 1e-8}, {'divisor': 100000000},
    {'rounding': 'ROUND_DOWN'}, {'inputs': {}}, {'display_precision': True},
    {'display_precision': -1}, {'display_precision': 19}, {'display_precision': 2.0},
    {'output_unit': None}, {'output_unit': ''}, {'minuend': {'fact_id': 'F1', 'value': 123}},
    {'subtrahend': {'data_id': 'D1'}}, {'minuend': 'F1'}, {'minuend': {'fact_id': False}}])
def test_manual_scaling_and_undeclared_or_malformed_fields_are_rejected_before_storage(bound_decimal_pipeline, extra):
    env, ctx, facts, _ = bound_decimal_pipeline
    result = _call(ctx, _args(facts, **extra))
    assert result['ok'] is False and result['error']['code'] == 'invalid_params', result
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM calculations').fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['cancelled', 'finished', 'deadline', 'foreign_job', 'pending', 'changed_evidence'])
def test_difference_never_persists_after_cancellation_or_with_untrusted_facts(bound_decimal_pipeline, failure):
    env, ctx, facts, _ = bound_decimal_pipeline
    with db_conn(env.db_path) as conn:
        if failure == 'cancelled':
            conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (ctx.job_id,))
        elif failure == 'finished':
            conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (ctx.job_id,))
        elif failure == 'foreign_job':
            conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES ('Jother','其他任务','[]','running',?)", (utcnow_iso(),))
        elif failure == 'pending':
            conn.execute("UPDATE financial_facts SET status='pending' WHERE id=?", (facts['2024']['fact_id'],))
        elif failure == 'changed_evidence':
            conn.execute("UPDATE chunks SET text=text || '变更' WHERE id=320")
    if failure == 'deadline':
        ctx.deadline = time.monotonic() - 1
    if failure == 'foreign_job':
        ctx = ToolContext(env.db_path, 'Jother', [], 20)
    result = _call(ctx, _args(facts, output_unit='亿元'))
    assert not result['ok'], result
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM calculations').fetchone()[0] == 0


@pytest.fixture
def plain_facts(env):
    with db_conn(env.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,mode,created_at) VALUES "
                     "('Joperation','两期同指标差额','[]','running','materials',?)", (utcnow_iso(),))
    ctx = ToolContext(env.db_path, 'Joperation', [], 20)

    def register(year, *, entity='测试股份有限公司', metric='营业收入', scope='合并', raw='100.25',
                 currency='CNY', unit='元', half_year=False):
        start, end = f'{year}-01-01', f'{year}-06-30' if half_year else f'{year}-12-31'
        period = f'{year}年上半年（{start}至{end}）' if half_year else f'{year}年'
        display_unit = ('人民币' + unit) if currency == 'CNY' else unit
        text = f'{entity}{period}{scope}{metric}{raw}{display_unit}。'
        source = ingest_upload(env.db_path, entity + str(year) + '.txt', text.encode(), max_bytes=10000)
        with db_conn(env.db_path) as conn:
            seed_job_sources(conn, ctx.job_id, [source['source_id']])
            chunk = conn.execute('SELECT * FROM chunks WHERE source_id=?', (source['source_id'],)).fetchone()
        result = run_tool(ctx, 'register_financial_fact', json.dumps({
            'entity': entity, 'metric': metric, 'period_start': start, 'period_end': end,
            'raw_number': raw, 'unit': unit, 'currency': currency,
            'citation': {'source_id': source['source_id'], 'chunk_id': chunk['id'], 'excerpt': text}}, ensure_ascii=False))
        assert result['ok'] and result['status'] == 'verified', result
        return result
    return ctx, register


@pytest.mark.parametrize('change,fragment', [
    ({'entity': '另一个股份有限公司'}, '实体'), ({'metric': '净利润'}, '指标'),
    ({'currency': 'USD', 'unit': '美元'}, '币种'), ({'unit': '万元'}, '原单位'),
    ({'scope': '母公司'}, '范围'), ({'scope': ''}, '范围'), ({'half_year': True}, '期间')])
def test_individually_verified_facts_still_require_comparable_dimensions(env, plain_facts, change, fragment):
    ctx, register = plain_facts
    current = register('2024', raw='123.45')
    previous = register('2023', **change)
    result = _call(ctx, _args({'2024': current, '2023': previous}))
    assert not result['ok'] and result['error']['code'] == 'incomparable_facts', result
    assert fragment in result['error']['message']
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM calculations').fetchone()[0] == 0


def test_verified_negative_original_and_leap_year_duration_remain_exact(plain_facts):
    ctx, register = plain_facts
    current, previous = register('2024', raw='（100.25）'), register('2023', raw='20.15')
    result = _call(ctx, _args({'2024': current, '2023': previous}))
    assert result['ok'] and result['result'] == '-120.40'
    assert result['operation_contract']['period_kind'] == 'duration'


def test_bounded_chat_exposes_fact_registration_and_standard_operation_but_research_policy_still_blocks(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    research_names = {schema['function']['name'] for schema in get_tool_schemas(ctx)}
    chat_names = {schema['function']['name'] for schema in tool_schemas(ctx, None, {})}
    required_names = {schema['function']['name'] for schema in tool_schemas(ctx, None, {'requires_research': True})}
    assert {'calculate', 'calculate_difference', 'register_financial_fact'} <= research_names & chat_names
    assert not {'calculate_difference', 'register_financial_fact'} & required_names
    callbacks = []
    with db_conn(env.db_path) as conn:
        result = execute_tool(conn, ctx, None, 'calculate_difference', json.dumps(_args(facts)),
                              {'policy': {'requires_research': True}}, 0, lambda: callbacks.append('guard'))
    assert not result['ok'] and result['error']['code'] == 'use_financial_research'
    assert callbacks == ['guard']


def test_bounded_chat_standard_operation_runs_through_existing_pre_and_post_guards(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    callbacks = []
    with db_conn(env.db_path) as conn:
        result = execute_tool(conn, ctx, None, 'calculate_difference', json.dumps(_args(facts, output_unit='亿元')),
                              {'policy': {}}, 0, lambda: callbacks.append('guard'))
    assert result['ok'] and callbacks == ['guard', 'guard']
