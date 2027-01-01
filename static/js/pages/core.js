// Ayane Panel — core pages: dashboard, monitor, processes, services, logs.
//
// Page module contract (see app.js):
//   export default { <pageName>: { titleKey, mount(el, ctx), unmount() } }
//   ctx = { page: pageName, container: el }
//
// Each page owns its timers/listeners and returns a cleanup function from its
// mount implementation; `unmount()` runs it before route / language changes.

import { I18n } from '../i18n.js';
import { api, ApiError } from '../api.js';
import {
  h,
  icon,
  toast,
  confirmDialog,
  fmtBytes,
  fmtPercent,
  fmtSpeed,
  fmtTime,
  fmtDuration,
  fmtNumber,
  debounce,
  banner,
  emptyState,
  spinner,
  badge,
} from '../ui.js';
import { sparkline, ring } from '../charts.js';

// ---------------------------------------------------------------------------
// Pure helpers (exported for unit tests)
// ---------------------------------------------------------------------------

const TONE_FALLBACK = {
  accent: '#ff6b45',
  ok: '#2f9e6b',
  warn: '#c98a1b',
  err: '#d64545',
  info: '#3b7dd8',
};

/** Clamp any value to 0–100; non-finite values become 0. */
export function clampPercent(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(100, n));
}

/** Map a percentage to a usage level: 'ok' | 'warn' | 'err'. */
export function levelFor(percent, warnAt = 75, errAt = 90) {
  const n = Number(percent);
  if (!Number.isFinite(n)) return 'ok';
  if (n >= errAt) return 'err';
  if (n >= warnAt) return 'warn';
  return 'ok';
}

/** Build a query string from a params object (skips empty values). */
export function buildQuery(params) {
  const usp = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined) continue;
    const text = String(value).trim();
    if (!text) continue;
    usp.set(key, text);
  }
  const q = usp.toString();
  return q ? `?${q}` : '';
}

/** Normalize a load-average array to up to 3 finite numbers (or null slots). */
export function normalizeLoad(load) {
  if (!Array.isArray(load)) return [];
  return load.slice(0, 3).map((value) => {
    if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  });
}

/** Largest finite value across the given numeric series (0 when none). */
export function maxOfSeries(...series) {
  let max = 0;
  for (const points of series) {
    if (!Array.isArray(points)) continue;
    for (const value of points) {
      const n = Number(value);
      if (Number.isFinite(n) && n > max) max = n;
    }
  }
  return max;
}

/** Map a backend process status to an i18n key + badge kind. */
export function processStatusInfo(status) {
  const key = String(status || '').toLowerCase();
  switch (key) {
    case 'running':
      return { key: 'common.running', kind: 'ok' };
    case 'sleeping':
      return { key: 'processes.statusSleeping', kind: 'muted' };
    case 'stopped':
      return { key: 'common.stopped', kind: 'warn' };
    case 'zombie':
      return { key: 'processes.statusZombie', kind: 'err' };
    case 'other':
      return { key: 'processes.statusOther', kind: 'muted' };
    default:
      return { raw: status ? String(status) : '', kind: 'muted' };
  }
}

/** Badge kind for a service status (running|stopped|other). */
export function serviceStatusKind(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'running') return 'ok';
  if (s === 'stopped') return 'muted';
  return 'warn';
}

/** i18n key for a service status (running|stopped|other). */
export function serviceStatusKey(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'running') return 'common.running';
  if (s === 'stopped') return 'common.stopped';
  return 'services.statusOther';
}

const SERVICE_START_TYPE_KEYS = {
  automatic: 'services.typeAutomatic',
  manual: 'services.typeManual',
  disabled: 'services.typeDisabled',
  boot: 'services.typeBoot',
  system: 'services.typeSystem',
  enabled: 'services.typeEnabled',
  static: 'services.typeStatic',
  masked: 'services.typeMasked',
};

/** i18n key for a start_type value, or null when unknown/empty. */
export function serviceStartTypeKey(startType) {
  const s = String(startType || '').toLowerCase();
  return SERVICE_START_TYPE_KEYS[s] || null;
}

const CAN_DISABLE_START_TYPES = new Set(['automatic', 'manual', 'enabled', 'boot', 'system']);
const CAN_ENABLE_START_TYPES = new Set(['disabled', 'masked']);

/**
 * Actions to offer for a service, in display order:
 * start (or stop + restart) followed by enable/disable when meaningful.
 */
export function serviceActionsFor(service) {
  const svc = service || {};
  const status = String(svc.status || '').toLowerCase();
  const startType = String(svc.start_type || '').toLowerCase();
  const actions = [];
  if (status === 'running') actions.push('stop', 'restart');
  else actions.push('start');
  if (CAN_DISABLE_START_TYPES.has(startType)) actions.push('disable');
  else if (CAN_ENABLE_START_TYPES.has(startType)) actions.push('enable');
  return actions;
}

const SERVICE_ACTION_META = {
  start: { label: 'services.start', icon: 'play', danger: false },
  stop: { label: 'services.stop', icon: 'stop', danger: true },
  restart: { label: 'services.restart', icon: 'restart', danger: true },
  enable: { label: 'services.enable', icon: 'check', danger: false },
  disable: { label: 'services.disable', icon: 'x', danger: true },
};

const SERVICE_CONFIRM_KEYS = {
  start: 'services.confirmStart',
  stop: 'services.confirmStop',
  restart: 'services.confirmRestart',
  enable: 'services.confirmEnable',
  disable: 'services.confirmDisable',
};

/** Presentation metadata for a service action. */
export function serviceActionMeta(action) {
  return SERVICE_ACTION_META[action] || { label: 'services.actionFailed', icon: 'info', danger: false };
}

/** Confirmation message key for a service action. */
export function serviceConfirmKey(action) {
  return SERVICE_CONFIRM_KEYS[action] || 'services.confirmStart';
}

// ---------------------------------------------------------------------------
// Shared presentational / runtime helpers
// ---------------------------------------------------------------------------

function palette() {
  let styles = null;
  try {
    styles = typeof getComputedStyle === 'function' ? getComputedStyle(document.documentElement) : null;
  } catch {
    styles = null;
  }
  const read = (name, fallback) => {
    try {
      const value = styles ? styles.getPropertyValue(name).trim() : '';
      return value || fallback;
    } catch {
      return fallback;
    }
  };
  return {
    accent: read('--accent', TONE_FALLBACK.accent),
    ok: read('--ok', TONE_FALLBACK.ok),
    warn: read('--warn', TONE_FALLBACK.warn),
    err: read('--err', TONE_FALLBACK.err),
    info: read('--info', TONE_FALLBACK.info),
  };
}

function levelTextClass(level) {
  if (level === 'err') return ' core-text-err';
  if (level === 'warn') return ' core-text-warn';
  return '';
}

function errorText(err, fallbackKey = 'err.unknown') {
  if (err instanceof ApiError) return err.message || I18n.t(fallbackKey);
  if (err && typeof err.message === 'string' && err.message) return err.message;
  return I18n.t(fallbackKey);
}

function errorBlock(message, onRetry) {
  return h(
    'div',
    { class: 'error-box core-error-box', role: 'alert' },
    icon('warning', 18),
    h('p', { class: 'core-error-msg' }, message),
    typeof onRetry === 'function'
      ? h(
          'button',
          { type: 'button', class: 'btn btn-primary btn-sm', onclick: onRetry },
          icon('refresh', 14),
          h('span', {}, I18n.t('common.retry'))
        )
      : null
  );
}

function usageBar(percent, kind) {
  const pct = clampPercent(percent);
  const level = kind || levelFor(pct);
  return h(
    'div',
    {
      class: `progress core-progress core-progress-${level}`,
      role: 'progressbar',
      'aria-valuemin': '0',
      'aria-valuemax': '100',
      'aria-valuenow': String(Math.round(pct)),
    },
    h('div', { class: 'progress-bar', style: { width: `${pct}%` } })
  );
}

function loadText(load) {
  const values = normalizeLoad(load);
  if (values.length === 0) return '—';
  return values.map((v) => (v === null ? '—' : fmtNumber(v, 2))).join(' / ');
}

function liveIndicator() {
  const dot = h('span', { class: 'core-live-dot', 'aria-hidden': 'true' });
  const textEl = h('span', { class: 'core-live-text' });
  const el = h('span', { class: 'core-live' }, dot, textEl);
  return {
    el,
    set(text) {
      textEl.textContent = text === null || text === undefined ? '' : String(text);
    },
    /** state: 'live' | 'paused' | 'error' */
    setState(state) {
      dot.classList.toggle('is-paused', state === 'paused');
      dot.classList.toggle('is-error', state === 'error');
    },
  };
}

function refreshButton(onClick) {
  const btn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-sm core-refresh-btn',
      title: I18n.t('common.refresh'),
      'aria-label': I18n.t('common.refresh'),
      onclick: async () => {
        if (btn.disabled) return;
        btn.disabled = true;
        btn.classList.add('is-loading');
        try {
          await onClick();
        } finally {
          if (btn.isConnected) {
            btn.disabled = false;
            btn.classList.remove('is-loading');
          }
        }
      },
    },
    icon('refresh', 15),
    h('span', {}, I18n.t('common.refresh'))
  );
  return btn;
}

