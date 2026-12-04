'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const APP_JS_PATH = path.resolve(__dirname, '../prototypes/native_chat/static/app.js');
const APP_JS_SOURCE = fs.readFileSync(APP_JS_PATH, 'utf8');

class FakeElement {
  constructor() {
    this.children = [];
    this.parentNode = null;
    this.className = '';
    this.textContent = '';
    this.checked = false;
    this.value = '';
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.classList = {
      add() {},
      remove() {},
    };
  }

  set innerHTML(_) {
    for (const child of this.children) {
      child.parentNode = null;
    }
    this.children = [];
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  append(...nodes) {
    for (const node of nodes) {
      this.appendChild(node);
    }
  }

  querySelector() {
    return new FakeElement();
  }

  querySelectorAll(selector) {
    if (selector === '.meta.user') {
      return this.children.filter((child) => child.className === 'meta user');
    }
    return [];
  }

  addEventListener() {}

  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((child) => child !== this);
    this.parentNode = null;
  }
}

function createHarness({ onChat, onHistory }) {
  const nodes = new Map();
  const timers = [];
  const document = {
    querySelector(selector) {
      if (!nodes.has(selector)) nodes.set(selector, new FakeElement());
      return nodes.get(selector);
    },
    createElement() {
      return new FakeElement();
    },
  };

  const fetch = async (url, options = {}) => {
    if (url === '/api/bootstrap') {
      return new Promise(() => {});
    }
    if (url === '/api/chat') {
      const body = JSON.parse(options.body);
      const response = await onChat(body);
      return { ok: true, json: async () => response };
    }
    if (url.startsWith('/api/history')) {
      const parsed = new URL(url, 'http://localhost');
      const characterId = parsed.searchParams.get('character_id');
      const modelId = parsed.searchParams.get('model_id');
      const response = await onHistory(characterId, modelId);
      return { ok: true, json: async () => response };
    }
    throw new Error(`Unexpected fetch URL: ${url}`);
  };

  const context = vm.createContext({
    document,
    fetch,
    setTimeout(callback) {
      timers.push(callback);
      return timers.length;
    },
  });
  vm.runInContext(APP_JS_SOURCE, context);

  const evaluate = (code) => vm.runInContext(code, context);
  const timeline = () => nodes.get('#timeline');
  const counts = () => {
    const children = timeline().children;
    return {
      userRows: children.filter((node) => node.className === 'row user').length,
      assistantRows: children.filter((node) => node.className === 'row assistant').length,
      userMetas: children.filter((node) => node.className === 'meta user').map((node) => node.textContent),
      assistantMetas: children.filter((node) => node.className === 'meta assistant').map((node) => node.textContent),
    };
  };

  async function flushMicrotasks() {
    for (let i = 0; i < 10; i += 1) {
      await Promise.resolve();
    }
  }

  async function runNextTimer() {
    await flushMicrotasks();
    const callback = timers.shift();
    if (!callback) return false;
    callback();
    await flushMicrotasks();
    return true;
  }

  async function flushAllTimers() {
    while (await runNextTimer()) {
      // Drain scheduled animation timers deterministically.
    }
  }

  return {
    evaluate,
    counts,
    runNextTimer,
    flushAllTimers,
  };
}

async function testNormalSingleTurnSend() {
  const harness = createHarness({
    onChat: async () => ({
      reply: {
        bubbles: [{ text: 'first synthetic reply' }, { text: 'second synthetic reply' }],
        model_label: 'Sonnet',
      },
    }),
    onHistory: async () => ({ items: [] }),
  });

  const pending = harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; sendChat('hello', snapshotSession())");
  await harness.flushAllTimers();
  await pending;

  const stats = harness.counts();
  assert.equal(stats.userRows, 1, 'normal send renders one user bubble');
  assert.equal(stats.assistantRows, 2, 'normal send renders all assistant bubbles once');
  assert.ok(stats.userMetas[0].endsWith('已读'), 'normal send marks user message read after reply');
  assert.ok(stats.assistantMetas[0].startsWith('Sonnet'), 'normal send appends assistant model label');
}

async function testSwitchSessionRendersTargetHistory() {
  const histories = {
    belfast: [
      { role: 'user', text: 'belfast prompt', at: '2026-12-04T10:00:00Z' },
      { role: 'assistant', bubbles: ['belfast reply'], model_id: 'sonnet', at: '2026-12-04T10:00:01Z' },
    ],
    enterprise: [],
  };

  const harness = createHarness({
    onChat: async () => {
      throw new Error('unexpected chat call');
    },
    onHistory: async (characterId) => ({ items: histories[characterId] || [] }),
  });

  await harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; loadHistory()");
  assert.equal(harness.counts().assistantRows, 1, 'initial belfast history renders one assistant bubble');

  await harness.evaluate("state.personaId='enterprise'; loadHistory()");
  assert.equal(harness.counts().userRows, 0, 'switching to enterprise clears belfast user bubbles');
  assert.equal(harness.counts().assistantRows, 0, 'switching to enterprise clears belfast assistant bubbles');

  await harness.evaluate("state.personaId='belfast'; loadHistory()");
  assert.equal(harness.counts().userRows, 1, 'switching back restores one belfast user bubble');
  assert.equal(harness.counts().assistantRows, 1, 'switching back restores one belfast assistant bubble');
}

