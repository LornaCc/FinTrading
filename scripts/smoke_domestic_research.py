"""Real DeepSeek + public domestic research loop in an isolated database.

This deliberately disables SEC and search for this probe. It neither calls
Tushare nor supplies fictional evidence when a public provider is unavailable.
"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.runner import run_job
from app.config import get_settings
from app.db import db_conn, init_db, utcnow_iso


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default='data/domestic-validation/20261016/live-research')
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings = replace(get_settings(), data_dir=output, db_path=output / 'validation.db',
                       upload_dir=output / 'uploads', domestic_data_enabled=True,
                       domestic_data_timeout=30, provider_retries=0, search_api_key='',
                       sec_user_agent='', max_steps=12, total_timeout=240, call_timeout=45)
    settings.upload_dir.mkdir(exist_ok=True)
    init_db(settings.db_path)
    job_id = 'Jreal' + uuid.uuid4().hex[:10]
    question = ('研究贵州茅台（600519）2023与2024完整年度的营业收入和经营活动现金流净额。'
                '请读取国内财报数据，使用工具计算2024年营业收入同比变化率，'
                '保留真实证据ID、报告期、公告日和币种。只做数值比较；'
                '没有原文佐证就不解释增长原因，不给投资建议。')
    with db_conn(settings.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,question,mode,status,source_ids_json,subjects_json,"
                     "period_start,period_end,created_at) VALUES (?,?,'research','waiting','[]',?,?,?,?)",
                     (job_id, question, json.dumps(['贵州茅台（600519）'], ensure_ascii=False),
                      '2023-01-01', '2024-12-31', utcnow_iso()))
    run_job(job_id, settings=settings)
    with db_conn(settings.db_path) as conn:
        job = dict(conn.execute('SELECT id,status,error,model_name,model_calls,prompt_tokens,'
                                'completion_tokens,tool_steps,provider_requests,report_json,'
                                'verification_json FROM jobs WHERE id=?', (job_id,)).fetchone())
        events = [dict(row) for row in conn.execute(
            'SELECT phase,name,message,detail_json FROM events WHERE job_id=? ORDER BY id', (job_id,))]
        counts = {table: conn.execute(f'SELECT count(*) FROM {table} WHERE job_id=?', (job_id,)).fetchone()[0]
                  for table in ('financial_records', 'calculations', 'tool_result_payloads')}
    for name in ('report_json', 'verification_json'):
        raw = job.pop(name)
        if raw:
            if name == 'verification_json':
                verification = json.loads(raw)
                job['verification'] = {
                    'all_checks_passed': verification.get('all_checks_passed'),
                    'data_citations': verification.get('data_citations'),
                    'numeric_claims_unverified': (verification.get('numeric_claims') or {}).get('unverified'),
                    'semantic_status': (verification.get('semantic_review') or {}).get('status'),
                }
            (output / (name.replace('_json', '') + '.json')).write_text(
                json.dumps(json.loads(raw), ensure_ascii=False, indent=2), encoding='utf-8')
    (output / 'events.json').write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding='utf-8')
    job.update(kind='real_model_and_public_sdk_research_loop', evidence_counts=counts,
               tushare_calls=0, question=question, finished_at=utcnow_iso())
    (output / 'manifest.json').write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(job, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
