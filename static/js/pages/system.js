// System pages: scheduled tasks, startup items and local users & groups.
//
// Page module contract (see static/js/app.js):
//   export default { <pageName>: { titleKey, mount(el, ctx), unmount() } }
// Each page owns its state per mount, fetches in mount, and clears modals /
// guards against late responses in unmount (the shell re-mounts on language
// change and route change).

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
// Shared constants / helpers
// ---------------------------------------------------------------------------

const TASK_NAME_RE = /^[\p{L}\p{N}\p{M}_ .-]{1,64}$/u;
const CONTROL_RE = /[\u0000-\u001f\u007f]/;
const TIME_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const LINUX_USER_RE = /^[a-z_][a-z0-9_-]{0,31}$/;
const WIN_BAD_NAME_RE = /[\\/:*?"<>|]/;

const TASK_TYPES = ['once', 'daily', 'weekly', 'boot', 'logon'];

const TASK_SOURCE_KEYS = {
  windows: 'tasks.source.windows',
  cron: 'tasks.source.cron',
  'systemd-timer': 'tasks.source.timer',
};

const TASK_SCHED_KEYS = {
  once: 'tasks.sched.once',
  daily: 'tasks.sched.daily',
  weekly: 'tasks.sched.weekly',
  monthly: 'tasks.sched.monthly',
  boot: 'tasks.sched.boot',
  logon: 'tasks.sched.logon',
  session: 'tasks.sched.session',
  registration: 'tasks.sched.registration',
  idle: 'tasks.sched.idle',
  event: 'tasks.sched.event',
};

const WEEKDAYS = [
  { value: 0, key: 'tasks.weekday.mon' },
  { value: 1, key: 'tasks.weekday.tue' },
  { value: 2, key: 'tasks.weekday.wed' },
  { value: 3, key: 'tasks.weekday.thu' },
  { value: 4, key: 'tasks.weekday.fri' },
  { value: 5, key: 'tasks.weekday.sat' },
  { value: 6, key: 'tasks.weekday.sun' },
];

const STARTUP_SOURCE_KEYS = {
  systemd: 'startup.source.systemd',
  autostart: 'startup.source.autostart',
  'rc.local': 'startup.source.rcLocal',
  hkcu: 'startup.source.hkcu',
  hklm: 'startup.source.hklm',
  'hklm-wow': 'startup.source.hklmWow',
  startup: 'startup.source.startup',
  'startup-common': 'startup.source.startupCommon',
};

const STARTUP_SOURCE_KINDS = {
  systemd: 'info',
  autostart: 'muted',
  'rc.local': 'muted',
  hkcu: 'info',
  hklm: 'info',
  'hklm-wow': 'info',
  startup: 'muted',
  'startup-common': 'muted',
};

/** State of the currently mounted page (only one page is mounted at a time). */
let activeState = null;

function errText(err) {
  if (err instanceof ApiError) return err.message || I18n.t('err.unknown');
  return I18n.t('err.unknown');
}

function focusNode(node) {
  if (!node || typeof node.focus !== 'function') return;
  try {
    node.focus({ preventScroll: false });
  } catch {
    try {
      node.focus();
    } catch {
      /* ignore */
    }
  }
}

function osOf(state) {
  return String((state.me && state.me.os) || '').toLowerCase();
}

function capabilityInfo(state, name) {
  const caps = state.caps;
  if (!caps || typeof caps !== 'object') return { available: true, reason: '' };
  const entry = caps[name];
  if (!entry || typeof entry !== 'object') return { available: true, reason: '' };
  return {
    available: entry.available !== false,
    reason: typeof entry.reason === 'string' ? entry.reason : '',
  };
}

function unavailableText(page, reason) {
  const base = I18n.t(`${page}.unavailable`);
  let reasonKey = '';
  if (reason === 'not_installed') reasonKey = `${page}.reasonNotInstalled`;
  else if (reason === 'needs_admin') reasonKey = `${page}.reasonNeedsAdmin`;
  else if (reason === 'unsupported') reasonKey = `${page}.reasonUnsupported`;
  return reasonKey ? `${base} — ${I18n.t(reasonKey)}` : base;
}

function setRefreshBusy(state, busy) {
  if (!state.refreshBtn) return;
  const on = Boolean(busy);
  state.refreshBtn.disabled = on;
  state.refreshBtn.classList.toggle('is-loading', on);
  state.refreshBtn.setAttribute('aria-busy', on ? 'true' : 'false');
}

function buildLoading() {
  return h('div', { class: 'card' }, spinner(I18n.t('common.loading')));
}

function buildErrorBox(message, onRetry) {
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

function updateSummary(state, countText) {
  if (!state.summaryEl) return;
  state.summaryEl.hidden = false;
  state.summaryEl.replaceChildren(
    h('span', { class: 'system-count' }, countText),
    h('span', { class: 'spacer' }),
    h(
      'span',
      { class: 'system-updated' },
      `${I18n.t('common.updated')} ${fmtTime(state.updatedAt || new Date(), { timeOnly: true })}`
    )
  );
}

function hideSummary(state) {
  if (state.summaryEl) state.summaryEl.hidden = true;
}

/** Fetch capabilities + auth/me (non-fatal: failures keep previous values). */
async function fetchContext(state) {
  const [caps, me] = await Promise.all([
    api.get('/api/capabilities').catch(() => null),
    api.get('/api/auth/me').catch(() => null),
  ]);
  if (state.disposed) return;
  state.caps = caps && typeof caps === 'object' ? caps : null;
  state.me = me && typeof me === 'object' ? me : {};
}

function modalFootButtons(m) {
  const foot = m && m.modal ? m.modal.querySelector('.modal-foot') : null;
  if (!foot) return { cancel: null, submit: null };
  const buttons = foot.querySelectorAll('button');
  return { cancel: buttons[0] || null, submit: buttons[buttons.length - 1] || null };
}

function setModalButton(btn, busy, idleLabel, busyLabel) {
  if (!btn) return;
  const on = Boolean(busy);
  btn.disabled = on;
  btn.setAttribute('aria-busy', on ? 'true' : 'false');
  btn.textContent = on ? busyLabel : idleLabel;
}

function handleFormEnter(ev, submitFn) {
  if (ev.key !== 'Enter' || ev.isComposing) return;
  const target = ev.target;
  if (!target || target.tagName !== 'INPUT') return;
  if (target.type === 'checkbox' || target.type === 'radio') return;
  ev.preventDefault();
  submitFn();
}

function closeModal(state) {
  const m = state.modal;
  state.modal = null;
  if (m) {
    try {
      m.close();
    } catch {
      /* ignore */
    }
  }
}

function openTrackedModal(state, opts) {
  if (state.disposed) return null;
  if (state.modal) closeModal(state);
  let m = null;
  m = modal({
    ...opts,
    onClose: () => {
      if (state.modal === m) state.modal = null;
    },
  });
  state.modal = m;
  return m;
}

function disposeState(state) {
  if (!state || state.disposed) return;
  state.disposed = true;
  state.seq += 1;
  closeModal(state);
  // Pending confirmDialog() overlays are dismissed centrally by app.js
  // unmountCurrentPage() via ui.closeAllConfirmDialogs().
}

function isRealDate(text) {
  if (!DATE_RE.test(text)) return false;
  const [year, month, day] = text.split('-').map(Number);
  const dt = new Date(Date.UTC(year, month - 1, day));
  return (
    dt.getUTCFullYear() === year &&
    dt.getUTCMonth() === month - 1 &&
    dt.getUTCDate() === day
  );
}

function pageHead(titleText, descText, actions) {
  const desc = h('p', { class: 'page-desc' }, descText);
  const head = h(
    'div',
    { class: 'page-head' },
    h('div', { class: 'system-title-block' }, h('h2', {}, titleText), desc),
    h('div', { class: 'toolbar' }, actions)
  );
  return { head, desc };
}

function pageSkeleton(state, descText, actions) {
  state.bannerSlot = h('div', { class: 'system-banners' });
  state.summaryEl = h('div', { class: 'toolbar system-summary', hidden: true });
  state.bodyEl = h('div', { class: 'system-body' });
  const { head, desc } = pageHead(state.title, descText, actions);
  state.descEl = desc;
  state.root = h(
    'div',
    { class: 'page system-page' },
    head,
    state.bannerSlot,
    state.summaryEl,
    state.bodyEl
  );
}

// ===========================================================================
// Scheduled tasks
// ===========================================================================

function taskSourceLabel(source) {
  const key = TASK_SOURCE_KEYS[source];
  return key ? I18n.t(key) : source;
}

function renderTaskSchedule(task) {
  const schedule = String(task.schedule || '').trim();
  const source = String(task.source || '');
  if (!schedule) return h('span', { class: 'muted' }, '—');
  if (source === 'windows') {
    const labels = schedule
      .split(',')
      .map((raw) => {
        const token = raw.trim();
        const key = TASK_SCHED_KEYS[token.toLowerCase()];
        return key ? I18n.t(key) : token;
      })
      .filter(Boolean);
    return h('span', { class: 'system-sched', title: schedule }, labels.join(' · '));
  }
  if (source === 'cron') {
    return h('code', { class: 'system-code', title: schedule }, schedule);
  }
  return h('span', { class: 'system-sched', title: schedule }, schedule);
}

function renderNextRun(value) {
  if (value === null || value === undefined || value === '') {
    return h('span', { class: 'muted', title: I18n.t('tasks.nextRunUnknown') }, '—');
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return h('span', { class: 'system-time' }, String(value));
  }
  const datePart = fmtTime(date, { dateOnly: true });
  const clock = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
  return h(
    'span',
    { class: 'system-time', title: fmtTime(date) },
    h('span', { class: 'system-time-date' }, datePart),
    h('span', { class: 'system-time-clock mono' }, clock)
  );
}

function renderTasksTable(state) {
  const rows = state.tasks.map((task) => renderTaskRow(state, task));
  return h(
    'div',
    { class: 'table-wrap' },
    h(
      'table',
      { class: 'data system-table tasks-table' },
      h(
        'colgroup',
        {},
        h('col', { style: { width: '16%' } }),
        h('col', { style: { width: '12%' } }),
        h('col', { style: { width: '24%' } }),
        h('col', { style: { width: '10%' } }),
        h('col', { style: { width: '15%' } }),
        h('col', { style: { width: '23%' } })
      ),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('common.name')),
          h('th', {}, I18n.t('tasks.col.schedule')),
          h('th', {}, I18n.t('tasks.col.command')),
          h('th', {}, I18n.t('common.status')),
          h('th', {}, I18n.t('tasks.col.nextRun')),
          h('th', { class: 'actions' }, I18n.t('common.actions'))
        )
      ),
      h('tbody', {}, rows)
    )
  );
}

