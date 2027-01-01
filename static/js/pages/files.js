// Files page: dual-pane SFTP-like file manager.
//   Left  pane — local upload queue: file/folder pickers, drag & drop, chunked
//                resumable uploads (8 MB chunks, 2 concurrent workers, pause /
//                resume / retry / cancel), per-item progress + speed.
//   Right pane — server browser: roots selector, breadcrumb, listing with
//                edit / download / rename / chmod / copy / delete, mkdir /
//                newfile, debounced recursive search, zip download, row drop.
//
// Upload queue state lives in module scope so in-flight uploads keep running
// across route changes and language-switch re-mounts; the DOM is rebuilt from
// that state in mount().

import { I18n } from '../i18n.js';
import { api, ApiError } from '../api.js';
import {
  h,
  icon,
  toast,
  modal,
  fmtBytes,
  fmtPercent,
  fmtSpeed,
  fmtTime,
  debounce,
  banner,
  emptyState,
  spinner,
} from '../ui.js';

const CHUNK_SIZE = 8 * 1024 * 1024; // 8 MB per chunk (backend max 32 MB)
const MAX_WORKERS = 2;
const SVG_NS = 'http://www.w3.org/2000/svg';
const ICON_PAUSE = '<path d="M9 5v14M15 5v14"/>';
const ICON_RENAME = '<path d="M4 7h11M12 4l3 3-3 3M20 17H9M12 14l-3 3 3 3"/>';

// ---------------------------------------------------------------------------
// Module-level state (survives unmount / language switch)
// ---------------------------------------------------------------------------

let queue = [];
let taskSeq = 0;
let activeWorkers = 0;
let renderTimer = null;
/** Mounted DOM refs for the current mount, or null when unmounted. */
let ui = null;
const openModals = new Set();

const remote = {
  path: null,
  parent: null,
  entries: [],
  roots: [],
  showHidden: true,
  loaded: false,
  loading: false,
  listError: null,
  query: '',
  results: [],
  searchQuery: '',
  searching: false,
  searchError: null,
  seq: 0,
  searchSeq: 0,
};

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function miniIcon(inner, size = 16) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.classList.add('icon');
  svg.innerHTML = inner;
  return svg;
}

function nowMs() {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now();
}

function errMessage(err) {
  if (err && typeof err.message === 'string' && err.message) return err.message;
  return I18n.t('err.unknown');
}

function showError(err) {
  toast(errMessage(err), 'error');
}

function ensurePageCss() {
  try {
    if (
      document.querySelector('link[data-ayane-page="files"]') ||
      document.querySelector('link[href*="pages-files.css"]')
    ) {
      return;
    }
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = '/static/css/pages-files.css';
    link.dataset.ayanePage = 'files';
    document.head.appendChild(link);
  } catch (err) {
    /* stylesheet injection unavailable — page still works with panel.css */
  }
}

// ---- remote path helpers ---------------------------------------------------

function normalizeRelPath(raw) {
  return String(raw === null || raw === undefined ? '' : raw)
    .replace(/\\/g, '/')
    .replace(/^\.\/+/, '')
    .replace(/^\/+/, '')
    .replace(/\/+$/, '');
}

function normPath(p) {
  let s = String(p === null || p === undefined ? '' : p);
  if (s.length > 1) s = s.replace(/[\\/]+$/, '');
  return s;
}

function isWinPath(p) {
  const s = String(p || '');
  return /^[A-Za-z]:/.test(s) || s.includes('\\') || s.startsWith('\\\\');
}

function sameRemotePath(a, b) {
  const na = normPath(a);
  const nb = normPath(b);
  if (!na || !nb) return false;
  if (isWinPath(na) || isWinPath(nb)) return na.toLowerCase() === nb.toLowerCase();
  return na === nb;
}

function pathInRoot(path, root) {
  if (!path || !root) return false;
  const win = isWinPath(root);
  let p = normPath(path);
  const r = normPath(root);
  if (win) {
    p = p.toLowerCase();
  }
  const rr = win ? r.toLowerCase() : r;
  if (p === rr) return true;
  if (rr === '/') return p.startsWith('/');
  return p.startsWith(rr + (win ? '\\' : '/'));
}

function splitPath(p) {
  const raw = String(p || '');
  if (!raw) return { root: '', rootLabel: '', segments: [] };
  let root = '';
  let rest = '';
  let m = /^(\\\\[^\\/]+[\\/][^\\/]+)([\\/].*)?$/.exec(raw);
  if (m) {
    root = m[1].replace(/\//g, '\\') + '\\';
    rest = (m[2] || '').replace(/^[\\/]+/, '');
  } else {
    m = /^([A-Za-z]:)([\\/].*)?$/.exec(raw);
    if (m) {
      root = m[1] + '\\';
      rest = (m[2] || '').replace(/^[\\/]+/, '');
    } else if (raw.startsWith('/')) {
      root = '/';
      rest = raw.replace(/^\/+/, '');
    } else {
      root = '';
      rest = raw;
    }
  }
  const sep = root === '/' ? '/' : root ? '\\' : '/';
  const parts = rest.split(/[\\/]+/).filter(Boolean);
  const segments = [];
  let acc = root;
  for (const part of parts) {
    if (!acc) acc = part;
    else if (acc.endsWith('/') || acc.endsWith('\\')) acc += part;
    else acc += sep + part;
    segments.push({ label: part, path: acc });
  }
  let rootLabel = '';
  if (root === '/') rootLabel = '/';
  else if (root) rootLabel = root.replace(/[\\/]+$/, '');
  return { root, rootLabel, segments };
}

function rootOf(p) {
  return splitPath(p).root;
}

function dirnameOf(p) {
  const s = String(p || '');
  const idx = Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/'));
  if (idx < 0) return '';
  if (idx === 0) return s[0];
  if (idx === 2 && /^[A-Za-z]:/.test(s)) return s.slice(0, 3);
  return s.slice(0, idx);
}

function joinRemote(base, rel) {
  let out = String(base || '');
  const parts = String(rel || '')
    .split(/[\\/]+/)
    .filter((part) => part && part !== '.');
  if (!parts.length) return out;
  const sep = isWinPath(out) ? '\\' : '/';
  for (const part of parts) {
    if (out && !out.endsWith('/') && !out.endsWith('\\')) out += sep;
    out += part;
  }
  return out;
}

function resolveRenameDst(src, value) {
  const input = String(value || '').trim();
  if (!input) return src;
  if (/^[A-Za-z]:/.test(input)) {
    // Drive-absolute ("C:\\dir\\name") is accepted; drive-relative
    // ("C:name") is ambiguous and rejected (returns null).
    return /^[A-Za-z]:[\\/]/.test(input) ? input : null;
  }
  if (input.startsWith('\\\\') || input.startsWith('/')) return input;
  const dir = dirnameOf(src);
  return dir ? joinRemote(dir, input) : input;
}

function modeToOctal(mode) {
  const s = String(mode || '');
  if (s.length < 10) return '';
  const bits = s.slice(-9);
  let out = '';
  for (let i = 0; i < 9; i += 3) {
    let n = 0;
    if (bits[i] === 'r' || bits[i] === 's' || bits[i] === 'S') n += 4;
    if (bits[i + 1] === 'w') n += 2;
    if (bits[i + 2] === 'x' || bits[i + 2] === 's' || bits[i + 2] === 't') n += 1;
    out += String(n);
  }
  return out;
}

// ---------------------------------------------------------------------------
// Modals / dialogs (tracked so unmount can close them)
// ---------------------------------------------------------------------------

function trackedModal(opts) {
  const options = { ...(opts || {}) };
  const userOnClose = typeof options.onClose === 'function' ? options.onClose : null;
  delete options.onClose;
  let handle = null;
  handle = modal({
    ...options,
    onClose: () => {
      if (handle) openModals.delete(handle);
      if (userOnClose) userOnClose();
    },
  });
  openModals.add(handle);
  return handle;
}

function focusNoScroll(el) {
  if (!el || typeof el.focus !== 'function') return;
  try {
    el.focus({ preventScroll: true });
  } catch (err) {
    try {
      el.focus();
    } catch (err2) {
      /* ignore */
    }
  }
}

/** Danger-aware confirmation modal → Promise<boolean>. Closed on unmount → false. */
function confirmAction({ title, message, confirmText, danger = false }) {
  return new Promise((resolve) => {
    let answered = false;
    const finish = (val) => {
      if (answered) return;
      answered = true;
      resolve(Boolean(val));
    };
    const m = trackedModal({
      title,
      content: h('p', { class: 'confirm-message files-confirm-msg' }, message),
      actions: [
        {
          label: I18n.t('common.cancel'),
          onclick: (ev, apiRef) => {
            finish(false);
            apiRef.close();
          },
        },
        {
          label: confirmText || I18n.t('common.confirm'),
          class: danger ? 'btn btn-danger' : 'btn btn-primary',
          onclick: (ev, apiRef) => {
            finish(true);
            apiRef.close();
          },
        },
      ],
      onClose: () => finish(false),
    });
    const btns = m.modal.querySelectorAll('.modal-foot .btn');
    const target = danger ? btns[0] : btns[1];
    focusNoScroll(target);
    m.modal.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.isComposing) {
        const t = ev.target;
        if (t && t.tagName === 'BUTTON') return; // native click handles it
        ev.preventDefault();
        finish(true);
        m.close();
      }
    });
  });
}

