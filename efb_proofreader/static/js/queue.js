// Left list: filters, and one row per item or editor mark.
import { h, $, replace, debounce } from './dom.js';
import { S, on, emit, visible, pool, itemBy, noteBy, isUnfinished, noteUnfinished, listedNotes } from './store.js';
import { KIND, STATUS, NOTE_STATUS, POSITION, SIDE } from './labels.js';
import { sample } from './overlay.js';
import { showTerms } from './terms.js';
import { keyButton } from './dom.js';
import { siftNotes } from './sift.js';

const INK = { red: '赤字', pencil: '鉛筆', other: 'ほかの色' };

let onOpen = () => {};
const filters = () => (S.filters[S.mode] ||= {});
const changed = () => { emit('filters'); };

const option = (value, label) => h('option', { value, text: label });
function select(name, label, entries) {
  const el = h('select', { 'aria-label': label, onchange: () => { filters()[name] = el.value || undefined; changed(); } }, option('', label), entries.map(([v, l]) => option(v, l)));
  el.value = filters()[name] || '';
  el.classList.toggle('is-set', !!el.value);
  return el;
}

function renderFilters() {
  const f = filters(), notes = S.mode === 'notes', index = S.mode === 'index';
  const search = h('input', { id: 'search', type: 'search', placeholder: notes ? '番号・本文・返信を検索' : 'ID・語句を検索', 'aria-label': '検索', autocomplete: 'off', spellcheck: 'false', value: f.q || '' });
  const apply = debounce(() => { filters().q = search.value || undefined; changed(); }, 120);
  search.addEventListener('input', (e) => { if (!e.isComposing) apply(); });
  search.addEventListener('compositionend', apply);
  search.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape') { if (search.value) { search.value = ''; filters().q = undefined; changed(); } search.blur(); e.preventDefault(); }
    if (e.key === 'Enter') { filters().q = search.value || undefined; changed(); search.blur(); const first = visible()[0]; if (first) onOpen(first.uid); e.preventDefault(); }
  });
  const page = h('input', { type: 'text', inputmode: 'numeric', placeholder: '頁', 'aria-label': '印刷頁または面', autocomplete: 'off', value: f.page || '', class: f.page ? 'is-set' : null });
  page.addEventListener('input', debounce(() => { filters().page = page.value.normalize('NFKC').trim() || undefined; page.classList.toggle('is-set', !!page.value); changed(); }, 150));
  const open = h('input', { type: 'checkbox', checked: !!f.open, onchange: () => { filters().open = open.checked || undefined; changed(); } });
  const entries = (o) => Object.entries(o).map(([k, v]) => [k, v.label]);
  replace($('queue-filters'),
    h('div', { class: 'q-search' }, search, h('kbd', { text: '/' })),
    h('label', { class: 'q-open' }, open, h('span', { text: '未処理だけ' })),
    h('div', { class: 'q-selects' },
      select('status', '状態', entries(notes ? NOTE_STATUS : STATUS)),
      !notes && !index && select('kind', '種別', Object.entries(KIND).filter(([k]) => k !== 'index' && k !== 'reply').map(([k, v]) => [k, v.label])),
      !notes && select('priority', '重要度', [['A', 'A'], ['B', 'B'], ['C', 'C']]),
      notes && select('colour', '色', Object.entries(INK)), notes && select('kind', '形', [['remark', '書き込み'], ['tick', 'チェック印']]),
      select('side', '左右', [['left', '左'], ['right', '右']]), page,
      !notes && select('position', '位置', entries(POSITION))),
    notes && h('div', { class: 'q-tools' }, keyButton('ゴミを選り分ける', 'G', { class: 'btn', title: '鉛筆の印を画像で見て、ゴミをまとめて却下する', onclick: () => siftNotes() }), h('button', { type: 'button', class: 'btn', id: 'q-rejected', title: '却下した印を画像で見直し、「未」に戻す', onclick: () => siftNotes('rejected') })),
    index && keyButton('一覧と頁ごとの数', 'T', { class: 'btn', onclick: showTerms }));
}

