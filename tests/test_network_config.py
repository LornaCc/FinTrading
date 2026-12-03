"""显式代理配置与模型传输隔离；不调用真实代理或模型。"""
from dataclasses import replace

import httpx
import pytest

from app.config import get_settings, reset_settings_cache
from app.model.adapter import build_adapter


@pytest.mark.parametrize('proxy', ['socks5://localhost:7890', 'http://', 'http://localhost:99999',
                                 'http://localhost:7890/path', 'http://localhost:7890?key=test-double'])
def test_invalid_proxy_config_does_not_echo_its_value(env, monkeypatch, proxy):
    monkeypatch.setenv('OUTBOUND_PROXY_URL', proxy)
    reset_settings_cache()
    with pytest.raises(ValueError) as error:
        get_settings()
    assert str(error.value) == 'OUTBOUND_PROXY_URL 必须为有效 HTTP(S) 代理地址'


def test_model_uses_explicit_proxy_with_tls_and_environment_isolation(env, monkeypatch):
    settings = replace(env, model_api_base='https://model.example.test', model_api_key='TEST_DOUBLE_ONLY',
                       model_name='test-model', outbound_proxy_url='http://127.0.0.1:7890')
    captured = []
    def fake_post(url, **kwargs):
        captured.append(kwargs)
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'test reply'}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', fake_post)
    response = build_adapter(settings).chat([{'role': 'user', 'content': 'test question'}], None, timeout=1)
    assert response.message['content'] == 'test reply'
    assert captured[0]['proxy'] == settings.outbound_proxy_url and captured[0]['trust_env'] is False
    assert captured[0].get('verify', True) is True