/**
 * Single-field prompt modal → Promise<string|null> (trimmed value, or null).
 * `validate(value)` may return an error string to show inline.
 */
function promptDialog({
  title,
  label,
  value = '',
  placeholder = '',
  hint = '',
  confirmText,
  validate = null,
  select = false,
}) {
  return new Promise((resolve) => {
    let answered = false;
    let modalRef = null;
    const finish = (val) => {
      if (answered) return;
      answered = true;
      resolve(val);
    };
    const input = h('input', {
      class: 'input files-prompt-input',
      type: 'text',
      value,
      placeholder,
      autocomplete: 'off',
      autocapitalize: 'off',
      spellcheck: 'false',
    });
    input.value = value;
    const errEl = h('div', { class: 'files-form-err', role: 'alert', hidden: true });
    const showErr = (msg) => {
      errEl.replaceChildren(icon('warning', 14), h('span', {}, msg));
      errEl.hidden = false;
    };
    const clearErr = () => {
      errEl.replaceChildren();
      errEl.hidden = true;
    };
    input.addEventListener('input', () => {
      if (!errEl.hidden) clearErr();
    });
    const content = h(
      'div',
      { class: 'files-prompt' },
      hint ? h('p', { class: 'files-prompt-hint muted' }, hint) : null,
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, label),
        input,
        errEl
      )
    );
    function submit() {
      const raw = input.value.trim();
      if (!raw) {
        showErr(I18n.t('files.prompt.required'));
        focusNoScroll(input);
        return;
      }
      if (typeof validate === 'function') {
        const problem = validate(raw);
        if (problem) {
          showErr(problem);
          focusNoScroll(input);
          return;
        }
      }
      finish(raw);
      if (modalRef) modalRef.close();
    }
    modalRef = trackedModal({
      title,
      content,
      actions: [
        {
          label: I18n.t('common.cancel'),
          onclick: (ev, apiRef) => {
            finish(null);
            apiRef.close();
          },
        },
        {
          label: confirmText || I18n.t('common.ok'),
          class: 'btn btn-primary',
          onclick: () => submit(),
        },
      ],
      onClose: () => finish(null),
    });
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.isComposing) {
        ev.preventDefault();
        submit();
      }
    });
    if (select) {
      focusNoScroll(input);
      try {
        input.select();
      } catch (err) {
        /* ignore */
      }
    }
  });
}

// ---------------------------------------------------------------------------
// Clipboard & downloads
// ---------------------------------------------------------------------------

function fallbackCopy(text) {
  try {
    const ta = h('textarea', {
      value: text,
      style: { position: 'fixed', top: '-1000px', left: '-1000px', opacity: '0' },
      readonly: true,
    });
    ta.value = text;
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch (err) {
    return false;
  }
}

async function copyPath(path) {
  const text = String(path || '');
  if (!text) return;
  try {
    if (
      typeof navigator !== 'undefined' &&
      navigator.clipboard &&
      typeof navigator.clipboard.writeText === 'function'
    ) {
      await navigator.clipboard.writeText(text);
      toast(I18n.t('common.copied'), 'success');
      return;
    }
    throw new Error('clipboard unavailable');
  } catch (err) {
    if (fallbackCopy(text)) toast(I18n.t('common.copied'), 'success');
    else toast(I18n.t('files.copyFailed'), 'error');
  }
}

function getDownloadFrame() {
  let frame = document.getElementById('ayane-files-dl-frame');
  if (frame) return frame;
  frame = document.createElement('iframe');
  frame.id = 'ayane-files-dl-frame';
  frame.title = 'download';
  frame.setAttribute('aria-hidden', 'true');
  frame.style.display = 'none';
  document.body.appendChild(frame);
  return frame;
}

function triggerDownload(url) {
  try {
    const frame = getDownloadFrame();
    const sep = url.includes('?') ? '&' : '?';
    frame.src = `${url}${sep}_=${Date.now()}`;
  } catch (err) {
    showError(err);
  }
}

function downloadEntry(entry) {
  if (!entry || !entry.path) return;
  triggerDownload(`/api/files/download?path=${encodeURIComponent(entry.path)}`);
}

function downloadDir(entry) {
  if (!entry || !entry.path) return;
  triggerDownload(`/api/files/download-dir?path=${encodeURIComponent(entry.path)}`);
}

// ---------------------------------------------------------------------------
// Upload queue — state helpers
// ---------------------------------------------------------------------------

function addUploadFile(file, relPath, targetRoot) {
  const rel = normalizeRelPath(relPath || (file && file.name) || '');
  const parts = rel.split('/').filter(Boolean);
  if (!parts.length) return null;
  const baseName = parts[parts.length - 1];
  const relDir = parts.slice(0, -1).join('/');
  const rawSize = Number(file && file.size);
  const root = String(targetRoot || '');
  const task = {
    key: `q${++taskSeq}`,
    file,
    name: parts.join('/'),
    baseName,
    size: Number.isFinite(rawSize) && rawSize >= 0 ? rawSize : 0,
    relDir,
    targetRoot: root,
    targetDir: relDir ? joinRemote(root, relDir) : root,
    status: 'pending',
    uploaded: 0,
    speed: 0,
    error: '',
    id: null,
    inited: false,
    dirReady: false,
    overwrite: false,
    cancelRequested: false,
    active: false,
    restarts: 0,
    finalizeTries: 0,
    runStart: 0,
    runBytes: 0,
  };
  queue.push(task);
  return task;
}

function removeTask(task) {
  queue = queue.filter((t) => t !== task);
  scheduleRender();
}

function scheduleRender() {
  if (!ui || renderTimer) return;
  renderTimer = setTimeout(() => {
    renderTimer = null;
    if (!ui) return;
    renderQueue();
  }, 30);
}

function statusKind(st) {
  switch (st) {
    case 'uploading':
      return 'info';
    case 'paused':
      return 'warn';
    case 'done':
      return 'ok';
    case 'error':
      return 'err';
    default:
      return 'muted';
  }
}

function displayPercent(task) {
  if (task.status === 'done') return 100;
  if (!task.size) return 0;
  const pct = (task.uploaded / task.size) * 100;
  if (!Number.isFinite(pct)) return 0;
  return Math.max(0, Math.min(100, pct));
}

function formatPercent(pct) {
  return fmtPercent(pct, pct >= 100 || pct === 0 ? 0 : 1);
}

// ---------------------------------------------------------------------------
// Upload queue — scheduler & worker
// ---------------------------------------------------------------------------

function pumpQueue() {
  let started = false;
  while (activeWorkers < MAX_WORKERS) {
    const next = queue.find((t) => t.status === 'pending' && !t.active);
    if (!next) break;
    next.active = true;
    next.status = 'uploading';
    next.speed = 0;
    activeWorkers += 1;
    started = true;
    runTask(next)
      .catch((err) => {
        next.status = 'error';
        next.speed = 0;
        next.error = errMessage(err);
      })
      .finally(() => {
        next.active = false;
        activeWorkers -= 1;
        scheduleRender();
        pumpQueue();
      });
  }
  if (started) scheduleRender();
}

function updateSpeed(task) {
  const elapsed = (nowMs() - task.runStart) / 1000;
  if (elapsed > 0.02 && task.runBytes > 0) {
    task.speed = task.runBytes / elapsed;
  }
}

async function askOverwrite(task) {
  return confirmAction({
    title: I18n.t('files.upload.overwriteTitle'),
    message: I18n.t('files.upload.overwriteMsg', { name: task.baseName }),
    confirmText: I18n.t('files.upload.overwriteConfirm'),
    danger: true,
  });
}

async function initUpload(task) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const res = await api.post('/api/files/upload/init', {
        dir: task.targetDir,
        name: task.baseName,
        size: task.size,
        overwrite: Boolean(task.overwrite),
      });
      const id = res && res.id ? String(res.id) : '';
      if (!id) throw new Error(I18n.t('err.unknown'));
      const rawOffset = res && res.offset !== undefined ? Number(res.offset) : 0;
      task.id = id;
      task.uploaded =
        Number.isFinite(rawOffset) && rawOffset >= 0 && rawOffset <= task.size
          ? rawOffset
          : 0;
      task.inited = true;
      task.finalizeTries = 0;
      return;
    } catch (err) {
      if (err instanceof ApiError && err.code === 'err.exists' && !task.overwrite) {
        const ok = await askOverwrite(task);
        if (ok) {
          task.overwrite = true;
          continue;
        }
        const declined = new Error(I18n.t('files.upload.overwriteDeclined'));
        declined.declined = true;
        throw declined;
      }
      throw err;
    }
  }
  throw new Error(I18n.t('err.exists'));
}