/**
 * Recursive-timeout poller: runs `task` immediately (optional) then every
 * `getIntervalMs()`. Each tick starts after the previous one settles, so slow
 * requests never pile up. `now()` runs the task out of band and reschedules.
 */
function createPoller(task, getIntervalMs) {
  let timer = null;
  let active = false;
  let gen = 0;
  let inflight = null;

  function delay() {
    const ms = Number(getIntervalMs());
    return Number.isFinite(ms) && ms > 0 ? ms : 2000;
  }
  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }
  function run() {
    if (inflight) return inflight;
    inflight = (async () => {
      try {
        await task();
      } catch (err) {
        if (typeof console !== 'undefined' && console.warn) {
          console.warn('[core] poll task failed:', err);
        }
      } finally {
        inflight = null;
      }
    })();
    return inflight;
  }
  async function cycle(genId) {
    if (!active || genId !== gen) return;
    await run();
    if (!active || genId !== gen) return;
    clearTimer();
    timer = setTimeout(() => {
      timer = null;
      cycle(genId);
    }, delay());
  }
  return {
    start(immediate = true) {
      if (active) return;
      active = true;
      const genId = ++gen;
      clearTimer();
      if (immediate) {
        cycle(genId);
      } else {
        timer = setTimeout(() => {
          timer = null;
          cycle(genId);
        }, delay());
      }
    },
    stop() {
      active = false;
      gen += 1;
      clearTimer();
    },
    restart(immediate = true) {
      this.stop();
      this.start(immediate);
    },
    async now() {
      gen += 1;
      clearTimer();
      await run();
      if (active) {
        const genId = ++gen;
        clearTimer();
        timer = setTimeout(() => {
          timer = null;
          cycle(genId);
        }, delay());
      }
    },
    get active() {
      return active;
    },
  };
}

/**
 * Auto-refresh helper for lists whose request parameters can change at any
 * time (processes, logs). Unlike `createPoller`, manual/param-driven
 * refreshes always start a fresh request (the caller guards stale responses
 * with a sequence number) and reset the auto-refresh timer.
 */
function createAutoRefresher(task, getIntervalMs) {
  let timer = null;
  let auto = true;
  let inflight = null;
  let stopped = false;

  function delay() {
    const ms = Number(getIntervalMs());
    return Number.isFinite(ms) && ms > 0 ? ms : 3000;
  }
  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }
  function run() {
    if (stopped) return Promise.resolve();
    const promise = Promise.resolve()
      .then(task)
      .catch((err) => {
        if (typeof console !== 'undefined' && console.warn) {
          console.warn('[core] refresh task failed:', err);
        }
      });
    inflight = promise;
    const clear = () => {
      if (inflight === promise) inflight = null;
    };
    promise.then(clear, clear);
    return promise;
  }
  function schedule() {
    if (stopped || !auto) return;
    clearTimer();
    timer = setTimeout(async () => {
      timer = null;
      if (stopped || !auto) return;
      if (!inflight) await run();
      schedule();
    }, delay());
  }
  return {
    /** Run immediately and keep auto-refreshing afterwards. */
    async startAuto() {
      if (stopped) return;
      auto = true;
      clearTimer();
      await run();
      schedule();
    },
    /** Enable auto-refresh but wait one full interval before the first tick. */
    startScheduled() {
      if (stopped) return;
      auto = true;
      schedule();
    },
    stopAuto() {
      auto = false;
      clearTimer();
    },
    /** Run now, resetting the auto-refresh timer. */
    async refreshNow() {
      if (stopped) return;
      clearTimer();
      await run();
      schedule();
    },
    get auto() {
      return auto;
    },
    dispose() {
      stopped = true;
      clearTimer();
    },
  };
}

function createResizeRelay() {
  const fns = new Set();
  const handler = debounce(() => {
    for (const fn of fns) {
      try {
        fn();
      } catch {
        /* ignore redraw errors */
      }
    }
  }, 150);
  window.addEventListener('resize', handler);
  return {
    add(fn) {
      fns.add(fn);
    },
    dispose() {
      fns.clear();
      handler.cancel();
      window.removeEventListener('resize', handler);
    },
  };
}

function definePage(pageName, mountImpl) {
  let cleanup = null;
  return {
    titleKey: `nav.${pageName}`,
    mount(el, ctx) {
      if (cleanup) {
        try {
          cleanup();
        } catch {
          /* ignore stale cleanup */
        }
        cleanup = null;
      }
      const result = mountImpl(el, ctx);
      cleanup = typeof result === 'function' ? result : null;
    },
    unmount() {
      const fn = cleanup;
      cleanup = null;
      if (fn) {
        try {
          fn();
        } catch (err) {
          if (typeof console !== 'undefined' && console.error) {
            console.error('[core] page cleanup failed:', err);
          }
        }
      }
    },
  };
}

// Shared markup fragments -----------------------------------------------------

function diskItem(disk, detailKey) {
  const percent = clampPercent(disk.percent);
  const level = levelFor(percent);
  const mount = String(disk.mount || disk.device || '—');
  const device = String(disk.device || '');
  const fs = String(disk.fstype || '');
  return h(
    'div',
    { class: 'core-disk' },
    h(
      'div',
      { class: 'core-disk-head' },
      h(
        'div',
        { class: 'core-disk-title' },
        h('span', { class: 'core-disk-mount mono', title: device ? `${mount} · ${device}` : mount }, mount),
        fs ? h('span', { class: 'badge badge-muted core-disk-fs' }, fs) : null
      ),
      h('span', { class: `core-disk-pct mono${levelTextClass(level)}` }, fmtPercent(percent))
    ),
    usageBar(percent, level),
    h(
      'div',
      { class: 'core-disk-sub muted' },
      I18n.t(detailKey, {
        used: fmtBytes(disk.used),
        total: fmtBytes(disk.total),
        free: fmtBytes(disk.free),
      })
    )
  );
}

// ---------------------------------------------------------------------------
// Dashboard
// ---------------------------------------------------------------------------

