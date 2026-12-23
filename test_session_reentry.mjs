import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const listeners = [];
const event = () => ({ addListener() {}, removeListener() {} });
const sent = [];
const fetchedBodies = [];
let nextCreatedId = 10;
let simulateRedirectToHome = false;
let mockAssistantBlocksCount = 2;
let mockUserTurnsCount = 2;
let mockSessionErrorDetected = false;
const reloadUrls = [];
const promptDeliveries = [];
let blankUntilReloadUrl = '';
let historyVisibleOnFirstProbe = false;

const tabs = [
  {
    id: 1,
    windowId: 1,
    url: 'https://vertexaisearch.cloud.google.com/u/0/home/cid/org1',
    title: 'Gemini Enterprise',
    status: 'complete',
    active: false
  }
];

const chrome = {
  storage: {
    local: {
      get: async () => ({
        enabled: true,
        autoSpawnTabs: true,
        maxParallelTabs: 4,
        manualTabIds: [],
        manualSessionIds: []
      }),
      set: async () => {}
    },
    session: { get: async () => ({}), set: async () => {} }
  },
  action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
  alarms: { create: async () => {}, onAlarm: event() },
  runtime: { onInstalled: event(), onStartup: event(), onMessage: event(), onConnect: event() },
  tabs: {
    query: async () => tabs.slice(),
    get: async (id) => tabs.find((t) => t.id === id) || null,
    update: async (id, patch) => {
      const t = tabs.find((item) => item.id === id);
      if (t && patch.url) {
        t.url = simulateRedirectToHome
          ? 'https://vertexaisearch.cloud.google.com/u/0/home/cid/org1'
          : patch.url;
        t.title = simulateRedirectToHome ? 'Home' : 'Session Re-entered';
        queueMicrotask(() =>
          listeners.slice().forEach((fn) => fn(id, { status: 'complete' }, t))
        );
      }
      return t;
    },
    create: async (opts) => {
      const created = {
        id: ++nextCreatedId,
        windowId: opts.windowId || 1,
        url: opts.url,
        title: 'Spawned Session',
        status: 'complete',
        active: false
      };
      tabs.push(created);
      queueMicrotask(() =>
        listeners.slice().forEach((fn) => fn(created.id, { status: 'complete' }, created))
      );
      return created;
    },
    sendMessage: async (tabId, msg) => {
      const t = tabs.find((item) => item.id === tabId);
      if (msg.type === 'GEB_GET_VISIBILITY') {
        return { ok: true, driverVersion: '2.8.14', visibilityState: 'hidden' };
      }
      if (msg.type === 'GEB_DIAGNOSE_PAGE') {
        assert.equal(msg.readinessOnly, true);
        const blank = t?.url === blankUntilReloadUrl && !historyVisibleOnFirstProbe;
        if (t?.url === blankUntilReloadUrl) historyVisibleOnFirstProbe = false;
        return {
          ok: true,
          driverVersion: '2.8.14',
          url: t ? t.url : '',
          title: t ? t.title : '',
          inputFound: !blank,
          assistantBlocksCount: blank ? 0 : mockAssistantBlocksCount,
          userTurnsCount: blank ? 0 : mockUserTurnsCount,
          sessionErrorDetected: mockSessionErrorDetected,
          activeModel: '4 Carbon'
        };
      }
      if (msg.type === 'GEB_EXECUTE_PROMPT') {
        promptDeliveries.push({ requestId: msg.request_id, blank: t?.url === blankUntilReloadUrl });
      }
      return { ok: true };
    },
    reload: async (id) => {
      const t = tabs.find((item) => item.id === id);
      reloadUrls.push(t.url);
      if (t.url === blankUntilReloadUrl) blankUntilReloadUrl = '';
      queueMicrotask(() =>
        listeners.slice().forEach((fn) => fn(id, { status: 'complete' }, t))
      );
    },
    onUpdated: {
      addListener: (f) => listeners.push(f),
      removeListener: (f) => {
        const idx = listeners.indexOf(f);
        if (idx >= 0) listeners.splice(idx, 1);
      }
    },
    onRemoved: event(),
    onActivated: event()
  },
  scripting: { executeScript: async () => {} }
};

const mockFetch = async (_url, init) => {
  fetchedBodies.push(JSON.parse(init.body));
  return { ok: true };
};

