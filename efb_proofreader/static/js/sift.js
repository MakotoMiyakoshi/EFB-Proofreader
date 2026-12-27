// Many pencil marks at once: the app proposes which ones are no remarks, the user sees every picture and decides.
import { h, replace } from './dom.js';
import { api } from './api.js';
import { S, emit, chapterInfo, noteBy } from './store.js';
import { SIDE } from './labels.js';
import { dialog, toast } from './dialog.js';
import { follow, progress } from './jobs.js';
import { setManyNotes, openNext } from './decide.js';
import { rebuildBoxes } from './workbench.js';

const GROUPS = [
  ['print', '印刷の文字を拾ったもの', true],
  ['frame', 'トンボ・枠・スキャンの線', true],
  ['trace', '汚れ・消し跡', true],
  ['check', '確認のチェック印（頁番号や文献の横など。指示のないもの）', true],
  ['piece', '書き込みの切れ端（もとの書き込みは一覧に残ります）', true],
  ['small', '小さな印（本物かもしれないので、選んでいません）', false],
  ['rest', 'そのほかの鉛筆など（選んでいません）', false],
];

function section(title, marks, chosen, changed) {
  const all = h('input', { type: 'checkbox' }), tiles = [];
  const show = () => {
    const n = marks.filter((m) => chosen.has(m.uid)).length;
    all.checked = n === marks.length; all.indeterminate = n > 0 && n < marks.length;
    tiles.forEach((t, i) => t.setAttribute('aria-pressed', String(chosen.has(marks[i].uid))));
    changed();
  };
  all.addEventListener('change', () => { for (const m of marks) if (all.checked) chosen.set(m.uid, m); else chosen.delete(m.uid); show(); });
  for (const m of marks) {
    const name = `朱${m.uid}　${m.printed ? `p.${m.printed}` : `面${m.sheet}`}${SIDE[m.side] || ''}`;
    tiles.push(h('button', { type: 'button', class: 'tile', title: name, onclick: () => { if (chosen.has(m.uid)) chosen.delete(m.uid); else chosen.set(m.uid, m); show(); } },
      h('img', { src: `data:image/jpeg;base64,${m.thumb}`, alt: '', loading: 'lazy', decoding: 'async' }), h('span', { text: name })));
  }
  return { el: h('section', { class: 'sift' }, h('label', { class: 'sift-head' }, all, h('b', { text: `${title}　${marks.length}件` })), h('div', { class: 'tiles' }, tiles)), show };
}

/** status "open": which marks shall go? "rejected": which of the rejected ones shall come back? */
export async function siftNotes(status = 'open') {
  if (!S.ch) return;
  const back = status === 'rejected', title = (chapterInfo() || {}).title || '', box = h('div', { class: 'jobline' });
  let result = null, error = null;
  const waiting = dialog({ title: back ? '却下した印を集めています' : '鉛筆の印を見直しています', body: box, actions: [{ label: 'やめる', value: 'stop' }] });
  const work = (async () => { try { result = await follow(await api.sift(S.ch, status), (j) => progress(box, j)); } catch (e) { error = e; } })();
  const stopped = await Promise.race([waiting.then(() => true), work.then(() => false)]);
  if (stopped) return;
  waiting.close();
  if (error) { toast(error.message, 'error'); return; }
  if (!result.marks.length) { toast(back ? '却下した朱書きはありません。' : '見直す鉛筆の印はもうありません。'); return; }

  const chosen = new Map(), parts = [];
  let button = null;
  const label = () => { if (button) { button.textContent = back ? `選んだ${chosen.size}件を「未」に戻す` : `選んだ${chosen.size}件を却下する`; button.disabled = !chosen.size; } };
  for (const [g, name, on] of back ? [[null, '却下した印', false]] : GROUPS) {
    const marks = result.marks.filter((m) => back || m.group === g);
    if (!marks.length) continue;
    if (on) for (const m of marks) chosen.set(m.uid, m);
    parts.push(section(name, marks, chosen, label));
  }
  const answer = dialog({
    title: back ? `${title}　却下した印を見直す` : `${title}　ゴミを選り分ける`, wide: 'full',
    body: [back ? h('p', { text: '「未」に戻す印を押して選んでください。' })
      : h('p', { text: '「却下」の付いた印が、一覧と紙面から外れます。画像を押すと、1件ずつ付け外しできます。赤字は本物として扱い、ここには出しません。' }),
    !back && h('p', { class: 'dim', text: '却下した印は消えません。一覧の上の「却下済み」から、いつでも「未」に戻せます。始める前に自動でバックアップします。' }),
    result.failed > 0 && h('p', { class: 'warnline', text: `${result.failed}面は調べられませんでした。その面の印は出ていません。` }),
    parts.map((p) => p.el)],
    actions: [{ label: 'やめる', value: false }, { label: '…', value: true, primary: true }],
  });
  document.querySelector('dialog[open]')?.classList.toggle('is-back', back);
  button = document.querySelector('dialog[open] .dlg-actions .primary');
  parts.forEach((p) => p.show());
  if (!await answer || !chosen.size) return;
  const had = S.noteUid;
  if (!await setManyNotes(back ? 'open' : 'rejected', [...chosen.values()])) return;
  rebuildBoxes();
  if (S.mode === 'notes' && !back && (noteBy(had) || {}).status === 'rejected') openNext(had); else emit('current');
}
