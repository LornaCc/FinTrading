"""会话与消息存储。每轮对话对应一个现有Harness任务，持久保存状态与费用。"""
import json
import uuid

from fastapi import HTTPException

from .db import add_event, db_conn, utcnow_iso
from .research_store import seed_job_sources
from .investor_profile import get_profile, observe_user_message
from .conversation_memory import read_memory, observe_user_message as observe_session_message
from .verification_view import present_verification


def _conversation(row):
    result = dict(row)
    result['source_ids'] = json.loads(result.pop('source_ids_json'))
    return result


def _research_result(task):
    if task['status'] != 'succeeded' or not task['report_json']:
        return {}
    try:
        report = json.loads(task['report_json'])
        verification = present_verification(json.loads(task['verification_json'] or '{}'))
        if not isinstance(report, dict) or not isinstance(verification, dict):
            return {}
        review = verification.get('semantic_review') or report.get('semantic_review') or {}
        if not isinstance(review, dict):
            review = {}
        checks = review.get('checks') or []
        return {'summary': str(report.get('summary') or '')[:1600],
                'verification': {'all_checks_passed': verification.get('all_checks_passed'),
                    **{key: verification[key] for key in ('verification_version', 'verification_status', 'original_all_checks_passed', 'legacy_note') if key in verification},
                    'semantic_review': {'status': review.get('status', 'not_run'),
                        'insufficient': sum(isinstance(check, dict) and check.get('status') == 'insufficient' for check in checks),
                        'contradicts': sum(isinstance(check, dict) and check.get('status') == 'contradicts' for check in checks),
                        'unreviewed': len(review.get('missing_indices') or [])}},
                'missing': [str(note)[:300] for note in (report.get('missing') or [])[:3]],
                'limitations': [str(note)[:300] for note in (report.get('limitations') or [])[:3]]}
    except (ValueError, TypeError):
        return {}


def create_conversation(settings):
    now = utcnow_iso()
    conversation_id = 'V' + uuid.uuid4().hex[:16]
    with db_conn(settings.db_path) as conn:
        conn.execute('INSERT INTO conversations(id,title,created_at,updated_at) VALUES (?,?,?,?)',
                     (conversation_id, '新对话', now, now))
        row = conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        profile = get_profile(conn, conversation_id)
        memory = read_memory(conn, conversation_id)
    return {'conversation': _conversation(row), 'messages': [], 'investor_profile': profile,
            'conversation_memory': memory}


def list_conversations(settings):
    with db_conn(settings.db_path) as conn:
        rows = conn.execute('SELECT * FROM conversations ORDER BY updated_at DESC,id DESC LIMIT 100').fetchall()
        return {'conversations': [_conversation(row) for row in rows]}


