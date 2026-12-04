/* 个人回顾：概览 / 时间轴 / 贡献卡 + 采集、提炼、确认、日报抽屉。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { todayStr } from '../utils/format.js';
import { renderMarkdown } from '../utils/markdown.js';
import { experienceReviewHTML } from '../components/experienceCard.js';
import { openReport } from '../components/reportDrawer.js';

let local = { view: 'overview', period: 'week', query: '', fragDate: '', fragDatePinned: false };
let fragPollTimer = null;
let fragPollSig = '';

const PERIOD_OPTIONS = [
  ['week', '本周'], ['last_week', '上周'], ['month', '本月'],
  ['last_month', '上个月'], ['near7', '近7天'], ['all', '全部'],
];

export function render(root, params = {}) {
  const q = params.query || {};
  local = {
    view: q.view || state.review.view || 'overview',
    period: q.period || state.review.period || 'week',
    query: q.query || state.review.query || '',
    fragDate: q.date || state.review.fragDate || '',
    fragDatePinned: !!q.date,
  };
  Object.assign(state.review, local);

  root.innerHTML = `
    <div class="page">
      <div class="page-head">
        <div><h1>个人回顾</h1><p class="muted">概览汇总结论，时间轴还原过程，碎片库管理素材，贡献卡呈现产出。</p></div>
        <div class="page-actions">
          <select id="review-period" class="select">
            ${PERIOD_OPTIONS.map(([v, t]) => `<option value="${v}">${t}</option>`).join('')}
          </select>
          <input id="review-q" class="plain-input" placeholder="检索个人记录" />
          <input id="gen-date" type="date" class="plain-input" value="${todayStr()}" title="选择要生成日报的日期" />
          <button id="gen-report" class="primary-btn">🗓 生成日报</button>
        </div>
      </div>
      <div class="view-tabs">
        <button class="view-tab" data-view="overview">概览</button>
        <button class="view-tab" data-view="timeline">时间轴</button>
        <button class="view-tab" data-view="fragments">碎片库</button>
        <button class="view-tab" data-view="period">周报/月报</button>
        <button class="view-tab" data-view="contributed">贡献卡</button>
      </div>
      <div id="unreported-box"></div>
      <div id="review-capbar"></div>
      <div id="review-body"></div>
    </div>`;

  $('review-period').value = local.period;
  $('review-q').value = local.query;
  syncViewTabs();
  renderCapBar();

  $('review-period').onchange = () => { local.period = $('review-period').value; syncUrl(); load(); };
  $('review-q').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { local.query = $('review-q').value.trim(); load(); }
  });
  $('gen-report').onclick = () => generateReportFor($('gen-date').value);
  root.querySelectorAll('[data-view]').forEach((btn) => {
    btn.onclick = () => { local.view = btn.dataset.view; syncViewTabs(); syncUrl(); load(); };
  });

  load();
  loadUnreported();
  startFragPolling();
  if (q.report) openReport(q.report);

  return () => { stopFragPolling(); };
}

function syncViewTabs() {
  document.querySelectorAll('[data-view]').forEach((b) => {
    b.classList.toggle('active', b.dataset.view === local.view);
  });
}

function syncUrl() {
  Object.assign(state.review, local);
  const p = new URLSearchParams();
  p.set('view', local.view);
  if (local.period !== 'week') p.set('period', local.period);
  if (local.query) p.set('query', local.query);
  if (local.fragDate) p.set('date', local.fragDate);
  history.replaceState(null, '', '#/review?' + p.toString());
}

function todayFragSig(days) {
  const today = todayStr();
  const day = (days || []).find((x) => x.date === today);
  const ids = day ? day.items.filter((it) => it.type === 'fragment').map((it) => it.id) : [];
  return today + ':' + ids.join(',');
}

function focusTodayFragments() {
  local.fragDate = todayStr();
  local.fragDatePinned = true;
  Object.assign(state.review, {
    fragDate: local.fragDate,
    fragDatePinned: true,
  });
  if (local.view === 'fragments') syncUrl();
}

function startFragPolling() {
  stopFragPolling();
  fragPollTimer = setInterval(async () => {
    if (local.view !== 'fragments') return;
    if (local.fragDatePinned && local.fragDate !== todayStr()) return;
    const ed = document.getElementById('doc-editor');
    if (ed && !ed.classList.contains('hidden')) return;
    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA')) return;
    try {
      const d = await api('/api/timeline?days=2');
      const sig = todayFragSig(d.days || []);
      if (sig !== fragPollSig) {
        fragPollSig = sig;
        load();
      }
    } catch (e) { /* 轮询失败静默 */ }
  }, 5000);
}

