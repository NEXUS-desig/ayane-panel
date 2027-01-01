// Ayane Panel SPA entry point: boot, login view, app shell, hash routing and
// theme/language switching.
//
// Page modules live in ./pages/<group>.js and default-export a map:
//   { <pageName>: { titleKey, mount(el, ctx), unmount() } }
// where ctx = { page: pageName, container: el }. Page modules import api /
// I18n / ui / charts themselves. Tasks 11–13 replace the placeholder modules
// without touching this file.

import { I18n } from './i18n.js';
import { api, ApiError } from './api.js';
import { h, icon, banner, spinner, badge, closeAllConfirmDialogs } from './ui.js';

import corePages from './pages/core.js';
import filesPages from './pages/files.js';
import terminalPages from './pages/terminal.js';
import systemPages from './pages/system.js';
import netPages from './pages/net.js';
import appsPages from './pages/apps.js';
import settingsPages from './pages/settings.js';

const PAGES = {
  ...corePages,
  ...filesPages,
  ...terminalPages,
  ...systemPages,
  ...netPages,
  ...appsPages,
  ...settingsPages,
};

// Sidebar groups (order matters). Labels come from nav.group.* keys.
const NAV_GROUPS = [
  { key: 'nav.group.overview', pages: ['dashboard', 'monitor'] },
  { key: 'nav.group.system', pages: ['processes', 'services', 'logs', 'tasks', 'startup', 'users'] },
  { key: 'nav.group.ops', pages: ['files', 'terminal'] },
  { key: 'nav.group.apps', pages: ['apps'] },
  { key: 'nav.group.network', pages: ['docker', 'network', 'firewall'] },
  { key: 'nav.group.bottom', pages: ['settings'] },
];

const THEME_KEY = 'ayane-panel-theme';
const DEFAULT_PAGE = 'dashboard';
const MOBILE_QUERY = '(max-width: 899px)';

/** 'boot' (initial check) | 'login' | 'shell' */
let view = 'boot';
/** /api/auth/me payload: { user, csrf, is_admin, hostname, os, version } */
let me = null;
/** Currently mounted page: { name, def } | null */
let mountedPage = null;
let renderToken = 0;
let loggingOut = false;

/** Refs into the current shell DOM. */
let shellEls = null;
/** Refs into the current login DOM. */
let loginEls = null;
/** Login view transient state. */
const loginState = {
  noticeKey: null,
  noticeText: '',
  noticeCode: null,
  noticeType: 'info',
  errorCode: null,
  errorMessage: '',
  submitting: false,
};

const LANG_BUTTONS = [
  { code: 'zh', short: '中', full: '中文', label: '中文' },
  { code: 'en', short: 'EN', full: 'EN', label: 'English' },
  { code: 'ja', short: '日', full: '日本語', label: '日本語' },
];

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function appRoot() {
  return document.getElementById('app');
}

function focusElement(el) {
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

function prettyOs(osName) {
  const raw = String(osName || '');
  if (/^windows$/i.test(raw)) return 'Windows';
  if (/^linux$/i.test(raw)) return 'Linux';
  return raw;
}

function brandMark(size = 40) {
  return h(
    'span',
    {
      class: 'brand-mark',
      style: { width: `${size}px`, height: `${size}px`, fontSize: `${Math.round(size * 0.56)}px` },
      'aria-hidden': 'true',
    },
    'A'
  );
}

function languageSwitcher(compact = false) {
  return h(
    'div',
    {
      class: `lang-switch${compact ? ' lang-switch-compact' : ' lang-switch-full'}`,
      role: 'group',
      'aria-label': I18n.t('lang.label'),
    },
    LANG_BUTTONS.map((item) => {
      const active = I18n.lang === item.code;
      return h(
        'button',
        {
          type: 'button',
          class: `lang-btn${active ? ' active' : ''}`,
          'aria-pressed': active ? 'true' : 'false',
          'aria-label': item.label,
          title: item.label,
          dataset: { lang: item.code },
          onclick: () => {
            if (I18n.lang !== item.code) I18n.setLang(item.code);
          },
        },
        compact ? item.short : item.full
      );
    })
  );
}

// ---------------------------------------------------------------------------
// Theme
// ---------------------------------------------------------------------------

function readStoredTheme() {
  try {
    const value = window.localStorage.getItem(THEME_KEY);
    return value === 'light' || value === 'dark' ? value : null;
  } catch {
    return null;
  }
}

function systemTheme() {
  try {
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches
      ? 'dark'
      : 'light';
  } catch {
    return 'light';
  }
}

function currentTheme() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}

