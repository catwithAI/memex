/**
 * Memex Recorder — MV3 service worker.
 *
 * Watches the focused browser tab, records a `page_visit` when the user
 * leaves a page after >= 2s, and captures `page_content` once per visit after
 * >= 5s of dwell (or on copy). Events are batched in memory (mirrored to
 * chrome.storage.local) and POSTed to memex-daemon every 10s, when 10 events
 * accumulate, or on tab switch.
 *
 * The queue is hard-capped at 200 events; if the daemon is offline, the
 * oldest events are dropped so memory/storage never grow unbounded.
 */

'use strict';

const DAEMON_BASE = 'http://127.0.0.1:41937';
const EVENTS_URL = `${DAEMON_BASE}/v1/events`;

const MIN_VISIT_MS = 2000; // page_visit threshold
const DWELL_MS = 5000; // page_content threshold
const FLUSH_INTERVAL_MS = 10000; // batch flush cadence
const FLUSH_BATCH_SIZE = 10; // flush early once the queue reaches this size
const MAX_QUEUE = 200; // hard cap when the daemon is offline
const FLUSH_CHUNK = 50; // max events per HTTP request
const MAX_CONTENT_CHARS = 16000;
const FETCH_TIMEOUT_MS = 2500;

const STORE = {
  QUEUE: 'memex_queue',
  PAUSED: 'memex_paused',
  VISIT: 'memex_visit',
};

const ALARM_FLUSH = 'memex-flush';
const ALARM_DWELL = 'memex-dwell';

// Schemes that must never be tracked. Only http(s) is eligible anyway, but the
// explicit list documents intent and guards future URL handling changes.
const IGNORED_SCHEME = /^(chrome|arc|edge|brave|vivaldi|opera|about|chrome-extension|chrome-search|chrome-untrusted|moz-extension|devtools|view-source|file):/i;

// ---------------------------------------------------------------------------
// Runtime state
// ---------------------------------------------------------------------------

let queue = [];
let paused = false;
let activeVisit = null;
let flushing = false;
let flushTimer = null;
let dwellTimer = null;
let storeChain = Promise.resolve();
let lastDelivery = { ok: null, ts: 0 };
let initPromise = null;

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function isTrackable(url) {
  if (typeof url !== 'string' || !/^https?:\/\//i.test(url)) return false;
  return !IGNORED_SCHEME.test(url);
}

function domainOf(url) {
  try {
    const parsed = new URL(url);
    return parsed.hostname || '';
  } catch (err) {
    return '';
  }
}

function getTab(tabId) {
  return chrome.tabs.get(tabId).catch(() => null);
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true }).catch(() => []);
  return (tabs && tabs[0]) || null;
}

function fetchWithTimeout(url, options, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs || FETCH_TIMEOUT_MS);
  return fetch(url, Object.assign({}, options, { signal: controller.signal }))
    .finally(() => clearTimeout(timer));
}

function persist(patch) {
  storeChain = storeChain
    .then(() => chrome.storage.local.set(patch))
    .catch(() => {});
  return storeChain;
}

function persistQueue() {
  return persist({ [STORE.QUEUE]: queue.slice() });
}

function persistVisit() {
  const snapshot = activeVisit ? Object.assign({}, activeVisit, { contentPending: false }) : null;
  return persist({ [STORE.VISIT]: snapshot });
}

// ---------------------------------------------------------------------------
// Event construction
// ---------------------------------------------------------------------------

function buildVisit(tab) {
  if (!tab || typeof tab.id !== 'number') return null;
  if (!isTrackable(tab.url)) return null;
  const domain = domainOf(tab.url);
  if (!domain) return null;
  return {
    tabId: tab.id,
    windowId: tab.windowId,
    url: tab.url,
    title: tab.title || '',
    domain,
    startTs: Date.now(),
    contentCaptured: false,
    contentPending: false,
  };
}

