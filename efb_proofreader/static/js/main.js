// Start-up, modes, layout, keyboard, and what is remembered between sessions.
import { h, $, replace, debounce, keyButton } from './dom.js';
import { api } from './api.js';
import { S, on, emit, itemBy, noteBy, currentItem, chapterInfo, loadChapter, neighbour, nextUnfinished, pool, isUnfinished, noteUnfinished, listedNotes } from './store.js';
import { W, initWorkbench, rebuildBoxes, showItem, showNote, showSheet, flip, toggleDoc, firstPlace, toggleTool, toggleOverlay, renderJpBar, focusRect } from './workbench.js';
import { initQueue, focusSearch } from './queue.js';
import { initPanel, focusEditor, openForm, closeForm, formOpen } from './panel.js';
import { decide, undo, verifyPosition, placeHere, create, createNote, setRoute, openNext, markShown } from './decide.js';
import { showTerms } from './terms.js';
import { saver, onSave, retry, dropFailed, setSavedAt } from './saver.js';
import { toast, dialog, showKeys } from './dialog.js';
import { clock } from './labels.js';
import { renderHome, initDrop } from './home.js';
import { initNotes, noteKey } from './notes.js';
import { renderOutput } from './output.js';

const MODES = [['home', 'ホーム'], ['proof', '校正'], ['notes', '朱書き'], ['index', '索引'], ['output', '出力確認']];
const LAYOUTS = { jp: '和文重視', compare: '左右比較', single: '単画面' };
const isBench = (m) => m === 'proof' || m === 'notes' || m === 'index';
const V = { layout: 'jp', queue: true, pane: 'jp', sizes: {} };

// ---- top bar --------------------------------------------------------------------------------------------
function renderTop() {
  const ws = S.state.workspace, info = chapterInfo();
  document.body.dataset.workspace = ws.kind;
  replace($('workspace'), h('strong', { text: ws.kind === 'production' ? '本番' : ws.kind === 'demo' ? '見本' : '試験' }), h('span', { text: info ? info.title : '' }));
  replace($('modes'), MODES.map(([m, label]) => h('button', { type: 'button', text: label, 'aria-current': S.mode === m ? 'page' : null, disabled: m !== 'home' && !S.chapter, onclick: () => setMode(m) })));
  replace($('top-tools'), isBench(S.mode) && keyButton(LAYOUTS[layoutNow()], 'L', { title: '配置を切り替える', onclick: cycleLayout }), keyButton('キー', '?', { title: 'キー操作の一覧', onclick: showKeys }));
  renderProgress();
}
function renderProgress() {
  if (!isBench(S.mode)) { replace($('progress')); return; }
  const all = S.mode === 'notes' ? listedNotes() : pool(), left = all.filter((x) => (S.mode === 'notes' ? noteUnfinished(x) : isUnfinished(x))).length, bar = h('i');
  bar.style.width = `${all.length ? ((all.length - left) / all.length) * 100 : 0}%`;
  replace($('progress'), h('span', { text: `残り ${left}／${all.length}` }), h('span', { class: 'meter', 'aria-hidden': 'true' }, bar));
}
function renderSave() {
  const el = $('save'), unsent = S.drafts.size + S.noteDrafts.size;
  const state = saver.state === 'saved' && unsent ? 'unsent' : saver.state;
  el.dataset.state = state;
  if (state === 'saving') replace(el, h('b', { text: '保存中' }));
  else if (state === 'failed') replace(el, h('b', { text: '保存失敗' }), h('span', { class: 'why', text: saver.message, title: saver.message }), h('button', { type: 'button', text: '再試行', onclick: () => retry() }), h('button', { type: 'button', text: '取り下げ', title: '保存をやめます。入力した文は欄に残ります。', onclick: dropFailed }));
  else if (state === 'refused') replace(el, h('b', { text: '保存できません' }), h('span', { class: 'why', text: saver.message, title: saver.message }), h('button', { type: 'button', text: '閉じる', onclick: dropFailed }));
  else if (state === 'conflict') replace(el, h('b', { text: '版の選択待ち' }));
  else if (state === 'unsent') replace(el, h('b', { text: '未送信' }), h('span', { text: `${unsent}件` }));
  else replace(el, h('b', { text: '保存済' }), h('span', { text: saver.at ? clock(saver.at) : '' }));
}