function stopFragPolling() {
  if (fragPollTimer) {
    clearInterval(fragPollTimer);
    fragPollTimer = null;
  }
}

function periodParam() {
  return local.period && local.period !== 'all' ? `&period=${encodeURIComponent(local.period)}` : '';
}

function renderCapBar() {
  const box = $('review-capbar');
  if (!box) return;
  const cap = state.capabilities.capture;
  const disabled = cap ? '' : 'disabled';
  const tip = cap ? '' : '（capture 未启动，按钮不可用）';
  box.innerHTML = `<div class="cap-bar">
    <button class="cap-btn" data-cap="screenshot" ${disabled}>🖼 截图采集</button>
    <button class="cap-btn" data-cap="text" ${disabled}>📋 采集选中文字</button>
    <span class="muted" style="margin-left:8px;font-size:12px">全局热键 Ctrl+Alt+K / Ctrl+Alt+C ${tip}</span>
  </div>`;
  box.querySelectorAll('[data-cap]').forEach((b) => { b.onclick = () => triggerCapture(b.dataset.cap); });
}

function load() {
  const box = $('review-body');
  if (!box) return;
  if (!state.callerId) {
    box.innerHTML = `<div class="panel setup-panel">
      <strong>尚未配置工号</strong>
      <p class="muted">个人回顾按工号隔离；完成配置后可查看经历概览、时间轴与贡献卡。</p>
      <button class="primary-btn" data-open-settings>前往设置</button>
    </div>`;
    return;
  }
  if (local.view === 'timeline') loadTimeline(box);
  else if (local.view === 'fragments') loadFragmentLibrary(box);
  else if (local.view === 'period') loadPeriodReports(box);
  else loadOverview(box);
}

