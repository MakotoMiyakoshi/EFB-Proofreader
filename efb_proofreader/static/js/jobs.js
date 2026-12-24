// Long work on the server: follow a job and show how far it is.
import { h, replace } from './dom.js';
import { api, ApiError } from './api.js';

const wait = (ms) => new Promise((r) => { setTimeout(r, ms); });

/** Polls until the job has ended. Resolves to its result; a failed job is thrown as an ApiError. */
export async function follow(job, onStep) {
  let j = job, misses = 0;
  while (j.state === 'running') {
    onStep?.(j);
    await wait(500);
    try { j = await api.job(j.id); misses = 0; } catch (e) { misses += 1; if (misses > 6 || e.status === 404) throw e; }
  }
  if (j.state === 'failed') {
    const e = j.error || {};
    throw new ApiError(e.code || 'job_failed', typeof e === 'string' ? e : e.message || '処理に失敗しました。', 0, e.detail);
  }
  onStep?.(j);
  return j.result;
}

export function progress(el, job) {
  const bar = h('i');
  if (job.total) bar.style.width = `${Math.min(100, (job.done / job.total) * 100)}%`;
  replace(el, h('p', { text: `${job.message || '処理しています'}${job.total ? `　${job.done}／${job.total}` : ''}` }), h('div', { class: job.total ? 'meter wide' : 'meter wide is-open', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': String(job.total || 0), 'aria-valuenow': job.total ? String(job.done) : null }, bar));
}
