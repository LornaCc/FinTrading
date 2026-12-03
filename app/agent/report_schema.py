"""报告结构代码校验；错误保留到程序核验，不通过类型强转掩盖模型错误。"""
import re

from ..financial_facts import decimal_number, normalize_unit
from .calc import _AMOUNT_UNITS

REPORT_SCHEMA_VERSION = '3'


def _label_units(text):
    """Recognize explicit unit annotations, not arbitrary words in labels."""
    if not isinstance(text, str):
        return set()
    units = set()
    unit = r'人民币(?:千|万|亿)?元|(?:千|万|亿)?(?:元|美元|港元|欧元|日元)|USD|CNY|RMB|HKD|EUR|JPY|%|％|‰|倍'
    for annotation in re.findall(r'[（(]([^（）()]+)[）)]', text):
        for part in re.split(r'[,，;；]', annotation):
            candidate = re.sub(r'^\s*单位\s*[:：]\s*', '', part).strip()
            if re.fullmatch(unit, candidate, flags=re.I):
                units.add(normalize_unit(candidate))
    return units


def _display_unit_identity(unit):
    # Share the calculator's currency/scale catalog. Equal currency with a
    # different scale remains a display conflict; no amount conversion occurs.
    unit = normalize_unit(unit.upper() if unit.isascii() else unit)
    return _AMOUNT_UNITS.get(unit, ('other', unit))


def _comparison_unit_errors(comparison, table, claims):
    """Explicit title/row/column annotations must match displayed cell units.

    A mixed-unit row is valid when units are stated on its individual cells or
    columns. No amounts are converted and no annotation is silently removed.
    """
    errors = []
    title_units = _label_units(comparison.get('title'))
    headers = table.get('headers', [])
    for ri, row in enumerate(table.get('rows', []), 1):
        if not isinstance(row, list):
            continue
        row_units = _label_units(row[0]) if row else set()
        for ci, cell in enumerate(row, 1):
            if not isinstance(cell, dict) or decimal_number(cell.get('value')) is None:
                continue
            reference = cell.get('claim_id')
            bound = claims.get(reference, {}) if isinstance(reference, str) else {}
            actual = cell.get('unit', bound.get('unit'))
            if not isinstance(actual, str):
                continue  # Existing schema/evidence checks handle missing units.
            actual = normalize_unit(actual)
            annotations = [('comparison.title', title_units),
                           (f'comparison.rows[{ri}][1]', row_units),
                           (f'comparison.headers[{ci}]', _label_units(headers[ci - 1]) if ci <= len(headers) else set())]
            for where, declared in annotations:
                if declared and {_display_unit_identity(unit) for unit in declared} != {_display_unit_identity(actual)}:
                    errors.append(f'{where}: 声明单位{sorted(declared)}与comparison.rows[{ri}][{ci}]'
                                  f'展示单位{actual}冲突；混合单位时逐列或逐单元格标注，不能用统一行单位')
    return list(dict.fromkeys(errors))


def validate_report_schema(report):
    errors = []
    if not isinstance(report, dict):
        return ['报告必须是对象']

    def issue(path, message):
        errors.append(f'{path}: {message}')

    def string(value, path):
        if not isinstance(value, str):
            issue(path, '必须是字符串')

    def ids(value, path):
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            issue(path, '必须是非空ID的数组')

    def binding(item, path):
        if not isinstance(item, dict):
            issue(path, '必须是对象')
            return
        for key in ('value', 'result_value'):
            if key in item and (not isinstance(item[key], (str, int, float)) or decimal_number(item[key]) is None):
                issue(path + '.' + key, '必须是有限十进制字符串或兼容JSON数字')
        for key in ('unit', 'result_unit', 'fact_id', 'data_id', 'calc_id', 'claim_id', 'text', 'type',
                    'entity', 'entity_id', 'metric', 'period_start', 'period_end', 'currency'):
            if key in item:
                string(item[key], path + '.' + key)
        if 'claim_ids' in item:
            ids(item['claim_ids'], path + '.claim_ids')
        for key in ('citations', 'data_citations'):
            if key in item and (not isinstance(item[key], list) or any(not isinstance(c, dict) for c in item[key])):
                issue(path + '.' + key, '必须是引用对象数组')

    if 'summary' in report:
        string(report['summary'], 'summary')
    for key in ('key_findings', 'claims', 'conflicts', 'missing', 'limitations'):
        if key not in report:
            continue
        value = report[key]
        if not isinstance(value, list) or len(value) > 200:
            issue(key, '必须是最多200项的数组')
            continue
        for index, item in enumerate(value, 1):
            if key in {'missing', 'limitations'}:
                string(item, f'{key}[{index}]')
            else:
                binding(item, f'{key}[{index}]')
    claims = report.get('claims')
    if isinstance(claims, list):
        seen = set()
        for index, claim in enumerate(claims, 1):
            if not isinstance(claim, dict):
                continue
            claim_id = claim.get('claim_id')
            if not isinstance(claim_id, str) or not claim_id or claim_id in seen:
                issue(f'claims[{index}].claim_id', '必须是唯一非空ID')
            elif isinstance(claim_id, str):
                seen.add(claim_id)
            if not isinstance(claim.get('text'), str) or not claim['text'].strip():
                issue(f'claims[{index}].text', '必须为非空主张文本')
    if 'schema_version' in report and report['schema_version'] not in ('2', 2, '3', 3):
        issue('schema_version', '只支持版本3和兼容版本2；旧报告可省略')
    if 'summary_claim_ids' in report:
        ids(report['summary_claim_ids'], 'summary_claim_ids')
    if 'field_claim_ids' in report:
        fields = report['field_claim_ids']
        if not isinstance(fields, dict):
            issue('field_claim_ids', '必须为字段路径到claim_id数组的映射')
        else:
            for path, value in fields.items():
                ids(value, 'field_claim_ids.' + path)
    comparison = report.get('comparison')
    if comparison is not None:
        if not isinstance(comparison, dict):
            issue('comparison', '必须是对象或null')
        else:
            table = comparison.get('table', comparison)
            if not isinstance(table, dict) or not isinstance(table.get('rows', []), list) or not isinstance(table.get('headers', []), list):
                issue('comparison', 'headers/rows必须为数组')
            else:
                for index, row in enumerate(table.get('rows', []), 1):
                    if not isinstance(row, list):
                        issue(f'comparison.rows[{index}]', '必须是数组')
                        continue
                    for column, cell in enumerate(row, 1):
                        if isinstance(cell, dict):
                            # Numeric strings take the exact same binding path as
                            # JSON numbers. Plain text/date cells remain readable;
                            # numeric claims inside them still undergo numeric-chain
                            # verification and cannot gain support from their type.
                            numeric = decimal_number(cell.get('value'))
                            if isinstance(cell.get('value'), str) and cell['value'].strip().lower().lstrip('+-') in {
                                    'nan', 'snan', 'inf', 'infinity'}:
                                issue(f'comparison.rows[{index}][{column}].value', '财务数值必须为有限十进制字符串')
                            copy = {key: value for key, value in cell.items()
                                    if key != 'value' or not isinstance(value, str) or numeric is not None}
                            binding(copy, f'comparison.rows[{index}][{column}]')
                for index, header in enumerate(table.get('headers', []), 1):
                    string(header, f'comparison.headers[{index}]')
                definitions = {claim.get('claim_id'): claim for claim in report.get('claims', [])
                               if isinstance(claim, dict) and isinstance(claim.get('claim_id'), str)} if isinstance(report.get('claims', []), list) else {}
                errors.extend(_comparison_unit_errors(comparison, table, definitions))
    return errors[:100]
