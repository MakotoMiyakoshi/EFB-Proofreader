// Backups, settings, diagnostics and quitting.
import { h, $, replace } from './dom.js';
import { api } from './api.js';
import { S } from './store.js';
import { dialog, toast } from './dialog.js';
import { dateTime } from './labels.js';

const CLOSE = [{ label: '閉じる', value: null, primary: true }];
const failed = (title, e) => dialog({ title, body: h('p', { text: e.message }), actions: CLOSE });
const size = (b) => (b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1e3))} KB`);
const WHY = { manual: '手動', bulk: 'まとめて採用の前', sift: '朱書きの選り分けの前', auto: '自動', import: '取り込みの前', export: '出力の前', restore: '復元の前', exit: '終了時', migrate: '更新の前' };

export async function backupNow() {
  try { const r = await api.backup(); await dialog({ title: 'バックアップしました', body: [h('p', { class: 'path', text: r.name }), h('p', { class: 'dim path', text: r.folder })], actions: CLOSE }); } catch (e) { await failed('バックアップできませんでした', e); }
}

/** Resolves to true when a backup was put in place (the page then has to load everything again). */
export async function restoreDialog() {
  let list;
  try { list = await api.backups(); } catch (e) { await failed('バックアップを読めませんでした', e); return false; }
  if (!list.backups.length) { await dialog({ title: '復元', body: h('p', { text: 'バックアップはまだありません。' }), actions: CLOSE }); return false; }
  const name = `b${Date.now()}`, rows = list.backups.map((b, i) => h('tr', null, h('td', null, h('label', null, h('input', { type: 'radio', name, value: b.name, checked: i === 0 }), ` ${dateTime(b.at)}`)), h('td', { text: WHY[b.reason] || b.reason }), h('td', { text: size(b.bytes) })));
  const table = h('table', { class: 'lines' }, h('thead', null, h('tr', null, ['日時', 'きっかけ', '大きさ'].map((t) => h('th', { text: t })))), h('tbody', null, rows));
  if (await dialog({ title: 'どのバックアップに戻しますか', wide: true, body: [h('div', { class: 'scroll' }, table), h('p', { class: 'dim path', text: list.folder })], actions: [{ label: 'やめる', value: false }, { label: '中身を確かめる', value: true, primary: true }] }) !== true) return false;
  const chosen = table.querySelector('input:checked').value;
  let info;
  try { info = await api.restoreCheck(chosen); } catch (e) { await failed('このバックアップは使えません', e); return false; }
  const ok = await dialog({
    title: 'この内容に戻しますか', body: [h('dl', { class: 'facts' }, [['作成', dateTime(info.created_at)], ['候補', `${info.counts.items}件`], ['判定済み', `${info.decided}件`], ['朱書き', `${info.counts.notes}件`], ['操作の記録', `${info.counts.events}件`]].map(([k, v]) => [h('dt', { text: k }), h('dd', { text: v })])),
      h('p', { text: 'いまの記録は、戻す前に自動でバックアップします。このバックアップより後の判定は、画面からなくなります。' })],
    actions: [{ label: 'やめる', value: false, primary: true }, { label: 'この内容に戻す', value: true, danger: true }],
  });
  if (!ok) return false;
  try { await api.restore(chosen); } catch (e) { await failed('復元できませんでした。いまの記録をそのまま使います', e); return false; }
  toast('バックアップの内容に戻しました。');
  return true;
}

export const indexTarget = () => { const t = (S.state.settings || {}).index_target; return Array.isArray(t) && t.length === 2 ? t : [2, 3]; };
export async function settingsDialog() {
  const now = S.state.settings || {}, [lo, hi] = indexTarget();
  const author = h('input', { type: 'text', value: now.author || '', placeholder: '未設定', maxlength: '60' }), min = h('input', { type: 'text', inputmode: 'decimal', size: '3', value: String(lo) }), max = h('input', { type: 'text', inputmode: 'decimal', size: '3', value: String(hi) });
  const paper = h('select', null, h('option', { value: 'Letter', text: 'Letter' }), h('option', { value: 'A4', text: 'A4' })); paper.value = now.paper || 'Letter';
  const field = (label, note, ...el) => h('div', { class: 'f' }, h('div', { class: 'f-label', text: label }), h('div', { class: 'f-body' }, el, note && h('p', { class: 'dim small', text: note })));
  const ok = await dialog({ title: '設定', body: [field('注釈の名前', 'PDFの注釈とWordの別紙に作成者として出ます。', author), field('索引の目安', '印刷頁あたりの見出し語の数。密度の表示に使います。', min, ' 〜 ', max), field('Wordの用紙', null, paper)], actions: [{ label: 'やめる', value: false }, { label: '保存', value: true, primary: true }] });
  if (!ok) return;
  const num = (el, old) => { const v = Number(el.value.normalize('NFKC')); return v > 0 && v < 100 ? v : old; }, pair = [num(min, lo), num(max, hi)].sort((a, b) => a - b);
  try { const r = await api.settings({ author: author.value.trim(), index_target: pair, paper: paper.value }); S.state.settings = r.settings; toast('設定を保存しました。'); } catch (e) { await failed('設定を保存できませんでした', e); }
}

export async function diagnosticsDialog() {
  let d;
  try { d = await api.diagnostics(); } catch (e) { await failed('診断できませんでした', e); return; }
  const bad = d.rows.filter((r) => r.ok === false).length;
  await dialog({ title: '診断', wide: true, actions: CLOSE, body: [h('p', { text: bad ? `確かめたほうがよい点が${bad}件あります。` : '問題は見つかりませんでした。' }), h('div', { class: 'scroll' }, h('table', { class: 'lines' }, h('tbody', null, d.rows.map((r) => h('tr', { class: r.ok === false ? 'bad' : null }, h('th', { text: r.name }), h('td', { text: r.ok === false ? '要確認' : r.ok ? '良好' : '' }), h('td', { text: r.value })))))), h('p', { class: 'dim path', text: `記録：${d.log}` })] });
}

export async function quit() {
  const unsent = S.drafts.size + S.noteDrafts.size;
  const ok = await dialog({ title: '終了しますか', body: h('p', { text: unsent ? `まだ送っていない入力が${unsent}件あります。終了すると消えます。` : '判定はすべて保存されています。次に開くと、同じ所から続けられます。' }), actions: [{ label: '続ける', value: false }, { label: '終了する', value: true, primary: !unsent, danger: !!unsent }] });
  if (!ok) return;
  S.drafts.clear(); S.noteDrafts.clear();
  try { await api.shutdown(); } catch { /* the server may close the line before it has answered */ }
  document.body.dataset.mode = 'closed';
  $('top').hidden = true; $('work').hidden = true; $('page').hidden = false;
  replace($('page'), h('div', { class: 'fatal' }, h('h1', { text: '終了しました' }), h('p', { text: 'このタブを閉じてください。次は起動ファイルから開いてください。' })));
}
