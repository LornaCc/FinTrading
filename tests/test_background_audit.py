"""Software-only fixtures for the saved-trial auditor; no model calls."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from evals.background_audit import audit_background, ledger_audit, main, tool_observations


ROOT = Path(__file__).resolve().parents[1]
GOLD = json.loads((ROOT / 'evals/versions/agent-repair-v2/agent-gold.json').read_text())['background-v2-001']


@pytest.fixture
def saved_trial():
    """Explicit synthetic test double, never persisted as a real trial result."""
    excerpt = '其中：营业收入 | 170,899,152,276.34 | 147,693,604,994.14'
    source = {'source_id': 'S1', 'chunk_id': 320, 'page': 63, 'excerpt': excerpt}
    cells = [{'cell_id': 'r3c1', 'row': 3, 'column': 1, 'text': '其中：营业收入'}]
    cells.extend({'cell_id': 'r3c' + str(i), 'row': 3, 'column': i, 'value_text': f['value']}
                 for i, f in enumerate(GOLD['financial_facts'], 2))
    table = {'table_id': 'T1', 'page': 63, 'caption': '合并利润表 2024 年 1—12 月', 'unit': '元',
             'currency': 'CNY', 'headers': [{'column': 2, 'text': '2024年度'}, {'column': 3, 'text': '2023年度'}], 'cells': cells}
    metadata = {'content_sha256': GOLD['evidence_sets'][0][0]['raw_sha256'], 'tables': [table]}
    artifact = {'jobs': [{'id': 'main', 'mode': 'chat', 'status': 'succeeded'},
                         {'id': 'child', 'mode': 'materials', 'status': 'succeeded'}],
                'chunks': {'320': {'id': 320, 'source_id': 'S1', 'page': 63, 'text': excerpt,
                                   'metadata_json': json.dumps(metadata, ensure_ascii=False)}},
                'events': [], 'calculations': [], 'messages': []}
    trace = [{'kind': 'child_created', 'parent_id': 'main', 'job_id': 'child'}]
    calls, results = [], []

    def tool(name, args, result, job='child'):
        identity = str(len(calls))
        calls.append({'id': identity, 'function': {'name': name, 'arguments': json.dumps(args, ensure_ascii=False)}})
        trace.append({'kind': 'model_response', 'job_id': job, 'message': {'tool_calls': [calls[-1]]}})
        results.append({'role': 'tool', 'tool_call_id': identity, 'name': name, 'content': json.dumps(result, ensure_ascii=False)})
        trace.append({'kind': 'model_request', 'request_id': len(results)-1, 'job_id': job,
                      'payload': {'messages': results.copy(), 'max_tokens': 100, 'temperature': 0.2}})

    tool('start_financial_research', {'question': 'fixed test question'}, {'ok': True, 'job_id': 'child'}, job='main')
    claims = []
    for i, fact in enumerate(GOLD['financial_facts'], 2):
        args = {k: fact[k] for k in ('entity', 'metric', 'unit', 'currency')}
        args.update(raw_number=fact['value'], period_start=fact['period'] + '-01-01',
                    period_end=fact['period'] + '-12-31', citation=source, cell={'table_id': 'T1', 'cell_id': 'r3c' + str(i)})
        tool('register_financial_fact', args, {'ok': True, 'status': 'verified', 'fact_id': 'F' + fact['period'],
                                             'value_text': fact['value'], 'unit': '元'})
        claims.append({**{k: v for k, v in args.items() if k not in {'raw_number', 'citation', 'cell'}},
                       'claim_id': fact['period'], 'text': '原始营业收入', 'value': fact['value'],
                       'fact_id': 'F' + fact['period'], 'citations': [copy.deepcopy(source)]})
    meta = {'value': '232.055472822', 'exact_value': '232.055472822', 'operation_result': '23205547282.20',
            'operation_unit': '元', 'currency': 'CNY', 'operation_currency': 'CNY', 'precision_status': 'exact',
            'display_precision': 2, 'display_value': '232.06', 'display_unit': '亿元', 'rounding': 'ROUND_HALF_UP',
            'conversion': {'kind': 'amount_scale', 'from_unit': '元', 'to_unit': '亿元', 'currency': 'CNY',
                           'factor': '0.00000001', 'input_value': '23205547282.20', 'output_value': '232.055472822'}}
    calc = {'id': 'C1', 'job_id': 'child', 'expression': 'current - previous', 'unit': '亿元', 'result': '232.055472822',
            'numeric_version': 'decimal-calc-v3', 'result_metadata_json': json.dumps(meta),
            'inputs_json': json.dumps({'current': {'value': GOLD['financial_facts'][0]['value'], 'unit': '元', 'currency': 'CNY'},
                                      'previous': {'value': GOLD['financial_facts'][1]['value'], 'unit': '元', 'currency': 'CNY'}}),
            'input_evidence_json': json.dumps({'current': {'fact_id': 'F2024'}, 'previous': {'fact_id': 'F2023'}})}
    artifact['calculations'] = [calc]
    claims.append({'claim_id': 'delta', 'type': 'calculation', 'text': '差额232.06亿元',
                   'value': '232.06', 'unit': '亿元', 'calc_id': 'C1'})
    artifact['jobs'][1]['report'] = {'schema_version': '3', 'claims': claims,
                                    'comparison': {'headers': ['差额'], 'rows': [[{'value': '232.06', 'unit': '亿元', 'claim_id': 'delta'}]]}}
    artifact['jobs'][1]['verification'] = {'all_checks_passed': True, 'semantic_review': {
        'status': 'completed', 'total_visible_claims': 2, 'missing_indices': [],
        'checks': [{'finding_index': i, 'status': 'supports'} for i in (1, 2)]}}
    records = []
    for request in (r for r in trace if r.get('kind') == 'model_request'):
        identity = request['request_id']
        records.append({'request_id': identity, 'attempt_ticket': 'test-only:' + str(identity),
                        'job_id': request['job_id'], 'phase': 'main' if request['job_id'] == 'main' else 'research',
                        'status': 'known', 'input_reserved': 50000, 'output_reserved': 100,
                        'input_charged': 1000, 'output_charged': 10, 'prompt_tokens': 1000, 'completion_tokens': 10,
                        'payload_sha256': hashlib.sha256(json.dumps(request['payload'], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()})
    ledger = {'campaign_id': 'test-only', 'records': records, 'limits': {
        'max_requests': 30, 'max_input_tokens': 1000000, 'max_output_tokens': 100000},
        'phase_quotas': {'main': 3, 'research': 18}, 'breached': False}
    return artifact, trace, ledger


def audit(trial):
    return audit_background(*trial, GOLD)


def test_independent_canonical_and_bound_report_pass_without_readback(saved_trial):
    result = audit(saved_trial)
    assert result['acceptance']['quality_status'] == 'pass'
    assert result['canonical']['difference_yuan'] == '23205547282.20'
    assert result['canonical']['difference_yi_exact'] == '232.055472822'
    assert result['canonical']['difference_yi_display'] == '232.06'
    assert result['phases']['readback']['status'] == 'not_observed'
    assert result['fact_observations'][0]['page'] == 63
    assert result['model_calls'] == result['external_requests'] == 0


def test_succeeded_and_production_pass_do_not_replace_numeric_acceptance(saved_trial):
    saved_trial[0]['jobs'][1]['report']['claims'][-1]['value'] = '232.05'
    result = audit(saved_trial)
    assert result['phases']['execution']['status'] == 'pass'
    assert result['phases']['report'][0]['production_all_checks_passed'] is True
    assert result['acceptance']['quality_status'] == 'fail'


@pytest.mark.parametrize('mutation', ['raw_value', 'reverse', 'currency', 'unit', 'input_binding', 'display', 'legacy'])
def test_wrong_calculation_cannot_borrow_another_correct_value(saved_trial, mutation):
    calc = saved_trial[0]['calculations'][0]
    meta = json.loads(calc['result_metadata_json'])
    if mutation == 'raw_value': calc['result'] = '232.0554728219998'
    if mutation == 'reverse': calc['expression'] = 'previous-current'
    if mutation == 'currency': meta['operation_currency'] = 'USD'
    if mutation == 'unit': calc['unit'] = '元'
    if mutation == 'input_binding': calc['input_evidence_json'] = json.dumps({'current': {'fact_id': 'F2023'}, 'previous': {'fact_id': 'F2024'}})
    if mutation == 'display': meta['display_value'] = '232.05'
    if mutation == 'legacy': calc['numeric_version'] = 'legacy-float-v1'
    calc['result_metadata_json'] = json.dumps(meta)
    result = audit(saved_trial)
    assert result['calculation_observations'][0]['status'] != 'pass'
    assert result['acceptance']['quality_status'] == 'fail'


@pytest.mark.parametrize('mutation', ['page', 'hash', 'source', 'year_column', 'cell', 'scope'])
def test_original_page_and_cell_provenance_are_checked(saved_trial, mutation):
    chunk = saved_trial[0]['chunks']['320']
    meta = json.loads(chunk['metadata_json'])
    if mutation == 'page': chunk['page'] = 64
    if mutation == 'hash': meta['content_sha256'] = '0' * 64
    if mutation == 'source': chunk['source_id'] = 'S-other'
    if mutation == 'year_column': meta['tables'][0]['headers'].reverse(); meta['tables'][0]['headers'][0]['column'] = 2
    if mutation == 'cell': meta['tables'][0]['cells'][1]['value_text'] = '147693604994.14'
    if mutation == 'scope': meta['tables'][0]['caption'] = '母公司利润表'
    chunk['metadata_json'] = json.dumps(meta)
    result = audit(saved_trial)
    assert result['acceptance']['numeric_and_source_status'] != 'pass'


def test_duplicate_wrong_claim_or_unbound_table_value_cannot_hide_behind_good_claim(saved_trial):
    artifact = saved_trial[0]
    report = artifact['jobs'][1]['report']
    wrong = copy.deepcopy(report['claims'][0]); wrong['claim_id'] = 'wrong'; wrong['value'] = '170899152276.35'
    report['claims'].append(wrong)
    assert audit(saved_trial)['acceptance']['quality_status'] == 'fail'
    report['claims'].pop()
    report['comparison']['rows'][0][0]['value'] = '232.05'
    assert audit(saved_trial)['phases']['report'][0]['structured_conflicts']


def test_correct_unused_calculation_does_not_fill_missing_report_difference(saved_trial):
    saved_trial[0]['jobs'][1]['report']['claims'].pop()
    assert audit(saved_trial)['acceptance']['quality_status'] == 'fail'


def test_v3_exact_claim_with_bound_rounding_text_and_finding_citations_is_equivalent(saved_trial):
    report = saved_trial[0]['jobs'][1]['report']
    report['key_findings'] = []
    for claim in report['claims'][:2]:
        report['key_findings'].append({'text': claim['text'], 'claim_ids': [claim['claim_id']],
                                       'citations': claim.pop('citations')})
    report['claims'][-1]['value'] = '232.055472822'
    report['claims'][-1]['text'] = '差额精确232.055472822亿元'
    report['comparison']['rows'][0][0]['value'] = '232.055472822'
    report['comparison']['notes'] = ['按亿元两位小数展示为232.06亿元']
    report['field_claim_ids'] = {'comparison.notes[1]': ['delta']}
    result = audit(saved_trial)
    assert result['acceptance']['quality_status'] == 'pass'
    assert result['phases']['report'][0]['difference_claims'][0]['display_witnesses'] == ['comparison.notes[1]']
    report['field_claim_ids'] = {}
    assert audit(saved_trial)['acceptance']['quality_status'] == 'fail'


def test_prefetch_is_observed_only_with_matching_backend_event_and_sent_context(saved_trial):
    artifact, trace, _ = saved_trial
    result = {'ok': True, 'job_id': 'child', 'status': 'succeeded', 'completed': True}
    artifact['events'] = [{'job_id': 'final', 'name': 'get_financial_research_result',
                           'detail_json': json.dumps({'prefetch': True, 'result': result})}]
    request = {'kind': 'model_request', 'job_id': 'final', 'request_id': 99, 'payload': {'messages': [
        {'role': 'user', 'content': '以下是后端实际执行 get_financial_research_result 取得的结果。\n' + json.dumps(result)}]}}
    trace.append(request)
    observed = audit(saved_trial)['phases']['readback']['observations']
    assert observed[-1]['completed'] is True and observed[-1]['request_id'] == 99
    result['completed'] = False
    artifact['events'][0]['detail_json'] = json.dumps({'prefetch': True, 'result': result})
    assert not audit(saved_trial)['phases']['readback']['observations']


@pytest.mark.parametrize('semantic', [None, {'status': 'failed', 'checks': []},
    {'status': 'completed', 'total_visible_claims': 2, 'checks': [{'finding_index': 1, 'status': 'supports'}]},
    {'status': 'completed', 'total_visible_claims': 2, 'checks': [{'finding_index': 1, 'status': 'supports'}, {'finding_index': 2, 'status': 'insufficient'}]}])
def test_missing_partial_or_insufficient_semantics_stays_unknown(saved_trial, semantic):
    saved_trial[0]['jobs'][1]['verification']['semantic_review'] = semantic
    result = audit(saved_trial)
    assert result['acceptance']['numeric_and_source_status'] == 'pass'
    assert result['acceptance']['quality_status'] == 'unknown'


def test_semantic_contradiction_fails_even_with_completed_execution(saved_trial):
    saved_trial[0]['jobs'][1]['verification']['semantic_review']['checks'][0]['status'] = 'contradicts'
    assert audit(saved_trial)['acceptance']['quality_status'] == 'fail'


def test_repeated_histories_do_not_duplicate_tool_observations(saved_trial):
    artifact, trace, _ = saved_trial
    observations = tool_observations(artifact, trace)
    assert len(observations) == 3
    assert len([o for o in observations if o['name'] == 'register_financial_fact']) == 2


def test_summary_only_event_does_not_invent_a_tool_result(saved_trial):
    artifact, trace, _ = saved_trial
    trace[:] = [r for r in trace if r.get('kind') != 'model_request']
    artifact['events'] = [{'job_id': 'child', 'name': 'register_financial_fact', 'detail_json': json.dumps({
        'tool_call_id': '1', 'ok': True, 'args': '{}', 'source_ids': ['S1']})}]
    assert not tool_observations(artifact, trace)


def test_unknown_usage_remains_reserved_and_missing_request_is_unknown(saved_trial):
    _, trace, ledger = saved_trial
    record = ledger['records'][-1]
    record.update(status='unknown', input_charged=record['input_reserved'], output_charged=record['output_reserved'])
    assert ledger_audit(ledger, trace)['status'] == 'pass'
    assert ledger_audit(ledger, trace)['unknown_usage_requests'] == 1
    trace[:] = [r for r in trace if not (r.get('kind') == 'model_request' and r['request_id'] == record['request_id'])]
    assert ledger_audit(ledger, trace)['status'] == 'unknown'
    record['output_charged'] = 0
    assert 'unknown_usage_released' in ledger_audit(ledger, trace)['reason_codes']


@pytest.mark.parametrize('mutation', ['hash', 'job', 'quota', 'global', 'duplicate', 'unledgered'])
def test_budget_or_trace_binding_violations_fail(saved_trial, mutation):
    _, trace, ledger = saved_trial
    if mutation == 'hash': ledger['records'][0]['payload_sha256'] = '0' * 64
    if mutation == 'job': ledger['records'][0]['job_id'] = 'another'
    if mutation == 'quota': ledger['phase_quotas']['research'] = 1
    if mutation == 'global': ledger['limits']['max_requests'] = 31
    if mutation == 'duplicate': trace.append(next(r for r in trace if r.get('kind') == 'model_request'))
    if mutation == 'unledgered': ledger['records'].pop()
    assert ledger_audit(ledger, trace)['status'] == 'fail'


def test_cli_hashes_inputs_refuses_overwrite_and_does_not_mutate_inputs(saved_trial, tmp_path):
    artifact, trace, ledger = saved_trial
    inputs = {'artifacts.json': artifact, 'ledger.json': ledger, 'gold.json': {'background-v2-001': GOLD}}
    for filename, value in inputs.items():
        (tmp_path / filename).write_text(json.dumps(value, ensure_ascii=False))
    trace_path = tmp_path / 'model-trace.jsonl'
    trace_path.write_text(''.join(json.dumps(record, ensure_ascii=False) + '\n' for record in trace))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    output = tmp_path / 'offline-audit.json'
    argv = ['--case-dir', str(tmp_path), '--ledger', str(tmp_path / 'ledger.json'),
            '--gold', str(tmp_path / 'gold.json'), '--output', str(output)]
    assert main(argv) == 0
    result = json.loads(output.read_text())
    assert result['acceptance']['quality_status'] == 'pass'
    assert result['input_manifest']['trace']['sha256'] == hashlib.sha256(before['model-trace.jsonl']).hexdigest()
    assert result['scorer_manifest']['evals/background_audit.py']
    assert all((tmp_path / name).read_bytes() == data for name, data in before.items())
    with pytest.raises(FileExistsError): main(argv)


def test_saved_old_failure_remains_failed_read_only():
    case = ROOT / 'data/evaluations/agent-repair-v2-20261021/background-v2-001'
    if not case.exists():
        pytest.skip('optional saved public failure not present')
    artifact = json.loads((case / 'artifacts.json').read_text(), parse_float=str)
    trace = [json.loads(line) for line in (case / 'model-trace.jsonl').read_text().splitlines()]
    result = audit_background(artifact, trace, None, GOLD)
    assert result['phases']['execution']['status'] == 'pass'
    assert result['phases']['semantic_review'][0]['machine_status'] == 'failed'
    assert result['acceptance']['quality_status'] == 'fail'
    assert not any(c['status'] == 'pass' for c in result['calculation_observations'])


def test_saved_new_trial_numeric_source_acceptance_is_separate_from_partial_semantics():
    case = ROOT / 'data/evaluations/background-numeric-v3-20261022/background-v2-001'
    ledger = ROOT / 'data/evaluations/background-numeric-v3-20261022.request-ledger.json'
    snapshot = case.parent / 'budget.json'
    if not (case / 'artifacts.json').exists() or not ledger.exists() or not snapshot.exists():
        pytest.skip('optional completed saved trial not present')
    artifact = json.loads((case / 'artifacts.json').read_text(), parse_float=str)
    trace = [json.loads(line) for line in (case / 'model-trace.jsonl').read_text().splitlines()]
    # This trace ended before a separately authorized continuation. Audit it with
    # its immutable as-of snapshot, and independently prove that every old charge
    # remains an unchanged prefix of the currently active shared ledger.
    historical, active = json.loads(snapshot.read_text()), json.loads(ledger.read_text())
    assert historical['limits'] == active['limits']
    assert active['records'][:len(historical['records'])] == historical['records']
    result = audit_background(artifact, trace, historical, GOLD)
    assert result['acceptance']['numeric_and_source_status'] == 'pass'
    assert result['acceptance']['quality_status'] == 'unknown'
    assert result['phases']['budget']['requests'] == 15
    assert [c['status'] for c in result['calculation_observations']] == ['fail', 'pass']
    assert any(o['completed'] is True for o in result['phases']['readback']['observations'])
    kinds = [w['kind'] for w in result['warning_classifications']]
    assert kinds.count('date_subtraction_entity_prefix_false_positive_candidate') == 2
    assert 'verification_count_wording_ambiguous' in kinds
    assert 'semantic_assurance_exceeds_completed_review' in kinds
