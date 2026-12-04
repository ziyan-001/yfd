/* 项目详情页（不占主导航，从概览 / 经验查询 / 问经验 / 我的回顾进入）。
   四个页签：项目概览 / 经验卡 / 知识资产包 / 成员与权限。
   权限由后端校验：非项目成员统一显示「项目不存在或无权访问」。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { pct, fmtDateTime, todayStr } from '../utils/format.js';
import { renderMarkdown } from '../utils/markdown.js';

let ctx = {
  projectId: '',
  tab: 'overview',
  detail: null,
  pack: null,
  status: null,
  versions: [],
  audit: [],
  diff: null,
  sectionEdit: null,
};

const TABS = [
  ['overview', '项目概览'],
  ['cards', '经验卡'],
  ['pack', '知识资产包'],
  ['members', '成员与权限'],
  ['access', '权限申请'],
];

const PACK_STATUS = {
  none: ['未生成', 'badge'], draft: ['草稿', 'badge-pending'],
  published: ['已发布', 'badge-ok'], stale: ['待刷新', 'badge-disputed'],
  withdrawn: ['已撤回', 'badge'], archived: ['历史版本', 'badge'],
};

const DOMAIN_LABEL = { it: '信息技术', investment: '投资研究' };
const ACCESS_STATUS = { pending: '待审核', approved: '已通过', rejected: '已拒绝', withdrawn: '已撤回' };
const AUDIT_LABEL = { create: '项目创建', access_request: '权限申请', access_reject: '拒绝权限申请', visibility: '可见范围变更', member_add: '添加成员', member_remove: '移除成员', card_promote: '经验卡转公开', card_review: '经验复核', dispute_resolve: '争议处理' };

const listState = { scope: 'me', items: [] };

export function render(root, params = {}) {
  ctx.projectId = (params.path && params.path[1]) || '';
  ctx.tab = (params.query && params.query.tab) || 'overview';
  if (!ctx.projectId) {
    renderList(root);
    return () => {};
  }
  root.innerHTML = '<div class="page"><p class="muted">加载项目详情…</p></div>';
  loadProject(root);
  return () => {};
}

// ============================================================= 项目列表（主导航入口）
function renderList(root) {
  root.innerHTML = `
    <div class="page project-page">
      <div class="page-head">
        <div>
          <h1>项目</h1>
          <p class="muted">按项目聚合经验卡与知识资产包；仅成员可进入项目详情。</p>
        </div>
        <div class="page-actions">
          <button class="primary-btn" id="pj-create-open">+ 新建项目</button>
          <button class="view-tab ${listState.scope === 'me' ? 'active' : ''}" data-pj-scope="me">我参与的</button>
          <button class="view-tab ${listState.scope === 'all' ? 'active' : ''}" data-pj-scope="all">全部项目</button>
        </div>
      </div>
      <section class="panel hidden" id="project-create-panel">
        <div class="panel-head"><h3>新建项目</h3><button class="link-btn" id="pj-create-cancel">取消</button></div>
        <div class="form-row"><label>项目名称</label><input id="pj-name" maxlength="80" placeholder="例如：支付链路稳定性治理" /></div>
        <div class="form-row"><label>领域</label><select id="pj-domain">
          <option value="it">信息技术</option>
          <option value="investment">投资研究</option>
        </select></div>
        <div class="form-row"><label>开始日期</label><input id="pj-start" type="date" /></div>
        <div class="form-row"><label>结束日期（可选）</label><input id="pj-end" type="date" /></div>
        <div class="form-row"><label>项目简介</label><textarea id="pj-desc" rows="3" placeholder="一句话说明项目目标与范围"></textarea></div>
        <div class="drawer-actions"><button class="primary-btn" id="pj-create-submit">创建项目</button></div>
      </section>
      <div id="project-list"><p class="muted">加载项目…</p></div>
    </div>`;
  root.querySelectorAll('[data-pj-scope]').forEach((btn) => {
    btn.onclick = () => {
      listState.scope = btn.dataset.pjScope;
      renderList(root);
    };
  });
  const panel = $('project-create-panel');
  $('pj-create-open').onclick = () => {
    panel.classList.remove('hidden');
    const start = $('pj-start');
    if (start && !start.value) start.value = todayStr();
    $('pj-name').focus();
  };
  $('pj-create-cancel').onclick = () => panel.classList.add('hidden');
  $('pj-create-submit').onclick = createProject;
  loadProjectList();
}

async function createProject() {
  const name = ($('pj-name').value || '').trim();
  if (!name) { toast('请填写项目名称', true); return; }
  const btn = $('pj-create-submit');
  btn.disabled = true;
  btn.textContent = '创建中…';
  try {
    const d = await api('/api/projects', {
      method: 'POST',
      body: JSON.stringify({
        name,
        domain: $('pj-domain').value,
        start_date: $('pj-start').value,
        end_date: $('pj-end').value,
        description: ($('pj-desc').value || '').trim(),
      }),
    });
    toast('项目已创建');
    location.hash = '#/projects/' + encodeURIComponent(d.project_id);
  } catch (e) {
    toast('创建失败：' + e.message, true);
    btn.disabled = false;
    btn.textContent = '创建项目';
  }
}

async function loadProjectList() {
  const box = $('project-list');
  if (!box) return;
  box.innerHTML = '<p class="muted">加载中…</p>';
  try {
    const d = await api('/api/projects?scope=' + encodeURIComponent(listState.scope));
    listState.items = d.items || [];
    if (!listState.items.length) {
      box.innerHTML = `<div class="panel"><p class="muted">${listState.scope === 'me'
        ? '当前尚未参与项目，可从「全部项目」浏览或联系负责人加入。'
        : '暂无项目。'}</p></div>`;
      return;
    }
    box.innerHTML = `<div class="project-list-grid">${listState.items.map((p) => {
      const head = `<div class="project-list-head">
        <b>${esc(p.name || '未命名项目')}</b>
        <span class="badge ${p.status === 'active' ? 'badge-ok' : 'badge'}">${p.status === 'active' ? '进行中' : '已归档'}</span>
      </div>
      <div class="muted">${esc(DOMAIN_LABEL[p.domain] || '业务项目')} · ${esc(p.start_date || '')} ~ ${esc(p.end_date || '至今')}</div>`;
      if (p.is_member) {
        return `<a class="panel project-list-card" href="#/projects/${encodeURIComponent(p.project_id)}">
          ${head}
          <div class="project-list-foot">
            <span class="chip">${p.is_owner ? '负责人' : '成员'}</span>
            <span class="muted">${esc(p.owner_name || p.owner_id || '')}</span>
          </div>
        </a>`;
      }
      return `<div class="panel project-list-card">
        ${head}
        <div class="project-list-foot">
          <span class="chip">非成员</span>
          <button class="mini-btn" data-request-access="${esc(p.project_id)}" ${p.request_pending ? 'disabled' : ''}>${p.request_pending ? '已申请，等待审核' : '申请权限'}</button>
        </div>
      </div>`;
    }).join('')}</div>`;
    box.querySelectorAll('[data-request-access]').forEach((btn) => {
      btn.onclick = async () => {
        const reason = window.prompt('申请理由（可选）', '需要参考项目中的经验与知识资产');
        if (reason === null) return;
        btn.disabled = true;
        try {
          const r = await api('/api/projects/' + encodeURIComponent(btn.dataset.requestAccess)
            + '/access-requests', {
            method: 'POST', body: JSON.stringify({ reason: reason.trim() }),
          });
          toast(r.message || '申请已提交');
          btn.textContent = '已申请，等待审核';
        } catch (e) {
          toast('申请失败：' + e.message, true);
          btn.disabled = false;
        }
      };
    });
  } catch (e) {
    box.innerHTML = `<div class="panel"><p class="muted">加载失败：${esc(e.message)}</p></div>`;
  }
}

async function loadProject(root) {
  try {
    const [detail, status, versions, audit] = await Promise.all([
      api('/api/projects/' + encodeURIComponent(ctx.projectId)),
      api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/status').catch(() => null),
      api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/versions').catch(() => ({ items: [] })),
      api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/audit?limit=50').catch(() => ({ items: [] })),
    ]);
    ctx.detail = detail;
    ctx.status = status;
    ctx.versions = versions.items || [];
    ctx.audit = audit.items || [];
    renderShell(root);
    loadTab(root);
  } catch (e) {
    root.innerHTML = `<div class="page"><div class="panel access-denied">
      <h2>项目不存在或无权访问</h2>
      <p class="muted">项目详情与知识资产包只对项目成员开放；成员被移除后会立即失效。</p>
      <a class="mini-btn" href="#/home">返回概览</a>
    </div></div>`;
  }
}

function renderShell(root) {
  const p = ctx.detail.project || {};
  const isOwner = p.viewer_role === 'owner';
  if (ctx.tab === 'access' && !isOwner) ctx.tab = 'overview';
  const tabs = TABS.filter(([k]) => k !== 'access' || isOwner);
  const packStatus = (ctx.status && ctx.status.status) || 'none';
  const badge = PACK_STATUS[packStatus] || ['未生成', 'badge'];
  root.innerHTML = `
    <div class="page project-page">
      <div class="page-head">
        <div>
          <div class="crumbs"><a href="#/home">概览</a> / <a href="#/projects">项目</a> / 详情</div>
          <h1>${esc(p.name || ctx.projectId)}</h1>
          <p class="muted">${esc(DOMAIN_LABEL[p.domain] || '业务项目')} · ${esc(p.status === 'active' ? '进行中' : '已归档')} · ${esc(p.start_date || '')} ~ ${esc(p.end_date || '至今')} · 负责人 ${esc(p.owner_name || '项目负责人')}</p>
        </div>
        <div class="page-actions">
          <span class="badge ${badge[1]}">资产包：${esc(badge[0])}</span>
          <a class="mini-btn" href="#/chat?project=${encodeURIComponent(ctx.projectId)}">💬 在项目内提问</a>
        </div>
      </div>
      <div class="view-tabs">
        ${tabs.map(([k, t]) => `<button class="view-tab ${ctx.tab === k ? 'active' : ''}" data-ptab="${k}">${t}${k === 'access' && p.pending_access_count ? ` (${p.pending_access_count})` : ''}</button>`).join('')}
      </div>
      <div id="project-body"></div>
    </div>`;
  root.querySelectorAll('[data-ptab]').forEach((btn) => {
    btn.onclick = () => {
      ctx.tab = btn.dataset.ptab;
      ctx.diff = null;
      history.replaceState(null, '', `#/projects/${encodeURIComponent(ctx.projectId)}?tab=${ctx.tab}`);
      renderShell(root);
      loadTab(root);
    };
  });
}

function loadTab(root) {
  if (ctx.tab === 'cards') loadCards();
  else if (ctx.tab === 'pack') loadPack();
  else if (ctx.tab === 'members') renderMembers();
  else if (ctx.tab === 'access') loadAccessTab();
  else renderOverview();
}

// ============================================================= 概览
function renderOverview() {
  const box = $('project-body');
  if (!box) return;
  const d = ctx.detail;
  const p = d.project || {};
  const pack = d.pack || {};
  const badge = PACK_STATUS[pack.status] || ['未生成', 'badge'];
  box.innerHTML = `
    <div class="project-grid">
      <section class="panel">
        <h3>项目简介与目标</h3>
        <div class="md">${renderMarkdown(p.description || '暂无项目简介')}</div>
        ${p.sensitivity_notes ? `<p class="muted">敏感说明：${esc(p.sensitivity_notes)}</p>` : ''}
      </section>
      <aside class="panel">
        <h3>项目概况</h3>
        <div class="project-meta">
          <div><span>领域</span><b>${esc(DOMAIN_LABEL[p.domain] || '业务项目')}</b></div>
          <div><span>状态</span><b>${esc(p.status === 'active' ? '进行中' : '已归档')}</b></div>
          <div><span>周期</span><b>${esc(p.start_date || '')} ~ ${esc(p.end_date || '至今')}</b></div>
          <div><span>负责人</span><b>${esc(p.owner_name || '项目负责人')}</b></div>
          <div><span>当前角色</span><b>${p.viewer_role === 'owner' ? '负责人' : '成员'}</b></div>
        </div>
        <h4>成员</h4>
        <div class="chips">${(d.members || []).map((m) => `<a class="chip chip-link" href="#/experts/${encodeURIComponent(m.user_id)}">${esc(m.name)}${m.role === 'owner' ? ' · 负责人' : ''}</a>`).join('') || '<span class="muted">暂无成员</span>'}</div>
        <h4>知识资产</h4>
        <div class="project-meta">
          <div><span>项目经验卡</span><b>${d.card_count || 0}</b></div>
          <div><span>最近更新</span><b>${esc(d.last_card_update || '—')}</b></div>
          <div><span>资产包</span><b><span class="badge ${badge[1]}">${esc(badge[0])}</span></b></div>
          <div><span>可见范围</span><b>${esc(pack.visibility_label || '项目私有')}</b></div>
        </div>
        <div class="project-actions">
          <button class="primary-btn" id="ov-generate">${pack.status === 'none' ? '生成资产包草稿' : '查看资产包'}</button>
          <a class="mini-btn" href="#/review?view=contributed">个人贡献卡</a>
        </div>
        ${pack.status === 'stale' ? '<p class="muted">项目知识有更新，资产包已标记待刷新，确认后发布新版本。</p>' : ''}
      </aside>
    </div>
    <section class="panel">
      <div class="panel-head"><h3>最近动态</h3><span class="muted">来自项目资产包与经验卡</span></div>
      <div class="project-meta">
        <div><span>待处理事件</span><b>${pack.pending_events || 0}</b></div>
        <div><span>上次生成</span><b>${esc(fmtDateTime(pack.last_generated_at))}</b></div>
        <div><span>最新版本</span><b>${pack.latest ? 'v' + pack.latest.version + ' · ' + (PACK_STATUS[pack.latest.status] || [pack.latest.status])[0] : '—'}</b></div>
      </div>
    </section>`;
  const gen = $('ov-generate');
  if (gen) {
    gen.onclick = () => {
      if (pack.status === 'none') generatePack();
      else { ctx.tab = 'pack'; renderShell(document.getElementById('app')); loadTab(document.getElementById('app')); }
    };
  }
}

// ============================================================= 经验卡
function loadCards() {
  const box = $('project-body');
  if (!box) return;
  box.innerHTML = `
    <div class="panel">
      <div class="panel-head"><h3>项目经验卡</h3><a class="mini-btn" href="#/chat?project=${encodeURIComponent(ctx.projectId)}">项目模式提问</a></div>
      <div class="filters">
        <label>主题<select id="pc-topic"><option value="">全部</option></select></label>
        <label>起<input type="date" id="pc-from" class="plain-input" /></label>
        <label>止<input type="date" id="pc-to" class="plain-input" /></label>
        <label>最低置信<input type="number" id="pc-conf" class="plain-input" min="0" max="1" step="0.1" placeholder="0-1" style="width:80px" /></label>
        <label>关键词<input id="pc-q" class="plain-input" placeholder="标题 / 正文" /></label>
        <button class="mini-btn" id="pc-search">筛选</button>
      </div>
      <div id="pc-list"><p class="muted">加载中…</p></div>
    </div>`;

  const params = new URLSearchParams();
  const from = $('pc-from').value;
  const to = $('pc-to').value;
  const conf = $('pc-conf').value;
  const topic = $('pc-topic').value;
  const q = $('pc-q').value.trim();
  if (from) params.set('date_from', from);
  if (to) params.set('date_to', to);
  if (conf) params.set('min_confidence', conf);
  if (topic) params.set('topic', topic);
  if (q) params.set('q', q);
  api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/cards?' + params.toString()).then((d) => {
    const topics = d.topics || [];
    const sel = $('pc-topic');
    if (sel) {
      sel.innerHTML = '<option value="">全部</option>'
        + topics.map((t) => `<option value="${esc(t)}" ${t === topic ? 'selected' : ''}>${esc(t)}</option>`).join('');
    }
    const items = d.items || [];
    const role = (ctx.detail.project || {}).viewer_role;
    const me = state.callerId || '';
    const canPromote = (c) => !c.disputed && (role === 'owner' || (me && c.contributor_id === me));
    $('pc-list').innerHTML = items.length ? items.map((c) => `
      <div class="card" data-open-card="${esc(c.card_id)}">
        <div class="card-head"><div style="flex:1">
          <div class="card-title">${esc(c.question)}</div>
          <div class="badges">
            <span class="badge badge-conf">置信 ${pct(c.confidence)}</span>
            ${c.disputed ? '<span class="badge badge-disputed">⚠ 争议</span>' : ''}
            ${(c.tags || []).slice(0, 4).map((t) => `<span class="chip">${esc(t)}</span>`).join('')}
          </div>
        </div></div>
        <div class="card-snippet">${esc(c.solution || '')}</div>
        <div class="card-foot">
          <button class="mini-btn" data-ask-card="${esc(c.card_id)}">💬 就这条继续问</button>
          ${canPromote(c) ? `<button class="mini-btn" data-promote-card="${esc(c.card_id)}">转为公开卡</button>` : ''}
          <a class="contributor-link" href="#/experts/${encodeURIComponent(c.contributor_id || '')}">👤 ${esc(c.contributor_name || '贡献人')}</a>
          <span class="muted">${esc(c.contributed_date || '')}</span>
        </div>
      </div>`).join('') : '<p class="muted">该项目暂无经验卡。新团队卡发布后会自动出现在这里。</p>';
    $('pc-list').querySelectorAll('[data-promote-card]').forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        if (!window.confirm('转为公开卡后，该经验会进入公开知识库；项目内原卡保持不变，相同内容在公开库只展示一次。确认继续？')) return;
        btn.disabled = true;
        btn.textContent = '转换中…';
        try {
          const r = await api('/api/cards/' + encodeURIComponent(btn.dataset.promoteCard) + '/promote', {
            method: 'POST', body: JSON.stringify({ confirm: true }),
          });
          toast(r.message || (r.existing ? '公开库已存在相同内容' : '已转为公开卡'));
          btn.textContent = '已在公开库';
        } catch (err) {
          btn.disabled = false;
          btn.textContent = '转为公开卡';
          toast('转换失败：' + err.message, true);
        }
      };
    });
  }).catch((e) => { $('pc-list').innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
  $('pc-search').onclick = () => loadCards();
}

// ============================================================= 资产包
function loadPack() {
  const box = $('project-body');
  if (!box) return;
  box.innerHTML = '<div class="panel"><p class="muted">加载知识资产包…</p></div>';
  Promise.all([
    api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack').catch((e) => ({ error: e })),
    api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/status').catch(() => null),
    api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/versions').catch(() => ({ items: [] })),
    api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/audit?limit=50').catch(() => ({ items: [] })),
  ]).then(([pack, status, versions, audit]) => {
    ctx.pack = pack && !pack.error ? pack : null;
    ctx.status = status || ctx.status;
    ctx.versions = (versions && versions.items) || [];
    ctx.audit = (audit && audit.items) || [];
    renderPack();
  });
}

function renderPack() {
  const box = $('project-body');
  if (!box) return;
  const st = ctx.status || {};
  const badge = PACK_STATUS[st.status] || ['未生成', 'badge'];
  const role = (ctx.detail.project || {}).viewer_role;
  const pack = ctx.pack;
  const versionOpts = ctx.versions.map((v) => `<option value="${v.version}" ${pack && pack.pack && v.version === pack.pack.version ? 'selected' : ''}>v${v.version} · ${(PACK_STATUS[v.status] || [v.status])[0]} · ${esc(fmtDateTime(v.updated_at))}</option>`).join('');

  let head = `<section class="panel pack-head">
    <div class="panel-head">
      <div><h3>知识资产包</h3>
        <p class="muted">${esc(st.visibility_label || '项目私有（仅项目成员）')} · ${esc(st.last_generated_at ? '上次生成 ' + fmtDateTime(st.last_generated_at) : '尚未生成')}</p>
      </div>
      <div class="pack-actions">
        <span class="badge ${badge[1]}">${esc(st.status_label || badge[0])}</span>
        ${st.status === 'none' ? '<button class="primary-btn" data-pack-action="generate">生成草稿</button>' : ''}
        ${st.status !== 'none' ? '<button class="mini-btn" data-pack-action="generate">生成/刷新草稿</button>' : ''}
        ${pack && pack.pack && pack.pack.status === 'draft' ? '<button class="mini-btn" data-pack-action="refresh">章节增量刷新</button>' : ''}
        ${pack && pack.pack && pack.pack.status === 'draft' && role === 'owner' ? '<button class="primary-btn" data-pack-action="publish">发布</button>' : ''}
        ${pack && pack.pack && pack.pack.status === 'published' && role === 'owner' ? '<button class="mini-btn" data-pack-action="withdraw">撤回发布</button>' : ''}
        ${pack && pack.pack && ['draft', 'published', 'stale'].includes(pack.pack.status) ? '<button class="mini-btn" data-pack-action="export">导出 Markdown</button>' : ''}
        ${ctx.versions.length > 1 ? '<button class="mini-btn" data-pack-action="diff">版本对比</button>' : ''}
      </div>
    </div>
    ${ctx.versions.length ? `<div class="pack-version-row">
      <label>历史版本<select id="pack-version">${versionOpts}</select></label>
      <span class="muted">旧版本保留，可对比后回滚发布。</span>
    </div>` : ''}
  </section>`;

  if (!pack) {
    box.innerHTML = head + `<section class="panel"><p class="muted">尚未生成资产包。点击「生成草稿」按九章节规则自动汇总团队卡、项目碎片、待办与角色。生成只产生草稿，需负责人确认后发布。</p></section>`;
    bindPackActions();
    return;
  }

  const sections = pack.sections || [];
  const body = sections.map((s) => {
    const items = s.items || [];
    const edit = pack.pack.status === 'draft';
    return `<details class="pack-section" open data-section="${esc(s.section_type)}">
      <summary><b>${esc(s.title)}</b><span class="muted">${items.length} 条</span>
        ${edit ? `<button class="mini-btn" data-edit-section="${esc(s.section_type)}">编辑正文</button>` : ''}
      </summary>
      <div class="md pack-body">${renderMarkdown(s.body || '')}</div>
      <div class="pack-items">
        ${items.map((it) => `<div class="pack-item">
          <div class="pack-item-title">${esc(it.title || it.id)}</div>
          <div class="pack-item-text">${esc(it.text || '')}</div>
          ${(it.key_points || []).length ? `<ul>${it.key_points.slice(0, 5).map((k) => `<li>${esc(k)}</li>`).join('')}</ul>` : ''}
          <div class="pack-evidence">
            ${(it.evidence || []).map((e) => e.type === 'card'
              ? `<button class="link-btn" data-open-card="${esc(e.ref_id)}">📄 ${esc(e.title || e.ref_id)}</button>`
              : `<span class="chip">${esc(e.type)} ${esc(e.ref_id)}</span>`).join('')}
            ${it.confidence != null ? `<span class="muted">置信 ${pct(it.confidence)}</span>` : ''}
            ${edit ? `<button class="mini-btn" data-edit-item="${esc(it.id)}" data-item-section="${esc(s.section_type)}">编辑</button>
              <button class="mini-btn" data-del-item="${esc(it.id)}" data-item-section="${esc(s.section_type)}">删除</button>` : ''}
          </div>
        </div>`).join('') || '<p class="muted">待补充：当前没有足够证据，未用低质内容凑数。</p>'}
      </div>
    </details>`;
  }).join('');

  box.innerHTML = head + `<section class="panel pack-panel">${body || '<p class="muted">暂无章节。</p>'}</section>`
    + `<section class="panel"><div class="panel-head"><h3>操作记录</h3><span class="muted">生成 / 编辑 / 发布 / 撤回 / 导出 / 权限变更</span></div>
      <div class="audit-list">${ctx.audit.length ? ctx.audit.map((a) => `<div class="audit-row">
        <span class="badge">${esc(a.action_label || AUDIT_LABEL[a.action] || '权限变更')}</span>
        <span>${esc(a.actor_name || '成员')}</span>
        <span class="muted">${esc(fmtDateTime(a.created_at))}</span>
        <span class="muted">${esc(a.detail || '')}</span>
      </div>`).join('') : '<p class="muted">暂无操作记录。</p>'}</div>
    </section>`
    + (ctx.diff ? renderDiff() : '');

  bindPackActions();
}

function bindPackActions() {
  document.querySelectorAll('[data-pack-action]').forEach((btn) => {
    btn.onclick = () => {
      const action = btn.dataset.packAction;
      if (action === 'generate') generatePack();
      else if (action === 'refresh') packAction('refresh', '/pack/refresh', 'POST');
      else if (action === 'publish') packAction('publish');
      else if (action === 'withdraw') packAction('withdraw');
      else if (action === 'export') exportPack();
      else if (action === 'diff') loadDiff();
    };
  });
  const ver = $('pack-version');
  if (ver) {
    ver.onchange = () => {
      api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack?version=' + encodeURIComponent(ver.value))
        .then((p) => { ctx.pack = p; renderPack(); })
        .catch((e) => toast(e.message, true));
    };
  }
  document.querySelectorAll('[data-edit-section]').forEach((btn) => {
    btn.onclick = (e) => { e.preventDefault(); startSectionEdit(btn.dataset.editSection); };
  });
  document.querySelectorAll('[data-edit-item]').forEach((btn) => {
    btn.onclick = () => editItem(btn.dataset.itemSection, btn.dataset.editItem);
  });
  document.querySelectorAll('[data-del-item]').forEach((btn) => {
    btn.onclick = () => deleteItem(btn.dataset.itemSection, btn.dataset.delItem);
  });
}

async function generatePack() {
  try {
    const r = await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/generate', {
      method: 'POST', body: JSON.stringify({}),
    });
    ctx.pack = null;
    toast('已生成草稿 v' + r.version + '（草稿需负责人确认后发布）');
    await loadProject(document.getElementById('app'));
    ctx.tab = 'pack';
    renderShell(document.getElementById('app'));
    loadTab(document.getElementById('app'));
  } catch (e) {
    toast('生成失败：' + e.message, true);
  }
}

async function packAction(name) {
  const pid = ctx.pack && ctx.pack.pack ? ctx.pack.pack.pack_id : '';
  if (!pid) return;
  const base = '/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/' + encodeURIComponent(pid);
  try {
    if (name === 'refresh') await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/refresh?pack_id=' + encodeURIComponent(pid), { method: 'POST' });
    else if (name === 'publish') await api(base + '/publish', { method: 'POST' });
    else if (name === 'withdraw') await api(base + '/withdraw', { method: 'POST' });
    toast(name === 'publish' ? '已发布' : name === 'withdraw' ? '已撤回，历史版本保留' : '已刷新');
    await loadProject(document.getElementById('app'));
    ctx.tab = 'pack';
    renderShell(document.getElementById('app'));
    loadTab(document.getElementById('app'));
  } catch (e) {
    toast('操作失败：' + e.message, true);
  }
}

function startSectionEdit(sectionType) {
  const sec = (ctx.pack.sections || []).find((s) => s.section_type === sectionType);
  if (!sec) return;
  const host = document.querySelector(`details[data-section="${sectionType}"]`);
  if (!host) return;
  const bodyBox = host.querySelector('.pack-body');
  const original = sec.body || '';
  bodyBox.innerHTML = `<textarea class="pack-edit" rows="12">${esc(original)}</textarea>
    <div class="project-actions"><button class="primary-btn" data-save-section>保存</button>
    <button class="mini-btn" data-cancel-section>取消</button></div>`;
  bodyBox.querySelector('[data-save-section]').onclick = async () => {
    const text = bodyBox.querySelector('textarea').value;
    try {
      await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/' + encodeURIComponent(ctx.pack.pack.pack_id)
        + '/sections/' + encodeURIComponent(sectionType), {
        method: 'PUT', body: JSON.stringify({ body: text }),
      });
      toast('章节已保存并记录审计');
      loadPack();
    } catch (e) { toast('保存失败：' + e.message, true); }
  };
  bodyBox.querySelector('[data-cancel-section]').onclick = () => { bodyBox.innerHTML = renderMarkdown(original); };
}

async function editItem(sectionType, itemId) {
  const sec = (ctx.pack.sections || []).find((s) => s.section_type === sectionType);
  const item = (sec && sec.items || []).find((i) => i.id === itemId);
  if (!item) return;
  const next = window.prompt('编辑条目正文（保存后写审计）', item.text || '');
  if (next === null) return;
  const items = (sec.items || []).map((i) => i.id === itemId ? { ...i, text: next } : i);
  try {
    await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/' + encodeURIComponent(ctx.pack.pack.pack_id)
      + '/sections/' + encodeURIComponent(sectionType), {
      method: 'PUT', body: JSON.stringify({ items }),
    });
    toast('条目已更新');
    loadPack();
  } catch (e) { toast('保存失败：' + e.message, true); }
}

async function deleteItem(sectionType, itemId) {
  if (!window.confirm('确认删除该条目？操作会写入审计记录。')) return;
  try {
    await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/' + encodeURIComponent(ctx.pack.pack.pack_id)
      + '/sections/' + encodeURIComponent(sectionType) + '/items/' + encodeURIComponent(itemId), { method: 'DELETE' });
    toast('条目已删除');
    loadPack();
  } catch (e) { toast('删除失败：' + e.message, true); }
}

async function exportPack() {
  if (!ctx.pack || !ctx.pack.pack) return;
  try {
    const r = await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/export?pack_id='
      + encodeURIComponent(ctx.pack.pack.pack_id) + '&format=markdown');
    const blob = new Blob([r.content], { type: 'text/markdown;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = r.filename || 'knowledge_pack.md';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 3000);
    toast('已导出 Markdown，导出记录已写入审计');
  } catch (e) {
    toast('导出失败：' + e.message, true);
  }
}

async function loadDiff() {
  try {
    const r = await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/diff');
    ctx.diff = r;
    renderPack();
    const el = document.querySelector('.pack-diff');
    if (el) el.scrollIntoView({ behavior: 'smooth' });
  } catch (e) { toast(e.message, true); }
}

function renderDiff() {
  const d = ctx.diff || {};
  const rows = (d.sections || []).map((s) => `<div class="diff-section">
    <h4>${esc(s.title)} <span class="muted">新增 ${s.added.length} · 删除 ${s.removed.length} · 修改 ${s.changed.length}</span></h4>
    ${s.added.map((i) => `<div class="diff-row add">+ ${esc(i.title || i.id)}</div>`).join('')}
    ${s.removed.map((i) => `<div class="diff-row del">- ${esc(i.title || i.id)}</div>`).join('')}
    ${s.changed.map((c) => `<div class="diff-row mod">~ ${esc(c.id)}：${esc((c.after || '').slice(0, 120))}</div>`).join('')}
  </div>`).join('');
  return `<section class="panel pack-diff">
    <div class="panel-head"><h3>版本对比</h3>
      <button class="mini-btn" id="close-diff">关闭</button></div>
    <p class="muted">${d.from ? 'v' + d.from.version : '无上一版'} → ${d.to ? 'v' + d.to.version : ''}</p>
    ${rows || '<p class="muted">两个版本内容一致。</p>'}
  </section>`;
}

// 差异关闭按钮在主渲染后补绑
document.addEventListener('click', (e) => {
  if (e.target && e.target.id === 'close-diff') {
    ctx.diff = null;
    renderPack();
  }
});

// ============================================================= 成员与权限
async function loadAccessTab() {
  const box = $('project-body');
  if (!box) return;
  box.innerHTML = '<p class="muted">加载权限申请…</p>';
  try {
    const d = await api('/api/projects/' + encodeURIComponent(ctx.projectId)
      + '/access-requests?status=all');
    const items = d.items || [];
    const pending = items.filter((x) => x.status === 'pending');
    const history = items.filter((x) => x.status !== 'pending').slice(0, 8);
    box.innerHTML = `
      <section class="panel">
        <div class="panel-head"><h3>待审核权限申请</h3><span class="muted">通过后自动加入项目并通知申请人</span></div>
        <div class="member-list">
          ${pending.map((it) => `<div class="member-row">
            <span><a class="chip chip-link" href="#/experts/${encodeURIComponent(it.user_id)}">${esc(it.user_name || it.user_id)}</a>
              <span class="muted">${esc(it.reason || '未填写申请理由')}</span></span>
            <span class="muted">${esc(fmtDateTime(it.created_at))}</span>
            <span>
              <button class="mini-btn" data-access-decide="approved" data-project-id="${esc(ctx.projectId)}" data-request-id="${esc(it.request_id)}">通过</button>
              <button class="mini-btn" data-access-decide="rejected" data-project-id="${esc(ctx.projectId)}" data-request-id="${esc(it.request_id)}">拒绝</button>
            </span>
          </div>`).join('') || '<p class="muted">暂无待审核申请。</p>'}
        </div>
      </section>
      <section class="panel">
        <div class="panel-head"><h3>最近处理</h3><span class="muted">审批留痕</span></div>
        <div class="member-list">
          ${history.map((it) => `<div class="member-row">
            <span><a class="chip chip-link" href="#/experts/${encodeURIComponent(it.user_id)}">${esc(it.user_name || it.user_id)}</a>
              <span class="muted">${esc(it.reason || '未填写申请理由')}</span></span>
            <span class="badge ${it.status === 'approved' ? 'badge-ok' : 'badge'}">${esc(ACCESS_STATUS[it.status] || it.status)}</span>
            <span class="muted">${esc(fmtDateTime(it.decided_at || it.created_at))}</span>
          </div>`).join('') || '<p class="muted">暂无处理记录。</p>'}
        </div>
      </section>`;
    bindAccessDecide(box, refreshProjectAccess);
  } catch (e) {
    box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
  }
}

async function refreshProjectAccess() {
  await loadProject($('app'));
  ctx.tab = 'access';
  renderShell($('app'));
  loadTab($('app'));
}

function bindAccessDecide(container, onDone) {
  container.querySelectorAll('[data-access-decide]').forEach((btn) => {
    btn.onclick = async () => {
      const action = btn.dataset.accessDecide === 'approved' ? 'approve' : 'reject';
      btn.disabled = true;
      try {
        await api('/api/projects/' + encodeURIComponent(btn.dataset.projectId)
          + '/access-requests/' + encodeURIComponent(btn.dataset.requestId), {
          method: 'POST', body: JSON.stringify({ action }),
        });
        toast(action === 'approve' ? '已通过权限申请' : '已拒绝权限申请');
        if (onDone) await onDone();
      } catch (e) {
        toast('处理失败：' + e.message, true);
        btn.disabled = false;
      }
    };
  });
}

function renderMembers() {
  const box = $('project-body');
  if (!box) return;
  const d = ctx.detail;
  const role = (d.project || {}).viewer_role;
  const st = ctx.status || {};
  const members = d.members || [];
  box.innerHTML = `
    <section class="panel">
      <div class="panel-head"><h3>项目成员</h3><span class="muted">负责人可调整成员；成员退出后立即失去访问权</span></div>
      <div class="member-list">
        ${members.map((m) => `<div class="member-row">
          <span><a class="chip chip-link" href="#/experts/${encodeURIComponent(m.user_id)}">${esc(m.name)}</a>
            <span class="muted">工号 ${esc(m.user_id)}</span></span>
          <span class="badge ${m.role === 'owner' ? 'badge-auth' : 'badge'}">${m.role === 'owner' ? '负责人' : '成员'}</span>
          <span class="muted">加入 ${esc(fmtDateTime(m.joined_at).slice(0, 10))}</span>
          ${role === 'owner' && m.role !== 'owner' ? `<button class="mini-btn" data-remove-member="${esc(m.user_id)}">移除</button>` : ''}
        </div>`).join('') || '<p class="muted">暂无成员。</p>'}
      </div>
      ${role === 'owner' ? `<div class="member-add">
        <input id="new-member" class="plain-input" placeholder="输入工号，如 emp_003" />
        <button class="mini-btn" id="add-member">添加成员</button>
      </div>` : ''}
    </section>
    <section class="panel">
      <div class="panel-head"><h3>资产包可见范围</h3><span class="muted">默认项目私有</span></div>
      <div class="filters">
        <label>可见范围
          <select id="pack-visibility" ${role === 'owner' ? '' : 'disabled'}>
            <option value="project" ${st.visibility === 'project' ? 'selected' : ''}>项目私有（仅项目成员）</option>
            <option value="domain" ${st.visibility === 'domain' ? 'selected' : ''}>领域可见（需负责人确认）</option>
            <option value="company" ${st.visibility === 'company' ? 'selected' : ''}>全公司可见（需负责人确认）</option>
          </select>
        </label>
        ${role === 'owner' ? '<button class="mini-btn" id="save-visibility">保存可见范围</button>' : ''}
      </div>
      <p class="muted">修改可见范围会写入审计日志；当前项目页与资产包接口仍只对项目成员开放，领域/全公司可见用于后续导出与共享场景。</p>
    </section>
    <section class="panel">
      <div class="panel-head"><h3>权限审计</h3><span class="muted">成员与可见范围变更</span></div>
      <div class="audit-list">${(ctx.audit || []).filter((a) => ['visibility', 'member_add', 'member_remove', 'access_request', 'access_reject'].includes(a.action)).map((a) => `<div class="audit-row">
        <span class="badge">${esc(a.action_label || AUDIT_LABEL[a.action] || '权限变更')}</span>
        <span>${esc(a.actor_name || '成员')}</span>
        <span class="muted">${esc(fmtDateTime(a.created_at))}</span>
        <span class="muted">${esc(a.detail || '')}</span>
      </div>`).join('') || '<p class="muted">暂无权限变更记录。</p>'}</div>
    </section>`;

  const add = $('add-member');
  if (add) {
    add.onclick = async () => {
      const uid = ($('new-member') || {}).value || '';
      if (!uid.trim()) { toast('请填写工号', true); return; }
      try {
        await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/members', {
          method: 'POST', body: JSON.stringify({ user_id: uid.trim(), role: 'member' }),
        });
        toast('成员已添加');
        await loadProject(document.getElementById('app'));
        ctx.tab = 'members';
        renderShell(document.getElementById('app'));
        loadTab(document.getElementById('app'));
      } catch (e) { toast('添加失败：' + e.message, true); }
    };
  }
  document.querySelectorAll('[data-remove-member]').forEach((btn) => {
    btn.onclick = async () => {
      if (!window.confirm('确认移除该成员？移除后立即失去项目与资产包访问权。')) return;
      try {
        await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/members/' + encodeURIComponent(btn.dataset.removeMember), { method: 'DELETE' });
        toast('成员已移除');
        await loadProject(document.getElementById('app'));
        ctx.tab = 'members';
        renderShell(document.getElementById('app'));
        loadTab(document.getElementById('app'));
      } catch (e) { toast('移除失败：' + e.message, true); }
    };
  });
  const save = $('save-visibility');
  if (save) {
    save.onclick = async () => {
      const v = $('pack-visibility').value;
      const confirm = v !== 'project' ? window.confirm('开启领域/全公司可见属于扩大范围操作，确认继续？') : false;
      try {
        await api('/api/projects/' + encodeURIComponent(ctx.projectId) + '/pack/visibility', {
          method: 'PUT', body: JSON.stringify({ visibility: v, confirm }),
        });
        toast('可见范围已更新并记录审计');
        loadProject(document.getElementById('app'));
      } catch (e) { toast('保存失败：' + e.message, true); }
    };
  }
}
