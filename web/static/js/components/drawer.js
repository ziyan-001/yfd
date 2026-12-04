/* 卡片详情抽屉：解答 / 质量溯源 / 反馈 / 同题多解 / 与对话和日报的联动。 */

import { api } from '../api.js';
import { state } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';
import { pct, confColor } from '../utils/format.js';
import { renderMarkdown, highlightWithin, assetUrl } from '../utils/markdown.js';

let currentDetailId = null;
let currentList = null;
let currentDetail = null;
const DOMAIN_LABEL = { it: '信息技术', investment: '投资研究' };
const STAGE_LABEL = { dispute_report: '争议上报', dispute_resolution: '争议处理' };

function qcell(k, v, tip) {
  return `<div class="qcell" title="${esc(tip)}" aria-label="${esc(k)}：${esc(tip)}">
    <div class="k">${esc(k)}<span class="qhelp">?</span></div>
    <div class="v">${esc(v)}</div>
  </div>`;
}

export function openDetail(cardId) {
  if (!cardId) return;
  currentDetailId = cardId;
  currentList = null;
  currentDetail = null;
  // 曝光反馈：记录用户点开卡片，后续前置/推荐不再重复打扰
  if (state.callerId) {
    api('/api/preplace/click', {
      method: 'POST', body: JSON.stringify({ card_id: cardId }),
    }).catch(() => {});
  }
  const drawer = $('drawer');
  const overlay = $('drawer-overlay');
  $('drawer-title').textContent = '加载中…';
  $('drawer-body').innerHTML = '<p class="muted">加载卡片详情…</p>';
  drawer.classList.add('open');
  overlay.classList.remove('hidden');

  Promise.all([
    api('/api/cards/' + encodeURIComponent(cardId)),
    api('/api/cards/' + encodeURIComponent(cardId) + '/alternatives'),
    api('/api/cards/' + encodeURIComponent(cardId) + '/trace'),
    api('/api/feedback/stats?card_id=' + encodeURIComponent(cardId)),
  ]).then(([detail, alts, trace, stats]) => {
    currentDetail = detail;
    renderDetail(detail, alts, trace, stats);
  }).catch((e) => {
    $('drawer-title').textContent = '加载失败';
    $('drawer-body').innerHTML = `<p class="muted">${esc(e.message)}</p>`;
  });
}

export function closeDetail() {
  $('drawer').classList.remove('open');
  $('drawer-overlay').classList.add('hidden');
  currentDetailId = null;
  currentList = null;
  currentDetail = null;
}

/** 以抽屉展示一张卡片分组列表（概览页知识库待办下钻）。点击卡片由全局委托打开详情。 */
export function openList(title, items, opts = {}) {
  currentDetailId = null;
  currentList = { title: title || '卡片列表', items: items || [], opts: opts || {} };
  renderList();
}

function renderList() {
  if (!currentList) return;
  const { title, items, opts } = currentList;
  const list = items || [];
  $('drawer-title').textContent = title;
  $('drawer-body').innerHTML = list.length
    ? `<div class="kb-todo-list">${list.map((c) => `
        <div class="mini-card" data-open-card="${esc(c.card_id)}">
          <div class="badges">
            <span class="badge badge-conf">置信 ${pct(c.confidence)}</span>
            ${c.disputed ? '<span class="badge badge-disputed">⚠ 争议</span>' : ''}
            ${c.status && c.status !== 'published' ? `<span class="badge">${esc(c.status)}</span>` : ''}
          </div>
          <div class="mini-title">${esc(c.question || c.title || '经验卡片')}</div>
          <div class="muted">${esc(DOMAIN_LABEL[c.domain] || '业务域')}${c.category ? ' · ' + esc(c.category) : ''}${c.verify_count ? ' · 验证 ' + c.verify_count : ''}</div>
          ${opts.dispute ? `<div class="kb-todo-actions">
            <button class="mini-btn" data-dispute-action="keep" data-dispute-card="${esc(c.card_id)}">核实有效</button>
            <button class="mini-btn danger" data-dispute-action="withdraw" data-dispute-card="${esc(c.card_id)}">确认失效</button>
          </div>` : ''}
        </div>`).join('')}</div>`
    : '<p class="muted">暂无可处理的卡片。</p>';
  $('drawer').classList.add('open');
  $('drawer-overlay').classList.remove('hidden');
}

