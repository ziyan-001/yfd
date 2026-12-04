/* 问经验：三栏会话（会话列表 / 对话 / 参考证据）。
   流式任务在 chatRuntime 中运行，切换页面不中断，返回后恢复。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { renderMarkdown, renderAnswer } from '../utils/markdown.js';
import { experienceReviewHTML } from '../components/experienceCard.js';
import { expertSuggestHTML } from '../components/expertCard.js';
import {
  chatState, subscribe, refreshSessions, openSession, newSession, send, stop,
  latestReferences,
} from '../chatRuntime.js';

let unsub = null;
let presetProject = '';
const diagnosisDrafts = {};
let draftSeq = 0;
// 点击历史回答里的引用时，参考栏固定显示该轮卡片，而不是被最新一轮覆盖
let pinnedRefsMsg = null;

/** params.path = ['chat'] 或 ['chat', session_id] */
export function render(root, params = {}) {
  const path = params.path || [];
  const sid = path[1] || null;
  const cardId = (params.query || {}).card || null;
  presetProject = (params.query || {}).project || '';
  pinnedRefsMsg = null;

  root.innerHTML = `
    <div class="chat-shell">
      <aside class="chat-side">
        <div class="chat-side-head">
          <strong>会话</strong>
          <button class="mini-btn" id="new-session">＋ 新建</button>
        </div>
        <div id="session-list" class="session-list"><p class="muted">加载中…</p></div>
      </aside>
      <section class="chat-main">
        <div id="chat-statusbar" class="chat-statusbar hidden"></div>
        <div id="chat-messages" class="chat-messages"></div>
        <div class="chat-composer">
          <textarea id="chat-input" rows="3" placeholder="请输入问题，Enter 发送，Shift+Enter 换行"></textarea>
          <div class="chat-controls">
            <label class="chk"><input type="checkbox" id="include-personal" checked /> 纳入个人记录</label>
            <select id="chat-model" title="选择本次回答使用的模型（仅影响问经验）">
              <option value="">模型加载中…</option>
            </select>
            <select id="chat-mode">
              <option value="chat">对话模式</option>
              <option value="grounded">仅依据知识卡片</option>
            </select>
            <label class="ctl">检索域
              <select id="chat-domain" title="检索域范围：默认仅检索本人所属领域">
                <option value="own" selected>本域</option>
                <option value="all">全域</option>
              </select>
            </label>
            <select id="chat-project" title="选择项目后只围绕该项目的项目经验回答">
              <option value="">全部知识库（不限项目）</option>
            </select>
            <a id="chat-project-link" class="mini-btn hidden" href="#">查看项目</a>
            <span id="chat-hint" class="muted"></span>
            <button id="chat-send" class="primary-btn">发送</button>
            <button id="chat-stop" class="mini-btn hidden">停止</button>
          </div>
        </div>
      </section>
      <aside class="chat-refs">
        <div class="refs-head">参考与证据</div>
        <div id="refs-body" class="refs-body">
          <p class="muted">回答生成后将在此列出参考卡片与个人记录。</p>
        </div>
      </aside>
    </div>`;

  bind();
  loadProjects();
  loadModels();
  refreshSessions();
  if (sid && sid !== chatState.sessionId) openSession(sid);

  unsub = subscribe(() => renderAll());
  renderAll();
  if (cardId) prefillCard(cardId);

  return () => { if (unsub) { unsub(); unsub = null; } };
}

