/* hash 路由：#/home #/projects #/search #/chat/{sid} #/review #/todos
   #/experts/{user_id}（专家主页） #/projects/{project_id}（项目详情）
   #/cards/new?gap=...（补卡承载页）。 */

import * as home from './pages/home.js';
import * as search from './pages/search.js';
import * as chat from './pages/chat.js';
import * as cards from './pages/cards.js';
import * as experts from './pages/experts.js';
import * as projects from './pages/projects.js';
import * as review from './pages/review.js';
import * as todos from './pages/todos.js';

const routes = { home, search, chat, cards, experts, projects, review, todos };
let currentDestroy = null;
let started = false;

function parseHash() {
  const raw = (location.hash || '').replace(/^#\/?/, '');
  const [pathPart, queryPart] = raw.split('?');
  const path = pathPart.split('/').filter(Boolean).map(decodeURIComponent);
  const query = {};
  new URLSearchParams(queryPart || '').forEach((v, k) => { query[k] = v; });
  return { name: path[0] || 'home', path, query };
}

function redirectLegacyExperts(r) {
  if (r.name !== 'experts') return false;
  // 专家地图不再占主导航：旧的 #/experts 收口到经验查询的专家视图；
  // 具体专家主页仍走 #/experts/{user_id}，避免书签失效。
  // 带具体用户路径的专家主页正常渲染（含 #/experts/me）
  if (r.path[1]) return false;
  const uid = r.query.user || '';
  if (uid) {
    const p = new URLSearchParams();
    if (r.query.request) p.set('request', '1');
    location.replace(`#/experts/${encodeURIComponent(uid)}${p.toString() ? '?' + p.toString() : ''}`);
    return true;
  }
  if (r.query.self) { location.replace('#/experts/me'); return true; }
  const q = new URLSearchParams(r.query);
  q.set('view', 'experts');
  location.replace('#/search?' + q.toString());
  return true;
}

function handle() {
  const r = parseHash();
  if (!routes[r.name]) { location.replace('#/home'); return; }
  if (redirectLegacyExperts(r)) return;
  if (typeof currentDestroy === 'function') {
    try { currentDestroy(); } catch (e) { /* ignore */ }
  }
  currentDestroy = null;

  const page = routes[r.name];
  document.querySelectorAll('.tab').forEach((t) => {
    t.classList.toggle('active', t.dataset.route === r.name);
  });
  const root = document.getElementById('app');
  root.innerHTML = '';
  const destroy = page.render(root, r);
  if (typeof destroy === 'function') currentDestroy = destroy;
}

export function startRouter() {
  if (started) return;
  started = true;
  window.addEventListener('hashchange', handle);
  if (!location.hash || location.hash === '#') location.replace('#/home');
  else handle();
}

/** 设置保存后重渲染当前页（工号可能变化） */
export function rerender() {
  handle();
}
