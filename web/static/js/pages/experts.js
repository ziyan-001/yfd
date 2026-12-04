/* 专家地图：按主题找人 / 专家主页 / 我的隐私与画像编辑 / 求助与收件箱。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { expertListHTML } from '../components/expertCard.js';

const DISPLAY_KEYS = [
  ['name', '姓名'], ['avatar', '头像'], ['department', '部门'], ['headline', '一句话定位'],
  ['narrative', '经验叙述'], ['topics', '主题列表'], ['cases', '代表案例'],
  ['cards', '技术栈'], ['projects', '项目经历'], ['stats', '证据统计'],
];
const VIS_LABEL = { private: '仅自己', domain: '同领域', company: '全公司' };
const STATUS_LABEL = { draft: '草稿（不公开）', published: '已公开', hidden: '已隐藏' };
const REQ_LABEL = { pending: '待处理', accepted: '已接受', rejected: '已拒绝', done: '已完成' };

export function render(root, params = {}) {
  const query = params.query || {};
  root.innerHTML = `
    <div class="page experts-page">
      <div class="page-head">
        <div>
          <h1>专家主页</h1>
          <p class="muted">按主题找到实际做过的人：依据贡献卡、被解决与被验证记录，不按职级排名。</p>
        </div>
        <div class="page-actions">
          <a class="mini-btn" href="#/search?view=experts">返回经验查询</a>
          <button class="primary-btn" id="expert-self-btn">👤 个人专家画像</button>
        </div>
      </div>
      <div class="search-bar">
        <div class="search-input-wrap">
          <input id="expert-input" type="text" autocomplete="off"
            placeholder="问一个问题或输入主题，如：熔断 / 慢查询 / 回测框架选型 / 日志规范" />
        </div>
        <button id="expert-search-btn" class="primary-btn">🔍 找专家</button>
      </div>
      <div class="filters">
        <label>领域
          <select id="expert-domain">
            <option value="">全部</option>
            <option value="it">it（研发 / 运维 / 前端）</option>
            <option value="investment">investment（量化投研）</option>
          </select>
        </label>
        <span id="expert-meta" class="search-meta"></span>
      </div>
      <div id="expert-detail"></div>
      <div id="expert-list" class="expert-list"></div>
    </div>`;

  $('expert-input').value = query.q || '';
  $('expert-self-btn').onclick = () => showSelf();
  $('expert-search-btn').onclick = () => doSearch();
  $('expert-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
  $('expert-domain').onchange = () => doSearch();

  bindListActions();
  bindDetailActions();

  const pathUser = (params.path && params.path[1]) || '';
  if (pathUser === 'me') {
    showSelf();
  } else if (pathUser) {
    showProfile(pathUser, { request: !!query.request });
  } else if (query.user) {
    showProfile(query.user, { request: !!query.request });
  } else if (query.request) {
    showProfile(query.request, { request: true });
  } else if (query.self) {
    showSelf();
  } else {
    doSearch();
  }
  return () => { /* 无全局监听 */ };
}

// ============================================================= 列表
function doSearch() {
  const q = $('expert-input').value.trim();
  const domain = $('expert-domain').value;
  const box = $('expert-list');
  const meta = $('expert-meta');
  if (meta) meta.textContent = '检索中…';
  const params = new URLSearchParams({ limit: 12 });
  if (q) params.set('q', q); else params.set('all', '1');
  if (domain) params.set('domain', domain);
  api('/api/experts?' + params.toString()).then((d) => {
    const experts = d.experts || [];
    box.innerHTML = expertListHTML(
      experts,
      q ? `未找到与「${q}」匹配的公开专家。请调整主题词，或前往「个人专家画像」完善主题信息。`
        : '暂无公开专家画像。默认私密，需专家本人在「个人专家画像」中开启公开。'
    );
    if (meta) {
      meta.textContent = q
        ? `主题命中：${(d.topics || []).join('、') || '无'} · 返回 ${experts.length} 位`
        : `公开专家 ${experts.length} 位`;
    }
  }).catch((e) => {
    box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
    if (meta) meta.textContent = '';
  });
}

function bindListActions() {
  $('expert-list').addEventListener('click', (e) => {
    const req = e.target.closest('[data-expert-request]');
    if (req) { showRequestForm(req.dataset.expertRequest); }
  });
}

// ============================================================= 专家主页
function showProfile(userId, opts = {}) {
  const detail = $('expert-detail');
  if (!detail) return;
  detail.innerHTML = '<p class="muted">加载专家主页…</p>';
  api('/api/experts/' + encodeURIComponent(userId)).then((p) => {
    if (p.is_self) { showSelf(); return; }
    detail.innerHTML = `<div class="panel expert-detail">
      ${detailCloseHTML()}
      ${profileHTML(p)}
      ${p.accept_requests ? requestFormHTML(p) : '<p class="muted">该专家暂不接受求助。</p>'}
    </div>`;
    bindDetailActions();
    if (opts.request) {
      const q = $('expert-request-q');
      if (q) q.focus();
    }
    detail.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }).catch((e) => {
    detail.innerHTML = `<div class="panel">${detailCloseHTML()}<p class="muted">${esc(e.message)}</p></div>`;
    bindDetailActions();
  });
}

