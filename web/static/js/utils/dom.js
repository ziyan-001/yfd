/* DOM / 提示条 / 全局横幅。 */

export const $ = (id) => document.getElementById(id);

export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

let toastTimer;
export function toast(msg, isErr) {
  const t = $('toast');
  if (!t) return;
  t.textContent = msg;
  t.className = 'toast' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), 2600);
}

export function showBanner(msg) {
  const b = $('banner');
  if (!b) return;
  b.textContent = msg;
  b.classList.remove('hidden');
}

export function hideBanner() {
  const b = $('banner');
  if (b) b.classList.add('hidden');
}

export function debounce(fn, ms = 200) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

/** 事件委托：在 root 上按选择器匹配最近祖先 */
export function delegate(root, selector, handler) {
  root.addEventListener('click', (e) => {
    const el = e.target.closest(selector);
    if (el && root.contains(el)) handler(el, e);
  });
}
