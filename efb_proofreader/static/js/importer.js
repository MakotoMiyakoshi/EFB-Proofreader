// Bringing in correction candidates: look first, then commit; differences to stored candidates are settled one by one.
import { h, replace } from './dom.js';
import { api } from './api.js';
import { dialog, toast } from './dialog.js';
import { follow, progress } from './jobs.js';
import { diffChars } from './diff.js';
import { KIND } from './labels.js';

const count = (label, n, cls) => h('div', { class: `n ${n ? cls || '' : 'is-zero'}` }, h('b', { text: String(n) }), h('span', { text: label }));
const failed = (title, e) => dialog({ title, body: h('p', { text: e.message }), actions: [{ label: '閉じる', value: null, primary: true }] });

export function pickFile(onFile) {
  const input = h('input', { type: 'file', accept: '.jsonl,.ndjson,.json,.txt' });
  input.addEventListener('change', () => { if (input.files[0]) onFile(input.files[0]); });
  input.click();
}

/** Answers given on another decision screen: show what they would do, then take them over. */
async function takeAnswers(file, p) {
  const c = p.counts, n = c.accept + c.reject + c.hold;
  const ok = await dialog({
    title: `${p.chapter}　採否画面の答えの取り込み`, wide: true,
    body: [h('p', { class: 'where', text: file.name }),
      h('div', { class: 'nums' }, count('採用', c.accept), count('うち文言を直して採用', c.modified), count('却下', c.reject), count('保留', c.hold), count('ここと同じ答え', c.same), count('まだ答えていない', c.pending), count('取り込まない答え', c.left, 'warn')),
      c.unplaced > 0 && h('p', { text: `採用のうち${c.unplaced}件は、紙面の位置をあとで確かめてください。` }),
      p.left.length > 0 && h('section', null, h('h3', { text: '取り込まない答え' }), h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['ID', '理由'].map((t) => h('th', { scope: 'col', text: t })))),
        h('tbody', null, p.left.slice(0, 300).map((r) => h('tr', null, h('td', { text: r.id || '—' }), h('td', { text: r.message }))))))),
      h('p', { class: 'dim', text: 'ここですでに判定した候補は変えません。取り込む前に自動でバックアップします。' })],
    actions: [{ label: n ? 'やめる' : '閉じる', value: false }, ...(n ? [{ label: `${n}件の答えを取り込む`, value: true, primary: true }] : [])],
  });
  if (!ok) return false;
  toast(`${n}件を取り込んでいます。数十秒かかることがあります。`, 'warn');
  try { const r = await api.importCommit(p.token, false); toast(`${r.answers}件の答えを取り込みました。${r.left ? `${r.left}件は変更があったため、そのまま残しました。` : ''}`, r.left ? 'warn' : 'info'); } catch (e) { await failed('取り込めませんでした', e); return false; }
  return true;
}

/** Resolves to true when something was added. */
export async function importFile(file) {
  let p;
  try { p = await api.importPreview(file); } catch (e) { await failed('ファイルを読めませんでした', e); return false; }
  if (p.answers) return takeAnswers(file, p);
  const good = p.counts.new + p.counts.same + p.counts.changed, useful = p.counts.new + p.counts.changed;
  const list = (title, rows, text) => rows.length > 0 && h('section', null, h('h3', { text: `${title}（${rows.length}件）` }), h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['行', 'ID', '内容'].map((t) => h('th', { text: t })))),
    h('tbody', null, rows.slice(0, 300).map((r) => h('tr', null, h('td', { text: r.line ?? '' }), h('td', { text: r.id || '—' }), h('td', { text: text(r) }))))), rows.length > 300 && h('p', { class: 'dim', text: `ほか ${rows.length - 300}件` })));
  const choice = await dialog({
    title: '候補の取り込み', wide: true,
    body: [h('p', { class: 'where', text: `${file.name}　${p.lines}行` }),
      h('div', { class: 'nums' }, count('新しい候補', p.counts.new), count('登録済みと同じ', p.counts.same), count('登録済みと内容が違う', p.counts.changed, 'warn'), count('誤りのある行', p.errors.length, 'bad'), count('頁の指定なし', p.counts.without_place, 'warn'), count('別の版', p.counts.other_version, 'warn')),
      Object.keys(p.per_chapter).length > 0 && h('p', { text: `章ごとの件数：${Object.entries(p.per_chapter).map(([c, n]) => `${c} ${n}件`).join('、')}` }),
      p.counts.changed > 0 && h('p', { text: '内容が違う候補は上書きしません。取り込んだあと、一件ずつ選べます。' }),
      list('誤り', p.errors, (r) => (r.messages || []).join(' ')), list('注意', p.warnings, (r) => r.message),
      h('p', { class: 'dim', text: 'すべて未判定で入ります。取り込む前に自動でバックアップします。' })],
    actions: [{ label: 'やめる', value: false }, ...(useful ? [{ label: p.errors.length ? `正しい${good}行だけ取り込む` : `${useful}件を取り込む`, value: true, primary: true }] : [])],
  });
  if (!choice) return false;
  let r;
  try { r = await api.importCommit(p.token, p.errors.length > 0); } catch (e) { await failed('取り込めませんでした', e); return false; }
  if (r.job) {
    const box = h('div', { class: 'jobline' }), closed = dialog({ title: '紙面の位置を探しています', body: [box, h('p', { class: 'dim', text: '閉じても処理は続きます。' })], actions: [{ label: '閉じる', value: null }], id: 'job' });
    await Promise.race([closed, follow(r.job, (j) => progress(box, j)).catch((e) => toast(e.message, 'error'))]);
    closed.close?.();
  }
  toast(`${r.added}件を取り込みました。${r.same ? `同じ内容の${r.same}件は変えていません。` : ''}${r.conflicts ? `食い違いが${r.conflicts}件あります。` : ''}`, r.conflicts ? 'warn' : 'info');
  return true;
}

