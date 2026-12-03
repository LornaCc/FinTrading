"""已核验报告追问的金额大小保护；只允许登记金额、精确单位换算和同行差额。"""
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

_SCALES = {'元': Decimal(1), '万元': Decimal(10000), '亿元': Decimal(100000000),
           '万': Decimal(10000), '亿': Decimal(100000000), '块': Decimal(1), '块钱': Decimal(1)}
_SOURCE_UNITS = {'元': '元', '人民币元': '元', 'CNY': '元', 'RMB': '元',
                 '万元': '万元', '人民币万元': '万元', '亿元': '亿元', '人民币亿元': '亿元'}
_AMOUNT = re.compile(r'(?<![\d.])(?P<open>[(（])?(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?)'
                     r'(?P<close>[)）])?\s*(?P<unit>亿元|万元|元|亿|万|块钱|块)(?P<extra>多|半)?')
_CHINESE_AMOUNT = re.compile(r'[零〇一二两三四五六七八九十百千][零〇一二两三四五六七八九十百千万亿点]*\s*(?:元|块)')
_METRICS = {'revenue': r'营业收入|营收|收入', 'profit': r'归母净利润|净利润|净利|利润',
            'assets': r'总资产|净资产', 'liabilities': r'负债', 'cashflow': r'现金流', 'cost': r'成本|费用'}


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        result = Decimal(str(value).replace(',', ''))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _metric(text):
    groups = [name for name, pattern in _METRICS.items() if re.search(pattern, text or '')]
    return groups[0] if len(groups) == 1 else None


def _plain(value):
    return format(value, 'f')


def _precision(*values, places=0):
    return max(80, sum(len(value.as_tuple().digits) + abs(value.as_tuple().exponent)
                       for value in values) + places + 20)


