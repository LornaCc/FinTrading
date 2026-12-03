"""模型适配层：所有模型调用集中在这里。

默认实现 OpenAI 兼容 Chat Completions（OpenAI / 智谱 GLM / DeepSeek / Qwen 等均可）。
替换模型服务时只需实现 ModelAdapter 接口并在 build_adapter 注册。
- 只保留 content 与 tool_calls；模型返回的私有思维过程（reasoning_content 等）一律丢弃，不存储、不展示。
- 仅对临时性错误（网络 / 超时 / 429 / 5xx）做有限重试；4xx 参数类错误直接失败，不重试。
"""
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable

import httpx

from ..config import Settings


class ModelError(Exception):
    """模型调用失败（fatal，不重试）。"""


class TransientModelError(Exception):
    """临时性错误：网络抖动 / 超时 / 429 / 5xx，可有限重试。"""


class ModelNotConfigured(ModelError):
    pass


class ModelDeadlineExceeded(ModelError):
    """任务总时限已到：适配器内部的重试被 deadline 约束中止。"""


@dataclass
class ModelResponse:
    message: dict  # {"role": "assistant", "content": str|None, "tool_calls": [...]|None}
    finish_reason: str | None = None
    usage: dict = field(default_factory=dict)  # {"prompt_tokens": int, "completion_tokens": int}


class ModelAdapter:
    name = "base"

    def chat(self, messages: list[dict], tools: list[dict] | None,
             timeout: float, deadline: float | None = None) -> ModelResponse:
        raise NotImplementedError