function mountDashboard(el) {
  let disposed = false;
  let lastSnap = null;

  const live = liveIndicator();
  live.set(I18n.t('dashboard.sampledAt', { time: '—' }));
  const errorSlot = h('div', { class: 'core-slot' });
  const headRight = h('div', { class: 'core-head-right' }, live.el);

  // ---- host card ----------------------------------------------------------
  const hostRefs = {};
  const kvItem = (labelKey, ref, mono = false) => {
    const value = h('span', { class: `kv-value${mono ? ' mono' : ''}` }, '—');
    hostRefs[ref] = value;
    return h(
      'div',
      { class: 'kv-item' },
      h('span', { class: 'kv-label' }, I18n.t(labelKey)),
      value
    );
  };
  const hostBadges = h('div', { class: 'core-host-badges' });
  const hostCard = h(
    'div',
    { class: 'card core-host-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', { class: 'card-title' }, I18n.t('dashboard.hostInfo')),
      hostBadges
    ),
    h(
      'div',
      { class: 'kv core-kv' },
      kvItem('dashboard.hostname', 'hostname', true),
      kvItem('dashboard.os', 'os'),
      kvItem('dashboard.kernel', 'kernel', true),
      kvItem('dashboard.arch', 'arch', true),
      kvItem('dashboard.cpuModel', 'cpuModel'),
      kvItem('dashboard.coreCount', 'coreCount', true),
      kvItem('dashboard.uptime', 'uptime', true),
      kvItem('dashboard.runAs', 'user'),
      kvItem('dashboard.load', 'load', true)
    )
  );

  // ---- stat cards ---------------------------------------------------------
  const cpuValue = h('span', { class: 'core-stat-value mono' }, '—');
  const cpuDetail = h('span', { class: 'core-stat-detail' });
  const cpuSpark = h('canvas', { class: 'core-spark', 'aria-hidden': 'true' });
  const cpuCard = h(
    'div',
    { class: 'card core-stat' },
    h('div', { class: 'core-stat-head' }, icon('cpu', 15), h('span', {}, I18n.t('dashboard.cpuUsage'))),
    h('div', { class: 'core-stat-main' }, cpuValue, cpuDetail),
    cpuSpark
  );

  const memValue = h('span', { class: 'core-stat-value mono' }, '—');
  const memDetail = h('span', { class: 'core-stat-detail' });
  const memSpark = h('canvas', { class: 'core-spark', 'aria-hidden': 'true' });
  const memCard = h(
    'div',
    { class: 'card core-stat' },
    h('div', { class: 'core-stat-head' }, icon('memory', 15), h('span', {}, I18n.t('dashboard.memUsage'))),
    h('div', { class: 'core-stat-main' }, memValue, memDetail),
    memSpark
  );

  const metricRow = (labelKey, dotClass) => {
    const value = h('span', { class: 'core-metric-value mono' }, '—');
    const canvas = h('canvas', { class: 'core-spark core-spark-inline', 'aria-hidden': 'true' });
    const row = h(
      'div',
      { class: 'core-metric-row' },
      h(
        'span',
        { class: 'core-metric-label' },
        h('i', { class: `core-dot ${dotClass}`, 'aria-hidden': 'true' }),
        h('span', {}, I18n.t(labelKey))
      ),
      canvas,
      value
    );
    return { row, value, canvas };
  };
  const netRx = metricRow('dashboard.rx', 'is-info');
  const netTx = metricRow('dashboard.tx', 'is-accent');
  const netCard = h(
    'div',
    { class: 'card core-stat' },
    h('div', { class: 'core-stat-head' }, icon('network', 15), h('span', {}, I18n.t('dashboard.network'))),
    h('div', { class: 'core-metric-rows' }, netRx.row, netTx.row)
  );

  const ioRead = metricRow('dashboard.read', 'is-ok');
  const ioWrite = metricRow('dashboard.write', 'is-warn');
  const ioCard = h(
    'div',
    { class: 'card core-stat' },
    h('div', { class: 'core-stat-head' }, icon('disk', 15), h('span', {}, I18n.t('dashboard.diskIo'))),
    h('div', { class: 'core-metric-rows' }, ioRead.row, ioWrite.row)
  );

  // ---- disks card ---------------------------------------------------------
  const diskSub = h('div', { class: 'card-sub' });
  const diskList = h('div', { class: 'core-disk-list' });
  const disksCard = h(
    'div',
    { class: 'card core-disks-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', {}, h('div', { class: 'card-title' }, I18n.t('dashboard.disks')), diskSub)
    ),
    diskList
  );

  // ---- top processes card -------------------------------------------------
  const procSub = h('div', { class: 'card-sub' }, I18n.t('dashboard.topHint'));
  const procBody = h('tbody');
  const procTable = h(
    'div',
    { class: 'core-table-in-card' },
    h(
      'table',
      { class: 'data core-top-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', { class: 'num' }, I18n.t('dashboard.pid')),
          h('th', {}, I18n.t('common.name')),
          h('th', {}, I18n.t('dashboard.user')),
          h('th', { class: 'num' }, I18n.t('dashboard.cpuPct')),
          h('th', { class: 'num' }, I18n.t('dashboard.memPct'))
        )
      ),
      procBody
    )
  );
  const procEmpty = h('div', { class: 'core-inline-empty', hidden: true });
  const procsCard = h(
    'div',
    { class: 'card core-proc-card' },
    h('div', { class: 'card-head' }, h('div', {}, h('div', { class: 'card-title' }, I18n.t('dashboard.topProcesses')), procSub)),
    procTable,
    procEmpty
  );

  const body = h(
    'div',
    { class: 'core-dash-body', hidden: true },
    hostCard,
    h('div', { class: 'core-grid-4' }, cpuCard, memCard, netCard, ioCard),
    h('div', { class: 'core-dash-lower' }, disksCard, procsCard)
  );

  const root = h(
    'section',
    { class: 'page core-page core-dashboard' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.dashboard')),
        h('p', { class: 'page-desc' }, I18n.t('dashboard.desc'))
      ),
      headRight
    ),
    errorSlot,
    body
  );

  // ---- render -------------------------------------------------------------
  function setStatValue(node, text, level) {
    node.textContent = text;
    node.classList.toggle('core-text-warn', level === 'warn');
    node.classList.toggle('core-text-err', level === 'err');
  }

  function topRow(proc) {
    const name = String(proc.name || '—');
    const user = String(proc.user || '—');
    const cpu = Number(proc.cpu_percent);
    const mem = Number(proc.mem_percent);
    const rss = Number(proc.mem_rss);
    return h(
      'tr',
      {},
      h('td', { class: 'num' }, Number.isFinite(Number(proc.pid)) ? String(proc.pid) : '—'),
      h('td', {}, h('div', { class: 'core-name-cell', title: name }, name)),
      h('td', {}, h('div', { class: 'core-name-cell core-user-cell muted', title: user }, user)),
      h('td', { class: `num${levelTextClass(levelFor(cpu, 70, 90))}` }, fmtPercent(cpu, 1)),
      h(
        'td',
        {
          class: `num${levelTextClass(levelFor(mem, 70, 90))}`,
          title: Number.isFinite(rss) ? fmtBytes(rss) : '',
        },
        fmtPercent(mem, 1)
      )
    );
  }

  function paint(snap) {
    if (!snap || typeof snap !== 'object') return;
    const host = snap.host || {};
    const cpu = snap.cpu || {};
    const memory = snap.memory || {};
    const network = snap.network || {};
    const diskIo = snap.disk_io || {};
    const disks = Array.isArray(snap.disks) ? snap.disks : [];
    const procs = Array.isArray(snap.top_processes) ? snap.top_processes : [];
    const history = snap.history || {};
    const colors = palette();

    // Host
    const osLabel = String(host.os_label || host.os || '');
    const osText = [osLabel, host.version].filter(Boolean).join(' · ');
    hostRefs.hostname.textContent = host.hostname || '—';
    hostRefs.os.textContent = osText || '—';
    hostRefs.kernel.textContent = host.kernel || '—';
    hostRefs.arch.textContent = host.arch || '—';
    hostRefs.cpuModel.textContent = host.cpu_model || '—';
    const coreCount = Number(cpu.count || host.cpu_count);
    hostRefs.coreCount.textContent = Number.isFinite(coreCount) && coreCount > 0 ? fmtNumber(coreCount) : '—';
    hostRefs.uptime.textContent = fmtDuration(snap.uptime);
    hostRefs.user.textContent = host.user || '—';
    hostRefs.load.textContent = loadText(snap.load);
    const badgeNodes = [];
    if (osLabel) badgeNodes.push(badge(osLabel, 'info'));
    badgeNodes.push(badge(I18n.t(host.is_admin ? 'common.admin' : 'common.user'), host.is_admin ? 'ok' : 'muted'));
    hostBadges.replaceChildren(...badgeNodes);

    // CPU + memory
    const cpuPct = clampPercent(cpu.percent);
    const cpuLevel = levelFor(cpuPct);
    setStatValue(cpuValue, fmtPercent(cpuPct), cpuLevel);
    cpuDetail.textContent = Number.isFinite(coreCount) && coreCount > 0 ? I18n.t('dashboard.cores', { n: fmtNumber(coreCount) }) : '';
    sparkline(cpuSpark, Array.isArray(history.cpu) ? history.cpu : [], { color: colors.accent, min: 0, max: 100 });

    const memPct = clampPercent(memory.percent);
    const memLevel = levelFor(memPct);
    setStatValue(memValue, fmtPercent(memPct), memLevel);
    memDetail.textContent = I18n.t('dashboard.memDetail', {
      used: fmtBytes(memory.used),
      total: fmtBytes(memory.total),
    });
    sparkline(memSpark, Array.isArray(history.mem) ? history.mem : [], { color: colors.info, min: 0, max: 100 });

    // Network + disk I/O
    netRx.value.textContent = fmtSpeed(network.rx_bps);
    netTx.value.textContent = fmtSpeed(network.tx_bps);
    sparkline(netRx.canvas, Array.isArray(history.rx) ? history.rx : [], { color: colors.info, min: 0 });
    sparkline(netTx.canvas, Array.isArray(history.tx) ? history.tx : [], { color: colors.accent, min: 0 });

    ioRead.value.textContent = fmtSpeed(diskIo.read_bps);
    ioWrite.value.textContent = fmtSpeed(diskIo.write_bps);
    sparkline(ioRead.canvas, Array.isArray(history.disk_r) ? history.disk_r : [], { color: colors.ok, min: 0 });
    sparkline(ioWrite.canvas, Array.isArray(history.disk_w) ? history.disk_w : [], { color: colors.warn, min: 0 });

    // Disks
    diskSub.textContent = disks.length ? I18n.t('dashboard.diskCount', { n: fmtNumber(disks.length) }) : '';
    if (disks.length) {
      diskList.replaceChildren(...disks.map((disk) => diskItem(disk, 'dashboard.diskDetail')));
    } else {
      diskList.replaceChildren(emptyState(I18n.t('dashboard.noDisks')));
    }

    // Top processes
    if (procs.length) {
      procTable.hidden = false;
      procEmpty.hidden = true;
      procBody.replaceChildren(...procs.map(topRow));
    } else {
      procTable.hidden = true;
      procEmpty.hidden = false;
      procEmpty.replaceChildren(emptyState(I18n.t('dashboard.noProcesses')));
    }

    live.set(
      I18n.t('dashboard.sampledAt', {
        time: fmtTime(snap.ts || Date.now(), { timeOnly: true }),
      })
    );
  }

  async function load() {
    if (disposed) return;
    try {
      const snap = await api.get('/api/stats');
      if (disposed) return;
      lastSnap = snap;
      body.hidden = false;
      errorSlot.replaceChildren();
      live.setState('live');
      paint(snap);
    } catch (err) {
      if (disposed) return;
      live.setState('error');
      errorSlot.replaceChildren(errorBlock(errorText(err, 'dashboard.loadError'), () => poller.now()));
      if (!lastSnap) body.hidden = true;
    }
  }

  const poller = createPoller(load, () => 2000);
  headRight.appendChild(refreshButton(() => poller.now()));

  const relay = createResizeRelay();
  relay.add(() => {
    if (!disposed && lastSnap) paint(lastSnap);
  });

  el.appendChild(root);
  poller.start(true);

  return () => {
    disposed = true;
    poller.stop();
    relay.dispose();
    root.remove();
  };
}

// ---------------------------------------------------------------------------
// Monitor
// ---------------------------------------------------------------------------

