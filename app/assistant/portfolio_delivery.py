"""Render current backend account receipts without accepting model paraphrases.

The input is supplied by portfolio tools/local persistence, never by the model's
reply JSON. Account amounts are user-declared records, not verified live assets.
"""
from decimal import Decimal, InvalidOperation
from datetime import date
import html
import re

from ..portfolio_service import review_is_stale


_CAPABILITIES = {
    'snapshot_analysis': '已录入资产快照',
    'fund_monitoring': '基金披露净值',
    'target_rebalance': '与自设目标比较',
    'account_drawdown': '账户历史回撤',
    'trade_sizing': '交易金额测算',
    'fund_trends': '基金历史净值趋势',
}


def _text(value, limit=200):
    if not isinstance(value, str):
        return ''
    value = re.sub(r'\s+', ' ', value).strip()[:limit]
    # User-entered names are data, including Markdown/link/HTML syntax.
    value = html.escape(value, quote=False)
    return re.sub(r'([\\`*_{}\[\]()#!|])', r'\\\1', value)


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)) or len(str(value)) > 40:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and 0 <= number <= Decimal('1000000000000') else None


def _money(value):
    return f'{value:,.2f} 元' if value is not None else '未录入'


def _entries(value, limit=8, text_limit=180):
    return [_text(entry, text_limit) for entry in value[:limit]
            if isinstance(entry, str) and entry.strip()] if isinstance(value, list) else []


def _trend_summary(trend):
    if not isinstance(trend, dict) or trend.get('status') != 'available':
        return ''
    latest = trend.get('latest_date')
    try:
        if not isinstance(latest, str) or date.fromisoformat(latest).isoformat() != latest:
            return ''
    except ValueError:
        return ''
    metrics = []
    for key, label in (('return_20d', '近 20 个披露期变化'), ('return_60d', '近 60 个披露期变化'),
                       ('ma20_gap_percent', '相对 20 期均线'), ('ma60_gap_percent', '相对 60 期均线')):
        value = trend.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 40:
            continue
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            continue
        if number.is_finite() and abs(number) <= 1_000_000:
            metrics.append(f'{label} {number:+.2f}%')
    if not metrics:
        return ''
    return (f'趋势数据截至 {latest}：' + '；'.join(metrics)
            + '。按来源披露的日增长率串联计算，不是账户收益或今日涨跌。')


def _priorities(review):
    """Only the saved review can supply actions, reasons and change conditions."""
    priorities = review.get('priorities')
    if not isinstance(priorities, list):
        return [], 0
    lines, count = [], 0
    for priority in priorities[:8]:
        if not isinstance(priority, dict):
            continue
        title = _text(priority.get('title'), 120)
        if not title:
            continue
        count += 1
        lines.append(f'{count}. {title}')
        summary = _text(priority.get('summary'), 350)
        if summary:
            lines.append(f'   原因：{summary}')
        evidence = _entries(priority.get('evidence'), limit=5, text_limit=250)
        if evidence:
            lines.append('   依据：' + '；'.join(evidence))
        next_step = _text(priority.get('next_step'), 350)
        if next_step:
            lines.append(f'   怎么做：{next_step}')
        trigger = _text(priority.get('trigger'), 350)
        if trigger:
            lines.append(f'   什么情况下调整：{trigger}')
        codes = priority.get('scope_codes')
        if isinstance(codes, list):
            codes = [code for code in codes[:40] if isinstance(code, str) and re.fullmatch(r'[0-9]{6}', code)]
            if codes:
                lines.append('   涉及基金：' + '、'.join(codes))
    if count:
        lines = ['本次操作建议：', ''] + lines + ['']
    if len(priorities) > 8:
        lines.append(f'另有 {len(priorities) - 8} 组建议，请在账户页查看完整结果。')
    return lines, count


