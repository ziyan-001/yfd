/* 设置模态：能力状态 / 工号 / 密级上限 / API Key / 采集快捷键。 */

import { api } from '../api.js';
import { state, loadHealth, loadSettings } from '../store.js';
import { $, esc, toast } from '../utils/dom.js';

export function openSettings() {
  $('settings-modal').classList.remove('hidden');
  $('settings-overlay').classList.remove('hidden');
  renderSettingsBody();
}

export function closeSettings() {
  $('settings-modal').classList.add('hidden');
  $('settings-overlay').classList.add('hidden');
}

function renderSettingsBody() {
  const cap = state.capabilities;
  const capTag = cap.capture
    ? '<span class="cap-status cap-up">● 在线</span>'
    : '<span class="cap-status cap-down">● 未启动</span>';
  const body = $('settings-body');
  body.innerHTML = `
    <h4 style="margin-top:0">能力状态</h4>
    <p class="muted">语义检索：${cap.embedding === false ? '不可用（关键词模式）' : (cap.embedding ? '可用' : '检测中…')} · LLM：${cap.llm_configured ? '已配置' : '未配置'} · 采集服务：${capTag}</p>
    <div class="form-row"><label>当前登录</label>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px">
        <span>👤 ${esc(state.userName || state.callerId || '未登录')}（${esc(state.callerId || '-')}）</span>
        <button class="mini-btn" id="logout-btn">退出登录</button>
      </div></div>
    <div class="form-row"><label>密级上限（仅展示 ≤ 该密级的卡片）</label>
      <select id="set-maxclass" style="width:100%;padding:9px;border:1px solid var(--border);border-radius:7px;background:var(--panel-2);color:var(--text)">
        <option value="L4">L4 绝密（全部可见）</option>
        <option value="L3">L3 机密</option>
        <option value="L2">L2 秘密</option>
        <option value="L1">L1 内部</option>
        <option value="L0">L0 公开</option>
      </select></div>
    <div class="form-row"><label>API Key（加密存储，不回传明文）</label>
      <input id="set-key" type="password" placeholder="sk-..." autocomplete="off" /></div>
    <p class="muted" style="font-size:12px">模型可在「问经验」页按需切换，这里不单独配置。</p>
    <h4 style="margin:18px 0 8px">飞书日报</h4>
    <label class="check-row"><input id="set-auto-feishu" type="checkbox" />
      <span class="check-text">每天定时自动发送日报到飞书</span></label>
    <div class="form-row"><label>发送时间</label><input id="set-auto-time" type="time" value="18:30" /></div>
    <label class="check-row"><input id="set-docs" type="checkbox" checked />
      <span class="check-text">生成日报时结合飞书文档与聊天文件提取待办</span></label>
    <label class="check-row"><input id="set-doc-search" type="checkbox" />
      <span class="check-text">自动搜索我当天编辑过的飞书文档（需文档搜索权限，未开通会自动跳过）</span></label>
    <p class="muted" style="font-size:12px">文档链接与正文在「个人回顾 · 碎片库」维护。</p>
    <h4 style="margin:18px 0 8px">日报 / 周报 / 月报</h4>
    <label class="check-row"><input id="set-auto-push" type="checkbox" checked />
      <span class="check-text">日报生成后自动推送相关公开经验（不必等确认）</span></label>
    <label class="check-row"><input id="set-weekly" type="checkbox" checked />
      <span class="check-text">自动生成周报（每周生成上一个完整自然周）</span></label>
    <div class="form-row"><label>周报生成时间</label><input id="set-weekly-time" type="time" value="19:00" /></div>
    <label class="check-row"><input id="set-monthly" type="checkbox" checked />
      <span class="check-text">自动生成月报（每月生成上一个完整自然月）</span></label>
    <div class="form-row"><label>月报生成时间</label><input id="set-monthly-time" type="time" value="19:00" /></div>
    <h4 style="margin:18px 0 8px">项目知识资产包</h4>
    <label class="check-row"><input id="set-pack-auto" type="checkbox" checked />
      <span class="check-text">新团队卡 / 碎片 / 待办变化时自动生成草稿（不自动发布）</span></label>
    <div class="form-row">
      <label>变化去抖（分钟）</label>
      <input id="set-pack-debounce" type="number" min="1" max="60" step="1" value="5" />
      <p class="muted" style="font-size:12px;margin:6px 0 0;line-height:1.6">
        最后一次变更后静默等待的分钟数，期间的多次改动会合并成一次草稿。
        默认 5 分钟，可设 1 到 60：设得太小会频繁生成草稿和通知，设得太大草稿更新会滞后。
      </p>
    </div>
    <label class="check-row"><input id="set-pack-notify" type="checkbox" checked />
      <span class="check-text">生成后通知项目负责人确认</span></label>
    <h4 style="margin:18px 0 8px">专家画像与隐私</h4>
    <p class="muted">专家地图已并入经验查询；公开范围、匿名与是否接受求助在专家画像中设置。</p>
    <div class="form-row"><button class="mini-btn" id="open-expert-self">打开个人专家画像与隐私设置</button></div>
    <button class="primary-btn" id="save-settings" style="margin-top:6px">保存</button>
    <p id="set-capture" class="muted" style="font-size:12px;margin-top:10px">采集快捷键：检测中…（启动 capture 后可在此查看）</p>
  `;

  api('/api/settings').then((s) => {
    if (!s) return;
    $('set-maxclass').value = s.max_classification || 'L4';
    $('set-auto-feishu').checked = !!s.feishu_auto_send;
    $('set-auto-time').value = s.feishu_send_time || '18:30';
    $('set-docs').checked = s.feishu_include_docs !== false;
    $('set-doc-search').checked = !!s.feishu_doc_search;
    $('set-auto-push').checked = s.report_auto_push !== false;
    $('set-weekly').checked = s.weekly_report_enabled !== false;
    $('set-weekly-time').value = s.weekly_report_time || '19:00';
    $('set-monthly').checked = s.monthly_report_enabled !== false;
    $('set-monthly-time').value = s.monthly_report_time || '19:00';
    $('set-pack-auto').checked = s.project_pack_auto_enabled !== false;
    $('set-pack-debounce').value = s.project_pack_debounce_minutes || 5;
    $('set-pack-notify').checked = s.project_pack_notify_owner !== false;
    if (s.api_key_configured) $('set-key').placeholder = '••••' + (s.api_key_tail || '');
  }).catch(() => { /* 后端未就绪时静默 */ });

  const logout = $('logout-btn');
  if (logout) {
    logout.onclick = async () => {
      try { await api('/api/auth/logout', { method: 'POST' }); } catch (e) { /* ignore */ }
      localStorage.removeItem('kb_user');
      location.reload();
    };
  }

  api('/api/capture/hotkeys').then((h) => {
    const el = $('set-capture');
    if (!el) return;
    if (!h || h.available === false) {
      el.textContent = '采集快捷键：capture 未启动（:8766），运行 start.bat 后可查看';
      return;
    }
    const hk = h.hotkeys || {};
    el.innerHTML = '采集快捷键：截图 <b>' + esc(hk.screenshot || '未绑定') + '</b> · 采集选中文字 <b>' + esc(hk.capture_selection || '未绑定') + '</b>';
  }).catch(() => {
    const el = $('set-capture');
    if (el) el.textContent = '采集快捷键：capture 未启动';
  });

  $('save-settings').onclick = saveSettings;
  const expertBtn = $('open-expert-self');
  if (expertBtn) {
    expertBtn.onclick = () => {
      closeSettings();
      location.hash = '#/experts/me';
    };
  }
}

