# Memex

**English** | [简体中文](README.zh-CN.md)

> **Give your AI assistant a real personal memory.**
> Memex quietly records your real working context on macOS — apps, terminal commands, browser research, clipboard, and IM windows — compresses away 90%+ of noise locally, and turns it into structured, searchable memory for your AI agents (via MCP) and an optional nightly Bento HTML brief.

- **Local-first & Privacy-first**: Everything lives in local SQLite (`~/.memex/`). Secrets, tokens, private keys, and sensitive apps/domains are automatically redacted before any text touches a cloud LLM.
- **Unobtrusive & Ultra-light**: Native Swift 6 daemon (zero external dependencies), ~0% idle CPU, ~15 MB RAM, batch writes, and **automatically pauses on screen lock / sleep**.
- **Built for AI, not endless dashboards**: No bloated Electron UI to babysit — ask your AI agent anything about your work, or skim a clean 1-minute HTML brief at the end of the day.

---

## What Can Memex Do With Your Data?

### 1. Ask Your AI Anything About Your Own Work (via MCP)
Connect `memex-mcp` to Claude, Cursor, Antigravity, OpenCode, Kimi, or any MCP-compatible client. Instead of re-explaining your context every session, just ask:

- *"What did I actually get done today, and what's still unfinished?"*
- *"What command did I run yesterday afternoon to fix that Docker / sudo preflight error?"*
- *"What key delivery decisions did Alex and I agree on in Slack / Feishu this morning?"*
- *"Summarize every blocker I hit on `deploy-cli` over the past week."*

### 2. Zero-Effort Daily Briefs, Standups & Weekly Reports
Every hour (L1) Memex distills raw activity into coherent work sessions; every night (L2) it updates your long-term memory graph (`project`, `decision`, `person`, `open_question`, `preference`) and optionally writes a **standalone offline dark-mode Bento HTML brief** (`~/.memex/reports/YYYY-MM-DD.html`) — one concise item per task, with interactive project/category filters and custom HTML template support.
Need a Friday weekly report or performance review? Ask your AI to draft it directly from `memory.db`.

### 3. Instant Context Recovery After Meetings or Weekends
Came back from a meeting or a long weekend and forgot where you left off? Memex keeps track of your active projects, recent commands, key decisions, and unresolved `open_questions` so your AI can bring you back up to speed in seconds.

### 4. Honest Personal Focus & Time Analytics
Because Memex stops recording when your screen is locked or sleeping, your time stats reflect **real active work** — see where your hours actually went across apps, projects, top terminal commands, and top research domains.

### 5. Focus on *Your* Work — Not Group-Chat Noise
Passive read-only group chats (messages you merely glanced at in Feishu/DingTalk/Slack without participating) and routine low-signal browsing are automatically down-weighted or filtered out, so your memory graph stays high-signal and personal.

---

## How It Works

```text
macOS Activity (Swift 6 daemon, ~0% CPU, pauses on lock)
  ├─ Active Apps & Window Titles + Clipboard
  ├─ Zsh Hook (~1ms overhead, commands + git repo + exit code)
  ├─ Chrome / Arc Extension (actual dwell time + readable page content)
  └─ Optional IM Window OCR (Feishu / DingTalk / Slack, Apple Vision local OCR, auto-deletes images)
        │
        ▼
  ~/.memex/raw.db  (Local SQLite WAL + FTS5)
        │
        ▼  5-Layer Local Privacy & Compaction Funnel (90–95% noise reduction, secret redaction)
        │
  L1 Hourly Digest  ──►  sessions + daily_activity
  L2 Daily Consolidate ──►  long-term memories + daily_digest + optional Bento HTML Report
        │
        ▼
  ~/.memex/memory.db  ◄──  Your AI Agent (memex-mcp) & CLI (memex)
```

---

## Quick Start

### 1. Build & Run the Swift Daemon

```bash
cd daemon
swift build -c release
./.build/release/memex-daemon
```

Optional: install as a macOS LaunchAgent using `daemon/com.memex.daemon.plist.template`.

> **Permissions**: Grant **Accessibility** (window titles) and **Screen Recording** (optional Feishu/DingTalk/Slack window OCR) to `memex-daemon` in **System Settings → Privacy & Security**. Both degrade gracefully if not granted.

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

### 4. Query via CLI or Connect Your AI Agent (MCP)

```bash
cd python
uv sync
uv run memex status
uv run memex timeline --hours 24
uv run memex search "keyword"
uv run memex stats --hours 24
uv run memex ocr-flush
uv run memex digest --dry-run --show-compaction
uv run memex digest
uv run memex consolidate
uv run memex schedule install     # or: status | uninstall
```

To connect the stdio MCP server in your AI client:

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

### 5. Configure Cloud LLM Routing, Privacy & Daily HTML Brief

Create `~/.memex/config.json` (recommended `chmod 600 ~/.memex/config.json`):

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
    "enabled": true,
    "output_dir": "~/.memex/reports",
    "template_path": ""
  }
}
```

- **Multi-model fallback**: Profiles are tried in order on timeout / 429 / 5xx; L1 falls back to a local heuristic if all fail, and L2 never advances its cursor on LLM failure. Single-endpoint setups can still use `MEMEX_LLM_API_KEY`, `MEMEX_LLM_BASE_URL`, and `MEMEX_LLM_MODEL`.
- **Optional Bento HTML Daily Report**: Opt-in via `"daily_report": {"enabled": true}` (or shorthand `"daily_report": true`). Only generated when L2 actually processes new sessions and succeeds (never on no-op, dry run, or error). Point `template_path` to your own HTML file using `{{date}}`, `{{title}}`, `{{summary}}`, `{{narrative_html}}`, `{{highlights_html}}`, `{{open_questions_html}}`, `{{sessions_html}}`, `{{memories_html}}`, `{{apps_html}}`, or `{{report_json}}`.
- **Background Scheduling**: `uv run memex schedule install` registers two lightweight macOS LaunchAgents (hourly `com.memex.digest-l1` and daily 23:30 `com.memex.digest-l2`, both guarded by `flock`).

---

## Architecture & Docs

- **`daemon/`** — Native Swift 6 daemon (`raw.db`, `activity_spans`, lock-screen pause, `ScreenCaptureKit` + dHash + Apple Vision local OCR, Unix socket + loopback HTTP).
- **`integrations/zsh/`** — Zero-blocking Zsh `preexec`/`precmd` hook (~1ms overhead).
- **`integrations/browser/`** — Zero-build Manifest V3 Chrome/Arc extension.
- **`python/`** — `memex` CLI, `memex-mcp` stdio server, 5-layer privacy/compaction funnel, L1/L2 digestion workers, CJK trigram FTS5 search, Bento HTML reporter, and LaunchAgent scheduler.

See [docs/design.md](docs/design.md) and [docs/schema.sql](docs/schema.sql) for the full architecture and data contract.

---

## Running Tests

```bash
# Swift daemon (139 tests)
cd daemon && make test

# Zsh hook tests
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker / Report (237 tests)
cd python && uv run pytest -v

# Full cross-module end-to-end test
./scripts/e2e_test.sh
```