// ---- layout ------------------------------------------------------------------------------------------------
const narrow = matchMedia('(max-width: 899px), (orientation: portrait)');
const small = matchMedia('(max-width: 1099px)'); // e.g. a full HD screen at 200 %: one sheet beside the decision panel, the list on demand
const layoutNow = () => (small.matches ? 'single' : V.layout), queueNow = () => (small.matches && !narrow.matches ? V.queueSmall === true : V.queue);
const LIMITS = { q: [190, 460], sw: [330, 1100], ew: [280, 1700], eh: [110, 1100], ph: [170, 760] };
function defaults() {
  const w = innerWidth, hh = innerHeight;
  return { q: w < 1500 ? 224 : w < 2200 ? 290 : 330, sw: w < 1500 ? 396 : w < 2200 ? 500 : 640, eh: Math.round(hh * (hh < 800 ? 0.27 : 0.4)), ph: hh < 800 ? 250 : 330, ew: Math.round((w - 300) / 2) };
}
function applyLayout() {
  const b = document.body, size = { ...defaults(), ...V.sizes };
  Object.assign(b.dataset, { layout: layoutNow(), queue: queueNow() ? 'on' : 'off', pane: V.pane, tabs: narrow.matches ? 'on' : 'off' });
  for (const [k, [lo, hi]] of Object.entries(LIMITS)) {
    const room = k === 'eh' || k === 'ph' ? innerHeight - 330 : k === 'q' ? innerWidth * 0.3 : innerWidth - (queueNow() ? size.q : 0) - 360;
    b.style.setProperty(`--${k}`, `${Math.round(Math.max(lo, Math.min(hi, room, size[k])))}px`);
  }
  $('split-s').setAttribute('aria-label', V.layout === 'compare' ? '原著と和文の境' : '和文と右の列の境');
  replace($('tabs'), [['queue', '一覧'], ['jp', '和文'], ['en', '原著'], ['decision', '判定']].map(([p, label]) => h('button', { type: 'button', text: label, 'aria-pressed': String(V.pane === p), onclick: () => setPane(p) })));
}
function setPane(p) { V.pane = p; applyLayout(); remember(); }
function toggleQueue() { if (small.matches) V.queueSmall = !queueNow(); else V.queue = !V.queue; applyLayout(); remember(); }
function cycleLayout() {
  if (small.matches) { toast('この幅では単画面で表示します。X で和文と原著を切り替えます。'); return; }
  const names = Object.keys(LAYOUTS);
  V.layout = names[(names.indexOf(V.layout) + 1) % names.length];
  if (V.layout === 'single' && V.pane !== 'en') V.pane = 'jp';
  applyLayout(); renderTop(); remember();
  toast(`配置：${LAYOUTS[V.layout]}${V.layout === 'single' ? '（X で和文と原著を切り替えます）' : ''}`);
}
function initSplitters() {
  const defs = { 'split-q': () => ['q', 'x', 1], 'split-s': () => (V.layout === 'compare' ? ['ew', 'x', 1] : ['sw', 'x', -1]), 'split-h': () => (V.layout === 'compare' ? ['ph', 'y', -1] : ['eh', 'y', 1]) };
  for (const [id, def] of Object.entries(defs)) {
    const el = $(id), now = (k) => parseFloat(getComputedStyle(document.body).getPropertyValue(`--${k}`));
    el.addEventListener('pointerdown', (e) => {
      const [k, axis, sign] = def(), from = now(k), start = axis === 'x' ? e.clientX : e.clientY;
      e.preventDefault(); el.setPointerCapture(e.pointerId); el.classList.add('is-dragging');
      const move = (m) => { V.sizes[k] = from + ((axis === 'x' ? m.clientX : m.clientY) - start) * sign; applyLayout(); };
      const up = () => { el.classList.remove('is-dragging'); for (const t of ['pointermove', 'pointerup', 'pointercancel']) el.removeEventListener(t, t === 'pointermove' ? move : up); V.sizes[k] = now(k); remember(); };
      el.addEventListener('pointermove', move); el.addEventListener('pointerup', up); el.addEventListener('pointercancel', up);
    });
    el.addEventListener('dblclick', () => { delete V.sizes[def()[0]]; applyLayout(); remember(); });
    el.addEventListener('keydown', (e) => {
      const [k, axis, sign] = def(), d = { ArrowLeft: axis === 'x' ? -16 : 0, ArrowRight: axis === 'x' ? 16 : 0, ArrowUp: axis === 'y' ? -16 : 0, ArrowDown: axis === 'y' ? 16 : 0 }[e.key];
      if (!d) return;
      e.preventDefault(); e.stopPropagation(); V.sizes[k] = now(k) + d * sign; applyLayout(); V.sizes[k] = now(k); remember();
    });
  }
}

