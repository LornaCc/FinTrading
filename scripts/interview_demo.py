#!/usr/bin/env python3
"""Serve an explicitly labelled replay of a saved run from an isolated DB copy.

No model calls are made. Existing messages, events and metrics are not rewritten.
Run from research-agent: .venv/bin/python scripts/interview_demo.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timezone
import uuid
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "data/interview-demo/rehearsal-20261029/app.db"

REPLAY_STYLE = """
<style>
:root { --replay-banner-height: 76px; }
body { padding-top: var(--replay-banner-height) !important; }
#interview-replay-banner {
  position: fixed; z-index: 10000; inset: 0 0 auto; box-sizing: border-box;
  height: var(--replay-banner-height); padding: 12px 24px;
  background: #eaf4ef; border-bottom: 1px solid #9ac7b6; color: #153f33;
  font: 14px/1.7 -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif;
}
#interview-replay-banner strong { display: block; font-size: 16px; }
#interview-replay-banner span { display: block; font-size: 12px; }
.app-shell { height: calc(100dvh - var(--replay-banner-height)) !important; min-height: 0 !important; }
@media (max-width: 600px) {
  :root { --replay-banner-height: 96px; }
  #interview-replay-banner { padding: 10px 14px; }
}
</style>
"""

REPLAY_BANNER = """
<aside id="interview-replay-banner" role="note" aria-label="演示回看说明">
  <strong>已保存的真实运行回看，非现场生成</strong>
  <span>当前页面读取独立副本；可展开执行记录、来源和记忆。发送、上传及修改操作已禁用。</span>
</aside>
"""

REPLAY_SCRIPT = """
<script>
(() => {
  const blocked = [
    'input', 'textarea', 'select', '#send-btn', '#chat-upload-btn', '#chat-url-btn',
    '#memory-clear', '#profile-form button', '#sec-newjob button', '#sec-materials button',
    '#cancel-btn', '[data-cancel-job]', '[data-retry-message]', '[data-suggestion]',
    '[data-del]', '.example', '#retry-send-btn', '#discard-send-btn'
  ].join(',');
  function disableWrites() {
    document.querySelectorAll(blocked).forEach(el => {
      if (!el.disabled) el.disabled = true;
      if (el.title !== '已保存运行回看：修改操作已禁用')
        el.title = '已保存运行回看：修改操作已禁用';
    });
    const input = document.getElementById('chat-input');
    if (input && input.placeholder !== '只读回看：查看上方真实问答与执行记录')
      input.placeholder = '只读回看：查看上方真实问答与执行记录';
    const status = document.getElementById('composer-status');
    if (status && status.textContent !== '已保存结果 · 不调用模型')
      status.textContent = '已保存结果 · 不调用模型';
  }
  document.addEventListener('submit', event => {
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  document.addEventListener('click', event => {
    if (event.target.closest(blocked)) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  disableWrites();
  new MutationObserver(disableWrites).observe(document.body, {
    childList: true, subtree: true, attributes: true,
    attributeFilter: ['disabled', 'placeholder']
  });
})();
</script>
"""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_copy(source: Path, output: Path) -> Path:
    """Use SQLite's backup API so committed WAL content is copied consistently."""
    if not source.is_file():
        raise ValueError(f"源数据库不存在：{source}")
    source_hash_before = sha256(source)
    output.mkdir(parents=True, exist_ok=False)
    destination = output / "app.db"
    try:
        source_conn = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
        try:
            with sqlite3.connect(destination) as copied:
                source_conn.backup(copied)
                if copied.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("复制的 SQLite 数据库完整性检查未通过")
        finally:
            source_conn.close()
        receipt = {
            "purpose": "saved_real_run_replay_not_live_generation",
            "source_db": str(source),
            "source_file_sha256_before_backup": source_hash_before,
            "source_file_sha256_after_backup": sha256(source),
            "snapshot_db": str(destination),
            "snapshot_sha256_before_app_startup": sha256(destination),
            "copied_at": datetime.now(timezone.utc).isoformat(),
            "copy_method": "sqlite3.Connection.backup from mode=ro source",
            "note": "App startup may migrate the disposable copy; original run contents are preserved in the source.",
        }
        (output / "provenance.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except Exception:
        # Keep incomplete copies for diagnosis; never touch or delete the source.
        raise
    return destination


class ReplayOnly:
    """Keep the existing viewer, but reject all business writes at the server."""

    def __init__(self, app, web_dir: Path):
        from starlette.responses import HTMLResponse, JSONResponse

        self.app = app
        self.HTMLResponse = HTMLResponse
        self.JSONResponse = JSONResponse
        self.pages = {}
        for route, filename in (("/", "index.html"), ("/research", "research.html")):
            content = (web_dir / filename).read_text(encoding="utf-8")
            content = content.replace("</head>", REPLAY_STYLE + "</head>", 1)
            content = content.replace("<body>", "<body>" + REPLAY_BANNER, 1)
            content = content.replace("</body>", REPLAY_SCRIPT + "</body>", 1)
            self.pages[route] = content

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope["method"].upper()
        path = scope["path"]
        allowed = method in {"GET", "HEAD", "OPTIONS"} or (
            method == "POST" and path == "/api/workspace/conversation"
        )
        if not allowed:
            response = self.JSONResponse(
                {"detail": "已保存的真实运行回看：写入和模型调用已禁用。"}, status_code=403
            )
            await response(scope, receive, send)
            return
        if method == "GET" and path in self.pages:
            response = self.HTMLResponse(self.pages[path], headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, default=DEFAULT_SOURCE,
                        help="保存真实运行的 SQLite 数据库；只读打开")
    parser.add_argument("--output-dir", type=Path,
                        help="新建的副本目录，必须不存在；默认 data/interview-demo/replay-时间-随机ID")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port 必须介于 1 和 65535")
    source = args.source_db.expanduser().resolve()
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
    output = (args.output_dir.expanduser().resolve() if args.output_dir else
              ROOT / "data/interview-demo" / f"replay-{stamp}-{uuid.uuid4().hex[:8]}")
    try:
        snapshot = prepare_copy(source, output)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))
    # Set before importing the application; .env does not override existing values.
    os.environ["DATA_DIR"] = str(output)
    sys.path.insert(0, str(ROOT))
    from app.main import app, WEB_DIR
    import uvicorn

    print("已保存的真实运行回看，非现场生成", flush=True)
    print(f"源数据库（不修改）：{source}", flush=True)
    print(f"独立副本：{snapshot}", flush=True)
    print(f"来源记录：{output / 'provenance.json'}", flush=True)
    print(f"打开 http://127.0.0.1:{args.port}/ （发送、上传及修改已禁用）", flush=True)
    uvicorn.run(ReplayOnly(app, WEB_DIR), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