function renderDetail(detail, alts, trace, stats) {
  $('drawer-title').textContent = detail.question || '经验卡片';
  const conf = detail.confidence;
  const q = trace.quality || {};
  const CLASS_LABEL = { L0: '公开', L1: '内部', L2: '秘密', L3: '机密', L4: '绝密' };
  const LIB_LABEL = { public: '公开库', team: '团队库', personal: '个人库' };

  const badges = [
    `<span class="badge badge-conf">置信 ${pct(conf)}</span>`,
    detail.classification ? `<span class="badge badge-class">${esc(CLASS_LABEL[detail.classification] || '内部')}</span>` : '',
    detail.disputed ? `<span class="badge badge-disputed">⚠ 争议</span>` : '',
    detail.needs_review ? `<span class="badge badge-disputed">⏳ 待复核</span>` : '',
    detail.solved ? `<span class="badge badge-ok">有用 ${detail.solved}</span>` : '',
    detail.unsolved ? `<span class="badge">没用 ${detail.unsolved}</span>` : '',
    detail.library ? `<span class="badge badge-class">${esc(LIB_LABEL[detail.library] || '经验库')}</span>` : '',
  ].join('');

  const assetsHtml = (detail.assets && detail.assets.length)
    ? `<div class="assets-row">` + detail.assets.map((a) =>
      `<img src="${assetUrl(a)}" alt="asset" onclick="window.open(this.src)">`).join('') + `</div>`
    : '';

  const altsHtml = (alts && alts.alternatives && alts.alternatives.length)
    ? alts.alternatives.map((a) => `<div class="alt-row" data-card="${esc(a.card_id)}">↳ ${esc(a.question || '经验卡片')} <span class="muted">· 置信 ${pct(a.confidence)}${a.disputed ? ' · ⚠争议' : ''}</span></div>`).join('')
    : '<p class="muted">暂无同题替代方案。</p>';

  const steps = (trace.decision_chain || []).map((s) =>
    `<li><span class="trace-stage">${esc(STAGE_LABEL[s.stage] || s.stage || '')}</span> → <span class="trace-decision">${esc(s.decision || '')}</span>` +
    (typeof s.detail === 'string' && s.detail ? `<div class="trace-detail">${esc(s.detail)}</div>` : '') + '</li>').join('')
    || '<li class="muted">无决策链留痕（可能为批量导入卡）。</li>';

  const total = (stats && stats.total) || 0;
  const solved = (stats && stats.by_type && stats.by_type.solved) || 0;
  const unsolved = (stats && stats.by_type && stats.by_type.unsolved) || 0;
  const disputed = (stats && stats.by_type && stats.by_type.disputed) || 0;

  const mine = state.callerId && detail.contributor_id === state.callerId;
  const isPublic = !!detail.doc_id;
  const sourceLabel = isPublic ? '公开来源' : '个人经验摘要';
  const sourceNote = isPublic
    ? '公开卡正文来自原始网页，可能是原文摘录或整理稿；要点为提炼内容，原文见下方来源链接。'
    : '方案来自个人经历摘要，无公开原文；原始记录可在对应日报或碎片中查看。';
  const contributedNote = mine
    ? `<div class="drawer-note">✍️ 本条经验为个人贡献${detail.origin_report_id
      ? '，<button class="link-btn" data-open-report="' + esc(detail.origin_report_id) + '">查看来源日报</button>'
      : ''}</div>`
    : '';

  $('drawer-body').innerHTML = `
    <div class="badges">${badges}</div>
    <div class="conf-row" style="margin:10px 0 14px">
      <div class="conf-bar" style="max-width:100%"><div class="conf-fill" style="width:${pct(conf)};background:${confColor(conf)}"></div></div>
    </div>
    ${contributedNote}
    ${detail.needs_review ? `<div class="drawer-note">⏳ 该经验已超过 365 天未更新，建议复核后再引用。${detail.can_review
      ? `<button class="link-btn" data-review-card="${esc(detail.card_id)}">标记已复核</button>` : ''}</div>` : ''}
    ${detail.contributor_id || detail.project_id ? `<div class="drawer-links">
      ${detail.contributor_id ? `<a class="chip chip-link" href="#/experts/${encodeURIComponent(detail.contributor_id)}" title="查看贡献人主页">👤 ${esc(detail.contributor_name || '贡献人主页')}</a>` : ''}
      ${detail.project_id ? `<a class="chip chip-link" href="#/projects/${encodeURIComponent(detail.project_id)}" title="进入项目详情">🏗 ${esc(detail.project_name || '所属项目')}</a>` : ''}
    </div>` : ''}

    ${(detail.can_promote || detail.public_copy_exists) ? `<div class="drawer-actions" style="margin:0 0 12px">
      ${detail.public_copy_exists
        ? '<span class="badge badge-ok">已在公开库</span>'
        : `<button class="mini-btn" data-promote-card="${esc(detail.card_id)}">转为公开卡</button>`}
      <span class="muted" style="font-size:12px">${detail.public_copy_exists
        ? '同事可在公开知识库检索到这份经验'
        : '公开后同事可在公开知识库检索，原卡保持不变'}</span>
    </div>` : ''}

    <h4>方案 <span class="muted" style="font-size:12px">· ${sourceLabel}</span></h4>
    <div class="md">${renderMarkdown(detail.solution || '')}</div>
    <p class="muted source-note">${sourceNote}</p>
    ${detail.key_points && detail.key_points.length
      ? `<h4>要点 <span class="muted" style="font-size:12px">· 提炼内容</span></h4><ul>${detail.key_points.map((k) => `<li>${esc(k)}</li>`).join('')}</ul>`
      : isPublic ? '<p class="muted">该卡未提取要点，正文为原文内容。</p>' : ''}
    ${assetsHtml ? `<h4>附图</h4>${assetsHtml}` : ''}
    ${detail.source_url ? `<p class="muted">来源：<a href="${esc(detail.source_url)}" target="_blank" rel="noopener noreferrer">${esc(detail.source_name || detail.source_url)}</a></p>` : ''}

    <div class="drawer-actions">
      <button class="primary-btn" data-ask-card="${esc(detail.card_id)}">💬 就这条继续问</button>
    </div>

    <h4>得分情况</h4>
    <div class="quality-grid">
      ${qcell('置信度', pct(q.confidence), '综合验证次数、正负反馈与权威级别后的可信程度；百分比越高，越值得优先采用。')}
      ${qcell('后验方差', q.posterior_var != null ? Number(q.posterior_var).toFixed(4) : '-', '置信度的不确定程度；数值越小说明结论越稳定，新卡或反馈少的卡通常更大。')}
      ${qcell('α(有用)', q.alpha != null ? Number(q.alpha).toFixed(2) : '-', '贝叶斯后验中的有用反馈强度；每次「有用」反馈会增大 α。')}
      ${qcell('β(没用)', q.beta != null ? Number(q.beta).toFixed(2) : '-', '贝叶斯后验中的没用反馈强度；每次「没用」反馈会增大 β。')}
      ${qcell('互证因子', q.corroboration_factor != null ? Number(q.corroboration_factor).toFixed(2) : '-', '不同来源互相印证的程度；多来源结论一致时更高，单一来源时接近 1。')}
      ${qcell('验证次数', q.verify_count, '该卡累计被验证或反馈的次数；次数越多，置信度通常越稳定。')}
    </div>

    ${detail.disputed && detail.can_resolve_dispute ? `<h4>争议处理</h4>
      <p class="muted">核实后选择处理方式。处理结果会写入决策链与质量事件，项目卡同时写入项目审计。</p>
      <div class="drawer-actions">
        <button class="mini-btn" data-dispute-action="keep" data-dispute-card="${esc(detail.card_id)}">核实有效，解除争议</button>
        <button class="mini-btn danger" data-dispute-action="withdraw" data-dispute-card="${esc(detail.card_id)}">确认失效，移出知识库</button>
      </div>` : ''}

    <h4>反馈 <span class="muted" style="font-size:12px">总 ${total}（有用 ${solved} / 没用 ${unsolved} / 争议 ${disputed}）</span></h4>
    <div class="feedback-row" id="fb-buttons">
      <button class="fb-btn" data-fb="solved">👍 有用</button>
      <button class="fb-btn" data-fb="unsolved">👎 没用</button>
      ${detail.disputed
        ? '<button class="fb-btn" disabled>⚠ 已上报争议</button>'
        : '<button class="fb-btn" data-fb="disputed" title="上报后会进入待裁决队列，需要填写争议原因">⚠ 上报争议</button>'}
    </div>
    <p class="muted source-note">有用 / 没用是即时评价，会直接调整置信度，低于 50% 会进入低置信待确认；上报争议是治理动作，会进入待裁决队列，需要填写原因。</p>

    <h4>同题多解</h4>
    <div>${altsHtml}</div>

    <h4>审核决策链溯源</h4>
    <ul class="trace-list">${steps}</ul>
  `;
  highlightWithin($('drawer-body'));
}

