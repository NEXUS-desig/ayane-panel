// Ayane Panel UI primitives: DOM builder, icons, toasts, dialogs and formatters.
//
// Stable exports for page modules (Tasks 11–13):
//   h(tag, attrs, ...children)      DOM builder (primary element factory)
//   icon(name, size = 18)           inline SVG element (stroke currentColor)
//   toast(message, type = 'info')   auto-dismissing toast ('info'|'success'|'error'|'warning')
//   confirmDialog({...})            Promise<boolean> confirmation modal
//   modal({ title, content, actions, onClose, wide })
//                                   → { close, el, body, modal, overlay }
//   esc(s)                          HTML escape
//   fmtBytes, fmtPercent, fmtSpeed, fmtTime, fmtDuration, fmtNumber
//   debounce, banner, emptyState, spinner, badge

import { I18n } from './i18n.js';

const SVG_NS = 'http://www.w3.org/2000/svg';

// ---------------------------------------------------------------------------
// DOM builder
// ---------------------------------------------------------------------------

function appendChildren(el, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false || child === true) continue;
    if (typeof child === 'function') continue;
    if (Array.isArray(child)) {
      appendChildren(el, child);
      continue;
    }
    if (child instanceof Node) {
      el.appendChild(child);
      continue;
    }
    el.appendChild(document.createTextNode(String(child)));
  }
}

const UNITLESS_STYLE_PROPS = new Set([
  'opacity',
  'zIndex',
  'fontWeight',
  'lineHeight',
  'flex',
  'flexGrow',
  'flexShrink',
  'order',
  'columnCount',
  'fillOpacity',
  'strokeOpacity',
  'strokeWidth',
  'zoom',
  'gridRow',
  'gridColumn',
  'aspectRatio',
  'tabSize',
  'orphans',
  'widows',
]);

const BOOLEAN_PROPS = new Set([
  'checked',
  'selected',
  'disabled',
  'readOnly',
  'required',
  'multiple',
  'autofocus',
  'hidden',
  'open',
  'muted',
  'controls',
  'loop',
  'novalidate',
  'draggable',
]);

/**
 * Create an element.
 *
 * attrs:
 *  - `class` / `className`: string or array of class names
 *  - `style`: object (camelCase or kebab-case) or CSS string. Numeric values
 *    become `${n}px` except for unitless properties (opacity, zIndex,
 *    fontWeight, lineHeight, flex, flexGrow, flexShrink, order, …) and CSS
 *    custom properties (`--x`: raw string).
 *  - `dataset`: object of data-* values
 *  - `onclick`, `oninput`, `onchange`, `onsubmit`, `onkeydown`, …: listeners
 *  - boolean attributes/properties (`disabled`, `checked`, `hidden`, …): true/false
 *  - `value`: set as a property where available (select/input/textarea/option)
 *  - anything else: setAttribute (true → empty attribute)
 *
 * children: strings/numbers → text nodes; arrays flattened; Nodes appended;
 * null / undefined / false / true skipped.
 */