function updateThemeToggles() {
  const dark = currentTheme() === 'dark';
  const label = I18n.t('theme.toggle');
  document.querySelectorAll('.theme-toggle').forEach((btn) => {
    btn.replaceChildren(icon(dark ? 'sun' : 'moon', 18));
    btn.setAttribute('title', `${label} · ${I18n.t(dark ? 'theme.light' : 'theme.dark')}`);
    btn.setAttribute('aria-label', label);
    btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
  });
}

function applyTheme(theme) {
  const next = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  updateThemeToggles();
  return next;
}

function toggleTheme() {
  const next = currentTheme() === 'dark' ? 'light' : 'dark';
  try {
    window.localStorage.setItem(THEME_KEY, next);
  } catch {
    /* storage unavailable — theme still applies for this session */
  }
  applyTheme(next);
}

// ---------------------------------------------------------------------------
// Boot view
// ---------------------------------------------------------------------------

function renderBoot() {
  view = 'boot';
  shellEls = null;
  loginEls = null;
  mountedPage = null;
  document.title = I18n.t('app.title');
  const root = appRoot();
  if (!root) return;
  root.replaceChildren(
    h('div', { class: 'boot-view' }, brandMark(46), spinner(I18n.t('common.loading')))
  );
}

// ---------------------------------------------------------------------------
// Login view
// ---------------------------------------------------------------------------

function showLogin(options = {}) {
  view = 'login';
  shellEls = null;
  loginState.noticeKey = options.noticeKey || null;
  loginState.noticeText = options.noticeText || '';
  loginState.noticeCode = options.noticeCode || null;
  loginState.noticeType = options.noticeType || 'info';
  loginState.errorCode = options.errorCode || null;
  loginState.errorMessage = options.errorMessage || '';
  loginState.submitting = false;
  paintLogin({ preserveInputs: false, focus: true });
}

function loginErrorMessage() {
  if (loginState.errorCode) {
    const translated = I18n.t(loginState.errorCode);
    if (translated && translated !== loginState.errorCode) return translated;
  }
  if (loginState.errorMessage) return loginState.errorMessage;
  if (loginState.errorCode) return I18n.t(loginState.errorCode);
  return '';
}