function mountMonitor(el) {
  let disposed = false;
  let lastSnap = null;

  const live = liveIndicator();
  live.set(I18n.t('monitor.sampledAt', { time: '—' }));
  const errorSlot = h('div', { class: 'core-slot' });
  const headRight = h('div', { class: 'core-head-right' }, live.el);

  const intervalSelect = h(
    'select',
    { class: 'select select-sm core-interval-select', 'aria-label': I18n.t('common.refreshInterval') },
    h('option', { value: '2' }, `2 ${I18n.t('common.seconds')}`),
    h('option', { value: '5' }, `5 ${I18n.t('common.seconds')}`),
    h('option', { value: '10' }, `10 ${I18n.t('common.seconds')}`)
  );
  intervalSelect.value = '2';

  // ---- CPU card -----------------------------------------------------------
  const cpuModel = h('div', { class: 'card-sub core-ellipsis' }, '—');
  const cpuCoresBadge = h('span', { class: 'badge badge-muted' }, '—');
  const cpuRingCanvas = h('canvas', { 'aria-hidden': 'true' });
  const cpuRingValue = h('span', { class: 'core-ring-value mono' }, '—');
  const cpuRing = h(
    'div',
    { class: 'core-ring' },
    cpuRingCanvas,
    h('div', { class: 'core-ring-center' }, cpuRingValue, h('span', { class: 'core-ring-label' }, 'CPU'))
  );
  const coresEl = h('div', { class: 'core-cores' });
  const cpuCard = h(
    'div',
    { class: 'card core-ring-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', { class: 'core-card-heading' }, h('div', { class: 'card-title' }, I18n.t('monitor.cpuUsage')), cpuModel),
      cpuCoresBadge
    ),
    h('div', { class: 'core-ring-block' }, cpuRing),
    h('div', { class: 'core-section-label' }, I18n.t('monitor.perCore')),
    coresEl
  );

  // ---- Memory card --------------------------------------------------------
  const memRingCanvas = h('canvas', { 'aria-hidden': 'true' });
  const memRingValue = h('span', { class: 'core-ring-value mono' }, '—');
  const memRing = h(
    'div',
    { class: 'core-ring' },
    memRingCanvas,
    h('div', { class: 'core-ring-center' }, memRingValue, h('span', { class: 'core-ring-label' }, 'MEM'))
  );
  const memUsedVal = h('span', { class: 'core-kv-val mono' }, '—');
  const memAvailVal = h('span', { class: 'core-kv-val mono' }, '—');
  const swapVal = h('span', { class: 'core-kv-val mono' }, '—');
  const swapBarSlot = h('div', { class: 'core-swap-bar' });
  const memCard = h(
    'div',
    { class: 'card core-ring-card' },
    h('div', { class: 'card-head' }, h('div', { class: 'card-title' }, I18n.t('monitor.memory'))),
    h('div', { class: 'core-ring-block' }, memRing),
    h(
      'div',
      { class: 'core-kv-lines' },
      h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.used')), memUsedVal),
      h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.available')), memAvailVal),
      h(
        'div',
        { class: 'core-swap' },
        h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.swap')), swapVal),
        swapBarSlot
      )
    )
  );

  // ---- System card --------------------------------------------------------
  const loadVals = [0, 1, 2].map(() => h('span', { class: 'core-load-value mono' }, '—'));
  const loadLabels = ['monitor.load1', 'monitor.load5', 'monitor.load15'];
  const loadsRow = h(
    'div',
    { class: 'core-loads' },
    loadVals.map((val, index) =>
      h('div', { class: 'core-load' }, h('span', { class: 'core-load-label' }, I18n.t(loadLabels[index])), val)
    )
  );
  const uptimeVal = h('span', { class: 'core-kv-val mono' }, '—');
  const hostnameVal = h('span', { class: 'core-kv-val mono' }, '—');
  const osVal = h('span', { class: 'core-kv-val' }, '—');
  const systemCard = h(
    'div',
    { class: 'card core-system-card' },
    h(
      'div',
      { class: 'card-head' },
      h(
        'div',
        {},
        h('div', { class: 'card-title' }, I18n.t('monitor.system')),
        h('div', { class: 'card-sub' }, I18n.t('monitor.loadHint'))
      )
    ),
    loadsRow,
    h(
      'div',
      { class: 'core-kv-lines' },
      h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.uptime')), uptimeVal),
      h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.hostname')), hostnameVal),
      h('div', { class: 'core-kv-line' }, h('span', { class: 'core-kv-key' }, I18n.t('monitor.os')), osVal)
    )
  );

  // ---- Disks card ---------------------------------------------------------
  const diskSub = h('div', { class: 'card-sub' });
  const diskReadVal = h('b', { class: 'mono' }, '—');
  const diskWriteVal = h('b', { class: 'mono' }, '—');
  const diskList = h('div', { class: 'core-disk-list' });
  const disksCard = h(
    'div',
    { class: 'card core-disks-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', {}, h('div', { class: 'card-title' }, I18n.t('monitor.disks')), diskSub),
      h(
        'div',
        { class: 'core-io-pills' },
        h(
          'span',
          { class: 'core-io-pill' },
          h('i', { class: 'core-dot is-ok', 'aria-hidden': 'true' }),
          I18n.t('monitor.rx'),
          ' ',
          diskReadVal
        ),
        h(
          'span',
          { class: 'core-io-pill' },
          h('i', { class: 'core-dot is-warn', 'aria-hidden': 'true' }),
          I18n.t('monitor.tx'),
          ' ',
          diskWriteVal
        )
      )
    ),
    diskList
  );

  // ---- Network card -------------------------------------------------------
  const netSummary = h('div', { class: 'card-sub' });
  const ifaceBody = h('tbody');
  const netCard = h(
    'div',
    { class: 'card core-net-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', {}, h('div', { class: 'card-title' }, I18n.t('monitor.network')), netSummary)
    ),
    h(
      'div',
      { class: 'core-table-in-card core-scroll-y' },
      h(
        'table',
        { class: 'data core-net-table' },
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            h('th', {}, I18n.t('monitor.iface')),
            h('th', { class: 'num' }, I18n.t('monitor.rxSpeed')),
            h('th', { class: 'num' }, I18n.t('monitor.txSpeed')),
            h('th', { class: 'num' }, I18n.t('monitor.rxTotal')),
            h('th', { class: 'num' }, I18n.t('monitor.txTotal'))
          )
        ),
        ifaceBody
      )
    )
  );

  // ---- History card -------------------------------------------------------
  const samplesSub = h('div', { class: 'card-sub' });
  const hCpuVal = h('span', { class: 'core-chart-value mono' }, '—');
  const hMemVal = h('span', { class: 'core-chart-value mono' }, '—');
  const hCpuCanvas = h('canvas', { class: 'core-spark core-spark-lg', 'aria-hidden': 'true' });
  const hMemCanvas = h('canvas', { class: 'core-spark core-spark-lg', 'aria-hidden': 'true' });
  const hRxVal = h('b', { class: 'mono' }, '—');
  const hTxVal = h('b', { class: 'mono' }, '—');
  const hRxCanvas = h('canvas', { class: 'core-spark core-spark-stack', 'aria-hidden': 'true' });
  const hTxCanvas = h('canvas', { class: 'core-spark core-spark-stack', 'aria-hidden': 'true' });
  const hDrVal = h('b', { class: 'mono' }, '—');
  const hDwVal = h('b', { class: 'mono' }, '—');
  const hDrCanvas = h('canvas', { class: 'core-spark core-spark-stack', 'aria-hidden': 'true' });
  const hDwCanvas = h('canvas', { class: 'core-spark core-spark-stack', 'aria-hidden': 'true' });

  const legend = (dotClass, labelKey, valueNode) =>
    h(
      'span',
      { class: 'core-legend' },
      h('i', { class: `core-dot ${dotClass}`, 'aria-hidden': 'true' }),
      h('span', {}, I18n.t(labelKey)),
      valueNode
    );

  const historyCard = h(
    'div',
    { class: 'card core-history-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', {}, h('div', { class: 'card-title' }, I18n.t('monitor.history')), samplesSub)
    ),
    h(
      'div',
      { class: 'core-chart-grid' },
      h(
        'div',
        { class: 'core-chart-block' },
        h('div', { class: 'core-chart-head' }, h('span', { class: 'core-chart-title' }, I18n.t('monitor.chartCpu')), hCpuVal),
        hCpuCanvas
      ),
      h(
        'div',
        { class: 'core-chart-block' },
        h('div', { class: 'core-chart-head' }, h('span', { class: 'core-chart-title' }, I18n.t('monitor.chartMem')), hMemVal),
        hMemCanvas
      ),
      h(
        'div',
        { class: 'core-chart-block' },
        h(
          'div',
          { class: 'core-chart-head' },
          h('span', { class: 'core-chart-title' }, I18n.t('monitor.chartNet')),
          h('span', { class: 'core-chart-legends' }, legend('is-info', 'monitor.netRx', hRxVal), legend('is-accent', 'monitor.netTx', hTxVal))
        ),
        hRxCanvas,
        hTxCanvas
      ),
      h(
        'div',
        { class: 'core-chart-block' },
        h(
          'div',
          { class: 'core-chart-head' },
          h('span', { class: 'core-chart-title' }, I18n.t('monitor.chartDisk')),
          h('span', { class: 'core-chart-legends' }, legend('is-ok', 'monitor.rx', hDrVal), legend('is-warn', 'monitor.tx', hDwVal))
        ),
        hDrCanvas,
        hDwCanvas
      )
    )
  );

  const body = h(
    'div',
    { class: 'core-mon-body', hidden: true },
    h('div', { class: 'core-mon-top' }, cpuCard, memCard, systemCard),
    h('div', { class: 'grid-2' }, disksCard, netCard),
    historyCard
  );

  const root = h(
    'section',
    { class: 'page core-page core-monitor' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.monitor')),
        h('p', { class: 'page-desc' }, I18n.t('monitor.desc'))
      ),
      headRight
    ),
    errorSlot,
    body
  );

  // ---- render -------------------------------------------------------------
  function ringColor(level, base) {
    if (level === 'err') return palette().err;
    if (level === 'warn') return palette().warn;
    return palette()[base];
  }

  function paint(snap) {
    if (!snap || typeof snap !== 'object') return;
    const host = snap.host || {};
    const cpu = snap.cpu || {};
    const memory = snap.memory || {};
    const swap = snap.swap || {};
    const network = snap.network || {};
    const diskIo = snap.disk_io || {};
    const disks = Array.isArray(snap.disks) ? snap.disks : [];
    const interfaces = Array.isArray(network.interfaces) ? network.interfaces : [];
    const history = snap.history || {};
    const colors = palette();

    // CPU
    const cpuPct = clampPercent(cpu.percent);
    const cpuLevel = levelFor(cpuPct);
    const coreList = Array.isArray(cpu.per_core) ? cpu.per_core : [];
    const coreCount = Number(cpu.count || coreList.length || host.cpu_count);
    const modelText = String(cpu.model || host.cpu_model || '—');
    cpuModel.textContent = modelText;
    cpuModel.title = modelText;
    cpuCoresBadge.textContent = Number.isFinite(coreCount) && coreCount > 0
      ? I18n.t('monitor.cores', { n: fmtNumber(coreCount) })
      : '—';
    cpuRingValue.textContent = fmtPercent(cpuPct);
    cpuRingValue.classList.toggle('core-text-warn', cpuLevel === 'warn');
    cpuRingValue.classList.toggle('core-text-err', cpuLevel === 'err');
    ring(cpuRingCanvas, cpuPct, { color: ringColor(cpuLevel, 'accent'), size: 112 });
    if (coreList.length) {
      coresEl.replaceChildren(
        ...coreList.map((value, index) => {
          const pct = clampPercent(value);
          const level = levelFor(pct);
          return h(
            'div',
            { class: 'core-core' },
            h(
              'div',
              { class: 'core-core-head' },
              h('span', {}, I18n.t('monitor.core', { n: index })),
              h('span', { class: `mono${levelTextClass(level)}` }, fmtPercent(pct))
            ),
            usageBar(pct, level)
          );
        })
      );
    } else {
      coresEl.replaceChildren(emptyState(I18n.t('common.empty')));
    }

    // Memory + swap
    const memPct = clampPercent(memory.percent);
    const memLevel = levelFor(memPct);
    memRingValue.textContent = fmtPercent(memPct);
    memRingValue.classList.toggle('core-text-warn', memLevel === 'warn');
    memRingValue.classList.toggle('core-text-err', memLevel === 'err');
    ring(memRingCanvas, memPct, { color: ringColor(memLevel, 'info'), size: 112 });
    memUsedVal.textContent = `${fmtBytes(memory.used)} / ${fmtBytes(memory.total)}`;
    memAvailVal.textContent = fmtBytes(memory.available);
    const swapTotal = Number(swap.total);
    if (Number.isFinite(swapTotal) && swapTotal > 0) {
      const swapPct = clampPercent(swap.percent);
      swapVal.textContent = `${fmtPercent(swapPct)} · ${fmtBytes(swap.used)} / ${fmtBytes(swap.total)}`;
      swapBarSlot.replaceChildren(usageBar(swapPct, levelFor(swapPct)));
    } else {
      swapVal.textContent = I18n.t('monitor.swapNone');
      swapBarSlot.replaceChildren();
    }

    // System load + uptime
    const loadValues = normalizeLoad(snap.load);
    loadVals.forEach((node, index) => {
      const value = loadValues[index];
      node.textContent = value === null || value === undefined ? '—' : fmtNumber(value, 2);
    });
    uptimeVal.textContent = fmtDuration(snap.uptime);
    hostnameVal.textContent = host.hostname || '—';
    const osLabel = String(host.os_label || host.os || '');
    osVal.textContent = [osLabel, host.version].filter(Boolean).join(' ') || '—';

    // Disks + I/O
    diskReadVal.textContent = fmtSpeed(diskIo.read_bps);
    diskWriteVal.textContent = fmtSpeed(diskIo.write_bps);
    diskSub.textContent = disks.length ? I18n.t('monitor.diskCount', { n: fmtNumber(disks.length) }) : '';
    if (disks.length) {
      diskList.replaceChildren(...disks.map((disk) => diskItem(disk, 'monitor.diskDetail')));
    } else {
      diskList.replaceChildren(emptyState(I18n.t('monitor.noDisks')));
    }

    // Network interfaces
    netSummary.textContent = I18n.t('monitor.netSummary', {
      rx: fmtSpeed(network.rx_bps),
      tx: fmtSpeed(network.tx_bps),
    });
    if (interfaces.length) {
      ifaceBody.replaceChildren(
        ...interfaces.map((iface) =>
          h(
            'tr',
            {},
            h('td', {}, h('div', { class: 'core-iface-name mono', title: String(iface.name || '') }, String(iface.name || '—'))),
            h('td', { class: 'num' }, fmtSpeed(iface.rx_bps)),
            h('td', { class: 'num' }, fmtSpeed(iface.tx_bps)),
            h('td', { class: 'num muted' }, fmtBytes(iface.rx_total)),
            h('td', { class: 'num muted' }, fmtBytes(iface.tx_total))
          )
        )
      );
    } else {
      ifaceBody.replaceChildren(
        h('tr', { class: 'core-empty-row' }, h('td', { colspan: 5 }, emptyState(I18n.t('monitor.noIfaces'))))
      );
    }

    // History charts
    const cpuHist = Array.isArray(history.cpu) ? history.cpu : [];
    const memHist = Array.isArray(history.mem) ? history.mem : [];
    const rxHist = Array.isArray(history.rx) ? history.rx : [];
    const txHist = Array.isArray(history.tx) ? history.tx : [];
    const drHist = Array.isArray(history.disk_r) ? history.disk_r : [];
    const dwHist = Array.isArray(history.disk_w) ? history.disk_w : [];
    const sampleCount = Array.isArray(history.ts)
      ? history.ts.length
      : Math.max(cpuHist.length, memHist.length);
    samplesSub.textContent = sampleCount > 0 ? I18n.t('monitor.samples', { n: fmtNumber(sampleCount) }) : I18n.t('monitor.waiting');

    hCpuVal.textContent = fmtPercent(cpuPct);
    hMemVal.textContent = fmtPercent(memPct);
    hRxVal.textContent = fmtSpeed(network.rx_bps);
    hTxVal.textContent = fmtSpeed(network.tx_bps);
    hDrVal.textContent = fmtSpeed(diskIo.read_bps);
    hDwVal.textContent = fmtSpeed(diskIo.write_bps);

    sparkline(hCpuCanvas, cpuHist, { color: colors.accent, min: 0, max: 100 });
    sparkline(hMemCanvas, memHist, { color: colors.info, min: 0, max: 100 });

    const netMax = maxOfSeries(rxHist, txHist);
    const netOpts = netMax > 0 ? { min: 0, max: netMax } : { min: 0 };
    sparkline(hRxCanvas, rxHist, { color: colors.info, ...netOpts });
    sparkline(hTxCanvas, txHist, { color: colors.accent, ...netOpts });

    const diskMax = maxOfSeries(drHist, dwHist);
    const diskOpts = diskMax > 0 ? { min: 0, max: diskMax } : { min: 0 };
    sparkline(hDrCanvas, drHist, { color: colors.ok, ...diskOpts });
    sparkline(hDwCanvas, dwHist, { color: colors.warn, ...diskOpts });

    live.set(
      I18n.t('monitor.sampledAt', {
        time: fmtTime(snap.ts || Date.now(), { timeOnly: true }),
      })
    );
  }

  async function load() {
    if (disposed) return;
    try {
      const snap = await api.get('/api/stats');
      if (disposed) return;
      lastSnap = snap;
      body.hidden = false;
      errorSlot.replaceChildren();
      live.setState('live');
      paint(snap);
    } catch (err) {
      if (disposed) return;
      live.setState('error');
      errorSlot.replaceChildren(errorBlock(errorText(err, 'monitor.loadError'), () => poller.now()));
      if (!lastSnap) body.hidden = true;
    }
  }

  const poller = createPoller(load, () => Math.max(1000, Number(intervalSelect.value || 2) * 1000));
  intervalSelect.addEventListener('change', () => {
    poller.restart(false);
  });
  headRight.appendChild(
    h(
      'label',
      { class: 'core-inline-field' },
      h('span', { class: 'core-inline-label' }, I18n.t('common.refreshInterval')),
      intervalSelect
    )
  );
  headRight.appendChild(refreshButton(() => poller.now()));

  const relay = createResizeRelay();
  relay.add(() => {
    if (!disposed && lastSnap) paint(lastSnap);
  });

  el.appendChild(root);
  poller.start(true);

  return () => {
    disposed = true;
    poller.stop();
    relay.dispose();
    root.remove();
  };
}

