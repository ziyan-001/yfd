/* 专家卡：专家地图 / 搜索零结果 / 对话未命中三处共用。 */

import { esc } from '../utils/dom.js';

function topicsHTML(topics, max = 5) {
  return (topics || []).slice(0, max)
    .map((t) => `<span class="chip">${esc(t)}</span>`).join('');
}

export function expertCardHTML(e) {
  const uid = encodeURIComponent(e.user_id || '');
  const ev = e.evidence || {};
  const hasStats = Object.keys(ev).length > 0;
  const stats = hasStats
    ? `贡献 ${ev.cards || 0} 张卡 · 被解决 ${ev.solved || 0} 次 · 参与 ${ev.projects || 0} 个项目`
    : '';
  const badges = [
    e.anonymous ? '<span class="badge badge-lock">匿名</span>' : '',
    e.disputed ? '<span class="badge badge-disputed">⚠ 方案有争议</span>' : '',
    e.availability === 'inactive' ? '<span class="badge badge-pending">近期不活跃</span>' : '',
  ].join('');
  const refs = (e.evidence_refs || []).map((r) => r.kind === 'card' ? r.card_id : r.project_id)
    .filter(Boolean);
  const requestBtn = e.request_mode !== 'none'
    ? `<a class="mini-btn" href="#/experts/${uid}?request=1">${e.anonymous ? '匿名求助' : '发起求助'}</a>`
    : '<span class="muted">暂不接受求助</span>';
  return `<div class="expert-card">
    <div class="expert-head">
      <div>
        <div class="expert-name">${esc(e.display_name || '未命名专家')} ${badges}</div>
        <div class="expert-dept muted">${esc(e.department || '')}${e.headline ? ' · ' + esc(e.headline) : ''}</div>
      </div>
      ${e.route_score ? `<div class="expert-score" title="路由分：主题分 75% + 解决率 15% + 活跃度 10%">${Math.round(e.route_score * 100)}</div>` : ''}
    </div>
    <div class="expert-topics">${topicsHTML(e.topics)}</div>
    ${stats ? `<div class="expert-stats muted">${stats}</div>` : ''}
    ${e.reason ? `<div class="expert-reason">推荐理由：${esc(e.reason)}</div>` : ''}
    ${refs.length ? `<div class="muted expert-refs">回源证据：${refs.length} 条</div>` : ''}
    <div class="expert-actions">
      <a class="mini-btn" href="#/experts/${uid}">查看主页</a>
      ${requestBtn}
    </div>
  </div>`;
}

export function expertListHTML(experts, emptyText) {
  if (!experts || !experts.length) {
    return `<p class="muted expert-empty">${esc(emptyText || '没有找到匹配的专家。')}</p>`;
  }
  return experts.map(expertCardHTML).join('');
}

/** 搜索零结果 / 对话未命中时的轻量推荐块（保留在页面内，不改变布局）。 */
export function expertSuggestHTML(experts, { title = '相关专家推荐' } = {}) {
  if (!experts || !experts.length) return '';
  return `<div class="expert-suggest">
    <div class="expert-suggest-title">🧭 ${esc(title)}</div>
    <div class="expert-list">${experts.map(expertCardHTML).join('')}</div>
    <div class="muted expert-suggest-foot">专家地图只用于知识路由，不用于绩效或排名。</div>
  </div>`;
}
