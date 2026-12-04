/* 概览：本周经历、今日事宜提醒、知识库待处理、最近贡献卡、系统能力。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { esc, toast } from '../utils/dom.js';
import { greeting, weekRange, pct, tierLabel, todayStr } from '../utils/format.js';
import { experienceReviewHTML } from '../components/experienceCard.js';
import { openList } from '../components/drawer.js';

const DOMAIN_LABEL = { it: '信息技术', investment: '投资研究' };

function capRows() {
  const cap = state.capabilities;
  const row = (name, ok, hint) =>
    `<div class="cap-row"><span class="${ok ? 'dot-ok' : 'dot-bad'}">●</span> ${esc(name)}
      <span class="muted">${esc(hint)}</span></div>`;
  return [
    row('LLM', !!cap.llm_configured, cap.llm_configured ? '已配置' : '未配置，对话与提炼不可用'),
    row('语义检索', cap.embedding !== false, cap.embedding === false ? '关键词模式' : '可用'),
    row('采集服务', !!cap.capture, cap.capture ? '在线' : '未启动'),
  ].join('');
}

export function render(root) {
  const caller = state.callerId;
  const who = state.userName || caller;
  root.innerHTML = `
    <div class="page">
      <div class="page-head">
        <div>
          <h1>${esc(greeting())}${who ? '，' + esc(who) : ''}</h1>
          <p class="muted">本周 · ${esc(weekRange())} · 聚焦重点事项与待补内容</p>
        </div>
        <div class="page-actions">
          <button class="primary-btn" data-go="#/chat">💬 发起提问</button>
        </div>
      </div>
      ${caller ? '' : `<div class="panel setup-panel">
        <strong>尚未配置工号</strong>
        <p class="muted">经历回顾、个人记录与贡献卡均按工号隔离；完成配置后显示本周数据。</p>
        <button class="primary-btn" data-open-settings>前往设置</button>
      </div>`}
      <div class="home-grid">
        <div class="home-col main">
          <section class="panel">
            <div class="panel-head"><h3>本周经历</h3><a class="link-btn" href="#/review?period=week">查看回顾</a></div>
            <div id="home-review"><p class="muted">加载本周经历…</p></div>
          </section>
          <section class="panel">
            <div class="panel-head"><h3>推荐经验</h3><span class="muted">基于项目参与与近期关注</span></div>
            <div id="home-recommend"><p class="muted">加载推荐…</p></div>
          </section>
          <section class="panel">
            <div class="panel-head"><h3>参与项目</h3><span class="muted">查看项目详情</span></div>
            <div id="home-projects"><p class="muted">加载中…</p></div>
          </section>
          <section class="panel">
            <div class="panel-head"><h3>今日事宜提醒</h3></div>
            <div id="home-reminders"><p class="muted">加载中…</p></div>
          </section>
        </div>
        <div class="home-col side">
          <section class="panel">
            <div class="panel-head"><h3>待处理</h3><span class="muted">个人待办</span></div>
            <div id="home-kb-todos"><p class="muted">加载中…</p></div>
          </section>
          <section class="panel">
            <div class="panel-head"><h3>最近贡献卡</h3><a class="link-btn" href="#/review?view=contributed">全部 →</a></div>
            <div id="home-cards"><p class="muted">加载中…</p></div>
          </section>
          <section class="panel">
            <div class="panel-head"><h3>系统能力</h3></div>
            <div class="cap-list">${capRows()}</div>
          </section>
        </div>
      </div>
    </div>`;

  loadReview();
  loadRecommend();
  loadProjects();
  loadReminders();
  loadKnowledgeTodos();
  loadCards();

  const onDisputeResolved = () => {
    loadKnowledgeTodos();
    loadReminders();
  };
  window.addEventListener('kb:dispute-resolved', onDisputeResolved);
  return () => window.removeEventListener('kb:dispute-resolved', onDisputeResolved);
}

function loadReview() {
  const box = document.getElementById('home-review');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = '<p class="muted">配置工号后展示本周经历概览。</p>';
    return;
  }
  api('/api/experience/review?period=week&include_cards=true&card_limit=5')
    .then((r) => { box.innerHTML = experienceReviewHTML(r, { compact: true, title: '本周概览' }); })
    .catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

function loadRecommend() {
  const box = document.getElementById('home-recommend');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = '<p class="muted">完成工号配置后，系统将结合项目参与与近期关注推荐经验。</p>';
    return;
  }
  api('/api/preplace/recommendations').then((d) => {
    const items = d.items || [];
    if (!items.length) {
      box.innerHTML = '<p class="muted">暂无推荐经验；增加检索或加入项目后将展示相关卡片。</p>';
      return;
    }
    box.innerHTML = items.map((c) => `<div class="mini-card" data-open-card="${esc(c.card_id)}">
      <span class="badge badge-ok">推荐</span>
      <div class="mini-title">${esc(c.question || c.title || '经验卡片')}</div>
      <div class="muted">${esc(c.reason || '')} · 置信 ${pct(c.confidence)}</div>
      <button class="mini-btn" data-dismiss-card="${esc(c.card_id)}">不感兴趣</button>
    </div>`).join('');
    box.querySelectorAll('[data-dismiss-card]').forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        try {
          await api('/api/preplace/dismiss', {
            method: 'POST',
            body: JSON.stringify({ card_id: btn.dataset.dismissCard, trigger_type: 'preplace' }),
          });
          btn.closest('.mini-card').remove();
          toast('已减少此类推荐');
        } catch (err) { toast('操作失败：' + err.message, true); }
      };
    });
  }).catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

function loadProjects() {
  const box = document.getElementById('home-projects');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = '<p class="muted">配置工号后展示参与的项目。</p>';
    return;
  }
  api('/api/projects?scope=me').then((d) => {
    const items = (d.items || []).slice(0, 6);
    if (!items.length) {
      box.innerHTML = '<p class="muted">暂未参与项目。项目碎片与团队卡会自动归入项目上下文。</p>';
      return;
    }
    box.innerHTML = `<div class="project-chip-list">${items.map((p) => `
      <a class="project-chip" href="#/projects/${encodeURIComponent(p.project_id)}">
        <b>${esc(p.name)}</b>
        <span class="muted">${esc(DOMAIN_LABEL[p.domain] || '业务项目')}${p.is_owner ? ' · 我负责' : ''}${p.end_date ? '' : ' · 进行中'}</span>
      </a>`).join('')}</div>`;
  }).catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

async function loadReminders() {
  const box = document.getElementById('home-reminders');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = '<p class="muted">配置工号后展示今日事宜提醒。</p>';
    return;
  }
  const [timeline, unreported, kb] = await Promise.all([
    api('/api/timeline?days=60').catch(() => ({ days: [] })),
    api('/api/reports/unreported').catch(() => ({ items: [] })),
    api('/api/knowledge/todos').catch(() => ({})),
  ]);
  let auto = {};
  let todoStats = {};
  try { auto = await api('/api/reports/auto-status'); } catch (e) { /* ignore */ }
  try { todoStats = (await api('/api/todos/stats')).stats || {}; } catch (e) { /* ignore */ }
  const items = (timeline.days || []).flatMap((day) => day.items || []);
  const drafts = items.filter((i) => i.type === 'report' && !i.confirmed);
  const frags = items.filter((i) => i.type === 'fragment' && !i.derived);
  const pendingDates = unreported.items || [];
  const today = todayStr();
  const todayDay = (timeline.days || []).find((d) => d.date === today);
  const todayFrags = (todayDay?.items || []).filter((i) => i.type === 'fragment');
  const rows = [];
  rows.push(`<div class="todo-row">
      <span>🧺 今日碎片库 <b>${todayFrags.length}</b> 条</span>
      <a class="mini-btn" href="#/review?view=fragments&date=${encodeURIComponent(today)}">去提炼日报</a></div>`);
  rows.push(`<div class="todo-row">
      <span>📝 日报草稿 <b>${drafts.length}</b> 份</span>
      ${drafts.length ? `<button class="mini-btn" data-open-report="${esc(drafts[0].id)}">去确认</button>`
        : '<span class="muted">已全部确认</span>'}</div>`);
  rows.push(`<div class="todo-row">
      <span>🗓 未汇总日期 <b>${pendingDates.length}</b> 天</span>
      ${pendingDates.length ? '<a class="mini-btn" href="#/review?view=fragments">去生成</a>'
        : '<span class="muted">暂无待汇总</span>'}</div>`);
  rows.push(`<div class="todo-row">
      <span>🖼 未提炼碎片 <b>${frags.length}</b> 条</span>
      <a class="mini-btn" href="#/review?view=fragments">去碎片库</a></div>`);
  const proj = kb.project || {};
  const firstProject = (proj.items || [])[0] || {};
  const projHref = proj.count && firstProject.project_id
    ? `#/projects/${encodeURIComponent(firstProject.project_id)}?tab=cards`
    : '#/projects';
  rows.push(`<div class="todo-row">
      <span>🏗 我的项目经验卡 <b>${proj.count || 0}</b> 张</span>
      ${proj.count
        ? `<a class="mini-btn" href="${projHref}">去维护 / 转公开</a>`
        : '<span class="muted">暂无</span>'}</div>`);
  rows.push(`<div class="todo-row">
      <span>✅ 待办 <b>${todoStats.open || 0}</b> 条${todoStats.overdue ? ` · 逾期 ${todoStats.overdue}` : ''}</span>
      <a class="mini-btn" href="#/todos">去处理</a></div>`);
  const autoState = auto.enabled
    ? `自动发送 ${esc(auto.send_time || '18:30')}${auto.today_sent ? ' · 今日已发送' : ' · 今日未发送'}`
    : '未开启定时发送';
  rows.push(`<div class="todo-row">
      <span>☁️ 飞书日报 <b>${autoState}</b></span>
      ${auto.enabled
        ? `<button class="mini-btn" data-auto-send="${esc(today)}">${auto.today_sent ? '再发一次' : '立即发送'}</button>`
        : '<button class="mini-btn" data-open-settings>去开启</button>'}</div>`);
  if (!state.capabilities.capture) {
    rows.push('<div class="todo-row"><span>⌨ 采集服务未启动</span><button class="mini-btn" data-open-settings>去设置</button></div>');
  }
  box.innerHTML = rows.join('');
  const sendBtn = box.querySelector('[data-auto-send]');
  if (sendBtn) {
    sendBtn.onclick = async () => {
      const date = sendBtn.dataset.autoSend;
      sendBtn.disabled = true;
      sendBtn.textContent = '生成并发送…';
      try {
        const r = await api('/api/reports/auto-send', {
          method: 'POST', body: JSON.stringify({ date }),
        });
        if (r.ok) {
          const notes = (r.generate && r.generate.feishu && r.generate.feishu.notes) || [];
          toast('已发送到飞书'
            + (notes.length ? '（' + notes[0] + '）' : ''));
        } else {
          const err = (r.send && (r.send.detail || r.send.reason)) || r.message || '未知错误';
          toast('发送失败：' + err, true);
        }
        window.dispatchEvent(new Event('kb:notify'));
        loadReminders();
      } catch (e) {
        sendBtn.disabled = false;
        sendBtn.textContent = '立即发送';
        toast('发送失败：' + e.message, true);
      }
    };
  }
}

