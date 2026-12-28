// Decision panel for one correction or index term, and the form for a new one.
import { h, $, replace, keyButton } from './dom.js';
import { S, on, emit, itemBy, currentItem } from './store.js';
import { KIND, STATUS, POSITION, PRIORITY, SIDE, dateTime } from './labels.js';
import { diffChars } from './diff.js';
import { sample } from './overlay.js';
import { termRows, fillOccurrences, knownTerm } from './terms.js';
import { mathPreview } from './mathview.js';
import { showHistory } from './history.js';

let act = {};
let form = null; // {selection, kind, resolve...} while a new item is being written

const FLAG = { other_version: '別の版の清刷りに対する候補です。現在の版で確かめるまで採用できません。', outdated: '採用したあとで版が変わりました。もう一度確かめてください。' };
const row = (label, content, cls) => h('div', { class: `f ${cls || ''}` }, h('div', { class: 'f-label', text: label }), h('div', { class: 'f-body' }, content));
const chip = (text, cls) => h('span', { class: `chip ${cls || ''}`, text });

const TERM_KEYS = ['head', 'reading', 'en', 'aliases', 'parent', 'see', 'note'];
const cleanTerm = (t) => Object.fromEntries(TERM_KEYS.filter((k) => t && t[k] !== undefined && t[k] !== null).map((k) => [k, t[k]]));
/** Adopted wording as stored: an index item has only a term, the others a text (and TeX for equations). */
export function savedFinal(item) {
  const f = item.decision.final || {};
  if (item.kind === 'index') return { term: cleanTerm({ ...(item.term || {}), ...(f.term || {}) }) };
  return { target: f.target ?? item.target ?? '', ...(item.kind === 'equation' && f.tex !== undefined ? { tex: f.tex } : {}) };
}
const original = (item) => (item.kind === 'index' ? { term: cleanTerm(item.term) } : { target: item.target || '' });
export const finalOf = (item) => S.drafts.get(item.uid) || savedFinal(item);
const sameFinal = (a, b) => (a.target || '') === (b.target || '') && (a.tex || '') === (b.tex || '') && JSON.stringify(termKey(a.term)) === JSON.stringify(termKey(b.term));
const termKey = (t) => (t ? [t.head || '', t.reading || '', t.en || '', (t.aliases || []).join('、'), t.parent || ''] : null);

export function setDraft(item, final) {
  const had = S.drafts.has(item.uid);
  if (sameFinal(final, savedFinal(item))) S.drafts.delete(item.uid); else S.drafts.set(item.uid, final);
  if (had !== S.drafts.has(item.uid)) emit('drafts');
}

const isMessage = (kind) => kind === 'query' || kind === 'equation'; // their text speaks about the passage and never replaces it
function changeView(item, final) {
  if (isMessage(item.kind)) return [row('現行', h('p', { class: 'jp' }, item.before && h('span', { class: 'ctx', text: item.before }), item.quote ? h('mark', { text: item.quote }) : h('span', { class: 'ctx', text: '（矩形で囲んだ箇所）' }), item.after && h('span', { class: 'ctx', text: item.after })))];
  if (item.kind === 'underline') {
    const shown = (mark) => h('p', { class: 'jp' }, h('span', { class: 'ctx', text: item.before }), h(mark ? 'u' : 'span', { text: item.quote }), h('span', { class: 'ctx', text: item.after }));
    const next = shown(true); next.id = 'next-line';
    return [row('現行', shown(false)), row('下線を引く', next)];
  }
  const parts = item.kind === 'insert' ? [{ op: 'ins', text: final.target }] : diffChars(item.quote, item.kind === 'delete' ? '' : final.target);
  const side = (skip) => parts.filter((p) => p.op !== skip).map((p) => (p.op === 'same' ? p.text : h(p.op === 'del' ? 'del' : 'ins', { text: p.text })));
  const ctx = (t) => t && h('span', { class: 'ctx', text: t });
  const caret = item.kind === 'insert';
  const now = caret ? [ctx(item.before), item.edge === 'before' && h('span', { class: 'here', text: '∧' }), h('span', { text: item.quote }), item.edge !== 'before' && h('span', { class: 'here', text: '∧' }), ctx(item.after)] : [ctx(item.before), item.quote ? side('ins') : h('span', { class: 'ctx', text: '（矩形で囲んだ箇所）' }), ctx(item.after)];
  const next = item.kind === 'delete' ? [ctx(item.before), h('span', { class: 'here', text: '∧' }), ctx(item.after)]
    : caret ? [ctx(item.before), item.edge === 'before' && side('del'), h('span', { text: item.quote }), item.edge !== 'before' && side('del'), ctx(item.after)] : [ctx(item.before), side('del'), ctx(item.after)];
  return [row('現行', h('p', { class: 'jp' }, now)), row(item.kind === 'delete' ? '削除後' : '訂正案', h('p', { class: 'jp', id: 'next-line' }, next))];
}