async function finishCancel(task) {
  const id = task.id;
  task.id = null;
  task.status = 'cancelled';
  task.speed = 0;
  removeTask(task);
  if (id) {
    try {
      await api.post('/api/files/upload/cancel', { id });
    } catch (err) {
      /* best-effort cleanup */
    }
  }
}

function refreshListingForTask(task) {
  if (!ui || remote.loading) return;
  const cur = remote.path;
  if (
    cur &&
    !remote.query &&
    (sameRemotePath(cur, task.targetRoot) || sameRemotePath(cur, task.targetDir))
  ) {
    loadListing(cur, { silent: true });
  }
}

function onUploadComplete(task) {
  if (!ui) return;
  toast(I18n.t('files.upload.done', { name: task.name }), 'success');
  refreshListingForTask(task);
}

async function runTask(task) {
  task.error = '';
  task.speed = 0;
  task.runStart = nowMs();
  task.runBytes = 0;
  task.restarts = 0;
  try {
    for (;;) {
      if (task.cancelRequested) {
        await finishCancel(task);
        return;
      }
      if (task.status !== 'uploading') return;

      if (!task.inited) {
        if (task.relDir && !task.dirReady) {
          await api.post('/api/files/mkdir', { path: task.targetDir });
          task.dirReady = true;
        }
        await initUpload(task);
        task.runStart = nowMs();
        task.runBytes = 0;
        task.speed = 0;
        scheduleRender();
        if (task.cancelRequested) {
          await finishCancel(task);
          return;
        }
        if (task.status !== 'uploading') return;
      }

      const offset = task.uploaded;
      const end = Math.min(offset + CHUNK_SIZE, task.size);
      let buffer;
      try {
        buffer = await task.file.slice(offset, end).arrayBuffer();
      } catch (err) {
        throw new Error(I18n.t('files.err.readFile'));
      }
      if (task.cancelRequested) {
        await finishCancel(task);
        return;
      }
      if (task.status !== 'uploading') return;

      let res;
      try {
        res = await api.uploadChunk(task.id, offset, buffer);
      } catch (err) {
        if (
          err instanceof ApiError &&
          err.code === 'err.offset_conflict' &&
          err.data &&
          Number.isFinite(Number(err.data.offset))
        ) {
          const serverOffset = Number(err.data.offset);
          if (serverOffset < 0 || serverOffset > task.size) throw err;
          task.uploaded = serverOffset;
          task.runStart = nowMs();
          task.runBytes = 0;
          scheduleRender();
          continue;
        }
        if (
          err instanceof ApiError &&
          err.code === 'err.not_found' &&
          task.restarts < 1
        ) {
          // Upload part expired / server restarted: re-init once and resume.
          task.restarts += 1;
          task.inited = false;
          task.id = null;
          task.uploaded = 0;
          continue;
        }
        throw err;
      }

      const newOffset = res && res.offset !== undefined ? Number(res.offset) : NaN;
      const done = Boolean(res && res.done);
      if (Number.isFinite(newOffset) && newOffset >= task.uploaded) {
        task.runBytes += newOffset - task.uploaded;
        task.uploaded = newOffset;
      }
      if (done) task.uploaded = task.size;
      updateSpeed(task);
      scheduleRender();
      if (task.cancelRequested) {
        // Cancel wins even if the final chunk already finalized the file on
        // the server; refresh the listing in that case so it is not stale.
        await finishCancel(task);
        if (done) refreshListingForTask(task);
        return;
      }
      if (done) break;
      if (task.status !== 'uploading') return;

      if (task.uploaded >= task.size) {
        // All declared bytes are on the server but no `done` yet: send one
        // empty chunk to finalize; bail out if the server keeps refusing.
        task.finalizeTries += 1;
        if (task.finalizeTries > 2) throw new Error(I18n.t('err.unknown'));
      } else {
        task.finalizeTries = 0;
      }
    }
    task.status = 'done';
    task.speed = 0;
    task.uploaded = task.size;
    task.inited = false;
    task.cancelRequested = false;
    task.finalizeTries = 0;
    scheduleRender();
    onUploadComplete(task);
  } catch (err) {
    if (task.cancelRequested) {
      await finishCancel(task);
      return;
    }
    task.status = 'error';
    task.speed = 0;
    task.error = errMessage(err);
    task.inited = false;
    task.finalizeTries = 0;
    scheduleRender();
    if (ui && !(err && err.declined)) {
      toast(I18n.t('files.upload.failed', { name: task.name }), 'error');
    }
  }
}

// ---- queue actions ---------------------------------------------------------

function startAllPending() {
  let any = false;
  for (const task of queue) {
    if (task.status === 'pending') {
      task.error = '';
      task.inited = false;
      task.cancelRequested = false;
      any = true;
    }
  }
  if (any) pumpQueue();
  scheduleRender();
}

function clearDone() {
  const before = queue.length;
  queue = queue.filter((t) => t.status !== 'done' && t.status !== 'cancelled');
  if (queue.length !== before) scheduleRender();
}

function pauseTask(task) {
  if (task.status !== 'uploading') return;
  task.status = 'paused';
  task.speed = 0;
  scheduleRender();
}

function resumeTask(task) {
  if (task.status !== 'paused') return;
  task.error = '';
  task.inited = false;
  task.cancelRequested = false;
  if (task.active) {
    // Worker is still finishing the current chunk — continue in place.
    task.status = 'uploading';
  } else {
    task.status = 'pending';
    pumpQueue();
  }
  scheduleRender();
}

function retryTask(task) {
  if (task.status !== 'error') return;
  task.error = '';
  task.cancelRequested = false;
  task.inited = false;
  task.dirReady = false;
  task.restarts = 0;
  task.finalizeTries = 0;
  task.status = 'pending';
  pumpQueue();
  scheduleRender();
}

function cancelTask(task) {
  task.cancelRequested = true;
  task.speed = 0;
  if (task.status === 'uploading') {
    task.status = 'cancelled';
    scheduleRender();
    return;
  }
  const id = task.id;
  task.id = null;
  task.status = 'cancelled';
  removeTask(task);
  if (id) {
    api.post('/api/files/upload/cancel', { id }).catch(() => {});
  }
}