// ============================================================= 概览 / 贡献卡
function loadOverview(box) {
  box.innerHTML = '<p class="muted">加载经历概览…</p>';
  const cardLimit = local.view === 'contributed' ? 100 : 10;
  const q = local.query ? `&query=${encodeURIComponent(local.query)}` : '';
  api(`/api/experience/review?include_cards=true&card_limit=${cardLimit}${periodParam()}${q}`)
    .then((r) => {
      const title = local.view === 'contributed' ? '贡献卡片' : '经历概览';
      let html = experienceReviewHTML(r, { title });
      if (local.view === 'contributed') {
        const cards = r.contributed_cards || [];
        html = `<div class="review-stats">贡献卡 <b>${cards.length}</b> 张 · 已验证 <b>${
          cards.filter((c) => c.tier === 'verified').length}</b> · 待验证 <b>${
          cards.filter((c) => c.tier === 'pending').length}</b></div>` + html;
      } else {
        html += `<div id="trust-box" class="panel trust-box"><h3>成长与信任报告</h3>
          <p class="muted">加载信任报告…</p></div>`;
      }
      box.innerHTML = html;
      if (local.view !== 'contributed') loadTrust();
    })
    .catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

function loadTrust() {
  api('/api/experience/trust').then((t) => {
    const box = document.getElementById('trust-box');
    if (!box) return;
    if (!t.total) { box.innerHTML = '<h3>成长与信任报告</h3><p class="muted">暂无碎片数据。</p>'; return; }
    box.innerHTML = `<h3>成长与信任报告</h3>
      <div class="trust-metrics">
        <div class="trust-cell"><div class="v">${t.total}</div><div class="k">样本碎片</div></div>
        <div class="trust-cell"><div class="v">${Math.round((t.with_evidence || 0) / t.total * 100)}%</div><div class="k">证据覆盖</div></div>
        <div class="trust-cell"><div class="v">${t.a_card_linked}</div><div class="k">提炼卡</div></div>
        <div class="trust-cell"><div class="v">${t.feedback_total}</div><div class="k">反馈事件</div></div>
      </div>
      <div class="md trust-md">${renderMarkdown(t.markdown || '')}</div>`;
  }).catch(() => {
    const box = document.getElementById('trust-box');
    if (box) box.innerHTML = '<h3>成长与信任报告</h3><p class="muted">信任报告暂不可用。</p>';
  });
}

// ============================================================= 时间轴
function loadTimeline(box) {
  box.innerHTML = '<p class="muted">加载回顾时间轴…</p>';
  api('/api/timeline').then((d) => {
    const days = d.days || [];
    const st = d.stats || {};
    let html = `<div class="review-stats">沉淀：<b>${st.cards || 0}</b> 条经验 · <b>${st.reports || 0}</b> 份日报 · 从 <b>${st.fragments || 0}</b> 次采集提炼</div>`;
    const kw = local.query.toLowerCase();
    const filtered = days.map((day) => ({
      ...day,
      items: (day.items || []).filter((it) => !kw || String(it.title || '').toLowerCase().includes(kw)),
    })).filter((day) => day.items.length);
    if (!filtered.length) {
      html += `<div class="placeholder"><h2>📓 还没有沉淀</h2>
        <p>开启截图采集（Ctrl+Alt+K）或点右上角 📝 提交一段内容审核入库，经验会在这里按天汇聚。</p></div>`;
      box.innerHTML = html;
      return;
    }
    filtered.forEach((day) => {
      html += `<div class="timeline-day"><div class="timeline-date">${esc(day.date)}
        <span class="muted">· ${day.items.length} 条</span></div>`;
      day.items.forEach((it) => {
        if (it.type === 'fragment') {
          html += fragmentItemHTML(it);
        } else if (it.type === 'report') {
          const btn = it.confirmed ? '<span class="muted">（已确认）</span>'
            : `<button class="mini-btn" data-confirm="${esc(it.id)}">✅ 确认发布</button>`;
          html += `<div class="timeline-item clickable" data-open-report="${esc(it.id)}">
            📝 <strong>日报：</strong>${esc(it.title || '')}
            <span class="muted">素材 ${it.pushed_count || 0} 推荐</span> ${btn}
            <button class="mini-btn" data-del-report="${esc(it.id)}">🗑 删除</button></div>`;
        } else {
          html += `<div class="timeline-item clickable" data-open-card="${esc(it.id)}">
            🃏 <strong>卡片：</strong>${esc(it.title || '')}
            <span class="cap-status cap-down" style="font-size:10px">🔒 个人可见</span></div>`;
        }
      });
      html += '</div>';
    });
    box.innerHTML = html;
    bindFragmentActions(box);
    box.querySelectorAll('[data-confirm]').forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); confirmReport(b.dataset.confirm); };
    });
    box.querySelectorAll('[data-del-report]').forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); deleteReport(b.dataset.delReport); };
    });
  }).catch((e) => {
    box.innerHTML = `<div class="placeholder"><h2>📓 个人回顾</h2><p>时间轴加载失败：${esc(e.message)}</p></div>`;
  });
}