// ---- modes and current item -----------------------------------------------------------------------------------
export function setMode(mode, { uid, still } = {}) {
  if (mode !== 'home' && !S.chapter) mode = 'home';
  closeForm(); W.jp.select(null);
  S.mode = mode;
  document.body.dataset.mode = mode;
  $('work').hidden = !isBench(mode); $('page').hidden = isBench(mode);
  renderTop();
  if (mode === 'home') refreshState().then(() => { if (S.mode === 'home') renderHome({ open: openChapter, reload: reloadAll }); });
  else if (mode === 'output') renderOutput((m, id) => setMode(m, { uid: id }));
  else {
    emit('mode');
    const key = mode === 'notes' ? 'noteUid' : 'uid', has = (id) => pool().some((x) => x.uid === id);
    if (uid) S[key] = uid;
    else if (!has(S[key])) { const first = nextUnfinished(null) || pool()[0]; S[key] = first ? first.uid : null; }
    if (S[key]) open(S[key], { still }); else { emit('current'); showSheet(W.sheet || 1, W.side || 'left'); }
  }
  remember();
}
function open(uid, { still = false } = {}) {
  closeForm();
  if (S.mode === 'notes') S.noteUid = uid; else S.uid = uid;
  markShown();
  emit('current');
  if (still) W.jp.redraw(); else if (S.mode === 'notes') showNote(noteBy(uid)); else showItem(itemBy(uid));
  remember();
}
function step(dir) {
  const uid = S.mode === 'notes' ? S.noteUid : S.uid, n = neighbour(uid, dir);
  if (n) open(n.uid); else toast(dir > 0 ? '最後の項目です。' : '最初の項目です。');
}

const remember = debounce(() => {
  if (!S.ch) return;
  api.position({
    ch: S.ch, mode: S.mode, item: S.uid, note: S.noteUid, filters: S.filters,
    view: { ...V, doc: W.doc, sheet: W.sheet, side: W.side, fit: W.jp.fit, leafMode: W.jp.leafMode, k: W.jp.view.k, enFit: W.en.fit, enK: W.en.view.k, sync: W.sync, enShow: W.enShow, overlay: W.overlay },
  }).catch(() => {}); // only a convenience; decisions are saved elsewhere
}, 900);

async function openChapter(ch, mode) {
  if (S.ch !== ch && S.drafts.size + S.noteDrafts.size) {
    const go = await dialog({ title: '未送信の入力があります', body: h('p', { text: '章を移ると、まだ採用していない修正文は消えます。' }), actions: [{ label: 'この章に残る', value: false, primary: true }, { label: '消して移る', value: true, danger: true }] });
    if (!go) return;
  }
  if (S.ch !== ch || !S.chapter) {
    try { await loadChapter(ch); } catch (e) { await dialog({ title: '章を開けませんでした', body: h('p', { text: e.message }), actions: [{ label: '閉じる', value: null, primary: true }] }); return; }
    S.uid = null; S.noteUid = null;
    rebuildBoxes(); W.doc = 'marked'; Object.assign(W, firstPlace());
    const info = chapterInfo(); if (info) setSavedAt(info.last_saved);
  }
  setMode(mode || 'proof');
}
/** After an import or a restore: read everything again, and forget what belonged to the old record. */
async function reloadAll() {
  await refreshState();
  if (S.ch) {
    try { await loadChapter(S.ch); rebuildBoxes(); } catch (e) { S.chapter = null; S.ch = null; toast(e.message, 'error'); }
    if (!itemBy(S.uid)) S.uid = null;
    if (!noteBy(S.noteUid)) S.noteUid = null;
    const info = chapterInfo(); if (info) setSavedAt(info.last_saved);
  }
  if (S.mode === 'home') renderHome();
}
async function refreshState() { try { S.state = await api.state(); } catch (e) { toast(e.message, 'error'); } renderTop(); }

