// Home: one line per chapter, and the tools.
import { h, $, replace } from './dom.js';
import { api } from './api.js';
import { S } from './store.js';
import { dateTime } from './labels.js';
import { pickFile, importFile, settleConflicts, bulkAccept } from './importer.js';
import { sheetMapDialog } from './sheetmap.js';
import { backupNow, restoreDialog, settingsDialog, diagnosticsDialog, quit, indexTarget } from './tools.js';

let actions = {}, timer = 0;
const btn = (text, onclick, cls = 'btn') => h('button', { type: 'button', class: cls, text, onclick });

function chapterRows(c) {
  const src = c.sources || {}, ok = src.marked && src.clean, i = c.counts.items, n = c.counts.notes, p = c.counts.position, x = c.counts.index, [lo, hi] = indexTarget(), rate = Number(x.per_page || 0);
  const num = (v, cls) => h('td', { class: `num ${v ? cls || '' : 'is-zero'}`, text: String(v) });
  const unplaced = p.missing + p.ambiguous + p.proposed + p.stale, reg = c.ready.registration, matched = reg.total ? `${reg.done}／${reg.total}面を照合` : '';
  const warnings = [...(c.warnings || []), ...(c.counts.conflicts ? [{ code: 'conflicts', message: `取り込みで内容が食い違った候補が${c.counts.conflicts}件あります。` }] : [])];
  const span = 15, go = (text, mode, cls = 'btn') => h('button', { type: 'button', class: cls, text, 'aria-label': `${c.title}の${text}を開く`, onclick: () => actions.open(c.ch, mode) });
  return [h('tr', { class: ok ? 'ch' : 'ch is-empty' },
    h('th', { scope: 'row' }, h('b', { text: c.title }), ok ? h('button', { type: 'button', class: 'link small', title: '校閲入りと清刷りの面の対応、印刷頁を確かめる', 'aria-label': `${c.title}の面の対応`, text: `${matched}${reg.weak ? `（弱い${reg.weak}面）` : ''}`, onclick: async () => { if (await sheetMapDialog(c.ch, c.title)) await actions.reload(); } }) : h('span', { class: 'dim small', text: 'PDFがそろっていません' })),
    h('td', { class: 'go' }, ok && [go('校正', 'proof', 'btn primary'), go('朱書き', 'notes'), go('索引', 'index'), go('出力', 'output'),
      i.pending + x.pending > 0 && h('button', { type: 'button', class: 'btn', text: 'まとめて採用', 'aria-label': `${c.title}の候補をまとめて採用`, onclick: async () => { if (await bulkAccept(c.ch, c.title)) await actions.reload(); } })]),
    num(i.pending, 'todo'), num(i.held, 'todo'), num(i.accepted), num(i.rejected), num(n.open, 'todo'), num(n.needs_reply, 'todo'), num(unplaced, 'todo'),
    h('td', { class: 'num', title: `見出し語 ${x.accepted}件、対象 ${x.pages}頁、マーク ${x.marks}か所` }, rate.toFixed(2), h('span', { class: 'dim small', text: x.pages ? (rate < lo ? `目安${lo}〜${hi}より少ない` : rate > hi ? `目安${lo}〜${hi}より多い` : '目安の範囲') : '' })), num(x.marks),
    h('td', { class: `num out${c.counts.exportable ? '' : ' is-zero'}`, text: String(c.counts.exportable) }), num(c.counts.blocked, 'bad'),
    h('td', { class: 'dim', text: c.last_saved ? dateTime(c.last_saved) : '—' }),
    h('td', { class: 'files' }, ['marked', 'clean'].map((r) => h('span', { class: 'path', title: src[r] ? src[r].name : '', text: src[r] ? `${r === 'marked' ? '校閲入り' : '清刷り'}　${src[r].name}（${src[r].sheets}面）` : `${r === 'marked' ? '校閲入り' : '清刷り'}　未登録` })))),
  ...warnings.map((w) => h('tr', { class: 'note' }, h('td', { colspan: String(span) }, h('p', { class: 'warnline' }, `${c.title}　${w.message}`, w.code === 'conflicts' && h('button', { type: 'button', class: 'link', text: '内容を比べる', onclick: async () => { if (await settleConflicts(c.ch)) await actions.reload(); } })))))];
}

async function take(file) { if (await importFile(file)) await actions.reload(); }

export function renderHome(a) {
  if (a) actions = a;
  clearTimeout(timer);
  const ws = S.state.workspace, prod = ws.kind === 'production', jobs = (S.state.jobs || []).filter((j) => j.state === 'running');
  const group = (text, n) => h('th', { colspan: String(n), scope: 'colgroup', text }), col = (text) => h('th', { scope: 'col', text });
  replace($('page'), h('div', { class: 'home wide' },
    h('p', { class: `banner ${prod ? 'is-production' : 'is-test'}` }, h('strong', { text: prod ? '本番' : ws.kind === 'demo' ? '見本' : '試験' }), prod ? 'ここでの判定は返送用の記録になります。' : '試験用の作業領域です。ここでの判定は本番の記録に入らず、返送用のファイルも作れません。'),
    h('div', { class: 'tools' }, btn('候補を取り込む', () => pickFile(take)), btn('バックアップ', backupNow), btn('復元', async () => { if (await restoreDialog()) await actions.reload(); }), btn('設定', async () => { await settingsDialog(); renderHome(); }), btn('診断', diagnosticsDialog), btn('終了', quit)),
    jobs.map((j) => h('p', { class: 'jobline', role: 'status', text: `${(S.state.chapters.find((c) => c.ch === j.ch) || {}).title || ''}　${j.message || '処理しています'}${j.total ? `　${j.done}／${j.total}` : ''}` })),
    h('div', { class: 'scroll-x' }, h('table', { class: 'chapters' },
      h('thead', null, h('tr', null, h('th', { colspan: '2' }), group('候補の判定', 4), group('朱書き', 2), group('位置', 1), group('索引', 2), group('出力', 2), h('th', { colspan: '2' })),
        h('tr', null, col('章'), col('開く'), col('未判定'), col('保留'), col('採用'), col('却下'), col('未確認'), col('要回答'), col('未確認'), col('語／頁'), col('マーク'), col('出せる'), col('出せない採用'), col('最終保存'), col('元のファイル'))),
      h('tbody', null, S.state.chapters.map(chapterRows)))),
    h('p', { class: 'dim small', text: '「採用」は判定が済んだ数、「出せる」はそのうち位置の確認まで済み、ファイルに出力できる数です。' })));
  if (jobs.length) timer = setTimeout(async () => { if (S.mode !== 'home' || document.querySelector('dialog[open]')) return; try { S.state = await api.state(); } catch { return; } if (S.mode === 'home') renderHome(); }, 1500);
}

/** Files dropped on the home page are candidates; anywhere else a drop does nothing. */
export function initDrop() {
  for (const t of ['dragover', 'drop']) {
    window.addEventListener(t, (e) => {
      if (!e.dataTransfer || ![...e.dataTransfer.types].includes('Files')) return;
      e.preventDefault();
      if (t === 'drop' && S.mode === 'home' && !document.querySelector('dialog[open]') && e.dataTransfer.files[0]) take(e.dataTransfer.files[0]);
    });
  }
}