def render_portfolio_delivery(snapshot):
    account = snapshot.get('account') if isinstance(snapshot, dict) else None
    if not isinstance(account, dict):
        raise ValueError('账户交付缺少后端快照')
    revision = account.get('revision')
    if type(revision) is not int or revision < 0:
        raise ValueError('账户版本无效')
    review = snapshot.get('review')
    stale = snapshot.get('review_stale') is not False or review_is_stale(review, revision)
    metadata = {'version': 'portfolio-delivery-v1', 'method': 'deterministic_account_receipt',
                'scope': 'saved_account_and_monitoring', 'account_revision': revision,
                'review_id': snapshot.get('review_id'), 'review_stale': stale,
                'model_draft_accepted': False, 'full_task_completed': False,
                'execution_ready': False}
    if revision == 0:
        return ('还没有保存账户资料。在[我的账户](/portfolio)录入基金代码、名称和持有金额后，即可分析已有记录；日期、成本和资金条件可按需补充。', metadata)
    holdings = account.get('holdings')
    if not isinstance(holdings, list) or len(holdings) > 40:
        raise ValueError('账户持仓列表无效')
    cash = _amount(account.get('cash_amount'))
    values = [_amount(row.get('amount')) for row in holdings if isinstance(row, dict)]
    holdings_value = sum(values, Decimal(0)) if len(values) == len(holdings) and all(
        value is not None for value in values) else None
    total = cash + holdings_value if cash is not None and holdings_value is not None else None
    lines = [f'已读取你保存的账户记录（版本 {revision}）。金额为你录入的记录，不代表实时资产。',
             '', f'已录入基金金额合计：{_money(holdings_value)}；登记现金：{_money(cash)}；登记资产合计：{_money(total)}。']
    if cash is None:
        lines.append('现金尚未录入，暂不能计算完整账户合计。')
    valuation = (review.get('index_valuation') if isinstance(review, dict)
                 and review.get('account_revision') == revision else None)
    if isinstance(valuation, dict) and valuation.get('covered_count'):
        label = '已覆盖基金小计' if valuation.get('status') == 'partial' else '基金合计'
        lines.extend(['', f"按所选指数收盘估算（截至 {_text(valuation.get('valuation_date'), 10)}，"
                     f"覆盖 {valuation['covered_count']}/{len(holdings)} 只）：{label} "
                     f"{_money(_amount(valuation.get('covered_value')))}。"
                     '估算假设登记日后没有买卖、分红或资金进出，实际金额以基金披露净值和账户为准。'])
        estimate = _amount(valuation.get('estimated_account_value'))
        if estimate is not None:
            lines.append(f'含登记现金的账户估算合计：{_money(estimate)}。')
    holding_lines = []
    for row in holdings:
        if not isinstance(row, dict):
            raise ValueError('账户持仓记录无效')
        name, code = _text(row.get('name'), 100), _text(row.get('code'), 12)
        date = _text(row.get('nav_date'), 10) or '未录入'
        holding_lines.append(f"- {name}（{code}）：登记持有金额 {_money(_amount(row.get('amount')))}；金额所属日期：{date}。")
    if not holdings:
        holding_lines.append('尚未录入基金持仓。')
    lines.append('')
    if not isinstance(review, dict):
        lines.extend(holding_lines + [''])
        lines.append('尚未生成账户建议，请在账户页手动刷新。')
    elif stale:
        lines.extend(holding_lines + [''])
        generated = _text(review.get('as_of'), 40) or '时间未知'
        lines.append(f'最近建议生成于 {generated}，已过期或对应旧账户版本；请手动刷新，本次不沿用旧建议。')
    else:
        lines.append(f"本次分析时间：{_text(review.get('as_of'), 40)}。")
        lines.append(_text(review.get('summary'), 250))
        priorities, count = _priorities(review)
        metadata['priorities_delivered'] = count
        lines.extend([''] + priorities)
        capabilities = review.get('capabilities')
        if isinstance(capabilities, dict):
            metadata['analysis_capabilities'] = {key: capabilities[key] for key in _CAPABILITIES
                                               if type(capabilities.get(key)) is bool}
            available = [_CAPABILITIES[key] for key, enabled in metadata['analysis_capabilities'].items() if enabled]
            if available:
                lines.append('本次可分析：' + '、'.join(available) + '。')
        observations = review.get('account_observations')
        if isinstance(observations, list):
            lines.append('')
            for observation in observations[:8]:
                if isinstance(observation, str):
                    lines.append('- 账户观察：' + _text(observation, 250))
            if len(observations) > 8:
                lines.append('其余账户观察请在账户页展开查看。')
        lines.extend(['', '持仓记录：', ''] + holding_lines + ['', '逐基金建议与原因：', ''])
        items = review.get('items')
        items = items if isinstance(items, list) else []
        omitted = 0
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            name = _text(item.get('name'), 100)
            code = _text(item.get('code'), 12)
            decision = item.get('decision')
            decision = decision if isinstance(decision, dict) else {}
            title = _text(decision.get('title'), 160) or '暂不能判断买卖方向'
            block = [f'- {name}（{code}）：{title}。']
            summary = _text(decision.get('summary'), 350)
            if summary:
                block.append(f'  原因：{summary}')
            basis = _entries(decision.get('basis'), limit=5, text_limit=250)
            if basis:
                block.append('  依据：' + '；'.join(basis))
            next_step = _text(decision.get('next_step'), 350)
            if next_step:
                block.append(f'  怎么做：{next_step}')
            trigger = _text(decision.get('trigger'), 350)
            if trigger:
                block.append(f'  什么情况下调整：{trigger}')
            trend = _trend_summary(item.get('trend'))
            if trend:
                block.append('  ' + trend)
            # The saved decision is the authoritative conclusion. Older reasons
            # can describe a different fallback and must not override it.
            details = [('observations', '持仓与行情事实'), ('limitations', '数据限制')]
            if not decision:
                details.append(('reasons', '已有依据'))
            for key, label in details:
                entries = item.get(key)
                if isinstance(entries, list):
                    text = '；'.join(_text(entry, 180) for entry in entries[:8] if isinstance(entry, str))
                    if text:
                        block.append(f'  {label}：{text}。')
                    if len(entries) > 8:
                        block.append('  其余说明请在账户页展开查看。')
            if sum(len(line) + 1 for line in lines + block) > 15_000:
                omitted = len(items) - index
                break
            lines.extend(block)
        if omitted:
            lines.append(f'另有 {omitted} 项基金分析，请在账户页查看完整记录。')
    lines.extend(['', '历史净值趋势是辅助判断，未经收益回测验证；自选指数不等于基金的官方跟踪标的。实际申赎以销售平台显示的开放状态、截止时间及费用为准。以上不包含下单金额，也没有执行交易。',
                  '', '[打开我的账户，查看或手动刷新建议](/portfolio)'])
    return '\n'.join(lines), metadata
