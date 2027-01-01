// Settings page (Task 13b): account info, panel defaults, password change and
// audit log viewer (GET /api/audit?limit=N).
//
// Default export: { settings: { titleKey: 'nav.settings', mount(el, ctx), unmount() } }

import { I18n } from '../i18n.js';
import { api, ApiError } from '../api.js';
import {
  h,
  icon,
  toast,
  confirmDialog,
  fmtTime,
  fmtNumber,
  banner,
  emptyState,
  spinner,
  badge,
} from '../ui.js';

const AUDIT_LIMITS = [50, 100, 200, 500];
const LANG_OPTIONS = ['zh', 'en', 'ja'];
const THEME_OPTIONS = ['light', 'dark', 'auto'];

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

function prettyOs(osName) {
  const raw = String(osName || '');
  if (/^windows$/i.test(raw)) return 'Windows';
  if (/^linux$/i.test(raw)) return 'Linux';
  return raw;
}

function pageHead(titleKey, descKey) {
  return h(
    'div',
    { class: 'page-head' },
    h('div', {}, h('h2', {}, I18n.t(titleKey)), h('p', { class: 'page-desc' }, I18n.t(descKey)))
  );
}

function kvItem(label, value) {
  return h(
    'div',
    { class: 'kv-item' },
    h('span', { class: 'kv-label' }, label),
    h('span', { class: 'kv-value' }, value)
  );
}

function errorCard(message, onRetry) {
  return h(
    'div',
    { class: 'card settings-error-card' },
    banner(message, 'err'),
    h(
      'div',
      { class: 'settings-error-actions' },
      h(
        'button',
        { type: 'button', class: 'btn btn-primary btn-sm', onclick: onRetry },
        icon('refresh', 15),
        h('span', {}, I18n.t('common.retry'))
      )
    )
  );
}

function normalizeSettings(raw) {
  const s = raw && typeof raw === 'object' ? raw : {};
  const lang = LANG_OPTIONS.includes(s.default_lang) ? s.default_lang : 'zh';
  const theme = THEME_OPTIONS.includes(s.default_theme) ? s.default_theme : 'auto';
  const refresh = Number.isInteger(s.refresh_seconds) ? s.refresh_seconds : 2;
  return {
    default_lang: lang,
    default_theme: theme,
    refresh_seconds: Math.min(30, Math.max(1, refresh)),
    host: s.host ? String(s.host) : '',
    port: s.port !== null && s.port !== undefined ? s.port : '',
    username: s.username ? String(s.username) : '',
    allow_basic_auth: Boolean(s.allow_basic_auth),
  };
}