function showRequestForm(userId) {
  api('/api/experts/' + encodeURIComponent(userId)).then((p) => {
    const detail = $('expert-detail');
    detail.innerHTML = `<div class="panel expert-detail">
      ${detailCloseHTML()}
      ${profileHTML(p)}
      ${requestFormHTML(p)}
    </div>`;
    bindDetailActions();
    const q = $('expert-request-q');
    if (q) q.focus();
    detail.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }).catch((e) => toast(e.message, true));
}

function detailCloseHTML() {
  return '<button class="icon-btn expert-detail-close" data-expert-detail-close title="关闭">✕</button>';
}

function profileHTML(p) {
  const topics = (p.topics || []).map((t) => `<details class="expert-topic">
      <summary>${esc(t.name)} <span class="muted">${esc(t.level || '')} · 证据 ${t.evidence_count || 0}</span></summary>
      <div class="muted topic-meta">别名：${esc((t.aliases || []).join('、') || '—')} · 可见：${VIS_LABEL[t.visibility] || '按默认设置'}</div>
    </details>`).join('');
  const cases = (p.representative_cases || []).map((c) => `<div class="expert-case" data-open-card="${esc(c.card_id || '')}">
      <div class="expert-case-title">${esc(c.title || '经验卡片')}</div>
      ${c.action ? `<div class="muted">${esc(c.action)}</div>` : ''}
      ${c.result ? `<div class="muted">结果：${esc(c.result)}</div>` : ''}
    </div>`).join('');
  const projects = (p.projects || []).map((pr) => `<div class="expert-project">
      <b>${esc(pr.name || '未命名项目')}</b>
      <span class="muted"> · ${esc(pr.role || '')} · ${esc(pr.period || '')}</span>
    </div>`).join('');
  const ev = p.evidence || {};
  const stats = `<div class="expert-stat-grid">
      <div><b>${ev.cards || 0}</b><span>贡献卡</span></div>
      <div><b>${ev.solved || 0}</b><span>被解决</span></div>
      <div><b>${ev.verified || 0}</b><span>被验证</span></div>
      <div><b>${ev.projects || 0}</b><span>项目</span></div>
    </div>`;
  const mode = p.request_mode === 'none' ? '暂不接受求助'
    : (p.anonymous || p.request_mode === 'system' ? '通过系统转达' : '可直接联系');
  return `<div class="expert-profile">
    <div class="expert-profile-head">
      <div>
        <h2>${esc(p.display_name || '未命名专家')} ${p.anonymous ? '<span class="badge badge-lock">匿名</span>' : ''}</h2>
        <div class="muted">${esc(p.department || '')}${p.headline ? ' · ' + esc(p.headline) : ''}</div>
      </div>
      <div class="expert-mode">${esc(mode)}</div>
    </div>
    ${p.avatar ? `<p class="muted expert-avatar-desc">${esc(p.avatar)}</p>` : ''}
    ${p.narrative ? `<p class="expert-narrative">${esc(p.narrative)}</p>` : ''}
    ${topics ? `<div class="expert-section"><h4>主题</h4><div class="expert-topic-list">${topics}</div></div>` : ''}
    ${cases ? `<div class="expert-section"><h4>代表案例</h4>${cases}</div>` : ''}
    ${projects ? `<div class="expert-section"><h4>项目经历</h4>${projects}</div>` : ''}
    ${(p.tools || []).length ? `<div class="expert-section"><h4>技术栈</h4><div class="chips">${p.tools.map((t) => `<span class="chip">${esc(t)}</span>`).join('')}</div></div>` : ''}
    ${(p.scenarios || []).length ? `<div class="expert-section"><h4>擅长场景</h4><div class="chips">${p.scenarios.map((t) => `<span class="chip">${esc(t)}</span>`).join('')}</div></div>` : ''}
    ${(p.help_types || []).length ? `<div class="expert-section"><h4>可提供的帮助</h4><div class="chips">${p.help_types.map((t) => `<span class="chip">${esc(t)}</span>`).join('')}</div></div>` : ''}
    ${Object.keys(ev).length ? `<div class="expert-section"><h4>证据统计</h4>${stats}</div>` : ''}
    <div class="muted expert-foot">专家地图只用于知识路由，不展示排名，不用于考核。</div>
  </div>`;
}

