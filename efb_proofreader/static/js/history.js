// What happened to one item, newest first.
import { h } from './dom.js';
import { api } from './api.js';
import { dialog } from './dialog.js';
import { STATUS, dateTime } from './labels.js';

const ACTION = { create: '登録', import: '取り込み', accept: '採用', reject: '却下', hold: '保留', reset: '未判定に戻す', edit: '修正', anchor: '位置', undo: '取消', conflict: '競合（保存されなかった版）', locate: '位置の自動検索', supersede: '新しい版に交代', route: '出力先', withdraw: '取り下げ' };
const WHO = { user: '', app: '自動', import: '取り込み', claude: 'Claude' };
const wording = (s) => { const d = (s && (s.decision || s)) || {}, f = d.final || {}; return [d.status && STATUS[d.status] ? STATUS[d.status].label : '', f.term ? [f.term.head, f.term.reading].filter(Boolean).join('／') : f.target].filter(Boolean).join('：'); };
export async function showHistory(item) {
  let list, error;
  try { list = await api.history(item.uid); } catch (e) { error = e; }
  await dialog({ title: `${item.id} の履歴`, wide: true, actions: [{ label: '閉じる', value: null, primary: true }], body: error ? h('p', { text: error.message }) : !list.length ? h('p', { text: 'まだ操作はありません。' })
    : h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['日時', '操作', '前', '後'].map((t) => h('th', { scope: 'col', text: t })))), h('tbody', null, [...list].reverse().map((e) => h('tr', null, h('td', { text: dateTime(e.ts) }), h('td', null, `${ACTION[e.action] || e.action}${WHO[e.actor] ? `（${WHO[e.actor]}）` : ''}`, e.actor === 'claude' && e.note ? h('div', { class: 'why', text: e.note }) : null), h('td', { class: 'jp', text: wording(e.before) || '—' }), h('td', { class: 'jp', text: wording(e.after) || '—' })))))) });
}
