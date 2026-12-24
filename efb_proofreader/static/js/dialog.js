// Dialogs and short messages.
import { h, $ } from './dom.js';

let toastTimer = 0;
/** Short message near the decision buttons. tone: info | warn | error */
export function toast(message, tone = 'info') {
  const el = $('toast');
  el.textContent = '';
  el.dataset.tone = tone;
  requestAnimationFrame(() => { el.textContent = message; });
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.textContent = ''; }, tone === 'info' ? 4000 : 9000);
}

/** Modal dialog. actions: [{label, value, primary, danger}]. Resolves to the chosen value, or null on Esc. */
export function dialog({ title, body, actions, wide }) {
  let close = () => {};
  const answer = new Promise((resolve) => {
    const before = document.activeElement;
    const el = h('dialog', { class: wide ? 'dlg dlg-wide' : 'dlg', 'aria-labelledby': 'dlg-title' });
    let value = null;
    el.append(
      h('h2', { id: 'dlg-title', text: title, tabindex: '-1' }),
      h('div', { class: 'dlg-body' }, body),
      h('div', { class: 'dlg-actions' }, actions.map((a) => h('button', { type: 'button', class: a.primary ? 'btn primary' : a.danger ? 'btn danger' : 'btn', text: a.label, onclick: () => { value = a.value; el.close(); } }))));
    el.addEventListener('close', () => { el.remove(); before?.focus?.({ preventScroll: true }); resolve(value); });
    document.body.append(el);
    el.showModal();
    close = () => { if (el.open) el.close(); };
    $('dlg-title').focus();
  });
  answer.close = () => close();
  return answer;
}

const KEYS = [
  ['判定', [['A', '採用して次へ'], ['R', '却下して次へ'], ['H', '保留（最後にもう一度出ます）'], ['E', '確定文を修正'], ['Ctrl+Enter', '修正欄の内容で採用'], ['Ctrl+Z', '直前の判定を取り消す'], ['V', '位置が正しいことを確認'], ['P', '選んだ箇所をこの項目の位置にする']]],
  ['移動', [['J ↓ →', '次の項目'], ['K ↑ ←', '前の項目'], ['N', '次の未処理'], ['PageDown / PageUp', '次・前の頁'], ['/', '検索']]],
  ['紙面', [['C', '校閲入りと清刷りの切替'], ['0  9  8', '片頁・見開き・幅に合わせる'], ['+  −', '拡大・縮小（Ctrl+ホイールも可）'], ['Space+ドラッグ', '紙面を動かす'], ['O', '候補の印を隠す・出す']]],
  ['選択', [['ドラッグ', '文字を選ぶ'], ['Shift+ドラッグ／M', '矩形で囲む'], ['Shift+← →', '選択の終わりを1字動かす'], ['1〜7', '選択から項目を作る'], ['Esc', '選択をやめる']]],
  ['画面', [['L', '配置の切替（和文重視・左右比較・単画面）'], ['Q', '一覧を隠す・出す'], ['?', 'この表']]],
];
export const showKeys = () => dialog({
  title: 'キー操作', wide: true, actions: [{ label: '閉じる', value: null, primary: true }],
  body: h('div', { class: 'keys' }, KEYS.map(([name, rows]) => h('section', null, h('h3', { text: name }), h('dl', null, rows.map(([k, v]) => [h('dt', null, h('kbd', { text: k })), h('dd', { text: v })]))))),
});