function createSettingsPage() {
  let alive = false;
  let profileSeq = 0;
  let auditSeq = 0;
  const state = {
    me: null,
    settings: null,
    limit: 200,
    audit: [],
    auditLoaded: false,
  };

  let root = null;
  let profileSlot = null;
  let formsSlot = null;
  let auditBody = null;
  let auditRefreshBtn = null;
  let auditLimitSel = null;
  let auditCountBadge = null;
  let disposeMaintenance = null;

  // --- profile (account + forms) ------------------------------------------

  function renderAccount() {
    const me = state.me || {};
    const username = me.user ? String(me.user) : '—';
    const isAdmin = Boolean(me.is_admin);
    const version = me.version ? String(me.version) : '';
    const hostname = me.hostname ? String(me.hostname) : '—';
    const osName = prettyOs(me.os || '');
    const hostLine = `${hostname}${osName ? ` · ${osName}` : ''}`;
    const roleBadge = () =>
      badge(
        isAdmin ? I18n.t('common.admin') : I18n.t('common.user'),
        isAdmin ? 'ok' : 'muted'
      );
    const head = h(
      'div',
      { class: 'settings-acct-head' },
      h('span', { class: 'settings-avatar', 'aria-hidden': 'true' }, username.slice(0, 1).toUpperCase()),
      h(
        'div',
        { class: 'settings-acct-id' },
        h(
          'div',
          { class: 'settings-acct-name-row' },
          h('span', { class: 'settings-acct-name', title: username }, username),
          roleBadge()
        ),
        h('div', { class: 'muted settings-acct-sub', title: hostLine }, hostLine)
      ),
      version
        ? h('span', { class: 'settings-ver mono', title: I18n.t('settings.version') }, `v${version}`)
        : null
    );
    const kv = h(
      'div',
      { class: 'kv settings-kv' },
      kvItem(I18n.t('common.username'), h('span', { class: 'mono' }, username)),
      kvItem(I18n.t('settings.role'), roleBadge()),
      kvItem(I18n.t('settings.hostname'), h('span', { class: 'mono' }, hostname)),
      kvItem(I18n.t('settings.os'), osName || '—'),
      kvItem(
        I18n.t('settings.version'),
        version ? h('span', { class: 'mono' }, `v${version}`) : '—'
      )
    );
    profileSlot.replaceChildren(
      h(
        'div',
        { class: 'card settings-account' },
        h(
          'div',
          { class: 'card-head' },
          h(
            'div',
            {},
            h(
              'div',
              { class: 'card-title settings-card-title' },
              icon('users', 16),
              h('span', {}, I18n.t('settings.account'))
            ),
            h('div', { class: 'card-sub' }, I18n.t('settings.accountDesc'))
          )
        ),
        head,
        kv
      )
    );
  }

  // --- panel update & self-check -------------------------------------------

  function buildMaintenanceCards() {
    let pollTimer = null;
    let waitTimer = null;
    let disposeCheck = () => {};
    disposeMaintenance = () => {
      if (pollTimer) clearInterval(pollTimer);
      if (waitTimer) clearInterval(waitTimer);
      pollTimer = null;
      waitTimer = null;
      disposeCheck();
    };

    // ---- update card ----
    const currentVersion = (state.me && state.me.version) || '';
    const updateStatus = h('div', { class: 'settings-update-status' });
    const updateLog = h('pre', { class: 'mono settings-update-log' });
    const updateLogWrap = h(
      'div',
      { class: 'settings-update-log-wrap', hidden: true },
      h('div', { class: 'field-label' }, I18n.t('settings.update.log')),
      updateLog
    );
    const checkBtn = h(
      'button',
      { type: 'button', class: 'btn' },
      icon('refresh', 14),
      h('span', {}, I18n.t('settings.update.check'))
    );
    const updateBtn = h(
      'button',
      { type: 'button', class: 'btn btn-primary', disabled: true },
      icon('download', 14),
      h('span', {}, I18n.t('settings.update.start'))
    );
    const ghLink = h(
      'a',
      {
        class: 'btn btn-ghost',
        href: 'https://github.com/NEXUS-desig/ayane-panel',
        target: '_blank',
        rel: 'noopener noreferrer',
      },
      icon('external', 14),
      h('span', {}, I18n.t('settings.update.github'))
    );
    let checkInfo = null;
    let updating = false;
    let targetVersion = null;

    function setUpdateBusy(on) {
      checkBtn.disabled = on || updating;
      updateBtn.disabled = on || updating || !(checkInfo && checkInfo.update_available);
    }
    function showUpdateStatus(...nodes) {
      updateStatus.replaceChildren(...nodes);
    }
    function renderUpdateLog(lines) {
      const arr = Array.isArray(lines) ? lines : [];
      updateLogWrap.hidden = arr.length === 0;
      updateLog.textContent = arr.join('\n');
      updateLog.scrollTop = updateLog.scrollHeight;
    }
    function renderUpdateInitial() {
      showUpdateStatus(
        h(
          'div',
          { class: 'settings-update-row' },
          h('span', { class: 'field-label' }, I18n.t('settings.update.current')),
          h('span', { class: 'mono' }, currentVersion ? 'v' + currentVersion : '—')
        ),
        h('div', { class: 'card-sub' }, I18n.t('settings.update.desc'))
      );
    }
    renderUpdateInitial();

    async function checkUpdate() {
      if (updating || checkBtn.disabled) return;
      setUpdateBusy(true);
      showUpdateStatus(h('div', { class: 'card-sub' }, spinner(I18n.t('settings.update.checking'))));
      try {
        const r = await api.get('/api/panel/update/check');
        if (!alive) return;
        checkInfo = r || null;
        const nodes = [
          h(
            'div',
            { class: 'settings-update-row' },
            h('span', { class: 'field-label' }, I18n.t('settings.update.current')),
            h('span', { class: 'mono' }, 'v' + ((r && r.current) || currentVersion || '?'))
          ),
        ];
        if (r && r.error) {
          nodes.push(banner(I18n.t('settings.update.checkFailed', { error: r.error }), 'warn'));
        } else if (r) {
          nodes.push(
            h(
              'div',
              { class: 'settings-update-row' },
              h('span', { class: 'field-label' }, I18n.t('settings.update.latest')),
              h('span', { class: 'mono' }, 'v' + (r.latest || '—'))
            )
          );
          nodes.push(
            r.update_available
              ? badge(I18n.t('settings.update.available', { version: r.latest }), 'warn')
              : badge(I18n.t('settings.update.upToDate'), 'ok')
          );
        }
        showUpdateStatus(...nodes);
      } catch (err) {
        if (!alive) return;
        checkInfo = null;
        showUpdateStatus(banner(I18n.t('settings.update.checkFailed', { error: errText(err) }), 'err'));
      } finally {
        if (alive) setUpdateBusy(false);
      }
    }

    function waitForRestart() {
      if (waitTimer) clearInterval(waitTimer);
      let downSeen = false;
      let tries = 0;
      showUpdateStatus(h('div', { class: 'card-sub' }, spinner(I18n.t('settings.update.waitRestart'))));
      waitTimer = setInterval(async () => {
        if (!alive) {
          clearInterval(waitTimer);
          return;
        }
        tries += 1;
        let up = false;
        let version = null;
        try {
          const resp = await fetch('/api/health', { cache: 'no-store' });
          if (resp.ok) {
            up = true;
            try {
              const j = await resp.json();
              version = j && j.data ? j.data.version : null;
            } catch (e) { /* ignore */ }
          } else {
            downSeen = true;
          }
        } catch (e) {
          downSeen = true;
        }
        if (up) {
          const versionOk = !targetVersion || !version || version === targetVersion;
          if ((downSeen || tries >= 3) && versionOk) {
            clearInterval(waitTimer);
            waitTimer = null;
            showUpdateStatus(banner(I18n.t('settings.update.done'), 'ok'));
            setTimeout(() => {
              if (alive) window.location.reload();
            }, 700);
            return;
          }
        }
        if (tries >= 90) {
          clearInterval(waitTimer);
          waitTimer = null;
          updating = false;
          setUpdateBusy(false);
          showUpdateStatus(banner(I18n.t('settings.update.failed', { error: 'timeout' }), 'err'));
        }
      }, 1500);
    }

    function startPollingStatus() {
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        if (!alive) {
          clearInterval(pollTimer);
          return;
        }
        try {
          const st = await api.get('/api/panel/update/status');
          if (!alive) return;
          renderUpdateLog(st && st.log);
          if (st && st.state === 'error') {
            clearInterval(pollTimer);
            pollTimer = null;
            updating = false;
            setUpdateBusy(false);
            showUpdateStatus(banner(I18n.t('settings.update.failed', { error: st.error || '?' }), 'err'));
            return;
          }
          if (st && st.state === 'restarting') {
            clearInterval(pollTimer);
            pollTimer = null;
            targetVersion = st.target_version || null;
            showUpdateStatus(h('div', { class: 'card-sub' }, spinner(I18n.t('settings.update.restarting'))));
            waitForRestart();
            return;
          }
        } catch (err) {
          // 面板可能已退出/正在重启：进入等待恢复
          clearInterval(pollTimer);
          pollTimer = null;
          waitForRestart();
        }
      }, 1000);
    }

    async function startUpdate() {
      if (updating) return;
      const ok = await confirmDialog({
        title: I18n.t('settings.update.confirmTitle'),
        message: I18n.t('settings.update.confirmMsg'),
        confirmText: I18n.t('settings.update.start'),
        danger: false,
      });
      if (!ok || !alive) return;
      updating = true;
      targetVersion = null;
      setUpdateBusy(true);
      renderUpdateLog([]);
      showUpdateStatus(h('div', { class: 'card-sub' }, spinner(I18n.t('settings.update.updating'))));
      try {
        await api.post('/api/panel/update', {});
        if (!alive) return;
        toast(I18n.t('settings.update.started'), 'info');
        startPollingStatus();
      } catch (err) {
        if (!alive) return;
        updating = false;
        setUpdateBusy(false);
        showUpdateStatus(banner(I18n.t('settings.update.failed', { error: errText(err) }), 'err'));
      }
    }

    checkBtn.addEventListener('click', checkUpdate);
    updateBtn.addEventListener('click', startUpdate);

    const updateCard = h(
      'div',
      { class: 'card settings-update-card' },
      h(
        'div',
        { class: 'card-head' },
        h(
          'div',
          {},
          h(
            'div',
            { class: 'card-title settings-card-title' },
            icon('refresh', 16),
            h('span', {}, I18n.t('settings.update.title'))
          ),
          h('div', { class: 'card-sub' }, I18n.t('settings.update.desc'))
        ),
        h('div', { class: 'settings-card-actions' }, ghLink, checkBtn, updateBtn)
      ),
      updateStatus,
      updateLogWrap
    );

    // ---- self-check card ----
    const scBody = h('div', { class: 'settings-selfcheck-body' });
    const runCheckBtn = h(
      'button',
      { type: 'button', class: 'btn' },
      icon('check', 14),
      h('span', {}, I18n.t('settings.selfcheck.run'))
    );
    const fixBtn = h(
      'button',
      { type: 'button', class: 'btn btn-primary', hidden: true },
      icon('warning', 14),
      h('span', {}, I18n.t('settings.selfcheck.fix'))
    );
    let scBusy = false;
    let scLast = null;

    function setScBusy(on) {
      scBusy = on;
      runCheckBtn.disabled = on;
      fixBtn.disabled = on;
    }
    function renderSelfcheck(data) {
      scLast = data;
      const items = (data && data.items) || [];
      const bad = items.filter((it) => !it.ok);
      const fixable = bad.some((it) => it.fixable);
      const list = h('ul', { class: 'settings-selfcheck-list' });
      for (const it of items) {
        list.appendChild(
          h(
            'li',
            { class: 'settings-check-item' + (it.ok ? ' ok' : ' bad') },
            h('span', { class: 'settings-check-icon' }, icon(it.ok ? 'check' : 'warning', 15)),
            h('span', { class: 'settings-check-title' }, I18n.t('settings.selfcheck.item.' + it.id)),
            h('span', { class: 'settings-check-detail mono' }, it.detail || ''),
            it.ok
              ? null
              : badge(
                  it.fixable ? I18n.t('settings.selfcheck.needFix') : I18n.t('settings.selfcheck.manual'),
                  it.fixable ? 'warn' : 'err'
                )
          )
        );
      }
      scBody.replaceChildren(
        h(
          'div',
          { class: 'settings-selfcheck-summary' },
          badge(
            data && data.ok
              ? I18n.t('settings.selfcheck.allOk')
              : I18n.t('settings.selfcheck.issues', { n: bad.length }),
            data && data.ok ? 'ok' : fixable ? 'warn' : 'err'
          ),
          h(
            'span',
            { class: 'muted mono' },
            I18n.t('settings.update.current') + ' v' + ((data && data.version) || currentVersion || '?')
          )
        ),
        list
      );
      fixBtn.hidden = !fixable;
    }

    async function runSelfcheck() {
      if (scBusy) return;
      setScBusy(true);
      fixBtn.hidden = true;
      scBody.replaceChildren(spinner(I18n.t('settings.selfcheck.running')));
      try {
        const data = await api.get('/api/panel/selfcheck');
        if (!alive) return;
        renderSelfcheck(data);
      } catch (err) {
        if (!alive) return;
        scBody.replaceChildren(banner(errText(err), 'err'));
      } finally {
        if (alive) setScBusy(false);
      }
    }

    async function runRepair() {
      if (scBusy) return;
      setScBusy(true);
      scBody.replaceChildren(spinner(I18n.t('settings.selfcheck.fixing')));
      try {
        const res = await api.post('/api/panel/repair', {});
        if (!alive) return;
        const n = ((res && res.fixed) || []).filter((f) => f.ok).length;
        toast(I18n.t('settings.selfcheck.fixed', { n }), n ? 'success' : 'info');
        renderSelfcheck(res || {});
      } catch (err) {
        if (!alive) return;
        scBody.replaceChildren(banner(I18n.t('settings.selfcheck.fixFailed', { error: errText(err) }), 'err'));
      } finally {
        if (alive) setScBusy(false);
      }
    }

    runCheckBtn.addEventListener('click', runSelfcheck);
    fixBtn.addEventListener('click', runRepair);
    disposeCheck = () => {
      runCheckBtn.onclick = null;
      fixBtn.onclick = null;
      scLast = null;
    };

    const selfcheckCard = h(
      'div',
      { class: 'card settings-selfcheck-card' },
      h(
        'div',
        { class: 'card-head' },
        h(
          'div',
          {},
          h(
            'div',
            { class: 'card-title settings-card-title' },
            icon('shield', 16),
            h('span', {}, I18n.t('settings.selfcheck.title'))
          ),
          h('div', { class: 'card-sub' }, I18n.t('settings.selfcheck.desc'))
        ),
        h('div', { class: 'settings-card-actions' }, fixBtn, runCheckBtn)
      ),
      scBody
    );

    return [updateCard, selfcheckCard];
  }

  function renderForms() {
    const s = state.settings;
    if (!s) return;

    // ---- panel settings ---------------------------------------------------
    const langSel = h(
      'select',
      { class: 'select' },
      h('option', { value: 'zh' }, '中文'),
      h('option', { value: 'en' }, 'English'),
      h('option', { value: 'ja' }, '日本語')
    );
    langSel.value = s.default_lang;
    const themeSel = h(
      'select',
      { class: 'select' },
      h('option', { value: 'light' }, I18n.t('theme.light')),
      h('option', { value: 'dark' }, I18n.t('theme.dark')),
      h('option', { value: 'auto' }, I18n.t('settings.themeAuto'))
    );
    themeSel.value = s.default_theme;
    const refreshInput = h('input', {
      class: 'input',
      type: 'number',
      min: '1',
      max: '30',
      step: '1',
      inputmode: 'numeric',
      value: String(s.refresh_seconds),
    });
    const saveErr = h('div', { class: 'form-error', role: 'alert', hidden: true });
    let saving = false;
    let saveBtn = null;
    const clearSaveErr = () => {
      saveErr.replaceChildren();
      saveErr.hidden = true;
    };
    const showSaveErr = (msg) => {
      saveErr.replaceChildren(icon('warning', 16), h('span', {}, msg));
      saveErr.hidden = false;
    };
    [langSel, themeSel, refreshInput].forEach((el) => el.addEventListener('input', clearSaveErr));

    async function saveSettings(ev) {
      if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
      if (saving || !alive) return;
      clearSaveErr();
      const rawRefresh = refreshInput.value.trim();
      const seconds = Number(rawRefresh);
      if (
        !/^\d+$/.test(rawRefresh) ||
        !Number.isInteger(seconds) ||
        seconds < 1 ||
        seconds > 30
      ) {
        showSaveErr(I18n.t('settings.invalidRefresh'));
        refreshInput.focus();
        return;
      }
      const body = {
        default_lang: langSel.value,
        default_theme: themeSel.value,
        refresh_seconds: seconds,
      };
      if (!LANG_OPTIONS.includes(body.default_lang) || !THEME_OPTIONS.includes(body.default_theme)) {
        showSaveErr(I18n.t('err.invalid_arg'));
        return;
      }
      saving = true;
      if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.classList.add('is-loading');
      }
      try {
        const res = await api.post('/api/settings', body);
        if (!alive) return;
        state.settings = normalizeSettings(res);
        langSel.value = state.settings.default_lang;
        themeSel.value = state.settings.default_theme;
        refreshInput.value = String(state.settings.refresh_seconds);
        toast(I18n.t('settings.saved'), 'success');
      } catch (err) {
        if (!alive) return;
        const msg = errText(err);
        showSaveErr(msg);
        toast(msg, 'error');
      } finally {
        saving = false;
        if (alive && saveBtn) {
          saveBtn.disabled = false;
          saveBtn.classList.remove('is-loading');
        }
      }
    }

    saveBtn = h(
      'button',
      { type: 'submit', class: 'btn btn-primary' },
      icon('save', 16),
      h('span', {}, I18n.t('common.save'))
    );
    const panelForm = h(
      'form',
      { class: 'settings-form', novalidate: true, onsubmit: saveSettings },
      saveErr,
      h(
        'div',
        { class: 'settings-form-grid' },
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('settings.defaultLang')),
          langSel
        ),
        h(
          'label',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('settings.defaultTheme')),
          themeSel
        ),
        h(
          'label',
          { class: 'field settings-field-span' },
          h('span', { class: 'field-label' }, I18n.t('settings.refreshSeconds')),
          refreshInput,
          h('span', { class: 'field-hint' }, I18n.t('settings.refreshHint'))
        )
      ),
      h('div', { class: 'settings-form-actions' }, saveBtn)
    );

    const listen = `${s.host || '—'}:${s.port !== '' ? s.port : '—'}`;
    const runtime = h(
      'div',
      { class: 'settings-runtime' },
      h('div', { class: 'settings-sub-label' }, I18n.t('settings.runtime')),
      h(
        'div',
        { class: 'kv settings-runtime-kv' },
        kvItem(I18n.t('settings.listen'), h('span', { class: 'mono' }, listen)),
        kvItem(I18n.t('common.username'), h('span', { class: 'mono' }, s.username || '—')),
        kvItem(
          I18n.t('settings.basicAuth'),
          badge(
            s.allow_basic_auth ? I18n.t('common.enabled') : I18n.t('common.disabled'),
            s.allow_basic_auth ? 'ok' : 'muted'
          )
        )
      )
    );

    // ---- change password --------------------------------------------------
    const curInput = h('input', {
      class: 'input',
      type: 'password',
      autocomplete: 'current-password',
      required: true,
    });
    const newInput = h('input', {
      class: 'input',
      type: 'password',
      autocomplete: 'new-password',
      minlength: '8',
      required: true,
    });
    const confirmInput = h('input', {
      class: 'input',
      type: 'password',
      autocomplete: 'new-password',
      minlength: '8',
      required: true,
    });
    const pwdErr = h('div', { class: 'form-error', role: 'alert', hidden: true });
    let changing = false;
    let pwdBtn = null;
    const clearPwdErr = () => {
      pwdErr.replaceChildren();
      pwdErr.hidden = true;
    };
    const showPwdErr = (msg) => {
      pwdErr.replaceChildren(icon('warning', 16), h('span', {}, msg));
      pwdErr.hidden = false;
    };
    [curInput, newInput, confirmInput].forEach((el) => el.addEventListener('input', clearPwdErr));

    async function changePassword(ev) {
      if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
      if (changing || !alive) return;
      clearPwdErr();
      const current = curInput.value;
      const next = newInput.value;
      const confirm = confirmInput.value;
      if (!current || !next || !confirm) {
        showPwdErr(I18n.t('settings.passwordRequired'));
        if (!current) curInput.focus();
        else if (!next) newInput.focus();
        else confirmInput.focus();
        return;
      }
      if (next.length < 8) {
        showPwdErr(I18n.t('settings.passwordShort'));
        newInput.focus();
        return;
      }
      if (next !== confirm) {
        showPwdErr(I18n.t('settings.passwordMismatch'));
        confirmInput.focus();
        return;
      }
      changing = true;
      if (pwdBtn) {
        pwdBtn.disabled = true;
        pwdBtn.classList.add('is-loading');
      }
      try {
        await api.post('/api/auth/password', { current, new: next });
        if (!alive) return;
        curInput.value = '';
        newInput.value = '';
        confirmInput.value = '';
        toast(I18n.t('settings.passwordChanged'), 'success');
      } catch (err) {
        if (!alive) return;
        const wrong = err instanceof ApiError && err.code === 'err.password_wrong';
        const msg = wrong ? I18n.t('err.password_wrong') : errText(err);
        showPwdErr(msg);
        toast(msg, 'error');
        if (wrong) {
          curInput.focus();
          if (typeof curInput.select === 'function') curInput.select();
        }
      } finally {
        changing = false;
        if (alive && pwdBtn) {
          pwdBtn.disabled = false;
          pwdBtn.classList.remove('is-loading');
        }
      }
    }

    pwdBtn = h(
      'button',
      { type: 'submit', class: 'btn btn-primary' },
      icon('lock', 16),
      h('span', {}, I18n.t('settings.changePassword'))
    );
    const pwdForm = h(
      'form',
      { class: 'settings-form', novalidate: true, onsubmit: changePassword },
      pwdErr,
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('settings.currentPassword')),
        curInput
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('settings.newPassword')),
        newInput,
        h('span', { class: 'field-hint' }, I18n.t('settings.passwordHint'))
      ),
      h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('settings.confirmPassword')),
        confirmInput
      ),
      h('div', { class: 'settings-form-actions' }, pwdBtn)
    );

    if (typeof disposeMaintenance === 'function') disposeMaintenance();
    disposeMaintenance = null;
    const maintenanceCards = buildMaintenanceCards();
    formsSlot.replaceChildren(
      h(
        'div',
        { class: 'grid-2 settings-forms-grid' },
        h(
          'div',
          { class: 'card settings-panel-card' },
          h(
            'div',
            { class: 'card-head' },
            h(
              'div',
              {},
              h(
                'div',
                { class: 'card-title settings-card-title' },
                icon('settings', 16),
                h('span', {}, I18n.t('settings.panel'))
              ),
              h('div', { class: 'card-sub' }, I18n.t('settings.panelDesc'))
            )
          ),
          panelForm,
          runtime
        ),
        h(
          'div',
          { class: 'card settings-password-card' },
          h(
            'div',
            { class: 'card-head' },
            h(
              'div',
              {},
              h(
                'div',
                { class: 'card-title settings-card-title' },
                icon('lock', 16),
                h('span', {}, I18n.t('settings.password'))
              ),
              h('div', { class: 'card-sub' }, I18n.t('settings.passwordDesc'))
            )
          ),
          pwdForm
        )
      ),
      ...maintenanceCards
    );
  }

  async function loadProfile() {
    if (!alive) return;
    const my = ++profileSeq;
    const loadingCard = () => h('div', { class: 'card' }, spinner(I18n.t('settings.loading')));
    profileSlot.replaceChildren(loadingCard());
    formsSlot.replaceChildren(loadingCard());
    try {
      const [me, settings] = await Promise.all([
        api.get('/api/auth/me'),
        api.get('/api/settings'),
      ]);
      if (!alive || my !== profileSeq) return;
      state.me = me && typeof me === 'object' ? me : {};
      state.settings = normalizeSettings(settings);
      renderAccount();
      renderForms();
    } catch (err) {
      if (!alive || my !== profileSeq) return;
      state.me = null;
      state.settings = null;
      profileSlot.replaceChildren();
      formsSlot.replaceChildren(errorCard(errText(err), () => loadProfile()));
    }
  }

  // --- audit log ----------------------------------------------------------

  function setAuditBusy(on) {
    if (auditRefreshBtn) {
      auditRefreshBtn.disabled = Boolean(on);
      auditRefreshBtn.classList.toggle('is-loading', Boolean(on));
    }
    if (auditLimitSel) auditLimitSel.disabled = Boolean(on);
  }

  function renderAudit() {
    if (!auditBody) return;
    const entries = state.audit;
    if (auditCountBadge) {
      auditCountBadge.textContent = I18n.t('audit.count', { n: fmtNumber(entries.length) });
    }
    if (!entries.length) {
      auditBody.replaceChildren(emptyState(I18n.t('audit.empty')));
      return;
    }
    const rows = entries.map((raw) => {
      const e = raw && typeof raw === 'object' ? raw : {};
      const ok = Boolean(e.ok);
      const tsRaw = e.ts !== null && e.ts !== undefined ? String(e.ts) : '';
      const target = e.target !== null && e.target !== undefined ? String(e.target) : '';
      const detail = e.detail !== null && e.detail !== undefined ? String(e.detail) : '';
      return h(
        'tr',
        { class: ok ? '' : 'audit-row-fail' },
        h('td', { class: 'audit-time', title: tsRaw }, tsRaw ? fmtTime(tsRaw) : '—'),
        h('td', { class: 'audit-user' }, e.user ? String(e.user) : '—'),
        h('td', { class: 'mono audit-ip' }, e.ip ? String(e.ip) : '—'),
        h(
          'td',
          {},
          h('span', { class: 'mono audit-action', title: e.action ? String(e.action) : '' }, e.action ? String(e.action) : '—')
        ),
        h(
          'td',
          {},
          target
            ? h('span', { class: 'audit-trunc audit-target', title: target }, target)
            : h('span', { class: 'muted' }, '—')
        ),
        h(
          'td',
          {},
          badge(ok ? I18n.t('audit.ok') : I18n.t('audit.fail'), ok ? 'ok' : 'err')
        ),
        h(
          'td',
          {},
          detail
            ? h('span', { class: 'audit-trunc audit-detail', title: detail }, detail)
            : h('span', { class: 'muted' }, '—')
        )
      );
    });
    const table = h(
      'table',
      { class: 'data audit-table' },
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('audit.time')),
          h('th', {}, I18n.t('audit.user')),
          h('th', {}, I18n.t('audit.ip')),
          h('th', {}, I18n.t('audit.action')),
          h('th', {}, I18n.t('audit.target')),
          h('th', {}, I18n.t('audit.result')),
          h('th', {}, I18n.t('audit.detail'))
        )
      ),
      h('tbody', {}, rows)
    );
    auditBody.replaceChildren(h('div', { class: 'table-wrap audit-table-wrap' }, table));
  }

  async function loadAudit() {
    if (!alive) return;
    const my = ++auditSeq;
    setAuditBusy(true);
    if (!state.auditLoaded && auditBody) {
      auditBody.replaceChildren(spinner(I18n.t('audit.loading')));
    }
    try {
      const res = await api.get(`/api/audit?limit=${encodeURIComponent(String(state.limit))}`);
      if (!alive || my !== auditSeq) return;
      state.audit = Array.isArray(res) ? res : [];
      state.auditLoaded = true;
      renderAudit();
    } catch (err) {
      if (!alive || my !== auditSeq) return;
      if (state.auditLoaded) {
        toast(errText(err), 'error');
      } else if (auditBody) {
        auditBody.replaceChildren(errorCard(errText(err), () => loadAudit()));
      }
    } finally {
      if (my === auditSeq && alive) setAuditBusy(false);
    }
  }

  function buildAuditCard() {
    auditCountBadge = badge('—', 'muted');
    auditLimitSel = h(
      'select',
      {
        class: 'select select-sm audit-limit',
        'aria-label': I18n.t('audit.showLabel'),
        title: I18n.t('audit.showLabel'),
      },
      AUDIT_LIMITS.map((n) =>
        h('option', { value: String(n) }, I18n.t('audit.limitOption', { n }))
      )
    );
    auditLimitSel.value = String(state.limit);
    auditLimitSel.addEventListener('change', () => {
      const next = Number(auditLimitSel.value);
      state.limit = AUDIT_LIMITS.includes(next) ? next : 200;
      loadAudit();
    });
    auditRefreshBtn = h(
      'button',
      { type: 'button', class: 'btn btn-ghost btn-sm audit-refresh', onclick: () => loadAudit() },
      icon('refresh', 15),
      h('span', {}, I18n.t('common.refresh'))
    );
    auditBody = h('div', { class: 'audit-body' });
    return h(
      'div',
      { class: 'card audit-card' },
      h(
        'div',
        { class: 'card-head audit-head' },
        h(
          'div',
          {},
          h(
            'div',
            { class: 'card-title settings-card-title' },
            icon('logs', 16),
            h('span', {}, I18n.t('audit.title')),
            auditCountBadge
          ),
          h('div', { class: 'card-sub' }, I18n.t('audit.desc'))
        ),
        h('div', { class: 'toolbar audit-toolbar' }, auditLimitSel, auditRefreshBtn)
      ),
      auditBody
    );
  }

  function cleanup() {
    alive = false;
    if (typeof disposeMaintenance === 'function') {
      try {
        disposeMaintenance();
      } catch (e) { /* ignore */ }
    }
    disposeMaintenance = null;
    profileSeq += 1;
    auditSeq += 1;
    state.me = null;
    state.settings = null;
    state.limit = 200;
    state.audit = [];
    state.auditLoaded = false;
    root = null;
    profileSlot = null;
    formsSlot = null;
    auditBody = null;
    auditRefreshBtn = null;
    auditLimitSel = null;
    auditCountBadge = null;
  }

  return {
    titleKey: 'nav.settings',
    mount(el) {
      ensurePageCss('pages-settings.css');
      alive = true;
      state.me = null;
      state.settings = null;
      state.audit = [];
      state.auditLoaded = false;

      profileSlot = h('div', { class: 'settings-profile-slot' });
      formsSlot = h('div', { class: 'settings-forms-slot' });
      const auditCard = buildAuditCard();
      root = h(
        'div',
        { class: 'page settings-page' },
        pageHead('nav.settings', 'settings.desc'),
        profileSlot,
        formsSlot,
        auditCard
      );
      el.appendChild(root);
      loadProfile();
      loadAudit();
    },
    unmount() {
      cleanup();
    },
  };
}

export default {
  settings: createSettingsPage(),
};