function submitFeedback(type) {
  if (!currentDetailId) return;
  const cardId = currentDetailId;
  let reason = '';
  if (type === 'disputed') {
    const input = window.prompt('请简要说明争议点（必填，用于裁决参考）');
    if (input === null) return;
    reason = (input || '').trim();
    if (!reason) { toast('请填写争议原因后再上报', true); return; }
    if (!window.confirm('上报后该卡片会进入贡献人或项目负责人的待裁决队列，确认继续？')) return;
  }
  const beforeConf = currentDetail ? currentDetail.confidence : null;
  api('/api/cards/' + encodeURIComponent(cardId) + '/feedback', {
    method: 'POST',
    body: JSON.stringify({
      feedback_type: type, scene: 'web', user_id: state.callerId, reason,
    }),
  }).then((res) => {
    if (type === 'disputed') {
      toast('已上报争议，等待贡献人或项目负责人裁决');
    } else {
      const afterConf = res.card_quality ? res.card_quality.confidence : null;
      const delta = (beforeConf != null && afterConf != null)
        ? `，置信 ${pct(beforeConf)} → ${pct(afterConf)}` : '';
      const counts = res.card_quality
        ? `（累计有用 ${res.card_quality.solved || 0} / 没用 ${res.card_quality.unsolved || 0}）`
        : '';
      toast(`已记录${type === 'solved' ? '有用' : '没用'}反馈${delta}${counts}`);
    }
    openDetail(cardId);
    const r = state.byId[cardId];
    if (r && res.card_quality) r.confidence = res.card_quality.confidence;
    window.dispatchEvent(new CustomEvent('kb:feedback', {
      detail: { cardId, quality: res.card_quality },
    }));
  }).catch((e) => {
    if (e.status === 409) toast('24 小时内已提交过同类反馈', true);
    else toast('反馈失败：' + e.message, true);
  });
}