export function h(tag, attrs, ...children) {
  // Convenience: allow h('span', 'text') / h('div', childNode) / h('div', [..]).
  if (
    attrs instanceof Node ||
    typeof attrs === 'string' ||
    typeof attrs === 'number' ||
    Array.isArray(attrs)
  ) {
    children.unshift(attrs);
    attrs = null;
  }
  const el = document.createElement(tag);
  const deferred = {};
  let selectValue;

  if (attrs && typeof attrs === 'object' && !(attrs instanceof Node)) {
    for (const [key, value] of Object.entries(attrs)) {
      if (key === 'class' || key === 'className') {
        if (value === null || value === undefined || value === false) continue;
        el.className = Array.isArray(value)
          ? value.filter(Boolean).join(' ')
          : String(value);
      } else if (key === 'style') {
        if (value === null || value === undefined || value === false) continue;
        if (typeof value === 'string') {
          el.style.cssText = value;
        } else if (typeof value === 'object') {
          for (const [prop, val] of Object.entries(value)) {
            if (val === null || val === undefined || val === false) continue;
            let cssValue;
            if (typeof val === 'number') {
              if (prop.startsWith('--')) {
                cssValue = String(val); // custom properties keep the raw token
              } else {
                const camel = prop.includes('-')
                  ? prop.replace(/-([a-z])/g, (m, ch) => ch.toUpperCase())
                  : prop;
                cssValue = UNITLESS_STYLE_PROPS.has(camel) ? String(val) : `${val}px`;
              }
            } else {
              cssValue = String(val);
            }
            if (prop.includes('-')) el.style.setProperty(prop, cssValue);
            else el.style[prop] = cssValue;
          }
        }
      } else if (key === 'dataset') {
        if (value && typeof value === 'object') {
          for (const [dk, dv] of Object.entries(value)) {
            if (dv === null || dv === undefined) continue;
            el.dataset[dk] = String(dv);
          }
        }
      } else if (key.startsWith('on') && key.length > 2 && typeof value === 'function') {
        el.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === 'value') {
        deferred.value = value;
        if (tag === 'select') selectValue = value;
      } else if (BOOLEAN_PROPS.has(key)) {
        deferred[key] = value;
      } else if (value === null || value === undefined || value === false) {
        continue;
      } else if (value === true) {
        el.setAttribute(key, '');
      } else {
        el.setAttribute(key, String(value));
      }
    }
  }

  for (const [key, value] of Object.entries(deferred)) {
    if (value === null || value === undefined) continue;
    const prop = key;
    if (prop in el) {
      try {
        el[prop] = value;
        continue;
      } catch {
        /* fall through to attribute */
      }
    }
    if (value === true) el.setAttribute(prop.toLowerCase(), '');
    else if (value !== false) el.setAttribute(prop.toLowerCase(), String(value));
  }

  appendChildren(el, children);

  if (tag === 'select' && selectValue !== undefined && selectValue !== null) {
    el.value = String(selectValue);
  }
  return el;
}

// ---------------------------------------------------------------------------
// HTML escape
// ---------------------------------------------------------------------------

