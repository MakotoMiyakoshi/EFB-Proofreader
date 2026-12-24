// Output check: what goes out, what does not and why; then making the files and reading the checks.
import { h, $, replace } from './dom.js';
import { api } from './api.js';
import { S, chapterInfo, itemBy, noteBy, putItem, emit } from './store.js';
import { KIND, dateTime } from './labels.js';
import { sample } from './overlay.js';
import { toast } from './dialog.js';
import { save } from './saver.js';
import { follow, progress } from './jobs.js';

const FILES = [['pdf', '注釈入りPDF', '校閲入りPDFの写しに、採用した訂正と返信を注釈として加えます。'], ['submission', '訂正一覧（提出用）', '確定した訂正と回答だけのWord。根拠は入りません。'], ['internal', '照合表（内部用）', '原文・現行・提案・根拠・判断のWord。'], ['excel', '全件控え（内部用）', '全件のExcel。']];
const picked = new Set(['pdf', 'submission']);
let purpose = 'trial', openAt = () => {}, token = 0, running = false;

const btn = (text, onclick, cls = 'btn') => h('button', { type: 'button', class: cls, text, onclick });

async function toSheetOnly(uid) {
  const item = itemBy(uid);
  if (!item) return;
  const r = await save({ key: `item:${uid}`, label: `${item.id} の出力先`, send: () => api.decide(uid, { action: 'route', revision: item.decision.revision, route: 'word' }), done: (a) => { putItem(a.item); emit('items'); }, conflict: (e) => { if (e.detail.current) putItem(e.detail.current); toast('別の画面で変更されていました。もう一度確かめてください。', 'warn'); } });
  if (r === true) toast(`${item.id} は別紙だけに出します。`); else if (r !== 'conflict') toast('変更できませんでした。', 'error');
  renderOutput(openAt);
}

function checksOf(x) {
  const c = x.checks || {};
  if (x.state !== 'ok') return h('p', { class: 'badline', text: c.error || '作れませんでした。' });
  if (!Array.isArray(c.checks)) return null;
  const bad = c.checks.filter((q) => q.status !== 'pass');
  return h('details', { open: bad.length > 0 }, h('summary', { text: bad.length ? `検査 ${c.checks.length}項目のうち${bad.length}項目が不合格` : `検査 ${c.checks.length}項目すべて合格` }),
    h('ul', { class: 'checks' }, c.checks.map((q) => h('li', { class: q.status === 'pass' ? 'ok' : 'bad' }, h('b', { text: q.status === 'pass' ? '合格' : '不合格' }), h('span', { text: q.label }), h('span', { class: 'dim', text: q.detail || '' })))),
    (c.warnings || []).length > 0 && h('p', { class: 'warnline', text: c.warnings.map((w) => (typeof w === 'string' ? w : w.message || '')).join(' ') }));
}
function thumbs(x) {
  if (!x.thumbs || !x.exists) return null;
  const box = h('details', { class: 'thumbs' }, h('summary', { text: `変更した${x.thumbs}か所を見る` })), grid = h('div', { class: 'grid' });
  box.append(grid);
  box.addEventListener('toggle', () => {
    if (!box.open || grid.childElementCount) return;
    grid.append(...x.items.map((it, n) => {
      const img = h('img', { loading: 'lazy', alt: `${it.id} の仕上がり`, src: api.thumbUrl(x.id, n) });
      img.addEventListener('error', () => { img.replaceWith(h('p', { class: 'dim', text: '画像を作れませんでした。' })); });
      return h('button', { type: 'button', class: 'thumb', title: '校正画面で開く', onclick: () => (it.note ? openAt('notes', it.note) : openAt(it.kind === 'index' ? 'index' : 'proof', it.uid)) }, img, h('span', null, it.kind !== 'reply' && sample(it.kind), h('b', { text: it.id }), ` ${(KIND[it.kind] || {}).label || ''}・面${it.sheet}`));
    }));
  });
  return box;
}

