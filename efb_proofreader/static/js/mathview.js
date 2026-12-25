// Formula preview. The server turns TeX into MathML; only known MathML elements and attributes are rebuilt here.
import { h, replace } from './dom.js';
import { api } from './api.js';

export const NS = 'http://www.w3.org/1998/Math/MathML';
export const TAGS = new Set('math mrow mi mn mo mtext mspace ms msub msup msubsup munder mover munderover mmultiscripts mprescripts none mfrac msqrt mroot mstyle mpadded mphantom mtable mtr mtd menclose merror semantics'.split(' '));
export const ATTRS = new Set('mathvariant display displaystyle scriptlevel stretchy fence separator form lspace rspace largeop movablelimits symmetric accent accentunder linethickness columnalign rowalign columnspacing rowspacing columnspan rowspan width height depth voffset minsize maxsize notation'.split(' '));
function rebuild(node) {
  if (node.nodeType === 3) return document.createTextNode(node.data);
  if (node.nodeType !== 1 || !TAGS.has(node.localName)) return null;
  const el = document.createElementNS(NS, node.localName);
  for (const a of node.attributes) if (ATTRS.has(a.name)) el.setAttribute(a.name, a.value);
  for (const k of node.childNodes) { const c = rebuild(k); if (c) el.append(c); }
  return el;
}

/** Shows the formula in the box shortly after the last key press; a late answer for older text is dropped. */
export function mathPreview(box) {
  let turn = 0, timer = 0;
  return (tex) => {
    const mine = ++turn;
    clearTimeout(timer);
    if (!tex.trim()) { replace(box, h('span', { class: 'dim small', text: 'TeXを入れると、ここに数式が出ます。空のままでもかまいません。' })); return; }
    timer = setTimeout(async () => {
      try {
        const doc = new DOMParser().parseFromString(await api.math(tex), 'text/html'), el = doc.querySelector('math');
        if (mine === turn) replace(box, el ? rebuild(el) : h('span', { class: 'warn', text: '数式を表示できませんでした。' }));
      } catch (e) { if (mine === turn) replace(box, h('span', { class: 'warn', text: e.message })); }
    }, 250);
  };
}
