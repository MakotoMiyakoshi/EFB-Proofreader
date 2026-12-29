// Shows one sheet image with an SVG overlay in canonical pt coordinates.
// Browser-side coordinate conversion (CSS px <-> canonical pt) happens only in this file.
import { h, s } from './dom.js';
import { images, scaleStep, sheetText, sheetTextNow } from './images.js';
import { clamp, quadRect, union, centre, intersects, rectQuad } from './geom.js';

const MIN_K = 0.35, MAX_K = 9, CONTEXT = 12;
const SELECTABLE = new Set(['body', 'header', 'figure']); // not folios, the slug line or the crop-mark area
const isWord = (c) => (/[\u30a0-\u30ff]/.test(c) ? 'kata' : /[\u4e00-\u9fff々]/.test(c) ? 'kanji' : /[\u3040-\u309f]/.test(c) ? 'hira' : /[A-Za-z0-9.\-]/.test(c) ? 'latin' : c);

/** Lines as one text for the clipboard: Japanese runs on, Latin words keep a space, a word divided at the end of a line is closed up. */
const joinLines = (a, b) => (a.endsWith('\u00ad') ? a.slice(0, -1) + b : /[!-,.-~]$/.test(a) && /^[!-~]/.test(b) ? `${a} ${b}` : a + b);

export class Viewer {
  /**
   * opts: name, selectable, draw(svgGroup, painted), onPick(pt, event), onSelect(selection|null),
   *       onPainted(painted), onView(), onFlip(direction)
   */
  constructor(root, opts) {
    this.root = root;
    this.opts = opts;
    this.painted = null;      // what is on screen now
    this.wanted = null;       // what the user asked for last
    this.token = 0;           // raised whenever another sheet is asked for; stale answers carry an old one
    this.view = { k: 1, cx: 0, cy: 0 };
    this.fit = 'leaf';        // leaf | spread | width | null (the user's own zoom)
    this.leafMode = true;
    this.tool = 'text';
    this.selection = null;
    this.space = false;
    this.imageLayer = h('div', { class: 'vw-image' });
    this.gMarks = s('g', { class: 'vw-marks' });
    this.gSel = s('g', { class: 'vw-sel' });
    this.veil = s('rect', { class: 'vw-veil', width: 0, height: 0 });
    this.svg = s('svg', { class: 'vw-svg', 'aria-hidden': 'true' }, this.veil, this.gMarks, this.gSel);
    this.stage = h('div', { class: 'vw-stage' }, this.imageLayer, this.svg);
    this.status = h('div', { class: 'vw-status', role: 'status' });
    this.viewport = h('div', { class: 'vw-viewport', tabindex: '-1' }, this.stage);
    root.append(this.viewport, this.status);
    this._events();
    new ResizeObserver(() => this._resized()).observe(this.viewport);
  }

  /** False while the pane is hidden (another mode, a closed tab): then it has no size to fit anything into. */
  get laidOut() { return this.viewport.clientWidth > 20 && this.viewport.clientHeight > 20; }

  get size() { return [this.viewport.clientWidth || 1, this.viewport.clientHeight || 1]; }

