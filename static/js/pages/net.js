// Docker, network and firewall pages (Task 13b).
//
// Default export: { docker, network, firewall }; each page is
//   { titleKey: 'nav.<name>', mount(el, ctx), unmount() }
// Per the shell contract, mount clears nothing (shell does) and appends a
// `.page` root; unmount cancels in-flight work, timers and open modals.

import { I18n } from '../i18n.js';
import { api, ApiError } from '../api.js';
import {
  h,
  icon,
  toast,
  confirmDialog,
  modal,
  fmtTime,
  fmtNumber,
  banner,
  emptyState,
  spinner,
  badge,
} from '../ui.js';

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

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

/**
 * confirmDialog() resolves a Promise and exposes no close handle. Track the
 * most recent pending confirmation so page unmount (route / language change)
 * can dismiss it by activating its Cancel button, which resolves the promise
 * with `false` and lets the awaiting handler bail out cleanly.
 */
let activeConfirmCancel = null;

function askConfirm(opts) {
  activeConfirmCancel = () => {
    try {
      const overlay = document.querySelector('.confirm-overlay');
      if (!overlay) return;
      const cancel = overlay.querySelector('.confirm-modal .modal-foot .btn');
      if (cancel) cancel.click();
      else overlay.remove();
    } catch {
      /* ignore */
    }
  };
  return confirmDialog(opts).finally(() => {
    activeConfirmCancel = null;
  });
}

function cancelActiveConfirm() {
  const cancel = activeConfirmCancel;
  activeConfirmCancel = null;
  if (cancel) cancel();
}

function shortened(text, max = 14) {
  const s = String(text === null || text === undefined ? '' : text);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

/** Docker returns human-readable strings ("2 hours ago"); format numeric epochs too. */
function timeOrRaw(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'number' && Number.isFinite(value)) return fmtTime(value);
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (/^\d+(\.\d+)?$/.test(trimmed)) return fmtTime(trimmed);
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(trimmed)) {
      const formatted = fmtTime(trimmed);
      if (formatted && formatted !== '—') return formatted;
    }
    return value;
  }
  return String(value);
}

function pageHead(titleKey, descKey, toolbarNodes) {
  return h(
    'div',
    { class: 'page-head' },
    h(
      'div',
      {},
      h('h2', {}, I18n.t(titleKey)),
      h('p', { class: 'page-desc' }, I18n.t(descKey))
    ),
    toolbarNodes && toolbarNodes.length
      ? h('div', { class: 'toolbar' }, toolbarNodes)
      : null
  );
}

function makeRefreshButton(onClick) {
  return h(
    'button',
    { type: 'button', class: 'btn btn-primary', onclick: onClick },
    icon('refresh', 16),
    h('span', {}, I18n.t('common.refresh'))
  );
}

function setBtnBusy(btn, busy) {
  if (!btn) return;
  btn.disabled = Boolean(busy);
  btn.classList.toggle('is-loading', Boolean(busy));
}

function errorCard(message, onRetry) {
  return h(
    'div',
    { class: 'card net-error-card' },
    banner(message, 'err'),
    h(
      'div',
      { class: 'net-error-actions' },
      h(
        'button',
        { type: 'button', class: 'btn btn-primary btn-sm', onclick: onRetry },
        icon('refresh', 15),
        h('span', {}, I18n.t('common.retry'))
      )
    )
  );
}

function protoBadge(rawProto) {
  const proto = String(rawProto || '').toLowerCase();
  if (!proto) return badge('—', 'muted');
  return badge(proto.toUpperCase(), proto === 'tcp' ? 'info' : proto === 'udp' ? 'warn' : 'muted');
}

// ---------------------------------------------------------------------------
// Docker
// ---------------------------------------------------------------------------

function containerStateKind(state) {
  const s = String(state || '').toLowerCase();
  if (s === 'running') return 'ok';
  if (s === 'exited' || s === 'dead') return 'err';
  if (s === 'paused') return 'warn';
  if (s === 'restarting') return 'info';
  return 'muted';
}

function containerStateBadge(state) {
  const s = String(state || '').trim();
  if (!s) return badge(I18n.t('common.unknown'), 'muted');
  return badge(s, containerStateKind(s));
}

const DOCKER_ACTION_LABEL = {
  start: 'docker.start',
  stop: 'docker.stop',
  restart: 'docker.restart',
  rm: 'docker.remove',
};
const DOCKER_ACTION_ICON = {
  start: 'play',
  stop: 'stop',
  restart: 'restart',
  rm: 'trash',
};

