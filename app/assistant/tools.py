"""聊天工具与可信卡片；模型输出不能生成报价或研究任务记录。"""
import json
import math
import re
import uuid
from copy import deepcopy
from datetime import date
from urllib.parse import urlparse

from ..agent.runner import JobCancelled, start_job_thread
from ..agent.tools import TOOL_SCHEMAS, get_tool_schemas, run_tool
from ..db import add_event, utcnow_iso
from ..research_store import seed_job_sources
from .research_result import read_research_result


def _schema(name, description, properties, required):
    return {'type': 'function', 'function': {'name': name, 'description': description,
        'parameters': {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}}


_MARKET_SCHEMAS = [
    _schema('search_instruments', '按名称或代码识别国内标的和美股（例如英伟达或NVDA）。已明确市场时使用market，仅给公司名称时可省略market。多个候选且requires_clarification=true时先确认。',
        {'query': {'type': 'string', 'minLength': 1, 'maxLength': 100},
         'asset_type': {'type': 'string', 'enum': ['stock', 'index', 'etf', 'fund']},
         'market': {'type': 'string', 'enum': ['CN', 'US']},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10}}, ['query']),
    _schema('get_quote', '使用检索返回的instrument_id取得价格快照或已披露基金净值。美股以美元和美东行情时间展示，旧快照的涨跌归属行情日期。保留实际as_of和来源。',
        {'instrument_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}, ['instrument_id']),
    _schema('get_sector_overview', '直接查询板块/主题整体行情，例如A股创新药、机器人或未指定某只产品的机器人ETF。自动选择公开代表指数/ETF并明确代理口径，无需用户先提供证券代码；不等于推荐产品或全板块广度。',
        {'query': {'type': 'string', 'minLength': 1, 'maxLength': 100},
         'market': {'type': 'string', 'enum': ['CN', 'HK', 'US']}}, ['query']),
]
_RESEARCH_SCHEMA = _schema('start_financial_research', '具体公司财报、年报、季报或公告原文的获取/解读/比较必须先启动此研究任务，禁止用聊天短循环替代证据核验。每轮最多一个，返回真实job_id；概念解释、查看刚完成报告结论不需再启动。A股按实际公开来源能力或所选材料获取。',
    {'question': {'type': 'string', 'minLength': 4, 'maxLength': 3000},
     'subjects': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': {'type': 'string'}},
     'period_start': {'type': 'string', 'maxLength': 10}, 'period_end': {'type': 'string', 'maxLength': 10},
     'cutoff_date': {'type': 'string', 'maxLength': 10}}, ['question'])
_RESULT_SCHEMA = _schema('get_financial_research_result', '读取本会话已关联研究的真实状态和有限报告内容，回答具体数字、经营原因、计算或投资依据追问前使用。运行中只返回进度，不能修改任务范围。执行成功不等于核验通过，检查missing/limitations/verification。',
    {'job_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}, ['job_id'])
_MEMORY_SCHEMA = _schema('recall_conversation', '按关键词检索本会话历史，或凭摘要中的 message_id 回读原话。query 和 message_id 二选一。历史报价需重新取数，财报具体数字读取完整研究结果。只读取清空水位之后、本轮之前的消息。',
    {'query': {'type': 'string', 'minLength': 1, 'maxLength': 120},
     'message_id': {'type': 'integer', 'minimum': 1, 'maximum': 2**63 - 1},
     'limit': {'type': 'integer', 'minimum': 1, 'maximum': 4}}, [])
_LOCAL_NAMES = {'search_documents', 'read_source', 'calculate', 'calculate_difference', 'register_financial_fact', 'search_web', 'search_news', 'acquire_source',
                'get_domestic_dataset', 'read_tool_result'}
_FINANCIAL_DATASETS = {'income', 'balance', 'cashflow'}
_PORTFOLIO_SCHEMAS = [
    _schema('read_portfolio_account', '读取用户在我的账户中明确保存的场外基金持仓、现金、风险条件及上次监测。用户录入金额不是券商实时资产；review_stale=true时旧监测不能代表当前。无账户时引导到/portfolio录入，不猜持仓。', {}, []),
    _schema('refresh_portfolio_review', '按已保存账户刷新基金披露净值和自选指数，按已有信息生成观察与条件计划；缺失字段只限制对应能力，不要求先填完整个账户。只有用户要求刷新或分析当前账户时调用；先读取账户版本。目标差额只是配置计算，不能改成实际交易金额；不改持仓、不提交订单。',
            {'expected_revision': {'type': 'integer', 'minimum': 0, 'maximum': 2147483647}}, ['expected_revision']),
]


class AssistantToolError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def tool_schemas(ctx, market, policy=None):
    schemas = [] if policy and policy.get('requires_research') else [schema for schema in get_tool_schemas(ctx) if schema['function']['name'] in _LOCAL_NAMES]
    visible = []
    for schema in schemas:
        if schema['function']['name'] == 'get_domestic_dataset':
            schema = deepcopy(schema)
            dataset = schema['function']['parameters']['properties']['dataset']
            dataset['enum'] = [name for name in dataset['enum'] if name not in _FINANCIAL_DATASETS]
            if not dataset['enum']:
                continue
            schema['function']['description'] += ' 聊天仅支持基金资料和股票历史价格；公司财务报表必须调用start_financial_research。'
        visible.append(schema)
    schemas = visible
    capability = market.capability() if market is not None else {}
    if capability.get('available'):
        names = set(capability.get('tools', ['search_instruments', 'get_quote']))
        schemas.extend(schema for schema in _MARKET_SCHEMAS if schema['function']['name'] in names)
    return [*schemas, _RESEARCH_SCHEMA, _RESULT_SCHEMA, _MEMORY_SCHEMA, *_PORTFOLIO_SCHEMAS]


def _arguments(raw, schema):
    if raw is not None and not isinstance(raw, str):
        raise AssistantToolError('invalid_params', '工具参数必须为JSON字符串')
    try:
        args = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        raise AssistantToolError('invalid_params', '工具参数不是合法JSON') from None
    if not isinstance(args, dict):
        raise AssistantToolError('invalid_params', '工具参数必须为对象')
    spec = schema['function']['parameters']
    if set(args) - set(spec['properties']):
        raise AssistantToolError('invalid_params', '存在不支持的工具参数')
    if any(key not in args for key in spec['required']):
        raise AssistantToolError('invalid_params', '缺少必要工具参数')
    for key, value in args.items():
        rule = spec['properties'][key]
        if rule['type'] == 'string':
            if not isinstance(value, str) or not value.strip() or not rule.get('minLength', 1) <= len(value) <= rule.get('maxLength', 200):
                raise AssistantToolError('invalid_params', f'{key}不是有效字符串')
            if 'enum' in rule and value not in rule['enum']:
                raise AssistantToolError('invalid_params', f'{key}不在允许范围')
        elif rule['type'] == 'integer':
            if isinstance(value, bool) or not isinstance(value, int) or not rule['minimum'] <= value <= rule['maximum']:
                raise AssistantToolError('invalid_params', f'{key}不是有效整数')
        elif rule['type'] == 'array':
            if not isinstance(value, list) or not rule['minItems'] <= len(value) <= rule['maxItems'] or any(not isinstance(v, str) or not v.strip() or len(v) > 150 for v in value):
                raise AssistantToolError('invalid_params', f'{key}不是有效字符串数组')
        if key in {'period_start', 'period_end', 'cutoff_date'}:
            try:
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                    raise ValueError()
                date.fromisoformat(value)
            except ValueError:
                raise AssistantToolError('invalid_params', f'{key}不是有效日期') from None
    if args.get('period_start') and args.get('period_end') and args['period_start'] > args['period_end']:
        raise AssistantToolError('invalid_params', '研究期间起止不一致')
    return args


def _trusted_quote(result, requested_id):
    quote = result.get('quote') if isinstance(result, dict) else None
    if not isinstance(quote, dict) or quote.get('instrument_id') != requested_id:
        raise AssistantToolError('invalid_quote', '报价未匹配所查标的')
    if quote.get('kind') not in {'price', 'index_level', 'disclosed_nav'}:
        raise AssistantToolError('invalid_quote', '报价类型不明确')
    if quote.get('asset_type') == 'fund' and quote['kind'] != 'disclosed_nav':
        raise AssistantToolError('invalid_quote', '场外基金必须使用已披露净值')
    if quote.get('as_of') is not None and not isinstance(quote['as_of'], str):
        raise AssistantToolError('invalid_quote', '报价时刻格式不明确')
    for key in ('value', 'change', 'change_percent'):
        number = quote.get(key)
        try:
            valid = number is None or isinstance(number, (int, float)) and not isinstance(number, bool) and math.isfinite(number)
        except OverflowError:
            valid = False
        if not valid:
            raise AssistantToolError('invalid_quote', '报价不是有限数值')
    if not quote.get('source_name') or urlparse(str(quote.get('source_url') or '')).scheme not in {'http', 'https'}:
        raise AssistantToolError('invalid_quote', '报价缺少真实来源')
    keys = ('instrument_id', 'name', 'code', 'asset_type', 'market', 'exchange', 'kind', 'value', 'unit', 'change', 'change_percent',
            'as_of', 'fetched_at', 'source_name', 'source_url', 'freshness_note', 'nav_date', 'published_at', 'time_kind')
    saved = {key: quote[key] for key in keys if key in quote}
    if not saved.get('as_of'):
        saved['as_of'] = None
        saved['freshness_note'] = (str(saved.get('freshness_note') or '') + ' 行情或净值所属时刻未知，不能用获取时间替代。').strip()
    if saved['kind'] == 'disclosed_nav':
        saved['freshness_note'] = (str(saved.get('freshness_note') or '') + ' 这是已披露基金净值，不是盘中报价。').strip()
    return saved


def _start_research(conn, ctx, args, state, pending_id, guard):
    if state['research_jobs']:
        return {'ok': True, **state['research_jobs'][0], 'deduplicated': True, 'note': '本轮已有深入研究任务，可继续查看其进度'}
    sources = ctx.sources()
    policy = state.get('policy', {})
    if policy.get('requires_research') and policy.get('research_question'):
        args = {**args, 'question': policy['research_question']}
        if policy.get('research_subjects'):
            args['subjects'] = policy['research_subjects']
    subjects = [subject.strip() for subject in args.get('subjects', [])]
    capabilities = ctx.registry.capabilities() if ctx.registry is not None else []
    web = ctx.registry is not None and ctx.registry.has_capability('search_web')
    us = any(cap.get('available') and 'US' in cap.get('markets', []) and 'get_financial_metrics' in cap.get('tools', []) for cap in capabilities)
    cn = any(cap.get('available') and 'CN' in cap.get('markets', []) and (
        'search_filings' in cap.get('tools', []) or
        'get_domestic_dataset' in cap.get('tools', []) and bool(
            set(cap.get('datasets') or cap.get('limits', {}).get('datasets') or [])
            & {'income', 'balance', 'cashflow'})) for cap in capabilities)
    us_subjects = bool(subjects) and all(re.fullmatch(r'(?:[A-Z][A-Z0-9.-]{0,9}|(?:sec:)?CIK\d{1,10})', subject) for subject in subjects)
    automatic = bool(web or us and us_subjects or cn and subjects and not us_subjects)
    if not automatic and not sources:
        raise AssistantToolError('missing_provider', '当前市场缺少可用研究来源；A股可使用已启用的国内结构化财务数据、网页检索，或补充公告/财报材料。SEC不覆盖A股财务。')
    if automatic and not subjects and not sources:
        raise AssistantToolError('needs_clarification', '深入研究前需要明确公司或行业对象')
    mode = 'research' if automatic else 'materials'
    child_id = 'J' + uuid.uuid4().hex[:12]
    entry = {'job_id': child_id, 'question': args['question'], 'mode': mode}
    conn.execute('BEGIN IMMEDIATE')
    try:
        guard()
        conn.execute("INSERT INTO jobs(id,question,mode,source_ids_json,subjects_json,period_start,period_end,cutoff_date,status,created_at,source_limit)"
                     " VALUES (?,?,?,?,?,?,?,?,'waiting',?,?)", (child_id, args['question'], mode,
                        json.dumps([source['id'] for source in sources]), json.dumps(subjects, ensure_ascii=False),
                        args.get('period_start'), args.get('period_end'), args.get('cutoff_date'), utcnow_iso(),
                        getattr(ctx.settings, 'max_sources', 30)))
        seed_job_sources(conn, child_id, [source['id'] for source in sources], args.get('cutoff_date'))
        # 继承本会话的登记元数据，避免全局内容去重后的旧日期/URL覆盖本次真实来源。
        for source in sources:
            published = source.get('publish_date')
            excluded = bool(args.get('cutoff_date') and published and published > args['cutoff_date'])
            conn.execute('UPDATE job_sources SET provider=?,url=?,publisher=?,publish_date=?,eligibility=? WHERE job_id=? AND source_id=?',
                         (source.get('origin_provider') or 'user', source.get('url'), source.get('publisher'), published,
                          'excluded' if excluded else 'eligible', child_id, source['id']))
        payload = {key: list(state[key]) for key in ('quotes', 'research_jobs', 'suggestions')}
        payload['research_jobs'].append(entry)
        conn.execute('UPDATE conversation_messages SET payload_json=? WHERE id=? AND job_id=? AND role=\'assistant\'',
                     (json.dumps(payload, ensure_ascii=False), pending_id, ctx.job_id))
        guard()
        add_event(conn, ctx.job_id, 'research', 'linked', '已启动深入研究，结果将关联本次对话', detail=entry)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    state['research_jobs'].append(entry)
    try:
        guard()
        if ctx.runtime is None:
            start_job_thread(child_id, ctx.settings)
        else:
            child_runtime = ctx.runtime.child(child_id)
            thread = start_job_thread(child_id, ctx.settings, runtime=child_runtime)
            ctx.runtime.track_child(child_id, thread)
    except Exception as error:
        cancelled = isinstance(error, JobCancelled)
        conn.execute("UPDATE jobs SET status=?,cancel_requested=?,error='研究未能启动，父对话已停止或线程启动失败',finished_at=?"
                     " WHERE id=? AND status='waiting'", ('cancelled' if cancelled else 'failed', int(cancelled), utcnow_iso(), child_id))
        conn.commit()
        raise
    return {'ok': True, **entry, 'note': '深入研究已单独启动，可查看进度、证据和完整报告'}


def execute_tool(conn, ctx, market, name, raw_arguments, state, pending_id, guard):
    guard()
    try:
        if name in _LOCAL_NAMES:
            if name == 'get_domestic_dataset':
                try:
                    requested = json.loads(raw_arguments) if isinstance(raw_arguments, str) else None
                except (ValueError, TypeError):
                    requested = None
                dataset = requested.get('dataset') if isinstance(requested, dict) else None
                if isinstance(dataset, str) and dataset in _FINANCIAL_DATASETS:
                    policy = state.setdefault('policy', {})
                    policy['requires_research'] = True
                    original = conn.execute('SELECT question FROM jobs WHERE id=?', (ctx.job_id,)).fetchone()
                    if original and not policy.get('research_question'):
                        policy['research_question'] = original['question']
                    raise AssistantToolError('use_financial_research', '公司财务报表须先start_financial_research；聊天不能直接查询利润表、资产负债表或现金流量表绕过研究核验。')
            if state.get('policy', {}).get('requires_research'):
                raise AssistantToolError('use_financial_research', '该具体财务报告请求需要start_financial_research；聊天不能绕过财报证据核验。')
            result = run_tool(ctx, name, raw_arguments)
            guard()
            return result
        schemas = {schema['function']['name']: schema for schema in [*_MARKET_SCHEMAS, _RESEARCH_SCHEMA, _RESULT_SCHEMA, _MEMORY_SCHEMA, *_PORTFOLIO_SCHEMAS]}
        if name not in schemas:
            raise AssistantToolError('unknown_tool', '未知聊天工具')
        args = _arguments(raw_arguments, schemas[name])
        if name in {'read_portfolio_account', 'refresh_portfolio_review'}:
            from ..portfolio_service import account_snapshot, refresh_review
            try:
                if name == 'read_portfolio_account':
                    result = account_snapshot(ctx.settings)
                else:
                    if market is None:
                        raise AssistantToolError('provider_unavailable', '当前没有可用行情来源')
                    result = refresh_review(ctx.settings, args['expected_revision'], market=market, guard=guard)
                guard()
                state['portfolio_snapshot'] = result if name == 'read_portfolio_account' else account_snapshot(ctx.settings)
                return {'ok': True, **result}
            except ValueError as error:
                raise AssistantToolError('portfolio_unavailable', str(error)) from None
        if name == 'recall_conversation':
            from ..conversation_memory import recall_history
            pending = conn.execute("SELECT conversation_id FROM conversation_messages WHERE id=? AND job_id=? AND role='assistant'",
                                   (pending_id, ctx.job_id)).fetchone()
            user = conn.execute("SELECT id FROM conversation_messages WHERE job_id=? AND role='user'", (ctx.job_id,)).fetchone()
            if pending is None or user is None:
                raise AssistantToolError('not_found', '找不到本轮所属会话')
            if ('query' in args) == ('message_id' in args):
                raise AssistantToolError('invalid_params', '请提供 query 或 message_id 之一')
            result = recall_history(conn, pending['conversation_id'], args.get('query'), user['id'],
                                    args.get('limit', 4), message_id=args.get('message_id'))
            guard()
            return result
        if name == 'get_financial_research_result':
            result = read_research_result(conn, ctx.job_id, pending_id, args['job_id'])
            guard()
            return result
        if name == 'start_financial_research':
            try:
                return _start_research(conn, ctx, args, state, pending_id, guard)
            except AssistantToolError as error:
                if error.code in {'missing_provider', 'needs_clarification', 'provider_unavailable'}:
                    state['research_blocked'] = {'code': error.code, 'message': error.message}
                raise
        if market is None or not market.capability().get('available'):
            raise AssistantToolError('provider_unavailable', '当前没有可用行情来源')
        if name == 'get_sector_overview':
            if 'get_sector_overview' not in market.capability().get('tools', []):
                raise AssistantToolError('provider_unavailable', '当前来源尚不支持主题行情概览')
            result = market.get_sector_overview(**args)
            guard()
            if not isinstance(result, dict) or result.get('ok') is not True:
                return result if isinstance(result, dict) else {'ok': False, 'error': {'code': 'provider_error', 'message': '主题行情返回格式错误'}}
            quotes = []
            for item in result.get('quotes', [])[:6]:
                if not isinstance(item, dict) or not isinstance(item.get('instrument_id'), str):
                    raise AssistantToolError('invalid_quote', '主题行情包含不明确的证券标识')
                quotes.append(_trusted_quote({'quote': item}, item['instrument_id']))
            if not quotes:
                raise AssistantToolError('provider_unavailable', '本次未取得可核查的主题行情，不能编造板块涨跌')
            for quote in quotes:
                state['quotes'] = [old for old in state['quotes'] if old['instrument_id'] != quote['instrument_id']]
                state['quotes'].append(quote)
            overview = {key: result[key] for key in ('sector', 'proxies', 'breadth', 'leaders', 'limitations', 'as_of', 'fetched_at') if key in result}
            overview['instrument_ids'] = [quote['instrument_id'] for quote in quotes]
            state.setdefault('sector_overviews', []).append(overview)
            return {**result, 'quotes': quotes}
        if name == 'search_instruments':
            policy = state.get('policy', {})
            if policy.get('explicit_code') and policy.get('explicit_asset_type'):
                args['query'] = policy['explicit_code']
                args['asset_type'] = policy['explicit_asset_type']
            result = market.search_instruments(**args)
            guard()
            if not isinstance(result, dict):
                raise AssistantToolError('provider_error', '标的识别返回格式错误')
            if policy.get('explicit_code') and policy.get('explicit_asset_type'):
                exact = [match for match in result.get('matches', []) if isinstance(match, dict)
                         and (match.get('code') == policy['explicit_code'] or
                              str(match.get('instrument_id', '')).split(':')[-1].split('.')[0] == policy['explicit_code'])
                         and match.get('asset_type') == policy['explicit_asset_type']]
                if exact:
                    result = {**result, 'matches': exact, 'requires_clarification': len(exact) != 1,
                              'resolved_from_user_code': True, 'note': '按用户已明确的代码和资产类型定位，核对返回名称即可，不重复澄清同名不同代码。'}
                else:
                    raise AssistantToolError('instrument_not_found', '当前来源未找到用户指定代码与资产类型的标的，不能改选同名其他代码。')
            if result.get('requires_clarification'):
                state['ambiguous_ids'].update(match['instrument_id'] for match in result.get('matches', [])
                                              if isinstance(match, dict) and isinstance(match.get('instrument_id'), str))
            return result
        if args['instrument_id'] in state['ambiguous_ids']:
            raise AssistantToolError('needs_clarification', '标的代码或名称存在多个候选，请先请用户确认具体标的')
        result = market.get_quote(**args)
        guard()
        if not isinstance(result, dict) or result.get('ok') is not True:
            return result if isinstance(result, dict) else {'ok': False, 'error': {'code': 'provider_error', 'message': '行情返回格式错误'}}
        quote = _trusted_quote(result, args['instrument_id'])
        state['quotes'] = [old for old in state['quotes'] if old['instrument_id'] != quote['instrument_id']]
        state['quotes'].append(quote)
        return {'ok': True, 'quote': quote}
    except AssistantToolError as error:
        return {'ok': False, 'error': {'code': error.code, 'message': error.message}}
    except Exception as error:
        # 取消和总超时必须交给runner终态守卫，不能转换成可忽略的工具失败。
        from ..agent.runner import JobCancelled, JobTimeout
        if isinstance(error, (JobCancelled, JobTimeout)):
            raise
        return {'ok': False, 'error': {'code': getattr(error, 'code', 'provider_error'),
                                      'message': getattr(error, 'message', '工具查询失败，当前无法取得可核查数据')}}