function renderTaskRow(state, task) {
  const id = String(task.id ?? '');
  const name = String(task.name ?? '') || id || '—';
  const source = String(task.source ?? '');
  const command = String(task.command ?? '').trim();
  const enabled = task.enabled === true;
  const canAction = task.can_action === true;
  const busy = state.busy !== null && state.busy === id;

  const sourceKey = TASK_SOURCE_KEYS[source];
  const showSource = Boolean(source && source !== 'windows');
  const nameCell = h(
    'td',
    {},
    h(
      'div',
      { class: 'system-name-line' },
      h('span', { class: 'system-name', title: name }, name),
      showSource ? badge(sourceKey ? I18n.t(sourceKey) : source, 'info') : null
    )
  );

  const scheduleCell = h('td', {}, renderTaskSchedule(task));
  const commandCell = h(
    'td',
    {},
    h(
      'code',
      { class: 'system-cmd', title: command || I18n.t('common.none') },
      command || '—'
    )
  );
  const statusCell = h(
    'td',
    {},
    enabled
      ? badge(I18n.t('common.enabled'), 'ok')
      : badge(I18n.t('common.disabled'), 'muted')
  );
  const nextCell = h('td', {}, renderNextRun(task.next_run));

  let actionsCell;
  if (!canAction) {
    actionsCell = h(
      'td',
      { class: 'actions' },
      h(
        'span',
        { class: 'system-readonly', title: I18n.t('tasks.readonlyHint') },
        badge(I18n.t('tasks.readonly'), 'muted')
      )
    );
  } else {
    const textBtn = (iconName, label, action) =>
      h(
        'button',
        {
          type: 'button',
          class: 'btn btn-ghost btn-sm',
          title: label,
          'aria-label': label,
          disabled: busy,
          onclick: () => runTaskAction(state, task, action),
        },
        icon(iconName, 14),
        h('span', {}, label)
      );
    const deleteBtn = h(
      'button',
      {
        type: 'button',
        class: 'btn btn-ghost btn-icon btn-sm system-danger',
        title: I18n.t('tasks.action.delete'),
        'aria-label': I18n.t('tasks.action.delete'),
        disabled: busy,
        onclick: () => runTaskAction(state, task, 'delete'),
      },
      icon('trash', 14)
    );
    actionsCell = h(
      'td',
      { class: 'actions' },
      h(
        'div',
        { class: 'system-actions' },
        textBtn('play', I18n.t('tasks.action.run'), 'run'),
        enabled
          ? textBtn('stop', I18n.t('tasks.action.disable'), 'disable')
          : textBtn('check', I18n.t('tasks.action.enable'), 'enable'),
        deleteBtn
      )
    );
  }

  return h(
    'tr',
    { dataset: { taskId: id } },
    nameCell,
    scheduleCell,
    commandCell,
    statusCell,
    nextCell,
    actionsCell
  );
}

function renderTasks(state) {
  if (state.disposed || !state.root) return;
  const info = capabilityInfo(state, 'tasks');
  const unavailable = !info.available;
  state.unavailable = unavailable;

  // banners
  const banners = [];
  if (unavailable) banners.push(banner(unavailableText('tasks', info.reason), 'warn'));
  else if (state.error && state.tasks.length > 0) banners.push(banner(errText(state.error), 'err'));
  state.bannerSlot.replaceChildren(...banners);

  if (state.newBtn) state.newBtn.disabled = unavailable || (state.loading && !state.loaded);

  // summary
  if (state.loaded && !unavailable && !state.loading && !(state.error && state.tasks.length === 0)) {
    updateSummary(state, I18n.t('tasks.count', { n: fmtNumber(state.tasks.length) }));
  } else {
    hideSummary(state);
  }

  // body
  const body = [];
  if (state.loading) {
    body.push(buildLoading());
  } else if (unavailable) {
    // The banner above explains the state; keep the body empty.
  } else if (state.error && state.tasks.length === 0) {
    body.push(buildErrorBox(errText(state.error), () => loadTasks(state, true)));
  } else if (state.tasks.length === 0) {
    body.push(h('div', { class: 'card' }, emptyState(I18n.t('tasks.empty'))));
  } else {
    body.push(renderTasksTable(state));
  }
  state.bodyEl.replaceChildren(...body);
}

