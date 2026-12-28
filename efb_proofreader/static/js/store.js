// State shared by the panes, with a tiny event bus. Nothing here touches the DOM.
import { api } from './api.js';
import { anchorRect } from './geom.js';

export const S = {
  state: null, ch: null, chapter: null, items: [], notes: [], segments: [], original: [],
  mode: 'proof', uid: null, noteUid: null,
  filters: { proof: {}, notes: {}, index: {} }, view: {},
  drafts: new Map(),     // uid -> {target, term}: typed but not saved
  noteDrafts: new Map(), // uid -> {transcription, reply}
  routes: new Map(),     // uid -> where an undecided item shall go when it is adopted
};

const bus = new Map();
export const on = (name, fn) => { (bus.get(name) || bus.set(name, []).get(name)).push(fn); };
export const emit = (name, data) => (bus.get(name) || []).forEach((fn) => fn(data));

export const chapterInfo = () => (S.state ? S.state.chapters.find((c) => c.ch === S.ch) : null);
export const itemBy = (uid) => S.items.find((i) => i.uid === uid) || null;
export const noteBy = (uid) => S.notes.find((n) => n.uid === uid) || null;
export const currentItem = () => (S.mode === 'notes' ? null : itemBy(S.uid));
export const currentNote = () => (S.mode === 'notes' ? noteBy(S.noteUid) : null);
/** Accepted, but kept out of the PDF until its place has been confirmed. */
const needsPlace = (i) => i.decision.status === 'accepted' && (i.blocked || []).includes('position');
export const isUnfinished = (i) => i.decision.status === 'pending' || i.decision.status === 'held' || !!i.decision.needs_recheck || needsPlace(i);
export const noteUnfinished = (n) => n.status === 'open' || n.status === 'held' || n.status === 'needs_reply';
export const sheetInfo = (doc, sheet) => S.chapter[doc].sheets.find((s) => s.sheet === sheet) || null;

/** Sheet of an item in one of the two proofs, even when its exact place there is unknown. */
export function itemPlace(item, doc) {
  const own = item.anchors && item.anchors[doc];
  if (own) return { sheet: own.sheet, side: own.side, anchor: own };
  const other = item.anchors && item.anchors[doc === 'marked' ? 'clean' : 'marked'];
  if (other) {
    const info = sheetInfo(doc === 'marked' ? 'clean' : 'marked', other.sheet);
    const sheet = info && (doc === 'marked' ? info.marked_sheet : info.clean_sheet);
    return { sheet: sheet || null, side: other.side, anchor: null };
  }
  if (item.sheet) { // stated by the import and counted on the clean proof
    const info = sheetInfo('clean', item.sheet);
    return { sheet: doc === 'clean' ? item.sheet : (info && info.marked_sheet) || null, side: item.side || 'left', anchor: null };
  }
  return { sheet: null, side: null, anchor: null };
}

const SIDE_RANK = { left: 0, single: 0, right: 1 };
function sortKey(item) {
  const p = itemPlace(item, 'marked'), r = p.anchor ? anchorRect(p.anchor) : item.anchors && item.anchors.clean ? anchorRect(item.anchors.clean) : null;
  return [p.sheet || 9999, SIDE_RANK[p.side] ?? 2, r ? r[1] : 9999, r ? r[0] : 0];
}
const compare = (a, b) => { for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return a[i] - b[i]; return 0; };

export function setItems(items) {
  S.items = items.map((i) => [sortKey(i), i]).sort((a, b) => compare(a[0], b[0]) || String(a[1].id).localeCompare(String(b[1].id))).map((p) => p[1]);
}
const doubtful = (n) => ((n.confidence ?? 1) < 0.2 ? 1 : 0); // specks on a sheet without clean print: after the real remarks
export function setNotes(notes) {
  S.notes = [...notes].sort((a, b) => compare([a.sheet, doubtful(a), SIDE_RANK[a.side] ?? 2, a.rect ? a.rect[1] : 0], [b.sheet, doubtful(b), SIDE_RANK[b.side] ?? 2, b.rect ? b.rect[1] : 0]));
}
export function putItem(item) {
  const at = S.items.findIndex((i) => i.uid === item.uid);
  if (at >= 0 && JSON.stringify(sortKey(S.items[at])) === JSON.stringify(sortKey(item))) S.items[at] = item;
  else setItems([...S.items.filter((i) => i.uid !== item.uid), item]);
}
export function putNote(note) { const at = S.notes.findIndex((n) => n.uid === note.uid); if (at >= 0) S.notes[at] = note; else setNotes([...S.notes, note]); }