/** Escape a value for interpolation into HTML markup. */
export function esc(s) {
  return String(s === null || s === undefined ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ---------------------------------------------------------------------------
// Icons (inline SVG, stroke currentColor, 24×24 viewBox)
// ---------------------------------------------------------------------------

const STORE_ICON_PATH =
  '<path d="M4 9.5L5.6 4h12.8L20 9.5"/><path d="M4 9.5h16"/><path d="M5.5 9.5V20h13V9.5"/><path d="M9.5 20v-5.5h5V20"/><path d="M9 6.8h6"/>';

const ICONS = {
  dashboard:
    '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
  monitor: '<path d="M3 12h4l2.5-7 4 14 2.5-7H21"/>',
  processes:
    '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>',
  services:
    '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z"/><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5"/>',
  startup:
    '<path d="M12 3v12"/><path d="M7 8l5-5 5 5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
  tasks:
    '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/><path d="M12 14v3l2 1"/>',
  users:
    '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/><path d="M16 4.5a3.5 3.5 0 0 1 0 7"/><path d="M17 14.5a5.5 5.5 0 0 1 4.5 5.5"/>',
  logs: '<path d="M6 3h9l4 4v14H6z"/><path d="M15 3v4h4M9 12h7M9 16h7M9 8h3"/>',
  files:
    '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  terminal:
    '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3M13 15h4"/>',
  docker:
    '<rect x="4" y="11" width="16" height="8" rx="1.5"/><path d="M8 11V7h4v4M12 11V7h4v4M8 7V4h4v3"/>',
  network:
    '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="M12 7.5V12M12 12L6.5 17M12 12l5.5 5"/>',
  firewall:
    '<path d="M12 3l8 3v6c0 4.5-3.2 7.8-8 9-4.8-1.2-8-4.5-8-9V6z"/><path d="M9 12h6M12 9v6"/>',
  settings:
    '<circle cx="12" cy="12" r="3.2"/><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2.1 2.1M16.6 16.6l2.1 2.1M18.7 5.3l-2.1 2.1M7.4 16.6l-2.1 2.1"/>',
  logout:
    '<path d="M10 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4"/><path d="M15 8l4 4-4 4M19 12H9"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  close: '<path d="M6 6l12 12M18 6L6 18"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.5M12 19v2.5M2.5 12H5M19 12h2.5M5.3 5.3l1.8 1.8M16.9 16.9l1.8 1.8M18.7 5.3l-1.8 1.8M7.1 16.9l-1.8 1.8"/>',
  moon: '<path d="M20.5 14A8.5 8.5 0 0 1 10 3.5 8.5 8.5 0 1 0 20.5 14z"/>',
  globe:
    '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.8 3 2.8 15 0 18M12 3c-2.8 3-2.8 15 0 18"/>',
  refresh:
    '<path d="M20 11a8 8 0 0 0-14.5-4.5L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.5 4.5L20 16"/><path d="M20 20v-4h-4"/>',
  play: '<path d="M7 4.5l12 7.5-12 7.5z"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="1.5"/>',
  trash:
    '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6"/>',
  edit: '<path d="M4 20l1-4L16.5 4.5a2.1 2.1 0 0 1 3 3L8 19z"/><path d="M14.5 6.5l3 3"/>',
  download:
    '<path d="M12 4v11M7.5 11L12 15.5 16.5 11M4 19h16"/>',
  upload: '<path d="M12 16V5M7.5 9.5L12 5l4.5 4.5M4 19h16"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
  check: '<path d="M4.5 12.5l5 5 10-11"/>',
  warning:
    '<path d="M12 3.5L2.5 20h19z"/><path d="M12 9.5v5M12 17.2v.3"/>',
  chevron: '<path d="M6 9l6 6 6-6"/>',
  back: '<path d="M15 5l-7 7 7 7"/>',
  power: '<path d="M12 3v9"/><path d="M6.3 6.8a8 8 0 1 0 11.4 0"/>',
  restart:
    '<path d="M4 12a8 8 0 1 0 2.5-5.8L4 8.5"/><path d="M4 4v4.5h4.5"/>',
  // Extra convenience icons used by pages.
  store: STORE_ICON_PATH,
  // Sidebar nav resolves icons by page name; the "apps" page uses the store icon.
  apps: STORE_ICON_PATH,
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.8v.2"/>',
  lock:
    '<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/>',
  save: '<path d="M5 3h11l3 3v15H5z"/><path d="M8 3v5h7V3M8 21v-7h8v7"/>',
  folder:
    '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  file: '<path d="M6 3h9l4 4v14H6z"/><path d="M15 3v4h4"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  cpu: '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>',
  memory:
    '<rect x="3" y="7" width="18" height="10" rx="2"/><path d="M7 7v10M11 7v10M15 7v10M7 11h1M11 11h1M15 11h1"/>',
  disk: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 14h18"/><circle cx="7" cy="16.5" r=".8"/>',
  shield:
    '<path d="M12 3l8 3v6c0 4.5-3.2 7.8-8 9-4.8-1.2-8-4.5-8-9V6z"/>',
  'chevron-down': '<path d="M6 9l6 6 6-6"/>',
  'chevron-right': '<path d="M9 6l6 6-6 6"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  external: '<path d="M14 4h6v6M20 4l-9 9M10 6H5v13h13v-5"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  list: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
  fallback: '<circle cx="12" cy="12" r="8"/>',
};

/**
 * Return an inline SVG icon element (stroke: currentColor, fill: none).
 * Unknown names fall back to a plain circle.
 */
export function icon(name, size = 18) {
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
  svg.innerHTML = ICONS[name] || ICONS.fallback;
  return svg;
}

// ---------------------------------------------------------------------------
// Toasts
// ---------------------------------------------------------------------------

let toastWrap = null;

function ensureToastWrap() {
  if (toastWrap && toastWrap.isConnected) return toastWrap;
  toastWrap = document.querySelector('.toast-wrap');
  if (!toastWrap) {
    toastWrap = h('div', {
      class: 'toast-wrap',
      role: 'region',
      'aria-live': 'polite',
    });
    document.body.appendChild(toastWrap);
  }
  return toastWrap;
}

/**
 * Show a toast (stacked top-right, auto-dismiss ~3.5s).
 * @param {string} message
 * @param {'info'|'success'|'error'|'warning'} [type]
 * @returns {() => void} dismiss function
 */
export function toast(message, type = 'info') {
  const kind = ['info', 'success', 'error', 'warning'].includes(type) ? type : 'info';
  const wrap = ensureToastWrap();
  const iconName =
    kind === 'success' ? 'check' : kind === 'error' || kind === 'warning' ? 'warning' : 'info';
  const node = h(
    'div',
    {
      class: `toast toast-${kind}`,
      role: kind === 'error' || kind === 'warning' ? 'alert' : 'status',
    },
    h('span', { class: 'toast-icon' }, icon(iconName, 16)),
    h('span', { class: 'toast-msg' }, String(message === null || message === undefined ? '' : message)),
    h(
      'button',
      {
        type: 'button',
        class: 'toast-close',
        'aria-label': I18n.t('common.close'),
        onclick: (ev) => {
          ev.stopPropagation();
          dismiss();
        },
      },
      icon('close', 14)
    )
  );
  let timer = null;
  let closed = false;
  function dismiss() {
    if (closed) return;
    closed = true;
    if (timer) clearTimeout(timer);
    node.classList.add('toast-out');
    setTimeout(() => {
      node.remove();
      if (wrap && wrap.isConnected && wrap.childNodes.length === 0) wrap.remove();
    }, 190);
  }
  wrap.appendChild(node);
  timer = setTimeout(dismiss, 3500);
  node.addEventListener('mouseenter', () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  });
  node.addEventListener('mouseleave', () => {
    if (!closed && !timer) timer = setTimeout(dismiss, 2000);
  });
  return dismiss;
}

// ---------------------------------------------------------------------------
// Modal / confirm dialog
// ---------------------------------------------------------------------------

let modalSeq = 0;

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

function getFocusable(root) {
  return Array.from(root.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (el) => el.getClientRects().length > 0 && el.getAttribute('aria-hidden') !== 'true'
  );
}

function handleTabTrap(container, event) {
  if (event.key !== 'Tab') return;
  const items = getFocusable(container);
  if (items.length === 0) {
    event.preventDefault();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  if (!container.contains(active)) {
    event.preventDefault();
    first.focus();
    return;
  }
  if (event.shiftKey && active === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && active === last) {
    event.preventDefault();
    first.focus();
  }
}

function focusEl(el) {
  if (!el || typeof el.focus !== 'function') return;
  try {
    el.focus({ preventScroll: true });
  } catch {
    try {
      el.focus();
    } catch {
      /* ignore */
    }
  }
}

function restoreFocus(previous) {
  if (previous && document.contains(previous)) focusEl(previous);
}

/**
 * Open a modal dialog.
 *
 * @param {object} opts
 * @param {string|Node} [opts.title]
 * @param {Node|string} [opts.content]  content node (or plain text)
 * @param {{ label: string|Node, class?: string, onclick?: (ev, api) => void, disabled?: boolean }[]} [opts.actions]
 *        Each action button's `onclick(ev, api)` is called; the modal does NOT
 *        auto-close — call `api.close()` yourself.
 * @param {() => void} [opts.onClose]
 * @param {boolean} [opts.wide]
 * @returns {{ close: () => void, el: HTMLElement, body: HTMLElement, modal: HTMLElement, overlay: HTMLElement }}
 *          `el` is the overlay root; `modal` is the dialog card; `body` is `.modal-body`.
 */
export function modal({ title, content, actions = [], onClose, wide = false } = {}) {
  const previousFocus = document.activeElement;
  const titleId = `ayane-modal-title-${++modalSeq}`;
  let closed = false;

  const closeBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-ghost modal-x',
      'aria-label': I18n.t('common.close'),
      title: I18n.t('common.close'),
    },
    icon('close', 16)
  );

  const head = h(
    'div',
    { class: 'modal-head' },
    h(
      'h3',
      { class: 'modal-title', id: titleId },
      title === null || title === undefined ? '' : title instanceof Node ? title : String(title)
    ),
    closeBtn
  );

  const bodyEl = h('div', { class: 'modal-body' });
  if (content instanceof Node) bodyEl.appendChild(content);
  else if (content !== null && content !== undefined && content !== false) {
    bodyEl.appendChild(document.createTextNode(String(content)));
  }

  const api = { close: () => {}, el: null, body: bodyEl, modal: null, overlay: null };

  const actionButtons = [];
  for (const action of Array.isArray(actions) ? actions : []) {
    if (!action) continue;
    let cls = 'btn btn-ghost';
    if (action.class) {
      const raw = String(action.class);
      const tokens = raw.split(/\s+/);
      cls = tokens.includes('btn') ? raw : `btn ${raw}`;
    }
    const btn = h(
      'button',
      {
        type: 'button',
        class: cls,
        onclick: (ev) => {
          if (typeof action.onclick === 'function') {
            try {
              action.onclick(ev, api);
            } catch (err) {
              if (typeof console !== 'undefined' && console.error) {
                console.error('[modal] action handler failed:', err);
              }
            }
          }
        },
      },
      action.label === null || action.label === undefined
        ? ''
        : action.label instanceof Node
          ? action.label
          : String(action.label)
    );
    if (action.disabled) btn.disabled = true;
    if (action.title) btn.title = String(action.title);
    actionButtons.push(btn);
  }
  const foot = actionButtons.length
    ? h('div', { class: 'modal-foot' }, actionButtons)
    : null;

  const modalEl = h(
    'div',
    {
      class: `modal${wide ? ' modal-wide' : ''}`,
      role: 'dialog',
      'aria-modal': 'true',
      'aria-labelledby': titleId,
      tabindex: '-1',
    },
    head,
    bodyEl,
    foot
  );

  const overlay = h(
    'div',
    {
      class: 'modal-overlay',
      onmousedown: (ev) => {
        if (ev.target === overlay) close();
      },
    },
    modalEl
  );

  function close() {
    if (closed) return;
    closed = true;
    overlay.remove();
    restoreFocus(previousFocus);
    if (typeof onClose === 'function') {
      try {
        onClose();
      } catch (err) {
        if (typeof console !== 'undefined' && console.error) {
          console.error('[modal] onClose failed:', err);
        }
      }
    }
  }

  closeBtn.addEventListener('click', () => close());
  overlay.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      close();
      return;
    }
    handleTabTrap(modalEl, ev);
  });

  api.close = close;
  api.el = overlay;
  api.body = bodyEl;
  api.modal = modalEl;
  api.overlay = overlay;

  document.body.appendChild(overlay);
  const autofocus = modalEl.querySelector('[autofocus]');
  const focusTarget =
    autofocus || getFocusable(bodyEl)[0] || getFocusable(modalEl)[0] || modalEl;
  focusEl(focusTarget);

  return api;
}

