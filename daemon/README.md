# memex-daemon

Native macOS Swift daemon for Memex. It ingests activity events from local
processes and records coalesced activity spans in `~/.memex/raw.db`.

Everything lives in this directory; the package has **zero external
dependencies** and links the system SQLite through `import SQLite3`.

## Layout

```
Sources/
  MemexDaemonCore/            Library: testable core logic
    Configuration.swift       Env vars + CLI flags
    Models.swift              RawEvent, ActivitySpan
    EventParser.swift         Single object / batch / NDJSON parsing
    SQLiteStore.swift         Single-writer WAL SQLite store
    EventBuffer.swift         Thread-safe batching buffer + flush timer
    SpanTracker.swift         In-memory activity span coalescing
    HTTPFraming.swift         Incremental HTTP/1.1 request framing
    HTTPRouter.swift          /health, OPTIONS/POST /v1/events, /v1/ocr/flush
    SocketSupport.swift       POSIX socket helpers
    UnixSocketServer.swift    <data_dir>/memex.sock NDJSON ingestion
    HTTPServer.swift          127.0.0.1:<port> ingestion API
    VisualCaptureConfig.swift Office/IM targets + OCR config (config.json/env/flags)
    ImageHashing.swift        64-bit dHash + JPEG encoding
    OCRTextDeduplicator.swift Incremental per-window OCR line dedup
    PowerAndIdleProbe.swift   IOKit power source + CoreGraphics idle probe
    VisionOCR.swift           Apple Vision text recognition
    WindowCapturer.swift      ScreenCaptureKit active-window capture
    VisualCaptureMonitor.swift Debounced, dHash-deduplicated frame capture
    OCRWorker.swift           Background OCR + event derivation + image deletion
    Monitors/                 NSWorkspace/AX idle + clipboard monitors
    MemexDaemon.swift         Wires store, buffer, servers, monitors
    Schema.swift              Exact docs/schema.sql embedded
  memex-daemon/
    main.swift                CLI entry point + signal handling
Tests/MemexDaemonCoreTests/   Swift Testing unit + integration tests
com.memex.daemon.plist.template
```

## Build & run

```sh
swift build                 # debug binary at .build/debug/memex-daemon
swift build -c release

# Headless (no NSWorkspace/AX/clipboard monitors; socket + HTTP + SQLite stay on)
.build/debug/memex-daemon --no-monitors
```

Runtime files under `MEMEX_DATA_DIR` (default `~/.memex`):

- `raw.db` — WAL SQLite database (single writer: this daemon)
- `memex.sock` — NDJSON ingestion socket
- `daemon.log` — lightweight rotating log
- `media/` — deduplicated Office/IM visual frames (`YYYY-MM-DD/<ts>_<seq>.jpg`)

## Configuration

| Env var | Flag | Default |
| --- | --- | --- |
| `MEMEX_DATA_DIR` | `--data-dir <path>` | `~/.memex` |
| `MEMEX_HTTP_PORT` | `--http-port <port>` | `41937` |
| `MEMEX_FLUSH_INTERVAL_SEC` | `--flush-interval <sec>` | `10` |
| `MEMEX_VISUAL_CAPTURE` | `--no-visual-capture` | enabled |
| `MEMEX_OCR_ALWAYS` | — | `0` |
| — | `--no-monitors` | monitors enabled |

Flags win over environment variables. `--help` and `--version` are also
available. `port 0` asks the kernel for an ephemeral port (handy in tests).

### Visual capture / OCR

`<data_dir>/config.json` may contain an optional `visual_capture` object:

```json
{
  "visual_capture": {
    "enabled": true,
    "target_apps": {
      "feishu": ["com.electron.lark", "com.electron.lark.iron", "com.bytedance.lark"],
      "dingtalk": ["com.alibaba.DingTalkMac", "com.alibaba.DingTalkMac.lite"],
      "slack": ["com.tinyspeck.slackmacgap"]
    },
    "debounce_sec": 1.2,
    "min_interval_sec": 5.0,
    "active_heartbeat_sec": 15.0,
    "dhash_threshold": 4,
    "jpeg_quality": 0.65,
    "delete_after_ocr": true,
    "ocr_idle_threshold_sec": 60.0,
    "ocr_poll_interval_sec": 30.0,
    "ocr_batch_size": 4,
    "ocr_always": false
  }
}
```

