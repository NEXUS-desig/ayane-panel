// Ayane Panel i18n engine.
//
// Exports a singleton `I18n` object (no dependency on api.js / ui.js):
//   I18n.init({ defaultLang })  resolve ?lang= → localStorage → defaultLang
//   I18n.t(key, vars)           lookup with zh fallback; missing key → key
//   I18n.setLang(lang)          persist, sync <html lang>, apply(), dispatch 'ayane:lang'
//   I18n.apply(root)            translate [data-i18n*] attributes in a subtree
//   I18n.lang / I18n.supported / I18n.locale()
//
// The dictionaries live in ./i18n-data.js (base keys + per-page dict merges).

import { DICT } from './i18n-data.js';

const STORAGE_KEY = 'ayane-panel-lang';
const SUPPORTED = ['zh', 'en', 'ja'];
const HTML_LANG = { zh: 'zh-CN', en: 'en', ja: 'ja' };
const DEFAULT_LANG = 'zh';

let currentLang = DEFAULT_LANG;
const warnedKeys = new Set();

function normalizeLang(value) {
  if (typeof value !== 'string') return null;
  const lang = value.trim().toLowerCase();
  return SUPPORTED.includes(lang) ? lang : null;
}

function storageGet() {
  try {
    return window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function storageSet(lang) {
  try {
    window.localStorage.setItem(STORAGE_KEY, lang);
  } catch {
    /* private mode / storage disabled — ignore */
  }
}

function urlLang() {
  try {
    const params = new URLSearchParams(window.location.search || '');
    return params.get('lang');
  } catch {
    return null;
  }
}

function syncHtmlLang() {
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.lang = HTML_LANG[currentLang] || HTML_LANG[DEFAULT_LANG];
  }
}

export const I18n = {
  supported: SUPPORTED.slice(),

  get lang() {
    return currentLang;
  },

  /** Intl locale tag for the active language: 'zh-CN' | 'en' | 'ja'. */
  locale() {
    return HTML_LANG[currentLang] || 'zh-CN';
  },

  /**
   * Resolve the initial language and sync <html lang>.
   * Order: ?lang= URL param → localStorage["ayane-panel-lang"] → defaultLang.
   */
  init({ defaultLang = DEFAULT_LANG } = {}) {
    const fallback = normalizeLang(defaultLang) || DEFAULT_LANG;
    const resolved = normalizeLang(urlLang()) || normalizeLang(storageGet()) || fallback;
    currentLang = resolved;
    syncHtmlLang();
    return currentLang;
  },

  /**
   * Translate a key. Missing keys fall back to zh, then return the key itself
   * (warning once per missing key on the console). `{name}` placeholders are
   * replaced from `vars`.
   */
  t(key, vars) {
    if (key === null || key === undefined) return '';
    const k = String(key);
    const table = DICT[currentLang] || DICT[DEFAULT_LANG] || {};
    let value = table[k];
    if (value === undefined) {
      const zhTable = DICT[DEFAULT_LANG] || {};
      value = zhTable[k];
    }
    if (value === undefined) {
      if (!warnedKeys.has(k)) {
        warnedKeys.add(k);
        if (typeof console !== 'undefined' && console.warn) {
          console.warn(`[i18n] missing key: ${k}`);
        }
      }
      return k;
    }
    value = String(value);
    if (vars && typeof vars === 'object') {
      value = value.replace(/\{(\w+)\}/g, (match, name) =>
        Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
      );
    }
    return value;
  },

  /** Switch language: validate, persist, sync <html lang>, apply(), emit 'ayane:lang'. */
  setLang(lang) {
    const next = normalizeLang(lang);
    if (!next) return false;
    currentLang = next;
    storageSet(next);
    syncHtmlLang();
    this.apply(typeof document !== 'undefined' ? document : null);
    try {
      window.dispatchEvent(new CustomEvent('ayane:lang', { detail: { lang: next } }));
    } catch {
      /* non-browser environment */
    }
    return true;
  },

  /**
   * Translate the DOM subtree rooted at `root` (default: document):
   *  - [data-i18n]              → textContent
   *  - [data-i18n-placeholder]  → placeholder attribute
   *  - [data-i18n-title]        → title attribute
   *  - [data-i18n-aria-label]   → aria-label attribute
   */
  apply(root = typeof document !== 'undefined' ? document : null) {
    if (!root || typeof root.querySelectorAll !== 'function') return;
    root.querySelectorAll('[data-i18n]').forEach((el) => {
      el.textContent = this.t(el.getAttribute('data-i18n'));
    });
    root.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
      el.setAttribute('placeholder', this.t(el.getAttribute('data-i18n-placeholder')));
    });
    root.querySelectorAll('[data-i18n-title]').forEach((el) => {
      el.setAttribute('title', this.t(el.getAttribute('data-i18n-title')));
    });
    root.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
      el.setAttribute('aria-label', this.t(el.getAttribute('data-i18n-aria-label')));
    });
  },
};

export default I18n;
