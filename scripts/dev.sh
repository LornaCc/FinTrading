#!/usr/bin/env bash
# 本地开发启动（默认只监听 127.0.0.1）
set -e
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
echo "启动 http://$HOST:$PORT （默认仅本地；配置 .env 后请重启生效）"
exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT"
