#!/usr/bin/env python3
"""Run one real-model P0 protocol check using explicitly fictional material and an isolated DB.

No web-search tools are available in this materials-only job. This checks tool /
fact / claim integration, not real financial data coverage or investment quality.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent.report import build_export_json, report_to_markdown
from app.agent.runner import run_job
from app.db import db_conn, init_db, utcnow_iso
from app.financial_facts import get_financial_fact
from app.ingestion.ingest import ingest_upload
from scripts.smoke_deepseek import load_isolated_settings, validate_config, _safe_events

FIXTURE = '''【工程验收示例·完全虚构，不能用于投资决策】

示例公司2024年营业收入100人民币元。

示例公司2023年营业收入80人民币元。

本材料没有披露经营变化原因。这份材料仅用于软件协议验收。
'''
QUESTION = ('仅使用所选的虚构验收材料，比较示例公司2024年与2023年营业收入，'
            '并计算两年收入差额。两年数字分别登记FinancialFact，计算用fact_id读取，'
            '摘要、发现和比较表共享claims/claim_id关联。原文单位为人民币元，使用元和CNY；'
            '不换算万元/亿元。披露原因缺失，不联网，不给投资建议，标明材料为虚构工程验收。'
            '请给简洁报告：三条单值claim和三条对应发现，比较表只有一行营业收入及三个数值列；'
            '摘要用summary_claim_ids绑定这三条claim。其他说明合并成少量必要条目，避免重复数字。')


def assess_protocol(job, report, verification, facts, calculations):
    """Require all displayed financial numbers to be supported; retain full coverage separately.

    Titles, scope text and schema claim definitions also enter the bounded review, but
    completion and support of those items must never be represented as a product accuracy score.
    """
    semantic = report.get('semantic_review') or {}
    review_checks = semantic.get('checks') or []
    total = semantic.get('total_visible_claims')
    indices = [check.get('finding_index') for check in review_checks]
    explicit_coverage = (type(total) is int and 0 < total <= 10000
        and all(type(index) is int and 1 <= index <= total for index in indices)
        and len(set(indices)) == len(indices)
        and semantic.get('missing_indices', []) == [index for index in range(1, total + 1) if index not in indices]
        and ((semantic.get('status') == 'completed' and len(indices) == total)
             or (semantic.get('status') == 'partial' and 0 < len(indices) < total)))
    required = {check['where'] for check in (verification.get('numeric_claims') or {}).get('checks', [])
                if check.get('numeric_tokens', 0) > 0 and not check['where'].startswith('claims[')}
    reviewed = {check.get('where'): check.get('status') for check in review_checks}
    checks = {'succeeded': job['status'] == 'succeeded',
              'verified_two_original_facts': sum(fact['status'] == 'verified' for fact in facts) >= 2,
              'calculation_read_fact_ids': any(json.loads(row.get('input_evidence_json') or '{}') and all(
                  origin.get('fact_id') for origin in json.loads(row['input_evidence_json']).values()) for row in calculations),
              'shared_claims': bool(report.get('claims')) and bool(report.get('summary_claim_ids')),
              'numeric_chain_passed': verification.get('verification_version') == 'numeric-chain-v2'
                  and verification.get('all_checks_passed') is True,
              'bounded_review_ran_with_explicit_coverage': semantic.get('review_scope') == 'all_visible_claims'
                  and explicit_coverage,
              'every_displayed_numeric_claim_supported': bool(required)
                  and all(reviewed.get(where) == 'supports' for where in required)}
    return {'checks': checks, 'passed': all(checks.values()),
            'required_numeric_review_positions': sorted(required),
            'semantic_review': {key: semantic.get(key) for key in
                                ('status', 'review_scope', 'total_visible_claims', 'missing_indices')},
            'semantic_status_counts': {status: sum(check.get('status') == status for check in review_checks)
                                       for status in ('supports', 'contradicts', 'insufficient')},
            'quality_scope': '验收含金融数字的摘要、发现和表格展示是否全部有模型证据支持；其他复核项及未覆盖项原样保留，不代表全文结论通过或产品准确率。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    output = args.output.expanduser().resolve()
    if output.exists() and any(output.iterdir()):
        parser.error('请使用空结果目录，以免混入之前的验收结果')
    output.mkdir(parents=True, exist_ok=True)
    options = argparse.Namespace(max_steps=20, timeout=180, call_timeout=45, retries=1)
    with tempfile.TemporaryDirectory(prefix='research-agent-p0-') as directory:
        settings = load_isolated_settings(Path(directory), options)
        validate_config(settings)
        init_db(settings.db_path)
        source = ingest_upload(settings.db_path, 'P0_fictional_fixture.txt', FIXTURE.encode(), max_bytes=10000)
        job_id = 'Jp0' + uuid.uuid4().hex[:12]
        with db_conn(settings.db_path) as conn:
            conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,status,created_at)"
                         " VALUES (?,?,'materials',?,'waiting',?)",
                         (job_id, QUESTION, json.dumps([source['source_id']]), utcnow_iso()))
        print(json.dumps({'job_id': job_id, 'real_model': True, 'financial_material': 'fictional',
                          'max_steps': 20, 'total_timeout_seconds': 180}, ensure_ascii=False), flush=True)
        run_job(job_id, settings=settings)
        with db_conn(settings.db_path) as conn:
            job = dict(conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            sources = [dict(row) for row in conn.execute('SELECT * FROM sources')]
            calculations = [dict(row) for row in conn.execute('SELECT * FROM calculations WHERE job_id=?', (job_id,))]
            facts = [get_financial_fact(conn, job_id, row['id']) for row in conn.execute(
                'SELECT id FROM financial_facts WHERE job_id=?', (job_id,))]
            events = _safe_events([dict(row) for row in conn.execute('SELECT * FROM events WHERE job_id=?', (job_id,))])
        report = json.loads(job['report_json'] or '{}')
        verification = json.loads(job['verification_json'] or '{}')
        summary = {'job_id': job_id, 'real_model': True, 'financial_material': 'fictional',
                   **assess_protocol(job, report, verification, facts, calculations),
                   'model_calls': job['model_calls'], 'tool_steps': job['tool_steps'],
                   'model_name': job['model_name'],
                   'prompt_tokens': job['prompt_tokens'], 'completion_tokens': job['completion_tokens'],
                   'cost_note': job['cost_note'], 'error': job['error']}
        (output/'fixture.txt').write_text(FIXTURE)
        (output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        (output/'events.json').write_text(json.dumps(events, ensure_ascii=False, indent=2))
        if report:
            exported = build_export_json(job, report, verification, sources, calculations, financial_facts=facts)
            (output/'report.json').write_text(json.dumps(exported, ensure_ascii=False, indent=2))
            (output/'report.md').write_text(report_to_markdown(report, job, sources, verification, calculations,
                                                             financial_facts=facts))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