  // ---- navigation -------------------------------------------------------------------------------
  /** target: {sha, sheet, w, h, scan, side, printed, boxes: {leaf, spread}, map} */
  go(target, { focus = null, view = null, atEnd = false, attempt = 0 } = {}) {
    const same = this.painted && this.painted.sha === target.sha && this.painted.sheet === target.sheet;
    const token = ++this.token;
    clearTimeout(this.sharpenTimer); // it belongs to the previous sheet and would cancel the new load
    this.wanted = target;
    this.sizeAtGo = this.size.join();
    this.focusRect = focus;
    const place = () => (view ? { ...view } : this._viewFor(target, focus, atEnd));
    if (this.selection && (!same || this.selection.side !== target.side)) this.select(null);
    if (same) {
      this.painted = target;
      this.view = place();
      this._settled();
      this._place(); this.redraw(); this._sharpen();
      this.opts.onPainted?.(target);
      return Promise.resolve(true);
    }
    const next = place();
    const step = scaleStep(next.k * devicePixelRatio, target.scan);
    images.release(this, new Set([images.key(target.sha, target.sheet, step)]));
    if (this.opts.selectable) sheetText(target.sha, target.sheet).then(() => { if (token === this.token) this.opts.onText?.(target); }, () => {});
    const commit = (entry) => {
      this.painted = target;
      this.view = place();
      this._settled();
      this._setImage(entry);
      this._place(); this.redraw();
      this.opts.onPainted?.(target);
    };
    const ready = images.best(target.sha, target.sheet, step);
    if (ready) { commit(ready); this._sharpen(); return Promise.resolve(true); }
    // The old picture stays, clearly marked as old, and without any highlight that could be misread.
    this.gMarks.replaceChildren(); this.gSel.replaceChildren();
    this.root.classList.add('is-loading');
    this.status.textContent = '紙面を読み込んでいます';
    return images.load(target.sha, target.sheet, step, this).then((entry) => {
      if (token !== this.token) return false;
      commit(entry); this._sharpen();
      return true;
    }, (error) => {
      if (token !== this.token) return false;
      // Still wanted, so a cancelled load is asked for again and never shown as a failure.
      if (error && error.name === 'AbortError' && attempt < 5) return this.go(target, { focus, view, atEnd, attempt: attempt + 1 });
      this.root.classList.remove('is-loading');
      this.root.classList.add('is-failed');
      this.status.replaceChildren('紙面を表示できませんでした。', h('button', { type: 'button', class: 'btn', text: 'もう一度読み込む', onclick: () => this.go(target, { focus, view, atEnd }) }));
      this.imageLayer.replaceChildren();
      this.painted = null;
      this.opts.onFailed?.(target);
      return false;
    });
  }

  clear(message) {
    this.token += 1; this.painted = null; this.wanted = null;
    images.release(this, new Set());
    this.imageLayer.replaceChildren(); this.gMarks.replaceChildren(); this.gSel.replaceChildren();
    this.root.classList.remove('is-loading', 'is-failed');
    this.status.textContent = message || '';
  }

  get loading() { return this.root.classList.contains('is-loading'); }

  prefetch(target) {
    if (!this.laidOut) return;
    const step = scaleStep(this._viewFor(target, null).k * devicePixelRatio, target.scan);
    images.load(target.sha, target.sheet, step, 'prefetch').catch(() => {});
    if (this.opts.selectable) sheetText(target.sha, target.sheet).catch(() => {});
  }

  _settled() { this.root.classList.remove('is-loading', 'is-failed'); this.status.textContent = ''; }

  _setImage(entry) {
    this.entry = entry;
    this.root.dataset.sheet = `${entry.sheet}`;
    this.root.dataset.scale = `${entry.scale}`;
    if (this.imageLayer.firstChild !== entry.img) this.imageLayer.replaceChildren(entry.img);
  }

  /** Ask for the resolution the current zoom needs; the present image stays until the new one is decoded. */
  _sharpen() {
    const p = this.painted;
    if (!p || !this.laidOut) return;
    const step = scaleStep(this.view.k * devicePixelRatio, p.scan), token = this.token;
    if (this.entry && this.entry.sha === p.sha && this.entry.sheet === p.sheet && this.entry.scale === step) return;
    clearTimeout(this.sharpenTimer);
    this.sharpenTimer = setTimeout(() => {
      if (token !== this.token) return;
      images.release(this, new Set([images.key(p.sha, p.sheet, step)]));
      images.load(p.sha, p.sheet, step, this).then((entry) => {
        if (token !== this.token || !this.painted || this.painted.sheet !== entry.sheet || this.painted.sha !== entry.sha) return;
        this._setImage(entry); this._place();
      }, () => {});
    }, 90);
  }

  // ---- view -------------------------------------------------------------------------------------
  _viewFor(target, focus, atEnd = false) {
    const [vw, vh] = this.size;
    const box = this.fit === 'spread' || !this.leafMode ? target.boxes.spread : target.boxes.leaf;
    const bw = box[2] - box[0], bh = box[3] - box[1];
    let k = this.view.k;
    if (this.fit === 'leaf' || this.fit === 'spread') k = Math.min(vw / bw, vh / bh);
    else if (this.fit === 'width') k = vw / bw;
    k = clamp(k, MIN_K, MAX_K);
    let [cx, cy] = focus ? centre(focus) : [(box[0] + box[2]) / 2, atEnd ? box[3] - vh / k / 2 : box[1] + vh / k / 2];
    const inside = (c, lo, hi, half) => (hi - lo <= half * 2 ? (lo + hi) / 2 : clamp(c, lo + half, hi - half));
    // Stay inside the leaf when it fits, but never let the focus itself leave the window.
    cx = inside(cx, Math.min(box[0], focus ? focus[0] - 8 : box[0]), Math.max(box[2], focus ? focus[2] + 8 : box[2]), vw / k / 2);
    cy = inside(cy, Math.min(box[1], focus ? focus[1] - 8 : box[1]), Math.max(box[3], focus ? focus[3] + 8 : box[3]), vh / k / 2);
    return { k, cx, cy };
  }