function createDockerPage() {
  let alive = false;
  let seq = 0;
  let busy = false;
  let modalApi = null;
  let status = null;
  let containers = [];
  let images = [];

  let root = null;
  let statusSlot = null;
  let containersSlot = null;
  let imagesSlot = null;
  let refreshBtn = null;
  let updatedEl = null;

  function setBusy(on) {
    setBtnBusy(refreshBtn, on);
    if (root) root.setAttribute('aria-busy', on ? 'true' : 'false');
  }

  function setUpdated() {
    if (updatedEl) {
      updatedEl.textContent = I18n.t('docker.updated', {
        time: fmtTime(new Date(), { timeOnly: true }),
      });
    }
  }

  function normalizeStatus(raw) {
    const st = raw && typeof raw === 'object' ? raw : {};
    return {
      installed: Boolean(st.installed),
      running: Boolean(st.running),
      version: st.version ? String(st.version) : '',
    };
  }

  function setRowDisabled(tr, disabled) {
    if (!tr || !tr.isConnected) return;
    tr.querySelectorAll('button').forEach((b) => {
      b.disabled = Boolean(disabled);
    });
    tr.classList.toggle('docker-row-busy', Boolean(disabled));
  }

  function renderStatus(st) {
    const installed = st.installed;
    const running = st.running;
    const badges = [];
    if (!installed) {
      badges.push(badge(I18n.t('docker.notInstalled'), 'muted'));
    } else {
      badges.push(badge(I18n.t('docker.installed'), 'info'));
      badges.push(
        badge(
          running ? I18n.t('docker.running') : I18n.t('docker.notRunning'),
          running ? 'ok' : 'warn'
        )
      );
      if (st.version) {
        badges.push(
          h('span', { class: 'docker-version mono', title: I18n.t('docker.version') }, `v${st.version}`)
        );
      }
    }
    const hero = h(
      'div',
      { class: 'docker-hero' },
      h('span', { class: 'docker-hero-icon', 'aria-hidden': 'true' }, icon('docker', 24)),
      h(
        'div',
        { class: 'docker-hero-text' },
        h('div', { class: 'card-title' }, I18n.t('docker.statusTitle')),
        h('div', { class: 'card-sub' }, I18n.t('docker.engine'))
      ),
      h('div', { class: 'docker-hero-badges' }, badges)
    );
    let hint = null;
    if (!installed) hint = banner(I18n.t('docker.notInstalledHint'), 'warn');
    else if (!running) hint = banner(I18n.t('docker.daemonStoppedHint'), 'warn');
    statusSlot.replaceChildren(
      h(
        'div',
        { class: 'card docker-status-card' },
        hero,
        hint ? h('div', { class: 'docker-hint' }, hint) : null
      )
    );
  }

  function renderLoadError(err) {
    statusSlot.replaceChildren(errorCard(errText(err), () => load()));
    containersSlot.hidden = true;
    imagesSlot.hidden = true;
    containersSlot.replaceChildren();
    imagesSlot.replaceChildren();
  }

  function renderSlotError(slot, err) {
    slot.hidden = false;
    slot.replaceChildren(
      h(
        'div',
        { class: 'card docker-section-card' },
        h(
          'div',
          { class: 'docker-section-body' },
          banner(errText(err), 'err'),
          h(
            'div',
            { class: 'net-error-actions' },
            h(
              'button',
              { type: 'button', class: 'btn btn-primary btn-sm', onclick: () => load({ silent: true }) },
              icon('refresh', 15),
              h('span', {}, I18n.t('common.retry'))
            )
          )
        )
      )
    );
  }

  function sectionTitle(iconName, text, count) {
    return h(
      'div',
      { class: 'card-title docker-card-title' },
      icon(iconName, 16),
      h('span', {}, text),
      badge(String(count), 'muted')
    );
  }

  function renderContainers() {
    const rows = containers.map((c) => renderContainerRow(c || {}));
    const table = h(
      'table',
      { class: 'data docker-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('docker.colName')),
          h('th', {}, I18n.t('docker.colImage')),
          h('th', {}, I18n.t('docker.colState')),
          h('th', {}, I18n.t('docker.colStatus')),
          h('th', {}, I18n.t('docker.colPorts')),
          h('th', {}, I18n.t('docker.colCreated')),
          h('th', { class: 'actions' }, I18n.t('common.actions'))
        )
      ),
      h(
        'tbody',
        {},
        rows.length
          ? rows
          : h(
              'tr',
              {},
              h(
                'td',
                { colspan: '7' },
                emptyState(I18n.t('docker.noContainers'))
              )
            )
      )
    );
    containersSlot.hidden = false;
    containersSlot.replaceChildren(
      h(
        'div',
        { class: 'card docker-section-card' },
        h(
          'div',
          { class: 'docker-section-head' },
          sectionTitle('docker', I18n.t('docker.containers'), containers.length)
        ),
        h('div', { class: 'table-wrap docker-table-wrap' }, table)
      )
    );
  }

  function activityButton(iconName, labelKey, handler, danger = false) {
    const label = I18n.t(labelKey);
    return h(
      'button',
      {
        type: 'button',
        class: `btn btn-ghost btn-sm docker-act${danger ? ' docker-act-danger' : ''}`,
        title: label,
        'aria-label': label,
        onclick: handler,
      },
      icon(iconName, 14),
      h('span', { class: 'docker-act-label' }, label)
    );
  }

  function renderContainerRow(c) {
    const state = String(c.state || '').toLowerCase();
    const running = state === 'running';
    const name = c.name ? String(c.name) : c.id ? String(c.id) : '—';
    const actions = [];
    if (running) {
      actions.push(
        activityButton('stop', 'docker.stop', () => runAction(c, 'stop', tr))
      );
      actions.push(
        activityButton('restart', 'docker.restart', () => runAction(c, 'restart', tr))
      );
    } else {
      actions.push(
        activityButton('play', 'docker.start', () => runAction(c, 'start', tr))
      );
    }
    actions.push(activityButton('logs', 'docker.logs', () => openLogs(c)));
    actions.push(
      activityButton('trash', 'docker.remove', () => runAction(c, 'rm', tr), true)
    );
    const tr = h(
      'tr',
      { dataset: { id: c.id || '' } },
      h(
        'td',
        {},
        h(
          'div',
          { class: 'docker-cell-name' },
          h('span', { class: 'mono docker-name', title: name }, name),
          c.id
            ? h(
                'span',
                { class: 'mono muted docker-short-id', title: String(c.id) },
                shortened(c.id, 12)
              )
            : null
        )
      ),
      h('td', { class: 'mono docker-image' }, c.image ? String(c.image) : '—'),
      h('td', {}, containerStateBadge(c.state)),
      h('td', { class: 'docker-status-text' }, c.status ? String(c.status) : '—'),
      h('td', { class: 'mono docker-ports' }, c.ports ? String(c.ports) : '—'),
      h('td', { class: 'docker-created' }, timeOrRaw(c.created)),
      h('td', { class: 'actions' }, actions)
    );
    if (busy) setRowDisabled(tr, true);
    return tr;
  }

  function renderImages() {
    const rows = images.map((img) => {
      const item = img && typeof img === 'object' ? img : {};
      const id = item.id ? String(item.id) : '';
      return h(
        'tr',
        {},
        h('td', { class: 'mono docker-repo' }, item.repository ? String(item.repository) : '—'),
        h('td', {}, item.tag ? badge(String(item.tag), 'muted') : badge('—', 'muted')),
        h(
          'td',
          { class: 'mono docker-image-id', title: id || undefined },
          id ? shortened(id, 19) : '—'
        ),
        h('td', { class: 'mono docker-size' }, item.size ? String(item.size) : '—'),
        h('td', { class: 'docker-created' }, timeOrRaw(item.created))
      );
    });
    const table = h(
      'table',
      { class: 'data docker-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('docker.colRepo')),
          h('th', {}, I18n.t('docker.colTag')),
          h('th', {}, I18n.t('docker.colImageId')),
          h('th', {}, I18n.t('docker.colSize')),
          h('th', {}, I18n.t('docker.colCreated'))
        )
      ),
      h(
        'tbody',
        {},
        rows.length
          ? rows
          : h(
              'tr',
              {},
              h(
                'td',
                { colspan: '5' },
                emptyState(I18n.t('docker.noImages'))
              )
            )
      )
    );
    imagesSlot.hidden = false;
    imagesSlot.replaceChildren(
      h(
        'div',
        { class: 'card docker-section-card' },
        h(
          'div',
          { class: 'docker-section-head' },
          sectionTitle('grid', I18n.t('docker.images'), images.length)
        ),
        h('div', { class: 'table-wrap docker-table-wrap' }, table)
      )
    );
  }

  async function runAction(c, action, tr) {
    if (!alive || busy) return;
    const name = c.name ? String(c.name) : String(c.id || '');
    if (action === 'rm') {
      const ok = await askConfirm({
        title: I18n.t('docker.removeTitle'),
        message: I18n.t('docker.removeConfirm', { name }),
        confirmText: I18n.t('docker.remove'),
        danger: true,
      });
      if (!ok || !alive) return;
    }
    busy = true;
    setRowDisabled(tr, true);
    setBusy(true);
    let failed = false;
    try {
      await api.post('/api/docker/action', { id: c.id, action });
      if (alive) {
        toast(
          I18n.t('docker.actionDone', {
            action: I18n.t(DOCKER_ACTION_LABEL[action] || 'docker.start'),
            name,
          }),
          'success'
        );
      }
    } catch (err) {
      failed = true;
      if (alive) toast(errText(err), 'error');
    }
    busy = false;
    if (!alive) return;
    if (failed) {
      setBusy(false);
      setRowDisabled(tr, false);
      return;
    }
    await load({ silent: true });
    if (alive) setRowDisabled(tr, false);
  }

  function openLogs(c) {
    if (!alive) return;
    if (modalApi) {
      const prev = modalApi;
      modalApi = null;
      try {
        prev.close();
      } catch {
        /* ignore */
      }
    }
    const name = c.name ? String(c.name) : String(c.id || '');
    const wrap = h('div', { class: 'docker-log-wrap' });
    const pre = h('pre', { class: 'docker-log', tabindex: '0' });
    let logAlive = true;
    let logSeq = 0;

    async function fetchLogs() {
      const my = ++logSeq;
      wrap.replaceChildren(spinner(I18n.t('docker.logsLoading')));
      try {
        const data = await api.get(
          `/api/docker/logs?id=${encodeURIComponent(c.id)}&tail=200`
        );
        if (!logAlive || my !== logSeq) return;
        const lines = data && Array.isArray(data.lines) ? data.lines : [];
        if (!lines.length) {
          wrap.replaceChildren(emptyState(I18n.t('docker.logsEmpty')));
          return;
        }
        pre.textContent = lines.join('\n');
        wrap.replaceChildren(pre);
      } catch (err) {
        if (!logAlive || my !== logSeq) return;
        wrap.replaceChildren(banner(errText(err), 'err'));
      }
    }

    modalApi = modal({
      title: I18n.t('docker.logsTitle', { name }),
      content: wrap,
      wide: true,
      actions: [
        { label: I18n.t('common.close'), onclick: (_ev, m) => m.close() },
        {
          label: I18n.t('common.refresh'),
          class: 'btn btn-primary',
          onclick: () => {
            fetchLogs();
          },
        },
      ],
      onClose: () => {
        logAlive = false;
        modalApi = null;
      },
    });
    fetchLogs();
  }

  async function load(opts = {}) {
    if (!alive) return;
    const my = ++seq;
    setBusy(true);
    if (!opts.silent || !status) {
      statusSlot.replaceChildren(
        h('div', { class: 'card' }, spinner(I18n.t('docker.loading')))
      );
      containersSlot.hidden = true;
      imagesSlot.hidden = true;
      containersSlot.replaceChildren();
      imagesSlot.replaceChildren();
    }
    try {
      const st = await api.get('/api/docker/status');
      if (!alive || my !== seq) return;
      status = normalizeStatus(st);
      renderStatus(status);
      if (!(status.installed && status.running)) {
        containers = [];
        images = [];
        containersSlot.hidden = true;
        imagesSlot.hidden = true;
        containersSlot.replaceChildren();
        imagesSlot.replaceChildren();
        setUpdated();
        return;
      }
      const [cRes, iRes] = await Promise.allSettled([
        api.get('/api/docker/containers'),
        api.get('/api/docker/images'),
      ]);
      if (!alive || my !== seq) return;
      if (cRes.status === 'fulfilled' && Array.isArray(cRes.value)) {
        containers = cRes.value;
        renderContainers();
      } else {
        containers = [];
        renderSlotError(containersSlot, cRes.reason || new ApiError('err.unknown'));
      }
      if (iRes.status === 'fulfilled' && Array.isArray(iRes.value)) {
        images = iRes.value;
        renderImages();
      } else {
        images = [];
        renderSlotError(imagesSlot, iRes.reason || new ApiError('err.unknown'));
      }
      setUpdated();
    } catch (err) {
      if (!alive || my !== seq) return;
      if (status && opts.silent) {
        toast(errText(err), 'error');
      } else {
        status = null;
        renderLoadError(err);
      }
    } finally {
      if (my === seq) {
        if (alive) setBusy(false);
      }
    }
  }

  function cleanup() {
    alive = false;
    seq += 1;
    busy = false;
    cancelActiveConfirm();
    if (modalApi) {
      const m = modalApi;
      modalApi = null;
      try {
        m.close();
      } catch {
        /* ignore */
      }
    }
    root = null;
    statusSlot = null;
    containersSlot = null;
    imagesSlot = null;
    refreshBtn = null;
    updatedEl = null;
    status = null;
    containers = [];
    images = [];
  }

  return {
    titleKey: 'nav.docker',
    mount(el) {
      ensurePageCss('pages-net.css');
      alive = true;
      status = null;
      containers = [];
      images = [];
      busy = false;

      refreshBtn = makeRefreshButton(() => load());
      updatedEl = h('span', { class: 'muted docker-updated' });
      statusSlot = h('div', { class: 'docker-status-slot' });
      containersSlot = h('div', { class: 'docker-containers-slot', hidden: true });
      imagesSlot = h('div', { class: 'docker-images-slot', hidden: true });

      root = h(
        'div',
        { class: 'page docker-page' },
        pageHead('nav.docker', 'docker.desc', [updatedEl, refreshBtn]),
        statusSlot,
        containersSlot,
        imagesSlot
      );
      el.appendChild(root);
      load();
    },
    unmount() {
      cleanup();
    },
  };
}