function loadKnowledgeTodos() {
  const box = document.getElementById('home-kb-todos');
  if (!box) return;
  Promise.all([
    api('/api/knowledge/todos'),
    api('/api/experts/requests?direction=inbox&status=pending&limit=50')
      .catch(() => ({ pending: 0 })),
    api('/api/project-access-requests?status=pending')
      .catch(() => ({ count: 0 })),
  ]).then(([d, expert, access]) => {
    const groups = d.groups || [];
    const pendingExpert = expert.pending || 0;
    const rows = [];
    const accessByProject = new Map();
    (access.items || []).forEach((it) => {
      const key = it.project_id || '';
      if (!key) return;
      if (!accessByProject.has(key)) {
        accessByProject.set(key, {
          project_id: key,
          project_name: it.project_name || key,
          count: 0,
        });
      }
      accessByProject.get(key).count += 1;
    });
    accessByProject.forEach((p) => {
      rows.push(`<div class="todo-row">
        <span>🔐 ${esc(p.project_name)} 权限申请 <b>${p.count}</b> 条</span>
        <a class="mini-btn" href="#/projects/${encodeURIComponent(p.project_id)}?tab=access">去处理</a>
      </div>`);
    });
    if (pendingExpert) {
      rows.push(`<div class="todo-row">
        <span>🙋 专家求助 <b>${pendingExpert}</b> 条</span>
        <a class="mini-btn" href="#/experts/me">去处理</a>
      </div>`);
    }
    groups.forEach((g) => {
      rows.push(`<div class="todo-row">
        <span>${g.icon || '•'} ${esc(g.label)} <b>${g.count || 0}</b></span>
        ${g.count
          ? `<button class="mini-btn" data-kb-group="${esc(g.key)}">去处理</button>`
          : '<span class="muted">已清空</span>'}
      </div>`);
    });
    if (!rows.length) {
      box.innerHTML = '<p class="muted">知识库暂无待处理事项。</p>';
      return;
    }
    box.innerHTML = rows.join('')
      + '<div class="muted kb-todo-tip">卡片待办仅统计我贡献的内容；专家求助与项目权限申请来自同事。</div>';
    box.querySelectorAll('[data-kb-group]').forEach((btn) => {
      btn.onclick = () => {
        const g = groups.find((x) => x.key === btn.dataset.kbGroup);
        if (g) openList(`${g.icon || '•'} ${g.label}（${g.count}）`, g.items || [], {
          dispute: g.key === 'disputed',
        });
      };
    });
  }).catch((e) => {
    box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
  });
}