const ctx = vm.createContext({
  chrome,
  console,
  URL,
  fetch: mockFetch,
  navigator: { userAgent: 'MockChrome/130' },
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  WebSocket: Object.assign(
    function MockWS() {
      this.readyState = 1;
      this.send = (val) => sent.push(JSON.parse(val));
      this.close = () => {};
      this.addEventListener = () => {};
    },
    { OPEN: 1, CONNECTING: 0 }
  )
});

vm.runInContext(fs.readFileSync('background.js', 'utf8'), ctx);
await new Promise((r) => setImmediate(r));
vm.runInContext(
  'socketRuntime.ws = { readyState: 1, send: (val) => sent.push(JSON.parse(val)) }',
  Object.assign(ctx, { sent })
);

// 1) Capabilities advertise open_session
await ctx.reportTabStatusToBackend();
const statusMsg = sent.find((m) => m.type === 'tab_status');
assert.ok(statusMsg && statusMsg.capabilities.includes('open_session'), 'capabilities must include open_session');

// 2) open_session succeeds when URL retains target session ID and composer input is ready
sent.length = 0;
const targetUrl = 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-target-42';
await ctx.handleBackendCommand({
  type: 'open_session',
  open_id: 'op-ok-1',
  tab_id: 1,
  session_url: targetUrl
});
const okRes = sent.find((m) => m.type === 'open_session_result' && m.open_id === 'op-ok-1');
assert.equal(okRes.ok, true);
assert.equal(okRes.tab_url, targetUrl);
assert.equal(okRes.active_model, '4 Carbon');
assert.deepEqual(reloadUrls, [], 'a healthy history opens without a reload');

const normalProbe = chrome.tabs.sendMessage;
let slowChecks = 0;
chrome.tabs.sendMessage = async (id, msg) => {
  if (msg.type === 'GEB_DIAGNOSE_PAGE' && ++slowChecks <= 2) {
    await new Promise(resolve => setTimeout(resolve, 2200));
  }
  return normalProbe(id, msg);
};
const slow = await ctx.waitForSessionPageReady(1, 'vsid-target-42', 24000, { requireHistory: true });
chrome.tabs.sendMessage = normalProbe;
assert.equal(slow.history_verified, true);
assert.equal(slowChecks, 2);
assert.deepEqual(reloadUrls, []);

// An unhydrated shell has an input but no messages. Preserve its URL for inspection.
sent.length = 0;
mockAssistantBlocksCount = 0;
mockUserTurnsCount = 0;
const emptySessionUrl = 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-empty-shell-88';
await ctx.handleBackendCommand({
  type: 'open_session',
  open_id: 'op-empty-shell-1',
  tab_id: 1,
  timeout_ms: 4200,
  session_url: emptySessionUrl
});
const emptyRes = sent.find((m) => m.type === 'open_session_result' && m.open_id === 'op-empty-shell-1');
assert.equal(emptyRes.ok, false);
assert.equal(emptyRes.empty_history, true);
assert.match(emptyRes.error, /未加载出任何历史对话记录/);
assert.deepEqual(reloadUrls, [emptySessionUrl], 'a persistently empty session is reloaded once');
assert.equal(emptyRes.tab_url, emptySessionUrl);
assert.equal(tabs[0].url, emptySessionUrl);
mockAssistantBlocksCount = 2;
mockUserTurnsCount = 2;

// 2c) open_session aligns /u/0 archived URL with live /u/1 workspace tab sharing the same cid
sent.length = 0;
tabs[0].url = 'https://vertexaisearch.cloud.google.com/u/1/home/cid/org1';
await ctx.handleBackendCommand({
  type: 'open_session',
  open_id: 'op-align-u1',
  tab_id: 1,
  session_url: 'https://vertexaisearch.cloud.google.com/u/0/home/cid/org1/r/session/vsid-u1-aligned'
});
const alignedRes = sent.find((m) => m.type === 'open_session_result' && m.open_id === 'op-align-u1');
assert.equal(alignedRes.ok, true);
assert.equal(
  alignedRes.tab_url,
  'https://vertexaisearch.cloud.google.com/u/1/home/cid/org1/r/session/vsid-u1-aligned'
);

// 3) open_session detects redirect back to blank /home and reports ok: false
sent.length = 0;
simulateRedirectToHome = true;
await ctx.handleBackendCommand({
  type: 'open_session',
  open_id: 'op-redir-2',
  tab_id: 1,
  session_url: 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-expired-99'
});
const redirRes = sent.find((m) => m.type === 'open_session_result' && m.open_id === 'op-redir-2');
assert.equal(redirRes.ok, false);
assert.match(redirRes.error, /重定向/);
simulateRedirectToHome = false;