// ---------------------------------------------------------------------------
// Network
// ---------------------------------------------------------------------------

function createNetworkPage() {
  let alive = false;
  let seq = 0;
  let loading = false;
  let timer = null;
  let auto = false;
  let data = null;
  let portsQuery = '';
  let connOpen = false;

  let root = null;
  let bodySlot = null;
  let refreshBtn = null;
  let updatedEl = null;
  let autoSwitch = null;

  function setBusy(on) {
    setBtnBusy(refreshBtn, on);
    if (root) root.setAttribute('aria-busy', on ? 'true' : 'false');
  }

  function setUpdated() {
    if (updatedEl) {
      updatedEl.textContent = I18n.t('network.updated', {
        time: fmtTime(new Date(), { timeOnly: true }),
      });
    }
  }

  function normalizeNetwork(raw) {
    const src = raw && typeof raw === 'object' ? raw : {};
    return {
      interfaces: Array.isArray(src.interfaces) ? src.interfaces : [],
      gateways: Array.isArray(src.gateways) ? src.gateways : [],
      dns: Array.isArray(src.dns) ? src.dns : [],
      ports: Array.isArray(src.ports) ? src.ports : [],
      connections: Array.isArray(src.connections) ? src.connections : [],
    };
  }

  function cardTitle(iconName, text, count) {
    return h(
      'div',
      { class: 'card-title net-card-title' },
      icon(iconName, 16),
      h('span', {}, text),
      count !== null && count !== undefined ? badge(String(count), 'muted') : null
    );
  }

  function renderInterfaces() {
    const list = data.interfaces;
    const cards = list.map((raw) => {
      const iface = raw && typeof raw === 'object' ? raw : {};
      const name = iface.name ? String(iface.name) : '—';
      const up = Boolean(iface.up);
      const addrs = Array.isArray(iface.addresses) ? iface.addresses : [];
      return h(
        'div',
        { class: 'net-if' },
        h(
          'div',
          { class: 'net-if-head' },
          h('span', { class: 'net-if-name mono', title: name }, name),
          badge(up ? I18n.t('network.up') : I18n.t('network.down'), up ? 'ok' : 'muted')
        ),
        h(
          'div',
          { class: 'net-if-mac' },
          h('span', { class: 'net-if-label' }, I18n.t('network.colMac')),
          h('span', { class: 'mono' }, iface.mac ? String(iface.mac) : '—')
        ),
        h(
          'div',
          { class: 'net-if-addrs' },
          h('span', { class: 'net-if-label' }, I18n.t('network.addresses')),
          h(
            'div',
            { class: 'net-addr-list' },
            addrs.length
              ? addrs.map((rawAddr) => {
                  const a = rawAddr && typeof rawAddr === 'object' ? rawAddr : {};
                  const isV6 = String(a.family || '').toLowerCase() === 'ipv6';
                  const family = isV6 ? 'IPv6' : 'IPv4';
                  const text = `${a.address ? String(a.address) : '—'}${
                    a.prefix !== null && a.prefix !== undefined && a.prefix !== ''
                      ? `/${a.prefix}`
                      : ''
                  }`;
                  return h(
                    'span',
                    { class: 'net-addr', title: text },
                    badge(family, isV6 ? 'muted' : 'info'),
                    h('span', { class: 'mono net-addr-text' }, text)
                  );
                })
              : h('span', { class: 'muted' }, I18n.t('common.none'))
          )
        )
      );
    });
    return h(
      'div',
      { class: 'card net-card' },
      h(
        'div',
        { class: 'card-head' },
        cardTitle('network', I18n.t('network.interfaces'), list.length)
      ),
      list.length
        ? h('div', { class: 'net-if-grid' }, cards)
        : emptyState(I18n.t('network.noInterfaces'))
    );
  }

  function renderGateways() {
    const list = data.gateways;
    const rows = list.map((raw) => {
      const gw = raw && typeof raw === 'object' ? raw : {};
      const metric = gw.metric !== null && gw.metric !== undefined ? String(gw.metric) : '';
      return h(
        'div',
        { class: 'net-row' },
        h(
          'div',
          { class: 'net-row-main' },
          h('span', { class: 'mono net-row-primary' }, gw.address ? String(gw.address) : '—'),
          h('span', { class: 'muted net-row-sub' }, gw.device ? String(gw.device) : '—')
        ),
        metric
          ? h(
              'span',
              { class: 'mono muted net-row-meta', title: I18n.t('network.colMetric') },
              `${I18n.t('network.colMetric')} ${metric}`
            )
          : null
      );
    });
    return h(
      'div',
      { class: 'card net-card' },
      h(
        'div',
        { class: 'card-head' },
        cardTitle('globe', I18n.t('network.gateways'), list.length)
      ),
      list.length ? h('div', { class: 'net-rows' }, rows) : emptyState(I18n.t('network.noGateways'))
    );
  }

  function renderDns() {
    const list = data.dns;
    return h(
      'div',
      { class: 'card net-card' },
      h(
        'div',
        { class: 'card-head' },
        cardTitle('globe', I18n.t('network.dns'), list.length)
      ),
      list.length
        ? h(
            'div',
            { class: 'net-dns-list' },
            list.map((d) =>
              h('span', { class: 'net-dns-chip mono', title: String(d) }, String(d))
            )
          )
        : emptyState(I18n.t('network.noDns'))
    );
  }

  function renderPorts() {
    const all = data.ports;
    const MAX = 300;
    const capped = all.length > MAX;
    const items = capped ? all.slice(0, MAX) : all;
    const tbody = h('tbody');
    const countText = h('span', { class: 'muted net-count-text' });
    const input = h('input', {
      class: 'input input-sm net-search',
      type: 'search',
      placeholder: I18n.t('network.filterPorts'),
      'aria-label': I18n.t('network.filterPorts'),
      value: portsQuery,
    });
    const matches = (p) => {
      const q = portsQuery.trim().toLowerCase();
      if (!q) return true;
      return [p.proto, p.address, p.port, p.pid, p.process].some(
        (v) => v !== null && v !== undefined && String(v).toLowerCase().includes(q)
      );
    };
    const fill = () => {
      const filtered = items.filter(matches);
      countText.textContent =
        filtered.length === items.length
          ? ''
          : `${fmtNumber(filtered.length)} / ${fmtNumber(items.length)}`;
      if (!filtered.length) {
        tbody.replaceChildren(
          h(
            'tr',
            {},
            h(
              'td',
              { colspan: '5' },
              emptyState(I18n.t(items.length ? 'network.noMatch' : 'network.noPorts'))
            )
          )
        );
        return;
      }
      tbody.replaceChildren(
        ...filtered.map((raw) => {
          const p = raw && typeof raw === 'object' ? raw : {};
          return h(
            'tr',
            {},
            h('td', {}, protoBadge(p.proto)),
            h('td', { class: 'mono net-addr-cell' }, p.address ? String(p.address) : '—'),
            h(
              'td',
              { class: 'num' },
              p.port !== null && p.port !== undefined ? String(p.port) : '—'
            ),
            h(
              'td',
              { class: 'num' },
              p.pid !== null && p.pid !== undefined ? String(p.pid) : '—'
            ),
            h('td', { class: 'net-proc' }, p.process ? String(p.process) : '—')
          );
        })
      );
    };
    input.addEventListener('input', () => {
      portsQuery = input.value;
      fill();
    });
    fill();
    return h(
      'div',
      { class: 'card net-card net-table-card' },
      h(
        'div',
        { class: 'card-head' },
        h(
          'div',
          { class: 'net-card-title-wrap' },
          cardTitle('network', I18n.t('network.ports'), all.length),
          countText
        ),
        h('div', { class: 'net-search-wrap' }, icon('search', 15), input)
      ),
      h(
        'div',
        { class: 'table-wrap net-table-wrap' },
        h(
          'table',
          { class: 'data net-table' },
          h(
            'thead',
            {},
            h(
              'tr',
              {},
              h('th', {}, I18n.t('network.colProto')),
              h('th', {}, I18n.t('network.colAddress')),
              h('th', { class: 'num' }, I18n.t('network.colPort')),
              h('th', { class: 'num' }, I18n.t('network.colPid')),
              h('th', {}, I18n.t('network.colProcess'))
            )
          ),
          tbody
        )
      ),
      capped
        ? h(
            'div',
            { class: 'net-table-hint muted' },
            icon('info', 14),
            h('span', {}, I18n.t('network.limitHint', { n: MAX }))
          )
        : null
    );
  }

  function renderConnections() {
    const list = data.connections;
    let open = connOpen;
    const body = h('div', { class: 'net-conn-body', hidden: list.length ? !open : false });
    if (!list.length) {
      body.appendChild(emptyState(I18n.t('network.noConnections')));
    } else {
      const rows = list.map((raw) => {
        const c = raw && typeof raw === 'object' ? raw : {};
        return h(
          'tr',
          {},
          h('td', {}, protoBadge(c.proto)),
          h('td', { class: 'mono net-addr-cell' }, c.local ? String(c.local) : '—'),
          h('td', { class: 'mono net-addr-cell' }, c.remote ? String(c.remote) : '—'),
          h('td', {}, c.state ? String(c.state) : '—'),
          h(
            'td',
            { class: 'num' },
            c.pid !== null && c.pid !== undefined ? String(c.pid) : '—'
          ),
          h('td', { class: 'net-proc' }, c.process ? String(c.process) : '—')
        );
      });
      body.appendChild(
        h(
          'div',
          { class: 'table-wrap net-table-wrap' },
          h(
            'table',
            { class: 'data net-table' },
            h(
              'thead',
              {},
              h(
                'tr',
                {},
                h('th', {}, I18n.t('network.colProto')),
                h('th', {}, I18n.t('network.colLocal')),
                h('th', {}, I18n.t('network.colRemote')),
                h('th', {}, I18n.t('network.colState')),
                h('th', { class: 'num' }, I18n.t('network.colPid')),
                h('th', {}, I18n.t('network.colProcess'))
              )
            ),
            h('tbody', {}, rows)
          )
        )
      );
    }

    const headLeft = h(
      'div',
      { class: 'net-card-title-wrap' },
      cardTitle('network', I18n.t('network.connections'), list.length)
    );
    let header;
    if (list.length) {
      const chevron = h(
        'span',
        { class: 'net-collapse-ico' },
        icon(open ? 'chevron' : 'chevron-right', 16)
      );
      const toggleLabel = h(
        'span',
        { class: 'net-collapse-label' },
        I18n.t(open ? 'network.collapse' : 'network.expand')
      );
      const toggleBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm net-collapse-btn',
          'aria-expanded': open ? 'true' : 'false',
          onclick: () => {
            open = !open;
            connOpen = open;
            toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
            chevron.replaceChildren(icon(open ? 'chevron' : 'chevron-right', 16));
            toggleLabel.textContent = I18n.t(open ? 'network.collapse' : 'network.expand');
            body.hidden = !open;
          },
        },
        chevron,
        toggleLabel
      );
      header = h(
        'div',
        { class: 'card-head' },
        headLeft,
        h(
          'div',
          { class: 'toolbar' },
          h('span', { class: 'muted net-hint-inline' }, I18n.t('network.connLimitHint')),
          toggleBtn
        )
      );
    } else {
      header = h('div', { class: 'card-head' }, headLeft);
    }
    return h('div', { class: 'card net-card net-table-card' }, header, body);
  }

  function renderAll() {
    bodySlot.replaceChildren(
      renderInterfaces(),
      h('div', { class: 'grid-2 net-meta-grid' }, renderGateways(), renderDns()),
      renderPorts(),
      renderConnections()
    );
  }

  function stopTimer() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  function startTimer() {
    stopTimer();
    timer = setInterval(() => {
      if (alive && !loading) load({ silent: true });
    }, 10000);
  }

  function toggleAuto() {
    if (!alive) return;
    auto = !auto;
    if (autoSwitch) autoSwitch.setAttribute('aria-checked', auto ? 'true' : 'false');
    if (auto) startTimer();
    else stopTimer();
  }

  async function load(opts = {}) {
    if (!alive || loading) return;
    loading = true;
    const my = ++seq;
    setBusy(true);
    if (!data) {
      bodySlot.replaceChildren(
        h('div', { class: 'card' }, spinner(I18n.t('network.loading')))
      );
    }
    try {
      const info = await api.get('/api/network');
      if (!alive || my !== seq) return;
      data = normalizeNetwork(info);
      renderAll();
      setUpdated();
    } catch (err) {
      if (!alive || my !== seq) return;
      if (data) {
        toast(errText(err), 'error');
      } else {
        bodySlot.replaceChildren(errorCard(errText(err), () => load()));
      }
    } finally {
      if (my === seq) {
        loading = false;
        if (alive) setBusy(false);
      }
    }
  }

  function cleanup() {
    alive = false;
    seq += 1;
    loading = false;
    stopTimer();
    auto = false;
    data = null;
    portsQuery = '';
    connOpen = false;
    root = null;
    bodySlot = null;
    refreshBtn = null;
    updatedEl = null;
    autoSwitch = null;
  }

  return {
    titleKey: 'nav.network',
    mount(el) {
      ensurePageCss('pages-net.css');
      alive = true;
      loading = false;
      data = null;
      portsQuery = '';
      connOpen = false;

      refreshBtn = makeRefreshButton(() => load());
      updatedEl = h('span', { class: 'muted net-updated' });
      autoSwitch = h(
        'button',
        {
          type: 'button',
          class: 'switch',
          role: 'switch',
          'aria-checked': auto ? 'true' : 'false',
          'aria-label': I18n.t('network.autoRefresh'),
          title: I18n.t('network.autoRefresh'),
          onclick: toggleAuto,
        }
      );
      const autoText = h(
        'span',
        { class: 'net-auto-label', onclick: () => autoSwitch.click() },
        I18n.t('network.autoRefresh')
      );
      const autoWrap = h('div', { class: 'net-auto' }, autoSwitch, autoText);
      bodySlot = h('div', { class: 'net-body' });
      root = h(
        'div',
        { class: 'page network-page' },
        pageHead('nav.network', 'network.desc', [updatedEl, autoWrap, refreshBtn]),
        bodySlot
      );
      el.appendChild(root);
      if (auto) startTimer();
      load();
    },
    unmount() {
      cleanup();
    },
  };
}

