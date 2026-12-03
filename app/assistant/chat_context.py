"""Select complete prior turns and retain references to earlier topic history."""
from dataclasses import dataclass
import json
import re

from ..conversation_memory import MARKET_MOVE_QUESTION, known_instrument_name, read_memory
from .history_quality import project_assistant_history


GENERAL = 'general'
QUOTE = 'quote'
QUOTE_REASON = 'quote_reason'
QUOTE_TOOLS = {'search_instruments', 'get_quote'}
NEWS_TOOLS = {'search_news', 'search_web'}
REASON_TOOLS = QUOTE_TOOLS | NEWS_TOOLS | {
    'acquire_source', 'search_documents', 'read_source', 'read_tool_result', 'recall_conversation',
}

_MAX_HISTORY_MESSAGES = 20
_MAX_HISTORY_CHARS = 24000
_SCAN_TURNS = 32
_TOPIC_TURNS = 4
_PREFIX = r'(?:(?:请|帮我|麻烦)\s*)?(?:查(?:询|一下)?|看看|看一下)?\s*'
_SUBJECT = (r'(?P<subject>[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff .·_-]{0,29}?'
            r'(?:\s*[（(][A-Za-z0-9._-]{1,16}[）)])?)\s*的?\s*')
_TIME = r'(?:今天|今日|现在|当前|最新)'
_PRICE = r'(?:股价|现价|最新价|报价|净值|涨跌幅)'
_QUOTE_REQUEST = re.compile(
    rf'{_PREFIX}{_SUBJECT}(?P<ask>{_TIME}(?:的)?(?:表现)?(?:怎么样|如何|怎样|呢)|'
    rf'(?:{_TIME})?(?:的)?{_PRICE}(?:是多少|多少|怎么样|如何)?)')
_REASON_REQUEST = re.compile(rf'{_PREFIX}{_SUBJECT}(?:今天|今日|现在)?{MARKET_MOVE_QUESTION}')
_SYMBOL = re.compile(r'(?:[A-Z][A-Z0-9]{0,5}(?:\.[A-Z]{1,6}){0,2}|\d{6}(?:\.(?:SH|SZ|BJ|OF))?)')
_DEPENDENT = re.compile(
    r'我|这只|那只|另一只|这个|那个|刚才|上次|之前|前面|你说|前一轮|这笔|持仓|账户|'
    r'别查|别看|不查|不看|不是|无需|不用|不要|如果|假设|例如|怎么|如何|'
    r'补仓|加仓|卖出|买入|成本|风险|比较|对比|行业|板块|主题|报告|财报|新闻|公告|港股|'
    r'和|与|及|昨天|昨日|前天|明天|未来|过去|历史|上周|上月|本周|盘前|盘后|'
    r'(?<!\d)\d{4}(?:年|[-.]\d{1,2}(?!\d))')
_MARKET_LABELS = {'A股', '美股', '基金', '股票', '股市', '大盘', '全球', '黄金', 'ETF',
                  '今天', '今日', '现在', '当前', '最新'}
_HISTORICAL = re.compile(r'刚才说|上次|之前|历史回复|原话|措辞|回顾|对比|比较|(?:[A-Za-z0-9])?报告')
_CONTINUING_INSTRUCTION = re.compile(
    r'(?:接下来|下一(?:条|轮|次)|下次|以后|今后|往后|每次|从现在起).{0,20}(?:请|只|都|用|按|注明|回答|格式)')
_ACKS = {'嗯', '嗯嗯', '好的', '好', '收到', '明白', '明白了', '谢谢', '不客气', '了解', '了解了'}


def _named_security(subject):
    name = re.sub(r'^(?:A股|美股|股票|场外基金)\s*|\s*(?:股票|场内基金|场外基金)$', '', subject).strip()
    return (known_instrument_name(name) or bool(re.search(r'[（(][A-Za-z0-9._-]+[）)]$', name))
            or bool(_SYMBOL.fullmatch(name)) and name not in {'ETF', 'QDII', 'NAV', 'CPI', 'PPI', 'GDP', 'USD'})


