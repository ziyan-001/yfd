/* 对话运行时：独立于页面生命周期。
   SSE 在后台继续跑，切到其他页面再回来可恢复当前会话与生成内容。 */

import { api, streamChat } from './api.js';

export const chatState = {
  sessionId: null,
  messages: [],
  streaming: false,
  stage: '',
  sessions: [],
};

const listeners = new Set();
let abortCtrl = null;

function emit() {
  listeners.forEach((fn) => {
    try { fn(chatState); } catch (e) { /* ignore */ }
  });
}

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export async function refreshSessions() {
  try {
    const d = await api('/api/chat/sessions');
    chatState.sessions = d.sessions || [];
    emit();
  } catch (e) { /* ignore */ }
}

function mapHistory(m) {
  return {
    role: m.role,
    content: m.content || '',
    refs: m.cited_cards || [],
    timings: m.timings || null,
    branch: '',
    intent: 'knowledge',
    experience: null,
    conflict: null,
    diagnosis: null,
    streaming: false,
    history: true,
    stage: '',
  };
}

export async function openSession(sid) {
  if (!sid) return;
  stop();
  chatState.sessionId = sid;
  chatState.messages = [];
  emit();
  try {
    const d = await api('/api/chat/sessions/' + encodeURIComponent(sid) + '/messages');
    chatState.messages = (d.messages || []).map(mapHistory);
  } catch (e) {
    chatState.messages = [{
      role: 'assistant', content: '', refs: [], streaming: false,
      error: '会话加载失败：' + e.message, stage: '',
    }];
  }
  emit();
  refreshSessions();
}

export function newSession() {
  stop();
  chatState.sessionId = null;
  chatState.messages = [];
  chatState.stage = '';
  emit();
}

export function stop() {
  if (abortCtrl) {
    try { abortCtrl.abort(); } catch (e) { /* ignore */ }
  }
}

export async function send(query, { includePersonal = true, mode = 'chat', projectId = '', model = '', domainScope = 'own' } = {}) {
  const text = (query || '').trim();
  if (!text || chatState.streaming) return false;

  chatState.messages.push({
    role: 'user', content: text, refs: [], streaming: false, stage: '',
  });
  const msg = {
    role: 'assistant', content: '', refs: [], branch: '', intent: 'knowledge',
    experience: null, conflict: null, diagnosis: null, experts: [],
    streaming: true, history: false,
    stage: '解析意图与检索…', error: '',
  };
  chatState.messages.push(msg);
  chatState.streaming = true;
  chatState.stage = msg.stage;
  emit();

  const ctrl = new AbortController();
  abortCtrl = ctrl;

  try {
    await streamChat({
      query: text,
      session_id: chatState.sessionId,
      include_personal: includePersonal,
      mode,
      project_id: projectId || undefined,
      model: model || undefined,
      domain_scope: domainScope,
    }, {
      stage: (d) => {
        msg.stage = d.label || d.stage || '';
        chatState.stage = msg.stage;
        emit();
      },
      delta: (d) => {
        msg.content += d.text || '';
        emit();
      },
      branch: (d) => {
        msg.branch = d.branch || '';
        msg.intent = d.intent || 'knowledge';
      },
      citation: (d) => { msg.refs.push(d); },
      done: (d) => {
        msg.content = d.answer || msg.content;
        msg.refs = d.references || msg.refs;
        msg.branch = d.branch || msg.branch;
        msg.intent = d.intent || msg.intent;
        msg.experience = d.experience || null;
        msg.conflict = d.conflict || null;
        msg.diagnosis = d.diagnosis || null;
        msg.experts = d.experts || [];
        msg.timings = d.timings || null;
        if (d.session_id) chatState.sessionId = d.session_id;
        emit();
      },
      error: (d) => { msg.error = d.message || '生成失败'; },
    }, ctrl.signal);
  } catch (e) {
    if (e.name === 'AbortError') msg.stage = '已停止，保留已生成内容';
    else { msg.error = e.message; msg.stage = '生成失败'; }
  } finally {
    msg.streaming = false;
    chatState.streaming = false;
    chatState.stage = '';
    abortCtrl = null;
    refreshSessions();
    emit();
  }
  return true;
}

export function latestReferences() {
  for (let i = chatState.messages.length - 1; i >= 0; i -= 1) {
    const m = chatState.messages[i];
    if (m.role === 'assistant' && m.refs && m.refs.length) return m.refs;
  }
  return [];
}