function paintLogin({ preserveInputs = false, focus = false } = {}) {
  const root = appRoot();
  if (!root) return;

  // Preserve typed credentials / focus across a language-switch re-render.
  const prevUser = loginEls && loginEls.user ? loginEls.user.value : '';
  const prevPass = loginEls && loginEls.pass ? loginEls.pass.value : '';
  let prevFocus = null;
  const activeBefore = document.activeElement;
  if (loginEls && loginEls.form) {
    if (activeBefore === loginEls.user) prevFocus = 'user';
    else if (activeBefore === loginEls.pass) prevFocus = 'pass';
    else if (activeBefore && activeBefore.dataset && activeBefore.dataset.lang) {
      prevFocus = `lang:${activeBefore.dataset.lang}`;
    } else if (activeBefore && activeBefore.classList && activeBefore.classList.contains('theme-toggle')) {
      prevFocus = 'theme';
    }
  }

  view = 'login';
  document.title = `${I18n.t('login.title')} · ${I18n.t('app.title')}`;

  // ---- notice -------------------------------------------------------------
  const noticeSlot = h('div', { class: 'login-notice-slot' });
  let noticeMessage = '';
  if (loginState.noticeCode) noticeMessage = I18n.t(loginState.noticeCode);
  else if (loginState.noticeKey) noticeMessage = I18n.t(`login.${loginState.noticeKey}`);
  else if (loginState.noticeText) noticeMessage = loginState.noticeText;
  if (noticeMessage) {
    const noticeEl = banner(noticeMessage, loginState.noticeType);
    const closeBtn = noticeEl.querySelector('.banner-close');
    if (closeBtn) {
      closeBtn.addEventListener('click', () => {
        loginState.noticeKey = null;
        loginState.noticeText = '';
        loginState.noticeCode = null;
      });
    }
    noticeSlot.appendChild(noticeEl);
  }

  // ---- error area ---------------------------------------------------------
  const errorEl = h('div', { class: 'form-error', role: 'alert', hidden: true });

  function updateLoginError() {
    const msg = loginErrorMessage();
    if (msg) {
      errorEl.replaceChildren(icon('warning', 16), h('span', {}, msg));
      errorEl.hidden = false;
    } else {
      errorEl.replaceChildren();
      errorEl.hidden = true;
    }
  }

  // ---- fields -------------------------------------------------------------
  const userInput = h('input', {
    class: 'input',
    type: 'text',
    name: 'username',
    id: 'login-username',
    autocomplete: 'username',
    autocapitalize: 'off',
    spellcheck: 'false',
    placeholder: I18n.t('login.placeholderUser'),
    value: preserveInputs ? prevUser : '',
    required: true,
  });
  const passInput = h('input', {
    class: 'input',
    type: 'password',
    name: 'password',
    id: 'login-password',
    autocomplete: 'current-password',
    placeholder: I18n.t('login.placeholderPass'),
    value: preserveInputs ? prevPass : '',
    required: true,
  });

  const submitBtn = h(
    'button',
    { type: 'submit', class: 'btn btn-primary btn-block login-submit' },
    icon('lock', 16),
    h('span', {}, I18n.t('login.submit'))
  );

  function refreshSubmit() {
    const submitting = Boolean(loginState.submitting);
    submitBtn.disabled = submitting;
    submitBtn.classList.toggle('is-loading', submitting);
    submitBtn.replaceChildren(
      icon(submitting ? 'refresh' : 'lock', 16),
      h('span', {}, I18n.t(submitting ? 'login.submitting' : 'login.submit'))
    );
    userInput.disabled = submitting;
    passInput.disabled = submitting;
    form.setAttribute('aria-busy', submitting ? 'true' : 'false');
  }

  function clearErrorOnInput() {
    if (loginState.errorCode || loginState.errorMessage) {
      loginState.errorCode = null;
      loginState.errorMessage = '';
      updateLoginError();
    }
  }
  userInput.addEventListener('input', clearErrorOnInput);
  passInput.addEventListener('input', clearErrorOnInput);

  // ---- submit -------------------------------------------------------------
  async function onSubmit(ev) {
    ev.preventDefault();
    if (loginState.submitting) return;
    const username = userInput.value.trim();
    const password = passInput.value;
    if (!username || !password) {
      loginState.errorCode = 'login.required';
      loginState.errorMessage = '';
      updateLoginError();
      focusElement(username ? passInput : userInput);
      return;
    }

    loginState.errorCode = null;
    loginState.errorMessage = '';
    updateLoginError();
    loginState.submitting = true;
    refreshSubmit();

    try {
      const result = await api.post('/api/auth/login', { username, password });
      if (result && result.csrf) api.setCsrf(result.csrf);
      const info = await api.get('/api/auth/me');
      me = info || {};
      if (me.csrf) api.setCsrf(me.csrf);
      loginState.submitting = false;
      loginState.errorCode = null;
      loginState.errorMessage = '';
      loginState.noticeKey = null;
      loginState.noticeText = '';
      loginState.noticeCode = null;
      renderShell();
    } catch (err) {
      const code = err instanceof ApiError ? err.code : 'err.unknown';
      const message = err && err.message ? String(err.message) : '';
      loginState.submitting = false;
      loginState.errorCode = code;
      loginState.errorMessage = message;
      if (loginState.errorCode === 'err.login_failed') passInput.value = '';
      if (view === 'login' && loginEls && loginEls.form === form) {
        refreshSubmit();
        updateLoginError();
        if (code === 'err.login_failed') focusElement(passInput);
      } else if (view === 'login') {
        // View was re-rendered mid-request (e.g. language switch): repaint.
        paintLogin({ preserveInputs: false, focus: false });
      }
    }
  }

  const form = h(
    'form',
    { class: 'login-form', novalidate: true, onsubmit: onSubmit },
    noticeSlot,
    errorEl,
    h(
      'label',
      { class: 'field', for: 'login-username' },
      h('span', { class: 'field-label' }, I18n.t('login.username')),
      userInput
    ),
    h(
      'label',
      { class: 'field', for: 'login-password' },
      h('span', { class: 'field-label' }, I18n.t('login.password')),
      passInput
    ),
    submitBtn
  );

  const themeBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-ghost theme-toggle',
      'aria-label': I18n.t('theme.toggle'),
      title: I18n.t('theme.toggle'),
      onclick: toggleTheme,
    },
    icon(currentTheme() === 'dark' ? 'sun' : 'moon', 18)
  );

  const loginEl = h(
    'div',
    { class: 'login-view' },
    h('div', { class: 'login-corner' }, languageSwitcher(false), themeBtn),
    h(
      'main',
      { class: 'login-card' },
      h(
        'div',
        { class: 'login-brand' },
        brandMark(46),
        h(
          'div',
          { class: 'login-brand-text' },
          h('h1', { class: 'login-title' }, I18n.t('app.title')),
          h('p', { class: 'login-tagline' }, I18n.t('app.tagline'))
        )
      ),
      form,
      h('p', { class: 'login-foot' }, h('span', { class: 'login-foot-brand' }, 'AYANE PANEL'))
    )
  );

  root.replaceChildren(loginEl);
  loginEls = {
    form,
    user: userInput,
    pass: passInput,
    errorEl,
    submitBtn,
    noticeSlot,
  };

  refreshSubmit();
  updateLoginError();
  updateThemeToggles();

  if (focus) {
    focusElement(prevUser || prevPass ? passInput : userInput);
  } else if (preserveInputs) {
    if (prevFocus === 'pass') focusElement(passInput);
    else if (prevFocus === 'user') focusElement(userInput);
    else if (prevFocus && prevFocus.startsWith('lang:')) {
      // Keep keyboard focus on the language button that was just activated.
      const btn = loginEl.querySelector(`.lang-btn[data-lang="${prevFocus.slice(5)}"]`);
      if (btn) focusElement(btn);
    } else if (prevFocus === 'theme') {
      const btn = loginEl.querySelector('.theme-toggle');
      if (btn) focusElement(btn);
    }
  }
}

