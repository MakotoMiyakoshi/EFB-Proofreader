// Decisions, new items, positions and undo. Every path goes through save(); the view moves on only after confirmation.
import { h } from './dom.js';
import { api } from './api.js';
import { save, saver } from './saver.js';
import { S, emit, currentItem, currentNote, putItem, putNote, nextUnfinished, neighbour } from './store.js';
import { W, seenNow } from './workbench.js';
import { finalOf, savedFinal, renderPanel, closeForm } from './panel.js';
import { toast, dialog } from './dialog.js';
import { ACTION_DONE, STATUS, NOTE_STATUS, KIND, dateTime } from './labels.js';

const DWELL_MS = 160; // a second key press or click within this time was meant for the previous item
const RESULT = { accept: 'accepted', reject: 'rejected', hold: 'held', reset: 'pending' };
let shownAt = 0;
export const markShown = () => { shownAt = performance.now(); };
const tooSoon = () => performance.now() - shownAt < DWELL_MS;
const typed = []; // wording typed before each decision of this session, so that undo can give it back

async function run(task) {
  const result = await save(task);
  if (result === 'refused') toast(saver.message, 'error');
  if (result === 'blocked') toast(`${saver.task.label}がまだ保存できていません。先に再試行するか、取り下げてください。`, 'error');
  return result === true;
}

export function openNext(uid) {
  const next = nextUnfinished(uid);
  if (next) { emit('open', next.uid); return true; }
  const left = S.mode === 'notes' ? '朱書き' : S.mode === 'index' ? '索引語' : '候補';
  toast(Object.values(S.filters[S.mode] || {}).some(Boolean) ? `この絞り込みで未処理の${left}はもうありません。` : `未処理の${left}はもうありません。`);
  return false;
}
/** Where to go after a decision: on to the next open one, or simply down the list when browsing decided items. */
function advance(uid) {
  const f = S.filters[S.mode] || {};
  if (f.status && !['pending', 'held', 'open', 'needs_reply'].includes(f.status)) { const n = neighbour(uid, 1); if (n) { emit('open', n.uid); return; } }
  const message = document.getElementById('toast').textContent;
  if (!openNext(uid)) { emit('current'); if (message) toast(`${message}　未処理はもうありません。`); }
}

export const describe = (final, item) => (item.kind === 'delete' ? '（削除）' : item.kind === 'underline' ? '（下線を引く）' : item.kind === 'index' ? [final.term && final.term.head, final.term && final.term.reading, final.term && final.term.en].filter(Boolean).join('／') : final.target || '（空）');
const version = (title, status, wording, when) => h('section', null, h('h3', { text: title }), h('p', null, h('b', { text: status })), h('p', { class: 'jp', text: wording }), h('p', { class: 'dim', text: when }));
const CHOICES = [{ label: '保存されている版を残す', value: 'theirs' }, { label: 'この画面の版で保存', value: 'mine', primary: true }];

async function itemConflict(error, item, body, again) {
  const theirs = error.detail.current, wanted = RESULT[body.action];
  if (!theirs) { toast(error.message, 'error'); return; }
  if ((body.action === 'route' ? theirs.decision.route === body.route : theirs.decision.status === wanted && (!body.route || theirs.decision.route === body.route)) && (!body.final || JSON.stringify(savedFinal(theirs)) === JSON.stringify(body.final))) {
    // The earlier attempt had reached the database although its answer was lost.
    S.drafts.delete(item.uid); putItem(theirs); emit('items'); toast(`${item.id} はすでに保存されていました。`);
    if (S.uid === item.uid) advance(item.uid);
    return;
  }
  const choice = await dialog({
    title: `${item.id} は別の画面で先に変更されています`, wide: true, actions: CHOICES,
    body: [h('p', { text: 'どちらを使うか選んでください。選ばなかった版も履歴に残ります。' }), h('div', { class: 'two' },
      version('保存されている版', STATUS[theirs.decision.status].label, describe(savedFinal(theirs), theirs), dateTime(theirs.decision.updated_at)),
      version('この画面の版', wanted ? STATUS[wanted].label : '修正', describe(body.final || savedFinal(item), item), 'まだ保存されていません'))],
  });
  putItem(theirs);
  if (choice === 'mine') { emit('items'); await again(theirs.decision.revision); return; }
  if (choice === 'theirs') S.drafts.delete(item.uid); else if (body.final) S.drafts.set(item.uid, body.final);
  emit('items'); renderPanel();
}

