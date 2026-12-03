"""Paired component comparison, preserving case coverage and unscored evidence."""
import json
from pathlib import Path

from .runtime import atomic_json


def compare(baseline, candidate, output, *, baseline_condition='original',
            candidate_condition='original', k=8):
    if output.exists():
        raise ValueError('output already exists')
    manifests = [json.loads((path/'metrics.json').read_text()) for path in (baseline, candidate)]
    left, right = manifests
    if any(item.get('mode') != 'component' for item in manifests):
        raise ValueError('this comparison supports component runs only')
    if left['input_hashes'] != right['input_hashes']:
        raise ValueError('case, gold or corpus hashes differ; rerun both under identical inputs')
    if left['source_hashes']['evals/graders.py'] != right['source_hashes']['evals/graders.py']:
        raise ValueError('grader versions differ; rescore both before comparison')
    records = [{item['case_id']: item for item in (
        json.loads(line) for line in (path/'cases.jsonl').read_text().splitlines() if line.strip())}
        for path in (baseline, candidate)]
    if records[0].keys() != records[1].keys():
        raise ValueError('case coverage differs')
    rows = []
    for identity, first in records[0].items():
        second = records[1][identity]
        if first['answerability'] != second['answerability']:
            raise ValueError('answerability differs')
        try:
            before = first['queries'][baseline_condition]['at_k'][str(k)]
            after = second['queries'][candidate_condition]['at_k'][str(k)]
        except KeyError as error:
            raise ValueError('requested condition or K is missing') from error
        if before['applicable'] != after['applicable']:
            raise ValueError('applicable denominator differs')
        rows.append({'case_id': identity, 'applicable': before['applicable'],
            'baseline_recall': before['recall'], 'candidate_recall': after['recall'],
            'recall_delta': after['recall']-before['recall'] if before['applicable'] else None,
            'baseline_complete': before['complete'], 'candidate_complete': after['complete'],
            'complete_delta': int(after['complete'])-int(before['complete']) if before['applicable'] else None})
    applicable = [row for row in rows if row['applicable']]
    n = len(applicable)
    summary = {'mode': 'paired_component', 'baseline': str(baseline), 'candidate': str(candidate),
        'baseline_condition': baseline_condition, 'candidate_condition': candidate_condition, 'k': k,
        'case_count': len(rows), 'applicable_cases': n, 'not_applicable_cases': len(rows)-n,
        'mean_recall_delta': sum(row['recall_delta'] for row in applicable)/n if n else None,
        'mean_complete_delta': sum(row['complete_delta'] for row in applicable)/n if n else None,
        'recall_improvements': [row['case_id'] for row in applicable if row['recall_delta'] > 0],
        'recall_regressions': [row['case_id'] for row in applicable if row['recall_delta'] < 0],
        'complete_regressions': [row['case_id'] for row in applicable if row['complete_delta'] < 0],
        'confidence_interval': None,
        'statistical_scope': 'descriptive seed comparison only; no independent held-out document groups',
        'input_hashes': left['input_hashes'],
        'grader_sha256': left['source_hashes']['evals/graders.py'], 'cases': rows}
    output.mkdir(parents=True)
    atomic_json(output/'comparison.json', summary)
    table = '\n'.join('| '+row['case_id']+' | '+('N/A | N/A | N/A' if not row['applicable'] else
        f"{row['baseline_recall']:.2f} | {row['candidate_recall']:.2f} | {row['recall_delta']:+.2f}")+' |'
        for row in rows)
    (output/'report.md').write_text('# 小样本配对比较\n\n'
        f'条件：{baseline_condition} → {candidate_condition}；K={k}。相同 case／gold／corpus／评分器。\n\n'
        '| case | 之前召回 | 之后召回 | 净变化 |\n|---|---:|---:|---:|\n'+table+
        f"\n\n适用 {n} 题，N/A {len(rows)-n} 题；平均召回净变化 {summary['mean_recall_delta']}；"
        f"完整证据比例净变化 {summary['mean_complete_delta']}。\n\n"
        '仅作开发集诊断，不估计泛化、显著性或置信区间。人工关键词条件不代表自主查询改写能力。\n', encoding='utf-8')
    return summary