// ============================================================= 碎片库（按日查看 + 生成日报）
function loadFragmentLibrary(box) {
  box.innerHTML = '<p class="muted">加载碎片库…</p>';
  api('/api/timeline?days=365').then(async (d) => {
    const days = d.days || [];
    const byDate = {};
    days.forEach((day) => {
      const frags = (day.items || []).filter((it) => it.type === 'fragment');
      const report = (day.items || []).find((it) => it.type === 'report');
      byDate[day.date] = { frags, report };
    });
    const dates = Object.keys(byDate).filter((k) => byDate[k].frags.length).sort().reverse();
    const today = todayStr();
    const allDates = [today, ...dates.filter((x) => x !== today)];
    fragPollSig = todayFragSig(days);
    if (!local.fragDatePinned
      || !local.fragDate || !allDates.includes(local.fragDate)) {
      local.fragDate = dates.includes(today) ? today : (dates[0] || today);
    }
    const cur = byDate[local.fragDate] || { frags: [], report: null };
    let docs = [];
    try {
      const dr = await api('/api/documents?date=' + encodeURIComponent(local.fragDate));
      docs = dr.items || [];
    } catch (e) { docs = []; }
    const kw = local.query.toLowerCase();
    const frags = cur.frags.filter((it) => !kw
      || String(it.title || '').toLowerCase().includes(kw)
      || String(it.summary || '').toLowerCase().includes(kw));
    const optionLabel = (dt) => {
      const n = (byDate[dt] || {}).frags.length || 0;
      const label = dt === today ? `今天（${dt}）` : dt;
      return `${label} · ${n} 条`;
    };
    const reportBtn = cur.report
      ? `<button class="mini-btn" data-open-report="${esc(cur.report.id)}">📝 查看当日日报</button>
         <button class="mini-btn" id="frag-feishu">☁️ 发送飞书</button>`
      : '';
    const isEmpty = !cur.frags.length;
    let html = `<div class="fraglib-head">
      <div class="fraglib-dates">
        <span class="overview-title">每日碎片库</span>
        <select id="frag-date" class="select">${allDates.map((dt) =>
          `<option value="${esc(dt)}"${dt === local.fragDate ? ' selected' : ''}>${esc(optionLabel(dt))}</option>`).join('')}</select>
        <button class="mini-btn" id="frag-refresh">刷新</button>
        <span class="muted">选一期，直接提炼成当日日报</span>
      </div>
      <div class="fraglib-actions">
        <button class="primary-btn" id="squeeze-report">⚡ 提炼当日日报</button>
        <button class="mini-btn" id="chat-open">💬 打开飞书</button>
        <button class="mini-btn" id="chat-extract">📥 读取剪贴板</button>
        <span class="muted" style="font-size:12px">近两天 · 最多 30 条</span>
        ${reportBtn}
      </div>
    </div>`;
    html += `<div class="fraglib-docs">
      <div class="fraglib-docs-head">
        <span class="overview-title">关联文档（${docs.length}）</span>
        <button class="mini-btn" id="doc-add">＋ 粘贴文档链接</button>
      </div>
      <div class="doc-list">${docs.length
        ? docs.map(docItemHTML).join('')
        : '<p class="muted" style="font-size:12px">当天暂未关联飞书文档，可直接粘贴文档链接。</p>'}</div>
      <div class="doc-editor hidden" id="doc-editor">
        <input id="doc-url" class="plain-input" placeholder="粘贴飞书文档链接，例如 https://xxx.feishu.cn/wiki/..." />
        <div class="doc-editor-actions">
          <button class="mini-btn" id="doc-save">保存链接</button>
          <button class="mini-btn" id="doc-cancel">取消</button>
        </div>
      </div>
    </div>`;
    html += `<div class="review-stats">${esc(local.fragDate)} · 碎片 <b>${cur.frags.length}</b> 条${
      cur.report ? ' · 已生成日报' : ' · 未生成日报'}</div>`;
    if (isEmpty) {
      html += `<div class="placeholder"><h2>🧺 这一天还没有碎片</h2>
        <p>用上方「截图采集 / 采集选中文字」收集素材，或切换到其他日期查看历史碎片库。</p></div>`;
    } else {
      html += `<div class="fraglib-list">${frags.map((it) => fragmentItemHTML(it)).join('')}</div>`;
      if (!frags.length) html += '<p class="muted">当前筛选无匹配碎片。</p>';
    }
    box.innerHTML = html;
    bindFragmentActions(box);
    bindDocumentActions(box, docs);

    const sel = $('frag-date');
    if (sel) {
      sel.onchange = () => {
        local.fragDate = sel.value;
        local.fragDatePinned = true;
        syncUrl();
        load();
      };
    }
    const refresh = $('frag-refresh');
    if (refresh) refresh.onclick = () => load();
    const squeeze = $('squeeze-report');
    if (squeeze) {
      squeeze.onclick = () => {
        if (!cur.frags.length) { toast(local.fragDate + ' 没有可汇总的碎片', true); return; }
        generateReportFor(local.fragDate);
      };
    }
    const chatOpen = $('chat-open');
    if (chatOpen) chatOpen.onclick = openFeishuChat;
    const chatExtract = $('chat-extract');
    if (chatExtract) chatExtract.onclick = () => extractChatFromFeishu(chatExtract);
    const feishu = $('frag-feishu');
    if (feishu) {
      feishu.onclick = () => {
        feishu.disabled = true;
        feishu.textContent = '发送中…';
        api('/api/reports/' + encodeURIComponent(cur.report.id) + '/feishu', { method: 'POST' })
          .then(() => {
            feishu.textContent = '✅ 已发送飞书';
            toast('已发送到飞书');
            window.dispatchEvent(new Event('kb:notify'));
          })
          .catch((e) => {
            feishu.disabled = false;
            feishu.textContent = '☁️ 发送飞书';
            toast('发送飞书失败：' + e.message, true);
          });
      };
    }
  }).catch((e) => {
    box.innerHTML = `<div class="placeholder"><h2>🧺 碎片库</h2><p>加载失败：${esc(e.message)}</p></div>`;
  });
}

