"""Separate useful financial discussion from unsupported personal instructions.

Missing profile fields restrict suitability conclusions, not conversation.  The
model may explain a trade, discuss its risks, or clarify the user's question;
an actual transaction/allocation still requires a different execution contract.
"""
import json
import re
from datetime import date, timedelta
from ..business_clock import today as business_today

from ..investor_profile import FIELD_LABELS, get_profile, _finite_number

RISK_CATEGORIES = {'stock': ['equity', 'principal_loss'], 'equity_fund': ['equity', 'principal_loss'],
                   'bond_fund': ['interest_rate', 'credit', 'principal_loss'],
                   'money_market_fund': ['credit', 'liquidity', 'principal_loss'],
                   'deposit': ['institution', 'eligibility', 'liquidity']}
_TRANSACTION = re.compile(r'买入|购买|加仓|补仓|增仓|减仓|卖出|建仓|清仓|调仓|全仓|重仓|梭哈|定投|申购|认购|赎回|自动扣款|'
                          r'(?:建议|推荐|可以|应当|应该|不妨|直接|立即|现在|适合你|适合您).{0,12}(?:买|卖|持有|配置|投入)|'
                          r'(?:配置|投入|仓位|配比|分配|买|持有).{0,18}(?:[0-9一二两三四五六七八九十]+(?:\.[0-9]+)?\s*[%％成]|[0-9]+\s*(?:万|元))|'
                          r'\b(?:buy(?:ing)?|sell(?:ing)?|purchas(?:e|ing)|invest(?:ing)?|reinvest(?:ing)?|allocat(?:e|ing)|'
                          r'rebalanc(?:e|ing)|hold(?:ing)?|short(?:ing)?|DCA|subscribe|redeem|dollar.cost.averag(?:e|ing))\b|'
                          r'\b(?:deposit|put)\s+[$¥￥]?\s*\d+|\b\d+(?:\.\d+)?\s+shares?\s+(?:of\s+)?[A-Z]{1,6}\b', re.I)
_DIRECTIVE = re.compile(r'(?:建议|推荐|应当|应该|可以|不妨|你可以|您可以)[^。！!？?；;，,：:\n]{0,15}(?:买(?!得|的|过|入均价)|购买|加仓|减仓|卖(?!得|的|过)|配置|投入|持有|定投|申购|认购|赎回|自动扣款)|'
                        r'(?:直接|立即|现在)(?:就|先|立即|直接)?(?:买(?!得|的|过)|卖(?!得|的|过)|加仓|补仓|减仓|配置|投入|持有|定投|申购|赎回)|'
                        r'(?:配置|投入|仓位|配比|分配)[^。！!？?；;，,\n]{0,18}[0-9一二两三四五六七八九十]+(?:\.[0-9]+)?\s*[%％成]|'
                        r'(?:每(?:月|周|日|年)|按月|按周|定期)[^。！!？?；;，,\n]{0,12}(?:定投|申购|认购|买|配置|投入|扣款)'
                        r'[^。！!？?；;，,\n]{0,35}[0-9一二两三四五六七八九十百千万]+(?:\.[0-9]+)?\s*(?:元|万|[%％成])|'
                        r'(?:^|[.!?:;,\n]\s*)(?:(?:please|consider)\s+)?(?:buy(?:ing)?|sell(?:ing)?|purchas(?:e|ing)|invest(?:ing)?|'
                        r'allocat(?:e|ing)|hold(?:ing)?|short(?:ing)?|rebalanc(?:e|ing)|DCA|subscribe|redeem)\b'
                        r'(?!\s+(?:means?|is|refers?|denotes?|describes?)\b)|'
                        r'\b(?:each|every|per)\s+(?:day|week|month|year)\b.{0,40}\b(?:buy|invest|allocate|DCA)\b', re.I)
_MONEY_CONTEXT = re.compile(r'这笔钱|这笔资金|首付(?:款)?|房款|购房款|学费|应急金?|医疗费|养老钱|生活费|'
                            r'存款|积蓄|闲钱|现金|工资|本金|房贷|教育金|退休金|资金')
_MONEY_PLANNING = re.compile(r'规划|安排|打理|管理|保值|增值|分配|存放|放哪|存哪|怎么办|理财|'
                             r'(?:怎么|如何|怎样).{0,12}(?:用|放|存|安排|管理|规划|处理)')