The daemon captures the active window of matched apps on focus/title changes
(after `debounce_sec`) and on active heartbeats, discards near-identical frames
via a 64-bit dHash, then OCRs pending frames in the background when on AC power
or idle for `ocr_idle_threshold_sec`. Screen Recording permission is required;
without it capture is skipped and the denial is logged once.

## Ingestion

The shared envelope is documented in `../docs/design.md`. In short:

```json
{
  "ts": 1733627700000,
  "source": "terminal",
  "event_type": "cmd_exec",
  "app": "zsh",
  "context_key": "memex",
  "text_content": "git status",
  "payload": {"command": "git status", "exit_code": 0}
}
```

Unix socket (one JSON object per line):

```sh
printf '%s\n' '{"source":"terminal","event_type":"cmd_exec","text_content":"git status"}' \
  | nc -U ~/.memex/memex.sock
```

HTTP:

```sh
curl -s http://127.0.0.1:41937/health
curl -s -X POST http://127.0.0.1:41937/v1/events \
  -H 'Content-Type: application/json' \
  -d '{"events":[{"source":"terminal","event_type":"cmd_exec","text_content":"git status"}]}'
```

- `GET /health` → `200 {"status":"ok","pid":N,"buffered_events":N,"uptime_sec":N,"media_frames":{...},"visual_capture":{...}}`
- `OPTIONS /v1/events` → `204` with CORS headers
- `POST /v1/events` → `202 {"accepted":N}` for a single object or `{"events":[...]}`
- `POST /v1/ocr/flush` → `200 {"processed":N}` (forces pending OCR now)

## Monitors

- **WorkspaceMonitor** observes `NSWorkspace.didActivateApplicationNotification`,
  polls the frontmost window title through AXUIElement every 2 s (silently
  degrades without Accessibility permission), and compares
  `CGEventSource.secondsSinceLastEventType` against a 5-minute idle threshold.
  Focus/title/idle changes close the current span and emit `app_focus` events.
- **ClipboardMonitor** polls `NSPasteboard.general.changeCount` every 1.5 s and
  emits `clipboard_copy` with text capped at 32 KiB of UTF-8.
- **VisualCaptureMonitor** (Phase 2) follows workspace focus samples into
  Feishu/DingTalk/Slack, captures the active window with ScreenCaptureKit, and
  stores dHash-deduplicated JPEGs as pending `media_frames`.
- **OCRWorker** (Phase 2) runs Apple Vision on pending frames while on AC power
  or idle, emits incremental `im` / `screen_ocr` events, and deletes images
  after OCR (pruning empty date directories).

Pass `--no-monitors` where those macOS APIs are unavailable.

## Tests

```sh
swift test
```

The suite covers SQLite pragmas/WAL/FTS5 search, batched inserts, event parsing
(single, batch, NDJSON), buffer flush triggers, span transitions, HTTP framing
and routing, configuration, clipboard truncation, Unix socket + HTTP ingestion,
and full daemon start/ingest/stop flushing.

### Command Line Tools note

Full Xcode installs provide `XCTest` and `Testing` on SwiftPM's default search
paths, so plain `swift test` works. A CLT-only install ships
`Testing.framework` under
`/Library/Developer/CommandLineTools/Library/Developer/Frameworks`, which
SwiftPM does not search by default. In that environment use:

```sh
make test                                  # picks the right command
swift test --toolset toolset.clt.json      # equivalent
```

`make test` detects the toolchain and falls back to plain `swift test` when
`Testing.framework` is in Xcode's expected location. On a CLT-only machine a
bare `swift test` still compiles the bundle, but SwiftPM's generated test
runner cannot import `Testing` and therefore discovers no tests — use
`make test` (or the `--toolset` form above) there.

## LaunchAgent

`com.memex.daemon.plist.template` contains a ready-to-edit user LaunchAgent.
Replace `__MEMEX_BINARY__`, `__MEMEX_DATA_DIR__`, `__MEMEX_HTTP_PORT__`,
`__MEMEX_FLUSH_INTERVAL_SEC__` and `__MEMEX_LOG__`, copy it to
`~/Library/LaunchAgents/com.memex.daemon.plist`, then:

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.memex.daemon.plist
launchctl kickstart -k gui/$(id -u)/com.memex.daemon
```

Grant Accessibility permission to the binary in System Settings → Privacy &
Security → Accessibility to enable window-title capture.