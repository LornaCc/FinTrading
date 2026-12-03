"""Conversation-owned, user-confirmed investment conditions; no model write path."""
import json
import math
import re
from datetime import datetime, timedelta, timezone
from .business_clock import now as business_now

SCHEMA = '''
CREATE TABLE IF NOT EXISTS investor_profile_fields(
 conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
 field TEXT NOT NULL, value_json TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('confirmed','pending')),
 source_kind TEXT NOT NULL, source_message_id INTEGER REFERENCES conversation_messages(id),
 source_text TEXT NOT NULL DEFAULT '', confirmed_at TEXT, valid_until TEXT,
 updated_at TEXT NOT NULL, PRIMARY KEY(conversation_id,field)
);
CREATE TABLE IF NOT EXISTS investor_profile_history(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
 field TEXT NOT NULL, value_json TEXT NOT NULL, status TEXT NOT NULL,
 source_kind TEXT NOT NULL, source_message_id INTEGER REFERENCES conversation_messages(id),
 source_text TEXT NOT NULL, recorded_at TEXT NOT NULL
);
'''
REQUIRED_FIELDS = ('funding_purpose', 'horizon_months', 'liquidity_need', 'max_loss_percent',
                   'concentration_percent', 'restrictions', 'holdings')
FIELD_LABELS = {'funding_purpose': '资金用途', 'horizon_months': '投资期限', 'liquidity_need': '流动性需求',
                'max_loss_percent': '可承受的最大亏损', 'concentration_percent': '现有持仓集中度',
                'restrictions': '投资限制', 'holdings': '现有持仓及比例', 'unknowns': '尚未确认的信息'}
LIQUIDITY = ('on_demand', 'within_1m', 'within_6m', 'within_12m', 'over_12m', 'no_planned_need')


def init_investor_profile_schema(conn):
    # execute (not executescript) preserves create_turn/cancel transaction boundaries.
    for statement in SCHEMA.split(';'):
        if statement.strip():
            conn.execute(statement)


def _now(now=None):
    return now or business_now(timezone.utc)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _validate(fields):
    if not isinstance(fields, dict) or not fields or set(fields) - set(FIELD_LABELS):
        raise ValueError('投资条件字段不受支持或为空')
    saved = {}
    for key, value in fields.items():
        if value is None:
            saved[key] = None
            continue
        if key == 'funding_purpose':
            if not isinstance(value, str) or not value.strip() or len(value) > 300:
                raise ValueError('资金用途须为1到300字')
            value = value.strip()
        elif key == 'liquidity_need':
            if not isinstance(value, str) or value not in LIQUIDITY:
                raise ValueError('流动性需求选项无效')
        elif key in {'horizon_months', 'max_loss_percent', 'concentration_percent'}:
            maximum = 1200 if key == 'horizon_months' else 100
            if not _finite_number(value) or not 0 <= value <= maximum:
                raise ValueError(FIELD_LABELS[key] + '数值范围无效')
        elif key == 'holdings':
            if not isinstance(value, list) or len(value) > 40:
                raise ValueError('持仓须为有限列表；明确空仓可提交空列表')
            total, names = 0, set()
            for item in value:
                if not isinstance(item, dict) or set(item) != {'instrument', 'weight_percent'}:
                    raise ValueError('每项持仓需要标的与比例')
                name, weight = item['instrument'], item['weight_percent']
                if not isinstance(name, str) or not name.strip() or len(name) > 100 or name.strip() in names:
                    raise ValueError('持仓标的为空、重复或过长')
                if not _finite_number(weight) or not 0 <= weight <= 100:
                    raise ValueError('持仓比例须在0到100之间')
                total += weight
                names.add(name.strip())
            if total > 100 + 1e-9:
                raise ValueError('已报告持仓比例之和不能超过100%；未报告部分不能自动当成现金')
            value = [{'instrument': item['instrument'].strip(), 'weight_percent': item['weight_percent']} for item in value]
        else:
            if not isinstance(value, list) or len(value) > 20 or any(not isinstance(item, str) or not item.strip() or len(item) > 200 for item in value):
                raise ValueError(FIELD_LABELS[key] + '须为有限文字列表；空列表表示已确认无此项')
            value = [item.strip() for item in value]
        saved[key] = value
    # Do not erase or invent unreported holdings. A contradictory confirmed form
    # must be corrected by the user, not silently normalized by the model.
    if saved.get('holdings') is not None and saved.get('concentration_percent') is not None:
        largest = max((item['weight_percent'] for item in saved['holdings']), default=0)
        if saved['concentration_percent'] + 1e-9 < largest:
            raise ValueError('持仓集中度不能小于已报告的最大单项持仓比例')
    return saved