// ---------------------------------------------------------------------------
// Firewall
// ---------------------------------------------------------------------------

function firewallDirectionLabel(raw) {
  const d = String(raw || '').trim().toLowerCase();
  if (d === 'in' || d === 'inbound') return I18n.t('firewall.dirIn');
  if (d === 'out' || d === 'outbound') return I18n.t('firewall.dirOut');
  if (d === 'fwd' || d === 'forward') return I18n.t('firewall.dirFwd');
  if (!d) return I18n.t('firewall.dirUnset');
  return String(raw);
}

function firewallPolicyText(raw) {
  const v = String(raw || '').trim().toLowerCase();
  if (v === 'allow' || v === 'accept') return I18n.t('firewall.actionAllow');
  if (v === 'block' || v === 'drop') return I18n.t('firewall.actionBlock');
  if (v === 'deny') return I18n.t('firewall.actionDeny');
  if (v === 'reject') return I18n.t('firewall.actionReject');
  if (v === 'limit') return I18n.t('firewall.actionLimit');
  return v || '—';
}

function firewallPolicyBadge(raw) {
  const v = String(raw || '').trim().toLowerCase();
  if (!v) return badge('—', 'muted');
  if (v === 'allow' || v === 'accept') return badge(I18n.t('firewall.actionAllow'), 'ok');
  if (v === 'block' || v === 'drop') return badge(I18n.t('firewall.actionBlock'), 'err');
  if (v === 'deny') return badge(I18n.t('firewall.actionDeny'), 'err');
  if (v === 'reject') return badge(I18n.t('firewall.actionReject'), 'warn');
  if (v === 'limit') return badge(I18n.t('firewall.actionLimit'), 'warn');
  return badge(v, 'muted');
}