function itemDone(item, { stay, message, action }) {
  return (r) => {
    typed.push({ uid: item.uid, draft: S.drafts.get(item.uid) || null });
    S.drafts.delete(item.uid); S.routes.delete(item.uid);
    putItem(r.item); emit('items');
    const now = r.item, unplaced = now.decision.status === 'accepted' && (now.blocked ? now.blocked.includes('position') : now.position !== 'verified');
    const reopened = !!message && item.decision.status === 'accepted' && now.decision.status !== 'accepted';
    toast(`${item.id} を${message || ACTION_DONE[action]}。${unplaced ? '位置が未確認のため、PDFにはまだ出ません。' : ''}${reopened ? 'もう一度、採用してください。' : ''}`, unplaced || reopened ? 'warn' : 'info');
    if (!stay && S.uid === item.uid) advance(item.uid); else renderPanel();
  };
}

export async function decide(action) {
  const item = currentItem();
  if (!item || saver.busy || tooSoon()) return;
  const draft = S.drafts.get(item.uid), final = finalOf(item), seen = seenNow(item), route = action === 'accept' && S.routes.get(item.uid);
  if (action === 'accept') {
    if (W.jp.loading) { toast('紙面の表示を待っています。'); return; }
    if (item.kind === 'index' ? !(final.term.head || '').trim() : ['replace', 'insert', 'equation'].includes(item.kind) && !final.target.trim()) { toast(item.kind === 'index' ? '見出し語が空です。' : '確定文が空です。E で入力してください。', 'warn'); return; }
    if (item.kind === 'replace' && final.target === item.quote) { toast('確定文が現行と同じです。訂正が不要なら却下してください。', 'warn'); return; }
  }
  const already = RESULT[action] === item.decision.status, back = action === 'reset';
  if (already && !draft && !(route && route !== item.decision.route) && !item.decision.needs_recheck && !(action === 'accept' && seen && item.position === 'proposed')) { toast(`${item.id} はすでに${STATUS[item.decision.status].label}です。`); return; }
  const sendWith = (revision) => {
    const body = { action, revision, ...(action === 'accept' || draft ? { final } : {}), ...(action === 'accept' && seen ? { seen } : {}), ...(route ? { route } : {}) };
    return run({ key: `item:${item.uid}`, label: `${item.id} の${STATUS[RESULT[action]].label}`, send: () => api.decide(item.uid, body), done: itemDone(item, { action, stay: already || back }), conflict: (e) => itemConflict(e, item, body, sendWith) });
  };
  await sendWith(item.decision.revision);
}

/** Change where an adopted item goes; it stays adopted. */
export function setRoute(route) {
  const item = currentItem();
  if (!item || saver.busy) { renderPanel(); return; }
  const sendWith = (revision) => run({ key: `item:${item.uid}`, label: `${item.id} の出し方`, send: () => api.decide(item.uid, { action: 'route', revision, route }), done: itemDone(item, { stay: true, message: '保存しました' }), conflict: (e) => itemConflict(e, item, { action: 'route', final: null, route }, sendWith) });
  sendWith(item.decision.revision);
}