function textField(id, value, onInput, props = {}) {
  const el = h('textarea', { id, rows: '2', spellcheck: 'false', autocomplete: 'off', value, ...props });
  const grow = () => { el.style.height = 'auto'; el.style.height = `${Math.min(el.scrollHeight + 2, 260)}px`; };
  el.addEventListener('input', () => { grow(); onInput(el.value); });
  requestAnimationFrame(grow);
  return el;
}
const lineField = (id, value, onInput) => { const el = h('input', { type: 'text', id, value: value || '', spellcheck: 'false', autocomplete: 'off' }); el.addEventListener('input', () => onInput(el.value)); return el; };
function termFields(prefix, term, onChange) {
  const set = (k, f = (v) => v) => (v) => onChange({ ...term(), [k]: f(v) });
  const t = term(), field = (label, k, value, f) => h('label', { class: 'tf' }, h('span', { text: label }), lineField(`${prefix}-${k}`, value, set(k, f)));
  return h('div', { class: 'term' }, field('見出し語', 'head', t.head), field('読み', 'reading', t.reading), field('英語', 'en', t.en), field('別名', 'aliases', (t.aliases || []).join('、'), (v) => v.split(/[、,]/).map((x) => x.trim()).filter(Boolean)), field('親見出し', 'parent', t.parent));
}

function where(item) {
  const a = (item.anchors && (item.anchors.marked || item.anchors.clean)) || null;
  return [item.printed ? `印刷頁 ${item.printed}` : '印刷頁 不明', a || item.sheet ? `PDF面 ${a ? a.sheet : item.sheet}` : 'PDF面 不明', item.side && SIDE[item.side], a && a.line_no && `${a.line_no}行`, item.locator].filter(Boolean).join('　');
}
function positionLine(item) {
  const m = item.anchors && item.anchors.marked, drawn = !!m && (m.quads || []).length > 0;
  const p = POSITION[item.position], help = (drawn && p.drawn) || p.help, a = m || (item.anchors && item.anchors.clean), facts = [];
  if (a && a.method === 'manual') facts.push('手で指定');
  else if (a && a.score !== undefined && a.score !== null) facts.push(`文字の一致 ${Math.round(a.score * 100)}%`);
  const drift = a ? a.residual_pt ?? a.residual : null;
  if (drift !== null && drift !== undefined && a.method !== 'manual') facts.push(`ずれ ${Number(drift).toFixed(1)} pt`);
  const quiet = item.position === 'verified' || item.position === 'proposed'; // the others need an action, so they explain it
  return h('div', { class: `pos pos-${item.position}`, title: help || null }, h('b', { text: p.label }), h('span', { class: 'dim', text: quiet ? facts.join('・') : help }),
    (item.position === 'proposed' || item.position === 'stale' || item.position === 'ambiguous') && drawn && keyButton('位置を確認', 'V', { class: 'mini', onclick: () => act.verify() }));
}