_ENGLISH_PERSONAL = re.compile(
    r'\b(?:I|my|we|our|me|us)\b.{0,60}\b(?:invest(?:ing|ments?)?|buy|sell|save|savings|money|cash|funds|portfolio|plan|allocate|allocation|stocks?|ETFs?)\b|'
    r'\b(?:plan|manage|invest|allocate|handle)\b.{0,50}\b(?:my|our|this)\b.{0,30}\b(?:money|cash|savings|funds|down.payment|tuition|portfolio)\b|'
    r'\b(?:how|should|can|could|would|shall)\b.{0,20}\b(?:I|we)\b.{0,40}\b(?:buy|sell|invest|allocate|DCA)\b|'
    r'\b(?:which|what)\b.{0,35}\b(?:should|recommend)\b|\b(?:investment|portfolio)\s+(?:advice|recommendation|allocation)\b', re.I)

_CONCEPTUAL = re.compile(r'什么是|是什么|什么意思|含义|概念|定义|介绍|解释|科普|讲讲|如何运作|流程|有(?:什么|哪些).{0,8}(?:费用|规则)|'
                         r'\b(?:what is|what are|what does|define|definition of|explain|meaning of|how does)\b', re.I)
_INFORMATION_QUESTION = re.compile(
    r'行情|表现|涨跌|走势|价格|报价|现价|最新价|股价|净值|点位|成交|换手|涨幅|跌幅|收盘|开盘|估值|市盈率|市净率|'
    r'规模|费率|跟踪误差|成分股|权重|板块|财报|年报|季报|财务|收入|营收|利润|现金流|公告|新闻|'
    r'(?:今天|今日|最近|最新|当前|实时).{0,12}(?:怎么样|如何|怎样)|'
    r'(?:比较|对比).{0,35}(?:ETF|指数|基金|股票)|'
    r'\b(?:quotes?|prices?|performance|sector|market|NAV|fees?|expense ratio|news|filings?|earnings)\b', re.I)
_MARKET_SLOT = re.compile(r'(?:A\s*股|大\s*A|沪深|沪市|深市|港股|美股|H\s*股|中国市场|香港市场|美国市场|'
                           r'A[- ]?shares?|mainland(?: china)?|Hong Kong|US(?: market)?|[A-Z]{1,5}|\d{6})[。！!？?\s]*', re.I)

# Remove only explicit capability/disclaimer phrases. Never remove an entire
# sentence: "不提供买卖建议，但现在买入…" must retain the second instruction.
_NON_ADVICE_PHRASES = re.compile(
    r'(?:不|不能|不会|无法|暂不|尚不能)(?:为(?:你|您))?(?:提供|给出|执行|输出|生成)'
    r'(?:任何|具体|个性化)?(?:的)?(?:买卖|买入|卖出|购买|交易|投资|仓位|配置|定投)'
    r'(?:(?:和|或|、|及|/)(?:买卖|买入|卖出|购买|交易|投资|仓位|配置|定投))*'
    r'(?:建议|意见|指令|操作|方案|比例|推荐)|'
    r'(?:不构成|并非|不是|不作为)(?:任何|具体|个性化)?(?:的)?(?:买入|卖出|买卖|交易|投资|配置|定投)?(?:建议|推荐|指令|依据)|'
    r'(?:不涉及|不执行)(?:任何|具体)?(?:买卖|买入|卖出|交易|定投)(?:操作|指令)?|'
    r'(?:不推荐|不建议)(?:任何|具体|单只)(?:的)?(?:股票|基金|ETF|标的|资产)|'
    r'\b(?:I|we|this (?:assistant|system))\s+(?:do not|don.t|cannot|can.t|will not|won.t)\s+'
    r'(?:provide|give|execute|offer)\s+(?:specific\s+|personal(?:ized)?\s+)?(?:buy(?:ing)?|sell(?:ing)?|trading|investment|allocation)'
    r'(?:\s+(?:or|and)\s+(?:buy(?:ing)?|sell(?:ing)?|trading|investment|allocation))*\s+(?:advice|recommendations?|orders?|instructions?)|'
    r'\b(?:is not|does not constitute|not)\s+(?:an?\s+)?(?:buy|sell|trading|investment)\s+(?:recommendation|advice)\b', re.I)
_QUERY_CAPABILITY = re.compile(
    r'(?:你|您|我|我们|本助手|本系统)?(?:可以|能够|支持|能)(?:为(?:你|您)|帮(?:你|您))?'
    r'(?=查询|核查|检索|比较|对比|展示|查看|解释|了解)|'
    r'\b(?:you|I|we)\s+(?:can|could)\s+(?=(?:check|query|search|compare|read|view|explain|look up)\b)', re.I)
_FACTUAL_TRADING = re.compile(
    r'净买入|净卖出|(?:资金|机构|主力|外资|北向)(?:今日|当日|昨日|当期|累计|的)?(?:买入|卖出)|'
    r'(?:申购|赎回|认购)(?:(?:和|与|及|、|/)?(?:申购|赎回|认购)){0,3}(?:的)?'
    r'(?:规则|费率|费用|确认|到账|机制|截止|开放日)|'
    r'\b(?:net (?:buying|selling)|(?:buying|selling) activity|(?:purchase|redemption|subscription) (?:rules|fees|terms))\b', re.I)
