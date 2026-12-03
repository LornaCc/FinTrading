"""Direct daily guidance from verified history and known account constraints.

The 20/60-period trend rule is transparent and unbacktested. It is not an order
engine; unknown fees or position dates prevent sizing, not all useful guidance.
"""
from collections import Counter
from decimal import Decimal, InvalidOperation

DECISION_SCOPE = 'daily_action_guidance'
STRATEGY = 'disclosed-growth-20-60-v1'


def _number(value):
    if value is None or isinstance(value, bool) or len(str(value)) > 50:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and abs(result) <= Decimal('1e16') else None


def enrich_decisions(review, account):
    items = review.get('items') or []
    cash, reserve = _number(account.get('cash_amount')), _number(account.get('liquidity_reserve'))
    horizon, risk = _number(account.get('horizon_months')), _number(account.get('max_loss_percent'))
    deficit = cash is not None and reserve is not None and cash < reserve
    priorities = []
    groups = {}
    for item in items:
        trend = item.get('trend') or {}
        valid = trend.get('status') == 'available' and item.get('fund_monitoring_available') is True
        evidence = []
        if valid:
            evidence.append(f'截至 {trend["latest_date"]}，按来源日增长率串联，近 20 个披露期变化 {trend["return_20d"]:+.2f}%，近 60 个披露期变化 {trend["return_60d"]:+.2f}%。')
            evidence.append(f'当前串联值相对 20 期均线 {trend["ma20_gap_percent"]:+.2f}%，相对 60 期均线 {trend["ma60_gap_percent"]:+.2f}%。')
        else:
            evidence.append(trend.get('reason') or '系统尚未取得可用于分析的历史披露数据。')
        weight, holding_weight = _number(item.get('weight')), _number(item.get('holding_weight'))
        if weight is not None:
            evidence.append(f'录入金额占含现金账户 {weight:.2f}%；这是持仓快照的占比。')
        elif holding_weight is not None:
            evidence.append(f'录入金额占基金部分 {holding_weight:.2f}%；现金未知，不能据此推断全账户占比。')
        observation_action = item.get('observation_action', item.get('action'))
        deviation = _number(item.get('deviation'))
        target_available = item.get('target_action_available') is True and deviation is not None
        if deficit:
            action, title = 'pause_additions', '暂不加仓，保留现金'
            reason = f'现金比你设置的预留资金少 {reserve-cash:.2f} 元，当前应优先满足资金需求。'
            how = '本次不增加基金投入；已有持仓不因这个现金缺口自动全部卖出。'
            trigger = '现金重新覆盖预留后，再结合该基金走势决定是否新增。'
        elif risk == 0:
            action, title = 'consider_reduce', '考虑逐步降低有净值波动的持仓'
            reason = '你填写的亏损承受比例为 0%；继续增加会波动的资产与这个要求不一致。'
            how = '停止新增投入；对于有净值波动的基金，优先考虑分步减仓，具体赎回时点取决于平台费用和到账规则。'
            trigger = '只有你改变亏损承受要求后，才重新考虑增加波动资产。'
        elif horizon is not None and horizon < 12:
            action, title = 'pause_additions', '暂不加仓，优先保留短期要用的钱'
            reason = f'这笔资金计划在 {horizon:g} 个月内使用，短期走势转强也不能消除用钱时下跌的风险。'
            how = '本次不新增基金投入；不要用等待反弹替代已经确定的用钱计划。'
            trigger = '资金使用期限延长后，再按新的期限评估新增投入。'
        elif target_available and observation_action == 'check_rebalance' and deviation > 0:
            action, title = 'consider_reduce', '考虑减仓，向你设定的目标靠拢'
            reason = f'登记仓位高于你设定的目标 {deviation:.2f} 个百分点，已超过你的偏离提醒范围。'
            evidence.append(reason)
            how = '优先减小这项持仓的超配；页面的目标金额差额只作参考，未核实最新账户金额和赎回费用前不直接用作下单金额。'
            trigger = '仓位回到你设置的偏离范围内后，停止这次再平衡减仓。'
        elif not valid:
            action, title = 'data_unavailable', '暂不给买卖方向'
            reason = evidence[0] + '这不是看好或看空，也不代表已经确认应继续持有。'
            how = '本次不依据失效或缺失的数据建议买入、卖出；下次刷新由系统重新获取并分析。'
            trigger = '取得身份一致、近期且完整的历史序列后，系统再给出方向。'
        elif trend.get('signal') == 'weak':
            action, title = 'consider_reduce', '考虑减仓，暂不补仓'
            reason = '短期和中期走势同时偏弱：近 20、60 个披露期均下跌，且当前串联值低于短期均线、短期均线低于中期均线。'
            how = '下一可申赎窗口优先考虑分步减仓，不因账面亏损追加摊薄成本。若仍处于较高短期赎回费期，先避免一次性赎回；本次不指定未经核实的卖出金额。'
            trigger = '当近期走势不再同时满足上述走弱条件时，停止沿用这个减仓倾向并重新判断。'
        elif trend.get('signal') == 'strong':
            can_add = (target_available and observation_action == 'check_rebalance' and deviation < 0
                       and cash is not None and reserve is not None and cash > reserve
                       and horizon is not None and horizon >= 12 and risk is not None and risk > 0)
            if can_add:
                action, title = 'consider_add', '可考虑分批加仓，向自设目标靠拢'
                reason = f'近期走势偏强，同时登记仓位低于你的目标 {abs(deviation):.2f} 个百分点，现金覆盖了已设预留。'
                how = '在下一可申购窗口考虑分批补足目标，保留流动性资金；不把全部现金或目标差额直接作为本次买入金额。'
                trigger = '回到自设目标范围、走势转弱或资金预留不足时，停止加仓。'
            else:
                action, title = 'hold', '继续持有，暂不追涨加仓'
                reason = '短期和中期走势偏强，当前没有从这条趋势规则中得到减仓依据；上涨本身也不足以确定应投入多少新增资金。'
                how = '本次维持现有份额，不因最近上涨临时追加；这是一项持有倾向，不是保证后续上涨。'
                trigger = '短中期走势同时转弱时考虑减仓；已有明确目标且低配时再讨论分批加仓。'
        else:
            action, title = 'hold', '暂不操作，保持现有持仓'
            reason = '目前尚未同时满足持续偏强或偏弱的条件；频繁按单次涨跌申赎缺乏充分依据。'
            how = '本次不新增、不减持，等待下一次披露后由系统重新计算；不把当前盈利或亏损单独当作买卖信号。'
            trigger = '短中期同时转弱时转向减仓；同时转强且存在已确认的低配目标时，再考虑增加。'
        item['observation_action'] = observation_action
        item['action'] = action
        item['decision'] = {'action': action, 'title': title, 'summary': reason, 'next_step': how,
                            'trigger': trigger, 'basis': evidence, 'strategy_version': STRATEGY,
                            'strategy_validated': False}
        item['action_label'] = title
        groups.setdefault((action, title), []).append(item)

    ordering = {'consider_reduce': 0, 'pause_additions': 1, 'consider_add': 2, 'hold': 3, 'data_unavailable': 4}
    ordered = sorted(groups.items(), key=lambda pair: (ordering[pair[0][0]], pair[0][1]))
    for (action, title), group in ordered:
        first = group[0]['decision']
        names = '、'.join(i['name'] for i in group[:3]) + (f'等 {len(group)} 只基金' if len(group) > 3 else '')
        same_reason = all(i['decision']['summary'] == first['summary'] for i in group)
        priorities.append({'id': 'daily:' + str(len(priorities)), 'kind': action, 'action': action,
            'priority': 'high' if action in {'consider_reduce', 'pause_additions'} else 'medium',
            'title': title, 'summary': (names + '：' + first['summary'] if same_reason
                                      else f'{len(group)} 只基金适用此建议，逐项原因如下。'),
            'evidence': [i['name'] + '：' + ('' if same_reason else i['decision']['summary'] + ' ')
                         + i['decision']['basis'][0] for i in group],
            'next_step': first['next_step'], 'trigger': first['trigger'],
            'scope_codes': [i['code'] for i in group]})
    # Keep every distinct conclusion: truncating groups could hide an unavailable
    # fund or a conflicting action. There are only a handful of rule branches.
    review['priorities'] = priorities
    counts = Counter(i['action'] for i in items)
    labels = [('consider_reduce', '只考虑减仓'), ('pause_additions', '只暂缓加仓'),
              ('consider_add', '只可考虑分批加仓'), ('hold', '只暂不调整'), ('data_unavailable', '只暂不能判断买卖方向')]
    review['summary'] = ('结合近期走势规则和已知资金条件：' + '，'.join(str(counts[k]) + label for k, label in labels if counts[k]) + '。'
                         if items else '添加持仓后，系统会获取历史披露数据并给出操作倾向。')
    review['decision_scope'] = DECISION_SCOPE
    review['strategy'] = {'version': STRATEGY, 'validated': False,
        'description': '20/60 个披露期的变化与均线用于区分偏强、偏弱、信号不明确；结合已知现金和期限约束给出倾向。规则未做收益有效性回测，不预测涨跌，也不能保证盈利。'}
    review['warnings'] = [w for w in review.get('warnings', []) if '以下是观察计划' not in w]
    review['warnings'].append('走势按来源披露日增长率串联，存在四舍五入误差；使用历史净值，不是盘中价格。20/60 期规则尚未经收益有效性回测。')
    review['warnings'] = list(dict.fromkeys(review['warnings']))
    history_incomplete = any((item.get('trend') or {}).get('status') != 'available' for item in items)
    review['status'] = ('empty' if not items else 'partial'
                        if history_incomplete or review.get('status') == 'partial' else 'ready')
    return review