function removeTaskAction(task) {
  if (task.status === 'uploading') return;
  const id = task.id;
  task.id = null;
  task.cancelRequested = true;
  task.status = 'cancelled';
  removeTask(task);
  if (id) {
    api.post('/api/files/upload/cancel', { id }).catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// Upload queue — rendering
// ---------------------------------------------------------------------------

function queueActionBtn(iconNode, labelKey, handler) {
  return h(
    'button',
    {
      type: 'button',
      class: 'btn btn-sm btn-ghost files-q-btn',
      onclick: () => handler(),
    },
    iconNode,
    h('span', {}, I18n.t(labelKey))
  );
}

function buildQueueActions(task) {
  const out = [];
  switch (task.status) {
    case 'uploading':
      out.push(queueActionBtn(miniIcon(ICON_PAUSE, 14), 'files.action.pause', () => pauseTask(task)));
      out.push(queueActionBtn(icon('x', 14), 'files.action.cancel', () => cancelTask(task)));
      break;
    case 'paused':
      out.push(queueActionBtn(icon('play', 14), 'files.action.resume', () => resumeTask(task)));
      out.push(queueActionBtn(icon('x', 14), 'files.action.cancel', () => cancelTask(task)));
      break;
    case 'error':
      out.push(queueActionBtn(icon('refresh', 14), 'files.action.retry', () => retryTask(task)));
      if (task.id) {
        out.push(queueActionBtn(icon('x', 14), 'files.action.cancel', () => cancelTask(task)));
      } else {
        out.push(queueActionBtn(icon('trash', 14), 'files.action.remove', () => removeTaskAction(task)));
      }
      break;
    case 'pending':
    case 'done':
    case 'cancelled':
    default:
      out.push(queueActionBtn(icon('trash', 14), 'files.action.remove', () => removeTaskAction(task)));
      break;
  }
  return out;
}

function createQueueItem(task) {
  const name = h('span', { class: 'files-q-name' });
  const badgeEl = h('span', { class: 'badge' });
  const bytes = h('span', { class: 'mono files-q-bytes' });
  const speed = h('span', { class: 'mono files-q-speed' });
  const pct = h('span', { class: 'mono files-q-pct' });
  const bar = h('div', { class: 'progress-bar' });
  const progress = h(
    'div',
    {
      class: 'progress files-q-progress',
      role: 'progressbar',
      'aria-valuemin': '0',
      'aria-valuemax': '100',
    },
    bar
  );
  const errorText = h('span', {});
  const error = h(
    'div',
    { class: 'files-q-error', role: 'alert', hidden: true },
    icon('warning', 14),
    errorText
  );
  const actions = h('div', { class: 'files-q-actions' });
  const el = h(
    'div',
    { class: 'files-q-item', dataset: { key: task.key }, role: 'listitem' },
    h('div', { class: 'files-q-top' }, name, badgeEl),
    h('div', { class: 'files-q-meta' }, bytes, speed, pct),
    progress,
    error,
    actions
  );
  return {
    key: task.key,
    el,
    name,
    badgeEl,
    bytes,
    speed,
    pct,
    bar,
    progress,
    error,
    errorText,
    actions,
    actionKey: '',
  };
}

function updateQueueItem(refs, task) {
  const st = task.status;
  const pct = displayPercent(task);
  const statusLabel = I18n.t(`files.status.${st}`);
  const targetPath = task.targetDir ? joinRemote(task.targetDir, task.baseName) : task.name;
  if (refs.el.dataset.status !== st) refs.el.dataset.status = st;
  if (refs.name.textContent !== task.name) refs.name.textContent = task.name;
  if (refs.name.title !== targetPath) refs.name.title = targetPath;
  const badgeClass = `badge badge-${statusKind(st)}`;
  if (refs.badgeEl.className !== badgeClass) refs.badgeEl.className = badgeClass;
  if (refs.badgeEl.textContent !== statusLabel) refs.badgeEl.textContent = statusLabel;
  const bytesText = `${fmtBytes(task.uploaded)} / ${fmtBytes(task.size)}`;
  if (refs.bytes.textContent !== bytesText) refs.bytes.textContent = bytesText;
  if (st === 'uploading') {
    const speedText = task.speed > 0 ? fmtSpeed(task.speed) : '—';
    if (refs.speed.textContent !== speedText) refs.speed.textContent = speedText;
    if (!refs.speed.parentNode) refs.bytes.after(refs.speed);
  } else if (refs.speed.parentNode) {
    refs.speed.remove();
  }
  const pctText = formatPercent(pct);
  if (refs.pct.textContent !== pctText) refs.pct.textContent = pctText;
  const width = `${pct}%`;
  if (refs.bar.style.width !== width) refs.bar.style.width = width;
  const rounded = String(Math.round(pct));
  if (refs.progress.getAttribute('aria-valuenow') !== rounded) {
    refs.progress.setAttribute('aria-valuenow', rounded);
  }
  if (refs.progress.getAttribute('aria-label') !== statusLabel) {
    refs.progress.setAttribute('aria-label', statusLabel);
  }
  const hasError = st === 'error' && Boolean(task.error);
  if (hasError) {
    if (refs.errorText.textContent !== task.error) refs.errorText.textContent = task.error;
    if (refs.error.hidden) refs.error.hidden = false;
  } else if (!refs.error.hidden) {
    refs.error.hidden = true;
    refs.errorText.textContent = '';
  }
  // Action buttons only change with status (or when a server upload id
  // appears/disappears on an errored task); keep the same nodes otherwise so
  // a focused or half-pressed button survives progress ticks.
  const actionKey = `${st}|${task.id ? '1' : '0'}`;
  if (refs.actionKey !== actionKey) {
    refs.actionKey = actionKey;
    refs.actions.replaceChildren(...buildQueueActions(task));
  }
}

function renderQueue() {
  if (!ui) return;
  const counts = { pending: 0, uploading: 0, paused: 0, done: 0, error: 0 };
  let totalBytes = 0;
  let uploadedBytes = 0;
  for (const task of queue) {
    if (Object.prototype.hasOwnProperty.call(counts, task.status)) counts[task.status] += 1;
    if (task.status !== 'cancelled') {
      totalBytes += task.size;
      uploadedBytes += task.status === 'done' ? task.size : Math.min(task.uploaded, task.size);
    }
  }
  const subText = I18n.t('files.queue.count', { n: queue.length });
  if (ui.queueSub.textContent !== subText) ui.queueSub.textContent = subText;
  ui.startAllBtn.disabled = counts.pending === 0;
  ui.clearDoneBtn.disabled = counts.done === 0;

  const list = ui.queueList;
  const nodes = ui.qNodes;
  if (queue.length === 0) {
    for (const refs of nodes.values()) refs.el.remove();
    nodes.clear();
    if (!list.querySelector('.empty')) list.replaceChildren(emptyState(I18n.t('files.queue.empty')));
    ui.queueSummary.replaceChildren();
    ui.queueSummary.hidden = true;
    return;
  }
  // Drop the empty-state placeholder (if any) before reconciling keyed rows.
  for (const child of Array.from(list.children)) {
    if (!child.dataset || !child.dataset.key) child.remove();
  }
  // Keyed in-place reconcile: existing item nodes are patched and reused, so
  // progress ticks never swap buttons under the pointer, drop focus, reset the
  // queue scroll position, or re-announce the whole list.
  const seen = new Set();
  let cursor = list.firstChild;
  for (const task of queue) {
    let refs = nodes.get(task.key);
    if (!refs) {
      refs = createQueueItem(task);
      nodes.set(task.key, refs);
    }
    updateQueueItem(refs, task);
    seen.add(task.key);
    if (cursor === refs.el) {
      cursor = cursor.nextSibling;
    } else {
      list.insertBefore(refs.el, cursor);
    }
  }
  for (const [key, refs] of Array.from(nodes)) {
    if (!seen.has(key)) {
      refs.el.remove();
      nodes.delete(key);
    }
  }

  ui.queueSummary.hidden = false;
  const overall = totalBytes > 0 ? (uploadedBytes / totalBytes) * 100 : 0;
  const safeOverall = Math.max(0, Math.min(100, overall));
  ui.queueSummary.replaceChildren(
    h(
      'div',
      { class: 'files-summary-row' },
      h(
        'span',
        {},
        I18n.t('files.queue.summaryCounts', {
          pending: counts.pending,
          uploading: counts.uploading,
          paused: counts.paused,
          done: counts.done,
          error: counts.error,
        })
      )
    ),
    h(
      'div',
      {
        class: 'progress files-summary-progress',
        role: 'progressbar',
        'aria-label': I18n.t('files.queue.overall'),
        'aria-valuemin': '0',
        'aria-valuemax': '100',
        'aria-valuenow': String(Math.round(safeOverall)),
      },
      h('div', { class: 'progress-bar', style: { width: `${safeOverall}%` } })
    ),
    h(
      'div',
      { class: 'files-summary-row' },
      h(
        'span',
        {},
        I18n.t('files.queue.bytes', {
          uploaded: fmtBytes(uploadedBytes),
          total: fmtBytes(totalBytes),
        })
      ),
      h('span', { class: 'mono files-summary-pct' }, fmtPercent(safeOverall, 1))
    )
  );
}

// ---------------------------------------------------------------------------
// Drag & drop (OS files / folders)
// ---------------------------------------------------------------------------

function hasFiles(ev) {
  const dt = ev && ev.dataTransfer;
  if (!dt) return false;
  try {
    const types = dt.types ? Array.from(dt.types) : [];
    return types.includes('Files');
  } catch (err) {
    return false;
  }
}

/** Must be called synchronously inside the drop event (DataTransfer expires). */
function captureDropEntries(dt) {
  const roots = [];
  let items = [];
  try {
    items = dt && dt.items ? Array.from(dt.items) : [];
  } catch (err) {
    items = [];
  }
  for (const item of items) {
    if (!item || item.kind !== 'file') continue;
    if (typeof item.webkitGetAsEntry === 'function') {
      let entry = null;
      try {
        entry = item.webkitGetAsEntry();
      } catch (err) {
        entry = null;
      }
      if (entry) roots.push(entry);
    }
  }
  let files = [];
  try {
    files = dt && dt.files ? Array.from(dt.files) : [];
  } catch (err) {
    files = [];
  }
  return { roots, files };
}

function readAllEntries(reader) {
  return new Promise((resolve) => {
    const out = [];
    const step = () => {
      try {
        reader.readEntries(
          (batch) => {
            if (!batch || !batch.length) {
              resolve(out);
              return;
            }
            out.push(...batch);
            step();
          },
          () => resolve(out)
        );
      } catch (err) {
        resolve(out);
      }
    };
    step();
  });
}

async function walkEntry(entry, prefix, out) {
  if (!entry) return;
  if (entry.isFile) {
    try {
      const file = await new Promise((res, rej) => entry.file(res, rej));
      const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
      out.push({ file, relPath: rel });
    } catch (err) {
      /* unreadable file — skip */
    }
    return;
  }
  if (entry.isDirectory) {
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    let children = [];
    try {
      children = await readAllEntries(entry.createReader());
    } catch (err) {
      children = [];
    }
    for (const child of children) {
      await walkEntry(child, nextPrefix, out);
    }
  }
}

async function resolveDropped(captured) {
  const out = [];
  if (captured && captured.roots && captured.roots.length) {
    for (const entry of captured.roots) {
      try {
        await walkEntry(entry, '', out);
      } catch (err) {
        /* skip unreadable entry */
      }
    }
  }
  if (!out.length && captured && captured.files && captured.files.length) {
    for (const file of captured.files) {
      if (file && file.name) out.push({ file, relPath: file.name });
    }
  }
  return out;
}

async function handleDropped(captured, targetDir) {
  if (!targetDir) {
    toast(I18n.t('files.upload.noTarget'), 'warning');
    return;
  }
  const items = await resolveDropped(captured);
  if (!items.length) {
    toast(I18n.t('files.drop.empty'), 'warning');
    return;
  }
  let added = 0;
  for (const item of items) {
    if (!item || !item.file) continue;
    const rel = normalizeRelPath(item.relPath || item.file.name);
    if (!rel) continue;
    if (addUploadFile(item.file, rel, targetDir)) added += 1;
  }
  if (added > 0) {
    toast(I18n.t('files.drop.added', { n: added }), 'info');
    scheduleRender();
  } else {
    toast(I18n.t('files.drop.empty'), 'warning');
  }
}

function enqueuePicked(files) {
  const target = remote.path;
  if (!target) {
    toast(I18n.t('files.upload.noTarget'), 'warning');
    return;
  }
  let added = 0;
  for (const file of files) {
    if (!file) continue;
    const rel = normalizeRelPath(file.webkitRelativePath || file.name);
    if (!rel) continue;
    if (addUploadFile(file, rel, target)) added += 1;
  }
  if (added > 0) {
    toast(I18n.t('files.drop.added', { n: added }), 'info');
    scheduleRender();
  }
}

// ---------------------------------------------------------------------------
// Remote browser — data loading
// ---------------------------------------------------------------------------

async function loadRoots() {
  try {
    const data = await api.get('/api/files/roots');
    if (!ui) return;
    remote.roots = Array.isArray(data && data.roots)
      ? data.roots.filter((r) => typeof r === 'string' && r)
      : [];
    renderNav();
  } catch (err) {
    /* keep whatever roots we had; the current root is still selectable */
  }
}

async function loadListing(path, opts = {}) {
  const { silent = false, fallbackHome = false } = opts;
  if (silent) {
    // A silent refresh (upload completed / mutation) must never race a
    // navigation: skip while a directory load is in flight, or when the
    // directory currently shown is no longer the one being refreshed.
    if (remote.loading) return;
    if (path && remote.path && !sameRemotePath(remote.path, path)) return;
  }
  const seq = ++remote.seq;
  if (!silent) {
    remote.loading = true;
    remote.listError = null;
    remote.loaded = false;
    renderNav();
    renderRemoteBody();
  }
  try {
    const params = new URLSearchParams();
    if (path) params.set('path', path);
    params.set('show_hidden', remote.showHidden ? '1' : '0');
    const data = await api.get(`/api/files/list?${params.toString()}`);
    if (seq !== remote.seq || !ui) return;
    remote.loading = false;
    remote.loaded = true;
    remote.listError = null;
    if (data && typeof data.path === 'string') remote.path = data.path;
    remote.parent = data && data.parent !== undefined && data.parent !== null ? data.parent : null;
    remote.entries = Array.isArray(data && data.entries) ? data.entries : [];
    renderRemote();
  } catch (err) {
    if (seq !== remote.seq || !ui) return;
    remote.loading = false;
    if (silent) return;
    if (fallbackHome && path) {
      remote.path = null;
      remote.parent = null;
      loadListing(null, { fallbackHome: false });
      return;
    }
    remote.loaded = true;
    remote.listError = errMessage(err);
    renderRemote();
  }
}

function refreshAfterMutation() {
  if (!ui) return;
  if (remote.query) {
    runSearch();
  } else {
    loadListing(remote.path || null, { silent: true });
  }
}

function refreshRemote() {
  if (remote.query) runSearch();
  else loadListing(remote.path || null, { fallbackHome: true });
}

function navigateTo(path) {
  if (!ui) return;
  remote.query = '';
  remote.results = [];
  remote.searchQuery = '';
  remote.searchError = null;
  remote.searching = false;
  remote.searchSeq += 1;
  if (ui.searchDebounce) ui.searchDebounce.cancel();
  if (ui.searchInput) ui.searchInput.value = '';
  if (ui.searchClear) ui.searchClear.hidden = true;
  loadListing(path || null, { fallbackHome: false });
}

async function runSearch() {
  const q = remote.query;
  if (!q) {
    renderRemoteBody();
    return;
  }
  const seq = ++remote.searchSeq;
  remote.searching = true;
  remote.searchError = null;
  renderRemoteBody();
  try {
    const path = remote.path || '';
    const data = await api.get(
      `/api/files/search?path=${encodeURIComponent(path)}&q=${encodeURIComponent(q)}&limit=100`
    );
    if (seq !== remote.searchSeq || !ui) return;
    remote.searching = false;
    remote.results = Array.isArray(data && data.results) ? data.results : [];
    remote.searchQuery = data && typeof data.query === 'string' ? data.query : q;
    renderRemoteBody();
  } catch (err) {
    if (seq !== remote.searchSeq || !ui) return;
    remote.searching = false;
    remote.searchError = errMessage(err);
    renderRemoteBody();
  }
}

function onSearchInput() {
  if (!ui) return;
  const value = ui.searchInput.value;
  const q = value.trim();
  remote.query = q;
  ui.searchClear.hidden = value.length === 0;
  if (!q) {
    if (ui.searchDebounce) ui.searchDebounce.cancel();
    remote.searchSeq += 1;
    remote.searching = false;
    remote.searchError = null;
    remote.results = [];
    renderRemoteBody();
    return;
  }
  if (ui.searchDebounce) ui.searchDebounce();
}

// ---------------------------------------------------------------------------
// Remote browser — rendering
// ---------------------------------------------------------------------------

function buildBreadcrumb(path) {
  const nodes = [];
  if (!path) return nodes;
  const { root, rootLabel, segments } = splitPath(path);
  if (root) {
    if (segments.length === 0) {
      nodes.push(
        h(
          'span',
          {
            class: 'files-crumb files-crumb-current mono',
            'aria-current': 'page',
            title: root,
          },
          rootLabel
        )
      );
    } else {
      nodes.push(
        h(
          'button',
          {
            type: 'button',
            class: 'files-crumb mono',
            title: root,
            onclick: () => navigateTo(root),
          },
          rootLabel
        )
      );
    }
  }
  segments.forEach((seg, idx) => {
    nodes.push(
      h('span', { class: 'files-crumb-sep', 'aria-hidden': 'true' }, icon('chevron-right', 13))
    );
    if (idx === segments.length - 1) {
      nodes.push(
        h(
          'span',
          {
            class: 'files-crumb files-crumb-current mono',
            'aria-current': 'page',
            title: seg.path,
          },
          seg.label
        )
      );
    } else {
      nodes.push(
        h(
          'button',
          {
            type: 'button',
            class: 'files-crumb mono',
            title: seg.path,
            onclick: () => navigateTo(seg.path),
          },
          seg.label
        )
      );
    }
  });
  return nodes;
}

function renderNav() {
  if (!ui) return;
  // roots selector
  const roots = remote.roots.slice();
  const curRoot = remote.path ? rootOf(remote.path) : '';
  if (curRoot && !roots.some((r) => sameRemotePath(r, curRoot))) roots.push(curRoot);
  const sel = ui.rootsSelect;
  if (ui.rootsKey !== roots.join('\n')) {
    ui.rootsKey = roots.join('\n');
    sel.replaceChildren(...roots.map((r) => h('option', { value: r }, r)));
  }
  const match = roots.find((r) => remote.path && pathInRoot(remote.path, r));
  sel.value = match || '';
  sel.disabled = roots.length === 0;

  // parent button
  const hasParent = remote.parent !== null && remote.parent !== undefined && remote.parent !== '';
  ui.parentBtn.disabled = !hasParent || (remote.loading && !remote.loaded);

  // breadcrumb
  ui.breadcrumb.replaceChildren(...buildBreadcrumb(remote.path));

  // drop target label
  if (ui.dropTarget) {
    ui.dropTarget.textContent = remote.path
      ? I18n.t('files.upload.dropTarget', { path: remote.path })
      : I18n.t('files.remote.loading');
  }
}

function errorBox(message, onRetry) {
  return h(
    'div',
    { class: 'error-box', role: 'alert' },
    icon('warning', 22),
    h('p', {}, message),
    h(
      'button',
      { type: 'button', class: 'btn btn-primary btn-sm', onclick: onRetry },
      icon('refresh', 15),
      I18n.t('common.retry')
    )
  );
}

function actionBtn(entry, action, labelKey, iconNode, opts = {}) {
  const label = I18n.t(labelKey);
  return h(
    'button',
    {
      type: 'button',
      class: `btn btn-icon btn-sm btn-ghost files-act${opts.danger ? ' files-act-danger' : ''}`,
      title: label,
      'aria-label': label,
      dataset: { action },
      onclick: (ev) => {
        ev.stopPropagation();
        switch (action) {
          case 'enter':
            navigateTo(entry.path);
            break;
          case 'zip':
            downloadDir(entry);
            break;
          case 'edit':
            openEditor(entry);
            break;
          case 'download':
            downloadEntry(entry);
            break;
          case 'rename':
            openRename(entry);
            break;
          case 'chmod':
            openChmod(entry);
            break;
          case 'copy':
            copyPath(entry.path);
            break;
          case 'delete':
            deleteEntry(entry);
            break;
          default:
            break;
        }
      },
    },
    iconNode
  );
}

function renderRow(entry, isResult) {
  const isDir = Boolean(entry.is_dir);
  const name = entry.name || '';
  const path = entry.path || '';
  const row = h('tr', {
    class: isDir ? 'files-row files-row-dir' : 'files-row',
    dataset: { path, kind: isDir ? 'dir' : 'file' },
    onclick: isDir
      ? (ev) => {
          const t = ev.target;
          if (t && t.closest && t.closest('button, a')) return;
          navigateTo(path);
        }
      : null,
  });
  const nameNode = isDir
    ? h(
        'button',
        {
          type: 'button',
          class: 'files-name-btn',
          title: path,
          onclick: (ev) => {
            ev.stopPropagation();
            navigateTo(path);
          },
        },
        name
      )
    : h('span', { class: 'files-name-text', title: path }, name);
  const main = h(
    'div',
    { class: 'files-name-main' },
    nameNode,
    isResult && entry.rel
      ? h('div', { class: 'files-name-rel muted mono', title: path }, entry.rel)
      : null
  );
  const nameCell = h(
    'div',
    { class: 'files-name' },
    h(
      'span',
      { class: `files-name-icon${isDir ? ' is-dir' : ''}` },
      icon(isDir ? 'folder' : 'file', 16)
    ),
    main
  );
  const actions = h(
    'div',
    { class: 'files-actions' },
    isDir
      ? [
          actionBtn(entry, 'enter', 'files.row.enter', icon('chevron-right', 16)),
          actionBtn(entry, 'zip', 'files.row.zip', icon('download', 16)),
          actionBtn(entry, 'rename', 'files.row.rename', miniIcon(ICON_RENAME, 16)),
          actionBtn(entry, 'copy', 'common.copyPath', icon('copy', 16)),
          actionBtn(entry, 'delete', 'files.row.delete', icon('trash', 16), { danger: true }),
        ]
      : [
          actionBtn(entry, 'edit', 'files.row.edit', icon('edit', 16)),
          actionBtn(entry, 'download', 'files.row.download', icon('download', 16)),
          actionBtn(entry, 'rename', 'files.row.rename', miniIcon(ICON_RENAME, 16)),
          actionBtn(entry, 'chmod', 'files.row.chmod', icon('lock', 16)),
          actionBtn(entry, 'copy', 'common.copyPath', icon('copy', 16)),
          actionBtn(entry, 'delete', 'files.row.delete', icon('trash', 16), { danger: true }),
        ]
  );
  row.appendChild(h('td', {}, nameCell));
  row.appendChild(h('td', { class: 'num files-col-size' }, isDir ? '—' : fmtBytes(entry.size)));
  row.appendChild(h('td', { class: 'files-col-mtime' }, fmtTime(entry.mtime)));
  row.appendChild(h('td', { class: 'actions' }, actions));
  return row;
}

function renderTable(entries, isResult) {
  return h(
    'div',
    { class: 'table-wrap files-table-wrap' },
    h(
      'table',
      { class: 'data files-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('common.name')),
          h('th', { class: 'num files-col-size' }, I18n.t('files.remote.colSize')),
          h('th', { class: 'files-col-mtime' }, I18n.t('files.remote.colMtime')),
          h('th', { class: 'actions' }, I18n.t('common.actions'))
        )
      ),
      h('tbody', {}, entries.map((entry) => renderRow(entry, isResult)))
    )
  );
}

function renderRemoteBody() {
  if (!ui) return;
  const body = ui.remoteBody;
  if (remote.query) {
    if (remote.searching) {
      body.replaceChildren(spinner(I18n.t('files.remote.searchLoading')));
      return;
    }
    if (remote.searchError) {
      body.replaceChildren(errorBox(remote.searchError, () => runSearch()));
      return;
    }
    const q = remote.searchQuery || remote.query;
    const results = remote.results || [];
    const info = h(
      'div',
      { class: 'files-search-info' },
      icon('search', 14),
      h('span', {}, I18n.t('files.remote.searchResults', { q, n: results.length }))
    );
    if (!results.length) {
      body.replaceChildren(info, emptyState(I18n.t('files.remote.searchEmpty', { q })));
      return;
    }
    body.replaceChildren(info, renderTable(results, true));
    return;
  }
  if (remote.loading || (!remote.loaded && !remote.listError)) {
    body.replaceChildren(spinner(I18n.t('files.remote.loading')));
    return;
  }
  if (remote.listError) {
    body.replaceChildren(
      errorBox(remote.listError, () =>
        loadListing(remote.path || null, { fallbackHome: true })
      )
    );
    return;
  }
  const entries = remote.entries || [];
  if (!entries.length) {
    body.replaceChildren(emptyState(I18n.t('files.remote.emptyDir')));
    return;
  }
  body.replaceChildren(renderTable(entries, false));
}

function renderRemote() {
  if (!ui) return;
  renderNav();
  renderRemoteBody();
}

// ---------------------------------------------------------------------------
// Remote browser — row actions
// ---------------------------------------------------------------------------

async function openEditor(entry) {
  let data;
  try {
    data = await api.get(`/api/files/read?path=${encodeURIComponent(entry.path)}`);
  } catch (err) {
    showError(err);
    return;
  }
  if (!ui) return;
  const content = data && typeof data.content === 'string' ? data.content : '';
  const truncated = Boolean(data && data.truncated);
  const rawSize = Number(data && data.size);
  const size = Number.isFinite(rawSize) ? rawSize : Number(entry.size) || 0;
  const textarea = h('textarea', {
    class: 'textarea files-editor mono',
    spellcheck: 'false',
    autocomplete: 'off',
    autofocus: true,
    'aria-label': I18n.t('files.editor.title'),
  });
  textarea.value = content;

  const wrap = h(
    'div',
    { class: 'files-editor-wrap' },
    h('div', { class: 'files-editor-path muted mono' }, I18n.t('files.editor.path', { path: entry.path })),
    truncated ? banner(I18n.t('files.editor.truncated', { size: fmtBytes(size) }), 'warn') : null,
    textarea,
    h('div', { class: 'files-editor-foot muted' }, I18n.t('files.editor.hint'))
  );

  let saving = false;
  let modalRef = null;
  async function save(btn) {
    if (saving) return;
    saving = true;
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-loading');
    }
    try {
      await api.post('/api/files/save', { path: entry.path, content: textarea.value });
      toast(I18n.t('files.editor.saved'), 'success');
      if (modalRef) modalRef.close();
      refreshAfterMutation();
    } catch (err) {
      saving = false;
      if (btn) {
        btn.disabled = false;
        btn.classList.remove('is-loading');
      }
      showError(err);
    }
  }

  modalRef = trackedModal({
    title: `${I18n.t('files.editor.title')} · ${entry.name}`,
    wide: true,
    content: wrap,
    actions: [
      { label: I18n.t('common.cancel'), onclick: (ev, apiRef) => apiRef.close() },
      { label: I18n.t('common.save'), class: 'btn btn-primary', onclick: (ev) => save(ev.currentTarget) },
    ],
  });
  textarea.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && (ev.key === 's' || ev.key === 'S')) {
      ev.preventDefault();
      const saveBtn = modalRef.modal.querySelector('.modal-foot .btn-primary');
      save(saveBtn);
    }
  });
}

