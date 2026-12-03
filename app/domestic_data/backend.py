"""Run untrusted, potentially blocking SDK code in a killable child process.

The protocol uses a private result file, not SDK stdout. SDK output is discarded;
it cannot contaminate JSON or leak response bodies into the task event log.
"""
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from ..providers import ProviderError


def sdk_installed(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class SubprocessSDKBackend:
    def __init__(self, max_bytes=10 * 1024 * 1024, command=None, proxy=None):
        self.max_bytes = max_bytes
        self.command = command or [sys.executable, str(Path(__file__).with_name("worker.py"))]
        self.proxy = proxy

    @staticmethod
    def _kill(proc):
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
        proc.wait()

    def fetch(self, request, timeout, checkpoint=None):
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="domestic-sdk-") as directory:
            result_path = Path(directory) / "result.json"
            env = os.environ.copy()
            # requests in AKShare observes these variables; BaoStock's raw TCP
            # session does not. Never put the proxy URL into events or results.
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                env.pop(key, None)
            if self.proxy:
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    env[key] = self.proxy
            # Fixed command, fixed operation allowlist in worker; no shell.
            proc = subprocess.Popen(
                [*self.command, str(result_path)], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name == "posix", env=env,
            )
            try:
                proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
                proc.stdin.close()
                while proc.poll() is None:
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        raise ProviderError("provider_timeout", "国内数据 SDK 查询超时，工作进程已终止", True)
                    if checkpoint:
                        checkpoint()
                    try:
                        proc.wait(timeout=min(0.1, remaining))
                    except subprocess.TimeoutExpired:
                        pass
                if not result_path.is_file():
                    raise ProviderError("provider_process_error", "国内数据工作进程未返回有效结果", True)
                if result_path.stat().st_size > self.max_bytes:
                    raise ProviderError("response_too_large", "国内数据 SDK 响应超过字节预算")
                try:
                    financial = request.get('operation') in {'income', 'balance', 'cashflow'}
                    result = json.loads(result_path.read_text(encoding="utf-8"),
                                        **({'parse_float': str} if financial else {}))
                except (ValueError, UnicodeError):
                    raise ProviderError("invalid_response", "国内数据工作进程协议无效") from None
                if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
                    raise ProviderError("invalid_response", "国内数据工作进程响应格式无效")
                if not result["ok"]:
                    code = result.get("error_code", "provider_error")
                    if code not in {"dependency_missing", "no_data", "unsupported_market", "provider_error", "invalid_response"}:
                        code = "provider_error"
                    # Never expose arbitrary SDK exceptions (or credentials) to logs.
                    messages = {"dependency_missing": "请安装 requirements-data.txt 中的数据依赖",
                                "no_data": "数据来源未返回可用数据",
                                "unsupported_market": "数据接口不支持该交易市场"}
                    raise ProviderError(code, messages.get(code, "国内数据 SDK 查询失败"), code == "provider_error")
                data = result["result"]
                if financial and isinstance(data, dict) and isinstance(data.get('rows'), list):
                    # SDK/Pandas may already have converted upstream numbers to
                    # floats. Preserve the worker JSON lexeme without calling it
                    # original provider precision or silently restoring digits.
                    data['rows'] = [{**row, '_source_number_version': 'legacy-sdk-float-v1'}
                                    if isinstance(row, dict) else row for row in data['rows']]
                return data
            finally:
                self._kill(proc)
