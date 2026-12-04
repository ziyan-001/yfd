/* Markdown 渲染：marked + DOMPurify 防 XSS + 图片资产路径归一 + 引用角标。 */

import { esc } from './dom.js';

/** 相对图片路径 → /assets/ */
export function assetUrl(p) {
  if (!p) return '';
  if (/^https?:\/\//i.test(p) || p.startsWith('data:')) return p;
  if (p.startsWith('/assets/')) return p;
  if (p.startsWith('/')) return p;
  let x = String(p).replace(/\\/g, '/');
  const i = x.indexOf('assets/');
  if (i >= 0) x = x.slice(i + 'assets/'.length);
  return '/assets/' + x.replace(/^\/+/, '');
}

export function setupMarked() {
  if (typeof marked === 'undefined') return;
  const renderer = new marked.Renderer();
  renderer.image = function ({ href, text }) {
    return `<img src="${assetUrl(href)}" alt="${esc(text)}" loading="lazy">`;
  };
  renderer.link = function ({ href, tokens }) {
    const text = this.parser.parseInline(tokens);
    return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  };
  marked.setOptions({ breaks: true, gfm: true });
  marked.use({ renderer });
}

export function renderMarkdown(md) {
  let html = '';
  try {
    if (typeof marked !== 'undefined') html = marked.parse(md || '');
    else html = '<pre>' + esc(md) + '</pre>';
    if (typeof DOMPurify !== 'undefined') html = DOMPurify.sanitize(html);
  } catch (e) {
    html = '<pre>' + esc(md) + '</pre>';
  }
  return html;
}

function refKey(r) {
  return r && (r.card_id || r.fragment_id || r.id);
}

/**
 * 把正文中的引用标记替换为占位符，等 Markdown 渲染完再落成角标。
 * 兼容 [card_id]、[1]，以及模型偶尔直接输出的 <sup class="cite"> HTML。
 */
export function annotateCitations(answer, references) {
  const idx = new Map();
  (references || []).forEach((r, i) => {
    const key = refKey(r);
    if (key) idx.set(key, i + 1);
  });
  const ph = (key) => (idx.has(key) ? `@@CITE:${key}@@` : '');
  let s = String(answer || '');

  // 已被转义的 &lt;sup data-ref="id"&gt;[n]&lt;/sup&gt;
  s = s.replace(
    /&lt;sup[^]*?data-ref=["']([^"']+)["'][^]*?&gt;\s*\[(\d+)\]\s*&lt;\/sup&gt;/gi,
    (m, id) => ph(id));
  s = s.replace(
    /&lt;span[^]*?class=["'][^"']*cite[^"']*["'][^]*?&gt;\s*\[(\d+)\]\s*&lt;\/span&gt;/gi,
    (m, n) => ph(refKey((references || [])[Number(n) - 1])));
  // 原始 <sup data-ref="id">[n]</sup> / <span class="cite">[n]</span>
  s = s.replace(
    /<sup[^>]*data-ref=["']([^"']+)["'][^>]*>\s*\[(\d+)\]\s*<\/sup>/gi,
    (m, id) => ph(id));
  s = s.replace(
    /<span[^>]*class=["'][^"']*cite[^"']*["'][^>]*>\s*\[(\d+)\]\s*<\/span>/gi,
    (m, n) => ph(refKey((references || [])[Number(n) - 1])));

  s = s.replace(/\[([A-Za-z0-9_\-]+)\]/g, (m, id) => ph(id));
  s = s.replace(/\[(\d+)\]/g, (m, n) => ph(refKey((references || [])[Number(n) - 1])));
  return s;
}

/** 渲染 Markdown 并标注引用 */
export function renderAnswer(answer, references) {
  const idx = new Map();
  (references || []).forEach((r, i) => {
    const key = refKey(r);
    if (key) idx.set(key, i + 1);
  });
  const html = renderMarkdown(annotateCitations(answer || '', references));
  return html.replace(/@@CITE:([A-Za-z0-9_\-]+)@@/g, (m, id) => {
    const n = idx.get(id);
    return n ? `<sup class="cite" data-ref="${esc(id)}">[${n}]</sup>` : '';
  });
}

export function highlightWithin(el) {
  if (typeof hljs === 'undefined' || !el) return;
  el.querySelectorAll('pre code').forEach((b) => {
    try { hljs.highlightElement(b); } catch (e) { /* ignore */ }
  });
}
