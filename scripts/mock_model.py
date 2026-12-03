#!/usr/bin/env python3
"""【测试替身 TEST DOUBLE】本地脚本化 OpenAI 兼容模型服务。

仅用于在无真实模型凭据时验证 Harness 工程行为（取消/超时/全链路接线），
输出为硬编码/脚本拼接内容，不代表任何真实研究能力，不构成端到端验证。

用法：
  MOCK_DELAY=0  python3 scripts/mock_model.py            # 常规（立即响应）
  MOCK_DELAY=5  python3 scripts/mock_model.py            # 每次调用延迟 5 秒（验证超时/取消）
  MOCK_ALWAYS_TOOL=1 python3 scripts/mock_model.py       # 永远要求调用工具（验证步数上限）
默认在 127.0.0.1:8788 监听 POST /v1/chat/completions。
"""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

DELAY = float(os.environ.get("MOCK_DELAY", "0"))
ALWAYS_TOOL = os.environ.get("MOCK_ALWAYS_TOOL") == "1"


def next_response(messages):
    """第一轮：发起检索；拿到工具结果后：产出引用真实 chunk 的报告。"""
    tool_results = [m for m in messages if m.get("role") == "tool"]
    has_tools_def = messages[-1].get("role") != "tool"

    if not tool_results and (ALWAYS_TOOL or has_tools_def):
        return {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "search_documents",
                             "arguments": json.dumps({"query": "毛利率"}, ensure_ascii=False)},
            }],
        }

    # 从真实的工具结果中提取引用（chunk_id 与摘录都来自检索工具的返回）
    citation = {}
    for m in reversed(tool_results):
        try:
            payload = json.loads(m["content"])
        except (json.JSONDecodeError, TypeError):
            continue
        if payload.get("ok") and payload.get("results"):
            first = payload["results"][0]
            snippet = first.get("snippet", "")
            citation = {
                "source_id": first["source_id"],
                "chunk_id": first["chunk_id"],
                "excerpt": snippet.replace("…", "")[:25],
            }
            break

    report = {
        "question_scope": {"question": "（mock 演示）材料营收与毛利率",
                           "scope_notes": ["本报告由测试替身 mock 模型生成，仅验证工程链路"]},
        "summary": "【mock 输出·非真实研究】通过真实工具链检索到了材料片段并引用。",
        "key_findings": [
            {"type": "fact", "text": "【mock】材料中包含毛利率相关表述。",
             "citations": [citation]} if citation else
            {"type": "fact", "text": "【mock】未检索到可引用内容。", "citations": []},
        ],
        "limitations": ["本报告由脚本化 mock 生成，不代表真实模型能力",
                        "仅基于用户提供的材料"],
    }
    return {"role": "assistant",
            "content": "```json\n" + json.dumps(report, ensure_ascii=False) + "\n```"}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if DELAY:
            time.sleep(DELAY)
        message = next_response(body.get("messages", []))
        out = {
            "choices": [{"message": message, "finish_reason":
                         "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 111, "completion_tokens": 22},
        }
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        print("[mock]", *args)


if __name__ == "__main__":
    print(f"【测试替身】mock 模型服务 http://127.0.0.1:8788/v1 "
          f"(DELAY={DELAY}, ALWAYS_TOOL={ALWAYS_TOOL})")
    HTTPServer(("127.0.0.1", 8788), Handler).serve_forever()