class OpenAICompatAdapter(ModelAdapter):
    name = "openai_compatible"

    def __init__(self, api_base: str, api_key: str, model: str, retries: int = 3,
                 attempt_callback: Callable[[dict], None] | None = None, proxy: str | None = None,
                 *, budget=None, trace=None, request_scope=None, job_id=None):
        if not (api_base and api_key and model):
            raise ModelNotConfigured(
                "模型未配置：请在服务端 .env 中设置 MODEL_API_BASE、MODEL_API_KEY、MODEL_NAME"
            )
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.retries = max(1, retries)
        self.attempt_callback = attempt_callback
        self.proxy = proxy
        self.budget, self.trace = budget, trace
        self.request_scope, self.job_id = request_scope, job_id

    def _notify(self, name: str, **details) -> None:
        if self.attempt_callback:
            self.attempt_callback({"name": name, **details})

    def _post(self, payload: dict, timeout: float, deadline: float | None = None) -> dict:
        """deadline 约束尝试、各网络阶段和退避。

        HTTPX timeout 是各阶段/读空闲时限，不能中断持续返回字节的响应，
        并非严格墙钟时限；返回后再次检查 deadline，拒绝迟到结果。
        """
        url = f"{self.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Content-Type": "application/json"}
        last_exc: Exception | None = None
        for attempt in range(self.retries):
            phase_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ModelDeadlineExceeded(
                        f"任务总时限已到，中止第 {attempt + 1} 次模型调用尝试")
                phase_timeout = min(timeout, remaining)
            self._notify("request_started", attempt=attempt + 1, max_attempts=self.retries)
            ticket = self.budget.reserve(payload, job_id=self.job_id) if self.budget is not None else None
            t0 = time.monotonic()
            try:
                if self.trace:
                    self.trace('model_request', {'request_id': ticket, 'job_id': self.job_id,
                                                 'attempt': attempt + 1, 'payload': payload})
                with self.request_scope(url) if self.request_scope else nullcontext():
                    resp = httpx.post(
                        url, json=payload, headers=headers,
                        timeout=httpx.Timeout(connect=min(10.0, phase_timeout),
                                              read=phase_timeout,
                                              write=min(30.0, phase_timeout),
                                              pool=min(10.0, phase_timeout)),
                        trust_env=False,
                        proxy=self.proxy,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_exc = TransientModelError(f"网络错误：{type(e).__name__}: {e}")
                self._notify("attempt_failed", attempt=attempt + 1,
                             error_type=type(e).__name__, retryable=True,
                             duration_ms=int((time.monotonic() - t0) * 1000))
            else:
                if resp.status_code >= 500 or resp.status_code == 429 or resp.status_code == 408:
                    last_exc = TransientModelError(
                        f"服务临时不可用：HTTP {resp.status_code}")
                elif resp.status_code >= 400:
                    self._notify("attempt_failed", attempt=attempt + 1,
                                 status_code=resp.status_code, retryable=False,
                                 duration_ms=int((time.monotonic() - t0) * 1000))
                    raise ModelError(
                        f"模型服务返回 HTTP {resp.status_code}：{resp.text[:500]}")
                else:
                    try:
                        data = resp.json()
                    except ValueError as e:
                        raise ModelError("模型响应不是合法 JSON") from e
                    if self.budget is not None:
                        self.budget.settle(ticket, data.get('usage'))
                    if self.trace:
                        choices = data.get('choices') or []
                        first = choices[0] if isinstance(choices, list) and choices else {}
                        message = first.get('message') if isinstance(first, dict) else {}
                        message = message if isinstance(message, dict) else {}
                        self.trace('model_response', {'request_id': ticket, 'job_id': self.job_id,
                            'message': {key: message[key] for key in ('role', 'content', 'tool_calls') if key in message},
                            'usage': data.get('usage'), 'elapsed_seconds': time.monotonic() - t0})
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ModelDeadlineExceeded("模型响应返回时任务总时限已到")
                    return data
                self._notify("attempt_failed", attempt=attempt + 1,
                             status_code=resp.status_code, retryable=True,
                             duration_ms=int((time.monotonic() - t0) * 1000))
            finally:
                if self.budget is not None:
                    self.budget.unknown(ticket)
            if deadline is not None and time.monotonic() >= deadline:
                raise ModelDeadlineExceeded("模型请求失败时任务总时限已到")
            if attempt < self.retries - 1:
                backoff = min(2 ** attempt, 5)  # 1s, 2s 退避
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ModelDeadlineExceeded("任务总时限已到，停止重试")
                    backoff = min(backoff, remaining)
                self._notify("retry", attempt=attempt + 1, next_attempt=attempt + 2,
                             backoff_seconds=backoff)
                time.sleep(backoff)
        raise last_exc or TransientModelError("未知临时错误")

    def chat(self, messages: list[dict], tools: list[dict] | None,
             timeout: float, deadline: float | None = None) -> ModelResponse:
        payload: dict = {"model": self.model, "messages": messages}
        payload.update(self._provider_options())
        if self.budget is not None:
            payload['max_tokens'] = self.budget.limits['output_per_request']
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = self._post(payload, timeout, deadline)
        try:
            choices = data["choices"]
            msg = dict(choices[0]["message"])
            # 丢弃任何私有思维过程字段，只保留对外内容与工具调用
            for k in list(msg.keys()):
                if k not in ("role", "content", "tool_calls"):
                    msg.pop(k)
            usage = data.get("usage") or {}
            return ModelResponse(
                message=msg,
                finish_reason=choices[0].get("finish_reason"),
                usage=dict(usage),
            )
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError(f"模型响应格式异常：{e}") from e

    def _provider_options(self) -> dict:
        return {}


class DeepSeekAdapter(OpenAICompatAdapter):
    """明确关闭思考模式，使只保留公开消息的工具协议可以多轮调用。"""

    name = "deepseek"

    def _provider_options(self) -> dict:
        return {"thinking": {"type": "disabled"}}


def build_adapter(settings: Settings,
                  attempt_callback: Callable[[dict], None] | None = None, **runtime_options) -> ModelAdapter:
    if not settings.model_configured:
        raise ModelNotConfigured(
            "模型未配置：请在服务端 .env 中设置 MODEL_API_BASE、MODEL_API_KEY、MODEL_NAME"
        )
    if settings.model_provider in ("openai_compatible", "deepseek"):
        adapter_type = (DeepSeekAdapter if settings.model_provider == "deepseek"
                        else OpenAICompatAdapter)
        return adapter_type(
            settings.model_api_base, settings.model_api_key,
            settings.model_name, settings.model_retries, attempt_callback,
            proxy=getattr(settings, 'outbound_proxy_url', None), **runtime_options)
    raise ModelError(f"未知的 MODEL_PROVIDER：{settings.model_provider}")
