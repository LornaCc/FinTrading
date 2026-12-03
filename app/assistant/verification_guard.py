"""Reject unsupported verification assurances and render backend state instead.

This is a deterministic output constraint, not another semantic judge. A rejected
draft is discarded as a whole. The fallback never treats report limitations as
established facts and never invents a business explanation or a new calculation.
"""
import re
from decimal import Decimal, InvalidOperation

from ..agent.verification_summary import calculation_reference_locations, semantic_review_summary


_IMPACT = re.compile(r'不(?:会)?影响|(?:不|未|不会)受[^。；;！？\n]{0,8}影响|(?:没有|毫无|无)影响')
_OVERALL = re.compile(r'(?:全部|所有|整体|全面|完全)(?:的)?(?:核验|验证|检查|复核|结论|结果|计算)[^。；;！？\n]{0,8}'
                      r'(?:通过|正确|可靠|成立|无误)|(?:结论|结果)(?:全部|整体|完全)(?:正确|可靠|无误)')
_PASSED = re.compile(r'(?:程序|数字|数值|计算|引用|语义)?(?:核验|验证|复核|检查)(?:均|全部|都)?(?:已)?通过')
_TRUTH = re.compile(r'(?:绝对|百分之百|100%)(?:正确|可靠|真实|无误)|'
                    r'(?:保证|确保)(?:报告|分析|结论|结果|数字|数值)?(?:真实|正确|可靠)|'
                    r'(?:报告|分析|结论|结果)(?:整体|完全|全部)(?:正确|可靠|无误)')
_CALC_COUNT = re.compile(r'(?P<number>\d+|[一二两三四五六七八九十])\s*(?:项|个|条)\s*(?:独立(?:的)?|不同(?:的)?)?计算')
_DENIAL = re.compile(r'(?:不能|无法|不可|不应|不代表|不意味着|不等于|未证明|尚未确认|没有依据|不足以|不保证|不能保证)'
                     r'[^。；;！？\n]{0,45}$')
_NEGATIVE_PREFIX = re.compile(r'(?:尚未|并未|还未|仍未|未曾|从未|并没有|还没有|仍没有|没有|未)'
                              r'(?:能|曾|被)?(?:全部|均|都)?\s*$')
_COUNTS = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def _list(value):
    return value if isinstance(value, list) else []


