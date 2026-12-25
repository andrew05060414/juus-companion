import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { consumeSseResponse, createJuusApiClient, parseSseBlock } from '../pwa/src/api.js';
import { createJuusPwaApp } from '../pwa/src/app.js';
import { DEFAULT_CHARACTERS } from '../pwa/src/characters.js';
import {
  THEME_DARK,
  THEME_LIGHT,
  computeLayoutMode,
  detectMentionQuery,
  extractMentionedCharacterIds,
  filterConversations,
  insertMentionToken,
} from '../pwa/src/state.js';
import { createAvatarElement, resetFailedAvatars } from '../pwa/src/ui.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PWA_DIR = path.resolve(__dirname, '../pwa');

class FakeClassList {
  constructor(element) {
    this.element = element;
    this.set = new Set();
  }
  _sync() {
    this.element._className = Array.from(this.set).join(' ');
  }
  add(...tokens) {
    for (const token of tokens) {
      if (token) this.set.add(token);
    }
    this._sync();
  }
  remove(...tokens) {
    for (const token of tokens) this.set.delete(token);
    this._sync();
  }
  toggle(token, force) {
    if (force === undefined) {
      if (this.set.has(token)) this.set.delete(token);
      else this.set.add(token);
    } else if (force) {
      this.set.add(token);
    } else {
      this.set.delete(token);
    }
    this._sync();
  }
  contains(token) {
    return this.set.has(token);
  }
}

class FakeElement {
  constructor(tagName = 'div') {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.dataset = {};
    this.style = {};
    this.listeners = new Map();
    this.classList = new FakeClassList(this);
    this._className = '';
    this._textContent = '';
    this.value = '';
    this.checked = false;
    this.scrollTop = 0;
    this.scrollHeight = 120;
    this.selectionStart = 0;
  }

  get className() {
    return this._className;
  }

  set className(value) {
    this._className = String(value || '');
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }

  get textContent() {
    if (this.children.length === 0) return this._textContent;
    return this._textContent + this.children.map((child) => child.textContent).join('');
  }

  set textContent(value) {
    this._textContent = String(value ?? '');
    this.children = [];
  }

  set innerHTML(value) {
    this.children = [];
    this._textContent = String(value || '');
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name.startsWith('data-')) {
      const camel = name
        .slice(5)
        .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(value);
    }
  }

  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }

  appendChild(child) {
    if (child && child.isFragment) {
      for (const item of child.children) this.appendChild(item);
      return child;
    }
    if (child) {
      child.parentNode = this;
      this.children.push(child);
    }
    return child;
  }

  append(...nodes) {
    for (const node of nodes) this.appendChild(node);
  }

  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((item) => item !== this);
    this.parentNode = null;
  }

  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }

  dispatch(type, event = {}) {
    const handlers = this.listeners.get(type) || [];
    const payload = { target: this, preventDefault() {}, ...event };
    for (const handler of handlers) handler(payload);
  }

  focus() {}

  setSelectionRange(start) {
    this.selectionStart = start;
  }

  querySelectorAll(selector) {
    const results = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (matchesSimpleSelector(child, selector)) results.push(child);
        visit(child);
      }
    };
    visit(this);
    return results;
  }
}

function matchesSimpleSelector(node, selector) {
  if (selector === 'input[type="checkbox"]:checked') {
    return node.tagName === 'INPUT' && node.type === 'checkbox' && Boolean(node.checked);
  }
  if (selector.startsWith('.')) {
    return node.classList.contains(selector.slice(1));
  }
  if (selector.startsWith('[')) {
    const attr = selector.slice(1, -1);
    return node.attributes.has(attr);
  }
  return node.tagName === selector.toUpperCase();
}

