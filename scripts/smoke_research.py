#!/usr/bin/env python3
"""真实无上传研究闭环：使用本机配置，不注入模型或数据替身。"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.config import get_settings
from app.db import db_conn, init_db, utcnow_iso
from app.providers import build_provider_registry
from app.agent.runner import run_job
from app.agent.report import build_export_json, report_to_markdown
from app.research_store import get_job_scope, list_financial_records

QUESTION = ('比较 AAPL 与 MSFT 的 2024 财年收入、净利润、净利率和收入同比变化。'
            '请自行查 SEC 财报指标和两家公司 2024 年报原文，阅读经营变化解释并引用真实片段。'
            '必须列出各自财年起止、收入指标原始定义，说明期间差异，不把财年当作同一自然年。'
            '所有表格数字用原始 USD 数值，净利率和同比先 calculate，输入引用 data_id；不要自行换算亿/百万。'
            '研究期间为财年期末落在 2023-01-01 至 2024-12-31 的记录，2023 数据作为同比基期。'
            '只使用在 2025-03-01 前公开的信息。不要补充模型记忆。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--question', default=QUESTION)
    parser.add_argument('--output', type=Path, default=ROOT / 'data' / 'research-smoke')
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--max-steps', type=int, default=32)
    args = parser.parse_args()
    if not 10 <= args.timeout <= 900 or not 1 <= args.max_steps <= 48:
        parser.error('timeout需10–900秒，max-steps需1–48')
    settings = replace(get_settings(), total_timeout=args.timeout, max_steps=args.max_steps)
    if not settings.model_configured or not any(c['available'] for c in build_provider_registry(settings).capabilities()):
        print('缺少模型或公开来源配置；未发起请求。')
        return 2
    init_db(settings.db_path)
    job_id = 'Jlive' + uuid.uuid4().hex[:10]
    with db_conn(settings.db_path) as conn:
        conn.execute('INSERT INTO jobs(id,question,mode,subjects_json,period_start,period_end,cutoff_date,'
                     ' source_ids_json,status,source_limit,created_at) VALUES (?,?,?,?,?,?,?,\'[]\',\'waiting\',?,?)',
                     (job_id, args.question, 'research', json.dumps(['AAPL', 'MSFT']), '2023-01-01',
                      '2024-12-31', '2025-03-01', settings.max_sources, utcnow_iso()))
    print(json.dumps({'job_id': job_id, 'mode': 'research', 'initial_sources': 0,
                      'timeout_seconds': args.timeout}, ensure_ascii=False), flush=True)
    run_job(job_id, settings=settings)
    with db_conn(settings.db_path) as conn:
        job = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
        sources, _ = get_job_scope(conn, job_id)
        records = list_financial_records(conn, job_id)
        calculations = [dict(r) for r in conn.execute('SELECT * FROM calculations WHERE job_id=?', (job_id,))]
        acquisitions = [dict(r) for r in conn.execute('SELECT * FROM source_acquisitions WHERE job_id=?', (job_id,))]
        events = [dict(r) for r in conn.execute('SELECT * FROM events WHERE job_id=? ORDER BY id', (job_id,))]
    report = json.loads(job.get('report_json') or '{}')
    verification = json.loads(job.get('verification_json') or '{}')
    checks = {'job_succeeded': job['status'] == 'succeeded', 'two_sources_acquired': len(sources) >= 2,
              'two_entities_in_records': len({r['entity_id'] for r in records}) >= 2,
              'calculations_recorded': bool(calculations),
              'comparison_present': bool((report.get('comparison') or {}).get('rows')),
              'program_verification_passed': bool(verification.get('all_checks_passed')),
              'independent_review_completed': (report.get('semantic_review') or {}).get('status') == 'completed'}
    output = args.output.expanduser().resolve() / job_id
    output.mkdir(parents=True, exist_ok=False)
    if report:
        exported = build_export_json(job, report, verification, sources, calculations,
                                     financial_records=records, acquisitions=acquisitions)
        (output / 'report.json').write_text(json.dumps(exported, ensure_ascii=False, indent=2))
        (output / 'report.md').write_text(report_to_markdown(report, job, sources, verification,
                                                            calculations, financial_records=records))
    # 事件只含应用生成的脱敏结构；不导出兜底异常堆栈或原始 HTTP 错误体。
    safe_events = []
    for event in events:
        details = json.loads(event.get('detail_json') or '{}')
        if 'trace' in details:
            details = {'error_type': 'unexpected_error'}
        safe_events.append({k: event[k] for k in ('id','ts','phase','name','level','duration_ms')} | {'detail': details})
    (output / 'events.json').write_text(json.dumps(safe_events, ensure_ascii=False, indent=2))
    summary = {'job_id': job_id, 'status': job['status'], 'checks': checks,
               'limits': {'max_steps': settings.max_steps, 'total_timeout_seconds': settings.total_timeout},
               'passed': all(checks.values()), 'sources': len(sources), 'records': len(records),
               'calculations': len(calculations), 'model_calls': job['model_calls'],
               'prompt_tokens': job['prompt_tokens'], 'completion_tokens': job['completion_tokens'],
               'provider_requests': job['provider_requests'], 'verification': verification,
               'output': str(output)}
    (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
