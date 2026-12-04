/* 主动分享 / 补卡承载页：#/cards/new?gap=GAP_xxx&from=invite
   读取缺口上下文预填问题，发布后回到搜索页自动打开新卡抽屉。 */

import { api } from '../api.js';
import { $, esc, toast } from '../utils/dom.js';

let ctx = { gapId: '', gap: null, projects: [] };

export function render(root, params = {}) {
  const q = params.query || {};
  ctx.gapId = q.gap || '';
  root.innerHTML = `
    <div class="page">
      <div class="page-head">
        <div>
          <div class="crumbs"><a href="#/home">概览</a> / <a href="#/search">经验查询</a> / 补一张经验卡</div>
          <h1>补一张经验卡</h1>
          <p class="muted">把解决方法写清楚即可发布；若来自求助邀请，系统会自动通知提问者。</p>
        </div>
      </div>
      <div id="card-gap-banner"></div>
      <section class="panel">
        <div class="card-form">
          <label>问题<textarea id="card-question" rows="3" placeholder="例如：海豚调度器告警规则怎么配置？"></textarea></label>
          <label>方案<textarea id="card-solution" rows="10" placeholder="写下可复用的解决步骤、命令或判断依据。"></textarea></label>
          <label>要点（每行一条）<textarea id="card-points" rows="4" placeholder="关键步骤 / 注意事项"></textarea></label>
          <label>标签<input id="card-tags" class="plain-input" placeholder="用逗号分隔，如：调度,告警" /></label>
          <div class="filters">
            <label>归属项目<select id="card-project"><option value="">不归属项目（个人卡）</option></select></label>
            <label>可见范围
              <select id="card-visibility">
                <option value="personal">仅自己</option>
                <option value="team">项目成员</option>
                <option value="public">全公司公开</option>
              </select>
            </label>
          </div>
          <div class="card-form-actions">
            <button class="primary-btn" id="card-submit">发布经验卡</button>
            <a class="mini-btn" href="#/search">取消</a>
            <span id="card-hint" class="muted"></span>
          </div>
        </div>
      </section>
    </div>`;

  $('card-submit').onclick = submit;
  loadContext();
  return () => {};
}

async function loadContext() {
  const tasks = [api('/api/projects?scope=me').catch(() => ({ items: [] }))];
  if (ctx.gapId) tasks.push(api('/api/gaps/' + encodeURIComponent(ctx.gapId)).catch((e) => ({ error: e })));
  const [projects, gap] = await Promise.all(tasks);
  ctx.projects = projects.items || [];
  ctx.gap = gap && !gap.error ? gap : null;

  const sel = $('card-project');
  if (sel) {
    sel.innerHTML = '<option value="">不归属项目（个人卡）</option>' + ctx.projects.map((p) =>
      `<option value="${esc(p.project_id)}">${esc(p.name || '未命名项目')}</option>`).join('');
    sel.onchange = syncVisibility;
  }

  if (ctx.gap) {
    const banner = $('card-gap-banner');
    const samples = ctx.gap.sample_queries || [];
    if (banner) {
      banner.innerHTML = `<div class="panel gap-context">
        <div class="panel-head"><h3>有人问过</h3><span class="badge badge-pending">待补卡</span></div>
        <div class="chips">${samples.map((s) => `<span class="chip">${esc(s)}</span>`).join('')}</div>
        <p class="muted">${ctx.gap.asker_count || 0} 人问过 · 共 ${ctx.gap.occurrence_count || 0} 次查询</p>
        ${ctx.gap.my_invitation && ctx.gap.my_invitation.status === 'pending'
          ? '<button class="mini-btn" id="gap-decline">婉拒这次邀请</button>' : ''}
      </div>`;
    }
    const qEl = $('card-question');
    if (qEl && samples.length) qEl.value = samples[0];
    if (sel && ctx.gap.project_id) sel.value = ctx.gap.project_id;
    const decline = $('gap-decline');
    if (decline) {
      decline.onclick = async () => {
        try {
          await api('/api/gaps/' + encodeURIComponent(ctx.gapId) + '/decline', { method: 'POST' });
          toast('已婉拒，系统会尝试联系其他人');
          location.hash = '#/home';
        } catch (e) { toast('操作失败：' + e.message, true); }
      };
    }
  }

  // 报错诊断 → 草稿卡预填（sessionStorage 传递，避免超长 URL）
  try {
    const raw = sessionStorage.getItem('kb:diagnosis-draft');
    if (raw) {
      const d = JSON.parse(raw);
      const qEl = $('card-question');
      const sEl = $('card-solution');
      const tEl = $('card-tags');
      if (qEl && d.question) qEl.value = d.question;
      if (sEl) {
        const parts = [];
        if (d.error_type) parts.push(`报错类型：${d.error_type}`);
        if (d.raw_error) parts.push(`现象：\n${d.raw_error}`);
        if ((d.likely_causes || []).length) {
          parts.push('可能原因：\n' + d.likely_causes.map((x, i) => `${i + 1}. ${x}`).join('\n'));
        }
        sEl.value = parts.join('\n\n');
      }
      if (tEl && (d.tags || []).length) tEl.value = d.tags.join(',');
      sessionStorage.removeItem('kb:diagnosis-draft');
      const banner = $('card-gap-banner');
      if (banner) {
        banner.innerHTML = '<div class="panel gap-context"><div class="panel-head"><h3>来自报错诊断</h3>'
          + '<span class="badge badge-pending">待确认</span></div>'
          + '<p class="muted">问题与现象已预填，请补充可复用的解决方案后再发布。</p></div>';
      }
    }
  } catch (e) { /* 预填失败不影响手动填写 */ }
  syncVisibility();
}

function syncVisibility() {
  const pid = ($('card-project') || {}).value || '';
  const vis = $('card-visibility');
  if (!vis) return;
  const teamOpt = vis.querySelector('option[value="team"]');
  if (teamOpt) teamOpt.disabled = !pid;
  if (pid && vis.value === 'personal') vis.value = 'team';
  if (!pid && vis.value === 'team') vis.value = 'personal';
}

async function submit() {
  const question = ($('card-question').value || '').trim();
  const solution = ($('card-solution').value || '').trim();
  if (!question || !solution) { toast('问题与方案不能为空', true); return; }
  const points = ($('card-points').value || '').split(/\n+/).map((s) => s.trim()).filter(Boolean);
  const tags = ($('card-tags').value || '').split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
  const projectId = ($('card-project').value || '').trim();
  const visibility = ($('card-visibility').value || 'personal');
  const btn = $('card-submit');
  btn.disabled = true;
  $('card-hint').textContent = '发布中…';
  try {
    const res = await api('/api/cards', {
      method: 'POST',
      body: JSON.stringify({
        question, solution, key_points: points, tags,
        project_id: projectId, visibility, gap_id: ctx.gapId,
      }),
    });
    toast(res.closed_gap_ids && res.closed_gap_ids.length ? '已发布，并已闭合相关缺口' : '已发布经验卡');
    location.hash = '#/search?card_id=' + encodeURIComponent(res.card_id);
  } catch (e) {
    toast('发布失败：' + e.message, true);
    btn.disabled = false;
    $('card-hint').textContent = '';
  }
}
