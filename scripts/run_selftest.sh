#!/usr/bin/env bash
# 一键启动 Docker Compose 并运行自测。
# 若本机没有 docker，则回退为对已在 BASE_URL 运行的服务执行 HTTP 自测；
# 也可以直接用 --inprocess 跑引擎级自测：python3 scripts/selftest.py --inprocess
set -euo pipefail
cd "$(dirname "$0")/.."

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "[run_selftest] 使用 Docker Compose 构建并启动..."
  docker compose up -d --build
  echo "[run_selftest] 等待 /health ..."
  for i in $(seq 1 60); do
    if python3 - <<PY 2>/dev/null
import urllib.request,sys
try:
    r=urllib.request.urlopen("${BASE_URL}/health",timeout=2)
    sys.exit(0 if r.status==200 else 1)
except Exception:
    sys.exit(1)
PY
    then
      echo "[run_selftest] 服务已就绪"
      break
    fi
    sleep 1
    if [ "$i" -eq 60 ]; then
      echo "[run_selftest] 服务等待超时，输出容器日志：" >&2
      docker compose logs --tail=100 app >&2 || true
      exit 1
    fi
  done
  echo "[run_selftest] 在容器内执行自测..."
  docker compose exec -T app python scripts/selftest.py --base-url "${BASE_URL}"
  echo "[run_selftest] 在容器内执行取消/收尾专项自测..."
  docker compose exec -T app python scripts/selftest_cancel.py --base-url "${BASE_URL}"
else
  echo "[run_selftest] 未检测到 docker compose；直接对 ${BASE_URL} 执行 HTTP 自测。"
  echo "            若服务未启动，请先运行："
  echo "            python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000"
  python3 scripts/selftest.py --base-url "${BASE_URL}"
  python3 scripts/selftest_cancel.py --base-url "${BASE_URL}"
fi
