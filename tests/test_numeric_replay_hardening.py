"""Malformed persisted records and public tool display limits fail closed.

Offline tests use a saved public document parser fixture through the existing
fact/calculate pipeline. They do not call a model or alter saved trial results.
"""
import copy
import json

import pytest

from app.agent.tools import run_tool
from app.agent.numeric_chain import matches_value
from app.db import db_conn, utcnow_iso
from test_numeric_decimal_pipeline import bound_decimal_pipeline, calculate, verified


@pytest.mark.parametrize('column,bad_json', [
    ('result_metadata_json', '[]'), ('result_metadata_json', 'null'),
    ('result_metadata_json', '"bad"'), ('result_metadata_json', '{'),
    ('inputs_json', '[]'), ('inputs_json', 'null'),
    ('input_evidence_json', '[]'), ('input_evidence_json', 'true'),
])
def test_bad_persisted_object_shapes_return_failed_without_raising(bound_decimal_pipeline, column, bad_json):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    with db_conn(env.db_path) as conn:
        # column comes only from the fixed parameter list above.
        conn.execute(f'UPDATE calculations SET {column}=? WHERE id=?', (bad_json, calculation['calc_id']))
    status, reason, record = verified(ctx, calculation['calc_id'])
    assert status == 'failed' and reason and record is None


@pytest.mark.parametrize('conversion', [[], 'not-an-object', True, {'to_unit': []}, {}])
def test_malformed_conversion_metadata_is_not_interpreted_as_options(bound_decimal_pipeline, conversion):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    metadata = copy.deepcopy(calculation['result_metadata'])
    metadata['conversion'] = conversion
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE calculations SET result_metadata_json=? WHERE id=?',
                     (json.dumps(metadata), calculation['calc_id']))
    assert verified(ctx, calculation['calc_id'])[0] == 'failed'


@pytest.mark.parametrize('options', [
    {'display_precision': 19}, {'display_precision': 28}, {'display_precision': True},
    {'display_precision': None}, {'rounding': 'ROUND_CEILING'}, {'rounding': 'ROUND_FLOOR'},
    {'rounding': 'ROUND_HALF_DOWN'}, {'rounding': 'ROUND_UP'}, {'rounding': 'ROUND_05UP'},
    {'rounding': []}, {'rounding': None},
])
def test_tool_enforces_its_public_display_contract_before_storage(bound_decimal_pipeline, options):
    env, ctx, facts, _ = bound_decimal_pipeline
    result = calculate(ctx, facts, output_unit='亿元', **options)
    assert not result['ok'] and result['error']['code'] == 'invalid_params'
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM calculations WHERE job_id=?', (ctx.job_id,)).fetchone()[0] == 0


@pytest.mark.parametrize('field,value', [('currency', 'USD'), ('operation_currency', 'USD'),
                                        ('display_precision', 20), ('rounding', 'ROUND_CEILING')])
def test_result_currency_and_display_contract_tampering_are_rejected(bound_decimal_pipeline, field, value):
    env, ctx, facts, _ = bound_decimal_pipeline
    calculation = calculate(ctx, facts, output_unit='亿元', display_precision=2)
    metadata = copy.deepcopy(calculation['result_metadata'])
    metadata[field] = value
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE calculations SET result_metadata_json=? WHERE id=?',
                     (json.dumps(metadata), calculation['calc_id']))
    assert verified(ctx, calculation['calc_id'])[0] == 'failed'


def test_exact_legacy_result_replays_against_exact_document_facts_without_rewriting_history(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    inputs = '{"current":{"value":170899152276.34,"unit":"元"},"previous":{"value":147693604994.14,"unit":"元"}}'
    evidence = {'current': {'fact_id': facts['2024']['fact_id']},
                'previous': {'fact_id': facts['2023']['fact_id']}}
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO calculations(id,job_id,expression,inputs_json,result,unit,created_at,input_evidence_json) '
                     "VALUES ('Clegacy_exact',?,'current-previous',?,'23205547282.20','元',?,?)",
                     (ctx.job_id, inputs, utcnow_iso(), json.dumps(evidence)))
        before = dict(conn.execute("SELECT * FROM calculations WHERE id='Clegacy_exact'").fetchone())
    status, reason, record = verified(ctx, 'Clegacy_exact')
    assert status == 'verified', reason
    assert record['numeric_version'] == 'legacy-float-v1' and record['currency'] == 'CNY'
    # Exactness is independently established by the original value_text facts;
    # this is not a claim that an old supplier float's source digits were restored.
    assert {item['value_text'] for item in record['input_records']} == {'170899152276.34', '147693604994.14'}
    with db_conn(env.db_path) as conn:
        assert dict(conn.execute("SELECT * FROM calculations WHERE id='Clegacy_exact'").fetchone()) == before


def test_legacy_explicit_wrong_input_currency_is_not_silently_discarded(bound_decimal_pipeline):
    env, ctx, facts, _ = bound_decimal_pipeline
    inputs = {'current': {'value': '170899152276.34', 'unit': '元', 'currency': 'USD'}}
    with db_conn(env.db_path) as conn:
        conn.execute('INSERT INTO calculations(id,job_id,expression,inputs_json,result,unit,created_at,input_evidence_json) '
                     "VALUES ('Clegacy_currency',?,'current',?,'170899152276.34','元',?,?)",
                     (ctx.job_id, json.dumps(inputs), utcnow_iso(),
                      json.dumps({'current': {'fact_id': facts['2024']['fact_id']}})))
    assert verified(ctx, 'Clegacy_currency')[0] == 'failed'


@pytest.mark.parametrize('unit,currency', [('元', 'USD'), ('USD', 'CNY')])
def test_exact_same_number_does_not_hide_source_currency_unit_conflict(unit, currency):
    assert not matches_value('100', unit, {'value': '100', 'value_text': '100',
                                         'unit': unit, 'currency': currency})
