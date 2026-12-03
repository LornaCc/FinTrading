"""Paired offline query-only experiment against a frozen candidate evidence set.

The query constructor accepts public question text and predeclared rules only.
Gold is used after retrieval. Chunking, indexing, source scope, K and the one-call
search budget are shared by all conditions; manual keywords remain diagnostic.
"""
import hashlib
import json
from pathlib import Path
import time

from app.db import db_conn
from app.search.index import search_chunks
from .component import paragraphs, seed_database
from .corpus import load_manifest, project_path, verify_corpus
from .graders import evidence_score, normalize
from .network import frozen_network
from .runtime import atomic_json


CONDITIONS = ('original', 'rule_metric_phrase', 'manual_keywords')


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_version(root, version):
    """Reject any mutation to the frozen inputs, scorer, corpus or raw PDFs."""
    root = Path(root).resolve()
    version = Path(version).resolve()
    if not version.is_relative_to(root):
        raise ValueError('version directory must be inside the project')
    manifest = json.loads((version / 'manifest.json').read_text(encoding='utf-8'))
    if (manifest.get('schema_version') != 1
            or manifest.get('freeze_status') != 'frozen_candidate_agent_reviewed'
            or manifest.get('human_reviewed') is not False):
        raise ValueError('expected an explicitly candidate, agent-reviewed frozen version')
    names = {'cases.jsonl', 'gold.json', 'targets.json', 'query-rules.json', 'review-diff.json'}
    if set(manifest['inputs']) != names:
        raise ValueError('incomplete frozen input manifest')
    for item in [*manifest['inputs'].values(), manifest['corpus'], manifest['scorer']]:
        path = project_path(root, item['path'])
        if sha256(path) != item['sha256']:
            raise ValueError('frozen version fingerprint mismatch: ' + item['path'])
    for name, item in manifest['inputs'].items():
        if project_path(root, item['path']) != version / name:
            raise ValueError('frozen input must belong to this version: ' + name)
    corpus = load_manifest(project_path(root, manifest['corpus']['path']), root)
    verify_corpus(corpus, root)
    documents = {doc['document_id']: doc for doc in corpus['documents']}
    cases = [json.loads(line) for line in (version / 'cases.jsonl').read_text().splitlines() if line.strip()]
    gold = json.loads((version / 'gold.json').read_text())
    targets = json.loads((version / 'targets.json').read_text())
    ids = [case['case_id'] for case in cases]
    if (len(ids) != len(set(ids)) or len(ids) != manifest['case_count']
            or set(ids) != set(gold) or set(ids) != set(targets)):
        raise ValueError('frozen cases, gold and target identities do not match')
    for case in cases:
        if (case['split'] != 'dev' or case['queries']['original'] != case['turns'][0]
                or not set(case['allowed_document_ids']).issubset(documents)):
            raise ValueError('invalid frozen public case')
        for anchor in [a for group in gold[case['case_id']]['evidence_sets'] for a in group] + targets[case['case_id']]:
            doc = documents.get(anchor['document_id'])
            if (not doc or doc['document_id'] not in case['allowed_document_ids']
                    or anchor['raw_sha256'] != doc['sha256']
                    or type(anchor['page']) is not int
                    or not 1 <= anchor['page'] <= doc['physical_pages']
                    or not anchor['tokens']):
                raise ValueError('invalid original-page evidence anchor')
    return cases, gold, targets, documents, manifest


def construct_query(question, rules):
    """Metric-phrase-v1: deterministic text selection without gold or corpus access."""
    if rules.get('version') != 'metric-phrase-v1':
        raise ValueError('unsupported query rules version')
    primary = question
    for separator in rules['primary_request_separators']:
        primary = primary.split(separator, 1)[0]
    matches = [phrase for phrase in rules['metric_phrases'] if phrase in primary]
    if not matches:
        return question
    return min(matches, key=lambda phrase: (-len(phrase), primary.index(phrase), phrase))


def first_target_rank(hits, anchors, *, limit=None):
    """First single hit with a target metric and its requested number(s).

    Target rank is distinct from full evidence: a cross-page header need not be
    inside that hit. Physical page/document identity always remain mandatory.
    """
    if not anchors:
        return None
    for rank, hit in enumerate(hits if limit is None else hits[:limit], 1):
        visible = normalize(hit['text'])
        if any(anchor['document_id'] == hit['document_id']
               and anchor['page'] == hit.get('page')
               and all(normalize(token) in visible for token in anchor['tokens'])
               for anchor in anchors):
            return rank
    return None


