// The two panes (Japanese proof, English original): what they show, their tool bars, and how they follow the current item.
import { h, $, replace, debounce } from './dom.js';
import { Viewer } from './viewer.js';
import { S, on, emit, itemBy, currentItem, currentNote, itemPlace, sheetInfo, neighbour, nextUnfinished, pool } from './store.js';
import { leafBoxes, fitTextMap, anchorRect, quadRect, union, intersects } from './geom.js';
import { images, sheetText, sheetTextNow } from './images.js';
import { drawItem, drawNote } from './overlay.js';
import { SIDE, POSITION } from './labels.js';
import { hasOriginal, renderOriginal } from './original.js';
import { toast } from './dialog.js';

export const W = { doc: 'marked', sheet: 1, side: 'left', sync: true, enShow: 'both', overlay: true, jp: null, en: null, enSheet: null, enHits: [], enAt: 0, jpNote: '', enNote: '' };
let boxes = { marked: new Map(), clean: new Map() };
let enToken = 0;
const remember = debounce(() => emit('view'), 400);

// ---- targets ----------------------------------------------------------------------------------------
function jpTarget(doc, sheet, side) {
  const info = sheetInfo(doc, sheet);
  if (!info) return null;
  const leaf = (info.leaves || []).find((l) => l.side === side) || (info.leaves || [])[0], real = leaf ? leaf.side : side;
  return { sha: S.chapter[doc].sha, doc, sheet, side: real, printed: leaf ? leaf.printed : null, w: info.width, h: info.height, leaves: info.leaves || [], scan: doc === 'marked' && S.chapter.marked.kind === 'scan',
    boxes: { leaf: boxes[doc].get(`${sheet}:${real}`) || [0, 0, info.width, info.height], spread: boxes[doc].get(`${sheet}:spread`) || [0, 0, info.width, info.height] } };
}
export function rebuildBoxes() {
  boxes = { marked: leafBoxes(S.chapter.marked.sheets, S.notes.filter((n) => n.status !== 'rejected')), clean: leafBoxes(S.chapter.clean ? S.chapter.clean.sheets : [], []) };
}

export function showSheet(sheet, side, { focus = null, view = null, atEnd = false } = {}) {
  const target = jpTarget(W.doc, sheet, side);
  if (!target) return Promise.resolve(false);
  W.sheet = sheet; W.side = target.side;
  const p = W.jp.go(target, { focus, view, atEnd });
  renderJpBar();
  remember();
  return p;
}

/** Where a chapter opens when nothing is remembered: the first sheet that has a clean counterpart. */
export function firstPlace() {
  const s = S.chapter.marked.sheets.find((x) => x.clean_sheet) || S.chapter.marked.sheets[0], leaf = s && (s.leaves || []).find((l) => l.in_scope !== false && !l.blank);
  return { sheet: s ? s.sheet : 1, side: leaf ? leaf.side : 'left' };
}

/** Turn to the next or previous leaf (or spread). The English pane stays: it follows items, not pages. */
export function flip(dir, atEnd = false) {
  const info = sheetInfo(W.doc, W.sheet), count = S.chapter[W.doc].sheets.length;
  const two = info && (info.leaves || []).length === 2 && W.jp.leafMode;
  let { sheet, side } = W;
  if (two && ((dir > 0 && side === 'left') || (dir < 0 && side === 'right'))) side = dir > 0 ? 'right' : 'left';
  else { sheet += dir; side = dir > 0 || !W.jp.leafMode ? 'left' : 'right'; }
  if (sheet < 1 || sheet > count) { toast(dir > 0 ? '章の最後の面です。' : '章の最初の面です。'); return; }
  W.jpNote = '';
  showSheet(sheet, side, { atEnd });
}

