// Index terms: how many per page, where a word stands, and the list of all heads.
import { h, $, replace } from './dom.js';
import { S, emit, currentItem } from './store.js';
import { W, showSheet } from './workbench.js';
import { STATUS, SIDE } from './labels.js';
import { dialog } from './dialog.js';
import { indexTarget } from './tools.js';

const SELECTABLE = new Set(['body', 'header', 'figure']);
const fold = (t) => String(t || '').normalize('NFKC').toLowerCase().replace(/\s+/g, '');
export const termOf = (i) => ({ ...(i.term || {}), ...((i.decision.final || {}).term || {}) });
const headOf = (i) => (termOf(i).head || '').trim();
const pageOf = (i) => { const a = (i.anchors && (i.anchors.marked || i.anchors.clean)) || {}; return a.printed || i.printed || `#${a.sheet || i.sheet}${a.side || i.side}`; };

/** Terms and marks are different numbers: one term marked twice on a page counts once as a term. Only adopted ones count. */
export function density() {
  const pages = new Map();
  for (const sh of S.chapter.clean ? S.chapter.clean.sheets : []) for (const l of sh.leaves || []) {
    if (l.in_scope && !l.blank) pages.set(l.printed || `#${sh.sheet}${l.side}`, { label: l.printed ? `p.${l.printed}` : `面${sh.sheet}${SIDE[l.side]}`, sheet: sh.marked_sheet, side: l.side, terms: new Set(), marks: 0, open: 0 });
  }
  const all = S.items.filter((i) => i.kind === 'index');
  for (const i of all) {
    const p = pages.get(pageOf(i));
    if (!p) continue;
    if (i.decision.status === 'accepted') { p.terms.add(headOf(i)); p.marks += 1; } else if (i.decision.status !== 'rejected') p.open += 1;
  }
  const list = [...pages.values()], terms = list.reduce((n, p) => n + p.terms.size, 0), marks = list.reduce((n, p) => n + p.marks, 0);
  return { pages, list, terms, marks, rate: list.length ? terms / list.length : 0, all };
}
export const level = (n, [lo, hi] = indexTarget()) => (n < lo ? 'low' : n > hi ? 'high' : 'fit');
const LEVEL = { low: '少ない', fit: '目安どおり', high: '多い' };

function occurrences(text, side, word) {
  const want = fold(word), found = [];
  if (!text || !want) return found;
  const at = []; let run = '';
  for (const l of text.lines) if (l.side === side && SELECTABLE.has(l.role || 'body')) for (let i = l.from; i < l.to; i += 1) for (const c of fold(text.chars[i][0])) { run += c; at.push(i); }
  for (let i = run.indexOf(want); i >= 0; i = run.indexOf(want, i + want.length)) found.push([at[i], at[i + want.length - 1] + 1]);
  return found;
}

/** Rows shown under an index term: its page, its other marks, and where else the word stands on this page. */
export function termRows(item, row) {
  const d = density(), p = d.pages.get(pageOf(item)), t = indexTarget(), head = headOf(item);
  const same = d.all.filter((i) => i !== item && headOf(i) === head);
  return [
    row('この頁', p ? h('p', null, h('b', { text: `${p.terms.size}語` }), h('span', { text: `（目安${t[0]}〜${t[1]}：${LEVEL[level(p.terms.size, t)]}）　マーク ${p.marks}か所${p.open ? `　未処理 ${p.open}` : ''}` })) : h('p', { class: 'dim', text: '対象外の頁か、頁が分かっていません。' })),
    row('同じ語', same.length ? h('div', { class: 'links' }, same.map((i) => h('button', { type: 'button', class: 'link', text: `${i.printed ? `p.${i.printed}` : i.id} ${STATUS[i.decision.status].label}`, onclick: () => emit('open', i.uid) }))) : h('p', { class: 'dim', text: 'ほかにありません。' })),
    row('頁内の出現', h('div', { class: 'links', id: 'occ' }))];
}
export function fillOccurrences() {
  const box = $('occ'), item = currentItem();
  if (!box || !item || item.kind !== 'index') return;
  const text = W.jp.painted && !W.jp.loading ? W.jp.text : null, side = W.side, head = headOf(item);
  if (!text) { replace(box, h('span', { class: 'dim', text: '紙面の文字を待っています。' })); return; }
  const found = occurrences(text, side, head);
  replace(box, found.length ? [h('span', { text: `${found.length}か所　` }), found.map(([a, b], n) => h('button', { type: 'button', class: 'link', text: String(n + 1), 'aria-label': `${n + 1}番目を選ぶ`, onclick: () => { W.jp.selectRange(side, a, b); W.jp.opts.onSelect?.(W.jp.selection, true); } }))]
    : h('span', { class: 'dim', text: 'いま見ている頁に、この表記はありません。' }));
}