function pageVisitEvent(visit, dwellMs) {
  return {
    ts: Date.now(),
    source: 'browser',
    event_type: 'page_visit',
    app: 'browser',
    context_key: visit.domain,
    text_content: `${visit.title} ${visit.url}`.trim(),
    payload: {
      url: visit.url,
      title: visit.title,
      domain: visit.domain,
      dwell_ms: Math.round(dwellMs),
      tab_id: visit.tabId,
    },
  };
}

function pageContentEvent(visit, text, trigger) {
  const title = visit.title || '';
  const body = String(text || '').trim();
  const content = (body ? `${title}\n${body}` : title).slice(0, MAX_CONTENT_CHARS);
  if (!content) return null;
  return {
    ts: Date.now(),
    source: 'browser',
    event_type: 'page_content',
    app: 'browser',
    context_key: visit.domain,
    text_content: content,
    payload: {
      url: visit.url,
      title,
      domain: visit.domain,
      char_count: content.length,
      trigger,
    },
  };
}

// ---------------------------------------------------------------------------
// Queue & delivery
// ---------------------------------------------------------------------------

function enqueue(event) {
  if (!event || paused) return;
  queue.push(event);
  if (queue.length > MAX_QUEUE) {
    queue.splice(0, queue.length - MAX_QUEUE);
  }
  persistQueue();
  if (queue.length >= FLUSH_BATCH_SIZE) {
    flushQueue();
  } else {
    scheduleFlush();
  }
}

function scheduleFlush() {
  if (flushTimer) return;
  flushTimer = setTimeout(() => {
    flushTimer = null;
    flushQueue();
  }, FLUSH_INTERVAL_MS);
}

function clearFlushTimer() {
  if (flushTimer) {
    clearTimeout(flushTimer);
    flushTimer = null;
  }
}

async function flushQueue() {
  clearFlushTimer();
  if (flushing || queue.length === 0) return;

  flushing = true;
  const batch = queue.slice(0, FLUSH_CHUNK);
  const batchSet = new Set(batch);
  let ok = false;

  try {
    const response = await fetchWithTimeout(EVENTS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ events: batch }),
    });
    ok = response.ok;
  } catch (err) {
    ok = false;
  }

  flushing = false;
  lastDelivery = { ok, ts: Date.now() };

  if (ok) {
    // Filter by identity: the queue may have been capped while the request was
    // in flight, so positional slicing could drop events that were never sent.
    queue = queue.filter((event) => !batchSet.has(event));
    persistQueue();
    if (queue.length >= FLUSH_BATCH_SIZE) {
      flushQueue();
      return;
    }
  }

  if (queue.length > 0) scheduleFlush();
}

// ---------------------------------------------------------------------------
// Active visit tracking
// ---------------------------------------------------------------------------

function clearDwellTimer() {
  if (dwellTimer) {
    clearTimeout(dwellTimer);
    dwellTimer = null;
  }
}

function scheduleDwellCheck() {
  clearDwellTimer();
  if (!activeVisit) return;
  const elapsed = Date.now() - activeVisit.startTs;
  const delay = Math.max(0, DWELL_MS - elapsed);
  dwellTimer = setTimeout(() => {
    dwellTimer = null;
    runDwellCheck();
  }, Math.max(delay, 100));
}

function startVisit(tab) {
  clearDwellTimer();
  activeVisit = paused ? null : buildVisit(tab);
  persistVisit();
  if (activeVisit) scheduleDwellCheck();
}

function endVisit() {
  clearDwellTimer();
  const visit = activeVisit;
  activeVisit = null;
  persistVisit();
  if (!visit || paused) return;

  const dwellMs = Date.now() - visit.startTs;
  if (dwellMs >= MIN_VISIT_MS) {
    enqueue(pageVisitEvent(visit, dwellMs));
  }
}

