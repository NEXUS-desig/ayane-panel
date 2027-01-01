// App Store page (Task 3).
//
// Default export: { apps }; the page object is
//   { titleKey: 'nav.apps', mount(el, ctx), unmount() }
//
// Talks to the /api/apps/* routes:
//   GET  /api/apps/catalog        → { docker, native, custom, apps_root, docker_status, native_available, native_reason }
//   GET  /api/apps/installed      → { apps: [...] }
//   POST /api/apps/install        → { task_id }   (async; poll GET /api/apps/task?id=)
//   GET  /api/apps/task?id=       → { id, state: installing|done|error, log, error }
//   POST /api/apps/uninstall      → {}            ({ id, remove_data?, purge? })
//   POST /api/apps/action         → {}            ({ id, action: start|stop|restart })
//   GET  /api/apps/logs?id=&tail= → { id, lines }
//   POST /api/apps/custom         → { template }  (or the template itself)
//   POST /api/apps/custom/delete  → {}
//
// Per the shell contract, mount clears nothing (the shell does) and appends a
// `.page` root; unmount cancels in-flight work, polling, timers and modals.

import { I18n } from '../i18n.js';
import { api, ApiError } from '../api.js';
import {
  h,
  icon,
  toast,
  modal,
  fmtTime,
  banner,
  emptyState,
  spinner,
  badge,
} from '../ui.js';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const CATEGORY_ORDER = [
  'monitor',
  'network',
  'tools',
  'security',
  'storage',
  'dev',
  'media',
  'database',
  'web',
  'custom',
];

const IMAGE_RE = /^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$/;
const ENV_KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

function ensurePageCss(filename) {
  try {
    const href = `/static/css/${filename}`;
    if (document.querySelector(`link[href="${href}"]`)) return;
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = href;
    link.dataset.ayanePageCss = filename;
    document.head.appendChild(link);
  } catch {
    /* non-browser / head unavailable */
  }
}