function bind() {
  $('new-session').onclick = () => {
    pinnedRefsMsg = null;
    newSession();
    history.replaceState(null, '', '#/chat');
  };

  $('chat-send').onclick = doSend;
  $('chat-stop').onclick = () => stop();

  $('chat-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); doSend(); }
  });

  $('chat-messages').addEventListener('click', (e) => {
    const prompt = e.target.closest('[data-prompt]');
    if (prompt) { $('chat-input').value = prompt.dataset.prompt; $('chat-input').focus(); return; }
    const lock = e.target.closest('[data-lock-solution]');
    if (lock) { lockSolution(lock.dataset.lockSolution, lock.dataset.lockProblem || ''); return; }
    const draftBtn = e.target.closest('[data-diagnosis-draft]');
    if (draftBtn) {
      const draft = diagnosisDrafts[draftBtn.dataset.diagnosisDraft];
      if (draft) {
        sessionStorage.setItem('kb:diagnosis-draft', JSON.stringify(draft));
        location.hash = '#/cards/new?from=error_diagnosis';
      }
      return;
    }
    const cite = e.target.closest('[data-ref]');
    if (cite) {
      // 点击任意一轮回答里的引用，参考栏切到该轮卡片；历史轮次同样可定位
      const msgEl = cite.closest('.msg-assistant');
      if (msgEl && msgEl.dataset.msg != null) {
        const idx = Number(msgEl.dataset.msg);
        const m = chatState.messages[idx];
        if (m && (m.refs || []).length) {
          pinnedRefsMsg = idx;
          renderRefs(m.refs, idx !== chatState.messages.length - 1);
        }
      }
      const el = document.getElementById('ref-' + cite.dataset.ref);
      if (el) {
        el.scrollIntoView({ block: 'center', behavior: 'smooth' });
        el.classList.add('ref-flash');
        setTimeout(() => el.classList.remove('ref-flash'), 1200);
      } else {
        toast('该轮回答没有对应的参考卡片', true);
      }
    }
  });

  $('session-list').addEventListener('click', (e) => {
    const rename = e.target.closest('[data-rename]');
    if (rename) {
      e.stopPropagation();
      startRename(rename.dataset.rename);
      return;
    }
    const del = e.target.closest('[data-del-session]');
    if (del) {
      e.stopPropagation();
      deleteSession(del.dataset.delSession);
      return;
    }
    const item = e.target.closest('[data-session]');
    if (item) location.hash = '#/chat/' + encodeURIComponent(item.dataset.session);
  });
}

function startRename(sid) {
  const item = document.querySelector(`[data-session="${cssEsc(sid)}"]`);
  if (!item) return;
  const titleEl = item.querySelector('.session-title');
  const oldTitle = titleEl.textContent.trim();
  const input = document.createElement('input');
  input.className = 'session-rename';
  input.value = oldTitle === '新会话' ? '' : oldTitle;
  input.maxLength = 40;
  titleEl.replaceWith(input);
  input.focus();
  input.select();

  let done = false;
  const commit = (save) => {
    if (done) return;
    done = true;
    const val = input.value.trim();
    if (!save || !val || val === oldTitle) { renderSessions(); return; }
    api('/api/chat/sessions/' + encodeURIComponent(sid) + '/rename', {
      method: 'PATCH', body: JSON.stringify({ title: val }),
    }).then(async () => {
      await refreshSessions();
      toast('会话已重命名');
    }).catch((err) => {
      toast('重命名失败：' + err.message, true);
      renderSessions();
    });
  };
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); commit(true); }
    else if (e.key === 'Escape') { e.preventDefault(); commit(false); }
  });
  input.addEventListener('blur', () => commit(true));
}

function deleteSession(sid) {
  const s = (chatState.sessions || []).find((x) => x.session_id === sid);
  const name = (s && s.title) || '新会话';
  if (!window.confirm(`删除会话「${name}」？会话内消息将一并删除，且不可恢复。`)) return;
  api('/api/chat/sessions/' + encodeURIComponent(sid), { method: 'DELETE' })
    .then(async () => {
      if (chatState.sessionId === sid) {
        newSession();
        history.replaceState(null, '', '#/chat');
      }
      await refreshSessions();
      toast('会话已删除');
    })
    .catch((err) => toast('删除失败：' + err.message, true));
}