function itemRow(i) {
  const st = i.decision.needs_recheck ? { label: '再確認', mark: '再' } : STATUS[i.decision.status], current = i.uid === S.uid;
  const target = i.decision.final && i.decision.final.target !== undefined ? i.decision.final.target : i.target;
  const term = i.kind === 'index' ? (i.decision.final && i.decision.final.term) || i.term || {} : null;
  return h('li', { role: 'option', 'aria-selected': current ? 'true' : 'false', class: `row st-${i.decision.status}${current ? ' is-current' : ''}`, dataset: { uid: i.uid }, title: `${st.label}・${KIND[i.kind].label}・${POSITION[i.position].label}` },
    h('span', { class: `mark m-${i.decision.needs_recheck ? 'recheck' : i.decision.status}`, text: st.mark, 'aria-label': st.label }),
    h('div', { class: 'row-a' }, h('span', { class: 'row-id' }, i.id.startsWith(`${i.chapter}-`) ? [h('span', { class: 'pre', text: `${i.chapter}-` }), i.id.slice(i.chapter.length + 1)] : i.id),
      h('span', { class: `row-kind k-${i.kind}` }, sample(i.kind), h('span', { text: KIND[i.kind].label })),
      h('span', { class: 'row-page', text: i.printed ? `p.${i.printed}${SIDE[i.side] || ''}` : '頁未定' })),
    h('div', { class: 'row-b' }, h('span', { class: 'row-text' }, term ? [h('span', { text: term.head }), h('span', { class: 'dim', text: `　${term.reading || ''}` })]
      : [h('span', { class: 'was', text: i.quote || '（矩形）' }), h('span', { class: 'arrow', text: i.kind === 'insert' ? '＋' : i.kind === 'query' || i.kind === 'equation' ? '：' : '→' }), h('span', { text: i.kind === 'delete' ? '削除' : i.kind === 'underline' ? '下線を引く' : target || '—' })]),
    h('span', { class: 'row-flags' }, i.position !== 'verified' && i.position !== 'proposed' && h('b', { class: 'warn', text: POSITION[i.position].label }), (i.flags || []).some((f) => f.startsWith('duplicate')) && h('b', { class: 'warn', text: '重複' }), S.drafts.has(i.uid) && h('b', { class: 'warn', text: '未送信' }), i.priority === 'A' && h('b', { class: 'prio', text: 'A' }))));
}
function noteRow(n) {
  const st = NOTE_STATUS[n.status], current = n.uid === S.noteUid;
  return h('li', { role: 'option', 'aria-selected': current ? 'true' : 'false', class: `row nst-${n.status}${current ? ' is-current' : ''}`, dataset: { uid: n.uid }, title: st.label },
    h('span', { class: `mark m-${n.status}`, text: st.mark, 'aria-label': st.label }),
    h('div', { class: 'row-a' }, h('span', { class: 'row-id', text: `朱${n.uid}` }),
      h('span', { class: 'row-kind', text: n.origin === 'annotation' ? 'PDF注釈' : n.origin === 'manual' || n.origin === 'user' ? '手で追加' : `${INK[n.colour] || '書き込み'}${n.kind === 'tick' ? 'の印' : ''}` }),
      h('span', { class: 'row-page', text: `p.${n.printed || '—'}${SIDE[n.side] || ''}` })),
    h('div', { class: 'row-b' }, h('span', { class: 'row-text' }, n.transcription ? h('span', { text: n.transcription }) : n.contents ? h('span', { text: n.contents }) : h('span', { class: 'dim', text: n.near_text || '（近くに本文なし）' })),
    h('span', { class: 'row-flags' }, S.noteDrafts.has(n.uid) && h('b', { class: 'warn', text: '未送信' }), n.reply && h('b', { class: 'reply', text: '返信' }))));
}

export function renderList() {
  const notes = S.mode === 'notes', list = visible(), all = pool(), uid = notes ? S.noteUid : S.uid;
  const current = notes ? noteBy(uid) : itemBy(uid), row = notes ? noteRow : itemRow;
  const hidden = current && !list.includes(current) && all.includes(current);
  const gone = notes ? listedNotes(true).length : 0, tool = $('q-rejected');
  if (tool) { tool.hidden = !gone; tool.textContent = `却下済み ${gone}件`; }
  replace($('queue-list'),
    hidden && [h('li', { class: 'q-note', role: 'presentation', text: '表示中の項目は絞り込みの対象外です' }), row(current)],
    list.map(row),
    !list.length && h('li', { class: 'q-empty', role: 'presentation' }, h('p', { text: all.length ? '条件に合う項目はありません。' : notes ? '朱書きはまだ検出されていません。' : S.mode === 'index' ? '索引語の候補はまだありません。' : '候補はまだありません。ホームから取り込むか、紙面で文字を選んで作れます。' }), all.length > 0 && h('button', { type: 'button', class: 'btn', text: '絞り込みを解除', onclick: () => { S.filters[S.mode] = {}; renderFilters(); changed(); } })));
  const open = all.filter((x) => (notes ? noteUnfinished(x) : isUnfinished(x))).length;
  $('queue-count').textContent = `${list.length === all.length ? `${all.length}件` : `${list.length}／${all.length}件`}・未処理 ${open}`;
  scrollToCurrent();
}
export function scrollToCurrent() {
  const el = $('queue-list').querySelector('.is-current');
  if (el) { el.id = 'row-now'; $('queue-list').setAttribute('aria-activedescendant', 'row-now'); } else $('queue-list').removeAttribute('aria-activedescendant');
  if (!el) return;
  const box = $('queue-list'), top = el.offsetTop - box.offsetTop, pad = el.offsetHeight * 2;
  if (top < box.scrollTop + pad) box.scrollTop = Math.max(0, top - pad);
  else if (top + el.offsetHeight > box.scrollTop + box.clientHeight - pad) box.scrollTop = top + el.offsetHeight - box.clientHeight + pad;
}

export function initQueue(open) {
  onOpen = open;
  $('queue-list').addEventListener('click', (e) => { const li = e.target.closest('.row'); if (li) onOpen(Number(li.dataset.uid)); });
  on('mode', () => { renderFilters(); renderList(); });
  on('filters', () => { renderList(); $('queue-filters').querySelectorAll('select').forEach((el) => el.classList.toggle('is-set', !!el.value)); });
  on('items', renderList); on('current', renderList); on('drafts', renderList);
}
export function focusSearch() { const el = $('search'); if (el) { el.focus(); el.select(); } }