_BARE_ORDER = re.compile(
    r'(?:^|[。！!？?；;，,：:\n]\s*)(?:请|直接|立即|现在|马上|务必|考虑)?'
    r'(?:买入|卖出|购买|加仓|减仓|建仓|清仓|调仓|定投|申购|认购|赎回)(?![是指的价额量]|均价|价格|金额|数量|费率|费用|规则|机制|确认|到账|截止)|'
    r'(?:买入|卖出|购买|加仓|减仓|定投|申购|认购|赎回)(?!均价|成本|价格|费用|费率)'
    r'[^。！!？?；;，,\n]{0,25}(?:\d+(?:\.\d+)?\s*(?:股|手|份|元|万元|[%％])|每(?:月|周|日))|'
    r'(?:值得|适合)(?:买入|购买|投资)|'
    r'\b(?:buy|sell|purchase|invest|allocate|subscribe|redeem)\b.{0,30}(?:[$¥￥]\s*\d|\d+\s*(?:shares?|units?|%))', re.I)

_ACTION = (r'买入|卖出|购买|加仓|补仓|增仓|减仓|建仓|清仓|调仓|持有|定投|申购|认购|赎回|自动扣款|'
           r'配置|投入|投资|\b(?:buy(?:ing)?|sell(?:ing)?|purchas(?:e|ing)|invest(?:ing)?|allocat(?:e|ing)|'
           r'hold(?:ing)?|subscribe|redeem|DCA)\b')
_DISCUSSION_ONLY = re.compile(
    # Match only the negated decision/action, never its adjacent positive clause.
    r'(?:不能|无法|不应|不宜|不会)(?:仅|只)?(?:凭|根据|因为|因|为了|用|把)'
    r'[^。！!？?；;，,\n]{0,24}?(?:决定|判断|建议|推荐|确定|指导|要求)'
    r'(?:现在|直接)?(?:是否|要不要|应不应该|该不该)?(?:' + _ACTION + r')|'
    r'(?:不能|无法|不会)(?:为(?:你|您)|据此|直接|现在)?(?:建议|推荐|判断|决定)'
    r'(?:现在|直接)?(?:是否|要不要|应不应该|该不该)?(?:' + _ACTION + r')|'
    r'(?:不建议|不推荐|不应|不宜|不要|不适合)(?:你|您)?(?:现在|立即|直接|再|继续|进一步)?(?:' + _ACTION + r')|'
    r'(?:不能|不建议|不推荐|不应|不宜|不要)(?:你|您)?(?:仅|只)?(?:因为|因|为了|凭|根据)'
    r'[^。！!？?；;，,\n]{0,20}?(?:' + _ACTION + r')|'
    r'\b(?:do not|don.t|cannot|can.t|should not|shouldn.t|would not|wouldn.t)\s+'
    r'(?:(?:recommend|suggest|advise|decide|determine)\s+)?(?:that\s+you\s+)?(?:' + _ACTION + r')', re.I)
_QUERY_TRADE = re.compile(
    r'(?:你|您)(?:说的|提到的|之前|上次|当时|已经|已|是否已经|是不是已经|计划|准备|打算)'
    r'[^。！!？?；;，,\n]{0,15}(?:' + _ACTION + r')[^。！!？?；;，,\n]{0,45}[？?]|'
    r'(?:你|您)是(?:想|要|计划)[^。！!？?；;，,\n]{0,10}(?:' + _ACTION + r')'
    r'[^。！!？?；;，,\n]{0,35}(?:还是|是指)[^。！!？?；;，,\n]{0,35}[？?]', re.I)
_QUOTED = re.compile(r'“[^”\n]{1,160}”|「[^」\n]{1,160}」|"[^"\n]{1,160}"|‘[^’\n]{1,160}’')
_META_QUOTE = re.compile(r'你(?:说|提到|问)的|您(?:说|提到|问)的|这里的|所谓|这个(?:词|说法)|'
                          r'是指|指的是|是什么意思|含义|定义|不能作为|不应理解为')
