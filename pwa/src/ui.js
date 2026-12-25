import { resolveAvatarUrl } from './characters.js';
import {
  filterConversations,
  filterMessagesByQuery,
  formatShortTime,
  isSecretaryConversation,
} from './state.js';

const failedAvatarUrls = new Set();

export function resetFailedAvatars() {
  failedAvatarUrls.clear();
}

export function createAvatarElement(
  character,
  { size = 'md', apiBaseUrl = '', doc = globalThis.document } = {}
) {
  const el = doc.createElement('div');
  el.className = size === 'md' ? 'avatar' : `avatar ${size}`;
  const from = character?.accent_from || '#2b5fb8';
  const to = character?.accent_to || '#5386e4';
  el.style.background = `linear-gradient(135deg, ${from}, ${to})`;

  const monogram = doc.createElement('span');
  monogram.className = 'avatar-monogram';
  monogram.textContent = character?.monogram || character?.display_name?.slice(0, 1) || '?';
  el.appendChild(monogram);

  if (size === 'md' && character?.faction_code) {
    const pip = doc.createElement('span');
    pip.className = 'avatar-faction-pip';
    pip.textContent = character.faction_code;
    el.appendChild(pip);
  }

  const resolvedUrl = resolveAvatarUrl(apiBaseUrl, character?.avatar_url);
  if (resolvedUrl && !failedAvatarUrls.has(resolvedUrl)) {
    const img = doc.createElement('img');
    img.alt = character?.display_name || '';
    img.loading = 'lazy';
    img.decoding = 'async';
    img.src = resolvedUrl;
    img.addEventListener('error', () => {
      failedAvatarUrls.add(resolvedUrl);
      img.remove();
    });
    el.appendChild(img);
  }

  return el;
}

export function createGroupAvatarElement(
  members,
  { size = 'md', apiBaseUrl = '', doc = globalThis.document } = {}
) {
  const grid = doc.createElement('div');
  grid.className = size === 'sm' ? 'avatar-grid sm' : 'avatar-grid';
  const slice = members.slice(0, 4);
  for (const member of slice) {
    const cell = doc.createElement('div');
    cell.className = 'avatar-grid-cell';
    cell.style.background = `linear-gradient(135deg, ${member.accent_from}, ${member.accent_to})`;
    const label = doc.createElement('span');
    label.textContent = member.monogram;
    cell.appendChild(label);
    const resolvedUrl = resolveAvatarUrl(apiBaseUrl, member.avatar_url);
    if (resolvedUrl && !failedAvatarUrls.has(resolvedUrl)) {
      const img = doc.createElement('img');
      img.alt = member.display_name;
      img.loading = 'lazy';
      img.src = resolvedUrl;
      img.addEventListener('error', () => {
        failedAvatarUrls.add(resolvedUrl);
        img.remove();
      });
      cell.appendChild(img);
    }
    grid.appendChild(cell);
  }
  return grid;
}

export function renderSecretaryBanner(
  container,
  secretary,
  { apiBaseUrl = '', onSwitch, doc = globalThis.document } = {}
) {
  container.innerHTML = '';
  const info = doc.createElement('div');
  info.className = 'secretary-banner-info';
  if (secretary) {
    info.appendChild(createAvatarElement(secretary, { size: 'sm', apiBaseUrl, doc }));
  }
  const textWrap = doc.createElement('div');
  textWrap.className = 'secretary-banner-text';
  const title = doc.createElement('strong');
  title.textContent = secretary ? `当班秘书舰：${secretary.display_name}` : '未设置当班秘书舰';
  const sub = doc.createElement('span');
  sub.textContent = secretary
    ? `${secretary.faction} · 置顶单聊优先响应`
    : '点击右侧设置指定当班秘书舰';
  textWrap.append(title, sub);
  info.appendChild(textWrap);

  const action = doc.createElement('button');
  action.type = 'button';
  action.className = 'text-btn';
  action.textContent = '切换';
  action.addEventListener('click', () => onSwitch?.());

  container.append(info, action);
}