class ReportAmountGuard:
    def __init__(self, fetched):
        self.fetched = fetched
        self.amounts = []
        self.differences = []
        report = fetched.get('report') or {}
        claims = {item['claim_id']: item for item in report.get('claims') or []
                  if isinstance(item, dict) and isinstance(item.get('claim_id'), str)}
        records = {item[key]: item for collection, key in (
            ('financial_facts', 'fact_id'), ('financial_records', 'data_id'), ('calculations', 'calc_id'))
            for item in fetched.get(collection) or [] if isinstance(item, dict) and isinstance(item.get(key), str)}

        def authoritative(item, value_key, unit_key):
            bound = item
            if isinstance(item.get('claim_id'), str):
                bound = {**claims.get(item['claim_id'], {}), **item}
            elif len(item.get('claim_ids') or []) == 1:
                bound = {**claims.get(item['claim_ids'][0], {}), **item}
            for key in ('calc_id', 'fact_id', 'data_id'):
                identity = bound.get(key)
                record = records.get(identity) if isinstance(identity, str) else None
                if record:
                    # The declared display is for readers. It must never become
                    # a new source value for another subtraction or finer display.
                    return record.get('value_text', record.get('result', record.get('value'))), record.get('unit')
            return item.get(value_key), item.get(unit_key)
        comparison = report.get('comparison') or {}
        headers = comparison.get('headers') or []
        warnings = (fetched.get('verification') or {}).get('comparison_warnings') or []
        for row_index, row in enumerate(comparison.get('rows') or [], 1):
            if not isinstance(row, list):
                continue
            label = row[0] if row and isinstance(row[0], str) else f'指标{row_index}'
            values = []
            for column, cell in enumerate(row):
                if isinstance(cell, dict):
                    amount, unit = authoritative(cell, 'value', 'unit')
                    item = self._add(amount, unit, label,
                                     f'comparison.rows[{row_index}][{column + 1}]')
                    if item:
                        item['column_label'] = str(headers[column]) if column < len(headers) else f'第{column + 1}列'
                        values.append(item)
            incompatible = any(isinstance(warning, dict) and warning.get('row') == row_index
                               and warning.get('field') in {'unit', 'currency', 'metric', 'accounting_basis',
                                                          'scope_warning', 'alternative_concepts'} for warning in warnings)
            if incompatible:
                continue
            # 同一个比较行的同单位原始值相减；不能跨指标，也不使用显示舍入值重新计算。
            for i, left in enumerate(values):
                for right in values[i + 1:]:
                    if left['unit'] != right['unit']:
                        continue
                    with localcontext() as context:
                        context.prec = _precision(Decimal(left['value_yuan']), Decimal(right['value_yuan']))
                        difference = Decimal(left['value_yuan']) - Decimal(right['value_yuan'])
                    evidence = {'label': label, 'metric': left['metric'], 'unit': '元',
                                'value_yuan': _plain(difference), 'kind': 'same_row_difference',
                                'left': left['source'], 'right': right['source'],
                                'left_column': left['column_label'], 'right_column': right['column_label'],
                                'left_yuan': left['value_yuan'], 'right_yuan': right['value_yuan']}
                    self.differences.append(evidence)
                    self.amounts.append(evidence)
                    if difference < 0:
                        self.amounts.append({**evidence, 'value_yuan': _plain(difference.copy_abs()), 'kind': 'difference_magnitude'})
        for index, finding in enumerate(report.get('key_findings') or [], 1):
            if isinstance(finding, dict):
                amount, unit = authoritative(finding, 'result_value', 'result_unit')
                self._add(amount, unit, finding.get('text') or '',
                          f'key_findings[{index}].result_value')
        for calc in fetched.get('calculations') or []:
            if isinstance(calc, dict):
                self._add(calc.get('result'), calc.get('unit'), calc.get('expression') or '',
                          f"calculation:{calc.get('calc_id')}")

    def _add(self, value, unit, label, source):
        normalized_unit = _SOURCE_UNITS.get(unit) if isinstance(unit, str) else None
        number = _decimal(value)
        if normalized_unit is None or number is None:
            return None
        with localcontext() as context:
            context.prec = _precision(number)
            yuan = number * _SCALES[normalized_unit]
        item = {'value_yuan': _plain(yuan), 'unit': normalized_unit, 'metric': _metric(label),
                'label': label[:120], 'source': source, 'kind': 'registered_amount'}
        self.amounts.append(item)
        return item

    def issues(self, text):
        text = text.translate(str.maketrans({char: '-' for char in '−﹣－–—'}))
        issues = []
        for match in _CHINESE_AMOUNT.finditer(text):
            issues.append({'amount': match.group(), 'reason': '中文金额写法未纳入确定换算，请使用已核验数字与明确单位'})
        if re.search(r'(?:每|每少|每减少).{0,15}(?:\d|[一二两三四五六七八九十]).{0,5}(?:元|块)', text):
            issues.append({'reason': '每元/每块的比例基数未由已核验计算支持，改用绝对差额或分别同比'})
        for match in _AMOUNT.finditer(text):
            unit, displayed = match.group('unit'), match.group('number')
            if unit in {'亿', '万'} and re.match(r'股|人|吨|件|份|台|个', text[match.end():]):
                continue
            if match.group('extra') or 'e' in displayed.casefold():
                issues.append({'amount': match.group(), 'reason': '含糊金额或科学计数写法未纳入显示精度核对'})
                continue
            number = _decimal(displayed)
            opening, closing = match.group('open'), match.group('close')
            if bool(opening) != bool(closing) or opening and (opening, closing) not in {('(', ')'), ('（', '）')}:
                issues.append({'amount': match.group(), 'reason': '金额括号符号不完整，无法确定正负'})
                continue
            if opening:
                number = number.copy_abs().copy_negate()
            precision = len(displayed.split('.', 1)[1]) if '.' in displayed else 0
            # 同一小句只有一个明确指标时按指标匹配，避免净利数字碰巧等于收入数字而通过。
            prefix = re.split(r'[。；;，,\n]', text[max(0, match.start() - 180):match.start()])[-1]
            metric = _metric(prefix)
            candidates = [item for item in self.amounts if metric is None or item['metric'] == metric]
            def matches(item):
                original = Decimal(item['value_yuan'])
                with localcontext() as context:
                    context.prec = _precision(original, number, places=precision)
                    converted = original / _SCALES[unit]
                    expected = converted.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
                    return number == expected
            if not any(matches(item) for item in candidates):
                issues.append({'amount': match.group(), 'metric': metric,
                               'reason': '金额不符合已核验值、同指标差额或显示精度允许的元/万/亿换算'})
        return issues[:20]

    def repair_context(self):
        return {'allowed_amounts': self.amounts[:60], 'code_differences': self.differences[:12],
                'rule': '金额均以元登记；只允许精确元/万元/亿元换算及上述同行原始值差额。'
                        '展示单位转换后按可见小数位使用ROUND_HALF_UP精确舍入核对，不使用误差窗口；'
                        '不得以已舍入显示值重新计算，不允许收入与利润同比基数互换。'}

    def safe_reply(self):
        """金额解释仍错误时展示登记结构，不复述被拒绝的模型数字。"""
        data, report = self.fetched, self.fetched['report']
        lines = ['下面依据已核验的原始数据给出对比（亿元为换算，显示四舍五入）。']
        scope = data.get('scope') or {}
        lines.append(f"报告期间：{scope.get('period_start') or '未指定'}至{scope.get('period_end') or '未指定'}；"
                     f"信息截止日：{scope.get('cutoff_date') or '未设置'}。报告期间期末与信息截止日含义不同。")
        comparison = report.get('comparison') or {}

        def cell_text(cell):
            if isinstance(cell, dict):
                number = _decimal(cell.get('value'))
                rendered = format(number, ',f') if number is not None else str(cell.get('value') or '')
                return rendered + (' ' + str(cell['unit']) if cell.get('unit') else '')
            return str(cell).replace('|', '／').replace('\n', ' ')[:200]

        rows = comparison.get('rows') or []
        headers = comparison.get('headers') or []
        if self.differences:
            # 列名直接来自报告，既不猜年份，也不把已舍入显示值用于相减。
            pairs = {}
            for difference in self.differences[:12]:
                pairs.setdefault((difference['left_column'], difference['right_column']), []).append(difference)

            def yi(value):
                with localcontext() as context:
                    context.prec = _precision(Decimal(value), places=2)
                    converted = Decimal(value) / _SCALES['亿元']
                    return format(converted.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP), 'f')

            for (left_column, right_column), differences in pairs.items():
                left_title, right_title = cell_text(left_column), cell_text(right_column)
                lines.extend(['', f'| 指标 | {left_title}（亿元） | {right_title}（亿元） | 差额（{left_title}－{right_title}，亿元） |',
                              '| --- | --- | --- | --- |'])
                for difference in differences:
                    delta = Decimal(difference['value_yuan'])
                    direction = '减少' if delta < 0 else '增加' if delta > 0 else '不变'
                    lines.append(f"| {cell_text(difference['label'])} | {yi(difference['left_yuan'])} | "
                                 f"{yi(difference['right_yuan'])} | {direction}{yi(delta.copy_abs())} |")
        if rows and headers:
            width = len(headers)
            lines.extend(['', '原始金额与单位：', '', '| ' + ' | '.join(cell_text(header) for header in headers) + ' |',
                          '| ' + ' | '.join('---' for _ in headers) + ' |'])
            for row in rows[:12]:
                if isinstance(row, list):
                    cells = [cell_text(cell) for cell in row[:width]]
                    lines.append('| ' + ' | '.join(cells + [''] * (width - len(cells))) + ' |')
        else:
            lines.append('\n登记金额：')
            for item in self.amounts:
                if item['kind'] == 'registered_amount':
                    label = {'revenue': '营业收入', 'profit': '净利润', 'assets': '资产', 'liabilities': '负债',
                             'cashflow': '现金流', 'cost': '成本费用'}.get(item['metric'], '登记金额')
                    lines.append(f"- {label}：{format(Decimal(item['value_yuan']), ',f')} 元")
                    if len(lines) >= 16:
                        break
        for field, label in [('missing', '缺失'), ('limitations', '限制')]:
            notes = report.get(field) or []
            if notes:
                lines.append('\n' + label + '：')
                for note in notes[:6]:
                    text = str(note)[:500]
                    lines.append('- ' + (text if not self.issues(text) else '此说明含未通过金额核对的数值，请查看原研究报告。'))
        sources = data.get('sources') or []
        pages = sorted({citation['page'] for finding in report.get('key_findings') or [] if isinstance(finding, dict)
                        for citation in finding.get('citations') or [] if isinstance(citation, dict)
                        and isinstance(citation.get('page'), int) and citation['page'] > 0})
        if sources:
            lines.append('\n出处' + ('（引用页码：' + '、'.join(map(str, pages[:6])) + '）' if pages else '') + '：')
            for source in sources[:3]:
                name, url = str(source.get('name') or source.get('id') or '登记来源')[:120], source.get('url')
                lines.append('- ' + (f'[{name}]({url})' if isinstance(url, str) and url.startswith(('https://', 'http://')) else name))
        lines.append('\n程序核验通过表示登记数值和引用核对通过；缺失的经营原因仍不能作为可靠投资依据。')
        return '\n'.join(lines)[:18000]