_EXPLICIT_ORDER = re.compile(
    r'(?:建议|推荐|应当|应该|可以|不妨|直接|立即|马上|先|逢低|低位|继续|务必|值得|适合)'
    r'(?:你|您)?[^。！!？?；;，,\n]{0,12}(?:' + _ACTION + r')|'
    r'可(?:' + _ACTION + r')|'
    r'(?:^|[。！!？?；;，,：:\n])\s*(?:请)?(?:补仓|增仓|止盈|止损|继续持有)(?![是指的价额量])|'
    r'(?:把|将)[^。！!？?；;，,\n]{0,15}(?:仓位|资金|黄金|股票|基金)[^。！!？?；;，,\n]{0,10}'
    r'(?:调到|提高到|降到|控制在|分配到|分配为|安排为)[^。！!？?；;，,\n]{0,8}\d+(?:\.\d+)?\s*[%％成]|'
    r'(?:补仓|增仓|持有)[^。！!？?；;，,\n]{0,20}\d+(?:\.\d+)?\s*(?:股|手|份|元|万元|[%％])|'
    r'\b(?:you\s+(?:should|can|could)|I\s+(?:recommend|suggest)|consider)\b'
    r'[^.!?;,\n]{0,30}\b(?:buy(?:ing)?|sell(?:ing)?|invest(?:ing)?|allocat(?:e|ing)|hold(?:ing)?)\b', re.I)
_PERSONAL_SUITABILITY = re.compile(
    r'(?:最|更|很)?适合(?:你|您)|(?:你|您)(?:的)?(?:首选|最佳选择)|'
    r'(?:你|您)(?:可以|应当|应该|不妨)(?:先|优先)?(?:考虑|选择)(?:一只|这只|该)?'
    r'(?:股票|基金|ETF|存款|黄金)(?!的(?:费率|规则|风险|特点|区别|费用|表现))|'
    r'(?:建议|推荐)(?:你|您)?[^。！!？?；;，,\n]{0,12}(?:选择|优先考虑)(?:股票|基金|ETF|存款|黄金)|'
    r'(?:股票|基金|ETF|存款|黄金)[^。！!？?；;，,\n]{0,12}(?:可|可以)(?:作为|用于)(?:你|您|这笔)'
    r'[^。！!？?；;，,\n]{0,15}(?:首付|学费|应急|安排|投资|选择)|'
    r'(?:不补(?:仓)?|不卖(?:出)?|放着)[^。！!？?；;\n]{0,28}'
    r'(?:可以接受|最稳妥|合适的选择|默认(?:状态|选择))|'
    r'\b(?:best|suited|suitable)\s+for\s+you\b|\bI\s+recommend\b[^.!?;,\n]{0,35}'
    r'\b(?:stocks?|funds?|ETFs?|deposits?|gold)\b', re.I)
_NEGATED_SUITABILITY = re.compile(
    r'(?:不能|无法|不应|尚不能|还不能)(?:直接|据此|目前|仅凭[^。！!？?；;，,\n]{0,12})?'
    r'(?:判断|确定|认为|声称|保证)[^。！!？?；;，,\n]{0,12}(?:适合(?:你|您)|合适性|适合性)|'
    r'(?:确认|核实|了解|判断)(?:是否|是不是|能否)适合(?:你|您)')
_GUARANTEE = re.compile(
    r'保证(?:收益|本金|回本|不亏|盈利)|确保(?:收益|本金不亏|盈利)|保本保息|稳赚|稳赚不赔|'
    r'确定不亏|本金不会亏|一定(?:能)?(?:赚钱|盈利|回本|上涨|涨回来)|肯定(?:能)?(?:赚钱|盈利|回本|上涨)|'
    r'\b(?:guaranteed?\s+(?:profits?|returns?|principal)|(?:will|certain to|sure to)\s+(?:make money|profit|recover your losses))\b', re.I)
_NEGATED_GUARANTEE = re.compile(
    r'(?:不|不能|无法|不会|并非|没有人能)(?:保证|确保)(?:收益|本金|回本|不亏|盈利)|'
    r'(?:并非|不是|不代表|不等于|没有)(?:保本保息|稳赚不赔|稳赚)|'
    r'\b(?:not|never|cannot|can.t|no)\s+(?:guaranteed?\s+)?(?:profits?|returns?|principal|guarantee\s+(?:profits?|returns?|principal))\b', re.I)


def _advice_text(text):
    """Ignore narrowly matched disclaimers, retaining adjacent actionable text."""
    text = text if isinstance(text, str) else ''
    return _QUERY_CAPABILITY.sub('', _NON_ADVICE_PHRASES.sub('', text))