// ---------------------------------------------------------------------------
// Processes
// ---------------------------------------------------------------------------

function mountProcesses(el) {
  let disposed = false;
  let loaded = false;
  let caps = null;
  let lastList = [];
  let fetchSeq = 0;

  const live = liveIndicator();
  const errorSlot = h('div', { class: 'core-slot' });
  const capSlot = h('div', { class: 'core-slot' });
  const headRight = h('div', { class: 'core-head-right' }, live.el);

  const searchInput = h('input', {
    class: 'input core-search-input',
    type: 'search',
    placeholder: I18n.t('processes.searchPlaceholder'),
    'aria-label': I18n.t('common.search'),
    autocomplete: 'off',
    autocapitalize: 'off',
    spellcheck: 'false',
  });
  const searchWrap = h(
    'div',
    { class: 'core-search' },
    h('span', { class: 'core-search-icon' }, icon('search', 16)),
    searchInput
  );
  const sortSelect = h(
    'select',
    { class: 'select core-sort-select', 'aria-label': I18n.t('processes.sort') },
    h('option', { value: 'cpu' }, I18n.t('processes.sortCpu')),
    h('option', { value: 'mem' }, I18n.t('processes.sortMem')),
    h('option', { value: 'pid' }, I18n.t('processes.sortPid')),
    h('option', { value: 'name' }, I18n.t('processes.sortName'))
  );
  const countEl = h('span', { class: 'core-count muted' });
  const autoBtn = h('button', {
    type: 'button',
    class: 'switch',
    role: 'switch',
    'aria-checked': 'true',
    'aria-label': I18n.t('processes.autoRefresh'),
    title: I18n.t('processes.autoRefresh'),
  });

  const toolbar = h(
    'div',
    { class: 'toolbar core-toolbar' },
    searchWrap,
    h(
      'label',
      { class: 'core-inline-field' },
      h('span', { class: 'core-inline-label' }, I18n.t('processes.sort')),
      sortSelect
    ),
    h('span', { class: 'spacer' }),
    countEl,
    h(
      'label',
      { class: 'core-inline-field core-switch-field' },
      h('span', { class: 'core-inline-label' }, I18n.t('processes.autoRefresh')),
      autoBtn
    )
  );

  const rows = h('tbody');
  const table = h(
    'table',
    { class: 'data core-proc-table' },
    h(
      'thead',
      {},
      h(
        'tr',
        {},
        h('th', { class: 'num' }, I18n.t('processes.pid')),
        h('th', {}, I18n.t('common.name')),
        h('th', {}, I18n.t('processes.user')),
        h('th', { class: 'num' }, I18n.t('processes.cpuPct')),
        h('th', { class: 'num' }, I18n.t('processes.memPct')),
        h('th', { class: 'num' }, I18n.t('processes.rss')),
        h('th', {}, I18n.t('common.status')),
        h('th', {}, I18n.t('processes.cmdline')),
        h('th', { class: 'actions' }, I18n.t('common.actions'))
      )
    ),
    rows
  );
  const tableWrap = h('div', { class: 'table-wrap core-table-wrap', hidden: true }, table);
  const stateSlot = h('div', { class: 'core-state-box' }, spinner(I18n.t('common.loading')));

  const root = h(
    'section',
    { class: 'page core-page core-processes' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.processes')),
        h('p', { class: 'page-desc' }, I18n.t('processes.desc'))
      ),
      headRight
    ),
    errorSlot,
    capSlot,
    toolbar,
    stateSlot,
    tableWrap
  );

  // ---- render -------------------------------------------------------------
  function autoEnabled() {
    return autoBtn.getAttribute('aria-checked') === 'true';
  }

  function markUpdated() {
    const base = I18n.t('processes.updatedAt', { time: fmtTime(Date.now(), { timeOnly: true }) });
    live.set(autoEnabled() ? base : `${base} · ${I18n.t('processes.paused')}`);
  }

  function buildRow(proc) {
    const status = processStatusInfo(proc.status);
    const statusBadge = badge(status.key ? I18n.t(status.key) : status.raw || '—', status.kind);
    const cpu = Number(proc.cpu_percent);
    const mem = Number(proc.mem_percent);
    const name = String(proc.name || '—');
    const user = String(proc.user || '—');
    const cmdline = String(proc.cmdline || '');
    const pidText = Number.isFinite(Number(proc.pid)) ? String(proc.pid) : '—';
    const killBtn = h(
      'button',
      {
        type: 'button',
        class: 'btn btn-sm btn-ghost core-kill-btn',
        title: I18n.t('processes.kill'),
        onclick: () => {
          killProcess(proc, killBtn);
        },
      },
      icon('stop', 14),
      h('span', {}, I18n.t('processes.kill'))
    );
    if (caps && caps.processes && caps.processes.available === false) killBtn.disabled = true;
    return h(
      'tr',
      {},
      h('td', { class: 'num' }, pidText),
      h('td', {}, h('div', { class: 'core-name-cell', title: name }, name)),
      h('td', {}, h('div', { class: 'core-name-cell core-user-cell muted', title: user }, user)),
      h('td', { class: `num${levelTextClass(levelFor(cpu, 70, 90))}` }, fmtPercent(cpu, 1)),
      h('td', { class: `num${levelTextClass(levelFor(mem, 70, 90))}` }, fmtPercent(mem, 1)),
      h('td', { class: 'num muted' }, fmtBytes(proc.mem_rss)),
      h('td', {}, statusBadge),
      h('td', { class: 'core-cmdline' }, h('div', { class: 'core-cmdline-text mono', title: cmdline }, cmdline || '—')),
      h('td', { class: 'actions core-row-actions' }, killBtn)
    );
  }

  function paintList(list) {
    lastList = Array.isArray(list) ? list : [];
    if (lastList.length === 0) {
      rows.replaceChildren(
        h('tr', { class: 'core-empty-row' }, h('td', { colspan: 9 }, emptyState(I18n.t('processes.empty'))))
      );
    } else {
      rows.replaceChildren(...lastList.map(buildRow));
    }
    countEl.textContent = I18n.t('processes.count', { n: fmtNumber(lastList.length) });
  }

  async function load() {
    if (disposed) return;
    const seq = ++fetchSeq;
    try {
      const q = buildQuery({
        query: searchInput.value,
        sort: sortSelect.value,
        limit: 200,
      });
      const list = await api.get(`/api/processes${q}`);
      if (disposed || seq !== fetchSeq) return;
      loaded = true;
      errorSlot.replaceChildren();
      stateSlot.replaceChildren();
      stateSlot.hidden = true;
      tableWrap.hidden = false;
      live.setState(autoEnabled() ? 'live' : 'paused');
      paintList(list);
      markUpdated();
    } catch (err) {
      if (disposed || seq !== fetchSeq) return;
      live.setState('error');
      errorSlot.replaceChildren(errorBlock(errorText(err, 'processes.loadError'), () => auto.refreshNow()));
      if (!loaded) {
        stateSlot.replaceChildren();
        stateSlot.hidden = true;
        tableWrap.hidden = true;
      }
    }
  }

  async function killProcess(proc, btn) {
    const name = String(proc.name || proc.pid || '?');
    const pidNum = Number(proc.pid);
    const ok = await confirmDialog({
      title: I18n.t('processes.killTitle'),
      message: I18n.t('processes.killConfirm', { name, pid: proc.pid }),
      confirmText: I18n.t('processes.kill'),
      danger: true,
    });
    if (!ok || disposed) return;
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-loading');
    }
    try {
      await api.post('/api/processes/kill', {
        pid: Number.isFinite(pidNum) ? Math.trunc(pidNum) : proc.pid,
        force: true,
      });
      if (disposed) return;
      toast(I18n.t('processes.killDone', { name, pid: proc.pid }), 'success');
      await auto.refreshNow();
    } catch (err) {
      if (disposed) return;
      toast(errorText(err, 'processes.killFailed'), 'error');
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.classList.remove('is-loading');
      }
    }
  }

  async function loadCaps() {
    try {
      const result = await api.get('/api/capabilities');
      if (disposed) return;
      caps = result && typeof result === 'object' ? result : {};
      const cap = caps.processes;
      if (cap && cap.available === false) {
        const reason = String(cap.reason || '');
        let text = I18n.t('banner.unavailable');
        if (reason === 'needs_admin') text = I18n.t('processes.reasonNeedsAdmin');
        else if (reason === 'unsupported') text = I18n.t('processes.reasonUnsupported');
        capSlot.replaceChildren(banner(text, 'warn'));
        if (loaded) paintList(lastList);
      }
    } catch {
      /* capability probe is best-effort */
    }
  }

  // ---- events -------------------------------------------------------------
  const auto = createAutoRefresher(load, () => 3000);
  headRight.appendChild(refreshButton(() => auto.refreshNow()));

  const debouncedSearch = debounce(() => {
    auto.refreshNow();
  }, 300);
  searchInput.addEventListener('input', debouncedSearch);
  searchInput.addEventListener('search', () => {
    debouncedSearch.cancel();
    auto.refreshNow();
  });
  sortSelect.addEventListener('change', () => {
    auto.refreshNow();
  });
  autoBtn.addEventListener('click', () => {
    const next = !autoEnabled();
    autoBtn.setAttribute('aria-checked', next ? 'true' : 'false');
    if (next) {
      auto.startAuto();
    } else {
      auto.stopAuto();
      live.setState('paused');
    }
    markUpdated();
  });

  el.appendChild(root);
  auto.startAuto();
  loadCaps();

  return () => {
    disposed = true;
    auto.dispose();
    debouncedSearch.cancel();
    root.remove();
  };
}