async function openRename(entry) {
  const value = await promptDialog({
    title: I18n.t('files.rename.title'),
    label: I18n.t('files.rename.label'),
    value: entry.name,
    hint: I18n.t('files.rename.hint', { path: entry.path }),
    confirmText: I18n.t('common.ok'),
    select: true,
    validate: (raw) =>
      /^[A-Za-z]:(?![\\/])/.test(raw) ? I18n.t('files.rename.invalid') : null,
  });
  if (value === null) return;
  const dst = resolveRenameDst(entry.path, value);
  if (!dst) {
    toast(I18n.t('files.rename.invalid'), 'error');
    return;
  }
  // Exact equality only: a case-only change ("foo" -> "Foo") on Windows is a
  // real rename request, not a no-op.
  if (dst === entry.path) return;
  try {
    if (isWinPath(entry.path) && sameRemotePath(dst, entry.path)) {
      // Case-only rename on Windows: the backend refuses a destination that
      // already exists (case-insensitive lexists), so move via a temp sibling.
      const tmp = joinRemote(dirnameOf(entry.path), `.ayane-rename-${Date.now()}`);
      await api.post('/api/files/rename', { src: entry.path, dst: tmp });
      try {
        await api.post('/api/files/rename', { src: tmp, dst });
      } catch (err) {
        try {
          await api.post('/api/files/rename', { src: tmp, dst: entry.path });
        } catch (rollbackErr) {
          /* best-effort rollback */
        }
        throw err;
      }
    } else {
      await api.post('/api/files/rename', { src: entry.path, dst });
    }
    toast(I18n.t('files.renamed'), 'success');
    refreshAfterMutation();
  } catch (err) {
    showError(err);
  }
}