def select_tools(question, policy, memory, sources, schemas):
    """Only narrow explicit single-instrument lookups and market questions."""
    if sources or policy.get('requires_research') or policy.get('direct_material_qa'):
        return GENERAL, schemas
    text = question.strip().rstrip('？?。！!')
    names = {schema['function']['name'] for schema in schemas}
    if not QUOTE_TOOLS <= names:
        return GENERAL, schemas
    resolved = memory.get('turn_resolution', {}).get('resolved_followup')
    if not resolved:
        match = _QUOTE_REQUEST.fullmatch(text)
        if match:
            subject = match['subject'].strip()
            price_request = re.search(_PRICE, match['ask']) and 'ETF' not in subject.upper()
            if (subject not in _MARKET_LABELS and not _DEPENDENT.search(subject)
                    and (_named_security(subject) or price_request)):
                return QUOTE, [schema for schema in schemas if schema['function']['name'] in QUOTE_TOOLS]
    if names & NEWS_TOOLS:
        named_reason = _REASON_REQUEST.fullmatch(text)
        related_quote = (resolved and re.search(rf'{MARKET_MOVE_QUESTION}$', text)
                         and not any(item.get('status') == 'active' for item in memory.get('research_jobs', []))
                         and sum(item.get('status') == 'active' for item in memory.get('last_instruments', [])) == 1)
        if (named_reason and _named_security(named_reason['subject'])
                and not _DEPENDENT.search(named_reason['subject'])) or related_quote:
            return QUOTE_REASON, [schema for schema in schemas if schema['function']['name'] in REASON_TOOLS]
    return GENERAL, schemas


def has_continuing_instruction(conn, conversation_id, current_id, floor):
    if current_id is None:
        return False
    recent = conn.execute(
        "SELECT content FROM conversation_messages WHERE conversation_id=? AND role='user' "
        "AND id>? AND id<? ORDER BY id DESC LIMIT 3",
        (conversation_id, floor, current_id)).fetchall()
    return any(_CONTINUING_INSTRUCTION.search(row['content']) for row in recent)


@dataclass
class ChatHistory:
    messages: list[dict]
    summary: dict | None
    detail: dict


def _object(value):
    try:
        data = json.loads(value or '{}')
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _records(payload, key):
    values = payload.get(key)
    return [value for value in values if isinstance(value, dict)] if isinstance(values, list) else []


def _turns(conn, conversation_id, floor, current_id, pending_id):
    rows = conn.execute(
        """SELECT u.id AS user_id, u.content AS question, u.job_id,
                  a.id AS assistant_id, a.content AS reply, a.payload_json, j.status
           FROM conversation_messages u
           LEFT JOIN jobs j ON j.id=u.job_id
           LEFT JOIN conversation_messages a ON a.job_id=u.job_id AND a.role='assistant'
                AND a.conversation_id=u.conversation_id AND a.id>u.id AND a.id<?
                AND j.status IN ('succeeded','failed','timed_out','cancelled') AND trim(a.content)!=''
           WHERE u.conversation_id=? AND u.role='user' AND u.id>? AND u.id<?
           ORDER BY u.id DESC LIMIT ?""",
        (pending_id, conversation_id, floor, current_id, _SCAN_TURNS)).fetchall()
    return [{**dict(row), 'payload': _object(row['payload_json'])} for row in rows]


def _is_acknowledgement(turn):
    return (not any(turn['payload'].get(key) for key in ('quotes', 'research_jobs', 'suggestions', 'sector_overviews'))
            and turn['question'].strip().rstrip('。！!') in _ACKS
            and (turn['reply'] or '').strip().rstrip('。！!') in _ACKS)


def _render_turn(conn, conversation_id, turn, question, report_cache):
    messages = [{'role': 'user', 'content': turn['question'][:6000]}]
    if turn['assistant_id'] is None:
        return messages
    payload = turn['payload']
    projected = project_assistant_history(conn, {
        'id': turn['assistant_id'], 'job_id': turn['job_id'], 'conversation_id': conversation_id,
        'content': turn['reply'], 'execution_status': turn['status'],
    }, payload, question=question, report_cache=report_cache)
    content = projected['content']
    quotes = _records(payload, 'quotes')
    if quotes:
        keys = ('instrument_id', 'name', 'asset_type', 'kind', 'value', 'unit', 'as_of', 'freshness_note',
                'change', 'change_percent', 'market', 'exchange')
        facts = [{key: quote[key] for key in keys if key in quote} for quote in quotes[:3]]
        content += '\n[历史工具报价，须重新查询才代表当前] ' + json.dumps(facts, ensure_ascii=False)
    if projected['report_states']:
        content += '\n[本会话关联研究的当前状态] ' + json.dumps(projected['report_states'], ensure_ascii=False)
    messages.append({'role': 'assistant', 'content': content})
    return messages