function createFakeDom({ viewportWidth = 1024 } = {}) {
  const byId = new Map();
  const ids = [
    'app',
    'connection-status',
    'conversation-filter',
    'secretary-banner',
    'conversation-list',
    'btn-new-group',
    'btn-open-settings',
    'btn-quick-theme',
    'btn-back-list',
    'chat-header-avatar',
    'chat-title',
    'chat-badge',
    'chat-status',
    'btn-toggle-search',
    'btn-export-chat',
    'btn-clear-chat',
    'message-search-bar',
    'message-search-input',
    'message-search-count',
    'btn-close-search',
    'group-members-bar',
    'timeline',
    'approval-cards',
    'typing-indicator',
    'reply-preview',
    'reply-preview-sender',
    'reply-preview-text',
    'btn-cancel-reply',
    'mention-picker',
    'btn-mention-trigger',
    'composer-form',
    'message-input',
    'btn-send',
    'group-modal',
    'group-form',
    'group-title-input',
    'group-member-options',
    'group-form-error',
    'settings-modal',
    'secretary-selector',
    'troubleshooting-toggle',
    'troubleshooting-status',
    'api-base-input',
    'btn-save-api-base',
    'settings-sync-note',
    'toast',
    'meta-theme-color',
  ];
  for (const id of ids) {
    const tag = id.includes('input') || id.includes('toggle') ? 'input' : 'div';
    const el = new FakeElement(tag);
    el.id = id;
    if (id.includes('toggle')) el.type = 'checkbox';
    byId.set(id, el);
  }

  const filterTabs = ['all', 'direct', 'group'].map((name) => {
    const tab = new FakeElement('button');
    tab.className = name === 'all' ? 'filter-tab active' : 'filter-tab';
    tab.dataset.filter = name;
    return tab;
  });
  const themeOptions = [THEME_LIGHT, THEME_DARK].map((choice) => {
    const btn = new FakeElement('button');
    btn.className = 'theme-option';
    btn.dataset.themeChoice = choice;
    return btn;
  });

  const documentElement = new FakeElement('html');
  const body = new FakeElement('body');

  const rootDocument = {
    documentElement,
    body,
    getElementById(id) {
      return byId.get(id) || null;
    },
    querySelector(selector) {
      if (selector.startsWith('#')) return byId.get(selector.slice(1)) || null;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === '.filter-tab') return filterTabs;
      if (selector === '.theme-option') return themeOptions;
      return [];
    },
    createElement(tag) {
      return new FakeElement(tag);
    },
    createDocumentFragment() {
      const frag = new FakeElement('#fragment');
      frag.isFragment = true;
      return frag;
    },
    createTextNode(text) {
      const node = new FakeElement('#text');
      node._textContent = String(text);
      return node;
    },
  };

  const windowListeners = new Map();
  const rootWindow = {
    innerWidth: viewportWidth,
    confirm: () => true,
    location: { protocol: 'http:' },
    navigator: { serviceWorker: { register: async () => ({}) } },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    triggerResize(nextWidth) {
      this.innerWidth = nextWidth;
      for (const fn of windowListeners.get('resize') || []) fn();
    },
  };

  const storageMap = new Map();
  const storage = {
    getItem: (key) => (storageMap.has(key) ? storageMap.get(key) : null),
    setItem: (key, value) => storageMap.set(key, String(value)),
  };

  return { rootDocument, rootWindow, storage, byId, filterTabs, themeOptions };
}

function createSseMockResponse(chunks) {
  const encoder = new TextEncoder();
  let idx = 0;
  return {
    ok: true,
    status: 200,
    headers: {
      get(name) {
        return name.toLowerCase() === 'content-type' ? 'text/event-stream; charset=utf-8' : null;
      },
    },
    body: {
      getReader() {
        return {
          async read() {
            if (idx >= chunks.length) return { done: true, value: undefined };
            const chunk = encoder.encode(chunks[idx]);
            idx += 1;
            return { done: false, value: chunk };
          },
        };
      },
    },
  };
}

function createJsonMockResponse(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get(name) {
        return name.toLowerCase() === 'content-type' ? 'application/json; charset=utf-8' : null;
      },
    },
    async json() {
      return data;
    },
  };
}

