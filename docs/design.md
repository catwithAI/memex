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
- `config.json`: Optional JSON config file (e.g. customizing `visual_capture` target apps, thresholds, and OCR policy; Phase 3 `privacy` exclusions/redaction and `llm` routing profiles).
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

Owned exclusively by Python (`memex` package). All timestamp columns are `INTEGER NOT NULL` Unix epoch milliseconds.

- `cursors(name TEXT PRIMARY KEY, last_event_id INTEGER NOT NULL, updated_ts INTEGER NOT NULL)` — `events` cursor for L1 and `l2_sessions` cursor for L2.
- `sessions(id INTEGER PRIMARY KEY, start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, title TEXT, summary TEXT, project TEXT, people_json TEXT, decisions_json TEXT, open_questions_json TEXT, source_event_ids_json TEXT, created_ts INTEGER NOT NULL)`
- `memories(id INTEGER PRIMARY KEY, category TEXT, key TEXT, content TEXT, confidence REAL, source_session_ids_json TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER NOT NULL)`
- `patterns(id INTEGER PRIMARY KEY, period_start_ts INTEGER NOT NULL, period_end_ts INTEGER NOT NULL, pattern_type TEXT, label TEXT, metrics_json TEXT, created_ts INTEGER NOT NULL)`
- `digest_runs(id INTEGER PRIMARY KEY, started_ts INTEGER NOT NULL, finished_ts INTEGER NOT NULL, tier TEXT, model TEXT, cursor_before INTEGER, cursor_after INTEGER, events_scanned INTEGER, chunks INTEGER, raw_chars INTEGER, compacted_chars INTEGER, compression_ratio REAL, prompt_tokens INTEGER, completion_tokens INTEGER, status TEXT, error TEXT)`
- Standard FTS5 indexes `sessions_fts` / `memories_fts`, plus CJK-friendly trigram FTS5 indexes `sessions_fts_trigram` / `memories_fts_trigram`, all maintained by `AFTER INSERT/UPDATE/DELETE` triggers.

`digest_runs` is the compaction observability ledger: it records `raw_chars -> compacted_chars -> compression_ratio` plus prompt/completion token usage, selected model, cursor movement, and status for every L1/L2 run. See [schema.sql](schema.sql) for the full DDL.

---

## 7. Phase 3: Cloud LLM Digestion, Consolidation & Scheduling

Phase 3 turns the cursor-driven cold path into a two-tier cloud LLM pipeline. Raw events are **never** sent to a provider directly: every chunk first passes through a five-layer compaction and noise-reduction pipeline.

### 7.1 Two-Tier Digestion

- **L1 — hourly incremental digestion (`memex digest`)**: Reads new `raw.db` events after the `events` cursor, folds them into compacted chunks, summarizes them with the configured L1 model, and writes `sessions`, `daily_activity` patterns, and `digest_runs` metrics to `memory.db`.
  - `--dry-run` previews summaries without writing.
  - `--show-compaction` prints per-source raw/compacted sizes, the compression ratio, and the packed prompt.
- **L2 — daily consolidation (`memex consolidate`)**: Reads sessions after the `l2_sessions` cursor together with relevant existing memories, then asks the L2 model to emit `add` / `update` / `deprecate` operations for long-term memories (`project`, `decision`, `person`, `preference`, `habit`, `open_question`) and a `daily_digest` pattern. L2 **never advances** the `l2_sessions` cursor when the LLM call fails.

### 7.2 Five-Layer Compaction & Noise Reduction Pipeline

- **Layer 1 — Privacy Redaction & Exclusion Gateway**:
  - Built-in denylist for system/sensitive apps: `loginwindow`, `SecurityAgentHelper`, `UserNotificationCenter`, `Lark Helper`, `1Password`, `Keychain Access`, and similar.
  - Configurable exclusions in `~/.memex/config.json` under `privacy` (`excluded_apps`, `excluded_domains`, `excluded_keywords`).
  - Built-in secret/token/PII redaction: `sk-*` API keys, `ghp_*` GitHub tokens, `AKIA*` AWS keys, `AIza*` Google keys, `Bearer` / JWT tokens, PEM private keys, URL query `secret` / `token` / password parameters, and CLI password flags are replaced with `[REDACTED:<type>]`.