/** Pending confirmDialog() entries; see closeAllConfirmDialogs(). */
const activeConfirms = new Set();

/**
 * Confirmation dialog → Promise<boolean> (true = confirm, false = cancel).
 * ESC / overlay click cancels; Enter confirms (unless focus is on Cancel/Close).
 *
 * Every pending dialog is tracked so route changes can dismiss stale overlays
 * (`.confirm-overlay` is appended to document.body, outside the page root).
 *
 * @param {{ title?: string, message?: string, confirmText?: string, cancelText?: string, danger?: boolean }} [opts]
 */
export function confirmDialog({
  title,
  message,
  confirmText,
  cancelText,
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    const previousFocus = document.activeElement;
    const titleId = `ayane-confirm-title-${++modalSeq}`;
    const descId = `ayane-confirm-desc-${++modalSeq}`;
    let settled = false;
    const entry = { close: () => finish(false, false) };

    const cancelBtn = h(
      'button',
      { type: 'button', class: 'btn btn-ghost' },
      cancelText ? String(cancelText) : I18n.t('common.cancel')
    );
    const confirmBtn = h(
      'button',
      { type: 'button', class: `btn ${danger ? 'btn-danger' : 'btn-primary'}` },
      confirmText ? String(confirmText) : I18n.t('common.confirm')
    );
    const closeBtn = h(
      'button',
      {
        type: 'button',
        class: 'btn btn-icon btn-ghost modal-x',
        'aria-label': I18n.t('common.close'),
        title: I18n.t('common.close'),
      },
      icon('close', 16)
    );

    const modalEl = h(
      'div',
      {
        class: 'modal confirm-modal',
        role: danger ? 'alertdialog' : 'dialog',
        'aria-modal': 'true',
        'aria-labelledby': titleId,
        'aria-describedby': descId,
        tabindex: '-1',
      },
      h(
        'div',
        { class: 'modal-head' },
        h(
          'h3',
          { class: 'modal-title', id: titleId },
          title === null || title === undefined ? I18n.t('common.confirm') : String(title)
        ),
        closeBtn
      ),
      h(
        'div',
        { class: 'modal-body' },
        h(
          'p',
          { class: 'confirm-message', id: descId },
          message === null || message === undefined ? '' : String(message)
        )
      ),
      h('div', { class: 'modal-foot' }, cancelBtn, confirmBtn)
    );

    const overlay = h(
      'div',
      {
        class: 'modal-overlay confirm-overlay',
        onmousedown: (ev) => {
          if (ev.target === overlay) finish(false);
        },
      },
      modalEl
    );

    function finish(value, restore = true) {
      if (settled) return;
      settled = true;
      activeConfirms.delete(entry);
      overlay.remove();
      if (restore) restoreFocus(previousFocus);
      resolve(Boolean(value));
    }

    cancelBtn.addEventListener('click', () => finish(false));
    confirmBtn.addEventListener('click', () => finish(true));
    closeBtn.addEventListener('click', () => finish(false));

    overlay.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        finish(false);
        return;
      }
      if (ev.key === 'Enter') {
        if (ev.isComposing) return;
        const active = document.activeElement;
        if (active === cancelBtn || active === closeBtn) return; // native click handles
        ev.preventDefault();
        finish(true);
        return;
      }
      handleTabTrap(modalEl, ev);
    });

    activeConfirms.add(entry);
    document.body.appendChild(overlay);
    focusEl(danger ? cancelBtn : confirmBtn);
  });
}