async function loadTasks(state, initial) {
  if (state.disposed) return;
  const seq = ++state.seq;
  if (initial) {
    state.loading = true;
    state.error = null;
    renderTasks(state);
  }
  setRefreshBusy(state, true);
  try {
    await fetchContext(state);
    if (state.disposed || seq !== state.seq) return;
    const info = capabilityInfo(state, 'tasks');
    if (!info.available) {
      state.tasks = [];
      state.loaded = true;
      state.loading = false;
      state.error = null;
      state.updatedAt = Date.now();
      return;
    }
    try {
      const data = await api.get('/api/tasks');
      if (state.disposed || seq !== state.seq) return;
      state.tasks = Array.isArray(data)
        ? data.filter((item) => item && typeof item === 'object')
        : [];
      state.error = null;
      state.loaded = true;
      state.loading = false;
      state.updatedAt = Date.now();
    } catch (err) {
      if (state.disposed || seq !== state.seq) return;
      state.error = err;
      state.loaded = true;
      state.loading = false;
      if (!initial && state.tasks.length > 0) toast(errText(err), 'error');
    }
  } finally {
    if (!state.disposed && seq === state.seq) {
      state.loading = false;
      setRefreshBusy(state, false);
      renderTasks(state);
    }
  }
}

async function runTaskAction(state, task, action) {
  if (state.disposed || state.busy !== null) return;
  const id = String(task.id ?? '');
  const name = String(task.name ?? '') || id;
  if (action === 'delete') {
    const ok = await confirmDialog({
      title: I18n.t('tasks.deleteTitle'),
      message: I18n.t('tasks.deleteMsg', { name }),
      confirmText: I18n.t('common.delete'),
      danger: true,
    });
    if (!ok || state.disposed) return;
  }
  state.busy = id;
  renderTasks(state);
  let ok = false;
  try {
    await api.post('/api/tasks/action', { id, action });
    ok = true;
    if (!state.disposed) {
      const key =
        action === 'run'
          ? 'tasks.runOk'
          : action === 'enable'
            ? 'tasks.enableOk'
            : action === 'disable'
              ? 'tasks.disableOk'
              : 'tasks.deleteOk';
      toast(I18n.t(key), 'success');
    }
  } catch (err) {
    if (!state.disposed) toast(errText(err), 'error');
  }
  if (state.disposed) return;
  state.busy = null;
  if (ok) await loadTasks(state, false);
  else renderTasks(state);
}

function openCreateTaskModal(state) {
  if (state.disposed || state.modal || state.unavailable) return;
  const os = osOf(state);
  const isLinux = os === 'linux';
  const dyn = { time: '', date: '', weekdays: new Set() };
  let submitBtn = null;
  let timeInput = null;
  let dateInput = null;
  let weekdayInputs = [];
  let submitting = false;

  const nameInput = h('input', {
    class: 'input',
    type: 'text',
    name: 'name',
    autocomplete: 'off',
    spellcheck: 'false',
    maxlength: '64',
    placeholder: I18n.t('tasks.form.namePlaceholder'),
    autofocus: true,
  });

  const typeSelect = h(
    'select',
    { class: 'select', name: 'type', onchange: () => rebuildDynamic() },
    h('option', { value: 'once' }, I18n.t('tasks.type.once')),
    h('option', { value: 'daily' }, I18n.t('tasks.type.daily')),
    h('option', { value: 'weekly' }, I18n.t('tasks.type.weekly')),
    h('option', { value: 'boot' }, I18n.t('tasks.type.boot')),
    h('option', { value: 'logon', disabled: isLinux }, I18n.t('tasks.type.logon'))
  );

  const dynSlot = h('div', { class: 'system-dyn' });

  const cmdInput = h('textarea', {
    class: 'textarea system-cmd-input',
    name: 'command',
    rows: '3',
    maxlength: '1024',
    spellcheck: 'false',
    placeholder: I18n.t('tasks.form.cmdPlaceholder'),
  });

  function rebuildDynamic() {
    const type = typeSelect.value;
    timeInput = null;
    dateInput = null;
    weekdayInputs = [];
    dynSlot.replaceChildren();
    if (type === 'boot' || type === 'logon') {
      dynSlot.appendChild(
        h(
          'div',
          { class: 'system-note' },
          icon('info', 15),
          h('span', {}, I18n.t(type === 'boot' ? 'tasks.typeHint.boot' : 'tasks.typeHint.logon'))
        )
      );
      return;
    }
    const timeField = h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('tasks.form.time')),
      (timeInput = h('input', {
        class: 'input',
        type: 'time',
        name: 'time',
        value: dyn.time,
        oninput: (ev) => {
          dyn.time = ev.target.value;
        },
      }))
    );
    if (type === 'once') {
      const dateField = h(
        'label',
        { class: 'field' },
        h('span', { class: 'field-label' }, I18n.t('tasks.form.date')),
        (dateInput = h('input', {
          class: 'input',
          type: 'date',
          name: 'date',
          value: dyn.date,
          oninput: (ev) => {
            dyn.date = ev.target.value;
          },
        }))
      );
      dynSlot.appendChild(h('div', { class: 'system-form-row' }, dateField, timeField));
    } else {
      dynSlot.appendChild(timeField);
    }
    if (type === 'weekly') {
      const boxes = WEEKDAYS.map((day) => {
        const input = h('input', {
          type: 'checkbox',
          value: String(day.value),
          checked: dyn.weekdays.has(day.value),
          onchange: (ev) => {
            if (ev.target.checked) dyn.weekdays.add(day.value);
            else dyn.weekdays.delete(day.value);
          },
        });
        weekdayInputs.push(input);
        return h('label', { class: 'system-check' }, input, h('span', {}, I18n.t(day.key)));
      });
      dynSlot.appendChild(
        h(
          'div',
          { class: 'field' },
          h('span', { class: 'field-label' }, I18n.t('tasks.form.weekdays')),
          h(
            'div',
            {
              class: 'system-weekdays',
              role: 'group',
              'aria-label': I18n.t('tasks.form.weekdays'),
            },
            boxes
          )
        )
      );
    }
  }

  function warn(key, field) {
    toast(I18n.t(key), 'warning');
    focusNode(field);
  }

  function validate() {
    const name = nameInput.value.trim();
    const type = typeSelect.value;
    const command = cmdInput.value.trim();
    if (!name) {
      warn('tasks.err.nameRequired', nameInput);
      return null;
    }
    if (CONTROL_RE.test(name) || !TASK_NAME_RE.test(name)) {
      warn('tasks.err.nameInvalid', nameInput);
      return null;
    }
    if (!TASK_TYPES.includes(type)) {
      warn('tasks.err.nameInvalid', typeSelect);
      return null;
    }
    let time = null;
    let date = null;
    let weekdays = null;
    if (type === 'once' || type === 'daily' || type === 'weekly') {
      time = timeInput ? timeInput.value.trim() : '';
      if (!time) {
        warn('tasks.err.timeRequired', timeInput);
        return null;
      }
      if (!TIME_RE.test(time)) {
        warn('tasks.err.timeInvalid', timeInput);
        return null;
      }
    }
    if (type === 'once') {
      date = dateInput ? dateInput.value.trim() : '';
      if (!date) {
        warn('tasks.err.dateRequired', dateInput);
        return null;
      }
      if (!isRealDate(date)) {
        warn('tasks.err.dateInvalid', dateInput);
        return null;
      }
    }
    if (type === 'weekly') {
      weekdays = Array.from(dyn.weekdays)
        .filter((day) => Number.isInteger(day) && day >= 0 && day <= 6)
        .sort((a, b) => a - b);
      if (weekdays.length === 0) {
        warn('tasks.err.weekdaysRequired', weekdayInputs[0] || dynSlot);
        return null;
      }
    }
    if (!command) {
      warn('tasks.err.cmdRequired', cmdInput);
      return null;
    }
    if (command.length > 1024) {
      warn('tasks.err.cmdTooLong', cmdInput);
      return null;
    }
    if (CONTROL_RE.test(command)) {
      warn('tasks.err.cmdControl', cmdInput);
      return null;
    }
    const payload = { name, type, command };
    if (time !== null) payload.time = time;
    if (date !== null) payload.date = date;
    if (weekdays !== null) payload.weekdays = weekdays;
    return payload;
  }

  async function submit() {
    if (submitting || state.disposed) return;
    const payload = validate();
    if (!payload) return;
    submitting = true;
    setModalButton(submitBtn, true, I18n.t('tasks.create'), I18n.t('tasks.creating'));
    try {
      await api.post('/api/tasks', payload);
      submitting = false;
      if (state.disposed) return;
      closeModal(state);
      toast(I18n.t('tasks.created'), 'success');
      await loadTasks(state, false);
    } catch (err) {
      submitting = false;
      if (state.disposed) return;
      setModalButton(submitBtn, false, I18n.t('tasks.create'), I18n.t('tasks.creating'));
      toast(errText(err), 'error');
    }
  }

  const form = h(
    'form',
    {
      class: 'system-form',
      novalidate: true,
      onsubmit: (ev) => {
        ev.preventDefault();
        submit();
      },
      onkeydown: (ev) => handleFormEnter(ev, submit),
    },
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('tasks.form.name')),
      nameInput,
      h('span', { class: 'field-hint' }, I18n.t('tasks.form.nameHint'))
    ),
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('tasks.form.type')),
      typeSelect
    ),
    dynSlot,
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('tasks.form.command')),
      cmdInput,
      h('span', { class: 'field-hint' }, I18n.t('tasks.form.cmdHint'))
    )
  );
  rebuildDynamic();

  const m = openTrackedModal(state, {
    title: I18n.t('tasks.new'),
    content: form,
    actions: [
      {
        label: I18n.t('common.cancel'),
        class: 'btn-ghost',
        onclick: (ev, apiRef) => apiRef.close(),
      },
      {
        label: I18n.t('tasks.create'),
        class: 'btn-primary',
        onclick: () => submit(),
      },
    ],
  });
  if (!m) return;
  submitBtn = modalFootButtons(m).submit;
}