// ---- selection bar ----------------------------------------------------------------------------------------------
const MAKE = [['置換', 'replace'], ['削除', 'delete'], ['前に挿入', 'insert', 'before'], ['後に挿入', 'insert', 'after'], ['数式', 'equation'], ['照会', 'query'], ['索引', 'index'], ['朱書きに加える', 'note']];
const isImage = (sel) => sel.type === 'text' && sel.quote.includes('〓'); // letters whose identity is not known
const forRect = (kind) => kind === 'equation' || kind === 'query' || kind === 'note', canNote = (sel) => S.mode === 'notes' && sel.type === 'rect' && sel.sha === S.chapter.marked.sha;
function makeFrom(i) {
  const sel = W.jp.selection, [, kind, edge] = MAKE[i] || [];
  if (!sel || !kind) return;
  if (sel.type === 'rect' && !forRect(kind)) { toast('矩形からは「数式」か「照会」を作れます。文字の訂正は、文字をなぞって選んでください。', 'warn'); return; }
  if (kind === 'index' && isImage(sel)) { toast('この面は画像だけなので、索引語は作れません。', 'warn'); return; }
  if (kind === 'note') { if (canNote(sel)) { $('selbar').hidden = true; createNote(sel); } return; }
  $('selbar').hidden = true;
  if (narrow.matches) setPane('decision');
  openForm(sel, kind, edge);
}
/** Put the chosen text of the page on the clipboard; the choice stays. */
async function copySelection() {
  const sel = W.jp.selection;
  if (!sel) return;
  if (sel.type !== 'text' || isImage(sel)) { toast('この箇所は画像なので、文字をコピーできません。', 'warn'); return; }
  try { await navigator.clipboard.writeText(sel.copy); toast('コピーしました。'); } catch { toast('コピーできませんでした。もう一度お試しください。', 'error'); }
}
function onSelect(sel) {
  const bar = $('selbar');
  if (sel) window.getSelection()?.removeAllRanges(); // one choice at a time: Ctrl+C copies what was chosen last
  if (!sel || formOpen()) { bar.hidden = true; return; }
  const item = currentItem(), rect = sel.type === 'rect', image = isImage(sel);
  replace(bar, h('span', { class: 'sel-quote', text: rect ? '矩形' : image ? '画像の文字' : `${sel.quote.length > 24 ? `${sel.quote.slice(0, 22)}…` : sel.quote}` }),
    MAKE.map(([label, kind], i) => ((rect && !forRect(kind)) || (image && kind === 'index') || (kind === 'note' && !canNote(sel)) ? null : keyButton(label, String(i + 1), { class: `k-${kind}`, onclick: () => makeFrom(i) }))),
    !rect && !image && keyButton('コピー', 'Ctrl+C', { class: 'k-copy', onclick: copySelection }),
    item && item.position !== 'verified' && keyButton(`${item.id} の位置にする`, 'P', { class: 'place', onclick: placeHere }));
  bar.hidden = false;
  placeBar();
}
function placeBar() {
  const bar = $('selbar'), sel = W.jp.selection;
  if (bar.hidden || !sel) return;
  const pane = $('jp').getBoundingClientRect(), view = $('jp-view').getBoundingClientRect(), last = sel.quads.length ? sel.quads[sel.quads.length - 1] : null;
  const [x, y] = W.jp.toClient(last ? last[4] : sel.rect[0], last ? last[5] : sel.rect[3]), [, top] = W.jp.toClient(sel.rect[0], sel.rect[1]);
  const below = y + 10 + bar.offsetHeight < view.bottom, py = below ? y + 10 : Math.max(view.top + 4, top - bar.offsetHeight - 10);
  bar.style.left = `${Math.max(6, Math.min(pane.width - bar.offsetWidth - 6, x - pane.left))}px`;
  bar.style.top = `${py - pane.top}px`;
}