// ---------------------------------------------------------------------------
// Shell view
// ---------------------------------------------------------------------------

function unmountCurrentPage() {
  const mounted = mountedPage;
  mountedPage = null;
  if (mounted && mounted.def && typeof mounted.def.unmount === 'function') {
    try {
      mounted.def.unmount();
    } catch (err) {
      if (typeof console !== 'undefined' && console.error) {
        console.error('[app] page unmount failed:', err);
      }
    }
  }
  // Confirmation dialogs live on document.body (outside the page root), so a
  // pending one would otherwise stay over the next page and block input.
  closeAllConfirmDialogs();
}

function isDrawerOpen() {
  return Boolean(shellEls && shellEls.root.classList.contains('drawer-open'));
}

function isMobileLayout() {
  try {
    return window.matchMedia(MOBILE_QUERY).matches;
  } catch {
    return window.innerWidth < 900;
  }
}

/** Keep the off-canvas sidebar out of the tab order / accessibility tree on mobile when closed. */
function syncSidebarInert() {
  if (!shellEls || !shellEls.sidebar) return;
  const hidden = isMobileLayout() && !isDrawerOpen();
  if (hidden) {
    shellEls.sidebar.setAttribute('inert', '');
    shellEls.sidebar.setAttribute('aria-hidden', 'true');
  } else {
    shellEls.sidebar.removeAttribute('inert');
    shellEls.sidebar.removeAttribute('aria-hidden');
  }
}

function setDrawer(open) {
  if (!shellEls) return;
  const on = Boolean(open);
  const wasOpen = shellEls.root.classList.contains('drawer-open');
  if (!on && wasOpen) {
    // Closing via backdrop / X / nav tap / Escape must not strand focus on a
    // hidden (inert) sidebar: move it to the hamburger button BEFORE marking
    // the sidebar inert / aria-hidden.
    const active = document.activeElement;
    const insideSidebar = Boolean(
      active && shellEls.sidebar && shellEls.sidebar.contains(active)
    );
    if (insideSidebar || !active || active === document.body) {
      if (shellEls.menuBtn) focusElement(shellEls.menuBtn);
    }
  }
  shellEls.root.classList.toggle('drawer-open', on);
  if (shellEls.menuBtn) {
    shellEls.menuBtn.setAttribute('aria-expanded', on ? 'true' : 'false');
  }
  syncSidebarInert();
  if (on) {
    const first = shellEls.sidebar.querySelector('.nav-item');
    if (first) focusElement(first);
  }
}

function updateActiveNav(name) {
  if (!shellEls) return;
  shellEls.nav.querySelectorAll('.nav-item').forEach((item) => {
    const active = item.dataset.page === name;
    item.classList.toggle('active', active);
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });
}