function mountTasks(el) {
  disposeState(activeState);
  const state = {
    page: 'tasks',
    title: I18n.t('nav.tasks'),
    disposed: false,
    seq: 0,
    modal: null,
    caps: null,
    me: {},
    tasks: [],
    loading: true,
    loaded: false,
    error: null,
    busy: null,
    updatedAt: 0,
    unavailable: false,
  };
  activeState = state;

  state.refreshBtn = h(
    'button',
    { type: 'button', class: 'btn', onclick: () => loadTasks(state, false) },
    icon('refresh', 15),
    h('span', {}, I18n.t('common.refresh'))
  );
  state.newBtn = h(
    'button',
    { type: 'button', class: 'btn btn-primary', onclick: () => openCreateTaskModal(state) },
    icon('plus', 16),
    h('span', {}, I18n.t('tasks.new'))
  );

  pageSkeleton(state, I18n.t('tasks.desc'), [state.refreshBtn, state.newBtn]);
  el.appendChild(state.root);
  renderTasks(state);
  loadTasks(state, true);
}

function unmountTasks() {
  disposeState(activeState);
  activeState = null;
}

// ===========================================================================
// Startup items
// ===========================================================================

function startupDesc(state) {
  const os = osOf(state);
  if (os === 'windows') return I18n.t('startup.descWindows');
  if (os === 'linux') return I18n.t('startup.descLinux');
  return I18n.t('startup.desc');
}

function startupSourceLabel(source) {
  const key = STARTUP_SOURCE_KEYS[source];
  return key ? I18n.t(key) : source;
}

function startupActionFor(item) {
  if (item.can_toggle !== true) return null;
  const id = String(item.id || '');
  const source = String(item.source || '');
  const isRun =
    id.startsWith('run:') ||
    source.startsWith('run') ||
    source === 'hkcu' ||
    source === 'hklm' ||
    source === 'hklm-wow';
  if (item.enabled === true) {
    return isRun ? { kind: 'remove', enable: false } : { kind: 'disable', enable: false };
  }
  if (isRun) return null; // Windows cannot re-enable a removed Run value via the API.
  return { kind: 'enable', enable: true };
}

function renderStartupTable(state) {
  return h(
    'div',
    { class: 'table-wrap' },
    h(
      'table',
      { class: 'data system-table startup-table' },
      h(
        'colgroup',
        {},
        h('col', { style: { width: '21%' } }),
        h('col', { style: { width: '29%' } }),
        h('col', { style: { width: '18%' } }),
        h('col', { style: { width: '12%' } }),
        h('col', { style: { width: '20%' } })
      ),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('common.name')),
          h('th', {}, I18n.t('startup.col.command')),
          h('th', {}, I18n.t('startup.col.source')),
          h('th', {}, I18n.t('common.status')),
          h('th', { class: 'actions' }, I18n.t('common.actions'))
        )
      ),
      h(
        'tbody',
        {},
        state.items.map((item) => renderStartupRow(state, item))
      )
    )
  );
}

function renderStartupRow(state, item) {
  const id = String(item.id ?? '');
  const name = String(item.name ?? '') || id || '—';
  const command = String(item.command ?? '').trim();
  const source = String(item.source ?? '');
  const enabled = item.enabled === true;
  const busy = state.busy !== null && state.busy === id;
  const action = startupActionFor(item);

  const nameCell = h(
    'td',
    {},
    h('div', { class: 'system-name-line' }, h('span', { class: 'system-name', title: name }, name))
  );
  const commandCell = h(
    'td',
    {},
    h(
      'code',
      { class: 'system-cmd', title: command || I18n.t('common.none') },
      command || '—'
    )
  );
  const sourceCell = h(
    'td',
    {},
    source
      ? badge(startupSourceLabel(source), STARTUP_SOURCE_KINDS[source] || 'muted')
      : h('span', { class: 'muted' }, '—')
  );
  const statusCell = h(
    'td',
    {},
    enabled
      ? badge(I18n.t('common.enabled'), 'ok')
      : badge(I18n.t('common.disabled'), 'muted')
  );

  let actionsCell;
  if (!action) {
    actionsCell = h(
      'td',
      { class: 'actions' },
      h(
        'span',
        { class: 'system-readonly', title: I18n.t('startup.readonlyHint') },
        badge(I18n.t('startup.readonly'), 'muted')
      )
    );
  } else {
    const labelKey =
      action.kind === 'remove'
        ? 'startup.action.remove'
        : action.kind === 'disable'
          ? 'startup.action.disable'
          : 'startup.action.enable';
    const label = I18n.t(labelKey);
    const iconName = action.kind === 'remove' ? 'trash' : action.kind === 'disable' ? 'stop' : 'check';
    const btnCls = ['btn', 'btn-ghost', 'btn-sm'];
    if (action.kind === 'remove') btnCls.push('system-danger');
    actionsCell = h(
      'td',
      { class: 'actions' },
      h(
        'div',
        { class: 'system-actions' },
        h(
          'button',
          {
            type: 'button',
            class: btnCls,
            title: label,
            'aria-label': label,
            disabled: busy,
            onclick: () => runStartupToggle(state, item, action),
          },
          icon(iconName, 14),
          h('span', {}, label)
        )
      )
    );
  }

  return h(
    'tr',
    { dataset: { startupId: id } },
    nameCell,
    commandCell,
    sourceCell,
    statusCell,
    actionsCell
  );
}

