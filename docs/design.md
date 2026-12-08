# Memex Architecture & Interface Contract

**English** | [简体中文](design.zh-CN.md)

## 1. Goals & Principles

Memex is a lightweight, IO-friendly, unobtrusive personal activity & memory recorder for macOS.

- **Core goals**:
  - **Personal AI Memory**: Capture high-signal context from terminal, browser, office/IM apps (Feishu / DingTalk / Slack), and macOS workspace to build a searchable, AI-friendly memory layer.
  - **Behavioral Analysis & Automation**: Track continuous activity spans, context switches, and command/workflow patterns.
- **Non-functional constraints**:
  - **Unobtrusive & light**: Native Swift daemon (`< 50MB` RAM, `~0%` idle CPU), event-driven instead of aggressive polling.
  - **IO-friendly**: Single-writer SQLite WAL mode with in-memory batching (flush every 10–15s or 50 events).
  - **AI-first data**: Raw data is structured and FTS5-indexed for AI/MCP consumption rather than human UI browsing.

---

## 2. System Topology

```text
[Zsh Hook]          ── Unix Domain Socket (~/.memex/memex.sock, NDJSON) ──┐
[Browser Extension] ── HTTP POST (http://127.0.0.1:41937/v1/events) ──────┼─▶ [memex-daemon (Swift)]
[macOS Workspace/AX/Clipboard] ───────────────────────────────────────────┘         │
                                                                                    │ Batched WAL transactions
                                                                                    ▼
                                                                          ~/.memex/raw.db (SQLite)
                                                                                    │
                                                                                    │ Read-only cursor scan
                                                                                    ▼
                                                                          [memex worker / CLI / MCP (Python)]
                                                                                    │
                                                                                    ▼
                                                                          ~/.memex/memory.db (SQLite)
```

---

## 3. Data Paths & Configuration

All runtime files live under `MEMEX_DATA_DIR` (default: `~/.memex`):
- `raw.db`: Primary append-only event & span database (written ONLY by `memex-daemon`).
- `memory.db`: Derived sessions, memories, and behavior patterns (written ONLY by Python `memex`).
- `memex.sock`: Unix Domain Socket for local zero-latency event ingestion (zsh hook, local tools).
- `config.json`: Optional JSON config file (e.g. customizing `visual_capture` target apps, thresholds, and OCR policy).
- `media/`: Temporary directory for Phase 2 deduplicated visual frames (images are deleted immediately after OCR completes by default).
- `daemon.log`: Rotating/lightweight daemon log.

Default HTTP listen address: `127.0.0.1:41937` (configurable via `MEMEX_HTTP_PORT`).

---

## 4. Ingestion Protocol Contract

Both the Unix Domain Socket (NDJSON, one JSON object per line) and HTTP endpoint (`POST /v1/events`, accepting either a single JSON object or `{"events": [...]}`) use the exact same event envelope:

```json
{
  "ts": 1733627700000,
  "source": "terminal",
  "event_type": "cmd_exec",
  "app": "zsh",
  "context_key": "memex",
  "text_content": "git status\n/Users/thoma/self_codes/memex",
  "payload": {
    "command": "git status",
    "cwd": "/Users/thoma/self_codes/memex",
    "git_repo": "memex",
    "git_branch": "main",
    "exit_code": 0,
    "duration_ms": 42
  }
}
```

Field rules:
- `ts`: Optional integer Unix epoch in milliseconds. If omitted, daemon fills current timestamp.
- `source`: Required string (`system` | `terminal` | `browser` | `im` | `clipboard`).
- `event_type`: Required string.
- `app`: Optional string (defaults to `""`).
- `context_key`: Optional string (defaults to `""`).
- `text_content`: Optional searchable plain text for FTS5 (defaults to `""`).
- `payload`: Optional JSON object (serialized to `payload_json` in SQLite; defaults to `{}`).

HTTP Endpoints exposed by `memex-daemon`:
- `GET /health` -> `200 OK` with `{"status":"ok","pid":1234,"buffered_events":0,"uptime_sec":12,"media_frames":{...},"visual_capture":{...}}`
- `POST /v1/events` -> `202 Accepted` with `{"accepted": N}` (also handles `OPTIONS` with CORS headers for browser extensions).
- `POST /v1/ocr/flush` -> `200 OK` with `{"processed": N}` (triggers an immediate OCR pass over pending `media_frames`).

---

## 5. Event Types by Source

### `system` (Swift Daemon)
- `app_focus`: Fired on `NSWorkspace.didActivateApplicationNotification` or window title change.
  - `payload`: `{"app_name": "...", "bundle_id": "...", "window_title": "..."}`
- `activity_spans` table: Maintained in-memory for the active `(app, window_title)` and flushed whenever focus changes, idle state toggles, or flush timer fires for long spans.