async function openCreate(isDir) {
  const base = remote.path;
  if (!base) {
    toast(I18n.t('files.upload.noTarget'), 'warning');
    return;
  }
  const value = await promptDialog({
    title: I18n.t(isDir ? 'files.mkdir.title' : 'files.newfile.title'),
    label: I18n.t(isDir ? 'files.mkdir.label' : 'files.newfile.label'),
    value: '',
    placeholder: I18n.t(isDir ? 'files.mkdir.placeholder' : 'files.newfile.placeholder'),
    hint: I18n.t(isDir ? 'files.mkdir.hint' : 'files.newfile.hint', { dir: base }),
    confirmText: I18n.t('files.create'),
  });
  if (value === null) return;
  const target = joinRemote(base, value);
  try {
    await api.post(isDir ? '/api/files/mkdir' : '/api/files/newfile', { path: target });
    toast(I18n.t('common.created'), 'success');
    refreshAfterMutation();
  } catch (err) {
    showError(err);
  }
}

async function openChmod(entry) {
  const current = modeToOctal(entry.mode) || '644';
  const value = await promptDialog({
    title: I18n.t('files.chmod.title'),
    label: I18n.t('files.chmod.label'),
    value: current,
    placeholder: '644',
    hint: I18n.t('files.chmod.hint', { path: entry.path }),
    confirmText: I18n.t('common.ok'),
    select: true,
    validate: (raw) => (/^[0-7]{3,4}$/.test(raw) ? null : I18n.t('files.chmod.invalid')),
  });
  if (value === null) return;
  try {
    await api.post('/api/files/chmod', { path: entry.path, mode: value });
    toast(I18n.t('files.chmod.done'), 'success');
  } catch (err) {
    showError(err);
  }
}