// ---- position ----------------------------------------------------------------------------------------------
const putAnchor = (item, body, message) => run({
  key: `item:${item.uid}`, label: `${item.id} の位置`, send: () => api.setAnchor(item.uid, { revision: item.decision.revision, ...body }), done: itemDone(item, { stay: true, message }),
  conflict: async (e) => { if (e.detail.current) { putItem(e.detail.current); emit('items'); emit('open', item.uid); } toast('この項目は別の画面で変更されています。紙面を見て、もう一度指定してください。', 'warn'); },
});
export async function verifyPosition() {
  const item = currentItem();
  if (!item || saver.busy) return;
  if (!item.anchors.marked) { toast('校閲入りの上の位置がまだありません。箇所を選んで P を押してください。', 'warn'); return; }
  if (item.position === 'verified') { toast('位置は確認済みです。'); return; }
  if (!seenNow(item)) { toast('校閲入りの紙面に印を表示してから確認してください。', 'warn'); return; }
  if (item.decision.status === 'accepted' && item.position === 'proposed') { await decide('accept'); return; }
  await putAnchor(item, { confirm: true }, '確認済みの位置にしました');
}
export async function placeHere() {
  const item = currentItem(), sel = W.jp.selection;
  if (!item || saver.busy) return;
  if (!sel) { toast('先に、紙面で箇所を選んでください（文字をなぞるか、Shift+ドラッグで囲む）。', 'warn'); return; }
  if (sel.type === 'text' && item.quote && !sel.quote.includes('〓') && sel.quote !== item.quote) {
    const ok = await dialog({ title: `${item.id} の位置`, body: [h('p', { text: '選んだ文字が、項目の現行の文字と違います。' }), h('div', { class: 'two' }, version('現行', '', item.quote, ''), version('選んだ文字', '', sel.quote, ''))], actions: [{ label: 'やめる', value: false }, { label: 'この位置にする', value: true, primary: true }] });
    if (!ok) return;
  }
  if (await putAnchor(item, place(sel), '選んだ箇所に置きました')) W.jp.select(null);
}
const place = (sel) => ({ doc: sel.sha, sheet: sel.sheet, side: sel.side, ...(sel.type === 'text' ? { range: { from: sel.from, to: sel.to } } : { rect: sel.rect }) });

// ---- new item ------------------------------------------------------------------------------------------------
export async function create(d, accept) {
  if (saver.busy) return;
  const body = { request: crypto.randomUUID(), ch: S.ch, kind: d.kind, ...place(d.selection), ...(d.quote ? { quote: d.quote } : {}), ...(d.edge ? { edge: d.edge } : {}), target: d.target, reason: d.reason, priority: d.priority, ...(d.term ? { term: d.term } : {}), ...(d.tex ? { tex: d.tex } : {}), accept };
  await run({
    key: 'new', label: '新しい項目', send: () => api.createItem(body),
    done: (r) => {
      putItem(r.item); closeForm(); W.jp.select(null); emit('items');
      emit('goto', { mode: r.item.kind === 'index' ? 'index' : 'proof', uid: r.item.uid, still: true });
      toast(`${r.item.id}（${KIND[r.item.kind].label}）を${r.item.decision.status === 'accepted' ? '採用で' : '未判定で'}登録しました。`);
    },
  });
}

/** A mark the detection has missed: the frame drawn by the user becomes one more entry of the list. */
export async function createNote(sel) {
  if (saver.busy) return;
  const request = crypto.randomUUID();
  await run({ key: 'new-note', label: '朱書きの追加', send: () => api.createNote({ request, ch: S.ch, sheet: sel.sheet, side: sel.side, rect: sel.rect }).then((note) => ({ note })), done: (r) => { putNote(r.note); W.jp.select(null); emit('items'); emit('goto', { mode: 'notes', uid: r.note.uid, still: true }); toast(`朱${r.note.uid} を加えました。`); } });
}

