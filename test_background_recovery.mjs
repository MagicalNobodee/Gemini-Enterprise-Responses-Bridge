import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import fs from 'node:fs';
import vm from 'node:vm';

const listeners = [];
const event = () => ({addListener() {}, removeListener() {}});
let receiver = true, injectWorks = true, reloadWorks = true;
let injections = 0, reloads = 0;
const sent = [];
const tabs = [{id: 1, url: 'https://vertexaisearch.cloud.google.com/u/1/home', status: 'complete'}];
const chrome = {
  storage: {
    local: {get: async () => ({enabled: false, preferredTabId: 1}), set: async () => {}},
    session: {get: async () => ({}), set: async () => {}}
  },
  action: {setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}},
  alarms: {create: async () => {}, onAlarm: event()},
  runtime: {onInstalled: event(), onStartup: event(), onMessage: event(), onConnect: event()},
  tabs: {
    query: async () => tabs, get: async id => tabs.find(t => t.id === id), update: async () => {},
    sendMessage: async () => { if (!receiver) throw new Error('Receiving end does not exist.'); return {ok:true, driverVersion:'2.8.14'}; },
    reload: async id => {reloads++; receiver = reloadWorks; queueMicrotask(() => listeners.slice().forEach(f => f(id, {status:'complete'}, tabs[0])));},
    onUpdated: {addListener: f => listeners.push(f), removeListener: f => listeners.splice(listeners.indexOf(f), 1)},
    onRemoved: event(), onActivated: event()
  },
  scripting: {executeScript: async () => {injections++; if (!injectWorks) throw new Error('Frame showing error page'); receiver = true;}}
};
const ctx = vm.createContext({chrome, console, URL, navigator:{userAgent:'test'}, setTimeout, clearTimeout, setInterval, clearInterval, WebSocket:{OPEN:1, CONNECTING:0}});
vm.runInContext(fs.readFileSync('background.js','utf8'), ctx);
await new Promise(r => setImmediate(r));
listeners.length = 0;
{
  const stalled = {...tabs[0], id: 88};
  const healthy = {...tabs[0], id: 89};
  const normal = chrome.scripting.executeScript;
  const send = chrome.tabs.sendMessage;
  const calls = [];
  let release;
  chrome.scripting.executeScript = ({world}) => {
    calls.push(world);
    return new Promise(resolve => {release = resolve;});
  };
  chrome.tabs.sendMessage = async id => {
    if (id === stalled.id) throw new Error('Receiving end does not exist.');
    return send();
  };
  ctx.setTimeout = (f, ms) => setTimeout(f, Math.min(ms, 25));
  const snap = () => ctx.buildReportedTabsSnapshot({managedTabs:[stalled, healthy]});
  const result = await Promise.race([Promise.all([snap(), snap()]), new Promise((_, reject) =>
    setTimeout(() => reject(new Error('one stalled injection blocked both tabs')), 350))]);
  for (const rows of result) assert.deepEqual(Array.from(rows, row => row.ready), [false,true]);
  release();
  await new Promise(r => setImmediate(r));
  assert.deepEqual(calls, ['ISOLATED'], 'no duplicate injection or late MAIN script');
  chrome.scripting.executeScript = normal;
  chrome.tabs.sendMessage = send;
  ctx.setTimeout = setTimeout;
  console.log('PASS: stalled injection isolated from responsive tab');
}
await ctx.ensureTabBridgeReady(1);
assert.equal(injections, 0, 'healthy page must not reset its driver');
receiver=false;
await ctx.ensureTabBridgeReady(1);
assert.equal(reloads, 0, 'lost receiver can be reinjected without reload');
receiver=false; injectWorks=false;
await ctx.ensureTabBridgeReady(1);
assert.equal(reloads, 1, 'network error page gets one reload');
receiver=false; reloadWorks=false;
await assert.rejects(ctx.ensureTabBridgeReady(1), /Receiving end/);
assert.equal(reloads, 2, 'persistent outage has bounded recovery');
assert.equal(await ctx.findTargetVertexTab(99), null, 'missing assigned tab must not route into another session');
vm.runInContext('socketRuntime.ws = {readyState:1, send: value => sent.push(JSON.parse(value))}', Object.assign(ctx, {sent}));
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'failed-page', tab_id:1, prompt:'hello'});
assert.equal(sent.filter(e => e.type === 'request_error').length, 1, 'preparation errors reach the caller');
assert.match(sent.find(e => e.type === 'request_error').error, /Receiving end/);
assert.equal(sent.find(e => e.type === 'tab_status').tabs[0].ready, false, 'a URL alone cannot prove readiness');
receiver = true;
assert.equal((await ctx.buildReportedTabsSnapshot())[0].ready, true, 'a recovered receiver returns to the pool');
console.log('PASS: healthy page, reinjection, reload recovery, bounded failure, session isolation, error delivery');