function createInMemoryStage1Backend() {
  let secretaryId = 'belfast';
  const conversations = DEFAULT_CHARACTERS.map((character) => ({
    id: `dm:${character.id}`,
    kind: 'direct',
    title: character.display_name,
    character_ids: [character.id],
    unread_count: character.id === 'enterprise' ? 2 : 0,
    last_message_preview: `${character.faction} · 待命中`,
    last_message_at: '2026-12-18T09:00:00Z',
  }));
  const messages = new Map(conversations.map((c) => [c.id, []]));
  let seq = 1;

  return {
    messages,
    fetch: async (url, options = {}) => {
      const method = (options.method || 'GET').toUpperCase();
      const parsed = new URL(url, 'http://127.0.0.1:8000');
      const pathname = parsed.pathname;

      if (method === 'GET' && pathname === '/api/v1/bootstrap') {
        return createJsonMockResponse({
          characters: DEFAULT_CHARACTERS.map((char) => ({
            ...char,
            avatar_url: `/api/v1/characters/${char.id}/avatar`,
            has_avatar: false,
          })),
          conversations,
          secretary: { character_id: secretaryId, duty_mode: 'companion' },
          settings: { theme: THEME_LIGHT },
        });
      }

      const msgGetMatch = pathname.match(/^\/api\/v1\/conversations\/([^/]+)\/messages$/);
      if (method === 'GET' && msgGetMatch) {
        const convId = decodeURIComponent(msgGetMatch[1]);
        return createJsonMockResponse({ items: messages.get(convId) || [], next_cursor: null });
      }

      if (method === 'DELETE' && msgGetMatch) {
        const convId = decodeURIComponent(msgGetMatch[1]);
        messages.set(convId, []);
        return createJsonMockResponse({ cleared: true });
      }

      if (method === 'POST' && msgGetMatch) {
        const convId = decodeURIComponent(msgGetMatch[1]);
        const body = JSON.parse(options.body || '{}');
        const conv = conversations.find((c) => c.id === convId);
        const list = messages.get(convId) || [];
        const userMsg = {
          id: `srv-u-${seq++}`,
          client_message_id: body.client_message_id,
          conversation_id: convId,
          role: 'user',
          sender_type: 'user',
          sender_id: 'commander',
          content: body.content,
          created_at: '2026-12-18T10:00:00Z',
          read_at: '2026-12-18T10:00:01Z',
          reply_to_message_id: body.reply_to_message_id || null,
        };
        list.push(userMsg);

        const responders =
          conv.kind === 'group'
            ? body.mentions?.length
              ? body.mentions
              : conv.character_ids.slice(0, 2)
            : [conv.character_ids[0]];

        const replyMessages = [];
        const sseChunks = [
          `event: user_message\ndata: ${JSON.stringify({ conversation_id: convId, message: userMsg })}\n\n`,
          `event: read\ndata: ${JSON.stringify({ message_ids: [userMsg.id], read_at: userMsg.read_at })}\n\n`,
        ];

        for (const responderId of responders) {
          const charMeta = DEFAULT_CHARACTERS.find((c) => c.id === responderId);
          sseChunks.push(
            `event: typing\ndata: ${JSON.stringify({ character_id: responderId, display_name: charMeta.display_name, is_typing: true })}\n\n`
          );
          const b1 = {
            id: `srv-a-${seq++}`,
            conversation_id: convId,
            role: 'assistant',
            sender_id: responderId,
            sender_name: charMeta.display_name,
            content: `收到，${body.content.slice(0, 12)}。`,
            created_at: '2026-12-18T10:00:02Z',
          };
          const b2 = {
            id: `srv-a-${seq++}`,
            conversation_id: convId,
            role: 'assistant',
            sender_id: responderId,
            sender_name: charMeta.display_name,
            content: '我这就记下。',
            created_at: '2026-12-18T10:00:03Z',
          };
          list.push(b1, b2);
          replyMessages.push(b1, b2);
          sseChunks.push(
            `event: bubble\ndata: ${JSON.stringify({ character_id: responderId, typing_delay_ms: 40, message: b1 })}\n\n`,
            `event: bubble\ndata: ${JSON.stringify({ character_id: responderId, typing_delay_ms: 60, message: b2 })}\n\n`,
            `event: typing\ndata: ${JSON.stringify({ character_id: responderId, is_typing: false })}\n\n`
          );
        }
        messages.set(convId, list);
        sseChunks.push(
          `event: turn_done\ndata: ${JSON.stringify({ status: 'completed', message_count: replyMessages.length })}\n\n`
        );
        return createSseMockResponse(sseChunks);
      }

      if (method === 'POST' && pathname === '/api/v1/conversations') {
        const body = JSON.parse(options.body || '{}');
        const conv = {
          id: `group:${seq++}`,
          kind: 'group',
          title: body.title,
          character_ids: body.character_ids,
          unread_count: 0,
          last_message_preview: '小群已建立',
          last_message_at: '2026-12-18T10:05:00Z',
        };
        conversations.push(conv);
        messages.set(conv.id, []);
        return createJsonMockResponse(conv, 201);
      }

      if (method === 'PUT' && pathname === '/api/v1/secretary') {
        const body = JSON.parse(options.body || '{}');
        secretaryId = body.character_id;
        return createJsonMockResponse({ character_id: secretaryId });
      }

      if (method === 'POST' && pathname.endsWith('/read')) {
        return createJsonMockResponse({ ok: true });
      }

      if ((method === 'PATCH' || method === 'PUT') && pathname === '/api/settings') {
        return createJsonMockResponse({ ok: true });
      }

      return createJsonMockResponse({ detail: 'not found' }, 404);
    },
  };
}

