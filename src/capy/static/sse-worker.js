'use strict';
// Capy 看板共享事件流：同一浏览器同源的所有标签页共用一条 /events SSE 连接，
// 避免每标签页开 2 条长连接把 Chrome 对同源的 6 条 HTTP/1.1 连接占满。
// 事件名列表与 templates/index.html 里的 SSE_TYPES 保持一致（测试会校验）。
const SSE_TYPES = ["config_changed", "snapshot", "session_discovered", "user_message", "assistant_message",
  "tool_use", "tool_error", "turn_finished", "subagent_start", "subagent_done",
  "task_created", "task_updated", "context_compacted", "api_error", "hosted_turn_done",
  "hosted_api_retry", "hosted_rate_limit", "hosted_fast_mode", "hosted_conversation_reset",
  "hosted_session_switched", "hosted_foreign_turn", "hosted_approval", "interaction_pending",
  "interaction_resolved", "turn_interrupted", "turn_delta", "stream_part",
  "tool_output",
  "remote_message_sent", "remote_message_done", "hosted_exited",
  "session_metadata_changed", "projects_starred_changed", "queue_changed",
  "sessions_reloaded", "project_secret_detected", "project_secret_cleared"];

const ports = new Set();
let source = null;
let generation = 0;
let lastSeq = 0;
let lastActivity = 0;
let openedOnce = false;
let failed = false;
let available = typeof EventSource === 'function';

function broadcast(msg) {
  for (const port of ports) {
    try {
      port.postMessage(msg);
    } catch (e) {
      ports.delete(port);
    }
  }
}

function connect() {
  if (source) {
    try { source.close(); } catch (e) {}
  }
  generation++;
  const gen = generation;
  let s;
  try {
    if (typeof EventSource !== 'function') throw new Error('EventSource unavailable');
    s = source = new EventSource('/events');
    available = true;
  } catch (e) {
    source = null;
    available = false;
    failed = true;
    lastActivity = Date.now();
    broadcast({kind: 'error'});
    return;
  }
  lastActivity = Date.now();
  const onEvent = type => event => {
    if (gen !== generation) return;
    lastActivity = Date.now();
    if (type !== 'keepalive') {
      // 服务端每个事件帧都带 id: <seq>，优先直接取 lastEventId，避免重复解析大 JSON。
      if (event && event.lastEventId !== undefined && event.lastEventId !== '') {
        const seq = Number(event.lastEventId);
        if (Number.isFinite(seq)) lastSeq = seq;
      } else {
        try {
          const parsed = JSON.parse(event.data);
          if (parsed && Number.isFinite(parsed.seq)) lastSeq = parsed.seq;
        } catch (e) {}
      }
    }
    broadcast({kind: 'event', type, data: event.data});
  };
  for (const type of SSE_TYPES) s.addEventListener(type, onEvent(type));
  s.addEventListener('keepalive', onEvent('keepalive'));
  s.onopen = () => {
    if (gen !== generation) return;
    const reconnected = openedOnce;
    openedOnce = true;
    failed = false;
    lastActivity = Date.now();
    if (reconnected) lastSeq = 0;
    broadcast({kind: 'open', reconnected});
  };
  s.onerror = () => {
    if (gen !== generation) return;
    failed = true;
    broadcast({kind: 'error'});
  };
}

self.onconnect = event => {
  const port = event.ports[0];
  ports.add(port);
  port.onmessage = e => {
    const msg = e.data || {};
    if (msg.kind === 'hello') {
      try {
        port.postMessage({kind: 'state', seq: lastSeq, down: failed, available});
      } catch (err) {}
    } else if (msg.kind === 'recheck') {
      if (!source || failed || Date.now() - lastActivity > 45000) {
        connect();
      } else {
        try { port.postMessage({kind: 'pong'}); } catch (err) {}
      }
    } else if (msg.kind === 'bye') {
      ports.delete(port);
      port.onmessage = null;
      try { if (port.close) port.close(); } catch (err) {}
    }
  };
};

connect();
setInterval(() => {
  if (Date.now() - lastActivity > 90000) connect();
}, 30000);
