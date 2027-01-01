// Web terminal page (full interactive terminal).
//
// Flow:
//   mount() → measure layout → POST /api/terminal/token (cookie + CSRF) →
//   new WebSocket(`/api/terminal/ws?token=…&cols=…&rows=…`) → binary frames are
//   raw PTY bytes (streaming UTF-8 TextDecoder) fed to VTParser/VTScreen and
//   painted by TerminalRenderer; text frames are JSON control messages
//   (ready / error / exit / pong).
//
// Keyboard input is captured through a hidden textarea so IME composition,
// paste and CDP `Input.insertText` all work; non-printable keys are mapped by
// `keyToSequence()` (static/js/terminal.js). The terminal keeps its own
// 1000-line scrollback (mouse wheel); scrolling back anchors the viewed rows
// so new output does not yank the view back to the bottom.
//
// Keyboard escape hatch (WCAG 2.1.2): Tab is sent to the shell while capture
// is active. Plain F6 releases keyboard capture — the hidden textarea blurs
// and a hint bar appears; Tab then moves focus between page controls normally.
// Clicking the terminal, pressing Enter on the focused terminal region, or
// clicking the "re-enter terminal" button captures the keyboard again.
//
// Idle timeout: NO automatic client heartbeat is sent. The backend resets its
// 30-minute idle timer on ANY client frame (including `{type:'ping'}` — see
// ayane_panel/terminal.py), so pinging would prevent abandoned sessions from
// ever being reaped. Without pings the server closes idle sessions regardless
// of tab visibility and sends `{"type":"exit","reason":"idle"}`; a `pong`
// message from the server is still accepted and ignored.

import { h, icon, toast } from '../ui.js';
import { api } from '../api.js';
import { I18n } from '../i18n.js';
import { VTScreen, VTParser, TerminalRenderer, keyToSequence } from '../terminal.js';

const STYLE_HREF = '/static/css/pages-terminal.css';
const RESIZE_DEBOUNCE_MS = 90;
const INPUT_CHUNK = 32768;
const PENDING_INPUT_MAX = 8192;

let active = null;

const STATUS_META = {
  idle: { key: 'terminal.statusIdle', kind: 'muted' },
  connecting: { key: 'terminal.statusConnecting', kind: 'warn' },
  connected: { key: 'terminal.statusConnected', kind: 'ok' },
  disconnected: { key: 'terminal.statusDisconnected', kind: 'muted' },
  exited: { key: 'terminal.statusEnded', kind: 'muted' },
  error: { key: 'terminal.statusError', kind: 'err' },
};

const MODE_META = {
  pty: { key: 'terminal.modePty', kind: 'ok', label: 'pty' },
  conpty: { key: 'terminal.modeConpty', kind: 'info', label: 'conpty' },
  pipe: { key: 'terminal.modePipe', kind: 'warn', label: 'pipe' },
};

function ensureStylesheet() {
  const existing = document.querySelector(`link[rel="stylesheet"][href="${STYLE_HREF}"]`);
  if (existing) return { link: existing, injected: null };
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = STYLE_HREF;
  link.dataset.pageStyle = 'terminal';
  document.head.appendChild(link);
  return { link, injected: link };
}

function stylesheetReady(link) {
  if (!link) return Promise.resolve();
  let loaded = false;
  try {
    loaded = Boolean(link.sheet);
  } catch {
    loaded = false;
  }
  if (loaded) return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      resolve();
    };
    link.addEventListener('load', finish, { once: true });
    link.addEventListener('error', finish, { once: true });
    // Never block the terminal on a slow/broken stylesheet.
    setTimeout(finish, 1000);
  });
}

function translateServerCode(code, fallback) {
  if (typeof code === 'string' && code) {
    const translated = I18n.t(code);
    if (translated && translated !== code) return translated;
  }
  return fallback || I18n.t('terminal.connectFailed');
}