await ctx.handleBackendCommand({type:'execute_prompt_chunk', request_id:'missing-chunk', chunk_index:0, total_chunks:2, data:'only half'});
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'missing-chunk', tab_id:1, chunked:true, total_chunks:2});
assert.match(sent.find(e => e.type === 'request_error' && e.request_id === 'missing-chunk').error, /分段/);
console.log('PASS: incomplete input chunks fail before page submission');

const pageMessages = [];
chrome.tabs.sendMessage = async (tabId, message) => {
  pageMessages.push({tabId, ...message});
  return {ok:true, driverVersion:'2.8.14'};
};
let continuePreparation;
const realPrepare = ctx.prepareTabForBackgroundExecution;
ctx.prepareTabForBackgroundExecution = (tab) => new Promise(resolve => {
  continuePreparation = () => resolve(tab);
});
const waiting = ctx.handleBackendCommand({type:'execute_prompt', request_id:'cancel-during-prepare', tab_id:1, prompt:'hello'});
await new Promise(resolve => setImmediate(resolve));
assert.ok(continuePreparation);
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'cancel-during-prepare', tab_id:1, prompt:'hello'});
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'other-request', tab_id:1, prompt:'different'});
assert.match(sent.find(e => e.type === 'request_error' && e.request_id === 'other-request').error, /上一项请求/);
assert.equal(sent.filter(e => e.type === 'request_ack' && e.request_id === 'cancel-during-prepare').length, 1);
await ctx.handleBackendCommand({type:'cancel_request', request_id:'cancel-during-prepare', tab_id:99});
continuePreparation();
await waiting;
assert.ok(!pageMessages.some(e => e.type === 'GEB_EXECUTE_PROMPT' && e.request_id === 'cancel-during-prepare'));
assert.equal(pageMessages.find(e => e.type === 'GEB_CANCEL_REQUEST').tabId, 1);
ctx.prepareTabForBackgroundExecution = realPrepare;
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'after-cancel', tab_id:1, prompt:'new'});
assert.ok(pageMessages.some(e => e.type === 'GEB_EXECUTE_PROMPT' && e.request_id === 'after-cancel'));
console.log('PASS: a preparing request reserves its tab, cancellation prevents late submission and releases the tab');

// Simulate the exact 01a1f44d race: cancel_request and immediate retry arrive concurrently
// while GEB_CANCEL_REQUEST takes 60ms to settle in the page.
await ctx.deliverResultToBackend({type:'request_complete', request_id:'after-cancel', tab_id:1, reply:'ok'});
sent.length = 0;
pageMessages.length = 0;
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'timed-out-req', tab_id:1, prompt:'slow'});
assert.ok(pageMessages.some(e => e.type === 'GEB_EXECUTE_PROMPT' && e.request_id === 'timed-out-req'));
chrome.tabs.sendMessage = async (tabId, message) => {
  pageMessages.push({tabId, ...message});
  if (message.type === 'GEB_CANCEL_REQUEST') {
    await new Promise(r => setTimeout(r, 60));
    return {cancelled: true, settled: true};
  }
  return {ok: true, driverVersion: '2.8.14'};
};
const cancelPromise = ctx.handleBackendCommand({
  type: 'cancel_request',
  cancel_id: 'c-1',
  request_id: 'timed-out-req',
  tab_id: 1
});
// Retry arrives 1ms later BEFORE GEB_CANCEL_REQUEST finishes!
await new Promise(r => setTimeout(r, 1));
const retryPromise = ctx.handleBackendCommand({
  type: 'execute_prompt',
  request_id: 'immediate-retry-req',
  tab_id: 1,
  prompt: 'retry prompt'
});
await Promise.all([cancelPromise, retryPromise]);
assert.ok(!sent.some(e => e.type === 'request_error' && e.request_id === 'immediate-retry-req'), 'concurrent retry after cancel must NOT fail with busy tab error');
assert.ok(sent.some(e => e.type === 'cancel_request_ack' && e.cancel_id === 'c-1' && e.ok === true), 'cancel_request_ack must be emitted');
const cancelIdx = pageMessages.findIndex(e => e.type === 'GEB_CANCEL_REQUEST' && e.request_id === 'timed-out-req');
const retryIdx = pageMessages.findIndex(e => e.type === 'GEB_EXECUTE_PROMPT' && e.request_id === 'immediate-retry-req');
assert.ok(cancelIdx >= 0 && retryIdx > cancelIdx, 'retry prompt must wait until page cancel barrier settles');
console.log('PASS: concurrent cancel_request + immediate retry serializes cleanly without residual busy error');