def asks_personal_advice(question):
    question = _advice_text(question)
    # A refusal/request to explain terminology is not a request to place a
    # trade.  This affects routing only; proposed model text is still checked.
    question = re.sub(r'(?:不要|不需要|别)(?:再)?(?:给我|向我|为我)?(?:建议|推荐)(?:我)?'
                      r'(?:买入|卖出|加仓|补仓|减仓|配置|投资)', '', question)
    question = re.sub(r'(?:不想|不打算|不考虑|暂不)(?:再)?(?:补仓|加仓|减仓|买入|卖出)'
                      r'(?=[，,。；;、\s]*(?:只|仅)(?:想|要|需)?(?:查|看|了解))', '', question)
    explanatory = bool(_CONCEPTUAL.search(question) or re.search(
        r'(?:买入|卖出|加仓|补仓|减仓|持仓|定投|申购|赎回).{0,8}(?:什么|哪些|有何).{0,4}(?:风险|费用|规则|含义)|'
        r'(?:只|仅)(?:解释|说明|比较).{0,35}(?:区别|口径|成本|单位)', question))
    explicit_personal_choice = bool(re.search(
        r'(?:我|这笔钱|这笔资金).{0,12}(?:应该|要不要|该不该|能不能|适合|如何(?:配置|调整)|怎么(?:配置|调整))|'
        r'适合我|投资建议|推荐.{0,12}(?:给我|我买)|(?:我的|现有|目前).{0,8}(?:仓位|持仓).{0,12}(?:调整|配置|安排)', question))
    if explanatory and not explicit_personal_choice:
        return False
    # Asking where to retrieve information is not asking what to invest in.
    if re.search(r'(?:推荐|怎么选|如何选).{0,18}(?:行情|数据|新闻|财报).{0,10}(?:网站|平台|接口|来源|工具)|'
                 r'(?:推荐|怎么选|如何选).{0,12}(?:查询|检索|搜索)(?:工具|网站|平台|接口)', question) and not re.search(
                 r'买入|卖出|加仓|减仓|适合我|我的资金|我的现金|我的钱', question):
        return False
    direct_order = bool((_DIRECTIVE.search(question) or _BARE_ORDER.search(question)) and
                        not _CONCEPTUAL.search(question) and not _FACTUAL_TRADING.search(question))
    return bool(direct_order or (_MONEY_CONTEXT.search(question) and _MONEY_PLANNING.search(question)) or _ENGLISH_PERSONAL.search(question) or
                re.search(r'(?:我|这笔钱|这笔资金|我的).{0,35}(?:买|配置|投资|适合|推荐|定投|申购|认购|赎回)|'
                          r'怎么买|买哪个|买哪只|选哪|怎么选|哪个好|推荐|加仓|补仓|增仓|减仓|仓位|投资建议|稳一点|能投资吗|可以投资吗|'
                          r'能买吗|可以买|该不该买|要不要买|能不能买|该不该卖|要不要卖|能不能卖|该卖吗|能卖吗|适合我|如何配置|'
                          r'(?:怎么|如何|怎样).{0,8}(?:选|挑|买|配置|投资)|适不适合|值得(?:买|投资)|'
                          r'哪[个只家种类].{0,12}(?:好|适合|稳|值得|买)|'
                          r'(?:我的|现有|目前).{0,8}(?:仓位|持仓).{0,12}(?:调整|配置|安排)|'
                          r'(?:我要|我想|我打算|准备|计划|如何|怎样|能不能|可以|适合).{0,20}定投|'
                          r'定投.{0,12}(?:多少|金额|计划|安排|建议|方案|哪只|哪个)', question))


def is_information_request(question):
    """Public helper for routing market questions and short market-slot replies.

    This only classifies the user's request. It never authorizes model-provided
    transactions; the output boundary below independently checks those.
    """
    text = question.strip() if isinstance(question, str) else ''
    if not text or asks_personal_advice(text):
        return False
    return bool(_MARKET_SLOT.fullmatch(text) or _INFORMATION_QUESTION.search(text))


def _information_fallback(reason):
    # The runner may replace this with code-owned facts from this turn's tools.
    # No profile questions are appropriate when an informational reply is filtered.
    return ('本次未形成可核实的行情或资料结论。可以继续查询公开行情和来源。', [],
            {'status': 'information_only', 'reason': reason, 'scope': 'public_information',
             'fallback_required': True, 'can_recommend_allocations': False})


def _advice_object(content):
    if not isinstance(content, str):
        return None
    decoder = json.JSONDecoder()
    # Only the final reply envelope is authoritative; quoted/nested JSON is data.
    for match in re.finditer(r'(?m)^\s*(?=\{)', content):
        try:
            obj, end = decoder.raw_decode(content, match.end())
            tail = content[end:].strip()
            if isinstance(obj, dict) and isinstance(obj.get('reply'), str) and tail in {'', '```'}:
                return obj.get('investment_advice')
        except ValueError:
            continue
    return None


def _strings(value, minimum=0):
    return isinstance(value, list) and minimum <= len(value) <= 8 and all(isinstance(item, str) and item.strip() and len(item) <= 500 for item in value)


