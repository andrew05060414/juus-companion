const state = {
  personas: [],
  models: [],
  personaId: null,
  modelId: null,
  viewSeq: 0,
  queue: Promise.resolve(),
  shownIds: new Set(),
  unread: new Set(),
  proactive: null,
};

const JOB_STATES = {
  scheduled: '等待中',
  ready: '已发出',
  acked: '已送达',
  skipped: '没发',
  failed: '失败',
  cancelled: '已取消',
};

const $ = (selector) => document.querySelector(selector);
const timeline = $('#timeline');
const input = $('#message-input');

function escapeText(node, text) {
  node.textContent = text == null ? '' : String(text);
  return node;
}

function timeLabel(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function dayLabel(iso) {
  const date = new Date(iso || Date.now());
  if (Number.isNaN(date.getTime()) || date.toDateString() === new Date().toDateString()) return '今天';
  return date.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
}

function dayDivider(label) {
  const divider = document.createElement('div');
  divider.className = 'day-divider';
  return escapeText(divider, label);
}

function bubbleRow(text, role) {
  const row = document.createElement('div');
  row.className = `row ${role}`;
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  escapeText(bubble, text);
  row.appendChild(bubble);
  return row;
}

function metaRow(text, role) {
  const meta = document.createElement('div');
  meta.className = `meta ${role}`;
  escapeText(meta, text);
  return meta;
}

function scrollBottom() {
  timeline.scrollTop = timeline.scrollHeight;
}

function appendUser(text, at = new Date().toISOString()) {
  timeline.appendChild(bubbleRow(text, 'user'));
  timeline.appendChild(metaRow(`${timeLabel(at)} 已送达`, 'user'));
  scrollBottom();
}

function snapshotSession() {
  return {
    personaId: state.personaId,
    modelId: state.modelId,
    includeContext: $('#context-toggle').checked,
    includeMemory: $('#memory-toggle').checked,
  };
}

function sessionMatches(session) {
  return state.personaId === session.personaId && state.modelId === session.modelId;
}

function viewMatches(session, viewSeq) {
  return state.viewSeq === viewSeq && sessionMatches(session);
}

async function appendAssistantBubbles(bubbles, label, at, session, expectedViewSeq = state.viewSeq) {
  if (!viewMatches(session, expectedViewSeq)) return;
  const typing = document.createElement('div');
  typing.className = 'typing';
  typing.textContent = '正在输入…';
  timeline.appendChild(typing);
  scrollBottom();
  await new Promise((resolve) => setTimeout(resolve, 260));
  typing.remove();
  if (!viewMatches(session, expectedViewSeq)) return;
  for (const item of bubbles) {
    if (!viewMatches(session, expectedViewSeq)) return;
    timeline.appendChild(bubbleRow(item.text, 'assistant'));
    scrollBottom();
    await new Promise((resolve) => setTimeout(resolve, 160));
  }
  if (!viewMatches(session, expectedViewSeq)) return;
  timeline.appendChild(metaRow(`${label || ''} ${timeLabel(at)}`.trim(), 'assistant'));
  const metas = timeline.querySelectorAll('.meta.user');
  if (metas.length) metas[metas.length - 1].textContent = `${timeLabel(at)} 已读`;
  scrollBottom();
}

function renderSelectors() {
  const personaList = $('#persona-list');
  personaList.innerHTML = '';
  for (const persona of state.personas) {
    const button = document.createElement('button');
    button.type = 'button';
    const unread = [...state.unread].some((lane) => lane.startsWith(`${persona.id}:`));
    button.className = `persona-button${persona.id === state.personaId ? ' active' : ''}${unread ? ' unread' : ''}`;
    button.innerHTML = `<strong></strong><span></span>`;
    button.querySelector('strong').textContent = persona.display_name;
    button.querySelector('span').textContent = `${persona.english_name} · ${persona.faction}`;
    button.addEventListener('click', () => {
      state.personaId = persona.id;
      renderSelectors();
      renderHeader();
      renderProactive();
      loadHistory();
    });
    personaList.appendChild(button);
  }

  const modelList = $('#model-list');
  modelList.innerHTML = '';
  for (const model of state.models) {
    const button = document.createElement('button');
    button.type = 'button';
    const modelUnread = state.unread.has(`${state.personaId}:${model.id}`);
    button.className = `model-button${model.id === state.modelId ? ' active' : ''}${modelUnread ? ' unread' : ''}`;
    button.innerHTML = `<strong></strong><span></span>`;
    button.querySelector('strong').textContent = model.label + (model.configured ? '' : '（演示兜底）');
    button.querySelector('span').textContent = model.model_name;
    button.addEventListener('click', () => {
      state.modelId = model.id;
      renderSelectors();
      renderHeader();
      loadHistory();
    });
    modelList.appendChild(button);
  }
}

function renderHeader() {
  const persona = state.personas.find((item) => item.id === state.personaId);
  const model = state.models.find((item) => item.id === state.modelId);
  $('#chat-title').textContent = persona ? persona.display_name : '请选择角色';
  $('#chat-subtitle').textContent = model ? `${model.label} · 单聊` : '';
}

function renderContext(context) {
  const slots = $('#context-slots');
  slots.innerHTML = '';
  const labels = { time_period: '时段', weather: '天气', schedule: '日程', energy: '精力' };
  for (const [key, label] of Object.entries(labels)) {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = context[key] || '';
    slots.append(dt, dd);
  }
}

async function loadHistory({ clearBeforeFetch = true } = {}) {
  if (!state.personaId || !state.modelId) return;
  const viewSeq = ++state.viewSeq;
  const session = snapshotSession();
  if (state.unread.delete(`${session.personaId}:${session.modelId}`)) renderSelectors();
  if (clearBeforeFetch) {
    timeline.innerHTML = '<div class="day-divider">今天</div>';
  }
  const response = await fetch(`/api/history?character_id=${encodeURIComponent(session.personaId)}&model_id=${encodeURIComponent(session.modelId)}`);
  const data = await response.json();
  if (!viewMatches(session, viewSeq)) return;
  timeline.innerHTML = '';
  state.shownIds = new Set();
  let shownDay = null;
  for (const item of data.items || []) {
    const day = dayLabel(item.at);
    if (day !== shownDay) timeline.appendChild(dayDivider(day));
    shownDay = day;
    if (item.role === 'user') {
      timeline.appendChild(bubbleRow(item.text, 'user'));
      timeline.appendChild(metaRow(`${timeLabel(item.at)} 已读`, 'user'));
    } else {
      for (const text of item.bubbles || []) timeline.appendChild(bubbleRow(text, 'assistant'));
      const prefix = item.proactive ? '主动 · ' : '';
      const meta = metaRow(`${prefix}${item.model_id || ''} ${timeLabel(item.at)}`.trim(), 'assistant');
      if (item.proactive) meta.className = 'meta assistant proactive';
      timeline.appendChild(meta);
    }
    if (item.id) state.shownIds.add(item.id);
  }
  if (shownDay !== '今天') timeline.appendChild(dayDivider('今天'));
  scrollBottom();
}

function payload(message, session) {
  return {
    character_id: session.personaId,
    model_id: session.modelId,
    message,
    include_context: session.includeContext,
    include_memory: session.includeMemory,
  };
}

function recallRow(recalled) {
  if (!recalled || !recalled.length) return null;
  const quoted = recalled.map((hit) => `「${hit.text}」`).join(' ');
  const row = metaRow(`想起了 ${recalled.length} 句早先的话：${quoted}`, 'assistant');
  row.className = 'meta assistant recall';
  return row;
}

async function renderReplyOrRefresh(reply, session, startViewSeq) {
  if (state.viewSeq !== startViewSeq) {
    await loadHistory({ clearBeforeFetch: false });
    return;
  }
  if (reply) {
    await appendAssistantBubbles(reply.bubbles, reply.model_label, new Date().toISOString(), session, startViewSeq);
    const recall = recallRow(reply.recalled);
    if (recall && viewMatches(session, startViewSeq)) {
      timeline.appendChild(recall);
      scrollBottom();
    }
  }
}

async function sendChat(message, session) {
  const startViewSeq = state.viewSeq;
  if (sessionMatches(session)) appendUser(message);
  const response = await fetch('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload(message, session)),
  });
  const data = await response.json();
  if (!response.ok || data.error) throw new Error(data.error || `HTTP ${response.status}`);
  if (!sessionMatches(session)) return;
  await renderReplyOrRefresh(data.reply, session, startViewSeq);
}

