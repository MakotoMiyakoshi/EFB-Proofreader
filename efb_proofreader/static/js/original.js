// The checked English text beside the scan: the paragraphs of the page shown, the ones that belong to the current item marked.
import { h, $, replace } from './dom.js';
import { S } from './store.js';
import { TAGS, ATTRS, NS } from './mathview.js';

const KINDS = { foot: '訳注', update: '原著者の更新', reference: '文献の訂正', decided: '訳者の採否を反映', doubt: '要確認（未解決）', other: '注記' };
let shown = '';

function maths([tag, kids, attrs]) {
  if (!TAGS.has(tag)) return document.createTextNode('');
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'mathvariant' && v.startsWith('bold')) { el.setAttribute('class', 'mb'); if (v === 'bold') el.setAttribute('mathvariant', 'normal'); } else if (ATTRS.has(k)) el.setAttribute(k, v);
  }
  if (typeof kids === 'string') el.textContent = kids; else el.append(...kids.map(maths));
  return el;
}
function inline(node, notes) {
  const refs = node[node.length - 1], has = (kind) => refs.some((n) => notes[n] && notes[n].kind === kind);
  if (node[0] === 'f') return h('sup', { class: 'ot-ref', text: `注${node[1]}` });
  let el;
  if (node[0] === 'm') { el = document.createElementNS(NS, 'math'); el.append(maths(node[1])); } else {
    el = document.createTextNode(node[1]);
    for (const f of node[2]) el = h({ i: 'i', b: 'b', u: 'sup', v: 'sub' }[f] || 'span', null, el);
  }
  if (has('update')) return h('span', { class: 'ot-new', title: '原著者の更新が入った箇所' }, el);
  return has('decided') ? h('span', { class: 'ot-decided', title: '訳者の採否を反映した箇所。原書の画像とは違います' }, el) : el;
}
function block(b, hit) {
  const updates = b.notes.filter((n) => n.kind === 'update'), feet = b.notes.filter((n) => n.kind === 'foot'), rest = b.notes.filter((n) => n.kind !== 'update' && n.kind !== 'foot');
  return h('div', { class: `ot-block is-${b.role}${hit ? ' is-hit' : ''}` },
    h(b.role === 'heading' ? 'h4' : 'p', { class: 'en', lang: 'en' }, b.body.map((n) => inline(n, b.notes))),
    updates.map((n) => h('p', { class: 'ot-note is-update' }, h('b', { text: KINDS.update }), h('span', { text: n.text }))),
    feet.map((n) => h('p', { class: 'ot-note is-foot' }, h('b', { text: KINDS.foot }), h('span', { text: n.text }))),
    rest.length > 0 && h('details', { class: 'ot-note' }, h('summary', { text: `注記 ${rest.length}件` }), rest.map((n) => h('p', null, h('b', { text: KINDS[n.kind] }), h('span', { text: n.text })))));
}

const on = (b, sheet) => b.at === sheet || b.parts.some((p) => p.sheet === sheet);
/** How much of the paragraph lies in the place on the scan, 0..1. */
function cover(b, hit) {
  const p = b.parts.find((x) => x.sheet === hit.sheet);
  if (!p) return 0;
  const [, a0, , a1] = p.rect, [, b0, , b1] = hit.rect;
  return Math.max(0, Math.min(a1, b1) - Math.max(a0, b0)) / Math.max(1, Math.min(a1 - a0, b1 - b0));
}
export const hasOriginal = () => !!(S.original && S.original.length);

export function renderOriginal(sheet, hits) {
  const box = $('en-text');
  if (box.hidden) { shown = ''; return; }
  const here = (S.original || []).filter((b) => on(b, sheet)), now = hits.filter((x) => x.sheet === sheet && x.rect);
  const marked = new Set(here.filter((b) => now.some((x) => cover(b, x) > 0.5)));
  const key = `${S.ch}|${sheet}|${[...marked].map((b) => b.i)}`;
  if (key === shown) return;
  shown = key;
  replace(box, here.length ? here.map((b) => block(b, marked.has(b))) : h('p', { class: 'dim', text: 'この面の英文は登録されていません。' }));
  const first = box.querySelector('.is-hit');
  box.scrollTop = first ? Math.max(0, first.offsetTop - 12) : 0;
}
export function forgetOriginal() { shown = ''; }