await ctx.deliverResultToBackend({type:'request_complete', request_id:'immediate-retry-req', tab_id:1, reply:'ok'});
injectWorks = true;
let executeAttempts = 0;
const receivedChunkIndices = [];
chrome.tabs.sendMessage = async (tabId, message) => {
  assert.equal(tabId, 1);
  if (message.type === 'GEB_EXECUTE_PROMPT' && ++executeAttempts === 1) {
    receiver = false;
    throw new Error('Could not establish connection. Receiving end does not exist.');
  }
  if (!receiver) throw new Error('Receiving end does not exist.');
  if (message.type === 'GEB_PROMPT_CHUNK') receivedChunkIndices.push(message.chunk_index);
  return {ok:true, driverVersion:'2.8.14'};
};
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'receiver-lost', tab_id:1, prompt:'x'.repeat(25000)});
assert.equal(executeAttempts, 2);
assert.deepEqual(receivedChunkIndices, [0, 1, 0, 1], 'the replacement receiver needs all chunks');
assert.ok(!sent.some(e => e.type === 'request_error' && e.request_id === 'receiver-lost'));
await ctx.deliverResultToBackend({type:'request_complete', request_id:'receiver-lost', tab_id:1, reply:'ok'});

executeAttempts = 0;
chrome.tabs.sendMessage = async (_, message) => {
  if (message.type === 'GEB_EXECUTE_PROMPT') {
    executeAttempts++;
    throw new Error('The message port closed before a response was received.');
  }
  return {ok:true, driverVersion:'2.8.14'};
};
await ctx.handleBackendCommand({type:'execute_prompt', request_id:'delivery-unknown', tab_id:1, prompt:'hello'});
assert.equal(executeAttempts, 1, 'an ambiguous delivery must not be sent twice');
assert.match(sent.find(e => e.type === 'request_error' && e.request_id === 'delivery-unknown').error, /message port closed/);
console.log('PASS: missing receiver during dispatch is recovered once; ambiguous delivery is never replayed');

// Duplicate unpacked extension detection: cleans up in-page UI, sets DUP badge, closes WS without reconnect, and invokes uninstallSelf
{
  let uninstalledSelf = false;
  let badgeText = '';
  let wsClosed = false;
  const dupTabMsgs = [];
  chrome.runtime.id = 'nohbjjjhackdpmccbhedacgpnkpcjeib';
  chrome.management = {
    uninstallSelf: async (opts) => {
      assert.equal(opts.showConfirmDialog, false);
      uninstalledSelf = true;
    }
  };
  chrome.action.setBadgeText = async ({text}) => { badgeText = text; };
  chrome.tabs.sendMessage = async (tabId, msg) => {
    dupTabMsgs.push({tabId, ...msg});
    return {ok: true, driverVersion: '2.8.14'};
  };
  vm.runInContext('socketRuntime.ws = {readyState:1, send: () => {}, close: () => { wsClosed = true; }}', Object.assign(ctx, {wsClosed: false}));
  await ctx.handleBackendCommand({
    type: 'duplicate_extension_detected',
    primary_client_id: 'ext-primary',
    primary_extension_id: 'eafnfpajjmbhofphbdmbnoaddllhkbfd'
  });
  assert.equal(uninstalledSelf, true, 'duplicate extension must invoke chrome.management.uninstallSelf');
  assert.equal(badgeText, 'DUP', 'fallback badge must show DUP');
  assert.ok(dupTabMsgs.some(m => m.type === 'GEB_REMOVE_TAKEOVER_INDICATOR' && m.extension_id === 'nohbjjjhackdpmccbhedacgpnkpcjeib'));
  sent.length = 0;
  await ctx.reportTabStatusToBackend();
  assert.equal(sent.length, 0, 'standby duplicate must not report tabs back to backend');
  console.log('PASS: duplicate extension cleans up indicator, enters standby, and invokes uninstallSelf');
}

