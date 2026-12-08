# Memex Recorder — Chrome / Arc Extension

A zero-build [Manifest V3](https://developer.chrome.com/docs/extensions/develop/migrate/what-is-mv3)
extension that records browser activity into `memex-daemon`. It streams two
event types:

| Event | When | Payload |
| --- | --- | --- |
| `page_visit` | You leave a tab / close it / navigate away after **≥ 2s** of dwell | `url`, `title`, `domain`, `dwell_ms`, `tab_id` |
| `page_content` | You stay on a page for **≥ 5s**, or copy a non-empty selection | `url`, `title`, `domain`, `char_count`, `trigger` |

Events follow the memex envelope (`source: "browser"`, `app: "browser"`,
`context_key` = hostname) and are POSTed to
`http://127.0.0.1:41937/v1/events` as `{"events": [...]}`.

Everything stays on your machine: the only network endpoint is the local
daemon.

## Requirements

- macOS with `memex-daemon` running (default HTTP address `127.0.0.1:41937`).
  You can confirm it with:

  ```sh
  curl http://127.0.0.1:41937/health
  # {"status":"ok","pid":1234,"buffered_events":0,"uptime_sec":12}
  ```

- Chrome 110+ or Arc (Chromium-based).

The extension works while the daemon is offline: events are queued and
retried, but the queue is capped at 200 and the oldest events are dropped so
memory and storage never grow unbounded.

## Install (Chrome)

1. Open `chrome://extensions`.
2. Enable **Developer mode** (top-right toggle).
3. Click **Load unpacked**.
4. Select this folder: `integrations/browser/` (the directory containing
   `manifest.json`).
5. Pin **Memex Recorder** from the puzzle-piece menu so the popup is easy to
   reach.

## Install (Arc)

1. Open `arc://extensions`.
2. Enable **Developer mode**.
3. Click **Load unpacked** and pick `integrations/browser/`.
4. Arc shows the extension in its toolbar/extensions panel; pin it if needed.

> Both browsers use the same Chromium extension APIs. There is no build step,
> no bundler, and no `npm install` — edit the files and click **Reload** on the
> extension card.

## Using it

Click the toolbar icon to open the popup. It shows:

- **Daemon** — online/offline status from `GET /health` (plus the daemon's
  own buffered event count when available).
- **Queue** — events waiting to be delivered.
- **Page** — the domain currently being tracked (hover for title/URL).
- **Recording** — `Recording`, `Idle`, or `Paused`.
- **Pause / Resume** — stops or restarts tracking immediately.

After loading, browse normally for a few seconds, then switch tabs. You should
see `page_visit` (and, after 5s on a page, `page_content`) reach the daemon.

## Permissions

The manifest deliberately keeps permissions small:

| Permission | Why |
| --- | --- |
| `tabs` | Read the active tab's URL/title and observe tab switches/closes |
| `activeTab` | Act on the active tab when needed |
| `scripting` | Inject the extractor if the content script is missing (e.g. page opened before install) |
| `storage` | Persist the queue, pause flag, and visit snapshot across service-worker restarts |
| `alarms` | Wake the service worker for periodic flush / dwell fallback |
| `host_permissions: http://127.0.0.1:41937/*` | POST events to the local daemon only |

The declared content script (`content.js`) runs on `http://*/*` and
`https://*/*` because page text can only be extracted from pages the extension
has been granted access to. It does **not** run on `chrome://`, `arc://`,
`about:`, `edge://`, `chrome-extension://`, or other browser-internal pages —
those are explicitly ignored by the service worker as well.

## How it works

- `background.js` (service worker)
  - Tracks the focused tab: `chrome.tabs.onActivated`, `onUpdated`,
    `onRemoved`, and `chrome.windows.onFocusChanged` (window blur counts as
    leaving).
  - On leaving/closing/navigating, finalizes the visit and — if the dwell was
    ≥ 2000 ms — enqueues a `page_visit`.
  - Arms a 5s dwell timer after each visit starts. At ≥ 5000 ms it asks
    `content.js` for text and enqueues one `page_content` per URL per visit
    (a 30–60s `chrome.alarms` check is a wake-up fallback if the service
    worker was suspended).
  - Batches events in memory, mirrors them to `chrome.storage.local`, and
    flushes every 10s, when the queue reaches 10, or right after a tab switch.
  - Drops the oldest events beyond 200 when the daemon is unreachable.
- `content.js`
  - Extracts text on request: prefers `<article>` / `<main>` / `role="main"`,
    falls back to `document.body`, strips
    `nav, header, footer, aside, script, style, form, button, iframe, svg` and
    hidden nodes, collapses whitespace, and caps output at 16,000 chars.
  - Listens for `copy` and reports non-empty selections (capped at 8,000
    chars) as an early `page_content` with `trigger: "copy"`.
- `popup.html` / `popup.js` — status and pause/resume control.

## Tuning

Knobs live at the top of `background.js`:

```js
const MIN_VISIT_MS = 2000;      // page_visit threshold
const DWELL_MS = 5000;          // page_content threshold
const FLUSH_INTERVAL_MS = 10000;
const FLUSH_BATCH_SIZE = 10;
const MAX_QUEUE = 200;
const MAX_CONTENT_CHARS = 16000;
```

Reload the extension after editing.

## Troubleshooting

- **Daemon shows Offline** — start `memex-daemon` and run
  `curl http://127.0.0.1:41937/health`; check the port if you changed
  `MEMEX_HTTP_PORT` (also update `EVENTS_URL` / `health` URLs in
  `background.js` and `popup.js`).
- **Queue keeps growing** — the daemon is unreachable. Events are retried;
  beyond 200 the oldest are dropped by design.
- **No `page_content`** — the page may be a browser-internal page, a PDF
  viewer, or a site where injection is blocked (e.g. the Chrome Web Store).
  `page_visit` still works there when the URL is http(s).
- **Popup stuck on “Checking…”** — close and reopen it; the service worker is
  woken by the status request.
- **Reload after code edits** — `chrome://extensions` → **Reload** on the
  Memex card. Reloading invalidates already-injected content scripts on old
  tabs until those pages are refreshed.

## Development checks

No tooling is required, but these are handy:

```sh
node --check background.js
node --check content.js
node --check popup.js
python3 -m json.tool manifest.json > /dev/null
```