function docItemHTML(d) {
  const url = String(d.url || '').trim();
  const summary = String(d.summary || '').trim();
  return `<div class="doc-item">
    <div class="doc-title">《${esc(d.title || '飞书文档')}》</div>
    ${url
      ? `<div class="doc-url"><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a></div>`
      : '<div class="doc-url muted">尚未关联飞书链接</div>'}
    ${summary ? `<div class="muted">${esc(summary)}</div>` : ''}
    <div class="doc-actions">
      <button class="mini-btn" data-doc-edit="${esc(d.doc_id)}">改链接</button>
      <button class="mini-btn" data-doc-del="${esc(d.doc_id)}">删除</button>
    </div>
  </div>`;
}

function bindDocumentActions(box, docs) {
  const editor = $('doc-editor');
  if (!editor) return;
  let editingId = '';
  const openEditor = (doc) => {
    editingId = doc ? doc.doc_id : '';
    $('doc-url').value = doc ? (doc.url || '') : '';
    editor.classList.remove('hidden');
    $('doc-url').focus();
  };
  const addBtn = $('doc-add');
  if (addBtn) addBtn.onclick = () => openEditor(null);
  const cancelBtn = $('doc-cancel');
  if (cancelBtn) cancelBtn.onclick = () => { editor.classList.add('hidden'); editingId = ''; };
  const saveBtn = $('doc-save');
  if (saveBtn) {
    saveBtn.onclick = () => {
      const payload = {
        date: local.fragDate,
        url: $('doc-url').value.trim(),
      };
      if (!payload.url) { toast('请粘贴飞书文档链接', true); return; }
      const req = editingId
        ? api('/api/documents/' + encodeURIComponent(editingId), {
          method: 'PUT', body: JSON.stringify(payload),
        })
        : api('/api/documents', { method: 'POST', body: JSON.stringify(payload) });
      req.then(() => {
        toast(editingId ? '文档已更新' : '文档已新增');
        load();
      }).catch((e) => toast('保存失败：' + e.message, true));
    };
  }
  box.querySelectorAll('[data-doc-edit]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      openEditor(docs.find((x) => x.doc_id === b.dataset.docEdit));
    };
  });
  box.querySelectorAll('[data-doc-del]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      if (!window.confirm('删除这篇文档？')) return;
      api('/api/documents/' + encodeURIComponent(b.dataset.docDel), { method: 'DELETE' })
        .then(() => { toast('文档已删除'); load(); })
        .catch((err) => toast('删除失败：' + err.message, true));
    };
  });
}

function openFeishuChat() {
  api('/api/capture/open-feishu', { method: 'POST' }).then((r) => {
    if (r && r.launched) {
      toast('已打开飞书：多选最近两天消息并复制，再回来点「读取剪贴板」');
    } else {
      toast('未自动找到飞书客户端，请手动打开飞书后复制消息', true);
    }
  }).catch((e) => toast('打开飞书失败：' + e.message, true));
}

function ingestFailLabel(ing) {
  const r = String((ing && (ing.reason || ing.status)) || '');
  const map = {
    empty_fragment: '内容为空或不完整',
    fragment_not_found: '记录不存在',
    not_extractable: '内容不足以提炼经验',
    sensitive: '含敏感信息，未入库',
    duplicate: '与已有经验重复',
    llm_unavailable: '提炼服务暂不可用',
  };
  return map[r] || '内容暂不满足入库条件';
}

function extractChatFromFeishu(btn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '读取中…';
  api('/api/capture/chat', { method: 'POST' }).then((r) => {
    const ing = r.ingest || {};
    if (ing.ok) toast(`已提取 ${r.message_count || 0} 条聊天记录（近两天，最多 30 条）`);
    else toast('未入库：' + ingestFailLabel(ing), true);
    focusTodayFragments();
    window.dispatchEvent(new Event('kb:notify'));
    load();
  }).catch((e) => toast('提取失败：' + e.message, true))
    .finally(() => { btn.disabled = false; btn.textContent = old; });
}

