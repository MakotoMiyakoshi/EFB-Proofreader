// Draws items and editor marks. Each kind has a shape of its own, the same as in the exported PDF.
import { s } from './dom.js';
import { quadRect, anchorRect } from './geom.js';
import { KIND, STATUS } from './labels.js';

const line = (x1, y1, x2, y2, cls) => s('line', { x1, y1, x2, y2, class: cls || null });
const box = (r, pad, cls) => s('rect', { x: r[0] - pad, y: r[1] - pad, width: r[2] - r[0] + pad * 2, height: r[3] - r[1] + pad * 2, class: cls || null });
const strike = (r) => line(r[0], (r[1] + r[3]) / 2, r[2], (r[1] + r[3]) / 2);
const slash = (r) => line(r[0] - 0.8, r[3] + 1.4, r[2] + 0.8, r[1] - 1.4); // through one letter a level line would read as a part of it
const wedge = (x, y) => s('path', { d: `M${x - 3} ${y + 4.2}L${x} ${y - 0.6}L${x + 3} ${y + 4.2}` });
function wave(r) {
  const y = r[3] + 1;
  let d = `M${r[0]} ${y}`;
  for (let x = r[0], up = true; x < r[2] - 0.1; x += 3, up = !up) d += `Q${x + 1.5} ${y + (up ? -1.8 : 1.8)} ${Math.min(x + 3, r[2])} ${y}`;
  return s('path', { d });
}

export function drawItem(group, item, anchor, current) {
  const rects = anchor.quads && anchor.quads.length ? anchor.quads.map(quadRect) : [anchorRect(anchor)].filter(Boolean);
  if (!rects.length) return;
  const g = s('g', { class: `mk k-${item.kind} st-${item.decision.status}${current ? ' is-current' : ''}` });
  g.append(s('title', { text: `${item.id} ${KIND[item.kind]?.label || ''} ${STATUS[item.decision.status]?.label || ''}` }));
  if (current) for (const r of rects) g.append(box(r, 1.6, 'hl'));
  const last = rects[rects.length - 1], first = rects[0], manual = !(anchor.quads && anchor.quads.length) || (item.kind === 'query' && anchor.evidence?.by === 'rectangle');
  if (item.kind === 'index') rects.forEach((r) => g.append(box(r, 0.8)));
  else if (item.kind === 'equation' || (manual && item.kind !== 'insert')) rects.forEach((r) => g.append(box(r, 2.4)));
  else if (item.kind === 'query') rects.forEach((r) => g.append(wave(r)));
  else if (item.kind === 'underline') rects.forEach((r) => g.append(line(r[0], r[3] + 1, r[2], r[3] + 1)));
  else if (item.kind === 'insert') {
    const x = anchor.caret ? anchor.caret[0] : item.edge === 'before' ? first[0] : last[2], r = item.edge === 'before' ? first : last;
    g.append(line(x, r[1] - 1, x, r[3] + 0.6), wedge(x, r[3] + 0.6));
  } else {
    const single = rects.length === 1 && first[2] - first[0] <= 1.15 * (first[3] - first[1]);
    rects.forEach((r) => g.append(single ? slash(r) : strike(r)));
    if (item.kind === 'replace') g.append(wedge(last[2], last[3] + 0.4));
  }
  group.append(g);
}

export function drawNote(group, note, current) {
  const g = s('g', { class: `mk k-note nst-${note.status}${current ? ' is-current' : ''}` }, s('title', { text: `朱書き ${note.uid}` }));
  if (current) for (const r of note.parts || []) g.append(box(r, 1, 'part'));
  if (note.rect) g.append(box(note.rect, 4));
  group.append(g);
}

/** Small sample of a kind's shape for lists and legends. */
export function sample(kind) {
  const r = [3, 3, 21, 13], body = s('g', { class: `mk k-${kind} st-accepted` });
  if (kind === 'index') body.append(box(r, 0));
  else if (kind === 'equation') body.append(box(r, 1.4));
  else if (kind === 'query') body.append(wave([3, 3, 21, 8]));
  else if (kind === 'underline') body.append(line(3, 13, 21, 13));
  else if (kind === 'insert') body.append(line(12, 2, 12, 10), wedge(12, 10));
  else { body.append(line(3, 8, 21, 8)); if (kind === 'replace') body.append(wedge(19, 9.4)); }
  return s('svg', { class: 'sample', viewBox: '0 0 24 16', width: 24, height: 16, 'aria-hidden': 'true' }, body);
}
