"""Predeclared, offline paired test of one structural associated-read policy.

This constructs counterfactual model messages; it never calls a model. Initial
retrieval, its rank-one read and the whole serialized-message cap are identical.
Only the candidate can add up to four structure-supported context-zero reads.
"""
from copy import deepcopy
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import time

from app.agent.context import encoded, model_result
from app.agent.tools import ToolContext, run_tool
from app.db import db_conn, utcnow_iso
from app.search.index import make_snippet, search_chunks
from .component import paragraphs, seed_database
from .graders import evidence_score
from .network import frozen_network
from .query_experiment import construct_query, first_target_rank, load_version, sha256
from .runtime import atomic_json
from .visibility import visible_chunks

INITIAL_K = 8
CONTEXT_CHARS = 20000
EXTRA_READS = 4
STRATEGIES = ('baseline', 'associated')


def _write_jsonl(path, records):
    with Path(path).open('x', encoding='utf-8') as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')


def design_manifest(root, output, cache, version):
    """Freeze the strategy and fingerprints before any initial search or read."""
    paths = ['evals/associated_read.py', 'evals/associated_structure.py',
             'scripts/evaluate_associated_reads.py', 'evals/query_experiment.py',
             'evals/graders.py', 'evals/component.py', 'app/agent/tools.py',
             'app/agent/context.py', 'app/agent/presentation.py',
             'app/ingestion/pdfs.py', 'app/ingestion/pdf_tables.py', 'app/ingestion/chunker.py',
             'app/search/index.py', 'app/search/tokenizer.py']
    frozen = json.loads((version / 'manifest.json').read_text())
    return {'schema_version': 1, 'campaign': 'associated-read-v3-20261022',
        'registration_status': 'frozen_before_initial_retrieval',
        'registered_at_utc': datetime.now(timezone.utc).isoformat(),
        'candidate_not_human_reviewed': True, 'model_calls': 0, 'network_calls': 0,
        'case_count': 6, 'applicable_complete_evidence_denominator': 5,
        'dataset_version': 'evidence-v2', 'dataset_manifest_sha256': sha256(version / 'manifest.json'),
        'dataset_inputs': frozen['inputs'], 'corpus': frozen['corpus'],
        'query_condition': 'rule_metric_phrase', 'query_input': 'public question only; fixed metric-phrase-v1',
        'initial_k': INITIAL_K, 'initial_search_calls_per_case': 1,
        'initial_read_policy': 'Read rank1 only, context1; K8 is not eight material reads. No gold-based anchor selection.',
        'baseline': 'The common rank1/context1 raw read shown with current production model_result/evidence_preview.',
        'candidate': 'Identical initial read/message prefix, then up to4 context0 read_source calls selected solely from generic original structure.',
        'selector_inputs': 'rank1 chunk, actual initial context1 read chunk IDs, same source whitelist; no question/gold/targets/answer page/value input',
        'selector_forbidden': ['case_id', 'gold', 'target amounts', 'answer pages', 'new search', 'increased K', 'new sources', 'guessed adjacent-page continuation'],
        'max_extra_read_calls': EXTRA_READS, 'read_chunk_budget': 20,
        'serialized_context_char_cap': CONTEXT_CHARS,
        'context_accounting': 'len(production encoded(messages))<=20000; includes original user question, all assistant tool calls/arguments, shared initial search result, initial read, all associated read tool content/preview/wrappers and JSON escaping. Compact-JSON tool body sum is separately recorded. No hidden metadata counts as seen.',
        'view_policy': 'Current production model_result, using remaining aggregate character room; stop if a whole valid projected result cannot fit. No string slicing, no partial numeric tokens.',
        'metric_policy': {'initial': 'K8 target first rank and evidence score',
            'raw_after_reads': 'Original returned chunk text only; hidden metadata is excluded.',
            'constructed_context': 'Only displayed source-bound snippets/body/table context extracted from actual constructed tool contents. Counterfactual, not observed model behavior.',
            'recall_attribution': 'Only K8 target miss is retrieval insufficiency; K8 hit not reached by fixed rank1 read is ranking/read-policy gap.',
            'association_integrity': 'Selected invalid/nonexistent/out-of-scope/repeated IDs, missing structural relation/evidence, or mismatched readback are integrity violations. They do not estimate semantic wrong-association rate. Rejected candidates and gold-irrelevant valid links are not structural mistakes.',
            'wrong_association': 'Unscored without independent structural relation qrels; raw selector witnesses and original metadata remain available for separate audit.'},
        'no_post_result_tuning': True, 'run_once_new_output_only': True,
        'existing_page108_observation': 'Previous unscored Agent trial stays unscored; this experiment adds no equivalent gold path.',
        'parser_cache': {'path': str(cache.relative_to(root)), 'summary_sha256': sha256(cache / 'summary.json')},
        'source_sha256': {path: sha256(root / path) for path in paths},
        'limitations': ['Six development questions in one connected group, five applicable; no stable capability/causal Agent improvement claim.',
            'Deterministic top1 reading is an offline policy proxy, not an actual model action.',
            'Lexical original-page anchor coverage does not establish semantic table correctness or source factual truth.']}