/** Bring both panes to an item. Highlights of the previous one disappear even when the new place is unknown. */
export function showItem(item) {
  if (!item) { W.jpNote = ''; W.jp.redraw(); renderJpBar(); showEnglish(null); return; }
  const place = itemPlace(item, W.doc);
  if (W.jp.selection) W.jp.select(null);
  if (place.anchor) W.jpNote = '';
  else if (!place.sheet) W.jpNote = 'この項目の頁は分かっていません。紙面で箇所を探し、選んでから P を押してください。';
  else if (item.position === 'ambiguous') W.jpNote = '同じ語が複数あり、位置を決められません。正しい箇所を選んでから P を押してください。';
  else W.jpNote = `${W.doc === 'marked' ? '校閲入り' : '清刷り'}の上の位置は未確定です。箇所を選んでから P を押してください。`;
  if (place.sheet) showSheet(place.sheet, place.side, { focus: place.anchor ? anchorRect(place.anchor) : null });
  else { W.jp.redraw(); renderJpBar(); }
  showEnglish(item);
  prefetchAround();
}
export function showNote(note) {
  if (!note) { W.jpNote = ''; W.jp.redraw(); renderJpBar(); showEnglish(null); return; }
  W.jpNote = '';
  if (W.doc !== 'marked') W.doc = 'marked';
  showSheet(note.sheet, note.side, { focus: note.rect });
  showEnglish(note);
  prefetchAround();
}

function prefetchAround() {
  clearTimeout(prefetchAround.timer);
  prefetchAround.timer = setTimeout(() => {
    const want = new Map(), add = (sheet, side) => { const t = sheet && jpTarget(W.doc, sheet, side || 'left'); if (t && t.sheet !== W.sheet) want.set(t.sheet, t); };
    const uid = S.mode === 'notes' ? S.noteUid : S.uid;
    for (const x of [nextUnfinished(uid), neighbour(uid, 1), neighbour(uid, -1)]) {
      if (!x) continue;
      if (S.mode === 'notes') add(x.sheet, x.side); else { const p = itemPlace(x, W.doc); add(p.sheet, p.side); }
    }
    add(W.sheet + 1, 'left'); add(W.sheet - 1, 'right');
    [...want.values()].slice(0, 4).forEach((t) => W.jp.prefetch(t));
  }, 120);
}

/** Marked and clean proof at the same spot, using the characters both texts share. */
export async function toggleDoc() {
  const from = W.jp.painted, to = W.doc === 'marked' ? 'clean' : 'marked';
  if (!from) return;
  const info = sheetInfo(W.doc, W.sheet), sheet = info && (W.doc === 'marked' ? info.clean_sheet : info.marked_sheet);
  if (!S.chapter[to] || !sheet) { toast(`この面に対応する${to === 'clean' ? '清刷り' : '校閲入り'}はありません。`, 'warn'); return; }
  const target = jpTarget(to, sheet, W.side), token = W.jp.token;
  const [a, b] = await Promise.all([sheetText(from.sha, from.sheet), sheetText(target.sha, target.sheet)]).catch(() => [null, null]);
  if (token !== W.jp.token) return;
  const map = fitTextMap(a, b), v = W.jp.view;
  const [cx, cy] = map ? map(v.cx, v.cy) : [v.cx + (target.w - from.w) / 2, v.cy + (target.h - from.h) / 2];
  W.doc = to;
  await showSheet(sheet, W.side, { view: { k: v.k, cx, cy } });
}

