// Plain geometry on canonical coordinates (pt, origin top left, y down). No DOM here.

export const quadRect = (q) => [
  Math.min(q[0], q[2], q[4], q[6]), Math.min(q[1], q[3], q[5], q[7]),
  Math.max(q[0], q[2], q[4], q[6]), Math.max(q[1], q[3], q[5], q[7])];
export const rectQuad = ([a, b, c, d]) => [a, b, c, b, a, d, c, d];
export const union = (a, b) => (!a ? b : !b ? a : [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])]);
export const centre = (r) => [(r[0] + r[2]) / 2, (r[1] + r[3]) / 2];
export const intersects = (a, b) => a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];
export const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

export function anchorRect(anchor) {
  if (!anchor) return null;
  if (anchor.quads && anchor.quads.length) return anchor.quads.map(quadRect).reduce(union, null);
  return anchor.rect || null;
}

const quantile = (values, q) => {
  const v = [...values].sort((a, b) => a - b);
  return v[clamp(Math.round((v.length - 1) * q), 0, v.length - 1)];
};

/**
 * View boxes for single-leaf display. A leaf's rect is its trimmed page; the box starts a little inside it (white
 * margin) and is widened until nearly all handwritten margin notes of the chapter fit. It has the same size on all
 * leaves so that the zoom does not jump from page to page; a leaf whose notes reach further gets a larger box of its
 * own. Only the view is trimmed, never a coordinate.
 */
export function leafBoxes(sheets, notes) {
  const out = new Map(), page = {};
  for (const side of ['left', 'right', 'single']) {
    const rects = sheets.flatMap((sh) => (sh.leaves || []).filter((l) => l.side === side && l.rect && l.rect[2] - l.rect[0] > 100).map((l) => l.rect));
    if (rects.length) page[side] = [0, 1, 2, 3].map((i) => quantile(rects.map((r) => r[i]), 0.5));
  }
  const marks = (notes || []).filter((n) => n.rect && (!n.kind || n.kind === 'remark') && (n.confidence ?? 1) >= 0.6);
  const bySheet = new Map();
  for (const n of marks) if (n.rect) bySheet.set(n.sheet, [...(bySheet.get(n.sheet) || []), n]);
  const extra = { outer: [], top: [], bottom: [] };
  for (const n of marks) {
    const b = page[n.side];
    if (!b || !n.rect) continue;
    extra.outer.push(n.side === 'right' ? n.rect[2] - b[2] : b[0] - n.rect[0]);
    extra.top.push(b[1] - n.rect[1]);
    extra.bottom.push(n.rect[3] - b[3]);
  }
  const pad = (k, inset) => (extra[k].length ? clamp(quantile(extra[k], 0.93) + 5, inset, 60) : inset);
  for (const sh of sheets) {
    const mid = sh.width / 2, whole = [0, 0, sh.width, sh.height];
    for (const side of ['left', 'right', 'single']) {
      const b = page[side] || (side === 'left' ? [0, 0, mid, sh.height] : side === 'right' ? [mid, 0, sh.width, sh.height] : whole);
      const w = b[2] - b[0], outer = pad('outer', -w * 0.035), top = pad('top', -(b[3] - b[1]) * 0.035), bottom = pad('bottom', -(b[3] - b[1]) * 0.035);
      let box = side === 'left' ? [b[0] - outer, b[1] - top, mid + 4, b[3] + bottom]
        : side === 'right' ? [mid - 4, b[1] - top, b[2] + outer, b[3] + bottom] : [b[0] - outer, b[1] - top, b[2] + outer, b[3] + bottom];
      for (const n of bySheet.get(sh.sheet) || []) if (n.side === side) box = union(box, [n.rect[0] - 4, n.rect[1] - 4, n.rect[2] + 4, n.rect[3] + 4]);
      out.set(`${sh.sheet}:${side}`, [clamp(box[0], 0, sh.width), clamp(box[1], 0, sh.height), clamp(box[2], 0, sh.width), clamp(box[3], 0, sh.height)]);
    }
    const single = (sh.leaves || []).length === 1 && sh.leaves[0].side === 'single';
    out.set(`${sh.sheet}:spread`, single ? out.get(`${sh.sheet}:single`) : union(out.get(`${sh.sheet}:left`), out.get(`${sh.sheet}:right`)));
  }
  return out;
}

/**
 * Affine map between two versions of one sheet, fitted on the characters both texts share.
 * Returns null when the texts do not correspond character by character.
 */
export function fitTextMap(from, to) {
  if (!from || !to || from.chars.length < 40 || from.chars.length !== to.chars.length) return null;
  const n = from.chars.length, step = Math.max(1, Math.floor(n / 400));
  let sxx = 0, sxy = 0, syy = 0, sx = 0, sy = 0, m = 0;
  const bu = [0, 0, 0], bv = [0, 0, 0];
  for (let i = 0; i < n; i += step) {
    const a = from.chars[i], b = to.chars[i];
    if (a[0] !== b[0]) return null;
    const x = (a[1] + a[3]) / 2, y = (a[2] + a[4]) / 2, u = (b[1] + b[3]) / 2, v = (b[2] + b[4]) / 2;
    sxx += x * x; sxy += x * y; syy += y * y; sx += x; sy += y; m += 1;
    bu[0] += x * u; bu[1] += y * u; bu[2] += u; bv[0] += x * v; bv[1] += y * v; bv[2] += v;
  }
  const M = [[sxx, sxy, sx], [sxy, syy, sy], [sx, sy, m]];
  const det = (a) => a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1]) - a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0]) + a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0]);
  const D = det(M);
  if (Math.abs(D) < 1e-6) return null;
  const solve = (b) => [0, 1, 2].map((c) => det(M.map((row, r) => row.map((v, k) => (k === c ? b[r] : v)))) / D);
  const U = solve(bu), V = solve(bv);
  return (x, y) => [U[0] * x + U[1] * y + U[2], V[0] * x + V[1] * y + V[2]];
}