function saveSettings() {
  const payload = {
    max_classification: $('set-maxclass').value,
    api_key: $('set-key').value,
    feishu_auto_send: $('set-auto-feishu').checked,
    feishu_send_time: $('set-auto-time').value || '18:30',
    feishu_include_docs: $('set-docs').checked,
    feishu_doc_search: $('set-doc-search').checked,
    report_auto_push: $('set-auto-push').checked,
    weekly_report_enabled: $('set-weekly').checked,
    weekly_report_time: $('set-weekly-time').value || '19:00',
    monthly_report_enabled: $('set-monthly').checked,
    monthly_report_time: $('set-monthly-time').value || '19:00',
    project_pack_auto_enabled: $('set-pack-auto').checked,
    project_pack_debounce_minutes: Number($('set-pack-debounce').value || 5),
    project_pack_notify_owner: $('set-pack-notify').checked,
  };
  api('/api/settings', { method: 'PUT', body: JSON.stringify(payload) })
    .then(async () => {
      toast('设置已保存');
      await loadSettings();
      await loadHealth();
      closeSettings();
      window.dispatchEvent(new CustomEvent('kb:settings'));
    })
    .catch((e) => toast('保存失败：' + e.message, true));
}

export function bindSettings() {
  $('settings-btn').onclick = openSettings;
  $('settings-close').onclick = closeSettings;
  $('settings-overlay').onclick = closeSettings;
}
