import { createJuusApiClient } from './api.js';
import { DEFAULT_CHARACTERS, normalizeCharacter } from './characters.js';
import {
  THEME_DARK,
  THEME_LIGHT,
  buildConversationExportPayload,
  computeLayoutMode,
  createInitialState,
  detectMentionQuery,
  ensureDirectConversations,
  extractMentionedCharacterIds,
  insertMentionToken,
  isSecretaryConversation,
  markUserMessagesRead,
  normalizeApproval,
  normalizeConversation,
  normalizeMessage,
  sortConversations,
  upsertApproval,
  upsertMessage,
} from './state.js';
import {
  createAvatarElement,
  createGroupAvatarElement,
  renderApprovalCards,
  renderConversationList,
  renderSecretaryBanner,
  renderTimeline,
  resetFailedAvatars,
} from './ui.js';

const STORAGE_KEYS = {
  theme: 'juus_pwa_theme_v1',
  apiBase: 'juus_pwa_api_base_v1',
  activeConv: 'juus_pwa_active_conv_v1',
};

function safeStorageGet(storage, key, fallback = '') {
  try {
    return storage?.getItem?.(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function safeStorageSet(storage, key, value) {
  try {
    storage?.setItem?.(key, value);
  } catch {
    // Ignore private-mode storage restrictions.
  }
}

export function createJuusPwaApp({
  rootDocument = globalThis.document,
  rootWindow = globalThis.window,
  fetchImpl = globalThis.fetch,
  storage = globalThis.localStorage,
  sleepImpl = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
} = {}) {
  const state = createInitialState();
  const savedTheme = safeStorageGet(storage, STORAGE_KEYS.theme, THEME_LIGHT);
  state.theme = savedTheme === THEME_DARK ? THEME_DARK : THEME_LIGHT;

  const savedApiBase = safeStorageGet(storage, STORAGE_KEYS.apiBase, '');
  const api = createJuusApiClient({ baseUrl: savedApiBase, fetchImpl });

  const el = (selector) => rootDocument.querySelector(selector);
  const dom = {
    app: el('#app'),
    connectionStatus: el('#connection-status'),
    conversationFilter: el('#conversation-filter'),
    filterTabs: Array.from(rootDocument.querySelectorAll('.filter-tab')),
    secretaryBanner: el('#secretary-banner'),
    conversationList: el('#conversation-list'),
    btnNewGroup: el('#btn-new-group'),
    btnOpenSettings: el('#btn-open-settings'),
    btnQuickTheme: el('#btn-quick-theme'),
    btnBackList: el('#btn-back-list'),
    chatHeaderAvatar: el('#chat-header-avatar'),
    chatTitle: el('#chat-title'),
    chatBadge: el('#chat-badge'),
    chatStatus: el('#chat-status'),
    btnToggleSearch: el('#btn-toggle-search'),
    btnExportChat: el('#btn-export-chat'),
    btnClearChat: el('#btn-clear-chat'),
    messageSearchBar: el('#message-search-bar'),
    messageSearchInput: el('#message-search-input'),
    messageSearchCount: el('#message-search-count'),
    btnCloseSearch: el('#btn-close-search'),
    groupMembersBar: el('#group-members-bar'),
    timeline: el('#timeline'),
    approvalCards: el('#approval-cards'),
    typingIndicator: el('#typing-indicator'),
    replyPreview: el('#reply-preview'),
    replyPreviewSender: el('#reply-preview-sender'),
    replyPreviewText: el('#reply-preview-text'),
    btnCancelReply: el('#btn-cancel-reply'),
    mentionPicker: el('#mention-picker'),
    btnMentionTrigger: el('#btn-mention-trigger'),
    composerForm: el('#composer-form'),
    messageInput: el('#message-input'),
    btnSend: el('#btn-send'),
    groupModal: el('#group-modal'),
    groupForm: el('#group-form'),
    groupTitleInput: el('#group-title-input'),
    groupMemberOptions: el('#group-member-options'),
    groupFormError: el('#group-form-error'),
    settingsModal: el('#settings-modal'),
    secretarySelector: el('#secretary-selector'),
    troubleshootingToggle: el('#troubleshooting-toggle'),
    troubleshootingStatus: el('#troubleshooting-status'),
    themeOptions: Array.from(rootDocument.querySelectorAll('.theme-option')),
    apiBaseInput: el('#api-base-input'),
    btnSaveApiBase: el('#btn-save-api-base'),
    settingsSyncNote: el('#settings-sync-note'),
    toast: el('#toast'),
    metaThemeColor: el('#meta-theme-color'),
  };

  let toastTimer = null;

  function showToast(message) {
    if (!dom.toast) return;
    dom.toast.textContent = message;
    dom.toast.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      dom.toast.classList.add('hidden');
    }, 2400);
  }

  function getCharactersById() {
    return new Map(state.characters.map((c) => [c.id, c]));
  }

  function getActiveConversation() {
    return state.conversations.find((c) => c.id === state.activeConversationId) || null;
  }

  function applyTheme(theme) {
    const normalized = theme === THEME_DARK ? THEME_DARK : THEME_LIGHT;
    state.theme = normalized;
    rootDocument.documentElement?.setAttribute('data-theme', normalized);
    if (dom.metaThemeColor) {
      dom.metaThemeColor.setAttribute(
        'content',
        normalized === THEME_DARK ? '#111a2c' : '#142646'
      );
    }
    if (dom.btnQuickTheme) {
      dom.btnQuickTheme.textContent = normalized === THEME_DARK ? '切换浅色' : '切换深色';
    }
    for (const option of dom.themeOptions) {
      option.classList.toggle('active', option.dataset.themeChoice === normalized);
    }
    safeStorageSet(storage, STORAGE_KEYS.theme, normalized);
  }

  function syncLayoutFromViewport() {
    const width = rootWindow?.innerWidth || 1024;
    const nextMode = computeLayoutMode(width);
    state.layoutMode = nextMode;
    dom.app?.setAttribute('data-layout', nextMode);
    if (nextMode === 'dual') {
      dom.app?.setAttribute('data-mobile-pane', 'dual');
    } else {
      dom.app?.setAttribute('data-mobile-pane', state.mobilePane);
    }
  }

  function setMobilePane(pane) {
    state.mobilePane = pane === 'chat' ? 'chat' : 'list';
    if (state.layoutMode === 'single') {
      dom.app?.setAttribute('data-mobile-pane', state.mobilePane);
    }
  }

  function renderHeaderAndGroups() {
    const conv = getActiveConversation();
    const charMap = getCharactersById();

    if (!conv) {
      if (dom.chatHeaderAvatar) dom.chatHeaderAvatar.innerHTML = '';
      if (dom.chatTitle) dom.chatTitle.textContent = '选择一位舰娘';
      if (dom.chatBadge) dom.chatBadge.classList.add('hidden');
      if (dom.chatStatus) {
        dom.chatStatus.textContent = '点击左侧会话开始聊天';
        dom.chatStatus.classList.remove('typing-active');
      }
      dom.groupMembersBar?.classList.add('hidden');
      dom.btnMentionTrigger?.classList.add('hidden');
      return;
    }

    if (dom.chatHeaderAvatar) {
      dom.chatHeaderAvatar.innerHTML = '';
      if (conv.type === 'group') {
        const members = conv.member_ids.map((id) => charMap.get(id)).filter(Boolean);
        dom.chatHeaderAvatar.appendChild(
          createGroupAvatarElement(members, {
            size: 'sm',
            apiBaseUrl: api.getBaseUrl(),
            doc: rootDocument,
          })
        );
      } else {
        const character = charMap.get(conv.character_id) || charMap.get(conv.member_ids[0]);
        dom.chatHeaderAvatar.appendChild(
          createAvatarElement(character, {
            size: 'sm',
            apiBaseUrl: api.getBaseUrl(),
            doc: rootDocument,
          })
        );
      }
    }

    if (dom.chatTitle) dom.chatTitle.textContent = conv.title;
    const isSecretary = isSecretaryConversation(conv, state.secretaryCharacterId);
    if (dom.chatBadge) {
      if (isSecretary) {
        dom.chatBadge.textContent = '当班秘书舰';
        dom.chatBadge.className = 'badge';
      } else if (conv.type === 'group') {
        dom.chatBadge.textContent = `小群 · ${conv.member_ids.length}位舰娘`;
        dom.chatBadge.className = 'badge group-badge';
      } else {
        dom.chatBadge.className = 'badge hidden';
      }
    }

    const typingLabel = state.typingByConversation.get(conv.id);
    if (dom.chatStatus) {
      if (typingLabel) {
        dom.chatStatus.textContent = typingLabel;
        dom.chatStatus.classList.add('typing-active');
      } else if (conv.type === 'group') {
        const names = conv.member_ids
          .map((id) => charMap.get(id)?.display_name || id)
          .join(' / ');
        dom.chatStatus.textContent = names || '港区小群';
        dom.chatStatus.classList.remove('typing-active');
      } else {
        const character = charMap.get(conv.character_id);
        dom.chatStatus.textContent = character ? `${character.faction} · 在线` : '在线';
        dom.chatStatus.classList.remove('typing-active');
      }
    }

    if (dom.typingIndicator) {
      if (typingLabel) {
        dom.typingIndicator.innerHTML = `<span class="typing-dots"><span></span><span></span><span></span></span><span>${typingLabel}</span>`;
        dom.typingIndicator.classList.remove('hidden');
      } else {
        dom.typingIndicator.classList.add('hidden');
        dom.typingIndicator.innerHTML = '';
      }
    }

    if (conv.type === 'group') {
      dom.btnMentionTrigger?.classList.remove('hidden');
      if (dom.groupMembersBar) {
        dom.groupMembersBar.innerHTML = '';
        for (const memberId of conv.member_ids) {
          const character = charMap.get(memberId);
          if (!character) continue;
          const chip = rootDocument.createElement('button');
          chip.type = 'button';
          chip.className = 'member-chip';
          chip.appendChild(
            createAvatarElement(character, {
              size: 'xs',
              apiBaseUrl: api.getBaseUrl(),
              doc: rootDocument,
            })
          );
          const span = rootDocument.createElement('span');
          span.textContent = `@${character.display_name}`;
          chip.appendChild(span);
          chip.addEventListener('click', () => insertMentionIntoComposer(character.display_name));
          dom.groupMembersBar.appendChild(chip);
        }
        dom.groupMembersBar.classList.remove('hidden');
      }
    } else {
      dom.btnMentionTrigger?.classList.add('hidden');
      dom.groupMembersBar?.classList.add('hidden');
      hideMentionPicker();
    }
  }

  function renderReplyPreview() {
    if (!dom.replyPreview) return;
    if (!state.replyTarget) {
      dom.replyPreview.classList.add('hidden');
      return;
    }
    dom.replyPreviewSender.textContent = `回复 ${state.replyTarget.sender_name}`;
    dom.replyPreviewText.textContent = state.replyTarget.content;
    dom.replyPreview.classList.remove('hidden');
  }

  function renderAll() {
    const charMap = getCharactersById();
    const secretary = charMap.get(state.secretaryCharacterId) || state.characters[0] || null;
    if (dom.secretaryBanner) {
      renderSecretaryBanner(dom.secretaryBanner, secretary, {
        apiBaseUrl: api.getBaseUrl(),
        onSwitch: () => openSettingsModal(),
        doc: rootDocument,
      });
    }
    if (dom.conversationList) {
      renderConversationList(dom.conversationList, state, {
        apiBaseUrl: api.getBaseUrl(),
        onSelect: (convId) => selectConversation(convId),
        doc: rootDocument,
      });
    }
    renderHeaderAndGroups();
    renderReplyPreview();
    if (dom.timeline) {
      const { matchCount } = renderTimeline(dom.timeline, state, {
        apiBaseUrl: api.getBaseUrl(),
        doc: rootDocument,
        onReply: (target) => {
          state.replyTarget = target;
          renderReplyPreview();
          dom.messageInput?.focus?.();
        },
      });
      if (dom.messageSearchCount) {
        dom.messageSearchCount.textContent = state.messageSearchQuery.trim()
          ? `命中 ${matchCount} 条`
          : '';
      }
    }
    if (dom.approvalCards) {
      renderApprovalCards(dom.approvalCards, state, {
        doc: rootDocument,
        onApprove: (card, opts) => handleApproveCard(card, opts),
        onReject: (card) => handleRejectCard(card),
      });
    }
  }

  function recordApproval(rawApproval) {
    const card = normalizeApproval(rawApproval);
    if (!card.id || !card.conversation_id) return;
    const current = state.approvalsByConversation.get(card.conversation_id) || [];
    state.approvalsByConversation.set(card.conversation_id, upsertApproval(current, card));
  }

  async function loadApprovals(conversationId) {
    if (!conversationId || typeof api.fetchApprovals !== 'function') return;
    const items = await api.fetchApprovals(conversationId);
    if (Array.isArray(items) && items.length > 0) {
      for (const item of items) {
        recordApproval(item);
      }
      renderAll();
    }
  }

  async function handleApproveCard(card, { confirmHighRisk = false } = {}) {
    try {
      const updated = await api.approveApproval(card.id, { confirmHighRisk });
      recordApproval(updated || { ...card, status: 'executed' });
      renderAll();
      showToast(`已同意执行：${card.tool_name}`);
    } catch (error) {
      showToast(`执行失败：${error.message}`);
    }
  }

  async function handleRejectCard(card) {
    try {
      const updated = await api.rejectApproval(card.id, { note: '指挥官已拒绝' });
      recordApproval(updated || { ...card, status: 'rejected' });
      renderAll();
      showToast(`已拒绝：${card.tool_name}`);
    } catch (error) {
      showToast(`拒绝失败：${error.message}`);
    }
  }

  function syncTroubleshootingUi() {
    if (dom.troubleshootingToggle) {
      dom.troubleshootingToggle.checked = Boolean(state.troubleshootingMode);
    }
    if (dom.troubleshootingStatus) {
      dom.troubleshootingStatus.textContent = state.troubleshootingMode
        ? '已解锁排障模式（L2 仍需单次二次确认）'
        : '已锁定（默认安全状态）';
    }
  }

  function hideMentionPicker() {
    dom.mentionPicker?.classList.add('hidden');
    if (dom.mentionPicker) dom.mentionPicker.innerHTML = '';
  }

  function insertMentionIntoComposer(displayName) {
    if (!dom.messageInput) return;
    const cursor = dom.messageInput.selectionStart ?? dom.messageInput.value.length;
    const result = insertMentionToken(dom.messageInput.value, cursor, displayName);
    dom.messageInput.value = result.text;
    if (typeof dom.messageInput.setSelectionRange === 'function') {
      dom.messageInput.setSelectionRange(result.cursor, result.cursor);
    }
    dom.messageInput.focus?.();
    hideMentionPicker();
  }

  function updateMentionPicker({ forceShow = false } = {}) {
    const conv = getActiveConversation();
    if (!conv || conv.type !== 'group' || !dom.mentionPicker || !dom.messageInput) {
      hideMentionPicker();
      return;
    }
    const cursor = dom.messageInput.selectionStart ?? dom.messageInput.value.length;
    const detected = detectMentionQuery(dom.messageInput.value, cursor);
    if (!detected && !forceShow) {
      hideMentionPicker();
      return;
    }

    const query = (detected?.query || '').toLowerCase();
    const charMap = getCharactersById();
    const candidates = conv.member_ids
      .map((id) => charMap.get(id))
      .filter(
        (character) =>
          character &&
          (!query ||
            character.display_name.toLowerCase().includes(query) ||
            character.english_name.toLowerCase().includes(query) ||
            character.id.toLowerCase().includes(query))
      );

    if (candidates.length === 0) {
      hideMentionPicker();
      return;
    }

    dom.mentionPicker.innerHTML = '';
    for (const character of candidates) {
      const option = rootDocument.createElement('button');
      option.type = 'button';
      option.className = 'mention-option';
      option.setAttribute('role', 'option');
      option.appendChild(
        createAvatarElement(character, {
          size: 'xs',
          apiBaseUrl: api.getBaseUrl(),
          doc: rootDocument,
        })
      );
      const label = rootDocument.createElement('span');
      label.textContent = character.display_name;
      option.appendChild(label);
      option.addEventListener('click', () => insertMentionIntoComposer(character.display_name));
      dom.mentionPicker.appendChild(option);
    }
    dom.mentionPicker.classList.remove('hidden');
  }

  function updateConversationMeta(conversationId, message) {
    state.conversations = state.conversations.map((conv) => {
      if (conv.id !== conversationId) return conv;
      const isViewing = state.activeConversationId === conversationId;
      return {
        ...conv,
        last_message_preview: message.content || conv.last_message_preview,
        last_message_at: message.created_at || new Date().toISOString(),
        unread_count:
          !isViewing && message.role === 'assistant'
            ? (conv.unread_count || 0) + 1
            : conv.unread_count,
      };
    });
    state.conversations = sortConversations(state.conversations, state.secretaryCharacterId);
  }

  async function loadMessages(conversationId) {
    try {
      const rawMessages = await api.fetchMessages(conversationId);
      const normalized = rawMessages.map((item) => normalizeMessage(item, conversationId));
      state.messagesByConversation.set(conversationId, normalized);
      if (normalized.length > 0) {
        const last = normalized[normalized.length - 1];
        state.conversations = state.conversations.map((conv) =>
          conv.id === conversationId
            ? {
                ...conv,
                last_message_preview: last.content,
                last_message_at: last.created_at,
              }
            : conv
        );
      }
    } catch {
      if (!state.messagesByConversation.has(conversationId)) {
        state.messagesByConversation.set(conversationId, []);
      }
    }
    renderAll();
  }

  async function selectConversation(conversationId, { openPane = true } = {}) {
    state.activeConversationId = conversationId;
    state.replyTarget = null;
    state.messageSearchQuery = '';
    if (dom.messageSearchInput) dom.messageSearchInput.value = '';
    state.conversations = state.conversations.map((conv) =>
      conv.id === conversationId ? { ...conv, unread_count: 0 } : conv
    );
    safeStorageSet(storage, STORAGE_KEYS.activeConv, conversationId);
    if (openPane) setMobilePane('chat');
    renderAll();
    api.markConversationRead(conversationId);
    await loadMessages(conversationId);
    await loadApprovals(conversationId);
  }

  async function bootstrap() {
    applyTheme(state.theme);
    syncLayoutFromViewport();
    if (dom.apiBaseInput) dom.apiBaseInput.value = api.getBaseUrl();

    let connected = false;
    try {
      const data = await api.fetchBootstrap();
      const incomingChars =
        Array.isArray(data.characters) && data.characters.length > 0
          ? data.characters.map(normalizeCharacter)
          : DEFAULT_CHARACTERS.map(normalizeCharacter);
      state.characters = incomingChars;
      if (data.secretary_character_id) {
        state.secretaryCharacterId = data.secretary_character_id;
      } else if (state.characters[0]) {
        state.secretaryCharacterId = state.characters[0].id;
      }
      if (data.settings?.theme) {
        applyTheme(data.settings.theme);
      }
      state.troubleshootingMode = Boolean(data.settings?.troubleshooting_mode);
      syncTroubleshootingUi();
      if (Array.isArray(data.pending_approvals)) {
        for (const item of data.pending_approvals) {
          recordApproval(item);
        }
      }
      const combined = ensureDirectConversations(data.conversations || [], state.characters);
      state.conversations = sortConversations(combined, state.secretaryCharacterId);
      if (dom.connectionStatus) dom.connectionStatus.textContent = '港区通讯已连接';
      connected = true;
    } catch {
      state.characters = DEFAULT_CHARACTERS.map(normalizeCharacter);
      state.conversations = sortConversations(
        ensureDirectConversations([], state.characters),
        state.secretaryCharacterId
      );
      if (dom.connectionStatus) dom.connectionStatus.textContent = '离线预览（等待服务端）';
    }

    const savedActive = safeStorageGet(storage, STORAGE_KEYS.activeConv, '');
    const initialConv =
      state.conversations.find((c) => c.id === savedActive) || state.conversations[0] || null;

    renderAll();
    if (initialConv) {
      await selectConversation(initialConv.id, { openPane: state.layoutMode === 'dual' });
    }
    return connected;
  }

  async function sendCurrentMessage(overrideText = null) {
    const conv = getActiveConversation();
    if (!conv) return;
    const text = String(
      overrideText !== null ? overrideText : dom.messageInput?.value || ''
    ).trim();
    if (!text) return;

    const charMap = getCharactersById();
    const members = conv.member_ids.map((id) => charMap.get(id)).filter(Boolean);
    const mentions = conv.type === 'group' ? extractMentionedCharacterIds(text, members) : [];
    const clientMessageId = `cli-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const replyTarget = state.replyTarget;

    const optimisticUser = normalizeMessage(
      {
        id: clientMessageId,
        client_message_id: clientMessageId,
        conversation_id: conv.id,
        role: 'user',
        sender_id: 'user',
        content: text,
        created_at: new Date().toISOString(),
        reply_to_id: replyTarget?.id || null,
        reply_to_sender: replyTarget?.sender_name || null,
        reply_to_text: replyTarget?.content || null,
        mentions,
      },
      conv.id
    );

    const currentList = state.messagesByConversation.get(conv.id) || [];
    state.messagesByConversation.set(conv.id, upsertMessage(currentList, optimisticUser));
    updateConversationMeta(conv.id, optimisticUser);

    if (overrideText === null && dom.messageInput) {
      dom.messageInput.value = '';
      dom.messageInput.style.height = 'auto';
    }
    state.replyTarget = null;
    hideMentionPicker();
    renderAll();

    const payload = {
      content: text,
      client_message_id: clientMessageId,
      character_id: conv.character_id || undefined,
      reply_to_id: replyTarget?.id || undefined,
      reply_to_message_id: replyTarget?.id || undefined,
      mentions: mentions.length > 0 ? mentions : undefined,
    };

    const targetConversationId = conv.id;
    let receivedStreamBubble = false;
    state.sendingByConversation.set(targetConversationId, true);

    try {
      await api.sendMessageStream(conv, payload, {
        onEvent: async (evt) => {
          const eventName = evt.event;
          const data = evt.data || {};

          if (eventName === 'user_message' && data.message) {
            const persistedUser = normalizeMessage(
              {
                ...data.message,
                client_message_id: clientMessageId,
                reply_to_sender: replyTarget?.sender_name || null,
                reply_to_text: replyTarget?.content || null,
              },
              targetConversationId
            );
            const list = state.messagesByConversation.get(targetConversationId) || [];
            state.messagesByConversation.set(
              targetConversationId,
              upsertMessage(list, persistedUser)
            );
            renderAll();
            return;
          }

          if (eventName === 'read') {
            const list = state.messagesByConversation.get(targetConversationId) || [];
            state.messagesByConversation.set(
              targetConversationId,
              markUserMessagesRead(list, {
                messageIds: data.message_ids || (data.message_id ? [data.message_id] : null),
                readAt: data.read_at || new Date().toISOString(),
              })
            );
            renderAll();
            return;
          }

          if (eventName === 'typing') {
            const isActive =
              data.is_typing !== undefined
                ? Boolean(data.is_typing)
                : data.active !== false && data.status !== 'stop';
            if (isActive) {
              const speaker =
                data.display_name ||
                data.sender_name ||
                charMap.get(data.character_id || data.sender_id)?.display_name ||
                '对方';
              state.typingByConversation.set(targetConversationId, `${speaker}正在输入…`);
            } else {
              state.typingByConversation.delete(targetConversationId);
            }
            renderAll();
            return;
          }

          if (eventName === 'bubble' || eventName === 'message') {
            receivedStreamBubble = true;
            const delayMs = Number(data.delay_ms || data.typing_delay_ms || 0);
            if (delayMs > 0) {
              const speaker =
                data.sender_name ||
                charMap.get(data.sender_id || data.character_id)?.display_name ||
                '对方';
              state.typingByConversation.set(targetConversationId, `${speaker}正在输入…`);
              renderAll();
              await sleepImpl(Math.min(delayMs, 3500));
            }
            const msg = normalizeMessage(
              data.message ? data.message : data,
              targetConversationId
            );
            const list = state.messagesByConversation.get(targetConversationId) || [];
            const withRead = markUserMessagesRead(list, { readAt: msg.created_at });
            state.messagesByConversation.set(targetConversationId, upsertMessage(withRead, msg));
            updateConversationMeta(targetConversationId, msg);
            renderAll();
            return;
          }

          if (eventName === 'error') {
            state.typingByConversation.delete(targetConversationId);
            const errText = data.message || data.error || '发送失败，请稍后重试';
            const sysMsg = normalizeMessage(
              { role: 'system', content: `通讯中断：${errText}` },
              targetConversationId
            );
            const list = state.messagesByConversation.get(targetConversationId) || [];
            state.messagesByConversation.set(targetConversationId, upsertMessage(list, sysMsg));
            renderAll();
            return;
          }

          if (eventName === 'turn_cancelled') {
            state.typingByConversation.delete(targetConversationId);
            renderAll();
            return;
          }

          if (eventName === 'approval_requested' || eventName === 'approval_updated') {
            const approval = data.approval || data;
            recordApproval(approval);
            renderAll();
            return;
          }

          if (eventName === 'done' || eventName === 'turn_done') {
            state.typingByConversation.delete(targetConversationId);
            const batch = Array.isArray(data.messages)
              ? data.messages
              : Array.isArray(data.reply?.bubbles)
                ? data.reply.bubbles.map((bubble, idx) => ({
                    id: `bubble-${Date.now()}-${idx}`,
                    role: 'assistant',
                    sender_id: conv.character_id || conv.member_ids[0],
                    content: bubble.text || bubble.content || '',
                    bubble_index: idx,
                    delay_ms: bubble.delay_ms || 180,
                  }))
                : [];
            let list = markUserMessagesRead(
              state.messagesByConversation.get(targetConversationId) || []
            );
            if (!receivedStreamBubble && batch.length > 0) {
              for (const rawItem of batch) {
                const delayMs = Number(rawItem.delay_ms || rawItem.typing_delay_ms || 0);
                if (delayMs > 0 && rawItem.role !== 'user') {
                  await sleepImpl(Math.min(delayMs, 2500));
                }
                const msg = normalizeMessage(rawItem, targetConversationId);
                list = upsertMessage(list, msg);
                state.messagesByConversation.set(targetConversationId, list);
                updateConversationMeta(targetConversationId, msg);
                renderAll();
              }
            } else if (batch.length > 0) {
              for (const rawItem of batch) {
                const msg = normalizeMessage(rawItem, targetConversationId);
                list = upsertMessage(list, msg);
              }
              state.messagesByConversation.set(targetConversationId, list);
              renderAll();
            } else {
              state.messagesByConversation.set(targetConversationId, list);
              renderAll();
            }
          }
        },
      });
    } catch (error) {
      state.typingByConversation.delete(targetConversationId);
      const sysMsg = normalizeMessage(
        { role: 'system', content: `发送失败：${error.message || '网络不可用'}` },
        targetConversationId
      );
      const list = state.messagesByConversation.get(targetConversationId) || [];
      state.messagesByConversation.set(targetConversationId, upsertMessage(list, sysMsg));
      renderAll();
    } finally {
      state.typingByConversation.delete(targetConversationId);
      state.sendingByConversation.delete(targetConversationId);
      renderAll();
    }
  }

  function openGroupModal() {
    if (!dom.groupModal || !dom.groupMemberOptions) return;
    dom.groupFormError?.classList.add('hidden');
    if (dom.groupTitleInput) dom.groupTitleInput.value = '';
    dom.groupMemberOptions.innerHTML = '';

    for (const character of state.characters) {
      const label = rootDocument.createElement('label');
      label.className = 'member-check-card';
      const checkbox = rootDocument.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.name = 'group-members';
      checkbox.value = character.id;
      const avatar = createAvatarElement(character, {
        size: 'sm',
        apiBaseUrl: api.getBaseUrl(),
        doc: rootDocument,
      });
      const meta = rootDocument.createElement('div');
      meta.className = 'member-check-meta';
      const strong = rootDocument.createElement('strong');
      strong.textContent = character.display_name;
      const span = rootDocument.createElement('span');
      span.textContent = character.faction;
      meta.append(strong, span);
      label.append(checkbox, avatar, meta);
      dom.groupMemberOptions.appendChild(label);
    }
    dom.groupModal.classList.remove('hidden');
  }

  async function handleCreateGroupSubmit(event) {
    event?.preventDefault?.();
    const checked = Array.from(
      dom.groupMemberOptions?.querySelectorAll('input[type="checkbox"]:checked') || []
    ).map((input) => input.value);

    if (checked.length < 2 || checked.length > 5) {
      if (dom.groupFormError) {
        dom.groupFormError.textContent = '请勾选 2 到 5 位舰娘组成小群。';
        dom.groupFormError.classList.remove('hidden');
      }
      return;
    }

    const charMap = getCharactersById();
    const rawTitle = String(dom.groupTitleInput?.value || '').trim();
    const title =
      rawTitle ||
      checked
        .slice(0, 3)
        .map((id) => charMap.get(id)?.display_name || id)
        .join('、') + (checked.length > 3 ? ` 等${checked.length}人` : '');

    try {
      const created = await api.createGroup({ title, character_ids: checked });
      const normalized = normalizeConversation(
        created?.conversation || created || { type: 'group', title, member_ids: checked },
        charMap
      );
      state.conversations = sortConversations(
        [normalized, ...state.conversations.filter((c) => c.id !== normalized.id)],
        state.secretaryCharacterId
      );
      dom.groupModal?.classList.add('hidden');
      showToast(`已创建小群「${normalized.title}」`);
      await selectConversation(normalized.id);
    } catch (error) {
      if (dom.groupFormError) {
        dom.groupFormError.textContent = `创建失败：${error.message}`;
        dom.groupFormError.classList.remove('hidden');
      }
    }
  }

  function openSettingsModal() {
    if (!dom.settingsModal || !dom.secretarySelector) return;
    syncTroubleshootingUi();
    dom.secretarySelector.innerHTML = '';
    for (const character of state.characters) {
      const btn = rootDocument.createElement('button');
      btn.type = 'button';
      btn.className =
        character.id === state.secretaryCharacterId ? 'secretary-card active' : 'secretary-card';
      btn.appendChild(
        createAvatarElement(character, {
          size: 'sm',
          apiBaseUrl: api.getBaseUrl(),
          doc: rootDocument,
        })
      );
      const meta = rootDocument.createElement('div');
      meta.className = 'member-check-meta';
      const strong = rootDocument.createElement('strong');
      strong.textContent = character.display_name;
      const span = rootDocument.createElement('span');
      span.textContent =
        character.id === state.secretaryCharacterId ? '当前当班' : character.faction;
      meta.append(strong, span);
      btn.appendChild(meta);
      btn.addEventListener('click', () => handleSelectSecretary(character.id));
      dom.secretarySelector.appendChild(btn);
    }
    if (dom.apiBaseInput) dom.apiBaseInput.value = api.getBaseUrl();
    if (dom.settingsSyncNote) dom.settingsSyncNote.textContent = '';
    dom.settingsModal.classList.remove('hidden');
  }

  async function handleSelectSecretary(characterId) {
    const previous = state.secretaryCharacterId;
    state.secretaryCharacterId = characterId;
    state.conversations = sortConversations(state.conversations, characterId);
    renderAll();
    openSettingsModal();
    try {
      await api.setSecretary(characterId);
      const charName = getCharactersById().get(characterId)?.display_name || characterId;
      showToast(`已切换当班秘书舰：${charName}`);
    } catch (error) {
      state.secretaryCharacterId = previous;
      state.conversations = sortConversations(state.conversations, previous);
      renderAll();
      showToast(`切换失败：${error.message}`);
    }
  }

  async function handleClearActiveConversation() {
    const conv = getActiveConversation();
    if (!conv) return;
    const confirmFn = rootWindow?.confirm;
    if (
      typeof confirmFn === 'function' &&
      !confirmFn(`确定清空「${conv.title}」的聊天记录吗？`)
    ) {
      return;
    }
    try {
      await api.clearConversation(conv.id);
      state.messagesByConversation.set(conv.id, []);
      state.conversations = state.conversations.map((item) =>
        item.id === conv.id
          ? { ...item, last_message_preview: '记录已清空', last_message_at: '' }
          : item
      );
      renderAll();
      showToast('已清空当前会话记录');
    } catch (error) {
      showToast(`清空失败：${error.message}`);
    }
  }

  function handleExportActiveConversation() {
    const conv = getActiveConversation();
    if (!conv) return null;
    const messages = state.messagesByConversation.get(conv.id) || [];
    const payload = buildConversationExportPayload(conv, messages, getCharactersById());

    if (
      typeof Blob === 'function' &&
      typeof rootWindow?.URL?.createObjectURL === 'function'
    ) {
      const blob = new Blob([payload.json], { type: 'application/json;charset=utf-8' });
      const url = rootWindow.URL.createObjectURL(blob);
      const anchor = rootDocument.createElement('a');
      anchor.href = url;
      anchor.download = payload.filename;
      rootDocument.body?.appendChild?.(anchor);
      anchor.click?.();
      anchor.remove?.();
      rootWindow.URL.revokeObjectURL?.(url);
    }
    showToast(`已导出 ${messages.length} 条记录`);
    return payload;
  }

  function bindEvents() {
    dom.conversationFilter?.addEventListener('input', (event) => {
      state.conversationQuery = event.target.value;
      renderAll();
    });

    for (const tab of dom.filterTabs) {
      tab.addEventListener('click', () => {
        state.filterType = tab.dataset.filter || 'all';
        for (const item of dom.filterTabs) {
          const active = item === tab;
          item.classList.toggle('active', active);
          item.setAttribute('aria-selected', String(active));
        }
        renderAll();
      });
    }

    dom.btnNewGroup?.addEventListener('click', openGroupModal);
    dom.groupForm?.addEventListener('submit', handleCreateGroupSubmit);
    dom.btnOpenSettings?.addEventListener('click', openSettingsModal);

    dom.btnQuickTheme?.addEventListener('click', () => {
      const next = state.theme === THEME_DARK ? THEME_LIGHT : THEME_DARK;
      applyTheme(next);
      api.updateSettings({ theme: next });
    });

    for (const option of dom.themeOptions) {
      option.addEventListener('click', () => {
        const choice = option.dataset.themeChoice;
        applyTheme(choice);
        api.updateSettings({ theme: choice });
      });
    }

    dom.troubleshootingToggle?.addEventListener('change', async () => {
      const enabled = Boolean(dom.troubleshootingToggle.checked);
      state.troubleshootingMode = enabled;
      syncTroubleshootingUi();
      const updated = await api.updateSettings({ troubleshooting_mode: enabled });
      if (updated && typeof updated.troubleshooting_mode === 'boolean') {
        state.troubleshootingMode = updated.troubleshooting_mode;
        syncTroubleshootingUi();
      }
      showToast(enabled ? '已开启排障模式（L2 操作仍需二次确认）' : '已关闭并锁定 L2 设备接管');
    });

    dom.btnSaveApiBase?.addEventListener('click', async () => {
      const nextUrl = String(dom.apiBaseInput?.value || '').trim();
      api.setBaseUrl(nextUrl);
      safeStorageSet(storage, STORAGE_KEYS.apiBase, nextUrl);
      resetFailedAvatars();
      if (dom.settingsSyncNote) dom.settingsSyncNote.textContent = '正在重新同步…';
      const connected = await bootstrap();
      if (dom.settingsSyncNote) {
        dom.settingsSyncNote.textContent = connected ? '已同步' : '连接失败（当前为离线预览）';
      }
    });

    dom.btnBackList?.addEventListener('click', () => setMobilePane('list'));

    dom.btnToggleSearch?.addEventListener('click', () => {
      state.messageSearchOpen = !state.messageSearchOpen;
      dom.messageSearchBar?.classList.toggle('hidden', !state.messageSearchOpen);
      if (state.messageSearchOpen) {
        dom.messageSearchInput?.focus?.();
      } else {
        state.messageSearchQuery = '';
        if (dom.messageSearchInput) dom.messageSearchInput.value = '';
        renderAll();
      }
    });

    dom.btnCloseSearch?.addEventListener('click', () => {
      state.messageSearchOpen = false;
      state.messageSearchQuery = '';
      dom.messageSearchBar?.classList.add('hidden');
      if (dom.messageSearchInput) dom.messageSearchInput.value = '';
      renderAll();
    });

    dom.messageSearchInput?.addEventListener('input', (event) => {
      state.messageSearchQuery = event.target.value;
      renderAll();
    });

    dom.btnClearChat?.addEventListener('click', handleClearActiveConversation);
    dom.btnExportChat?.addEventListener('click', handleExportActiveConversation);

    dom.btnCancelReply?.addEventListener('click', () => {
      state.replyTarget = null;
      renderReplyPreview();
    });

    dom.btnMentionTrigger?.addEventListener('click', () => {
      updateMentionPicker({ forceShow: true });
    });

    dom.messageInput?.addEventListener('input', () => {
      dom.messageInput.style.height = 'auto';
      dom.messageInput.style.height = `${Math.min(dom.messageInput.scrollHeight || 40, 120)}px`;
      updateMentionPicker();
    });

    dom.messageInput?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        sendCurrentMessage();
      } else if (event.key === 'Escape') {
        hideMentionPicker();
      }
    });

    dom.composerForm?.addEventListener('submit', (event) => {
      event.preventDefault();
      sendCurrentMessage();
    });

    for (const btn of Array.from(rootDocument.querySelectorAll('[data-close-modal]'))) {
      btn.addEventListener('click', () => {
        const modalId = btn.getAttribute('data-close-modal');
        rootDocument.getElementById?.(modalId)?.classList.add('hidden');
      });
    }

    rootWindow?.addEventListener?.('resize', syncLayoutFromViewport);
    if (rootWindow?.visualViewport) {
      rootWindow.visualViewport.addEventListener('resize', () => {
        if (dom.timeline) {
          dom.timeline.scrollTop = dom.timeline.scrollHeight;
        }
      });
    }
  }

  function registerServiceWorker() {
    if (
      rootWindow?.navigator?.serviceWorker &&
      rootWindow.location?.protocol?.startsWith('http')
    ) {
      rootWindow.navigator.serviceWorker.register('./sw.js').catch(() => undefined);
    }
  }

  bindEvents();

  return {
    state,
    api,
    bootstrap,
    selectConversation,
    sendCurrentMessage,
    handleCreateGroupSubmit,
    handleSelectSecretary,
    handleClearActiveConversation,
    handleExportActiveConversation,
    applyTheme,
    syncLayoutFromViewport,
    setMobilePane,
    registerServiceWorker,
  };
}

if (
  typeof window !== 'undefined' &&
  typeof document !== 'undefined' &&
  !window.__JUUS_PWA_MANUAL_BOOT__
) {
  const app = createJuusPwaApp();
  window.__juusPwaApp = app;
  app.registerServiceWorker();
  app.bootstrap();
}
