"""Bounded model projections retain exact count units and full-review limitations."""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from app.assistant.prompts import build_messages
from app.assistant.research_result import read_research_result
from app.db import db_conn
from app.verification_view import CURRENT_VERIFICATION_VERSION
from test_assistant_projection_v2 import linked


def _fetch(env, report, verification):
    conversation, parent = linked(env, report, verification)
    with db_conn(env.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id='Jprojection'")
        fetched = read_research_result(conn, parent['job_id'], parent['message_id'], 'Jprojection')
        messages = build_messages(conn, conversation, parent['message_id'], [], [])
    return fetched, messages


def test_full_review_counts_and_issue_positions_survive_twenty_check_projection(env):
    checks = [{'finding_index': index, 'status': 'supports', 'reason': '有证据'} for index in range(1, 25)]
    checks.append({'finding_index': 25, 'status': 'insufficient', 'reason': '未见原因证据'})
    review = {'status': 'completed', 'checks': checks, 'total_visible_claims': 26,
              'semantic_claim_indices': list(range(1, 26)), 'not_applicable_indices': [26], 'missing_indices': [],
              'not_applicable_items': [{'finding_index': 26, 'where': 'comparison.headers[1]',
                                        'classification': 'structural_metadata'}],
              'review_items': [{'finding_index': 25, 'where': 'limitations[1]'}]}
    fetched, messages = _fetch(env, {'summary': '原因仍待核实'}, {'verification_version': CURRENT_VERIFICATION_VERSION,
        'all_checks_passed': True, 'semantic_review': review})
    projected = fetched['verification']['semantic_review']
    assert len(projected['checks']) == 20 and projected['checks_truncated']
    assert projected['coverage']['semantic_items'] == 25
    assert projected['coverage']['not_applicable_items'] == 1
    assert projected['totals']['supports'] == 24 and projected['totals']['insufficient'] == 1
    assert projected['issues'] == [{'finding_index': 25, 'status': 'insufficient',
                                    'where': 'limitations[1]', 'reason': '未见原因证据'}]
    summary = fetched['verification_summary']
    assert summary['program_checks_passed'] and not summary['full_claim_support']
    assert not summary['overall_quality_assessed']
    assert '24处、证据不足1处' in summary['text']
    system = messages[0]['content']
    assert '三项独立计算' in system and '不影响结论' in system


def test_legacy_projection_does_not_upgrade_old_ok_or_overall_success(env):
    fetched, _ = _fetch(env, {'summary': '历史报告'}, {'all_checks_passed': True,
        'calculations': {'total': 3, 'ok': 3, 'missing': 0},
        'semantic_review': {'status': 'partial', 'checks': [{'finding_index': 1, 'status': 'supports'}],
                            'missing_indices': [2]}})
    assert fetched['verification']['calculations'] == {'total': 3, 'ok': 3, 'missing': 0}
    counts = fetched['verification']['calculation_counts']
    assert counts['checks_origin'] == 'not_replayed'
    assert counts['reference_locations']['total'] == 0
    summary = fetched['verification_summary']
    assert not summary['program_checks_passed'] and not summary['full_claim_support']
    assert '尚未按当前版本重新执行' in summary['text']
    assert summary['semantic_coverage']['semantic_items'] is None


def test_budget_trim_keeps_all_issue_positions_and_complete_totals(env, monkeypatch):
    import app.assistant.research_result as module
    monkeypatch.setattr(module, 'MAX_RESULT_CHARS', 12_000)
    review = {'status': 'completed', 'total_visible_claims': 25,
              'semantic_claim_indices': list(range(1, 26)), 'missing_indices': [],
              'checks': [{'finding_index': index, 'status': 'insufficient', 'reason': '缺少证据' * 100}
                         for index in range(1, 26)],
              'review_items': [{'finding_index': index, 'where': f'limitations[{index}]'} for index in range(1, 26)]}
    fetched, _ = _fetch(env, {'summary': '仍待补充证据' * 150}, {
        'verification_version': CURRENT_VERIFICATION_VERSION, 'all_checks_passed': True, 'semantic_review': review})
    assert fetched['ok'], fetched
    semantic = fetched['verification']['semantic_review']
    assert len(json.dumps(fetched, ensure_ascii=False, allow_nan=False)) <= 12_000
    assert semantic['totals']['insufficient'] == 25 and semantic['coverage']['reviewed_semantic_items'] == 25
    assert len(semantic['issues']) == 25
    assert semantic['issues'][-1]['where'] == 'limitations[25]'
    assert fetched['verification_summary']['semantic_totals']['insufficient'] == 25


SAVED_CASE = Path(__file__).resolve().parents[1] / 'data/evaluations/background-numeric-v3-20261022/background-v2-001/evaluation.sqlite'


def _hash_files(paths):
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}


@pytest.mark.skipif(not SAVED_CASE.exists(), reason='local saved real-trial DB is not part of source distribution')
def test_saved_three_position_failure_projection_on_db_copy_only(tmp_path):
    originals = [SAVED_CASE, Path(str(SAVED_CASE) + '-wal'), Path(str(SAVED_CASE) + '-shm')]
    before = _hash_files(originals)
    copied = tmp_path / 'evaluation.sqlite'
    shutil.copyfile(SAVED_CASE, copied)
    wal = Path(str(SAVED_CASE) + '-wal')
    if wal.exists():
        shutil.copyfile(wal, Path(str(copied) + '-wal'))
    conn = sqlite3.connect(copied)
    conn.row_factory = sqlite3.Row
    try:
        job = conn.execute("SELECT * FROM jobs WHERE id='Jb3d48ea9231f'").fetchone()
        assert job is not None
        original_verification = job['verification_json']
        associated = []
        for row in conn.execute("SELECT * FROM conversation_messages WHERE role='assistant' ORDER BY id"):
            payload = json.loads(row['payload_json'] or '{}')
            if any(item.get('job_id') == job['id'] for item in payload.get('research_jobs', []) if isinstance(item, dict)):
                associated.append(row)
        assert associated
        pending = associated[-1]
        fetched = read_research_result(conn, pending['job_id'], pending['id'], job['id'])
        assert fetched['ok'], fetched
        assert fetched['verification']['calculations'] == {'total': 3, 'ok': 3, 'missing': 0}
        counts = fetched['verification']['calculation_counts']
        assert counts['reference_locations']['total'] == 3
        assert counts['unique_referenced']['total'] == 1
        assert counts['task_records']['saved'] == 2 and counts['task_records']['unreferenced'] == 1
        assert counts['logged_tool_attempts']['total'] == 2
        assert counts['checks_origin'] == 'not_replayed'
        assert len(fetched['calculations']) == 1
        assert not fetched['verification_summary']['overall_quality_assessed']
        assert fetched['verification_summary']['semantic_status'] == 'partial'
        assert conn.execute('SELECT verification_json FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] == original_verification
    finally:
        conn.close()
    assert _hash_files(originals) == before