// ---- English ------------------------------------------------------------------------------------------
function cleanLines(x) {
  const clean = x.anchors ? x.anchors.clean : null, marked = x.anchors ? x.anchors.marked : x;
  const a = clean || marked;
  if (!a || !a.sheet) return null;
  const info = clean ? null : sheetInfo('marked', a.sheet), sheet = clean ? a.sheet : info && info.clean_sheet;
  if (!sheet) return null;
  if (a.line_no) return { sheet, side: a.side, from: a.line_no, to: a.line_no + Math.max(1, (a.quads || []).length) - 1 };
  if (clean) return { sheet, side: a.side, rect: anchorRect(a) };
  // A mark on the scan: the lines beside it, counted in the text that was mapped onto the scan.
  const t = sheetTextNow(S.chapter.marked.sha, a.sheet), r = anchorRect(a);
  if (!t || !r) return null;
  const near = t.lines.filter((l) => l.side === a.side && l.no && l.rect[1] < r[3] + 2 && l.rect[3] > r[1] - 2).map((l) => l.no);
  return near.length ? { sheet, side: a.side, from: Math.min(...near), to: Math.max(...near) } : null;
}
export function englishOf(x) {
  const at = cleanLines(x);
  if (!at) return [];
  return S.segments.filter((g) => g.en && g.jp.sheet === at.sheet && g.jp.side === at.side && (at.rect ? intersects(g.jp.rect, at.rect) : g.jp.line0 <= at.to && g.jp.line1 >= at.from))
    .flatMap((g) => (g.en.parts && g.en.parts.length ? g.en.parts : [g.en]).map((part) => ({ sheet: part.sheet, rect: part.rect, weak: g.score !== undefined && g.score < 0.6 })));
}

async function showEnglish(x) {
  W.enHits = []; W.enAt = 0; W.enNote = '';
  if (!S.chapter.english) { W.en.clear('英語原著が登録されていません。'); renderEnBar(); return; }
  if (!x) { W.en.redraw(); renderEnBar(); return; }
  if (!W.sync) { W.enNote = '連動を止めています'; W.en.redraw(); renderEnBar(); return; }
  if (!x.anchors) await sheetText(S.chapter.marked.sha, x.sheet).catch(() => null);
  if ((S.mode === 'notes' ? S.noteUid : S.uid) !== x.uid) return;
  const hits = englishOf(x);
  if (hits.length) {
    W.enHits = hits;
    if (hits[0].weak) W.enNote = '対応の確度が低い箇所です';
    goEnglish(hits[0].sheet, hits[0].rect);
  } else if (x.english_sheet) {
    W.enNote = '面だけ分かっています（段落は未対応）';
    goEnglish(x.english_sheet, null);
  } else {
    W.enNote = '英文の対応箇所は不明です';
    W.en.redraw(); renderEnBar();
  }
}
const sizes = new Map();
/** Page size in pt: from the chapter when the page belongs to it, otherwise from the picture itself. */
async function englishSize(sha, sheet) {
  const known = (S.chapter.english.sheets || {})[sheet];
  if (known) return known;
  if (!sizes.has(sheet)) {
    const e = await images.load(sha, sheet, 1, 'size').catch(() => null);
    if (!e) return { width: 430, height: 665 };
    sizes.set(sheet, { width: e.img.naturalWidth, height: e.img.naturalHeight });
  }
  return sizes.get(sheet);
}
export async function goEnglish(sheet, rect) {
  const token = ++enToken, sha = S.chapter.english.sha, max = S.state.english ? S.state.english.sheets : sheet;
  if (sheet < 1 || sheet > max) return;
  W.enSheet = sheet; renderEnBar();
  const size = await englishSize(sha, sheet);
  if (token !== enToken) return;
  const { width: w, height: hh } = size;
  // The original has no character data here, so its text area is what the aligned passages on the page cover.
  const parts = S.segments.flatMap((g) => (g.en.parts || [g.en])).filter((p) => p.sheet === sheet).map((p) => p.rect), usual = [w * 0.08, hh * 0.06, w * 0.92, hh * 0.95];
  const body = parts.reduce(union, usual), box = [Math.max(0, body[0] - 4), Math.max(0, body[1] - 4), Math.min(w, body[2] + 4), Math.min(hh, body[3] + 4)];
  const focus = rect ? [rect[0], rect[1], rect[2], Math.min(rect[3], rect[1] + (W.en.size[1] / W.en.view.k) * 0.8)] : null;
  W.en.go({ sha, sheet, side: 'single', w, h: hh, scan: false, leaves: [], boxes: { leaf: box, spread: box } }, { focus });
  renderEnBar();
}
export function nextEnglishHit() {
  if (W.enHits.length < 2) return;
  W.enAt = (W.enAt + 1) % W.enHits.length;
  goEnglish(W.enHits[W.enAt].sheet, W.enHits[W.enAt].rect);
}