  setFit(mode, focus = null) {
    this.fit = mode;
    this.leafMode = mode !== 'spread';
    if (this.painted) { this.view = this._viewFor(this.painted, focus); this._place(); this.redraw(); this._sharpen(); }
    this.opts.onView?.();
  }

  zoom(factor, clientX, clientY) {
    if (!this.painted) return;
    const [vw, vh] = this.size, r = this.viewport.getBoundingClientRect();
    const px = clientX === undefined ? vw / 2 : clientX - r.left, py = clientY === undefined ? vh / 2 : clientY - r.top;
    const { k, cx, cy } = this.view, nk = clamp(k * factor, MIN_K, MAX_K);
    const x = cx + (px - vw / 2) / k, y = cy + (py - vh / 2) / k;
    this.fit = null;
    this.view = { k: nk, cx: x - (px - vw / 2) / nk, cy: y - (py - vh / 2) / nk };
    this._place(); this._sharpen();
    this.opts.onView?.();
  }

  pan(dx, dy) {
    this.view.cx += dx / this.view.k; this.view.cy += dy / this.view.k;
    this._place();
  }

  _resized() {
    if (!this.laidOut) return;
    if (this.loading && this.wanted && this.sizeAtGo !== this.size.join()) { this.go(this.wanted, { focus: this.focusRect }); return; }
    if (!this.painted) return;
    if (this.fit) this.view = this._viewFor(this.painted, this.focusRect || null);
    this._place(); this._sharpen();
    this.opts.onView?.();
  }

  _place() {
    const p = this.painted;
    if (!p) return;
    const [vw, vh] = this.size, v = this.view, dpr = devicePixelRatio || 1;
    v.cx = clamp(v.cx, 0, p.w); v.cy = clamp(v.cy, 0, p.h);
    const snap = (x) => Math.round(x * dpr) / dpr;
    const w = snap(p.w * v.k), hh = snap(p.h * v.k);
    this.stage.style.width = `${w}px`; this.stage.style.height = `${hh}px`;
    this.stage.style.transform = `translate(${snap(vw / 2 - v.cx * v.k)}px, ${snap(vh / 2 - v.cy * v.k)}px)`;
    this.svg.setAttribute('viewBox', `0 0 ${p.w} ${p.h}`);
    this.svg.style.setProperty('--u', String(1 / v.k));
    const two = this.leafMode && (p.side === 'left' || p.side === 'right');
    this.veil.setAttribute('x', p.side === 'left' ? p.w / 2 : 0);
    this.veil.setAttribute('width', two ? p.w / 2 : 0);
    this.veil.setAttribute('height', p.h);
  }

  redraw() {
    this.gMarks.replaceChildren();
    if (this.loading) { this.gSel.replaceChildren(); return; } // the old sheet is still visible: nothing may point into it
    if (this.painted) this.opts.draw?.(this.gMarks, this.painted);
    this._drawSelection();
  }

  /** Is this place really on screen (painted, not loading, inside the window)? */
  shows(rect) {
    if (!this.painted || this.loading || !rect) return false;
    const [vw, vh] = this.size, { k, cx, cy } = this.view;
    if (vw < 40 || vh < 40) return false;
    return intersects(rect, [cx - vw / k / 2, cy - vh / k / 2, cx + vw / k / 2, cy + vh / k / 2]);
  }

  toPt(e) {
    const r = this.viewport.getBoundingClientRect(), [vw, vh] = this.size, { k, cx, cy } = this.view;
    return [cx + (e.clientX - r.left - vw / 2) / k, cy + (e.clientY - r.top - vh / 2) / k];
  }

  toClient(x, y) {
    const r = this.viewport.getBoundingClientRect(), [vw, vh] = this.size, { k, cx, cy } = this.view;
    return [r.left + vw / 2 + (x - cx) * k, r.top + vh / 2 + (y - cy) * k];
  }

  // ---- text selection -----------------------------------------------------------------------------
  get text() { const p = this.painted; return p && this.opts.selectable ? sheetTextNow(p.sha, p.sheet) : null; }

