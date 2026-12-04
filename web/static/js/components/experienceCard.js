/* 经历回顾卡：首页概览、我的回顾、对话「经历」意图共用。 */

import { esc } from '../utils/dom.js';
import { pct, tierLabel } from '../utils/format.js';

function statCell(label, value, cls = '') {
  return `<div class="exp-stat ${cls}"><div class="v">${value}</div><div class="k">${esc(label)}</div></div>`;
}

function bucketChips(byBucket) {
  const names = { progress: '进展', decision: '决策', blocker: '阻塞', learning: '学习', other: '其他' };
  return Object.keys(names)
    .filter((k) => (byBucket || {})[k])
    .map((k) => `<span class="chip">${names[k]} ${byBucket[k]}</span>`)
    .join('');
}

function highlightRow(h) {
  const fids = h.fragment_ids || [];
  const ev = h.evidence || [];
  return `<li class="exp-line">
    <span class="exp-text">${esc(h.text || '')}</span>
    ${ev.length ? `<button class="mini-btn" data-evidence="${esc(fids.join(','))}">证据 ${ev.length}</button>` : ''}
    <div class="exp-evidence hidden">
      ${fids.length ? `<span class="chip">记录 ${fids.length} 条</span>` : ''}
      ${ev.map((c, i) => `<span class="chip chip-cap">采集 ${i + 1}</span>`).join(' ')}</div>
  </li>`;
}

function decisionRow(d) {
  return `<li class="exp-line"><span class="muted">${esc(d.date || '')}</span>
    <span class="exp-text">${esc(d.text || '')}</span></li>`;
}

function cardRow(c) {
  const project = c.project_id
    ? `<a class="chip chip-link" data-project href="#/projects/${encodeURIComponent(c.project_id)}">🏗 ${esc(c.project_name || '所在项目')}</a>`
    : '';
  return `<li class="exp-card-row" data-open-card="${esc(c.card_id)}">
    <span class="badge ${c.tier === 'verified' ? 'badge-ok' : c.tier === 'disputed' ? 'badge-disputed' : 'badge-pending'}">${tierLabel(c.tier)}</span>
    <span class="exp-text">${esc(c.question || c.title || '未命名经验')}</span>
    ${project}
    <span class="muted">置信 ${pct(c.confidence)} · 验证 ${c.verify_count || 0} 次${c.contributed_date ? ' · ' + esc(c.contributed_date) : ''}</span>
  </li>`;
}

/**
 * @param {object} review /api/experience/review 返回体
 * @param {object} opts { compact, title }
 */
export function experienceReviewHTML(review, opts = {}) {
  const r = review || {};
  const compact = !!opts.compact;
  const stats = r.stats || {};
  const period = r.period || {};
  const title = opts.title || '经历回顾';

  if (r.empty) {
    return `<div class="exp-card">
      <div class="exp-head"><strong>${esc(title)}</strong>
        <span class="muted">${esc(period.label || '')}</span></div>
      <p class="muted">${esc(r.message || '该期间暂无可回顾的记录')}</p>
    </div>`;
  }

  const projects = (r.projects || []).map((p) =>
    `<a class="chip chip-link" data-project href="#/projects/${encodeURIComponent(p.project_id)}">${esc(p.name)}（${p.fragments}）</a>`).join('');
  const highlights = (r.highlights || []).slice(0, compact ? 4 : 8).map(highlightRow).join('');
  const decisions = (r.decisions || []).map(decisionRow).join('');
  const blockers = (r.blockers || []).map(decisionRow).join('');
  const cards = (r.contributed_cards || []).map(cardRow).join('');

  return `<div class="exp-card ${compact ? 'compact' : ''}">
    <div class="exp-head">
      <div><strong>${esc(title)}</strong>
        <span class="muted">${esc(period.label || '')}</span></div>
      <div class="muted">${period.from ? `${esc(period.from)} ~ ${esc(period.to || '')}` : ''}</div>
    </div>
    <div class="exp-stats">
      ${statCell('碎片', stats.fragments || 0)}
      ${statCell('日报', stats.reports || 0)}
      ${statCell('贡献卡', stats.cards || 0)}
    </div>
    ${Object.keys(stats.by_bucket || {}).length ? `<div class="chips">${bucketChips(stats.by_bucket)}</div>` : ''}
    ${projects ? `<div class="chips">${projects}</div>` : ''}
    ${highlights ? `<div class="exp-section"><h4>关键进展</h4><ul class="exp-list">${highlights}</ul></div>` : ''}
    ${decisions ? `<div class="exp-section"><h4>决策</h4><ul class="exp-list">${decisions}</ul></div>` : ''}
    ${blockers ? `<div class="exp-section"><h4>阻塞</h4><ul class="exp-list">${blockers}</ul></div>` : ''}
    ${cards ? `<div class="exp-section"><h4>贡献卡片</h4><ul class="exp-list">${cards}</ul></div>` : ''}
  </div>`;
}