function createPage(el, injectedLink, stylesheetLink) {
  const t = (key, vars) => I18n.t(key, vars);

  // ---- state --------------------------------------------------------------
  let destroyed = false;
  let runId = 0;
  let ws = null;
  let status = 'idle';
  let mode = null;
  let exitInfo = null;
  let serverError = null;
  let gotReady = false;
  let pendingFocus = true;
  let composing = false;
  let released = false;
  let pendingInput = '';
  let resizeTimer = null;
  let renderer = null;

  const screen = new VTScreen(80, 24);
  let parser = new VTParser(screen, { onResponse: (seq) => sendInput(seq) });
  let decoder = new TextDecoder('utf-8', { stream: true });

  // ---- DOM ----------------------------------------------------------------
  const statusBadge = h('span', {
    class: 'badge badge-muted term-status-badge',
    role: 'status',
    'aria-live': 'polite',
  });
  const modeBadge = h('span', { class: 'badge badge-muted term-mode-badge mono', hidden: true });

  const reconnectBtn = h(
    'button',
    { type: 'button', class: 'btn btn-sm term-btn', title: t('terminal.reconnect'), onclick: () => reconnect() },
    icon('refresh', 15),
    h('span', {}, t('terminal.reconnect'))
  );
  const clearBtn = h(
    'button',
    { type: 'button', class: 'btn btn-sm btn-ghost term-btn', title: t('terminal.clear'), onclick: () => clearTerminal() },
    icon('trash', 15),
    h('span', {}, t('terminal.clear'))
  );
  const copyBtn = h(
    'button',
    { type: 'button', class: 'btn btn-sm btn-ghost term-btn', title: t('terminal.copyOutput'), onclick: () => copyOutput() },
    icon('copy', 15),
    h('span', {}, t('terminal.copyOutput'))
  );
  const keyHint = h(
    'span',
    { class: 'term-keyhint', title: t('terminal.keyHint') },
    icon('terminal', 13),
    h('span', {}, t('terminal.keyHintShort'))
  );

  const head = h(
    'div',
    { class: 'page-head term-head' },
    h(
      'div',
      { class: 'term-head-text' },
      h('h2', {}, t('nav.terminal')),
      h('p', { class: 'page-desc' }, t('terminal.desc'))
    ),
    h(
      'div',
      { class: 'toolbar term-toolbar', role: 'toolbar', 'aria-label': t('nav.terminal') },
      statusBadge,
      modeBadge,
      reconnectBtn,
      clearBtn,
      copyBtn,
      keyHint
    )
  );

  const pipeNotice = h('div', { class: 'banner banner-warn term-pipe-notice', role: 'status', hidden: true });
  const noticeSlot = h('div', { class: 'term-notice', hidden: true }, pipeNotice);
  // Build the dismissible banner content with the same structure as ui.banner().
  {
    const closeBtn = h(
      'button',
      {
        type: 'button',
        class: 'banner-close btn btn-icon btn-ghost btn-sm',
        'aria-label': t('common.close'),
        title: t('common.close'),
        onclick: () => {
          pipeNotice.hidden = true;
          noticeSlot.hidden = true;
        },
      },
      icon('close', 14)
    );
    pipeNotice.replaceChildren(
      h('span', { class: 'banner-icon' }, icon('warning', 16)),
      h('span', { class: 'banner-text' }, t('terminal.pipeNotice')),
      closeBtn
    );
  }

  const viewport = h('div', { class: 'term-viewport' });
  const ime = h('textarea', {
    class: 'term-ime',
    'aria-label': t('terminal.inputLabel'),
    tabindex: '-1',
    autocomplete: 'off',
    autocapitalize: 'off',
    autocorrect: 'off',
    spellcheck: 'false',
    wrap: 'off',
    rows: 1,
  });
  const overlay = h('div', { class: 'term-overlay', hidden: true });
  const exitBanner = h('div', { class: 'term-exit', hidden: true, role: 'status' });
  const releasedBar = h(
    'div',
    { class: 'term-released', hidden: true, role: 'status' },
    h('span', { class: 'term-released-icon' }, icon('info', 16)),
    h('span', { class: 'term-released-text' }, t('terminal.keyboardReleased')),
    h(
      'button',
      { type: 'button', class: 'btn btn-primary btn-sm term-reenter', onclick: () => focusTerminal() },
      icon('terminal', 15),
      h('span', {}, t('terminal.reenter'))
    )
  );
  const scrollChipText = h('span', {});
  const scrollChip = h(
    'button',
    {
      type: 'button',
      class: 'term-scroll-chip',
      hidden: true,
      onclick: () => {
        if (renderer) renderer.scrollToBottom();
        updateScrollChip(0);
        focusTerminal();
      },
    },
    icon('chevron', 13),
    scrollChipText
  );
  const stage = h(
    'div',
    {
      class: 'term-stage',
      tabindex: '0',
      role: 'application',
      'aria-label': t('terminal.ariaLabel'),
      title: t('terminal.keyHint'),
    },
    viewport,
    ime,
    overlay,
    exitBanner,
    releasedBar,
    scrollChip
  );
  const card = h('div', { class: 'term-card' }, stage);
  const root = h('div', { class: 'page page-terminal' }, head, noticeSlot, card);

  // ---- badges / overlays --------------------------------------------------
  function setStatus(next) {
    status = next;
    const meta = STATUS_META[next] || STATUS_META.idle;
    statusBadge.className = `badge badge-${meta.kind} term-status-badge`;
    statusBadge.textContent = t(meta.key);
    card.dataset.status = next;
  }

  function setMode(next) {
    mode = next && typeof next === 'string' ? next : null;
    if (!mode) {
      modeBadge.hidden = true;
      modeBadge.textContent = '';
      return;
    }
    const meta = MODE_META[mode] || { key: 'terminal.modeLabel', kind: 'muted', label: mode };
    modeBadge.hidden = false;
    modeBadge.className = `badge badge-${meta.kind} term-mode-badge mono`;
    modeBadge.textContent = meta.label;
    modeBadge.title = `${t('terminal.modeLabel')}: ${t(meta.key)}`;
    card.dataset.mode = mode;
  }

  function showConnecting() {
    overlay.hidden = false;
    overlay.dataset.kind = 'connecting';
    overlay.replaceChildren(
      h(
        'div',
        { class: 'term-overlay-card' },
        h('span', { class: 'spinner term-spinner', 'aria-hidden': 'true' }),
        h('p', { class: 'term-overlay-text' }, t('terminal.connecting'))
      )
    );
  }

  function showError(message) {
    overlay.hidden = false;
    overlay.dataset.kind = 'error';
    const retryBtn = h(
      'button',
      { type: 'button', class: 'btn btn-primary btn-sm', onclick: () => reconnect() },
      icon('refresh', 15),
      h('span', {}, t('terminal.reconnect'))
    );
    overlay.replaceChildren(
      h(
        'div',
        { class: 'term-overlay-card', role: 'alert' },
        h('span', { class: 'term-overlay-icon' }, icon('warning', 26)),
        h('p', { class: 'term-overlay-text' }, message),
        retryBtn
      )
    );
  }

  function hideOverlay() {
    overlay.hidden = true;
    overlay.replaceChildren();
  }

  function showExit(info) {
    exitBanner.hidden = false;
    let text;
    if (info && info.reason === 'idle') text = t('terminal.exitedIdle');
    else if (info && info.code !== null && info.code !== undefined && info.code !== '') {
      text = t('terminal.exited', { code: info.code });
    } else text = t('terminal.exitedNoCode');
    const retryBtn = h(
      'button',
      { type: 'button', class: 'btn btn-primary btn-sm', onclick: () => reconnect() },
      icon('refresh', 15),
      h('span', {}, t('terminal.reconnect'))
    );
    exitBanner.replaceChildren(
      h('span', { class: 'term-exit-icon' }, icon('info', 16)),
      h('span', { class: 'term-exit-text' }, text),
      retryBtn
    );
  }

  function hideExit() {
    exitBanner.hidden = true;
    exitBanner.replaceChildren();
  }

  function updateScrollChip(offset) {
    if (offset > 0) {
      scrollChipText.textContent = t('terminal.scrollbackChip', { n: offset });
      scrollChip.hidden = false;
    } else {
      scrollChip.hidden = true;
    }
  }

  function showPipeNotice(show) {
    if (show) {
      noticeSlot.hidden = false;
      pipeNotice.hidden = false;
    } else {
      noticeSlot.hidden = true;
      pipeNotice.hidden = true;
    }
  }

  // ---- socket helpers -----------------------------------------------------
  function sendCtrl(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify(obj));
      return true;
    } catch {
      return false;
    }
  }

  function queuePendingInput(text) {
    if (!text) return;
    pendingInput += text;
    if (pendingInput.length > PENDING_INPUT_MAX) pendingInput = pendingInput.slice(-PENDING_INPUT_MAX);
  }

  function flushPendingInput() {
    if (!pendingInput || destroyed) return;
    const text = pendingInput;
    pendingInput = '';
    sendInput(text);
  }

  function sendInput(text) {
    if (!text) return;
    if (!ws || ws.readyState !== WebSocket.OPEN || !gotReady) {
      // Typed before the session is ready (or while reconnecting): buffer a
      // bounded amount and flush it as soon as the `ready` frame arrives.
      queuePendingInput(text);
      return;
    }
    let offset = 0;
    while (offset < text.length) {
      let end = Math.min(text.length, offset + INPUT_CHUNK);
      if (end < text.length) {
        const code = text.charCodeAt(end - 1);
        if (code >= 0xd800 && code <= 0xdbff) end -= 1; // never split a surrogate pair
      }
      if (end <= offset) end = Math.min(text.length, offset + INPUT_CHUNK);
      sendCtrl({ type: 'in', data: text.slice(offset, end) });
      offset = end;
    }
  }

  function teardownSocket() {
    const sock = ws;
    ws = null;
    if (!sock) return;
    sock.onopen = null;
    sock.onmessage = null;
    sock.onerror = null;
    sock.onclose = null;
    try {
      if (sock.readyState === WebSocket.OPEN || sock.readyState === WebSocket.CONNECTING) {
        sock.close(1000, 'client closing');
      }
    } catch {
      /* ignore */
    }
  }

  function resetTerminal() {
    screen.reset();
    parser = new VTParser(screen, { onResponse: (seq) => sendInput(seq) });
    decoder = new TextDecoder('utf-8', { stream: true });
    renderer.resetScroll();
    renderer.clearCache();
    renderer.renderNow();
    updateScrollChip(0);
  }

  function onBytes(bytes) {
    let text = '';
    try {
      text = decoder.decode(bytes, { stream: true });
    } catch {
      text = '';
    }
    if (!text) return;
    parser.write(text);
    renderer.onOutput();
  }

  function handleMessage(ev) {
    const data = ev.data;
    if (typeof data === 'string') {
      let msg;
      try {
        msg = JSON.parse(data);
      } catch {
        return;
      }
      if (!msg || typeof msg !== 'object') return;
      switch (msg.type) {
        case 'ready':
          gotReady = true;
          serverError = null;
          setMode(typeof msg.mode === 'string' && msg.mode ? msg.mode : 'pipe');
          setStatus('connected');
          showPipeNotice(msg.mode === 'pipe');
          hideOverlay();
          // Make sure the session matches the latest measured layout.
          sendCtrl({ type: 'resize', cols: screen.cols, rows: screen.rows });
          // Flush anything typed while the session was still connecting.
          flushPendingInput();
          if (pendingFocus) {
            pendingFocus = false;
            focusTerminal();
          }
          break;
        case 'error': {
          const text = translateServerCode(msg.code, msg.message);
          serverError = text;
          pendingInput = '';
          setStatus('error');
          showError(text);
          break;
        }
        case 'exit':
          exitInfo = {
            code: msg.code === undefined ? null : msg.code,
            reason: typeof msg.reason === 'string' ? msg.reason : '',
          };
          pendingInput = '';
          setStatus('exited');
          hideOverlay();
          showExit(exitInfo);
          break;
        case 'pong':
        default:
          break;
      }
      return;
    }
    if (data instanceof ArrayBuffer) {
      onBytes(new Uint8Array(data));
      return;
    }
    if (typeof Blob !== 'undefined' && data instanceof Blob) {
      data
        .arrayBuffer()
        .then((buf) => {
          if (destroyed || !ws) return;
          onBytes(new Uint8Array(buf));
        })
        .catch(() => {});
    }
  }

  function handleClose() {
    if (destroyed) return;
    pendingInput = '';
    if (exitInfo) {
      setStatus('exited');
      hideOverlay();
      showExit(exitInfo);
      return;
    }
    if (serverError) {
      setStatus('error');
      showError(serverError);
      return;
    }
    setStatus('error');
    showError(gotReady ? t('terminal.disconnected') : t('terminal.connectFailed'));
  }

  function openSocket(id, token) {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${window.location.host}/api/terminal/ws?token=${encodeURIComponent(token)}&cols=${screen.cols}&rows=${screen.rows}`;
    let sock;
    try {
      sock = new WebSocket(url);
    } catch {
      if (destroyed || id !== runId) return;
      setStatus('error');
      showError(t('terminal.connectFailed'));
      return;
    }
    ws = sock;
    sock.binaryType = 'arraybuffer';
    sock.onmessage = (ev) => {
      if (destroyed || id !== runId || ws !== sock) return;
      handleMessage(ev);
    };
    sock.onerror = () => {
      // The close event that follows performs the UI transition.
    };
    sock.onclose = () => {
      if (destroyed || id !== runId || ws !== sock) return;
      ws = null;
      handleClose();
    };
  }

  async function connect() {
    if (destroyed) return;
    const id = ++runId;
    teardownSocket();
    hideExit();
    exitInfo = null;
    serverError = null;
    gotReady = false;
    pendingInput = '';
    setReleased(false);
    setStatus('connecting');
    setMode(null);
    showPipeNotice(false);
    showConnecting();

    // Wait for the page stylesheet so the first measurement uses the real
    // terminal font metrics (and the initial WS cols/rows are accurate).
    await stylesheetReady(stylesheetLink);
    if (destroyed || id !== runId) return;

    // Measure before requesting the token so cols/rows sent on the WS URL are real.
    const size = renderer.computeSize(80, 24);
    if (size.cols !== screen.cols || size.rows !== screen.rows) screen.resize(size.cols, size.rows);
    resetTerminal();

    let token = '';
    try {
      const res = await api.post('/api/terminal/token');
      if (destroyed || id !== runId) return;
      token = res && typeof res.token === 'string' ? res.token : '';
    } catch (err) {
      if (destroyed || id !== runId) return;
      const message = err && err.message ? String(err.message) : t('terminal.connectFailed');
      pendingInput = '';
      setStatus('error');
      showError(message);
      return;
    }
    if (!token) {
      pendingInput = '';
      setStatus('error');
      showError(t('terminal.connectFailed'));
      return;
    }
    openSocket(id, token);
  }

  function reconnect() {
    if (destroyed) return;
    pendingFocus = true;
    connect();
  }

  // ---- actions ------------------------------------------------------------
  function setReleased(value) {
    released = Boolean(value);
    releasedBar.hidden = !released;
  }

  function focusTerminal() {
    if (destroyed) return;
    if (released) setReleased(false);
    try {
      ime.focus({ preventScroll: true });
    } catch {
      try {
        ime.focus();
      } catch {
        /* ignore */
      }
    }
  }

  function releaseKeyboard() {
    if (destroyed || released) return;
    setReleased(true);
    composing = false;
    ime.value = '';
    try {
      ime.blur();
    } catch {
      /* ignore */
    }
    // Keep focus on the terminal region so Tab continues to the re-enter
    // button and then out to the rest of the page (no focus trap).
    try {
      stage.focus({ preventScroll: true });
    } catch {
      try {
        stage.focus();
      } catch {
        /* ignore */
      }
    }
  }

  function applyResize(notify) {
    if (destroyed) return false;
    const size = renderer.computeSize(80, 24);
    const changed = screen.resize(size.cols, size.rows);
    if (changed) {
      renderer.renderNow();
      if (notify) sendCtrl({ type: 'resize', cols: screen.cols, rows: screen.rows });
    }
    return changed;
  }

  function refreshMetrics() {
    if (destroyed || !renderer) return;
    renderer.measure();
    if (!applyResize(true)) renderer.renderNow();
  }

  function scheduleResize() {
    if (destroyed) return;
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      resizeTimer = null;
      applyResize(true);
    }, RESIZE_DEBOUNCE_MS);
  }

  function clearTerminal() {
    if (destroyed) return;
    screen.clear();
    renderer.resetScroll();
    renderer.clearCache();
    renderer.renderNow();
    updateScrollChip(0);
    focusTerminal();
  }

  async function copyText(text) {
    let ok = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok) {
      try {
        const helper = document.createElement('textarea');
        helper.value = text;
        helper.setAttribute('readonly', '');
        helper.style.position = 'fixed';
        helper.style.top = '0';
        helper.style.left = '0';
        helper.style.opacity = '0';
        document.body.appendChild(helper);
        helper.select();
        ok = document.execCommand('copy');
        helper.remove();
      } catch {
        ok = false;
      }
    }
    return ok;
  }

  async function copyOutput() {
    if (destroyed) return;
    const text = screen.getText({ includeScrollback: true });
    if (!text) {
      toast(t('terminal.nothingToCopy'), 'info');
      return;
    }
    const ok = await copyText(text);
    if (destroyed) return;
    focusTerminal();
    if (ok) toast(t('common.copied'), 'success');
    else toast(t('terminal.copyFailed'), 'error');
  }

  // ---- input --------------------------------------------------------------
  function commitTextarea() {
    if (destroyed) return;
    const value = ime.value;
    if (!value) return;
    ime.value = '';
    sendInput(value.replace(/\r\n/g, '\r').replace(/\n/g, '\r'));
  }

  function onKeyDown(ev) {
    if (destroyed || released) return;
    const plain = !ev.ctrlKey && !ev.altKey && !ev.metaKey && !ev.shiftKey;
    if (plain && ev.key === 'F6') {
      // Escape hatch: release keyboard capture so Tab/Shift+Tab move focus.
      ev.preventDefault();
      ev.stopPropagation();
      releaseKeyboard();
      return;
    }
    if (ev.isComposing || composing || ev.keyCode === 229) return; // IME owns the key
    if (ev.ctrlKey && ev.shiftKey && !ev.altKey && !ev.metaKey && (ev.key === 'C' || ev.key === 'c')) {
      // Ctrl+Shift+C copies the current text selection (if any) instead of ^C.
      ev.preventDefault();
      ev.stopPropagation();
      let selected = '';
      try {
        selected = window.getSelection ? String(window.getSelection() || '') : '';
      } catch {
        selected = '';
      }
      if (selected) {
        copyText(selected)
          .then((ok) => {
            if (destroyed) return;
            if (!released) focusTerminal();
            toast(ok ? t('common.copied') : t('terminal.copyFailed'), ok ? 'success' : 'error');
          })
          .catch(() => {});
      }
      return;
    }
    const seq = keyToSequence(ev, screen.applicationCursor);
    if (seq === null) return; // browser handles it (printable text arrives via input)
    ev.preventDefault();
    ev.stopPropagation();
    if (seq !== '') sendInput(seq);
  }

  function onStageKeyDown(ev) {
    if (destroyed) return;
    const plain = !ev.ctrlKey && !ev.altKey && !ev.metaKey && !ev.shiftKey;
    if (plain && ev.key === 'F6') {
      ev.preventDefault();
      ev.stopPropagation();
      if (released) focusTerminal();
      else releaseKeyboard();
      return;
    }
    if (!released) return;
    // With capture released, only Enter/Space on the stage itself re-captures;
    // Tab and all other keys keep their normal browser behavior.
    if (ev.target === stage && (ev.key === 'Enter' || ev.key === ' ')) {
      ev.preventDefault();
      ev.stopPropagation();
      focusTerminal();
    }
  }

  function onInput(ev) {
    if (destroyed) return;
    if (composing || ev.isComposing) return;
    commitTextarea();
  }

  function onCompositionStart() {
    composing = true;
  }

  function onCompositionEnd() {
    composing = false;
    // In case the browser does not emit a final non-composing input event.
    setTimeout(() => {
      if (!destroyed) commitTextarea();
    }, 0);
  }

  function onPaste(ev) {
    ev.preventDefault();
    if (destroyed) return;
    let text = '';
    try {
      const cd = ev.clipboardData || window.clipboardData;
      text = cd ? cd.getData('text/plain') || cd.getData('text') || '' : '';
    } catch {
      text = '';
    }
    if (ime.value) ime.value = '';
    if (!text) return;
    sendInput(text.replace(/\r\n/g, '\r').replace(/\n/g, '\r'));
  }

  ime.addEventListener('keydown', onKeyDown);
  ime.addEventListener('input', onInput);
  ime.addEventListener('compositionstart', onCompositionStart);
  ime.addEventListener('compositionend', onCompositionEnd);
  ime.addEventListener('paste', onPaste);
  ime.addEventListener('blur', () => {
    if (!composing) ime.value = '';
  });

  stage.addEventListener('keydown', onStageKeyDown);

  stage.addEventListener('mousedown', (ev) => {
    if (destroyed) return;
    if (ev.target && ev.target.closest && ev.target.closest('button, a, input, select, textarea')) return;
    // Focus after the default mousedown handling so text selection still works.
    // Clicking the terminal also re-captures the keyboard after F6 release.
    setTimeout(() => {
      if (!destroyed) focusTerminal();
    }, 0);
  });

  stage.addEventListener('focus', () => {
    if (document.activeElement === stage && !released) focusTerminal();
  });

  stage.addEventListener(
    'wheel',
    (ev) => {
      if (destroyed) return;
      if (ev.target && ev.target.closest && ev.target.closest('.term-exit, .term-released, .term-scroll-chip')) return;
      ev.preventDefault();
      if (screen.alternate) return; // full-screen apps own the screen
      const unit = ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? 400 : 1;
      const dy = ev.deltaY * unit;
      if (!dy) return;
      const lines = Math.max(1, Math.min(10, Math.round(Math.abs(dy) / 40) || 1));
      renderer.scrollLines(dy < 0 ? lines : -lines);
    },
    { passive: false }
  );

  // ---- lifecycle ----------------------------------------------------------
  const ro = typeof ResizeObserver === 'function' ? new ResizeObserver(() => scheduleResize()) : null;

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    runId += 1;
    pendingInput = '';
    released = false;
    teardownSocket();
    if (resizeTimer) {
      clearTimeout(resizeTimer);
      resizeTimer = null;
    }
    if (ro) {
      try {
        ro.disconnect();
      } catch {
        /* ignore */
      }
    }
    try {
      ime.blur();
    } catch {
      /* ignore */
    }
    try {
      renderer.destroy();
    } catch {
      /* ignore */
    }
    if (root.parentNode) root.remove();
    if (injectedLink && injectedLink.parentNode) injectedLink.remove();
  }

  // ---- mount --------------------------------------------------------------
  setStatus('idle');
  el.appendChild(root);
  renderer = new TerminalRenderer(viewport, screen, { onScroll: updateScrollChip });
  const initialSize = renderer.computeSize(80, 24);
  if (initialSize.cols !== screen.cols || initialSize.rows !== screen.rows) {
    screen.resize(initialSize.cols, initialSize.rows);
  }
  renderer.renderNow();
  if (ro) ro.observe(stage);
  // Web fonts (if any) can change the measured cell metrics after load.
  try {
    if (document.fonts && document.fonts.ready && typeof document.fonts.ready.then === 'function') {
      document.fonts.ready
        .then(() => {
          if (!destroyed) refreshMetrics();
        })
        .catch(() => {});
    }
  } catch {
    /* ignore */
  }
  focusTerminal();
  connect();

  return { destroy };
}

export default {
  terminal: {
    titleKey: 'nav.terminal',
    mount(el) {
      if (active) {
        try {
          active.destroy();
        } catch {
          /* ignore */
        }
        active = null;
      }
      const { link, injected } = ensureStylesheet();
      active = createPage(el, injected, link);
    },
    unmount() {
      if (!active) return;
      const page = active;
      active = null;
      try {
        page.destroy();
      } catch (err) {
        if (typeof console !== 'undefined' && console.error) console.error('[terminal] unmount failed:', err);
      }
    },
  },
};