function renderStartup(state) {
  if (state.disposed || !state.root) return;
  const info = capabilityInfo(state, 'startup');
  const unavailable = !info.available;
  state.unavailable = unavailable;
  if (state.descEl) state.descEl.textContent = startupDesc(state);

  const banners = [];
  if (unavailable) banners.push(banner(unavailableText('startup', info.reason), 'warn'));
  else if (state.error && state.items.length > 0) banners.push(banner(errText(state.error), 'err'));
  state.bannerSlot.replaceChildren(...banners);

  if (state.loaded && !unavailable && !state.loading && !(state.error && state.items.length === 0)) {
    updateSummary(state, I18n.t('startup.count', { n: fmtNumber(state.items.length) }));
  } else {
    hideSummary(state);
  }

  const body = [];
  if (state.loading) {
    body.push(buildLoading());
  } else if (unavailable) {
    // Banner above explains the state.
  } else if (state.error && state.items.length === 0) {
    body.push(buildErrorBox(errText(state.error), () => loadStartup(state, true)));
  } else if (state.items.length === 0) {
    body.push(h('div', { class: 'card' }, emptyState(I18n.t('startup.empty'))));
  } else {
    body.push(renderStartupTable(state));
  }
  state.bodyEl.replaceChildren(...body);
}

async function loadStartup(state, initial) {
  if (state.disposed) return;
  const seq = ++state.seq;
  if (initial) {
    state.loading = true;
    state.error = null;
    renderStartup(state);
  }
  setRefreshBusy(state, true);
  try {
    await fetchContext(state);
    if (state.disposed || seq !== state.seq) return;
    const info = capabilityInfo(state, 'startup');
    if (!info.available) {
      state.items = [];
      state.loaded = true;
      state.loading = false;
      state.error = null;
      state.updatedAt = Date.now();
      return;
    }
    try {
      const data = await api.get('/api/startup');
      if (state.disposed || seq !== state.seq) return;
      state.items = Array.isArray(data)
        ? data.filter((item) => item && typeof item === 'object')
        : [];
      state.error = null;
      state.loaded = true;
      state.loading = false;
      state.updatedAt = Date.now();
    } catch (err) {
      if (state.disposed || seq !== state.seq) return;
      state.error = err;
      state.loaded = true;
      state.loading = false;
      if (!initial && state.items.length > 0) toast(errText(err), 'error');
    }
  } finally {
    if (!state.disposed && seq === state.seq) {
      state.loading = false;
      setRefreshBusy(state, false);
      renderStartup(state);
    }
  }
}

async function runStartupToggle(state, item, action) {
  if (state.disposed || state.busy !== null) return;
  const id = String(item.id ?? '');
  const name = String(item.name ?? '') || id;
  if (action.kind === 'remove') {
    const ok = await confirmDialog({
      title: I18n.t('startup.removeTitle'),
      message: I18n.t('startup.removeMsg', { name }),
      confirmText: I18n.t('startup.action.remove'),
      danger: true,
    });
    if (!ok || state.disposed) return;
  } else if (action.kind === 'disable') {
    const ok = await confirmDialog({
      title: I18n.t('startup.disableTitle'),
      message: I18n.t('startup.disableMsg', { name }),
      confirmText: I18n.t('startup.action.disable'),
    });
    if (!ok || state.disposed) return;
  }
  state.busy = id;
  renderStartup(state);
  let ok = false;
  try {
    await api.post('/api/startup/toggle', { id, enable: action.enable === true });
    ok = true;
    if (!state.disposed) {
      const key =
        action.kind === 'remove'
          ? 'startup.removeOk'
          : action.kind === 'disable'
            ? 'startup.disableOk'
            : 'startup.enableOk';
      toast(I18n.t(key), 'success');
    }
  } catch (err) {
    if (!state.disposed) toast(errText(err), 'error');
  }
  if (state.disposed) return;
  state.busy = null;
  if (ok) await loadStartup(state, false);
  else renderStartup(state);
}

function mountStartup(el) {
  disposeState(activeState);
  const state = {
    page: 'startup',
    title: I18n.t('nav.startup'),
    disposed: false,
    seq: 0,
    modal: null,
    caps: null,
    me: {},
    items: [],
    loading: true,
    loaded: false,
    error: null,
    busy: null,
    updatedAt: 0,
    unavailable: false,
  };
  activeState = state;

  state.refreshBtn = h(
    'button',
    { type: 'button', class: 'btn', onclick: () => loadStartup(state, false) },
    icon('refresh', 15),
    h('span', {}, I18n.t('common.refresh'))
  );

  pageSkeleton(state, I18n.t('startup.desc'), [state.refreshBtn]);
  el.appendChild(state.root);
  renderStartup(state);
  loadStartup(state, true);
}

function unmountStartup() {
  disposeState(activeState);
  activeState = null;
}

// ===========================================================================
// Local users & groups
// ===========================================================================

function groupChips(groups, max = 4) {
  if (!groups.length) return h('span', { class: 'muted' }, I18n.t('common.none'));
  const shown = groups.slice(0, max);
  const rest = groups.length - shown.length;
  return h(
    'div',
    { class: 'system-chips', title: groups.join(', ') },
    shown.map((name) => badge(name, 'muted')),
    rest > 0 ? badge(`+${rest}`, 'muted') : null
  );
}

function renderSection(titleText, countText, contentNode) {
  return h(
    'section',
    { class: 'system-section' },
    h(
      'div',
      { class: 'system-section-head' },
      h('h3', { class: 'system-section-title' }, titleText),
      badge(countText, 'muted')
    ),
    contentNode
  );
}

function renderUsersTable(state) {
  // UID is only meaningful where the platform reports one (Linux); Windows
  // users always have uid=null, so the column is omitted there.
  const showUid = state.users.some((user) => user.uid !== null && user.uid !== undefined);
  const widths = showUid
    ? ['14%', '6%', '15%', '11%', '9%', '9%', '36%']
    : ['15%', '16%', '11%', '9%', '9%', '40%'];
  return h(
    'div',
    { class: 'table-wrap' },
    h(
      'table',
      { class: 'data system-table users-table' },
      h(
        'colgroup',
        {},
        widths.map((width) => h('col', { style: { width } }))
      ),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('common.username')),
          showUid ? h('th', { class: 'num' }, I18n.t('users.col.uid')) : null,
          h('th', {}, I18n.t('users.col.groups')),
          h('th', {}, I18n.t('users.col.role')),
          h('th', {}, I18n.t('common.status')),
          h('th', {}, I18n.t('users.col.description')),
          h('th', { class: 'actions' }, I18n.t('common.actions'))
        )
      ),
      h(
        'tbody',
        {},
        state.users.map((user) => renderUserRow(state, user, showUid))
      )
    )
  );
}