function fragmentItemHTML(it) {
  const btn = it.derived ? '<span class="muted">（已提炼）</span>'
    : `<button class="mini-btn" data-extract="${esc(it.id)}">⚡ 提炼成卡</button>`;
  const thumb = it.image_path
    ? `<a href="/api/fragments/${esc(it.id)}/image" target="_blank" rel="noopener">
        <img class="frag-thumb" src="/api/fragments/${esc(it.id)}/image" alt="碎片截图" loading="lazy" />
      </a>` : '';
  const origin = (it.raw_content || it.ocr_text || '').trim();
  return `<div class="timeline-item fragment-item">
    <div class="frag-line">🖼 <strong>碎片：</strong>${esc(it.title || '')} ${btn}
      <button class="mini-btn" data-note-id="${esc(it.id)}">📝 备注</button>
      <button class="mini-btn" data-del-frag="${esc(it.id)}">🗑 删除</button>
    </div>
    ${it.note ? `<div class="frag-note">备注：${esc(it.note)}</div>` : ''}
    ${origin ? `<div class="frag-origin">
      <div class="frag-origin-label">初始内容</div>
      <pre class="frag-origin-text">${esc(origin)}</pre>
    </div>` : (it.image_path ? '<div class="frag-summary muted">（截图，未识别到文字）</div>' : '')}
    ${thumb}
    <div class="frag-editor hidden" data-editor="${esc(it.id)}">
      <textarea rows="2" placeholder="补充备注，比如处理背景、后续动作…">${esc(it.note || '')}</textarea>
      <div class="frag-editor-actions">
        <button class="mini-btn" data-save-note="${esc(it.id)}">保存</button>
        <button class="mini-btn" data-cancel-note="${esc(it.id)}">取消</button>
      </div>
    </div>
  </div>`;
}

function bindFragmentActions(box) {
  box.querySelectorAll('[data-extract]').forEach((b) => {
    b.onclick = (e) => { e.stopPropagation(); extractFragment(b.dataset.extract); };
  });
  box.querySelectorAll('[data-note-id]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      const ed = box.querySelector(`[data-editor="${cssEsc(b.dataset.noteId)}"]`);
      if (!ed) return;
      ed.classList.toggle('hidden');
      if (!ed.classList.contains('hidden')) ed.querySelector('textarea')?.focus();
    };
  });
  box.querySelectorAll('[data-cancel-note]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      const ed = box.querySelector(`[data-editor="${cssEsc(b.dataset.cancelNote)}"]`);
      if (ed) ed.classList.add('hidden');
    };
  });
  box.querySelectorAll('[data-save-note]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      const id = b.dataset.saveNote;
      const ed = box.querySelector(`[data-editor="${cssEsc(id)}"]`);
      const note = ed ? ed.querySelector('textarea').value.trim() : '';
      saveFragmentNote(id, note);
    };
  });
  box.querySelectorAll('[data-del-frag]').forEach((b) => {
    b.onclick = (e) => { e.stopPropagation(); deleteFragment(b.dataset.delFrag); };
  });
}

// ============================================================= 周报 / 月报
function loadPeriodReports(box) {
  box.innerHTML = '<p class="muted">加载周报 / 月报…</p>';
  Promise.all([
    api('/api/reports/period?report_type=weekly&limit=24'),
    api('/api/reports/period?report_type=monthly&limit=12'),
    api('/api/reports/auto-status').catch(() => ({})),
  ]).then(([w, m, st]) => {
    const weekly = w.items || [];
    const monthly = m.items || [];
    const wcfg = st.weekly || {};
    const mcfg = st.monthly || {};
    box.innerHTML = `
      <div class="panel period-intro">
        <div>
          <b>自动生成</b>
          <p class="muted">周报：${wcfg.enabled ? '已开启' : '已关闭'}，${esc(wcfg.time || '19:00')} 生成上一个完整自然周；月报：${mcfg.enabled ? '已开启' : '已关闭'}，${esc(mcfg.time || '19:00')} 生成上一个完整自然月。可在右上角 ⚙ 设置中修改。</p>
          <p class="muted">日报生成后自动推送相关公开经验（无需等到确认），周报 / 月报生成后同样会推送。</p>
        </div>
        <div class="page-actions">
          <button class="primary-btn" id="gen-weekly">生成上周周报</button>
          <button class="mini-btn" id="gen-monthly">生成上月月报</button>
        </div>
      </div>
      <div class="period-grid">
        <section><h3>周报 <span class="muted">${weekly.length}</span></h3>${periodListHTML(weekly, '还没有周报')}</section>
        <section><h3>月报 <span class="muted">${monthly.length}</span></h3>${periodListHTML(monthly, '还没有月报')}</section>
      </div>`;
    const gen = (period) => {
      const btn = $(period === 'week' ? 'gen-weekly' : 'gen-monthly');
      const label = period === 'week' ? '上周周报' : '上月月报';
      const started = Date.now();
      btn.disabled = true;
      showWait(`正在生成${label}`,
        '正在归纳周期素材并匹配相关经验，受模型响应速度影响，通常需要二十到四十秒，请等待…');
      api('/api/reports/period/generate', {
        method: 'POST', body: JSON.stringify({ period }),
      }).then((r) => {
        if (!r.ok) { toast(r.message || '暂无可汇总内容', true); return; }
        toast(`${period === 'week' ? '周报' : '月报'}已生成`);
        openReport(r.report_id);
        loadPeriodReports(box);
      }).catch((e) => toast('生成失败：' + e.message, true))
        .finally(() => {
          const left = 600 - (Date.now() - started);
          setTimeout(() => { btn.disabled = false; hideWait(); }, Math.max(0, left));
        });
    };
    $('gen-weekly').onclick = () => gen('week');
    $('gen-monthly').onclick = () => gen('month');
    box.querySelectorAll('[data-open-report]').forEach((el) => {
      el.onclick = () => openReport(el.dataset.openReport);
    });
  }).catch((e) => { box.innerHTML = `<p class="muted">加载失败：${esc(e.message)}</p>`; });
}