async function deleteEntry(entry) {
  const isDir = Boolean(entry.is_dir);
  const ok = await confirmAction({
    title: I18n.t(isDir ? 'files.delete.titleDir' : 'files.delete.titleFile'),
    message: I18n.t(isDir ? 'files.delete.msgDir' : 'files.delete.msgFile', {
      name: entry.name,
    }),
    confirmText: I18n.t('common.delete'),
    danger: true,
  });
  if (!ok) return;
  try {
    await api.post('/api/files/delete', { paths: [entry.path] });
    toast(I18n.t('common.deleted'), 'success');
    refreshAfterMutation();
  } catch (err) {
    showError(err);
  }
}

// ---------------------------------------------------------------------------
// DOM construction
// ---------------------------------------------------------------------------

function buildUi(el) {
  // ---- left pane: upload queue -------------------------------------------
  const fileInput = h('input', {
    type: 'file',
    multiple: true,
    hidden: true,
    onchange: (ev) => {
      const files = Array.from(ev.target.files || []);
      ev.target.value = '';
      if (files.length) enqueuePicked(files);
    },
  });
  const dirInput = h('input', {
    type: 'file',
    multiple: true,
    webkitdirectory: true,
    hidden: true,
    onchange: (ev) => {
      const files = Array.from(ev.target.files || []);
      ev.target.value = '';
      if (files.length) enqueuePicked(files);
    },
  });

  const pickFilesBtn = h(
    'button',
    { type: 'button', class: 'btn btn-sm files-pick-files', onclick: () => fileInput.click() },
    icon('file', 15),
    h('span', {}, I18n.t('files.upload.pickFiles'))
  );
  const pickDirBtn = h(
    'button',
    { type: 'button', class: 'btn btn-sm files-pick-dir', onclick: () => dirInput.click() },
    icon('folder', 15),
    h('span', {}, I18n.t('files.upload.pickFolder'))
  );
  const startAllBtn = h(
    'button',
    { type: 'button', class: 'btn btn-primary btn-sm files-start-all', onclick: startAllPending },
    icon('upload', 15),
    h('span', {}, I18n.t('files.upload.startAll'))
  );
  const clearDoneBtn = h(
    'button',
    { type: 'button', class: 'btn btn-ghost btn-sm files-clear-done', onclick: clearDone },
    icon('trash', 15),
    h('span', {}, I18n.t('files.upload.clearDone'))
  );

  const dropTarget = h('span', { class: 'files-drop-target mono' }, '');
  const dropzone = h(
    'div',
    {
      class: 'files-dropzone',
      role: 'button',
      tabindex: '0',
      'aria-label': I18n.t('files.upload.dropTitle'),
      onclick: () => fileInput.click(),
      onkeydown: (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          fileInput.click();
        }
      },
    },
    h('span', { class: 'files-drop-icon' }, icon('upload', 20)),
    h(
      'div',
      { class: 'files-drop-text' },
      h('div', { class: 'files-drop-title' }, I18n.t('files.upload.dropTitle')),
      dropTarget
    )
  );
  let dropDepth = 0;
  dropzone.addEventListener('dragenter', (ev) => {
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    dropDepth += 1;
    dropzone.classList.add('is-dragover');
  });
  dropzone.addEventListener('dragover', (ev) => {
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
  });
  dropzone.addEventListener('dragleave', () => {
    dropDepth = Math.max(0, dropDepth - 1);
    if (dropDepth === 0) dropzone.classList.remove('is-dragover');
  });
  dropzone.addEventListener('drop', (ev) => {
    ev.preventDefault();
    dropDepth = 0;
    dropzone.classList.remove('is-dragover');
    const captured = captureDropEntries(ev.dataTransfer);
    handleDropped(captured, remote.path);
  });

  const queueSub = h('div', { class: 'card-sub files-queue-sub', 'aria-live': 'polite' }, '');
  const queueList = h('div', { class: 'files-queue', role: 'list' });
  const queueSummary = h('div', { class: 'files-queue-summary', hidden: true });

  const uploadPane = h(
    'section',
    { class: 'card files-upload-pane' },
    h(
      'div',
      { class: 'card-head files-pane-head' },
      h(
        'div',
        {},
        h('div', { class: 'card-title files-pane-title' }, icon('upload', 17), I18n.t('files.upload.title')),
        queueSub
      ),
      h('div', { class: 'toolbar files-pane-actions' }, startAllBtn, clearDoneBtn)
    ),
    h('div', { class: 'toolbar files-pick-row' }, pickFilesBtn, pickDirBtn, fileInput, dirInput),
    dropzone,
    queueList,
    queueSummary
  );

  // ---- right pane: server browser ----------------------------------------
  const rootsSelect = h('select', {
    class: 'select select-sm files-roots',
    'aria-label': I18n.t('files.remote.roots'),
    title: I18n.t('files.remote.roots'),
    onchange: (ev) => {
      const value = ev.target.value;
      if (value) navigateTo(value);
    },
  });
  const showHiddenInput = h('input', {
    type: 'checkbox',
    class: 'switch',
    checked: remote.showHidden,
    'aria-label': I18n.t('files.remote.showHidden'),
    onchange: (ev) => {
      remote.showHidden = Boolean(ev.target.checked);
      if (!remote.query) loadListing(remote.path || null, { silent: true });
    },
  });
  const showHiddenLabel = h(
    'label',
    { class: 'files-check', title: I18n.t('files.remote.showHidden') },
    showHiddenInput,
    h('span', { class: 'files-check-label' }, I18n.t('files.remote.showHidden'))
  );
  const refreshBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-sm btn-ghost files-refresh',
      title: I18n.t('common.refresh'),
      'aria-label': I18n.t('common.refresh'),
      onclick: refreshRemote,
    },
    icon('refresh', 16)
  );

  const parentBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-sm files-parent',
      title: I18n.t('files.remote.parent'),
      'aria-label': I18n.t('files.remote.parent'),
      onclick: () => {
        if (remote.parent) navigateTo(remote.parent);
      },
    },
    icon('back', 15),
    h('span', {}, I18n.t('files.remote.parent'))
  );
  const breadcrumb = h('nav', {
    class: 'files-breadcrumb',
    'aria-label': I18n.t('files.remote.path'),
  });
  const navbar = h('div', { class: 'files-navbar' }, parentBtn, breadcrumb);

  const mkdirBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-sm files-mkdir',
      onclick: () => openCreate(true),
    },
    icon('folder', 15),
    h('span', {}, I18n.t('files.remote.mkdir'))
  );
  const newfileBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-sm files-newfile',
      onclick: () => openCreate(false),
    },
    icon('file', 15),
    h('span', {}, I18n.t('files.remote.newfile'))
  );
  const searchInput = h('input', {
    type: 'text',
    class: 'input input-sm files-search-input',
    value: remote.query,
    placeholder: I18n.t('files.remote.searchPlaceholder'),
    'aria-label': I18n.t('common.search'),
    autocomplete: 'off',
    autocapitalize: 'off',
    spellcheck: 'false',
    oninput: onSearchInput,
  });
  const searchClear = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-sm btn-ghost files-search-clear',
      title: I18n.t('files.remote.searchClear'),
      'aria-label': I18n.t('files.remote.searchClear'),
      hidden: !remote.query,
      onclick: () => {
        searchInput.value = '';
        onSearchInput();
        focusNoScroll(searchInput);
      },
    },
    icon('close', 14)
  );
  const searchWrap = h(
    'div',
    { class: 'files-search' },
    h('span', { class: 'files-search-icon' }, icon('search', 15)),
    searchInput,
    searchClear
  );
  const tools = h(
    'div',
    { class: 'toolbar files-remote-tools' },
    mkdirBtn,
    newfileBtn,
    searchWrap
  );

  const remoteBody = h('div', { class: 'files-remote-body' });
  const remotePane = h(
    'section',
    { class: 'card files-remote-pane' },
    h(
      'div',
      { class: 'card-head files-pane-head' },
      h(
        'div',
        {},
        h('div', { class: 'card-title files-pane-title' }, icon('folder', 17), I18n.t('files.remote.title')),
        h('div', { class: 'card-sub' }, I18n.t('files.remote.dropHint'))
      ),
      h('div', { class: 'toolbar files-remote-head-tools' }, rootsSelect, showHiddenLabel, refreshBtn)
    ),
    navbar,
    tools,
    remoteBody
  );

  let remoteDropDepth = 0;
  remotePane.addEventListener('dragenter', (ev) => {
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    remoteDropDepth += 1;
    remotePane.classList.add('is-dragover');
  });
  remotePane.addEventListener('dragover', (ev) => {
    if (!hasFiles(ev)) return;
    ev.preventDefault();
    if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
  });
  remotePane.addEventListener('dragleave', () => {
    remoteDropDepth = Math.max(0, remoteDropDepth - 1);
    if (remoteDropDepth === 0) remotePane.classList.remove('is-dragover');
  });
  remotePane.addEventListener('drop', (ev) => {
    ev.preventDefault();
    remoteDropDepth = 0;
    remotePane.classList.remove('is-dragover');
    const t = ev.target;
    const row = t && t.closest ? t.closest('.files-row-dir') : null;
    const target = row && row.dataset.path ? row.dataset.path : remote.path;
    const captured = captureDropEntries(ev.dataTransfer);
    handleDropped(captured, target);
  });

  // ---- page root ---------------------------------------------------------
  const root = h(
    'div',
    { class: 'page files-page' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.files')),
        h('p', { class: 'page-desc' }, I18n.t('files.desc'))
      )
    ),
    h('div', { class: 'files-layout' }, uploadPane, remotePane)
  );
  el.appendChild(root);

  ui = {
    root,
    fileInput,
    dirInput,
    dropTarget,
    dropzone,
    startAllBtn,
    clearDoneBtn,
    queueSub,
    queueList,
    qNodes: new Map(),
    queueSummary,
    rootsSelect,
    rootsKey: null,
    showHiddenInput,
    refreshBtn,
    parentBtn,
    breadcrumb,
    mkdirBtn,
    newfileBtn,
    searchInput,
    searchClear,
    remoteBody,
    remotePane,
    searchDebounce: debounce(() => {
      runSearch();
    }, 300),
  };
}