export function renderConversationList(
  container,
  state,
  { apiBaseUrl = '', onSelect, doc = globalThis.document } = {}
) {
  container.innerHTML = '';
  const charactersById = new Map(state.characters.map((c) => [c.id, c]));
  const visible = filterConversations(state.conversations, {
    filterType: state.filterType,
    query: state.conversationQuery,
    secretaryCharacterId: state.secretaryCharacterId,
  });

  if (visible.length === 0) {
    const empty = doc.createElement('div');
    empty.className = 'empty-state';
    empty.innerHTML = '<h3>暂无匹配会话</h3><p>换个关键词，或点击右上角「＋群」创建新小群。</p>';
    container.appendChild(empty);
    return;
  }

  for (const conv of visible) {
    const pinned = isSecretaryConversation(conv, state.secretaryCharacterId);
    const active = conv.id === state.activeConversationId;
    const item = doc.createElement('button');
    item.type = 'button';
    item.className = ['conv-item', active ? 'active' : '', pinned ? 'pinned' : '']
      .filter(Boolean)
      .join(' ');
    item.dataset.conversationId = conv.id;

    if (conv.type === 'group') {
      const members = conv.member_ids.map((id) => charactersById.get(id)).filter(Boolean);
      item.appendChild(createGroupAvatarElement(members, { apiBaseUrl, doc }));
    } else {
      const character =
        charactersById.get(conv.character_id) || charactersById.get(conv.member_ids[0]);
      item.appendChild(createAvatarElement(character, { apiBaseUrl, doc }));
    }

    const body = doc.createElement('div');
    body.className = 'conv-body';

    const topRow = doc.createElement('div');
    topRow.className = 'conv-top-row';
    const nameWrap = doc.createElement('div');
    nameWrap.className = 'conv-name-wrap';
    const name = doc.createElement('span');
    name.className = 'conv-name';
    name.textContent = conv.title;
    nameWrap.appendChild(name);

    if (pinned) {
      const pinBadge = doc.createElement('span');
      pinBadge.className = 'badge';
      pinBadge.textContent = '当班';
      nameWrap.appendChild(pinBadge);
    } else if (conv.type === 'group') {
      const groupBadge = doc.createElement('span');
      groupBadge.className = 'badge group-badge';
      groupBadge.textContent = `${conv.member_ids.length}人`;
      nameWrap.appendChild(groupBadge);
    }

    const time = doc.createElement('span');
    time.className = 'conv-time';
    time.textContent = formatShortTime(conv.last_message_at);
    topRow.append(nameWrap, time);

    const bottomRow = doc.createElement('div');
    bottomRow.className = 'conv-bottom-row';
    const preview = doc.createElement('span');
    preview.className = 'conv-preview';
    const typingText = state.typingByConversation.get(conv.id);
    preview.textContent = typingText
      ? typingText
      : conv.last_message_preview ||
        (conv.type === 'group' ? '小群已创建，发句话开场吧' : '点击开始聊天');
    bottomRow.appendChild(preview);

    if (conv.unread_count > 0 && !active) {
      const badge = doc.createElement('span');
      badge.className = 'unread-badge';
      badge.textContent = conv.unread_count > 99 ? '99+' : String(conv.unread_count);
      bottomRow.appendChild(badge);
    }

    body.append(topRow, bottomRow);
    item.appendChild(body);
    item.addEventListener('click', () => onSelect?.(conv.id));
    container.appendChild(item);
  }
}

function renderBubbleContent(content, doc = globalThis.document) {
  const fragment = doc.createDocumentFragment();
  const parts = String(content || '').split(/(@[\u4e00-\u9fa5A-Za-z0-9·_-]+)/g);
  for (const part of parts) {
    if (part.startsWith('@') && part.length > 1) {
      const span = doc.createElement('span');
      span.className = 'mention-token';
      span.textContent = part;
      fragment.appendChild(span);
    } else if (part) {
      fragment.appendChild(doc.createTextNode(part));
    }
  }
  return fragment;
}

