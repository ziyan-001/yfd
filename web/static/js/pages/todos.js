/* 待办中心：聚合日报待办，支持勾选完成、截止日期、手动新增与删除。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { esc, toast } from '../utils/dom.js';
import { todayStr } from '../utils/format.js';

let currentStatus = 'open';
let currentSource = '';

function statsHTML(stats) {
  const s = stats || {};
  return `
    <div class="stat"><b>${s.open || 0}</b><span>未完成</span></div>
    <div class="stat"><b>${s.today || 0}</b><span>今日</span></div>
    <div class="stat"><b>${s.overdue || 0}</b><span>逾期</span></div>
    <div class="stat"><b>${s.done || 0}</b><span>已完成</span></div>`;
}

function itemHTML(it) {
  const today = todayStr();
  const done = !!it.done;
  const overdue = !done && it.due_date && it.due_date < today;
  const sourceLabel = it.source === 'report' ? '日报' : '手动';
  return `<li class="todo-item ${done ? 'done' : ''}">
    <label class="todo-check">
      <input type="checkbox" data-toggle="${esc(it.todo_id)}" ${done ? 'checked' : ''} />
      <span class="todo-text">${esc(it.text)}</span>
    </label>
    <div class="todo-meta">
      <span class="badge">${sourceLabel}</span>
      ${it.date ? `<span class="muted">${esc(it.date)}</span>` : ''}
      <input type="date" class="todo-due-inline ${overdue ? 'overdue' : ''}"
        data-due="${esc(it.todo_id)}" value="${esc(it.due_date || '')}"
        title="设置截止日期" />
      ${overdue ? '<span class="overdue">已逾期</span>' : ''}
      ${it.source === 'report' && it.source_ref
        ? `<a class="mini-btn" href="#/review?report=${encodeURIComponent(it.source_ref)}">查看日报</a>` : ''}
      <button class="mini-btn danger" data-del="${esc(it.todo_id)}">删除</button>
    </div>
  </li>`;
}

async function load(root) {
  const list = root.querySelector('#todo-list');
  const statsBox = root.querySelector('#todo-stats');
  if (!list) return;
  const qs = new URLSearchParams({ status: currentStatus });
  if (currentSource) qs.set('source', currentSource);
  try {
    const [res, st] = await Promise.all([
      api('/api/todos?' + qs.toString()),
      api('/api/todos/stats').catch(() => ({ stats: {} })),
    ]);
    if (statsBox) statsBox.innerHTML = statsHTML(st.stats || res.stats);
    const items = res.items || [];
    list.innerHTML = items.length
      ? items.map(itemHTML).join('')
      : '<li class="muted" style="padding:18px 0">没有待办。生成日报时会自动把其中的待办汇总到这里。</li>';
  } catch (e) {
    list.innerHTML = `<li class="muted">加载失败：${esc(e.message)}</li>`;
  }
}

export function render(root) {
  if (!state.callerId) {
    root.innerHTML = `<div class="page"><div class="panel setup-panel">
      <strong>尚未配置工号</strong>
      <p class="muted">待办按工号隔离；完成配置后汇总个人日报待办。</p>
      <button class="primary-btn" data-open-settings>前往设置</button>
    </div></div>`;
    return;
  }

  root.innerHTML = `
    <div class="page">
      <div class="page-head">
        <div>
          <h1>待办中心</h1>
          <p class="muted">日报与飞书提取的待办，统一勾选处理；支持手动补充与截止日期。</p>
        </div>
      </div>
      <div id="todo-stats" class="review-stats"></div>
      <div class="panel">
        <div class="view-tabs">
          <button class="view-tab active" data-status="open">未完成</button>
          <button class="view-tab" data-status="done">已完成</button>
          <button class="view-tab" data-status="all">全部</button>
          <select id="todo-source" class="todo-source">
            <option value="">全部来源</option>
            <option value="report">日报</option>
            <option value="manual">手动</option>
          </select>
        </div>
        <div class="todo-add">
          <input id="todo-text" placeholder="新增待办，例如：跟进灰度回滚手册…" />
          <input id="todo-due" type="date" title="截止日期（可选）" />
          <button class="primary-btn" id="todo-add-btn">添加</button>
        </div>
        <ul id="todo-list" class="todo-list"><li class="muted" style="padding:18px 0">加载中…</li></ul>
      </div>
    </div>`;

  const list = root.querySelector('#todo-list');
  const tabs = root.querySelectorAll('[data-status]');
  tabs.forEach((btn) => {
    btn.onclick = () => {
      currentStatus = btn.dataset.status;
      tabs.forEach((b) => b.classList.toggle('active', b === btn));
      load(root);
    };
  });
  root.querySelector('#todo-source').onchange = (e) => {
    currentSource = e.target.value;
    load(root);
  };

  const add = async () => {
    const input = root.querySelector('#todo-text');
    const due = root.querySelector('#todo-due');
    const text = (input.value || '').trim();
    if (!text) { input.focus(); return; }
    try {
      await api('/api/todos', {
        method: 'POST',
        body: JSON.stringify({ text, due_date: due.value || null }),
      });
      input.value = '';
      due.value = '';
      toast('已添加待办');
      window.dispatchEvent(new Event('kb:notify'));
      load(root);
    } catch (e) {
      toast('添加失败：' + e.message, true);
    }
  };
  root.querySelector('#todo-add-btn').onclick = add;
  root.querySelector('#todo-text').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') add();
  });

  list.addEventListener('change', async (e) => {
    const toggle = e.target.closest('[data-toggle]');
    if (toggle) {
      try {
        await api('/api/todos/' + encodeURIComponent(toggle.dataset.toggle), {
          method: 'PATCH', body: JSON.stringify({ done: toggle.checked }),
        });
        load(root);
      } catch (err) {
        toggle.checked = !toggle.checked;
        toast('更新失败：' + err.message, true);
      }
      return;
    }
    const due = e.target.closest('[data-due]');
    if (due) {
      try {
        await api('/api/todos/' + encodeURIComponent(due.dataset.due), {
          method: 'PATCH', body: JSON.stringify({ due_date: due.value || null }),
        });
        toast(due.value ? '已设置截止日期' : '已清除截止日期');
        load(root);
      } catch (err) {
        toast('更新失败：' + err.message, true);
      }
    }
  });

  list.addEventListener('click', async (e) => {
    const del = e.target.closest('[data-del]');
    if (!del) return;
    if (!window.confirm('删除这条待办？')) return;
    try {
      await api('/api/todos/' + encodeURIComponent(del.dataset.del), { method: 'DELETE' });
      toast('已删除待办');
      load(root);
    } catch (err) {
      toast('删除失败：' + err.message, true);
    }
  });

  load(root);
}
