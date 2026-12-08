#!/usr/bin/env zsh
# test_zsh_hook.sh — end-to-end test for integrations/zsh/memex.zsh
#
# Spins up throwaway Unix-domain-socket servers in a temp dir, sources the
# hook in zsh subshells, fires the preexec/precmd hooks with nasty commands
# (quotes, pipes, newlines, tabs, control chars, unicode, git repos) and
# verifies the daemon receives exactly the NDJSON envelope from docs/design.md,
# without the hook ever blocking or writing to stderr.

emulate -L zsh
set -u
zmodload zsh/datetime

root=${0:A:h}
hook=$root/memex.zsh

if [[ ! -r $hook ]]; then
  print -ru2 -- "FAIL: cannot read $hook"
  exit 1
fi

if ! (( $+commands[python3] )); then
  print -ru2 -- "FAIL: python3 is required for the test server/validator"
  exit 1
fi

tmp=$(mktemp -d /tmp/memex-zsh-test.XXXXXX) || exit 1
pids=()
cleanup() {
  local p
  for p in $pids; do
    kill "$p" 2>/dev/null
  done
  rm -rf -- "$tmp"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

sock=$tmp/memex.sock
received=$tmp/received.ndjson
expected=$tmp/expected.bin
timing=$tmp/timing.txt
stderr_file=$tmp/hook-stderr.txt
: > "$expected"
: > "$timing"
: > "$stderr_file"

fail() { print -ru2 -- "FAIL: $*"; exit 1 }

# ---------------------------------------------------------------------------
# Unix socket server:
#   server.py SOCK OUT EXPECTED_LINES TIMEOUT_SEC [collect|slow|stale]
# ---------------------------------------------------------------------------
cat > "$tmp/server.py" <<'PY'
import os
import socket
import sys
import time

sock_path, out_path = sys.argv[1], sys.argv[2]
expect = int(sys.argv[3])
timeout = float(sys.argv[4])
mode = sys.argv[5] if len(sys.argv) > 5 else "collect"

try:
    os.unlink(sock_path)
except FileNotFoundError:
    pass

srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.settimeout(0.1)
deadline = time.monotonic() + timeout

if mode == "stale":
    # Leave a bound-but-dead socket file behind, then exit.
    srv.close()
    sys.exit(0)

srv.listen(64)

if mode == "slow":
    # Accept but never read: proves the hook does not wait on the socket.
    held = []
    while time.monotonic() < deadline:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        held.append(conn)
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    srv.close()
    sys.exit(0)

lines = 0
with open(out_path, "ab", buffering=0) as out:
    while lines < expect and time.monotonic() < deadline:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        conn.settimeout(2.0)
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except (socket.timeout, OSError):
            pass
        finally:
            conn.close()
        for line in buf.split(b"\n"):
            if not line.strip():
                continue
            out.write(line + b"\n")
            lines += 1
            if lines >= expect:
                break
srv.close()
PY

start_server() { # sock out expected timeout mode; sets REPLY to the pid
  python3 "$tmp/server.py" "$1" "$2" "$3" "$4" "$5" >/dev/null 2>&1 &
  REPLY=$!
  pids+=($REPLY)
  local i
  for i in {1..100}; do
    [[ -S $1 ]] && break
    sleep 0.05
  done
  [[ -S $1 ]] || fail "server socket $1 never appeared"
}

start_server "$sock" "$received" 7 15 collect
main_pid=$REPLY

# ---------------------------------------------------------------------------
# Test fixtures: a real git repo, a non-repo dir, and a worktree-style repo
# (plain file `.git` containing `gitdir: ...`).
# ---------------------------------------------------------------------------
repo_dir=$tmp/git-repo
plain_dir=$tmp/plain-dir
wt_dir=$tmp/wt-main
wt_gitdir=$tmp/wt-gitdir
mkdir -p -- "$repo_dir" "$plain_dir" "$wt_dir" "$wt_gitdir"

mkdir -p -- "$repo_dir/.git"
if (( $+commands[git] )); then
  command git -C "$repo_dir" init -q >/dev/null 2>&1 || true
fi
print -r -- 'ref: refs/heads/memex-test-branch' > "$repo_dir/.git/HEAD"

print -r -- 'ref: refs/heads/wt-branch' > "$wt_gitdir/HEAD"
print -r -- "gitdir: $wt_gitdir" > "$wt_dir/.git"

# ---------------------------------------------------------------------------
# Command fixtures (built with variables so no eval/quoting surprises).
# ---------------------------------------------------------------------------
dq='"'
cmd1="echo ${dq}hello | world${dq} && printf '%s\\n' ${dq}it's fine${dq}"
cmd2="printf '%s' \"tab"$'\t'"here"$'\n'"new line \\ backslash ${dq}dq${dq} 日本語 🚀\""
cmd3='ls -la | grep "日本" | wc -l'
cmd4="echo ctrl"$'\x01'" end"$'\x1f'" trailing"$'\n'
cmd5='git status --short'
cmd6='false'
cmd7='echo "$HOME" $(date) `${x}` ; && | > < * ? [a] {1..2}'

# ---------------------------------------------------------------------------
# Drive the hooks. Expected records: code RS cwd RS repo RS branch RS cmd RS
# ---------------------------------------------------------------------------
(
  export MEMEX_DATA_DIR=$tmp
  export MEMEX_SOCK=$sock
  unset MEMEX_DISABLED 2>/dev/null
  source "$hook"

  run_case() {
    local cmd=$1 code=$2 dir=$3 repo=$4 branch=$5
    cd -- "$dir" || return 1

    local t0=$EPOCHREALTIME
    __memex_preexec "$cmd"
    local t1=$EPOCHREALTIME
    ( exit "$code" )
    __memex_precmd
    local t2=$EPOCHREALTIME

    printf 'preexec %.3f\n' $(( (t1 - t0) * 1000 )) >> "$timing"
    printf 'precmd %.3f\n'  $(( (t2 - t1) * 1000 )) >> "$timing"
    print -rn -- "$code"$'\x1e'"$PWD"$'\x1e'"$repo"$'\x1e'"$branch"$'\x1e'"$cmd"$'\x1e' >> "$expected"
  }

  run_case "$cmd1" 0 "$repo_dir"  git-repo memex-test-branch
  run_case "$cmd2" 3 "$repo_dir"  git-repo memex-test-branch
  run_case "$cmd3" 0 "$plain_dir" ""       ""
  run_case "$cmd4" 0 "$plain_dir" ""       ""
  run_case "$cmd5" 0 "$wt_dir"    wt-main  wt-branch
  run_case "$cmd6" 1 "$plain_dir" ""       ""
  run_case "$cmd7" 0 "$plain_dir" ""       ""

  # Empty and whitespace-only command lines must never produce an event.
  cd -- "$plain_dir"
  __memex_preexec '   '
  ( exit 0 )
  __memex_precmd
  __memex_preexec ''
  ( exit 0 )
  __memex_precmd
) 2>>"$stderr_file"

if ! wait "$main_pid"; then
  fail "test server exited abnormally"
fi

# ---------------------------------------------------------------------------
# Assertions on the received NDJSON.
# ---------------------------------------------------------------------------
python3 - "$received" "$expected" "$timing" <<'PY'
import json
import os
import sys

received_path, expected_path, timing_path = sys.argv[1:4]


def fail(msg):
    print("FAIL: " + msg, file=sys.stderr)
    sys.exit(1)


raw = open(expected_path, "rb").read()
parts = raw.split(b"\x1e")
if parts and parts[-1] == b"":
    parts.pop()
if len(parts) % 5 != 0:
    fail("corrupt expected-record file (%d fields)" % len(parts))

records = []
for i in range(0, len(parts), 5):
    code = int(parts[i].decode())
    cwd = parts[i + 1].decode()
    repo = parts[i + 2].decode()
    branch = parts[i + 3].decode()
    cmd = parts[i + 4].decode()
    records.append({"cmd": cmd, "code": code, "cwd": cwd, "repo": repo, "branch": branch})

by_cmd = {}
for r in records:
    if r["cmd"] in by_cmd:
        fail("duplicate test command: %r" % r["cmd"])
    by_cmd[r["cmd"]] = r

lines = open(received_path, "rb").read().split(b"\n")
lines = [ln for ln in lines if ln.strip()]

if len(lines) != len(records):
    fail("expected %d events, received %d" % (len(records), len(lines)))

required_keys = {"ts", "source", "event_type", "app", "context_key", "text_content", "payload"}
payload_keys = {"command", "cwd", "git_repo", "git_branch", "exit_code", "duration_ms"}

seen = set()
for idx, line in enumerate(lines):
    try:
        ev = json.loads(line)
    except Exception as exc:
        fail("event %d is not valid JSON: %s (%r)" % (idx, exc, line[:300]))
    if not isinstance(ev, dict):
        fail("event %d is not a JSON object" % idx)
    if set(ev) != required_keys:
        fail("event %d has wrong envelope keys: %r" % (idx, sorted(ev)))
    if ev["source"] != "terminal" or ev["event_type"] != "cmd_exec" or ev["app"] != "zsh":
        fail("event %d has wrong source/event_type/app: %r" % (idx, ev))
    if not isinstance(ev["ts"], int) or ev["ts"] < 1_600_000_000_000:
        fail("event %d has bad ts: %r" % (idx, ev["ts"]))
    if not isinstance(ev["context_key"], str) or not isinstance(ev["text_content"], str):
        fail("event %d has non-string context_key/text_content" % idx)

    payload = ev["payload"]
    if not isinstance(payload, dict) or set(payload) != payload_keys:
        fail("event %d has wrong payload keys: %r" % (idx, payload))
    if not isinstance(payload["command"], str) or not isinstance(payload["cwd"], str):
        fail("event %d command/cwd are not strings" % idx)
    if not isinstance(payload["git_repo"], str) or not isinstance(payload["git_branch"], str):
        fail("event %d git fields are not strings" % idx)
    if not isinstance(payload["exit_code"], int):
        fail("event %d exit_code is not an int" % idx)
    if not isinstance(payload["duration_ms"], int) or payload["duration_ms"] < 0:
        fail("event %d duration_ms is not a non-negative int" % idx)

    cmd = payload["command"]
    if cmd not in by_cmd:
        fail("unexpected command received: %r" % cmd)
    if cmd in seen:
        fail("duplicate command received: %r" % cmd)
    seen.add(cmd)
    rec = by_cmd[cmd]

    if payload["exit_code"] != rec["code"]:
        fail("exit_code mismatch for %r: got %r want %r" % (cmd, payload["exit_code"], rec["code"]))
    if payload["cwd"] != rec["cwd"]:
        fail("cwd mismatch for %r: got %r want %r" % (cmd, payload["cwd"], rec["cwd"]))
    if payload["git_repo"] != rec["repo"]:
        fail("git_repo mismatch for %r: got %r want %r" % (cmd, payload["git_repo"], rec["repo"]))
    if payload["git_branch"] != rec["branch"]:
        fail("git_branch mismatch for %r: got %r want %r" % (cmd, payload["git_branch"], rec["branch"]))

    want_ctx = rec["repo"] or os.path.basename(rec["cwd"].rstrip("/")) or rec["cwd"]
    if ev["context_key"] != want_ctx:
        fail("context_key mismatch for %r: got %r want %r" % (cmd, ev["context_key"], want_ctx))

    want_text = "%s [cwd=%s branch=%s exit=%s]" % (cmd, rec["cwd"], rec["branch"], rec["code"])
    if ev["text_content"] != want_text:
        fail("text_content mismatch for %r:\n got %r\nwant %r" % (cmd, ev["text_content"], want_text))

if seen != set(by_cmd):
    fail("missing commands: %r" % sorted(set(by_cmd) - seen))

# Explicit escaping coverage.
all_cmds = list(by_cmd)
if not any("\n" in c and "\t" in c and "\\" in c for c in all_cmds):
    fail("test set lost its newline/tab/backslash command")
if not any("日本語" in c and "🚀" in c for c in all_cmds):
    fail("test set lost its unicode command")
if not any('"' in c and "|" in c for c in all_cmds):
    fail("test set lost its quote/pipe command")
if not any("\x01" in c and "\x1f" in c for c in all_cmds):
    fail("test set lost its control-character command")

# Whitespace-only command must be absent.
for c in all_cmds:
    if c.strip() == "":
        fail("whitespace-only command leaked into events")

print("PASS: %d events validated (envelope, payload, escaping, git context)" % len(lines))

# Timing: the hook must return without waiting on the socket.
max_ms = 0.0
max_name = ""
for line in open(timing_path):
    name, value = line.split()
    value = float(value)
    if value > max_ms:
        max_ms, max_name = value, name
if max_ms > 250.0:
    fail("hook blocked for %.1f ms (%s), expected < 250 ms" % (max_ms, max_name))
print("PASS: hooks are non-blocking (slowest: %s %.1f ms)" % (max_name, max_ms))
PY
[[ $? -eq 0 ]] || fail "NDJSON validation failed"

[[ -s $stderr_file ]] && fail "hook wrote to stderr:\n$(cat "$stderr_file")"

# ---------------------------------------------------------------------------
# 2. MEMEX_DISABLED=1 must send nothing, even with a live socket.
# ---------------------------------------------------------------------------
disabled_out=$tmp/disabled.ndjson
disabled_sock=$tmp/disabled.sock
start_server "$disabled_sock" "$disabled_out" 1 1.2 collect
disabled_pid=$REPLY

(
  export MEMEX_DATA_DIR=$tmp
  export MEMEX_SOCK=$disabled_sock
  export MEMEX_DISABLED=1
  source "$hook"
  __memex_preexec 'echo should-not-be-sent'
  ( exit 0 )
  __memex_precmd
) 2>>"$stderr_file"

wait "$disabled_pid" || true
[[ -s $disabled_out ]] && fail "MEMEX_DISABLED=1 still sent an event"
print "PASS: MEMEX_DISABLED=1 sends nothing"

# ---------------------------------------------------------------------------
# 3. Missing socket: fast, silent, no error output.
# ---------------------------------------------------------------------------
missing_sock=$tmp/does-not-exist.sock
t0=$EPOCHREALTIME
(
  export MEMEX_DATA_DIR=$tmp
  export MEMEX_SOCK=$missing_sock
  unset MEMEX_DISABLED 2>/dev/null
  source "$hook"
  __memex_preexec 'echo no socket here'
  ( exit 0 )
  __memex_precmd
) 2>>"$stderr_file"
t1=$EPOCHREALTIME
missing_ms=$(( (t1 - t0) * 1000 ))
(( missing_ms < 500 )) || fail "missing-socket path took ${missing_ms}ms"
[[ -S $missing_sock ]] && fail "missing-socket test unexpectedly created a socket"
printf 'PASS: missing socket fails silently and fast (%.1f ms)\n' "$missing_ms"

# ---------------------------------------------------------------------------
# 4. Stale socket file (exists, nobody listening): fast, silent, no errors.
# ---------------------------------------------------------------------------
stale_sock=$tmp/stale.sock
start_server "$stale_sock" "$tmp/stale.out" 0 1.0 stale
stale_pid=$REPLY
wait "$stale_pid" || true
[[ -S $stale_sock ]] || fail "stale socket fixture was not created"

t0=$EPOCHREALTIME
(
  export MEMEX_DATA_DIR=$tmp
  export MEMEX_SOCK=$stale_sock
  unset MEMEX_DISABLED 2>/dev/null
  source "$hook"
  __memex_preexec 'echo stale socket'
  ( exit 0 )
  __memex_precmd
) 2>>"$stderr_file"
t1=$EPOCHREALTIME
stale_ms=$(( (t1 - t0) * 1000 ))
(( stale_ms < 500 )) || fail "stale-socket path took ${stale_ms}ms"
printf 'PASS: stale socket fails silently and fast (%.1f ms)\n' "$stale_ms"

# ---------------------------------------------------------------------------
# 5. Server that accepts but never reads + a huge command: hook must not block.
# ---------------------------------------------------------------------------
slow_sock=$tmp/slow.sock
start_server "$slow_sock" "$tmp/slow.out" 1 3 slow
slow_pid=$REPLY
big=x
big=${(l:1000000::a:)big}

t0=$EPOCHREALTIME
(
  export MEMEX_DATA_DIR=$tmp
  export MEMEX_SOCK=$slow_sock
  unset MEMEX_DISABLED 2>/dev/null
  source "$hook"
  __memex_preexec "echo $big"
  ( exit 0 )
  __memex_precmd
) 2>>"$stderr_file"
t1=$EPOCHREALTIME
slow_ms=$(( (t1 - t0) * 1000 ))
kill "$slow_pid" 2>/dev/null
(( slow_ms < 1000 )) || fail "hook blocked on a non-reading server for ${slow_ms}ms"
printf 'PASS: non-reading server does not block the hook (%.1f ms, 1MB command)\n' "$slow_ms"

[[ -s $stderr_file ]] && fail "hook wrote to stderr:\n$(cat "$stderr_file")"
print "PASS: hook produced no stderr output in any scenario"

print ""
print "ALL ZSH HOOK TESTS PASSED"