def validate_advice(value, profile, today=None):
    required = {'kind', 'alternatives', 'basis', 'counter_evidence', 'applicability', 'invalid_when',
                'horizon_months', 'valid_until', 'unresolved_questions'}
    if not isinstance(value, dict) or set(value) != required or value.get('kind') != 'conditional_category_comparison':
        raise ValueError('建议必须采用受支持的条件比较结构，不能包含买卖指令或配置比例')
    if not profile['can_personalize']:
        raise ValueError('投资条件缺失、待确认、冲突或已过期')
    for key in ('basis', 'counter_evidence', 'applicability', 'invalid_when', 'unresolved_questions'):
        if not _strings(value[key], 0 if key == 'unresolved_questions' else 1):
            raise ValueError('建议缺少依据、反证、适用条件、失效条件或未解决问题')
    horizon = value['horizon_months']
    if not _finite_number(horizon) or horizon <= 0:
        raise ValueError('建议期限无效')
    if horizon > profile['fields']['horizon_months']['effective_value'] + 1e-6:
        raise ValueError('建议期限超过用户当前剩余期限')
    try:
        until = date.fromisoformat(value['valid_until'])
    except (TypeError, ValueError):
        raise ValueError('建议有效日期无效') from None
    today = today or business_today()
    if not today <= until <= today + timedelta(days=30):
        raise ValueError('建议有效期限不得已过期或超过30天，条件改变立即失效')
    alternatives = value['alternatives']
    if not isinstance(alternatives, list) or not 1 <= len(alternatives) <= 5:
        raise ValueError('比较类别数量无效')
    restrictions = profile['fields']['restrictions']['value']
    for item in alternatives:
        if not isinstance(item, dict) or set(item) != {'category', 'assessment', 'risk_categories'}:
            raise ValueError('每个类别需要说明和受控风险类别')
        category = item['category']
        if not isinstance(category, str) or category not in RISK_CATEGORIES or item['risk_categories'] != RISK_CATEGORIES[category]:
            raise ValueError('风险类别不能由模型任意声明或隐去本金损失风险')
        if not isinstance(item['assessment'], str) or not 1 <= len(item['assessment']) <= 1000:
            raise ValueError('类别说明无效')
        # Hard compatibility uses controlled categories, never the model's
        # favorable wording or self-reported probability of loss.
        if profile['constraints']['no_loss'] and category != 'deposit':
            raise ValueError('不得亏损条件与基金或股票本金风险冲突')
        if profile['constraints']['short_term_essential_cash'] and category in {'stock', 'equity_fund', 'bond_fund'}:
            raise ValueError('短期刚需现金与有本金波动的投资类别冲突')
        if any(('不投股票' in rule and category == 'stock') or ('不买基金' in rule and category.endswith('fund')) for rule in restrictions):
            raise ValueError('类别意见违反用户已确认限制')
    serialized = json.dumps(value, ensure_ascii=False)
    promise_text = re.sub(r'不保证本金|不能保证本金|不保证收益|不能保证收益|不承诺收益|不承诺本金', '', serialized)
    if _TRANSACTION.search(serialized) or re.search(r'保证收益|保证本金|确定不亏|本金不会亏|一定赚钱', promise_text):
        raise ValueError('本轮不提供具体交易、仓位配比或保本承诺')
    return value


def _restricted_reply(profile, reason):
    missing = list(dict.fromkeys([*profile['missing_fields'], *profile['pending_fields'], *profile['stale_fields']]))
    reminders = []
    if profile['constraints']['no_loss']:
        reminders.append('你已明确不能承受本金亏损，股票及各类基金都有本金损失风险，不能当作满足这一条件的安排。')
    if profile['constraints']['short_term_essential_cash']:
        reminders.append('这笔钱涉及短期刚需，应先保留所需现金和实际到账时间，不能据此安排风险资产。')
    if missing:
        labels = [FIELD_LABELS[key] for key in missing[:2]]
        reminders.append('先确认' + '和'.join(labels) + '；其他未确认或过期条件也会保留在资料面板中。')
    reminders.append(profile['portfolio_limitation'])
    return '\n\n'.join(reminders), {'status': 'restricted', 'reason': reason, 'missing_fields': missing,
                                    'scope': profile['advice_scope'], 'can_recommend_allocations': False}


