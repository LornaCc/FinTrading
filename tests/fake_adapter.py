"""【测试替身 TEST DOUBLE】脚本化模型适配器。

只在 pytest 软件测试中使用，用于验证 Agent 循环 / 状态机的工程行为。
它不调用真实模型，其输出不代表真实研究能力，相关测试通过不等于端到端验证通过。
"""
from app.model.adapter import ModelResponse, ModelError


def tool_call_response(call_id: str, name: str, args: dict) -> ModelResponse:
    import json

    return ModelResponse(
        message={"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        ]},
        finish_reason="tool_calls",
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def final_response(report: dict, wrap_in_fence: bool = True) -> ModelResponse:
    import json

    text = json.dumps(report, ensure_ascii=False)
    content = f"```json\n{text}\n```" if wrap_in_fence else text
    return ModelResponse(
        message={"role": "assistant", "content": content},
        finish_reason="stop",
        usage={"prompt_tokens": 20, "completion_tokens": 50},
    )


class FakeAdapter:
    """按脚本依次返回响应；脚本项可为 ModelResponse、Exception 或 callable(messages)->上述。"""

    name = "fake (test double)"

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def chat(self, messages, tools, timeout, deadline=None):
        # 记录完整消息快照，供协议断言（tool_call_id 对应关系等）
        self.calls.append({"messages": [dict(m) for m in messages],
                           "tools": tools is not None,
                           "deadline": deadline})
        if not self.script:
            # 未提供独立复核/修正响应代表测试服务不可用，绝不自动制造supports结果。
            raise ModelError("测试替身未提供额外模型响应")
        action = self.script.pop(0)
        if callable(action):
            action = action(messages)
        if isinstance(action, Exception):
            raise action
        return action
