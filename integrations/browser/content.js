/**
 * Memex Recorder — content script.
 *
 * Readability-lite extraction on demand (message `MEMEX_EXTRACT`) and an
 * optional copy signal for non-empty selections. Runs at document_idle on
 * http(s) pages; the extracted text is capped at 16000 chars.
 */

(() => {
  'use strict';

  if (window.__memexContentLoaded) return;
  window.__memexContentLoaded = true;

  const MAX_CHARS = 16000;
  const COPY_MAX_CHARS = 8000;

  const STRIP_SELECTOR = [
    'script',
    'style',
    'noscript',
    'template',
    'nav',
    'header',
    'footer',
    'aside',
    'form',
    'button',
    'input',
    'select',
    'textarea',
    'iframe',
    'svg',
    'canvas',
    'dialog',
    '[role="navigation"]',
    '[role="banner"]',
    '[role="contentinfo"]',
    '[role="search"]',
    '[role="menu"]',
    '[role="dialog"]',
    '[aria-hidden="true"]',
    '[hidden]',
  ].join(',');

  // Elements whose boundaries should become whitespace so text from adjacent
  // blocks does not run together (e.g. "TitleParagraph").
  const BLOCK_SELECTOR = [
    'p',
    'div',
    'section',
    'article',
    'main',
    'li',
    'tr',
    'br',
    'pre',
    'blockquote',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'figcaption',
    'td',
    'th',
    'dd',
    'dt',
  ].join(',');

  /**
   * Prefer semantic content containers. A candidate with real text wins; if
   * none has substantial text, the first candidate is used; otherwise body.
   */
  function pickRoot() {
    const selectors = ['article', 'main', '[role="main"]'];
    for (const selector of selectors) {
      const element = document.querySelector(selector);
      if (element && String(element.innerText || '').trim().length > 200) return element;
    }
    for (const selector of selectors) {
      const element = document.querySelector(selector);
      if (element) return element;
    }
    return document.body || null;
  }

  function collapse(text) {
    return String(text || '')
      .replace(/\u00a0/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function extract() {
    const root = pickRoot();
    let raw = '';

    if (root) {
      try {
        const clone = root.cloneNode(true);
        clone.querySelectorAll(STRIP_SELECTOR).forEach((element) => element.remove());
        clone.querySelectorAll(BLOCK_SELECTOR).forEach((element) => {
          element.appendChild(document.createTextNode(' '));
        });
        raw = clone.textContent || '';
      } catch (err) {
        // Cloning can fail on exotic nodes; fall back to a plain read.
        raw = root.textContent || '';
      }
    }

    let text = collapse(raw);
    if (!text && document.body) {
      text = collapse(document.body.textContent || '');
    }

    const truncated = text.length > MAX_CHARS;
    if (truncated) text = text.slice(0, MAX_CHARS);

    return {
      title: document.title || '',
      url: location.href,
      text,
      char_count: text.length,
      truncated,
    };
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || message.type !== 'MEMEX_EXTRACT') return false;
    try {
      sendResponse(extract());
    } catch (err) {
      sendResponse({
        title: document.title || '',
        url: location.href,
        text: '',
        char_count: 0,
        truncated: false,
        error: String(err),
      });
    }
    return false;
  });

  document.addEventListener(
    'copy',
    () => {
      try {
        const selection = window.getSelection();
        const text = selection ? String(selection).trim() : '';
        if (!text) return;

        chrome.runtime
          .sendMessage({
            type: 'MEMEX_COPY',
            text: text.slice(0, COPY_MAX_CHARS),
            title: document.title || '',
            url: location.href,
          })
          .catch(() => {});
      } catch (err) {
        // Extension context invalidated or clipboard blocked — stay silent.
      }
    },
    true
  );
})();