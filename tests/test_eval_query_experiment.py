import copy
import json
from pathlib import Path
import shutil

import pytest

from evals.graders import evidence_score
from evals.query_experiment import construct_query, first_target_rank, load_version, _metrics, _paired


ROOT = Path(__file__).resolve().parents[1]
VERSION = ROOT / 'evals/versions/evidence-v2'


@pytest.mark.usefixtures('public_eval_corpus')
def test_frozen_candidate_is_byte_identical_questions_with_separate_gold():
    cases, gold, targets, _, manifest = load_version(ROOT, VERSION)
    assert (VERSION / 'cases.jsonl').read_bytes() == (ROOT / 'evals/cases/rag.jsonl').read_bytes()
    assert manifest['human_reviewed'] is False
    assert len(cases) == len(gold) == len(targets) == 6
    assert targets['rag-dev-006'] == []
    previous = json.loads((ROOT / 'evals/gold/rag.json').read_text())
    for identity in gold:
        assert gold[identity]['financial_facts'] == previous[identity]['financial_facts']


def test_frozen_gold_mutation_is_rejected_before_retrieval(tmp_path):
    copied = tmp_path / 'evals/versions/evidence-v2'
    shutil.copytree(VERSION, copied)
    with (copied / 'gold.json').open('a') as handle:
        handle.write('\n')
    with pytest.raises(ValueError, match='frozen version fingerprint mismatch:.*gold.json'):
        load_version(tmp_path, copied)


@pytest.mark.usefixtures('public_eval_corpus')
def test_single_year_gold_does_not_require_unasked_previous_year():
    _, gold, _, _, _ = load_version(ROOT, VERSION)
    current_only = [{'document_id': 'moutai-2024', 'page': 63,
                     'text': '合并利润表 2024年度 单位：元 币种：人民币 营业收入 170,899,152,276.34'}]
    assert evidence_score(current_only, gold['rag-dev-001'])['complete'] is True
    # The comparison task still requires the previous year.
    assert evidence_score(current_only, gold['rag-dev-002'])['complete'] is False


@pytest.mark.usefixtures('public_eval_corpus')
def test_reviewed_same_page_equivalent_retains_entity_year_currency_and_scope():
    _, gold, _, _, _ = load_version(ROOT, VERSION)
    hit = {'document_id': 'midea-2024', 'page': 158,
           'text': '美的集团股份有限公司 2024年度合并及公司利润表 金额单位为人民币千元 其中：营业收入 407,149,600'}
    assert evidence_score([hit], gold['rag-dev-004'])['complete'] is True
    for wrong in [dict(hit, page=9), dict(hit, document_id='moutai-2024'),
                  dict(hit, text=hit['text'].replace('人民币千元', '美元')),
                  dict(hit, text=hit['text'].replace('合并', '母公司'))]:
        assert evidence_score([wrong], gold['rag-dev-004'])['complete'] is False


def test_query_rules_use_only_public_question_and_ignore_ancillary_metric_distractor():
    rules = json.loads((VERSION / 'query-rules.json').read_text())
    assert construct_query('请找出经营活动产生的现金流量净额是多少？请区分营业总收入。', rules) == '经营活动产生的现金流量净额'
    assert construct_query('2024年营业收入是多少元？请区分营业总收入。', rules) == '营业收入'
    assert construct_query('报告中的注册地址在哪里？', rules) == '报告中的注册地址在哪里？'
    with pytest.raises(ValueError, match='unsupported'):
        construct_query('营业收入', {'version': 'mutated'})


@pytest.mark.usefixtures('public_eval_corpus')
def test_target_rank_distinct_from_cross_page_complete_evidence():
    _, gold, targets, _, _ = load_version(ROOT, VERSION)
    hits = [{'document_id': 'moutai-2024', 'page': 64, 'text': '其他数据'},
            {'document_id': 'moutai-2024', 'page': 64,
             'text': '归属于母公司股东的净利润 86,228,146,421.62'}]
    assert first_target_rank(hits, targets['rag-dev-003']) == 2
    assert evidence_score(hits, gold['rag-dev-003'])['complete'] is False
    hits.append({'document_id': 'moutai-2024', 'page': 63,
                 'text': '合并利润表 2024 单位：元 币种：人民币'})
    assert evidence_score(hits, gold['rag-dev-003'])['complete'] is True
    wrong = copy.deepcopy(hits); wrong[1]['page'] = 65
    assert first_target_rank(wrong, targets['rag-dev-003']) is None


def test_metrics_separate_zero_results_target_misses_and_na():
    def item(cid, before, after):
        return {'case_id': cid, 'queries': {'original': {'at_k': {'8': before}},
                                           'rule_metric_phrase': {'at_k': {'8': after}}}}
    none = {'applicable': True, 'returned_chunks': 0, 'first_target_rank': None,
            'recall': 0.0, 'complete': False}
    found = {'applicable': True, 'returned_chunks': 8, 'first_target_rank': 2,
             'recall': 0.5, 'complete': False}
    complete = dict(found, first_target_rank=1, recall=1.0, complete=True)
    na = {'applicable': False, 'returned_chunks': 0, 'first_target_rank': None,
          'recall': None, 'complete': None}
    results = [item('a', none, complete), item('b', found, none), item('missing', na, na)]
    metric = _metrics(results, 'original', 8)
    assert metric['n_applicable'] == 2 and metric['n_not_applicable'] == 1
    assert metric['zero_hit_rate_all'] == 2 / 3
    assert metric['zero_hit_rate_answerable'] == metric['target_hit_rate'] == 0.5
    assert metric['mean_first_target_rank_when_found'] == 2
    assert metric['mean_reciprocal_target_rank'] == 0.25
    paired = _paired(results, 'original', 'rule_metric_phrase', 8)
    assert paired['complete_evidence_improvements'] == 1
    assert paired['target_hit_regressions'] == 1
    assert paired['confidence_interval'] is None
