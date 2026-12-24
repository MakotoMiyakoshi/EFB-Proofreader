// The only place that talks to the server. Same origin only.
export class ApiError extends Error {
  constructor(code, message, status, detail) {
    super(message);
    this.code = code;
    this.status = status;
    this.detail = detail || {};
  }
}

const TIMEOUT_MS = 15000;

async function call(method, path, body, { timeout = TIMEOUT_MS, signal } = {}) {
  const abort = new AbortController();
  const timer = timeout ? setTimeout(() => abort.abort('timeout'), timeout) : 0;
  if (signal) signal.addEventListener('abort', () => abort.abort(signal.reason), { once: true });
  const init = { method, credentials: 'same-origin', cache: 'no-store', signal: abort.signal, headers: {} };
  if (method !== 'GET') {
    init.headers['X-EFB'] = '1';
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body || {});
  }
  let response, data = null;
  try {
    response = await fetch(path, init);
    const text = await response.text();
    try { data = text ? JSON.parse(text) : {}; } catch { data = null; }
  } catch (error) {
    if (signal && signal.aborted) throw new ApiError('aborted', '中止しました。', 0);
    if (abort.signal.aborted) throw new ApiError('timeout', 'アプリからの応答がありません。', 0);
    throw new ApiError('offline', 'アプリ本体に接続できません。', 0);
  } finally {
    clearTimeout(timer);
  }
  if (!response.ok || data === null) {
    const e = (data && data.error) || {};
    throw new ApiError(e.code || `http_${response.status}`, e.message || '処理できませんでした。', response.status, e.detail);
  }
  return data;
}

export const get = (path, options) => call('GET', path, null, options);
export const post = (path, body, options) => call('POST', path, body, options);

const enc = encodeURIComponent;
export const api = {
  state: () => get('/api/state'),
  chapter: (ch) => get(`/api/chapters/${enc(ch)}`),
  items: (ch) => get(`/api/chapters/${enc(ch)}/items`).then((r) => r.items || r),
  notes: (ch) => get(`/api/chapters/${enc(ch)}/notes`).then((r) => r.notes || r),
  segments: (ch) => get(`/api/chapters/${enc(ch)}/segments`).then((r) => r.segments || r),
  text: (sha, sheet) => get(`/api/doc/${enc(sha)}/sheet/${sheet}/text`),
  imageUrl: (sha, sheet, scale) => `/api/doc/${enc(sha)}/sheet/${sheet}/image?s=${scale}`,
  decide: (uid, body) => post(`/api/items/${uid}/decision`, body),
  createItem: (body) => post('/api/items', body),
  setAnchor: (uid, body) => post(`/api/items/${uid}/anchor`, body),
  setNote: (uid, body) => post(`/api/notes/${uid}`, body),
  undo: () => post('/api/undo', {}),
  position: (body) => post('/api/position', body),
};