async function testManifestAndAssetsZeroMedia() {
  const manifest = JSON.parse(fs.readFileSync(path.join(PWA_DIR, 'manifest.json'), 'utf8'));
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.lang, 'zh-CN');
  assert.ok(fs.existsSync(path.join(PWA_DIR, 'sw.js')));
  assert.ok(fs.existsSync(path.join(PWA_DIR, 'index.html')));
  assert.ok(fs.existsSync(path.join(PWA_DIR, 'styles.css')));
}

async function testSseParserAndStreamingConsumer() {
  const parsed = parseSseBlock('event: bubble\ndata: {"content":"早安，指挥官"}');
  assert.equal(parsed.event, 'bubble');
  assert.equal(parsed.data.content, '早安，指挥官');

  const events = [];
  const resp = createSseMockResponse([
    'event: typing\ndata: {"character_id":"belfast"}\n',
    '\nevent: bubble\ndata: {"id":"b1","content":"茶泡好了"}\n\n',
    'event: done\ndata: {"messages":[]}\n\n',
  ]);
  await consumeSseResponse(resp, (evt) => events.push(evt));
  assert.deepEqual(
    events.map((e) => e.event),
    ['typing', 'bubble', 'done']
  );
}

async function testFold7ResponsiveLayoutAndTheme() {
  assert.equal(computeLayoutMode(820), 'dual', 'Fold 7 unfolded width uses dual-pane layout');
  assert.equal(computeLayoutMode(384), 'single', 'Fold 7 cover screen uses single-pane layout');

  const { rootDocument, rootWindow, storage, byId } = createFakeDom({ viewportWidth: 820 });
  const backend = createInMemoryStage1Backend();
  const app = createJuusPwaApp({
    rootDocument,
    rootWindow,
    fetchImpl: backend.fetch,
    storage,
    sleepImpl: async () => {},
  });
  await app.bootstrap();
  assert.equal(byId.get('app').getAttribute('data-layout'), 'dual');

  rootWindow.triggerResize(384);
  assert.equal(byId.get('app').getAttribute('data-layout'), 'single');
  app.setMobilePane('chat');
  assert.equal(byId.get('app').getAttribute('data-mobile-pane'), 'chat');
  byId.get('btn-back-list').dispatch('click');
  assert.equal(byId.get('app').getAttribute('data-mobile-pane'), 'list');

  app.applyTheme(THEME_DARK);
  assert.equal(rootDocument.documentElement.getAttribute('data-theme'), THEME_DARK);
  assert.equal(storage.getItem('juus_pwa_theme_v1'), THEME_DARK);
}

async function testAvatarGracefulFallbackToFactionBadge() {
  const { rootDocument } = createFakeDom();
  globalThis.document = rootDocument;
  resetFailedAvatars();

  const avatarEl = createAvatarElement(DEFAULT_CHARACTERS[2], { apiBaseUrl: 'http://127.0.0.1:8000' });
  const img = avatarEl.children.find((node) => node.tagName === 'IMG');
  assert.ok(img, 'avatar attempts to load server local avatar first');
  assert.equal(img.src, 'http://127.0.0.1:8000/avatars/ulrich');

  img.dispatch('error');
  assert.equal(
    avatarEl.children.some((node) => node.tagName === 'IMG'),
    false,
    'missing local avatar removes broken image and leaves faction badge monogram'
  );
  assert.ok(avatarEl.textContent.includes('胡'));
  assert.ok(avatarEl.textContent.includes('KMS'));
}