/**
 * Dismiss every open confirmDialog(): removes its overlay and resolves its
 * pending Promise with `false`. Used on route changes so a stale dialog cannot
 * remain over the next page; focus is not restored because the page that owned
 * the previously focused element is being replaced.
 */
export function closeAllConfirmDialogs() {
  for (const entry of Array.from(activeConfirms)) {
    try {
      entry.close();
    } catch {
      /* ignore */
    }
  }
}

// ---------------------------------------------------------------------------
// Formatting helpers (Intl-based, follow the active I18n language)
// ---------------------------------------------------------------------------

function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

function numberFormat(options) {
  try {
    return new Intl.NumberFormat(I18n.locale(), options);
  } catch {
    return { format: (v) => String(v) };
  }
}

/** Format a byte count: 0 → "0 B", 1536 → "1.5 KB", … (base 1024). */
export function fmtBytes(n, digits = 1) {
  const value = Number(n);
  if (!Number.isFinite(value)) return '—';
  const sign = value < 0 ? '-' : '';
  let v = Math.abs(value);
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  if (i === 0) return `${sign}${Math.round(v)} ${units[0]}`;
  const d = Number.isFinite(Number(digits)) ? Math.max(0, Math.min(6, Number(digits))) : 1;
  return `${sign}${numberFormat({ maximumFractionDigits: d, minimumFractionDigits: 0 }).format(v)} ${units[i]}`;
}