### `clipboard` (Swift Daemon)
- `clipboard_copy`: Fired when `NSPasteboard.general.changeCount` increments and plain text is present.
  - `text_content`: Copied text (truncated to 32KB if huge).
  - `payload`: `{"length": 120, "frontmost_app": "...", "truncated": false}`

### `terminal` (Zsh Hook)
- `cmd_exec`: Fired on `precmd` after a command completes.
  - `context_key`: git repo name if inside a git repo, otherwise basename of `cwd`.
  - `text_content`: `"<command> [cwd=<cwd> branch=<git_branch> exit=<exit_code>]"`
  - `payload`: `{"command": "...", "cwd": "...", "git_repo": "...", "git_branch": "...", "exit_code": 0, "duration_ms": 120}`

### `browser` (Chrome/Arc MV3 Extension)
- `page_visit`: Fired when leaving a tab or closing it after dwelling >= 2 seconds.
  - `context_key`: hostname (e.g. `github.com`).
  - `text_content`: `"<title> <url>"`
  - `payload`: `{"url": "...", "title": "...", "domain": "...", "dwell_ms": 15400, "tab_id": 12}`
- `page_content`: Fired once per page when user dwells >= 5 seconds (or triggers copy/selection).
  - `context_key`: hostname.
  - `text_content`: `"<title>\n<extracted_text>"` (capped at ~16KB).
  - `payload`: `{"url": "...", "title": "...", "domain": "...", "char_count": 3200, "trigger": "dwell"}`

### `im` (Swift Daemon — Phase 2 Office/IM Visual Capture + Apple Vision OCR)
- Default tracked apps (configurable via `~/.memex/config.json` `visual_capture.apps`):
  - **Feishu / Lark**: `com.electron.lark`, `com.electron.lark.iron`, `com.bytedance.lark`
  - **DingTalk**: `com.alibaba.DingTalkMac`, `com.alibaba.DingTalkMac.lite`
  - **Slack**: `com.tinyspeck.slackmacgap`
- Capture pipeline:
  - Event-triggered single-window capture via `ScreenCaptureKit` (only when a tracked app is frontmost and user is active; debounced on focus/title change + throttled heartbeat while interacting).
  - In-memory 64-bit dHash deduplication (Hamming distance <= 4 skipped with 0 disk writes).
  - Pending frames stored as compact JPEG in `~/.memex/media/YYYY-MM-DD/` and indexed in `media_frames`.
- OCR pipeline:
  - Runs on a `.background` queue using Apple Vision (`VNRecognizeTextRequest`, `zh-Hans` + `en-US`) **only when on AC power or system idle >= 60s** (or on-demand via `POST /v1/ocr/flush` / `memex ocr-flush`).
  - Line-level incremental deduplication per `(app, window_title)` emits only newly appeared lines into `events` (`source = "im"`, `event_type = "screen_ocr"`, `context_key = <window_title>`).
  - **Delete-after-OCR**: source JPEG is deleted immediately after OCR succeeds (`media_frames.expired = 1`).

---

## 6. `memory.db` Schema (Python Cold Path)

Owned exclusively by Python (`memex` package):
- `cursors(name TEXT PRIMARY KEY, last_event_id INTEGER, updated_ts INTEGER)`
- `sessions(id INTEGER PRIMARY KEY, start_ts INTEGER, end_ts INTEGER, title TEXT, summary TEXT, project TEXT, people_json TEXT, decisions_json TEXT, open_questions_json TEXT, source_event_ids_json TEXT, created_ts INTEGER)`
- `memories(id INTEGER PRIMARY KEY, category TEXT, key TEXT, content TEXT, confidence REAL, source_session_ids_json TEXT, created_ts INTEGER, updated_ts INTEGER)`
- `patterns(id INTEGER PRIMARY KEY, period_start_ts INTEGER, period_end_ts INTEGER, pattern_type TEXT, label TEXT, metrics_json TEXT, created_ts INTEGER)`

---

## 7. Phased Roadmap

- **Phase 1 (Done)**: Swift `memex-daemon` (workspace/AX/clipboard/activity spans + Unix socket + HTTP + batched SQLite WAL/FTS5), Zsh hook, Chrome/Arc MV3 extension, Python CLI + MCP Server + `memory.db` schema & worker skeleton.
- **Phase 2 (Done)**: Configurable Office/IM visual capture (Feishu / DingTalk / Slack) via `ScreenCaptureKit` + in-memory 64-bit dHash dedup + idle/AC-gated Apple Vision OCR + incremental line dedup + immediate post-OCR image deletion.
- **Phase 3**: Cloud LLM session summarizer, long-term memory extractor, and automated workflow pattern miner.
