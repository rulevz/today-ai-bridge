#!/usr/bin/env bash
# End-to-end test of the bridge against the local mock today.ai.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8791}"
export TODAY_COOKIE='mock_session=1'
export TODAY_WEB_BASE='http://127.0.0.1:9788'
export TODAY_API_BASE='http://127.0.0.1:9788'
export TODAY_DEBUG="${TODAY_DEBUG:-0}"

python3 -m uvicorn mock_today:app --port 9788 --log-level warning &
MOCK=$!
python3 -m uvicorn server:app --port "$PORT" --log-level warning &
BR=$!
trap 'kill $MOCK $BR 2>/dev/null || true' EXIT
sleep 2

echo "--- /v1/models ---"
curl -s "http://127.0.0.1:$PORT/v1/models" | python3 -m json.tool

echo "--- non-stream chat ---"
curl -s "http://127.0.0.1:$PORT/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"today","messages":[{"role":"user","content":"halo"}]}' | python3 -m json.tool

echo "--- stream chat ---"
curl -sN "http://127.0.0.1:$PORT/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"today","stream":true,"messages":[{"role":"user","content":"halo"}]}'