function compareCard(result) {
  const card = document.createElement('div');
  card.className = 'compare-card';
  const title = document.createElement('h3');
  title.textContent = result.model_label;
  if (!result.configured) {
    const badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = '演示兜底';
    title.appendChild(badge);
  }
  card.appendChild(title);
  if (!result.ok) {
    const error = document.createElement('div');
    error.className = 'error';
    error.textContent = result.error;
    card.appendChild(error);
    return card;
  }
  for (const item of result.bubbles) {
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    bubble.textContent = item.text;
    card.appendChild(bubble);
  }
  const meta = document.createElement('div');
  meta.className = 'meta';
  meta.textContent = `${result.elapsed_ms} ms`;
  card.appendChild(meta);
  return card;
}

async function sendCompare(message, session) {
  const startViewSeq = state.viewSeq;
  if (sessionMatches(session)) appendUser(message);
  const panel = $('#compare-panel');
  const results = $('#compare-results');
  if (sessionMatches(session)) {
    panel.classList.remove('hidden');
    results.innerHTML = '<div class="typing">两个模型都在输入…</div>';
  }
  const response = await fetch('/api/compare', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      character_id: session.personaId,
      model_id: session.modelId,
      message,
      include_context: session.includeContext,
      include_memory: session.includeMemory,
    }),
  });
  const data = await response.json();
  if (!response.ok || data.error) throw new Error(data.error || `HTTP ${response.status}`);
  if (!sessionMatches(session)) return;
  results.innerHTML = '';
  for (const result of Object.values(data.results || {})) results.appendChild(compareCard(result));
  const current = data.results?.[session.modelId];
  await renderReplyOrRefresh(current?.ok ? current : null, session, startViewSeq);
}

