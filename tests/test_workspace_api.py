"""Single-primary workspace API contracts, without external services or keys."""
import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import db_conn


@pytest.fixture
def client(env, monkeypatch):
    import app.assistant as assistant
    from app.main import app

    monkeypatch.setattr(assistant, 'start_conversation_thread', lambda *args: None)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request',
                        lambda *args: (_ for _ in ()).throw(AssertionError('unexpected network')))
    with TestClient(app) as api:
        yield env, api


def test_api_adopts_once_and_preserves_messages_profile_and_memory(client):
    _, api = client
    first = api.post('/api/conversations').json()['conversation']['id']
    other = api.post('/api/conversations').json()['conversation']['id']
    sent = api.post(f'/api/conversations/{first}/messages',
                    json={'content': '创新药今天整体表现怎么样'}).json()
    assert api.post(f"/api/jobs/{sent['job_id']}/cancel").status_code == 200
    assert api.put(f'/api/conversations/{first}/investor-profile',
                   json={'fields': {'max_loss_percent': 0}}).status_code == 200
    assert api.put(f'/api/conversations/{other}/investor-profile',
                   json={'fields': {'max_loss_percent': 30}}).status_code == 200
    before = api.get(f'/api/conversations/{first}').json()

    opened = api.post('/api/workspace/conversation', json={'preferred_conversation_id': first})
    assert opened.status_code == 200
    payload = opened.json()
    assert payload['workspace'] == {'mode': 'single_primary', 'conversation_id': first, 'initialized': True}
    for key in ('conversation', 'messages', 'investor_profile', 'conversation_memory'):
        assert payload[key] == before[key]
    assert payload['conversation_memory']['current_topic']['label'] == '创新药'
    assert payload['investor_profile']['fields']['max_loss_percent']['value'] == 0

    again = api.post('/api/workspace/conversation', json={'preferred_conversation_id': other}).json()
    assert again['conversation']['id'] == first and again['workspace']['initialized'] is False
    assert again['messages'] == before['messages']
    assert again['investor_profile']['fields']['max_loss_percent']['value'] == 0
    historical = api.get(f'/api/conversations/{other}').json()
    assert historical['messages'] == [] and historical['conversation_memory']['current_topic'] is None
    assert historical['investor_profile']['fields']['max_loss_percent']['value'] == 30
    assert len(api.get('/api/conversations').json()['conversations']) == 2


def test_invalid_workspace_requests_do_not_initialize_or_expose_workspace(client):
    settings, api = client
    historical = api.post('/api/conversations').json()['conversation']['id']
    invalid_requests = [
        {'preferred_conversation_id': ''}, {'preferred_conversation_id': 'V' * 101},
        {'preferred_conversation_id': 123}, {'preferred_conversation_id': []},
        {'preferred_conversation_id': historical, 'reset': True},
    ]
    for body in invalid_requests:
        response = api.post('/api/workspace/conversation', json=body)
        assert response.status_code == 422
        assert set(response.json()) == {'detail'}
    assert api.post('/api/workspace/conversation').status_code == 422
    with db_conn(settings.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM workspace_state').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM conversations').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM jobs').fetchone()[0] == 0
    response = api.post('/api/workspace/conversation', json={})
    assert response.status_code == 200 and response.json()['workspace']['initialized'] is True
    assert response.json()['conversation']['id'] != historical  # Empty history is retained separately.


def test_config_advertises_single_primary_without_creating_workspace(client):
    settings, api = client
    response = api.get('/api/config')
    assert response.status_code == 200
    config = response.json()
    assert config['capabilities']['workspace_mode'] == 'single_primary'
    assert 'model_api_key' not in config and 'search_api_key' not in config
    with db_conn(settings.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM workspace_state').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM conversations').fetchone()[0] == 0
