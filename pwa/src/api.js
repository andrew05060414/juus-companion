function normalizeBaseUrl(baseUrl) {
  return String(baseUrl || '').trim().replace(/\/+$/, '');
}

export function parseSseBlock(block) {
  const lines = block.split(/\r?\n/);
  let eventName = 'message';
  const dataLines = [];

  for (const line of lines) {
    if (!line || line.startsWith(':')) continue;
    const colonIndex = line.indexOf(':');
    const field = colonIndex === -1 ? line : line.slice(0, colonIndex);
    const rawValue = colonIndex === -1 ? '' : line.slice(colonIndex + 1);
    const value = rawValue.startsWith(' ') ? rawValue.slice(1) : rawValue;
    if (field === 'event') {
      eventName = value || 'message';
    } else if (field === 'data') {
      dataLines.push(value);
    }
  }

  if (dataLines.length === 0) return null;
  const rawData = dataLines.join('\n');
  let parsed = rawData;
  try {
    parsed = JSON.parse(rawData);
  } catch {
    parsed = { text: rawData };
  }
  return { event: eventName, data: parsed };
}

export async function consumeSseResponse(response, onEvent) {
  const contentType = response.headers?.get?.('content-type') || '';
  if (!contentType.includes('text/event-stream')) {
    const payload = await response.json();
    await onEvent({ event: 'done', data: payload });
    return payload;
  }

  if (!response.body || typeof response.body.getReader !== 'function') {
    const fullText = await response.text();
    const blocks = fullText.split(/\r?\n\r?\n/);
    for (const block of blocks) {
      const parsed = parseSseBlock(block);
      if (parsed) await onEvent(parsed);
    }
    return null;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary = buffer.search(/\r?\n\r?\n/);
    while (boundary !== -1) {
      const chunk = buffer.slice(0, boundary);
      const separatorMatch = buffer.slice(boundary).match(/^\r?\n\r?\n/);
      buffer = buffer.slice(boundary + (separatorMatch ? separatorMatch[0].length : 2));
      const parsed = parseSseBlock(chunk);
      if (parsed) await onEvent(parsed);
      boundary = buffer.search(/\r?\n\r?\n/);
    }
  }

  buffer += decoder.decode();
  if (buffer.trim()) {
    const parsed = parseSseBlock(buffer);
    if (parsed) await onEvent(parsed);
  }
  return null;
}

