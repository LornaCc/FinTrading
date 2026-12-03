#!/usr/bin/env python3
"""Bounded real-model conversation check against the running local API.

Creates a new conversation, uses actual public tools, saves replies and traces.
This verifies continuity and scope handling, not market accuracy or suitability.
"""
import argparse
import json
from pathlib import Path
import time
import urllib.request
import uuid

QUESTIONS = ['创新药今天整体表现怎么样', 'A股', '机器人ETF今天怎么样', '茅台呢']


def request(path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request('http://127.0.0.1:8000' + path, data=body,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    directory = args.output.expanduser().resolve()
    if directory.exists() and any(directory.iterdir()):
        parser.error('请使用空的结果目录')
    directory.mkdir(parents=True, exist_ok=True)
    cid = request('/api/conversations', {})['conversation']['id']
    rows, passed = [], True
    for index, question in enumerate(QUESTIONS):
        turn = request(f'/api/conversations/{cid}/messages',
                       {'content': question, 'request_id': 'session-smoke-' + uuid.uuid4().hex})
        jid = turn['job_id']
        print(json.dumps({'question': question, 'job_id': jid, 'conversation_id': cid}, ensure_ascii=False), flush=True)
        until = time.monotonic() + 135
        while True:
            job = request('/api/jobs/' + jid)['job']
            if job['status'] not in {'waiting', 'running'}:
                break
            if time.monotonic() >= until:
                raise RuntimeError('对话验收等待超过有界时限')
            time.sleep(0.6)
        conversation = request('/api/conversations/' + cid)
        message = next(item for item in conversation['messages'] if item['role'] == 'assistant' and item.get('job_id') == jid)
        payload = message['payload']
        plan = payload.get('orchestration') or {}
        checks = {'succeeded': job['status'] == 'succeeded', 'real_quotes': bool(payload.get('quotes')),
                  'no_investor_profile_gate': (payload.get('investment_advice') or {}).get('status') != 'restricted',
                  'no_code_demand': not any(fragment in message['content'] for fragment in ('请给我代码', '请提供代码', '需要先确认是哪一只')),
                  'correct_topic': ('贵州茅台' == plan.get('topic') if index == 3 else
                                    ('机器人' if index == 2 else '创新药') in str(plan.get('topic'))),
                  'slot_resolved': plan.get('resolved_followup') is True if index == 1 else True}
        if index < 3:
            checks['sector_result'] = bool(payload.get('sector_overviews'))
        record = {'question': question, 'job_id': jid, 'checks': checks, 'passed': all(checks.values()),
                  'reply': message['content'], 'payload': payload, 'status': job['status'],
                  'usage': {key: job.get(key) for key in ('model_calls', 'tool_steps', 'provider_requests',
                      'prompt_tokens', 'completion_tokens', 'estimated_cost', 'cost_note')}}
        rows.append(record); passed &= record['passed']
        (directory/'turns.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        (directory/f'{jid}-events.json').write_text(json.dumps(request(f'/api/jobs/{jid}/events'), ensure_ascii=False, indent=2))
        print(json.dumps({'question': question, 'checks': checks, 'status': job['status']}, ensure_ascii=False), flush=True)
        if job['status'] != 'succeeded':
            break
    summary = {'passed': bool(passed and len(rows) == len(QUESTIONS)), 'real_model': True,
               'data': 'actual public provider snapshots', 'conversation_id': cid, 'turn_count': len(rows),
               'memory': request(f'/api/conversations/{cid}/memory')['memory'],
               'scope': '接续短回答、主题行情、标的切换、避免画像误拦；不代表市场数据准确率或投资质量'}
    (directory/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps({'passed': summary['passed'], 'conversation_id': cid, 'turn_count': len(rows)}, ensure_ascii=False))
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