def _metrics(results, condition, k):
    records = [record['queries'][condition]['at_k'][str(k)] for record in results]
    applicable = [record for record in records if record['applicable']]
    ranks = [record['first_target_rank'] for record in applicable if record['first_target_rank'] is not None]
    return {
        'n_all': len(records), 'n_applicable': len(applicable),
        'n_not_applicable': len(records) - len(applicable),
        'zero_hit_rate_all': sum(record['returned_chunks'] == 0 for record in records) / len(records) if records else None,
        'zero_hit_rate_answerable': sum(record['returned_chunks'] == 0 for record in applicable) / len(applicable) if applicable else None,
        'target_hit_rate': len(ranks) / len(applicable) if applicable else None,
        'target_miss_rate': 1 - len(ranks) / len(applicable) if applicable else None,
        'mean_first_target_rank_when_found': sum(ranks) / len(ranks) if ranks else None,
        'mean_reciprocal_target_rank': sum(1 / rank for rank in ranks) / len(applicable) if applicable else None,
        'evidence_recall': sum(record['recall'] for record in applicable) / len(applicable) if applicable else None,
        'complete_evidence': sum(record['complete'] for record in applicable) / len(applicable) if applicable else None,
    }


def _paired(results, baseline, candidate, k):
    pairs = []
    for result in results:
        before = result['queries'][baseline]['at_k'][str(k)]
        after = result['queries'][candidate]['at_k'][str(k)]
        if before['applicable']:
            pairs.append({'case_id': result['case_id'], 'baseline': before, 'candidate': after,
                          'complete_evidence_change': int(after['complete']) - int(before['complete']),
                          'target_hit_change': int(after['first_target_rank'] is not None) - int(before['first_target_rank'] is not None)})
    return {'baseline': baseline, 'candidate': candidate, 'n': len(pairs),
            'complete_evidence_improvements': sum(pair['complete_evidence_change'] > 0 for pair in pairs),
            'complete_evidence_regressions': sum(pair['complete_evidence_change'] < 0 for pair in pairs),
            'target_hit_improvements': sum(pair['target_hit_change'] > 0 for pair in pairs),
            'target_hit_regressions': sum(pair['target_hit_change'] < 0 for pair in pairs), 'pairs': pairs,
            'confidence_interval': None, 'reason': 'one connected candidate development group; no stable improvement inference'}