/** A known head brings its reading, English and parent along, so that the second mark needs no typing. */
export function knownTerm(word) {
  const i = S.items.find((x) => x.kind === 'index' && x.decision.status !== 'rejected' && fold(headOf(x)) === fold(word));
  if (!i) return null;
  const t = termOf(i);
  return { head: t.head, reading: t.reading || '', en: t.en || '', aliases: t.aliases || [], parent: t.parent || '' };
}

export async function showTerms() {
  const d = density(), t = indexTarget(), heads = new Map();
  for (const i of d.all) { const k = headOf(i) || '（見出しなし）'; (heads.get(k) || heads.set(k, []).get(k)).push(i); }
  let go = null, box;
  const leave = (fn) => () => { go = fn; box.close(); };
  const cells = d.list.map((p) => h('button', { type: 'button', class: `cell is-${level(p.terms.size, t)}`, title: `${LEVEL[level(p.terms.size, t)]}。クリックでこの頁へ`, disabled: !p.sheet, onclick: leave(() => { const i = d.all.find((x) => d.pages.get(pageOf(x)) === p); if (i) emit('open', i.uid); else showSheet(p.sheet, p.side); }) },
    h('span', { text: p.label }), h('b', { text: `${p.terms.size}語` }), h('span', { text: `印${p.marks}${p.open ? `・未${p.open}` : ''}` })));
  const byReading = [...heads].sort((a, b) => (termOf(a[1][0]).reading || a[0]).localeCompare(termOf(b[1][0]).reading || b[0], 'ja'));
  const rows = byReading.map(([k, v]) => { const x = termOf(v[0]); return h('tr', null, h('th', { scope: 'row', text: k }), h('td', { text: x.reading || '—' }), h('td', { lang: 'en', text: x.en || '—' }), h('td', { text: x.parent || '' }),
    h('td', { class: 'links' }, v.map((i) => h('button', { type: 'button', class: 'link', text: `${i.printed ? `p.${i.printed}` : i.id}${i.decision.status === 'accepted' ? '' : `（${STATUS[i.decision.status].label}）`}`, onclick: leave(() => emit('open', i.uid)) })))); });
  box = dialog({ title: '索引語の一覧と、頁ごとの数', wide: true, actions: [{ label: '閉じる', value: null, primary: true }], body: [
    h('p', null, h('b', { text: `${d.rate.toFixed(2)}語／頁` }), `　目安 ${t[0]}〜${t[1]}　採用した見出し語（頁ごとに数えて）${d.terms}　対象 ${d.list.length}頁　マーク ${d.marks}か所`),
    h('div', { class: 'cells scroll' }, cells), h('p', { class: 'dim small', text: '破線は目安より少ない頁、太枠は多い頁です。「語」は同じ頁の同じ見出しを1と数え、「印」は紙面のマークの数です。' }),
    rows.length ? h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['見出し語', '読み', '英語', '親見出し', '頁'].map((x) => h('th', { scope: 'col', text: x })))), h('tbody', null, rows))) : h('p', { class: 'dim', text: '索引語はまだありません。紙面の語をなぞって 7 を押すと登録できます。' })] });
  await box;
  go?.();
}
