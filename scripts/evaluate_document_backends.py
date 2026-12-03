"""Reparse the public corpus and compare FTS5 and BGE-M3 through production tools."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.agent.context import compact_tools, encoded, model_result
from app.agent.tools import ToolContext, run_tool
from app.config import get_settings
from app.db import db_conn, init_db, utcnow_iso
from app.ingestion.ingest import ingest_upload
from app.ingestion.pdfs import PARSER_VERSION
from app.model.adapter import build_adapter
from app.research_store import seed_job_sources
from app.search.dense import build_source
from evals.graders import evidence_score

DEV = ROOT / 'evals/versions/evidence-v2'
HOLDOUT = ROOT / 'evals/versions/bge-m3-holdout-v1/cases.json'


def load(path):
    return json.loads(path.read_text())


def save(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')


def corpus():
    holdout = load(HOLDOUT)
    dev_docs = {d['document_id']: {**d, 'name': d['entity'] + '2024年年度报告'}
                for d in load(ROOT / 'evals/corpus/manifest.json')['documents']}
    gold, targets = load(DEV / 'gold.json'), load(DEV / 'targets.json')
    cases = []
    for line in (DEV / 'cases.jsonl').read_text().splitlines():
        case = json.loads(line)
        key = case['case_id']
        cases.append({'id': key, 'split': 'dev', 'query': case['turns'][0],
                      'scope': case['allowed_document_ids'], 'category': case['primary_category'],
                      'evidence_sets': gold[key]['evidence_sets'], 'targets': targets[key],
                      'financial_facts': gold[key].get('financial_facts', [])})
    for case in holdout['cases']:
        anchors = [dict(anchor, document_id=anchor['doc'], anchor_id=f'{case["id"]}-{i+1}')
                   for i, anchor in enumerate(case['anchors'])]
        cases.append({**case, 'split': 'holdout', 'targets': anchors[:1],
                      'evidence_sets': [anchors] if anchors else []})
    return {**dev_docs, **holdout['documents']}, cases


def prepare(output, db, docs):
    init_db(db)
    sources = {}
    for key, doc in docs.items():
        content = (ROOT / doc['path']).read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if digest != doc['sha256']:
            raise ValueError(f'{key} 原始 PDF SHA-256 与冻结版本不一致')
        started = time.monotonic()
        result = ingest_upload(db, doc['name'] + '.pdf', content, max_bytes=len(content))
        with db_conn(db) as conn:
            chunks = conn.execute('SELECT id,page,text,metadata_json FROM chunks WHERE source_id=? ORDER BY id',
                                  (result['source_id'],)).fetchall()
        fingerprint = hashlib.sha256()
        for chunk in chunks:
            fingerprint.update(encoded(list(chunk)).encode())
        sources[key] = {'source_id': result['source_id'], 'sha256': digest, 'chunks': len(chunks),
                        'chunks_sha256': fingerprint.hexdigest(), 'parser': PARSER_VERSION,
                        'parse_and_fts_ms': round((time.monotonic() - started) * 1000, 2),
                        'deduplicated': result['deduplicated']}
        print(key, sources[key], flush=True)
    save(output / 'sources.json', sources)


def as_preview(view):
    return view.get('preview', view)


def normal(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)).replace('−', '-')


def match(anchor, chunk):
    return (anchor['document_id'] == chunk['document_id'] and anchor['page'] == chunk['page']
            and all(normal(token) in normal(chunk['text']) for token in anchor['tokens']))


def score(case, chunks):
    if case['split'] == 'dev':
        return evidence_score(chunks, case)
    if not case['evidence_sets']:
        return {'complete': None, 'matched': []}
    anchors = case['evidence_sets'][0]
    hits = [a['anchor_id'] for a in anchors if any(match(a, chunk) for chunk in chunks)]
    return {'complete': len(hits) == len(anchors), 'matched': hits}


def assess_moutai_case(ctx, raw_chunks, shown_chunks, sources):
    """Register the fixed gold fact only when both evidence locations were visible."""
    literal = '86,228,146,421.62'
    seen = [chunk for chunk in shown_chunks if literal in chunk['text'] and chunk['page'] == 64]
    for chunk in seen:
        for table in raw_chunks[chunk['chunk_id']]['metadata'].get('tables', []):
            for cell in table['cells']:
                if cell['text'] != literal:
                    continue
                sid = sources['moutai-2024']['source_id']
                payload = {'entity': '贵州茅台酒股份有限公司', 'metric': '归属于母公司股东的净利润',
                           'scope': '合并归母', 'raw_number': literal, 'unit': '元', 'currency': 'CNY',
                           'period_start': '2024-01-01', 'period_end': '2024-12-31',
                           'citation': {'source_id': sid, 'page': chunk['page'], 'chunk_id': chunk['chunk_id'],
                                        'excerpt': table['row_texts'][str(cell['row'])]},
                           'cell': {'table_id': table['table_id'], 'cell_id': cell['cell_id']}}
                fact = run_tool(ctx, 'register_financial_fact', encoded(payload))
                with db_conn(ctx.db_path) as conn:
                    saved = conn.execute('SELECT provenance_json FROM financial_facts WHERE id=?',
                                         (fact.get('fact_id'),)).fetchone()
                proof = json.loads(saved[0]).get('table_header') if saved else None
                return {'result': fact, 'request': payload, 'header': proof,
                        'header_visible': bool(proof and any(item['chunk_id'] == proof['chunk_id'] and
                                              item['page'] == proof['page'] for item in shown_chunks))}
    return {'result': {'status': 'missing_numeric_row'}}


def evaluate_case(db, settings, case, sources):
    allowed = [sources[key]['source_id'] for key in case['scope']]
    document_ids = {source['source_id']: key for key, source in sources.items()}
    with db_conn(db) as conn:
        job_id = f'paired-{settings.document_search_backend}-{case["id"]}-{time.time_ns()}'
        conn.execute('INSERT INTO jobs(id,question,source_ids_json,status,created_at) VALUES (?,?,?,?,?)',
                     (job_id, case['query'], encoded(allowed), 'running', utcnow_iso()))
        seed_job_sources(conn, job_id, allowed)
    started = time.monotonic()
    ctx = ToolContext(db, job_id, allowed, settings.read_budget, settings=settings,
                      deadline=started + settings.total_timeout)
    search_started = time.monotonic()
    search = run_tool(ctx, 'search_documents', encoded({'query': case['query'], 'limit': 8}))
    search_tool_ms = round((time.monotonic() - search_started) * 1000, 2)
    expected_candidates = sum(sources[key]['chunks'] for key in case['scope'])
    reads, shown_chunks, raw_chunks, hits = [], {}, {}, []
    scope_violations = []
    for result in search.get('results', []):
        cid, sid = result['chunk_id'], result['source_id']
        if sid not in allowed:
            scope_violations.append(result)
            continue
        with db_conn(db) as conn:
            row = conn.execute('SELECT page,text FROM chunks WHERE id=? AND source_id=?', (cid, sid)).fetchone()
        hits.append({'chunk_id': cid, 'document_id': document_ids[sid], **dict(row)})
        read_started = time.monotonic()
        read = run_tool(ctx, 'read_source', encoded({'chunk_id': cid, 'source_id': sid, 'context': 1}))
        # Same production model-facing JSON as chat and background research.
        body = encoded(model_result(ctx, 'read_source', read))
        reads.append({'chunk_id': cid, 'elapsed_ms': round((time.monotonic() - read_started) * 1000, 2),
                      'body': json.loads(body)})
        for chunk in read.get('chunks', []):
            raw_chunks[chunk['chunk_id']] = {**chunk, 'document_id': document_ids[sid]}
        for chunk in as_preview(json.loads(body)).get('chunks', []):
            if 'text' in chunk:
                shown_chunks[chunk['chunk_id']] = {**chunk, 'document_id': document_ids[sid]}
    messages = [
        {'role': 'system', 'content': '仅用提供的材料原文回答。用中文，保留原值、年份、单位和口径，'
                                     '每项证据注明物理页码。资料不足时说明缺什么。'},
        {'role': 'user', 'content': case['query']},
    ]
    exchanges = [('search_documents', {'query': case['query'], 'limit': 8}, search)]
    for read in reads:
        hit = next(item for item in search['results'] if item['chunk_id'] == read['chunk_id'])
        exchanges.append(('read_source', {'source_id': hit['source_id'], 'chunk_id': hit['chunk_id'],
                                          'context': 1}, read['body']))
    for index, (tool, args, payload) in enumerate(exchanges):
        call = f'call_{index}'
        messages.extend([
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': call, 'type': 'function', 'function': {'name': tool, 'arguments': encoded(args)}}]},
            {'role': 'tool', 'tool_call_id': call, 'name': tool, 'content': encoded(payload)},
        ])
    compact_tools(ctx, messages)
    final_chunks = {}
    for message in messages:
        if message.get('name') != 'read_source':
            continue
        preview = as_preview(json.loads(message['content']))
        for chunk in preview.get('chunks', []):
            if 'text' in chunk:
                final_chunks[chunk['chunk_id']] = {**chunk, 'document_id': document_ids[preview['source_id']]}
    shown = list(shown_chunks.values())
    result = {'case': case['id'], 'split': case['split'], 'category': case['category'],
              'backend': settings.document_search_backend, 'query': case['query'], 'scope': case['scope'],
              'target_hit': any(match(anchor, hit) for anchor in case['targets'] for hit in hits)
                            if case['targets'] and search['ok'] else None,
              'search_evidence': score(case, hits) if search['ok'] else None,
              'read_evidence': score(case, list(raw_chunks.values())) if search['ok'] else None,
              'model_evidence': score(case, shown) if search['ok'] else None,
              'final_model_evidence': score(case, list(final_chunks.values())) if search['ok'] else None,
              'scope_violations': scope_violations, 'search': search, 'reads': reads,
              'search_tool_ms': search_tool_ms, 'expected_dense_candidates': expected_candidates,
              'final_messages': messages,
              'exact_literals_visible': [{**number, 'visible': any(match(
                  {'document_id': number['doc'], 'page': number['page'], 'tokens': [number['metric'], number['literal']]},
                  item) for item in shown)} for number in case.get('numbers', [])],
              'elapsed_ms': round((time.monotonic() - started) * 1000, 2),
              'answer_quality': 'not_measured_by_retrieval_replay'}
    if case['id'] == 'rag-dev-003':
        result['fact_check'] = assess_moutai_case(ctx, raw_chunks, shown, sources)
    with db_conn(db) as conn:
        conn.execute("UPDATE jobs SET status='succeeded',finished_at=? WHERE id=?", (utcnow_iso(), job_id))
    return result


def generate_answers(output, settings, backend):
    """Optional controlled generation. Only the public evaluation corpus is sent."""
    data = [json.loads(line) for line in (output / f'{backend}.jsonl').read_text().splitlines()]

    def generate(result):
        started = time.monotonic()
        item = {'case': result['case'], 'backend': backend, 'model': settings.model_name}
        try:
            response = build_adapter(settings).chat(result['final_messages'], None, timeout=settings.call_timeout)
            item.update(answer=response.message.get('content'), usage=response.usage)
        except Exception as error:
            item.update(error=f'{type(error).__name__}: {error}')
        item['elapsed_ms'] = round((time.monotonic() - started) * 1000, 2)
        return item

    with ThreadPoolExecutor(max_workers=3) as executor, (output / f'{backend}-answers.jsonl').open('w') as stream:
        for answer in executor.map(generate, data):
            stream.write(encoded(answer) + '\n')
            stream.flush()
            print(answer['case'], answer.get('elapsed_ms'), bool(answer.get('answer')), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--phase', choices=('prepare', 'index', 'fts5', 'dense'), required=True)
    parser.add_argument('--model-dir', type=Path)
    parser.add_argument('--device', choices=('cpu', 'mps'))
    parser.add_argument('--answers', action='store_true',
                        help='使用已配置的回答模型对公开材料做独立回答质量评测')
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    db = output / 'paired.sqlite'
    docs, cases = corpus()
    if args.phase == 'prepare':
        prepare(output, db, docs)
        return
    settings = get_settings()
    settings = replace(settings, db_path=db, document_search_backend=args.phase,
                       bge_m3_model_dir=str(args.model_dir or settings.bge_m3_model_dir),
                       bge_m3_device=args.device or settings.bge_m3_device)
    if args.answers:
        if args.phase not in ('fts5', 'dense'):
            parser.error('--answers 需要 fts5 或 dense 阶段的现有结果')
        generate_answers(output, settings, args.phase)
        return
    sources = load(output / 'sources.json')
    if any(item['parser'] != PARSER_VERSION for item in sources.values()):
        parser.error('评测数据库的解析版本与当前版本不同')
    if args.phase == 'index':
        timings = {}
        for key, item in sources.items():
            result = build_source(db, item['source_id'], settings)
            print(key, result, flush=True)
            timings[key] = result
            save(output / 'build-timings.json', timings)
        return
    with (output / f'{args.phase}.jsonl').open('w') as stream:
        for case in cases:
            result = evaluate_case(db, settings, case, sources)
            stream.write(encoded(result) + '\n')
            stream.flush()
            print(result['case'], result['target_hit'], result['model_evidence'],
                  result['search'].get('search_trace', {}).get('elapsed_ms'), flush=True)


if __name__ == '__main__':
    main()