def get_primary_conversation(settings, preferred_conversation_id=None):
    """Return the workspace's persistent owner without merging historical sessions.

    The first caller may adopt its currently open conversation. Other callers,
    tabs and restarts then share that saved owner even when they pass an old ID.
    Selection and creation happen in one write transaction so concurrent first
    loads cannot create different primary conversations.
    """
    initialized = False
    with db_conn(settings.db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        owner = conn.execute("SELECT conversation_id FROM workspace_state WHERE key='primary'").fetchone()
        if owner is not None:
            conversation_id = owner['conversation_id']
        else:
            selected = None
            if isinstance(preferred_conversation_id, str) and preferred_conversation_id:
                selected = conn.execute('SELECT id FROM conversations WHERE id=?',
                                        (preferred_conversation_id,)).fetchone()
            if selected is None:
                selected = conn.execute(
                    'SELECT c.id FROM conversations c WHERE EXISTS '
                    '(SELECT 1 FROM conversation_messages m WHERE m.conversation_id=c.id) '
                    'ORDER BY c.updated_at DESC,c.id DESC LIMIT 1').fetchone()
            if selected is not None:
                conversation_id = selected['id']
            else:
                conversation_id = 'V' + uuid.uuid4().hex[:16]
                now = utcnow_iso()
                conn.execute('INSERT INTO conversations(id,title,created_at,updated_at) VALUES (?,?,?,?)',
                             (conversation_id, '金融主对话', now, now))
            conn.execute("INSERT INTO workspace_state(key,conversation_id,created_at) VALUES ('primary',?,?)",
                         (conversation_id, utcnow_iso()))
            initialized = True
    result = get_conversation(settings, conversation_id)
    result['workspace'] = {'mode': 'single_primary', 'conversation_id': conversation_id,
                           'initialized': initialized}
    return result


def get_conversation(settings, conversation_id):
    with db_conn(settings.db_path) as conn:
        row = conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if row is None:
            raise HTTPException(404, '对话不存在')
        # 返回有序、有限的持久历史；前端不需要模型原始上下文或密钥。
        messages = conn.execute('SELECT * FROM (SELECT * FROM conversation_messages WHERE conversation_id=?'
                                ' ORDER BY id DESC LIMIT 200) ORDER BY id', (conversation_id,)).fetchall()
        result = []
        for message in messages:
            item = dict(message)
            item['payload'] = json.loads(item.pop('payload_json'))
            item['job'] = None
            if item['job_id']:
                job = conn.execute('SELECT id,status,error,tool_steps,provider_requests,search_credits,model_calls,'
                    'prompt_tokens,completion_tokens,estimated_cost,cost_currency,cost_note,started_at,finished_at'
                    ' FROM jobs WHERE id=?', (item['job_id'],)).fetchone()
                item['job'] = dict(job) if job else None
                if item['role'] == 'assistant' and not item['content'] and job and job['status'] in {
                        'failed', 'cancelled', 'timed_out', 'interrupted'}:
                    item['content'] = {'cancelled': '这次回答已取消。', 'timed_out': '这次回答超时，请重试。',
                        'interrupted': '服务重启中断了这次回答，请重新发送。', 'failed': '这次回答未完成，请重试。'}[job['status']]
            # 研究状态来自当前任务，刷新时不把最初waiting快照当成最终状态。
            for research in item['payload'].get('research_jobs', []):
                if not isinstance(research, dict) or not isinstance(research.get('job_id'), str):
                    continue
                task = conn.execute('SELECT id,status,error,tool_steps,report_json,verification_json FROM jobs WHERE id=?', (research['job_id'],)).fetchone()
                if task:
                    research.update({key: task[key] for key in ('id', 'status', 'error', 'tool_steps')})
                    research.update(_research_result(task))
            result.append(item)
        return {'conversation': _conversation(row), 'messages': result, 'investor_profile': get_profile(conn, conversation_id),
                'conversation_memory': read_memory(conn, conversation_id)}


def create_turn(settings, conversation_id, request):
    with db_conn(settings.db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        conversation = conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if conversation is None:
            raise HTTPException(404, '对话不存在')
        if request.request_id:
            previous = conn.execute("SELECT * FROM conversation_messages WHERE conversation_id=?"
                                    " AND role='user' AND client_request_id=?", (conversation_id, request.request_id)).fetchone()
            if previous:
                if previous['content'] != request.content:
                    raise HTTPException(409, '同一发送标识不能用于不同消息')
                job = conn.execute('SELECT status,source_ids_json FROM jobs WHERE id=?', (previous['job_id'],)).fetchone()
                if request.source_ids is not None and set(request.source_ids) != set(json.loads(job['source_ids_json'])):
                    raise HTTPException(409, '同一发送标识不能用于不同材料')
                assistant = conn.execute("SELECT id FROM conversation_messages WHERE job_id=? AND role='assistant'",
                                         (previous['job_id'],)).fetchone()
                return {'conversation_id': conversation_id, 'message_id': assistant['id'],
                        'user_message_id': previous['id'], 'job_id': previous['job_id'],
                        'status': job['status'], 'deduplicated': True}
        busy = conn.execute("SELECT 1 FROM conversation_messages m JOIN jobs j ON j.id=m.job_id"
                            " WHERE m.conversation_id=? AND m.role='assistant'"
                            " AND j.status IN ('waiting','running') LIMIT 1", (conversation_id,)).fetchone()
        if busy:
            raise HTTPException(409, '当前回答仍在进行，请等待或取消后再发送')
        source_ids = (request.source_ids if request.source_ids is not None
                      else json.loads(conversation['source_ids_json']))
        if len(source_ids) > settings.max_sources:
            raise HTTPException(422, '所选材料超过任务来源上限')
        for source_id in source_ids:
            source = conn.execute('SELECT status FROM sources WHERE id=?', (source_id,)).fetchone()
            if source is None or source['status'] != 'ready':
                raise HTTPException(422, '所选材料不存在或尚不可读')
        job_id = 'Jchat' + uuid.uuid4().hex[:14]
        now = utcnow_iso()
        conn.execute("INSERT INTO jobs(id,question,source_ids_json,status,created_at,mode,source_limit)"
                     " VALUES (?,?,?,'waiting',?,'chat',?)", (job_id, request.content,
                     json.dumps(source_ids), now, settings.max_sources))
        seed_job_sources(conn, job_id, source_ids)
        user_id = conn.execute('INSERT INTO conversation_messages(conversation_id,role,content,job_id,created_at,client_request_id)'
                                " VALUES (?,'user',?,?,?,?)", (conversation_id, request.content, job_id, now, request.request_id)).lastrowid
        observe_user_message(conn, conversation_id, user_id, request.content)
        observe_session_message(conn, conversation_id, user_id, request.content)
        assistant_id = conn.execute('INSERT INTO conversation_messages(conversation_id,role,job_id,created_at)'
                                     " VALUES (?,'assistant',?,?)", (conversation_id, job_id, now)).lastrowid
        first = conn.execute("SELECT count(*) FROM conversation_messages WHERE conversation_id=? AND role='user'",
                             (conversation_id,)).fetchone()[0] == 1
        conn.execute('UPDATE conversations SET title=?,source_ids_json=?,updated_at=? WHERE id=?',
                     (request.content[:40] if first else conversation['title'], json.dumps(source_ids), now, conversation_id))
        add_event(conn, job_id, 'job', 'created', '对话消息已接收',
                  detail={'conversation_id': conversation_id, 'message_id': assistant_id})
        return {'conversation_id': conversation_id, 'message_id': assistant_id,
                'user_message_id': user_id, 'job_id': job_id, 'status': 'waiting'}