function renderUserRow(state, user, showUid) {
  const username = String(user.username ?? '');
  const uid = user.uid;
  const groups = Array.isArray(user.groups)
    ? user.groups.map((name) => String(name)).filter(Boolean)
    : [];
  const admin = user.admin === true;
  const disabled = user.disabled === true;
  const description = String(user.description ?? '').trim();
  const busy = state.busy !== null && state.busy === username;

  const lowerSet = new Set(groups.map((name) => name.toLowerCase()));
  const availableGroups = state.groups
    .map((group) => String(group && group.name != null ? group.name : ''))
    .filter((name) => name && !lowerSet.has(name.toLowerCase()));
  const canRemoveGroup = groups.length > 0;

  const uidCell = h(
    'td',
    { class: 'num' },
    uid === null || uid === undefined ? h('span', { class: 'muted' }, '—') : String(uid)
  );
  const nameCell = h(
    'td',
    {},
    h('div', { class: 'system-name-line' }, h('span', { class: 'system-name', title: username }, username || '—'))
  );
  const groupsCell = h('td', {}, groupChips(groups, 4));
  const roleCell = h(
    'td',
    {},
    admin ? badge(I18n.t('common.admin'), 'ok') : badge(I18n.t('common.user'), 'muted')
  );
  const statusCell = h(
    'td',
    {},
    disabled
      ? badge(I18n.t('users.status.disabled'), 'muted')
      : badge(I18n.t('users.status.active'), 'ok')
  );
  const descCell = h(
    'td',
    {},
    description
      ? h('span', { class: 'system-desc', title: description }, description)
      : h('span', { class: 'muted' }, '—')
  );

  const textBtn = (iconName, label, title, onclick, disabledBtn) =>
    h(
      'button',
      {
        type: 'button',
        class: 'btn btn-ghost btn-sm',
        title,
        'aria-label': title,
        disabled: busy || disabledBtn,
        onclick,
      },
      icon(iconName, 14),
      h('span', {}, label)
    );

  const deleteBtn = h(
    'button',
    {
      type: 'button',
      class: 'btn btn-ghost btn-icon btn-sm system-danger',
      title: I18n.t('users.action.delete'),
      'aria-label': I18n.t('users.action.delete'),
      disabled: busy,
      onclick: () => runUserAction(state, user, 'delete'),
    },
    icon('trash', 14)
  );

  const actionsCell = h(
    'td',
    { class: 'actions' },
    h(
      'div',
      { class: 'system-actions' },
      disabled
        ? textBtn('check', I18n.t('users.action.unlock'), I18n.t('users.action.unlock'), () =>
            runUserAction(state, user, 'unlock')
          )
        : textBtn('lock', I18n.t('users.action.lock'), I18n.t('users.action.lock'), () =>
            runUserAction(state, user, 'lock')
          ),
      textBtn('edit', I18n.t('users.action.setPassword'), I18n.t('users.action.setPassword'), () =>
        openSetPasswordModal(state, user)
      ),
      textBtn(
        'plus',
        I18n.t('users.action.addGroup'),
        availableGroups.length ? I18n.t('users.action.addGroup') : I18n.t('users.noAvailableGroups'),
        () => openGroupModal(state, user, 'add'),
        availableGroups.length === 0
      ),
      textBtn(
        'close',
        I18n.t('users.action.removeGroup'),
        canRemoveGroup ? I18n.t('users.action.removeGroup') : I18n.t('users.noGroups'),
        () => openGroupModal(state, user, 'remove'),
        !canRemoveGroup
      ),
      deleteBtn
    )
  );

  const cells = [nameCell];
  if (showUid) cells.push(uidCell);
  cells.push(groupsCell, roleCell, statusCell, descCell, actionsCell);
  return h('tr', { dataset: { username } }, cells);
}

function renderGroupsTable(state) {
  return h(
    'div',
    { class: 'table-wrap' },
    h(
      'table',
      { class: 'data system-table groups-table' },
      h(
        'colgroup',
        {},
        h('col', { style: { width: '25%' } }),
        h('col', { style: { width: '9%' } }),
        h('col', { style: { width: '11%' } }),
        h('col', { style: { width: '55%' } })
      ),
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, I18n.t('users.col.group')),
          h('th', { class: 'num' }, I18n.t('users.col.gid')),
          h('th', { class: 'num' }, I18n.t('users.col.memberCount')),
          h('th', {}, I18n.t('users.col.members'))
        )
      ),
      h(
        'tbody',
        {},
        state.groups.map((group) => {
          const name = String(group && group.name != null ? group.name : '');
          const gid = group ? group.gid : null;
          const members = Array.isArray(group && group.members)
            ? group.members.map((member) => String(member)).filter(Boolean)
            : [];
          const shown = members.slice(0, 6);
          const rest = members.length - shown.length;
          const membersCell = members.length
            ? h(
                'div',
                { class: 'system-chips', title: members.join(', ') },
                shown.map((member) => badge(member, 'muted')),
                rest > 0 ? badge(`+${rest}`, 'muted') : null
              )
            : h('span', { class: 'muted' }, I18n.t('users.noMembers'));
          return h(
            'tr',
            { dataset: { group: name } },
            h('td', {}, h('span', { class: 'system-name', title: name }, name || '—')),
            h(
              'td',
              { class: 'num' },
              gid === null || gid === undefined ? h('span', { class: 'muted' }, '—') : String(gid)
            ),
            h('td', { class: 'num' }, fmtNumber(members.length)),
            h('td', {}, membersCell)
          );
        })
      )
    )
  );
}

function renderUsers(state) {
  if (state.disposed || !state.root) return;
  const info = capabilityInfo(state, 'users');
  const unavailable = !info.available;
  state.unavailable = unavailable;
  const hasData = state.users.length > 0 || state.groups.length > 0;

  const banners = [];
  if (unavailable) banners.push(banner(unavailableText('users', info.reason), 'warn'));
  else if (state.error && hasData) banners.push(banner(errText(state.error), 'err'));
  state.bannerSlot.replaceChildren(...banners);

  if (state.newBtn) state.newBtn.disabled = unavailable || (state.loading && !state.loaded);

  if (state.loaded && !unavailable && !state.loading && !(state.error && !hasData)) {
    updateSummary(
      state,
      I18n.t('users.summary', {
        users: fmtNumber(state.users.length),
        groups: fmtNumber(state.groups.length),
      })
    );
  } else {
    hideSummary(state);
  }

  const body = [];
  if (state.loading) {
    body.push(buildLoading());
  } else if (unavailable) {
    // Banner above explains the state.
  } else if (state.error && !hasData) {
    body.push(buildErrorBox(errText(state.error), () => loadUsers(state, true)));
  } else {
    const usersContent =
      state.users.length > 0
        ? renderUsersTable(state)
        : h('div', { class: 'card' }, emptyState(I18n.t('users.emptyUsers')));
    const groupsContent =
      state.groups.length > 0
        ? renderGroupsTable(state)
        : h('div', { class: 'card' }, emptyState(I18n.t('users.emptyGroups')));
    body.push(
      renderSection(
        I18n.t('users.usersTitle'),
        I18n.t('users.usersCount', { n: fmtNumber(state.users.length) }),
        usersContent
      )
    );
    body.push(
      renderSection(
        I18n.t('users.groupsTitle'),
        I18n.t('users.groupsCount', { n: fmtNumber(state.groups.length) }),
        groupsContent
      )
    );
  }
  state.bodyEl.replaceChildren(...body);
}

