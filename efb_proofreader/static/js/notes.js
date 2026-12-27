// Editor marks: reading them, transcribing, and drafting the reply. The mark itself is never changed.
import { h, $, replace, keyButton } from './dom.js';
import { S, on, emit, currentNote } from './store.js';
import { NOTE_STATUS, SIDE } from './labels.js';
import { setNote } from './decide.js';
import { images } from './images.js';
import { toast } from './dialog.js';
import { siftNotes } from './sift.js';

let act = {};
const typed = (n) => S.noteDrafts.get(n.uid) || { transcription: n.transcription || '', reply: n.reply || '' };
function setTyped(n, change) {
  const v = { ...typed(n), ...change }, had = S.noteDrafts.has(n.uid);
  if (v.transcription === (n.transcription || '') && v.reply === (n.reply || '')) S.noteDrafts.delete(n.uid); else S.noteDrafts.set(n.uid, v);
  if (had !== S.noteDrafts.has(n.uid)) emit('drafts');
}
const draftOf = (n) => (S.noteDrafts.has(n.uid) ? typed(n) : {});

/** Enlarged cut-out of the mark, taken from the sheet image at the scan's own resolution. */
async function crop(box, note) {
  const sha = S.chapter.marked.sha, info = S.chapter.marked.sheets.find((s) => s.sheet === note.sheet), scale = 3;
  if (!info || !note.rect) return;
  const entry = await images.load(sha, note.sheet, scale, 'crop').catch(() => null);
  if (!entry || currentNote() !== note || !box.isConnected) return;
  const r = [Math.max(0, note.rect[0] - 14), Math.max(0, note.rect[1] - 10), Math.min(info.width, note.rect[2] + 14), Math.min(info.height, note.rect[3] + 10)];
  const w = box.clientWidth, k = Math.min(w / (r[2] - r[0]), 200 / (r[3] - r[1]), 5), dpr = devicePixelRatio || 1, real = entry.img.naturalWidth / info.width;
  const c = h('canvas', { role: 'img', 'aria-label': '朱書きの拡大' });
  c.width = Math.round((r[2] - r[0]) * k * dpr); c.height = Math.round((r[3] - r[1]) * k * dpr);
  c.style.width = `${(r[2] - r[0]) * k}px`; c.style.height = `${(r[3] - r[1]) * k}px`;
  const g = c.getContext('2d'); g.imageSmoothingQuality = 'high';
  g.drawImage(entry.img, r[0] * real, r[1] * real, (r[2] - r[0]) * real, (r[3] - r[1]) * real, 0, 0, c.width, c.height);
  replace(box, c);
}

function area(id, value, onInput, label, placeholder) {
  const el = h('textarea', { id, rows: '2', spellcheck: 'false', autocomplete: 'off', value, 'aria-label': label, placeholder });
  el.addEventListener('input', () => { onInput(el.value); renderNoteActions(); });
  el.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); el.blur(); }
    if (e.key === 'Enter' && e.ctrlKey && !e.repeat) { e.preventDefault(); e.stopPropagation(); el.blur(); if (id === 'reply') reply(); else keep(); }
  });
  return el;
}
const row = (label, ...body) => h('div', { class: 'f' }, h('div', { class: 'f-label', text: label }), h('div', { class: 'f-body' }, body));