const ROUTES = [['both', 'PDFの注釈と別紙'], ['pdf', 'PDFの注釈だけ'], ['word', '別紙だけ']];
function routeSelect(item) {
  const el = h('select', { id: 'route', 'aria-label': '出し方', onchange: () => { if (item.decision.status === 'accepted') act.route(el.value); else S.routes.set(item.uid, el.value); } }, ROUTES.map(([v, l]) => h('option', { value: v, text: l })));
  el.value = S.routes.get(item.uid) || item.decision.route || 'both';
  return el;
}
/** TeX is optional: the instruction in words is what the printer follows. */
function texField(id, value, onInput) {
  const box = h('div', { class: 'math', 'aria-live': 'off' }), show = mathPreview(box);
  show(value || '');
  return [textField(id, value || '', (v) => { show(v); onInput(v); }, { 'aria-label': '数式（TeX）', class: 'tex' }), box];
}

export function renderPanel() {
  if (S.mode === 'notes') return;
  if (form) { renderForm(); return; }
  const item = currentItem();
  if (!item) {
    replace($('panel'), h('div', { class: 'empty' }, h('p', { text: '項目を選ぶと、ここに現行・訂正案・根拠が出ます。' }), h('p', { class: 'dim', text: '紙面の文字をなぞると、新しい項目を作れます。' })));
    renderActions();
    return;
  }
  const d = item.decision, final = finalOf(item), index = item.kind === 'index', dirty = S.drafts.has(item.uid);
  const state = h('span', { id: 'draft-state', class: 'dim' });
  const refresh = () => {
    const now = finalOf(item), changed = S.drafts.has(item.uid);
    state.textContent = changed ? (d.status === 'accepted' ? '未送信。採用を押すと、直した文で採用し直します' : '未送信。採用を押すと、この文で採用します') : d.edited ? '原案から修正済み' : '';
    state.classList.toggle('warn', changed);
    const line = $('next-line');
    if (line && !index && !isMessage(item.kind)) { const fresh = changeView(item, now)[1].querySelector('#next-line'); line.replaceWith(fresh); }
    $('restore').hidden = sameFinal(now, { ...now, ...original(item) });
    renderActions();
  };
  const input = index
    ? termFields('term', () => finalOf(item).term, (term) => { setDraft(item, { ...finalOf(item), term }); refresh(); })
    : textField('final', final.target, (v) => { setDraft(item, { ...finalOf(item), target: v }); refresh(); }, { 'aria-label': '確定文', disabled: item.kind === 'delete' || item.kind === 'underline', placeholder: item.kind === 'delete' ? '削除のため文はありません' : item.kind === 'underline' ? '文は変えず、下線だけを引く指定です' : '' });
  replace($('panel'),
    h('header', { class: 'p-head' },
      h('h2', { text: item.id }), h('span', { class: `kind k-${item.kind}` }, sample(item.kind), h('span', { text: KIND[item.kind].label })),
      chip(d.needs_recheck ? '再確認が必要' : STATUS[d.status].label, `c-${d.needs_recheck ? 'recheck' : d.status}`), d.edited && chip('修正あり'), item.priority && h('span', { class: 'dim', text: `重要度 ${PRIORITY[item.priority] || item.priority}` }),
      ),
    h('p', { class: 'where' }, h('span', { text: where(item) }), h('button', { type: 'button', class: 'link right', id: 'history', text: d.updated_at ? `履歴（${dateTime(d.updated_at)}）` : '履歴', onclick: () => showHistory(item) })),
    positionLine(item),
    (item.flags || []).map((f) => { const [k, v] = f.split(':'), o = k === 'duplicate' && S.items.find((i) => i.id === v); return h('p', { class: 'warnline' }, k === 'duplicate' ? `同じ箇所に ${v} があります。` : FLAG[k] || f, o && h('button', { type: 'button', class: 'link', text: `${v} を開く`, onclick: () => emit('open', o.uid) })); }),
    h('div', { class: 'p-grid' },
      h('div', { class: 'p-col' },
        index && !item.english ? null : item.english ? row('原文', h('p', { class: 'en', lang: 'en', text: item.english })) : row('原文', h('p', { class: 'dim', text: index ? '—' : '引用は登録されていません。原著の紙面で確かめてください。' })),
        !index && changeView(item, final), index && row('紙面', h('p', { class: 'jp' }, h('span', { class: 'ctx', text: item.before }), h('mark', { text: item.quote }), h('span', { class: 'ctx', text: item.after })))),
      h('div', { class: 'p-col' },
        row(index ? '見出し' : item.kind === 'query' ? '照会文' : item.kind === 'equation' ? '訂正の指示' : '確定文', [input, h('div', { class: 'under' }, state, h('button', { type: 'button', id: 'restore', class: 'link', text: '原案に戻す', onclick: () => { setDraft(item, { ...finalOf(item), ...original(item) }); renderPanel(); } }))], 'f-final'),
        item.kind === 'equation' && row('数式（TeX）', texField('tex', final.tex, (v) => { setDraft(item, { ...finalOf(item), tex: v }); refresh(); })),
        index && termRows(item, row),
        row('出し方', routeSelect(item)),
        item.reason && row('根拠', [h('p', { class: 'reason', text: item.reason }), h('p', { class: 'dim small', text: '内部用。提出文には出ません。' })]))));
  refresh();
  if (index) fillOccurrences();
  if (dirty) state.classList.add('warn');
}