def _dict(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _number(value):
    if not isinstance(value, str) or len(value) > 200:
        return None
    try:
        number = Decimal(value)
        return value if number.is_finite() else None
    except InvalidOperation:
        return None


def _negated(text, match):
    before = text[max(0, match.start() - 65):match.start()]
    clause = re.split(r'[,，：:]|但是|不过|然而|但|所以|因此', before)[-1]
    if _DENIAL.search(clause) or _NEGATIVE_PREFIX.search(clause):
        return True
    # Clearly attribute the old wording as a rejected quotation, not an assurance.
    prefix, suffix = text[max(0, match.start() - 100):match.start()], text[match.end():match.end() + 100]
    quoted = (prefix.rfind('“') > prefix.rfind('”') and '”' in suffix
              or prefix.rfind('「') > prefix.rfind('」') and '」' in suffix
              or prefix.rfind('‘') > prefix.rfind('’') and '’' in suffix
              or prefix.count('"') % 2 == 1 and '"' in suffix)
    attribution = re.search(r'旧(?:回复|答复|说法|表述)|此前|原(?:回复|答复|句|文)|失败(?:回复|草稿)|被拒绝', prefix)
    rejection = re.search(r'不(?:成立|准确|受支持|可采信|能成立)|错误|无(?:依据|支持)|已(?:被)?(?:拒绝|拦截)|不能沿用|不应沿用', suffix)
    return bool(quoted and attribution and rejection)


def _sentences(text):
    """Keep an attributed old quotation intact, including its punctuation."""
    pairs, stack, start = {'“': '”', '‘': '’', '「': '」', '"': '"'}, [], 0
    for index, char in enumerate(text):
        if stack and char == stack[-1]:
            stack.pop()
        elif char in pairs and not stack:
            stack.append(pairs[char])
        elif not stack and char in '。；;！？\n':
            yield text[start:index]
            start = index + 1
    yield text[start:]


def _semantic_state(fetched):
    verification = _dict(fetched.get('verification'))
    review = _dict(verification.get('semantic_review'))
    supplied_coverage, supplied_totals = _dict(review.get('coverage')), _dict(review.get('totals'))
    # read_research_result counts the complete review before trimming checks. Never
    # infer missing positions by re-reviewing its bounded checks projection.
    if (_count(supplied_coverage.get('reviewed_semantic_items')) is not None
            and all(_count(supplied_totals.get(key)) is not None for key in ('supports', 'insufficient', 'contradicts', 'unreviewed'))):
        coverage, totals = supplied_coverage, supplied_totals
        issues = [item for item in _list(review.get('issues')) if isinstance(item, dict)]
    else:
        summary = semantic_review_summary(review)
        coverage, totals, issues = summary['coverage'], summary['totals'], summary['issues']
    expected = _count(coverage.get('semantic_items'))
    reviewed = _count(coverage.get('reviewed_semantic_items'))
    incomplete = review.get('status') != 'completed' or not expected or reviewed != expected
    return review, coverage, totals, issues, incomplete


def _state(fetched):
    verification = _dict(fetched.get('verification'))
    review, coverage, totals, issues, incomplete = _semantic_state(fetched)
    program = (fetched.get('ok') is True and fetched.get('completed') is True
               and verification.get('all_checks_passed') is True
               and verification.get('verification_status') != 'legacy_unchecked')
    outstanding = (not program or incomplete or any(totals.get(key, 0) for key in ('insufficient', 'contradicts', 'unreviewed'))
                   or bool(review.get('registry_warnings')))
    return {'job_id': fetched.get('job_id'), 'completed': fetched.get('completed') is True,
            'program_checks_passed': program, 'semantic_status': review.get('status', 'not_run'),
            'semantic_coverage': coverage, 'semantic_totals': totals, 'issues': issues,
            'outstanding': outstanding, 'calculation_counts': _dict(verification.get('calculation_counts'))}


def _location(where):
    if not isinstance(where, str):
        return '未标明位置'
    patterns = ((r'^missing\[(\d+)\]$', '缺失说明第{}项'),
                (r'^limitations\[(\d+)\]$', '限制说明第{}项'),
                (r'^key_findings\[(\d+)\]$', '主要发现第{}项'),
                (r'^claims\[(\d+)\]$', '主张第{}项'),
                (r'^question_scope\.scope_notes\[(\d+)\]$', '范围说明第{}项'),
                (r'^comparison\.headers\[(\d+)\]$', '比较表第{}列表头'),
                (r'^comparison\.rows\[(\d+)\]\[(\d+)\]$', '比较表第{}行第{}列'),
                (r'^comparison\.notes\[(\d+)\]$', '比较表备注第{}项'))
    for pattern, label in patterns:
        match = re.fullmatch(pattern, where)
        if match:
            return label.format(*match.groups())
    return '报告摘要' if where == 'summary' else where[:180]


class VerificationReplyGuard:
    def __init__(self, reports):
        self.reports = {}
        for fetched in reports:
            if isinstance(fetched, dict) and isinstance(fetched.get('job_id'), str) and fetched['job_id']:
                self.reports[fetched['job_id']] = fetched
        self.states = {job_id: _state(fetched) for job_id, fetched in self.reports.items()}

    def _scope(self, sentence):
        selected = [state for job_id, state in self.states.items()
                    if re.search(r'(?<![A-Za-z0-9_])' + re.escape(job_id) + r'(?![A-Za-z0-9_])', sentence)]
        return selected or list(self.states.values())

    def _scoped_sentences(self, text):
        """Only a standalone report heading supplies an inherited scope.

        Inline ID mentions still apply to their own sentence. A new heading or
        an explicit cross-report conclusion replaces the prior heading scope;
        an unknown heading cannot borrow a known report's successful checks.
        """
        inherited = None
        for sentence in _sentences(text):
            heading = re.fullmatch(r'(?:研究报告|研究结果|报告|任务)\s*(J[A-Za-z0-9_-]+)\s*[：:]',
                                   sentence.strip().strip('*# ').strip())
            if heading:
                job_id = heading[1]
                inherited = [self.states.get(job_id) or _state({'job_id': job_id, 'ok': False})]
            elif re.search(r'^(?:综上|总的来说|总体(?:而言|来看)?|整体来看)|'
                           r'(?:所有|全部|上述|这些|两份|两个|两项)报告|两者|二者', sentence.strip()):
                inherited = None
            explicit = [state for job_id, state in self.states.items()
                        if re.search(r'(?<![A-Za-z0-9_])' + re.escape(job_id) + r'(?![A-Za-z0-9_])', sentence)]
            yield sentence, explicit or inherited or list(self.states.values())

    def state_only_reasons(self):
        """Explicit unresolved semantic registries have no free-prose approval path.

        This does not relabel a cautious draft as a detected false assurance. It is
        a conservative rendering policy, confined to actual registered review gaps.
        """
        return [{'job_id': state['job_id'], 'reason': 'explicit_semantic_registry_has_unresolved_claims'}
                for state in self.states.values()
                if state['semantic_coverage'].get('denominator_explicit') is True
                and any(state['semantic_totals'].get(key, 0) for key in ('insufficient', 'contradicts', 'unreviewed'))]

    def issues(self, text):
        if not isinstance(text, str):
            return []
        found = []
        for sentence, states in self._scoped_sentences(text):
            if not states:
                continue
            pending = [state['job_id'] for state in states if state['outstanding']]
            for match in _TRUTH.finditer(sentence):
                if not _negated(sentence, match):
                    found.append({'code': 'unsupported_truth_guarantee', 'text': match.group(),
                                  'job_ids': [state['job_id'] for state in states]})
            for pattern, code in ((_IMPACT, 'unsupported_no_impact_assurance'), (_OVERALL, 'unsupported_overall_assurance')):
                if pending:
                    for match in pattern.finditer(sentence):
                        if not _negated(sentence, match):
                            found.append({'code': code, 'text': match.group(), 'job_ids': pending})
            for match in _PASSED.finditer(sentence):
                if _negated(sentence, match):
                    continue
                wording = match.group()
                semantic_claim = '语义' in wording
                unscoped_all = re.search(r'全部|均|都', wording) and not re.match(r'程序|数字|数值|计算|引用', wording)
                invalid = [state['job_id'] for state in states if (
                    state['outstanding'] if semantic_claim or unscoped_all else not state['program_checks_passed'])]
                if invalid:
                    found.append({'code': 'unsupported_pass_assurance', 'text': wording, 'job_ids': invalid})
            for match in _CALC_COUNT.finditer(sentence):
                if _negated(sentence, match):
                    continue
                if '独立' not in match.group() and re.match(r'\s*引用(?:位置|处|点)?', sentence[match.end():]):
                    continue
                number = int(match['number']) if match['number'].isdigit() else _COUNTS[match['number']]
                saved_scope = re.search(r'(?:保存|登记)[^。；;！？\n]{0,8}$', sentence[max(0, match.start() - 25):match.start()])
                count_values = [_count(_dict(state['calculation_counts'].get('task_records' if saved_scope else 'unique_referenced')).get(
                    'saved' if saved_scope else 'existing_records')) for state in states]
                if any(value is None for value in count_values) or number > sum(value or 0 for value in count_values):
                    found.append({'code': 'inflated_independent_calculation_count', 'text': match.group(),
                                  'job_ids': [state['job_id'] for state in states]})
        return found

    def safe_reply(self):
        lines = ['本轮未能形成符合实际核验状态的完整答复。以下仅列已保存的数值记录和核验状态；剩余证据问题仍需逐项解决。']
        for job_id, fetched in self.reports.items():
            state = self.states[job_id]
            lines.extend(['', f'报告 {job_id}：'])
            summary = _dict(fetched.get('verification_summary')).get('text')
            if isinstance(summary, str) and summary:
                lines.append(summary)
            else:
                totals, coverage = state['semantic_totals'], state['semantic_coverage']
                lines.append(f"任务{'已完成' if state['completed'] else '尚未完成'}；程序核验{'通过' if state['program_checks_passed'] else '未通过或尚未核验'}。"
                             f"语义复核状态：{state['semantic_status']}，覆盖{coverage.get('reviewed_semantic_items', 0)}/{coverage.get('semantic_items') if coverage.get('semantic_items') is not None else '未知'}；"
                             f"支持{totals.get('supports', 0)}处、证据不足{totals.get('insufficient', 0)}处、矛盾{totals.get('contradicts', 0)}处、未复核{totals.get('unreviewed', 0)}处。")
            facts, calculations = [], []
            required = _dict(fetched.get('required_answer'))
            required_applicable = (fetched.get('ok') is True and fetched.get('completed') is True
                and required.get('version') == 'required-answer-v1'
                and required.get('authority') == 'backend_current_evidence'
                and required.get('job_id') == job_id and required.get('applicable') is True)
            required_delivered = (required_applicable and required.get('status') in {'complete', 'partial'}
                and required.get('full_task_completed') is False
                and isinstance(required.get('text'), str) and bool(required['text'].strip()))
            if required_delivered:
                lines.extend(['已逐项核对原文、事实维度、计算依赖与核心语义意见的必答项目：', required['text'],
                              '以上仅为已通过该项依赖核对的金融项目；完整报告与执行范围说明仍未认证完成。'])
            report = _dict(fetched.get('report'))
            refs = {item['calc_id'] for item in calculation_reference_locations(report) if item['id_status'] == 'valid'}
            cells = [cell for row in _list(_dict(report.get('comparison')).get('rows')) for cell in _list(row)]
            items = [*_list(report.get('claims')), *_list(report.get('key_findings')), *cells]
            fact_refs = {item['fact_id'] for item in items if isinstance(item, dict) and isinstance(item.get('fact_id'), str)}
            fact_refs.update(citation['fact_id'] for item in items if isinstance(item, dict)
                             for citation in _list(item.get('citations')) if isinstance(citation, dict) and isinstance(citation.get('fact_id'), str))
            for calc in _list(fetched.get('calculations')):
                if isinstance(calc, dict) and calc.get('calc_id') in refs:
                    fact_refs.update(origin['fact_id'] for origin in _dict(calc.get('input_evidence')).values()
                                     if isinstance(origin, dict) and isinstance(origin.get('fact_id'), str))
            if state['program_checks_passed'] and not required_applicable:
                for fact in _list(fetched.get('financial_facts')):
                    if (not isinstance(fact, dict) or fact.get('fact_id') not in fact_refs
                            or fact.get('status') != 'verified' or _number(fact.get('value_text')) is None
                            or not isinstance(fact.get('unit'), str) or not fact['unit']):
                        continue
                    label = ' '.join(str(fact.get(key) or '')[:120] for key in ('entity', 'metric', 'period_end')).strip()
                    page = fact.get('page')
                    page_text = f'，原文第{page}页' if isinstance(page, int) and not isinstance(page, bool) and page > 0 else '，原文页码未在投影中提供'
                    facts.append(f"- {label}：{fact['value_text']} {str(fact.get('unit') or '单位未提供')[:30]}{page_text}。")
                replayed = _dict(state['calculation_counts'].get('unique_referenced')).get('replay_verified', 0)
                for calc in _list(fetched.get('calculations')):
                    if not isinstance(calc, dict) or calc.get('calc_id') not in refs:
                        continue
                    metadata = _dict(calc.get('result_metadata'))
                    if (not replayed or calc.get('numeric_version') != 'decimal-calc-v3'
                            or metadata.get('precision_status') != 'exact' or _number(metadata.get('exact_value')) is None
                            or metadata.get('exact_value') != calc.get('result') or metadata.get('unit') != calc.get('unit')):
                        continue
                    parts = [f"- 已引用计算记录 {calc['calc_id']}：精确结果 {metadata['exact_value']} {metadata['unit']}"]
                    if _number(metadata.get('operation_result')) is not None and isinstance(metadata.get('operation_unit'), str):
                        parts.append(f"；原始运算值 {metadata['operation_result']} {metadata['operation_unit']}")
                    if _number(metadata.get('display_value')) is not None and isinstance(metadata.get('display_unit'), str):
                        parts.append(f"；登记展示值 {metadata['display_value']} {metadata['display_unit']}")
                    calculations.append(''.join(parts) + '。')
            if facts or calculations:
                lines.extend(['已通过程序核对的记录（不据此扩大语义支持范围）：', *facts, *calculations])
            if not facts and not required_delivered:
                lines.append('当前投影缺少可安全列出的已核验原始事实数值；本轮原值答复未完成。')
            if refs and not calculations and not required_delivered:
                lines.append('当前投影缺少可安全列出的已引用精确计算元数据；本轮计算结果答复未完成。')
            if required_applicable:
                for item in _list(required.get('items')):
                    if isinstance(item, dict) and item.get('status') != 'deliverable':
                        label = '差额' if item.get('id') == 'difference' else str(item.get('id', '金融项目')).replace('original_', '') + '年度原值'
                        lines.append(f'{label}的依赖核对尚未完成，本轮不交付该项数值。')
            if state['issues']:
                lines.append('仍待解决的复核意见（不把报告中的限制性表述当作已证实事实）：')
                for item in state['issues']:
                    status = {'insufficient': '证据不足', 'contradicts': '存在矛盾', 'unreviewed': '未复核'}.get(item.get('status'), '待核查')
                    position = _location(item.get('where'))
                    if isinstance(item.get('where'), str) and item['where'] != position:
                        position += f"（{item['where']}）"
                    reason = item.get('reason')
                    lines.append(f"- {position}：{status}。" + (f"独立复核意见：{reason}" if isinstance(reason, str) and reason else '尚无有效复核意见。'))
            if state['outstanding']:
                lines.append('尚不能据此确认全部数值、差额及结论均有充分语义支持。')
        return '\n'.join(lines)


def build_verification_guard(reports):
    checker = VerificationReplyGuard(reports)
    return checker if checker.reports else None
