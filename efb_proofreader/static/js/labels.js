// Every state has a word and a mark of its own; colour only repeats what they say.
export const KIND = {
  replace: { label: '置換', shape: 'strike-caret' }, delete: { label: '削除', shape: 'strike' }, insert: { label: '挿入', shape: 'caret' },
  underline: { label: '下線', shape: 'underline' },
  equation: { label: '数式', shape: 'frame' }, query: { label: '照会', shape: 'wave' }, index: { label: '索引', shape: 'box' }, reply: { label: '返信', shape: 'wave' },
};
export const STATUS = {
  pending: { label: '未判定', mark: '未' }, accepted: { label: '採用', mark: '採' }, rejected: { label: '却下', mark: '却' }, held: { label: '保留', mark: '保' },
};
export const NOTE_STATUS = {
  open: { label: '未確認', mark: '未' }, agreed: { label: '了解', mark: '了' }, needs_reply: { label: '要回答', mark: '要' },
  replied: { label: '回答済', mark: '済' }, reference: { label: '参考', mark: '参' }, held: { label: '保留', mark: '保' },
  rejected: { label: '却下', mark: '却' }, // no remark: out of the list, the page and the counts, until it is put back
};
export const POSITION = {
  missing: { label: '位置なし', help: '紙面で文字を選び、P で指定してください。' },
  ambiguous: { label: '位置の確認が必要', drawn: '紙面の印が正しい場所なら V、違うなら正しい箇所を選んで P を押してください。', help: '同じ語が複数あります。紙面で正しい箇所を選び、P で指定してください。' },
  proposed: { label: '仮の位置', help: '紙面の枠が正しければ、採用と同時に確認済になります。' },
  verified: { label: '位置確認済', help: '' },
  stale: { label: '位置の再確認', help: '版が変わりました。紙面で確かめてください。' },
};
export const PRIORITY = { A: 'A 意味・数値・脱落', B: 'B 用語・照会', C: 'C 表記' };
export const SIDE = { left: '左', right: '右', single: '片頁' };
export const ACTION_DONE = { accept: '採用しました', reject: '却下しました', hold: '保留にしました', edit: '修正を保存しました', reset: '未判定に戻しました' };

export const clock = (iso) => {
  const d = iso ? new Date(iso) : null;
  return d && !Number.isNaN(d.getTime()) ? d.toLocaleTimeString('ja-JP', { hour: '2-digit', minute: '2-digit' }) : '';
};
export const dateTime = (iso) => {
  const d = iso ? new Date(iso) : null;
  return d && !Number.isNaN(d.getTime()) ? d.toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
};
