// Ayane Panel API client.
//
// Every backend response uses the JSON envelope:
//   success: { "ok": true,  "data": ... }               → resolves `data`
//   failure: { "ok": false, "code": "err.xxx", ... }    → throws ApiError
//
// - All requests send `credentials: 'same-origin'` (session cookie).
// - Non-GET requests send `X-CSRF-Token: api.csrf` when a token is set.
// - `ApiError.message` is the localized `I18n.t(code)` text (falling back to
//   the server's English `message` for unknown codes).
// - Network failures throw `ApiError('err.network', ..., 0)`.
// - HTTP 401 (except from /api/auth/login) invokes `api.onUnauthorized`.

import { I18n } from './i18n.js';

export class ApiError extends Error {
  /**
   * @param {string} code    e.g. 'err.login_failed', 'err.network'
   * @param {string} message localized human-readable message
   * @param {number} status  HTTP status (0 for network failures)
   * @param {*}      data    optional structured payload from the server
   */
  constructor(code, message = '', status = 0, data = null) {
    super(message || code || 'error');
    this.name = 'ApiError';
    this.code = typeof code === 'string' && code ? code : 'err.unknown';
    this.status = Number.isFinite(Number(status)) ? Number(status) : 0;
    this.data = data === undefined ? null : data;
  }
}

let csrfToken = '';

function localizedMessage(code, fallback) {
  const translated = I18n.t(code);
  if (translated && translated !== code) return translated;
  return fallback || translated || code;
}

function isLoginPath(path) {
  return String(path).startsWith('/api/auth/login');
}

function notifyUnauthorized() {
  const handler = api.onUnauthorized;
  if (typeof handler !== 'function') return;
  try {
    handler();
  } catch (err) {
    if (typeof console !== 'undefined' && console.error) {
      console.error('[api] onUnauthorized handler failed:', err);
    }
  }
}

function normalizeBody(body) {
  if (body === null || body === undefined) return new Uint8Array(0);
  return body;
}

function statusFallbackCode(status) {
  if (status === 401) return 'err.unauthorized';
  if (status === 403) return 'err.forbidden';
  if (status === 404) return 'err.not_found';
  if (status === 409) return 'err.exists';
  if (status === 429) return 'err.rate_limited';
  if (status === 501) return 'err.unsupported';
  if (status >= 500) return 'err.internal';
  return 'err.unknown';
}

/**
 * Perform a request and unwrap the JSON envelope.
 * @param {'GET'|'POST'} method
 * @param {string} path
 * @param {{ json?: *, body?: *, contentType?: string, headers?: Record<string,string> }} [opts]
 */
async function request(method, path, opts = {}) {
  const url = String(path);
  const headers = { ...(opts.headers || {}) };
  const init = {
    method,
    credentials: 'same-origin',
    headers,
  };

  if (opts.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.json);
  } else if (opts.body !== undefined) {
    headers['Content-Type'] = opts.contentType || 'application/octet-stream';
    init.body = normalizeBody(opts.body);
  }

  if (method !== 'GET' && method !== 'HEAD' && csrfToken) {
    headers['X-CSRF-Token'] = csrfToken;
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (err) {
    throw new ApiError('err.network', I18n.t('err.network'), 0, null);
  }

  let text = '';
  try {
    text = await response.text();
  } catch (err) {
    text = '';
  }

  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch (err) {
      payload = null;
    }
  }

  if (response.status === 401 && !isLoginPath(url)) {
    notifyUnauthorized();
  }

  if (payload && typeof payload === 'object' && typeof payload.ok === 'boolean') {
    if (payload.ok) return payload.data === undefined ? null : payload.data;
    const code =
      typeof payload.code === 'string' && payload.code ? payload.code : 'err.unknown';
    const message = localizedMessage(
      code,
      typeof payload.message === 'string' ? payload.message : ''
    );
    throw new ApiError(code, message, response.status || 0, payload.data === undefined ? null : payload.data);
  }

  if (!response.ok) {
    const code = statusFallbackCode(response.status);
    throw new ApiError(code, I18n.t(code), response.status || 0, null);
  }

  if (!text) return null;
  throw new ApiError('err.unknown', I18n.t('err.unknown'), response.status || 0, null);
}

export const api = {
  /** Callback invoked on HTTP 401 (except /api/auth/login). Assign a function. */
  onUnauthorized: null,

  /** Current CSRF token ('' when unset). */
  get csrf() {
    return csrfToken;
  },

  getCsrf() {
    return csrfToken;
  },

  setCsrf(token) {
    csrfToken = typeof token === 'string' ? token : '';
  },

  /** GET /api/... → resolves the envelope `data`. */
  get(path) {
    return request('GET', path);
  },

  /** POST /api/... with a JSON body (defaults to `{}` when omitted) → resolves `data`. */
  post(path, bodyJson) {
    return request('POST', path, {
      json: bodyJson === undefined ? {} : bodyJson,
    });
  },

  /** POST raw bytes (Uint8Array / ArrayBuffer / Blob) with a Content-Type → resolves `data`. */
  postRaw(path, bodyBytes, contentType = 'application/octet-stream') {
    return request('POST', path, {
      body: normalizeBody(bodyBytes),
      contentType,
    });
  },

  /**
   * Upload one file chunk:
   *   POST /api/files/upload/chunk?id=<id>&offset=<offset>  (raw body)
   * Resolves `{ offset, done }`. On 409 `err.offset_conflict` the thrown
   * ApiError carries `data.offset` (resume from that offset).
   */
  async uploadChunk(id, offset, bodyBytes) {
    const query = new URLSearchParams({
      id: String(id),
      offset: String(offset),
    });
    const data = await request(
      'POST',
      `/api/files/upload/chunk?${query.toString()}`,
      {
        body: normalizeBody(bodyBytes),
        contentType: 'application/octet-stream',
      }
    );
    return data;
  },
};

export default api;