function pageFromHash() {
  const raw = String(window.location.hash || '');
  const match = raw.match(/^#\/?([A-Za-z0-9_-]+)/);
  const name = match ? match[1] : '';
  return name && Object.prototype.hasOwnProperty.call(PAGES, name) ? name : DEFAULT_PAGE;
}

function renderPageError(err, token, pageName) {
  if (token !== renderToken || view !== 'shell' || !shellEls) return;
  const message =
    err && err.message ? String(err.message) : I18n.t('err.unknown');
  shellEls.content.replaceChildren(
    h(
      'div',
      { class: 'page' },
      h('div', { class: 'page-head' }, h('h2', {}, I18n.t(`nav.${pageName}`))),
      h(
        'div',
        { class: 'error-box', role: 'alert' },
        icon('warning', 22),
        h('p', {}, message),
        h(
          'button',
          {
            type: 'button',
            class: 'btn btn-primary btn-sm',
            onclick: () => renderRoute(),
          },
          icon('refresh', 15),
          I18n.t('common.retry')
        )
      )
    )
  );
  if (typeof console !== 'undefined' && console.error) {
    console.error('[app] page mount failed:', err);
  }
}

function renderRoute() {
  if (view !== 'shell' || !shellEls) return;
  const hashName = pageFromHash();
  const resolvedName = Object.prototype.hasOwnProperty.call(PAGES, hashName)
    ? hashName
    : DEFAULT_PAGE;
  const page = PAGES[resolvedName] || { titleKey: `nav.${resolvedName}`, mount() {} };

  // Canonicalize empty/unknown hashes without adding a history entry.
  const canonical = `#/${resolvedName}`;
  if (window.location.hash !== canonical) {
    try {
      window.history.replaceState(null, '', canonical);
    } catch {
      window.location.hash = canonical;
    }
  }

  unmountCurrentPage();
  setDrawer(false);

  // Fresh mount node per route: anything an old page writes after an await
  // lands in a detached <main>, never in the next page's live container.
  const contentEl = h('main', {
    id: 'page-content',
    class: 'content',
    tabindex: '-1',
    'aria-busy': 'false',
  });
  const oldContent = shellEls.content;
  if (oldContent && oldContent.parentNode) {
    oldContent.replaceWith(contentEl);
  } else {
    shellEls.area.appendChild(contentEl);
  }
  shellEls.content = contentEl;

  updateActiveNav(resolvedName);

  const titleKey = page.titleKey || `nav.${resolvedName}`;
  const title = I18n.t(titleKey);
  if (shellEls.title) shellEls.title.textContent = title;
  document.title = `${title} · ${I18n.t('app.title')}`;

  const token = ++renderToken;
  mountedPage = { name: resolvedName, def: page };

  try {
    const result =
      typeof page.mount === 'function'
        ? page.mount(contentEl, { page: resolvedName, container: contentEl })
        : null;
    if (result && typeof result.then === 'function') {
      result.catch((err) => renderPageError(err, token, resolvedName));
    }
  } catch (err) {
    renderPageError(err, token, resolvedName);
  }

  // The document (window) is the scroll container; reset it on navigation.
  try {
    window.scrollTo(0, 0);
  } catch {
    /* ignore */
  }
}

function renderShell() {
  unmountCurrentPage();
  view = 'shell';
  loginEls = null;

  const root = appRoot();
  if (!root) return;

  const info = me || {};
  const hostname = info.hostname || '';
  const osName = info.os || '';
  const userName = info.user || '';
  const isAdmin = Boolean(info.is_admin);
  const version = info.version || '';
  const hostText = `${hostname || '—'}${osName ? ` · ${prettyOs(osName)}` : ''}`;

  // ---- sidebar ------------------------------------------------------------
  const nav = h('nav', { class: 'nav', 'aria-label': I18n.t('nav.main') });
  for (const group of NAV_GROUPS) {
    const pages = group.pages.filter((name) => PAGES[name]);
    if (pages.length === 0) continue;
    nav.appendChild(
      h(
        'div',
        { class: 'nav-group' },
        h('div', { class: 'nav-group-label' }, I18n.t(group.key)),
        pages.map((name) => {
          const page = PAGES[name];
          const labelKey = (page && page.titleKey) || `nav.${name}`;
          return h(
            'a',
            {
              class: 'nav-item',
              href: `#/${name}`,
              dataset: { page: name },
              title: I18n.t(labelKey),
              // Close the mobile drawer even when re-tapping the current page.
              onclick: () => {
                if (isDrawerOpen()) setDrawer(false);
              },
            },
            icon(name, 18),
            h('span', { class: 'nav-label' }, I18n.t(labelKey))
          );
        })
      )
    );
  }

  const hostBadge = h(
    'div',
    { class: 'host-badge', title: hostText },
    h('span', { class: 'dot', 'aria-hidden': 'true' }),
    h('span', { class: 'host-badge-text' }, hostText)
  );

  const sidebar = h(
    'aside',
    { class: 'sidebar', id: 'sidebar', 'aria-label': I18n.t('nav.main') },
    h(
      'div',
      { class: 'sidebar-head' },
      h(
        'div',
        { class: 'brand' },
        brandMark(36),
        h(
          'div',
          { class: 'brand-text' },
          h('div', { class: 'brand-title', title: I18n.t('app.title') }, I18n.t('app.title')),
          hostBadge
        )
      ),
      h(
        'button',
        {
          type: 'button',
          class: 'btn btn-icon btn-ghost sidebar-close',
          'aria-label': I18n.t('common.close'),
          title: I18n.t('common.close'),
          onclick: () => setDrawer(false),
        },
        icon('close', 18)
      )
    ),
    nav,
    h(
      'div',
      { class: 'sidebar-foot' },
      h(
        'div',
        { class: 'sidebar-user' },
        h('span', { class: 'avatar', 'aria-hidden': 'true' }, (userName || '?').slice(0, 1).toUpperCase()),
        h(
          'div',
          { class: 'sidebar-user-info' },
          h('div', { class: 'sidebar-user-name', title: userName }, userName || '—'),
          h(
            'div',
            { class: 'sidebar-user-role' },
            badge(isAdmin ? I18n.t('common.admin') : I18n.t('common.user'), isAdmin ? 'ok' : 'muted'),
            version ? h('span', { class: 'sidebar-version mono', title: `v${version}` }, `v${version}`) : null
          )
        )
      ),
      h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm sidebar-logout',
          onclick: () => {
            logout();
          },
        },
        icon('logout', 16),
        h('span', {}, I18n.t('common.logout'))
      )
    )
  );

  // ---- topbar -------------------------------------------------------------
  const menuBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-ghost topbar-menu',
      'aria-label': I18n.t('nav.menu'),
      title: I18n.t('nav.menu'),
      'aria-controls': 'sidebar',
      'aria-expanded': 'false',
      onclick: () => setDrawer(!isDrawerOpen()),
    },
    icon('menu', 19)
  );

  const titleEl = h('h1', { class: 'topbar-title', id: 'page-title' }, '');

  const hostPills = h(
    'div',
    { class: 'host-pills' },
    hostname ? h('span', { class: 'host-pill', title: hostname }, icon('cpu', 13), hostname) : null,
    osName ? h('span', { class: 'host-pill os', title: osName }, icon('monitor', 13), prettyOs(osName)) : null
  );

  const themeBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-ghost theme-toggle',
      'aria-label': I18n.t('theme.toggle'),
      title: I18n.t('theme.toggle'),
      onclick: toggleTheme,
    },
    icon(currentTheme() === 'dark' ? 'sun' : 'moon', 18)
  );

  const logoutBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-icon btn-ghost topbar-logout',
      'aria-label': I18n.t('common.logout'),
      title: I18n.t('common.logout'),
      onclick: () => {
        logout();
      },
    },
    icon('logout', 18)
  );

  const topbar = h(
    'header',
    { class: 'topbar' },
    menuBtn,
    h('div', { class: 'topbar-title-wrap' }, titleEl),
    h('div', { class: 'topbar-right' }, hostPills, languageSwitcher(true), themeBtn, logoutBtn)
  );

  // ---- content ------------------------------------------------------------
  const bannerSlot = h('div', { class: 'content-banner' });
  if (!isAdmin) {
    bannerSlot.appendChild(banner(I18n.t('banner.needsAdmin'), 'warn'));
  }
  const contentEl = h('main', { id: 'page-content', class: 'content', tabindex: '-1' });
  const areaEl = h('div', { class: 'content-area' }, bannerSlot, contentEl);
  const backdrop = h('div', {
    class: 'sidebar-backdrop',
    'aria-hidden': 'true',
    onclick: () => setDrawer(false),
  });

  const shell = h(
    'div',
    { class: 'app-shell' },
    sidebar,
    backdrop,
    h('div', { class: 'shell-main' }, topbar, areaEl)
  );

  root.replaceChildren(shell);
  shellEls = {
    root: shell,
    sidebar,
    backdrop,
    menuBtn,
    title: titleEl,
    content: contentEl,
    area: areaEl,
    bannerSlot,
    nav,
  };

  syncSidebarInert();
  updateThemeToggles();
  renderRoute();
}

