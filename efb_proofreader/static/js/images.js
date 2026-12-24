// Decoded sheet images. Loads can be cancelled, so quick page flipping does not pile up work on the server.
import { api } from './api.js';

const STEPS = [0.5, 0.75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 8];
const SCAN_LIMIT = 3; // scans hold about 2.8 px per pt; more would only enlarge the same pixels
const KEEP = 18;

/** Smallest rendering step that is not visibly softer than the screen. */
export function scaleStep(needed, isScan) {
  const limit = isScan ? SCAN_LIMIT : STEPS[STEPS.length - 1];
  for (const step of STEPS) if (step >= needed * 0.97 || step >= limit) return step;
  return limit;
}

class ImageCache {
  constructor() { this.entries = new Map(); }

  key(sha, sheet, scale) { return `${sha}/${sheet}/${scale}`; }

  /** Best already decoded image of a sheet at any scale, or null. */
  best(sha, sheet, wanted) {
    let found = null;
    for (const e of this.entries.values()) {
      if (!e.ready || e.sha !== sha || e.sheet !== sheet) continue;
      if (!found || Math.abs(e.scale - wanted) < Math.abs(found.scale - wanted)) found = e;
    }
    if (found) found.used = performance.now();
    return found;
  }

  load(sha, sheet, scale, owner) {
    const key = this.key(sha, sheet, scale);
    let e = this.entries.get(key);
    if (!e) {
      const abort = new AbortController();
      e = { key, sha, sheet, scale, abort, owners: new Set(), ready: false, used: performance.now(), url: null, img: null };
      this.entries.set(key, e);
      e.promise = (async () => {
        const response = await fetch(api.imageUrl(sha, sheet, scale), { credentials: 'same-origin', signal: abort.signal });
        if (!response.ok) throw new Error(`image ${response.status}`);
        e.url = URL.createObjectURL(await response.blob());
        const img = new Image();
        img.alt = '';
        img.draggable = false;
        img.src = e.url;
        await img.decode();
        e.img = img;
        e.ready = true;
        this.trim();
        return e;
      })();
      e.promise.catch(() => { if (this.entries.get(key) === e) this.entries.delete(key); if (e.url) URL.revokeObjectURL(e.url); });
    }
    if (owner) e.owners.add(owner);
    e.used = performance.now();
    return e.promise;
  }

  /** Cancel loads of one owner that are no longer wanted. */
  release(owner, wantedKeys) {
    for (const e of this.entries.values()) {
      if (e.ready || !e.owners.has(owner) || wantedKeys.has(e.key)) continue;
      e.owners.delete(owner);
      if (!e.owners.size) { this.entries.delete(e.key); e.abort.abort(); }
    }
  }

  trim() {
    const ready = [...this.entries.values()].filter((e) => e.ready && !(e.img && e.img.isConnected)).sort((a, b) => a.used - b.used);
    while (ready.length > KEEP) {
      const e = ready.shift();
      this.entries.delete(e.key);
      URL.revokeObjectURL(e.url);
    }
  }
}

export const images = new ImageCache();

const texts = new Map();
/** Characters and lines of one sheet; kept for the session because they never change. */
export function sheetText(sha, sheet) {
  const key = `${sha}/${sheet}`;
  if (!texts.has(key)) {
    // A sheet without a clean counterpart has no characters; the reason is shown to the user instead of an error.
    const p = api.text(sha, sheet).catch((e) => { if (e.code === 'no_text') return { sheet, leaves: [], lines: [], chars: [], reason: e.message }; throw e; }).then((t) => { p.value = t; return t; });
    p.catch(() => texts.delete(key));
    texts.set(key, p);
  }
  return texts.get(key);
}
export const sheetTextNow = (sha, sheet) => { const p = texts.get(`${sha}/${sheet}`); return (p && p.value) || null; };
export const forgetTexts = () => texts.clear();