function requestFormHTML(p) {
  const anonHint = p.anonymous
    ? '对方匿名展示，问题会通过系统转达，对方同意后再建立联系。'
    : '问题会以站内消息发送给对方，对方可选择接受或拒绝。';
  return `<div class="expert-request" id="expert-request-box">
    <h4>向 ${esc(p.display_name || '该专家')} 发起求助</h4>
    <p class="muted">${esc(anonHint)}</p>
    <textarea id="expert-request-q" rows="4" placeholder="描述问题、场景与预期，例如：峰值流量下熔断阈值应如何设定"></textarea>
    <label class="chk"><input type="checkbox" id="expert-request-anon" /> 匿名求助（不向对方展示姓名）</label>
    <div class="expert-actions">
      <button class="primary-btn" id="expert-request-send" data-expert="${esc(p.user_id)}">发送求助</button>
      <button class="mini-btn" id="expert-request-cancel">取消</button>
    </div>
  </div>`;
}

// ============================================================= 我的画像 / 设置
function showSelf() {
  const detail = $('expert-detail');
  if (!detail) return;
  if (!state.callerId) {
    detail.innerHTML = '<div class="panel"><p class="muted">请先登录后再管理专家画像。</p></div>';
    return;
  }
  detail.innerHTML = '<p class="muted">加载个人专家画像…</p>';
  api('/api/experts/me').then((p) => {
    detail.innerHTML = `<div class="panel expert-detail expert-self">
      ${detailCloseHTML()}
      <div class="expert-profile-head">
        <div>
          <h2>个人专家画像</h2>
          <div class="muted">${esc(p.headline || '')} · 当前状态：${STATUS_LABEL[p.profile_status] || '正常'} · 可见范围：${VIS_LABEL[p.visibility] || '按默认设置'}</div>
        </div>
      </div>
      ${profileHTML(p)}
      ${selfFormHTML(p)}
      <div class="expert-section"><h4>收到的求助</h4><div id="expert-inbox" class="muted">加载中…</div></div>
    </div>`;
    bindDetailActions();
    bindSelfForm(p);
    loadInbox();
    detail.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }).catch((e) => {
    detail.innerHTML = `<div class="panel">${detailCloseHTML()}<p class="muted">加载失败：${esc(e.message)}</p></div>`;
    bindDetailActions();
  });
}

function selfFormHTML(p) {
  const s = p.settings || {};
  const display = s.display || {};
  const visOpts = (cur) => Object.entries(VIS_LABEL)
    .map(([k, v]) => `<option value="${k}" ${cur === k ? 'selected' : ''}>${v}</option>`).join('');
  const statusOpts = Object.entries(STATUS_LABEL)
    .map(([k, v]) => `<option value="${k}" ${s.profile_status === k ? 'selected' : ''}>${v}</option>`).join('');
  const contactOpts = [['im', '站内信'], ['email', '邮件'], ['none', '不展示']]
    .map(([k, v]) => `<option value="${k}" ${s.contact_preference === k ? 'selected' : ''}>${v}</option>`).join('');
  const displayChecks = DISPLAY_KEYS.map(([k, label]) => `<label class="chk">
      <input type="checkbox" name="display_${k}" ${display[k] !== false ? 'checked' : ''} /> ${label}
    </label>`).join('');
  const topicRows = (p.topics || []).map((t) => `<div class="expert-topic-row">
      <span>${esc(t.name)}</span>
      <select data-topic-vis="${esc(t.name)}">${visOpts(t.visibility)}</select>
    </div>`).join('');
  return `<form class="expert-form" id="expert-self-form">
    <h4>隐私与展示设置</h4>
    <div class="expert-form-grid">
      <label>公开范围<select name="visibility">${visOpts(s.visibility)}</select></label>
      <label>画像状态<select name="profile_status">${statusOpts}</select></label>
      <label>联系方式<select name="contact_preference">${contactOpts}</select></label>
      <label class="chk"><input type="checkbox" name="anonymous" ${s.anonymous ? 'checked' : ''} /> 匿名展示</label>
      <label class="chk"><input type="checkbox" name="accept_requests" ${s.accept_requests ? 'checked' : ''} /> 接受求助</label>
    </div>
    <label>一句话定位<input name="headline" value="${esc(p.headline || '')}" /></label>
    <label>经验叙述<textarea name="narrative" rows="4">${esc(p.narrative || '')}</textarea></label>
    <label>技术栈（逗号分隔）<input name="tools" value="${esc((p.tools || []).join('、'))}" /></label>
    <label>擅长场景（逗号分隔）<input name="scenarios" value="${esc((p.scenarios || []).join('、'))}" /></label>
    <label>可提供的帮助（逗号分隔）<input name="help_types" value="${esc((p.help_types || []).join('、'))}" /></label>
    <div class="expert-subhead">展示字段</div>
    <div class="expert-display-grid">${displayChecks}</div>
    <div class="expert-subhead">主题可见性（逐主题）</div>
    <div class="expert-topic-table">${topicRows || '<p class="muted">暂无主题。</p>'}</div>
    <div class="expert-actions">
      <button class="primary-btn" type="submit">保存设置</button>
      <span class="muted">保存后立即生效，并写入审计日志；撤回后立即从检索中移除。</span>
    </div>
  </form>`;
}