// ---- drawing --------------------------------------------------------------------------------------------
function drawJp(group, painted) {
  const doc = painted.sha === S.chapter.marked.sha ? 'marked' : 'clean';
  if (S.mode === 'notes') {
    if (doc !== 'marked') return;
    const current = currentNote();
    for (const n of pool()) if (n.sheet === painted.sheet && n !== current && W.overlay) drawNote(group, n, false);
    if (current && current.sheet === painted.sheet) drawNote(group, current, true);
    return;
  }
  const current = currentItem();
  for (const i of pool()) {
    const a = i.anchors && i.anchors[doc];
    if (a && a.sheet === painted.sheet && i !== current && W.overlay) drawItem(group, i, a, false);
  }
  const a = current && current.anchors && current.anchors[doc];
  if (a && a.sheet === painted.sheet) drawItem(group, current, a, true);
}
function pickJp([x, y]) {
  if (!W.overlay) return;
  const hit = (r) => r && x >= r[0] - 2 && x <= r[2] + 2 && y >= r[1] - 2 && y <= r[3] + 2;
  if (S.mode === 'notes') {
    const shown = new Set(pool()), found = S.notes.filter((n) => (n.status !== 'rejected' || shown.has(n)) && n.sheet === W.sheet && W.doc === 'marked' && hit(n.rect)).sort((a, b) => (a.rect[2] - a.rect[0]) * (a.rect[3] - a.rect[1]) - (b.rect[2] - b.rect[0]) * (b.rect[3] - b.rect[1]))[0];
    if (found && found.uid !== S.noteUid) emit('open', found.uid);
    return;
  }
  const found = pool().find((i) => { const a = i.anchors && i.anchors[W.doc]; return a && a.sheet === W.sheet && (a.quads && a.quads.length ? a.quads.map(quadRect).some(hit) : hit(a.rect)); });
  if (found && found.uid !== S.uid) emit('open', found.uid);
}
function drawEn(group, painted) {
  for (const hit of W.enHits) if (hit.sheet === painted.sheet) group.append(...enMark(hit));
}
const enMark = (hit) => {
  const [x0, y0, x1, y1] = hit.rect, ns = 'http://www.w3.org/2000/svg';
  const make = (tag, attrs) => { const el = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v); return el; };
  return [make('rect', { x: x0 - 3, y: y0 - 2, width: x1 - x0 + 6, height: y1 - y0 + 4, class: `en-hit${hit.weak ? ' is-weak' : ''}` }), make('line', { x1: x0 - 5, y1: y0 - 2, x2: x0 - 5, y2: y1 + 2, class: 'en-bar' })];
};

/** What the user has demonstrably seen: the exact place on the marked proof, painted and inside the window. */
export function seenNow(item) {
  const a = item.anchors && item.anchors.marked, p = W.jp.painted;
  if (!a || !p || p.sha !== S.chapter.marked.sha || p.sheet !== a.sheet || !W.jp.shows(anchorRect(a))) return null;
  return { anchor_revision: a.revision };
}

