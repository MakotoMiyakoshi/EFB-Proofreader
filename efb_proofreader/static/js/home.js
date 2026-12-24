// Home: one block per chapter.
import { h, $, replace } from './dom.js';
import { S } from './store.js';
import { dateTime } from './labels.js';

export function renderHome(open) {
  const num = (label, value, cls) => h('div', { class: `n ${cls || ''}` }, h('b', { text: String(value) }), h('span', { text: label }));
  replace($('page'), h('div', { class: 'home' },
    h('h1', { text: '章の一覧' }),
    S.state.chapters.map((c) => {
      const i = c.counts.items, n = c.counts.notes, x = c.counts.index, src = c.sources || {}, ok = src.marked && src.clean;
      return h('section', { class: `chapter${ok ? '' : ' is-empty'}` },
        h('header', null, h('h2', { text: c.title }), h('span', { class: 'dim', text: c.last_saved ? `最終保存 ${dateTime(c.last_saved)}` : 'まだ判定はありません' })),
        (c.warnings || []).map((w) => h('p', { class: 'warnline', text: w.message })),
        ok && h('div', { class: 'nums' }, num('未判定', i.pending), num('保留', i.held), num('採用', i.accepted), num('却下', i.rejected), num('未確認の朱書き', n.open), num('要回答', n.needs_reply), num('位置が未確認', c.counts.position.missing + c.counts.position.ambiguous + c.counts.position.proposed + c.counts.position.stale), num('索引（語／頁）', Number(x.per_page || 0).toFixed(2))),
        ok && h('p', { class: 'dim', text: `判定済み ${i.total - i.pending - i.held}／${i.total}　　PDFに出力できる ${c.counts.exportable}　　採用済みだが出力できない ${c.counts.blocked}` }),
        ok && h('div', { class: 'acts' }, h('button', { type: 'button', class: 'btn primary', text: '校正', onclick: () => open(c.ch, 'proof') }), h('button', { type: 'button', class: 'btn', text: '朱書き', onclick: () => open(c.ch, 'notes') }), h('button', { type: 'button', class: 'btn', text: '索引', onclick: () => open(c.ch, 'index') })));
    })));
}
