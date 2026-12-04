/* 日报详情抽屉：正文 / 相关经验推荐 / 今日产出 / 确认发布。 */

import { api } from '../api.js';
import { $, esc, toast } from '../utils/dom.js';
import { renderMarkdown } from '../utils/markdown.js';

export function openReport(reportId) {
  if (!reportId) return;
  const drawer = $('drawer');
  const overlay = $('drawer-overlay');
  $('drawer-title').textContent = '日报详情';
  $('drawer-body').innerHTML = '<p class="muted">加载日报…</p>';
  drawer.classList.add('open');
  overlay.classList.remove('hidden');

  Promise.all([
    api('/api/reports/' + encodeURIComponent(reportId)),
    api('/api/reports/' + encodeURIComponent(reportId) + '/pushed').catch(() => ({ items: [] })),
  ]).then(([detail, pushed]) => {
    renderReport(detail.report || {}, pushed || {}, detail.derived_cards || []);
  }).catch((e) => {
    $('drawer-title').textContent = '加载失败';
    $('drawer-body').innerHTML = `<p class="muted">${esc(e.message)}</p>`;
  });
}

function renderReport(report, pushed, derivedCards = []) {
  const typeLabel = { daily: '日报', weekly: '周报', monthly: '月报' }[report.report_type] || '日报';
  $('drawer-title').textContent = `${typeLabel} · ${report.date || '详情'}`;
  const confirmed = !!report.confirmed_at;
  const status = confirmed ? '<span class="cap-status cap-up">已确认</span>'
    : '<span class="cap-status cap-down">草稿</span>';
  const frags = report.fragments || [];
  const derived = report.derived_experiences || [];
  const pushedItems = pushed.items || [];
  const todos = report.todo || [];

  const pushedHtml = pushedItems.length
    ? pushedItems.map((c) => `<li class="pushed-row" data-open-card="${esc(c.card_id)}">
        <span class="exp-text">${esc(c.question || c.title || '相关经验')}</span>
        <span class="muted">置信 ${Math.round((c.confidence || 0) * 100)}% · ${
          c.verify_count ? '验证 ' + c.verify_count + ' 次' : '未验证'}</span>
        <button class="mini-btn" data-open-card="${esc(c.card_id)}">查看</button>
      </li>`).join('')
    : '<li class="muted">暂无相关公开经验推荐。</li>';

  const derivedHtml = derivedCards.length
    ? derivedCards.map((c) => `<li class="pushed-row" data-open-card="${esc(c.card_id)}">
        <span class="exp-text">${esc(c.title || '经验卡片')}</span><button class="mini-btn" data-open-card="${esc(c.card_id)}">打开</button></li>`).join('')
    : (derived.length
      ? '<li class="muted">已提炼经验卡片，标题暂不可用。</li>'
      : '<li class="muted">今日暂无提炼卡片（L4 提炼由后台 Skill 异步完成）。</li>');

  $('drawer-body').innerHTML = `
    <div class="badges">${status}
      <span class="badge badge-class">${esc(typeLabel)}</span>
      ${report.contains_sensitive ? '<span class="badge badge-disputed">含敏感</span>' : ''}
    </div>
    <div class="md report-md">${renderMarkdown(report.summary || '（暂无正文）')}</div>
    <div class="report-actions">
      ${confirmed ? '<span class="muted">已确认发布</span>'
        : `<button class="primary-btn" data-confirm-report="${esc(report.report_id)}">✅ 确认发布</button>`}
      <button class="mini-btn" data-feishu-report="${esc(report.report_id)}">☁️ 发送到飞书</button>
      <span class="muted">素材 ${frags.length} · 提炼 ${derived.length} · 推荐 ${pushedItems.length}</span>
    </div>
    ${todos.length ? `<h4>待办（${todos.length}）</h4>
      <ul class="exp-list">${todos.map((t) => `<li class="pushed-row">
        <span class="exp-text">${esc(t)}</span></li>`).join('')}</ul>
      <p class="muted" style="font-size:12px">待办已同步到待办中心，可在左侧菜单查看。</p>` : ''}
    <h4>相关经验推荐</h4>
    <ul class="exp-list">${pushedHtml}</ul>
    <h4>今日产出</h4>
    <ul class="exp-list">${derivedHtml}</ul>
  `;

  $('drawer-body').querySelectorAll('[data-confirm-report]').forEach((btn) => {
    btn.onclick = () => confirmReport(btn.dataset.confirmReport);
  });
  $('drawer-body').querySelectorAll('[data-feishu-report]').forEach((btn) => {
    btn.onclick = () => sendToFeishu(btn);
  });
}

function sendToFeishu(btn) {
  const reportId = btn.dataset.feishuReport;
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '发送中…';
  api('/api/reports/' + encodeURIComponent(reportId) + '/feishu', { method: 'POST' })
    .then((r) => {
      btn.textContent = '✅ 已发送飞书';
      toast('已发送到飞书');
      window.dispatchEvent(new Event('kb:notify'));
    })
    .catch((e) => {
      btn.disabled = false;
      btn.textContent = old;
      toast('发送飞书失败：' + e.message, true);
    });
}

function confirmReport(reportId) {
  api('/api/reports/' + encodeURIComponent(reportId) + '/confirm', { method: 'POST' })
    .then((r) => {
      toast(r.pushed_count ? `已确认，推送 ${r.pushed_count} 条相关经验` : '已确认发布');
      openReport(reportId);
      window.dispatchEvent(new CustomEvent('kb:report-confirmed', { detail: { reportId } }));
    })
    .catch((e) => toast('确认失败：' + e.message, true));
}