// ---- editor marks ----------------------------------------------------------------------------------------------
export async function setNote(change, { stay = false, message } = {}) {
  const note = currentNote();
  if (!note || saver.busy || (!stay && tooSoon())) return false;
  const sendWith = (revision) => run({
    key: `note:${note.uid}`, label: `朱${note.uid}`, send: () => api.setNote(note.uid, { ...change, revision }),
    done: (r) => {
      typed.push({ note: note.uid, draft: S.noteDrafts.get(note.uid) || null });
      S.noteDrafts.delete(note.uid); putNote(r.note); emit('items');
      toast(`朱${note.uid} を${message || `「${NOTE_STATUS[r.note.status].label}」にしました`}。`);
      if (!stay && S.noteUid === note.uid) advance(note.uid); else emit('note-panel');
    },
    conflict: async (e) => {
      const theirs = e.detail.current;
      if (!theirs) { toast(e.message, 'error'); return; }
      const col = (title, n) => version(title, NOTE_STATUS[n.status].label, n.reply || '（返信なし）', n.transcription || '');
      const choice = await dialog({ title: `朱${note.uid} は別の画面で先に変更されています`, wide: true, actions: CHOICES, body: h('div', { class: 'two' }, col('保存されている版', theirs), col('この画面の版', { ...note, ...change })) });
      putNote(theirs);
      if (choice === 'mine') { await sendWith(theirs.revision); return; }
      if (choice === 'theirs') S.noteDrafts.delete(note.uid);
      emit('items'); emit('note-panel');
    },
  });
  return sendWith(note.revision);
}

/** Reject many marks, or put them back: one step, which 取消 takes back as a whole. */
export async function setManyNotes(status, marks) {
  if (saver.busy) return false;
  const ch = S.ch, body = { request: crypto.randomUUID(), status, notes: marks.map((m) => [m.uid, m.revision]) };
  return run({
    key: 'notes', label: `朱書き${marks.length}件`, send: () => api.setNotes(ch, body),
    done: (r) => {
      r.notes.forEach(putNote); emit('items');
      toast(`${r.notes.length}件を${status === 'open' ? '「未確認」に戻しました' : '却下しました'}。取消（Ctrl+Z）で、まとめて元に戻せます。${r.left ? `${r.left}件は変更があったため、そのまま残しました。` : ''}`, r.left ? 'warn' : 'info');
    },
  });
}

// ---- undo ----------------------------------------------------------------------------------------------------------
export async function undo() {
  if (saver.busy) return;
  const request = crypto.randomUUID(); // the same for a retry, so that it never undoes a second step
  await run({
    key: 'undo', label: '取消', send: () => api.undo(request),
    done: (r) => {
      const last = typed[typed.length - 1], own = last && r.entity !== 'notes' && (r.entity === 'note' ? last.note === r.uid : last.uid === r.uid) ? typed.pop() : null;
      if (r.item) {
        putItem(r.item);
        if (own && own.draft) S.drafts.set(r.uid, own.draft);
        emit('items'); emit('goto', { mode: r.item.kind === 'index' ? 'index' : 'proof', uid: r.uid });
        toast(`${r.item.id} の操作を取り消しました。いまは「${STATUS[r.item.decision.status].label}」です。${own && own.draft ? '入力は残してあります。' : ''}`);
      } else if (r.note) {
        putNote(r.note);
        if (own && own.draft) S.noteDrafts.set(r.uid, own.draft);
        emit('items'); emit('goto', { mode: 'notes', uid: r.uid });
        toast(`朱${r.uid} の操作を取り消しました。いまは「${NOTE_STATUS[r.note.status].label}」です。`);
      } else if (r.notes) {
        const here = r.notes.filter((n) => n.chapter === S.ch);
        here.forEach(putNote); emit('items');
        if (here.length) emit('goto', { mode: 'notes', uid: here[0].uid });
        toast(`まとめて変えた${r.notes.length}件の操作を取り消しました。いまは「${NOTE_STATUS[r.notes[0].status].label}」です。`);
      }
    },
  });
}