// Stale driver version on SW wake auto-reinjects ISOLATED before MAIN and restores ready pool without reload;
// post-reload hydration lag settles cleanly instead of failing with Gemini 工作页驱动未就绪.
{
  vm.runInContext('duplicateStandby = false; verifiedTabBridges.clear();', ctx);
  chrome.storage.session.get = async () => ({});
  let mockDriverVersion = '2.8.8';
  const injectedOrder = [];
  let wakeUpdates = 0;
  tabs[0].active = false;
  tabs[0].windowId = 10;
  chrome.scripting.executeScript = async ({world, files}) => {
    injectedOrder.push(`${world}:${files[0]}`);
    if (world === 'MAIN') mockDriverVersion = '2.8.14';
  };
  chrome.tabs.sendMessage = async (_tabId, msg) => {
    if (msg.type === 'GEB_GET_VISIBILITY') {
      assert.equal(msg.expectedDriverVersion, '2.8.14');
      return {ok: true, driverVersion: mockDriverVersion};
    }
    return {ok: true, driverVersion: mockDriverVersion};
  };
  const snapAfterWake = await ctx.buildReportedTabsSnapshot();
  assert.equal(snapAfterWake[0].ready, true, 'idle tab with stale driver version must auto-reinject on snapshot');
  assert.deepEqual(
    injectedOrder,
    ['ISOLATED:content-bridge.js', 'MAIN:page-driver.js'],
    'content-bridge.js must be injected before page-driver.js so driver_ready is never missed'
  );

  // Simulate post-reload background hydration lag where first probe returns undefined driverVersion until woken
  vm.runInContext('verifiedTabBridges.clear();', ctx);
  let probes = 0;
  chrome.scripting.executeScript = async () => {};
  chrome.tabs.update = async (_id, props) => {
    if (props && props.active) wakeUpdates += 1;
  };
  chrome.tabs.sendMessage = async (_tabId, msg) => {
    if (msg.type === 'GEB_GET_VISIBILITY') {
      probes += 1;
      if (probes < 3) {
        return {ok: true, driverVersion: undefined};
      }
      return {ok: true, driverVersion: '2.8.14'};
    }
    return {ok: true, driverVersion: '2.8.14'};
  };
  await ctx.ensureTabBridgeReady(1);
  assert.equal(probes, 3, 'post-inject hydration settle retries before resorting to full tab reload');
  assert.ok(wakeUpdates >= 1, 'hidden tab is briefly woken during readiness settle');
  console.log('PASS: SW wake stale-driver auto-reinjection, ISOLATED->MAIN order, and background readiness settle');
}

