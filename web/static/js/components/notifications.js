/* 站内消息：铃铛未读数 + 下拉消息列表 + 卡片/日报回链。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { openDetail } from './drawer.js';

const ICONS = {
  extract: '⚡',
  report: '📝',
  recommend: '💡',
  capture: '🖼',
  feishu: '☁️',
  gap_invite: '🤝',
  gap_resolved: '✅',
  stale: '⏳',
  project_access: '🔐',
  expert_request: '🙋',
  info: '🔔',
};

let pollTimer = null;
let lastMaxId = null;

function relTime(ts) {
  if (!ts) return '';
  const diff = Date.now() / 1000 - Number(ts);
  if (diff < 60) return '刚刚';
  if (diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
  if (diff < 86400) return Math.floor(diff / 3600) + ' 小时前';
  return Math.floor(diff / 86400) + ' 天前';
}

export async function refreshNotifyCount() {  const badge = $('notify-badge');
  if (!badge) return;
  if (!state.callerId) { badge.classList.add('hidden'); return; }
  try {
    const d = await api('/api/notifications/count');
    const n = d.unread || 0;
    badge.textContent = n > 99 ? '99+' : String(n);
    badge.classList.toggle('hidden', n === 0);
  } catch (e) {
    badge.classList.add('hidden');
  }
}

export async function loadNotifications() {
  const box = $('notify-list');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = '<p class="muted">登录后可查看消息。</p>';
    return;
  }
  box.innerHTML = '<p class="muted">加载中…</p>';
  try {
    const d = await api('/api/notifications?limit=50');
    const items = d.items || [];
    if (!items.length) {
      box.innerHTML = '<p class="muted">还没有消息。提炼碎片、生成或确认日报后会在这里提醒。</p>';
      return;
    }
    box.innerHTML = items.map((it) => `<div class="notify-item ${it.read ? '' : 'unread'}" data-notify="${it.id}">
      <div class="notify-icon">${ICONS[it.type] || ICONS.info}</div>
      <div class="notify-main">
        <div class="notify-title">${esc(it.title)}</div>
        ${it.body ? `<div class="notify-body">${esc(it.body)}</div>` : ''}
        <div class="notify-time">${esc(relTime(it.created_at))}</div>
      </div>
      ${it.read ? '' : '<span class="notify-dot"></span>'}
    </div>`).join('');
  } catch (e) {
    box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
  }
}

async function markRead(id) {
  try { await api('/api/notifications/' + id + '/read', { method: 'POST' }); } catch (e) { /* ignore */ }
}

function navigateFrom(payload) {
  const p = payload || {};
  if (p.kind === 'gap_invite' && p.gap_id) {
    location.hash = '#/cards/new?gap=' + encodeURIComponent(p.gap_id) + '&from=invite';
    return;
  }
  if (p.kind === 'gap_resolved' && p.card_id) {
    location.hash = '#/search?card_id=' + encodeURIComponent(p.card_id);
    return;
  }
  if (p.kind === 'card' && p.card_id) { openDetail(p.card_id); return; }
  if (p.kind === 'report' && p.report_id) {
    location.hash = '#/review?report=' + encodeURIComponent(p.report_id);
    return;
  }
  if (p.kind === 'fragment') { location.hash = '#/review?view=timeline'; }
  if (p.kind === 'project_access' && p.project_id) {
    if (p.status === 'pending') {
      location.hash = '#/projects/' + encodeURIComponent(p.project_id) + '?tab=access';
    } else if (p.status === 'approved') {
      location.hash = '#/projects/' + encodeURIComponent(p.project_id);
    } else {
      location.hash = '#/projects';
    }
    return;
  }
  if (p.kind === 'expert_request') { location.hash = '#/experts/me'; }
}

export function bindNotifications() {
  const btn = $('notify-btn');
  const panel = $('notify-panel');
  if (!btn || !panel) return;

  btn.onclick = (e) => {
    e.stopPropagation();
    const open = panel.classList.contains('hidden');
    panel.classList.toggle('hidden', !open);
    if (open) loadNotifications();
  };

  panel.addEventListener('click', (e) => e.stopPropagation());
  document.addEventListener('click', () => panel.classList.add('hidden'));

  const readAll = $('notify-read-all');
  if (readAll) {
    readAll.onclick = async () => {
      try {
        await api('/api/notifications/read-all', { method: 'POST' });
        await loadNotifications();
        refreshNotifyCount();
        toast('已全部标记为已读');
      } catch (err) { toast('操作失败：' + err.message, true); }
    };
  }

  $('notify-list').addEventListener('click', async (e) => {
    const item = e.target.closest('[data-notify]');
    if (!item) return;
    const id = item.dataset.notify;
    await markRead(id);
    panel.classList.add('hidden');
    refreshNotifyCount();
    let payload = {};
    try {
      const d = await api('/api/notifications?limit=200');
      const hit = (d.items || []).find((x) => String(x.id) === String(id));
      payload = (hit && hit.payload) || {};
    } catch (err) { /* ignore */ }
    navigateFrom(payload);
  });

  window.addEventListener('kb:notify', () => {
    refreshNotifyCount();
    if (!panel.classList.contains('hidden')) loadNotifications();
  });
}

/** 页面提醒：轮询新消息，未读数变化时弹出 toast（定时日报发送后可见）。 */
export function startNotifyPolling(intervalMs = 60000) {
  if (pollTimer) return;
  const tick = async () => {
    if (!state.callerId) return;
    try {
      const d = await api('/api/notifications?limit=5');
      const items = d.items || [];
      const maxId = items.reduce((m, it) => Math.max(m, Number(it.id) || 0), 0);
      const unread = d.unread || 0;
      const badge = $('notify-badge');
      if (badge) {
        badge.textContent = unread > 99 ? '99+' : String(unread);
        badge.classList.toggle('hidden', unread === 0);
      }
      if (lastMaxId !== null && maxId > lastMaxId && unread > 0) {
        const newest = items.find((it) => !it.read && Number(it.id) > lastMaxId) || items[0];
        if (newest && !newest.read) {
          toast('🔔 ' + newest.title + (newest.body ? '：' + newest.body : ''));
          window.dispatchEvent(new Event('kb:notify'));
        }
      }
      lastMaxId = maxId;
    } catch (e) { /* 轮询失败静默 */ }
  };
  tick();
  pollTimer = setInterval(tick, intervalMs);
}