def evaluate(root, output, version, cache, ks=(8,)):
    """Run one production search per case/condition; refuse existing outputs."""
    root, output, version, cache = map(Path, (root, output, version, cache))
    if output.exists():
        raise ValueError('output directory exists; refusing overwrite')
    if not ks or any(type(k) is not int or not 1 <= k <= 20 for k in ks):
        raise ValueError('K must be 1..20')
    ks = tuple(sorted(set(ks)))
    cases, gold, targets, documents, manifest = load_version(root, version)
    rules = json.loads((version / 'query-rules.json').read_text())
    # Compute and save all queries before any lookup. No gold passes to constructor.
    queries = {case['case_id']: {
        'original': case['turns'][0],
        'rule_metric_phrase': construct_query(case['turns'][0], rules),
        'manual_keywords': case['queries']['manual_keywords'],
    } for case in cases}
    output.mkdir(parents=True)
    atomic_json(output / 'predeclared-queries.json', queries)
    results, cache_records = [], {}
    started = time.monotonic()
    with frozen_network():
        parsed = {}
        for identity, doc in documents.items():
            parsed[identity], cache_records[identity] = paragraphs(root, doc, cache)
        for case in cases:
            selected = {identity: documents[identity] for identity in case['allowed_document_ids']}
            database = output / (case['case_id'] + '.sqlite')
            mapping = seed_database(root, database, selected, parsed)
            reverse = {sid: identity for identity, sid in mapping.items()}
            expected = gold[case['case_id']]
            paragraph_hits = [{'document_id': identity, 'page': item.page, 'text': item.text}
                              for identity in selected for item in parsed[identity]]
            record = {'case_id': case['case_id'], 'answerability': case['answerability'],
                      'parser_anchor_retention': evidence_score(paragraph_hits, expected), 'queries': {}}
            with db_conn(database) as conn:
                for condition in CONDITIONS:
                    query = queries[case['case_id']][condition]
                    rows, tokens = search_chunks(conn, query, list(mapping.values()), limit=max(ks), include_score=True)
                    hits = [{'document_id': reverse[row['source_id']], 'page': row['page'],
                             'chunk_id': row['id'], 'text': row['text'], 'score': row['retrieval_score']}
                            for row in rows]
                    scores = {}
                    for k in ks:
                        scores[str(k)] = {**evidence_score(hits, expected, limit=k),
                                          'returned_chunks': len(hits[:k]),
                                          'first_target_rank': first_target_rank(hits, targets[case['case_id']], limit=k)}
                    record['queries'][condition] = {'query': query, 'tokens': tokens, 'search_calls': 1,
                                                    'diagnostic_only': condition == 'manual_keywords',
                                                    'hits': hits, 'at_k': scores}
            results.append(record)
    with (output / 'cases.jsonl').open('x', encoding='utf-8') as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + '\n')
    metrics = {condition: {str(k): _metrics(results, condition, k) for k in ks} for condition in CONDITIONS}
    paired = {str(k): _paired(results, 'original', 'rule_metric_phrase', k) for k in ks}
    fixed_paths = ['app/ingestion/pdfs.py', 'app/ingestion/pdf_tables.py', 'app/ingestion/chunker.py',
                   'app/ingestion/ingest.py', 'app/search/index.py', 'app/search/tokenizer.py', 'evals/graders.py']
    report = {'mode': 'query_only', 'version': manifest['version'], 'split': 'dev',
              'candidate_not_human_reviewed': True, 'human_reviewed': False,
              'case_count': len(cases), 'model_calls': 0, 'external_data_network_calls': 0,
              'conditions': CONDITIONS, 'ks': ks, 'metrics': metrics, 'paired': paired,
              'fixed_budget': {'search_calls_per_case_per_condition': 1, 'max_returned_chunks': max(ks),
                               'query_constructor_model_calls': 0, 'candidate_retrieval_fallback_calls': 0},
              'version_manifest': {'path': str((version / 'manifest.json').relative_to(root)),
                                   'sha256': sha256(version / 'manifest.json')},
              'input_hashes': manifest['inputs'], 'parser_cache': cache_records,
              'fixed_source_hashes': {path: sha256(root / path) for path in fixed_paths},
              'experiment_source_hashes': {path: sha256(root / path) for path in ['evals/query_experiment.py', 'scripts/evaluate_queries.py']},
              'elapsed_seconds': time.monotonic() - started,
              'metric_scope': 'raw-file/page-bound normalized lexical anchors, not semantic table or answer quality',
              'zero_hit_definition': 'zero returned chunks; distinct from target-number miss',
              'target_rank_definition': 'first hit at the reviewed page containing metric and requested number(s); complete context scored separately',
              'model_context_coverage': {'status': 'not_measured', 'reason': 'no model or tool display stage in query-only experiment'},
              'ndcg': {'status': 'unscored', 'reason': 'no frozen pooled qrels'},
              'limitations': manifest['limitations']}
    atomic_json(output / 'metrics.json', report)
    table = ['| 条件 | K | 适用题 | 零候选率(适用题) | 目标命中率 | 完整证据覆盖 |',
             '|---|---:|---:|---:|---:|---:|']
    for condition, by_k in metrics.items():
        for k, value in by_k.items():
            table.append(f"| {condition} | {k} | {value['n_applicable']} | {value['zero_hit_rate_answerable']:.3f} | {value['target_hit_rate']:.3f} | {value['complete_evidence']:.3f} |")
    (output / 'report.md').write_text('# 固定检索条件的查询构造实验\n\n'
        '六题开发候选集，经 Agent 原页审核并冻结，未经人类审核。原题与规则查询使用同一 evidence-v2 评分器重算，'
        '固定生产解析缓存、分块、SQLite FTS5、K、来源范围及每题每条件一次搜索预算。规则只读问题文本；人工关键词仅诊断。\n\n'
        + '\n'.join(table) + '\n\n零候选率表示没有返回块；有块但没有目标数字另计目标缺失。'
        '目标首排名由指标和目标数字的单块命中定义，完整证据仍需所有必要表头、单位、年份及口径。'
        '资料缺失题不进入覆盖分母。逐题查询、完整候选顺序、排名与配对退步均已保存。'
        '一组相关开发样本不支持置信区间、稳定提升或 Agent 能力结论。此实验不测工具展示或模型实际上下文覆盖。\n', encoding='utf-8')
    return report
