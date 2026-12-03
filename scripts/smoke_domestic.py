"""Real SDK smoke checks. No fixtures, Tushare, or model call unless --model.

Writes public source results and metadata into an isolated validation database.
Failures remain failures in the manifest; they are never replaced with examples.
"""
import argparse
from dataclasses import replace
import importlib.metadata
import json
from pathlib import Path
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.db import db_conn, init_db, utcnow_iso
from app.domestic_data import DomesticDataService
from app.research_store import store_financial_records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default='data/domestic-validation/20261016/live')
    parser.add_argument('--datasets', default='fund_profile,fund_nav,income,balance,cashflow,price_history,fund_holdings,fund_fees')
    parser.add_argument('--timeout', type=float, default=20)
    parser.add_argument('--model', action='store_true')
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings = replace(get_settings(), data_dir=output, db_path=output / 'validation.db',
                       upload_dir=output / 'uploads', domestic_data_enabled=True,
                       domestic_data_timeout=args.timeout, provider_retries=0)
    settings.upload_dir.mkdir(exist_ok=True)
    init_db(settings.db_path)
    manifest = {'kind': 'real_sdk_and_optional_real_model', 'started_at': utcnow_iso(),
                'tushare_calls': 0, 'checks': [], 'versions': {}}
    for package in ('akshare', 'baostock'):
        try:
            manifest['versions'][package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            manifest['versions'][package] = None
    for dataset in args.datasets.split(','):
        events = []
        job_id = 'Jdomestic' + uuid.uuid4().hex[:10]
        with db_conn(settings.db_path) as conn:
            conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,created_at) VALUES (?,?,'research','running','[]',?)",
                         (job_id, '真实国内数据验证：' + dataset, utcnow_iso()))
        kwargs = {'dataset': dataset, 'code': '000001' if dataset.startswith('fund_') else '600519', 'limit': 5}
        if dataset in {'income', 'balance', 'cashflow', 'price_history', 'fund_nav', 'fund_holdings'}:
            kwargs.update(start_date='2024-01-01', end_date='2024-12-31')
        if dataset == 'price_history':
            kwargs['start_date'] = '2024-10-01'
        service = DomesticDataService(settings, deadline=time.monotonic() + max(65, args.timeout * 4), on_event=events.append)
        check = {'dataset': dataset, 'job_id': job_id, 'request': kwargs}
        started = time.monotonic()
        try:
            result = service.query(**kwargs)
            result['records'] = store_financial_records(settings.db_path, job_id, result['records'])
            (output / f'{dataset}.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            check.update(ok=bool(result['rows']), rows=len(result['rows']), records=len(result['records']),
                         metadata=result['metadata'], metrics=sorted({r['metric'] for r in result['records']}))
            # A repeated query must use exactly the same saved source snapshot.
            cached = service.query(**kwargs)
            check['cache_verified'] = cached['metadata']['cache_hit'] and cached['metadata']['snapshot_id'] == result['metadata']['snapshot_id']
        except Exception as error:
            check.update(ok=False, error_code=getattr(error, 'code', type(error).__name__))
        check['seconds'] = round(time.monotonic() - started, 2)
        (output / f'{dataset}-events.json').write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding='utf-8')
        with db_conn(settings.db_path) as conn:
            conn.execute('UPDATE jobs SET status=?,finished_at=? WHERE id=?',
                         ('succeeded' if check['ok'] else 'failed', utcnow_iso(), job_id))
        manifest['checks'].append(check)
        (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({key: check.get(key) for key in ('dataset', 'ok', 'rows', 'records', 'error_code', 'seconds')}, ensure_ascii=False), flush=True)
    if args.model:
        from app.assistant.runner import run_conversation_job
        from app.conversations import create_conversation, create_turn, get_conversation
        from app.schemas import ConversationMessageRequest
        cid = create_conversation(settings)['conversation']['id']
        question = '华夏成长混合基金000001最近五次披露的净值分别是多少？请注明净值所属日期，币种不明就说明，不要提供买卖建议。'
        turn = create_turn(settings, cid, ConversationMessageRequest(content=question))
        run_conversation_job(turn['job_id'], settings=settings)
        result = get_conversation(settings, cid)
        (output / 'model-conversation.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        with db_conn(settings.db_path) as conn:
            job = dict(conn.execute('SELECT id,status,error,model_calls,prompt_tokens,completion_tokens,tool_steps FROM jobs WHERE id=?', (turn['job_id'],)).fetchone())
            events = [dict(row) for row in conn.execute('SELECT phase,name,message,detail_json FROM events WHERE job_id=? ORDER BY id', (turn['job_id'],))]
        (output / 'model-events.json').write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding='utf-8')
        dataset_events = [event for event in events if event['phase'] == 'tool' and event['name'] == 'get_domestic_dataset' and event['detail_json']]
        successful = []
        for event in dataset_events:
            details = json.loads(event['detail_json'])
            data = details.get('result') or {}
            if data.get('ok') and data.get('dataset') == 'fund_nav' and data.get('rows'):
                successful.append(data)
        job['used_real_nav_dataset'] = bool(successful)
        manifest['model'] = job
        print(json.dumps({'model': job}, ensure_ascii=False), flush=True)
    manifest['finished_at'] = utcnow_iso()
    manifest['all_sdk_checks_passed'] = bool(manifest['checks']) and all(item['ok'] and item.get('cache_verified') for item in manifest['checks'])
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