// ---------------------------------------------------------------------------
// Session lifecycle
// ---------------------------------------------------------------------------

function handleUnauthorized() {
  if (view !== 'shell' || loggingOut) return;
  me = null;
  api.setCsrf('');
  unmountCurrentPage();
  shellEls = null;
  showLogin({ noticeKey: 'sessionExpired', noticeType: 'warn' });
}

async function logout() {
  if (loggingOut) return;
  loggingOut = true;
  try {
    await api.post('/api/auth/logout', {});
  } catch (err) {
    // Guard failures: clear the local session and show login anyway.
  } finally {
    loggingOut = false;
  }
  me = null;
  api.setCsrf('');
  unmountCurrentPage();
  shellEls = null;
  showLogin({ noticeKey: 'loggedOut', noticeType: 'info' });
}

// ---------------------------------------------------------------------------
// Global events
// ---------------------------------------------------------------------------

function onHashChange() {
  if (view !== 'shell' || !shellEls) return;
  renderRoute();
}

function onLangChange(ev) {
  if (view === 'shell' && me) {
    // Remember where focus was before the shell is rebuilt; if it was on a
    // language button (or another shell control triggering a programmatic
    // switch), refocus the matching language button afterwards.
    const active = document.activeElement;
    let refocusLang = null;
    if (active && active.dataset && active.dataset.lang) {
      refocusLang = active.dataset.lang;
    } else if (active && active.closest && active.closest('.app-shell')) {
      refocusLang = (ev && ev.detail && ev.detail.lang) || I18n.lang;
    }
    renderShell();
    if (refocusLang && shellEls && shellEls.root) {
      const btn = shellEls.root.querySelector(`.lang-btn[data-lang="${refocusLang}"]`);
      if (btn) focusElement(btn);
    }
    return;
  }
  if (view === 'login') {
    paintLogin({ preserveInputs: true, focus: false });
  } else if (view === 'boot') {
    renderBoot();
  }
}