function periodListHTML(items, empty) {
  if (!items.length) return `<p class="muted period-empty">${empty}</p>`;
  return items.map((r) => `<div class="period-card" data-open-report="${esc(r.report_id)}">
    <div class="period-card-head">
      <b>${esc(r.start || '')} ~ ${esc(r.end || '')}</b>
      <span class="cap-status ${r.confirmed_at ? 'cap-up' : 'cap-down'}">${r.confirmed_at ? '已确认' : '草稿'}</span>
    </div>
    <div class="muted">${r.fragment_count} 条碎片 · 推荐 ${r.pushed_count} 条 · 产出卡 ${r.derived_count}</div>
    ${r.digest ? `<div class="period-digest">${esc(r.digest)}</div>` : ''}
  </div>`).join('');
}

// ============================================================= 操作
function loadUnreported() {
  const box = $('unreported-box');
  if (!box) return;
  if (!state.callerId) { box.innerHTML = ''; return; }
  api('/api/reports/unreported').then((d) => {
    const items = d.items || [];
    if (!items.length) { box.innerHTML = ''; return; }
    const dateInput = $('gen-date');
    if (dateInput && !items.some((x) => x.date === dateInput.value)) {
      dateInput.value = items[0].date;
    }
    box.innerHTML = `<div class="unreported-box">
      <div class="unreported-title">🗓 有 ${items.length} 天碎片还没有汇总成日报</div>
      <div class="chips">
        ${items.slice(0, 12).map((x) => `<button class="chip chip-btn" data-gen-date="${esc(x.date)}">${esc(x.date)} · ${x.fragment_count} 条</button>`).join('')}
      </div>
    </div>`;
    box.querySelectorAll('[data-gen-date]').forEach((b) => {
      b.onclick = () => generateReportFor(b.dataset.genDate);
    });
  }).catch(() => { box.innerHTML = ''; });
}

function deleteReport(id) {
  if (!window.confirm('删除这份日报？删除后不可恢复（碎片会保留）。')) return;
  api('/api/reports/' + encodeURIComponent(id), { method: 'DELETE' }).then(() => {
    toast('日报已删除');
    window.dispatchEvent(new Event('kb:notify'));
    load();
    loadUnreported();
  }).catch((e) => toast('删除失败：' + e.message, true));
}

let reportGenerating = false;
let waitOverlay = null;
let waitTimer = null;

function showWait(title, subtext) {
  hideWait();
  const wrap = document.createElement('div');
  wrap.className = 'modal-overlay';
  wrap.innerHTML = `<div class="modal wait-modal">
    <div class="wait-spinner"></div>
    <h3>${esc(title)}</h3>
    <p class="muted">${esc(subtext || '请稍候，生成过程可能需要几十秒。')}</p>
    <p class="muted wait-elapsed">已用时 0 秒</p>
  </div>`;
  document.body.appendChild(wrap);
  waitOverlay = wrap;
  const started = Date.now();
  const el = wrap.querySelector('.wait-elapsed');
  waitTimer = setInterval(() => {
    if (el) el.textContent = `已用时 ${Math.floor((Date.now() - started) / 1000)} 秒`;
  }, 1000);
}