const settle = () => new Promise(resolve => setImmediate(resolve));
async function createWorker() {
  let now = 100000, timerId = 0, runtimeReloads = 0;
  const timers = new Map();
  const sockets = [];
  const page = [];
  const callbacks = [];
  let onMessage, onTabUpdate;
  class FakeSocket {
    static OPEN = 1;
    constructor(url) {
      this.url = new URL(url);
      this.frames = [];
      this.listeners = {};
      this.readyState = 0;
      sockets.push(this);
    }
    addEventListener(type, handler) { this.listeners[type] = handler; }
    send(json) { this.frames.push(JSON.parse(json)); }
    open() { this.readyState = 1; this.listeners.open(); }
    receive(msg) { this.listeners.message({data: JSON.stringify(msg)}); }
    close() { this.readyState = 3; this.listeners.close(); }
  }
  const background = vm.createContext({
    console, URL, navigator: {userAgent: 'test'}, WebSocket: FakeSocket, crypto: webcrypto,
    Date: class extends Date { static now() { return now; } },
    setTimeout: (fn, delay) => { timers.set(++timerId, {fn, at: now + delay}); return timerId; },
    clearTimeout: id => timers.delete(id), setInterval: () => 1, clearInterval: () => {},
    fetch: async (_url, init) => { callbacks.push(JSON.parse(init.body)); return {ok: true}; },
    chrome: {
      ...chrome,
      storage: {...chrome.storage, local: {get: async () => ({enabled: true, clientId: 'ext-test'}), set: async () => {}}},
      runtime: {...chrome.runtime, reload: () => { runtimeReloads += 1; }, onMessage: {addListener: fn => { onMessage = fn; }}},
      tabs: {...chrome.tabs, onUpdated: {addListener: fn => { onTabUpdate = fn; }},
        sendMessage: async (tabId, msg) => { page.push({tabId, ...msg}); return {ok: true}; }}
    }
  });
  vm.runInContext(fs.readFileSync('background.js', 'utf8'), background);
  background.reportTabStatusToBackend = async () => {};
  background.broadcastTabTakeoverStates = async () => {};
  background.findTargetVertexTab = async id => ({id});
  background.prepareTabForBackgroundExecution = async tab => tab;
  background.ensureTabBridgeReady = async () => {};
  await settle();
  async function advance(ms) {
    const end = now + ms;
    while (true) {
      const next = [...timers].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      const [id, {fn, at}] = next;
      now = at;
      timers.delete(id);
      fn();
      await settle();
    }
    now = end;
  }
  const driver = (type, requestId, fields = {}, tabId = 1) => new Promise(resolve => {
    onMessage({type: 'GEB_DRIVER_EVENT', payload: {type, request_id: requestId, ...fields}}, {tab: {id: tabId}}, resolve);
  });
  return {background, sockets, page, callbacks, advance, driver, onTabUpdate, get reloads() { return runtimeReloads; }};
}

const welcome = (ws, ids) => ws.receive({type: 'welcome', resume_request_ids: ids});
const execute = (ws, id, tabId = 1) => ws.receive({type: 'execute_prompt', request_id: id, tab_id: tabId, prompt: 'test'});
const ack = (ws, id, seq) => ws.receive({type: 'request_event_ack', request_id: id, request_event_seq: seq});
const results = (ws, id) => ws.frames.filter(frame => frame.request_id === id && frame.request_event_seq !== undefined);

{
  const worker = await createWorker();
  const [ws] = worker.sockets;
  ws.open();
  welcome(ws, []);
  execute(ws, 'discard', 1);
  execute(ws, 'unrelated', 2);
  await settle();
  const losses = () => ws.frames.filter(f => f.type === 'request_lost');
  worker.onTabUpdate(1, {discarded:true}, {});
  await worker.driver('request_progress', 'discard', {submitted:true});
  worker.onTabUpdate(1, {status:'loading'}, {});
  assert.equal(losses().length, 0);
  worker.onTabUpdate(1, {discarded:true}, {});
  worker.onTabUpdate(1, {discarded:true}, {});
  assert.deepEqual(losses().map(f => f.request_id), ['discard']);
  await worker.driver('request_complete', 'unrelated', {reply:'safe'}, 2);
  worker.onTabUpdate(2, {discarded:true}, {});
  assert.equal(losses().length, 1);
  assert.equal(results(ws, 'unrelated').at(-1).reply, 'safe');
}

