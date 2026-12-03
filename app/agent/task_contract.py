"""Backend-owned task boundaries; extraction never certifies task completion."""
import re


def task_contract(question):
    question = question if isinstance(question, str) else ''
    result = {'version': 'task-contract-v1', 'question': question,
              'kind': 'open_research', 'required_deliverables': [
                  {'id': 'requested_answer', 'description': question}],
              'completion_status': 'not_assessed',
              'optional_explanation_is_required': False,
              'execution_provenance_is_separate': True}
    # Deliberately limited grammar. Ambiguous/multi-metric requests retain the
    # complete original question; a guessed checklist must not imply completion.
    pair = re.search(r'((?:19|20)\d{2})\s*年(?:度)?\s*(?:与|和|比|较|减(?:去)?)\s*'
                     r'((?:19|20)\d{2})\s*年(?:度)?', question)
    metrics = re.findall(r'营业总收入|营业收入|归母净利润|净利润|总资产|经营活动产生的现金流量净额', question)
    metrics = set(metrics)
    if (not pair or pair[1] == pair[2] or len(metrics) != 1 or '差额' not in question
            or '总资产' in metrics
            or re.search(r'原因|为什么|预测|投资|估值|增长率|同比率|季[度报]|半年|各公司|多公司|差额.{0,8}(?:按|用)|减(?:去)?\s*(?:19|20)\d{2}', question)):
        return result
    metric = next(iter(metrics))
    unit = re.search(r'(亿元|万元|元)', question)
    precision = re.search(r'(?<![\d一二三四五六七八九十])([0-9]+|十[一二三四五六七八九]?|两|[一二三四五六七八九])\s*位小数', question)
    digits = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
              '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
    value = precision[1] if precision else None
    places = int(value) if value and value.isdigit() else digits.get(value)
    if value and value.startswith('十') and len(value) == 2:
        places = 10 + digits[value[1]]
    if ('位小数' in question and (places is None or not 0 <= places <= 18)):
        return result
    result.update(kind='annual_metric_difference', metric=metric,
                  years=[pair[1], pair[2]], display_unit=unit[1] if unit else None,
                  display_precision=places,
                  accounting_scope='母公司' if '母公司' in question else '合并' if '合并' in question else None,
                  required_deliverables=result['required_deliverables'] + [
                      {'id': 'original_' + year, 'kind': 'financial_fact', 'metric': metric,
                       'period_start': year + '-01-01', 'period_end': year + '-12-31'}
                      for year in (pair[1], pair[2])] + [
                      {'id': 'difference', 'kind': 'calculation', 'operation': 'subtract',
                       'ordered_years': [pair[1], pair[2]],
                       'display_unit': unit[1] if unit else None, 'display_precision': places}])
    if re.search(r'页码|原文位置|出处', question):
        result['required_deliverables'].append({'id': 'source_location', 'kind': 'citation'})
    result['scope_note'] = ('先完成所问原值、差额和出处。未要求的价量解释、其他科目勾稽不属于必答项；'
                            '如另作断言仍须有证据。未检索不等于原文未披露。')
    return result


def answer_state(*, execution='succeeded', degraded=False, report_ids=(), method='model'):
    """Execution and content quality are orthogonal, including ordinary chat."""
    terminal_failure = execution != 'succeeded'
    return {'version': 'answer-state-v1', 'execution': {'status': execution},
            'required_task': {'status': 'not_completed' if terminal_failure or degraded else 'not_assessed'},
            'evidence': {'status': 'partial' if degraded else 'not_assessed', 'report_job_ids': list(report_ids)},
            'delivery': {'status': 'failed' if terminal_failure else 'degraded' if degraded else 'complete',
                         'method': method}}
