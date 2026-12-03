import json
from pathlib import Path
import sqlite3

import pytest

from evals import review_repair


def test_targeted_trial_has_fixed_exclusive_marker_across_output_directories(tmp_path, monkeypatch):
    marker = tmp_path / 'fixed-marker.json'
    monkeypatch.setattr(review_repair, 'TRIAL_MARKER', marker)
    review_repair._claim_targeted_trial(tmp_path / 'first', 15)
    original = marker.read_bytes()
    with pytest.raises(FileExistsError):
        review_repair._claim_targeted_trial(tmp_path / 'second', 15)
    assert marker.read_bytes() == original
    saved = json.loads(original)
    assert saved['preserved_requests'] == 15 and saved['automatic_trial_retry_allowed'] is False
    assert saved['request_ledger'] == str(review_repair.LEDGER)


def test_real_calls_require_recorded_human_followup_before_any_files_or_model(tmp_path):
    output = tmp_path / 'no-files'
    with pytest.raises(ValueError, match='authorization'):
        review_repair.run(output, enable_model_calls=True)
    assert not output.exists()


def test_final_output_only_cannot_send_without_recorded_human_authorization(tmp_path):
    output = tmp_path / 'no-final-files'
    with pytest.raises(ValueError, match='authorization'):
        review_repair.run_final_output_repair(output, enable_model_calls=True)
    assert not output.exists()


def test_frozen_database_copy_recovers_wal_without_touching_saved_bytes(tmp_path):
    saved = tmp_path / 'source.sqlite'
    source = sqlite3.connect(saved)
    try:
        source.execute('PRAGMA journal_mode=WAL')
        source.execute('CREATE TABLE saved(value TEXT)')
        source.execute("INSERT INTO saved VALUES ('frozen value in WAL')")
        source.commit()
        paths = [Path(str(saved) + suffix) for suffix in ('', '-wal', '-shm')]
        before = {path: path.read_bytes() for path in paths}
        target = tmp_path / 'target.sqlite'
        review_repair.copy_saved_database(target, saved)
        assert all(path.read_bytes() == raw for path, raw in before.items())
        with sqlite3.connect(target) as conn:
            assert conn.execute('SELECT value FROM saved').fetchone()[0] == 'frozen value in WAL'
    finally:
        source.close()