/** Accept every pending correction, or every index term, that needs no closer look. Resolves to true when something was accepted. */
export async function bulkAccept(ch, title) {
  let p;
  try { p = await api.bulk(ch); } catch (e) { await failed('まとめて採用できませんでした', e); return false; }
  const n = p.ready.length, x = p.index.length;
  const chosen = await dialog({
    title: `${title}　まとめて採用`, wide: true,
    body: [h('div', { class: 'nums' }, count('訂正の候補', n), count('索引の候補', x), count('1件ずつ見る候補', p.single.length, 'warn')),
      h('p', { text: n || x ? '下のボタンで選んだほうだけを、候補のまま採用します。紙面で自動で見つけた位置も、確認済みとして扱います。' : 'まとめて採用できる候補はありません。' }),
      p.single.length > 0 && h('section', null, h('h3', { text: '未判定のまま残す候補' }), h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['ID', '頁', '理由'].map((t) => h('th', { scope: 'col', text: t })))),
        h('tbody', null, p.single.map((r) => h('tr', null, h('td', { text: r.id }), h('td', { text: r.printed || '—' }), h('td', { text: r.why }))))))),
      n + x > 0 && h('p', { class: 'dim', text: '始める前に自動でバックアップします。採用したあとも、1件ずつ判定を変えられます。' })],
    actions: [{ label: n || x ? 'やめる' : '閉じる', value: null }, ...(x ? [{ label: `索引${x}件を採用する`, value: p.index, primary: !n }] : []), ...(n ? [{ label: `訂正${n}件を採用する`, value: p.ready, primary: true }] : [])],
  });
  if (!chosen) return false;
  toast(`${chosen.length}件を採用しています。数十秒かかることがあります。`, 'warn');
  try { const r = await api.bulkAccept(ch, chosen); toast(`${r.accepted}件を採用しました。${r.left ? `${r.left}件は変更があったため、そのまま残しました。` : ''}`, r.left ? 'warn' : 'info'); } catch (e) { await failed('まとめて採用できませんでした', e); }
  return true;
}

const FIELDS = [['kind', '種別'], ['printed', '印刷頁'], ['quote', '現行'], ['before', '直前'], ['after', '直後'], ['target', '訂正案'], ['english', '原文'], ['reason', '根拠'], ['priority', '重要度']];
const shown = (p, k) => (k === 'kind' ? (KIND[p.kind] || {}).label || p.kind : p[k] === null || p[k] === undefined ? '' : String(p[k]));
function sides(a, b, k) {
  const x = shown(a, k), y = shown(b, k), parts = x === y ? null : diffChars(x, y);
  const cell = (skip, text) => h('td', { class: 'jp' }, parts ? parts.filter((q) => q.op !== skip).map((q) => (q.op === 'same' ? q.text : h(q.op, { text: q.text }))) : h('span', { class: 'ctx', text: text || '—' }));
  return [cell('ins', x), cell('del', y)];
}
/** Go through the open differences of a chapter. Resolves to the number settled. */
export async function settleConflicts(ch) {
  let list, done = 0;
  try { list = await api.conflicts(ch); } catch (e) { await failed('食い違いを読めませんでした', e); return 0; }
  for (const [i, c] of list.entries()) {
    const term = (p) => (p.term ? [p.term.head, p.term.reading, p.term.en].filter(Boolean).join('／') : '');
    const rows = [...FIELDS.filter(([k]) => shown(c.existing, k) || shown(c.incoming, k)).map(([k, l]) => h('tr', { class: shown(c.existing, k) === shown(c.incoming, k) ? 'same' : null }, h('th', { text: l }), sides(c.existing, c.incoming, k))),
      (c.existing.term || c.incoming.term) && h('tr', null, h('th', { text: '索引語' }), h('td', { text: term(c.existing) }), h('td', { text: term(c.incoming) }))];
    const choice = await dialog({
      title: `${c.ext_id}：同じIDで内容が違います（${i + 1}／${list.length}）`, wide: true,
      body: h('table', { class: 'compare' }, h('thead', null, h('tr', null, h('th'), h('th', { text: 'いまの候補' }), h('th', { text: '取り込んだ内容' }))), h('tbody', null, rows)),
      actions: [{ label: 'あとで決める', value: null }, { label: 'いまの候補を残す', value: 'keep' }, { label: '新しい内容に替える（未判定に戻ります）', value: 'use', primary: true }],
    });
    if (!choice) break;
    try { await api.resolveConflict(c.id, choice === 'use'); done += 1; } catch (e) { await failed('保存できませんでした', e); break; }
  }
  return done;
}
