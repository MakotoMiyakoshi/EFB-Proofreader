// Which sheet of the clean proof belongs to which marked sheet, and which printed page each half is.
import { h, replace } from './dom.js';
import { api } from './api.js';
import { dialog } from './dialog.js';
import { follow, progress } from './jobs.js';
import { SIDE } from './labels.js';

const CAN_PAIR = true;

/** Resolves to true when something was changed. */
export async function sheetMapDialog(ch, title) {
  let data, changed = false, busy = false;
  const failed = (e) => replace(status, h('p', { class: 'badline', text: e.message }));
  try { data = await api.chapter(ch); } catch (e) { await dialog({ title: '面の対応', body: h('p', { text: e.message }), actions: [{ label: '閉じる', value: null, primary: true }] }); return false; }
  const status = h('div', { class: 'jobline', role: 'status' }), body = h('tbody');
  const commit = (el, fn) => { const run = () => { if (el.value !== el.defaultValue) fn(); }; el.addEventListener('change', run); el.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); el.blur(); } }); return el; };
  const field = (value, label, size) => { const el = h('input', { type: 'text', size: String(size), 'aria-label': label, autocomplete: 'off' }); el.defaultValue = value; return el; };
  async function pair(sheet, el) {
    const v = el.value.normalize('NFKC').trim(), n = v === '' ? null : Number(v);
    if (busy || (n !== null && !(Number.isInteger(n) && n >= 1 && n <= data.clean.sheets.length))) { replace(status, h('p', { class: 'badline', text: busy ? '前の照合が終わるのを待ってください。' : `清刷りの面は1〜${data.clean.sheets.length}の数か、空欄にしてください。` })); el.value = el.defaultValue; return; }
    busy = true; changed = true;
    replace(status, h('p', { text: '照合し直しています' }));
    try { await follow(await api.sheetMap({ ch, marked_sheet: sheet, clean_sheet: n }), (j) => progress(status, j)); data = await api.chapter(ch); render(); replace(status, h('p', { class: 'okline', text: `面${sheet}の対応を保存し、照合し直しました。` })); } catch (e) { failed(e); el.value = el.defaultValue; }
    busy = false;
  }
  async function leaf(s, l, change) {
    changed = true;
    try {
      await api.leaf({ doc: data.marked.sha, sheet: s.sheet, side: l.side, ...change });
      if (s.clean_sheet) await api.leaf({ doc: data.clean.sha, sheet: s.clean_sheet, side: l.side, ...change });
      Object.assign(l, change); render(); replace(status, h('p', { class: 'okline', text: `面${s.sheet}${SIDE[l.side]}を保存しました。` }));
    } catch (e) { failed(e); }
  }
  function render() {
    replace(body, data.marked.sheets.map((s) => {
      const side = (name) => { const l = (s.leaves || []).find((x) => x.side === name || (name === 'left' && x.side === 'single')); if (!l) return h('td', { class: 'dim', text: '—' });
        const page = field(l.printed || '', `面${s.sheet}${SIDE[l.side]}の印刷頁`, 5), scope = h('input', { type: 'checkbox', checked: l.in_scope !== false, onchange: () => leaf(s, l, { in_scope: scope.checked }) });
        return h('td', null, 'p. ', commit(page, () => leaf(s, l, { printed: page.value.normalize('NFKC').trim() })), h('label', { class: 'small' }, scope, '対象')); };
      const mate = field(s.clean_sheet ? String(s.clean_sheet) : '', `面${s.sheet}に対応する清刷りの面`, 4);
      return h('tr', { class: s.clean_sheet && s.registered ? null : 'warnrow' }, h('th', { scope: 'row', text: `面${s.sheet}` }), h('td', null, CAN_PAIR ? commit(mate, () => pair(s.sheet, mate)) : s.clean_sheet ? `面${s.clean_sheet}` : '—'), h('td', { text: !s.clean_sheet ? '対応なし' : s.registered ? `重なりを確認${s.residual ? `（ずれ ${Number(s.residual).toFixed(1)} pt）` : ''}` : s.reason || '重ねられませんでした' }), side('left'), side('right'));
    }));
  }
  if (!data.marked || !data.clean) { await dialog({ title: `${title}の面の対応`, body: h('p', { text: '校閲入りと清刷りのPDFがそろうと使えます。' }), actions: [{ label: '閉じる', value: null, primary: true }] }); return false; }
  render();
  await dialog({ title: `${title}の面の対応`, wide: true, actions: [{ label: '閉じる', value: null, primary: true }], body: [
    h('p', { text: `${CAN_PAIR ? '校閲入りの面と清刷りの面の組み合わせが違うときだけ、直してください。書き換えるとすぐ保存し、照合し直します。' : '校閲入りと清刷りの組み合わせは自動で決めたものです。ここでは確認だけできます。'}印刷頁の番号は、書き換えるとすぐ保存します。「対象」を外した頁は、索引の頁数に入りません。` }), status,
    h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['校閲入り', '清刷りの面', '照合', '左の頁', '右の頁'].map((x) => h('th', { scope: 'col', text: x })))), body))] });
  return changed;
}