// ---------------------------------------------------------------------------
// Page lifecycle
// ---------------------------------------------------------------------------

function mount(el) {
  ensurePageCss();
  buildUi(el);
  renderQueue();
  renderNav();
  renderRemoteBody();
  loadRoots();
  if (remote.query) {
    // A search was active when the page was unmounted (language switch /
    // route change): restore the input and re-run it instead of leaving a
    // stuck "Searching…" spinner or stale results for a cancelled debounce.
    if (ui.searchInput) ui.searchInput.value = remote.query;
    if (ui.searchClear) ui.searchClear.hidden = false;
    remote.searching = false;
    remote.searchError = null;
    runSearch();
  }
  loadListing(remote.path || null, { fallbackHome: true });
}

function unmount() {
  remote.seq += 1;
  remote.searchSeq += 1;
  remote.searching = false;
  remote.searchError = null;
  if (renderTimer) {
    clearTimeout(renderTimer);
    renderTimer = null;
  }
  if (ui && ui.searchDebounce) {
    try {
      ui.searchDebounce.cancel();
    } catch (err) {
      /* ignore */
    }
  }
  for (const handle of Array.from(openModals)) {
    try {
      handle.close();
    } catch (err) {
      /* ignore */
    }
  }
  openModals.clear();
  ui = null;
}

export default {
  files: {
    titleKey: 'nav.files',
    mount,
    unmount,
  },
};
