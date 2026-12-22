import { DEFAULT_CHARACTERS, normalizeCharacter } from './characters.js';

export const THEME_LIGHT = 'juus-light';
export const THEME_DARK = 'juus-dark';
export const FOLD_DUAL_PANE_MIN_WIDTH = 680;

export function createInitialState() {
  return {
    characters: DEFAULT_CHARACTERS.map(normalizeCharacter),
    conversations: [],
    messagesByConversation: new Map(),
    approvalsByConversation: new Map(),
    secretaryCharacterId: 'belfast',
    activeConversationId: null,
    filterType: 'all',
    conversationQuery: '',
    messageSearchOpen: false,
    messageSearchQuery: '',
    typingByConversation: new Map(),
    replyTarget: null,
    theme: THEME_LIGHT,
    troubleshootingMode: false,
    layoutMode: 'dual',
    mobilePane: 'list',
    sendingByConversation: new Map(),
  };
}

export function normalizeApproval(raw) {
  return {
    id: String(raw?.id || ''),
    request_id: String(raw?.request_id || ''),
    conversation_id: String(raw?.conversation_id || ''),
    character_id: String(raw?.character_id || ''),
    tool_name: String(raw?.tool_name || ''),
    tier: raw?.tier === 'L2' ? 'L2' : 'L1',
    arguments: raw?.arguments && typeof raw.arguments === 'object' ? raw.arguments : {},
    reason: String(raw?.reason || ''),
    diff: Array.isArray(raw?.diff) ? raw.diff : null,
    revision: raw?.revision ? String(raw.revision) : null,
    requires_double_confirm: Boolean(raw?.requires_double_confirm || raw?.tier === 'L2'),
    status: String(raw?.status || 'pending'),
    decision_note: raw?.decision_note ? String(raw.decision_note) : null,
    result: raw?.result || null,
    error: raw?.error ? String(raw.error) : null,
    created_at: raw?.created_at || '',
    decided_at: raw?.decided_at || null,
  };
}

export function upsertApproval(list, incoming) {
  const normalized = normalizeApproval(incoming);
  if (!normalized.id) return list;
  const idx = list.findIndex((item) => item.id === normalized.id);
  if (idx === -1) return [normalized, ...list];
  const next = [...list];
  next[idx] = { ...next[idx], ...normalized };
  return next;
}

