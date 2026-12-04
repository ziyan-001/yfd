/* 应用入口：主题 / 全局动作 / 能力探测 / 路由启动。 */

import { state, loadHealth, loadSettings } from './store.js';
import { $, esc, toast } from './utils/dom.js';
import { setupMarked } from './utils/markdown.js';
import { startRouter, rerender } from './router.js';
import { bindDrawer, openDetail, closeDetail } from './components/drawer.js';
import { bindSettings, openSettings } from './components/settings.js';
import { bindReviewEntry } from './components/reviewEntry.js';
import { openReport } from './components/reportDrawer.js';
import { bindNotifications, refreshNotifyCount, startNotifyPolling } from './components/notifications.js';
import { api } from './api.js';

function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const light = $('hljs-light');
  const dark = $('hljs-dark');
  if (light) light.disabled = (theme === 'dark');
  if (dark) dark.disabled = (theme !== 'dark');
  const btn = $('theme-toggle');
  if (btn) btn.textContent = theme === 'dark' ? '☀️' : '🌙';
  localStorage.setItem('kb_theme', theme);
}

function bindTheme() {
  $('theme-toggle').onclick = () => {
    const cur = document.documentElement.getAttribute('data-theme');
    applyTheme(cur === 'dark' ? 'light' : 'dark');
  };
}

/** 全局点击委托：卡片 / 日报 / 跳转 / 证据 / 设置 */
function bindGlobalActions() {
  document.addEventListener('click', (e) => {
    const ask = e.target.closest('[data-ask-card]');
    if (ask) {
      closeDetail();
      location.hash = '#/chat?card=' + encodeURIComponent(ask.dataset.askCard);
      return;
    }
    // 卡片内的贡献人 / 项目链接优先导航，不触发打开卡片详情
    if (e.target.closest('[data-project], [data-contributor]')) return;
    const openCard = e.target.closest('[data-open-card]');
    if (openCard) { openDetail(openCard.dataset.openCard); return; }

    const report = e.target.closest('[data-open-report]');
    if (report) { openReport(report.dataset.openReport); return; }

    const go = e.target.closest('[data-go]');
    if (go) { location.hash = go.dataset.go; return; }

    const settings = e.target.closest('[data-open-settings]');
    if (settings) { openSettings(); return; }

    const evidence = e.target.closest('[data-evidence]');
    if (evidence) {
      const line = evidence.closest('.exp-line');
      const box = line && line.querySelector('.exp-evidence');
      if (box) box.classList.toggle('hidden');
    }
  });
}

let routerStarted = false;

function startApp() {
  if (!routerStarted) { routerStarted = true; startRouter(); }
  else rerender();
}

function cachedUser() {
  try { return JSON.parse(localStorage.getItem('kb_user') || 'null'); } catch (e) { return null; }
}

function showLogin(errorMsg) {
  const overlay = $('login-overlay');
  if (!overlay) return;
  overlay.classList.remove('hidden');
  overlay.innerHTML = `<div class="login-card">
    <div class="login-brand">🧠 知识库</div>
    <p class="muted">用工号 + 姓名 + 密码登录。初始密码统一为 <b>123456</b>。</p>
    <form id="login-form">
      <label>工号<input id="login-uid" placeholder="如 emp_001" autocomplete="username" required /></label>
      <label>姓名<input id="login-name" placeholder="如 张三" autocomplete="name" required /></label>
      <label>密码<input id="login-pwd" type="password" placeholder="初始密码 123456" autocomplete="current-password" required /></label>
      <div id="login-error" class="login-error">${esc(errorMsg || '')}</div>
      <button class="primary-btn login-submit" type="submit">登录</button>
    </form>
    <p class="muted login-tip">示例账号：emp_001 / 张三 / 123456</p>
  </div>`;

  const form = $('login-form');
  form.onsubmit = async (e) => {
    e.preventDefault();
    const btn = form.querySelector('button');
    btn.disabled = true;
    try {
      const res = await api('/api/auth/login', {
        method: 'POST',
        body: JSON.stringify({
          user_id: $('login-uid').value.trim(),
          name: $('login-name').value.trim(),
          password: $('login-pwd').value,
        }),
      });
      localStorage.setItem('kb_user', JSON.stringify(res.user));
      overlay.classList.add('hidden');
      await loadSettings();
      await loadHealth();
      refreshNotifyCount();
      startNotifyPolling();
      toast('欢迎，' + (res.user.name || '同事'));
      startApp();
    } catch (err) {
      $('login-error').textContent = err.message || '登录失败';
      btn.disabled = false;
    }
  };
  setTimeout(() => $('login-uid') && $('login-uid').focus(), 50);
}

async function bootApp() {
  await loadSettings();
  await loadHealth();
  const cached = cachedUser();
  if (!state.callerId || !cached || cached.user_id !== state.callerId) {
    if (cached && cached.user_id !== state.callerId) localStorage.removeItem('kb_user');
    showLogin();
    return;
  }
  refreshNotifyCount();
  startNotifyPolling();
  startApp();
}

function init() {
  applyTheme(localStorage.getItem('kb_theme') || 'light');
  setupMarked();
  bindTheme();
  bindDrawer();
  bindSettings();
  bindReviewEntry();
  bindNotifications();
  bindGlobalActions();

  $('capability-pill').onclick = openSettings;

  window.addEventListener('kb:settings', () => {
    toast('配置已更新，正在刷新当前页');
    rerender();
  });

  bootApp().catch(() => showLogin('初始化失败，请重新登录'));
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
else init();

export { state };