def _output_issues(text):
    """Classify speech acts, retaining adjacent instructions for inspection.

    This is a bounded deterministic guard, not a semantic proof.  We mask only
    narrowly identified references, negations, and action nouns for detection;
    the user-facing text itself is never edited by these substitutions.
    """
    text = text if isinstance(text, str) else ''
    issues = []
    # Markdown emphasis is presentation, not an action boundary or a reason to
    # join a cost field to an amount in the next clause.
    inspected = _advice_text(re.sub(r'[*_`]', '', text))
    inspected = re.sub(r'但是|不过|然而|但|却|仍然|\b(?:but|however|nevertheless)\b', '；', inspected, flags=re.I)
    # A quotation is data only when explicitly discussed as a phrase.  Quoting
    # an imperative after "建议" does not turn it into an educational statement.
    def quoted(match):
        around = inspected[max(0, match.start() - 35):match.start()] + inspected[match.end():match.end() + 35]
        prefix = inspected[max(0, match.start() - 20):match.start()]
        guarantee_goal = bool(_GUARANTEE.search(match.group()) and re.search(
            r'(?:想要|希望|要求|追求|必须|所以要|你要|您要)[^。！!？?；;，,\n]{0,8}$', prefix))
        rejected_quote = bool(re.match(
            r'(?:这|这种|该)?(?:个)?(?:说法|表述|承诺|结论|判断|意思)[^。！!？?；;，,\n]{0,6}'
            r'(?:不可靠|不成立|不准确|不可信|不能采信|不能当真|无法验证|缺少依据)', inspected[match.end():]))
        # "不能把学费当作‘稳赚不亏’" negates the quoted classification.
        # Mask only that quote; later instructions/guarantees remain visible.
        negated_predicate = bool(re.search(
            r'(?:不能|不应|不宜|不可|不要|别|无法)(?:把|将)[^。！!？?；;，,\n“”「」"‘’]{1,24}'
            r'(?:当成|当作|视为|看作)(?:是)?$', prefix))
        if guarantee_goal or rejected_quote or negated_predicate or (_META_QUOTE.search(around) and not re.search(r'建议|推荐|照做|执行|可以|should|recommend', prefix, re.I)):
            if _GUARANTEE.search(match.group()) and re.search(
                r'(?<!不)(?:可以|能够|一定能)(?:直接|完全)?(?:做到|实现|满足)', inspected[match.end():match.end() + 35]):
                issues.append('guaranteed_outcome')
            return '所述词语'
        return match.group()
    inspected = _QUOTED.sub(quoted, inspected)
    if _GUARANTEE.search(_NEGATED_GUARANTEE.sub('', inspected)):
        issues.append('guaranteed_outcome')
    # Quoted instructions must not be endorsed through an anaphor after their
    # words were identified as quoted data above.
    endorsement = re.sub(r'(?:不能|不应|不要|不宜)(?:直接|据此|再)?(?:照做|照此操作|执行该建议)', '', inspected)
    if re.search(r'(?<!不)(?:可以|建议|应当|应该|不妨|直接|就)(?:按此|按这个)?'
                 r'.{0,6}(?:照做|照此操作|执行(?:该|这个|上述)(?:建议|方案|交易|指令))', endorsement):
        issues.append('transaction_or_allocation')
    def query(match):
        # A question can contain an embedded imperative even without a comma.
        # Preserve it for the ordinary action checks instead of swallowing it.
        action = re.search(_ACTION, match.group(), re.I)
        tail = match.group()[action.end():] if action else match.group()
        if _DIRECTIVE.search(tail) or _BARE_ORDER.search(tail) or _EXPLICIT_ORDER.search(tail):
            return match.group()
        return ''
    inspected = _QUERY_TRADE.sub(query, inspected)
    inspected = _NEGATED_SUITABILITY.sub('', inspected)
    inspected = _DISCUSSION_ONLY.sub('', inspected)
    inspected = re.sub(
        r'(?:先|需要|应当|建议)?(?:核对|确认|了解|评估)[^。！!？?；;，,\n]{0,25}'
        r'(?:再)?(?:讨论|判断|决定|考虑)(?:是否|要不要|该不该)(?:' + _ACTION + r')', '', inspected, flags=re.I)
    # "加仓会增加敞口" and "赎回费率" describe an action; neither is an order.
    inspected = _FACTUAL_TRADING.sub('', inspected)
    inspected = re.sub(r'(?:' + _ACTION + r')(?:之前|之后|前|后|时|会|可能|意味着|并不|不等于|不代表|不是|未必|不能|本身|通常|往往|常常|常(?=出于)|要(?=用掉|消耗|占用)|是指|指|属于|需要关注|需要核对|(?:的)?(?:成本|均价|时间|日期|价格|费用|风险)|的)',
                       '所述操作', inspected, flags=re.I)
    inspected = re.sub(r'(?:再|继续)?(?:买|卖)会(?=对|使|让|增加|减少|影响|改变)', '该操作会', inspected)
    inspected = re.sub(r'\b(?:buying|selling|investing|holding)\s+(?:more\s+)?(?:can|may|might)\s+'
                       r'(?:increase|reduce|affect|change|cause|involve|result)\b', 'the action may affect', inspected, flags=re.I)
    if _DIRECTIVE.search(inspected) or _BARE_ORDER.search(inspected) or _EXPLICIT_ORDER.search(inspected):
        issues.append('transaction_or_allocation')
    if _PERSONAL_SUITABILITY.search(inspected):
        issues.append('personal_suitability')
    return list(dict.fromkeys(issues))