export function renderNotePanel() {
  if (S.mode !== 'notes') return;
  const n = currentNote();
  if (!n) { replace($('panel'), h('div', { class: 'empty' }, h('p', { text: '朱書きを選ぶと、ここに拡大と返信欄が出ます。' }))); renderNoteActions(); return; }
  const cut = h('div', { class: 'crop' }), t = typed(n);
  replace($('panel'),
    h('header', { class: 'p-head' }, h('h2', { text: `朱${n.uid}` }), h('span', { class: `chip c-${n.status}`, text: NOTE_STATUS[n.status].label }), h('span', { class: 'dim', text: (n.confidence ?? 1) < 0.5 ? '検出が不確かです' : n.origin === 'annotation' ? 'PDF注釈（読み取り専用）' : '手書き（読み取り専用）' })),
    h('p', { class: 'where', text: [`印刷頁 ${n.printed || '不明'}`, `PDF面 ${n.sheet}`, SIDE[n.side], n.author].filter(Boolean).join('　') }),
    cut,
    h('div', { class: 'p-grid' },
      h('div', { class: 'p-col' }, n.contents && row('注釈の文', h('p', { class: 'jp', text: n.contents })), row('近くの本文', h('p', { class: n.near_text ? 'jp' : 'dim', text: n.near_text || '見つかりませんでした。' })), row('書き起こし', area('transcription', t.transcription, (v) => setTyped(n, { transcription: v }), '書き起こし', '必要なときだけ'))),
      h('div', { class: 'p-col' }, row('返信', area('reply', t.reply, (v) => setTyped(n, { reply: v }), '返信', '編集部への返信。元の書き込みは変わりません。'), h('p', { class: 'dim small', text: 'Ctrl+Enter で「回答済」として保存します。' })))));
  renderNoteActions();
  crop(cut, n);
}
function renderNoteActions() {
  if (S.mode !== 'notes') return;
  const n = currentNote(), off = !n, isNow = (status) => !!n && n.status === status;
  // A click on the state that is already set takes it back; the key only confirms it.
  const b = (label, key, fn, status) => keyButton(label, key, { class: `act ${status}`, disabled: off, 'aria-pressed': n ? String(isNow(status)) : null, title: isNow(status) ? 'もう一度押すと「未」に戻ります' : null, onclick: (e) => { if (e.detail <= 1) { if (isNow(status)) reopen(); else fn(); } } });
  $('actions').hidden = false;
  replace($('actions'),
    h('div', { class: 'acts' }, b('了解', 'A', () => mark('agreed'), 'agreed'), b('要回答', 'R', needsReply, 'needs_reply'), b('保留', 'H', () => mark('held'), 'held'), b('参考', 'F', () => mark('reference'), 'reference'), b('却下', 'D', drop, 'rejected')),
    h('div', { class: 'moves' }, keyButton('前', 'K', { onclick: () => act.prev() }), keyButton('次', 'J', { onclick: () => act.next() }), keyButton('次の未処理', 'N', { onclick: () => act.nextOpen() }), keyButton('未に戻す', 'U', { id: 'act-open', disabled: off || n.status === 'open', onclick: (e) => { if (e.detail <= 1) reopen(); } }), keyButton('取消', 'Ctrl+Z', { onclick: () => act.undo() }), S.noteDrafts.size > 0 && n && S.noteDrafts.has(n.uid) && h('button', { type: 'button', text: '入力を保存', onclick: keep })));
}
const mark = (status) => { const n = currentNote(); return n && setNote({ ...draftOf(n), status }); };
function drop() {
  const n = currentNote();
  if (!n) return;
  if (n.status === 'rejected') { toast(`朱${n.uid} はすでに却下です。`); return; }
  setNote({ ...draftOf(n), status: 'rejected' }, { message: '却下し、一覧から外しました' });
}
function reopen() {
  const n = currentNote();
  if (!n) return;
  if (n.status === 'open') { toast(`朱${n.uid} はまだ「未」です。`); return; }
  setNote({ ...draftOf(n), status: 'open' }, { stay: true, message: '「未」に戻しました' });
}
const keep = () => { const n = currentNote(); return n && S.noteDrafts.has(n.uid) && setNote(draftOf(n), { stay: true, message: '保存しました' }); };
async function needsReply() {
  const n = currentNote();
  if (!n) return;
  if (n.status !== 'needs_reply') { if (!await setNote({ ...draftOf(n), status: 'needs_reply' }, { stay: true })) return; }
  $('reply')?.focus();
}
function reply() {
  const n = currentNote(), t = n && typed(n);
  if (!n) return;
  if (!t.reply.trim()) { $('reply')?.focus(); return; }
  setNote({ ...t, status: 'replied' });
}
export function noteKey(key) {
  const f = { a: () => mark('agreed'), r: needsReply, h: () => mark('held'), f: () => mark('reference'), d: drop, u: reopen, g: () => siftNotes(), e: () => $('transcription')?.focus() }[key];
  if (f) f();
  return !!f;
}
export function initNotes(actions) { act = actions; on('current', renderNotePanel); on('mode', renderNotePanel); on('note-panel', renderNotePanel); }