export function renderActions() {
  const box = $('actions');
  if (S.mode === 'notes') return;
  if (form) { replace(box); box.hidden = true; return; }
  box.hidden = false;
  const item = currentItem(), st = item && item.decision.status, off = !item;
  const b = (label, key, name, cls) => keyButton(label, key, { class: `act ${cls}`, id: `act-${name}`, disabled: off, 'aria-pressed': item ? String(st === cls) : null, onclick: (e) => { if (e.detail > 1) return; act[name](); } });
  replace(box,
    h('div', { class: 'acts' }, b(item && S.drafts.has(item.uid) ? '修正して採用' : '採用', 'A', 'accept', 'accepted'), b('却下', 'R', 'reject', 'rejected'), b('保留', 'H', 'hold', 'held'), keyButton('修正', 'E', { class: 'act', id: 'act-edit', disabled: off, onclick: () => act.edit() })),
    h('div', { class: 'moves' }, keyButton('前', 'K', { onclick: () => act.prev() }), keyButton('次', 'J', { onclick: () => act.next() }), keyButton('次の未処理', 'N', { onclick: () => act.nextOpen() }), keyButton('未に戻す', 'U', { id: 'act-open', disabled: off || st === 'pending', onclick: (e) => { if (e.detail <= 1) act.reset(); } }), keyButton('取消', 'Ctrl+Z', { onclick: () => act.undo() })));
}

export function focusEditor() { const el = S.mode === 'index' ? $('term-head') : $('final'); if (el && !el.disabled) { el.focus(); if (el.setSelectionRange) el.setSelectionRange(el.value.length, el.value.length); } }

// ---- new item -----------------------------------------------------------------------------------------
export const formOpen = () => !!form;
export function openForm(selection, kind, edge) {
  if (selection.quote.includes('〓')) selection = { ...selection, quote: '', before: '', after: '', image: true };
  form = { quote: '', selection, kind, edge, target: kind === 'replace' ? selection.quote : '', reason: '', priority: kind === 'query' ? 'B' : 'C', tex: '', term: (kind === 'index' && knownTerm(selection.quote)) || { head: selection.quote, reading: '', en: '', aliases: [], parent: '' } };
  renderPanel();
  renderActions();
  const el = $('new-quote') || $('new-target') || $('new-reading') || $('new-reason');
  if (el) { el.focus(); if (kind === 'replace') el.select(); }
}
export function closeForm() { if (!form) return; form = null; renderPanel(); renderActions(); }

