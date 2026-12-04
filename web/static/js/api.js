/* 后端 REST 封装 + 对话 SSE 流式解析。 */

export function api(path, opts = {}) {
  const options = Object.assign(
    { headers: { 'Content-Type': 'application/json' } },
    opts,
  );
  return fetch(path, options).then(async (r) => {
    const text = await r.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
    if (!r.ok) {
      const detail = data && data.detail;
      const reason = (detail && (detail.message || detail.reason)) || detail || r.statusText;
      const err = new Error(typeof reason === 'string' ? reason : JSON.stringify(reason));
      err.status = r.status;
      err.data = data;
      throw err;
    }
    return data;
  });
}

/**
 * POST /api/chat/stream 并逐事件回调。
 * handlers: { stage, delta, branch, citation, done, error }
 */
export async function streamChat(payload, handlers = {}, signal) {
  const res = await fetch('/api/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  });
  if (!res.ok || !res.body) {
    let detail = '';
    try { detail = await res.text(); } catch (e) { /* ignore */ }
    throw new Error(`HTTP ${res.status}${detail ? ' ' + detail.slice(0, 160) : ''}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buf = '';

  const dispatch = (block) => {
    let event = 'message';
    const dataLines = [];
    block.split('\n').forEach((line) => {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
    });
    if (!dataLines.length) return;
    let data;
    try { data = JSON.parse(dataLines.join('\n')); } catch (e) { data = dataLines.join('\n'); }
    const fn = handlers[event];
    if (fn) fn(data);
  };

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      if (block.trim()) dispatch(block);
    }
  }
  if (buf.trim()) dispatch(buf);
}