function resolveMessageSenderDisplay(msg, charactersById, conv) {
  if (msg.role === 'user') return '指挥官';
  const senderChar = charactersById.get(msg.sender_id);
  return msg.sender_name || senderChar?.display_name || conv.title;
}

export function resolveReplyQuote(msg, messagesById, charactersById, conv) {
  if (!msg?.reply_to_text && !msg?.reply_to_id) return null;

  const target = msg.reply_to_id ? messagesById.get(msg.reply_to_id) || null : null;
  if (msg.reply_to_text) {
    return {
      sender:
        msg.reply_to_sender ||
        (target ? resolveMessageSenderDisplay(target, charactersById, conv) : '引用'),
      text: msg.reply_to_text,
    };
  }

  if (target) {
    return {
      sender: msg.reply_to_sender || resolveMessageSenderDisplay(target, charactersById, conv),
      text: target.content || '（空消息）',
    };
  }

  return {
    sender: msg.reply_to_sender || '引用消息',
    text: '原消息已不可见',
  };
}

export function renderTimeline(
  container,
  state,
  { apiBaseUrl = '', onReply, doc = globalThis.document } = {}
) {
  container.innerHTML = '';
  const conv = state.conversations.find((item) => item.id === state.activeConversationId);
  if (!conv) {
    const empty = doc.createElement('div');
    empty.className = 'empty-state';
    empty.innerHTML = '<h3>欢迎回到港区啾信</h3><p>从左侧选择一位舰娘或小群，即可开始对话。</p>';
    container.appendChild(empty);
    return { matchCount: 0 };
  }

  const messages = state.messagesByConversation.get(conv.id) || [];
  const charactersById = new Map(state.characters.map((c) => [c.id, c]));
  const messagesById = new Map();
  for (const item of messages) {
    if (item.id) messagesById.set(item.id, item);
    if (item.client_message_id && !messagesById.has(item.client_message_id)) {
      messagesById.set(item.client_message_id, item);
    }
  }
  const { matches, count } = filterMessagesByQuery(messages, state.messageSearchQuery);

  if (messages.length === 0) {
    const empty = doc.createElement('div');
    empty.className = 'empty-state';
    empty.innerHTML =
      conv.type === 'group'
        ? `<h3>${conv.title}</h3><p>在输入框键入 @ 可随时点名群内舰娘接话。</p>`
        : `<h3>与 ${conv.title} 的单聊</h3><p>发一句日常的话，她会用短句气泡逐条回复你。</p>`;
    container.appendChild(empty);
    return { matchCount: 0 };
  }

  let lastDateLabel = '';
  for (const msg of messages) {
    const dateLabel = msg.created_at ? msg.created_at.slice(0, 10) : '';
    if (dateLabel && dateLabel !== lastDateLabel) {
      lastDateLabel = dateLabel;
      const divider = doc.createElement('div');
      divider.className = 'day-divider';
      divider.textContent = dateLabel;
      container.appendChild(divider);
    }

    if (msg.role === 'system') {
      const sysRow = doc.createElement('div');
      sysRow.className = 'msg-row system';
      const pill = doc.createElement('span');
      pill.className = 'system-pill';
      pill.textContent = msg.content;
      sysRow.appendChild(pill);
      container.appendChild(sysRow);
      continue;
    }

    const row = doc.createElement('div');
    row.className = [
      'msg-row',
      msg.role === 'user' ? 'user' : 'assistant',
      matches.has(msg.id) ? 'search-hit' : '',
    ]
      .filter(Boolean)
      .join(' ');
    row.dataset.messageId = msg.id;

    const senderChar = msg.role === 'assistant' ? charactersById.get(msg.sender_id) : null;
    const senderDisplay = resolveMessageSenderDisplay(msg, charactersById, conv);

    if (msg.role === 'assistant') {
      row.appendChild(
        createAvatarElement(
          senderChar || {
            id: msg.sender_id,
            display_name: senderDisplay,
            monogram: senderDisplay.slice(0, 1),
          },
          { size: 'sm', apiBaseUrl, doc }
        )
      );
    }

    const stack = doc.createElement('div');
    stack.className = 'msg-stack';

    if (conv.type === 'group' && msg.role === 'assistant') {
      const senderLabel = doc.createElement('span');
      senderLabel.className = 'msg-sender-name';
      senderLabel.textContent = senderDisplay;
      stack.appendChild(senderLabel);
    }

    const bubbleWrap = doc.createElement('div');
    bubbleWrap.className = 'bubble-wrap';

    const bubble = doc.createElement('div');
    bubble.className = 'bubble';

    const resolvedQuote = resolveReplyQuote(msg, messagesById, charactersById, conv);
    if (resolvedQuote) {
      const quote = doc.createElement('div');
      quote.className = 'quote-box';
      const quoteSender = doc.createElement('span');
      quoteSender.className = 'quote-sender';
      quoteSender.textContent = resolvedQuote.sender;
      const quoteText = doc.createElement('span');
      quoteText.textContent = resolvedQuote.text;
      quote.append(quoteSender, quoteText);
      bubble.appendChild(quote);
    }

    bubble.appendChild(renderBubbleContent(msg.content, doc));

    const replyBtn = doc.createElement('button');
    replyBtn.type = 'button';
    replyBtn.className = 'bubble-action-btn';
    replyBtn.textContent = '引用';
    replyBtn.title = '引用这条消息回复';
    replyBtn.addEventListener('click', () =>
      onReply?.({
        id: msg.id,
        sender_name: senderDisplay,
        content: msg.content,
      })
    );

    bubbleWrap.append(bubble, replyBtn);
    stack.appendChild(bubbleWrap);

    const meta = doc.createElement('div');
    meta.className = 'msg-meta';
    const timeText = formatShortTime(msg.created_at);
    if (timeText) {
      const timeSpan = doc.createElement('span');
      timeSpan.textContent = timeText;
      meta.appendChild(timeSpan);
    }
    if (msg.role === 'user') {
      const readSpan = doc.createElement('span');
      readSpan.className = msg.read_at ? 'read-mark' : '';
      readSpan.textContent = msg.read_at ? '已读' : '已发送';
      meta.appendChild(readSpan);
    }
    stack.appendChild(meta);

    row.appendChild(stack);
    container.appendChild(row);
  }

  container.scrollTop = container.scrollHeight;
  return { matchCount: count };
}

