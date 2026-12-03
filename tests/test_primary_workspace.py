"""Persistent single-workspace selection; isolated SQLite, no model or network."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.conversation_memory import observe_user_message
from app.conversations import (create_conversation, get_conversation,
                               get_primary_conversation, list_conversations)
from app.db import db_conn, init_db, utcnow_iso
from app.investor_profile import confirm_profile


def seed_message(settings, conversation_id, content, updated_at):
    with db_conn(settings.db_path) as conn:
        message_id = conn.execute(
            "INSERT INTO conversation_messages(conversation_id,role,content,created_at) VALUES (?,'user',?,?)",
            (conversation_id, content, utcnow_iso())).lastrowid
        observe_user_message(conn, conversation_id, message_id, content)
        conn.execute('UPDATE conversations SET updated_at=? WHERE id=?', (updated_at, conversation_id))


def test_empty_workspace_creates_one_persistent_primary(env):
    first = get_primary_conversation(env)
    cid = first['conversation']['id']
    assert first['workspace'] == {'mode': 'single_primary', 'conversation_id': cid, 'initialized': True}
    assert first['messages'] == [] and first['investor_profile']['conversation_id'] == cid
    assert 'conversation_memory' in first
    again = get_primary_conversation(env)
    assert again['conversation']['id'] == cid and again['workspace']['initialized'] is False
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM conversations').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM workspace_state').fetchone()[0] == 1


def test_first_load_can_adopt_open_conversation_even_if_another_is_newer(env):
    opened = create_conversation(env)['conversation']['id']
    newer = create_conversation(env)['conversation']['id']
    seed_message(env, newer, '创新药今天整体表现怎么样', '2099-01-02T00:00:00+00:00')
    primary = get_primary_conversation(env, opened)
    assert primary['conversation']['id'] == opened
    assert primary['messages'] == []
    assert len(list_conversations(env)['conversations']) == 2


def test_unknown_preference_falls_back_to_latest_nonempty_history(env):
    older = create_conversation(env)['conversation']['id']
    latest = create_conversation(env)['conversation']['id']
    empty = create_conversation(env)['conversation']['id']
    seed_message(env, older, '茅台今天怎么样', '2026-10-14T00:00:00+00:00')
    seed_message(env, latest, '机器人ETF今天怎么样', '2026-10-15T00:00:00+00:00')
    with db_conn(env.db_path) as conn:
        conn.execute('UPDATE conversations SET updated_at=? WHERE id=?', ('2099-01-01T00:00:00+00:00', empty))
    primary = get_primary_conversation(env, "unknown' OR 1=1 --")
    assert primary['conversation']['id'] == latest
    assert primary['messages'][0]['content'] == '机器人ETF今天怎么样'
    assert len(list_conversations(env)['conversations']) == 3


def test_no_nonempty_history_creates_primary_without_deleting_empty_history(env):
    empty = create_conversation(env)['conversation']['id']
    primary = get_primary_conversation(env, 'unknown')
    assert primary['conversation']['id'] != empty
    assert get_conversation(env, empty)['messages'] == []
    assert len(list_conversations(env)['conversations']) == 2


def test_mapping_ignores_later_url_preferences_and_newer_history(env):
    selected = get_primary_conversation(env)['conversation']['id']
    later = create_conversation(env)['conversation']['id']
    seed_message(env, later, '港股创新药怎么样', '2099-01-01T00:00:00+00:00')
    assert get_primary_conversation(env, later)['conversation']['id'] == selected
    assert get_primary_conversation(env, 'missing')['conversation']['id'] == selected
    assert get_primary_conversation(env)['conversation']['id'] == selected
    assert get_conversation(env, later)['messages'][0]['content'] == '港股创新药怎么样'


def test_concurrent_initialization_creates_exactly_one_primary(env):
    callers = 8
    barrier = Barrier(callers)

    def load(_):
        barrier.wait(timeout=10)
        return get_primary_conversation(env)

    with ThreadPoolExecutor(max_workers=callers) as pool:
        results = list(pool.map(load, range(callers)))
    assert len({result['conversation']['id'] for result in results}) == 1
    assert sum(result['workspace']['initialized'] for result in results) == 1
    with db_conn(env.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM conversations').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM workspace_state').fetchone()[0] == 1


def test_concurrent_different_preferences_pick_one_without_merging(env):
    first = create_conversation(env)['conversation']['id']
    second = create_conversation(env)['conversation']['id']
    seed_message(env, first, '茅台今天怎么样', '2026-10-14T00:00:00+00:00')
    seed_message(env, second, '创新药今天整体表现怎么样', '2026-10-15T00:00:00+00:00')
    barrier = Barrier(2)

    def load(preferred):
        barrier.wait(timeout=10)
        return get_primary_conversation(env, preferred)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(load, (first, second)))
    assert len({result['conversation']['id'] for result in results}) == 1
    assert sum(result['workspace']['initialized'] for result in results) == 1
    assert get_conversation(env, first)['messages'][0]['content'] == '茅台今天怎么样'
    assert get_conversation(env, second)['messages'][0]['content'] == '创新药今天整体表现怎么样'
    assert len(list_conversations(env)['conversations']) == 2


def test_restart_keeps_owner_profile_and_memory_separate_from_history(env):
    first = create_conversation(env)['conversation']['id']
    second = create_conversation(env)['conversation']['id']
    seed_message(env, first, '茅台今天怎么样', '2026-10-14T00:00:00+00:00')
    seed_message(env, second, '创新药今天整体表现怎么样', '2026-10-15T00:00:00+00:00')
    with db_conn(env.db_path) as conn:
        confirm_profile(conn, first, {'max_loss_percent': 0})
        confirm_profile(conn, second, {'max_loss_percent': 30})
    get_primary_conversation(env, first)
    init_db(env.db_path)  # Same persistent file, as during a server restart.
    reopened = get_primary_conversation(env, second)
    history = get_conversation(env, second)
    assert reopened['conversation']['id'] == first and reopened['workspace']['initialized'] is False
    assert reopened['investor_profile']['fields']['max_loss_percent']['value'] == 0
    assert history['investor_profile']['fields']['max_loss_percent']['value'] == 30
    assert reopened['conversation_memory']['current_topic']['label'] == '贵州茅台'
    assert history['conversation_memory']['current_topic']['label'] == '创新药'
    assert len(reopened['messages']) == len(history['messages']) == 1