function loadCards() {
  const box = document.getElementById('home-cards');
  if (!box || !state.callerId) {
    if (box) box.innerHTML = '<p class="muted">配置工号后展示最近贡献卡。</p>';
    return;
  }
  api('/api/experience/review?period=month&include_cards=true&card_limit=6').then(async (r) => {
    let cards = r.contributed_cards || [];
    if (!cards.length) {
      // 本月没有时回看最近半年，避免历史数据看起来像“没有贡献”
      const to = todayStr();
      const d = new Date();
      d.setDate(d.getDate() - 180);
      const from = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
      const past = await api(`/api/experience/review?date_from=${from}&date_to=${to}` +
        '&include_cards=true&card_limit=6').catch(() => ({}));
      cards = past.contributed_cards || [];
    }
    if (!cards.length) {
      box.innerHTML = '<p class="muted">最近半年还没有贡献经验卡。提交审核或从日报整理后会出现在这里。</p>';
      return;
    }
    box.innerHTML = cards.map((c) => `<div class="mini-card" data-open-card="${esc(c.card_id)}">
      <span class="badge ${c.tier === 'verified' ? 'badge-ok' : c.tier === 'disputed' ? 'badge-disputed' : 'badge-pending'}">${tierLabel(c.tier)}</span>
      <div class="mini-title">${esc(c.question || c.title || '经验卡片')}</div>
      <div class="muted">置信 ${pct(c.confidence)} · 验证 ${c.verify_count || 0} 次</div>
    </div>`).join('');
  }).catch(() => { box.innerHTML = '<p class="muted">加载失败</p>'; });
}