- **Layer 2 — Per-Source Semantic Event Folding**:
  - `system/app_focus`: replaced by the `activity_spans` focus summary (idle, lockscreen, and `<3s` flickers filtered out), removing ~70% of raw event noise.
  - `browser` (`page_visit` + `page_content`): drop `chrome://`, `about:`, new-tab, and OAuth redirect noise; merge by normalized URL within the chunk; strip nav/footer/boilerplate from 16KB `page_content` and pack key paragraphs within a ~400–600 character per-page budget.
  - `terminal/cmd_exec`: drop standalone low-entropy navigation commands (`ls`, `cd`, `pwd`, `clear`), fold consecutive repeated commands (e.g. `pytest` ×5 with the last `exit=0`), and keep git/build/deploy/failing commands.
  - `clipboard`: deduplicate within the chunk, drop entries shorter than 4 characters, and fold entries already covered by terminal/browser activity in the same chunk.
  - `im/screen_ocr`: strip IM UI chrome (Feishu/DingTalk/Slack sidebar labels, standalone timestamps, unread badges such as `99+`, `<=2`-character artifacts), group by `(app, window_title)`, and deduplicate lines across frames.
- **Layer 3 — Smart Chunking + Settle Window**:
  - 10-minute settle window so ongoing active work is not sliced mid-session.
  - Empty-chunk short-circuit: if no semantic signal remains after folding, advance the cursor without an LLM call.
  - Soft-split chunks that exceed the maximum duration (90 minutes) or the token budget.
- **Layer 4 — Budgeted Prompt Packing**:
  - Default ~3500-token budget per chunk.
  - Priority allocation: IM / terminal / browser content first, then clipboard, then the focus summary.
  - Oversized sources are truncated per-source rather than dropping whole sources.
- **Layer 5 — Compaction Observability**:
  - Records `raw_chars -> compacted_chars -> compression_ratio` and prompt/completion token usage per run in `memory.db` `digest_runs`.

### 7.3 Multi-Model Routing

Cloud models are configured in `~/.memex/config.json`:

```json
{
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
  }
}
```

- Profiles are tried in the order listed by `l1_models` / `l2_models`, falling back on timeout, HTTP 429, or 5xx.
- If every L1 profile fails, L1 falls back to the local heuristic summarizer.
- L2 never advances the `l2_sessions` cursor on LLM failure, so consolidation is retried on the next run.
- Environment overrides `MEMEX_LLM_API_KEY`, `MEMEX_LLM_BASE_URL`, and `MEMEX_LLM_MODEL` remain supported for single-endpoint setups.

### 7.4 CJK-Friendly Search (No Embeddings Yet)

`memory.db` keeps the standard FTS5 indexes (`sessions_fts`, `memories_fts`) and adds FTS5 **trigram** virtual tables (`sessions_fts_trigram`, `memories_fts_trigram`) so Chinese/Japanese/Korean substrings and short queries match without a word-segmentation tokenizer. Search still layers structured `category`, `project`, and `time_range` filters. Embedding-based retrieval is intentionally deferred.

### 7.5 Scheduling

`memex schedule install|status|uninstall` manages two lightweight `ProcessType=Background` LaunchAgents:

- `com.memex.digest-l1`: hourly, `StartInterval=3600`, runs `memex digest`.
- `com.memex.digest-l2`: daily at 23:30, `StartCalendarInterval`, runs `memex consolidate`.

Both jobs use a file-lock re-entrancy guard so a long-running pass is never overlapped by the next scheduled tick.

---

## 8. Phased Roadmap

- **Phase 1 (Done)**: Swift `memex-daemon` (workspace/AX/clipboard/activity spans + Unix socket + HTTP + batched SQLite WAL/FTS5), Zsh hook, Chrome/Arc MV3 extension, Python CLI + MCP Server + `memory.db` schema & worker skeleton.
- **Phase 2 (Done)**: Configurable Office/IM visual capture (Feishu / DingTalk / Slack) via `ScreenCaptureKit` + in-memory 64-bit dHash dedup + idle/AC-gated Apple Vision OCR + incremental line dedup + immediate post-OCR image deletion.
- **Phase 3 (Done)**: Two-tier cloud LLM digestion (L1 `memex digest` + L2 `memex consolidate`), five-layer privacy/compaction pipeline, multi-model routing, CJK trigram search, `digest_runs` observability, and LaunchAgent scheduling.