function errText(err) {
  if (err instanceof ApiError) {
    const message = err.message ? String(err.message) : '';
    if (message && message !== err.code) return message;
    return I18n.t(err.code || 'err.unknown');
  }
  if (err && err.message) {
    const message = String(err.message);
    if (err.code && message === err.code) return I18n.t(err.code);
    return message;
  }
  return I18n.t('err.unknown');
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function asObject(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

/** Pick the current UI language from a {zh,en,ja} string map (or a plain string). */
function pickLang(value) {
  if (typeof value === 'string') return value;
  if (value && typeof value === 'object') {
    const picked = value[I18n.lang] || value.zh || value.en || value.ja;
    if (typeof picked === 'string') return picked;
  }
  return '';
}

function catLabel(cat) {
  const key = String(cat || '');
  if (CATEGORY_ORDER.includes(key)) return I18n.t(`apps.cat.${key}`);
  return key || '—';
}

function normalizeState(raw) {
  const s = String(raw || '').trim().toLowerCase();
  if (s === 'running' || s === 'active') return 'running';
  if (s === 'stopped' || s === 'exited' || s === 'inactive' || s === 'dead' || s === 'created') {
    return 'stopped';
  }
  return 'unknown';
}

function normalizeTemplate(raw, kindHint) {
  const tpl = asObject(raw);
  const kind =
    tpl.kind === 'native' || tpl.kind === 'docker' ? tpl.kind : kindHint === 'native' ? 'native' : 'docker';
  const custom = Boolean(tpl.custom) || kindHint === 'custom' || tpl.category === 'custom';
  const category =
    typeof tpl.category === 'string' && tpl.category
      ? tpl.category
      : custom
        ? 'custom'
        : 'tools';
  const id = tpl.id !== null && tpl.id !== undefined ? String(tpl.id) : '';
  const pairList = (list) =>
    asArray(list)
      .map((item) => (Array.isArray(item) ? { host: item[0], container: item[1] } : item))
      .filter((item) => item && typeof item === 'object' && !Array.isArray(item));
  const envList = Array.isArray(tpl.env)
    ? tpl.env
    : tpl.env && typeof tpl.env === 'object'
      ? Object.keys(tpl.env).map((key) => ({ key, value: tpl.env[key] }))
      : [];
  return {
    ...tpl,
    id,
    kind,
    custom,
    category,
    name: tpl.name ? String(tpl.name) : id,
    image: tpl.image ? String(tpl.image) : '',
    ports: pairList(tpl.ports),
    volumes: pairList(tpl.volumes),
    env: envList.filter((e) => e && typeof e === 'object'),
    packages: asArray(tpl.packages)
      .map((p) => String(p))
      .filter(Boolean),
    service: tpl.service ? String(tpl.service) : '',
    web: tpl.web && typeof tpl.web === 'object' ? tpl.web : null,
  };
}

function normalizeCatalog(raw) {
  const src = asObject(raw);
  const ds = asObject(src.docker_status);
  return {
    docker: asArray(src.docker).map((t) => normalizeTemplate(t, 'docker')),
    native: asArray(src.native).map((t) => normalizeTemplate(t, 'native')),
    custom: asArray(src.custom).map((t) => normalizeTemplate(t, 'custom')),
    apps_root: src.apps_root ? String(src.apps_root) : '',
    docker_status: {
      installed: Boolean(ds.installed),
      running: Boolean(ds.running),
      version: ds.version ? String(ds.version) : '',
    },
    native_available: Boolean(src.native_available),
    native_reason: typeof src.native_reason === 'string' ? src.native_reason : null,
  };
}

function normalizeInstalled(raw) {
  const src = asObject(raw);
  return asArray(src.apps)
    .map((item) => {
      const app = asObject(item);
      const kind = app.kind === 'native' ? 'native' : 'docker';
      const id =
        app.id !== null && app.id !== undefined && app.id !== ''
          ? String(app.id)
          : app.template_id
            ? String(app.template_id)
            : '';
      return {
        ...app,
        id,
        template_id: app.template_id ? String(app.template_id) : id,
        kind,
        name: app.name ? String(app.name) : id,
        state: normalizeState(app.state),
        installed_at: app.installed_at || null,
        ports: asArray(app.ports),
        web: app.web && typeof app.web === 'object' ? app.web : null,
      };
    })
    .filter((app) => app.id);
}

function descText(tpl) {
  return pickLang(tpl && tpl.desc);
}

/** Port display for catalog templates (fixed host for custom, default host for builtins). */
function templatePortText(rawPort) {
  if (rawPort === null || rawPort === undefined) return '';
  if (typeof rawPort === 'number' || typeof rawPort === 'string') return String(rawPort);
  const p = asObject(rawPort);
  const has = (v) => v !== null && v !== undefined && v !== '';
  if (has(p.host)) {
    return has(p.container) ? `${p.host}:${p.container}` : String(p.host);
  }
  if (has(p.default) && has(p.container)) return `${p.default}:${p.container}`;
  if (has(p.port)) return String(p.port);
  if (has(p.container)) return String(p.container);
  if (has(p.default)) return String(p.default);
  return '';
}

/** Port display for installed records: [{host, container}] or [{port}] or plain values. */
function installedPortText(rawPort, kind) {
  if (rawPort === null || rawPort === undefined) return '';
  if (typeof rawPort === 'number' || typeof rawPort === 'string') return String(rawPort);
  const p = asObject(rawPort);
  const has = (v) => v !== null && v !== undefined && v !== '';
  if (kind === 'native') {
    // Native records mirror the template port as {host, container} (both equal).
    if (has(p.host)) return String(p.host);
    if (has(p.port)) return String(p.port);
    if (has(p.container)) return String(p.container);
    return '';
  }
  if (has(p.host) && has(p.container)) return `${p.host}:${p.container}`;
  if (has(p.port)) return String(p.port);
  if (has(p.host)) return String(p.host);
  if (has(p.container)) return String(p.container);
  return '';
}

function kindBadge(kind) {
  return kind === 'native'
    ? badge(I18n.t('apps.kind.native'), 'info')
    : badge(I18n.t('apps.kind.docker'), 'info');
}

function stateBadge(state) {
  if (state === 'running') return badge(I18n.t('apps.state.running'), 'ok');
  if (state === 'stopped') return badge(I18n.t('apps.state.stopped'), 'muted');
  return badge(I18n.t('apps.state.unknown'), 'warn');
}

function dockerReady(cat) {
  const st = (cat && cat.docker_status) || {};
  return Boolean(st.installed && st.running);
}

function nativeReasonKey(cat) {
  const reason = cat && cat.native_reason;
  if (reason === 'unsupported' || reason === 'not_installed' || reason === 'needs_admin') {
    return `apps.native.reason.${reason}`;
  }
  return 'apps.native.unavailable';
}

/** null when the template can be installed now, else { short, full } reason strings. */
function installBlockReason(tpl, cat) {
  if (!cat || !tpl) return null;
  if (tpl.kind === 'native') {
    if (cat.native_available) return null;
    return {
      short: I18n.t('apps.native.unavailableShort'),
      full: I18n.t(nativeReasonKey(cat)),
    };
  }
  if (dockerReady(cat)) return null;
  const st = cat.docker_status || {};
  return {
    short: I18n.t(st.installed ? 'apps.docker.stoppedShort' : 'apps.docker.missingShort'),
    full: I18n.t(st.installed ? 'apps.docker.stopped' : 'apps.docker.missing'),
  };
}

/** Docker builtin templates with named ports/env/volume fields get the dynamic form. */
function hasDockerParams(tpl) {
  if (!tpl || tpl.kind !== 'docker' || tpl.custom) return false;
  const ports = tpl.ports.filter((p) => typeof p.name === 'string' && p.name);
  const env = tpl.env.filter((e) => typeof e.key === 'string' && e.key);
  const vols = tpl.volumes.filter((v) => typeof v.name === 'string' && v.name);
  return ports.length + env.length + vols.length > 0;
}

function metaRow(label, value) {
  return h(
    'div',
    { class: 'apps-meta-row' },
    h('span', { class: 'apps-meta-label' }, label),
    h('span', { class: 'apps-meta-value' }, value)
  );
}

function chipList(texts) {
  return h(
    'div',
    { class: 'apps-ports' },
    texts.map((text) => h('span', { class: 'apps-port-chip mono', title: text }, text))
  );
}

function makeErrBox() {
  const box = h('div', { class: 'form-error', role: 'alert', hidden: true });
  return {
    el: box,
    clear() {
      box.replaceChildren();
      box.hidden = true;
    },
    show(message) {
      box.replaceChildren(icon('warning', 16), h('span', {}, message));
      box.hidden = false;
    },
  };
}

// ---------------------------------------------------------------------------
// Custom app form parsers (client-side mirror of backend validation)
// ---------------------------------------------------------------------------

function parseNonEmptyLines(text) {
  return String(text === null || text === undefined ? '' : text)
    .split(/\r?\n/)
    .map((raw, index) => ({ line: raw.trim(), no: index + 1 }))
    .filter((entry) => entry.line !== '');
}

function parseCustomPorts(text) {
  const lines = parseNonEmptyLines(text);
  if (lines.length > 8) return { error: I18n.t('apps.custom.err.portCount') };
  const ports = [];
  for (const { line, no } of lines) {
    const match = line.match(/^(\d+)\s*:\s*(\d+)$/);
    if (!match) return { error: I18n.t('apps.custom.err.portLine', { line: no }) };
    const host = Number(match[1]);
    const container = Number(match[2]);
    if (
      !Number.isInteger(host) ||
      !Number.isInteger(container) ||
      host < 1 ||
      host > 65535 ||
      container < 1 ||
      container > 65535
    ) {
      return { error: I18n.t('apps.custom.err.portLine', { line: no }) };
    }
    ports.push({ host, container });
  }
  return { ports };
}

function parseCustomVolumes(text) {
  const lines = parseNonEmptyLines(text);
  if (lines.length > 8) return { error: I18n.t('apps.custom.err.volumeCount') };
  const volumes = [];
  for (const { line, no } of lines) {
    // Container paths are absolute ("/..."), so the last colon always separates
    // host from container — this also keeps Windows drive paths ("C:/x:/data") intact.
    const idx = line.lastIndexOf(':');
    if (idx < 0) return { error: I18n.t('apps.custom.err.volumeLine', { line: no }) };
    const host = line.slice(0, idx).trim();
    const container = line.slice(idx + 1).trim();
    if (!container.startsWith('/')) {
      return { error: I18n.t('apps.custom.err.volumeLine', { line: no }) };
    }
    if (host) {
      const posixAbs = host.startsWith('/');
      const driveAbs = /^[A-Za-z]:[\\/]/.test(host);
      if (!posixAbs && !driveAbs) {
        return { error: I18n.t('apps.custom.err.volumeLine', { line: no }) };
      }
      if (host === '/' || /^[A-Za-z]:[\\/]?$/.test(host)) {
        return { error: I18n.t('apps.custom.err.volumeLine', { line: no }) };
      }
    }
    volumes.push({ host, container });
  }
  return { volumes };
}

function parseCustomEnv(text) {
  const lines = parseNonEmptyLines(text);
  if (lines.length > 32) return { error: I18n.t('apps.custom.err.envCount') };
  const env = {};
  for (const { line, no } of lines) {
    const idx = line.indexOf('=');
    if (idx <= 0) return { error: I18n.t('apps.custom.err.envLine', { line: no }) };
    const key = line.slice(0, idx).trim();
    const value = line.slice(idx + 1);
    if (!ENV_KEY_RE.test(key)) return { error: I18n.t('apps.custom.err.envLine', { line: no }) };
    env[key] = value;
  }
  return { env };
}

// ---------------------------------------------------------------------------
// Page factory
// ---------------------------------------------------------------------------

function createAppsPage() {
  let alive = false;
  let seq = 0;
  let loading = false;
  let busyId = null;
  let catalog = null;
  let installed = [];
  let installedErr = null;
  let category = 'all';
  let query = '';

  let modalApi = null;
  let pollTimer = null;
  let pollSeq = 0;

  let root = null;
  let bannersSlot = null;
  let installedSlot = null;
  let catalogSlot = null;
  let refreshBtn = null;
  let customBtn = null;
  let updatedEl = null;
  let catalogRefs = null;

  // ---- shared bits ---------------------------------------------------------

  function stopPolling() {
    pollSeq += 1;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function closeModal() {
    stopPolling();
    const current = modalApi;
    modalApi = null;
    if (current) {
      try {
        current.close();
      } catch {
        /* ignore */
      }
    }
  }

  function setBusy(on) {
    const busy = Boolean(on);
    if (refreshBtn) {
      refreshBtn.disabled = busy;
      refreshBtn.classList.toggle('is-loading', busy);
    }
    if (root) root.setAttribute('aria-busy', busy ? 'true' : 'false');
  }

  function setUpdated() {
    if (updatedEl) {
      updatedEl.textContent = I18n.t('apps.updated', {
        time: fmtTime(new Date(), { timeOnly: true }),
      });
    }
  }

  function allTemplates() {
    if (!catalog) return [];
    return [...catalog.docker, ...catalog.native, ...catalog.custom];
  }

  function installedIdsSet() {
    const ids = new Set();
    for (const app of installed) {
      if (app.template_id) ids.add(app.template_id);
      if (app.id) ids.add(app.id);
    }
    return ids;
  }

  // ---- banners -------------------------------------------------------------

  function renderBanners() {
    if (!bannersSlot) return;
    const nodes = [];
    if (catalog) {
      const st = catalog.docker_status;
      if (!st.installed) nodes.push(banner(I18n.t('apps.docker.missing'), 'warn'));
      else if (!st.running) nodes.push(banner(I18n.t('apps.docker.stopped'), 'warn'));
      if (!catalog.native_available) nodes.push(banner(I18n.t(nativeReasonKey(catalog)), 'info'));
    }
    bannersSlot.replaceChildren(...nodes);
  }

  // ---- installed section -----------------------------------------------------

  function actionButton(iconName, labelKey, onClick, { danger = false, primary = false } = {}) {
    const label = I18n.t(labelKey);
    const cls = danger
      ? 'btn btn-ghost btn-sm apps-btn-danger'
      : primary
        ? 'btn btn-primary btn-sm'
        : 'btn btn-sm';
    return h(
      'button',
      {
        type: 'button',
        class: cls,
        title: label,
        'aria-label': label,
        onclick: onClick,
      },
      icon(iconName, 14),
      h('span', {}, label)
    );
  }

  function openApp(app) {
    const web = app && app.web;
    if (!web || web.port === null || web.port === undefined || web.port === '') return;
    const rawPath = web.path ? String(web.path) : '/';
    const path = rawPath.startsWith('/') ? rawPath : `/${rawPath}`;
    const url = `${location.protocol}//${location.hostname}:${web.port}${path}`;
    window.open(url, '_blank', 'noopener');
  }

  function renderInstalledCard(app) {
    const name = app.name || app.id;
    const busy = busyId !== null;
    const actions = [];
    if (app.web && app.web.port !== null && app.web.port !== undefined && app.web.port !== '') {
      actions.push(actionButton('external', 'apps.action.open', () => openApp(app), { primary: true }));
    }
    if (app.state === 'running') {
      actions.push(
        actionButton('stop', 'apps.action.stop', () => {
          runAction(app, 'stop');
        })
      );
      actions.push(
        actionButton('restart', 'apps.action.restart', () => {
          runAction(app, 'restart');
        })
      );
    } else {
      actions.push(
        actionButton('play', 'apps.action.start', () => {
          runAction(app, 'start');
        })
      );
    }
    actions.push(
      actionButton('logs', 'apps.action.logs', () => {
        openLogsModal(app);
      })
    );
    actions.push(
      actionButton(
        'trash',
        'apps.uninstall',
        () => {
          openUninstallModal(app);
        },
        { danger: true }
      )
    );
    for (const btn of actions) btn.disabled = busy;

    const meta = [];
    const portTexts = app.ports.map((p) => installedPortText(p, app.kind)).filter(Boolean);
    if (portTexts.length) meta.push(metaRow(I18n.t('apps.ports'), chipList(portTexts)));
    if (app.kind === 'native' && app.service) {
      meta.push(
        metaRow(I18n.t('apps.native.service'), h('span', { class: 'mono apps-spec' }, app.service))
      );
    }
    if (app.installed_at) {
      const when = fmtTime(app.installed_at);
      if (when && when !== '—') {
        meta.push(h('span', { class: 'apps-inst-time muted' }, I18n.t('apps.installedAt', { time: when })));
      }
    }

    return h(
      'article',
      { class: 'card apps-inst-card', dataset: { id: app.id } },
      h(
        'div',
        { class: 'apps-inst-head' },
        h('span', { class: 'apps-inst-name', title: name }, name),
        h('div', { class: 'apps-inst-badges' }, kindBadge(app.kind), stateBadge(app.state))
      ),
      meta.length ? h('div', { class: 'apps-inst-meta' }, meta) : null,
      h('div', { class: 'apps-inst-actions' }, actions)
    );
  }

  function renderInstalled() {
    if (!installedSlot) return;
    const head = h(
      'div',
      { class: 'apps-section-head' },
      h(
        'div',
        { class: 'apps-section-title' },
        icon('store', 16),
        h('span', {}, I18n.t('apps.installed')),
        badge(String(installed.length), 'muted')
      )
    );
    let body;
    if (installedErr && installed.length === 0) {
      body = h(
        'div',
        { class: 'card apps-inline-error' },
        banner(errText(installedErr), 'err'),
        h(
          'div',
          { class: 'apps-error-actions' },
          h(
            'button',
            { type: 'button', class: 'btn btn-primary btn-sm', onclick: () => load({ silent: true }) },
            icon('refresh', 15),
            h('span', {}, I18n.t('common.retry'))
          )
        )
      );
    } else if (installed.length === 0) {
      body = h('div', { class: 'card apps-empty-card' }, emptyState(I18n.t('apps.installed.empty')));
    } else {
      body = h(
        'div',
        { class: 'apps-grid apps-installed-grid' },
        installed.map(renderInstalledCard)
      );
    }
    installedSlot.replaceChildren(head, body);
  }

  async function runAction(app, action) {
    if (!alive || busyId) return;
    const name = app.name || app.id;
    busyId = app.id;
    renderInstalled();
    let err = null;
    try {
      await api.post('/api/apps/action', { id: app.id, action });
    } catch (e) {
      err = e;
    }
    if (!alive) return;
    if (err) {
      busyId = null;
      toast(errText(err), 'error');
      renderInstalled();
      return;
    }
    toast(
      I18n.t('apps.actionDone', {
        action: I18n.t(`apps.action.${action}`),
        name,
      }),
      'success'
    );
    busyId = null;
    await load({ silent: true });
  }

  // ---- logs modal ------------------------------------------------------------

  function openLogsModal(app) {
    if (!alive) return;
    closeModal();
    const id = app.id;
    const name = app.name || id;
    let logAlive = true;
    let logSeq = 0;
    const wrap = h('div', { class: 'apps-log-wrap' });
    const pre = h('pre', { class: 'apps-log', tabindex: '0' });

    async function fetchLogs() {
      const my = ++logSeq;
      wrap.replaceChildren(spinner(I18n.t('apps.logs.loading')));
      let data = null;
      let err = null;
      try {
        data = await api.get(`/api/apps/logs?id=${encodeURIComponent(id)}&tail=200`);
      } catch (e) {
        err = e;
      }
      if (!logAlive || my !== logSeq) return;
      if (err) {
        wrap.replaceChildren(banner(errText(err), 'err'));
        return;
      }
      const lines = data && Array.isArray(data.lines) ? data.lines : [];
      if (!lines.length) {
        wrap.replaceChildren(emptyState(I18n.t('apps.logs.empty')));
        return;
      }
      pre.textContent = lines.map((line) => String(line)).join('\n');
      pre.scrollTop = pre.scrollHeight;
      wrap.replaceChildren(pre);
    }

    const m = modal({
      title: I18n.t('apps.logs.title', { name }),
      content: wrap,
      wide: true,
      actions: [
        { label: I18n.t('common.close'), onclick: (_ev, mm) => mm.close() },
        {
          label: I18n.t('apps.logs.refresh'),
          class: 'btn btn-primary',
          onclick: () => {
            fetchLogs();
          },
        },
      ],
      onClose: () => {
        logAlive = false;
        logSeq += 1;
        if (modalApi === m) modalApi = null;
      },
    });
    modalApi = m;
    fetchLogs();
  }

  // ---- uninstall modal -------------------------------------------------------

  function openUninstallModal(app) {
    if (!alive || busyId) return;
    closeModal();
    const id = app.id;
    const name = app.name || id;
    const isNative = app.kind === 'native';
    let submitting = false;
    let confirmBtn = null;
    const check = h('input', { type: 'checkbox', class: 'apps-check' });

    const content = h(
      'div',
      { class: 'apps-modal-form' },
      h('p', { class: 'apps-confirm-text' }, I18n.t('apps.uninstall.confirm', { name })),
      h(
        'label',
        { class: 'apps-check-row' },
        check,
        h('span', {}, I18n.t(isNative ? 'apps.uninstall.purge' : 'apps.uninstall.removeData'))
      ),
      h('div', { class: 'field-hint' }, I18n.t(isNative ? 'apps.uninstall.purgeHint' : 'apps.uninstall.removeDataHint'))
    );

    async function submit() {
      if (submitting || !alive) return;
      submitting = true;
      if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.classList.add('is-loading');
      }
      const body = { id };
      if (isNative) body.purge = Boolean(check.checked);
      else body.remove_data = Boolean(check.checked);
      let err = null;
      try {
        await api.post('/api/apps/uninstall', body);
      } catch (e) {
        err = e;
      }
      if (!alive) return;
      if (err) {
        submitting = false;
        if (confirmBtn) {
          confirmBtn.disabled = false;
          confirmBtn.classList.remove('is-loading');
        }
        toast(errText(err), 'error');
        return;
      }
      closeModal();
      toast(I18n.t('apps.uninstalled', { name }), 'success');
      await load({ silent: true });
    }

    const m = modal({
      title: I18n.t('apps.uninstall.title'),
      content,
      actions: [
        { label: I18n.t('common.cancel'), onclick: (_ev, mm) => mm.close() },
        {
          label: I18n.t('apps.uninstall'),
          class: 'btn btn-danger',
          onclick: () => {
            submit();
          },
        },
      ],
      onClose: () => {
        if (modalApi === m) modalApi = null;
        submitting = false;
      },
    });
    modalApi = m;
    const footBtns = m.modal.querySelectorAll('.modal-foot .btn');
    confirmBtn = footBtns.length ? footBtns[footBtns.length - 1] : null;
  }

  // ---- install modal (dynamic docker form or simple confirm) -----------------

  function openInstallModal(tpl) {
    if (!alive || !tpl) return;
    const block = installBlockReason(tpl, catalog);
    if (block) {
      toast(block.full, 'warning');
      return;
    }
    closeModal();

    const name = tpl.name || tpl.id;
    const withParams = hasDockerParams(tpl);
    const errBox = makeErrBox();
    const portFields = [];
    const envFields = [];
    const volumeFields = [];

    let submitting = false;
    let taskRunning = false;
    let submitBtn = null;

    // -- summary
    const summaryLines = [];
    if (tpl.kind === 'native') {
      if (tpl.packages.length) {
        summaryLines.push(
          h(
            'div',
            { class: 'apps-summary-line' },
            h('span', { class: 'apps-meta-label' }, I18n.t('apps.packages')),
            h('span', { class: 'mono apps-spec' }, tpl.packages.join(', '))
          )
        );
      }
      if (tpl.service) {
        summaryLines.push(
          h(
            'div',
            { class: 'apps-summary-line' },
            h('span', { class: 'apps-meta-label' }, I18n.t('apps.native.service')),
            h('span', { class: 'mono apps-spec' }, tpl.service)
          )
        );
      }
    } else if (tpl.image) {
      summaryLines.push(
        h(
          'div',
          { class: 'apps-summary-line' },
          h('span', { class: 'apps-meta-label' }, I18n.t('apps.install.image')),
          h('span', { class: 'mono apps-spec' }, tpl.image)
        )
      );
    }
    if (!withParams) {
      const portTexts = tpl.ports.map(templatePortText).filter(Boolean);
      if (portTexts.length) {
        summaryLines.push(
          h(
            'div',
            { class: 'apps-summary-line' },
            h('span', { class: 'apps-meta-label' }, I18n.t('apps.ports')),
            chipList(portTexts)
          )
        );
      }
    }
    const descRaw = descText(tpl);
    // Backend custom templates use the app name as desc in all languages.
    const desc = descRaw && descRaw !== name ? descRaw : '';
    const summary = h(
      'div',
      { class: 'apps-summary' },
      h(
        'div',
        { class: 'apps-summary-head' },
        h('span', { class: 'apps-summary-name' }, name),
        kindBadge(tpl.kind),
        badge(catLabel(tpl.category), 'muted')
      ),
      desc ? h('p', { class: 'apps-card-desc' }, desc) : null,
      summaryLines.length ? h('div', { class: 'apps-summary-lines' }, summaryLines) : null
    );

    // -- dynamic fields (docker builtin templates only)
    function addSection(titleKey, nodes) {
      if (!nodes.length) return null;
      return h(
        'div',
        { class: 'apps-form-section' },
        h('div', { class: 'apps-form-section-title' }, I18n.t(titleKey)),
        nodes
      );
    }

    const portNodes = [];
    if (withParams) {
      for (const p of tpl.ports) {
        if (typeof p.name !== 'string' || !p.name) continue;
        const label = pickLang(p.label) || p.name;
        const def = p.default !== undefined && p.default !== null ? p.default : p.container;
        const input = h('input', {
          class: 'input mono',
          type: 'number',
          min: '1',
          max: '65535',
          step: '1',
          inputmode: 'numeric',
          value: def !== undefined && def !== null ? String(def) : '',
          dataset: { appsField: 'port', name: p.name },
        });
        input.addEventListener('input', () => errBox.clear());
        portFields.push({ name: p.name, input, label });
        portNodes.push(
          h(
            'label',
            { class: 'field' },
            h('span', { class: 'field-label' }, label),
            input,
            p.container !== undefined && p.container !== null
              ? h('span', { class: 'field-hint' }, I18n.t('apps.install.containerPort', { port: p.container }))
              : null
          )
        );
      }
    }

    const envNodes = [];
    if (withParams) {
      for (const e of tpl.env) {
        if (typeof e.key !== 'string' || !e.key) continue;
        const label = pickLang(e.label) || e.key;
        const def = e.default !== undefined && e.default !== null ? String(e.default) : '';
        const input = h('input', {
          class: 'input',
          type: e.secret ? 'password' : 'text',
          autocomplete: e.secret ? 'new-password' : 'off',
          spellcheck: 'false',
          value: def,
          dataset: { appsField: 'env', name: e.key },
        });
        input.addEventListener('input', () => errBox.clear());
        envFields.push({ key: e.key, required: Boolean(e.required), input });
        envNodes.push(
          h(
            'label',
            { class: 'field' },
            h(
              'span',
              { class: 'field-label apps-field-label' },
              h('span', {}, label),
              e.required
                ? h(
                    'span',
                    { class: 'apps-req', title: I18n.t('apps.install.required', { key: e.key }) },
                    '*'
                  )
                : null,
              label !== e.key ? h('span', { class: 'apps-field-key mono' }, e.key) : null
            ),
            input
          )
        );
      }
    }

    const volumeNodes = [];
    if (withParams) {
      for (const v of tpl.volumes) {
        if (typeof v.name !== 'string' || !v.name) continue;
        const def = v.default_host ? String(v.default_host) : '';
        const input = h('input', {
          class: 'input mono',
          type: 'text',
          autocomplete: 'off',
          spellcheck: 'false',
          value: def,
          dataset: { appsField: 'volume', name: v.name },
        });
        input.addEventListener('input', () => errBox.clear());
        volumeFields.push({ name: v.name, input });
        volumeNodes.push(
          h(
            'label',
            { class: 'field' },
            h(
              'span',
              { class: 'field-label apps-field-label' },
              h('span', {}, v.name),
              v.container !== undefined && v.container !== null
                ? h(
                    'span',
                    { class: 'apps-field-key mono' },
                    I18n.t('apps.install.containerPath', { path: v.container })
                  )
                : null
            ),
            input
          )
        );
      }
    }

    // -- no-params note
    let noParamNote = null;
    if (!withParams) {
      const noteText =
        tpl.kind === 'native'
          ? I18n.t('apps.install.nativeNote', { packages: tpl.packages.join(', ') || '—' })
          : tpl.custom
            ? I18n.t('apps.install.customNote', { name })
            : I18n.t('apps.install.noParams');
      noParamNote = h(
        'div',
        { class: 'apps-note' },
        icon('info', 15),
        h('span', {}, noteText)
      );
    }

    // -- task log panel
    const taskBadgeSlot = h('span', { class: 'apps-task-badge' });
    const taskPre = h('pre', { class: 'apps-log apps-task-log', tabindex: '0' });
    const taskPanel = h(
      'div',
      { class: 'apps-task', hidden: true },
      h(
        'div',
        { class: 'apps-task-head' },
        icon('logs', 14),
        h('span', {}, I18n.t('apps.install.taskTitle')),
        taskBadgeSlot
      ),
      taskPre
    );

    const content = h(
      'form',
      {
        class: 'apps-modal-form',
        novalidate: true,
        onsubmit: (ev) => {
          ev.preventDefault();
          submit();
        },
      },
      summary,
      addSection('apps.install.portLabel', portNodes),
      addSection('apps.install.envLabel', envNodes),
      addSection('apps.install.volumeLabel', volumeNodes),
      noParamNote,
      errBox.el,
      taskPanel
    );

    function setSubmitState(mode) {
      if (!submitBtn) return;
      if (mode === 'busy') {
        submitBtn.disabled = true;
        submitBtn.classList.add('is-loading');
        submitBtn.replaceChildren(
          icon('refresh', 15),
          h('span', {}, I18n.t('apps.install.installing'))
        );
      } else if (mode === 'retry') {
        submitBtn.disabled = false;
        submitBtn.classList.remove('is-loading');
        submitBtn.replaceChildren(
          icon('restart', 15),
          h('span', {}, I18n.t('apps.install.retry'))
        );
      } else {
        submitBtn.disabled = false;
        submitBtn.classList.remove('is-loading');
        submitBtn.replaceChildren(
          icon('download', 15),
          h('span', {}, I18n.t('apps.install.submit'))
        );
      }
    }

    function buildBody() {
      if (!withParams) return { body: { id: tpl.id } };
      const params = { ports: {}, env: {}, volumes: {} };
      for (const f of portFields) {
        const raw = String(f.input.value || '').trim();
        const num = Number(raw);
        if (!/^\d+$/.test(raw) || !Number.isInteger(num) || num < 1 || num > 65535) {
          return { error: I18n.t('apps.install.invalidPort'), focus: f.input };
        }
        params.ports[f.name] = num;
      }
      for (const f of envFields) {
        const value = f.input.value;
        if (f.required && String(value).trim() === '') {
          return { error: I18n.t('apps.install.required', { key: f.key }), focus: f.input };
        }
        if (String(value).trim() !== '') params.env[f.key] = value;
      }
      for (const f of volumeFields) {
        const value = String(f.input.value || '').trim();
        if (!value) {
          return { error: I18n.t('apps.install.invalidVolume'), focus: f.input };
        }
        params.volumes[f.name] = value;
      }
      return { body: { id: tpl.id, params } };
    }

    function finishDone() {
      stopPolling();
      taskRunning = false;
      submitting = false;
      taskBadgeSlot.replaceChildren(badge(I18n.t('apps.install.taskDone'), 'ok'));
      toast(I18n.t('apps.install.done', { name }), 'success');
      closeModal();
      load({ silent: true });
    }

    function finishError(message) {
      stopPolling();
      taskRunning = false;
      submitting = false;
      taskBadgeSlot.replaceChildren(badge(I18n.t('apps.install.taskFailed'), 'err'));
      setSubmitState('retry');
      errBox.show(message || I18n.t('apps.install.failed'));
    }

    function startTaskPolling(taskId) {
      stopPolling();
      const my = pollSeq;
      let inFlight = false;
      const tick = async () => {
        if (!alive || my !== pollSeq || inFlight) return;
        inFlight = true;
        let data = null;
        let reqErr = null;
        try {
          data = await api.get(`/api/apps/task?id=${encodeURIComponent(taskId)}`);
        } catch (e) {
          reqErr = e;
        }
        inFlight = false;
        if (!alive || my !== pollSeq) return;
        if (reqErr) {
          finishError(errText(reqErr));
          return;
        }
        const state = String((data && data.state) || '').toLowerCase();
        const log = data && Array.isArray(data.log) ? data.log : [];
        taskPre.textContent = log.length
          ? log.map((line) => String(line)).join('\n')
          : I18n.t('apps.install.waiting');
        taskPre.scrollTop = taskPre.scrollHeight;
        if (state === 'done') {
          finishDone();
        } else if (state === 'error') {
          finishError(data && data.error ? String(data.error) : '');
        }
      };
      tick();
      pollTimer = setInterval(tick, 1000);
    }

    async function submit() {
      if (submitting || !alive || taskRunning) return;
      errBox.clear();
      const built = buildBody();
      if (built.error) {
        errBox.show(built.error);
        if (built.focus && typeof built.focus.focus === 'function') built.focus.focus();
        return;
      }
      submitting = true;
      setSubmitState('busy');
      taskPanel.hidden = false;
      taskPre.textContent = I18n.t('apps.install.waiting');
      taskPre.scrollTop = 0;
      taskBadgeSlot.replaceChildren(badge(I18n.t('apps.state.installing'), 'info'));

      let res = null;
      let err = null;
      try {
        res = await api.post('/api/apps/install', built.body);
      } catch (e) {
        err = e;
      }
      if (!alive) return;
      if (err) {
        submitting = false;
        taskPanel.hidden = true;
        setSubmitState('retry');
        errBox.show(errText(err));
        return;
      }
      const taskId =
        res && res.task_id !== undefined && res.task_id !== null && String(res.task_id) !== ''
          ? String(res.task_id)
          : tpl.id;
      taskRunning = true;
      startTaskPolling(taskId);
    }

    const m = modal({
      title: `${I18n.t('apps.install.title')} · ${name}`,
      content,
      wide: true,
      actions: [
        { label: I18n.t('common.cancel'), onclick: (_ev, mm) => mm.close() },
        {
          label: I18n.t('apps.install.submit'),
          class: 'btn btn-primary',
          onclick: () => {
            submit();
          },
        },
      ],
      onClose: () => {
        stopPolling();
        if (modalApi === m) modalApi = null;
        submitting = false;
        taskRunning = false;
      },
    });
    modalApi = m;
    const footBtns = m.modal.querySelectorAll('.modal-foot .btn');
    submitBtn = footBtns.length ? footBtns[footBtns.length - 1] : null;
  }

  // ---- custom app modal ------------------------------------------------------

  function openCustomModal() {
    if (!alive) return;
    closeModal();
    const errBox = makeErrBox();
    let submitting = false;
    let submitBtn = null;

    const nameInput = h('input', {
      class: 'input',
      type: 'text',
      maxlength: '64',
      autocomplete: 'off',
      spellcheck: 'false',
      placeholder: I18n.t('apps.custom.namePlaceholder'),
      dataset: { appsField: 'custom-name' },
    });
    const imageInput = h('input', {
      class: 'input mono',
      type: 'text',
      maxlength: '256',
      autocomplete: 'off',
      spellcheck: 'false',
      placeholder: I18n.t('apps.custom.imagePlaceholder'),
      dataset: { appsField: 'custom-image' },
    });
    const portsInput = h('textarea', {
      class: 'textarea apps-textarea',
      rows: '3',
      spellcheck: 'false',
      placeholder: I18n.t('apps.custom.portsPlaceholder'),
      dataset: { appsField: 'custom-ports' },
    });
    const volumesInput = h('textarea', {
      class: 'textarea apps-textarea',
      rows: '3',
      spellcheck: 'false',
      placeholder: I18n.t('apps.custom.volumesPlaceholder'),
      dataset: { appsField: 'custom-volumes' },
    });
    const envInput = h('textarea', {
      class: 'textarea apps-textarea',
      rows: '3',
      spellcheck: 'false',
      placeholder: I18n.t('apps.custom.envPlaceholder'),
      dataset: { appsField: 'custom-env' },
    });
    for (const input of [nameInput, imageInput, portsInput, volumesInput, envInput]) {
      input.addEventListener('input', () => errBox.clear());
    }

    function build() {
      const name = nameInput.value.trim();
      if (!name || name.length > 64) {
        return { error: I18n.t('apps.custom.err.name'), focus: nameInput };
      }
      const image = imageInput.value.trim();
      if (!IMAGE_RE.test(image)) {
        return { error: I18n.t('apps.custom.err.image'), focus: imageInput };
      }
      const ports = parseCustomPorts(portsInput.value);
      if (ports.error) return { error: ports.error, focus: portsInput };
      const volumes = parseCustomVolumes(volumesInput.value);
      if (volumes.error) return { error: volumes.error, focus: volumesInput };
      const env = parseCustomEnv(envInput.value);
      if (env.error) return { error: env.error, focus: envInput };
      return {
        body: { name, image, ports: ports.ports, volumes: volumes.volumes, env: env.env },
      };
    }

    async function submit() {
      if (submitting || !alive) return;
      errBox.clear();
      const built = build();
      if (built.error) {
        errBox.show(built.error);
        if (built.focus && typeof built.focus.focus === 'function') built.focus.focus();
        return;
      }
      submitting = true;
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.classList.add('is-loading');
      }
      let err = null;
      try {
        await api.post('/api/apps/custom', built.body);
      } catch (e) {
        err = e;
      }
      if (!alive) return;
      if (err) {
        submitting = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.classList.remove('is-loading');
        }
        toast(errText(err), 'error');
        return;
      }
      submitting = false;
      category = 'custom';
      query = '';
      closeModal();
      toast(I18n.t('apps.custom.created'), 'success');
      await load({ silent: true });
    }

    const content = h(
      'form',
      {
        class: 'apps-modal-form apps-custom-form',
        novalidate: true,
        onsubmit: (ev) => {
          ev.preventDefault();
          submit();
        },
      },
      errBox.el,
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('apps.custom.name')),
        nameInput
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('apps.custom.image')),
        imageInput
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('apps.custom.ports')),
        portsInput,
        h('span', { class: 'field-hint' }, I18n.t('apps.custom.hint.ports'))
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('apps.custom.volumes')),
        volumesInput,
        h('span', { class: 'field-hint' }, I18n.t('apps.custom.hint.volumes'))
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('apps.custom.env')),
        envInput,
        h('span', { class: 'field-hint' }, I18n.t('apps.custom.hint.env'))
      )
    );

    const m = modal({
      title: I18n.t('apps.custom.title'),
      content,
      wide: true,
      actions: [
        { label: I18n.t('common.cancel'), onclick: (_ev, mm) => mm.close() },
        {
          label: I18n.t('apps.custom.submit'),
          class: 'btn btn-primary',
          onclick: () => {
            submit();
          },
        },
      ],
      onClose: () => {
        if (modalApi === m) modalApi = null;
        submitting = false;
      },
    });
    modalApi = m;
    const footBtns = m.modal.querySelectorAll('.modal-foot .btn');
    submitBtn = footBtns.length ? footBtns[footBtns.length - 1] : null;
  }

  // ---- delete custom template modal ------------------------------------------

  function openDeleteCustomModal(tpl) {
    if (!alive) return;
    closeModal();
    const name = tpl.name || tpl.id;
    let submitting = false;
    let confirmBtn = null;

    const content = h(
      'div',
      { class: 'apps-modal-form' },
      h('p', { class: 'apps-confirm-text' }, I18n.t('apps.custom.deleteConfirm', { name }))
    );

    async function submit() {
      if (submitting || !alive) return;
      submitting = true;
      if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.classList.add('is-loading');
      }
      let err = null;
      try {
        await api.post('/api/apps/custom/delete', { id: tpl.id });
      } catch (e) {
        err = e;
      }
      if (!alive) return;
      if (err) {
        submitting = false;
        if (confirmBtn) {
          confirmBtn.disabled = false;
          confirmBtn.classList.remove('is-loading');
        }
        toast(errText(err), 'error');
        return;
      }
      closeModal();
      toast(I18n.t('apps.custom.deleted'), 'success');
      await load({ silent: true });
    }

    const m = modal({
      title: I18n.t('apps.custom.deleteTitle'),
      content,
      actions: [
        { label: I18n.t('common.cancel'), onclick: (_ev, mm) => mm.close() },
        {
          label: I18n.t('apps.custom.delete'),
          class: 'btn btn-danger',
          onclick: () => {
            submit();
          },
        },
      ],
      onClose: () => {
        if (modalApi === m) modalApi = null;
        submitting = false;
      },
    });
    modalApi = m;
    const footBtns = m.modal.querySelectorAll('.modal-foot .btn');
    confirmBtn = footBtns.length ? footBtns[footBtns.length - 1] : null;
  }

  // ---- catalog ---------------------------------------------------------------

  function searchHaystack(tpl) {
    const parts = [
      tpl.id,
      tpl.name,
      tpl.image,
      tpl.service,
      tpl.category,
      catLabel(tpl.category),
      ...tpl.packages,
      ...tpl.ports.map((p) => templatePortText(p)),
    ];
    const rawDesc = tpl.desc;
    if (typeof rawDesc === 'string') parts.push(rawDesc);
    else if (rawDesc && typeof rawDesc === 'object') {
      parts.push(rawDesc.zh, rawDesc.en, rawDesc.ja, rawDesc[I18n.lang]);
    }
    return parts
      .filter((v) => v !== null && v !== undefined && v !== '')
      .join(' ')
      .toLowerCase();
  }

  function matchesFilters(tpl) {
    if (category !== 'all' && tpl.category !== category) return false;
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return searchHaystack(tpl).includes(q);
  }

  function renderCatalogCard(tpl) {
    const name = tpl.name || tpl.id;
    const descRaw = descText(tpl);
    // Backend custom templates use the app name as desc in all languages.
    const desc = descRaw && descRaw !== name ? descRaw : '';
    const isInstalled = installedIdsSet().has(tpl.id);
    const block = installBlockReason(tpl, catalog);

    const rows = [];
    if (tpl.kind === 'native') {
      if (tpl.packages.length) {
        rows.push(
          metaRow(
            I18n.t('apps.packages'),
            h('span', { class: 'mono apps-spec', title: tpl.packages.join(', ') }, tpl.packages.join(', '))
          )
        );
      }
    } else if (tpl.image) {
      rows.push(
        metaRow(
          I18n.t('apps.install.image'),
          h('span', { class: 'mono apps-spec', title: tpl.image }, tpl.image)
        )
      );
    }
    const portTexts = tpl.ports.map(templatePortText).filter(Boolean);
    if (portTexts.length) rows.push(metaRow(I18n.t('apps.ports'), chipList(portTexts)));

    if (tpl.custom) {
      const volTexts = tpl.volumes
        .map((v) => {
          const host = v.host ? String(v.host) : I18n.t('apps.custom.autoHost');
          const container = v.container !== undefined && v.container !== null ? String(v.container) : '';
          return container ? `${host}:${container}` : host;
        })
        .filter(Boolean);
      if (volTexts.length) rows.push(metaRow(I18n.t('apps.volumes'), chipList(volTexts)));
      const envKeys = tpl.env.map((e) => (e.key ? String(e.key) : '')).filter(Boolean);
      if (envKeys.length) rows.push(metaRow(I18n.t('apps.install.envLabel'), chipList(envKeys)));
    }

    const statusLeft = h('div', { class: 'apps-card-status' });
    const actionsRight = h('div', { class: 'apps-card-actions' });
    if (isInstalled) {
      statusLeft.appendChild(badge(I18n.t('apps.installed.badge'), 'ok'));
    } else if (block) {
      statusLeft.appendChild(
        h(
          'span',
          { class: 'apps-card-reason', title: block.full },
          icon('warning', 13),
          h('span', {}, block.short)
        )
      );
    }
    if (!isInstalled) {
      const installBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-primary btn-sm',
          title: block ? block.full : I18n.t('apps.install'),
          disabled: Boolean(block),
          onclick: () => openInstallModal(tpl),
        },
        icon('download', 14),
        h('span', {}, I18n.t('apps.install'))
      );
      actionsRight.appendChild(installBtn);
      if (tpl.custom) {
        const delLabel = I18n.t('apps.custom.delete');
        actionsRight.appendChild(
          h(
            'button',
            {
              type: 'button',
              class: 'btn btn-ghost btn-sm apps-btn-danger',
              title: I18n.t('apps.custom.deleteTitle'),
              'aria-label': delLabel,
              onclick: () => openDeleteCustomModal(tpl),
            },
            icon('trash', 14),
            h('span', {}, delLabel)
          )
        );
      }
    }

    return h(
      'article',
      { class: 'card apps-card', dataset: { id: tpl.id, category: tpl.category } },
      h(
        'div',
        { class: 'apps-card-head' },
        h('span', { class: 'apps-card-name', title: name }, name),
        h(
          'span',
          { class: 'apps-card-badges' },
          kindBadge(tpl.kind),
          badge(catLabel(tpl.category), 'muted')
        )
      ),
      desc ? h('p', { class: 'apps-card-desc' }, desc) : null,
      rows.length ? h('div', { class: 'apps-inst-meta' }, rows) : null,
      h('div', { class: 'apps-card-foot' }, statusLeft, actionsRight)
    );
  }

  function fillCatalogGrid() {
    if (!catalogRefs || !catalogRefs.grid.isConnected) return;
    const templates = allTemplates();
    if (!templates.length) {
      catalogRefs.countEl.textContent = '';
      catalogRefs.grid.replaceChildren(emptyState(I18n.t('apps.catalog.empty')));
      return;
    }
    const filtered = templates.filter(matchesFilters);
    catalogRefs.countEl.textContent =
      filtered.length === templates.length ? '' : `${filtered.length} / ${templates.length}`;
    if (!filtered.length) {
      catalogRefs.grid.replaceChildren(emptyState(I18n.t('apps.catalog.noMatch')));
      return;
    }
    catalogRefs.grid.replaceChildren(...filtered.map(renderCatalogCard));
  }

  function renderCatalog() {
    if (!catalogSlot) return;
    const templates = allTemplates();
    const present = new Set(templates.map((t) => t.category));
    const cats = CATEGORY_ORDER.filter((c) => present.has(c));
    for (const t of templates) {
      if (!CATEGORY_ORDER.includes(t.category) && !cats.includes(t.category)) cats.push(t.category);
    }
    if (category !== 'all' && !cats.includes(category)) category = 'all';

    const chipBtns = new Map();
    function makeChip(cat, label) {
      const active = category === cat;
      const btn = h(
        'button',
        {
          type: 'button',
          class: `apps-chip${active ? ' active' : ''}`,
          'aria-pressed': active ? 'true' : 'false',
          dataset: { cat },
          onclick: () => {
            if (!alive || category === cat) return;
            category = cat;
            for (const [key, chip] of chipBtns) {
              const on = key === cat;
              chip.classList.toggle('active', on);
              chip.setAttribute('aria-pressed', on ? 'true' : 'false');
            }
            fillCatalogGrid();
          },
        },
        label
      );
      chipBtns.set(cat, btn);
      return btn;
    }
    const chips = [makeChip('all', I18n.t('apps.cat.all')), ...cats.map((c) => makeChip(c, catLabel(c)))];

    const searchInput = h('input', {
      class: 'input input-sm apps-search-input',
      type: 'search',
      placeholder: I18n.t('apps.searchPlaceholder'),
      'aria-label': I18n.t('apps.searchPlaceholder'),
      value: query,
    });
    searchInput.addEventListener('input', () => {
      query = searchInput.value;
      fillCatalogGrid();
    });

    const countEl = h('span', { class: 'muted apps-count-text' });
    const grid = h('div', { class: 'apps-grid apps-catalog-grid' });
    catalogRefs = { grid, chipBtns, searchInput, countEl };

    const card = h(
      'div',
      { class: 'card apps-catalog-card' },
      h(
        'div',
        { class: 'apps-section-head' },
        h(
          'div',
          { class: 'apps-section-title' },
          icon('store', 16),
          h('span', {}, I18n.t('apps.catalog')),
          badge(String(templates.length), 'muted'),
          countEl
        )
      ),
      h(
        'div',
        { class: 'apps-filter-bar' },
        h('div', { class: 'apps-chips', role: 'group', 'aria-label': I18n.t('apps.catalog') }, chips),
        h('div', { class: 'apps-search' }, icon('search', 15), searchInput)
      ),
      grid
    );
    catalogSlot.replaceChildren(card);
    fillCatalogGrid();
  }

  // ---- load -------------------------------------------------------------------

  function renderLoadError(err) {
    if (installedSlot) installedSlot.replaceChildren();
    if (catalogSlot) {
      catalogSlot.replaceChildren(
        h(
          'div',
          { class: 'card apps-load-error' },
          banner(errText(err), 'err'),
          h(
            'div',
            { class: 'apps-error-actions' },
            h(
              'button',
              { type: 'button', class: 'btn btn-primary btn-sm', onclick: () => load() },
              icon('refresh', 15),
              h('span', {}, I18n.t('common.retry'))
            )
          )
        )
      );
    }
  }

  async function load(opts = {}) {
    if (!alive) return;
    const my = ++seq;
    loading = true;
    setBusy(true);
    if (!catalog && !opts.silent) {
      if (bannersSlot) bannersSlot.replaceChildren();
      if (installedSlot) installedSlot.replaceChildren();
      if (catalogSlot) {
        catalogSlot.replaceChildren(
          h('div', { class: 'card apps-loading-card' }, spinner(I18n.t('apps.loading')))
        );
      }
    }
    const [catRes, instRes] = await Promise.allSettled([
      api.get('/api/apps/catalog'),
      api.get('/api/apps/installed'),
    ]);
    if (!alive || my !== seq) return;
    loading = false;
    setBusy(false);

    if (catRes.status === 'rejected') {
      if (catalog) {
        toast(errText(catRes.reason), 'error');
      } else {
        installed = [];
        installedErr = null;
        renderBanners();
        renderLoadError(catRes.reason);
        return;
      }
    } else {
      catalog = normalizeCatalog(catRes.value);
    }
    if (instRes.status === 'fulfilled') {
      installed = normalizeInstalled(instRes.value);
      installedErr = null;
    } else {
      installedErr = instRes.reason || new ApiError('err.unknown');
      if (installed.length) toast(errText(installedErr), 'error');
    }
    renderBanners();
    renderInstalled();
    renderCatalog();
    setUpdated();
  }

  // ---- lifecycle --------------------------------------------------------------

  function cleanup() {
    alive = false;
    seq += 1;
    loading = false;
    busyId = null;
    stopPolling();
    closeModal();
    catalog = null;
    installed = [];
    installedErr = null;
    category = 'all';
    query = '';
    catalogRefs = null;
    root = null;
    bannersSlot = null;
    installedSlot = null;
    catalogSlot = null;
    refreshBtn = null;
    customBtn = null;
    updatedEl = null;
  }

  return {
    titleKey: 'nav.apps',
    mount(el) {
      ensurePageCss('pages-apps.css');
      alive = true;
      loading = false;
      busyId = null;
      catalog = null;
      installed = [];
      installedErr = null;
      category = 'all';
      query = '';
      modalApi = null;
      stopPolling();

      refreshBtn = h(
        'button',
        { type: 'button', class: 'btn btn-primary', onclick: () => load() },
        icon('refresh', 16),
        h('span', {}, I18n.t('common.refresh'))
      );
      customBtn = h(
        'button',
        { type: 'button', class: 'btn', onclick: openCustomModal },
        icon('plus', 16),
        h('span', {}, I18n.t('apps.custom.add'))
      );
      updatedEl = h('span', { class: 'muted apps-updated' });
      bannersSlot = h('div', { class: 'apps-banners' });
      installedSlot = h('div', { class: 'apps-section apps-installed-section' });
      catalogSlot = h('div', { class: 'apps-section apps-catalog-section' });

      root = h(
        'div',
        { class: 'page apps-page' },
        h(
          'div',
          { class: 'page-head' },
          h(
            'div',
            {},
            h('h2', {}, I18n.t('apps.title')),
            h('p', { class: 'page-desc' }, I18n.t('apps.desc'))
          ),
          h('div', { class: 'toolbar' }, updatedEl, customBtn, refreshBtn)
        ),
        bannersSlot,
        installedSlot,
        catalogSlot
      );
      el.appendChild(root);
      load();
    },
    unmount() {
      cleanup();
    },
  };
}

export default {
  apps: createAppsPage(),
};
