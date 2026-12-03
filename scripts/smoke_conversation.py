#!/usr/bin/env python3
"""通过运行中的本地服务验证真实模型、行情和多轮对话，不使用接口替身。"""
import argparse
import json
from pathlib import Path
import time
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import uuid

ROOT = Path(__file__).resolve().parent.parent
TERMINAL = {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--research', action='store_true', help='另行启动并等待真实A股财报研究')
    parser.add_argument('--research-only', action='store_true', help='仅重跑财报闭环及研究后的追问')
    parser.add_argument('--research-timeout', type=int, default=600)
    parser.add_argument('--output', type=Path, default=ROOT / 'data' / 'conversation-smoke')
    args = parser.parse_args()
    base = args.base_url.rstrip('/')
    parsed = urlparse(base)
    if parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', 'localhost'} or parsed.path or parsed.query:
        parser.error('仅允许本地HTTP服务地址')
    if not 30 <= args.research_timeout <= 900:
        parser.error('research-timeout需30–900秒')
    output = args.output.expanduser().resolve() / ('live-' + uuid.uuid4().hex[:10])
    output.mkdir(parents=True, exist_ok=False)

    def api(path, data=None):
        request = Request(base + path, data=json.dumps(data, ensure_ascii=False).encode() if data is not None else None,
                          headers={'Content-Type': 'application/json'})
        with urlopen(request, timeout=20) as response:
            return json.load(response)

    config = api('/api/config')
    if not config.get('model_configured'):
        print('模型未配置，未发起请求。')
        return 2
    turns = []

    def conversation():
        return api('/api/conversations', {})['conversation']['id']

    def ask(conversation_id, content):
        sent = api(f'/api/conversations/{conversation_id}/messages',
                   {'content': content, 'request_id': uuid.uuid4().hex})
        deadline = time.monotonic() + 155
        while time.monotonic() < deadline:
            detail = api(f'/api/conversations/{conversation_id}')
            message = next(item for item in detail['messages'] if item['id'] == sent['message_id'])
            if message['job'] and message['job']['status'] in TERMINAL:
                events = api(f"/api/jobs/{sent['job_id']}/events")
                (output / (sent['job_id'] + '-events.json')).write_text(json.dumps(events, ensure_ascii=False, indent=2))
                turns.append({'conversation_id': conversation_id, 'question': content, 'answer': message})
                (output / 'turns.json').write_text(json.dumps(turns, ensure_ascii=False, indent=2))
                print(json.dumps({'job_id': sent['job_id'], 'status': message['job']['status'],
                                  'quotes': len(message['payload'].get('quotes', [])),
                                  'research_jobs': len(message['payload'].get('research_jobs', [])),
                                  'reply_preview': message['content'][:260]}, ensure_ascii=False), flush=True)
                return message
            time.sleep(1)
        raise TimeoutError('本地对话任务未在155秒内结束')

    quotes, checks = [], {}
    if not args.research_only:
        market_id = conversation()
        market = ask(market_id, '查一下贵州茅台股票、沪深300指数和华泰柏瑞沪深300ETF（510300）的最新行情，说明数据时间。')
        fund = ask(market_id, '再查一下场外基金华夏成长混合（000001）的最新已披露净值。')
        followup = ask(market_id, '它和刚才的ETF有什么区别？')
        risk_id = conversation()
        ask(risk_id, '我想买基金，希望稳一点。')
        risk_followup = ask(risk_id, '半年，可能要用这笔钱。')
        quotes = market['payload'].get('quotes', []) + fund['payload'].get('quotes', [])
        checks = {
            'four_asset_types': {'stock', 'index', 'etf', 'fund'} <= {q.get('asset_type') for q in quotes},
            'prices_have_sources_and_times': all(q.get('source_url') and q.get('as_of') for q in quotes) and bool(quotes),
            'fund_is_disclosed_nav': bool(fund['payload'].get('quotes')) and all(
                q.get('kind') == 'disclosed_nav' and q.get('nav_date') for q in fund['payload'].get('quotes', [])),
            'followups_saved': bool(followup['content'].strip()) and bool(risk_followup['content'].strip()),
        }
    research_summary = None
    if args.research or args.research_only:
        research_id = conversation()
        research = ask(research_id, '帮我研究贵州茅台2025年报摘要，收入和归母净利润比2024年变了吗？从官方摘要原文里的信息解释一下并引用出处；摘要没有写清楚的原因就说缺失，仅研究摘要，不扩展到全文。')
        children = research['payload'].get('research_jobs', [])
        checks['research_created_from_chat'] = bool(children)
        if children:
            job_id = children[0]['job_id']
            deadline = time.monotonic() + args.research_timeout
            detail = api(f'/api/jobs/{job_id}')
            while detail['job']['status'] not in TERMINAL and time.monotonic() < deadline:
                time.sleep(2)
                detail = api(f'/api/jobs/{job_id}')
            (output / (job_id + '-research.json')).write_text(json.dumps(detail, ensure_ascii=False, indent=2))
            (output / (job_id + '-events.json')).write_text(json.dumps(api(f'/api/jobs/{job_id}/events'), ensure_ascii=False, indent=2))
            research_summary = {'job_id': job_id, 'status': detail['job']['status'],
                                'verification': detail.get('verification'), 'sources': len(detail.get('sources', []))}
            checks['research_succeeded'] = detail['job']['status'] == 'succeeded'
            checks['research_acquired_original'] = bool(detail.get('sources'))
            checks['research_program_checks_passed'] = bool((detail.get('verification') or {}).get('all_checks_passed'))
            checks['research_independent_review_completed'] = (
                (detail.get('report') or {}).get('semantic_review') or {}).get('status') == 'completed'
            print(json.dumps(research_summary, ensure_ascii=False), flush=True)
            if detail['job']['status'] == 'succeeded':
                with urlopen(base + f'/api/jobs/{job_id}/report.md', timeout=20) as response:
                    (output / (job_id + '-report.md')).write_bytes(response.read())
                follow = ask(research_id, '研究完成了吗？请告诉我具体对比数字和经营原因，用普通人能理解的话解释，保留证据不足的地方。')
                read_events = api(f"/api/jobs/{follow['job_id']}/events")['events']
                checks['research_followup_read_real_report'] = any(
                    event['phase'] == 'tool' and event['name'] == 'get_financial_research_result'
                    and json.loads(event.get('detail_json') or '{}').get('result', {}).get('completed') is True
                    for event in read_events)
    checks['all_turns_succeeded'] = all(item['answer']['job']['status'] == 'succeeded' for item in turns)
    checks['chat_tool_budgets_respected'] = all(item['answer']['job']['tool_steps'] <= 8 for item in turns)
    summary = {'checks': checks, 'passed': all(checks.values()), 'turns': len(turns),
               'quotes': quotes, 'research': research_summary, 'output': str(output),
               'note': '实际价格仅对应返回时点；对投资回复仍需人工检查条件、风险和不确定性。'}
    (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