function cssEsc(v) {
  if (window.CSS && CSS.escape) return CSS.escape(v);
  return String(v).replace(/["\\]/g, '\\$&');
}

function renderAll() {
  const box = $('chat-messages');
  if (!box) return;
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 160;

  if (!chatState.messages.length) {
    box.innerHTML = welcomeHTML();
  } else {
    box.innerHTML = chatState.messages.map((m, i) => renderMessage(m, i)).join('');
  }
  if (nearBottom) box.scrollTop = box.scrollHeight;

  renderSessions();
  updateComposer();
  const pinned = pinnedRefsMsg != null ? chatState.messages[pinnedRefsMsg] : null;
  if (pinned) {
    renderRefs(pinned.refs || [], true);
  } else {
    renderRefs(latestReferences());
  }
  syncUrl();
}

function syncUrl() {
  const sid = chatState.sessionId;
  if (sid && !/^#\/chat\/[^?]+/.test(location.hash)) {
    history.replaceState(null, '', '#/chat/' + encodeURIComponent(sid));
  }
}

function welcomeHTML() {
  return `<div class="chat-welcome">
    <h2>经验问答</h2>
    <p class="muted">支持公开经验检索与个人经历回顾；经历类问题将返回结构化回顾，不做泛化叙述。</p>
    <div class="chips">
      <button class="chip chip-btn" data-prompt="我本周做了什么？">我本周做了什么？</button>
      <button class="chip chip-btn" data-prompt="我贡献了哪些经验卡？">我贡献了哪些经验卡？</button>
      <button class="chip chip-btn" data-prompt="连接池耗尽怎么排查？">连接池耗尽怎么排查？</button>
    </div>
  </div>`;
}

function prefillCard(cardId) {
  api('/api/cards/' + encodeURIComponent(cardId)).then((d) => {
    const input = $('chat-input');
    if (!input) return;
    input.value = `关于「${d.question || cardId}」，`;
    input.focus();
    const bar = $('chat-statusbar');
    bar.className = 'chat-statusbar status-info';
    bar.textContent = `已带入卡片上下文：${d.question || cardId}`;
  }).catch(() => { /* ignore */ });
}

// ============================================================= 渲染
function renderSessions() {
  const box = $('session-list');
  if (!box) return;
  const sessions = chatState.sessions || [];
  if (!sessions.length) { box.innerHTML = '<p class="muted">还没有会话。</p>'; return; }
  box.innerHTML = sessions.map((s) => `<div class="session-item ${s.session_id === chatState.sessionId ? 'active' : ''}" data-session="${esc(s.session_id)}">
    <div class="session-row">
      <div class="session-title">${esc(s.title || '新会话')}</div>
      <div class="session-actions">
        <button class="session-act" data-rename="${esc(s.session_id)}" title="重命名">✏️</button>
        <button class="session-act" data-del-session="${esc(s.session_id)}" title="删除">🗑</button>
      </div>
    </div>
    <div class="muted session-time">${esc((s.updated_at ? new Date(s.updated_at * 1000) : new Date()).toISOString().slice(5, 10))}</div>
  </div>`).join('');
}

function updateComposer() {
  const sendBtn = $('chat-send');
  const stopBtn = $('chat-stop');
  if (!sendBtn) return;
  sendBtn.disabled = chatState.streaming;
  stopBtn.classList.toggle('hidden', !chatState.streaming);
  const bar = $('chat-statusbar');
  if (chatState.streaming) {
    bar.className = 'chat-statusbar status-info';
    bar.textContent = chatState.stage || '生成中…';
  } else {
    bar.className = 'chat-statusbar hidden';
  }
  const personal = $('include-personal');
  if (!state.callerId) {
    personal.checked = false;
    personal.disabled = true;
    $('chat-hint').textContent = '未登录，个人记录不参与';
  } else {
    personal.disabled = false;
    $('chat-hint').textContent = '';
  }
}

function renderMessage(m, idx) {
  if (m.role === 'user') {
    return `<div class="msg msg-user"><div class="bubble">${esc(m.content)}</div></div>`;
  }
  let status;
  if (m.error) {
    status = `<div class="msg-status status-error">${esc(m.error)}</div>`;
  } else if (m.streaming) {
    status = `<div class="msg-status status-streaming">${esc(m.stage || '生成中…')}</div>`;
  } else {
    status = statusHTML(m.branch, m.intent, m.refs, m.experience, m.history, m.conflict);
  }
  let extra = '';
  if (m.experience && (m.intent === 'experience' || m.intent === 'card_contribution' || m.intent === 'mixed')) {
    extra += experienceReviewHTML(m.experience, {
      compact: m.intent === 'card_contribution',
      title: m.intent === 'card_contribution' ? '贡献经验卡' : '经历回顾',
    });
  }
  if (m.conflict) extra += conflictHTML(m.conflict);
  if (m.diagnosis) extra += diagnosisHTML(m.diagnosis);
  if ((m.experts || []).length) {
    extra += expertSuggestHTML(m.experts, { title: '没有命中公司经验，可以找这些同事' });
  }
  const body = m.streaming
    ? renderMarkdown(m.content || '')
    : renderAnswer(m.content || '', m.refs);
  const timing = (!m.streaming && !m.error && m.timings)
    ? `<div class="muted msg-timing" style="font-size:12px;margin:2px 0 4px">${timingText(m.timings)}</div>`
    : '';
  return `<div class="msg msg-assistant" data-msg="${idx}"><div class="bubble">
    ${status}${timing}<div class="msg-extra">${extra}</div><div class="msg-body md">${body}</div>
  </div></div>`;
}

function timingText(t) {
  const parts = [];
  if (t.retrieve_ms) parts.push('检索 ' + (t.retrieve_ms / 1000).toFixed(2) + 's');
  if (t.first_token_ms) parts.push('首字 ' + (t.first_token_ms / 1000).toFixed(1) + 's');
  if (t.total_ms) parts.push('总耗时 ' + (t.total_ms / 1000).toFixed(1) + 's');
  return parts.join(' · ');
}

function statusHTML(branch, intent, refs, experience, history, conflict) {
  if (history) return '<div class="msg-status status-history">历史回答</div>';
  const n = (refs || []).filter((r) => r.kind === 'card').length;
  const map = {
    A: ['status-ok', `命中 ${n} 张相关经验`],
    B: ['status-warn', `找到 ${n} 张相关经验，相关性一般，以下结合参考与通用知识回答`],
    C: ['status-warn-orange', '未检索到公司经验，以下为模型通用知识，仅供参考'],
    conflict: ['status-conflict', '检测到相悖经验，已并排展示，供自行判断'],
    diagnosis: ['status-info', '检测到报错，已进入智能诊断'],
    grounded: ['status-ok', '仅依据卡片回答（不做通用知识扩展）'],
    clarify: ['status-info', '需要补充信息'],
  };
  if (intent === 'experience' || intent === 'card_contribution') {
    const p = (experience && experience.period) || {};
    return `<div class="msg-status status-exp">经历回顾 · ${esc(p.label || '')} · ${
      (experience && experience.stats && experience.stats.fragments) || 0} 条记录</div>`;
  }
  if (intent === 'mixed') {
    return '<div class="msg-status status-exp">个人经历 + 公开经验（分别标注来源）</div>';
  }
  if (conflict && branch !== 'conflict') {
    return '<div class="msg-status status-conflict">命中相关经验，同时发现相悖经验，已并排展示，供自行判断</div>';
  }
  const [cls, text] = map[branch] || ['status-info', '已完成'];
  return `<div class="msg-status ${cls}">${text}</div>`;
}

function diagnosisHTML(diag) {
  const causes = diag.likely_causes || [];
  const topics = diag.related_topics || [];
  const asks = diag.suggested_queries || [];
  const draft = diag.draft;
  const ERROR_LABEL = {
    timeout: '超时', connection: '连接异常', auth: '鉴权失败', permission: '权限不足',
    syntax: '语法错误', runtime: '运行时异常', resource: '资源不足', other: '其他',
  };
  let html = '<div class="conflict-block diagnosis-block">';
  html += `<div class="conflict-title">${diag.hit ? '命中相关经验' : '未命中既有经验'} · 报错类型 ${esc(ERROR_LABEL[diag.error_type] || '未知')}</div>`;
  if (causes.length) {
    html += '<div class="refs-group"><h4>可能原因</h4>' + causes.map((c, i) =>
      `<div class="ref-item"><div class="ref-title"><span class="ref-idx">${i + 1}</span>${esc(c.cause || '')}
        <span class="muted">· 置信 ${Math.round((c.confidence || 0) * 100)}%</span></div></div>`).join('') + '</div>';
  }
  if (topics.length) {
    html += `<div class="muted">相关主题：${topics.map((t) => esc(t)).join(' / ')}</div>`;
  }
  if (asks.length) {
    html += `<div class="muted">建议补充：${asks.map((t) => esc(t)).join('；')}</div>`;
  }
  if (draft) {
    const key = 'd' + (++draftSeq);
    diagnosisDrafts[key] = draft;
    html += `<button class="primary-btn" data-diagnosis-draft="${key}">存成草稿卡</button>`;
  }
  html += '</div>';
  return html;
}

function conflictHTML(conflict) {
  const cards = (conflict && conflict.cards) || [];
  if (!cards.length) return '';
  return `<div class="conflict-block">
    <div class="conflict-title">存在相悖经验，并排展示供判断</div>
    <div class="conflict-grid">
      ${cards.map((c) => `<div class="conflict-card">
        <div class="conflict-q">${esc(c.question || c.title || '相关经验')}</div>
        <div class="muted">${esc(c.confidence_label || '')} · 置信 ${Math.round((c.confidence || 0) * 100)}%</div>
        <button class="mini-btn" data-lock-solution="${esc(c.solution_cluster_id || '')}"
          data-lock-problem="${esc(c.problem_cluster_id || '')}">按此方案继续</button>
      </div>`).join('')}
    </div>
  </div>`;
}

function renderRefs(refs, isHistory = false) {
  const box = $('refs-body');
  if (!box) return;
  if (!refs || !refs.length) {
    box.innerHTML = '<p class="muted">本轮没有可展示的参考来源。</p>';
    return;
  }
  const cards = refs.filter((r) => (r.kind || 'card') === 'card');
  const frags = refs.filter((r) => r.kind === 'fragment');
  let html = isHistory
    ? '<p class="muted refs-history-note">正在查看历史轮次的参考，点击最新回答的引用可切回。</p>'
    : '';
  if (cards.length) {
    html += '<div class="refs-group"><h4>参考经验</h4>';
    cards.forEach((r, i) => {
      const mine = r.owned || r.visibility === 'personal';
      const adapt = r.adaptation || {};
      const badAdapt = adapt.applies === 'no' || adapt.applies === 'partial';
      html += `<div class="ref-item" id="ref-${esc(r.card_id)}" data-open-card="${esc(r.card_id)}">
        <div class="ref-title"><span class="ref-idx">${i + 1}</span>${esc(r.question || r.title || '相关经验')}
          ${r.project_id ? '<span class="badge">项目经验</span>' : ''}
          ${mine ? '<span class="badge badge-lock">个人</span>' : ''}
          ${badAdapt ? `<span class="badge badge-disputed">注意：可能${adapt.applies === 'no' ? '不适用' : '部分适用'}</span>` : ''}</div>
        <div class="muted">${esc(r.confidence_label || '')}${r.confidence != null ? ' · 置信 ' + Math.round(r.confidence * 100) + '%' : ''}</div>
        ${badAdapt && (adapt.mismatch_notes || []).length ? `<div class="muted">不匹配点：${esc(adapt.mismatch_notes.join('；'))}</div>` : ''}
        ${badAdapt && adapt.adapted_hint ? `<div class="muted">调整建议：${esc(adapt.adapted_hint)}</div>` : ''}
        ${(r.source_name || r.source_url) ? `<div class="muted ref-src">${esc(r.source_name || r.source_url)}</div>` : ''}
      </div>`;
    });
    html += '</div>';
  }
  if (frags.length) {
    html += '<div class="refs-group"><h4>个人记录 <span class="badge badge-lock">个人可见</span></h4>';
    frags.forEach((r) => {
      const title = r.question || r.summary || '个人记录';
      const summary = r.summary && r.summary !== title ? r.summary : '';
      html += `<div class="ref-item" id="ref-${esc(r.fragment_id)}">
        <div class="ref-title">${esc(title)}</div>
        ${summary ? `<div class="muted">${esc(summary)}</div>` : ''}
        <div class="muted ref-src">${esc(r.date || '')}</div>
      </div>`;
    });
    html += '</div>';
  }
  box.innerHTML = html;
}

// ============================================================= 项目选择
async function loadProjects() {
  const sel = $('chat-project');
  if (!sel) return;
  try {
    const res = await api('/api/projects?scope=me');
    const items = res.items || [];
    const opts = items.map((p) =>
      `<option value="${esc(p.project_id)}">${esc(p.name)}${p.is_owner ? '（我负责）' : ''}</option>`
    ).join('');
    sel.innerHTML = '<option value="">全部知识库（不限定项目）</option>' + opts;
    if (presetProject) sel.value = presetProject;
    syncProjectLink();
    sel.onchange = syncProjectLink;
  } catch (e) {
    sel.innerHTML = '<option value="">全部知识库（不限定项目）</option>';
  }
}

function loadModels() {
  const sel = $('chat-model');
  if (!sel) return;
  api('/api/models').then((res) => {
    const items = (res && res.models) || [];
    if (!items.length) {
      sel.innerHTML = '<option value="">默认模型</option>';
      return;
    }
    sel.innerHTML = items.map((m) =>
      `<option value="${esc(m.id)}" title="${esc(m.note || '')}">${esc(m.label)}</option>`
    ).join('');
    let saved = '';
    // 换默认模型后旧缓存可能仍指向慢模型，用带版本号的键，只沿用本次之后的选择
    try { saved = localStorage.getItem('kb_chat_model_v2') || ''; } catch (e) { /* ignore */ }
    const hit = (saved && items.some((m) => m.id === saved))
      ? saved : (res.default || items[0].id);
    sel.value = hit;
    sel.onchange = () => {
      try { localStorage.setItem('kb_chat_model_v2', sel.value); } catch (e) { /* ignore */ }
    };
  }).catch(() => {
    sel.innerHTML = '<option value="">默认模型</option>';
  });
}

function syncProjectLink() {
  const sel = $('chat-project');
  const link = $('chat-project-link');
  if (!sel || !link) return;
  const pid = sel.value;
  if (pid) {
    link.href = '#/projects/' + encodeURIComponent(pid);
    link.classList.remove('hidden');
  } else {
    link.classList.add('hidden');
  }
}

// ============================================================= 发送
async function doSend() {
  if (chatState.streaming) return;
  pinnedRefsMsg = null;
  const input = $('chat-input');
  const text = input.value.trim();
  if (!text) return;
  const includePersonal = $('include-personal').checked && !!state.callerId;
  const mode = $('chat-mode').value;
  const projectId = $('chat-project') ? $('chat-project').value : '';
  const model = $('chat-model') ? $('chat-model').value : '';
  const domainScope = $('chat-domain') ? $('chat-domain').value : 'own';
  input.value = '';
  await send(text, { includePersonal, mode, projectId, model, domainScope });
  const box = $('chat-messages');
  if (box) box.scrollTop = box.scrollHeight;
}

function lockSolution(solutionCluster, problemCluster) {
  if (!chatState.sessionId) { toast('请先完成一轮对话再锁定方案', true); return; }
  api('/api/chat/sessions/' + encodeURIComponent(chatState.sessionId), {
    method: 'PATCH',
    body: JSON.stringify({ solution_cluster: solutionCluster, problem_cluster: problemCluster }),
  }).then(() => {
    toast('已锁定该方案，后续优先围绕它回答');
    $('chat-input').value = '按这个方案继续展开';
    $('chat-input').focus();
  }).catch((e) => toast('锁定失败：' + e.message, true));
}
