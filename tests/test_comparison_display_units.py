"""Mixed display units stay explicit; source amounts are never rewritten."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from app.agent.report_schema import validate_report_schema


def _report(row_label='合并营业收入', headers=None, title='年度财务比较'):
    return {'schema_version': '3', 'comparison': {'title': title,
        'headers': headers or ['指标', '2024年度（元）', '2023年度（元）', '差额（亿元）'],
        'rows': [[row_label, {'value': '170899152276.34', 'unit': '元', 'claim_id': 'new'},
                  {'value': '147693604994.14', 'unit': '元', 'claim_id': 'old'},
                  {'value': '232.06', 'unit': '亿元', 'claim_id': 'difference'}]]}}


@pytest.mark.parametrize('label', ['营业收入（合并，元）', '营业收入(元)', '营业收入（单位：元）'])
def test_row_annotation_cannot_claim_yuan_for_billion_yuan_cell(label):
    report = _report(label)
    before = deepcopy(report)
    errors = validate_report_schema(report)
    assert any('comparison.rows[1][1]' in e and 'comparison.rows[1][4]' in e and '冲突' in e for e in errors)
    assert report == before


@pytest.mark.parametrize('wrong_column', [1, 2, 3])
def test_explicit_column_unit_must_match_its_own_numeric_cell(wrong_column):
    report = _report()
    report['comparison']['headers'][wrong_column] = '数值（亿元）' if wrong_column < 3 else '差额（元）'
    errors = validate_report_schema(report)
    assert any(f'comparison.headers[{wrong_column + 1}]' in e and '冲突' in e for e in errors)


def test_explicit_whole_table_unit_cannot_cover_mixed_units():
    assert any('comparison.title' in e for e in validate_report_schema(_report(title='年度比较（单位：元）')))


@pytest.mark.parametrize('label', ['合并营业收入', '营业收入（合并）', '元祖公司营业收入'])
def test_legitimate_mixed_units_or_words_are_not_uniform_unit_annotations(label):
    assert validate_report_schema(_report(label)) == []


def test_correct_uniform_unit_and_alias_annotations_remain_valid():
    report = _report('营业收入（人民币元）', headers=['指标', '2024年度（元）', '2023年度（元）', '差额（元）'])
    report['comparison']['rows'][0][3].update(value='23205547282.20', unit='元')
    assert validate_report_schema(report) == []


def test_omitting_cell_unit_does_not_override_bound_claim_unit():
    report = _report('营业收入（元）')
    report['claims'] = [{'claim_id': 'difference', 'text': '计算差额', 'unit': '亿元'}]
    del report['comparison']['rows'][0][3]['unit']
    assert any('comparison.rows[1][1]' in e and '展示单位亿元冲突' in e
               for e in validate_report_schema(report))


@pytest.mark.parametrize('annotation,cell_unit', [('HKD', '港元'), ('EUR', '欧元'),
    ('JPY', '日元'), ('usd', 'USD'), ('人民币千元', '千元'), ('人民币万元', '万元')])
def test_known_currency_aliases_match_only_at_same_scale(annotation, cell_unit):
    report = {'comparison': {'headers': ['指标', '金额'], 'rows': [
        [f'金额（{annotation}）', {'value': '1', 'unit': cell_unit}]]}}
    assert validate_report_schema(report) == []
    report['comparison']['rows'][0][1]['unit'] = '亿元'
    assert any('冲突' in e for e in validate_report_schema(report))


def test_real_failed_report_unit_conflict_is_detected_without_mutating_trial():
    path = Path(__file__).resolve().parents[1] / 'data/evaluations/harness-live-v7-20261022/fresh-live/background-v2-001/artifacts.json'
    if not path.exists():
        pytest.skip('local retained real trial unavailable')
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    artifacts = json.loads(path.read_text())
    job = next(job for job in artifacts['jobs'] if job['mode'] != 'chat')
    report = json.loads(job['report_json'])
    errors = validate_report_schema(report)
    assert any('comparison.rows[1][1]' in e and '展示单位亿元冲突' in e for e in errors)
    corrected = deepcopy(report)
    corrected['comparison']['rows'][0][0] = '营业收入（合并）'
    corrected['comparison']['headers'] = ['指标', '2024年度（元）', '2023年度（元）', '差额（亿元）']
    assert not validate_report_schema(corrected)
    assert corrected['comparison']['rows'][0][1:] == report['comparison']['rows'][0][1:]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
