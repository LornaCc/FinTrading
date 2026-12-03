"""Render a completed finite answer without asking a model to copy its fields.

Only metarequests to read back the existing task qualify. New entities, years,
metrics, explanations or actions keep the ordinary conversation path. This is
not a validator or repairer of arbitrary model prose.
"""
import re

from .verification_guard import build_verification_guard


_READBACK_WORDS = (
    '该研究任务', '这项研究任务', '研究任务', '该报告', '这份报告', '该研究', '这项研究',
    '原问题', '原任务', '原文页码', '原文出处', '原文位置', '实际结果', '研究结果',
    '核验结果', '复核结果', '核验状态', '报告', '研究', '任务', '页码', '出处', '结果',
    '已经', '实际', '真实', '已', '完成了吗', '完成了没', '完成', '了',
    '请', '帮我', '告诉我', '读取', '读回', '查看', '展示', '给出', '提供', '回答',
    '注明', '标注', '并', '与', '和', '及', '其', '的', '再', '呢', '吗',
)
_READBACK = re.compile('(?:' + '|'.join(re.escape(word) for word in
                                     sorted(_READBACK_WORDS, key=len, reverse=True)) + r'|[\s，,。；;：:？?！!])+')


def is_result_readback(question):
    return (isinstance(question, str) and bool(_READBACK.fullmatch(question.strip()))
            and bool(re.search(r'读回|读取|查看|展示|给出|提供|回答|结果', question)))


def required_result_delivery(question, fetched_reports):
    if not is_result_readback(question) or len(fetched_reports) != 1:
        return None
    checker = build_verification_guard(list(fetched_reports.values()))
    if checker is None or len(checker.reports) != 1:
        return None
    job_id, fetched = next(iter(checker.reports.items()))
    state = checker.states[job_id]
    required = fetched.get('required_answer')
    if (state['outstanding'] or not isinstance(required, dict)
            or required.get('version') != 'required-answer-v1'
            or required.get('authority') != 'backend_current_evidence'
            or required.get('job_id') != job_id or required.get('applicable') is not True
            or required.get('status') != 'complete' or required.get('delivered_count') != 3
            or required.get('current_program_all_checks_passed') is not True
            or required.get('current_report_semantic_complete') is not True
            or required.get('full_task_completed') is not False
            or required.get('scope') != 'requested_financial_items_only'
            or not isinstance(required.get('text'), str) or not required['text'].strip()):
        return None
    coverage, totals = state['semantic_coverage'], state['semantic_totals']
    text = (f'已读取研究报告 {job_id}。原问题所需的原值、差额与出处如下：\n\n'
            + required['text'] + '\n\n差额由两笔原值相减计算，非原文披露值。\n\n'
            + f"报告程序核验通过；语义复核覆盖 {coverage['reviewed_semantic_items']}/{coverage['semantic_items']} 个需复核位置，"
              f"支持 {totals['supports']} 处、证据不足 {totals['insufficient']} 处、矛盾 {totals['contradicts']} 处。")
    metadata = {'version': 'required-delivery-v1', 'method': 'deterministic_required_items',
                'scope': 'requested_financial_items_only', 'report_ids': [job_id],
                'report_sha256': required.get('report_sha256'),
                'question_sha256': required.get('question_sha256'),
                'item_ids': [item['id'] for item in required['items']],
                'model_draft_requested': False, 'execution_constraints': 'not_assessed',
                'full_task_completed': False}
    return text, metadata
