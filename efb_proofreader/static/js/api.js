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

async function call(method, path, body, { timeout = TIMEOUT_MS, signal, raw = false } = {}) {
  const abort = new AbortController();
  const timer = timeout ? setTimeout(() => abort.abort('timeout'), timeout) : 0;
  if (signal) signal.addEventListener('abort', () => abort.abort(signal.reason), { once: true });
  const init = { method, credentials: 'same-origin', cache: 'no-store', signal: abort.signal, headers: {} };
  if (method !== 'GET') {
    init.headers['X-EFB'] = '1';
    init.headers['Content-Type'] = raw ? 'application/octet-stream' : 'application/json';
    init.body = raw ? body : JSON.stringify(body || {});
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
  original: (ch) => get(`/api/chapters/${enc(ch)}/original`).then((r) => r.blocks),
  segments: (ch) => get(`/api/chapters/${enc(ch)}/segments`).then((r) => r.segments || r),
  text: (sha, sheet) => get(`/api/doc/${enc(sha)}/sheet/${sheet}/text`),
  imageUrl: (sha, sheet, scale) => `/api/doc/${enc(sha)}/sheet/${sheet}/image?s=${scale}`,
  decide: (uid, body) => post(`/api/items/${uid}/decision`, body),
  createItem: (body) => post('/api/items', body),
  setAnchor: (uid, body) => post(`/api/items/${uid}/anchor`, body),
  setNote: (uid, body) => post(`/api/notes/${uid}`, body),
  setNotes: (ch, body) => post(`/api/chapters/${ch}/notes/status`, body, { timeout: 60000 }),
  sift: (ch, status) => post(`/api/chapters/${ch}/sift`, { status }).then((r) => r.job),
  bulk: (ch) => get(`/api/chapters/${ch}/bulk`),
  bulkAccept: (ch, items) => post(`/api/chapters/${ch}/bulk`, { items }, { timeout: 180000 }),
  undo: (request) => post('/api/undo', { request }),
  position: (body) => post('/api/position', body),
  history: (uid) => get(`/api/items/${uid}/history`).then((r) => r.events),
  math: (tex) => post('/api/math', { tex }).then((r) => r.mathml),
  sheetMap: (body) => post('/api/sheet-map', body).then((r) => r.job),
  leaf: (body) => post('/api/leaf', body),
  createNote: (body) => post('/api/notes', body).then((r) => r.note),
  job: (id) => get(`/api/jobs/${enc(id)}`).then((r) => r.job),
  // The bytes go out untouched, so that the server can name the line where an encoding is wrong.
  importPreview: (file) => post(`/api/import/preview?name=${enc(file.name)}`, file, { raw: true, timeout: 60000 }),
  importCommit: (token, allowPartial) => post('/api/import/commit', { token, allow_partial: allowPartial }, { timeout: 600000 }),
  conflicts: (ch) => get(`/api/chapters/${enc(ch)}/conflicts`).then((r) => r.conflicts),
  resolveConflict: (id, useIncoming) => post(`/api/conflicts/${id}`, { use_incoming: useIncoming }),
  output: (ch) => get(`/api/chapters/${enc(ch)}/output`),
  exports: (ch) => get(`/api/exports?ch=${enc(ch)}`).then((r) => r.exports),
  startExport: (body) => post('/api/exports', body).then((r) => r.job),
  reveal: (id) => post(`/api/exports/${id}/reveal`),
  fileUrl: (id) => `/api/exports/${id}/file`,
  thumbUrl: (id, n) => `/api/exports/${id}/thumb/${n}`,
  backup: () => post('/api/backup', {}, { timeout: 60000 }),
  backups: () => get('/api/backups'),
  restoreCheck: (name) => post('/api/restore/check', { name }, { timeout: 60000 }),
  restore: (name) => post('/api/restore', { name }, { timeout: 120000 }),
  settings: (body) => post('/api/settings', body),
  diagnostics: () => get('/api/diagnostics', { timeout: 30000 }),
  shutdown: () => post('/api/shutdown'),
};
