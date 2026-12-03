import copy
import json

import pytest

from evals.comparison import compare


def saved_run(path, *, reverse=False, change=None):
    path.mkdir()
    manifest = {'mode': 'component', 'input_hashes': {'cases': 'c', 'gold': 'g', 'corpus': 'p'},
                'source_hashes': {'evals/graders.py': 'v1'}}
    if change:
        manifest[change[0]][change[1]] = 'different'
    (path/'metrics.json').write_text(json.dumps(manifest))
    def score(value):
        return {'applicable': value is not None, 'recall': value,
                'complete': value == 1 if value is not None else None}
    records = [{'case_id': identity, 'answerability': 'answerable' if before is not None else 'unanswerable',
        'queries': {'original': {'at_k': {'8': score(before)}},
                    'candidate': {'at_k': {'8': score(after)}}}}
        for identity, before, after in [('improve', 0, .5), ('regress', 1, .5), ('na', None, None)]]
    if reverse:
        records.reverse()
    (path/'cases.jsonl').write_text('\n'.join(json.dumps(row) for row in records)+'\n')


def test_comparison_pairs_by_case_and_keeps_regression_and_na(tmp_path):
    baseline, candidate = tmp_path/'base', tmp_path/'cand'
    saved_run(baseline); saved_run(candidate, reverse=True)
    result = compare(baseline, candidate, tmp_path/'out', candidate_condition='candidate')
    assert result['applicable_cases'] == 2 and result['not_applicable_cases'] == 1
    assert result['mean_recall_delta'] == 0 and result['mean_complete_delta'] == -.5
    assert result['recall_regressions'] == result['complete_regressions'] == ['regress']
    assert result['recall_improvements'] == ['improve']
    assert result['confidence_interval'] is None
    with pytest.raises(ValueError, match='exists'):
        compare(baseline, candidate, tmp_path/'out')


@pytest.mark.parametrize('change', [('input_hashes', 'gold'), ('input_hashes', 'cases'),
                                   ('source_hashes', 'evals/graders.py')])
def test_comparison_rejects_different_inputs_or_grader(tmp_path, change):
    saved_run(tmp_path/'base'); saved_run(tmp_path/'cand', change=change)
    with pytest.raises(ValueError, match='differ'):
        compare(tmp_path/'base', tmp_path/'cand', tmp_path/'out')


def test_comparison_rejects_silently_missing_case(tmp_path):
    saved_run(tmp_path/'base'); saved_run(tmp_path/'cand')
    path = tmp_path/'cand/cases.jsonl'
    path.write_text('\n'.join(path.read_text().splitlines()[:-1]))
    with pytest.raises(ValueError, match='coverage'):
        compare(tmp_path/'base', tmp_path/'cand', tmp_path/'out')
