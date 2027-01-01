// Key-parity checks for the Ayane Panel i18n dictionaries.
// Run: node tests/test_i18n_keys.mjs
import { DICT } from '../static/js/i18n-data.js';

const LANGS = ['zh', 'en', 'ja'];

// Backend error catalog (ayane_panel/errors.py STATUS_BY_CODE) + the two
// frontend-only codes (err.network, err.unknown).
const ERROR_CODES = [
  'bad_request',
  'unauthorized',
  'forbidden',
  'csrf',
  'rate_limited',
  'not_found',
  'unsupported',
  'needs_admin',
  'invalid_arg',
  'op_failed',
  'offset_conflict',
  'exists',
  'not_dir',
  'is_dir',
  'permission_denied',
  'login_failed',
  'internal',
  'password_wrong',
  'not_text',
];

const NAV_PAGES = [
  'dashboard',
  'monitor',
  'processes',
  'services',
  'startup',
  'tasks',
  'users',
  'logs',
  'files',
  'terminal',
  'docker',
  'network',
  'firewall',
  'settings',
];

const REQUIRED_BASE_KEYS = [
  'app.title',
  'app.tagline',
  'app.logoAlt',
  'nav.group.overview',
  'nav.group.system',
  'nav.group.ops',
  'nav.group.network',
  'nav.group.bottom',
  'login.title',
  'login.subtitle',
  'login.username',
  'login.password',
  'login.submit',
  'login.submitting',
  'login.failed',
  'login.placeholderUser',
  'login.placeholderPass',
  'login.loggedOut',
  'login.sessionExpired',
  'theme.light',
  'theme.dark',
  'theme.toggle',
  'lang.label',
  'page.placeholder',
  'banner.needsAdmin',
  'banner.unavailable',
  'time.justNow',
  'time.secondsAgo',
  'time.minutesAgo',
  'common.loading',
  'common.refresh',
  'common.save',
  'common.cancel',
  'common.confirm',
  'common.logout',
];

const REQUIRED_COMMON_KEYS = [
  'loading', 'refresh', 'save', 'cancel', 'confirm', 'delete', 'edit', 'close',
  'search', 'add', 'retry', 'copy', 'copied', 'copyPath', 'ok', 'error',
  'warning', 'info', 'yes', 'no', 'actions', 'name', 'status', 'none', 'more',
  'back', 'submit', 'unknown', 'username', 'password', 'logout', 'on', 'off',
  'enabled', 'disabled', 'running', 'stopped', 'all', 'empty', 'total',
  'updated', 'refreshInterval', 'seconds', 'minutes', 'hours', 'days', 'ms',
  'admin', 'user', 'searchPlaceholder', 'filterPlaceholder', 'confirmDanger',
  'operationFailed', 'saved', 'deleted', 'created',
];

const failures = [];
const fail = (message) => failures.push(message);

const hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);

// ---- shape ---------------------------------------------------------------
if (!DICT || typeof DICT !== 'object') {
  fail('i18n-data.js does not export DICT');
}
for (const lang of LANGS) {
  if (!DICT || typeof DICT[lang] !== 'object' || DICT[lang] === null) {
    fail(`DICT.${lang} is missing or not an object`);
  }
}

if (failures.length === 0) {
  // ---- key parity ----------------------------------------------------------
  const keys = {};
  for (const lang of LANGS) keys[lang] = Object.keys(DICT[lang]).sort();
  const base = keys.zh;
  for (const lang of ['en', 'ja']) {
    const set = new Set(keys[lang]);
    const missing = base.filter((k) => !set.has(k));
    const extra = keys[lang].filter((k) => !base.includes(k));
    if (missing.length) {
      fail(`DICT.${lang} is missing ${missing.length} key(s) present in zh: ${missing.slice(0, 20).join(', ')}${missing.length > 20 ? ', …' : ''}`);
    }
    if (extra.length) {
      fail(`DICT.${lang} has ${extra.length} key(s) absent from zh: ${extra.slice(0, 20).join(', ')}${extra.length > 20 ? ', …' : ''}`);
    }
  }
  if (base.length === 0) fail('DICT.zh has no keys');

  // ---- non-empty string values --------------------------------------------
  for (const lang of LANGS) {
    for (const key of keys[lang]) {
      const value = DICT[lang][key];
      if (typeof value !== 'string') {
        fail(`DICT.${lang}[${key}] is not a string`);
      } else if (value.trim() === '') {
        fail(`DICT.${lang}[${key}] is an empty string`);
      }
    }
  }

  // ---- error catalog completeness -----------------------------------------
  for (const code of [...ERROR_CODES, 'network', 'unknown']) {
    const key = `err.${code}`;
    for (const lang of LANGS) {
      if (!hasOwn(DICT[lang], key)) {
        fail(`DICT.${lang} is missing error catalog key ${key}`);
      } else if (DICT[lang][key] === key) {
        fail(`DICT.${lang}[${key}] is just the key itself`);
      }
    }
  }

  // ---- nav keys for all 14 pages ------------------------------------------
  for (const page of NAV_PAGES) {
    const key = `nav.${page}`;
    for (const lang of LANGS) {
      if (!hasOwn(DICT[lang], key)) fail(`DICT.${lang} is missing nav key ${key}`);
      else if (DICT[lang][key] === key) fail(`DICT.${lang}[${key}] is just the key itself`);
    }
  }

  // ---- required base keys -------------------------------------------------
  for (const key of [...REQUIRED_BASE_KEYS, ...REQUIRED_COMMON_KEYS.map((k) => `common.${k}`)]) {
    for (const lang of LANGS) {
      if (!hasOwn(DICT[lang], key)) fail(`DICT.${lang} is missing base key ${key}`);
    }
  }
}

if (failures.length > 0) {
  console.error(`i18n key parity check FAILED (${failures.length} problem(s)):`);
  for (const message of failures) console.error(`  - ${message}`);
  process.exit(1);
}

const count = Object.keys(DICT.zh).length;
console.log(`i18n key parity OK: ${count} keys in zh/en/ja (${ERROR_CODES.length + 2} error codes, ${NAV_PAGES.length} nav pages).`);