// ---- tool bars -------------------------------------------------------------------------------------------
const btn = (text, title, onclick, props = {}) => h('button', { type: 'button', text, title, onclick, ...props });
const pct = (v) => `${Math.round((v.view.k * 72 / 96) * 100)}%`;
let jpZoom, enZoom;
export function renderJpBar() {
  if (!S.chapter || !W.jp) return;
  const info = sheetInfo(W.doc, W.sheet), leaves = (info && info.leaves) || [], fit = W.jp.fit;
  const folio = W.jp.leafMode ? leaves.filter((l) => l.side === W.side).map((l) => `p.${l.printed || '—'} ${SIDE[l.side]}`).join('') : `p.${leaves.map((l) => l.printed || '—').join('–')}`;
  const page = h('input', { type: 'text', inputmode: 'numeric', value: String(W.sheet), 'aria-label': '面', size: '3', autocomplete: 'off' });
  page.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape') page.blur();
    if (e.key !== 'Enter') return;
    const v = page.value.normalize('NFKC').trim(), n = /^p/i.test(v) ? 0 : Number(v), printed = v.replace(/^p\.?/i, '');
    const byPage = S.chapter[W.doc].sheets.flatMap((s) => (s.leaves || []).map((l) => [s.sheet, l])).find(([, l]) => String(l.printed) === printed);
    page.blur(); W.jpNote = '';
    if (n >= 1 && n <= S.chapter[W.doc].sheets.length) showSheet(n, 'left'); else if (byPage) showSheet(byPage[0], byPage[1].side); else { toast('その面または頁は見つかりません。', 'warn'); renderJpBar(); }
  });
  jpZoom = h('output', { class: 'zoom', text: pct(W.jp) });
  replace($('jp-bar'),
    h('div', { class: 'seg', role: 'group', 'aria-label': '表示する版' },
      btn('校閲入り', '校閲入りを表示（C）', () => W.doc !== 'marked' && toggleDoc(), { 'aria-pressed': String(W.doc === 'marked') }),
      btn('清刷り', '清刷りを表示（C）', () => W.doc !== 'clean' && toggleDoc(), { 'aria-pressed': String(W.doc === 'clean') })),
    h('div', { class: 'pager' }, btn('‹', '前の頁（PageUp）', () => flip(-1)), h('label', null, '面 ', page, ` / ${S.chapter[W.doc].sheets.length}`), h('b', { text: folio }), btn('›', '次の頁（PageDown）', () => flip(1))),
    h('div', { class: 'seg', role: 'group', 'aria-label': '表示範囲' },
      btn('片頁', '片頁全体（0）', () => W.jp.setFit('leaf'), { 'aria-pressed': String(fit === 'leaf') }), btn('見開き', '見開き全体（9）', () => W.jp.setFit('spread'), { 'aria-pressed': String(fit === 'spread') }), btn('幅', '片頁の幅に合わせる（8）', () => W.jp.setFit('width', focusRect()), { 'aria-pressed': String(fit === 'width') })),
    h('div', { class: 'zoomer' }, btn('−', '縮小（−）', () => W.jp.zoom(1 / 1.15)), jpZoom, btn('＋', '拡大（+）', () => W.jp.zoom(1.15))),
    btn('矩形', '矩形で囲む（M）', toggleTool, { class: 'tool', 'aria-pressed': String(W.jp.tool === 'rect') }),
    btn('印', '候補の印を表示（O）', toggleOverlay, { class: 'tool', 'aria-pressed': String(W.overlay) }));
  const text = W.jp.painted && W.jp.painted.sheet === W.sheet ? W.jp.text : null, hint = text && !text.chars.length ? text.reason || 'この面では文字を選べません。矩形（M または Shift+ドラッグ）で囲んでください。' : text && text.chars[0] && text.chars[0][0] === '〓' ? '画像だけの面です。文字はなぞって選べます。現行の文は手で入力します。' : '';
  $('jp-note').textContent = [W.jpNote, hint].filter(Boolean).join('　');
  $('jp-note').hidden = !W.jpNote && !hint;
}
export const focusRect = () => {
  const item = currentItem(), note = currentNote(), a = item && item.anchors && item.anchors[W.doc];
  if (a && a.sheet === W.sheet) return anchorRect(a);
  return note && note.sheet === W.sheet && W.doc === 'marked' ? note.rect : null;
};
export function toggleTool() { W.jp.tool = W.jp.tool === 'rect' ? 'text' : 'rect'; renderJpBar(); }
export function toggleOverlay() { W.overlay = !W.overlay; W.jp.redraw(); renderJpBar(); }