async function runDwellCheck() {
  const visit = activeVisit;
  if (!visit || paused) return;

  if (Date.now() - visit.startTs < DWELL_MS) {
    scheduleDwellCheck();
    return;
  }
  if (visit.contentCaptured || visit.contentPending) return;

  // Confirm the user is still on this exact tab + URL before touching the page.
  const tab = await getTab(visit.tabId);
  if (!tab || !tab.active || tab.url !== visit.url || activeVisit !== visit) return;

  visit.contentPending = true;
  persistVisit();
  const result = await requestExtraction(visit.tabId);
  visit.contentPending = false;
  persistVisit();

  if (paused || activeVisit !== visit || !result) return;
  if (tab.title) visit.title = tab.title;

  const event = pageContentEvent(visit, result.text, 'dwell');
  if (!event) return;

  visit.contentCaptured = true;
  persistVisit();
  enqueue(event);
}

/**
 * Ask the content script for an extraction. If the script is not present
 * (e.g. extension installed while the page was already open), inject it once
 * and retry. Failures are silent: content capture is best-effort.
 */
async function requestExtraction(tabId) {
  const ask = () =>
    new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        resolve(value || null);
      };
      // Guard against a hung content script.
      const timer = setTimeout(() => finish(null), 3000);
      try {
        chrome.tabs.sendMessage(tabId, { type: 'MEMEX_EXTRACT' }, { frameId: 0 }, (response) => {
          clearTimeout(timer);
          if (chrome.runtime.lastError) {
            finish(null);
            return;
          }
          finish(response);
        });
      } catch (err) {
        clearTimeout(timer);
        finish(null);
      }
    });

  let result = await ask();
  if (result && typeof result.text === 'string') return result;

  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ['content.js'] });
  } catch (err) {
    return null;
  }

  result = await ask();
  return result && typeof result.text === 'string' ? result : null;
}

// ---------------------------------------------------------------------------
// Tab / window events
// ---------------------------------------------------------------------------

async function handleActivated(info) {
  const previous = activeVisit;
  const tab = await getTab(info.tabId);

  if (previous && tab && previous.tabId === tab.id && previous.url === tab.url) {
    if (tab.title && tab.title !== previous.title) {
      previous.title = tab.title;
      persistVisit();
    }
    return;
  }

  endVisit();
  startVisit(tab);
  flushQueue();
}

async function handleUpdated(tabId, changeInfo, tab) {
  if (!activeVisit || activeVisit.tabId !== tabId) return;

  if (changeInfo.url && changeInfo.url !== activeVisit.url) {
    endVisit();
    startVisit(tab);
    flushQueue();
    return;
  }

  if (changeInfo.status === 'complete') {
    // Same-URL reload: let the page be captured again for the new document.
    activeVisit.contentCaptured = false;
    activeVisit.contentPending = false;
    if (tab && tab.title) activeVisit.title = tab.title;
    persistVisit();
    scheduleDwellCheck();
    return;
  }

  if (changeInfo.title && activeVisit.tabId === tabId) {
    activeVisit.title = changeInfo.title;
    persistVisit();
  }
}

function handleRemoved(tabId) {
  if (!activeVisit || activeVisit.tabId !== tabId) return;
  endVisit();
  flushQueue();
}

async function handleWindowFocus(windowId) {
  if (windowId === chrome.windows.WINDOW_ID_NONE) {
    if (activeVisit) {
      endVisit();
      flushQueue();
    }
    return;
  }

  const tabs = await chrome.tabs.query({ active: true, windowId }).catch(() => []);
  const tab = tabs && tabs[0];
  if (!tab) return;

  if (activeVisit && activeVisit.tabId === tab.id && activeVisit.url === tab.url) return;

  endVisit();
  startVisit(tab);
  flushQueue();
}

// Copy/selection signal from content.js. Treated as an early page_content
// capture of the selected text, so the dwell extractor does not duplicate it.
function handleCopy(message, sender) {
  if (paused || !sender || !sender.tab) return;

  const tab = sender.tab;
  const url = message.url || tab.url;
  if (!isTrackable(url)) return;

  const domain = domainOf(url);
  if (!domain) return;

  const selection = String(message.text || '').trim().slice(0, MAX_CONTENT_CHARS);
  if (!selection) return;

  const matchesActive = activeVisit && activeVisit.tabId === tab.id && activeVisit.url === url;
  const visit = matchesActive
    ? activeVisit
    : {
        tabId: tab.id,
        url,
        title: message.title || tab.title || '',
        domain,
      };

  if (matchesActive) {
    activeVisit.contentCaptured = true;
    persistVisit();
  }

  const event = pageContentEvent(visit, selection, 'copy');
  if (event) enqueue(event);
}

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------

