#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DAEMON_BIN="$ROOT/daemon/.build/debug/memex-daemon"

if [[ ! -x "$DAEMON_BIN" ]]; then
  echo "Building memex-daemon..."
  (cd "$ROOT/daemon" && swift build)
fi

TMPD="$(mktemp -d /tmp/memex-e2e.XXXXXX)"
DAEMON_PID=""
cleanup() {
  if [[ -n "$DAEMON_PID" ]] && kill -0 "$DAEMON_PID" 2>/dev/null; then
    kill -TERM "$DAEMON_PID" 2>/dev/null || true
    wait "$DAEMON_PID" 2>/dev/null || true
  fi
  rm -rf "$TMPD"
}
trap cleanup EXIT

PORT=41998
"$DAEMON_BIN" --data-dir "$TMPD" --http-port "$PORT" --flush-interval 1 --no-monitors >"$TMPD/daemon.log" 2>&1 &
DAEMON_PID=$!

for _ in {1..40}; do
  if curl -sf "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && [[ -S "$TMPD/memex.sock" ]]; then
    break
  fi
  sleep 0.1
done

curl -sf "http://127.0.0.1:$PORT/health" | grep -q '"status":"ok"'

# 1. Zsh hook -> Unix socket
MEMEX_DATA_DIR="$TMPD" zsh -f -c '
  source "'"$ROOT"'/integrations/zsh/memex.zsh"
  cd "'"$ROOT"'"
  __memex_preexec "git status --short && echo \"hello memex 中文\""
  sleep 0.05
  (exit 0)
  __memex_precmd
  sleep 0.3
'

# 2. Browser extension batch -> HTTP POST
NOW_MS="$(python3 -c 'import time; print(int(time.time()*1000))')"
curl -sf -X POST "http://127.0.0.1:$PORT/v1/events" \
  -H "Content-Type: application/json" \
  -d "{\"events\":[
    {\"ts\":$NOW_MS,\"source\":\"browser\",\"event_type\":\"page_visit\",\"app\":\"browser\",\"context_key\":\"github.com\",\"text_content\":\"SQLite FTS5 Documentation https://github.com/sqlite/fts5\",\"payload\":{\"url\":\"https://github.com/sqlite/fts5\",\"title\":\"SQLite FTS5 Documentation\",\"domain\":\"github.com\",\"dwell_ms\":18500,\"tab_id\":7}}
  ]}" | grep -q '"accepted":1'

sleep 1.2
kill -TERM "$DAEMON_PID"
wait "$DAEMON_PID" || true
DAEMON_PID=""

# 3. Verify via Python CLI & MCP
cd "$ROOT/python"
MEMEX_DATA_DIR="$TMPD" uv run memex search "中文" --source terminal --json | grep -q '"context_key": "memex"'
MEMEX_DATA_DIR="$TMPD" uv run memex search "FTS5" --source browser --json | grep -q '"domain": "github.com"'
MEMEX_DATA_DIR="$TMPD" uv run memex digest | grep -q 'sessions'

echo "E2E PASSED"
