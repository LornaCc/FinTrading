"""Offline comparison of strict FTS and bounded production retrieval.

The candidate receives the public query and task source scope only. Frozen gold
is used after both retrievals. Output K is equal; internal SQL budgets are not.
"""
import json
from pathlib import Path
import time

from app.db import db_conn
from app.search.index import search_chunks
from app.search.retrieval import retrieve_chunks
from .component import paragraphs, seed_database
from .graders import evidence_score
from .network import frozen_network
from .query_experiment import load_version, first_target_rank, _metrics, _paired, sha256
from .runtime import atomic_json


def evaluate(root, output, version, cache, ks=(8,)):
    root, output, version, cache = map(Path, (root, output, version, cache))
    if output.exists():
        raise ValueError('output directory exists; refusing overwrite')
    if not ks or any(type(k) is not int or not 1 <= k <= 20 for k in ks):
        raise ValueError('K must be 1..20')
    ks = tuple(sorted(set(ks)))
    cases, gold, targets, documents, manifest = load_version(root, version)
    output.mkdir(parents=True)
    public_queries = {case['case_id']: case['turns'][0] for case in cases}
    atomic_json(output / 'public-queries.json', public_queries)
    started = time.monotonic()
    results, cache_records = [], {}
    with frozen_network():
        parsed = {}
        for identity, doc in documents.items():
            parsed[identity], cache_records[identity] = paragraphs(root, doc, cache)
        for case in cases:
            selected = {identity: documents[identity] for identity in case['allowed_document_ids']}
            database = output / (case['case_id'] + '.sqlite')
            mapping = seed_database(root, database, selected, parsed)
            reverse = {sid: identity for identity, sid in mapping.items()}
            query = public_queries[case['case_id']]
            record = {'case_id': case['case_id'], 'answerability': case['answerability'],
                      'queries': {}}
            with db_conn(database) as conn:
                strict_rows, strict_tokens = search_chunks(
                    conn, query, list(mapping.values()), limit=max(ks), include_score=True)
                candidate_rows, candidate_tokens, trace = retrieve_chunks(
                    conn, query, list(mapping.values()), limit=max(ks))
            # No expected answer or evidence anchor was passed to either retriever.
            for condition, rows, tokens, diagnostic in (
                ('strict', strict_rows, strict_tokens, {'fts_queries': 1}),
                ('candidate', candidate_rows, candidate_tokens, trace),
            ):
                hits = [{'document_id': reverse[row['source_id']], 'page': row['page'],
                         'chunk_id': row['id'], 'text': row['text'],
                         'score': row['retrieval_score'] if 'retrieval_score' in row.keys() else None}
                        for row in rows]
                scores = {str(k): {
                    **evidence_score(hits, gold[case['case_id']], limit=k),
                    'returned_chunks': len(hits[:k]),
                    'first_target_rank': first_target_rank(hits, targets[case['case_id']], limit=k),
                } for k in ks}
                record['queries'][condition] = {
                    'query': query, 'tokens': tokens, 'retrieval_trace': diagnostic,
                    'hits': hits, 'at_k': scores,
                }
            results.append(record)
    with (output / 'cases.jsonl').open('x', encoding='utf-8') as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + '\n')
    metrics = {condition: {str(k): _metrics(results, condition, k) for k in ks}
               for condition in ('strict', 'candidate')}
    paired = {str(k): _paired(results, 'strict', 'candidate', k) for k in ks}
    source_paths = [
        'app/search/index.py', 'app/search/tokenizer.py', 'app/search/retrieval.py',
        'app/agent/tools.py', 'app/ingestion/pdfs.py', 'app/ingestion/pdf_tables.py',
        'app/ingestion/chunker.py', 'app/ingestion/ingest.py', 'evals/graders.py',
        'evals/retrieval_repair.py', 'scripts/evaluate_retrieval_repair.py',
    ]
    report = {
        'mode': 'bounded_retrieval_repair', 'case_count': len(cases), 'ks': ks,
        'model_calls': 0, 'external_data_network_calls': 0,
        'candidate_not_human_reviewed': True, 'human_reviewed': False,
        'metrics': metrics, 'paired': paired,
        'comparison_scope': 'same public query, corpus, parser, scope, output K and frozen scorer; '
                            'candidate may perform additional bounded SQL and return source context chunks',
        'same_internal_retrieval_budget': False,
        'candidate_trace_by_case': {r['case_id']: r['queries']['candidate']['retrieval_trace']
                                    for r in results},
        'unanswerable_candidates': [
            {'case_id': r['case_id'], **{condition: len(r['queries'][condition]['hits'])
                                        for condition in ('strict', 'candidate')}}
            for r in results if r['answerability'] == 'unanswerable'
        ],
        'version_manifest': {'path': str((version / 'manifest.json').relative_to(root)),
                             'sha256': sha256(version / 'manifest.json')},
        'input_hashes': manifest['inputs'], 'parser_cache': cache_records,
        'source_hashes': {path: sha256(root / path) for path in source_paths},
        'elapsed_seconds': time.monotonic() - started,
        'quality_scope': 'raw-file/page-bound lexical evidence anchors only; '
                         'no semantic fact binding, model-visible coverage or final-answer evaluation',
        'limitations': [
            'Six related candidate development cases, not held-out or human-reviewed.',
            'Full evidence coverage does not certify table parsing or financial facts.',
            'An empty unanswerable retrieval is not an evaluated model refusal.',
            'Additional SQL and context retrieval are included in candidate traces; not a same-cost comparison.',
            'No repeated live model trials or general accuracy estimate.',
        ],
    }
    atomic_json(output / 'metrics.json', report)
    lines = ['# 有界检索修复离线配对结果', '',
             '固定公开问题、原始材料、解析缓存、来源范围、输出K及冻结评分器；'
             '候选策略增加有界本地检索及上下文读取，不是相同内部查询预算对照。', '',
             '| 条件 | K | 可回答题 | 零候选率 | 目标命中率 | 完整证据覆盖 |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    for condition, by_k in metrics.items():
        for k, value in by_k.items():
            lines.append(f"| {condition} | {k} | {value['n_applicable']} | "
                         f"{value['zero_hit_rate_answerable']:.3f} | {value['target_hit_rate']:.3f} | "
                         f"{value['complete_evidence']:.3f} |")
    lines.extend(['', '六题为已曝光的候选开发集，未经人工审核。完整覆盖按原文页码与文本锚点判定，'
                  '不等于复杂表格已正确绑定，也不代表Agent答案通过。未调用模型或外部网络。', '',
                  '每题原始候选、最终顺序、独立上下文块及实际检索策略见cases.jsonl；'
                  '配对退化、查询限制、源码指纹和无答案题返回数见metrics.json。'])
    (output / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return report