const fold = (t) => String(t || '').normalize('NFKC').toLowerCase().replace(/\s+/g, '');
export function haystack(x) {
  if (!x._hay || x._hayRev !== (x.decision ? x.decision.revision : x.revision)) {
    const t = x.decision ? [x.id, x.quote, x.target, x.english, x.reason, x.locator, x.decision.final && x.decision.final.target, x.term && [x.term.head, x.term.reading, x.term.en, ...(x.term.aliases || [])].join(' ')]
      : [`#${x.uid}`, x.near_text, x.contents, x.transcription, x.reply];
    Object.defineProperty(x, '_hay', { value: fold(t.join('\n')), configurable: true, writable: true });
    Object.defineProperty(x, '_hayRev', { value: x.decision ? x.decision.revision : x.revision, configurable: true, writable: true });
  }
  return x._hay;
}

export function matches(x, f, mode) {
  const isNote = mode === 'notes';
  if (f.open && !(isNote ? noteUnfinished(x) || f.status === 'rejected' : isUnfinished(x))) return false;
  if (f.status && (isNote ? x.status : x.decision.status) !== f.status) return false;
  if (f.kind && x.kind !== f.kind) return false;
  if (f.colour && x.colour !== f.colour) return false;
  if (f.priority && x.priority !== f.priority) return false;
  if (f.position && x.position !== f.position) return false;
  if (f.side && x.side !== f.side) return false;
  if (f.page && String(x.printed || '') !== String(f.page).trim() && String(x.sheet || '') !== String(f.page).trim().replace(/^面/, '')) return false;
  return !f.q || haystack(x).includes(fold(f.q));
}

/** Editor marks of the list, the same ones the server counts. Rejected ones are kept apart. */
export const listedNotes = (rejected = false) => S.notes.filter((n) => n.kind !== 'stamp' && n.kind !== 'crossed_out' && (n.status === 'rejected') === rejected);
export function pool(mode = S.mode) {
  if (mode === 'notes') return listedNotes((S.filters.notes || {}).status === 'rejected');
  return S.items.filter((i) => (mode === 'index') === (i.kind === 'index'));
}
export const visible = (mode = S.mode) => pool(mode).filter((x) => matches(x, S.filters[mode] || {}, mode));

/** Place of an entry in the list. One that has just left it (rejected, or put back) counts as standing between its old neighbours. */
function placeOf(uid, all, mode) {
  const at = all.findIndex((x) => x.uid === uid);
  if (at >= 0 || mode !== 'notes') return at;
  const order = S.notes.map((n) => n.uid), own = order.indexOf(uid), rank = new Map(order.map((u, i) => [u, i]));
  return own < 0 ? -1 : all.filter((x) => rank.get(x.uid) < own).length - 0.5;
}
/** Next thing to decide: first the untouched ones after this one, then from the top, and held ones only when nothing else is left. */
export function nextUnfinished(uid, mode = S.mode) {
  const all = pool(mode), shown = new Set(visible(mode).map((x) => x.uid));
  const at = placeOf(uid, all, mode), order = [...all.slice(Math.floor(at) + 1), ...all.slice(0, Math.max(Math.ceil(at), 0))].filter((x) => shown.has(x.uid));
  const status = (x) => (mode === 'notes' ? x.status : x.decision.status);
  const fresh = (x) => (mode === 'notes' ? x.status === 'open' : status(x) === 'pending' || x.decision.needs_recheck || needsPlace(x));
  return order.find(fresh) || order.find((x) => (mode === 'notes' ? noteUnfinished(x) : status(x) === 'held')) || null;
}
/** Neighbour in the visible list, also when the current one is hidden by the filter. */
export function neighbour(uid, step, mode = S.mode) {
  const all = pool(mode), shown = new Set(visible(mode).map((x) => x.uid));
  const at = placeOf(uid, all, mode);
  let i = step > 0 ? Math.floor(at) + 1 : at === -1 ? all.length - 1 : Math.ceil(at) - 1;
  for (; i >= 0 && i < all.length; i += step) if (shown.has(all[i].uid)) return all[i];
  return null;
}

export async function loadChapter(ch) {
  const [chapter, items, notes, segments, original] = await Promise.all([api.chapter(ch), api.items(ch), api.notes(ch), api.segments(ch).catch(() => []), api.original(ch).catch(() => [])]);
  S.ch = ch; S.chapter = chapter; S.segments = segments; S.original = original; S.drafts.clear(); S.noteDrafts.clear(); S.routes.clear();
  setItems(items); setNotes(notes);
}