async function loadUsers(state, initial) {
  if (state.disposed) return;
  const seq = ++state.seq;
  if (initial) {
    state.loading = true;
    state.error = null;
    renderUsers(state);
  }
  setRefreshBusy(state, true);
  try {
    await fetchContext(state);
    if (state.disposed || seq !== state.seq) return;
    const info = capabilityInfo(state, 'users');
    if (!info.available) {
      state.users = [];
      state.groups = [];
      state.loaded = true;
      state.loading = false;
      state.error = null;
      state.updatedAt = Date.now();
      return;
    }
    try {
      const data = await api.get('/api/users');
      if (state.disposed || seq !== state.seq) return;
      const rawUsers = data && Array.isArray(data.users) ? data.users : [];
      const rawGroups = data && Array.isArray(data.groups) ? data.groups : [];
      state.users = rawUsers.filter((item) => item && typeof item === 'object');
      state.groups = rawGroups.filter((item) => item && typeof item === 'object');
      state.error = null;
      state.loaded = true;
      state.loading = false;
      state.updatedAt = Date.now();
    } catch (err) {
      if (state.disposed || seq !== state.seq) return;
      state.error = err;
      state.loaded = true;
      state.loading = false;
      if (!initial && (state.users.length > 0 || state.groups.length > 0)) {
        toast(errText(err), 'error');
      }
    }
  } finally {
    if (!state.disposed && seq === state.seq) {
      state.loading = false;
      setRefreshBusy(state, false);
      renderUsers(state);
    }
  }
}

async function runUserAction(state, user, action) {
  if (state.disposed || state.busy !== null) return;
  const username = String(user.username ?? '');
  if (action === 'lock') {
    const ok = await confirmDialog({
      title: I18n.t('users.lockTitle'),
      message: I18n.t('users.lockMsg', { username }),
      confirmText: I18n.t('users.action.lock'),
    });
    if (!ok || state.disposed) return;
  } else if (action === 'delete') {
    const ok = await confirmDialog({
      title: I18n.t('users.deleteTitle'),
      message: I18n.t('users.deleteMsg', { username }),
      confirmText: I18n.t('common.delete'),
      danger: true,
    });
    if (!ok || state.disposed) return;
  }
  state.busy = username;
  renderUsers(state);
  let ok = false;
  try {
    await api.post('/api/users/action', { username, action });
    ok = true;
    if (!state.disposed) {
      const key =
        action === 'lock'
          ? 'users.lockOk'
          : action === 'unlock'
            ? 'users.unlockOk'
            : 'users.deleteOk';
      toast(I18n.t(key), 'success');
    }
  } catch (err) {
    if (!state.disposed) toast(errText(err), 'error');
  }
  if (state.disposed) return;
  state.busy = null;
  if (ok) await loadUsers(state, false);
  else renderUsers(state);
}

function openSetPasswordModal(state, user) {
  if (state.disposed || state.modal) return;
  const username = String(user.username ?? '');
  let submitBtn = null;
  let submitting = false;

  const passInput = h('input', {
    class: 'input',
    type: 'password',
    name: 'password',
    autocomplete: 'new-password',
    maxlength: '1024',
    placeholder: I18n.t('users.form.passwordPlaceholder'),
    autofocus: true,
  });

  function validate() {
    const value = passInput.value;
    if (!value) {
      toast(I18n.t('users.err.passwordRequired'), 'warning');
      focusNode(passInput);
      return null;
    }
    if (value.length < 8) {
      toast(I18n.t('users.err.passwordTooShort'), 'warning');
      focusNode(passInput);
      return null;
    }
    if (value.length > 1024) {
      toast(I18n.t('users.err.passwordTooLong'), 'warning');
      focusNode(passInput);
      return null;
    }
    return value;
  }

  async function submit() {
    if (submitting || state.disposed) return;
    const value = validate();
    if (value === null) return;
    submitting = true;
    setModalButton(submitBtn, true, I18n.t('users.setPasswordSubmit'), I18n.t('users.saving'));
    try {
      await api.post('/api/users/action', { username, action: 'set_password', value });
      submitting = false;
      passInput.value = '';
      if (state.disposed) return;
      closeModal(state);
      toast(I18n.t('users.passwordSet'), 'success');
      await loadUsers(state, false);
    } catch (err) {
      submitting = false;
      if (state.disposed) return;
      setModalButton(submitBtn, false, I18n.t('users.setPasswordSubmit'), I18n.t('users.saving'));
      toast(errText(err), 'error');
    }
  }

  const form = h(
    'form',
    {
      class: 'system-form',
      novalidate: true,
      onsubmit: (ev) => {
        ev.preventDefault();
        submit();
      },
      onkeydown: (ev) => handleFormEnter(ev, submit),
    },
    h('p', { class: 'system-modal-desc' }, I18n.t('users.setPasswordDesc', { username })),
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('users.form.password')),
      passInput,
      h('span', { class: 'field-hint' }, I18n.t('users.form.passwordHint'))
    )
  );

  const m = openTrackedModal(state, {
    title: I18n.t('users.setPasswordTitle'),
    content: form,
    actions: [
      {
        label: I18n.t('common.cancel'),
        class: 'btn-ghost',
        onclick: (ev, apiRef) => apiRef.close(),
      },
      {
        label: I18n.t('users.setPasswordSubmit'),
        class: 'btn-primary',
        onclick: () => submit(),
      },
    ],
  });
  if (!m) return;
  submitBtn = modalFootButtons(m).submit;
}

function openGroupModal(state, user, mode) {
  if (state.disposed || state.modal) return;
  const username = String(user.username ?? '');
  const isAdd = mode === 'add';
  const userGroups = Array.isArray(user.groups)
    ? user.groups.map((name) => String(name)).filter(Boolean)
    : [];
  const lowerSet = new Set(userGroups.map((name) => name.toLowerCase()));
  const options = isAdd
    ? state.groups
        .map((group) => String(group && group.name != null ? group.name : ''))
        .filter((name) => name && !lowerSet.has(name.toLowerCase()))
    : userGroups;
  if (options.length === 0) return;

  let submitBtn = null;
  let submitting = false;
  const select = h(
    'select',
    { class: 'select', name: 'group', autofocus: true },
    options.map((name) => h('option', { value: name }, name))
  );
  const idleLabel = I18n.t(isAdd ? 'users.addGroupSubmit' : 'users.removeGroupSubmit');
  const busyLabel = I18n.t('users.saving');

  async function submit() {
    if (submitting || state.disposed) return;
    const value = select.value;
    if (!value) return;
    submitting = true;
    setModalButton(submitBtn, true, idleLabel, busyLabel);
    try {
      await api.post('/api/users/action', {
        username,
        action: isAdd ? 'add_group' : 'remove_group',
        value,
      });
      submitting = false;
      if (state.disposed) return;
      closeModal(state);
      toast(I18n.t(isAdd ? 'users.groupAdded' : 'users.groupRemoved'), 'success');
      await loadUsers(state, false);
    } catch (err) {
      submitting = false;
      if (state.disposed) return;
      setModalButton(submitBtn, false, idleLabel, busyLabel);
      toast(errText(err), 'error');
    }
  }

  const form = h(
    'form',
    {
      class: 'system-form',
      novalidate: true,
      onsubmit: (ev) => {
        ev.preventDefault();
        submit();
      },
      onkeydown: (ev) => handleFormEnter(ev, submit),
    },
    h(
      'p',
      { class: 'system-modal-desc' },
      I18n.t(isAdd ? 'users.addGroupDesc' : 'users.removeGroupDesc', { username })
    ),
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('users.form.group')),
      select
    )
  );

  const m = openTrackedModal(state, {
    title: I18n.t(isAdd ? 'users.addGroupTitle' : 'users.removeGroupTitle'),
    content: form,
    actions: [
      {
        label: I18n.t('common.cancel'),
        class: 'btn-ghost',
        onclick: (ev, apiRef) => apiRef.close(),
      },
      {
        label: idleLabel,
        class: 'btn-primary',
        onclick: () => submit(),
      },
    ],
  });
  if (!m) return;
  submitBtn = modalFootButtons(m).submit;
}

