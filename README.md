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
- **`python/`** — `uv`-managed Python package (`memex` CLI + `memex-mcp` stdio MCP server + cold-path digest worker writing to `~/.memex/memory.db`).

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
```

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

For Phase 3 LLM-powered digestion, set `MEMEX_LLM_API_KEY`, `MEMEX_LLM_BASE_URL`, and `MEMEX_LLM_MODEL` before running `uv run memex digest`.

---

## Running Tests

```bash
# Swift daemon (139 tests)
cd daemon && make test

# Zsh hook tests
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker (75 tests)
cd python && uv run pytest -v

# Full cross-module end-to-end test
./scripts/e2e_test.sh
```
