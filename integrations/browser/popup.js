/**
 * Memex Recorder — popup.
 *
 * Shows daemon health, the current recording state, and the queued event
 * count; the button pauses/resumes recording via chrome.storage.local (the
 * service worker mirrors the flag through storage.onChanged).
 */

'use strict';

const HEALTH_URL = 'http://127.0.0.1:41937/health';
const REFRESH_MS = 2000;

const els = {
  daemon: document.getElementById('daemon'),
  queue: document.getElementById('queue'),
  page: document.getElementById('page'),
  recording: document.getElementById('recording'),
  toggle: document.getElementById('toggle'),
};

function pluralEvents(count) {
  return `${count} ${count === 1 ? 'event' : 'events'}`;
}

function setDaemon(state, label) {
  const dot = document.createElement('span');
  dot.className = `dot ${state}`;
  const text = document.createElement('span');
  text.textContent = label;
  els.daemon.replaceChildren(dot, text);
}

async function checkDaemon() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 1500);
  try {
    const response = await fetch(HEALTH_URL, {
      signal: controller.signal,
      cache: 'no-store',
    });
    if (!response.ok) return { ok: false };
    const data = await response.json();
    return { ok: true, data };
  } catch (err) {
    return { ok: false };
  } finally {
    clearTimeout(timer);
  }
}

async function getStatus() {
  try {
    const status = await chrome.runtime.sendMessage({ type: 'MEMEX_STATUS' });
    if (
      status &&
      typeof status.queue === 'number' &&
      typeof status.paused === 'boolean'
    ) {
      return status;
    }
  } catch (err) {
    // Service worker may be restarting; fall back to stored values.
  }
  const stored = await chrome.storage.local.get(['memex_queue', 'memex_paused']).catch(() => ({}));
  const queue = Array.isArray(stored.memex_queue) ? stored.memex_queue.length : 0;
  return { queue, paused: stored.memex_paused === true, active: null };
}

function render(status, daemon) {
  const daemonOk = daemon.ok;
  if (daemonOk) {
    const buffered =
      daemon.data && typeof daemon.data.buffered_events === 'number'
        ? daemon.data.buffered_events
        : null;
    setDaemon('online', buffered ? `Online · ${buffered} buffered` : 'Online');
  } else {
    setDaemon('offline', 'Offline');
  }

  els.queue.textContent = daemonOk
    ? pluralEvents(status.queue)
    : `${pluralEvents(status.queue)} · pending`;

  const active = status.active;
  if (active && active.domain) {
    els.page.textContent = active.domain;
    els.page.title = active.title ? `${active.title}\n${active.url}` : active.url;
  } else {
    els.page.textContent = '—';
    els.page.title = '';
  }

  let recording = 'Idle';
  if (status.paused) recording = 'Paused';
  else if (active) recording = 'Recording';
  els.recording.textContent = recording;

  els.toggle.textContent = status.paused ? 'Resume recording' : 'Pause recording';
  els.toggle.dataset.paused = status.paused ? 'true' : 'false';
}

async function refresh() {
  const [status, daemon] = await Promise.all([getStatus(), checkDaemon()]);
  render(status, daemon);
}

els.toggle.addEventListener('click', async () => {
  const status = await getStatus();
  const next = !status.paused;
  try {
    await chrome.storage.local.set({ memex_paused: next });
  } catch (err) {
    return;
  }
  refresh();
});

refresh();
setInterval(refresh, REFRESH_MS);