  sideAt(x) {
    const p = this.painted, t = this.text;
    if (p.side === 'single' || (t && t.leaves.length === 1 && t.leaves[0].side === 'single')) return 'single';
    return x < p.w / 2 ? 'left' : 'right';
  }

  _lineAt([x, y], strict) {
    const t = this.text;
    if (!t) return null;
    const side = strict ? this.sideAt(x) : this.dragSide;
    let best = null, bestD = Infinity;
    for (const line of t.lines) {
      if (line.side !== side || line.to <= line.from || !SELECTABLE.has(line.role || 'body')) continue;
      const [x0, y0, x1, y1] = line.rect;
      if (strict && (x < x0 - 3 || x > x1 + 3 || y < y0 - 1 || y > y1 + 1)) continue;
      const dy = y < y0 ? y0 - y : y > y1 ? y - y1 : 0, dx = x < x0 ? x0 - x : x > x1 ? x - x1 : 0;
      const d = dy * 8 + dx * (dy ? 0.02 : 0.2) + Math.abs((y0 + y1) / 2 - y) * 0.01;
      if (d < bestD) { bestD = d; best = line; }
    }
    return best;
  }

  _caretAt(pt, strict) {
    const line = this._lineAt(pt, strict);
    if (!line) return null;
    const chars = this.text.chars;
    let caret = line.from;
    for (let i = line.from; i < line.to; i += 1) if (pt[0] > (chars[i][1] + chars[i][3]) / 2) caret = i + 1;
    return caret;
  }

  _charAt([x, y]) {
    const line = this._lineAt([x, y], true);
    if (!line) return -1;
    const chars = this.text.chars;
    for (let i = line.from; i < line.to; i += 1) if (x >= chars[i][1] - 0.4 && x <= chars[i][3] + 0.4) return i;
    return -1;
  }

  /** Build a selection of characters [a, b) that lies in one leaf. */
  selectRange(side, a, b) {
    const t = this.text, p = this.painted;
    if (!t || a >= b) { this.select(null); return; }
    const own = t.lines.filter((l) => l.side === side && SELECTABLE.has(l.role || 'body'));
    const lines = own.filter((l) => l.to > a && l.from < b);
    const quads = [];
    let quote = '', copy = '';
    for (const l of lines) {
      const cs = t.chars.slice(Math.max(a, l.from), Math.min(b, l.to));
      if (!cs.length) continue;
      const part = cs.map((c) => c[0]).join('');
      quote += part;
      copy = joinLines(copy, part);
      quads.push(rectQuad(cs.map((c) => [c[1], c[2], c[3], c[4]]).reduce(union, null)));
    }
    if (!quads.length) { this.select(null); return; }
    const join = (lo, hi) => own.map((l) => t.chars.slice(Math.max(lo, l.from), Math.max(Math.max(lo, l.from), Math.min(hi, l.to))).map((c) => c[0]).join('')).join('');
    const leaf = t.leaves.find((l) => l.side === side);
    this.select({
      type: 'text', sha: p.sha, sheet: p.sheet, side, printed: leaf ? leaf.printed : null, from: a, to: b, quote, copy,
      before: join(a - CONTEXT * 3, a).slice(-CONTEXT), after: join(b, b + CONTEXT * 3).slice(0, CONTEXT),
      quads, rect: quads.map(quadRect).reduce(union, null), line_no: lines[0].no, mapped: !!t.mapped,
    });
  }

  selectRect(side, rect) {
    const t = this.text, p = this.painted;
    if (rect[2] - rect[0] < 2 || rect[3] - rect[1] < 2) { this.select(null); return; }
    const leaf = ((t && t.leaves) || p.leaves || []).find((l) => l.side === side);
    this.select({ type: 'rect', sha: p.sha, sheet: p.sheet, side, printed: leaf ? leaf.printed : null, quote: '', before: '', after: '', quads: [], rect: rect.map((v) => Math.round(v * 100) / 100), line_no: null, mapped: false });
  }

  /** Move the end of the selection by one character. */
  extend(delta) {
    const sel = this.selection;
    if (!sel || sel.type !== 'text') return;
    const own = this.text.lines.filter((l) => l.side === sel.side && SELECTABLE.has(l.role || 'body'));
    const max = Math.max(...own.map((l) => l.to));
    this.selectRange(sel.side, sel.from, clamp(sel.to + delta, sel.from + 1, max));
    this.opts.onSelect?.(this.selection, true);
  }

