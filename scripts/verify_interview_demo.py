"""One bounded, real-model rehearsal against a fixed public annual report.

Creates a new isolated database. Does not modify historical runs or app.db.
No external data network is available; only the configured model endpoint.
This is a demonstration check, not a general quality benchmark.
"""
import argparse
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.assistant.runner import run_conversation_job
from app.config import get_settings
from app.conversations import create_conversation, create_turn
from app.db import db_conn
from app.model.budget import SharedModelBudget
from app.schemas import ConversationMessageRequest
from evals.component import paragraphs, seed_database
from evals.corpus import load_manifest, verify_corpus
from evals.network import frozen_network, violations
from evals.runtime import FrozenRuntime, PublicTrace, atomic_json

QUESTION = (
    "根据贵州茅台2024年年报合并利润表，2024年营业收入比2023年增加多少？"
    "给出两年的原始元数值、差额（亿元，两位小数）及原文物理页码。"
    "仅使用所选资料，不查询外部网络。"
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--enable-model-calls', action='store_true')
    args = parser.parse_args()
    if not args.enable_model_calls:
        print(json.dumps({'mode': 'dry_run', 'question': QUESTION,
                          'max_requests': 8, 'max_input_tokens': 200000,
                          'max_output_tokens': 16384, 'seconds': 120,
                          'model_calls': 0}, ensure_ascii=False, indent=2))
        return 0
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=False)
    original = get_settings()
    if not original.model_configured:
        raise ValueError('Model is not configured')
    settings = replace(original, data_dir=output, db_path=output/'app.db',
                       upload_dir=output/'uploads', total_timeout=120,
                       call_timeout=30, model_retries=1)
    settings.upload_dir.mkdir()
    manifest = load_manifest(ROOT/'evals/corpus/manifest.json', ROOT)
    verify_corpus(manifest, ROOT)
    doc = next(item for item in manifest['documents'] if item['document_id'] == 'moutai-2024')
    cached = ROOT/'data/evaluations/seed-preparation-20261021/production-parser'
    parsed, receipt = paragraphs(ROOT, doc, cached)
    mapping = seed_database(ROOT, settings.db_path, {'moutai-2024': doc}, {'moutai-2024': parsed})
    budget = SharedModelBudget(max_requests=8, max_input_tokens=200000,
                               max_output_tokens=16384, output_per_request=2048,
                               seconds=120,
                               on_change=lambda value: atomic_json(output/'budget.json', value))
    trace = PublicTrace(output/'model-trace.jsonl',
                        secrets=[original.model_api_key, original.search_api_key])
    now = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    atomic_json(output/'manifest.json', {'purpose': 'single interview rehearsal',
                'real_model': True, 'created_at': now, 'question': QUESTION,
                'source': doc, 'parser_cache': receipt,
                'quality_scope': 'inspect the saved answer and original page; no general pass rate'})
    started = time.monotonic()
    with frozen_network():
        cid = create_conversation(settings)['conversation']['id']
        job = create_turn(settings, cid, ConversationMessageRequest(
            content=QUESTION, source_ids=list(mapping.values())))
        runtime = FrozenRuntime(job['job_id'], now, budget, trace, ROOT,
                                documents={doc['source_url']: doc})
        print(json.dumps({'job_id': job['job_id'], 'output': str(output), 'real_model': True}), flush=True)
        run_conversation_job(job['job_id'], settings, runtime=runtime)
        runtime.wait_children(budget.deadline)
    with db_conn(settings.db_path) as conn:
        record = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (job['job_id'],)).fetchone())
        messages = [dict(row) for row in conn.execute('SELECT role,content FROM conversation_messages ORDER BY id')]
        calculations = [dict(row) for row in conn.execute('SELECT * FROM calculations')]
    result = {key: record[key] for key in ('id','status','error','model_calls','tool_steps',
              'prompt_tokens','completion_tokens','estimated_cost','cost_note')}
    result.update(conversation_id=cid, elapsed_seconds=time.monotonic()-started,
                  messages=messages, calculations=calculations, network_denials=violations(),
                  budget=budget.snapshot())
    atomic_json(output/'summary.json', result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if record['status'] == 'succeeded' else 1


if __name__ == '__main__':
    raise SystemExit(main())
