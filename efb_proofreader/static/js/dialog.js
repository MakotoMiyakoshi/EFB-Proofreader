// Dialogs and short messages.
import { h, $ } from './dom.js';

let toastTimer = 0;
/** Short message near the decision buttons. tone: info | warn | error */
export function toast(message, tone = 'info') {
  const el = $($('work').hidden ? 'page-toast' : 'toast');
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
    const el = h('dialog', { class: `dlg${wide ? ' dlg-wide' : ''}${wide === 'full' ? ' dlg-full' : ''}`, 'aria-labelledby': 'dlg-title' });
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
  ['判定', [['A', '採用して次へ'], ['R', '却下して次へ'], ['H', '保留（最後にもう一度出ます）'], ['U', '未判定に戻す'], ['E', '確定文を修正'], ['Ctrl+Enter', '修正欄の内容で採用'], ['Esc', '修正欄から出る（入力は残ります）'], ['Ctrl+Z', '直前の操作を取り消す（入力欄の中では文字の取り消し）'], ['V', '仮の位置を確認済みにする'], ['P', '選んだ箇所を、この項目の位置にする']]],
  ['移動', [['J ↓ →', '次の項目'], ['K ↑ ←', '前の項目'], ['N', '次の未処理'], ['PageDown / PageUp', '次・前の頁'], ['/', '検索（Enter で先頭の項目へ、Esc で消して戻る）'], ['Alt+1〜5', 'ホーム・校正・朱書き・索引・出力確認'], ['Tab', 'ボタンや欄を順に移る']]],
  ['紙面', [['C', '校閲入りと清刷りの切替'], ['0　9　8', '片頁・見開き・幅に合わせる'], ['+　−', '拡大・縮小（Ctrl+ホイールも可）'], ['Shift+矢印', '紙面を動かす（Space+ドラッグも可）'], ['O', '候補の印を隠す・出す']]],
  ['選択', [['ドラッグ', '文字を選ぶ'], ['S', 'キーで文字を選び始める。矢印で動かし、Shift+← →で伸ばす'], ['Shift+← →', '選択の終わりを1字動かす'], ['Ctrl+C', '選んだ文字をコピーする'], ['Shift+ドラッグ／M', '矩形で囲む'], ['1〜7', '選択から、置換・削除・前に挿入・後に挿入・数式・照会・索引を作る'], ['Esc', '選択をやめる']]],
  ['朱書き', [['A', '了解'], ['R', '要回答にして返信を書く'], ['H', '保留'], ['F', '参考'], ['D', '却下（一覧と紙面から外す。あとで戻せます）'], ['U', '「未」に戻す'], ['G', 'ゴミを選り分けて、まとめて却下する'], ['E', '書き起こしを書く'], ['Ctrl+Enter', '返信欄では「回答済」、書き起こし欄では保存'], ['8', '矩形で囲んだ箇所を、朱書きとして加える']]],
  ['索引と画面', [['T', '索引語の一覧と、頁ごとの数（索引のとき）'], ['L', '配置の切替（和文重視・左右比較・単画面）'], ['X', '単画面のとき、和文と原著を切り替える'], ['Q', '一覧を隠す・出す'], ['?', 'この表']]],
];
export const showKeys = () => dialog({
  title: 'キー操作', wide: true, actions: [{ label: '閉じる', value: null, primary: true }],
  body: h('div', { class: 'keys' }, KEYS.map(([name, rows]) => h('section', null, h('h3', { text: name }), h('dl', null, rows.map(([k, v]) => [h('dt', null, h('kbd', { text: k })), h('dd', { text: v })]))))),
});