// 4) spawn_tab with preserve_session_url=true preserves /r/session/<id>
sent.length = 0;
const directArchiveUrl = 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-spawn-77';
await ctx.handleBackendCommand({
  type: 'spawn_tab',
  spawn_id: 'sp-preserve-1',
  base_url: directArchiveUrl,
  preserve_session_url: true
});
const spawnRes = sent.find((m) => m.type === 'spawn_tab_result' && m.spawn_id === 'sp-preserve-1');
assert.equal(spawnRes.ok, true);
assert.equal(spawnRes.tab.tab_url, directArchiveUrl);
assert.equal(spawnRes.tab.session_restored, true);

// A spawned archive with no messages remains on the archived URL and reports failure.
sent.length = 0;
mockAssistantBlocksCount = 0;
mockUserTurnsCount = 0;
ctx.__GEB_SPAWN_PROBE_TIMEOUT_MS__ = 550;
await ctx.handleBackendCommand({
  type: 'spawn_tab',
  spawn_id: 'sp-preserve-empty',
  base_url: 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-spawn-empty-99',
  preserve_session_url: true
});
const spawnEmptyRes = sent.find((m) => m.type === 'spawn_tab_result' && m.spawn_id === 'sp-preserve-empty');
assert.equal(spawnEmptyRes.ok, false);
assert.equal(tabs.at(-1).url, 'https://vertexaisearch.cloud.google.com/u/0/app/cid1/r/session/vsid-spawn-empty-99');
mockAssistantBlocksCount = 2;
mockUserTurnsCount = 2;
delete ctx.__GEB_SPAWN_PROBE_TIMEOUT_MS__;

// 5) deliverResultToBackend forwards tab_url and tab_title in HTTP callback body
await ctx.deliverResultToBackend({
  type: 'request_complete',
  request_id: 'req-large-1',
  tab_id: 1,
  tab_url: targetUrl,
  tab_title: 'Session Title 42',
  reply: 'x'.repeat(30000)
});
assert.equal(fetchedBodies.length, 1);
assert.equal(fetchedBodies[0].tab_url, targetUrl);
assert.equal(fetchedBodies[0].tab_title, 'Session Title 42');

// A responsive extension can sit on a completely blank Gemini document. Only a
// reload of this exact session restores the composer and messages in this fixture.
reloadUrls.length = 0;
blankUntilReloadUrl = targetUrl;
historyVisibleOnFirstProbe = true; // the first render vanishes during the stability check
await ctx.handleBackendCommand({ type: 'open_session', open_id: 'blank-open', tab_id: 1, session_url: targetUrl });
const reopened = sent.find(m => m.open_id === 'blank-open');
assert.equal(reopened.ok, true);
assert.equal(reopened.tab_url, targetUrl);
assert.deepEqual(reloadUrls, [targetUrl], 'a transient first render cannot certify a blank session');

blankUntilReloadUrl = targetUrl;
await ctx.handleBackendCommand({
  type: 'execute_prompt', request_id: 'blank-followup', tab_id: 1, reset_chat: false,
  expected_session_id: 'vsid-target-42', require_existing_history: true, prompt: 'follow-up'
});
assert.deepEqual(reloadUrls, [targetUrl, targetUrl]);
assert.deepEqual(promptDeliveries, [{ requestId: 'blank-followup', blank: false }], 'only dispatch after the bound session is visible');

const blankSpawnUrl = directArchiveUrl.replace('vsid-spawn-77', 'vsid-blank-spawn');
blankUntilReloadUrl = blankSpawnUrl;
await ctx.handleBackendCommand({
  type: 'spawn_tab', spawn_id: 'blank-spawn', base_url: blankSpawnUrl, preserve_session_url: true
});
const reloadedSpawn = sent.find(m => m.spawn_id === 'blank-spawn');
assert.equal(reloadedSpawn.tab.session_restored, true);
assert.equal(reloadedSpawn.tab.tab_url, blankSpawnUrl);
assert.deepEqual(reloadUrls, [targetUrl, targetUrl, blankSpawnUrl]);