def _store(conn, conversation_id, fields, *, source_kind, source_message_id=None, source_text='', status='confirmed', now=None):
    init_investor_profile_schema(conn)
    if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
        raise ValueError('对话不存在')
    fields = _validate(fields)
    if source_message_id is not None:
        if isinstance(source_message_id, bool) or not isinstance(source_message_id, int):
            raise ValueError('确认来源消息无效')
        source = conn.execute("SELECT content FROM conversation_messages WHERE id=? AND conversation_id=? AND role='user'",
                              (source_message_id, conversation_id)).fetchone()
        if source is None:
            raise ValueError('确认来源必须是本会话真实用户消息')
        source_text = source['content']
    moment = _now(now)
    for key, value in fields.items():
        if status == 'pending':
            existing = conn.execute('SELECT status FROM investor_profile_fields WHERE conversation_id=? AND field=?',
                                    (conversation_id, key)).fetchone()
            if existing and existing['status'] == 'confirmed':
                continue  # Uncertain new language cannot loosen a confirmed condition.
        conn.execute('INSERT INTO investor_profile_history(conversation_id,field,value_json,status,source_kind,source_message_id,source_text,recorded_at)'
                     ' VALUES (?,?,?,?,?,?,?,?)', (conversation_id, key, json.dumps(value, ensure_ascii=False, allow_nan=False),
                      status, source_kind, source_message_id, source_text[:1000], moment.isoformat()))
        conn.execute('INSERT INTO investor_profile_fields(conversation_id,field,value_json,status,source_kind,source_message_id,'
                     'source_text,confirmed_at,valid_until,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)'
                     ' ON CONFLICT(conversation_id,field) DO UPDATE SET value_json=excluded.value_json,status=excluded.status,'
                     'source_kind=excluded.source_kind,source_message_id=excluded.source_message_id,source_text=excluded.source_text,'
                     'confirmed_at=excluded.confirmed_at,valid_until=excluded.valid_until,updated_at=excluded.updated_at',
                     (conversation_id, key, json.dumps(value, ensure_ascii=False, allow_nan=False), status, source_kind,
                      source_message_id, source_text[:1000], moment.isoformat() if status == 'confirmed' else None,
                      (moment + timedelta(days=180)).isoformat() if status == 'confirmed' else None, moment.isoformat()))


def confirm_profile(conn, conversation_id, fields, source_message_id=None):
    """Human API only. Never expose this function as a model tool."""
    _store(conn, conversation_id, fields, source_kind='user_message' if source_message_id is not None else 'profile_form',
           source_message_id=source_message_id)
    return get_profile(conn, conversation_id)


def get_profile(conn, conversation_id, now=None):
    init_investor_profile_schema(conn)
    if conn.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone() is None:
        raise ValueError('对话不存在')
    moment, fields, stale, pending = _now(now), {}, [], []
    for row in conn.execute('SELECT * FROM investor_profile_fields WHERE conversation_id=? ORDER BY field', (conversation_id,)):
        item = {'value': json.loads(row['value_json']), 'status': row['status'], 'confirmed_at': row['confirmed_at'],
                'valid_until': row['valid_until'], 'source': {'kind': row['source_kind'], 'message_id': row['source_message_id'],
                                                            'text': row['source_text']}, 'updated_at': row['updated_at']}
        if item['value'] is None:
            item['status'] = 'unknown'
        if row['status'] != 'confirmed':
            pending.append(row['field'])
        elif not row['valid_until'] or datetime.fromisoformat(row['valid_until']) <= moment:
            stale.append(row['field'])
        if row['field'] == 'horizon_months' and row['confirmed_at'] and item['value'] is not None:
            elapsed_months = max(0, (moment - datetime.fromisoformat(row['confirmed_at'])).total_seconds()) / (30.4375 * 86400)
            item['effective_value'] = round(max(0, item['value'] - elapsed_months), 3)
            if item['effective_value'] <= 0 and row['field'] not in stale:
                stale.append(row['field'])
        fields[row['field']] = item
    missing = [key for key in REQUIRED_FIELDS if key not in fields or fields[key]['value'] is None]
    def confirmed(key):
        item = fields.get(key, {})
        return item.get('status') == 'confirmed'  # Stale safety restrictions stay restrictive until reconfirmed.
    purpose = str(fields.get('funding_purpose', {}).get('value', ''))
    horizon = fields.get('horizon_months', {}).get('effective_value')
    no_loss = confirmed('max_loss_percent') and fields['max_loss_percent']['value'] == 0
    essential = bool(confirmed('funding_purpose') and re.search(r'首付|房款|学费|医疗|生活费|应急|刚需|必须', purpose)
                     and horizon is not None and horizon <= 12)
    conflicts = []
    holdings = fields.get('holdings', {}).get('value')
    concentration = fields.get('concentration_percent', {}).get('value')
    if holdings is not None and concentration is not None and max((item['weight_percent'] for item in holdings), default=0) > concentration + 1e-9:
        conflicts.append('已报告最大持仓超过填写的集中度，请重新确认')
    ready = not missing and not pending and not stale and not conflicts and not fields.get('unknowns', {}).get('value')
    return {'conversation_id': conversation_id, 'fields': fields, 'missing_fields': missing, 'pending_fields': pending,
            'stale_fields': stale, 'unknowns': fields.get('unknowns', {}).get('value') or [], 'conflicts': conflicts, 'can_personalize': ready,
            'advice_scope': 'conditional_category_comparison' if ready else 'clarification_only',
            'can_recommend_allocations': False,
            'portfolio_limitation': '尚未核实可用现金、完整持仓市值和交易规则，当前不提供具体买卖、增减仓或配置比例。',
            'constraints': {'no_loss': bool(no_loss), 'short_term_essential_cash': essential}}


