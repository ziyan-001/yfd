/* 格式化工具：置信度 / 日期 / 百分比。 */

export function pct(v) {
  if (v == null || isNaN(Number(v))) return '-';
  return Math.round(Number(v) * 100) + '%';
}

export function confColor(c) {
  if (c == null) return 'var(--muted)';
  if (c >= 0.8) return 'var(--green)';
  if (c >= 0.5) return 'var(--amber)';
  return 'var(--red)';
}

export function fmtTs(ts) {
  if (!ts) return '';
  const n = Number(ts);
  if (!n) return '';
  const d = new Date(n * 1000);
  if (isNaN(d)) return '';
  return d.toISOString().slice(0, 10);
}

/** 统一日期时间：ISO / epoch → YYYY-MM-DD HH:mm；纯日期原样返回。 */
export function fmtDateTime(v, fallback = '—') {
  if (v == null || v === '') return fallback;
  const s = String(v).trim();
  if (!s) return fallback;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s;
  let d;
  if (/^\d{9,13}$/.test(s)) {
    let n = Number(s);
    if (s.length <= 10) n *= 1000;
    d = new Date(n);
  } else {
    d = new Date(s.includes('T') ? s : s.replace(' ', 'T'));
  }
  if (isNaN(d.getTime())) return s;
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 今天 YYYY-MM-DD */
export function todayStr() {
  // 用本地时区日期，避免凌晨 0-8 点 toISOString 仍返回前一天
  const d = new Date();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${d.getFullYear()}-${m}-${day}`;
}

/** 本周一 ~ 今天，用于工作台标题 */
export function weekRange() {
  const now = new Date();
  const monday = new Date(now);
  monday.setDate(now.getDate() - ((now.getDay() + 6) % 7));
  return `${monday.toISOString().slice(5, 10)} ~ ${now.toISOString().slice(5, 10)}`;
}

export function greeting() {
  const h = new Date().getHours();
  if (h < 6) return '夜深了';
  if (h < 12) return '早上好';
  if (h < 14) return '中午好';
  if (h < 18) return '下午好';
  return '晚上好';
}

export const TIER_LABELS = {
  verified: '✅已验证',
  disputed: '⚡有争议',
  pending: '⚠️待验证',
};

export function tierLabel(tier) {
  return TIER_LABELS[tier] || '⚠️待验证';
}
