// Output check: what will be exported, what is left out and why.
import { h, $, replace } from './dom.js';
export function renderOutput() { replace($('page'), h('div', { class: 'home' }, h('h1', { text: '出力確認' }), h('p', { text: 'この画面は準備中です。' }))); }