/** Format a percentage value: 42.123 → "42.1%". */
export function fmtPercent(n, digits = 1) {
  const value = Number(n);
  if (!Number.isFinite(value)) return '—';
  const d = Number.isFinite(Number(digits)) ? Math.max(0, Math.min(6, Number(digits))) : 1;
  return `${numberFormat({ maximumFractionDigits: d, minimumFractionDigits: 0 }).format(value)}%`;
}

/** Format a byte rate: 1536 → "1.5 KB/s", 1048576 → "1 MB/s". */
export function fmtSpeed(bytesPerSec) {
  const value = Number(bytesPerSec);
  if (!Number.isFinite(value)) return '—';
  return `${fmtBytes(value, 1)}/s`;
}

/**
 * Format a timestamp with Intl.DateTimeFormat in the active locale.
 * Accepts epoch seconds (< 1e12 → seconds), epoch milliseconds, Date, or a
 * parseable date string. Returns '—' for null/undefined/NaN/invalid values.
 *
 * @param {number|Date|string} ts
 * @param {object} [opts] Intl.DateTimeFormat options plus:
 *        `dateOnly: true` (YYYY-MM-DD) / `timeOnly: true` (HH:MM:SS)
 */
export function fmtTime(ts, opts = {}) {
  if (ts === null || ts === undefined || ts === '') return '—';
  let date;
  if (ts instanceof Date) {
    date = ts;
  } else if (typeof ts === 'number' || (typeof ts === 'string' && ts.trim() !== '' && Number.isFinite(Number(ts)))) {
    const num = Number(ts);
    if (!Number.isFinite(num)) return '—';
    date = new Date(Math.abs(num) < 1e12 ? num * 1000 : num);
  } else {
    date = new Date(ts);
  }
  if (Number.isNaN(date.getTime())) return '—';

  const { dateOnly, timeOnly, ...rest } = opts || {};
  let options;
  if (rest.dateStyle || rest.timeStyle) {
    options = { ...rest };
  } else if (dateOnly) {
    options = { year: 'numeric', month: '2-digit', day: '2-digit', ...rest };
  } else if (timeOnly) {
    options = { hour: '2-digit', minute: '2-digit', second: '2-digit', ...rest };
  } else {
    options = {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      ...rest,
    };
  }
  try {
    return new Intl.DateTimeFormat(I18n.locale(), options).format(date);
  } catch {
    return date.toLocaleString();
  }
}

