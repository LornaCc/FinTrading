"""The real smoke must distinguish supported financial displays from review completion."""
import copy

from scripts.smoke_p0 import assess_protocol


def _case():
    report = {'claims': [{'claim_id': 'income'}], 'summary_claim_ids': ['income'],
              'semantic_review': {'status': 'partial', 'review_scope': 'all_visible_claims',
                  'total_visible_claims': 3, 'missing_indices': [3], 'checks': [
                      {'finding_index': 1, 'where': 'summary', 'status': 'supports'},
                      {'finding_index': 2, 'where': 'comparison.title', 'status': 'insufficient'}]}}
    verification = {'verification_version': 'numeric-chain-v2', 'all_checks_passed': True,
                    'numeric_claims': {'checks': [{'where': 'summary', 'numeric_tokens': 1},
                                                 {'where': 'claims[1]', 'numeric_tokens': 1}]}}
    return report, verification


def _assess(report, verification):
    return assess_protocol({'status': 'succeeded'}, report, verification,
                           [{'status': 'verified'}] * 2,
                           [{'input_evidence_json': '{"x":{"fact_id":"F_example"}}'}])


def test_partial_review_is_explicit_and_does_not_claim_every_item_supported():
    report, verification = _case()
    result = _assess(report, verification)
    assert result['passed'] and result['semantic_review']['status'] == 'partial'
    assert result['semantic_review']['missing_indices'] == [3]
    assert result['semantic_status_counts']['insufficient'] == 1
    assert result['required_numeric_review_positions'] == ['summary']


def test_review_completion_cannot_replace_support_of_actual_numeric_displays():
    report, verification = _case()
    for status in ('insufficient', 'contradicts'):
        bad = copy.deepcopy(report)
        bad['semantic_review']['checks'][0]['status'] = status
        assert not _assess(bad, verification)['passed']
    bad = copy.deepcopy(verification)
    bad['numeric_claims']['checks'].append({'where': 'comparison.rows[1][2]', 'numeric_tokens': 1})
    assert not _assess(report, bad)['passed']
    report['semantic_review']['missing_indices'] = []
    assert not _assess(report, verification)['passed']