// 6) Hidden background session tab with unhydrated composer input (`inputFound: false`)
//    is woken via `chrome.tabs.update(id, { active: true })` BEFORE needing a reload.
await ctx.deliverResultToBackend({ type: 'request_complete', request_id: 'blank-followup', tab_id: 1, reply: 'done' });
reloadUrls.length = 0;
promptDeliveries.length = 0;
const throttledBgUrl = 'https://vertexaisearch.cloud.google.com/u/1/home/cid/org1/r/session/vsid-bg-throttled-55';
tabs[0].url = throttledBgUrl;
tabs[0].active = false;
let wokeBgTab = false;
const origUpdate = chrome.tabs.update;
chrome.tabs.update = async (id, patch) => {
  if (id === 1 && patch && patch.active === true) {
    wokeBgTab = true;
    blankUntilReloadUrl = '';
  }
  return origUpdate(id, patch);
};
blankUntilReloadUrl = throttledBgUrl;
await ctx.handleBackendCommand({
  type: 'execute_prompt',
  request_id: 'bg-wake-before-reload',
  tab_id: 1,
  reset_chat: false,
  expected_session_id: 'vsid-bg-throttled-55',
  require_existing_history: true,
  prompt: 'wake me cleanly'
});
chrome.tabs.update = origUpdate;
assert.equal(wokeBgTab, true, 'hidden tab missing composer input must be briefly woken for hydration');
assert.deepEqual(reloadUrls, [], 'waking the throttled tab hydrates input without forcing reload');
assert.deepEqual(promptDeliveries, [{ requestId: 'bg-wake-before-reload', blank: false }]);

await ctx.deliverResultToBackend({type:'request_complete', request_id:'bg-wake-before-reload',
  tab_id:1, tab_url:throttledBgUrl, reply:'done'});
const oldSend = chrome.tabs.sendMessage;
let safe = true;
chrome.tabs.sendMessage = async (id, msg) => msg.type === 'GEB_IDLE_SAFE'
  ? {safe, url:tabs[0].url} : oldSend(id, msg);
await ctx.cleanOneIdleTab();
assert.equal(reloadUrls.length, 0);
vm.runInContext('idleCandidates.get(1).at -= 601000', ctx);
tabs[0].active = true;
await ctx.cleanOneIdleTab();
tabs[0].active = false;
safe = false;
await ctx.cleanOneIdleTab();
assert.equal(reloadUrls.length, 0, 'foreground or unsafe documents are preserved');
safe = true;
let release;
const reload = chrome.tabs.reload;
chrome.tabs.reload = async id => {
  await new Promise(resolve => { release = resolve; });
  await reload(id);
};
const cleaning = ctx.cleanOneIdleTab();
await new Promise(r => setImmediate(r));
assert.ok(release);
const snapshot = await ctx.buildReportedTabsSnapshot({managedTabs:[{...tabs[0], status:'loading', url:'about:blank'}]});
assert.equal(snapshot[0].tab_url, throttledBgUrl);
assert.equal(snapshot[0].ready, true);
const follow = ctx.handleBackendCommand({type:'execute_prompt', request_id:'idle-follow',
  tab_id:1, expected_session_id:'vsid-bg-throttled-55', require_existing_history:true, prompt:'continue'});
await new Promise(r => setImmediate(r));
assert.equal(promptDeliveries.length, 1);
release();
await Promise.all([cleaning, follow]);
assert.equal(tabs[0].id, 1);
assert.deepEqual(reloadUrls, [throttledBgUrl]);
assert.equal(promptDeliveries.at(-1).requestId, 'idle-follow');
await ctx.deliverResultToBackend({type:'request_complete',request_id:'idle-follow',tab_id:1,
  tab_url:throttledBgUrl,reply:'done'});
vm.runInContext('idleCandidates.get(1).at -= 601000', ctx);
chrome.tabs.reload = async id => {
  tabs[0].url = throttledBgUrl.split('/r/session')[0];
  await reload(id);
};
await ctx.cleanOneIdleTab();
assert.equal(tabs[0].url, throttledBgUrl, 'recover original URL after an unexpected homepage redirect');
assert.equal(vm.runInContext('unverifiedIdleSessions.size', ctx), 0);
await ctx.cleanOneIdleTab();
assert.equal(reloadUrls.length, 2, 'at most one cleanup per idle period');
tabs[0].active = true;
assert.ok(await ctx.resetTabChatWithFallback(tabs[0]));
assert.equal(tabs[0].url, throttledBgUrl.split('/r/session')[0]);
assert.equal(tabs[0].id, 1);
console.log('PASS: idle reload, preserved binding, concurrent follow-up and foreground reset');
console.log('PASS: session navigation, blank-page reload, verified follow-up dispatch, archive spawn and callback forwarding');
process.exit(0);