def append_tool_view(messages, ctx, name, arguments, payload, *, cap=CONTEXT_CHARS):
    """Append a complete production projection within the full-message cap."""
    call_id = 'offline_call_' + str(sum(item.get('role') == 'tool' for item in messages))
    call = {'role': 'assistant', 'content': None, 'tool_calls': [{'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': encoded(arguments)}}]}
    available = cap - len(encoded([*messages, call])) - 150
    if available <= 0:
        return None
    maximum = min(20000, available)
    for _ in range(20):
        view = model_result(ctx, name, payload, max_chars=maximum)
        result = {'role': 'tool', 'tool_call_id': call_id, 'content': encoded(view)}
        proposed = [*messages, call, result]
        length = len(encoded(proposed))
        if length <= cap:
            messages.extend([call, result])
            return {'view': view, 'serialized_view_characters': len(encoded(view)),
                    'serialized_context_characters': length,
                    'serialized_message_characters': len(encoded(proposed)),
                    'context_truncated': bool(view.get('context_truncated')) if isinstance(view, dict) else False}
        maximum -= max(1, length - cap)
        if maximum <= 0:
            break
    return None


def _raw_chunks(payload, reverse):
    return [{'document_id': reverse[payload['source_id']], 'page': chunk.get('page'),
             'chunk_id': chunk['chunk_id'], 'text': chunk['text']}
            for chunk in payload.get('chunks', []) if isinstance(chunk, dict) and isinstance(chunk.get('text'), str)]


def _score_view(messages, chunks, reverse, gold):
    seen = []
    for message in messages:
        if message.get('role') == 'tool':
            seen.extend(visible_chunks(json.loads(message['content']), chunks, reverse))
    return evidence_score(seen, gold), seen


def _displayed_ids(value, chunks, inherited_source=None):
    """Locate only displayed document records; never descend into metadata."""
    if isinstance(value, list):
        return set().union(*[_displayed_ids(item, chunks, inherited_source) for item in value]) if value else set()
    if not isinstance(value, dict):
        return set()
    source = value.get('source_id', inherited_source)
    row = chunks.get(str(value.get('chunk_id')))
    found = set()
    if (row and row['source_id'] == source and value.get('page', row.get('page')) == row.get('page')
            and (isinstance(value.get('text'), str) or isinstance(value.get('snippet'), str)
                 or isinstance(value.get('table_context'), list))):
        found.add(row['id'])
    for key in ('preview', 'chunks', 'results', 'value'):
        if key in value:
            found.update(_displayed_ids(value[key], chunks, source))
    return found