const DURATION_UNITS = {
  zh: { d: ' 天', h: ' 小时', m: ' 分钟', s: ' 秒' },
  en: { d: 'd', h: 'h', m: 'm', s: 's' },
  ja: { d: '日', h: '時間', m: '分', s: '秒' },
};

/** Format a duration in seconds: 273600 → "3 天 4 小时" / "3d 4h" / "3日 4時間". */
export function fmtDuration(sec) {
  const total = Number(sec);
  if (!Number.isFinite(total)) return '—';
  const s = Math.max(0, Math.floor(total));
  const days = Math.floor(s / 86400);
  const hours = Math.floor((s % 86400) / 3600);
  const minutes = Math.floor((s % 3600) / 60);
  const seconds = s % 60;
  const u = DURATION_UNITS[I18n.lang] || DURATION_UNITS.zh;
  if (days > 0) return `${days}${u.d} ${hours}${u.h}`;
  if (hours > 0) return `${hours}${u.h} ${minutes}${u.m}`;
  if (minutes > 0) return `${minutes}${u.m} ${seconds}${u.s}`;
  return `${seconds}${u.s}`;
}

/** Format a number with locale grouping (digits = max fraction digits, default 0). */
export function fmtNumber(n, digits = 0) {
  const value = Number(n);
  if (!Number.isFinite(value)) return '—';
  const d = Number.isFinite(Number(digits)) ? Math.max(0, Math.min(10, Number(digits))) : 0;
  return numberFormat({ maximumFractionDigits: d, minimumFractionDigits: 0 }).format(value);
}