function hideWait() {
  if (waitTimer) { clearInterval(waitTimer); waitTimer = null; }
  if (waitOverlay) {
    waitOverlay.remove();
    waitOverlay = null;
  }
}

function generateReportFor(date) {
  if (!date) { toast('请选择日期', true); return; }
  if (reportGenerating) { toast('正在生成中，请稍候…'); return; }
  reportGenerating = true;
  showWait(`正在生成 ${date} 的日报`, '正在汇总碎片、归纳要点并推送相关经验，请等待…');
  const started = Date.now();
  api('/api/reports/generate', { method: 'POST', body: JSON.stringify({ date }) }).then((r) => {
    if (r.status === 'empty' || r.ok === false) {
      toast(r.message || (date + ' 没有可汇总的碎片'), true);
      return;
    }
    const f = r.feishu || {};
    const tip = (f.notes && f.notes.length) ? `；飞书文档未接入：${f.notes[0]}` : '';
    toast(`日报已生成：${r.fragment_count} 条碎片 · ${r.todo_count || 0} 条待办${tip}`);
    if (local.view === 'fragments' && date !== local.fragDate) {
      local.fragDate = date;
      local.fragDatePinned = true;
      syncUrl();
    }
    window.dispatchEvent(new Event('kb:notify'));
    loadUnreported();
    load();
    if (r.report_id) openReport(r.report_id);
  }).catch((e) => toast('生成失败：' + e.message, true))
    .finally(() => {
      // 至少展示 600ms，避免快速失败时弹窗一闪而过
      const left = 600 - (Date.now() - started);
      setTimeout(() => { reportGenerating = false; hideWait(); }, Math.max(0, left));
    });
}

function triggerCapture(kind) {
  const url = kind === 'screenshot' ? '/api/capture/screenshot' : '/api/capture/capture_text';
  toast(kind === 'screenshot'
    ? '请框选区域，再在工具条选择「存入碎片库 / 提为经验」…'
    : '请先选中文字，采集后选择「提为经验 / 存入碎片库」…');
  api(url, { method: 'POST' }).then((r) => {
    const c = r && r.capture;
    if (!c) { toast('已取消采集'); return; }
    const ing = r.ingest || {};
    const ext = r.extract || {};
    const cardId = ext.persisted_card_id || ext.reused_card_id;
    if (ing.ok && cardId) toast('已采集并提炼为经验卡');
    else if (ing.ok) toast('已加入碎片库');
    else toast('采集完成，但未入库：' + ingestFailLabel(ing), true);
    focusTodayFragments();
    window.dispatchEvent(new Event('kb:notify'));
    load();
  }).catch((e) => toast('采集失败：' + e.message + '（capture 未启动？）', true));
}

function extractFragment(id) {
  toast('提炼中（判定 → 审核 → 落库）…');
  api('/api/fragments/' + encodeURIComponent(id) + '/extract', { method: 'POST' }).then((r) => {
    if (r.extractable === false) { toast('暂不可提炼：' + ingestFailLabel({ reason: r.reason })); }
    else if (r.persisted_card_id) toast('已提炼入库');
    else if (r.reused_card_id) toast('复用已有卡');
    else toast('提炼完成');
    window.dispatchEvent(new Event('kb:notify'));
    load();
  }).catch((e) => toast('提炼失败：' + e.message, true));
}

function confirmReport(id) {
  api('/api/reports/' + encodeURIComponent(id) + '/confirm', { method: 'POST' }).then(() => {
    toast('日报已确认发布');
    window.dispatchEvent(new Event('kb:notify'));
    load();
  }).catch((e) => toast('确认失败：' + e.message, true));
}

function cssEsc(v) {
  if (window.CSS && CSS.escape) return CSS.escape(v);
  return String(v).replace(/["\\]/g, '\\$&');
}

function saveFragmentNote(id, note) {
  api('/api/fragments/' + encodeURIComponent(id), {
    method: 'PATCH',
    body: JSON.stringify({ note }),
  }).then(() => {
    toast(note ? '备注已保存' : '备注已清空');
    load();
  }).catch((e) => toast('保存失败：' + e.message, true));
}

function deleteFragment(id) {
  if (!window.confirm('确定删除这条碎片？删除后不可恢复。')) return;
  api('/api/fragments/' + encodeURIComponent(id), { method: 'DELETE' }).then(() => {
    toast('碎片已删除');
    load();
  }).catch((e) => toast('删除失败：' + e.message, true));
}
