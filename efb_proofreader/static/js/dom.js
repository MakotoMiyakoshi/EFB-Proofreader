// Small DOM helpers. All text goes through textContent; there is no HTML parsing anywhere in the UI.
const SVG_NS = 'http://www.w3.org/2000/svg';

function apply(el, props) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'text') el.textContent = value;
    else if (key === 'dataset') Object.assign(el.dataset, value);
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key === 'value' || key === 'checked' || key === 'disabled' || key === 'hidden') el[key] = value;
    else if (key === 'style') throw new Error('inline style is not allowed');
    else el.setAttribute(key, value === true ? '' : value);
  }
}

function append(el, kids) {
  for (const kid of kids.flat(Infinity)) {
    if (kid === undefined || kid === null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

/** Create an HTML element: h('p', {class: 'x', text: '...'}, child, ...) */
export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  apply(el, props);
  return append(el, kids);
}

/** Create an SVG element. */
export function s(tag, props, ...kids) {
  const el = document.createElementNS(SVG_NS, tag);
  apply(el, props);
  return append(el, kids);
}

export const $ = (id) => document.getElementById(id);

const label = (b) => b.id || `${b.getAttribute('aria-label') || ''}|${b.textContent.replace(/[0-9０-９]+/g, '')}`;
/** New content for an element. A button or list that had the keyboard focus gets it back when it is still there. */
export function replace(el, ...kids) {
  const a = document.activeElement, had = a && a !== el && el.contains(a) && a.matches('button, select, summary, input[type=checkbox], input[type=radio]') ? [a.tagName, label(a)] : null;
  el.replaceChildren();
  append(el, kids);
  if (had) [...el.querySelectorAll(had[0].toLowerCase())].find((b) => !b.disabled && label(b) === had[1])?.focus({ preventScroll: true });
  return el;
}

/** A button that shows its key next to the label. */
export function keyButton(label, key, props = {}) {
  return h('button', { type: 'button', ...props }, h('span', { text: label }), key && h('kbd', { text: key }));
}

export function debounce(fn, ms) {
  let timer = 0;
  const run = (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), ms); };
  run.cancel = () => clearTimeout(timer);
  return run;
}