// ---------------------------------------------------------------------------
// Services
// ---------------------------------------------------------------------------

function mountServices(el) {
  let disposed = false;
  let loaded = false;
  let lastList = [];
  let capState = null;
  let refreshBtn = null;
  let fetchSeq = 0;

  const live = liveIndicator();
  const errorSlot = h('div', { class: 'core-slot' });
  const capSlot = h('div', { class: 'core-slot' });
  const headRight = h('div', { class: 'core-head-right' }, live.el);

  const searchInput = h('input', {
    class: 'input core-search-input',
    type: 'search',
    placeholder: I18n.t('services.searchPlaceholder'),
    'aria-label': I18n.t('common.search'),
    autocomplete: 'off',
    autocapitalize: 'off',
    spellcheck: 'false',
  });
  const searchWrap = h(
    'div',
    { class: 'core-search' },
    h('span', { class: 'core-search-icon' }, icon('search', 16)),
    searchInput
  );
  const countEl = h('span', { class: 'core-count muted' });
  const toolbar = h('div', { class: 'toolbar core-toolbar' }, searchWrap, h('span', { class: 'spacer' }), countEl);

  const rows = h('tbody');
  const table = h(
    'table',
    { class: 'data core-svc-table' },
    h(
      'thead',
      {},
      h(
        'tr',
        {},
        h('th', {}, I18n.t('services.service')),
        h('th', {}, I18n.t('common.status')),
        h('th', {}, I18n.t('services.startType')),
        h('th', {}, I18n.t('services.description')),
        h('th', { class: 'actions' }, I18n.t('common.actions'))
      )
    ),
    rows
  );
  const tableWrap = h('div', { class: 'table-wrap core-table-wrap', hidden: true }, table);
  const stateSlot = h('div', { class: 'core-state-box' }, spinner(I18n.t('common.loading')));

  const root = h(
    'section',
    { class: 'page core-page core-services' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.services')),
        h('p', { class: 'page-desc' }, I18n.t('services.desc'))
      ),
      headRight
    ),
    errorSlot,
    capSlot,
    toolbar,
    stateSlot,
    tableWrap
  );

  // ---- render -------------------------------------------------------------
  function buildRow(svc) {
    const statusRaw = String(svc.status || 'other').toLowerCase();
    const statusBadge = badge(I18n.t(serviceStatusKey(statusRaw)), serviceStatusKind(statusRaw));
    const startRaw = String(svc.start_type || '');
    const startKey = serviceStartTypeKey(startRaw);
    const startLabel = startKey ? I18n.t(startKey) : startRaw || '—';
    const name = String(svc.name || '—');
    const display = String(svc.display_name || '');
    const desc = String(svc.description || '');
    const actions = serviceActionsFor(svc);
    const actionBtns = actions.map((action) => {
      const meta = serviceActionMeta(action);
      const btn = h(
        'button',
        {
          type: 'button',
          class: `btn btn-sm${action === 'enable' || action === 'disable' ? ' btn-ghost' : ''} core-svc-btn`,
          title: I18n.t(meta.label),
          onclick: () => {
            runAction(svc, action, btn);
          },
        },
        icon(meta.icon, 14),
        h('span', {}, I18n.t(meta.label))
      );
      return btn;
    });
    return h(
      'tr',
      {},
      h(
        'td',
        {},
        h('div', { class: 'core-name-cell core-svc-name', title: name }, name),
        display && display !== name ? h('div', { class: 'core-cell-sub muted', title: display }, display) : null
      ),
      h('td', {}, statusBadge),
      h('td', {}, h('span', { class: 'core-svc-type' }, startLabel)),
      h('td', { class: 'core-desc-cell' }, h('div', { class: 'core-desc-text muted', title: desc }, desc || '—')),
      h('td', { class: 'actions core-svc-actions' }, actionBtns)
    );
  }

  function paintList(list) {
    lastList = Array.isArray(list) ? list : [];
    if (lastList.length === 0) {
      rows.replaceChildren(
        h('tr', { class: 'core-empty-row' }, h('td', { colspan: 5 }, emptyState(I18n.t('services.empty'))))
      );
    } else {
      rows.replaceChildren(...lastList.map(buildRow));
    }
    countEl.textContent = I18n.t('services.count', { n: fmtNumber(lastList.length) });
  }

  async function load() {
    if (disposed) return;
    if (capState && capState.available === false) return;
    const seq = ++fetchSeq;
    try {
      const q = buildQuery({ query: searchInput.value });
      const list = await api.get(`/api/services${q}`);
      if (disposed || seq !== fetchSeq) return;
      loaded = true;
      errorSlot.replaceChildren();
      stateSlot.replaceChildren();
      stateSlot.hidden = true;
      tableWrap.hidden = false;
      live.setState('live');
      paintList(list);
      live.set(I18n.t('services.updatedAt', { time: fmtTime(Date.now(), { timeOnly: true }) }));
    } catch (err) {
      if (disposed || seq !== fetchSeq) return;
      live.setState('error');
      errorSlot.replaceChildren(errorBlock(errorText(err, 'services.loadError'), () => load()));
      if (!loaded) {
        stateSlot.replaceChildren();
        stateSlot.hidden = true;
        tableWrap.hidden = true;
      }
    }
  }

  async function runAction(svc, action, btn) {
    const meta = serviceActionMeta(action);
    const label = I18n.t(meta.label);
    const display = String(svc.display_name || svc.name || '');
    const ok = await confirmDialog({
      title: I18n.t('services.confirmTitle'),
      message: I18n.t(serviceConfirmKey(action), { name: display }),
      confirmText: label,
      danger: meta.danger,
    });
    if (!ok || disposed) return;
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-loading');
    }
    try {
      await api.post('/api/services/action', { name: svc.name, action });
      if (disposed) return;
      toast(I18n.t('services.actionDone', { name: display, action: label }), 'success');
      await load();
    } catch (err) {
      if (disposed) return;
      toast(errorText(err, 'services.actionFailed'), 'error');
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.classList.remove('is-loading');
      }
    }
  }

  async function checkCapabilities() {
    let cap = null;
    try {
      const result = await api.get('/api/capabilities');
      if (disposed) return false;
      cap = result && result.services && typeof result.services === 'object' ? result.services : null;
    } catch {
      cap = null;
    }
    capState = cap;
    if (cap && cap.available === false) {
      const reason = String(cap.reason || '');
      let text = I18n.t('services.unavailable');
      if (reason === 'needs_admin') text = I18n.t('services.reasonNeedsAdmin');
      else if (reason === 'not_installed') text = I18n.t('services.reasonNotInstalled');
      else if (reason === 'unsupported') text = I18n.t('services.reasonUnsupported');
      capSlot.replaceChildren(banner(text, 'warn'));
      stateSlot.replaceChildren(emptyState(I18n.t('services.unavailable')));
      stateSlot.hidden = false;
      tableWrap.hidden = true;
      live.el.hidden = true;
      live.setState('paused');
      if (refreshBtn) refreshBtn.disabled = true;
      return false;
    }
    if (refreshBtn) refreshBtn.disabled = false;
    return true;
  }

  // ---- events -------------------------------------------------------------
  refreshBtn = refreshButton(() => load());
  headRight.appendChild(refreshBtn);

  const debouncedSearch = debounce(() => {
    load();
  }, 300);
  searchInput.addEventListener('input', debouncedSearch);
  searchInput.addEventListener('search', () => {
    debouncedSearch.cancel();
    load();
  });

  el.appendChild(root);
  (async () => {
    const available = await checkCapabilities();
    if (disposed) return;
    if (available) await load();
  })();

  return () => {
    disposed = true;
    debouncedSearch.cancel();
    root.remove();
  };
}

// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------

function mountLogs(el) {
  let disposed = false;
  let sources = [];
  let loaded = false;
  let truncatedShown = false;
  let requestSeq = 0;
  let pendingReset = false;

  const live = liveIndicator();
  const errorSlot = h('div', { class: 'core-slot' });
  const headRight = h('div', { class: 'core-head-right' }, live.el);

  const autoBtn = h('button', {
    type: 'button',
    class: 'switch',
    role: 'switch',
    'aria-checked': 'true',
    'aria-label': I18n.t('logs.autoRefresh'),
    title: I18n.t('logs.refreshHint'),
  });

  const sourceSelect = h(
    'select',
    { class: 'select', 'aria-label': I18n.t('logs.source'), disabled: true },
    h('option', { value: '' }, I18n.t('common.loading'))
  );
  const levelSelect = h(
    'select',
    { class: 'select', 'aria-label': I18n.t('logs.level') },
    h('option', { value: '' }, I18n.t('logs.levelAll')),
    h('option', { value: 'error' }, I18n.t('logs.levelError')),
    h('option', { value: 'warning' }, I18n.t('logs.levelWarning')),
    h('option', { value: 'info' }, I18n.t('logs.levelInfo'))
  );
  const linesSelect = h(
    'select',
    { class: 'select', 'aria-label': I18n.t('logs.lines') },
    [50, 100, 200, 500].map((n) => h('option', { value: String(n) }, String(n)))
  );
  linesSelect.value = '200';
  const keywordInput = h('input', {
    class: 'input',
    type: 'search',
    placeholder: I18n.t('logs.keywordPlaceholder'),
    'aria-label': I18n.t('logs.keyword'),
    autocomplete: 'off',
    autocapitalize: 'off',
    spellcheck: 'false',
  });

  const bar = h(
    'div',
    { class: 'card core-logs-bar' },
    h(
      'div',
      { class: 'core-logs-fields' },
      h(
        'label',
        { class: 'field core-logs-source' },
        h('span', { class: 'field-label' }, I18n.t('logs.source')),
        sourceSelect
      ),
      h(
        'label',
        { class: 'field core-logs-level' },
        h('span', { class: 'field-label' }, I18n.t('logs.level')),
        levelSelect
      ),
      h(
        'label',
        { class: 'field core-logs-lines' },
        h('span', { class: 'field-label' }, I18n.t('logs.lines')),
        linesSelect
      ),
      h(
        'label',
        { class: 'field core-logs-keyword' },
        h('span', { class: 'field-label' }, I18n.t('logs.keyword')),
        keywordInput
      )
    )
  );

  const summaryEl = h('div', { class: 'card-sub' });
  const truncatedSlot = h('div', { class: 'core-slot core-logs-truncated' });
  const output = h('pre', {
    class: 'core-log-output mono',
    tabindex: '0',
    hidden: true,
    'aria-label': I18n.t('logs.output'),
  });
  const stateSlot = h('div', { class: 'core-state-box' }, spinner(I18n.t('common.loading')));
  const outputWrap = h('div', { class: 'core-log-wrap' }, output, stateSlot);
  const outputCard = h(
    'div',
    { class: 'card core-logs-card' },
    h(
      'div',
      { class: 'card-head' },
      h('div', {}, h('div', { class: 'card-title' }, I18n.t('logs.output')), summaryEl)
    ),
    truncatedSlot,
    outputWrap
  );

  const root = h(
    'section',
    { class: 'page core-page core-logs' },
    h(
      'div',
      { class: 'page-head' },
      h(
        'div',
        {},
        h('h2', {}, I18n.t('nav.logs')),
        h('p', { class: 'page-desc' }, I18n.t('logs.desc'))
      ),
      headRight
    ),
    errorSlot,
    bar,
    outputCard
  );

  // ---- state helpers ------------------------------------------------------
  function autoEnabled() {
    return autoBtn.getAttribute('aria-checked') === 'true';
  }

  function setError(message) {
    if (!message) {
      errorSlot.replaceChildren();
      return;
    }
    errorSlot.replaceChildren(errorBlock(message, () => autoRef.refreshNow()));
  }

  function setState(node) {
    stateSlot.replaceChildren();
    if (node) {
      stateSlot.appendChild(node);
      stateSlot.hidden = false;
    } else {
      stateSlot.hidden = true;
    }
  }

  function markUpdated() {
    const base = I18n.t('logs.updatedAt', { time: fmtTime(Date.now(), { timeOnly: true }) });
    live.set(autoEnabled() ? base : `${base} · ${I18n.t('logs.paused')}`);
  }

  function currentSourceName() {
    const id = sourceSelect.value;
    const found = sources.find((item) => String(item.id) === id);
    return found ? String(found.name || found.id) : id;
  }

  function readParams() {
    return {
      source: sourceSelect.value || '',
      limit: linesSelect.value || '200',
      query: keywordInput.value,
      level: levelSelect.value || '',
    };
  }

  function updateTruncated(truncated) {
    if (truncated === truncatedShown) return;
    truncatedShown = truncated;
    if (truncated) truncatedSlot.replaceChildren(banner(I18n.t('logs.truncatedHint'), 'info'));
    else truncatedSlot.replaceChildren();
  }

  function paintLines(lines, { resetScroll = false } = {}) {
    const wasHidden = output.hidden;
    const prevTop = output.scrollTop;
    const nearBottom =
      resetScroll || wasHidden || output.scrollHeight - output.scrollTop - output.clientHeight < 48;
    output.textContent = lines.join('\n');
    if (lines.length === 0) {
      output.hidden = true;
      setState(emptyState(I18n.t('logs.empty')));
      return;
    }
    output.hidden = false;
    setState(null);
    // Keep the newest lines visible when following the tail; preserve the
    // reading position when the user has scrolled up.
    if (nearBottom) output.scrollTop = output.scrollHeight;
    else output.scrollTop = prevTop;
  }

  async function refreshLogs({ reset = false } = {}) {
    if (disposed) return;
    const params = readParams();
    if (!params.source) return;
    if (reset) {
      loaded = false;
      setError(null);
      summaryEl.textContent = '';
      truncatedSlot.replaceChildren();
      truncatedShown = false;
      output.hidden = true;
      output.textContent = '';
      setState(spinner(I18n.t('logs.loading')));
    }
    const seq = ++requestSeq;
    try {
      const data = await api.get(`/api/logs/read${buildQuery(params)}`);
      if (disposed || seq !== requestSeq) return;
      const lines = data && Array.isArray(data.lines) ? data.lines.map((line) => String(line)) : [];
      loaded = true;
      setError(null);
      live.setState(autoEnabled() ? 'live' : 'paused');
      markUpdated();
      paintLines(lines, { resetScroll: reset });
      updateTruncated(Boolean(data && data.truncated));
      const sourceName = currentSourceName();
      summaryEl.textContent = `${sourceName ? `${sourceName} · ` : ''}${I18n.t('logs.lineCount', { n: fmtNumber(lines.length) })}`;
    } catch (err) {
      if (disposed || seq !== requestSeq) return;
      live.setState('error');
      if (!loaded) {
        output.hidden = true;
        setState(errorBlock(errorText(err, 'logs.loadError'), () => autoRef.refreshNow()));
      } else {
        setError(errorText(err, 'logs.loadError'));
      }
    }
  }

  async function loadSources() {
    setError(null);
    sourceSelect.disabled = true;
    sourceSelect.replaceChildren(h('option', { value: '' }, I18n.t('common.loading')));
    output.hidden = true;
    output.textContent = '';
    summaryEl.textContent = '';
    setState(spinner(I18n.t('common.loading')));
    try {
      const list = await api.get('/api/logs/sources');
      if (disposed) return;
      sources = Array.isArray(list)
        ? list.filter((item) => item && typeof item === 'object' && item.id !== null && item.id !== undefined && item.id !== '')
        : [];
      if (sources.length === 0) {
        sourceSelect.replaceChildren(h('option', { value: '' }, I18n.t('common.empty')));
        live.setState('paused');
        setState(emptyState(I18n.t('logs.noSources')));
        return;
      }
      sourceSelect.replaceChildren(
        ...sources.map((item) => h('option', { value: String(item.id) }, String(item.name || item.id)))
      );
      sourceSelect.disabled = false;
      sourceSelect.value = String(sources[0].id);
      await refreshLogs({ reset: true });
      if (disposed) return;
      if (autoEnabled()) autoRef.startScheduled();
    } catch (err) {
      if (disposed) return;
      live.setState('error');
      sourceSelect.replaceChildren(h('option', { value: '' }, I18n.t('common.empty')));
      setState(errorBlock(errorText(err, 'logs.sourcesError'), () => loadSources()));
    }
  }

  // ---- events -------------------------------------------------------------
  async function pollTask() {
    const reset = pendingReset;
    pendingReset = false;
    await refreshLogs({ reset });
  }
  const autoRef = createAutoRefresher(pollTask, () => 5000);

  headRight.appendChild(
    h(
      'label',
      { class: 'core-inline-field core-switch-field' },
      h('span', { class: 'core-inline-label' }, I18n.t('logs.autoRefresh')),
      autoBtn
    )
  );
  headRight.appendChild(refreshButton(() => autoRef.refreshNow()));

  autoBtn.addEventListener('click', () => {
    const next = !autoEnabled();
    autoBtn.setAttribute('aria-checked', next ? 'true' : 'false');
    if (next) {
      if (sourceSelect.value) autoRef.startAuto();
    } else {
      autoRef.stopAuto();
      live.setState('paused');
      markUpdated();
    }
  });

  sourceSelect.addEventListener('change', () => {
    if (!sourceSelect.value) return;
    pendingReset = true;
    autoRef.refreshNow();
  });
  levelSelect.addEventListener('change', () => {
    autoRef.refreshNow();
  });
  linesSelect.addEventListener('change', () => {
    autoRef.refreshNow();
  });

  const debouncedKeyword = debounce(() => {
    autoRef.refreshNow();
  }, 350);
  keywordInput.addEventListener('input', debouncedKeyword);
  keywordInput.addEventListener('search', () => {
    debouncedKeyword.cancel();
    autoRef.refreshNow();
  });

  el.appendChild(root);
  loadSources();

  return () => {
    disposed = true;
    autoRef.dispose();
    debouncedKeyword.cancel();
    root.remove();
  };
}

// ---------------------------------------------------------------------------
// Page registry
// ---------------------------------------------------------------------------

export default {
  dashboard: definePage('dashboard', mountDashboard),
  monitor: definePage('monitor', mountMonitor),
  processes: definePage('processes', mountProcesses),
  services: definePage('services', mountServices),
  logs: definePage('logs', mountLogs),
};
