import copy
import hashlib
import json

import pytest

from app.agent.context import encoded
from app.agent.presentation import evidence_preview
from evals.visibility import context_visibility


def fixture_trace(visible):
    args = {'source_id': 'S1', 'chunk_id': 7, 'context': 0}
    return [
        {'kind': 'model_response', 'job_id': 'J1', 'message': {'tool_calls': [
            {'id': 'read', 'function': {'name': 'read_source', 'arguments': json.dumps(args)}}]}},
        {'kind': 'model_request', 'job_id': 'J1', 'request_id': 1, 'payload': {'messages': [
            {'role': 'tool', 'name': 'read_source', 'tool_call_id': 'read', 'content': json.dumps(visible)}]}},
        {'kind': 'model_request', 'job_id': 'judge:x', 'payload': {'messages': [
            {'role': 'user', 'content': '营业收入 123 元'}]}},
    ]


def test_stored_evidence_is_distinct_from_model_visible_body():
    gold = {'evidence_sets': [[{'anchor_id': 'row', 'document_id': 'd', 'page': 3,
                              'tokens': ['营业收入', '123']}]], 'financial_facts': [{'value': '123'}]}
    raw = {'ok': True, 'source_id': 'S1', 'chunks': [
        {'chunk_id': 7, 'page': 3, 'text': '营业收入 123 元'}]}
    artifact = {'chunks': {'7': {'source_id': 'S1', 'page': 3, 'text': '营业收入 123 元'}},
        'events': [{'phase': 'tool', 'name': 'read_source', 'job_id': 'J1',
                    'detail_json': json.dumps({'result': raw})}]}
    hidden = {'ok': True, 'preview': {'chunks': [{'chunk_id': 7, 'page': 3, 'metadata': {'text': '营业收入 123'}}]},
              'stored_result': {'value': raw}}
    result = context_visibility(fixture_trace(hidden), artifact, gold, {'d': 'S1'})
    assert result['read_source_raw_return_evidence']['complete']
    assert result['actual_context_best_snapshot']['recall'] == 0
    assert result['first_target_read']['all_target_values_visible'] is False
    visible = context_visibility(fixture_trace(raw), artifact, gold, {'d': 'S1'})
    assert visible['actual_context_best_snapshot']['complete']
    assert visible['first_target_read']['all_target_values_visible']
    wrong = {**raw, 'source_id': 'wrong'}
    assert not context_visibility(fixture_trace(wrong), artifact, gold,
                                  {'d': 'S1'})['actual_context_best_snapshot']['complete']


def sample():
    gold = {'evidence_sets': [[{'anchor_id': 'row', 'document_id': 'd', 'page': 3,
                              'tokens': ['营业收入', '123']}]], 'financial_facts': [{'value': '123'}]}
    raw = {'ok': True, 'source_id': 'S1', 'anchor_chunk_id': 7, 'chunks': [
        {'chunk_id': 7, 'page': 3, 'text': '营业收入 123 元'}]}
    artifact = {'chunks': {'7': {'source_id': 'S1', 'page': 3, 'text': '营业收入 123 元'},
                           '8': {'source_id': 'S2', 'page': 9, 'text': '其他材料'}},
        'events': [{'phase': 'tool', 'name': 'read_source', 'job_id': 'J1',
                    'detail_json': json.dumps({'result': raw})}]}
    return gold, raw, artifact


def tool_trace(name, arguments, value, *, job='J1', call='read', request=1):
    return [
        {'kind': 'model_response', 'job_id': job, 'message': {'tool_calls': [
            {'id': call, 'function': {'name': name, 'arguments': json.dumps(arguments)}}]}},
        {'kind': 'model_request', 'job_id': job, 'request_id': request, 'payload': {'messages': [
            {'role': 'tool', 'name': name, 'tool_call_id': call, 'content': json.dumps(value)}]}},
    ]


def stored_read(raw, path='/chunks/0/text', *, job='J1', source_tool='read_source', value=None):
    digest = hashlib.sha256(encoded(raw).encode()).hexdigest()
    handle = 'TR' + hashlib.sha256((job + ':' + digest).encode()).hexdigest()[:30]
    args = {'result_id': handle, 'path': path}
    result = {'ok': True, 'result_id': handle, 'path': path, 'source_tool': source_tool,
              'sha256': digest, 'value': raw['chunks'][0]['text'] if value is None else value}
    return args, result