async function testDirectAndGroupFlowWithSseDelaysAndReloadPersistence() {
  const backend = createInMemoryStage1Backend();
  const delaysObserved = [];

  const env1 = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env1.rootDocument;
  const app1 = createJuusPwaApp({
    rootDocument: env1.rootDocument,
    rootWindow: env1.rootWindow,
    fetchImpl: backend.fetch,
    storage: env1.storage,
    sleepImpl: async (ms) => {
      delaysObserved.push(ms);
    },
  });
  await app1.bootstrap();

  // Secretary pinned first
  assert.equal(app1.state.conversations[0].character_id, 'belfast');

  // Direct chat SSE stream pops bubbles sequentially with typing delays
  await app1.sendCurrentMessage('今天下午风挺大的');
  const belfastMsgs = app1.state.messagesByConversation.get('dm:belfast');
  assert.equal(belfastMsgs.length, 3, '1 user message + 2 streamed assistant bubbles');
  assert.ok(belfastMsgs[0].read_at, 'user message marked read');
  assert.deepEqual(delaysObserved, [40, 60], 'bubbles pop according to server typing delay_ms');

  // Switch secretary to Ulrich -> Ulrich pinned first
  await app1.handleSelectSecretary('ulrich');
  assert.equal(app1.state.secretaryCharacterId, 'ulrich');
  assert.equal(app1.state.conversations[0].character_id, 'ulrich');

  // Create group with 3 characters (validate <2 blocked, 3 succeeds)
  env1.byId.get('btn-new-group').dispatch('click');
  await app1.handleCreateGroupSubmit({ preventDefault() {} });
  assert.equal(env1.byId.get('group-form-error').classList.contains('hidden'), false);

  const checkboxes = env1.byId
    .get('group-member-options')
    .querySelectorAll('input')
    .filter((n) => n.type === 'checkbox');
  checkboxes[0].checked = true;
  checkboxes[1].checked = true;
  checkboxes[2].checked = true;
  env1.byId.get('group-title-input').value = '港区晚茶小群';
  await app1.handleCreateGroupSubmit({ preventDefault() {} });

  const activeGroup = app1.state.conversations.find((c) => c.id === app1.state.activeConversationId);
  assert.equal(activeGroup.type, 'group');
  assert.equal(activeGroup.title, '港区晚茶小群');
  assert.equal(activeGroup.member_ids.length, 3);

  // Mention helper & group message with @mention
  const mentionQuery = detectMentionQuery('晚上好 @企', 6);
  assert.equal(mentionQuery.query, '企');
  const inserted = insertMentionToken('晚上好 @企', 6, '企业');
  assert.equal(inserted.text, '晚上好 @企业 ');
  const mentionedIds = extractMentionedCharacterIds(inserted.text, DEFAULT_CHARACTERS);
  assert.deepEqual(mentionedIds, ['enterprise']);

  await app1.sendCurrentMessage('@企业 今晚巡航结束了吗');
  const groupMsgs = app1.state.messagesByConversation.get(activeGroup.id);
  assert.equal(groupMsgs.length, 3, 'group message receives 2 bubbles from mentioned character');
  assert.equal(groupMsgs[1].sender_id, 'enterprise');

  // Export & search
  const exported = app1.handleExportActiveConversation();
  const parsedExport = JSON.parse(exported.json);
  assert.equal(parsedExport.messages.length, 3);

  // Simulate page reload: history persists from backend
  const env2 = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env2.rootDocument;
  const app2 = createJuusPwaApp({
    rootDocument: env2.rootDocument,
    rootWindow: env2.rootWindow,
    fetchImpl: backend.fetch,
    storage: env2.storage,
    sleepImpl: async () => {},
  });
  await app2.bootstrap();
  await app2.selectConversation('dm:belfast');
  assert.equal(
    app2.state.messagesByConversation.get('dm:belfast').length,
    3,
    'direct chat history preserved after reload'
  );
  await app2.selectConversation(activeGroup.id);
  assert.equal(
    app2.state.messagesByConversation.get(activeGroup.id).length,
    3,
    'group chat history preserved after reload'
  );

  // Clear conversation
  await app2.handleClearActiveConversation();
  assert.equal(app2.state.messagesByConversation.get(activeGroup.id).length, 0);
}

