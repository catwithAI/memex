# Memex

**English** | [简体中文](README.zh-CN.md)

A lightweight, IO-friendly, unobtrusive personal activity & memory recorder for macOS — designed **AI-first** so raw behavioral data is structured for AI/MCP consumption rather than manual UI browsing.

## Architecture

- **`daemon/`** — Native macOS Swift 6 daemon (`memex-daemon`, zero external dependencies):
  - Tracks active App, window title (via Accessibility API, graceful fallback), idle state, and clipboard changes.
  - Event-triggered single-window visual capture (`ScreenCaptureKit` + in-memory 64-bit dHash dedup) for office/IM apps (**Feishu / DingTalk / Slack**, configurable via `~/.memex/config.json`) + idle/AC-gated Apple Vision local OCR with incremental line dedup and immediate post-OCR image deletion.
  - Coalesces continuous focus into `activity_spans` in memory.
  - Single-writer SQLite WAL + FTS5 (`~/.memex/raw.db`), flushing in batches every 10s or 50 events.
  - Exposes local Unix Domain Socket (`~/.memex/memex.sock`) and loopback HTTP (`127.0.0.1:41937`) for external collectors.
- **`integrations/zsh/`** — Zero-blocking Zsh hook (`preexec`/`precmd`, ~1ms overhead, pure-zsh git detection & JSON escaping).
- **`integrations/browser/`** — Zero-build Manifest V3 Chrome/Arc extension tracking tab dwell time and readable page content.
- **`python/`** — `uv`-managed Python package (`memex` CLI + `memex-mcp` stdio MCP server + cold-path digestion worker writing to `~/.memex/memory.db`):
  - Phase 3 five-layer privacy/compaction pipeline before every cloud LLM call.
  - L1 hourly `memex digest` (sessions + daily activity) and L2 daily `memex consolidate` (long-term memory add/update/deprecate).
  - Multi-model routing, CJK trigram FTS5 search, and LaunchAgent scheduling (`memex schedule`).

See [docs/design.md](docs/design.md) and [docs/schema.sql](docs/schema.sql) for the full design and data contract.

---

## Quick Start

### 1. Build & Run the Swift Daemon

```bash
cd daemon
swift build -c release
./.build/release/memex-daemon
```

Optional: install as a macOS LaunchAgent using `daemon/com.memex.daemon.plist.template`.

> Permissions: Grant **Accessibility** (for window titles) and **Screen Recording** (for Phase 2 Feishu/DingTalk/Slack window OCR) to `memex-daemon` in **System Settings → Privacy & Security**. Both degrade gracefully if not granted.

### 2. Enable the Zsh Hook

```bash
./integrations/zsh/install.sh --dry-run   # preview
./integrations/zsh/install.sh             # append to ~/.zshrc
source ~/.zshrc
```

### 3. Load the Browser Extension (Chrome / Arc)

1. Open `chrome://extensions` (or `arc://extensions`).
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `integrations/browser/`.

### 4. Query via CLI or Connect to Your AI Agent (MCP)

```bash
cd python
uv sync
uv run memex status
uv run memex timeline --hours 24
uv run memex search "keyword"
uv run memex stats --hours 24
uv run memex ocr-flush
uv run memex digest
uv run memex digest --dry-run --show-compaction
uv run memex consolidate
uv run memex schedule install     # or: status | uninstall
```

`memex digest --show-compaction` prints per-source raw/compacted sizes, the compression ratio, and the packed prompt before the L1 LLM call.

To configure the stdio MCP server in your AI client:

```json
{
  "mcpServers": {
    "memex": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/memex/python", "memex-mcp"]
    }
  }
}
```

### 5. Configure Phase 3 LLM Routing & Scheduling

Phase 3 uses ordered model profiles from `~/.memex/config.json`:

```json
{
  "privacy": {
    "excluded_apps": ["com.apple.keychainaccess"],
    "excluded_domains": ["bank.example.com"],
    "excluded_keywords": [" confidential "]
  },
  "llm": {
    "profiles": {
      "fast": {
        "base_url": "https://api.example.com/v1",
        "api_key_env": "MEMEX_LLM_API_KEY_FAST",
        "model": "fast-model"
      },
      "strong": {
        "base_url": "https://api.example.com/v1",
        "api_key_env": "MEMEX_LLM_API_KEY_STRONG",
        "model": "strong-model"
      }
    },
    "l1_models": ["fast"],
    "l2_models": ["strong", "fast"]
  },
  "daily_report": {
    "enabled": false,
    "output_dir": "~/.memex/reports",
    "template_path": ""
  }
}
```

- L1 `memex digest` runs hourly and writes sessions, `daily_activity` patterns, and `digest_runs` metrics.
- L2 `memex consolidate` runs daily, consuming new sessions via the `l2_sessions` cursor and applying long-term memory add/update/deprecate operations plus a `daily_digest` pattern (including a coherent `narrative` recap).
- Optional HTML daily brief (`daily_report.enabled: true`, or shorthand `"daily_report": true`): whenever L2 actually processes new sessions and succeeds, Memex writes a standalone offline `<output_dir>/YYYY-MM-DD.html` report (skipped if L2 did not run, failed, or was a dry run). Set `template_path` to your own HTML template using `{{date}}`, `{{title}}`, `{{summary}}`, `{{narrative_html}}`, `{{highlights_html}}`, `{{open_questions_html}}`, `{{sessions_html}}`, `{{memories_html}}`, `{{apps_html}}`, or `{{report_json}}`.
- Profiles are tried in order on timeout / 429 / 5xx; L1 falls back to a local heuristic if all fail, and L2 never advances its cursor on LLM failure.
- Single-endpoint setups can still use `MEMEX_LLM_API_KEY`, `MEMEX_LLM_BASE_URL`, and `MEMEX_LLM_MODEL`.

Install the two lightweight background LaunchAgents (hourly `com.memex.digest-l1` and daily 23:30 `com.memex.digest-l2`, both with a file-lock re-entrancy guard):

```bash
uv run memex schedule install
uv run memex schedule status
uv run memex schedule uninstall
```

---

## Roadmap

- **Phase 1 (Done)**: Swift daemon (`raw.db`, activity spans, Unix socket + HTTP), Zsh hook, browser extension, Python CLI + MCP server.
- **Phase 2 (Done)**: Configurable Feishu / DingTalk / Slack visual capture with `ScreenCaptureKit`, dHash dedup, and idle/AC-gated Apple Vision OCR.
- **Phase 3 (Done)**: Cloud LLM digestion with a five-layer privacy/compaction pipeline, two-tier L1/L2 consolidation, multi-model routing, CJK trigram FTS5 search, `digest_runs` observability, and LaunchAgent scheduling.

---

## Running Tests

```bash
# Swift daemon (139 tests)
cd daemon && make test

# Zsh hook tests
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker (236 tests)
cd python && uv run pytest -v

# Full cross-module end-to-end test
./scripts/e2e_test.sh
```