@pytest.mark.parametrize('tool', ['calculate', 'get_financial_research_result', 'unknown'])
def test_non_document_tool_fields_never_become_original_evidence(tool):
    gold, raw, artifact = sample()
    value = {'ok': True, 'source_id': 'S1', 'chunk_id': 7, 'page': 3, 'text': '营业收入 123 元'}
    result = context_visibility(tool_trace(tool, {}, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['recall'] == 0


@pytest.mark.parametrize('arguments', [[], ['bad'], True, 3, 'invalid', {'source_id': ['S1']},
                                      {'source_id': 'S1', 'context': True}, {'source_id': 'S1', 'page': -1}])
def test_invalid_tool_arguments_and_failed_results_are_not_first_success(arguments):
    gold, raw, artifact = sample()
    value = {'ok': False, 'error': {'code': 'invalid_params'}, 'source_id': 'S1',
             'chunk_id': 7, 'page': 3, 'text': '营业收入 123 元'}
    result = context_visibility(tool_trace('read_source', arguments, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['recall'] == 0
    assert result['first_target_read'] is None and result['read_observations'] == []


@pytest.mark.parametrize('change', [{'chunk_id': 8}, {'page': 9}, {'source_id': 'S2'}])
def test_chunk_identity_must_match_both_original_source_and_page(change):
    gold, raw, artifact = sample()
    value = {'ok': True, 'source_id': 'S1', 'chunks': [dict(raw['chunks'][0], **change)]}
    result = context_visibility(fixture_trace(value), artifact, gold, {'d': 'S1', 'other': 'S2'})
    assert result['actual_context_best_snapshot']['recall'] == 0


@pytest.mark.parametrize('change', ['unknown_handle', 'wrong_job', 'failed', 'wrong_sha', 'wrong_source_tool'])
def test_scalar_reread_requires_success_and_matching_same_job_original_handle(change):
    gold, raw, artifact = sample()
    args, value = stored_read(raw)
    if change == 'unknown_handle':
        args['result_id'] = value['result_id'] = 'TR' + '0' * 30
    elif change == 'wrong_job':
        artifact['events'][0]['job_id'] = 'J2'
    elif change == 'failed':
        value['ok'] = False
    elif change == 'wrong_sha':
        value['sha256'] = 'wrong'
    else:
        value['source_tool'] = 'calculate'
    value['source_location'] = {'source_id': 'S1', 'page': 3, 'chunk_id': 7}
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['recall'] == 0


@pytest.mark.parametrize('path', ['/chunks/0/metadata/note', '/chunks/-1/text', '/chunks/99/text',
                                  '/chunks/0/source_name', '/preview/chunks/0/text', '/chunks~2/0/text', 3])
def test_only_valid_original_body_pointer_paths_can_attribute_scalar_text(path):
    gold, raw, artifact = sample()
    args, value = stored_read(raw, path)
    value['source_location'] = {'source_id': 'S1', 'page': 3, 'chunk_id': 7}
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['recall'] == 0


def test_valid_scalar_original_body_reread_is_attributed_without_advisory_metadata():
    gold, raw, artifact = sample()
    args, value = stored_read(raw)
    value['source_location'] = {'source_id': 'wrong', 'page': 999, 'chunk_id': 8}
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['complete']


def test_object_reread_cannot_replace_the_chunk_selected_by_its_original_pointer():
    gold, raw, artifact = sample()
    args, value = stored_read(raw, '/chunks/0', value={
        'source_id': 'S2', 'page': 9, 'chunk_id': 8, 'text': '营业收入 123 元'})
    gold['evidence_sets'][0][0].update(document_id='other', page=9)
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold,
                                {'d': 'S1', 'other': 'S2'})
    assert result['actual_context_best_snapshot']['recall'] == 0


def test_search_snippet_scalar_reread_uses_its_original_result_identity():
    gold, raw, artifact = sample()
    search = {'ok': True, 'results': [{'source_id': 'S1', 'chunk_id': 7, 'page': 3,
                                      'snippet': '营业收入 123 元'}]}
    artifact['events'] = [{'phase': 'tool', 'name': 'search_documents', 'job_id': 'J1',
                           'detail_json': json.dumps({'result': search})}]
    args, value = stored_read(raw, '/results/0/snippet', source_tool='search_documents')
    digest = hashlib.sha256(encoded(search).encode()).hexdigest()
    args['result_id'] = value['result_id'] = 'TR' + hashlib.sha256(('J1:' + digest).encode()).hexdigest()[:30]
    value['sha256'] = digest
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['complete']


def test_first_sent_observation_is_not_replaced_by_later_same_call_snapshot():
    gold, raw, artifact = sample()
    hidden = {'ok': True, 'stored_result': {'result_id': 'TRhidden'}}
    trace = fixture_trace(hidden)[:2]
    trace.append(tool_trace('read_source', {'source_id': 'S1', 'chunk_id': 7}, raw, request=2)[1])
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    first = result['first_target_read']
    assert first['request_id_first_sent'] == 1 and first['request_id_first_visible'] == 2
    assert first['all_target_values_visible'] is False
    assert len(result['read_observations']) == 1 and result['actual_context_best_snapshot']['complete']


def test_first_successful_page_read_includes_gold_number_in_returned_context_chunk():
    gold, raw, artifact = sample()
    artifact['chunks']['6'] = {'source_id': 'S1', 'page': 3, 'text': '表格之前的文字'}
    raw['chunks'].insert(0, {'chunk_id': 6, 'page': 3, 'text': '表格之前的文字'})
    raw['anchor_chunk_id'] = 6
    artifact['events'][0]['detail_json'] = json.dumps({'result': raw})
    trace = tool_trace('read_source', {'source_id': 'S1', 'page': 3, 'context': 1}, raw)
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['first_target_read']['target_values'] == ['123']
    assert result['first_target_read']['all_target_values_visible']


def test_failed_read_does_not_claim_first_success_even_if_it_has_valid_arguments():
    gold, raw, artifact = sample()
    args = {'source_id': 'S1', 'chunk_id': 7}
    failure = {'ok': False, 'error': {'code': 'read_budget_exceeded'}}
    artifact['events'].insert(0, {'phase': 'tool', 'name': 'read_source', 'job_id': 'J1',
                                'detail_json': json.dumps({'result': failure})})
    trace = tool_trace('read_source', args, failure, call='failed')
    trace.extend(tool_trace('read_source', args, raw, call='success', request=2))
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['first_target_read']['tool_call_id'] == 'success'
    assert result['first_target_read']['request_id_first_sent'] == 2


def table_sample():
    gold, raw, artifact = sample()
    gold['evidence_sets'][0][0]['tokens'] = ['营业收入', '123', '2024', '单位：千元', 'CNY']
    raw['chunks'][0]['text'] = '营业收入 123'
    artifact['chunks']['7']['text'] = '营业收入 123'
    raw['chunks'][0]['metadata'] = {'tables': [{'table_id': 'T3', 'page': 3,
        'unit': '千元', 'currency': 'CNY', 'headers': [{'cell_id': 'h1', 'page': 3, 'text': '2024'}]}]}
    artifact['events'][0]['detail_json'] = json.dumps({'result': raw})
    return gold, raw, artifact


def test_actual_presentation_schema_counts_shown_headers_unit_and_currency_on_original_page():
    gold, raw, artifact = table_sample()
    projected = {'ok': True, 'preview': evidence_preview(raw, 5000), 'stored_result': {'value': raw}}
    result = context_visibility(fixture_trace(projected), artifact, gold, {'d': 'S1'})
    assert projected['preview']['chunks'][0]['table_context'][0]['headers'][0]['text'] == '2024'
    assert result['actual_context_best_snapshot']['complete']
    hidden = copy.deepcopy(projected)
    hidden['preview']['chunks'][0].pop('table_context')
    assert not context_visibility(fixture_trace(hidden), artifact, gold,
                                  {'d': 'S1'})['actual_context_best_snapshot']['complete']


@pytest.mark.parametrize('foreign', ['header', 'table'])
def test_neighbor_page_table_or_header_is_not_relabelled_as_current_page(foreign):
    gold, raw, artifact = table_sample()
    projected = {'ok': True, 'preview': evidence_preview(raw, 5000)}
    table = projected['preview']['chunks'][0]['table_context'][0]
    if foreign == 'header':
        table['headers'][0]['page'] = 2
    else:
        table['page'] = 2
    assert not context_visibility(fixture_trace(projected), artifact, gold,
                                  {'d': 'S1'})['actual_context_best_snapshot']['complete']


def test_gold_and_judge_and_assistant_text_do_not_supply_model_evidence():
    gold, raw, artifact = sample()
    raw_text = json.dumps(raw)
    trace = [{'kind': 'model_request', 'job_id': 'J1', 'request_id': 1, 'payload': {'messages': [
        {'role': 'user', 'content': raw_text}, {'role': 'assistant', 'content': raw_text},
        {'role': 'system', 'content': raw_text}]}},
        *tool_trace('read_source', {'source_id': 'S1', 'chunk_id': 7}, raw, job='judge:case')]
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['recall'] == 0
    assert len(result['requests']) == 1


def stored_row(raw, *, job='J1', tool='read_source'):
    payload = encoded(raw)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    handle = 'TR' + hashlib.sha256((job + ':' + digest).encode()).hexdigest()[:30]
    return {'result_id': handle, 'job_id': job, 'tool_name': tool,
            'payload_json': payload, 'sha256': digest}


def summary_event(tool, call='read', *, job='J1'):
    return {'phase': 'tool', 'name': tool, 'job_id': job, 'detail_json': json.dumps({
        'tool_call_id': call, 'ok': True, 'args': '{}', 'source_ids': [], 'data_ids': []})}


def test_summary_only_successful_read_is_unknown_instead_of_measured_zero():
    gold, raw, artifact = sample()
    artifact['events'] = [summary_event('read_source')]
    value = {'ok': True, 'preview': raw, 'context_truncated': True,
             'stored_result': {'result_id': 'TR' + '0' * 30}}
    result = context_visibility(fixture_trace(value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['complete']
    assert result['read_source_raw_return_evidence']['recall'] is None
    assert result['read_source_raw_return_evidence']['complete'] is None
    assert result['observability']['read_source']['status'] == 'unknown'
    assert result['observability']['read_source']['coverage'] == 0


def test_verified_stored_read_restores_raw_stage_and_first_observation_once():
    gold, raw, artifact = sample()
    row = stored_row(raw)
    artifact['tool_payloads'] = [row]
    artifact['events'] = [summary_event('read_source')]
    value = {'ok': True, 'preview': raw, 'context_truncated': True,
             'stored_result': {'result_id': row['result_id'], 'sha256': row['sha256']}}
    trace = fixture_trace(value)[:2]
    trace.append(tool_trace('read_source', {'source_id': 'S1', 'chunk_id': 7}, value, request=2)[1])
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['read_source_raw_return_evidence']['complete']
    assert result['observability']['read_source'] == {
        'status': 'complete', 'successful_calls': 1, 'full_raw_calls': 1,
        'available_raw_calls': 1, 'coverage': 1, 'missing_calls': []}
    assert result['observability']['stored_payloads']['valid_rows'] == 1
    assert len(result['read_observations']) == 1
    assert result['first_target_read']['all_target_values_visible']


@pytest.mark.parametrize('change', ['sha', 'handle', 'job', 'tool', 'payload'])
def test_invalid_stored_payload_row_cannot_restore_raw_evidence(change):
    gold, raw, artifact = sample()
    row = stored_row(raw)
    original_handle = row['result_id']
    if change == 'sha':
        row['sha256'] = 'wrong'
    elif change == 'handle':
        row['result_id'] = 'TR' + '0' * 30
    elif change == 'job':
        row['job_id'] = 'foreign-job'
    elif change == 'tool':
        row['tool_name'] = 'calculate'
    else:
        row['payload_json'] = encoded({'ok': True, 'chunks': []})
    artifact['events'] = [summary_event('read_source')]
    artifact['tool_payloads'] = [row]
    value = {'ok': True, 'preview': raw, 'context_truncated': True,
             'stored_result': {'result_id': original_handle}}
    result = context_visibility(fixture_trace(value), artifact, gold, {'d': 'S1'})
    assert result['read_source_raw_return_evidence']['recall'] is None
    assert result['observability']['stored_payloads']['rejected_rows'] == 1
    assert result['actual_context_best_snapshot']['complete']


def test_full_search_message_restores_search_stage_without_full_event_payload():
    gold, raw, artifact = sample()
    search = {'ok': True, 'total': 1, 'results': [{'source_id': 'S1', 'chunk_id': 7,
                                                'page': 3, 'snippet': '营业收入 123 元'}]}
    artifact['events'] = [summary_event('search_documents', 'search')]
    trace = tool_trace('search_documents', {'query': '营业收入'}, search, call='search')
    trace.append(trace[-1])
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['search_hit_full_chunk_evidence']['complete']
    assert result['observability']['search_documents']['full_raw_calls'] == 1
    assert result['observability']['search_documents']['coverage'] == 1


def test_partial_search_has_explicit_unknown_total_and_observed_lower_bound():
    gold, raw, artifact = sample()
    search = {'ok': True, 'total': 2, 'results': [{'source_id': 'S1', 'chunk_id': 7,
                                                'page': 3, 'snippet': '营业收入 123 元'}]}
    artifact['events'] = [summary_event('search_documents', 'search')]
    trace = tool_trace('search_documents', {'query': '营业收入'}, search, call='search')
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    stage = result['search_hit_full_chunk_evidence']
    assert stage['recall'] is None and stage['complete'] is None
    assert stage['observed_lower_bound']['complete']
    assert result['observability']['search_documents']['status'] == 'partial'


def test_one_missing_successful_call_makes_raw_stage_partial_not_zero():
    gold, raw, artifact = sample()
    artifact['events'] = [summary_event('read_source'), summary_event('read_source', 'other')]
    trace = fixture_trace(raw)[:2]
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['read_source_raw_return_evidence']['recall'] is None
    observation = result['observability']['read_source']
    assert observation['status'] == 'partial' and observation['coverage'] == 0.5
    assert observation['missing_calls'] == [{'job_id': 'J1', 'tool_call_id': 'other'}]


def test_stored_payloads_allow_valid_scalar_rereads_without_full_result_events():
    gold, raw, artifact = sample()
    artifact['events'] = [summary_event('read_source')]
    artifact['tool_payloads'] = [stored_row(raw)]
    args, value = stored_read(raw)
    result = context_visibility(tool_trace('read_tool_result', args, value), artifact, gold, {'d': 'S1'})
    assert result['actual_context_best_snapshot']['complete']
    assert result['observability']['stored_payloads']['valid_rows'] == 1


def test_summary_only_call_cannot_consume_a_later_calls_full_event():
    gold, raw, artifact = sample()
    artifact['events'].insert(0, summary_event('read_source', 'first'))
    hidden = {'ok': True, 'context_truncated': True, 'stored_result': {'result_id': 'TR' + '0' * 30}}
    args = {'source_id': 'S1', 'chunk_id': 7}
    trace = tool_trace('read_source', args, hidden, call='first')
    trace.extend(tool_trace('read_source', args, raw, call='second', request=2))
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    observation = result['observability']['read_source']
    assert observation['successful_calls'] == 2 and observation['full_raw_calls'] == 1
    assert observation['status'] == 'partial' and observation['coverage'] == 0.5
def test_same_chunk_with_a_different_context_is_still_a_target_reread():
    raw = {'ok': True, 'source_id': 'S1', 'chunks': [{'chunk_id': 7, 'page': 3, 'text': '营业收入 123 元'}]}
    artifact = {'chunks': {'7': {'source_id': 'S1', 'page': 3, 'text': '营业收入 123 元'}},
        'events': [{'phase': 'tool', 'name': 'read_source', 'job_id': 'J1',
                    'detail_json': json.dumps({'result': raw})} for _ in range(2)]}
    gold = {'evidence_sets': [[{'anchor_id': 'row', 'document_id': 'd', 'page': 3,
                              'tokens': ['营业收入', '123']}]], 'financial_facts': [{'value': '123'}]}
    trace = fixture_trace(raw)
    trace.extend([
        {'kind': 'model_response', 'job_id': 'J1', 'message': {'tool_calls': [
            {'id': 'read-again', 'function': {'name': 'read_source', 'arguments': json.dumps(
                {'source_id': 'S1', 'chunk_id': 7, 'context': 1})}}]}},
        {'kind': 'model_request', 'job_id': 'J1', 'request_id': 3, 'payload': {'messages': [
            {'role': 'tool', 'name': 'read_source', 'tool_call_id': 'read-again', 'content': json.dumps(raw)}]}},
    ])
    result = context_visibility(trace, artifact, gold, {'d': 'S1'})
    assert result['read_source'] == {'calls': 2, 'exact_repeats': 0, 'same_target_repeats': 1}