function bindSelfForm(p) {
  const form = $('expert-self-form');
  if (!form) return;
  form.onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const split = (v) => String(v || '').split(/[,，、]/).map((x) => x.trim()).filter(Boolean);
    const display = {};
    DISPLAY_KEYS.forEach(([k]) => {
      const el = form.querySelector(`[name="display_${k}"]`);
      display[k] = !!(el && el.checked);
    });
    const topic_visibility = {};
    form.querySelectorAll('[data-topic-vis]').forEach((sel) => {
      topic_visibility[sel.dataset.topicVis] = sel.value;
    });
    const patch = {
      visibility: fd.get('visibility'),
      profile_status: fd.get('profile_status'),
      contact_preference: fd.get('contact_preference'),
      anonymous: !!(form.querySelector('[name="anonymous"]') || {}).checked,
      accept_requests: !!(form.querySelector('[name="accept_requests"]') || {}).checked,
      headline: String(fd.get('headline') || ''),
      narrative: String(fd.get('narrative') || ''),
      tools: split(fd.get('tools')),
      scenarios: split(fd.get('scenarios')),
      help_types: split(fd.get('help_types')),
      display,
      topic_visibility,
    };
    const btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      await api('/api/experts/me', { method: 'POST', body: JSON.stringify(patch) });
      toast('设置已保存并立即生效');
      showSelf();
    } catch (err) {
      btn.disabled = false;
      toast('保存失败：' + err.message, true);
    }
  };
}

function loadInbox() {
  const box = $('expert-inbox');
  if (!box) return;
  api('/api/experts/requests?direction=inbox&limit=20').then((d) => {
    const items = d.items || [];
    if (!items.length) { box.innerHTML = '<p class="muted">还没有收到求助。</p>'; return; }
    box.innerHTML = items.map((r) => `<div class="expert-request-item">
      <div class="expert-request-head">
        <b>${esc(r.from_name || (r.anonymous ? '匿名同事' : r.from_user))}</b>
        <span class="badge">${REQ_LABEL[r.status] || r.status}</span>
        ${r.topic ? `<span class="chip">${esc(r.topic)}</span>` : ''}
      </div>
      <div class="muted">${esc(r.question || '')}</div>
      <div class="expert-actions">
        ${r.status === 'pending' ? `<button class="mini-btn" data-req-respond="${esc(r.request_id)}" data-req-action="accept">接受</button>
          <button class="mini-btn" data-req-respond="${esc(r.request_id)}" data-req-action="reject">拒绝</button>` : ''}
        ${r.status === 'accepted' ? `<button class="mini-btn" data-req-respond="${esc(r.request_id)}" data-req-action="done">标记完成</button>` : ''}
      </div>
    </div>`).join('');
  }).catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

// ============================================================= 详情区事件
function bindDetailActions() {
  const detail = $('expert-detail');
  if (!detail) return;
  detail.querySelectorAll('[data-expert-detail-close]').forEach((btn) => {
    btn.onclick = () => {
      detail.innerHTML = '';
      location.hash = '#/search?view=experts';
    };
  });
  const cancel = $('expert-request-cancel');
  if (cancel) cancel.onclick = () => { detail.innerHTML = ''; };
  const send = $('expert-request-send');
  if (send) {
    send.onclick = async () => {
      const q = ($('expert-request-q') || {}).value || '';
      if (!q.trim()) { toast('请先填写问题', true); return; }
      send.disabled = true;
      try {
        const r = await api('/api/experts/requests', {
          method: 'POST',
          body: JSON.stringify({
            to_user: send.dataset.expert,
            question: q.trim(),
            anonymous: !!($('expert-request-anon') || {}).checked,
          }),
        });
        toast(r.message || '已发送求助');
        const box = $('expert-request-box');
        if (box) box.innerHTML = `<p class="muted">${esc(r.message || '已发送')}。可在对方回复后通过消息中心查看。</p>`;
      } catch (err) {
        send.disabled = false;
        toast('发送失败：' + err.message, true);
      }
    };
  }
  detail.querySelectorAll('[data-req-respond]').forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await api(`/api/experts/requests/${encodeURIComponent(btn.dataset.reqRespond)}/respond`, {
          method: 'POST', body: JSON.stringify({ action: btn.dataset.reqAction }),
        });
        toast('已更新求助状态');
        loadInbox();
      } catch (err) {
        btn.disabled = false;
        toast('操作失败：' + err.message, true);
      }
    };
  });
}