// ---- keyboard ------------------------------------------------------------------------------------------------------
const inField = (t) => t && t.closest && t.closest('textarea, select, [contenteditable], input:not([type=checkbox]):not([type=radio]):not([type=button])');
function onKey(e) {
  if (e.isComposing || e.keyCode === 229) return;
  if (!S.state || document.querySelector('dialog[open]') || inField(e.target)) return;
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key, stop = () => { e.preventDefault(); };
  if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && key === 'z') { stop(); if (!e.repeat) undo(); return; }
  if (e.altKey && !e.ctrlKey && !e.metaKey && /^Digit[1-5]$/.test(e.code)) { stop(); if (!e.repeat && !saver.busy) setMode(MODES[Number(e.code.slice(5)) - 1][0]); return; }
  if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && key === 'c' && isBench(S.mode) && W.jp.selection && !String(window.getSelection())) { stop(); if (!e.repeat) copySelection(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (key === '?') { stop(); if (!e.repeat) showKeys(); return; }
  if (!isBench(S.mode)) return;
  if (key === '+' || (key === ';' && !e.shiftKey)) { stop(); W.jp.zoom(1.15); return; }
  if (key === '-' && !e.shiftKey) { stop(); W.jp.zoom(1 / 1.15); return; }
  const sel = W.jp.selection;
  const arrow = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
  if (e.shiftKey) { if (arrow) { stop(); if (sel && arrow[0]) { const byKey = sel.byKey; W.jp.extend(arrow[0]); if (W.jp.selection) W.jp.selection.byKey = byKey; } else W.jp.pan(arrow[0] * 60, arrow[1] * 60); } return; }
  if (arrow && sel && sel.byKey && !formOpen()) { stop(); W.jp.moveKeys(...arrow); return; }
  if (key === ' ') { if (!e.target.closest('button, a, input, [role=separator]')) { stop(); W.jp.space = true; W.jp.viewport.dataset.cursor = 'pan'; } return; }
  if (e.repeat) { if (/^(Arrow|Page)/.test(e.key)) stop(); return; }
  if (key === 'Escape') { if (formOpen()) closeForm(); else if (sel) W.jp.select(null); else if (W.jp.tool === 'rect') toggleTool(); return; }
  if (formOpen()) return;
  if (sel && (/^[1-7]$/.test(key) || (key === '8' && canNote(sel)))) { stop(); makeFrom(Number(key) - 1); return; }
  const view = {
    '/': focusSearch, PageDown: () => flip(1), PageUp: () => flip(-1), c: toggleDoc,
    0: () => W.jp.setFit('leaf'), 9: () => W.jp.setFit('spread'), 8: () => W.jp.setFit('width', focusRect()), m: toggleTool, o: toggleOverlay,
    s: () => { if (!W.jp.startKeys(focusRect())) toast('この面では文字を選べません。', 'warn'); }, l: cycleLayout, q: toggleQueue, x: () => setPane(V.pane === 'en' ? 'jp' : 'en'),
  };
  if (Object.hasOwn(view, key)) { stop(); view[key](); renderJpBar(); return; }
  if (saver.busy) { stop(); return; }
  const move = { j: () => step(1), k: () => step(-1), ArrowDown: () => step(1), ArrowRight: () => step(1), ArrowUp: () => step(-1), ArrowLeft: () => step(-1), n: () => openNext(S.mode === 'notes' ? S.noteUid : S.uid) };
  if (Object.hasOwn(move, key)) { stop(); move[key](); return; }
  if (S.mode === 'notes') { if (noteKey(key)) stop(); return; }
  if (S.mode === 'index' && key === 't') { stop(); showTerms(); return; }
  const item = { a: () => decide('accept'), r: () => decide('reject'), h: () => decide('hold'), u: () => decide('reset'), e: focusEditor, v: verifyPosition, p: placeHere };
  if (Object.hasOwn(item, key)) { stop(); item[key](); }
}

// ---- start -------------------------------------------------------------------------------------------------------------
async function start() {
  onSave(renderSave);
  on('drafts', renderSave);
  on('items', () => { renderSave(); renderProgress(); });
  on('open', (uid) => { if (!saver.busy) open(uid); });
  on('goto', ({ mode, uid, still }) => { if (S.mode !== mode) setMode(mode, { uid, still }); else open(uid, { still }); });
  on('view', () => remember());
  on('filters', () => remember());
  on('moved', placeBar);
  on('painted', placeBar);
  initWorkbench({ onSelect });
  initQueue((uid) => { if (!saver.busy) open(uid); });
  initPanel({ accept: () => decide('accept'), reject: () => decide('reject'), hold: () => decide('hold'), reset: () => decide('reset'), edit: focusEditor, verify: verifyPosition, route: setRoute, prev: () => step(-1), next: () => step(1), nextOpen: () => openNext(S.uid), undo, create, cancelForm: () => { closeForm(); onSelect(W.jp.selection); } });
  initNotes({ prev: () => step(-1), next: () => step(1), nextOpen: () => openNext(S.noteUid), undo });
  initSplitters();
  initDrop();
  window.addEventListener('keydown', onKey);
  window.addEventListener('keyup', (e) => { if (e.key === ' ') { W.jp.space = false; W.jp.viewport.dataset.cursor = ''; } });
  window.addEventListener('blur', () => { W.jp.space = false; });
  $('actions').addEventListener('keydown', (e) => { if (e.repeat && (e.key === 'Enter' || e.key === ' ')) e.preventDefault(); });
  window.addEventListener('beforeunload', (e) => { if (S.drafts.size || S.noteDrafts.size || saver.busy || saver.task) { e.preventDefault(); e.returnValue = ''; } });
  window.addEventListener('resize', debounce(applyLayout, 60));
  narrow.addEventListener('change', applyLayout); small.addEventListener('change', () => { applyLayout(); renderTop(); });

  try { S.state = await api.state(); } catch (e) { replace($('page'), h('div', { class: 'fatal' }, h('h1', { text: '起動できませんでした' }), h('p', { text: e.message }), h('p', { text: '起動ファイルからアプリを開き直してください。' }))); $('page').hidden = false; return; }
  const p = S.state.position || {}, v = p.view || {};
  S.filters = { proof: {}, notes: {}, index: {}, ...(p.filters || {}) };
  V.layout = LAYOUTS[v.layout] ? v.layout : 'jp'; V.queue = v.queue !== false; V.pane = v.pane === 'en' ? 'en' : 'jp'; V.sizes = v.sizes || {};
  W.sync = v.sync !== false; W.enShow = ['scan', 'both', 'text'].includes(v.enShow) ? v.enShow : 'both'; W.overlay = v.overlay !== false; if (v.doc === 'clean') W.doc = 'clean';
  if (v.fit !== undefined) W.jp.fit = v.fit;
  W.jp.leafMode = v.leafMode !== false; if (v.k) W.jp.view.k = v.k;
  if (v.enFit !== undefined) W.en.fit = v.enFit;
  if (v.enK) W.en.view.k = v.enK;
  applyLayout();
  const ready = (c) => c.sources && c.sources.marked && c.sources.clean;
  const ch = S.state.chapters.find((c) => c.ch === p.ch && ready(c));
  if (ch) {
    try {
      await loadChapter(ch.ch); rebuildBoxes(); setSavedAt(ch.last_saved);
      S.uid = itemBy(p.item) ? p.item : null; S.noteUid = noteBy(p.note) ? p.note : null; Object.assign(W, v.sheet ? { sheet: v.sheet, side: v.side || 'left' } : firstPlace());
    } catch (e) { S.chapter = null; S.ch = null; toast(e.message, 'error'); }
  }
  setMode(S.chapter && MODES.some(([m]) => m === p.mode) ? p.mode : 'home');
  document.body.dataset.ready = '1';
}
Object.defineProperty(window, '__efb', { value: { S, W, saver } }); // read by the automated tests
start();