async function testApiClientFallbackAndConversationFiltering() {
  const calls = [];
  const client = createJuusApiClient({
    baseUrl: 'http://127.0.0.1:8000/',
    fetchImpl: async (url) => {
      calls.push(url);
      if (url.endsWith('/api/bootstrap')) return createJsonMockResponse({}, 404);
      if (url.endsWith('/api/characters')) return createJsonMockResponse([], 404);
      if (url.endsWith('/v1/characters')) {
        return createJsonMockResponse([{ id: 'moskva', display_name: '莫斯科' }]);
      }
      if (url.endsWith('/api/conversations')) return createJsonMockResponse([], 404);
      if (url.endsWith('/v1/conversations')) return createJsonMockResponse([]);
      return createJsonMockResponse({}, 404);
    },
  });
  const boot = await client.fetchBootstrap();
  assert.equal(boot.characters[0].id, 'moskva');
  assert.ok(calls.some((u) => u.endsWith('/v1/characters')));

  const filtered = filterConversations(
    [
      { id: 'd1', type: 'direct', title: '贝尔法斯特', character_id: 'belfast', member_ids: ['belfast'], last_message_preview: '', last_message_at: '' },
      { id: 'g1', type: 'group', title: '夜班小群', character_id: null, member_ids: ['ulrich', 'moskva'], last_message_preview: '', last_message_at: '' },
    ],
    { filterType: 'group', query: '夜班', secretaryCharacterId: 'belfast' }
  );
  assert.deepEqual(filtered.map((c) => c.id), ['g1']);
}

async function testQuoteReplyPreservedAfterReloadAndMissingPlaceholder() {
  const backend = createInMemoryStage1Backend();

  const env1 = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env1.rootDocument;
  const app1 = createJuusPwaApp({
    rootDocument: env1.rootDocument,
    rootWindow: env1.rootWindow,
    fetchImpl: backend.fetch,
    storage: env1.storage,
    sleepImpl: async () => {},
  });
  await app1.bootstrap();

  // First turn to obtain a persisted assistant message without reply_to_text on server.
  await app1.sendCurrentMessage('今天港区海况怎么样');
  const firstMsgs = app1.state.messagesByConversation.get('dm:belfast');
  const assistantBubble = firstMsgs.find((m) => m.role === 'assistant');
  assert.ok(assistantBubble, 'assistant reply exists before quoting');

  // Click the reply button on the assistant bubble and send a quoted follow-up.
  const quoteButtons = env1.byId.get('timeline').querySelectorAll('.bubble-action-btn');
  assert.ok(quoteButtons.length >= 2);
  quoteButtons[1].dispatch('click');
  assert.equal(app1.state.replyTarget?.id, assistantBubble.id);

  await app1.sendCurrentMessage('收到，那辛苦你了');
  const liveQuotes = env1.byId.get('timeline').querySelectorAll('.quote-box');
  assert.equal(liveQuotes.length, 1, 'quote box renders live right after sending');
  assert.ok(liveQuotes[0].textContent.includes(assistantBubble.content));

  // Inject a message whose reply_to_message_id references an unloaded/deleted message.
  const storedList = backend.messages.get('dm:belfast');
  // Strip any non-server display fields to match real PR #59 store payloads.
  for (const item of storedList) {
    delete item.reply_to_text;
    delete item.reply_to_sender;
    if (item.role === 'assistant') delete item.sender_name;
  }
  storedList.push({
    id: 'srv-u-orphan-quote',
    conversation_id: 'dm:belfast',
    role: 'user',
    sender_type: 'user',
    sender_id: 'commander',
    content: '之前那条记录还在吗',
    created_at: '2026-12-18T10:10:00Z',
    read_at: '2026-12-18T10:10:01Z',
    reply_to_message_id: 'msg:deleted-or-unloaded',
  });

  // Simulate full page reload with fresh DOM & app instance.
  const env2 = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env2.rootDocument;
  const app2 = createJuusPwaApp({
    rootDocument: env2.rootDocument,
    rootWindow: env2.rootWindow,
    fetchImpl: backend.fetch,
    storage: env2.storage,
    sleepImpl: async () => {},
  });
  await app2.bootstrap();
  await app2.selectConversation('dm:belfast');

  const reloadedQuotes = env2.byId.get('timeline').querySelectorAll('.quote-box');
  assert.equal(
    reloadedQuotes.length,
    2,
    'both resolved quote reply and missing-target placeholder should render after reload'
  );
  assert.ok(
    reloadedQuotes[0].textContent.includes('贝尔法斯特'),
    'resolved quote after reload shows original sender display name'
  );
  assert.ok(
    reloadedQuotes[0].textContent.includes(assistantBubble.content),
    'resolved quote after reload shows original message content'
  );
  assert.ok(
    reloadedQuotes[1].textContent.includes('原消息'),
    'missing quote target after reload renders fallback placeholder'
  );
}