  /** Selecting without a mouse: start at the current item or the first visible character, then move by character or line. */
  startKeys(rect) {
    const t = this.text, p = this.painted;
    if (!t || !t.chars.length) return false;
    const side = p.side === 'single' ? 'single' : p.side || this.sideAt(this.toPt({ clientX: this.root.getBoundingClientRect().left + this.root.clientWidth / 2, clientY: 0 })[0]);
    const own = t.lines.filter((l) => l.to > l.from && SELECTABLE.has(l.role || 'body')), mine = own.filter((l) => l.side === side), lines = mine.length ? mine : own;
    let at = null;
    if (rect) for (const l of lines) for (let i = l.from; i < l.to && at === null; i += 1) { const c = t.chars[i], x = (c[1] + c[3]) / 2, y = (c[2] + c[4]) / 2; if (x >= rect[0] - 1 && x <= rect[2] + 1 && y >= rect[1] - 1 && y <= rect[3] + 1) at = [l, i]; }
    if (!at) { const l = lines.find((q) => this.shows(q.rect)) || lines[0]; if (!l) return false; at = [l, l.from]; }
    this.selectRange(at[0].side, at[1], at[1] + 1);
    if (this.selection) this.selection.byKey = true;
    return true;
  }
  moveKeys(dx, dy) {
    const sel = this.selection, t = this.text;
    if (!sel || sel.type !== 'text' || !t) return;
    const own = t.lines.filter((l) => l.side === sel.side && l.to > l.from && SELECTABLE.has(l.role || 'body'));
    let n = own.findIndex((l) => sel.from >= l.from && sel.from < l.to), at = sel.from;
    if (n < 0) return;
    if (dx) { at += dx; if (at < own[n].from) { if (!n) return; at = own[n - 1].to - 1; } else if (at >= own[n].to) { if (n === own.length - 1) return; at = own[n + 1].from; } }
    if (dy) { n += dy; if (n < 0 || n >= own.length) return; const c = t.chars[sel.from], x = (c[1] + c[3]) / 2; at = own[n].from; for (let i = own[n].from; i < own[n].to; i += 1) if (Math.abs((t.chars[i][1] + t.chars[i][3]) / 2 - x) < Math.abs((t.chars[at][1] + t.chars[at][3]) / 2 - x)) at = i; }
    this.selectRange(sel.side, at, at + 1);
    if (this.selection) this.selection.byKey = true;
  }

  select(selection) {
    const had = this.selection;
    this.selection = selection;
    this._drawSelection();
    if (!this.dragging && (had || selection)) this.opts.onSelect?.(selection, true);
  }

  _drawSelection() {
    const sel = this.selection, p = this.painted;
    this.gSel.replaceChildren();
    if (!sel || !p || sel.sha !== p.sha || sel.sheet !== p.sheet) return;
    for (const r of sel.quads.length ? sel.quads.map(quadRect) : [sel.rect]) this.gSel.append(s('rect', { class: sel.quads.length ? 'sel' : 'sel sel-rect', x: r[0], y: r[1] - 0.6, width: r[2] - r[0], height: r[3] - r[1] + 1.2 }));
  }