{
  const worker = await createWorker();
  const [first] = worker.sockets;
  first.open();
  welcome(first, []);
  execute(first, 'replay');
  execute(first, 'missing-on-server', 2);
  await settle();
  await worker.driver('request_progress', 'replay', {submitted: true});
  await worker.driver('stream_chunk', 'replay', {delta: 'first'});
  ack(first, 'replay', 1);
  first.close();
  await worker.driver('request_progress', 'replay', {submitted: true});
  await worker.driver('stream_chunk', 'replay', {delta: 'second'});
  await worker.driver('request_complete', 'replay', {reply: 'firstsecond'});
  assert.equal(worker.page.filter(frame => frame.type === 'GEB_CANCEL_REQUEST').length, 0);
  await worker.advance(800);
  const [, second] = worker.sockets;
  assert.equal(first.url.searchParams.get('client_id'), second.url.searchParams.get('client_id'));
  const workerId = first.url.searchParams.get('worker_id');
  assert.ok(workerId);
  assert.equal(second.url.searchParams.get('worker_id'), workerId);
  second.open();
  ack(first, 'replay', 2);
  second.receive({type: 'request_event_ack', request_id: 'replay', request_event_seq: 99});
  assert.deepEqual(results(second, 'replay'), [], 'open alone cannot replay');
  welcome(second, ['replay', 'unknown']);
  await settle();
  assert.equal(vm.runInContext('socketRuntime.heartbeatTimer', worker.background), 1);
  first.close();
  assert.equal(vm.runInContext('socketRuntime.heartbeatTimer', worker.background), 1, 'stale close leaves the current heartbeat running');
  assert.deepEqual(results(second, 'replay').map(f => [f.type, f.request_event_seq]), [
    ['stream_chunk', 2], ['stream_chunk', 3], ['request_complete', 4]
  ]);
  assert.deepEqual(results(second, 'replay').map(f => f.delta || f.reply), ['first', 'second', 'firstsecond']);
  assert.ok(second.frames.some(f => f.type === 'request_lost' && f.request_id === 'unknown'));
  assert.ok(worker.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === 'missing-on-server'));
  execute(second, 'replay');
  ack(second, 'replay', 4);
  execute(second, 'replay');
  await settle();
  assert.equal(worker.page.filter(f => f.type === 'GEB_EXECUTE_PROMPT' && f.request_id === 'replay').length, 1);
  assert.equal(vm.runInContext('requestEventBufferBytes', worker.background), 0);

  const restarted = await createWorker();
  assert.notEqual(restarted.sockets[0].url.searchParams.get('worker_id'), workerId);
  restarted.sockets[0].open();
  welcome(restarted.sockets[0], []);
  await restarted.driver('stream_chunk', 'orphan-from-old-worker', {delta: 'stale'});
  await settle();
  assert.ok(restarted.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === 'orphan-from-old-worker'));
  assert.deepEqual(results(restarted.sockets[0], 'orphan-from-old-worker'), []);
}

{
  const worker = await createWorker();
  const [first] = worker.sockets;
  first.open();
  welcome(first, []);
  let prepared;
  worker.background.prepareTabForBackgroundExecution = tab => new Promise(resolve => {
    prepared = () => resolve(tab);
  });
  execute(first, 'preparing-during-disconnect');
  await settle();
  first.close();
  prepared();
  await worker.advance(800);
  const [, second] = worker.sockets;
  second.open();
  await settle();
  assert.ok(!worker.page.some(f => f.type === 'GEB_EXECUTE_PROMPT'));
  welcome(second, ['preparing-during-disconnect']);
  execute(second, 'preparing-during-disconnect');
  await settle();
  assert.equal(worker.page.filter(f => f.type === 'GEB_EXECUTE_PROMPT').length, 1);
}

for (const mode of ['timeout', 'restart', 'legacy']) {
  const worker = await createWorker();
  const [first] = worker.sockets;
  first.open();
  welcome(first, mode === 'legacy' ? undefined : []);
  execute(first, mode);
  await settle();
  await worker.driver('stream_chunk', mode, {delta: 'partial'});
  assert.equal(results(first, mode).length, mode === 'legacy' ? 0 : 1);
  first.close();
  assert.equal(worker.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === mode), false);
  if (mode === 'legacy') await settle();
  else if (mode === 'timeout') {
    await worker.advance(9999);
    assert.ok(!worker.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === mode));
    await worker.advance(1);
    worker.sockets[1].open();
    welcome(worker.sockets[1], [mode]);
    assert.ok(worker.sockets[1].frames.some(f => f.type === 'request_lost' && f.request_id === mode));
  } else {
    await worker.advance(800);
    worker.sockets[1].open();
    welcome(worker.sockets[1], []);
    await settle();
    assert.deepEqual(results(worker.sockets[1], mode), []);
  }
  assert.ok(worker.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === mode));
  assert.equal(vm.runInContext('requestEventBufferBytes', worker.background), 0);
}

