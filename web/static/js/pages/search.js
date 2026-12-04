/* 经验查询：统一「找知识 / 找人」入口。
   - 结果类型：经验 / 专家 / 全部（默认经验）
   - 卡片与专家两套排序，不混算分数；搜索有结果时在卡片下方补「相关专家」
   - 零结果时用专家卡兜底；未公开专家由后端隐私过滤。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc } from '../utils/dom.js';
import { pct, confColor, fmtTs } from '../utils/format.js';
import { openDetail } from '../components/drawer.js';
import { expertSuggestHTML, expertListHTML } from '../components/expertCard.js';

const DOMAIN_LABEL = { it: '信息技术', investment: '投资研究' };
const CLASS_LABEL = { L0: '公开', L1: '内部', L2: '秘密', L3: '机密', L4: '绝密' };

let results = [];
let byId = {};
let requestSeq = 0;
let currentMode = 'title';
let currentView = 'experience';

const VIEWS = [
  ['experience', '经验'],
  ['expert', '专家'],
  ['all', '全部'],
];

const DOMAIN_LABELS = { it: '技术域', investment: '投资域' };
const domainLabel = (d) => DOMAIN_LABELS[d] || d || '未识别';

function getHistory() {
  try { return JSON.parse(localStorage.getItem('kb_search_history') || '[]'); } catch (e) { return []; }
}

function pushHistory(q) {
  q = (q || '').trim();
  if (!q) return;
  let h = getHistory().filter((x) => x !== q);
  h.unshift(q);
  h = h.slice(0, 8);
  localStorage.setItem('kb_search_history', JSON.stringify(h));
}

function renderHistory() {
  const h = getHistory();
  const box = $('search-history');
  if (!box) return;
  if (!h.length) { box.classList.add('hidden'); return; }
  box.innerHTML = h.map((q) => `<div class="history-item" data-q="${esc(q)}">🕘 ${esc(q)}</div>`).join('');
  box.classList.remove('hidden');
}

function normalizeView(v) {
  if (v === 'experts') return 'expert';
  return VIEWS.some(([k]) => k === v) ? v : 'experience';
}

export function render(root, params = {}) {
  const query = params.query || {};
  currentView = normalizeView(query.view || 'experience');
  root.innerHTML = `
    <div class="page">
      <div class="page-head">
        <div><h1>经验查询</h1><p class="muted">支持经验卡片与专家双通道检索，两套结果独立排序。</p></div>
      </div>
      <div class="search-bar">
        <div class="search-input-wrap">
          <input id="search-input" type="text" placeholder="输入问题或主题关键词，例如：缓存穿透、Redis 集群故障" autocomplete="off" />
          <div id="search-history" class="history-dropdown hidden"></div>
        </div>
        <button id="search-btn" class="primary-btn">🔍 搜索</button>
      </div>
      <div class="search-modes">
        ${VIEWS.map(([k, t]) => `<button class="view-tab ${currentView === k ? 'active' : ''}" data-result-view="${k}">${t}</button>`).join('')}
        <span class="mode-sep"></span>
        <button class="view-tab ${currentMode === 'title' ? 'active' : ''}" data-search-mode="title">标题检索</button>
        <button class="view-tab ${currentMode === 'fulltext' ? 'active' : ''}" data-search-mode="fulltext">全文检索</button>
        <span id="mode-hint" class="muted">${currentMode === 'title' ? '按问题标题匹配，适合找同类问题' : '语义 + 关键词混合，覆盖正文内容'}</span>
      </div>
      <div class="filters" id="exp-filters">
        <label>知识范围
          <select id="scope-select">
            <option value="all">全部知识</option>
            <option value="public">公开知识</option>
            <option value="personal">个人知识</option>
          </select>
        </label>
        <label>检索域
          <select id="domain-scope" title="检索域范围：默认仅检索本人所属领域">
            <option value="own" selected>本域</option>
            <option value="all">全域</option>
          </select>
        </label>
        <label class="chk"><input type="checkbox" id="exclude-disputed" /> 排除争议</label>
        <button class="mini-btn" id="diagnose-toggle" title="粘贴报错或日志进行诊断">报错诊断</button>
        <span id="search-meta" class="search-meta"></span>
      </div>
      <div id="diagnose-panel" class="panel hidden" style="margin:8px 0">
        <p class="muted">粘贴完整报错 / 日志，系统会归一化错误签名并检索相关经验；未命中时给出可能原因。</p>
        <textarea id="diagnose-input" rows="6" class="plain-input" placeholder="Traceback (most recent call last): ..."></textarea>
        <div class="card-form-actions">
          <button class="primary-btn" id="diagnose-run">开始诊断</button>
          <span id="diagnose-hint" class="muted"></span>
        </div>
        <div id="diagnose-result"></div>
      </div>
      <div class="filters hidden" id="expert-filters">
        <label>业务域
          <select id="expert-domain">
            <option value="">全部业务域</option>
            <option value="it">技术域（研发 / 运维 / 前端）</option>
            <option value="investment">投资域（量化投研）</option>
          </select>
        </label>
        <label>主题<input id="expert-topic" class="plain-input" placeholder="如 熔断 / 慢查询" /></label>
        <label class="chk"><input type="checkbox" id="expert-accepting" /> 仅显示可求助专家</label>
        <span id="expert-meta" class="search-meta"></span>
      </div>
      <div id="qnorm-line" class="qnorm-line hidden"></div>
      <div id="results" class="results"></div>
      <div id="related-experts"></div>
      <div id="empty-state" class="empty-state"></div>
    </div>`;

  const onFeedback = () => { if (results.length) renderResults(results); };
  window.addEventListener('kb:feedback', onFeedback);

  $('search-input').value = query.q || '';
  if (query.scope) $('scope-select').value = query.scope;
  syncViewUI();
  if (query.q) doSearch();
  else loadDefault();

  $('search-btn').onclick = doSearch;
  $('search-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
  $('search-input').addEventListener('focus', renderHistory);
  $('search-input').addEventListener('blur', () => setTimeout(() => $('search-history').classList.add('hidden'), 150));
  $('search-history').addEventListener('mousedown', (e) => {
    const item = e.target.closest('.history-item');
    if (item) { $('search-input').value = item.dataset.q; doSearch(); }
  });
  $('scope-select').onchange = () => { if ($('search-input').value.trim()) doSearch(); };
  $('domain-scope').onchange = () => { if ($('search-input').value.trim()) doSearch(); };
  $('exclude-disputed').onchange = () => { if ($('search-input').value.trim()) doSearch(); };
  $('diagnose-toggle').onclick = () => {
    const panel = $('diagnose-panel');
    panel.classList.toggle('hidden');
    if (!panel.classList.contains('hidden')) $('diagnose-input').focus();
  };
  $('diagnose-run').onclick = runDiagnosis;
  $('expert-domain').onchange = () => { if ($('search-input').value.trim() || currentView !== 'experience') doSearch(); };
  $('expert-accepting').onchange = () => { if ($('search-input').value.trim() || currentView !== 'experience') doSearch(); };
  $('expert-topic').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });

  root.querySelectorAll('[data-result-view]').forEach((btn) => {
    btn.onclick = () => {
      currentView = btn.dataset.resultView;
      syncViewUI();
      if ($('search-input').value.trim()) doSearch(); else loadDefault();
    };
  });
  root.querySelectorAll('[data-search-mode]').forEach((btn) => {
    btn.onclick = () => {
      currentMode = btn.dataset.searchMode;
      root.querySelectorAll('[data-search-mode]').forEach((b) => b.classList.toggle('active', b === btn));
      $('mode-hint').textContent = currentMode === 'title'
        ? '按问题标题匹配，适合找同类问题'
        : '语义 + 关键词混合，覆盖正文内容';
      if ($('search-input').value.trim()) doSearch();
    };
  });

  $('results').addEventListener('click', (e) => {
    // 卡片内的贡献人 / 项目链接优先于「打开卡片详情」
    if (e.target.closest('[data-contributor], [data-project]')) return;
    const ask = e.target.closest('[data-ask-card]');
    if (ask) {
      e.stopPropagation();
      location.hash = '#/chat?card=' + encodeURIComponent(ask.dataset.askCard);
      return;
    }
    const expand = e.target.closest('[data-expand]');
    if (expand) {
      const box = document.querySelector(`.group-alts[data-cluster="${expand.dataset.expand}"]`);
      if (box) box.classList.toggle('open');
      expand.textContent = box.classList.contains('open') ? '收起替代方案 ▴' : '展开替代方案 ▾';
      return;
    }
    const alt = e.target.closest('.alt-row');
    if (alt) { openDetail(alt.dataset.card); }
  });

  const openCardId = query.card_id || query.card;
  if (openCardId) openDetail(openCardId);

  return () => window.removeEventListener('kb:feedback', onFeedback);
}

async function runDiagnosis() {
  const text = ($('diagnose-input').value || '').trim();
  const hint = $('diagnose-hint');
  const box = $('diagnose-result');
  if (!text) { hint.textContent = '请先粘贴报错内容'; return; }
  hint.textContent = '诊断中…';
  box.innerHTML = '';
  try {
    const r = await api('/api/chat', {
      method: 'POST',
      body: JSON.stringify({ query: text, mode: 'chat', k: 8 }),
    });
    hint.textContent = '';
    renderDiagnosisResult(r);
  } catch (e) {
    hint.textContent = '诊断失败：' + e.message;
  }
}

function renderDiagnosisResult(r) {
  const box = $('diagnose-result');
  if (!box) return;
  const diag = r.diagnosis || {};
  const refs = (r.references || []).filter((x) => x.card_id);
  const draft = diag.draft;
  let html = `<div class="gap-context">
    <div class="panel-head"><h3>${diag.hit ? '命中相关经验' : '未命中既有经验'} · ${esc(diag.error_type || '')}</h3>
      <span class="badge ${diag.hit ? 'badge-ok' : 'badge-pending'}">${diag.hit ? '已诊断' : '待补充'}</span></div>
    <pre class="md" style="white-space:pre-wrap">${esc(r.answer || '')}</pre>`;
  if (refs.length) {
    html += '<div class="refs-group"><h4>参考经验</h4>' + refs.map((c) => `
      <a class="alt-row" href="#/search?card_id=${encodeURIComponent(c.card_id)}">↳ ${esc(c.question || c.title || '经验卡片')}
        <span class="muted">· 置信 ${Math.round((c.confidence || 0) * 100)}%</span></a>`).join('') + '</div>';
  }
  if (draft) {
    html += '<button class="primary-btn" id="diagnose-draft">存成草稿卡</button>';
  }
  html += '</div>';
  box.innerHTML = html;
  const btn = $('diagnose-draft');
  if (btn && draft) {
    btn.onclick = () => {
      sessionStorage.setItem('kb:diagnosis-draft', JSON.stringify(draft));
      location.hash = '#/cards/new?from=error_diagnosis';
    };
  }
}

function syncViewUI() {
  document.querySelectorAll('[data-result-view]').forEach((b) => {
    b.classList.toggle('active', b.dataset.resultView === currentView);
  });
  const exp = $('exp-filters');
  const expert = $('expert-filters');
  if (exp) exp.classList.toggle('hidden', currentView === 'expert');
  if (expert) expert.classList.toggle('hidden', currentView !== 'expert');
  const modes = document.querySelectorAll('[data-search-mode]');
  modes.forEach((b) => { b.style.display = currentView === 'expert' ? 'none' : ''; });
  const hint = $('mode-hint');
  if (hint) hint.style.display = currentView === 'expert' ? 'none' : '';
  const sep = document.querySelector('.mode-sep');
  if (sep) sep.style.display = currentView === 'expert' ? 'none' : '';
}

function loadDefault() {
  if (currentView === 'expert') { loadExperts(''); return; }
  loadOverview();
}

// ============================================================= 概览
function loadOverview() {
  const meta = $('search-meta');
  if (meta) meta.textContent = '加载全站概览…';
  $('qnorm-line').classList.add('hidden');
  $('empty-state').classList.add('hidden');
  $('related-experts').innerHTML = '';
  api('/api/search/overview').then((d) => {
    const s = d.stats || {};
    if (meta) meta.textContent = `覆盖 ${s.domains || 0} 个业务域 · ${s.contributors || 0} 位贡献者 · ${s.cards || 0} 张卡片`;
    const cell = (k, v) => `<div class="ov-card"><div class="v">${v || 0}</div><div class="k">${k}</div></div>`;
    const featured = (d.featured || []).map((c) => `<div class="ov-feature" data-open-card="${esc(c.card_id)}">
      <div class="ov-f-head">
        <span class="ov-f-q">${esc(c.question || c.title || '经验卡片')}</span>
        <span class="badge badge-conf">置信 ${pct(c.confidence)}</span>
      </div>
      <div class="ov-f-snippet">${esc(c.solution || '')}</div>
      <div class="chips">
        ${c.domain ? `<span class="chip">${esc(DOMAIN_LABEL[c.domain] || '业务域')}</span>` : ''}
        ${c.verify_count ? `<span class="chip">验证 ${c.verify_count} 次</span>` : ''}
        ${c.disputed ? '<span class="chip">⚠ 争议</span>' : ''}
      </div>
    </div>`).join('');
    $('results').innerHTML = `
      <div class="overview-head">
        <div>
          <h2>知识库概览</h2>
          <p class="muted">直接搜索，或从下面的高置信经验开始。</p>
        </div>
      </div>
      <div class="overview-grid">
        ${cell('覆盖业务域', s.domains)}
        ${cell('贡献者数', s.contributors)}
        ${cell('卡片总数', s.cards)}
        ${cell('答案总数', s.answers)}
      </div>
      <div class="overview-title">推荐经验</div>
      <div class="overview-features">${featured || '<p class="muted">暂无推荐。</p>'}</div>`;
  }).catch((e) => {
    if (meta) meta.textContent = '';
    showEmpty('概览加载失败：' + e.message, true);
  });
}

// ============================================================= 搜索
function doSearch() {
  const q = $('search-input').value.trim();
  if (currentView === 'expert') { loadExperts(q); return; }
  if (!q) { loadOverview(); return; }
  const scope = $('scope-select').value;
  const domainScope = $('domain-scope').value;
  const excludeDisputed = $('exclude-disputed').checked;
  const params = new URLSearchParams({
    q, scope, k: 15, mode: currentMode,
    exclude_disputed: excludeDisputed, domain_scope: domainScope,
  });
  pushHistory(q);
  $('search-meta').textContent = '搜索中…';
  $('results').innerHTML = '';
  $('related-experts').innerHTML = '';
  $('empty-state').classList.add('hidden');
  const seq = ++requestSeq;

  api('/api/search?' + params.toString())
    .then((d) => {
      if (seq !== requestSeq) return;
      results = d.results || [];
      byId = {};
      results.forEach((r) => { byId[r.card_id] = r; });
      state.results = results;
      state.byId = byId;
      if (!results.length) {
        showEmpty('没有找到相关经验，可能了解这个问题的同事：', false, d.experts || []);
      } else {
        renderResults(results);
        renderRelatedExperts(d.experts || []);
      }
      const m = d.meta || {};
      const parts = [m.mode === 'fulltext' ? '全文检索' : '标题检索', `匹配 ${m.matched}，返回 ${m.returned}`];
      if (m.embedding_available === false) parts.push('关键词模式');
      if (m.rewritten) parts.push('已改写');
      const f = m.filters || {};
      parts.push(f.domain_scope === 'own'
        ? (f.domain ? `检索域：${domainLabel(f.domain)}（本域）` : '检索域：未识别，按全域检索')
        : '检索域：全域');
      if (m.duplicates_merged) parts.push(`已合并 ${m.duplicates_merged} 张重复卡`);
      $('search-meta').textContent = parts.join(' · ');
      renderQNorm(m);
    })
    .catch((e) => {
      if (seq !== requestSeq) return;
      $('search-meta').textContent = '';
      showEmpty('搜索出错：' + e.message, true);
    });
}

function loadExperts(q) {
  const domain = $('expert-domain').value;
  const topic = $('expert-topic').value.trim();
  const accepting = $('expert-accepting').checked;
  const meta = $('expert-meta');
  if (meta) meta.textContent = '检索中…';
  $('results').innerHTML = '';
  $('related-experts').innerHTML = '';
  $('empty-state').classList.add('hidden');
  $('qnorm-line').classList.add('hidden');
  if (q) pushHistory(q);
  const params = new URLSearchParams({ limit: 12 });
  if (q) params.set('q', q);
  if (topic) params.set('topic', topic);
  if (domain) params.set('domain', domain);
  if (accepting) params.set('accepting', '1');
  if (!q && !topic) params.set('all', '1');
  const seq = ++requestSeq;
  api('/api/experts?' + params.toString()).then((d) => {
    if (seq !== requestSeq) return;
    const experts = d.experts || [];
    $('results').innerHTML = experts.length
      ? `<div class="result-section-head">专家 <span class="muted">${experts.length} 位</span></div>
         <div class="expert-list">${expertListHTML(experts, '')}</div>`
      : `<div class="result-section-head">专家 <span class="muted">0 位</span></div>`;
    if (meta) {
      const topics = (d.topics || []).join('、');
      meta.textContent = q || topic
        ? `主题命中：${topics || '无'} · 返回 ${experts.length} 位`
        : `公开专家 ${experts.length} 位`;
    }
    if (!experts.length) {
      showEmpty('没有找到匹配的公开专家。可以换个主题词，或到设置里完善自己的专家画像。', false, []);
    }
  }).catch((e) => {
    if (seq !== requestSeq) return;
    $('results').innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`;
    if (meta) meta.textContent = '';
  });
}

function renderQNorm(meta) {
  const line = $('qnorm-line');
  if (!line) return;
  const used = meta.query_used;
  if (!used || used === meta.query) { line.classList.add('hidden'); return; }
  line.innerHTML = `已按规范检索：<b>${esc(used)}</b>
    <details><summary class="muted">原文：${esc(meta.query || '')}</summary></details>`;
  line.classList.remove('hidden');
}

// ============================================================= 卡片渲染
function renderResults(list) {
  const box = $('results');
  if (!list.length) { showEmpty('未检索到匹配经验，请调整关键词或检索范围。', false, []); return; }
  $('empty-state').classList.add('hidden');
  // 按检索相关度顺序渲染：同簇只出一次主卡（簇内按置信度），无簇卡片原位展示，
  // 避免高相关的独立结果被整体排到分组结果之后。
  const groups = {};
  list.forEach((r) => {
    const cid = r.problem_cluster_id;
    if (cid) { (groups[cid] = groups[cid] || []).push(r); }
  });
  const emitted = new Set();
  let html = '';
  list.forEach((r) => {
    const cid = r.problem_cluster_id;
    if (!cid) { html += renderCardSummary(r, false, 0); return; }
    if (emitted.has(cid)) return;
    emitted.add(cid);
    const grp = groups[cid].slice().sort((a, b) => (b.confidence || 0) - (a.confidence || 0));
    const primary = grp[0];
    const alts = grp.slice(1);
    html += renderCardSummary(primary, true, alts.length);
    if (alts.length) {
      html += `<div class="group-alts" data-cluster="${esc(primary.problem_cluster_id)}">`;
      alts.forEach((a) => {
        html += `<div class="alt-row" data-card="${esc(a.card_id)}">↳ ${esc(a.question)} <span class="muted">· 置信 ${pct(a.confidence)}</span></div>`;
      });
      html += `</div>`;
    }
  });
  const head = currentView === 'all'
    ? `<div class="result-section-head">经验 <span class="muted">${list.length} 条</span></div>` : '';
  box.innerHTML = head + html;
}

function renderRelatedExperts(experts) {
  const box = $('related-experts');
  if (!box) return;
  if (!experts.length) { box.innerHTML = ''; return; }
  // 全部模式最多三位；普通经验模式同样最多三位，不混排进卡片分数
  box.innerHTML = expertSuggestHTML(experts.slice(0, 3), { title: '相关专家（按主题路由，不与卡片混合排序）' });
}

function renderCardSummary(r, grouped, altCount) {
  const conf = r.confidence;
  const badges = [
    `<span class="badge badge-conf">置信 ${pct(conf)}</span>`,
    r.classification ? `<span class="badge badge-class">${esc(CLASS_LABEL[r.classification] || '内部')}</span>` : '',
    r.disputed ? `<span class="badge badge-disputed">⚠ 争议</span>` : '',
    r.verify_count ? `<span class="badge badge-ok">✅ 验证 ${r.verify_count}</span>` : '',
  ].join('');
  const color = confColor(conf);
  const lock = (r.visibility === 'personal') ? '<span class="badge badge-lock">🔒个人可见</span>' : '';
  const altNote = altCount ? `<span class="alt-note">+${altCount} 个替代方案</span>` : '';
  const expand = (grouped && altCount)
    ? `<button class="expand-btn" data-expand="${esc(r.problem_cluster_id)}">展开替代方案 ▾</button>` : '';
  const project = r.project_id
    ? `<a class="chip chip-link" data-project href="#/projects/${encodeURIComponent(r.project_id)}" title="进入项目详情">🏗 ${esc(r.project_name || '所在项目')}</a>`
    : '';
  const contributor = r.contributor_id
    ? `<a class="contributor-link" data-contributor href="#/experts/${encodeURIComponent(r.contributor_id)}" title="查看贡献人主页">👤 ${esc(r.contributor_name || '贡献人')}</a>`
    : '';
  return `
    <div class="card ${grouped ? 'grouped' : ''}" data-open-card="${esc(r.card_id)}">
      <div class="card-head">
        <div style="flex:1">
          <div class="card-title">${esc(r.question)}</div>
          <div class="badges">${badges}${lock}${altNote}${project}</div>
          <div class="conf-row">
            <div class="conf-bar"><div class="conf-fill" style="width:${pct(conf)};background:${color}"></div></div>
            <span style="font-size:12px;color:var(--muted)">${r.corroboration_factor ? '互证 ' + Number(r.corroboration_factor).toFixed(2) : ''} ${r.last_verified_at ? '· ' + fmtTs(r.last_verified_at) : ''}</span>
          </div>
        </div>
      </div>
      <div class="card-snippet">${esc((r.solution || '').slice(0, 220))}</div>
      <div class="card-foot">${expand}
        <button class="mini-btn" data-ask-card="${esc(r.card_id)}">💬 就这条继续问</button>
        ${contributor}
        <span class="muted">查看详情</span></div>
    </div>`;
}

function showEmpty(msg, isErr, experts = []) {
  const e = $('empty-state');
  if (!e) return;
  e.innerHTML = `<h3>${isErr ? '⚠️' : '🔍'}</h3><p>${esc(msg)}</p>`
    + expertSuggestHTML(experts, { title: '没有找到相关经验，可能了解这个问题的同事' });
  e.classList.remove('hidden');
  $('results').innerHTML = '';
}