export function normalizeMessage(raw, conversationId) {
  const createdAt = raw?.created_at || raw?.at || new Date().toISOString();
  const role =
    raw?.role ||
    (raw?.sender_type === 'user' || raw?.sender_id === 'user' || raw?.sender_id === 'commander'
      ? 'user'
      : 'assistant');
  const senderId = String(raw?.sender_id || raw?.character_id || (role === 'user' ? 'user' : ''));
  return {
    id: String(
      raw?.id || raw?.message_id || `msg-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    ),
    conversation_id: String(raw?.conversation_id || conversationId || ''),
    role,
    sender_id: senderId,
    sender_name: raw?.sender_name || '',
    content: String(raw?.content ?? raw?.text ?? ''),
    type: raw?.type || raw?.kind || 'text',
    turn_id: raw?.turn_id || null,
    bubble_index: typeof raw?.bubble_index === 'number' ? raw.bubble_index : 0,
    created_at: createdAt,
    read_at: raw?.read_at || (raw?.read ? createdAt : null),
    reply_to_id: raw?.reply_to_message_id || raw?.reply_to_id || raw?.reply_to?.id || null,
    reply_to_sender: raw?.reply_to_sender || raw?.reply_to?.sender_name || null,
    reply_to_text: raw?.reply_to_text || raw?.reply_to?.content || raw?.reply_to?.text || null,
    mentions: Array.isArray(raw?.mentions) ? raw.mentions : [],
    client_message_id: raw?.client_message_id || null,
  };
}

export function normalizeConversation(raw, charactersById) {
  const rawKind = raw?.type || raw?.kind;
  const type = rawKind === 'group' ? 'group' : 'direct';
  const rawMembers = Array.isArray(raw?.member_ids)
    ? raw.member_ids
    : Array.isArray(raw?.character_ids)
      ? raw.character_ids
      : Array.isArray(raw?.members)
        ? raw.members
            .filter((member) => typeof member === 'string' || member?.member_type !== 'user')
            .map((member) =>
              typeof member === 'string'
                ? member
                : member.character_id || member.member_id || member.id
            )
            .filter(Boolean)
        : raw?.character_id
          ? [raw.character_id]
          : [];
  const memberIds = Array.from(
    new Set(rawMembers.filter((id) => id && id !== 'user' && id !== 'commander'))
  );
  const primaryChar = memberIds.length === 1 ? charactersById.get(memberIds[0]) : null;
  const title =
    String(raw?.title || '').trim() ||
    (type === 'direct'
      ? primaryChar?.display_name || memberIds[0] || '单聊'
      : memberIds.map((id) => charactersById.get(id)?.display_name || id).join('、') ||
        '港区小群');

  return {
    id: String(
      raw?.id ||
        (type === 'direct' && memberIds[0] ? `dm:${memberIds[0]}` : `group:${Date.now()}`)
    ),
    type,
    title,
    member_ids: memberIds,
    character_id: type === 'direct' ? memberIds[0] || raw?.character_id || null : null,
    unread_count: Number(raw?.unread_count || 0),
    last_message_preview: String(raw?.last_message_preview || raw?.last_message?.content || ''),
    last_message_at:
      raw?.last_message_at || raw?.last_message?.created_at || raw?.updated_at || raw?.created_at || '',
    created_at: raw?.created_at || new Date().toISOString(),
  };
}

export function ensureDirectConversations(conversations, characters) {
  const charMap = new Map(characters.map((character) => [character.id, character]));
  const normalized = conversations.map((conversation) =>
    normalizeConversation(conversation, charMap)
  );
  const hasDirectFor = new Set(
    normalized
      .filter((conversation) => conversation.type === 'direct' && conversation.character_id)
      .map((conversation) => conversation.character_id)
  );

  for (const character of characters) {
    if (!hasDirectFor.has(character.id)) {
      normalized.push(
        normalizeConversation(
          {
            id: `dm:${character.id}`,
            type: 'direct',
            title: character.display_name,
            character_id: character.id,
            member_ids: [character.id],
            unread_count: 0,
            last_message_preview: `${character.faction} · 点击开始单聊`,
            last_message_at: '',
          },
          charMap
        )
      );
    }
  }
  return normalized;
}

export function isSecretaryConversation(conversation, secretaryCharacterId) {
  return Boolean(
    conversation &&
      secretaryCharacterId &&
      conversation.type === 'direct' &&
      conversation.character_id === secretaryCharacterId
  );
}

export function sortConversations(conversations, secretaryCharacterId) {
  return [...conversations].sort((left, right) => {
    const leftPinned = isSecretaryConversation(left, secretaryCharacterId) ? 1 : 0;
    const rightPinned = isSecretaryConversation(right, secretaryCharacterId) ? 1 : 0;
    if (leftPinned !== rightPinned) return rightPinned - leftPinned;

    const leftTime = left.last_message_at ? Date.parse(left.last_message_at) || 0 : 0;
    const rightTime = right.last_message_at ? Date.parse(right.last_message_at) || 0 : 0;
    if (leftTime !== rightTime) return rightTime - leftTime;

    return left.title.localeCompare(right.title, 'zh-CN');
  });
}

export function filterConversations(
  conversations,
  { filterType = 'all', query = '', secretaryCharacterId = null } = {}
) {
  const trimmed = String(query || '').trim().toLowerCase();
  const filtered = conversations.filter((conv) => {
    if (filterType === 'direct' && conv.type !== 'direct') return false;
    if (filterType === 'group' && conv.type !== 'group') return false;
    if (!trimmed) return true;
    return (
      conv.title.toLowerCase().includes(trimmed) ||
      conv.last_message_preview.toLowerCase().includes(trimmed) ||
      conv.member_ids.some((id) => id.toLowerCase().includes(trimmed))
    );
  });
  return sortConversations(filtered, secretaryCharacterId);
}

export function upsertMessage(messages, incoming) {
  const existingIndex = messages.findIndex(
    (item) =>
      item.id === incoming.id ||
      (incoming.client_message_id && item.client_message_id === incoming.client_message_id)
  );
  if (existingIndex === -1) {
    return [...messages, incoming];
  }
  const next = [...messages];
  next[existingIndex] = { ...next[existingIndex], ...incoming };
  return next;
}

export function markUserMessagesRead(
  messages,
  { messageIds = null, readAt = new Date().toISOString() } = {}
) {
  const idSet = Array.isArray(messageIds) && messageIds.length > 0 ? new Set(messageIds) : null;
  return messages.map((msg) => {
    if (msg.role !== 'user') return msg;
    if (idSet && !idSet.has(msg.id) && !idSet.has(msg.client_message_id)) return msg;
    if (msg.read_at) return msg;
    return { ...msg, read_at: readAt };
  });
}

export function filterMessagesByQuery(messages, query) {
  const needle = String(query || '').trim().toLowerCase();
  if (!needle) {
    return { matches: new Set(), count: 0 };
  }
  const matches = new Set();
  for (const msg of messages) {
    if (
      msg.content.toLowerCase().includes(needle) ||
      (msg.sender_name && msg.sender_name.toLowerCase().includes(needle))
    ) {
      matches.add(msg.id);
    }
  }
  return { matches, count: matches.size };
}

export function detectMentionQuery(text, cursorIndex) {
  const safeCursor = typeof cursorIndex === 'number' ? cursorIndex : text.length;
  const before = text.slice(0, safeCursor);
  const match = before.match(/(?:^|\s)@([^\s@]*)$/);
  if (!match) return null;
  return {
    query: match[1],
    startIndex: before.length - match[1].length - 1,
    endIndex: safeCursor,
  };
}

export function insertMentionToken(text, cursorIndex, displayName) {
  const active = detectMentionQuery(text, cursorIndex);
  const token = `@${displayName} `;
  if (!active) {
    const prefix = text && !/\s$/.test(text) ? `${text} ` : text;
    return {
      text: `${prefix}${token}`,
      cursor: prefix.length + token.length,
    };
  }
  const nextText = `${text.slice(0, active.startIndex)}${token}${text.slice(active.endIndex)}`;
  return {
    text: nextText,
    cursor: active.startIndex + token.length,
  };
}

export function extractMentionedCharacterIds(text, members) {
  const ids = [];
  for (const member of members) {
    if (
      text.includes(`@${member.display_name}`) ||
      (member.english_name && text.includes(`@${member.english_name}`))
    ) {
      ids.push(member.id);
    }
  }
  return Array.from(new Set(ids));
}

export function computeLayoutMode(viewportWidth) {
  return Number(viewportWidth) >= FOLD_DUAL_PANE_MIN_WIDTH ? 'dual' : 'single';
}

export function buildConversationExportPayload(conversation, messages, charactersById) {
  const exportedAt = new Date().toISOString();
  const formattedMessages = messages.map((msg) => {
    const sender =
      msg.role === 'user'
        ? '指挥官'
        : msg.sender_name ||
          charactersById.get(msg.sender_id)?.display_name ||
          msg.sender_id ||
          '舰娘';
    return {
      id: msg.id,
      role: msg.role,
      sender_id: msg.sender_id,
      sender_name: sender,
      content: msg.content,
      created_at: msg.created_at,
      read_at: msg.read_at,
      reply_to_id: msg.reply_to_id,
    };
  });

  const markdownLines = [
    `# 啾信聊天记录：${conversation.title}`,
    `- 会话类型：${conversation.type === 'group' ? '小群' : '单聊'}`,
    `- 导出时间：${exportedAt}`,
    `- 消息数：${formattedMessages.length}`,
    '',
  ];
  for (const item of formattedMessages) {
    markdownLines.push(`**[${item.created_at}] ${item.sender_name}**：${item.content}`);
  }

  return {
    filename: `juus-${conversation.id.replace(/[^a-zA-Z0-9_-]/g, '_')}.json`,
    json: JSON.stringify(
      {
        exported_at: exportedAt,
        conversation: {
          id: conversation.id,
          type: conversation.type,
          title: conversation.title,
          member_ids: conversation.member_ids,
        },
        messages: formattedMessages,
      },
      null,
      2
    ),
    markdown: markdownLines.join('\n'),
  };
}

export function formatShortTime(isoString) {
  if (!isoString) return '';
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return '';
  const hours = String(date.getHours()).padStart(2, '0');
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${hours}:${minutes}`;
}