{
  const worker = await createWorker();
  const [ws] = worker.sockets;
  ws.open();
  welcome(ws, []);
  execute(ws, 'http');
  await settle();
  await worker.driver('stream_chunk', 'http', {delta: 'text'});
  const reply = 'text'.repeat(10000);
  const httpResult = worker.driver('request_complete', 'http', {reply});
  await settle();
  assert.equal(worker.callbacks.length, 0, 'HTTP terminal waits for outstanding frames');
  ack(ws, 'http', 1);
  await httpResult;
  assert.equal(worker.callbacks[0].reply, reply);
  assert.equal(vm.runInContext('requestEvents.size', worker.background), 0);

  worker.background.fetch = async () => ({ok: false});
  execute(ws, 'fallback');
  await settle();
  await worker.driver('request_complete', 'fallback', {reply});
  const original = results(ws, 'fallback');
  assert.deepEqual(original.map(f => f.type), ['reply_chunk', 'reply_chunk', 'request_complete']);
  assert.equal(original.slice(0, -1).map(f => f.data).join(''), reply);
  ack(ws, 'fallback', 1);
  ws.close();
  await worker.advance(800);
  const [, next] = worker.sockets;
  next.open();
  welcome(next, ['fallback']);
  assert.deepEqual(results(next, 'fallback'), original.slice(1));
  next.receive({type: 'cancel_request', request_id: 'fallback', tab_id: 1});
  await settle();
  assert.equal(vm.runInContext('requestEventBufferBytes', worker.background), 0);

  execute(next, 'overflow');
  await settle();
  await worker.driver('stream_chunk', 'overflow', {delta: 'retained'});
  await worker.driver('stream_chunk', 'overflow', {delta: 'x'.repeat(9 * 1024 * 1024)});
  await settle();
  assert.equal(results(next, 'overflow').length, 1);
  assert.ok(next.frames.some(f => f.type === 'request_lost' && f.request_id === 'overflow'));
  assert.ok(worker.page.some(f => f.type === 'GEB_CANCEL_REQUEST' && f.request_id === 'overflow'));
  assert.equal(vm.runInContext('requestEventBufferBytes', worker.background), 0);
}

{
  const worker = await createWorker();
  const [ws] = worker.sockets;
  ws.open();
  welcome(ws, []);
  ws.receive({type: 'reload_extension', when_idle: true});
  let resolveLookup, resolveCancel;
  worker.background.findTargetVertexTab = () => new Promise(resolve => { resolveLookup = resolve; });
  worker.background.chrome.tabs.sendMessage = (_id, msg) => {
    assert.equal(msg.type, 'GEB_CANCEL_REQUEST');
    return new Promise(resolve => { resolveCancel = resolve; });
  };
  execute(ws, 'preparing');
  await worker.advance(150);
  assert.equal(worker.reloads, 0, 'recheck catches work that arrived during the reload delay');
  ws.receive({type: 'cancel_request', request_id: 'preparing', tab_id: 1});
  resolveLookup({id: 1});
  await settle();
  assert.equal(typeof resolveCancel, 'function', 'page cancellation has started');
  await worker.advance(150);
  assert.equal(worker.reloads, 0, 'cancel barrier blocks reload after preparation settles');
  resolveCancel({ok: true});
  await settle();
  await worker.advance(150);
  assert.equal(worker.reloads, 1, 'the pending reload is preserved through both barriers');
}

{
  const worker = await createWorker();
  const [ws] = worker.sockets;
  ws.open();
  welcome(ws, []);
  execute(ws, 'awaiting-terminal-ack');
  await settle();
  ws.receive({type: 'reload_extension', when_idle: true});
  await worker.driver('request_complete', 'awaiting-terminal-ack', {reply: 'complete'});
  await worker.advance(150);
  assert.equal(worker.reloads, 0, 'idle reload waits for the terminal result to be acknowledged');
  ack(ws, 'awaiting-terminal-ack', 1);
  await worker.advance(150);
  assert.equal(worker.reloads, 1);
}

console.log('PASS: bounded WebSocket replay, worker identity, server restart, legacy fallback, HTTP and chunk delivery, overflow, and idle reload barriers');