_NUMBERS = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10, '半': 0.5}


def observe_user_message(conn, conversation_id, message_id, text):
    """Conservative direct-user statements only. Quotes/hypotheticals never confirm."""
    if re.search(r'假如|假设|如果|比如|例如|朋友|我爸|我妈|别人|他说|她说|用户|模型|系统|已确认|确认过|[“”"「」]', text):
        return
    values = {}
    direct = bool(re.search(r'我|这笔钱|这笔资金|本金不能|不能亏本金|不得亏损', text))
    time_match = re.search(r'(半|[一二两三四五六七八九十]|\d+(?:\.\d+)?)(年|个月|月|天|周)(?:后|内|不(?:会|用)|可以|，|,|。|$)', text)
    if time_match:
        raw, unit = time_match.groups()
        number = _NUMBERS[raw] if raw in _NUMBERS else float(raw)
        months = number * {'年': 12, '个月': 1, '月': 1, '天': 1/30.4375, '周': 7/30.4375}[unit]
        # A bare duration is accepted only after an actual assistant horizon question.
        previous = conn.execute("SELECT content FROM conversation_messages WHERE conversation_id=? AND role='assistant' AND id<?"
                                ' ORDER BY id DESC LIMIT 1', (conversation_id, message_id)).fetchone()
        horizon_question = bool(previous and re.search(r'期限|多久|什么时候.{0,8}用|多长时间|多长.{0,5}不.{0,3}用', previous['content']))
        if direct or horizon_question or re.search(r'(?:后|内).{0,4}(?:交|首付|房款|学费)', text):
            values['horizon_months'] = months
    essential = re.search(r'首付|房款|学费|医疗|生活费|应急', text)
    if essential and (direct or 'horizon_months' in values):
        values['funding_purpose'] = text.strip()[:300]
        if 'horizon_months' in values and values['horizon_months'] <= 12:
            horizon = values['horizon_months']
            values['liquidity_need'] = 'within_1m' if horizon <= 1 else 'within_6m' if horizon <= 6 else 'within_12m'
    negated_numeric_loss = bool(re.search(r'(?:不能|不接受|无法承受).{0,12}\d+(?:\.\d+)?\s*[%％]', text))
    if direct and not negated_numeric_loss and re.search(r'(?:不能|不接受|无法承受|不得).{0,6}(?:亏损|亏钱|亏本金|本金.{0,2}亏)|本金不能亏', text):
        values['max_loss_percent'] = 0
    loss = re.search(r'(?:最多|能|可以|可)(?:承受|接受)(?:的)?(?:最大)?(?:亏损|回撤|损失)?\s*(\d+(?:\.\d+)?)\s*[%％]', text)
    if direct and loss and not negated_numeric_loss:
        values['max_loss_percent'] = float(loss.group(1))
    if direct and re.search(r'(?:没有持仓|目前空仓|现在空仓|未持有任何)', text):
        values.update(holdings=[], concentration_percent=0)
    restrictions = [phrase for phrase in ('不投股票', '不买基金', '不使用杠杆', '不投海外') if direct and phrase in text]
    if restrictions:
        existing = get_profile(conn, conversation_id)['fields'].get('restrictions', {}).get('value') or []
        values['restrictions'] = list(dict.fromkeys([*existing, *restrictions]))
    if values:
        try:
            _store(conn, conversation_id, values, source_kind='user_message', source_message_id=message_id,
                   status='pending' if re.search(r'可能|也许|大概|似乎|不确定|还没', text) else 'confirmed')
        except ValueError:
            # Chat text is not a form: out-of-range/ambiguous claims do not abort
            # message creation or turn into confirmed financial conditions.
            return