export function createJuusApiClient({ baseUrl = '', fetchImpl = globalThis.fetch } = {}) {
  let apiBase = normalizeBaseUrl(baseUrl);

  function buildUrl(path) {
    return `${apiBase}${path}`;
  }

  async function requestJson(path, options = {}) {
    const response = await fetchImpl(buildUrl(path), {
      headers: {
        Accept: 'application/json',
        ...(options.body ? { 'Content-Type': 'application/json' } : {}),
        ...(options.headers || {}),
      },
      ...options,
    });
    if (!response.ok) {
      let detail = `${response.status}`;
      try {
        const errPayload = await response.json();
        detail = errPayload?.detail || errPayload?.error || errPayload?.message || detail;
      } catch {
        // Keep HTTP status fallback.
      }
      const error = new Error(String(detail));
      error.status = response.status;
      throw error;
    }
    if (response.status === 204) return null;
    return response.json();
  }

  async function requestWithFallback(candidates, options = {}) {
    let lastError = null;
    for (const candidate of candidates) {
      try {
        const path = typeof candidate === 'string' ? candidate : candidate.path;
        const method =
          typeof candidate === 'string'
            ? options.method || 'GET'
            : candidate.method || options.method || 'GET';
        const body =
          typeof candidate === 'string'
            ? options.body
            : candidate.body !== undefined
              ? candidate.body
              : options.body;
        return await requestJson(path, { ...options, method, body });
      } catch (error) {
        lastError = error;
        if (error.status !== 404 && error.status !== 405) {
          throw error;
        }
      }
    }
    throw lastError || new Error('API request failed');
  }

  return {
    getBaseUrl() {
      return apiBase;
    },
    setBaseUrl(nextBaseUrl) {
      apiBase = normalizeBaseUrl(nextBaseUrl);
    },

    async fetchBootstrap() {
      let bootstrapError = null;
      try {
        const data = await requestWithFallback(['/api/v1/bootstrap', '/api/bootstrap']);
        return {
          characters: data.characters || data.personas || [],
          conversations: data.conversations || [],
          secretary_character_id:
            data.secretary_character_id || data.secretary?.character_id || null,
          settings: data.settings || {},
          pending_approvals: Array.isArray(data.pending_approvals) ? data.pending_approvals : [],
        };
      } catch (error) {
        if (error.status !== 404) throw error;
        bootstrapError = error;
      }

      const results = await Promise.allSettled([
        requestWithFallback(['/api/v1/characters', '/api/characters', '/v1/characters']),
        requestWithFallback([
          '/api/v1/conversations',
          '/api/conversations',
          '/v1/conversations',
        ]),
        requestWithFallback([
          '/api/v1/secretary',
          '/api/secretary',
          '/api/settings/secretary',
        ]),
        requestWithFallback(['/api/v1/settings', '/api/settings']),
      ]);

      if (!results.some((item) => item.status === 'fulfilled')) {
        const firstRejected = results.find((item) => item.status === 'rejected');
        throw firstRejected?.reason || bootstrapError || new Error('Backend API unavailable');
      }

      const characters = results[0].status === 'fulfilled' ? results[0].value : [];
      const conversations = results[1].status === 'fulfilled' ? results[1].value : [];
      const secretary = results[2].status === 'fulfilled' ? results[2].value : null;
      const settings = results[3].status === 'fulfilled' ? results[3].value : {};

      return {
        characters: Array.isArray(characters)
          ? characters
          : characters?.items || characters?.characters || [],
        conversations: Array.isArray(conversations)
          ? conversations
          : conversations?.items || conversations?.conversations || [],
        secretary_character_id:
          secretary?.character_id ||
          secretary?.secretary_character_id ||
          settings?.secretary_character_id ||
          null,
        settings: settings || {},
        pending_approvals: [],
      };
    },

    async fetchMessages(conversationId, { query = '' } = {}) {
      const encoded = encodeURIComponent(conversationId);
      const suffix = query ? `?q=${encodeURIComponent(query)}` : '';
      const payload = await requestWithFallback([
        `/api/v1/conversations/${encoded}/messages${suffix}`,
        `/api/conversations/${encoded}/messages${suffix}`,
        `/v1/conversations/${encoded}/messages${suffix}`,
      ]);
      if (Array.isArray(payload)) return payload;
      return payload?.messages || payload?.items || [];
    },

    async sendMessageStream(conversation, payload, { onEvent, signal } = {}) {
      const encoded = encodeURIComponent(conversation.id);
      const body = JSON.stringify(payload);
      const candidates = [
        `/api/v1/conversations/${encoded}/messages?stream=true`,
        `/api/conversations/${encoded}/messages/stream`,
        `/api/conversations/${encoded}/messages`,
        conversation.type === 'group'
          ? `/v1/groups/${encoded}/messages`
          : '/v1/conversations/direct/messages',
      ];

      let lastError = null;
      for (const path of candidates) {
        const response = await fetchImpl(buildUrl(path), {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'text/event-stream, application/json',
          },
          body,
          signal,
        });
        if (response.status === 404 || response.status === 405) {
          lastError = new Error(`HTTP ${response.status}`);
          lastError.status = response.status;
          continue;
        }
        if (!response.ok) {
          let detail = `HTTP ${response.status}`;
          try {
            const errBody = await response.json();
            detail = errBody?.detail || errBody?.error || errBody?.message || detail;
          } catch {
            // Keep HTTP status fallback.
          }
          const error = new Error(String(detail));
          error.status = response.status;
          throw error;
        }
        return consumeSseResponse(response, onEvent);
      }
      throw lastError || new Error('Send message endpoint unavailable');
    },

    async createGroup({ title, character_ids }) {
      const primaryBody = JSON.stringify({ title, character_ids });
      const compatBody = JSON.stringify({ title, character_ids, member_ids: character_ids });
      return requestWithFallback([
        { path: '/api/v1/conversations', method: 'POST', body: primaryBody },
        { path: '/api/conversations/group', method: 'POST', body: compatBody },
        { path: '/api/groups', method: 'POST', body: compatBody },
        {
          path: '/api/conversations',
          method: 'POST',
          body: JSON.stringify({ type: 'group', title, character_ids }),
        },
        {
          path: '/v1/conversations',
          method: 'POST',
          body: primaryBody,
        },
      ]);
    },

    async setSecretary(characterId) {
      const body = JSON.stringify({ character_id: characterId });
      return requestWithFallback([
        { path: '/api/v1/secretary', method: 'PUT', body },
        { path: '/api/secretary', method: 'PUT', body },
        { path: '/api/settings/secretary', method: 'PUT', body },
        { path: '/api/secretary', method: 'POST', body },
      ]);
    },

    async clearConversation(conversationId) {
      const encoded = encodeURIComponent(conversationId);
      return requestWithFallback([
        { path: `/api/v1/conversations/${encoded}/messages`, method: 'DELETE' },
        { path: `/api/conversations/${encoded}/messages`, method: 'DELETE' },
        { path: `/api/conversations/${encoded}/clear`, method: 'POST', body: '{}' },
      ]);
    },

    async markConversationRead(conversationId) {
      const encoded = encodeURIComponent(conversationId);
      return requestWithFallback([
        { path: `/api/v1/conversations/${encoded}/read`, method: 'POST', body: '{}' },
        { path: `/api/conversations/${encoded}/read`, method: 'POST', body: '{}' },
      ]).catch(() => null);
    },

    async updateSettings(patch) {
      const body = JSON.stringify(patch);
      return requestWithFallback([
        { path: '/api/v1/settings', method: 'PATCH', body },
        { path: '/api/settings', method: 'PATCH', body },
        { path: '/api/settings', method: 'PUT', body },
      ]).catch(() => null);
    },

    async fetchApprovals(conversationId = '') {
      const suffix = conversationId
        ? `?conversation_id=${encodeURIComponent(conversationId)}`
        : '';
      const payload = await requestWithFallback([
        `/api/v1/approvals${suffix}`,
        `/api/approvals${suffix}`,
      ]).catch(() => []);
      return Array.isArray(payload) ? payload : payload?.items || [];
    },

    async approveApproval(approvalId, { confirmHighRisk = false, note = '' } = {}) {
      const encoded = encodeURIComponent(approvalId);
      const body = JSON.stringify({
        confirm_high_risk: Boolean(confirmHighRisk),
        note: String(note || ''),
      });
      return requestWithFallback([
        { path: `/api/v1/approvals/${encoded}/approve`, method: 'POST', body },
        { path: `/api/approvals/${encoded}/approve`, method: 'POST', body },
      ]);
    },

    async rejectApproval(approvalId, { note = '' } = {}) {
      const encoded = encodeURIComponent(approvalId);
      const body = JSON.stringify({ note: String(note || '') });
      return requestWithFallback([
        { path: `/api/v1/approvals/${encoded}/reject`, method: 'POST', body },
        { path: `/api/approvals/${encoded}/reject`, method: 'POST', body },
      ]);
    },
  };
}