function enqueue(kind) {
  const message = input.value.trim();
  if (!message || !state.personaId) return;
  const session = snapshotSession();
  input.value = '';
  state.queue = state.queue.then(async () => {
    try {
      if (kind === 'compare') await sendCompare(message, session);
      else await sendChat(message, session);
    } catch (error) {
      if (!sessionMatches(session)) return;
      const row = document.createElement('div');
      row.className = 'error';
      row.textContent = error.message;
      timeline.appendChild(row);
      scrollBottom();
    }
  });
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const data = await response.json();
  if (!response.ok || data.error) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function renderProactive() {
  const info = state.proactive;
  const card = $('#proactive-card');
  if (!info || !info.available) {
    card.classList.add('hidden');
    return;
  }
  card.classList.remove('hidden');
  const settings = info.settings;
  const enabled = Boolean(settings.enabled[state.personaId]);
  $('#proactive-toggle').checked = enabled;
  $('#proactive-button').disabled = !enabled;
  $('#proactive-rules').textContent = enabled
    ? `已打开。免打扰 ${settings.quiet_hours}（问候不发，提醒推迟）；问候每天最多 ${settings.daily_cap} 条。`
    : `默认关闭。打开后才会主动找你；免打扰 ${settings.quiet_hours}，每天最多 ${settings.daily_cap} 条问候。`;
  const list = $('#proactive-jobs');
  list.innerHTML = '';
  for (const job of info.jobs.filter((item) => item.character_id === state.personaId).slice(0, 5)) {
    const li = document.createElement('li');
    const label = document.createElement('span');
    label.className = 'state';
    label.textContent = JOB_STATES[job.state] || job.state;
    const detail = document.createElement('span');
    const kind = job.trigger_type === 'reminder' ? `提醒：${job.note}` : '问候';
    const extra = [];
    if (job.attempts > 1) extra.push(`试了 ${job.attempts} 次`);
    if (job.last_error) extra.push(job.last_error);
    detail.textContent = `${kind} · ${timeLabel(job.due_at)}${extra.length ? ' · ' + extra.join('，') : ''}`;
    li.append(label, detail);
    list.appendChild(li);
  }
}

async function refreshProactive() {
  const response = await fetch('/api/proactive');
  state.proactive = await response.json();
  renderProactive();
}

function showProactiveItem(item) {
  if (state.shownIds.has(item.message_id)) return;
  if (item.character_id !== state.personaId || item.model_id !== state.modelId) {
    state.unread.add(`${item.character_id}:${item.model_id}`);
    return;
  }
  state.shownIds.add(item.message_id);
  const parser = /<bubble>([\s\S]*?)<\/bubble>/g;
  let match;
  while ((match = parser.exec(item.content || '')) !== null) {
    timeline.appendChild(bubbleRow(match[1], 'assistant'));
  }
  const meta = metaRow(`主动 · ${item.model_id} ${timeLabel(item.at)}`, 'assistant');
  meta.className = 'meta assistant proactive';
  timeline.appendChild(meta);
  scrollBottom();
}

async function pollProactive() {
  if (!state.proactive || !state.proactive.available) return;
  const data = await postJson('/api/proactive/pending');
  const items = data.items || [];
  for (const item of items) showProactiveItem(item);
  if (items.length) {
    // The message is already in the server history, so confirm even when it
    // belongs to another conversation; that one is marked unread instead.
    await postJson('/api/proactive/ack', { message_ids: items.map((item) => item.message_id) });
    renderSelectors();
  }
  await refreshProactive();
}

async function toggleProactive() {
  const enabled = $('#proactive-toggle').checked;
  const data = await postJson('/api/proactive/settings', { character_id: state.personaId, enabled });
  state.proactive.settings = data.settings;
  renderProactive();
}

async function scheduleProactive() {
  const note = $('#proactive-note').value.trim();
  const delay = Number($('#proactive-delay').value) || 0;
  const requestKey = `page-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  await postJson('/api/proactive/schedule', {
    request_key: requestKey,
    character_id: state.personaId,
    model_id: state.modelId,
    trigger_type: note ? 'reminder' : 'greeting',
    note,
    delay_seconds: delay,
  });
  $('#proactive-note').value = '';
  await refreshProactive();
}

function showSideError(error) {
  $('#proactive-rules').textContent = `出错：${error.message}`;
}

async function boot() {
  const response = await fetch('/api/bootstrap');
  const data = await response.json();
  state.personas = data.personas || [];
  state.models = data.models || [];
  state.personaId = state.personas[0]?.id || null;
  state.modelId = state.models[0]?.id || null;
  renderSelectors();
  renderHeader();
  renderContext(data.context || {});
  await loadHistory();
  await refreshProactive();
  setInterval(() => pollProactive().catch(showSideError), 3000);
}

$('#composer').addEventListener('submit', (event) => {
  event.preventDefault();
  enqueue('chat');
});
$('#compare-button').addEventListener('click', () => enqueue('compare'));
$('#close-compare').addEventListener('click', () => $('#compare-panel').classList.add('hidden'));
$('#proactive-toggle').addEventListener('change', () => toggleProactive().catch(showSideError));
$('#proactive-button').addEventListener('click', () => scheduleProactive().catch(showSideError));

boot().catch((error) => {
  timeline.innerHTML = '';
  const row = document.createElement('div');
  row.className = 'error';
  row.textContent = `启动失败：${error.message}`;
  timeline.appendChild(row);
});
