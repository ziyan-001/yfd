/* 提交审核入库模态：提炼 → 批判 → 落库，展示决策链与质量批判。 */

import { api } from '../api.js';
import { $, esc, toast } from '../utils/dom.js';
import { pct } from '../utils/format.js';
import { openDetail } from './drawer.js';

export function openReviewEntry() {
  $('review-modal').classList.remove('hidden');
  $('review-overlay').classList.remove('hidden');
  $('review-result').innerHTML = '';
  setTimeout(() => $('review-text') && $('review-text').focus(), 50);
}

export function closeReviewEntry() {
  $('review-modal').classList.add('hidden');
  $('review-overlay').classList.add('hidden');
}

function submitReviewEntry() {
  const text = ($('review-text').value || '').trim();
  if (!text) { toast('请输入要审核的内容', true); return; }
  const box = $('review-result');
  box.innerHTML = '<p class="muted">审核中（提炼 → 批判 → 落库）…</p>';
  $('review-submit').disabled = true;
  $('review-spinner').classList.remove('hidden');
  api('/api/review', { method: 'POST', body: JSON.stringify({ text, source: 'web' }) })
    .then((r) => {
      renderReviewResult(r);
      toast(r.persisted ? '审核完成，已入库'
        : (r.reused_card_id ? '命中缓存，复用已有卡片' : '审核完成'));
    })
    .catch((e) => {
      box.innerHTML = `<p class="rv-err">审核失败：${esc(e.message)}</p>`;
      toast('审核失败：' + e.message, true);
    })
    .finally(() => {
      $('review-submit').disabled = false;
      $('review-spinner').classList.add('hidden');
    });
}

function renderReviewResult(r) {
  const box = $('review-result');
  const persisted = !!r.persisted;
  const cardId = r.persisted_card_id || r.reused_card_id;
  const sum = (r.summary && typeof r.summary === 'object') ? r.summary : {};
  let html = '<hr class="rv-hr">';
  const badge = persisted
    ? '<span class="cap-status cap-up">● 已入库</span>'
    : (cardId ? '<span class="cap-status cap-down">● 复用已有卡</span>' : '<span class="cap-status cap-down">● 未入库</span>');
  html += `<div class="rv-head">${badge}`;
  if (sum.confidence != null) html += ` 置信度 ${pct(sum.confidence)}`;
  const DOMAIN_LABEL = { it: '信息技术', investment: '投资研究' };
  if (sum.domain) html += ` · ${esc(DOMAIN_LABEL[sum.domain] || '业务域')}${sum.category ? ' / ' + esc(sum.category) : ''}`;
  html += '</div>';

  if (Array.isArray(r.trace) && r.trace.length) {
    html += '<h4 class="rv-h4">决策链</h4><ol class="trace-list">';
    r.trace.forEach((s) => {
      html += `<li><span class="trace-stage">${esc(s.stage || '')}</span>`;
      html += ` <span class="trace-decision">${esc(s.decision || '')}</span>`;
      html += '</li>';
    });
    html += '</ol>';
  }

  const cr = r.critic_result;
  if (cr && typeof cr === 'object') {
    html += '<h4 class="rv-h4">质量批判</h4>';
    const passBadge = cr.pass
      ? '<span class="cap-status cap-up">通过</span>'
      : '<span class="cap-status cap-down">未通过</span>';
    html += `<div>${passBadge} 评分 ${cr.score != null ? esc(String(cr.score)) : '-'}${cr.available === false ? '（批判器不可用）' : ''}</div>`;
    if (Array.isArray(cr.defects) && cr.defects.length) {
      html += '<ul class="defect-list">';
      cr.defects.forEach((d) => {
        const blk = d.blocking ? ' <span class="cap-status cap-down">阻塞</span>' : '';
        html += `<li><strong>${esc(d.rubric_item || '')}</strong>${blk}<div class="muted">${esc(d.evidence || '')}</div></li>`;
      });
      html += '</ul>';
    }
    if (Array.isArray(cr.warnings) && cr.warnings.length) {
      html += '<div class="muted rv-warn">⚠ ' + cr.warnings.map((w) => esc(w)).join('；') + '</div>';
    }
  }

  if (cardId) {
    html += `<div class="rv-card"><button class="primary-btn" data-open-card="${esc(cardId)}">🔗 查看${persisted ? '新入库' : '复用'}卡片</button></div>`;
  }
  box.innerHTML = html;
  box.querySelectorAll('[data-open-card]').forEach((b) => {
    b.onclick = () => { closeReviewEntry(); openDetail(b.dataset.openCard); };
  });
}

export function bindReviewEntry() {
  $('review-entry-btn').onclick = openReviewEntry;
  $('review-close').onclick = closeReviewEntry;
  $('review-overlay').onclick = closeReviewEntry;
  $('review-submit').onclick = submitReviewEntry;
}