function submitPromote(cardId) {
  if (!window.confirm('转为公开卡后，该经验会进入公开知识库；原卡保持不变，相同内容在公开库只展示一次。确认继续？')) return;
  api('/api/cards/' + encodeURIComponent(cardId) + '/promote', {
    method: 'POST', body: JSON.stringify({ confirm: true }),
  }).then((res) => {
    toast(res.message || (res.existing ? '公开库已存在相同内容' : '已转为公开卡'));
    openDetail(cardId);
  }).catch((e) => toast('转换失败：' + e.message, true));
}

function submitReview(cardId) {
  if (!window.confirm('确认这条经验仍然有效？标记后会刷新复核时间并移出待复核。')) return;
  api('/api/cards/' + encodeURIComponent(cardId) + '/review', {
    method: 'POST', body: JSON.stringify({ action: 'confirm' }),
  }).then((res) => {
    toast(res.message || '已标记复核通过');
    openDetail(cardId);
  }).catch((e) => toast('操作失败：' + e.message, true));
}

function submitDisputeResolution(cardId, action) {
  const keep = action === 'keep';
  const ok = window.confirm(keep
    ? '确认该经验核实有效？解除争议标记后会恢复正常排序。'
    : '确认该经验失效？卡片会从检索和项目列表中移除，但保留处理记录。');
  if (!ok) return;
  api('/api/cards/' + encodeURIComponent(cardId) + '/dispute-resolution', {
    method: 'POST', body: JSON.stringify({ action }),
  }).then((res) => {
    const msg = res.message || (keep ? '已解除争议' : '已移出知识库');
    toast(msg);
    if (currentList) {
      currentList.items = (currentList.items || []).filter((c) => c.card_id !== cardId);
      if (currentList.opts && currentList.opts.onChange) currentList.opts.onChange();
      if (currentList.items.length) renderList();
      else closeDetail();
    } else {
      closeDetail();
    }
    window.dispatchEvent(new CustomEvent('kb:dispute-resolved', {
      detail: { cardId, action },
    }));
  }).catch((e) => toast('处理失败：' + e.message, true));
}

/** 抽屉内事件一次绑定（main 启动时调用） */
export function bindDrawer() {
  $('drawer-close').onclick = closeDetail;
  $('drawer-overlay').onclick = closeDetail;
  $('drawer-body').addEventListener('click', (e) => {
    const promote = e.target.closest('[data-promote-card]');
    if (promote) {
      e.stopPropagation();
      submitPromote(promote.dataset.promoteCard);
      return;
    }
    const review = e.target.closest('[data-review-card]');
    if (review) {
      e.stopPropagation();
      submitReview(review.dataset.reviewCard);
      return;
    }
    const dispute = e.target.closest('[data-dispute-action]');
    if (dispute) {
      e.stopPropagation();
      submitDisputeResolution(dispute.dataset.disputeCard, dispute.dataset.disputeAction);
      return;
    }
    const fb = e.target.closest('[data-fb]');
    if (fb) { submitFeedback(fb.dataset.fb); return; }
    const alt = e.target.closest('.alt-row');
    if (alt && alt.dataset.card) { openDetail(alt.dataset.card); }
    // data-open-card / data-open-report / data-ask-card 由 main 的全局委托统一处理
  });
}