def _topic_summary(topic, scoped, first_kept, floor):
    """Incrementally summarize dropped turns using excerpts and backend references."""
    topic_id = topic['topic_id']
    previous = next((value for turn in scoped
                     if isinstance(value := turn['payload'].get('topic_context_summary'), dict)
                     and value.get('topic_id') == topic_id and value.get('history_floor_message_id') == floor
                     and type(value.get('through_user_message_id')) is int
                     and floor < value['through_user_message_id'] < first_kept), None)
    through = previous['through_user_message_id'] if previous else floor
    older = [turn for turn in reversed(scoped) if through < turn['user_id'] < first_kept]
    if not older:
        return previous
    prior = previous or {}
    goals = list(prior.get('user_requests', []))
    quotes = {item['instrument_id']: item for item in prior.get('quote_checks', [])}
    reports = {item['job_id']: item for item in prior.get('report_references', [])}
    for turn in older:
        if not _is_acknowledgement(turn):
            text = turn['question']
            goals.append({'message_id': turn['user_id'], 'excerpt': text[:160], 'truncated': len(text) > 160,
                          'execution_status': turn['status']})
        if turn['status'] != 'succeeded' or turn['assistant_id'] is None:
            continue
        for quote in _records(turn['payload'], 'quotes'):
            if isinstance(quote.get('instrument_id'), str):
                identity = quote['instrument_id'][:100]
                quotes[identity] = {'instrument_id': identity, 'as_of': str(quote.get('as_of') or '')[:40],
                                    'message_id': turn['assistant_id']}
        for report in _records(turn['payload'], 'research_jobs'):
            if isinstance(report.get('job_id'), str):
                identity = report['job_id'][:100]
                reports[identity] = {'job_id': identity, 'message_id': turn['assistant_id']}
    return {'topic_id': topic_id, 'history_floor_message_id': floor, 'through_user_message_id': older[-1]['user_id'],
            'covered_turns': prior.get('covered_turns', 0) + len(older),
            'user_requests': goals if len(goals) <= 4 else [goals[0], *goals[-3:]],
            'quote_checks': sorted(quotes.values(), key=lambda item: item['message_id'])[-3:],
            'report_references': sorted(reports.values(), key=lambda item: item['message_id'])[-3:]}


def select_history(conn, conversation_id, pending_id, current, memory, mode):
    scoped_memory = memory if memory is not None else read_memory(conn, conversation_id)
    floor = scoped_memory.get('history_floor_message_id', 0)
    last = [{'role': 'user', 'content': current['content']}] if current and current['id'] > floor else []
    if not last or mode == QUOTE:
        return ChatHistory(last, None, {'history_scope': 'current_message', 'history_turns': 0})

    turns = _turns(conn, conversation_id, floor, current['id'], pending_id)
    topic = scoped_memory.get('current_topic') or {}
    anchor = (topic.get('source') or {}).get('message_id')
    scope = []
    active_topic = (topic.get('status') == 'active' and isinstance(topic.get('topic_id'), str)
                    and type(anchor) is int and floor < anchor <= current['id'])
    if active_topic:
        scope = [turn for turn in turns if turn['user_id'] >= anchor
                 and (not isinstance(orchestration := turn['payload'].get('orchestration'), dict)
                      or orchestration.get('topic_id') in (topic['topic_id'], None))]

    question = current['content']
    historical = _HISTORICAL.search(question)
    named_reason = mode == QUOTE_REASON and _REASON_REQUEST.fullmatch(question.strip().rstrip('？?。！!'))
    use_topic = bool((named_reason and active_topic) or
                     (scope and turns[0] in scope and not historical
                      and scoped_memory.get('turn_resolution', {}).get('resolved_followup')))
    pool = scope if use_topic else turns
    groups, report_cache = [], {}
    characters, message_count = len(question), 1
    first_kept = current['id']
    for turn in pool:
        if use_topic and len(groups) >= _TOPIC_TURNS:
            break
        if groups and not historical and _is_acknowledgement(turn):
            continue
        group = _render_turn(conn, conversation_id, turn, question, report_cache)
        size = sum(len(message['content']) for message in group)
        if message_count + len(group) > _MAX_HISTORY_MESSAGES or characters + size > _MAX_HISTORY_CHARS:
            break
        groups.append(group)
        characters += size
        message_count += len(group)
        first_kept = turn['user_id']
    summary = _topic_summary(topic, scope, first_kept, floor) if scope else None
    return ChatHistory([message for group in reversed(groups) for message in group] + last, summary,
                       {'history_scope': 'active_topic' if use_topic else 'recent',
                        'history_turns': len(groups), 'examined_turns': len(turns),
                        'summary_turns': summary['covered_turns'] if summary else 0})