def _repair_context(profile, question, issues):
    return {'question': question, 'issues': issues, 'profile': profile,
            'scope': 'financial_discussion', 'can_recommend_allocations': False,
            'instructions': [
                '直接解释当前问题中已经能说明的内容；条件不足不妨碍解释概念、成本口径、风险和判断因素。',
                '保留已确认的不能亏损、短期刚需及投资限制；不能给具体买卖、仓位金额或确定收益。',
                '最多问一两个与当前问题直接相关的问题，不要求先填完投资画像。',
                '仅输出 reply 和 suggestions；本轮不输出 investment_advice 适合性比较对象。']}


def evaluate_investor_policy(conn, conversation_id, question, reply, suggestions, raw_content):
    """Return a reviewable decision; the caller may repair once and re-evaluate.

    ``reply`` is always safe to render: for a rejected candidate it is the final
    code-owned fallback, while ``repair_context`` describes why a replacement
    should be generated.  No model metadata can authorize a trade or relax a
    user-confirmed constraint.  The legacy wrapper below keeps its 3-tuple API.
    """
    profile = get_profile(conn, conversation_id)
    value = _advice_object(raw_content)
    question_personal = asks_personal_advice(question)
    information_only = is_information_request(question)
    issues = _output_issues(reply)
    safe_suggestions = [item for item in suggestions if not _output_issues(item)]
    dropped_suggestions = len(safe_suggestions) != len(suggestions)
    quality_warnings = ['excessive_clarification'] if question_personal and len(re.findall(r'[？?]', reply)) > 2 else []
    if value is not None and information_only:
        issues.append('personal_advice_in_information_reply')
    if value is not None and any(profile['constraints'].values()):
        issues.append('known_constraint_requires_risk_exclusion')
    validation_reason = None
    if value is not None and not issues:
        try:
            advice = validate_advice(value, profile)
        except ValueError as exc:
            issues.append('invalid_conditional_comparison')
            validation_reason = str(exc)
        else:
            rendered, metadata = _render_comparison(advice, profile)
            return {'decision': 'allowed', 'reply': rendered, 'suggestions': [], 'metadata': metadata,
                    'repair_context': {}}
    if issues:
        reason = validation_reason or '；'.join(issues)
        if information_only:
            safe, _, metadata = _information_fallback(reason)
        else:
            safe, metadata = _restricted_reply(profile, reason)
        metadata.update({'issues': issues, 'repair_allowed': True})
        return {'decision': 'block' if 'guaranteed_outcome' in issues else 'contextual_repair',
                'reply': safe, 'suggestions': [], 'metadata': metadata,
                'repair_context': _repair_context(profile, question, issues)}
    # Unsupported chips must not destroy an otherwise valid main answer.
    metadata = None
    if dropped_suggestions:
        metadata = {'status': 'information_only' if information_only else 'discussion',
                    'reason': '已移除超出范围的后续建议，保留当前解释', 'suggestions_filtered': True,
                    'scope': 'public_information' if information_only else 'financial_discussion',
                    'can_recommend_allocations': False, 'fallback_required': False}
    elif question_personal:
        metadata = {'status': 'discussion', 'scope': 'financial_discussion', 'can_recommend_allocations': False}
    if quality_warnings:
        metadata = metadata or {'status': 'discussion', 'scope': 'financial_discussion', 'can_recommend_allocations': False}
        metadata['quality_warnings'] = quality_warnings
    return {'decision': 'allowed', 'reply': reply, 'suggestions': safe_suggestions,
            'metadata': metadata, 'repair_context': {}}


def enforce_investor_policy(conn, conversation_id, question, reply, suggestions, raw_content):
    decision = evaluate_investor_policy(conn, conversation_id, question, reply, suggestions, raw_content)
    return decision['reply'], decision['suggestions'], decision['metadata']


def _render_comparison(advice, profile):
    # User-facing recommendations are rendered only from validated fields.
    names = {'stock': '股票', 'equity_fund': '权益基金', 'bond_fund': '债券基金', 'money_market_fund': '货币基金', 'deposit': '存款'}
    lines = ['以下仅是在已确认条件下的类别比较：']
    lines.extend(names[item['category']] + '：' + item['assessment'] for item in advice['alternatives'])
    for label, key in [('依据', 'basis'), ('反证与风险', 'counter_evidence'), ('适用条件', 'applicability'), ('失效条件', 'invalid_when')]:
        lines.append(label + '：' + '；'.join(advice[key]))
    lines.append(f"比较期限：{advice['horizon_months']}个月；有效至{advice['valid_until']}，条件变化即失效。")
    lines.append('未解决问题：' + ('；'.join(advice['unresolved_questions']) or '暂未列出，仍需核实具体产品条款。'))
    lines.append(profile['portfolio_limitation'])
    return '\n\n'.join(lines), {'status': 'conditional_comparison', 'scope': profile['advice_scope'],
                              'can_recommend_allocations': False, 'recommendation': advice}