function firewallActionBadge(raw) {
  const a = String(raw || '').trim().toLowerCase();
  if (!a) return badge('—', 'muted');
  if (a === 'allow') return badge(I18n.t('firewall.actionAllow'), 'ok');
  if (a === 'block' || a === 'drop') return badge(I18n.t('firewall.actionBlock'), 'err');
  if (a === 'deny') return badge(I18n.t('firewall.actionDeny'), 'err');
  if (a === 'reject') return badge(I18n.t('firewall.actionReject'), 'warn');
  if (a === 'limit') return badge(I18n.t('firewall.actionLimit'), 'warn');
  return badge(String(raw), 'muted');
}

/**
 * Windows firewall rules may report multi-port sets as an object (serialized
 * by the backend as a Python-style dict string, e.g. "{'value': ['80', '443'],
 * 'Count': 2}"). Flatten that for display; other port strings pass through.
 */
function firewallPortText(raw) {
  if (raw === null || raw === undefined) return '—';
  let text = String(raw).trim();
  if (!text) return '—';
  const match = text.match(/^\{['"]value['"]:\s*\[(.*?)\],\s*['"]Count['"]:\s*\d+\}$/s);
  if (match) {
    const items = match[1]
      .split(',')
      .map((s) => s.trim().replace(/^['"]|['"]$/g, ''))
      .filter(Boolean);
    if (items.length) text = items.join(', ');
  }
  return text;
}

function normalizeFirewall(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  return {
    backend: typeof src.backend === 'string' && src.backend ? src.backend : 'none',
    enabled: typeof src.enabled === 'boolean' ? src.enabled : null,
    default_in: typeof src.default_in === 'string' ? src.default_in : '',
    default_out: typeof src.default_out === 'string' ? src.default_out : '',
    can_toggle: Boolean(src.can_toggle),
    can_add: Boolean(src.can_add),
    can_delete: Boolean(src.can_delete),
    rules: Array.isArray(src.rules) ? src.rules : [],
    total: typeof src.total === 'number' ? src.total : null,
    truncated: Boolean(src.truncated),
    profiles: Array.isArray(src.profiles) ? src.profiles : [],
  };
}

function createFirewallPage() {
  let alive = false;
  let seq = 0;
  let loading = false;
  let busy = false;
  let data = null;
  let filterQ = '';
  let modalApi = null;

  let root = null;
  let statusSlot = null;
  let rulesSlot = null;
  let refreshBtn = null;
  let addBtn = null;
  let updatedEl = null;
  let rulesRefs = null;

  /**
   * Single source of truth for write/read locks: refresh, add, switch and all
   * delete buttons are disabled while a load or a write request is in flight.
   */
  function syncControls() {
    const locked = loading || busy;
    if (refreshBtn) {
      setBtnBusy(refreshBtn, loading);
      refreshBtn.disabled = locked;
    }
    if (addBtn) addBtn.disabled = locked;
    if (root) {
      root.setAttribute('aria-busy', locked ? 'true' : 'false');
      root.querySelectorAll('.fw-btn-danger').forEach((b) => {
        b.disabled = locked;
      });
      const sw = root.querySelector('.fw-hero-control .switch');
      if (sw) sw.disabled = locked;
    }
  }

  function setUpdated() {
    if (updatedEl) {
      updatedEl.textContent = I18n.t('firewall.updated', {
        time: fmtTime(new Date(), { timeOnly: true }),
      });
    }
  }

  function errorCardFor(message) {
    return errorCard(message, () => load());
  }

  function renderStatus() {
    const d = data;
    const backend = d.backend;
    const none = backend === 'none';
    const backendBadge = badge(backend, none ? 'muted' : 'info');
    let control;
    if (none || d.enabled === null) {
      control = badge(I18n.t('firewall.notConfigured'), 'muted');
    } else if (d.can_toggle) {
      const sw = h('button', {
        type: 'button',
        class: 'switch',
        role: 'switch',
        'aria-checked': d.enabled ? 'true' : 'false',
        'aria-label': I18n.t('firewall.enabled'),
        title: I18n.t('firewall.toggleTitle'),
        disabled: busy || loading,
        onclick: handleToggle,
      });
      control = h(
        'div',
        { class: 'fw-toggle' },
        sw,
        badge(
          d.enabled ? I18n.t('common.enabled') : I18n.t('common.disabled'),
          d.enabled ? 'ok' : 'muted'
        )
      );
    } else {
      control = badge(
        d.enabled ? I18n.t('common.enabled') : I18n.t('common.disabled'),
        d.enabled ? 'ok' : 'muted'
      );
    }
    const hero = h(
      'div',
      { class: 'fw-hero' },
      h('span', { class: 'fw-hero-icon', 'aria-hidden': 'true' }, icon('shield', 24)),
      h(
        'div',
        { class: 'fw-hero-text' },
        h('div', { class: 'card-title' }, I18n.t('firewall.status')),
        h(
          'div',
          { class: 'card-sub fw-hero-sub' },
          h('span', { class: 'fw-backend-label' }, I18n.t('firewall.backend')),
          backendBadge
        )
      ),
      h('div', { class: 'fw-hero-control' }, control)
    );
    const parts = [hero];
    if (none) {
      parts.push(h('div', { class: 'fw-banner-slot' }, banner(I18n.t('firewall.noneHint'), 'info')));
    } else if (!d.can_toggle) {
      parts.push(
        h('div', { class: 'fw-banner-slot' }, banner(I18n.t('firewall.readOnlyHint'), 'info'))
      );
    }

    const kvItems = [
      h(
        'div',
        { class: 'kv-item' },
        h('span', { class: 'kv-label' }, I18n.t('firewall.backend')),
        h('span', { class: 'kv-value mono' }, backend)
      ),
      h(
        'div',
        { class: 'kv-item' },
        h('span', { class: 'kv-label' }, I18n.t('firewall.enabled')),
        h(
          'span',
          { class: 'kv-value' },
          none || d.enabled === null
            ? I18n.t('firewall.notConfigured')
            : d.enabled
              ? I18n.t('common.enabled')
              : I18n.t('common.disabled')
        )
      ),
    ];
    if (d.default_in) {
      kvItems.push(
        h(
          'div',
          { class: 'kv-item' },
          h('span', { class: 'kv-label' }, I18n.t('firewall.defaultIn')),
          h('span', { class: 'kv-value' }, firewallPolicyBadge(d.default_in))
        )
      );
    }
    if (d.default_out) {
      kvItems.push(
        h(
          'div',
          { class: 'kv-item' },
          h('span', { class: 'kv-label' }, I18n.t('firewall.defaultOut')),
          h('span', { class: 'kv-value' }, firewallPolicyBadge(d.default_out))
        )
      );
    }
    if (d.total !== null && d.total !== undefined) {
      kvItems.push(
        h(
          'div',
          { class: 'kv-item' },
          h('span', { class: 'kv-label' }, I18n.t('firewall.rules')),
          h('span', { class: 'kv-value mono' }, fmtNumber(d.total))
        )
      );
    }
    parts.push(h('div', { class: 'kv fw-kv' }, kvItems));

    if (d.profiles.length) {
      const chips = d.profiles.map((rawProfile) => {
        const prof = rawProfile && typeof rawProfile === 'object' ? rawProfile : {};
        const on = Boolean(prof.enabled);
        return h(
          'div',
          { class: 'fw-profile' },
          h(
            'div',
            { class: 'fw-profile-head' },
            h('span', { class: 'fw-profile-name' }, prof.name ? String(prof.name) : '—'),
            badge(on ? I18n.t('common.enabled') : I18n.t('common.disabled'), on ? 'ok' : 'muted')
          ),
          h(
            'div',
            { class: 'fw-profile-policy muted' },
            I18n.t('firewall.profilePolicy', {
              in: prof.default_in ? firewallPolicyText(prof.default_in) : '—',
              out: prof.default_out ? firewallPolicyText(prof.default_out) : '—',
            })
          )
        );
      });
      parts.push(
        h(
          'div',
          { class: 'fw-profiles' },
          h('div', { class: 'fw-sub-label' }, I18n.t('firewall.profiles')),
          h('div', { class: 'fw-profile-grid' }, chips)
        )
      );
    }
    statusSlot.replaceChildren(h('div', { class: 'card fw-status-card' }, parts));
  }

  function matchRule(rule, q) {
    const r = rule && typeof rule === 'object' ? rule : {};
    const hay = [
      r.id,
      r.name,
      r.direction,
      firewallDirectionLabel(r.direction),
      r.action,
      firewallPolicyText(r.action),
      r.protocol,
      r.port,
    ]
      .filter((v) => v !== null && v !== undefined && v !== '')
      .join(' ')
      .toLowerCase();
    return hay.includes(q);
  }

  function renderRuleRow(rawRule) {
    const rule = rawRule && typeof rawRule === 'object' ? rawRule : {};
    const id = rule.id !== null && rule.id !== undefined ? String(rule.id) : '';
    const name = rule.name ? String(rule.name) : id || '—';
    const proto = String(rule.protocol || '').trim().toLowerCase();
    const enabled = rule.enabled === undefined ? true : Boolean(rule.enabled);
    const cells = [
      h(
        'td',
        { class: 'fw-name-cell' },
        h(
          'div',
          { class: 'fw-name-wrap', title: id || name },
          h('span', { class: 'fw-rule-name', title: name }, name),
          id && id !== name
            ? h('span', { class: 'fw-rule-id mono muted', title: id }, shortened(id, 28))
            : null
        )
      ),
      h('td', { class: 'fw-dir-cell' }, firewallDirectionLabel(rule.direction)),
      h('td', {}, firewallActionBadge(rule.action)),
      h(
        'td',
        {},
        proto
          ? badge(proto.toUpperCase(), proto === 'tcp' ? 'info' : proto === 'udp' ? 'warn' : 'muted')
          : badge('—', 'muted')
      ),
      h(
        'td',
        { class: 'mono fw-port-cell' },
        (() => {
          const portText = firewallPortText(rule.port);
          if (portText === '—') return '—';
          return h('span', { class: 'fw-port-text', title: portText }, portText);
        })()
      ),
      h(
        'td',
        {},
        badge(
          enabled ? I18n.t('common.enabled') : I18n.t('common.disabled'),
          enabled ? 'ok' : 'muted'
        )
      ),
    ];
    if (data.can_delete) {
      const delBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm fw-btn-danger',
          title: `${I18n.t('firewall.deleteTitle')}${id ? ` · ${id}` : ''}`,
          disabled: busy || loading,
          onclick: () => handleDelete(rule, delBtn),
        },
        icon('trash', 14),
        h('span', {}, I18n.t('common.delete'))
      );
      cells.push(h('td', { class: 'actions' }, delBtn));
    }
    return h('tr', {}, cells);
  }

  function fillRuleRows() {
    if (!rulesRefs || !data || !rulesRefs.tbody.isConnected) return;
    const rules = data.rules;
    const q = filterQ.trim().toLowerCase();
    const filtered = q ? rules.filter((r) => matchRule(r, q)) : rules;
    if (rulesRefs.countEl) {
      rulesRefs.countEl.textContent = q
        ? `${fmtNumber(filtered.length)} / ${fmtNumber(rules.length)}`
        : '';
    }
    if (!filtered.length) {
      rulesRefs.tbody.replaceChildren(
        h(
          'tr',
          {},
          h(
            'td',
            { colspan: String(rulesRefs.cols) },
            emptyState(I18n.t('firewall.noMatch'))
          )
        )
      );
      return;
    }
    rulesRefs.tbody.replaceChildren(...filtered.map((rule) => renderRuleRow(rule)));
  }

  function renderRules() {
    const rules = data.rules;
    const total = data.total !== null ? data.total : rules.length;
    const truncated = Boolean(data.truncated) || (data.total !== null && data.total > rules.length);
    const countText = h('span', { class: 'muted fw-count-text' });
    const titleWrap = h(
      'div',
      { class: 'fw-card-title-wrap' },
      h(
        'div',
        { class: 'card-title fw-card-title' },
        icon('firewall', 16),
        h('span', {}, I18n.t('firewall.rules')),
        badge(String(rules.length), 'muted'),
        countText
      )
    );
    const input = h('input', {
      class: 'input input-sm fw-search',
      type: 'search',
      placeholder: I18n.t('firewall.searchRules'),
      'aria-label': I18n.t('firewall.searchRules'),
      value: filterQ,
    });
    const parts = [
      h(
        'div',
        { class: 'card-head fw-rules-head' },
        titleWrap,
        rules.length
          ? h('div', { class: 'fw-search-wrap' }, icon('search', 15), input)
          : null
      ),
    ];
    if (truncated) {
      parts.push(
        h(
          'div',
          { class: 'fw-truncated' },
          banner(
            I18n.t('firewall.truncatedHint', {
              shown: fmtNumber(rules.length),
              total: fmtNumber(total),
            }),
            'info'
          )
        )
      );
    }
    if (!rules.length) {
      parts.push(emptyState(I18n.t('firewall.noRules')));
      rulesSlot.replaceChildren(h('div', { class: 'card fw-rules-card' }, parts));
      rulesRefs = null;
      return;
    }
    const tbody = h('tbody');
    const columns = 6 + (data.can_delete ? 1 : 0);
    const table = h(
      'table',
      { class: 'data fw-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('firewall.colName')),
          h('th', {}, I18n.t('firewall.colDirection')),
          h('th', {}, I18n.t('firewall.colAction')),
          h('th', {}, I18n.t('firewall.colProtocol')),
          h('th', {}, I18n.t('firewall.colPort')),
          h('th', {}, I18n.t('firewall.colEnabled')),
          data.can_delete ? h('th', { class: 'actions' }, I18n.t('common.actions')) : null
        )
      ),
      tbody
    );
    parts.push(h('div', { class: 'table-wrap fw-table-wrap' }, table));
    rulesSlot.replaceChildren(
      h('div', { class: 'card fw-rules-card fw-rules-card-table' }, parts)
    );
    rulesRefs = { tbody, countEl: countText, input, cols: columns };
    input.addEventListener('input', () => {
      filterQ = input.value;
      fillRuleRows();
    });
    fillRuleRows();
  }

  function render() {
    if (!data) return;
    if (addBtn) addBtn.hidden = !data.can_add;
    renderStatus();
    renderRules();
    syncControls();
  }

  async function afterWrite(res) {
    if (!alive) return;
    busy = false;
    if (res && typeof res === 'object' && typeof res.backend === 'string' && res.backend) {
      data = normalizeFirewall(res);
      render();
      syncControls();
    } else {
      await load({ silent: true });
    }
  }

  async function handleToggle() {
    if (!alive || busy || loading || !data || !data.can_toggle || data.enabled === null) return;
    const next = !data.enabled;
    const ok = await askConfirm({
      title: I18n.t('firewall.toggleTitle'),
      message: I18n.t(next ? 'firewall.enableConfirm' : 'firewall.disableConfirm'),
      confirmText: I18n.t('common.confirm'),
      danger: !next,
    });
    if (!ok || !alive || busy || loading) return;
    busy = true;
    syncControls();
    let res = null;
    let err = null;
    try {
      res = await api.post('/api/firewall/action', { action: 'toggle', enabled: next });
    } catch (e) {
      err = e;
    }
    if (!alive) return;
    if (err) {
      busy = false;
      toast(errText(err), 'error');
      syncControls();
      return;
    }
    toast(I18n.t(next ? 'firewall.toggledOn' : 'firewall.toggledOff'), 'success');
    await afterWrite(res);
  }

  async function handleDelete(rule, btn) {
    if (!alive || busy || loading || !data || !data.can_delete) return;
    const name = rule.name ? String(rule.name) : String(rule.id || '');
    const ok = await askConfirm({
      title: I18n.t('firewall.deleteTitle'),
      message: I18n.t('firewall.deleteConfirm', { name }),
      confirmText: I18n.t('common.delete'),
      danger: true,
    });
    if (!ok || !alive || busy || loading) return;
    busy = true;
    if (btn) btn.disabled = true;
    syncControls();
    let res = null;
    let err = null;
    try {
      res = await api.post('/api/firewall/action', { action: 'delete', id: rule.id });
    } catch (e) {
      err = e;
    }
    if (!alive) return;
    if (err) {
      busy = false;
      toast(errText(err), 'error');
      syncControls();
      return;
    }
    toast(I18n.t('firewall.deleted'), 'success');
    await afterWrite(res);
  }

  function openAddModal() {
    if (!alive || busy || loading || !data || !data.can_add) return;
    if (modalApi) {
      const prev = modalApi;
      modalApi = null;
      try {
        prev.close();
      } catch {
        /* ignore */
      }
    }
    let submitting = false;
    let submitBtn = null;
    const nameInput = h('input', {
      class: 'input',
      type: 'text',
      maxlength: '128',
      autocomplete: 'off',
      spellcheck: 'false',
      placeholder: I18n.t('firewall.ruleNamePlaceholder'),
      required: true,
    });
    const dirSel = h(
      'select',
      { class: 'select' },
      h('option', { value: 'inbound' }, I18n.t('firewall.dirInbound')),
      h('option', { value: 'outbound' }, I18n.t('firewall.dirOutbound'))
    );
    dirSel.value = 'inbound';
    const actSel = h(
      'select',
      { class: 'select' },
      h('option', { value: 'allow' }, I18n.t('firewall.actionAllow')),
      h('option', { value: 'block' }, I18n.t('firewall.actionBlock'))
    );
    actSel.value = 'allow';
    const protoSel = h(
      'select',
      { class: 'select' },
      h('option', { value: 'tcp' }, 'TCP'),
      h('option', { value: 'udp' }, 'UDP'),
      h('option', { value: 'any' }, 'ANY')
    );
    protoSel.value = 'tcp';
    const portInput = h('input', {
      class: 'input',
      type: 'number',
      min: '1',
      max: '65535',
      step: '1',
      inputmode: 'numeric',
      required: true,
      placeholder: '80',
    });
    const portHint = h('div', { class: 'field-hint' }, I18n.t('firewall.portHint'));
    protoSel.addEventListener('change', () => {
      portHint.textContent =
        protoSel.value === 'any'
          ? I18n.t('firewall.portAnyHint')
          : I18n.t('firewall.portHint');
      clearErr();
    });
    const errBox = h('div', { class: 'form-error', role: 'alert', hidden: true });
    function clearErr() {
      errBox.replaceChildren();
      errBox.hidden = true;
    }
    function showErr(message) {
      errBox.replaceChildren(icon('warning', 16), h('span', {}, message));
      errBox.hidden = false;
    }
    nameInput.addEventListener('input', clearErr);
    portInput.addEventListener('input', clearErr);

    async function submit(ev) {
      if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
      if (submitting || !alive) return;
      clearErr();
      const name = nameInput.value.trim();
      const portRaw = portInput.value.trim();
      if (!name) {
        showErr(I18n.t('firewall.ruleNameRequired'));
        nameInput.focus();
        return;
      }
      if (name.length > 128) {
        showErr(I18n.t('firewall.ruleNameTooLong'));
        nameInput.focus();
        return;
      }
      const portNum = Number(portRaw);
      if (!/^\d+$/.test(portRaw) || !Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
        showErr(I18n.t('firewall.portInvalid'));
        portInput.focus();
        return;
      }
      submitting = true;
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.classList.add('is-loading');
      }
      const body = {
        action: 'add',
        rule: {
          name,
          direction: dirSel.value,
          action: actSel.value,
          protocol: protoSel.value,
          port: portNum,
        },
      };
      let res = null;
      let err = null;
      try {
        res = await api.post('/api/firewall/action', body);
      } catch (e) {
        err = e;
      }
      submitting = false;
      if (!alive) return;
      if (err) {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.classList.remove('is-loading');
        }
        showErr(errText(err));
        return;
      }
      if (modalApi) {
        const m = modalApi;
        modalApi = null;
        try {
          m.close();
        } catch {
          /* ignore */
        }
      }
      toast(I18n.t('firewall.added'), 'success');
      await afterWrite(res);
    }

    const form = h(
      'form',
      { class: 'fw-form', novalidate: true, onsubmit: (ev) => submit(ev) },
      errBox,
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('firewall.ruleName')),
        nameInput
      ),
      h(
        'div',
        { class: 'fw-form-row' },
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('firewall.direction')),
          dirSel
        ),
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('firewall.action')),
          actSel
        )
      ),
      h(
        'div',
        { class: 'fw-form-row' },
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('firewall.protocol')),
          protoSel
        ),
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('firewall.port')),
          portInput
        )
      ),
      portHint
    );

    modalApi = modal({
      title: I18n.t('firewall.addTitle'),
      content: form,
      actions: [
        { label: I18n.t('common.cancel'), onclick: (_ev, m) => m.close() },
        { label: I18n.t('common.add'), class: 'btn btn-primary', onclick: (ev) => submit(ev) },
      ],
      onClose: () => {
        modalApi = null;
        submitting = false;
      },
    });
    const footButtons = modalApi.modal.querySelectorAll('.modal-foot .btn');
    submitBtn = footButtons.length ? footButtons[footButtons.length - 1] : null;
  }

  async function load(opts = {}) {
    if (!alive || loading || busy) return;
    loading = true;
    const my = ++seq;
    syncControls();
    if (!data) {
      statusSlot.replaceChildren(
        h('div', { class: 'card' }, spinner(I18n.t('firewall.loading')))
      );
      rulesSlot.replaceChildren();
    }
    try {
      const st = await api.get('/api/firewall');
      // A write that started while this read was in flight wins; discard the
      // possibly stale snapshot instead of overwriting newer state.
      if (!alive || my !== seq || busy) return;
      data = normalizeFirewall(st);
      render();
      setUpdated();
    } catch (err) {
      if (!alive || my !== seq || busy) return;
      if (data) {
        toast(errText(err), 'error');
      } else {
        statusSlot.replaceChildren(errorCardFor(errText(err)));
        rulesSlot.replaceChildren();
        if (addBtn) addBtn.hidden = true;
      }
    } finally {
      if (my === seq) {
        loading = false;
        if (alive) syncControls();
      }
    }
  }

  function cleanup() {
    alive = false;
    seq += 1;
    loading = false;
    busy = false;
    cancelActiveConfirm();
    if (modalApi) {
      const m = modalApi;
      modalApi = null;
      try {
        m.close();
      } catch {
        /* ignore */
      }
    }
    data = null;
    filterQ = '';
    rulesRefs = null;
    root = null;
    statusSlot = null;
    rulesSlot = null;
    refreshBtn = null;
    addBtn = null;
    updatedEl = null;
  }

  return {
    titleKey: 'nav.firewall',
    mount(el) {
      ensurePageCss('pages-net.css');
      alive = true;
      loading = false;
      busy = false;
      data = null;
      filterQ = '';
      rulesRefs = null;

      refreshBtn = makeRefreshButton(() => load());
      updatedEl = h('span', { class: 'muted fw-updated' });
      addBtn = h(
        'button',
        {
          type: 'button',
          class: 'btn fw-add-btn',
          hidden: true,
          onclick: openAddModal,
        },
        icon('plus', 16),
        h('span', {}, I18n.t('firewall.addRule'))
      );
      statusSlot = h('div', { class: 'fw-status-slot' });
      rulesSlot = h('div', { class: 'fw-rules-slot' });

      root = h(
        'div',
        { class: 'page firewall-page' },
        pageHead('nav.firewall', 'firewall.desc', [updatedEl, addBtn, refreshBtn]),
        statusSlot,
        rulesSlot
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
  docker: createDockerPage(),
  network: createNetworkPage(),
  firewall: createFirewallPage(),
};
