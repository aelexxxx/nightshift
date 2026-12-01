// dom.js – Baukasten für Programme der Werkstatt (Zander docs/BAUKASTEN.md). Unverändert kopieren.
// h(tag, attrs?, ...kinder): attrs ist ein einfaches Objekt und darf fehlen: h('p', 'Text') und h('div', [a, b])
// sind erlaubt. Strings werden Textknoten, nie HTML.
const URL_ATTRS = new Set(['href', 'src', 'action', 'formaction', 'poster']);
const VERBOTEN = new Set(['innerhtml', 'outerhtml', 'srcdoc', 'srcset']);

const istAttrs = (x) => x !== null && typeof x === 'object' && !Array.isArray(x)
  && Object.getPrototypeOf(x) === Object.prototype;

function sicher(url) {
  try {
    const u = new URL(String(url), location.href);
    return ['http:', 'https:', 'mailto:', 'tel:'].includes(u.protocol) ? String(url) : null;
  } catch { return null; }
}

export function h(tag, attrs, ...kinder) {
  if (attrs !== undefined && attrs !== null && !istAttrs(attrs)) { kinder.unshift(attrs); attrs = null; }
  const [name, ...klassen] = String(tag).split('.');
  const [element, id] = (name || 'div').split('#');
  const el = document.createElement(element || 'div');
  if (id) el.id = id;
  for (const k of klassen) el.classList.add(k);
  let wert;
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || VERBOTEN.has(k.toLowerCase())) continue;
    if (k === 'class' || k === 'className') {
      const liste = Array.isArray(v) ? v : typeof v === 'object' ? Object.keys(v).filter((n) => v[n]) : String(v).split(/\s+/);
      for (const n of liste) if (n) el.classList.add(n);
    } else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (/^on/i.test(k)) { if (typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v); }
    else if (k === 'value') wert = v;
    else if (k === 'checked' || k === 'selected') el[k] = Boolean(v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (URL_ATTRS.has(k)) { const u = sicher(v); if (u !== null) el.setAttribute(k, u); }
    else if (v !== false) el.setAttribute(k, v === true ? '' : String(v));
  }
  anhaengen(el, kinder);
  if (wert !== undefined) el.value = wert;
  return el;
}

function anhaengen(el, kinder) {
  for (const k of kinder) {
    if (k === null || k === undefined || k === false || k === true) continue;
    if (Array.isArray(k)) anhaengen(el, k);
    else el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
}

export function mount(el, ...kinder) { el.replaceChildren(); anhaengen(el, kinder); return el; }
export const qs = (sel, root = document) => root.querySelector(sel);
export const qsa = (sel, root = document) => [...root.querySelectorAll(sel)];
export function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