async function testBootstrapShowsOfflineWhenAllEndpointsFail() {
  const all404Fetch = async () => createJsonMockResponse({ detail: 'not found' }, 404);

  const client = createJuusApiClient({ baseUrl: '', fetchImpl: all404Fetch });
  await assert.rejects(
    () => client.fetchBootstrap(),
    (error) => error && error.status === 404,
    'fetchBootstrap must reject when bootstrap and all split endpoints return 404'
  );

  const env = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env.rootDocument;
  const app = createJuusPwaApp({
    rootDocument: env.rootDocument,
    rootWindow: env.rootWindow,
    fetchImpl: all404Fetch,
    storage: env.storage,
    sleepImpl: async () => {},
  });
  await app.bootstrap();
  assert.equal(
    env.byId.get('connection-status').textContent,
    '离线预览（等待服务端）',
    'header status must report offline when no backend API responds'
  );
}

async function testApprovalCardsAndTroubleshootingToggle() {
  const env = createFakeDom({ viewportWidth: 1024 });
  globalThis.document = env.rootDocument;
  const recordedCalls = [];

  const l1Card = {
    id: 'apr:l1-demo',
    request_id: 'req:l1-demo',
    conversation_id: 'dm:belfast',
    character_id: 'belfast',
    tool_name: 'azurpilot_patch_config',
    tier: 'L1',
    reason: '切到 13-4 推图',
    revision: 'rev-42',
    diff: [{ path: 'Campaign.Name', before: '12-4', after: '13-4' }],
    requires_double_confirm: false,
    status: 'pending',
    created_at: '2030-01-02T03:00:00Z',
  };
  const l2Card = {
    id: 'apr:l2-demo',
    request_id: 'req:l2-demo',
    conversation_id: 'dm:belfast',
    character_id: 'belfast',
    tool_name: 'azurpilot_click',
    tier: 'L2',
    reason: '点掉卡死弹窗',
    arguments: { x: 100, y: 200 },
    requires_double_confirm: true,
    status: 'pending',
    created_at: '2030-01-02T03:01:00Z',
  };

  const mockFetch = async (url, options = {}) => {
    const method = (options.method || 'GET').toUpperCase();
    const body = options.body ? JSON.parse(options.body) : null;
    recordedCalls.push({ url, method, body });

    if (url.endsWith('/api/v1/bootstrap')) {
      return createJsonMockResponse({
        characters: DEFAULT_CHARACTERS,
        conversations: [
          { id: 'dm:belfast', kind: 'direct', title: '贝尔法斯特', character_ids: ['belfast'] },
        ],
        secretary: { character_id: 'belfast' },
        settings: { theme: THEME_LIGHT, troubleshooting_mode: false },
        pending_approvals: [l1Card, l2Card],
      });
    }
    if (url.includes('/messages')) {
      return createJsonMockResponse({ items: [] });
    }
    if (url.includes('/api/v1/approvals?')) {
      return createJsonMockResponse([l1Card, l2Card]);
    }
    if (url.endsWith('/api/v1/approvals/apr%3Al1-demo/reject')) {
      return createJsonMockResponse({
        ...l1Card,
        status: 'rejected',
        decision_note: '指挥官已拒绝',
        decided_at: '2030-01-02T03:02:00Z',
      });
    }
    if (url.endsWith('/api/v1/approvals/apr%3Al2-demo/approve')) {
      return createJsonMockResponse({
        ...l2Card,
        status: 'executed',
        decision_note: '已由指挥官确认执行',
        decided_at: '2030-01-02T03:03:00Z',
      });
    }
    if (url.endsWith('/api/v1/settings') && method === 'PATCH') {
      return createJsonMockResponse({ theme: THEME_LIGHT, ...body });
    }
    return createJsonMockResponse({ ok: true });
  };

  const app = createJuusPwaApp({
    rootDocument: env.rootDocument,
    rootWindow: env.rootWindow,
    fetchImpl: mockFetch,
    storage: env.storage,
    sleepImpl: async () => {},
  });
  await app.bootstrap();

  const cardsContainer = env.byId.get('approval-cards');
  assert.equal(cardsContainer.classList.contains('hidden'), false, 'pending approval cards render');
  assert.ok(cardsContainer.textContent.includes('Campaign.Name'), 'L1 card displays diff key');
  assert.ok(cardsContainer.textContent.includes('"12-4" → "13-4"'), 'L1 card displays before -> after diff');

  // Reject L1 card
  const l1CardEl = cardsContainer.querySelectorAll('.approval-card').find((el) => el.dataset.approvalId === 'apr:l1-demo');
  assert.ok(l1CardEl, 'L1 card element rendered');
  const rejectBtn = l1CardEl.querySelectorAll('.approval-reject-btn')[0];
  rejectBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  assert.ok(
    recordedCalls.some((c) => c.url.includes('apr%3Al1-demo/reject')),
    'reject button invokes /reject API'
  );

  // L2 card approve button starts disabled until double-confirm checkbox is checked
  const l2CardEl = cardsContainer.querySelectorAll('.approval-card').find((el) => el.dataset.approvalId === 'apr:l2-demo');
  assert.ok(l2CardEl, 'L2 card element rendered');
  const l2ApproveBtn = l2CardEl.querySelectorAll('.approval-approve-btn')[0];
  const l2Checkbox = l2CardEl.querySelectorAll('.approval-l2-checkbox')[0];
  assert.equal(l2ApproveBtn.disabled, true, 'L2 approve button disabled before double confirmation');
  l2Checkbox.checked = true;
  l2Checkbox.dispatch('change');
  assert.equal(l2ApproveBtn.disabled, false, 'L2 approve button enabled after checking box');
  l2ApproveBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 0));
  const l2Call = recordedCalls.find((c) => c.url.includes('apr%3Al2-demo/approve'));
  assert.ok(l2Call, 'L2 approve invokes /approve API');
  assert.equal(l2Call.body.confirm_high_risk, true, 'L2 approve sends confirm_high_risk=true');

  // Troubleshooting mode toggle persists via PATCH /api/v1/settings
  const toggle = env.byId.get('troubleshooting-toggle');
  toggle.checked = true;
  toggle.dispatch('change');
  await new Promise((r) => setTimeout(r, 0));
  assert.ok(
    recordedCalls.some(
      (c) => c.url.endsWith('/api/v1/settings') && c.method === 'PATCH' && c.body?.troubleshooting_mode === true
    ),
    'troubleshooting toggle persists troubleshooting_mode=true'
  );
}

