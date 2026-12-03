"""Lossless tool storage with bounded model views; no model-written fact summaries.

Limits use characters, not a claim of exact tokenizer accounting. Payloads stay
scoped to their running job. Old views may be shortened, never the stored data.
"""
import hashlib
import json
import time

from ..db import add_event, db_conn, utcnow_iso

RESULT_CHARS = 20000
INPUT_CHARS = 120000
READ_CHARS = 12000


class ContextError(Exception):
    pass


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def store_result(ctx, name, payload):
    raw = encoded(payload)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    result_id = 'TR' + hashlib.sha256((ctx.job_id + ':' + digest).encode()).hexdigest()[:30]
    with db_conn(ctx.db_path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT status,cancel_requested FROM jobs WHERE id=?', (ctx.job_id,)).fetchone()
        if row is None or row['status'] != 'running' or row['cancel_requested']:
            raise ContextError('任务已结束或取消，不保存迟到工具结果')
        context_deadline = getattr(ctx, 'context_deadline', None)
        if context_deadline is None:
            context_deadline = ctx.deadline
        if context_deadline is not None and time.monotonic() >= context_deadline:
            raise ContextError('任务超时，不保存迟到工具结果')
        conn.execute('INSERT OR IGNORE INTO tool_result_payloads VALUES (?,?,?,?,?,?)',
                     (result_id, ctx.job_id, name, raw, digest, utcnow_iso()))
    return {'result_id': result_id, 'sha256': digest, 'characters': len(raw)}


def _preview(payload, budget):
    """Keep complete records/cells when they fit, never silently alter numbers."""
    if len(encoded(payload)) <= budget:
        return payload
    if isinstance(payload, list):
        result = []
        for value in payload:
            if len(encoded([*result, value])) > budget:
                break
            result.append(value)
        return result
    if isinstance(payload, dict):
        result = {}
        priority = ['ok', 'error', 'provider', 'dataset', 'code', 'sector',
                    'text', 'records', 'quotes', 'results', 'chunks', 'metadata']
        keys = list(dict.fromkeys([*priority, *payload]))
        for key in keys:
            if key not in payload:
                continue
            room = budget - len(encoded(result)) - len(key) - 8
            if room < 20:
                break
            value = payload[key]
            if len(encoded(value)) > room:
                # A bounded list is useful, a partially changed evidence record is not.
                if isinstance(value, list):
                    value = _preview(value, room)
                else:
                    continue
            result[key] = value
        return result
    return None


def model_result(ctx, name, payload, max_chars=RESULT_CHARS):
    from .presentation import evidence_preview
    evidence = name == 'read_source' and isinstance(payload, dict) and isinstance(payload.get('chunks'), list)
    bulky_metadata = evidence and any(isinstance(chunk, dict) and
        len(encoded(chunk.get('metadata', {}))) > 1000 for chunk in payload['chunks'])
    anchor_first = (evidence and payload.get('anchor_chunk_id') is not None and payload['chunks']
                    and isinstance(payload['chunks'][0], dict)
                    and payload['chunks'][0].get('chunk_id') != payload['anchor_chunk_id'])
    if len(encoded(payload)) <= max_chars and not bulky_metadata and not anchor_first:
        return payload
    handle = store_result(ctx, name, payload)
    return {'ok': payload.get('ok', True) if isinstance(payload, dict) else True,
            'preview': (evidence_preview(payload, max_chars - 1500) if evidence else
                        _preview(payload, max_chars - 1500)), 'stored_result': handle,
            'context_truncated': True,
            'note': '完整工具结果已保存，预览不代表全量。用read_tool_result按result_id和JSON Pointer路径分页读取。'
                    'path相对完整原始payload：例如读取原始records字段用/records，不能用/preview/records；'
                    'preview只是展示包装，不属于原始路径；片段original_path才是原始位置，预览顺序可按目标优先。'
                    '不确定字段时先用空path查看原始字段。'
                    '数字仍引用真实data_id/fact_id/calc_id。'}


def read_result(ctx, args):
    result_id = args.get('result_id')
    path, offset, limit = args.get('path', ''), args.get('offset', 0), args.get('limit', 10)
    if (set(args) - {'result_id', 'path', 'offset', 'limit'} or not isinstance(result_id, str)
            or not result_id.startswith('TR') or len(result_id) != 32
            or not isinstance(path, str) or len(path) > 300 or (path and not path.startswith('/'))
            or type(offset) is not int or not 0 <= offset <= 10000000
            or type(limit) is not int or not 1 <= limit <= 20):
        raise ContextError('read_tool_result参数无效；路径使用JSON Pointer，limit为1-20')
    with db_conn(ctx.db_path) as conn:
        row = conn.execute('SELECT * FROM tool_result_payloads WHERE result_id=? AND job_id=?',
                           (result_id, ctx.job_id)).fetchone()
    if row is None:
        raise ContextError('结果不存在或不属于当前任务')
    if hashlib.sha256(row['payload_json'].encode()).hexdigest() != row['sha256']:
        raise ContextError('工具结果校验失败')
    original = json.loads(row['payload_json'])
    value = original
    try:
        for key in path.split('/')[1:] if path else []:
            key = key.replace('~1', '/').replace('~0', '~')
            if isinstance(value, list):
                if not key.isdigit():
                    raise KeyError(key)
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise KeyError(key)
    except (KeyError, IndexError, ValueError):
        raise ContextError('JSON Pointer未找到内容；path相对完整原始payload，例如原始records字段用/records，'
                           '不能用/preview/records（preview只是展示包装）。可先用空path查看原始字段。') from None
    from .presentation import bounded_chunk_view, evidence_preview, is_chunk, source_location
    location = source_location(original, path) if row['tool_name'] == 'read_source' else None
    total, next_offset = None, None
    projected = False
    if isinstance(value, list):
        total = len(value)
        page = value[offset:offset + limit]
        if row['tool_name'] == 'read_source' and path == '/chunks':
            # Fit bodies for the whole selected page before repeated table
            # metadata, while retaining original offsets and JSON Pointers.
            preview = evidence_preview({'source_id': original.get('source_id'), 'chunks': page},
                                       READ_CHARS - 1000, target_first=False, chunk_offset=offset)
            bounded = preview['chunks']
            projected = True
        else:
            bounded = _preview(page, READ_CHARS - 1000)
        if page and not bounded:
            return {'ok': True, 'result_id': result_id, 'path': path, 'value': [], 'total': total,
                    'offset': offset, 'needs_narrower_path': True,
                    'note': '单条内容超过预算，请在path中指定记录下标和具体字段；没有将空页当作完整结果。'}
        value = bounded
        next_offset = offset + len(value) if offset + len(value) < total else None
    elif isinstance(value, str):
        total = len(value)
        value = value[offset:offset + READ_CHARS]
        next_offset = offset + len(value) if offset + len(value) < total else None
    elif isinstance(value, dict) and (len(encoded(value)) > READ_CHARS or
            (row['tool_name'] == 'read_source' and is_chunk(value) and
             len(encoded(value.get('metadata', {}))) > 1000)):
        if row['tool_name'] == 'read_source' and is_chunk(value):
            value = bounded_chunk_view(value, path, READ_CHARS - 1000,
                                       original.get('source_id'))
            projected = True
        elif row['tool_name'] == 'read_source' and isinstance(value.get('chunks'), list):
            value = evidence_preview(value, READ_CHARS - 1000, path=path)
            projected = True
        else:
            return {'ok': True, 'result_id': result_id, 'path': path, 'keys': list(value)[:80],
                    'needs_narrower_path': True, 'note': '请选择更具体的字段路径，未返回完整对象。'}
    result = {'ok': True, 'result_id': result_id, 'path': path, 'value': value,
            'total': total, 'offset': offset, 'next_offset': next_offset,
            'source_tool': row['tool_name'], 'sha256': row['sha256']}
    if location:
        result['source_location'] = location
    if projected:
        result.update(context_truncated=True,
            note='value为正文优先展示，完整原始对象及元数据仍可按original_path读取；展示字段不属于原始JSON Pointer路径。')
    return result


def compact_tools(ctx, messages, max_chars=INPUT_CHARS):
    """Shorten oldest tool messages, keeping tool-call pairs and all user intent."""
    before = len(encoded(messages))
    if before <= max_chars:
        return
    changed = 0
    for message in messages:
        if message.get('role') != 'tool' or not isinstance(message.get('content'), str):
            continue
        content = message['content']
        if len(content) < 2000:
            continue
        try:
            payload = json.loads(content)
        except ValueError:
            payload = {'text': content}
        if isinstance(payload, dict) and payload.get('stored_result') and not payload.get('preview'):
            continue
        if isinstance(payload, dict) and payload.get('stored_result'):
            handle = payload['stored_result']
        else:
            handle = store_result(ctx, message.get('name') or 'tool', payload)
        shortened = {'ok': payload.get('ok', True) if isinstance(payload, dict) else True,
                     'stored_result': handle, 'context_truncated': True,
                     'note': '旧工具结果已移出当前窗口；用read_tool_result读取，不猜测丢失字段。'}
        if isinstance(payload, dict):
            preview = payload.get('preview') if isinstance(payload.get('preview'), dict) else {}
            error = payload.get('error', preview.get('error'))
            if error is not None:
                if len(encoded(error)) <= 1000:
                    shortened['error'] = error
                elif isinstance(error, dict):
                    shortened['error'] = {key: str(error[key])[:500] for key in ('code', 'message') if key in error}
                    shortened['error_truncated'] = True
                else:
                    shortened['error'] = str(error)[:500]
                    shortened['error_truncated'] = True
        message['content'] = encoded(shortened)
        changed += 1
        if len(encoded(messages)) <= max_chars:
            break
    after = len(encoded(messages))
    if changed:
        with db_conn(ctx.db_path) as conn:
            add_event(conn, ctx.job_id, 'context', 'tool_context_compacted',
                      '已保存完整工具结果并缩短旧结果视图',
                      detail={'before_chars': before, 'after_chars': after,
                              'limit_chars': max_chars, 'shortened_results': changed})
    if after > max_chars:
        raise ContextError('模型输入超过字符预算；用户问题和结构化条件保留，停止扩张本轮上下文')