function ensureAlarms() {
  chrome.alarms.create(ALARM_FLUSH, { periodInMinutes: 1 });
  // Chrome clamps sub-30s periods; this is only a wake-up fallback for the
  // precise 5s setTimeout dwell check.
  chrome.alarms.create(ALARM_DWELL, { periodInMinutes: 0.5 });
}

async function doInit() {
  const data = await chrome.storage.local.get([STORE.QUEUE, STORE.PAUSED, STORE.VISIT]).catch(() => ({}));
  if (Array.isArray(data[STORE.QUEUE])) {
    queue = data[STORE.QUEUE].slice(-MAX_QUEUE);
  }
  paused = data[STORE.PAUSED] === true;

  ensureAlarms();

  if (paused) {
    activeVisit = null;
    persistVisit();
    return;
  }

  const saved = data[STORE.VISIT];
  const tab = await getActiveTab();

  if (saved && tab && saved.tabId === tab.id && saved.url === tab.url) {
    activeVisit = Object.assign({}, saved, { contentPending: false });
    if (tab.title) activeVisit.title = tab.title;
    scheduleDwellCheck();
  } else if (tab) {
    startVisit(tab);
  } else {
    // No focused window/tab (e.g. browser closed): drop any stale snapshot.
    activeVisit = null;
    persistVisit();
  }

  if (queue.length > 0) scheduleFlush();
}

function init() {
  if (!initPromise) initPromise = doInit().catch(() => {});
  return initPromise;
}

function buildStatus() {
  const visit = activeVisit && !paused ? activeVisit : null;
  return {
    paused,
    queue: queue.length,
    daemon: lastDelivery,
    active: visit
      ? {
          url: visit.url,
          title: visit.title,
          domain: visit.domain,
          dwell_ms: Math.max(0, Date.now() - visit.startTs),
          content_captured: visit.contentCaptured,
        }
      : null,
  };
}

// ---------------------------------------------------------------------------
// Listener registration (must happen synchronously on service worker start)
// ---------------------------------------------------------------------------

chrome.runtime.onStartup.addListener(() => {
  init();
});

chrome.runtime.onInstalled.addListener(() => {
  init();
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== 'object') return false;

  if (message.type === 'MEMEX_STATUS') {
    init().then(() => sendResponse(buildStatus()));
    return true;
  }

  if (message.type === 'MEMEX_COPY') {
    init().then(() => handleCopy(message, sender));
    return false;
  }

  return false;
});

chrome.tabs.onActivated.addListener((info) => {
  init()
    .then(() => handleActivated(info))
    .catch(() => {});
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  init()
    .then(() => handleUpdated(tabId, changeInfo, tab))
    .catch(() => {});
});

chrome.tabs.onRemoved.addListener((tabId) => {
  init()
    .then(() => handleRemoved(tabId))
    .catch(() => {});
});

chrome.windows.onFocusChanged.addListener((windowId) => {
  init()
    .then(() => handleWindowFocus(windowId))
    .catch(() => {});
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local' || !changes[STORE.PAUSED]) return;
  paused = changes[STORE.PAUSED].newValue === true;
  if (paused) {
    clearDwellTimer();
    activeVisit = null;
    persistVisit();
  } else {
    init()
      .then(async () => {
        const tab = await getActiveTab();
        if (tab) startVisit(tab);
      })
      .catch(() => {});
  }
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_FLUSH) {
    init()
      .then(() => flushQueue())
      .catch(() => {});
  } else if (alarm.name === ALARM_DWELL) {
    init()
      .then(async () => {
        if (activeVisit) await runDwellCheck();
      })
      .catch(() => {});
  }
});

init();