/** Debounce `fn` by `ms` milliseconds; the returned function has `.cancel()`. */
export function debounce(fn, ms = 250) {
  let timer = null;
  const wrapped = function debounced(...args) {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn.apply(this, args);
    }, ms);
  };
  wrapped.cancel = () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  };
  return wrapped;
}

// ---------------------------------------------------------------------------
// Small presentational helpers
// ---------------------------------------------------------------------------

/** Dismissible banner element. type: 'warn' | 'err' | 'info' | 'ok' (aliases handled). */
export function banner(text, type = 'warn') {
  let kind = 'warn';
  if (type === 'err' || type === 'error' || type === 'danger') kind = 'err';
  else if (type === 'ok' || type === 'success') kind = 'ok';
  else if (type === 'info') kind = 'info';
  const iconName = kind === 'err' ? 'warning' : kind === 'ok' ? 'check' : kind === 'info' ? 'info' : 'warning';
  const node = h(
    'div',
    {
      class: `banner banner-${kind}`,
      role: kind === 'err' ? 'alert' : 'status',
    },
    h('span', { class: 'banner-icon' }, icon(iconName, 16)),
    h('span', { class: 'banner-text' }, String(text === null || text === undefined ? '' : text)),
    h(
      'button',
      {
        type: 'button',
        class: 'banner-close btn btn-icon btn-ghost btn-sm',
        'aria-label': I18n.t('common.close'),
        title: I18n.t('common.close'),
        onclick: () => node.remove(),
      },
      icon('close', 14)
    )
  );
  return node;
}

/** Centered empty-state element. */
export function emptyState(text) {
  const label = text === null || text === undefined ? I18n.t('common.empty') : String(text);
  return h(
    'div',
    { class: 'empty' },
    h('span', { class: 'empty-icon' }, icon('info', 22)),
    h('span', { class: 'empty-text' }, label)
  );
}

/** Loading spinner element with optional label. */
export function spinner(label) {
  return h(
    'div',
    { class: 'spinner-wrap', role: 'status', 'aria-live': 'polite' },
    h('span', { class: 'spinner', 'aria-hidden': 'true' }),
    label ? h('span', { class: 'spinner-label' }, String(label)) : null
  );
}

/**
 * Status pill. kind: 'ok' | 'warn' | 'err' | 'info' | 'muted'
 * (aliases: success→ok, warning→warn, error→err, neutral→muted, danger→err).
 */
export function badge(text, kind = 'muted') {
  let k = 'muted';
  if (kind === 'ok' || kind === 'success') k = 'ok';
  else if (kind === 'warn' || kind === 'warning') k = 'warn';
  else if (kind === 'err' || kind === 'error' || kind === 'danger') k = 'err';
  else if (kind === 'info') k = 'info';
  return h('span', { class: `badge badge-${k}` }, String(text === null || text === undefined ? '' : text));
}

export default {
  h,
  icon,
  toast,
  confirmDialog,
  closeAllConfirmDialogs,
  modal,
  esc,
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
};