function openCreateUserModal(state) {
  if (state.disposed || state.modal || state.unavailable) return;
  const os = osOf(state);
  const isLinux = os === 'linux';
  const isWindows = os === 'windows';
  let submitBtn = null;
  let submitting = false;

  const usernameInput = h('input', {
    class: 'input',
    type: 'text',
    name: 'username',
    autocomplete: 'off',
    autocapitalize: 'off',
    spellcheck: 'false',
    maxlength: '32',
    placeholder: I18n.t('users.form.usernamePlaceholder'),
    autofocus: true,
  });
  const passwordInput = h('input', {
    class: 'input',
    type: 'password',
    name: 'password',
    autocomplete: 'new-password',
    maxlength: '1024',
    placeholder: I18n.t('users.form.passwordPlaceholder'),
  });
  const adminInput = h('input', { type: 'checkbox', name: 'admin' });
  const descInput = h('input', {
    class: 'input',
    type: 'text',
    name: 'description',
    autocomplete: 'off',
    maxlength: '256',
    placeholder: I18n.t('users.form.descriptionPlaceholder'),
  });

  const hintKey = isLinux
    ? 'users.form.usernameHintLinux'
    : isWindows
      ? 'users.form.usernameHintWindows'
      : 'users.form.usernameHint';

  function warn(key, field) {
    toast(I18n.t(key), 'warning');
    focusNode(field);
  }

  function validate() {
    const username = usernameInput.value.trim();
    const password = passwordInput.value;
    const description = descInput.value.trim();
    if (!username) {
      warn('users.err.usernameRequired', usernameInput);
      return null;
    }
    if (CONTROL_RE.test(username)) {
      warn('users.err.usernameControl', usernameInput);
      return null;
    }
    if (isLinux) {
      if (!LINUX_USER_RE.test(username)) {
        warn('users.err.usernameInvalidLinux', usernameInput);
        return null;
      }
    } else if (isWindows) {
      if (
        username.length < 1 ||
        username.length > 32 ||
        WIN_BAD_NAME_RE.test(username) ||
        username.endsWith('.')
      ) {
        warn('users.err.usernameInvalidWindows', usernameInput);
        return null;
      }
    } else if (username.length > 32 || WIN_BAD_NAME_RE.test(username) || username.endsWith('.')) {
      warn('users.err.usernameInvalidWindows', usernameInput);
      return null;
    }
    if (!password) {
      warn('users.err.passwordRequired', passwordInput);
      return null;
    }
    if (password.length < 8) {
      warn('users.err.passwordTooShort', passwordInput);
      return null;
    }
    if (password.length > 1024) {
      warn('users.err.passwordTooLong', passwordInput);
      return null;
    }
    if (description.length > 256) {
      warn('users.err.descriptionTooLong', descInput);
      return null;
    }
    return {
      username,
      password,
      admin: Boolean(adminInput.checked),
      description,
    };
  }

  async function submit() {
    if (submitting || state.disposed) return;
    const payload = validate();
    if (!payload) return;
    submitting = true;
    setModalButton(submitBtn, true, I18n.t('users.create'), I18n.t('users.creating'));
    try {
      await api.post('/api/users', payload);
      submitting = false;
      passwordInput.value = '';
      if (state.disposed) return;
      closeModal(state);
      toast(I18n.t('users.created'), 'success');
      await loadUsers(state, false);
    } catch (err) {
      submitting = false;
      if (state.disposed) return;
      setModalButton(submitBtn, false, I18n.t('users.create'), I18n.t('users.creating'));
      toast(errText(err), 'error');
    }
  }

  const form = h(
    'form',
    {
      class: 'system-form',
      novalidate: true,
      onsubmit: (ev) => {
        ev.preventDefault();
        submit();
      },
      onkeydown: (ev) => handleFormEnter(ev, submit),
    },
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('users.form.username')),
      usernameInput,
      h('span', { class: 'field-hint' }, I18n.t(hintKey))
    ),
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('users.form.password')),
      passwordInput,
      h('span', { class: 'field-hint' }, I18n.t('users.form.passwordHint'))
    ),
    h(
      'div',
      { class: 'field' },
      h(
        'label',
        { class: 'system-check system-admin-check' },
        adminInput,
        h('span', {}, I18n.t('users.form.admin'))
      ),
      h('span', { class: 'field-hint' }, I18n.t('users.form.adminHint'))
    ),
    h(
      'label',
      { class: 'field' },
      h('span', { class: 'field-label' }, I18n.t('users.form.description')),
      descInput
    )
  );

  const m = openTrackedModal(state, {
    title: I18n.t('users.newTitle'),
    content: form,
    actions: [
      {
        label: I18n.t('common.cancel'),
        class: 'btn-ghost',
        onclick: (ev, apiRef) => apiRef.close(),
      },
      {
        label: I18n.t('users.create'),
        class: 'btn-primary',
        onclick: () => submit(),
      },
    ],
  });
  if (!m) return;
  submitBtn = modalFootButtons(m).submit;
}

function mountUsers(el) {
  disposeState(activeState);
  const state = {
    page: 'users',
    title: I18n.t('nav.users'),
    disposed: false,
    seq: 0,
    modal: null,
    caps: null,
    me: {},
    users: [],
    groups: [],
    loading: true,
    loaded: false,
    error: null,
    busy: null,
    updatedAt: 0,
    unavailable: false,
  };
  activeState = state;

  state.refreshBtn = h(
    'button',
    { type: 'button', class: 'btn', onclick: () => loadUsers(state, false) },
    icon('refresh', 15),
    h('span', {}, I18n.t('common.refresh'))
  );
  state.newBtn = h(
    'button',
    { type: 'button', class: 'btn btn-primary', onclick: () => openCreateUserModal(state) },
    icon('plus', 16),
    h('span', {}, I18n.t('users.new'))
  );

  pageSkeleton(state, I18n.t('users.desc'), [state.refreshBtn, state.newBtn]);
  el.appendChild(state.root);
  renderUsers(state);
  loadUsers(state, true);
}

function unmountUsers() {
  disposeState(activeState);
  activeState = null;
}

// ---------------------------------------------------------------------------
// Page module export
// ---------------------------------------------------------------------------

export default {
  tasks: { titleKey: 'nav.tasks', mount: mountTasks, unmount: unmountTasks },
  startup: { titleKey: 'nav.startup', mount: mountStartup, unmount: unmountStartup },
  users: { titleKey: 'nav.users', mount: mountUsers, unmount: unmountUsers },
};
