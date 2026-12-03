import copy
import json
from pathlib import Path
import pytest
from evals.graders import calibration,evidence_score,financial_fact
from evals.dataset import load_cases,validate_all,load_config

ROOT=Path(__file__).resolve().parents[1]


def test_twenty_identity_numeric_errors_and_ten_equivalent_answers():
    samples=json.loads((ROOT/'evals/gold/grader_calibration.json').read_text())
    result=calibration(samples)
    assert result['errors']==20 and result['equivalents']==10
    assert result['false_accepts']==result['false_rejects']==0


def test_evidence_unions_same_page_context_and_accepts_explicit_currency_alias():
    expected={'evidence_sets':[[{'anchor_id':'a','document_id':'d','page':63,
                               'tokens':['人民币','营业收入','170899152276.34']}]]}
    chunks=[{'document_id':'d','page':63,'text':'币种：CNY'},
            {'document_id':'d','page':63,'text':'营业收入 170,899,152,276.34'}]
    assert evidence_score(chunks,expected)['complete'] is True
    assert evidence_score(chunks,expected,limit=1)['complete'] is False
    for field,value in [('page',64),('document_id','wrong')]:
        wrong=copy.deepcopy(chunks);wrong[1][field]=value
        assert evidence_score(wrong,expected)['complete'] is False


def test_no_answer_recall_is_not_applicable_and_empty_gold_is_not_full_marks():
    assert evidence_score([],{'evidence_sets':[]})['complete'] is None


@pytest.mark.usefixtures('public_eval_corpus')
def test_candidate_schemas_and_exact_smoke_selection():
    assert validate_all(ROOT)=={'rag':6,'agent':2}
    config=load_config(ROOT,'evals/configs/agent_smoke.json')
    assert config['case_ids']==['research-dev-001','memory-dev-001']
    assert config['enable_model_calls'] is False