  // ---- pointer ------------------------------------------------------------------------------------
  _events() {
    const vp = this.viewport;
    let mode = null, start = null, caret = 0, last = null, moved = false, wheelSum = 0, wheelAt = 0;
    const cursor = (e) => {
      if (mode) return;
      const pt = this.painted ? this.toPt(e) : null;
      vp.dataset.cursor = !pt ? '' : this.space ? 'pan' : this.opts.selectable && (this.tool === 'rect' || e.shiftKey) ? 'rect' : this.opts.selectable && this._lineAt(pt, true) ? 'text' : 'pan';
    };
    vp.addEventListener('pointerdown', (e) => {
      if (!this.painted || (e.button !== 0 && e.button !== 1)) return;
      e.preventDefault();
      vp.focus({ preventScroll: true });
      vp.setPointerCapture(e.pointerId);
      start = this.toPt(e); last = [e.clientX, e.clientY]; moved = false;
      const canSelect = this.opts.selectable && e.button === 0 && !this.space;
      if (canSelect && (this.tool === 'rect' || e.shiftKey)) { mode = 'rect'; this.dragSide = this.sideAt(start[0]); }
      else if (canSelect && this._lineAt(start, true)) { mode = 'text'; this.dragSide = this.sideAt(start[0]); caret = this._caretAt(start, true); }
      else { mode = 'pan'; vp.dataset.cursor = 'panning'; }
    });
    vp.addEventListener('pointermove', (e) => {
      if (!mode) { cursor(e); return; }
      if (!moved && Math.hypot(e.clientX - last[0], e.clientY - last[1]) < 4) return;
      moved = true;
      if (mode === 'pan') { this.pan(last[0] - e.clientX, last[1] - e.clientY); last = [e.clientX, e.clientY]; return; }
      this.dragging = true;
      const pt = this.toPt(e);
      if (mode === 'text') { const c = this._caretAt(pt, false); if (c !== null) this.selectRange(this.dragSide, Math.min(caret, c), Math.max(caret, c)); }
      else {
        const mid = this.painted.w / 2, x = this.dragSide === 'left' ? Math.min(pt[0], mid) : this.dragSide === 'right' ? Math.max(pt[0], mid) : pt[0];
        this.selectRect(this.dragSide, [Math.min(start[0], x), Math.min(start[1], pt[1]), Math.max(start[0], x), Math.max(start[1], pt[1])]);
      }
    });
    const end = (e) => {
      if (!mode) return;
      const was = mode; mode = null; this.dragging = false;
      if (moved && was !== 'pan') this.opts.onSelect?.(this.selection, false);
      if (!moved && e.type === 'pointerup') { this.select(null); this.opts.onPick?.(this.toPt(e), e); }
      cursor(e);
    };
    vp.addEventListener('pointerup', end);
    vp.addEventListener('pointercancel', end);
    vp.addEventListener('dblclick', (e) => {
      if (!this.opts.selectable || !this.painted) return;
      const i = this._charAt(this.toPt(e)), t = this.text;
      if (i < 0) return;
      const line = t.lines.find((l) => i >= l.from && i < l.to), kind = isWord(t.chars[i][0]);
      let a = i, b = i + 1;
      while (a > line.from && isWord(t.chars[a - 1][0]) === kind) a -= 1;
      while (b < line.to && isWord(t.chars[b][0]) === kind) b += 1;
      this.selectRange(line.side, a, b);
    });
    vp.addEventListener('wheel', (e) => {
      e.preventDefault();
      if (!this.painted) return;
      const unit = e.deltaMode === 1 ? 32 : e.deltaMode === 2 ? this.size[1] * 0.9 : 1;
      const dy = e.deltaY * unit, dx = e.deltaX * unit;
      if (e.ctrlKey) { this.zoom(Math.exp(clamp(-dy, -120, 120) * 0.0016), e.clientX, e.clientY); return; }
      if (this.fit === 'leaf' || this.fit === 'spread') {
        // The whole leaf is visible, so the wheel turns the page (with a pause, so that one flick is one page).
        const now = performance.now();
        if (now - wheelAt > 400) wheelSum = 0;
        wheelAt = now; wheelSum += dy;
        if (Math.abs(wheelSum) >= 90 && now - (this.flippedAt || 0) > 260) { this.flippedAt = now; const dir = Math.sign(wheelSum); wheelSum = 0; this.opts.onFlip?.(dir); }
        return;
      }
      if (this.fit === 'width' && !e.shiftKey) {
        // Reading down a leaf: stop at its end, and turn the page only on a further push.
        const box = this.painted.boxes.leaf, half = this.size[1] / this.view.k / 2;
        const lo = Math.min(box[1] + half, (box[1] + box[3]) / 2), hi = Math.max(box[3] - half, (box[1] + box[3]) / 2), now = performance.now();
        const atEdge = dy > 0 ? this.view.cy >= hi - 0.5 : this.view.cy <= lo + 0.5;
        if (atEdge) {
          if (now - wheelAt > 600) wheelSum = 0;
          wheelAt = now; wheelSum += dy;
          if (Math.abs(wheelSum) >= 240 && now - (this.flippedAt || 0) > 400) { this.flippedAt = now; const dir = Math.sign(wheelSum); wheelSum = 0; this.opts.onFlip?.(dir, dir < 0); }
          return;
        }
        wheelSum = 0;
        this.view.cy = clamp(this.view.cy + dy / this.view.k, Math.min(lo, this.view.cy), Math.max(hi, this.view.cy));
        this._place(); this.opts.onView?.();
        return;
      }
      if (e.shiftKey) this.pan(dy, 0); else this.pan(dx, dy);
      this.opts.onView?.();
    }, { passive: false });
  }
}
