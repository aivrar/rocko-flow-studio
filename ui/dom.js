// Tiny DOM helpers. Text always goes through textContent, never markup parsing.
const SVG_NS = 'http://www.w3.org/2000/svg';

function apply(node, props, children) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'text') node.textContent = String(value);
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export const h = (tag, props, ...children) => apply(document.createElement(tag), props, children);
export const s = (tag, props, ...children) => apply(document.createElementNS(SVG_NS, tag), props, children);
export const $ = (id) => document.getElementById(id);

export function clip(text, max) {
  const value = Array.from(String(text ?? ''));
  return value.length > max ? `${value.slice(0, max - 1).join('')}…` : value.join('');
}

export function duration(ms) {
  const total = Math.round((ms || 0) / 1000);
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m ${String(total % 60).padStart(2, '0')}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`;
}
