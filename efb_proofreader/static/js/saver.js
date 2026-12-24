// One write at a time. "Saved" is shown only after the server has confirmed the commit.
const listeners = new Set();
export const saver = { state: 'saved', at: null, message: '', task: null, busy: false };

const emit = () => listeners.forEach((fn) => fn(saver));
export const onSave = (fn) => { listeners.add(fn); fn(saver); };
export const setSavedAt = (at) => { saver.at = at || saver.at; emit(); };

/**
 * task: {label, key, send() -> Promise, done(result), conflict(error)}
 * Returns true (committed), 'conflict', 'refused' (the server said no: nothing to retry), 'failed' (kept for a
 * retry together with the user's input), 'busy', or 'blocked' (another failed save has to be settled first).
 */
export async function save(task) {
  if (saver.busy) return 'busy';
  if (saver.task && saver.task.key !== task.key) return 'blocked';
  Object.assign(saver, { busy: true, state: 'saving', message: task.label, task: null });
  emit();
  let result;
  try {
    result = await task.send();
  } catch (error) {
    saver.busy = false;
    if (error.code === 'revision_conflict' && task.conflict) {
      Object.assign(saver, { state: 'conflict', message: task.label });
      emit();
      await task.conflict(error);
      if (saver.state === 'conflict') { saver.state = 'saved'; emit(); }
      return 'conflict';
    }
    const refused = error.status >= 400 && error.status < 500 && error.status !== 401 && error.status !== 403;
    Object.assign(saver, refused ? { state: 'refused', message: error.message } : { state: 'failed', message: `${task.label}：${error.message}`, task });
    emit();
    return saver.state;
  }
  Object.assign(saver, { busy: false, state: 'saved', message: '', at: new Date().toISOString() });
  emit();
  if (task.done) await task.done(result);
  return true;
}

export const retry = () => (saver.task && !saver.busy ? save(saver.task) : Promise.resolve(false));
export function dropFailed() {
  if (saver.busy) return;
  Object.assign(saver, { task: null, state: 'saved', message: '' });
  emit();
}