async function testDelayedReplyAfterSwitchAwayAndBackWithHistoryPopulated() {
  let resolveChat;
  const harness = createHarness({
    onChat: () => new Promise((resolve) => { resolveChat = resolve; }),
    onHistory: async (characterId) => ({
      items: characterId === 'belfast'
        ? [
            { role: 'user', text: 'sample user', at: '2026-12-04T10:00:00Z' },
            { role: 'assistant', bubbles: ['sample assistant'], model_id: 'sonnet', at: '2026-12-04T10:00:01Z' },
          ]
        : [],
    }),
  });

  const pending = harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; sendChat('sample user', snapshotSession())");
  await harness.evaluate("state.personaId='enterprise'; loadHistory()");
  await harness.evaluate("state.personaId='belfast'; loadHistory()");

  resolveChat({ reply: { bubbles: [{ text: 'sample assistant' }], model_label: 'Sonnet' } });
  await harness.flushAllTimers();
  await pending;

  const stats = harness.counts();
  assert.equal(stats.userRows, 1, 'history and pending request share one user bubble');
  assert.equal(stats.assistantRows, 1, 'history and the pending response represent the same turn');
}

async function testDelayedReplyAfterEarlySwitchBackBeforeHistoryHasAssistant() {
  let resolveChat;
  const histories = {
    belfast: [{ role: 'user', text: 'early switch', at: '2026-12-04T10:00:00Z' }],
    enterprise: [],
  };

  const harness = createHarness({
    onChat: () => new Promise((resolve) => { resolveChat = resolve; }),
    onHistory: async (characterId) => ({ items: histories[characterId] || [] }),
  });

  const pending = harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; sendChat('early switch', snapshotSession())");
  await harness.evaluate("state.personaId='enterprise'; loadHistory()");
  await harness.evaluate("state.personaId='belfast'; loadHistory()");
  assert.equal(harness.counts().assistantRows, 0, 'assistant bubble has not appeared before server records reply');

  histories.belfast.push({
    role: 'assistant',
    bubbles: ['arrived after switch back'],
    model_id: 'sonnet',
    at: '2026-12-04T10:00:02Z',
  });
  resolveChat({ reply: { bubbles: [{ text: 'arrived after switch back' }], model_label: 'Sonnet' } });
  await harness.flushAllTimers();
  await pending;

  const stats = harness.counts();
  assert.equal(stats.userRows, 1, 'early switch back keeps one user bubble');
  assert.equal(stats.assistantRows, 1, 'delayed reply still renders once after returning early');
}

async function testSwitchAwayAndBackDuringBubbleAnimation() {
  const harness = createHarness({
    onChat: async () => ({
      reply: {
        bubbles: [{ text: 'bubble one' }, { text: 'bubble two' }],
        model_label: 'Sonnet',
      },
    }),
    onHistory: async (characterId) => ({
      items: characterId === 'belfast'
        ? [
            { role: 'user', text: 'anim user', at: '2026-12-04T10:00:00Z' },
            { role: 'assistant', bubbles: ['bubble one', 'bubble two'], model_id: 'sonnet', at: '2026-12-04T10:00:01Z' },
          ]
        : [],
    }),
  });

  const pending = harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; sendChat('anim user', snapshotSession())");
  await harness.runNextTimer();
  await harness.evaluate("state.personaId='enterprise'; loadHistory()");
  await harness.evaluate("state.personaId='belfast'; loadHistory()");
  await harness.flushAllTimers();
  await pending;

  const stats = harness.counts();
  assert.equal(stats.userRows, 1, 'mid-animation switch back keeps one user bubble');
  assert.equal(stats.assistantRows, 2, 'mid-animation switch back does not duplicate bubbles');
}

async function testDelayedReplyWhileViewingAnotherSession() {
  let resolveChat;
  const harness = createHarness({
    onChat: () => new Promise((resolve) => { resolveChat = resolve; }),
    onHistory: async () => ({ items: [] }),
  });

  const pending = harness.evaluate("state.personaId='belfast'; state.modelId='sonnet'; sendChat('other session', snapshotSession())");
  await harness.evaluate("state.personaId='enterprise'; loadHistory()");

  resolveChat({ reply: { bubbles: [{ text: 'belfast only' }], model_label: 'Sonnet' } });
  await harness.flushAllTimers();
  await pending;

  const stats = harness.counts();
  assert.equal(stats.userRows, 0, 'unrelated session does not receive prior user bubble');
  assert.equal(stats.assistantRows, 0, 'unrelated session does not receive delayed reply');
}

async function main() {
  const cases = [
    ['normal single-turn send', testNormalSingleTurnSend],
    ['switch session renders target history', testSwitchSessionRendersTargetHistory],
    ['delayed reply after switch away and back with history populated', testDelayedReplyAfterSwitchAwayAndBackWithHistoryPopulated],
    ['delayed reply after early switch back before history has assistant', testDelayedReplyAfterEarlySwitchBackBeforeHistoryHasAssistant],
    ['switch away and back during bubble animation', testSwitchAwayAndBackDuringBubbleAnimation],
    ['delayed reply while viewing another session', testDelayedReplyWhileViewingAnotherSession],
  ];

  let failed = 0;
  for (const [name, fn] of cases) {
    try {
      await fn();
      console.log(`PASS ${name}`);
    } catch (error) {
      failed += 1;
      console.error(`FAIL ${name}: ${error.message}`);
    }
  }
  console.log(`Summary: ${cases.length - failed}/${cases.length} passed`);
  if (failed > 0) process.exitCode = 1;
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