export async function renderOutput(open) {
  if (open) openAt = open;
  const mine = ++token, page = $('page'), info = chapterInfo(), ch = S.ch;
  if (!page.querySelector('.output')) replace(page, h('div', { class: 'home output' }, h('h1', { text: `${info.title}の出力確認` }), h('p', { class: 'dim', text: '読み込んでいます。' })));
  let o, list;
  try { [o, list] = await Promise.all([api.output(ch), api.exports(ch)]); } catch (e) { replace(page, h('div', { class: 'home output' }, h('h1', { text: '出力確認' }), h('p', { class: 'badline', text: e.message }), btn('もう一度読み込む', () => renderOutput()))); return; }
  if (mine !== token || S.mode !== 'output') return;
  const included = o.included.map(itemBy).filter(Boolean), canCandidate = !o.blockers.length;
  if (!canCandidate) purpose = 'trial';
  const byKind = Object.keys(KIND).map((k) => [k, included.filter((i) => i.kind === k)]).filter(([, v]) => v.length);
  const num = (label, n, cls) => h('div', { class: `n ${n ? cls || '' : 'is-zero'}` }, h('b', { text: String(n) }), h('span', { text: label }));
  const line = h('div', { class: 'jobline', role: 'status' }), make = btn('ファイルを作る', async () => {
    if (running) return;
    if (!picked.size) { toast('作るファイルを選んでください。', 'warn'); replace(line, h('p', { class: 'badline', text: '作るファイルを選んでください。' })); return; }
    running = true; make.disabled = true;
    try {
      const r = await follow(await api.startExport({ ch, kinds: [...picked], purpose }), (j) => progress(line, j));
      running = false;
      await renderOutput();
      const box = $('page').querySelector('.jobline');
      if (box) replace(box, h('p', { class: 'okline', text: `${(r.files || []).length}個のファイルを作り、読み直して確かめました。下の一覧にあります。` }));
    } catch (e) { running = false; make.disabled = false; replace(line, h('p', { class: 'badline', text: e.message })); }
  }, 'btn primary');
  const radio = (value, label, note, disabled) => h('label', { class: disabled ? 'opt is-off' : 'opt' }, h('input', { type: 'radio', name: 'purpose', value, checked: purpose === value, disabled, onchange: () => { purpose = value; } }), h('span', null, h('b', { text: label }), h('span', { class: 'dim', text: note })));
  replace(page, h('div', { class: 'home output' },
    h('h1', { text: `${info.title}の出力確認` }),
    h('div', { class: 'nums' }, num('PDFか別紙に出る', included.length), num('返信', o.replies ? o.replies.length : 0), num('採用済みだが出ない', o.excluded.length, 'bad'), num('未判定', o.open.pending, 'warn'), num('保留', o.open.held, 'warn'), num('終わっていない朱書き', o.open.notes, 'warn')),
    h('div', { class: 'cols' },
      h('div', { class: 'stack' },
        o.excluded.length > 0 && h('section', { class: 'card' }, h('h2', { text: '採用済みだが、このままでは出ない項目' }), h('ul', { class: 'plain' }, o.excluded.map((x) => h('li', null, h('b', { text: x.id }), h('span', { text: x.text }), h('span', { class: 'right' }, btn('開く', () => { const i = itemBy(x.uid); openAt(i && i.kind === 'index' ? 'index' : 'proof', x.uid); }), x.reasons.length === 1 && x.reasons[0] === 'position' && btn('別紙だけに出す', () => toSheetOnly(x.uid))))))),
        h('section', { class: 'card' }, h('h2', { text: '出る項目' }), byKind.length || (o.replies || []).length ? null : h('p', { class: 'dim', text: '採用して位置を確認した項目が、ここに並びます。' }),
          byKind.map(([k, v]) => h('div', { class: 'ids' }, h('span', { class: `kind k-${k}` }, sample(k), `${KIND[k].label} ${v.length}`), h('span', null, v.map((i) => h('button', { type: 'button', class: 'link', text: `${i.id}${i.decision.route === 'word' ? '（別紙）' : ''}`, onclick: () => openAt(k === 'index' ? 'index' : 'proof', i.uid) }))))),
          (o.replies || []).length > 0 && h('div', { class: 'ids' }, h('span', { class: 'kind k-query' }, sample('query'), `返信 ${o.replies.length}`), h('span', null, o.replies.map((uid) => h('button', { type: 'button', class: 'link', text: `朱${uid}`, onclick: () => openAt('notes', uid) })))))),
      h('section', { class: 'card make' }, h('h2', { text: '作るファイル' }),
        FILES.map(([k, label, note]) => { const c = h('input', { type: 'checkbox', checked: picked.has(k), onchange: () => { if (c.checked) picked.add(k); else picked.delete(k); } }); return h('label', { class: 'opt' }, c, h('span', null, h('b', { text: label }), h('span', { class: 'dim', text: note }))); }),
        h('h2', { text: '用途' }), radio('trial', '確認用', '「返送不可」の表示が入ります。'), radio('candidate', '返送候補', canCandidate ? '編集部に返せる形です。未判定や保留が残っていないかは、上の件数で確かめてください。' : '下の点が片づくと選べます。', !canCandidate),
        o.blockers.length > 0 && h('ul', { class: 'plain why' }, o.blockers.map((b) => h('li', { text: b.message }))),
        make, line)),
    h('section', { class: 'card' }, h('h2', { text: 'これまでに作ったファイル' }), !list.length && h('p', { class: 'dim', text: 'まだありません。' }),
      list.map((x) => h('article', { class: `file${x.state === 'ok' ? '' : ' is-bad'}` }, h('header', null, h('b', { text: x.label }), h('span', { class: 'path', text: x.name }), h('span', { class: 'dim', text: dateTime(x.ts) }),
        x.changed && h('span', { class: 'bad', text: '検査のあとで変更されています' }),
        h('span', { class: 'right' }, x.exists ? [btn('フォルダーで表示', async () => { try { await api.reveal(x.id); } catch (e) { toast(e.message, 'error'); } }), h('a', { class: 'btn', href: api.fileUrl(x.id), text: '保存', download: x.name })] : x.state === 'ok' && h('span', { class: 'dim', text: 'ファイルは移動されたか、削除されています' }))), checksOf(x), thumbs(x))))));
}