def _summarize_strategy(messages, raw_reads, outcomes, chunks, reverse, gold, common_calls, targets):
    raw = [chunk for read in raw_reads for chunk in _raw_chunks(read, reverse)]
    visible_score, seen = _score_view(messages, chunks, reverse, gold)
    seen_ids = set()
    for message in messages:
        if message.get('role') == 'tool':
            seen_ids.update(_displayed_ids(json.loads(message['content']), chunks))
    raw_ids = {item['chunk_id'] for item in raw}
    return {'raw_evidence': evidence_score(raw, gold), 'constructed_context_evidence': visible_score,
        'raw_target_first_rank': first_target_rank(raw, targets),
        'constructed_context_target_first_rank': first_target_rank(seen, targets),
        'read_calls': len(raw_reads), 'extra_read_calls': max(0, len(raw_reads) - common_calls),
        'read_chunk_returns': sum(len(read.get('chunks', [])) for read in raw_reads),
        'unique_read_chunks': len(raw_ids), 'read_text_characters': sum(len(item['text']) for item in raw),
        'serialized_context_characters': len(encoded(messages)),
        'serialized_message_characters': len(encoded(messages)),
        'fixed_user_characters': sum(len(message['content']) for message in messages if message['role'] == 'user'),
        'context_cap': CONTEXT_CHARS,
        'serialized_tool_content_characters': sum(len(message['content']) for message in messages if message['role'] == 'tool'),
        'truncated_tool_views': sum(bool(item and item['context_truncated']) for item in outcomes),
        'unsent_read_results': sum(item is None for item in outcomes),
        'read_chunk_ids': sorted(raw_ids), 'visible_chunk_ids': sorted(seen_ids),
        'visibility_scope': 'offline counterfactual constructed messages; zero model requests',
        'raw_metadata_counted_as_visible': False}


def _paired_reason(initial, baseline, candidate):
    before, after = baseline['constructed_context_evidence'], candidate['constructed_context_evidence']
    if not before['applicable']:
        return {'change': 'not_applicable', 'reason': 'unanswerable question; no evidence-coverage pass inferred'}
    if int(after['complete']) > int(before['complete']) or after['recall'] > before['recall']:
        change = 'improve'
    elif int(after['complete']) < int(before['complete']) or after['recall'] < before['recall']:
        change = 'regress'
    else:
        change = 'same'
    if initial['first_target_rank'] is None:
        reason = 'frozen_target_initial_K8_miss_retrieval_insufficiency'
    elif baseline['raw_target_first_rank'] is None:
        reason = 'K8_target_hit_but_fixed_rank1_read_policy_or_ranking_gap'
    elif baseline['raw_evidence']['complete'] and not before['complete']:
        reason = 'retrieved_and_read_but_not_fully_present_in_constructed_context'
    elif after['complete'] and not before['complete']:
        reason = 'structure_read_completed_required_context'
    elif candidate['extra_read_calls'] == 0:
        reason = 'no_structurally_supported_unread_candidate'
    elif candidate['unsent_read_results'] or candidate['truncated_tool_views']:
        reason = 'added_structural_reads_but_context_budget_or_missing_evidence_remains'
    else:
        reason = 'structural_read_did_not_complete_the_frozen_gold_evidence'
    return {'change': change, 'reason': reason,
            'constructed_recall_delta': after['recall'] - before['recall'],
            'constructed_complete_delta': int(after['complete']) - int(before['complete'])}


