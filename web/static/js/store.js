/* 全局共享状态与能力探测。 */

import { api } from './api.js';
import { $, showBanner, hideBanner } from './utils/dom.js';

export const state = {
  capabilities: { embedding: null, llm_configured: false, capture: false },
  callerId: '',
  userName: '',
  // 搜索页缓存（详情抽屉复用 score_breakdown）
  results: [],
  byId: {},
  chat: {
    sessionId: null,
    sessions: [],
    references: [],
    streaming: false,
    abort: null,
  },
  review: { view: 'overview', period: 'week', query: '' },
};

export async function loadHealth() {
  try {
    const h = await api('/api/health');
    state.capabilities = h.capabilities || state.capabilities;
  } catch (e) {
    state.capabilities = { embedding: false, llm_configured: false, capture: false };
  }
  renderCapabilityPill();
  refreshBanner();
  return state.capabilities;
}

export async function loadSettings() {
  try {
    const s = await api('/api/settings');
    state.callerId = (s && s.caller_id) || '';
  } catch (e) {
    state.callerId = '';
  }
  try {
    const me = await api('/api/auth/me');
    if (me && me.logged_in && me.user) {
      state.callerId = me.user.user_id || state.callerId;
      state.userName = me.user.name || '';
      localStorage.setItem('kb_user', JSON.stringify(me.user));
    } else {
      state.userName = '';
      localStorage.removeItem('kb_user');
    }
  } catch (e) { /* 保持 settings 结果 */ }
  const label = $('caller-label');
  if (label) {
    const who = state.userName || state.callerId;
    label.textContent = who ? '👤 ' + who : '👤 未登录';
  }
  return state.callerId;
}

export function renderCapabilityPill() {
  const pill = $('capability-pill');
  if (!pill) return;
  const cap = state.capabilities;
  const llm = cap.llm_configured ? 'LLM' : 'LLM✕';
  const emb = cap.embedding === false ? '语义✕' : '语义✓';
  const capTag = cap.capture ? '采集✓' : '采集✕';
  pill.textContent = `${llm} · ${emb} · ${capTag}`;
  pill.classList.toggle('cap-pill-warn', !cap.llm_configured || cap.embedding === false);
  pill.title = `LLM：${cap.llm_configured ? '已配置' : '未配置'} · 语义检索：${
    cap.embedding === false ? '不可用' : cap.embedding ? '可用' : '检测中'} · 采集：${
    cap.capture ? '在线' : '未启动'}`;
}

export function refreshBanner() {
  const cap = state.capabilities;
  if (!cap.llm_configured) {
    showBanner('⚠ 未配置 API Key，卡片提炼、质量批判与对话生成不可用 → 点右上角 ⚙️ 配置');
    return;
  }
  if (cap.embedding === false) {
    showBanner('⚠ 语义检索不可用，当前为关键词模式（BM25 兜底）');
    return;
  }
  hideBanner();
}