/** The scan, the checked text, or both, in the English pane. Without such a text only the scan. */
function showOriginal() {
  const mode = S.chapter && S.chapter.english && hasOriginal() ? W.enShow : 'scan';
  $('en').dataset.show = mode;
  $('en-text').hidden = mode === 'scan';
  renderOriginal(W.enSheet, W.enHits);
}
function setShow(mode) { W.enShow = mode; renderEnBar(); remember(); }
function renderEnBar() {
  if (!W.en) return;
  showOriginal();
  const fit = W.en.fit, has = !!(S.chapter && S.chapter.english);
  const page = h('input', { type: 'text', inputmode: 'numeric', value: String(W.enSheet || ''), 'aria-label': '原著のPDF面', size: '3', disabled: !has, autocomplete: 'off' });
  page.addEventListener('keydown', (e) => { if (e.isComposing || e.keyCode === 229) return; if (e.key === 'Escape') page.blur(); if (e.key === 'Enter') { const n = Number(page.value.normalize('NFKC')); page.blur(); if (n) goEnglish(n, null); } });
  enZoom = h('output', { class: 'zoom', text: pct(W.en) });
  const sync = h('input', { type: 'checkbox', checked: W.sync, onchange: () => { W.sync = sync.checked; showEnglish(S.mode === 'notes' ? currentNote() : currentItem()); remember(); } });
  replace($('en-bar'),
    h('b', { class: 'pane-name', text: '原著' }),
    h('div', { class: 'pager' }, btn('‹', '原著の前の面', () => goEnglish(W.enSheet - 1, null)), h('label', null, '面 ', page), btn('›', '原著の次の面', () => goEnglish(W.enSheet + 1, null))),
    h('div', { class: 'seg', role: 'group', 'aria-label': '原著の表示範囲' }, btn('幅', '幅に合わせる', () => { W.en.setFit('width', W.enHits[W.enAt]?.rect); renderEnBar(); }, { 'aria-pressed': String(fit === 'width') }), btn('全体', '1頁全体', () => { W.en.setFit('leaf'); renderEnBar(); }, { 'aria-pressed': String(fit === 'leaf') })),
    h('div', { class: 'zoomer' }, btn('−', '縮小', () => W.en.zoom(1 / 1.15)), enZoom, btn('＋', '拡大', () => W.en.zoom(1.15))),
    hasOriginal() && h('div', { class: 'seg', role: 'group', 'aria-label': '原著の見せ方' }, [['scan', '画像', '原書の画像だけ'], ['both', '両方', '画像の下に、照合済みの英文を出します'], ['text', '英文', '照合済みの英文だけ']].map(([m, label, title]) => btn(label, title, () => setShow(m), { 'aria-pressed': String(W.enShow === m) }))),
    h('label', { class: 'sync', title: '項目を移ると原著も対応箇所へ動きます' }, sync, '連動'),
    W.enHits.length > 1 && btn(`対応 ${W.enAt + 1}／${W.enHits.length}`, '次の対応箇所', nextEnglishHit, { class: 'tool' }));
  $('en-note').textContent = W.enNote;
  $('en-note').hidden = !W.enNote;
}

export function initWorkbench({ onSelect }) {
  W.jp = new Viewer($('jp-view'), {
    name: 'jp', selectable: true, draw: drawJp, onPick: pickJp, onSelect, onFlip: flip,
    onPainted: () => { renderJpBar(); emit('painted'); }, onText: () => { W.jp.redraw(); renderJpBar(); emit('text'); },
    onView: () => { if (jpZoom) { jpZoom.textContent = pct(W.jp); renderJpBarState(); } remember(); emit('moved'); },
  });
  W.en = new Viewer($('en-view'), {
    name: 'en', selectable: false, draw: drawEn, onFlip: (d) => goEnglish(W.enSheet + d, null),
    onPainted: renderEnBar, onView: () => { if (enZoom) enZoom.textContent = pct(W.en); remember(); },
  });
  W.en.fit = 'width';
  on('items', () => W.jp.redraw());
}
let lastFit = null;
function renderJpBarState() { if (lastFit !== W.jp.fit) { lastFit = W.jp.fit; if (!$('jp-bar').contains(document.activeElement) || document.activeElement.tagName !== 'INPUT') renderJpBar(); } }