def build_amount_guard(fetched):
    if not isinstance(fetched, dict) or fetched.get('ok') is not True or fetched.get('completed') is not True:
        return None
    if (fetched.get('verification') or {}).get('all_checks_passed') is not True or not isinstance(fetched.get('report'), dict):
        return None
    guard = ReportAmountGuard(fetched)
    return guard if guard.amounts else None


class ReportAmountGuardRegistry:
    """Separate report amount scopes; this is not an entity/semantic verifier.

    Multi-report replies must mark each monetary sentence/line with exactly one
    actual report ID. Matching a number from a different report is insufficient.
    Differences are copied from each report's existing guard, never synthesized
    between reports. An unverified latest result revokes older trusted amounts.
    """
    def __init__(self, reports):
        self.reports = reports
        self.guards = {job_id: guard for job_id, fetched in reports.items()
                       if (guard := build_amount_guard(fetched)) is not None}
        self.fetched = {'reports': dict(reports)}
        self.amounts = [{**item, 'job_id': job_id} for job_id, guard in self.guards.items() for item in guard.amounts]
        self.differences = [{**item, 'job_id': job_id} for job_id, guard in self.guards.items() for item in guard.differences]

    def issues(self, text):
        issues = []
        for piece in re.split(r'[。；;\n]', text):
            if not (_AMOUNT.search(piece) or _CHINESE_AMOUNT.search(piece)):
                continue
            ids = set(re.findall(r'(?<![A-Za-z0-9_])J[A-Za-z0-9_-]{1,100}(?![A-Za-z0-9_])', piece))
            if len(ids) != 1:
                issues.append({'reason': '多报告金额句须显式标注唯一报告ID，不能借用其他报告的金额',
                               'report_ids': sorted(ids)[:4]})
                continue
            job_id = next(iter(ids))
            guard = self.guards.get(job_id)
            if guard is None:
                issues.append({'job_id': job_id, 'reason': '该报告未实际读取、尚未完成核验，或没有可用金额证据'})
                continue
            issues.extend({**item, 'job_id': job_id} for item in guard.issues(piece))
        return issues[:20]

    def repair_context(self):
        return {'reports': {job_id: (guard.repair_context() if (guard := self.guards.get(job_id)) else
                                    {'status': 'not_trusted', 'allowed_amounts': [], 'code_differences': []})
                            for job_id in self.reports},
                'rule': '金额只按对应报告分别核对，不证明实体或语义真实性。每个含金额的句子或独立行必须显式标注'
                        '一个报告ID，例如“报告Jxxx：营业收入100元”。不同报告分别成句；'
                        '未标注、多ID混合、未通过核验报告的金额均不能接受。禁止自行计算跨报告差额。'}

    def safe_reply(self):
        lines = ['以下分别展示各报告的登记结果。金额与单位核对不证明实体归属、经营解释或其他语义真实。']
        quota = max(1000, 17000 // max(1, len(self.reports)))
        for job_id in self.reports:
            lines.append('\n报告 ' + job_id + '：')
            guard = self.guards.get(job_id)
            body = guard.safe_reply() if guard else '该报告尚未通过程序核验或没有可用金额证据，不能将其金额当作已核验事实。'
            lines.append(body if len(body) <= quota else body[:quota] + '\n（展示已截断，请打开该报告查看完整内容。）')
        return '\n'.join(lines)


def build_amount_guards(fetched_results):
    """Build from actual reads, de-duplicated by job ID with last-write wins.

    One eligible report preserves the original guard behavior. With multiple
    distinct reports the conservative registry requires explicit report scopes.
    Caller must supply actual tool results, never model-declared report objects.
    """
    if not isinstance(fetched_results, (list, tuple)) or not fetched_results:
        return None
    if len(fetched_results) == 1 and isinstance(fetched_results[0], dict) and not fetched_results[0].get('job_id'):
        return build_amount_guard(fetched_results[0])
    reports = {}
    for fetched in fetched_results:
        if not isinstance(fetched, dict):
            continue
        job_id = fetched.get('job_id')
        if isinstance(job_id, str) and re.fullmatch(r'J[A-Za-z0-9_-]{1,100}', job_id):
            reports[job_id] = fetched
    if not reports:
        return None
    if len(reports) == 1:
        return build_amount_guard(next(iter(reports.values())))
    return ReportAmountGuardRegistry(reports)