def evaluate(root, output, cache, *, version=None):
    from .associated_structure import candidates
    root, output, cache = Path(root).resolve(), Path(output).resolve(), Path(cache).resolve()
    version = Path(version).resolve() if version else root / 'evals/versions/evidence-v2'
    if output.exists():
        raise ValueError('output already exists; this registered paired experiment cannot be overwritten or retried')
    cases, gold, targets, documents, _ = load_version(root, version)
    if len(cases) != 6 or sum(bool(gold[case['case_id']]['evidence_sets']) for case in cases) != 5:
        raise ValueError('expected the original six frozen questions and five applicable golds')
    registration = design_manifest(root, output, cache, version)
    output.mkdir(parents=True)
    atomic_json(output / 'design-manifest.json', registration)
    registration_hash = sha256(output / 'design-manifest.json')
    rules = json.loads((version / 'query-rules.json').read_text())
    queries = {case['case_id']: construct_query(case['turns'][0], rules) for case in cases}
    atomic_json(output / 'predeclared-queries.json', queries)
    started = time.monotonic()
    results, frozen_initial, bodies, cache_records = [], [], [], {}
    with frozen_network():
        parsed = {}
        for identity, doc in documents.items():
            parsed[identity], cache_records[identity] = paragraphs(root, doc, cache)
        # Freeze every initial candidate list once, before any associated read.
        databases = {}
        for case in cases:
            folder = output / case['case_id']; folder.mkdir()
            database = folder / 'evidence.sqlite'
            selected = {identity: documents[identity] for identity in case['allowed_document_ids']}
            mapping = seed_database(root, database, selected, parsed)
            reverse = {sid: identity for identity, sid in mapping.items()}
            with db_conn(database) as conn:
                rows, tokens = search_chunks(conn, queries[case['case_id']], list(mapping.values()),
                                             limit=INITIAL_K, include_score=True)
                hits = [{'document_id': reverse[row['source_id']], 'source_id': row['source_id'],
                         'page': row['page'], 'chunk_id': row['id'], 'seq': row['seq'],
                         'text': row['text'], 'score': row['retrieval_score']} for row in rows]
            initial = {'case_id': case['case_id'], 'query': queries[case['case_id']], 'condition': 'rule_metric_phrase',
                       'k': INITIAL_K, 'search_calls': 1, 'hits': hits, 'tokens': tokens,
                       'first_target_rank': first_target_rank(hits, targets[case['case_id']]),
                       'evidence': evidence_score(hits, gold[case['case_id']]),
                       'read_anchor_chunk_id': hits[0]['chunk_id'] if hits else None}
            frozen_initial.append(initial)
            databases[case['case_id']] = (database, mapping, reverse)
        _write_jsonl(output / 'initial-candidates.jsonl', frozen_initial)
        initial_hash = sha256(output / 'initial-candidates.jsonl')
        for case, initial in zip(cases, frozen_initial):
            identity = case['case_id']; expected = gold[identity]
            database, mapping, reverse = databases[identity]
            job_id = 'Jassoc_' + identity.replace('-', '_')
            with db_conn(database) as conn:
                conn.execute('INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at) VALUES (?,?,?,?,?,?)',
                             (job_id, case['turns'][0], 'materials', json.dumps(list(mapping.values())), 'running', utcnow_iso()))
                chunks = {str(row['id']): dict(row) for row in conn.execute('SELECT * FROM chunks')}
                sources = {row['id']: dict(row) for row in conn.execute('SELECT * FROM sources')}
            ctx = ToolContext(database, job_id, list(mapping.values()), 20)
            messages = [{'role': 'user', 'content': case['turns'][0]}]
            search_payload = {'ok': True, 'total': len(initial['hits']), 'results': [
                {'source_id': hit['source_id'], 'source_name': sources[hit['source_id']]['name'],
                 'publish_date': sources[hit['source_id']]['publish_date'], 'chunk_id': hit['chunk_id'], 'page': hit['page'],
                 'paragraph': str(chunks[str(hit['chunk_id'])]['para_start']) + '-' + str(chunks[str(hit['chunk_id'])]['para_end']),
                 'snippet': make_snippet(hit['text'], initial['tokens'])} for hit in initial['hits']],
                'note': '关键词检索（中文二字组匹配），非语义检索'}
            append_tool_view(messages, ctx, 'search_documents', {'query': initial['query'], 'limit': INITIAL_K}, search_payload)
            raw_reads, outcomes = [], []
            if initial['hits']:
                hit = initial['hits'][0]
                args = {'source_id': hit['source_id'], 'chunk_id': hit['chunk_id'], 'context': 1}
                raw = run_tool(ctx, 'read_source', encoded(args))
                raw_reads.append(raw)
                outcomes.append(append_tool_view(messages, ctx, 'read_source', args, raw))
            common_messages, common_reads, common_outcomes = deepcopy(messages), deepcopy(raw_reads), deepcopy(outcomes)
            baseline = _summarize_strategy(common_messages, common_reads, common_outcomes, chunks, reverse, expected, len(common_reads), targets[identity])
            selector = {'selector_version': 'not_called_no_initial_hits', 'candidates': [], 'rejected': []} if not initial['hits'] else None
            if initial['hits']:
                with db_conn(database) as conn:
                    selector = candidates(conn, [chunks[str(initial['hits'][0]['chunk_id'])]], list(mapping.values()),
                        read_chunk_ids=[chunk['chunk_id'] for read in raw_reads for chunk in read['chunks']], max_extra_reads=EXTRA_READS)
            wrong, calls = [], []
            already = {chunk['chunk_id'] for read in raw_reads for chunk in read['chunks']}
            for association in selector.get('candidates', [])[:EXTRA_READS]:
                cid = association.get('chunk_id'); chunk = chunks.get(str(cid))
                if (chunk is None or chunk['source_id'] not in mapping.values() or cid in already
                        or association.get('source_id') != chunk['source_id']
                        or association.get('page', chunk.get('page')) != chunk.get('page')
                        or not association.get('relation') or not association.get('evidence')
                        or not association.get('from_chunk_ids')
                        or any(origin != initial['read_anchor_chunk_id'] for origin in association['from_chunk_ids'])):
                    wrong.append({'candidate': association, 'reason': 'invalid_scope_identity_repeat_or_missing_structure'})
                    continue
                if len(encoded(messages)) >= CONTEXT_CHARS:
                    calls.append({'candidate': association, 'performed': False, 'reason': 'serialized_context_budget_stop'})
                    break
                args = {'source_id': chunk['source_id'], 'chunk_id': cid, 'context': 0}
                raw = run_tool(ctx, 'read_source', encoded(args))
                raw_reads.append(raw); already.add(cid)
                if raw.get('source_id') != chunk['source_id'] or [item['chunk_id'] for item in raw.get('chunks', [])] != [cid]:
                    wrong.append({'candidate': association, 'reason': 'readback_identity_mismatch'})
                outcome = append_tool_view(messages, ctx, 'read_source', args, raw)
                outcomes.append(outcome)
                calls.append({'candidate': association, 'performed': True, 'shown': outcome is not None})
                if outcome is None:
                    break
            candidate = _summarize_strategy(messages, raw_reads, outcomes, chunks, reverse, expected, len(common_reads), targets[identity])
            candidate.update(association_integrity_violations=wrong, association_integrity_violation_count=len(wrong),
                             wrong_association_status='unscored_no_independent_structural_qrels', wrong_association_count=None,
                             association_calls=calls, selector=selector,
                             constructed_context_added_characters=candidate['serialized_context_characters'] - baseline['serialized_context_characters'])
            record = {'case_id': identity, 'answerability': case['answerability'],
                'initial': {key: value for key, value in initial.items() if key not in ('hits', 'tokens')},
                'baseline': baseline, 'associated': candidate,
                'paired': _paired_reason(initial, baseline, candidate),
                'common_initial_message_sha256': hashlib.sha256(encoded(common_messages).encode()).hexdigest(),
                'prefix_shared_byte_identical': messages[:len(common_messages)] == common_messages,
                'counterfactual_only': True, 'model_calls': 0,
                'quality_status': 'not_assessed', 'equivalent_path_status': 'unscored'}
            results.append(record)
            for strategy, content in [('baseline', common_messages), ('associated', messages)]:
                tool_characters = sum(len(message['content']) for message in content if message['role'] == 'tool')
                assert len(encoded(content)) <= CONTEXT_CHARS
                bodies.append({'case_id': identity, 'strategy': strategy, 'messages': content,
                               'serialized_tool_body_characters': tool_characters,
                               'remaining_context_characters': CONTEXT_CHARS - len(encoded(content)),
                               'serialized_message_characters': len(encoded(content)), 'counterfactual_only': True})
            with gzip.open(output / identity / 'raw-reads.json.gz', 'wt', encoding='utf-8') as handle:
                json.dump({'common_read_count': len(common_reads), 'raw_reads': raw_reads}, handle, ensure_ascii=False)
    _write_jsonl(output / 'cases.jsonl', results)
    _write_jsonl(output / 'model-bodies.jsonl', bodies)
    metrics = {}
    for strategy in STRATEGIES:
        applicable = [case[strategy] for case in results if case[strategy]['constructed_context_evidence']['applicable']]
        metrics[strategy] = {'n_applicable': len(applicable),
            'raw_complete_evidence': sum(item['raw_evidence']['complete'] for item in applicable) / len(applicable),
            'constructed_context_complete_evidence': sum(item['constructed_context_evidence']['complete'] for item in applicable) / len(applicable),
            'constructed_context_evidence_recall': sum(item['constructed_context_evidence']['recall'] for item in applicable) / len(applicable),
            'read_calls_all6': sum(case[strategy]['read_calls'] for case in results),
            'serialized_context_characters_all6': sum(case[strategy]['serialized_context_characters'] for case in results),
            'truncated_tool_views_all6': sum(case[strategy]['truncated_tool_views'] for case in results)}
    summary = {'mode': 'offline_associated_read_counterfactual', 'model_calls': 0, 'network_calls': 0,
        'case_count': len(results), 'n_applicable': 5, 'metrics': metrics,
        'paired_counts': {change: sum(case['paired']['change'] == change for case in results)
                          for change in ('improve', 'same', 'regress', 'not_applicable')},
        'extra_read_calls_all6': sum(case['associated']['extra_read_calls'] for case in results),
        'association_integrity_violation_count': sum(case['associated']['association_integrity_violation_count'] for case in results),
        'wrong_association_count': None, 'wrong_association_status': 'unscored_no_independent_structural_qrels',
        'equivalent_path_status': 'unscored', 'quality_status': 'not_assessed',
        'wrong_association_scope': registration['metric_policy']['wrong_association'],
        'design_manifest_sha256': registration_hash, 'initial_candidates_sha256': initial_hash,
        'parser_cache': cache_records, 'elapsed_seconds': time.monotonic() - started,
        'candidate_not_human_reviewed': True, 'limitations': registration['limitations']}
    atomic_json(output / 'metrics.json', summary)
    rows = '\n'.join(f"| {item['case_id']} | {item['initial']['first_target_rank']} | "
        f"{item['baseline']['raw_evidence']['complete']} → {item['associated']['raw_evidence']['complete']} | "
        f"{item['baseline']['constructed_context_evidence']['complete']} → {item['associated']['constructed_context_evidence']['complete']} | "
        f"{item['associated']['extra_read_calls']} | {item['paired']['change']}：{item['paired']['reason']} |" for item in results)
    (output / 'report.md').write_text('# 关联补读离线配对实验\n\n'
        '六道原开发题；完整证据分母固定5，资料缺失题N/A。固定原PDF、evidence-v2金标、生产解析缓存、分块、FTS5、规则查询和K8。'
        'K8不等于读8块：固定rank1读context1，两策略共享同一初读；候选最多4次纯结构context0补读。'
        '完整序列化messages共用20000字符硬上限，包括公开问题、搜索JSON、初读、全部补读、助手调用参数、工具包装与JSON转义；工具正文字符另列，隐藏metadata不算模型看到。此处是离线反事实构造视图，模型调用为0。\n\n'
        '| 题目 | 初始K8目标排名 | 读回完整证据(基线→关联) | 构造上下文完整证据(基线→关联) | 额外读 | 变化及原因 |\n'
        '|---|---:|---|---|---:|---|\n' + rows + '\n\n'
        '只有K8目标未中才归因召回不足；K8命中但固定rank1未读取属于排名/读取策略缺口。拒绝候选不等于误关联，'
        '有效结构边与题目金标无关也不直接判错；无独立结构qrels，误关联率保持unscored，只统计身份/范围/重复/证据完整性违规。先冻结design-manifest再查询，保留逐题候选、原始读回和实际构造工具消息。'
        '此前108页Agent未评分观察保持不变，未加入任何新金标路径；本实验不支持稳定Agent能力或模型效果提升结论。\n', encoding='utf-8')
    return summary