async function main() {
  const cases = [
    ['PWA manifest and shell assets (zero media)', testManifestAndAssetsZeroMedia],
    ['SSE parser and incremental stream consumer', testSseParserAndStreamingConsumer],
    ['Fold 7 dual/single layout and dark/light theme', testFold7ResponsiveLayoutAndTheme],
    ['Local avatar graceful fallback to faction monogram badge', testAvatarGracefulFallbackToFactionBadge],
    ['Direct + group SSE chat, secretary pinning, export, clear & reload persistence', testDirectAndGroupFlowWithSseDelaysAndReloadPersistence],
    ['API client /v1 fallback and conversation filtering', testApiClientFallbackAndConversationFiltering],
    ['Quote reply preserved after reload with missing-target placeholder', testQuoteReplyPreservedAfterReloadAndMissingPlaceholder],
    ['Bootstrap reports offline when all API endpoints fail', testBootstrapShowsOfflineWhenAllEndpointsFail],
    ['L1/L2 approval cards (diff, reject, double-confirm) & troubleshooting toggle', testApprovalCardsAndTroubleshootingToggle],
  ];

  let failed = 0;
  for (const [name, fn] of cases) {
    try {
      await fn();
      console.log(`PASS ${name}`);
    } catch (error) {
      failed += 1;
      console.error(`FAIL ${name}: ${error.stack || error.message}`);
    }
  }
  console.log(`Summary: ${cases.length - failed}/${cases.length} passed`);
  if (failed > 0) process.exitCode = 1;
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