function renderForm() {
  const f = form, sel = f.selection, index = f.kind === 'index';
  const title = { replace: '置換', delete: '削除', insert: f.edge === 'before' ? '前に挿入' : '後に挿入', equation: '数式の訂正', query: '照会', index: '索引語' }[f.kind];
  const wording = { replace: '訂正文', insert: '挿入する文', equation: '訂正の指示', query: '照会文' }[f.kind];
  const typed = sel.image && (f.kind === 'insert' ? '目印の文字' : f.kind !== 'query' && '現行の文'); // a sheet that is only an image
  const submit = (accept) => {
    if (f.kind !== 'delete' && !index && !f.target.trim()) { $('new-error').textContent = `${wording}を入力してください。`; $('new-target').focus(); return; }
    if (typed && !f.quote.trim()) { $('new-error').textContent = '紙面の文を「' + typed + '」に入力してください。'; $('new-quote').focus(); return; }
    if (f.kind === 'replace' && f.target === (typed ? f.quote.trim() : sel.quote)) { $('new-error').textContent = '現行と同じ文です。'; $('new-target').focus(); return; }
    if (index && !f.term.head.trim()) { $('new-error').textContent = '見出し語を入力してください。'; return; }
    act.create({ quote: typed ? f.quote.trim() : '', kind: f.kind, edge: f.kind === 'insert' ? f.edge : null, target: f.kind === 'delete' || index ? '' : f.target, reason: f.reason, priority: f.priority, tex: f.kind === 'equation' ? f.tex : null, term: index ? f.term : null, selection: sel }, accept);
  };
  const priority = h('select', { id: 'new-priority', onchange: () => { f.priority = priority.value; } }, Object.entries(PRIORITY).map(([v, l]) => h('option', { value: v, text: l })));
  priority.value = f.priority;
  const el = h('form', { class: 'new', autocomplete: 'off', onsubmit: (e) => { e.preventDefault(); submit(true); } },
    h('header', { class: 'p-head' }, h('h2', { text: `新しい項目：${title}` }), sample(f.kind)),
    h('p', { class: 'where', text: [`印刷頁 ${sel.printed || '不明'}`, `PDF面 ${sel.sheet}`, SIDE[sel.side], sel.line_no && `${sel.line_no}行`].filter(Boolean).join('　') }),
    row('紙面', h('p', { class: 'jp' }, h('span', { class: 'ctx', text: sel.before }), f.kind === 'insert' && f.edge === 'before' && h('span', { class: 'here', text: '∧' }), sel.quote ? h('mark', { text: sel.quote }) : h('span', { class: 'ctx', text: sel.image ? '（紙面の画像で選んだ箇所）' : '（矩形で囲んだ箇所）' }), f.kind === 'insert' && f.edge === 'after' && h('span', { class: 'here', text: '∧' }), h('span', { class: 'ctx', text: sel.after }))),
    typed && row(typed, [textField('new-quote', f.quote, (v) => { f.quote = v; }), h('p', { class: 'dim small', text: '画像から文字は読み取れないため、紙面の表記のまま入力します。' })]),
    wording && row(wording, textField('new-target', f.target, (v) => { f.target = v; })),
    f.kind === 'equation' && row('数式（TeX）', texField('new-tex', f.tex, (v) => { f.tex = v; })),
    index && row('見出し', termFields('new', () => f.term, (t) => { f.term = t; })),
    row('根拠（内部用）', textField('new-reason', f.reason, (v) => { f.reason = v; }, { rows: '1' })),
    row('重要度', priority),
    h('p', { id: 'new-error', class: 'error', role: 'alert' }),
    h('div', { class: 'acts' }, keyButton('採用で登録', 'Ctrl+Enter', { class: 'btn primary', onclick: (e) => { if (e.detail > 1) return; submit(true); } }), h('button', { type: 'button', class: 'btn', text: '未判定で登録', onclick: (e) => { if (e.detail > 1) return; submit(false); } }), keyButton('やめる', 'Esc', { class: 'btn', onclick: () => act.cancelForm() })));
  el.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); act.cancelForm(); }
    if (e.key === 'Enter' && e.ctrlKey && !e.repeat) { e.preventDefault(); e.stopPropagation(); submit(true); }
  });
  replace($('panel'), el);
}

export function initPanel(actions) {
  act = actions;
  $('panel').addEventListener('keydown', (e) => {
    if (form || S.mode === 'notes' || e.isComposing || e.keyCode === 229 || !e.target.closest('input, textarea')) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); e.target.blur(); }
    if (e.key === 'Enter' && e.ctrlKey && !e.repeat) { e.preventDefault(); e.stopPropagation(); e.target.blur(); act.accept(); }
  });
  on('text', fillOccurrences); on('painted', fillOccurrences);
  on('current', renderPanel); on('mode', renderPanel); on('items', () => { if (!$('panel').contains(document.activeElement) || !document.activeElement.matches('input, textarea')) renderPanel(); });
}