function onGlobalKeydown(ev) {
  if (ev.key === 'Escape' && isDrawerOpen()) {
    setDrawer(false);
    if (shellEls && shellEls.menuBtn) focusElement(shellEls.menuBtn);
  }
}

// ---------------------------------------------------------------------------
// Startup
// ---------------------------------------------------------------------------

async function init() {
  I18n.init();
  applyTheme(readStoredTheme() || systemTheme());

  window.addEventListener('hashchange', onHashChange);
  window.addEventListener('ayane:lang', onLangChange);
  document.addEventListener('keydown', onGlobalKeydown);

  // Follow OS theme changes unless the user picked a theme explicitly.
  try {
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onSchemeChange = () => {
      if (!readStoredTheme()) applyTheme(systemTheme());
    };
    if (mq.addEventListener) mq.addEventListener('change', onSchemeChange);
    else if (mq.addListener) mq.addListener(onSchemeChange);
  } catch {
    /* matchMedia unavailable */
  }

  // Keep the off-canvas sidebar inert in sync with viewport width.
  try {
    const mqMobile = window.matchMedia(MOBILE_QUERY);
    const onMobileChange = () => syncSidebarInert();
    if (mqMobile.addEventListener) mqMobile.addEventListener('change', onMobileChange);
    else if (mqMobile.addListener) mqMobile.addListener(onMobileChange);
  } catch {
    /* matchMedia unavailable */
  }

  api.onUnauthorized = handleUnauthorized;

  renderBoot();

  try {
    const info = await api.get('/api/auth/me');
    me = info || {};
    if (me.csrf) api.setCsrf(me.csrf);
    renderShell();
  } catch (err) {
    me = null;
    if (err instanceof ApiError && err.status === 401) {
      showLogin({});
    } else {
      // Network failure / server restarting: show login with an explanatory
      // notice so the user can retry once the panel is reachable again.
      showLogin({
        noticeCode: err instanceof ApiError ? err.code : 'err.network',
        noticeType: 'err',
      });
    }
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    init();
  }, { once: true });
} else {
  init();
}