const APPROVAL_STATUS_LABELS = {
  pending: '待指挥官确认',
  executed: '已同意并执行',
  rejected: '已拒绝（未执行）',
  failed: '执行失败',
};

export function renderApprovalCards(
  container,
  state,
  { onApprove, onReject, doc = globalThis.document } = {}
) {
  if (!container) return;
  container.innerHTML = '';
  const activeId = state.activeConversationId;
  const cards = activeId ? state.approvalsByConversation?.get?.(activeId) || [] : [];
  const visible = cards.filter((card) => card.status === 'pending' || card.decided_at).slice(0, 4);

  if (visible.length === 0) {
    container.classList.add('hidden');
    return;
  }
  container.classList.remove('hidden');

  for (const card of visible) {
    const wrapper = doc.createElement('article');
    wrapper.className = `approval-card tier-${card.tier.toLowerCase()} status-${card.status}`;
    wrapper.dataset.approvalId = card.id;

    const header = doc.createElement('div');
    header.className = 'approval-card-header';

    const badge = doc.createElement('span');
    badge.className = `tier-badge ${card.tier === 'L2' ? 'tier-l2' : 'tier-l1'}`;
    badge.textContent = card.tier === 'L2' ? 'L2 高危设备接管' : 'L1 调度审批';

    const toolTitle = doc.createElement('strong');
    toolTitle.className = 'approval-tool-name';
    toolTitle.textContent = card.reason || card.tool_name;

    const statusPill = doc.createElement('span');
    statusPill.className = 'approval-status-pill';
    statusPill.textContent = APPROVAL_STATUS_LABELS[card.status] || card.status;

    header.append(badge, toolTitle, statusPill);
    wrapper.appendChild(header);

    const metaLine = doc.createElement('div');
    metaLine.className = 'approval-meta';
    const metaParts = [`工具：${card.tool_name}`];
    if (card.revision) metaParts.push(`revision：${card.revision}`);
    if (card.request_id) metaParts.push(`request_id：${card.request_id}`);
    metaLine.textContent = metaParts.join(' · ');
    wrapper.appendChild(metaLine);

    if (Array.isArray(card.diff) && card.diff.length > 0) {
      const diffBox = doc.createElement('div');
      diffBox.className = 'approval-diff';
      for (const entry of card.diff) {
        const row = doc.createElement('div');
        row.className = 'approval-diff-row';
        const keySpan = doc.createElement('span');
        keySpan.className = 'diff-key';
        keySpan.textContent = String(entry.path || '');
        const valSpan = doc.createElement('span');
        valSpan.className = 'diff-values';
        valSpan.textContent = `${JSON.stringify(entry.before)} → ${JSON.stringify(entry.after)}`;
        row.append(keySpan, valSpan);
        diffBox.appendChild(row);
      }
      wrapper.appendChild(diffBox);
    } else if (card.arguments && Object.keys(card.arguments).length > 0) {
      const argsPre = doc.createElement('pre');
      argsPre.className = 'approval-args';
      argsPre.textContent = JSON.stringify(card.arguments, null, 2);
      wrapper.appendChild(argsPre);
    }

    if (card.status === 'pending') {
      const actions = doc.createElement('div');
      actions.className = 'approval-actions';

      let confirmCheckbox = null;
      if (card.requires_double_confirm) {
        const checkLabel = doc.createElement('label');
        checkLabel.className = 'approval-double-confirm';
        confirmCheckbox = doc.createElement('input');
        confirmCheckbox.type = 'checkbox';
        confirmCheckbox.className = 'approval-l2-checkbox';
        const checkText = doc.createElement('span');
        checkText.textContent = '我已确认此操作会接管设备且仅本次生效，结束后自动释放租约';
        checkLabel.append(confirmCheckbox, checkText);
        wrapper.appendChild(checkLabel);
      }

      const approveBtn = doc.createElement('button');
      approveBtn.type = 'button';
      approveBtn.className = card.tier === 'L2' ? 'danger-btn approval-approve-btn' : 'primary-btn approval-approve-btn';
      approveBtn.textContent = card.requires_double_confirm ? '二次确认执行' : '同意执行';
      if (confirmCheckbox) {
        approveBtn.disabled = true;
        confirmCheckbox.addEventListener('change', () => {
          approveBtn.disabled = !confirmCheckbox.checked;
        });
      }
      approveBtn.addEventListener('click', () => {
        onApprove?.(card, { confirmHighRisk: Boolean(confirmCheckbox?.checked) });
      });

      const rejectBtn = doc.createElement('button');
      rejectBtn.type = 'button';
      rejectBtn.className = 'secondary-btn approval-reject-btn';
      rejectBtn.textContent = '拒绝';
      rejectBtn.addEventListener('click', () => onReject?.(card));

      actions.append(approveBtn, rejectBtn);
      wrapper.appendChild(actions);
    } else if (card.decision_note || card.error) {
      const note = doc.createElement('div');
      note.className = 'approval-outcome';
      note.textContent = card.error ? `错误：${card.error}` : card.decision_note;
      wrapper.appendChild(note);
    }

    container.appendChild(wrapper);
  }
}
