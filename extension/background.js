// MV3 Background Service Worker for Gemini Enterprise Web-to-API Bridge
// Maintains persistent WebSocket to local FastAPI backend (outside webpage CSP)
// and routes commands to active vertexaisearch.cloud.google.com tabs.

const DEFAULT_SETTINGS = {
  wsUrl: "ws://127.0.0.1:8000/ws/browser",
  enabled: true,
  driverMode: "auto", // auto | dom | replay
  autoSpawnTabs: true,
  maxParallelTabs: 10,
  customModelSelector: "",
  customInputSelector: "",
  customSendSelector: "",
  customReplySelector: ""
};

const ALARM_NAME = "geb-keepalive-alarm";
const VERTEX_MATCH_PATTERN = "https://vertexaisearch.cloud.google.com/*";
const DEFAULT_VERTEX_HOME_URL =
  "https://vertexaisearch.cloud.google.com/home/cid/f8a26a7c-0f51-4098-bf58-52506661472b?hl=en_US";
const EXPECTED_DRIVER_VERSION = "2.8.14";
const WORKER_ID = globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2);
const RECONNECT_GRACE_MS = 10000;
const REQUEST_EVENT_BUFFER_LIMIT = 16 * 1024 * 1024;
const REPLAYABLE_REQUEST_EVENTS = new Set([
  "request_progress", "stream_chunk", "reply_chunk", "request_complete", "request_error"
]);

// Live non-serializable WebSocket handle & per-tab fast caches; durable settings live in chrome.storage
const socketRuntime = {
  ws: null,
  connecting: false,
  heartbeatTimer: null,
  reconnectTimer: null,
  reconnectAttempts: 0,
  protocol: null
};

const runtimeTabMeta = new Map(); // tabId -> { activeModel, capturedRpc }
const verifiedTabBridges = new Set(); // cleared on navigation or failed probe
const busyRequestsByTab = new Map(); // requestId -> tabId
const idleCandidates = new Map();
const idleRefreshes = new Map();
const unverifiedIdleSessions = new Map();
const preparingRequests = new Map(); // requestId -> { cancelled }
const cancellingByTab = new Map(); // tabId -> Promise<void>
const cancelledRequestIds = new Set(); // bounded recent cancelled requestIds
const finishedRequestIds = new Set(); // bounded recent completed requestIds
const requestEvents = new Map();
const finishingRequests = new Set();
let requestEventBufferBytes = 0;
let reconnectGrace = null;
let backendBusyTabIds = new Set(); // session-level active tabIds pushed by Bridge
let managedTabOrder = new Set(); // stable admitted tabIds within maxParallelTabs
let pendingDiscardPolicy = null;
let discardPolicyRun = null;
let classificationSequence = 0;
let discardPolicySequence = 0;
const pendingManualTabIds = new Set(); // immediate guard while new manual tab persists
let lastSavedVertexHomeUrl = "";
let pendingIdleExtensionReload = false;
let idleExtensionReloadTimer = null;
let duplicateStandby = false;

async function isDuplicateStandbyActive() {
  if (duplicateStandby) return true;
  try {
    const data = await chrome.storage.session.get("duplicateStandby");
    if (data && data.duplicateStandby) {
      duplicateStandby = true;
      return true;
    }
  } catch (_) {}
  return false;
}

async function releaseAllDiscardLocks() {
  try {
    const { bridgeDiscardLocks = [] } = await chrome.storage.session.get("bridgeDiscardLocks");
    for (const id of bridgeDiscardLocks) {
      try {
        const current = await chrome.tabs.get(id);
        if (current?.autoDiscardable === false) {
          await chrome.tabs.update(id, { autoDiscardable: true });
        }
      } catch (_) {}
    }
    await chrome.storage.session.set({ bridgeDiscardLocks: [] });
  } catch (_) {}
}

async function handleDuplicateExtensionDetected(msg = {}) {
  duplicateStandby = true;
  const myExtId = String(chrome.runtime?.id || "");
  await appendLog(
    "warn",
    `检测到同一浏览器已运行主插件 (${msg.primary_client_id || msg.primary_extension_id || "primary"})，当前重复插件进入静默待机并自动清理。`
  );
  try {
    const tabs = (await chrome.tabs.query({ url: VERTEX_MATCH_PATTERN })) || [];
    for (const t of tabs) {
      if (t && t.id) {
        chrome.tabs
          .sendMessage(t.id, {
            type: "GEB_REMOVE_TAKEOVER_INDICATOR",
            extension_id: myExtId
          })
          .catch(() => {});
      }
    }
  } catch (_) {}
  await releaseAllDiscardLocks();
  await disconnectWebSocket();
  await setSessionStatus({
    duplicateStandby: true,
    wsConnected: false,
    lastError: "检测到重复加载的 Bridge 插件副本，已自动停用重复项。"
  });
  try {
    if (typeof chrome.management?.uninstallSelf === "function") {
      await chrome.management.uninstallSelf({ showConfirmDialog: false });
    }
  } catch (_) {}
}

function rememberRequestId(ids, requestId) {
  if (!requestId) return;
  ids.add(requestId);
  if (ids.size > 512) {
    ids.delete(ids.values().next().value);
  }
}

function sendTabMessageBounded(tabId, payload, timeoutMs = 4000) {
  const limit = Math.max(250, Number(timeoutMs) || 4000);
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      reject(new Error(`页面消息响应超时 (${limit}ms)`));
    }, limit);
    Promise.resolve()
      .then(() => chrome.tabs.sendMessage(tabId, payload))
      .then(
        (res) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve(res);
        },
        (err) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          reject(err);
        }
      );
  });
}

function scheduleTabCancelBarrier(tabId, requestId, waitMs = 3500) {
  const numTabId = Number(tabId);
  if (!Number.isInteger(numTabId) || numTabId <= 0) {
    return Promise.resolve();
  }
  const prev = cancellingByTab.get(numTabId) || Promise.resolve();
  const barrier = prev
    .catch(() => {})
    .then(async () => {
      try {
        await sendTabMessageBounded(
          numTabId,
          {
            type: "GEB_CANCEL_REQUEST",
            request_id: requestId || undefined,
            wait_ms: waitMs
          },
          Math.max(1000, Number(waitMs || 3500) + 1000)
        );
      } catch (_) {}
    })
    .finally(() => {
      if (cancellingByTab.get(numTabId) === barrier) {
        cancellingByTab.delete(numTabId);
        maybePerformIdleExtensionReload();
      }
    });
  cancellingByTab.set(numTabId, barrier);
  return barrier;
}

function canReloadExtension() {
  return !idleRefreshes.size && !preparingRequests.size && !busyRequestsByTab.size && !cancellingByTab.size &&
    !finishingRequests.size && !requestEvents.size && !swPromptReassembly.size;
}

function maybePerformIdleExtensionReload() {
  if (!pendingIdleExtensionReload || idleExtensionReloadTimer !== null || !canReloadExtension()) return;
  idleExtensionReloadTimer = setTimeout(() => {
    idleExtensionReloadTimer = null;
    if (!canReloadExtension()) return;
    pendingIdleExtensionReload = false;
    try { chrome.runtime.reload?.(); } catch (_) {}
  }, 150);
}

function normalizeMaxParallelTabs(val, fallback = 10) {
  let parsed = NaN;
  if (typeof val === "string") {
    const trimmed = val.trim();
    if (!trimmed) return fallback;
    if (!/^\d+$/.test(trimmed)) return fallback;
    parsed = Number(trimmed);
  } else if (typeof val === "number") {
    parsed = val;
  } else {
    return fallback;
  }
  if (!Number.isInteger(parsed) || parsed < 1) return fallback;
  return Math.min(200, parsed);
}

function extractVertexSessionKey(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return "";
  try {
    const u = new URL(rawUrl);
    if (!u.hostname.includes("vertexaisearch.cloud.google.com")) return "";
    const m =
      u.pathname.match(/\/r\/session\/([^/?#]+)/i) ||
      u.pathname.match(/\/session\/([^/?#]+)/i) ||
      u.pathname.match(/\/c\/([^/?#]+)/i);
    return m && m[1] ? `session:${m[1]}` : "";
  } catch (_) {
    return "";
  }
}

function isTabCurrentlyBusy(tabId) {
  if (!tabId) return false;
  if (backendBusyTabIds.has(Number(tabId))) return true;
  for (const [, tid] of busyRequestsByTab) {
    if (tid === tabId) return true;
  }
  return false;
}

function applyBackendBusyTabIds(rawIds) {
  const next = new Set(
    (Array.isArray(rawIds) ? rawIds : [])
      .map((n) => Number(n))
      .filter((n) => Number.isFinite(n) && n > 0)
  );
  let changed = next.size !== backendBusyTabIds.size;
  if (!changed) {
    for (const id of next) {
      if (!backendBusyTabIds.has(id)) {
        changed = true;
        break;
      }
    }
  }
  if (changed) {
    backendBusyTabIds = next;
    void broadcastTabTakeoverStates();
  }
}

async function getManualExclusions() {
  try {
    const data = await chrome.storage.local.get(["manualTabIds", "manualSessionKeys"]);
    const tabIds = Array.isArray(data?.manualTabIds)
      ? data.manualTabIds.map((n) => Number(n)).filter((n) => Number.isFinite(n) && n > 0)
      : [];
    const sessionKeys = Array.isArray(data?.manualSessionKeys)
      ? data.manualSessionKeys.map((s) => String(s || "").trim()).filter(Boolean)
      : [];
    return {
      manualTabIds: new Set(tabIds),
      manualSessionKeys: new Set(sessionKeys)
    };
  } catch (_) {
    return { manualTabIds: new Set(), manualSessionKeys: new Set() };
  }
}

async function setTabManualState(tabId, explicitManual = null) {
  const numId = Number(tabId);
  if (!Number.isFinite(numId) || numId <= 0) {
    throw new Error("无效的标签页编号");
  }
  let tab = null;
  try {
    tab = await chrome.tabs.get(numId);
  } catch (_) {}
  const { manualTabIds, manualSessionKeys } = await getManualExclusions();
  const skey = tab && tab.url ? extractVertexSessionKey(tab.url) : "";
  const currentlyManual = manualTabIds.has(numId) || Boolean(skey && manualSessionKeys.has(skey));
  const targetManual = typeof explicitManual === "boolean" ? explicitManual : !currentlyManual;

  if (targetManual) {
    manualTabIds.add(numId);
    if (skey) manualSessionKeys.add(skey);
    managedTabOrder.delete(numId);
  } else {
    pendingManualTabIds.delete(numId);
    manualTabIds.delete(numId);
    if (skey) manualSessionKeys.delete(skey);
  }

  const cappedSessions = Array.from(manualSessionKeys).slice(-200);
  await chrome.storage.local.set({
    manualTabIds: Array.from(manualTabIds),
    manualSessionKeys: cappedSessions
  });
  if (targetManual) {
    pendingManualTabIds.delete(numId);
  }
  await appendLog(
    "info",
    targetManual
      ? `标签页 #${numId} 已设为手动自用（Bridge 不接管此会话）`
      : `标签页 #${numId} 已恢复交给 Bridge 接管`
  );
  await reportTabStatusToBackend();
  return targetManual;
}

async function classifyAllVertexTabs() {
  const sequence = ++classificationSequence;
  const settings = await getSettings();
  const maxTabs = normalizeMaxParallelTabs(settings.maxParallelTabs, 10);
  const wsConnected = Boolean(socketRuntime.ws && socketRuntime.ws.readyState === WebSocket.OPEN);
  const rawTabs = (await chrome.tabs.query({ url: VERTEX_MATCH_PATTERN })) || [];
  const allTabs = rawTabs.filter((t) => Boolean(t && t.id && isUsableVertexTabUrl(t.url || "")));
  for (const t of allTabs) {
    const normalizedHome = normalizeVertexHomeUrl(t.url || "");
    if (normalizedHome && hasVertexWorkspacePath(normalizedHome)) {
      void rememberVertexHomeUrl(normalizedHome);
      break;
    }
  }
  const { manualTabIds, manualSessionKeys } = await getManualExclusions();

  let sessionKeysDirty = false;
  const manualSet = new Set();
  for (const t of allTabs) {
    const skey = extractVertexSessionKey(t.url || "");
    const byTab = manualTabIds.has(t.id) || pendingManualTabIds.has(t.id);
    const bySession = Boolean(skey && manualSessionKeys.has(skey));
    if (byTab || bySession) {
      manualSet.add(t.id);
      if (byTab && skey && !manualSessionKeys.has(skey)) {
        manualSessionKeys.add(skey);
        sessionKeysDirty = true;
      }
    }
  }
  if (sessionKeysDirty) {
    try {
      await chrome.storage.local.set({
        manualSessionKeys: Array.from(manualSessionKeys).slice(-200)
      });
    } catch (_) {}
  }

  const candidates = allTabs.filter((t) => !manualSet.has(t.id));
  const prioritized = candidates.slice().sort((a, b) => {
    const aBusy = isTabCurrentlyBusy(a.id) ? 0 : 1;
    const bBusy = isTabCurrentlyBusy(b.id) ? 0 : 1;
    if (aBusy !== bBusy) return aBusy - bBusy;
    const aKnown = managedTabOrder.has(a.id) ? 0 : 1;
    const bKnown = managedTabOrder.has(b.id) ? 0 : 1;
    if (aKnown !== bKnown) return aKnown - bKnown;
    return 0;
  });
  const admittedList = prioritized.slice(0, maxTabs);
  const admittedIds = new Set(admittedList.map((t) => t.id));
  managedTabOrder = new Set(admittedIds);

  const managedTabs = allTabs.filter((t) => admittedIds.has(t.id));
  const manualTabs = allTabs.filter((t) => manualSet.has(t.id));
  const overflowTabs = allTabs.filter((t) => !manualSet.has(t.id) && !admittedIds.has(t.id));

  const seatMap = new Map();
  managedTabs.forEach((t, idx) => seatMap.set(t.id, idx + 1));

  const perTabState = new Map();
  let busyCount = 0;
  for (const t of allTabs) {
    const isManual = manualSet.has(t.id);
    const isAdmitted = admittedIds.has(t.id);
    const isBusy = isTabCurrentlyBusy(t.id);
    if (isBusy) busyCount += 1;
    const seatIndex = seatMap.get(t.id) || null;
    let mode = "managed";
    if (isManual) {
      mode = "manual";
    } else if (!settings.enabled) {
      mode = "paused";
    } else if (!isAdmitted) {
      mode = "overflow";
    } else if (isBusy) {
      mode = "working";
    } else if (!wsConnected) {
      mode = "disconnected";
    }
    perTabState.set(t.id, {
      tabId: t.id,
      mode,
      manual: isManual,
      managed: isAdmitted && Boolean(settings.enabled),
      admitted: isAdmitted,
      overflow: !isManual && !isAdmitted,
      busy: isBusy,
      seatIndex,
      maxTabs,
      wsConnected,
      enabled: Boolean(settings.enabled)
    });
  }

  return {
    sequence,
    settings,
    wsConnected,
    maxTabs,
    busyCount,
    allTabs,
    managedTabs,
    manualTabs,
    overflowTabs,
    perTabState
  };
}

async function broadcastTabTakeoverStates(precomputed = null) {
  if (await isDuplicateStandbyActive()) return;
  try {
    const cls = precomputed || (await classifyAllVertexTabs());
    for (const t of cls.allTabs) {
      if (!t.id) continue;
      const state = cls.perTabState.get(t.id);
      if (!state) continue;
      chrome.tabs
        .sendMessage(t.id, { type: "GEB_TAB_TAKEOVER_STATE", state })
        .catch(() => {});
    }
    await syncTabDiscardPolicy(cls);
  } catch (_) {}
}

async function getSettings() {
  const stored = await chrome.storage.local.get(Object.keys(DEFAULT_SETTINGS));
  const merged = { ...DEFAULT_SETTINGS, ...stored };
  const normCap = normalizeMaxParallelTabs(merged.maxParallelTabs, DEFAULT_SETTINGS.maxParallelTabs);
  if (merged.maxParallelTabs !== normCap) {
    merged.maxParallelTabs = normCap;
    chrome.storage.local.set({ maxParallelTabs: normCap }).catch(() => {});
  }
  return merged;
}

async function getClientId() {
  const data = await chrome.storage.local.get("clientId");
  if (data.clientId) {
    return data.clientId;
  }
  const generated = "ext-" + Math.random().toString(36).slice(2, 10);
  await chrome.storage.local.set({ clientId: generated });
  return generated;
}

async function appendLog(level, message) {
  try {
    const { logs = [] } = await chrome.storage.session.get("logs");
    const next = logs.concat([
      {
        ts: Date.now(),
        level,
        message: String(message).slice(0, 400)
      }
    ]);
    if (next.length > 60) {
      next.splice(0, next.length - 60);
    }
    await chrome.storage.session.set({ logs: next });
  } catch (_) {
    // Ignore storage race errors during shutdown
  }
}

async function setSessionStatus(patch) {
  try {
    const current = await chrome.storage.session.get([
      "wsConnected",
      "duplicateStandby",
      "lastError",
      "activeTabId",
      "activeTabUrl",
      "activeTabTitle",
      "capturedRpc",
      "tabCount"
    ]);
    const next = { ...current, ...patch };
    await chrome.storage.session.set(next);
    await updateActionBadge(next);
  } catch (_) {}
}

async function updateActionBadge(status) {
  if (duplicateStandby || status.duplicateStandby) {
    await chrome.action.setBadgeText({ text: "DUP" });
    await chrome.action.setBadgeBackgroundColor({ color: "#64748B" });
    return;
  }
  const settings = await getSettings();
  if (!settings.enabled) {
    await chrome.action.setBadgeText({ text: "OFF" });
    await chrome.action.setBadgeBackgroundColor({ color: "#64748B" });
    return;
  }
  if (status.wsConnected && status.activeTabId) {
    const count = Number(status.tabCount) || 1;
    await chrome.action.setBadgeText({ text: count > 1 ? `${count}T` : "ON" });
    await chrome.action.setBadgeBackgroundColor({ color: "#0D9488" });
  } else if (status.wsConnected) {
    await chrome.action.setBadgeText({ text: "TAB" });
    await chrome.action.setBadgeBackgroundColor({ color: "#D97706" });
  } else {
    await chrome.action.setBadgeText({ text: "ERR" });
    await chrome.action.setBadgeBackgroundColor({ color: "#E11D48" });
  }
}

async function getPreferredTabId() {
  return null;
}

async function getEligibleVertexTabs() {
  const cls = await classifyAllVertexTabs();
  return cls.managedTabs;
}

async function findTargetVertexTab(requestedTabId = null) {
  if (requestedTabId !== null && requestedTabId !== undefined) {
    try {
      const eligible = await getEligibleVertexTabs();
      const exact = eligible.find((tab) => tab.id === Number(requestedTabId));
      if (exact && exact.id) {
        return exact;
      }
    } catch (_) {}
    return null;
  }
  return await findBestVertexTab();
}

async function findBestVertexTab() {
  const tabs = await getEligibleVertexTabs();
  if (tabs.length === 0) {
    return null;
  }
  const activeInWindow = tabs.find((t) => t.active);
  return activeInWindow || tabs[0];
}

function syncTabDiscardPolicy(classification) {
  // An older heartbeat can finish after a settings change. Keep the newest snapshot.
  if (classification.sequence < discardPolicySequence) return discardPolicyRun;
  discardPolicySequence = classification.sequence;
  pendingDiscardPolicy = classification;
  if (!discardPolicyRun) {
    discardPolicyRun = (async () => {
      try {
        while (pendingDiscardPolicy) {
          const cls = pendingDiscardPolicy;
          pendingDiscardPolicy = null;
          await applyTabDiscardPolicy(cls);
        }
      } finally {
        discardPolicyRun = null;
      }
    })();
  }
  return discardPolicyRun;
}

async function applyTabDiscardPolicy(cls) {
  const { bridgeDiscardLocks = [] } = await chrome.storage.session.get("bridgeDiscardLocks");
  const owned = new Set(bridgeDiscardLocks);
  const keep = new Set(cls.allTabs.filter(t => cls.perTabState.get(t.id)?.managed ||
    isTabCurrentlyBusy(t.id) || cancellingByTab.has(t.id)).map(t => t.id));
  for (const tab of cls.allTabs) {
    if (!keep.has(tab.id) || (tab.autoDiscardable !== true && owned.has(tab.id))) continue;
    try {
      const current = await chrome.tabs.get(tab.id);
      if (current.autoDiscardable !== true || !isUsableVertexTabUrl(current.url)) continue;
      await chrome.tabs.update(tab.id, { autoDiscardable: false });
      owned.add(tab.id);
    } catch (_) {} // The tab may have closed during classification.
  }
  for (const id of owned) {
    if (keep.has(id) || isTabCurrentlyBusy(id) || cancellingByTab.has(id)) continue;
    try {
      const current = await chrome.tabs.get(id);
      if (current?.autoDiscardable === false) await chrome.tabs.update(id, { autoDiscardable: true });
      owned.delete(id);
    } catch (error) {
      if (/No tab with id/i.test(error.message)) owned.delete(id);
    }
  }
  if (owned.size !== bridgeDiscardLocks.length || bridgeDiscardLocks.some(id => !owned.has(id))) {
    await chrome.storage.session.set({ bridgeDiscardLocks: Array.from(owned) });
  }
}

const tabInjections = new Map();

function ensureScriptsInjected(tabId) {
  // Chrome can keep executeScript pending indefinitely for a hung renderer.
  // Share one attempt per document, including after its caller stops waiting.
  const pending = tabInjections.get(tabId);
  if (pending) return pending.result;
  const attempt = { expired: false };
  tabInjections.set(tabId, attempt);
  let timer;
  const timeout = new Promise(resolve => {
    timer = setTimeout(() => {
      attempt.expired = true;
      resolve(false);
    }, 3000);
  });
  const work = injectTabScripts(tabId, attempt).finally(() => {
    clearTimeout(timer);
    if (tabInjections.get(tabId) === attempt) tabInjections.delete(tabId);
  });
  attempt.result = Promise.race([work, timeout]);
  return attempt.result;
}

async function injectTabScripts(tabId, attempt) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content-bridge.js"],
      world: "ISOLATED"
    });
    if (attempt.expired || tabInjections.get(tabId) !== attempt) return false;
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["page-driver.js"],
      world: "MAIN"
    });
    return true;
  } catch (err) {
    await appendLog("warn", "Script injection skipped/failed on tab " + tabId + ": " + err.message);
    return false;
  }
}

async function probeTabBridge(tabId, timeoutMs = 3500) {
  try {
    const response = await sendTabMessageBounded(
      tabId,
      { type: "GEB_GET_VISIBILITY", expectedDriverVersion: EXPECTED_DRIVER_VERSION },
      timeoutMs
    );
    if (!response?.ok || response.driverVersion !== EXPECTED_DRIVER_VERSION) {
      throw new Error("Gemini 工作页驱动未就绪");
    }
    verifiedTabBridges.add(tabId);
    return response;
  } catch (err) {
    verifiedTabBridges.delete(tabId);
    throw err;
  }
}

// Error pages can retain a normal tab URL. Only a responding driver proves readiness.
async function ensureTabBridgeReady(tabId) {
  try {
    await probeTabBridge(tabId);
    return;
  } catch (_) {}
  await ensureScriptsInjected(tabId);
  try {
    await probeTabBridge(tabId);
    return;
  } catch (postInjectErr) {
    if (/工作页驱动未就绪|页面消息响应超时/i.test(postInjectErr?.message || "")) {
      await brieflyWakeBackgroundTabForHydration(tabId, 160);
      await new Promise((r) => setTimeout(r, 150));
      await ensureScriptsInjected(tabId);
      try {
        await probeTabBridge(tabId);
        return;
      } catch (_) {}
    }
  }

  await appendLog("warn", `Recovering unavailable page bridge on tab #${tabId}`);
  const loaded = waitForTabComplete(tabId, 20000);
  await chrome.tabs.reload(tabId);
  await loaded;
  await ensureScriptsInjected(tabId);
  try {
    await probeTabBridge(tabId);
    return;
  } catch (_) {}
  await brieflyWakeBackgroundTabForHydration(tabId, 180);
  await new Promise((r) => setTimeout(r, 180));
  await ensureScriptsInjected(tabId);
  await probeTabBridge(tabId);
}

async function injectIntoExistingTabs() {
  await syncTabDiscardPolicy(await classifyAllVertexTabs());
  const tabs = await chrome.tabs.query({ url: VERTEX_MATCH_PATTERN });
  await Promise.all(tabs.filter(tab => tab.id && !tab.discarded && tab.status !== "unloaded")
    .map(tab => ensureScriptsInjected(tab.id)));
}

async function buildReportedTabsSnapshot(precomputedCls = null) {
  const cls = precomputedCls || (await classifyAllVertexTabs());
  const tabs = cls.managedTabs;
  const { capturedRpc = false, activeModel = "" } = await chrome.storage.session.get([
    "capturedRpc",
    "activeModel"
  ]);
  return Promise.all(tabs.map(async (t) => {
    // Keep the tab in the snapshot even when unready, so its saved session stays mapped.
    let ready = false;
    if (!t.discarded && t.status !== "unloaded" && t.status !== "loading") {
      if (verifiedTabBridges.has(t.id)) {
        ready = true;
      } else {
        ready = await probeTabBridge(t.id).then(() => true, () => false);
        if (!ready && !isTabCurrentlyBusy(t.id) && !cancellingByTab.has(t.id)) {
          if (await ensureScriptsInjected(t.id)) {
            ready = await probeTabBridge(t.id).then(() => true, () => false);
          }
        }
      }
    }
    const meta = runtimeTabMeta.get(t.id) || {};
    // Keep the logical slot while requests wait behind the reload barrier.
    const refreshing = idleRefreshes.get(t.id);
    return {
      tab_id: t.id,
      tab_url: refreshing?.url || t.url || "",
      tab_title: refreshing?.title || t.title || "",
      ready: Boolean(refreshing) || ready,
      active_model: meta.activeModel || activeModel || "",
      captured_rpc: meta.capturedRpc !== undefined ? Boolean(meta.capturedRpc) : Boolean(capturedRpc)
    };
  }));
}

async function reportTabStatusToBackend() {
  if (await isDuplicateStandbyActive()) return;
  const cls = await classifyAllVertexTabs();
  const settings = cls.settings;
  const tabsSnapshot = await buildReportedTabsSnapshot(cls);
  const primary = tabsSnapshot.find((tab) => tab.ready) || null;
  const capabilities = ["multi_tab", "reset_tab", "open_session", "session_busy_sync", "cancel_ack", "page_bridge_probe"];
  if (settings.autoSpawnTabs !== false) {
    capabilities.push("spawn_tab");
  }

  await setSessionStatus({
    activeTabId: primary ? primary.tab_id : null,
    activeTabUrl: primary ? primary.tab_url : "",
    activeTabTitle: primary ? primary.tab_title : "",
    capturedRpc: tabsSnapshot.some((t) => t.captured_rpc),
    tabCount: tabsSnapshot.length,
    wsConnected: Boolean(socketRuntime.ws && socketRuntime.ws.readyState === WebSocket.OPEN)
  });

  sendWsJson({
    type: "tab_status",
    extension_id: String(chrome.runtime?.id || ""),
    tab_id: primary ? primary.tab_id : null,
    tab_url: primary ? primary.tab_url : "",
    tab_title: primary ? primary.tab_title : "",
    ready: Boolean(primary),
    driver_mode: settings.driverMode,
    captured_rpc: tabsSnapshot.some((t) => t.captured_rpc),
    active_model: primary ? primary.active_model : "",
    capabilities,
    max_parallel_tabs: normalizeMaxParallelTabs(settings.maxParallelTabs, 10),
    tabs: tabsSnapshot,
    user_agent: navigator.userAgent
  });

  await broadcastTabTakeoverStates(cls);
}

function sendWsJson(payload) {
  if (!socketRuntime.ws || socketRuntime.ws.readyState !== WebSocket.OPEN) {
    return false;
  }
  try {
    socketRuntime.ws.send(JSON.stringify(payload));
    return true;
  } catch (_) {
    return false;
  }
}

function removeRequestEvents(requestId) {
  const state = requestEvents.get(requestId);
  if (!state) return;
  requestEvents.delete(requestId);
  requestEventBufferBytes -= state.bytes;
  state.wakeHttp?.();
}

function cancelLocalRequest(requestId, fallbackTabId = 0, waitMs = 2000) {
  rememberRequestId(cancelledRequestIds, requestId);
  swPromptReassembly.delete(requestId);
  swReplyReassembly.delete(requestId);
  swReplyReassembly.delete(`${requestId}:json`);
  removeRequestEvents(requestId);
  const preparation = preparingRequests.get(requestId);
  if (preparation) preparation.cancelled = true;
  const tabId = busyRequestsByTab.get(requestId) || fallbackTabId;
  if (busyRequestsByTab.delete(requestId)) void broadcastTabTakeoverStates();
  const barrier = tabId && waitMs ? scheduleTabCancelBarrier(tabId, requestId, waitMs) : null;
  maybePerformIdleExtensionReload();
  return barrier;
}

function localRequestIds() {
  return new Set([...preparingRequests.keys(), ...busyRequestsByTab.keys(), ...requestEvents.keys(),
    ...finishingRequests]);
}

function endReconnectGrace(resumeIds = new Set()) {
  const grace = reconnectGrace;
  reconnectGrace = null;
  if (grace) clearTimeout(grace.timer);
  for (const id of localRequestIds()) {
    if (!resumeIds.has(id) && !cancelledRequestIds.has(id)) cancelLocalRequest(id);
  }
  grace?.resolve();
  maybePerformIdleExtensionReload();
}

function waitForReconnect() {
  const grace = { deadline: Date.now() + RECONNECT_GRACE_MS };
  grace.promise = new Promise(resolve => { grace.resolve = resolve; });
  grace.timer = setTimeout(() => endReconnectGrace(), RECONNECT_GRACE_MS);
  reconnectGrace = grace;
}

function flushRequestEvents(state) {
  const ws = socketRuntime.ws;
  if (socketRuntime.protocol !== "resume" || ws?.readyState !== WebSocket.OPEN) return;
  for (const [seq, frame] of state.frames) {
    if (seq <= state.sentThrough) continue;
    try {
      ws.send(frame.json);
      state.sentThrough = seq;
    } catch (_) {
      ws.close(4000, "request_event_send_failed");
      break;
    }
  }
}

function sendRequestLost(requestId) {
  if (socketRuntime.protocol === "resume" && socketRuntime.ws?.readyState === WebSocket.OPEN &&
    !sendWsJson({ type: "request_lost", request_id: requestId })) {
    socketRuntime.ws.close(4000, "request_lost_send_failed");
  }
  cancelLocalRequest(requestId);
}

function sendRequestEvent(eventData) {
  const requestId = eventData.request_id;
  if (cancelledRequestIds.has(requestId) || finishedRequestIds.has(requestId)) return false;
  const state = requestEvents.get(requestId);
  if (!state || !REPLAYABLE_REQUEST_EVENTS.has(eventData.type)) return sendWsJson(eventData);
  if (state.terminalSeq) return false;

  const seq = state.nextSeq;
  const json = JSON.stringify({ ...eventData, request_event_seq: seq });
  // Reserve UTF-16 string storage and overhead per retained frame, across all requests.
  const bytes = 2 * json.length + 256;
  if (requestEventBufferBytes + bytes > REQUEST_EVENT_BUFFER_LIMIT) {
    sendRequestLost(requestId);
    void appendLog("error", `Request ${requestId} exceeded the unacknowledged result buffer`);
    return false;
  }
  state.nextSeq += 1;
  state.frames.set(seq, { json, bytes });
  state.bytes += bytes;
  requestEventBufferBytes += bytes;
  if (eventData.type === "request_complete" || eventData.type === "request_error") state.terminalSeq = seq;
  flushRequestEvents(state);
  return true;
}

function acknowledgeRequestEvents(requestId, seq) {
  const state = requestEvents.get(requestId);
  if (!state || !Number.isSafeInteger(seq) || seq < 1 || seq > state.sentThrough) return;
  for (const [frameSeq, frame] of state.frames) {
    if (frameSeq > seq) break;
    state.frames.delete(frameSeq);
    state.bytes -= frame.bytes;
    requestEventBufferBytes -= frame.bytes;
  }
  if (state.terminalSeq && seq >= state.terminalSeq) {
    rememberRequestId(finishedRequestIds, requestId);
    removeRequestEvents(requestId);
    maybePerformIdleExtensionReload();
  } else {
    state.wakeHttp?.();
  }
}

function acceptWelcome(msg) {
  if (socketRuntime.protocol !== null) return;
  const supportsResume = Array.isArray(msg.resume_request_ids);
  socketRuntime.protocol = supportsResume ? "resume" : "legacy";
  const resumeIds = new Set(supportsResume ? msg.resume_request_ids : []);
  if (reconnectGrace && Date.now() >= reconnectGrace.deadline) endReconnectGrace();
  endReconnectGrace(resumeIds);
  for (const requestId of resumeIds) {
    const state = requestEvents.get(requestId);
    if (state) {
      state.sentThrough = 0;
      flushRequestEvents(state);
      state.wakeHttp?.();
    } else if (cancelledRequestIds.has(requestId) ||
      (!busyRequestsByTab.has(requestId) && !preparingRequests.has(requestId) && !finishingRequests.has(requestId))) {
      sendRequestLost(requestId);
    }
  }
}

function clearHeartbeatInterval() {
  if (socketRuntime.heartbeatTimer !== null) {
    clearInterval(socketRuntime.heartbeatTimer);
    socketRuntime.heartbeatTimer = null;
  }
}

function startHeartbeatInterval() {
  clearHeartbeatInterval();
  // Send a WebSocket frame every 20s to keep MV3 service worker & WS alive (Chrome 116+)
  socketRuntime.heartbeatTimer = setInterval(() => {
    void (async () => {
      const settings = await getSettings();
      const tabsSnapshot = await buildReportedTabsSnapshot();
      const primary = tabsSnapshot.find((tab) => tab.ready) || null;
      const preferredTabId = await getPreferredTabId();
      const capabilities = ["multi_tab", "reset_tab", "open_session", "session_busy_sync", "cancel_ack", "page_bridge_probe"];
      if (settings.autoSpawnTabs !== false && !preferredTabId) {
        capabilities.push("spawn_tab");
      }
      sendWsJson({
        type: "heartbeat",
        extension_id: String(chrome.runtime?.id || ""),
        tab_id: primary ? primary.tab_id : null,
        tab_url: primary ? primary.tab_url : "",
        tab_title: primary ? primary.tab_title : "",
        ready: Boolean(primary),
        driver_mode: settings.driverMode,
        captured_rpc: tabsSnapshot.some((t) => t.captured_rpc),
        capabilities,
        max_parallel_tabs: normalizeMaxParallelTabs(settings.maxParallelTabs, 10),
        tabs: tabsSnapshot
      });
    })();
  }, 20000);
}

function clearReconnectTimer() {
  if (socketRuntime.reconnectTimer !== null) {
    clearTimeout(socketRuntime.reconnectTimer);
    socketRuntime.reconnectTimer = null;
  }
}

function scheduleReconnectWithBackoff() {
  if (socketRuntime.reconnectTimer !== null) {
    return;
  }
  const attempt = socketRuntime.reconnectAttempts;
  socketRuntime.reconnectAttempts = Math.min(attempt + 1, 8);
  const baseDelay = Math.min(500 * Math.pow(2, attempt), 15000);
  const jitter = Math.floor(Math.random() * 250);
  const delayMs = baseDelay + jitter;

  socketRuntime.reconnectTimer = setTimeout(() => {
    socketRuntime.reconnectTimer = null;
    void ensureWebSocketConnected(false, true);
  }, delayMs);
}

async function disconnectWebSocket() {
  clearHeartbeatInterval();
  clearReconnectTimer();
  if (socketRuntime.ws) {
    const closingWs = socketRuntime.ws;
    socketRuntime.ws = null;
    try {
      closingWs.close(1000, "disabled_or_reconnecting");
    } catch (_) {}
  }
  socketRuntime.connecting = false;
  socketRuntime.protocol = null;
  swPromptReassembly.clear();
  endReconnectGrace();
  if (backendBusyTabIds.size > 0) {
    backendBusyTabIds.clear();
    void broadcastTabTakeoverStates();
  }
  await setSessionStatus({ wsConnected: false });
}

async function ensureWebSocketConnected(forceReconnect = false, fromBackoffTimer = false) {
  if (!forceReconnect && (await isDuplicateStandbyActive())) {
    await disconnectWebSocket();
    await setSessionStatus({ duplicateStandby: true, wsConnected: false });
    return;
  }
  const settings = await getSettings();
  if (!settings.enabled) {
    socketRuntime.reconnectAttempts = 0;
    await disconnectWebSocket();
    return;
  }

  if (forceReconnect) {
    socketRuntime.reconnectAttempts = 0;
    await disconnectWebSocket();
  }

  if (socketRuntime.connecting || socketRuntime.ws) {
    if (socketRuntime.ws && socketRuntime.ws.readyState === WebSocket.OPEN) {
      await reportTabStatusToBackend();
    }
    return;
  }

  // Respect active exponential backoff timer unless explicitly forced or triggered by the timer itself
  if (!forceReconnect && !fromBackoffTimer && socketRuntime.reconnectTimer !== null) {
    return;
  }

  clearReconnectTimer();
  socketRuntime.connecting = true;
  const clientId = await getClientId();
  const extId = String(chrome.runtime?.id || "");
  let targetUrl = settings.wsUrl.trim() || DEFAULT_SETTINGS.wsUrl;
  const separator = targetUrl.includes("?") ? "&" : "?";
  targetUrl = `${targetUrl}${separator}client_id=${encodeURIComponent(clientId)}` +
    (extId ? `&extension_id=${encodeURIComponent(extId)}` : "") +
    `&worker_id=${encodeURIComponent(WORKER_ID)}`;

  try {
    const ws = new WebSocket(targetUrl);
    socketRuntime.ws = ws;

    ws.addEventListener("open", () => {
      void (async () => {
        if (socketRuntime.ws !== ws) return;
        socketRuntime.connecting = false;
        socketRuntime.reconnectAttempts = 0;
        clearReconnectTimer();
        await appendLog("info", "Connected to local FastAPI gateway: " + settings.wsUrl);
        if (socketRuntime.ws !== ws) return;
        await setSessionStatus({ wsConnected: true, lastError: "" });
        if (socketRuntime.ws !== ws) return;
        startHeartbeatInterval();
        await reportTabStatusToBackend();
      })();
    });

    ws.addEventListener("message", (event) => {
      void (async () => {
        try {
          if (socketRuntime.ws !== ws) return;
          const msg = JSON.parse(String(event.data || "{}"));
          if (socketRuntime.protocol === null &&
            (msg.type === "execute_prompt" || msg.type === "execute_prompt_chunk")) return;
          await handleBackendCommand(msg);
        } catch (err) {
          await appendLog("error", "Invalid WS payload: " + err.message);
        }
      })();
    });

    ws.addEventListener("close", () => {
      void (async () => {
        if (socketRuntime.ws !== ws) return;
        clearHeartbeatInterval();
        const canResume = socketRuntime.protocol === "resume";
        socketRuntime.ws = null;
        socketRuntime.protocol = null;
        socketRuntime.connecting = false;
        swPromptReassembly.clear();
        if (!reconnectGrace) {
          if (canResume && localRequestIds().size) waitForReconnect();
          else endReconnectGrace();
        }
        maybePerformIdleExtensionReload();
        scheduleReconnectWithBackoff();
        await setSessionStatus({ wsConnected: false });
      })();
    });

    ws.addEventListener("error", () => {
      void (async () => {
        if (socketRuntime.ws !== ws) return;
        socketRuntime.connecting = false;
        await setSessionStatus({
          wsConnected: false,
          lastError: "无法连接本地后端 (" + settings.wsUrl + ")，正在按指数退避自动重连；请确认 start.bat / server.py 正在运行。"
        });
      })();
    });
  } catch (err) {
    socketRuntime.connecting = false;
    socketRuntime.ws = null;
    await setSessionStatus({
      wsConnected: false,
      lastError: err.message || "WebSocket 初始化失败"
    });
    scheduleReconnectWithBackoff();
  }
}

function hasVertexWorkspacePath(rawOrPath) {
  return /\/(?:cid|app)\/[^/?#]+/i.test(String(rawOrPath || ""));
}

function isUsableVertexTabUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return false;
  try {
    const u = new URL(rawUrl.trim());
    if (!u.hostname.toLowerCase().endsWith("vertexaisearch.cloud.google.com")) {
      return false;
    }
    const cleanPath = (u.pathname || "").replace(/\/+$/, "");
    return Boolean(cleanPath);
  } catch (_) {
    return false;
  }
}

function normalizeVertexHomeUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return "";
  try {
    const u = new URL(rawUrl.trim());
    if (!u.hostname.toLowerCase().endsWith("vertexaisearch.cloud.google.com")) {
      return "";
    }
    const nextPath = (u.pathname || "")
      .replace(/\/r\/session\/[^/?#]+.*$/i, "")
      .replace(/\/session\/[^/?#]+.*$/i, "")
      .replace(/\/c\/[^/?#]+.*$/i, "")
      .replace(/\/+$/, "");
    if (!nextPath) {
      return "";
    }
    u.pathname = nextPath;
    u.hash = "";
    return u.toString();
  } catch (_) {
    return "";
  }
}

async function rememberVertexHomeUrl(cleanUrl) {
  if (!cleanUrl || !hasVertexWorkspacePath(cleanUrl)) return;
  if (cleanUrl === lastSavedVertexHomeUrl) return;
  lastSavedVertexHomeUrl = cleanUrl;
  try {
    await chrome.storage.local.set({ lastVertexHomeUrl: cleanUrl });
  } catch (_) {}
}

async function resolvePreferredVertexHomeUrl(tabs = [], baseUrlHint = "") {
  const hintClean = normalizeVertexHomeUrl(baseUrlHint);
  if (hintClean && hasVertexWorkspacePath(hintClean)) {
    await rememberVertexHomeUrl(hintClean);
    return hintClean;
  }

  const orderedTabs = Array.isArray(tabs)
    ? tabs.filter((t) => t && t.active).concat(tabs.filter((t) => t && !t.active))
    : [];
  for (const t of orderedTabs) {
    const clean = normalizeVertexHomeUrl((t && t.url) || "");
    if (clean && hasVertexWorkspacePath(clean)) {
      await rememberVertexHomeUrl(clean);
      return clean;
    }
  }

  let storedClean = "";
  try {
    const data = await chrome.storage.local.get("lastVertexHomeUrl");
    storedClean = normalizeVertexHomeUrl(data && data.lastVertexHomeUrl ? data.lastVertexHomeUrl : "");
    if (storedClean && hasVertexWorkspacePath(storedClean)) {
      lastSavedVertexHomeUrl = storedClean;
      return storedClean;
    }
  } catch (_) {}

  if (hintClean) return hintClean;
  for (const t of orderedTabs) {
    const clean = normalizeVertexHomeUrl((t && t.url) || "");
    if (clean) return clean;
  }
  if (storedClean) return storedClean;
  return DEFAULT_VERTEX_HOME_URL;
}

function computeCleanVertexHomeUrl(rawUrl) {
  if (!rawUrl) return "";
  try {
    const u = new URL(rawUrl);
    if (!u.hostname.toLowerCase().endsWith("vertexaisearch.cloud.google.com")) {
      return "";
    }
    const nextPath = u.pathname
      .replace(/\/r\/session\/[^/?#]+.*$/i, "")
      .replace(/\/session\/[^/?#]+.*$/i, "")
      .replace(/\/c\/[^/?#]+.*$/i, "")
      .replace(/\/+$/, "");
    if (nextPath && nextPath !== u.pathname) {
      u.pathname = nextPath;
      u.hash = "";
      return u.toString();
    }
  } catch (_) {}
  return "";
}

function extractVertexSessionIdFromUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return "";
  try {
    const u = new URL(rawUrl.trim());
    if (!u.hostname.toLowerCase().endsWith("vertexaisearch.cloud.google.com")) {
      return "";
    }
    const m = u.pathname.match(/\/(?:r\/session|session|c)\/([^/?#]+)/i);
    return m && m[1] ? decodeURIComponent(m[1]).trim() : "";
  } catch (_) {
    return "";
  }
}

function extractVertexWorkspaceCid(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return "";
  try {
    const u = new URL(rawUrl.trim());
    const m = u.pathname.match(/\/(?:cid|app)\/([^/?#]+)/i);
    return m && m[1] ? m[1] : "";
  } catch (_) {
    return "";
  }
}

function alignSessionUrlWithLiveWorkspace(sessionUrl, tabs = []) {
  if (!sessionUrl || typeof sessionUrl !== "string") return sessionUrl;
  try {
    const target = new URL(sessionUrl.trim());
    const targetCid = extractVertexWorkspaceCid(sessionUrl);
    if (!targetCid) return sessionUrl.trim();
    const ordered = Array.isArray(tabs)
      ? tabs.filter((t) => t && t.active).concat(tabs.filter((t) => t && !t.active))
      : [];
    for (const t of ordered) {
      if (!t || !t.url) continue;
      if (extractVertexWorkspaceCid(t.url) !== targetCid) continue;
      const live = new URL(t.url);
      const liveAcctMatch = live.pathname.match(/^\/u\/(\d+)\//i);
      const targetAcctMatch = target.pathname.match(/^\/u\/(\d+)\//i);
      if (liveAcctMatch && targetAcctMatch && liveAcctMatch[1] !== targetAcctMatch[1]) {
        target.pathname = target.pathname.replace(/^\/u\/\d+\//i, `/u/${liveAcctMatch[1]}/`);
        return target.toString();
      }
      if (liveAcctMatch && !targetAcctMatch) {
        target.pathname = `/u/${liveAcctMatch[1]}${target.pathname}`;
        return target.toString();
      }
      break;
    }
  } catch (_) {}
  return sessionUrl.trim();
}

async function brieflyWakeBackgroundTabForHydration(tabId, holdMs = 240) {
  return withTabActivationLock(async () => {
    let prevActiveId = null;
    try {
      const targetTab = await chrome.tabs.get(tabId);
      if (!targetTab || targetTab.active) return;
      if (targetTab.windowId !== undefined) {
        const activeInWin = await chrome.tabs.query({ active: true, windowId: targetTab.windowId });
        if (activeInWin.length > 0 && activeInWin[0].id !== tabId) {
          prevActiveId = activeInWin[0].id;
        }
      }
      await chrome.tabs.update(tabId, { active: true });
      await new Promise((r) => setTimeout(r, holdMs));
      if (prevActiveId) {
        try {
          await chrome.tabs.update(prevActiveId, { active: true });
        } catch (_) {}
      }
    } catch (_) {}
  });
}

async function waitForSessionPageReady(tabId, targetSessionId, timeoutMs = 12000, options = {}) {
  const requireHistory = Boolean(options && options.requireHistory);
  const startedAt = Date.now();
  const baseTimeoutMs = Math.max(400, Number(timeoutMs) || 12000);
  let deadline = startedAt + baseTimeoutMs;
  let lastUrl = "";
  let lastTitle = "";
  let lastActiveModel = "";
  let sawMatchingShellWithoutHistory = false;
  let wokeHiddenTab = false;
  let reloaded = false;
  let reloadCompletedAt = 0;
  let wokeAfterReload = false;
  let previousHistoryReady = false;
  let blankSince = null;
  while (Date.now() < deadline) {
    if (options.isCancelled?.()) throw new Error("请求已取消");
    let latestTab = null;
    try {
      latestTab = await chrome.tabs.get(tabId);
      if (latestTab) {
        lastUrl = latestTab.url || lastUrl;
        lastTitle = latestTab.title || lastTitle;
      }
    } catch (_) {}

    let diag = null;
    try {
      diag = await sendTabMessageBounded(tabId, { type: "GEB_DIAGNOSE_PAGE", readinessOnly: true },
        Math.min(6500, deadline - Date.now()));
    } catch (_) {}
    if (!diag?.ok && latestTab?.status !== "loading") await ensureScriptsInjected(tabId);

    let historyReady = false;
    if (diag && diag.ok && latestTab?.status !== "loading") {
      lastUrl = diag.url || lastUrl;
      lastTitle = diag.title || lastTitle;
      if (diag.activeModel) {
        lastActiveModel = diag.activeModel;
      }
      if (diag.sessionErrorDetected) {
        return {
          ok: false,
          session_error: true,
          tab_url: lastUrl,
          tab_title: lastTitle,
          active_model: lastActiveModel,
          error: "历史会话不存在或无法加载"
        };
      }
      const currentSid = extractVertexSessionIdFromUrl(lastUrl);
      if (targetSessionId) {
        if (!currentSid && Date.now() - startedAt >= 800) {
          return {
            ok: false,
            redirected: true,
            tab_url: lastUrl,
            tab_title: lastTitle,
            active_model: lastActiveModel,
            error: "历史会话已被重定向回空白首页"
          };
        }
        if (currentSid && currentSid !== targetSessionId && Date.now() - startedAt >= 1200) {
          return {
            ok: false,
            redirected: true,
            tab_url: lastUrl,
            tab_title: lastTitle,
            active_model: lastActiveModel,
            error: "历史会话已跳转至其他会话地址"
          };
        }
        if (currentSid === targetSessionId && diag.inputFound) {
          const historyCount =
            (Number(diag.assistantBlocksCount) || 0) + (Number(diag.userTurnsCount) || 0);
          if (!requireHistory) {
            return {
              ok: true,
              tab_url: lastUrl,
              tab_title: lastTitle,
              active_model: lastActiveModel
            };
          }
          historyReady = historyCount > 0;
          if (historyReady && previousHistoryReady) {
            return {
              ok: true,
              history_verified: true,
              history_count: historyCount,
              tab_url: lastUrl,
              tab_title: lastTitle,
              active_model: lastActiveModel
            };
          }
          if (!historyReady) sawMatchingShellWithoutHistory = true;
        }
      } else if (diag.inputFound) {
        return {
          ok: true,
          tab_url: lastUrl,
          tab_title: lastTitle,
          active_model: lastActiveModel
        };
      }
    }
    previousHistoryReady = historyReady;
    const matchingDocument = targetSessionId && latestTab?.status === "complete" &&
      !latestTab.pendingUrl && extractVertexSessionIdFromUrl(latestTab.url) === targetSessionId;
    if (!options.passive && matchingDocument && !historyReady) {
      const isTabHidden = Boolean(diag?.hidden || (latestTab && !latestTab.active));
      if (!reloaded && !wokeHiddenTab && isTabHidden && Date.now() - startedAt >= 1500) {
        wokeHiddenTab = true;
        await brieflyWakeBackgroundTabForHydration(tabId, 260);
      } else if (
        reloaded &&
        !wokeAfterReload &&
        isTabHidden &&
        reloadCompletedAt > 0 &&
        Date.now() - reloadCompletedAt >= 1500
      ) {
        wokeAfterReload = true;
        await brieflyWakeBackgroundTabForHydration(tabId, 260);
      }
    }
    if (matchingDocument && !historyReady) blankSince ??= Date.now();
    else blankSince = null;
    const blankGraceMs = baseTimeoutMs >= 12000 ? 10000 : 3000;
    const reloadReserveMs = baseTimeoutMs >= 20000 ? 8000 : 0;
    if (!options.passive && !reloaded && blankSince !== null && Date.now() - blankSince >= blankGraceMs &&
        Date.now() < deadline - reloadReserveMs) {
      const current = await chrome.tabs.get(tabId);
      if (current?.status === "complete" && !current.pendingUrl &&
          extractVertexSessionIdFromUrl(current.url) === targetSessionId && !options.isCancelled?.()) {
        reloaded = true;
        verifiedTabBridges.delete(tabId);
        const reloadWaitBudget = Math.max(1, deadline - Date.now() - reloadReserveMs);
        const loaded = waitForTabComplete(tabId, reloadWaitBudget);
        await chrome.tabs.reload(tabId);
        await loaded;
        reloadCompletedAt = Date.now();
        continue;
      }
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  return {
    ok: false,
    empty_history: sawMatchingShellWithoutHistory,
    tab_url: lastUrl,
    tab_title: lastTitle,
    active_model: lastActiveModel,
    error: sawMatchingShellWithoutHistory
      ? "历史会话页面未加载出任何历史对话记录"
      : "等待历史会话输入框就绪超时"
  };
}

function waitForTabComplete(tabId, timeoutMs = 12000) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve();
    };
    const listener = (updatedTabId, changeInfo) => {
      if (updatedTabId === tabId && changeInfo.status === "complete") {
        finish();
      }
    };
    const timer = setTimeout(finish, timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
  });
}

async function cleanOneIdleTab() {
  if (!idleCandidates.size || idleRefreshes.size || !(await getSettings()).enabled) return;
  const { managedTabs } = await classifyAllVertexTabs();
  for (const { id } of managedTabs) {
    const candidate = idleCandidates.get(id);
    if (!candidate || Date.now() - candidate.at < 600000 || isTabCurrentlyBusy(id) ||
        cancellingByTab.has(id) || requestEvents.has(candidate.requestId) ||
        finishingRequests.has(candidate.requestId)) continue;
    const eligible = tab => tab && !tab.active && !tab.discarded && !tab.pendingUrl &&
      tab.status === "complete" && tab.url === candidate.url;
    if (!eligible(await chrome.tabs.get(id))) continue;
    const probe = await sendTabMessageBounded(id, { type: "GEB_IDLE_SAFE" }, 2000).catch(() => null);
    if (probe?.safe !== true || probe.url !== candidate.url) {
      if (!candidate.deferred) sendWsJson({type:"log", level:"info", message:"Idle refresh deferred #" + id});
      candidate.deferred = true;
      continue;
    }
    const tab = await chrome.tabs.get(id);
    if (!eligible(tab) || idleCandidates.get(id) !== candidate || Date.now() - candidate.at < 600000 || idleRefreshes.size ||
        isTabCurrentlyBusy(id) || cancellingByTab.has(id)) continue;
    idleCandidates.delete(id);
    const job = { url: tab.url, title: tab.title };
    idleRefreshes.set(id, job);
    job.done = Promise.resolve().then(async () => {
      const loaded = waitForTabComplete(id, 12000);
      await chrome.tabs.reload(id);
      await loaded;
      const verify = () => waitForSessionPageReady(id, extractVertexSessionIdFromUrl(job.url),
        12000, { requireHistory: true, passive: true });
      let restored = await verify();
      if (restored.redirected && !job.activated) {
        const current = await chrome.tabs.get(id);
        if (!job.activated && !current.active && !current.pendingUrl && current.status === "complete" &&
            current.url === computeCleanVertexHomeUrl(job.url)) {
          const retry = waitForTabComplete(id, 12000);
          await chrome.tabs.update(id, { url: job.url });
          await retry;
          restored = await verify();
        }
      }
      if (!restored.history_verified || restored.tab_url !== job.url) {
        throw new Error("原会话或历史未通过验证");
      }
      sendWsJson({type:"log", level:"info", message:"Idle refresh verified #" + id});
    }).catch(err => {
      if (idleRefreshes.get(id) === job) unverifiedIdleSessions.set(id, job.url);
      return appendLog("warn", "Idle refresh #" + id + ": " + err.message);
    })
      .finally(() => {
        idleRefreshes.delete(id);
        maybePerformIdleExtensionReload();
        void reportTabStatusToBackend().catch(() => {});
      });
    return job.done;
  }
}

async function prepareTabForBackgroundExecution(tab, options = {}) {
  idleCandidates.delete(tab.id);
  const refresh = idleRefreshes.get(tab.id);
  if (refresh) await refresh.done;
  if (options.isCancelled?.()) throw new Error("请求已取消");
  const unverified = unverifiedIdleSessions.get(tab.id);
  const expectedSessionId = String(options.expectedSessionId ||
    (options.continuation && extractVertexSessionIdFromUrl(unverified)) || "").trim();
  const requireExistingHistory = Boolean(options.requireExistingHistory || (options.continuation && unverified));
  let freshTab = tab;
  try {
    freshTab = await chrome.tabs.get(tab.id);
  } catch (_) {}

  await syncTabDiscardPolicy(await classifyAllVertexTabs());

  // If Chrome Memory Saver discarded/unloaded the background tab, reload it silently.
  // Note: Do NOT force `active: true` here so multiple tabs in the same Chrome window
  // can run concurrently in the background without stealing tab focus from each other!
  if (freshTab.discarded || freshTab.status === "unloaded") {
    await appendLog("info", `Waking discarded background tab #${freshTab.id}...`);
    const reloadWait = waitForTabComplete(freshTab.id, 15000);
    await chrome.tabs.reload(freshTab.id);
    await reloadWait;
    await new Promise((r) => setTimeout(r, 650));
    await ensureScriptsInjected(freshTab.id);
    try {
      freshTab = await chrome.tabs.get(freshTab.id);
    } catch (_) {}
  }

  if (expectedSessionId || requireExistingHistory) {
    const targetSid = expectedSessionId || extractVertexSessionIdFromUrl(freshTab.url || "");
    if (!targetSid) throw new Error("ERR_EMPTY_SESSION_FOR_DELTA: 当前标签页缺少历史会话地址");
    const timeoutMs = globalThis.__GEB_WAKE_PROBE_TIMEOUT_MS__ ?? 20000;
    const ready = await waitForSessionPageReady(freshTab.id, targetSid, timeoutMs, {
      requireHistory: requireExistingHistory,
      isCancelled: options.isCancelled
    });
    if (!ready.ok) {
      if (ready.redirected || ready.session_error) throw new Error(`ERR_EMPTY_SESSION_FOR_DELTA: ${ready.error}`);
      throw new Error(ready.error);
    }
    if (ready.active_model) {
      const prevMeta = runtimeTabMeta.get(freshTab.id) || {};
      runtimeTabMeta.set(freshTab.id, { ...prevMeta, activeModel: ready.active_model });
    }
  }

  if (unverified && (options.continuation || options.reset)) unverifiedIdleSessions.delete(tab.id);
  return freshTab;
}

async function spawnParallelWorkerTab(baseUrlHint = "", preserveSessionUrl = false) {
  const cls = await classifyAllVertexTabs();
  const allVertexTabs = cls.allTabs;
  const maxTabs = cls.maxTabs;
  if (cls.managedTabs.length >= maxTabs) {
    throw new Error(`已达到最大并行标签页上限 (${maxTabs})`);
  }

  let targetUrl = "";
  if (preserveSessionUrl && isUsableVertexTabUrl(baseUrlHint)) {
    targetUrl = alignSessionUrlWithLiveWorkspace(baseUrlHint.trim(), allVertexTabs);
  } else {
    targetUrl = await resolvePreferredVertexHomeUrl(allVertexTabs, baseUrlHint);
  }

  const createOpts = { url: targetUrl, active: false };
  if (allVertexTabs.length > 0 && allVertexTabs[0].windowId !== undefined) {
    createOpts.windowId = allVertexTabs[0].windowId;
  }

  const created = await chrome.tabs.create(createOpts);
  if (!created || !created.id) {
    throw new Error("无法创建新的后台工作标签页");
  }

  const loadPromise =
    created.status === "complete" ? Promise.resolve() : waitForTabComplete(created.id, 14000);
  managedTabOrder.add(created.id);
  await syncTabDiscardPolicy(await classifyAllVertexTabs());
  await loadPromise;
  await new Promise((r) => setTimeout(r, 600));

  const targetSid = preserveSessionUrl ? extractVertexSessionIdFromUrl(targetUrl) : "";
  let sessionProbe = null;
  let sessionRestored = undefined;
  if (targetSid) {
    const probeTimeoutMs =
      typeof globalThis.__GEB_SPAWN_PROBE_TIMEOUT_MS__ === "number"
        ? globalThis.__GEB_SPAWN_PROBE_TIMEOUT_MS__
        : 24000;
    sessionProbe = await waitForSessionPageReady(created.id, targetSid, probeTimeoutMs, {
      requireHistory: true
    });
    sessionRestored = Boolean(sessionProbe.ok);
    if (sessionProbe.active_model) {
      const prevMeta = runtimeTabMeta.get(created.id) || {};
      runtimeTabMeta.set(created.id, { ...prevMeta, activeModel: sessionProbe.active_model });
    }
    if (!sessionProbe.ok) {
      if (!sessionProbe.redirected && !sessionProbe.session_error) {
        throw new Error(sessionProbe.error);
      }
      const cleanHomeUrl =
        computeCleanVertexHomeUrl(targetUrl) ||
        (await resolvePreferredVertexHomeUrl(allVertexTabs, baseUrlHint));
      if (cleanHomeUrl && extractVertexSessionIdFromUrl(sessionProbe.tab_url || targetUrl)) {
        const resetWait = waitForTabComplete(created.id, 12000);
        await chrome.tabs.update(created.id, { url: cleanHomeUrl });
        await resetWait;
        await new Promise((r) => setTimeout(r, 500));
        await ensureTabBridgeReady(created.id);
      }
    }
  } else {
    await ensureTabBridgeReady(created.id);
  }

  let latest = created;
  try {
    latest = await chrome.tabs.get(created.id);
  } catch (_) {}

  await appendLog("info", `Spawned parallel worker tab #${latest.id}`);
  await reportTabStatusToBackend();
  const resolvedTabUrl =
    sessionRestored === false
      ? latest.url || computeCleanVertexHomeUrl(targetUrl)
      : (sessionProbe && sessionProbe.tab_url) || latest.url || targetUrl;
  return {
    tab_id: latest.id,
    tab_url: resolvedTabUrl,
    tab_title: (sessionProbe && sessionProbe.tab_title) || latest.title || "Gemini Enterprise",
    active_model: (sessionProbe && sessionProbe.active_model) || "",
    ...(sessionRestored !== undefined ? { session_restored: sessionRestored } : {}),
    ready: true
  };
}

async function resetTabChatWithFallback(tab) {
  const preCleanUrl = computeCleanVertexHomeUrl(tab.url || "");

  // Full navigation drops the old document, including on foreground workers.
  if (preCleanUrl && extractVertexSessionIdFromUrl(tab.url)) {
    const loadPromise = waitForTabComplete(tab.id, 12000);
    await chrome.tabs.update(tab.id, { url: preCleanUrl });
    await loadPromise;
    await new Promise((r) => setTimeout(r, 650));
    await ensureScriptsInjected(tab.id);
    const current = await chrome.tabs.get(tab.id);
    if (current.status === "complete" && !current.pendingUrl && current.url === preCleanUrl) return true;
    throw new Error("新会话首页未就绪，已停止发送");
  }

  await ensureScriptsInjected(tab.id);
  let inPageResult = null;
  try {
    inPageResult = await sendTabMessageBounded(tab.id, { type: "GEB_TRIGGER_NEW_CHAT" }, 10000);
  } catch (_) {}

  if (inPageResult && inPageResult.cleared) {
    await appendLog(
      "info",
      `New chat reset succeeded in-page (${inPageResult.method || "button"})`
    );
    return true;
  }

  // Hard fallback: navigate to clean /u/<n>/home/cid/<cid> URL without /r/session/<id>
  const targetCleanUrl =
    (inPageResult && inPageResult.cleanUrl) || preCleanUrl;
  if (targetCleanUrl && targetCleanUrl !== tab.url) {
    await appendLog("info", "Navigating tab to clean New Chat URL: " + targetCleanUrl);
    const loadPromise = waitForTabComplete(tab.id, 12000);
    await chrome.tabs.update(tab.id, { url: targetCleanUrl });
    await loadPromise;
    await new Promise((r) => setTimeout(r, 700));
    await ensureScriptsInjected(tab.id);
    return true;
  }

  return Boolean(inPageResult && inPageResult.ok);
}

const LARGE_REPLY_THRESHOLD = 24576;
const TAB_IPC_CHUNK_SIZE = 24576;
function assembleChunks(entry, total) {
  if (!entry || !Number.isInteger(total) || total < 1 || total > 10000 || entry.total !== total || entry.parts.length !== total) {
    throw new Error("传输分段缺失或数量不一致，已停止处理不完整内容。");
  }
  const parts = Array.from({length: total}, (_, index) => entry.parts[index]);
  if (parts.some(part => typeof part !== "string")) {
    throw new Error("传输分段缺失，已停止处理不完整内容。");
  }
  return parts.join("");
}

const swPromptReassembly = new Map();
const swReplyReassembly = new Map();

function deriveCallbackUrlFromWs(wsUrl) {
  try {
    const u = new URL(wsUrl || DEFAULT_SETTINGS.wsUrl);
    const proto = u.protocol === "wss:" ? "https:" : "http:";
    return `${proto}//${u.host}/api/bridge/callback`;
  } catch (_) {
    return "http://127.0.0.1:8000/api/bridge/callback";
  }
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunk = 0x8000;
  const parts = [];
  for (let i = 0; i < bytes.length; i += chunk) {
    parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunk)));
  }
  return btoa(parts.join(""));
}

const ATTACHMENT_IPC_CHUNK_SIZE = 196608;

async function prepareAttachmentsForTab(tabId, requestId, rawAttachments) {
  const list = Array.isArray(rawAttachments) ? rawAttachments : [];
  if (list.length === 0) return [];
  const prepared = [];
  for (let idx = 0; idx < list.length; idx += 1) {
    const att = { ...list[idx] };
    let dataUrl = String(att.data_url || "");
    if (!dataUrl && att.fetch_url) {
      const resp = await fetch(att.fetch_url);
      if (!resp.ok) {
        throw new Error(`拉取本地暂存附件失败 (${att.name || idx}): HTTP ${resp.status}`);
      }
      const buf = await resp.arrayBuffer();
      const mime = att.mime_type || resp.headers.get("content-type") || "application/octet-stream";
      dataUrl = `data:${mime};base64,${arrayBufferToBase64(buf)}`;
    }
    if (dataUrl.length > ATTACHMENT_IPC_CHUNK_SIZE) {
      const attKey = `${requestId}:${idx}`;
      const totalChunks = Math.ceil(dataUrl.length / ATTACHMENT_IPC_CHUNK_SIZE);
      for (let c = 0; c < totalChunks; c += 1) {
        await chrome.tabs.sendMessage(tabId, {
          type: "GEB_ATTACHMENT_CHUNK",
          att_key: attKey,
          chunk_index: c,
          total_chunks: totalChunks,
          data: dataUrl.slice(c * ATTACHMENT_IPC_CHUNK_SIZE, (c + 1) * ATTACHMENT_IPC_CHUNK_SIZE)
        });
      }
      prepared.push({
        ...att,
        data_url: "",
        chunked_att_key: attKey,
        total_chunks: totalChunks
      });
    } else {
      prepared.push({ ...att, data_url: dataUrl });
    }
  }
  return prepared;
}

async function deliverResultToBackend(eventData) {
  const requestId = eventData.request_id;
  if (cancelledRequestIds.has(requestId) || finishedRequestIds.has(requestId) || finishingRequests.has(requestId)) return;
  const state = requestEvents.get(requestId);
  const terminal = eventData.type === "request_complete" || eventData.type === "request_error";
  if (state?.terminalSeq) return;
  if (state && !terminal) {
    if (eventData.type === "request_progress") {
      const submitted = eventData.submitted === true || eventData.dom_len > 0 || eventData.net_len > 0;
      const tabReset = Boolean(eventData.tab_reset);
      const newEvidence = (submitted && !state.submitted) || (tabReset && !state.tabReset);
      if (!newEvidence && socketRuntime.protocol !== "resume") return;
      state.submitted ||= submitted;
      state.tabReset ||= tabReset;
    }
    sendRequestEvent(eventData);
    return;
  }
  if (terminal) {
    finishingRequests.add(requestId);
    const id = busyRequestsByTab.get(requestId);
    if (id && eventData.type === "request_complete" && extractVertexSessionIdFromUrl(eventData.tab_url)) {
      idleCandidates.set(id, { requestId, url: eventData.tab_url, at: Date.now() });
      sendWsJson({type:"log", level:"info", message:"Idle timer started #" + id});
    }
    if (busyRequestsByTab.delete(requestId)) void broadcastTabTakeoverStates();
  }
  try {
    await forwardResult(eventData, state);
  } finally {
    if (terminal) {
      finishingRequests.delete(requestId);
      if (!requestEvents.has(requestId)) rememberRequestId(finishedRequestIds, requestId);
      maybePerformIdleExtensionReload();
    }
  }
}

function waitForHttpResultLane(requestId, state) {
  if (!state) return Promise.resolve(true);
  return new Promise(resolve => {
    const finish = available => {
      clearTimeout(timer);
      delete state.wakeHttp;
      resolve(available);
    };
    const timer = setTimeout(() => finish(false), RECONNECT_GRACE_MS);
    state.wakeHttp = () => {
      if (requestEvents.get(requestId) !== state) finish(false);
      else if (!state.frames.size && socketRuntime.protocol === "resume" &&
        socketRuntime.ws?.readyState === WebSocket.OPEN) finish(true);
    };
    state.wakeHttp();
  });
}

async function forwardResult(eventData, state) {
  const requestId = eventData.request_id;
  const replyStr = String(eventData.reply || "");
  const hasMediaOutputs = (eventData.output_images || []).length > 0 || (eventData.output_files || []).length > 0;
  if (eventData.type === "request_complete" && (replyStr.length > LARGE_REPLY_THRESHOLD || hasMediaOutputs)) {
    const settings = await getSettings();
    const clientId = await getClientId();
    const callbackUrl = eventData.callback_url || deriveCallbackUrlFromWs(settings.wsUrl);
    try {
      // The HTTP terminal result must follow all previously sent WebSocket frames.
      const httpReady = await waitForHttpResultLane(requestId, state);
      if (state && requestEvents.get(requestId) !== state) return;
      const resp = httpReady && !cancelledRequestIds.has(requestId) && await fetch(callbackUrl, {
        method: "POST",
        signal: globalThis.AbortSignal?.timeout?.(RECONNECT_GRACE_MS),
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          client_id: clientId,
          tab_id: eventData.tab_id || null,
          request_id: eventData.request_id,
          reply: replyStr,
          citations: eventData.citations || [],
          source: eventData.source || "http_callback",
          output_images: eventData.output_images || [],
          output_files: eventData.output_files || [],
          active_model: eventData.active_model || null,
          tab_url: eventData.tab_url || null,
          tab_title: eventData.tab_title || null
        })
      });
      if (resp?.ok) {
        removeRequestEvents(requestId);
        return;
      }
    } catch (_) {
      // Fallback to chunked WebSocket frames below if HTTP callback fails
    }

    if (state && requestEvents.get(requestId) !== state) return;
    if (!state && socketRuntime.ws?.readyState !== WebSocket.OPEN) {
      await ensureWebSocketConnected(false);
    }
    const chunkSize = 24576;
    const totalChunks = Math.ceil(replyStr.length / chunkSize);
    for (let i = 0; i < totalChunks; i += 1) {
      if (!sendRequestEvent({
        type: "reply_chunk",
        request_id: requestId,
        chunk_index: i,
        total_chunks: totalChunks,
        data: replyStr.slice(i * chunkSize, (i + 1) * chunkSize)
      })) return;
    }
    sendRequestEvent({
      ...eventData,
      reply: "",
      chunked: totalChunks > 0,
      total_chunks: totalChunks
    });
    return;
  }

  if (!state && socketRuntime.ws?.readyState !== WebSocket.OPEN) {
    await ensureWebSocketConnected(false);
  }
  sendRequestEvent(eventData);
}

async function handleBackendCommand(msg) {
  const type = msg.type || "";
  if (type === "duplicate_extension_detected") {
    await handleDuplicateExtensionDetected(msg);
    return;
  }
  if (Array.isArray(msg.busy_tab_ids)) {
    applyBackendBusyTabIds(msg.busy_tab_ids);
  }
  if (type === "welcome") {
    acceptWelcome(msg);
    return;
  }
  if (type === "request_event_ack") {
    if (socketRuntime.protocol === "resume") acknowledgeRequestEvents(msg.request_id, msg.request_event_seq);
    return;
  }
  if (type === "sync_busy_tabs" || type === "pong" || type === "ack") {
    return;
  }
  if (type === "ping") {
    await reportTabStatusToBackend();
    return;
  }

  if (type === "set_max_parallel_tabs") {
    const nextMax = normalizeMaxParallelTabs(msg.max_parallel_tabs, 10);
    const patch = { maxParallelTabs: nextMax };
    if (typeof msg.auto_spawn_tabs === "boolean") {
      patch.autoSpawnTabs = msg.auto_spawn_tabs;
    }
    await chrome.storage.local.set(patch);
    await reportTabStatusToBackend();
    sendWsJson({
      type: "set_max_parallel_tabs_ack",
      ok: true,
      max_parallel_tabs: nextMax
    });
    return;
  }

  if (type === "reload_extension") {
    if (msg.when_idle) {
      pendingIdleExtensionReload = true;
      sendWsJson({ type: "reload_extension_ack", ok: true, deferred: !canReloadExtension() });
      maybePerformIdleExtensionReload();
      return;
    }
    sendWsJson({ type: "reload_extension_ack", ok: true });
    if (typeof chrome.runtime?.reload === "function") {
      setTimeout(() => {
        try {
          chrome.runtime.reload();
        } catch (_) {}
      }, 120);
    }
    return;
  }

  if (type === "spawn_tab") {
    const spawnId = msg.spawn_id || "";
    try {
      const spawned = await spawnParallelWorkerTab(
        msg.base_url || "",
        Boolean(msg.preserve_session_url)
      );
      sendWsJson({
        type: "spawn_tab_result",
        spawn_id: spawnId,
        ok: true,
        tab: spawned
      });
    } catch (err) {
      await appendLog("warn", `Auto-spawn tab skipped: ${err.message}`);
      sendWsJson({
        type: "spawn_tab_result",
        spawn_id: spawnId,
        ok: false,
        error: err.message
      });
    }
    return;
  }

  if (type === "reset_tab") {
    const resetId = msg.reset_id || "";
    try {
      const rawTab = await findTargetVertexTab(msg.tab_id);
      if (!rawTab || !rawTab.id) {
        throw new Error("未找到对应的 Google 工作标签页");
      }
      if (cancellingByTab.has(rawTab.id)) {
        await cancellingByTab.get(rawTab.id);
      }
      const tab = await prepareTabForBackgroundExecution(rawTab);
      const ok = await resetTabChatWithFallback(tab);
      await reportTabStatusToBackend();
      sendWsJson({
        type: "reset_tab_result",
        reset_id: resetId,
        ok: Boolean(ok),
        tab_id: tab.id
      });
    } catch (err) {
      sendWsJson({
        type: "reset_tab_result",
        reset_id: resetId,
        ok: false,
        error: err.message
      });
    }
    return;
  }

  if (type === "open_session") {
    const openId = msg.open_id || "";
    const rawSessionUrl = String(msg.session_url || "").trim();
    const targetSid = extractVertexSessionIdFromUrl(rawSessionUrl);
    const requireHistory = msg.require_history !== false;
    const openTimeoutMs = Number(msg.timeout_ms) || 24000;
    try {
      if (!rawSessionUrl || !rawSessionUrl.startsWith("https://vertexaisearch.cloud.google.com") || !targetSid) {
        throw new Error("无效的历史会话地址");
      }
      const rawTab = await findTargetVertexTab(msg.tab_id);
      if (!rawTab || !rawTab.id) {
        throw new Error("未找到对应的 Google 工作标签页");
      }
      if (cancellingByTab.has(rawTab.id)) {
        await cancellingByTab.get(rawTab.id);
      }
      const cls = await classifyAllVertexTabs();
      const sessionUrl = alignSessionUrlWithLiveWorkspace(rawSessionUrl, cls.allTabs);
      const tab = await prepareTabForBackgroundExecution(rawTab);
      const currentSid = extractVertexSessionIdFromUrl(tab.url || "");
      if (currentSid !== targetSid || (tab.url && tab.url !== sessionUrl && sessionUrl !== rawSessionUrl)) {
        const loadPromise = waitForTabComplete(tab.id, 14000);
        await chrome.tabs.update(tab.id, { url: sessionUrl });
        await loadPromise;
        await new Promise((r) => setTimeout(r, 450));
      }
      const readyRes = await waitForSessionPageReady(tab.id, targetSid, openTimeoutMs, {
        requireHistory
      });
      if (readyRes.active_model) {
        const prevMeta = runtimeTabMeta.get(tab.id) || {};
        runtimeTabMeta.set(tab.id, { ...prevMeta, activeModel: readyRes.active_model });
      }
      let finalTabUrl = readyRes.tab_url || "";
      if (readyRes.redirected || readyRes.session_error) {
        let curTab = tab;
        try {
          curTab = (await chrome.tabs.get(tab.id)) || tab;
        } catch (_) {}
        const lingeringUrl = (curTab && curTab.url) || finalTabUrl || sessionUrl;
        if (extractVertexSessionIdFromUrl(lingeringUrl)) {
          const cleanHomeUrl =
            computeCleanVertexHomeUrl(lingeringUrl) ||
            (await resolvePreferredVertexHomeUrl(cls.allTabs, lingeringUrl));
          if (cleanHomeUrl) {
            const resetWait = waitForTabComplete(tab.id, 12000);
            await chrome.tabs.update(tab.id, { url: cleanHomeUrl });
            await resetWait;
            await new Promise((r) => setTimeout(r, 450));
            await ensureScriptsInjected(tab.id);
            finalTabUrl = cleanHomeUrl;
          }
        }
      }
      sendWsJson({
        type: "open_session_result",
        open_id: openId,
        ok: Boolean(readyRes.ok),
        redirected: Boolean(readyRes.redirected),
        session_error: Boolean(readyRes.session_error),
        empty_history: Boolean(readyRes.empty_history),
        tab_id: tab.id,
        tab_url: finalTabUrl,
        tab_title: readyRes.tab_title || "",
        active_model: readyRes.active_model || "",
        error: readyRes.ok ? undefined : (readyRes.error || "历史会话未能打开或已被重定向")
      });
      await reportTabStatusToBackend().catch(() => {});
    } catch (err) {
      sendWsJson({
        type: "open_session_result",
        open_id: openId,
        ok: false,
        error: err && err.message ? err.message : String(err)
      });
      await reportTabStatusToBackend().catch(() => {});
    }
    return;
  }

  if (type === "execute_prompt_chunk") {
    // Buffer chunks safely inside Service Worker FIRST so any subsequent tab wake/reload/new_chat
    // navigation during `execute_prompt` NEVER wipes buffered prompt chunks!
    if (!msg.request_id || cancelledRequestIds.has(msg.request_id) || finishedRequestIds.has(msg.request_id) ||
      preparingRequests.has(msg.request_id) || busyRequestsByTab.has(msg.request_id) ||
      requestEvents.has(msg.request_id) || finishingRequests.has(msg.request_id)) return;
    let entry = swPromptReassembly.get(msg.request_id);
    if (!entry) {
      entry = { parts: [], total: msg.total_chunks || 0 };
      swPromptReassembly.set(msg.request_id, entry);
    }
    entry.parts[msg.chunk_index] = msg.data || "";
    if (msg.total_chunks) entry.total = msg.total_chunks;
    return;
  }

  if (type === "execute_prompt") {
    const requestId = msg.request_id;
    if (!requestId || cancelledRequestIds.has(requestId) || finishedRequestIds.has(requestId)) return;
    if (preparingRequests.has(requestId) || busyRequestsByTab.has(requestId) ||
      requestEvents.has(requestId) || finishingRequests.has(requestId)) return;
    const preparation = { cancelled: false };
    preparingRequests.set(requestId, preparation);
    if (socketRuntime.protocol === "resume") {
      requestEvents.set(requestId, { nextSeq: 1, sentThrough: 0, bytes: 0, frames: new Map() });
    }
    let tabResetDone = false;
    try {
      let assembledPrompt = String(msg.prompt || "");
      const entry = swPromptReassembly.get(requestId);
      swPromptReassembly.delete(requestId);
      if (msg.chunked) {
        const total = msg.total_chunks || (entry ? entry.total : 0);
        assembledPrompt = assembleChunks(entry, total);
      }

      const rawTab = await findTargetVertexTab(msg.tab_id);
      if (preparation.cancelled || cancelledRequestIds.has(requestId)) return;
      if (!rawTab || !rawTab.id) {
        await deliverResultToBackend({
          type: "request_error",
          request_id: requestId,
          submitted: false,
          tab_reset: false,
          error: "未找到已打开的 https://vertexaisearch.cloud.google.com 标签页。"
        });
        return;
      }
      if (cancellingByTab.has(rawTab.id)) {
        await cancellingByTab.get(rawTab.id);
      }
      if (preparation.cancelled || cancelledRequestIds.has(requestId)) return;
      if (msg.supersede_stale) {
        let evictedStale = false;
        for (const [staleReqId, staleTabId] of Array.from(busyRequestsByTab.entries())) {
          if (staleTabId === rawTab.id) {
            cancelLocalRequest(staleReqId, 0, 0);
            evictedStale = true;
          }
        }
        if (evictedStale) {
          await scheduleTabCancelBarrier(rawTab.id, "", 2500);
        }
      }
      if (preparation.cancelled) return;
      if (Array.from(busyRequestsByTab.values()).includes(rawTab.id)) {
        throw new Error("该 Google 标签页仍在处理上一项请求");
      }

      busyRequestsByTab.set(requestId, rawTab.id);
      sendWsJson({ type: "request_ack", request_id: requestId, tab_id: rawTab.id });
      void broadcastTabTakeoverStates();

      let tab = await prepareTabForBackgroundExecution(rawTab, {
        continuation: !msg.reset_chat,
        reset: Boolean(msg.reset_chat),
        expectedSessionId: msg.reset_chat ? "" : String(msg.expected_session_id || ""),
        requireExistingHistory: !msg.reset_chat && Boolean(msg.require_existing_history),
        isCancelled: () => preparation.cancelled
      });

      await appendLog(
        "info",
        `Dispatching request ${String(requestId).slice(0, 8)} to tab #${tab.id}` +
          ` [len=${assembledPrompt.length}]` +
          (tab.active ? "" : " [bg]") +
          (msg.target_model ? ` [model=${msg.target_model}]` : "") +
          (msg.reset_chat ? " [new_chat]" : "")
      );

      if (preparation.cancelled) return;
      let remainingResetChat = Boolean(msg.reset_chat);
      if (remainingResetChat) {
        if (reconnectGrace) await reconnectGrace.promise;
        if (preparation.cancelled) return;
        const resetDone = await resetTabChatWithFallback(tab);
        if (resetDone) {
          tabResetDone = true;
          remainingResetChat = false;
          try {
            tab = (await chrome.tabs.get(tab.id)) || tab;
          } catch (_) {}
          if (!preparation.cancelled && requestEvents.has(requestId)) {
            await deliverResultToBackend({ type: "request_progress", request_id: requestId, tab_id: tab.id,
              submitted: false, tab_reset: true });
          }
        }
      }

      if (preparation.cancelled) return;
      await ensureTabBridgeReady(tab.id);
      const settings = await getSettings();
      if (preparation.cancelled) return;
      const callbackUrl = msg.callback_url || deriveCallbackUrlFromWs(settings.wsUrl);

      const dispatchToReadyTab = async () => {
        const tabAttachments = await prepareAttachmentsForTab(tab.id, requestId, msg.attachments || []);
        if (assembledPrompt.length > TAB_IPC_CHUNK_SIZE) {
          const totalChunks = Math.ceil(assembledPrompt.length / TAB_IPC_CHUNK_SIZE);
          for (let i = 0; i < totalChunks; i += 1) {
            if (preparation.cancelled) return;
            await chrome.tabs.sendMessage(tab.id, {
              type: "GEB_PROMPT_CHUNK",
              request_id: requestId,
              chunk_index: i,
              total_chunks: totalChunks,
              data: assembledPrompt.slice(i * TAB_IPC_CHUNK_SIZE, (i + 1) * TAB_IPC_CHUNK_SIZE)
            });
          }
          if (reconnectGrace) await reconnectGrace.promise;
          if (preparation.cancelled) return;
          await chrome.tabs.sendMessage(tab.id, {
            type: "GEB_EXECUTE_PROMPT",
            request_id: requestId,
            prompt: "",
            chunked: true,
            total_chunks: totalChunks,
            callback_url: callbackUrl,
            attachments: tabAttachments,
            image_generation: Boolean(msg.image_generation),
            video_generation: Boolean(msg.video_generation),
            target_model: msg.target_model || null,
            reset_chat: remainingResetChat,
            require_existing_history: Boolean(msg.require_existing_history),
            expected_session_id: msg.expected_session_id || "",
            timeout_ms: msg.timeout_ms || 600000,
            driver_config: {
              driverMode: settings.driverMode,
              customModelSelector: settings.customModelSelector,
              customInputSelector: settings.customInputSelector,
              customSendSelector: settings.customSendSelector,
              customReplySelector: settings.customReplySelector
            }
          });
        } else {
          if (reconnectGrace) await reconnectGrace.promise;
          if (preparation.cancelled) return;
          await chrome.tabs.sendMessage(tab.id, {
            type: "GEB_EXECUTE_PROMPT",
            request_id: requestId,
            prompt: assembledPrompt,
            chunked: false,
            total_chunks: 0,
            callback_url: callbackUrl,
            attachments: tabAttachments,
            image_generation: Boolean(msg.image_generation),
            video_generation: Boolean(msg.video_generation),
            target_model: msg.target_model || null,
            reset_chat: remainingResetChat,
            require_existing_history: Boolean(msg.require_existing_history),
            expected_session_id: msg.expected_session_id || "",
            timeout_ms: msg.timeout_ms || 600000,
            driver_config: {
              driverMode: settings.driverMode,
              customModelSelector: settings.customModelSelector,
              customInputSelector: settings.customInputSelector,
              customSendSelector: settings.customSendSelector,
              customReplySelector: settings.customReplySelector
            }
          });
        }
      };

      try {
        await dispatchToReadyTab();
      } catch (err) {
        if (!/Receiving end does not exist/i.test(err?.message || "")) throw err;
        verifiedTabBridges.delete(tab.id);
        if (preparation.cancelled) return;
        // Chrome found no receiver. Resend all chunks after recovery without resetting the chat again.
        await ensureTabBridgeReady(tab.id);
        if (preparation.cancelled) return;
        try {
          await dispatchToReadyTab();
        } catch (retryError) {
          if (/Receiving end does not exist/i.test(retryError?.message || "")) {
            verifiedTabBridges.delete(tab.id);
          }
          throw retryError;
        }
      }
    } catch (err) {
      const failedTabId = busyRequestsByTab.get(requestId);
      if (failedTabId && !verifiedTabBridges.has(failedTabId) && !preparation.cancelled) {
        if (busyRequestsByTab.delete(requestId)) void broadcastTabTakeoverStates();
        await reportTabStatusToBackend().catch(() => {});
      }
      if (!preparation.cancelled) {
        await deliverResultToBackend({
          type: "request_error",
          request_id: requestId,
          submitted: false,
          tab_reset: tabResetDone,
          error: "Gemini 工作页面恢复或发送失败: " + err.message
        });
      }
    } finally {
      preparingRequests.delete(requestId);
      if (preparation.cancelled && busyRequestsByTab.delete(requestId)) {
        void broadcastTabTakeoverStates();
      }
      maybePerformIdleExtensionReload();
    }
    return;
  }

  if (type === "cancel_request") {
    const requestId = msg.request_id || "";
    const cancelId = msg.cancel_id || "";
    if (!requestId && !msg.tab_id && !cancelId) return;
    const mappedTabId = requestId ? busyRequestsByTab.get(requestId) : undefined;
    const tabId = mappedTabId || Number(msg.tab_id) || 0;
    if (requestId) {
      await cancelLocalRequest(requestId, tabId, msg.wait_ms || 3500);
    } else if (tabId > 0) {
      await scheduleTabCancelBarrier(tabId, requestId, msg.wait_ms || 3500);
    }
    if (cancelId || requestId) {
      sendWsJson({
        type: "cancel_request_ack",
        cancel_id: cancelId,
        request_id: requestId,
        tab_id: tabId > 0 ? tabId : null,
        ok: true
      });
    }
    maybePerformIdleExtensionReload();
  }
}

async function setupAlarms() {
  await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.4 });
}

chrome.runtime.onInstalled.addListener(() => {
  void (async () => {
    const existing = await chrome.storage.local.get(Object.keys(DEFAULT_SETTINGS));
    const merged = { ...DEFAULT_SETTINGS, ...existing };
    await chrome.storage.local.set(merged);
    await setupAlarms();
    await injectIntoExistingTabs();
    await ensureWebSocketConnected(false);
  })();
});

chrome.runtime.onStartup.addListener(() => {
  void (async () => {
    await setupAlarms();
    await injectIntoExistingTabs();
    await ensureWebSocketConnected(false);
  })();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) {
    void ensureWebSocketConnected(false);
    void cleanOneIdleTab().catch(() => {});
  }
});

function releaseDiscardedRequests(tabId) {
  // A discarded document no longer has a driver. Hidden/loading tabs can
  // still finish, and a terminal result may already be buffered for replay.
  if (socketRuntime.protocol !== "resume") return;
  for (const [id, owner] of busyRequestsByTab) {
    if (owner !== tabId || preparingRequests.has(id) || finishingRequests.has(id)) continue;
    const state = requestEvents.get(id);
    if (!state?.submitted || state.terminalSeq) continue;
    swReplyReassembly.delete(id);
    swReplyReassembly.delete(`${id}:json`);
    sendRequestLost(id);
  }
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (changeInfo.status === "loading" || changeInfo.discarded ||
      (changeInfo.url && changeInfo.url !== idleCandidates.get(tabId)?.url)) idleCandidates.delete(tabId);
  if (changeInfo.url && !isUsableVertexTabUrl(changeInfo.url)) {
    if (managedTabOrder.delete(tabId)) void broadcastTabTakeoverStates();
  }
  if (changeInfo.status === "loading" || changeInfo.discarded) {
    verifiedTabBridges.delete(tabId);
    tabInjections.delete(tabId);
  }
  if (changeInfo.discarded === true) releaseDiscardedRequests(tabId);
  if (changeInfo.status === "complete" && tab.url && isUsableVertexTabUrl(tab.url)) {
    void (async () => {
      await ensureWebSocketConnected(false);
      await reportTabStatusToBackend();
    })();
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  idleCandidates.delete(tabId);
  idleRefreshes.delete(tabId);
  unverifiedIdleSessions.delete(tabId);
  tabInjections.delete(tabId);
  releaseDiscardedRequests(tabId);
  runtimeTabMeta.delete(tabId);
  verifiedTabBridges.delete(tabId);
  managedTabOrder.delete(tabId);
  pendingManualTabIds.delete(tabId);
  for (const [reqId, tid] of busyRequestsByTab) {
    if (tid !== tabId) continue;
    const preparation = preparingRequests.get(reqId);
    if (preparation) preparation.cancelled = true;
    swReplyReassembly.delete(reqId);
    swReplyReassembly.delete(`${reqId}:json`);
    void deliverResultToBackend({ type: "request_error", request_id: reqId, tab_id: tabId,
      error: "生成回复的 Gemini 工作页已关闭。" }).catch(() => {});
  }
  void (async () => {
    try {
      const { manualTabIds } = await getManualExclusions();
      if (manualTabIds.delete(tabId)) {
        await chrome.storage.local.set({ manualTabIds: Array.from(manualTabIds) });
      }
    } catch (_) {}
    await reportTabStatusToBackend();
  })();
});

chrome.tabs.onActivated.addListener(({ tabId }) => {
  const job = idleRefreshes.get(tabId);
  if (job) job.activated = true;
  const candidate = idleCandidates.get(tabId);
  if (candidate) candidate.at = Date.now();
  void reportTabStatusToBackend();
});

// Keep-alive port from hidden/background Gemini Enterprise content scripts
chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "geb-keepalive") return;
  port.onMessage.addListener((msg) => {
    if (msg && msg.type === "keepalive_ping") {
      try {
        port.postMessage({ type: "keepalive_pong", ts: Date.now() });
      } catch (_) {}
      void ensureWebSocketConnected(false);
    }
  });
});

let tabActivationMutex = Promise.resolve();

function withTabActivationLock(fn) {
  const next = tabActivationMutex.then(fn, fn);
  tabActivationMutex = next.catch(() => {});
  return next;
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const msgType = message && message.type ? message.type : "";

  // Unthrottled timer service for hidden/background tabs (exempt from Blink Intensive Wake Up Throttling)
  if (msgType === "GEB_SW_SLEEP") {
    const delay = Math.max(0, Math.min(Number(message.ms) || 0, 10000));
    setTimeout(() => {
      sendResponse({ ok: true });
    }, delay);
    return true;
  }

  // Mutex-guarded brief tab activation within the Chrome window (never focuses the OS window!)
  // so background/parallel tabs whose ProseMirror/Lit submit ignored synthetic events can self-heal.
  if (msgType === "GEB_BRIEFLY_ACTIVATE_TAB") {
    const targetTabId = (sender && sender.tab && sender.tab.id) || message.tab_id;
    const holdMs = Math.max(120, Math.min(Number(message.hold_ms) || 240, 1500));
    const restoreDelayMs = Math.max(300, Math.min(Number(message.restore_delay_ms) || 650, 2500));
    if (!targetTabId) {
      sendResponse({ ok: false, error: "missing_tab_id" });
      return false;
    }
    void withTabActivationLock(async () => {
      let prevActiveId = null;
      try {
        const targetTab = await chrome.tabs.get(targetTabId);
        if (targetTab && targetTab.windowId !== undefined) {
          const activeInWin = await chrome.tabs.query({ active: true, windowId: targetTab.windowId });
          if (activeInWin.length > 0 && activeInWin[0].id !== targetTabId) {
            prevActiveId = activeInWin[0].id;
          }
        }
        await chrome.tabs.update(targetTabId, { active: true });
        await new Promise((r) => setTimeout(r, holdMs));
        sendResponse({ ok: true, activated_tab_id: targetTabId, previous_tab_id: prevActiveId });
        if (message.restore_previous !== false && prevActiveId) {
          await new Promise((r) => setTimeout(r, restoreDelayMs));
          try {
            await chrome.tabs.update(prevActiveId, { active: true });
          } catch (_) {}
        }
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
      }
    });
    return true;
  }

  (async () => {
    if (msgType === "GEB_DRIVER_EVENT") {
      const senderTabId = sender && sender.tab && sender.tab.id ? sender.tab.id : null;
      const eventData = { ...(message.payload || {}) };
      if (senderTabId !== null && eventData.tab_id === undefined) {
        eventData.tab_id = senderTabId;
      }
      if (sender && sender.tab) {
        if (!eventData.tab_url && sender.tab.url) {
          eventData.tab_url = sender.tab.url;
        }
        if (!eventData.tab_title && sender.tab.title) {
          eventData.tab_title = sender.tab.title;
        }
      }

      if (senderTabId !== null) {
        const prevMeta = runtimeTabMeta.get(senderTabId) || {};
        const nextMeta = { ...prevMeta };
        if (typeof eventData.captured_rpc === "boolean") {
          nextMeta.capturedRpc = eventData.captured_rpc;
          await chrome.storage.session.set({ capturedRpc: eventData.captured_rpc });
        }
        if (typeof eventData.active_model === "string" && eventData.active_model) {
          nextMeta.activeModel = eventData.active_model;
          await chrome.storage.session.set({ activeModel: eventData.active_model });
        }
        runtimeTabMeta.set(senderTabId, nextMeta);
      }

      if (eventData.type === "driver_ready" || eventData.type === "driver_heartbeat" || eventData.type === "tab_visibility") {
        await ensureWebSocketConnected(false);
        await reportTabStatusToBackend();
      } else if (eventData.type === "log") {
        const tabPrefix = senderTabId ? `[Tab#${senderTabId}] ` : "";
        await appendLog(eventData.level || "info", tabPrefix + (eventData.message || ""));
        sendWsJson({ ...eventData, message: tabPrefix + (eventData.message || "") });
      } else if (!eventData.request_id || busyRequestsByTab.get(eventData.request_id) !== senderTabId) {
        const requestId = eventData.request_id;
        if (requestId && senderTabId && !cancelledRequestIds.has(requestId) &&
          !finishedRequestIds.has(requestId) && !localRequestIds().has(requestId)) {
          cancelLocalRequest(requestId, senderTabId);
        }
      } else if (eventData.type === "sw_reply_chunk") {
        const rkey = eventData.stream_key || eventData.request_id;
        let entry = swReplyReassembly.get(rkey);
        if (!entry) {
          entry = { parts: [], total: eventData.total_chunks || 0 };
          swReplyReassembly.set(rkey, entry);
        }
        entry.parts[eventData.chunk_index] = eventData.data || "";
        if (eventData.total_chunks) entry.total = eventData.total_chunks;
      } else {
        // stream_chunk | request_complete | request_error
        if (eventData.type === "request_complete" && eventData.json_envelope_chunked) {
          const rkey = eventData.stream_key || (eventData.request_id + ":json");
          const entry = swReplyReassembly.get(rkey);
          swReplyReassembly.delete(rkey);
          const total = eventData.total_chunks || (entry ? entry.total : 0);
          const mergedJson = assembleChunks(entry, total);
          const unpacked = JSON.parse(mergedJson);
          if (senderTabId !== null && !unpacked.tab_id) unpacked.tab_id = senderTabId;
          if (sender && sender.tab) {
            if (!unpacked.tab_url && sender.tab.url) unpacked.tab_url = sender.tab.url;
            if (!unpacked.tab_title && sender.tab.title) unpacked.tab_title = sender.tab.title;
          }
          await deliverResultToBackend(unpacked);
        } else if (eventData.type === "request_complete" && eventData.chunked) {
          const entry = swReplyReassembly.get(eventData.request_id);
          swReplyReassembly.delete(eventData.request_id);
          const total = eventData.total_chunks || (entry ? entry.total : 0);
          const merged = assembleChunks(entry, total);
          await deliverResultToBackend({ ...eventData, reply: merged, chunked: false });
        } else {
          await deliverResultToBackend(eventData);
        }
      }
      sendResponse({ ok: true });
      return;
    }

    if (msgType === "GEB_POPUP_GET_STATE") {
      await ensureWebSocketConnected(false);
      const cls = await classifyAllVertexTabs();
      const settings = cls.settings;
      const tab = cls.managedTabs[0] || null;
      const session = await chrome.storage.session.get([
        "wsConnected",
        "lastError",
        "capturedRpc",
        "activeModel",
        "logs"
      ]);
      let focusedTabInfo = null;
      try {
        const activeTabs = await chrome.tabs.query({ active: true, currentWindow: true });
        const fTab = activeTabs && activeTabs[0] ? activeTabs[0] : null;
        if (fTab && fTab.id) {
          const isVertex = isUsableVertexTabUrl(fTab.url || "");
          const tState = isVertex ? cls.perTabState.get(fTab.id) || null : null;
          focusedTabInfo = {
            id: fTab.id,
            url: fTab.url || "",
            title: fTab.title || "",
            isVertex,
            state: tState
          };
        }
      } catch (_) {}

      sendResponse({
        ok: true,
        settings,
        wsConnected: cls.wsConnected,
        lastError: session.lastError || "",
        capturedRpc: Boolean(session.capturedRpc),
        activeModel: session.activeModel || "",
        preferredTabId: null,
        focusedTab: focusedTabInfo,
        poolSummary: {
          totalVertexTabs: cls.allTabs.length,
          managedCount: cls.managedTabs.length,
          manualCount: cls.manualTabs.length,
          overflowCount: cls.overflowTabs.length,
          busyCount: cls.busyCount,
          maxTabs: cls.maxTabs
        },
        activeTab: tab
          ? { id: tab.id, url: tab.url || "", title: tab.title || "" }
          : null,
        vertexTabs: cls.allTabs.map((t) => ({
          id: t.id,
          url: t.url || "",
          title: t.title || "",
          active: Boolean(t.active),
          state: cls.perTabState.get(t.id) || null
        })),
        logs: session.logs || []
      });
      return;
    }

    if (msgType === "GEB_GET_MY_TAKEOVER_STATE") {
      if (await isDuplicateStandbyActive()) {
        sendResponse({ ok: true, duplicateStandby: true, state: null });
        return;
      }
      const senderTabId = sender && sender.tab && sender.tab.id ? sender.tab.id : message.tabId;
      if (!senderTabId) {
        sendResponse({ ok: false });
        return;
      }
      const cls = await classifyAllVertexTabs();
      sendResponse({
        ok: true,
        state: cls.perTabState.get(Number(senderTabId)) || null
      });
      return;
    }

    if (msgType === "GEB_TOGGLE_TAB_MANUAL") {
      const targetTabId =
        message.tabId !== undefined && message.tabId !== null
          ? Number(message.tabId)
          : sender && sender.tab && sender.tab.id
            ? sender.tab.id
            : null;
      if (!targetTabId) {
        sendResponse({ ok: false, error: "未找到目标标签页" });
        return;
      }
      const manual = await setTabManualState(
        targetTabId,
        typeof message.manual === "boolean" ? message.manual : null
      );
      const cls = await classifyAllVertexTabs();
      sendResponse({
        ok: true,
        manual,
        state: cls.perTabState.get(targetTabId) || null
      });
      return;
    }

    if (
      msgType === "GEB_POPUP_OPEN_MANUAL_TAB" ||
      msgType === "GEB_POPUP_OPEN_VERTEX_TAB" ||
      msgType === "GEB_POPUP_OPEN_CLEAN_TAB"
    ) {
      const wantManual =
        msgType === "GEB_POPUP_OPEN_MANUAL_TAB" ||
        (msgType === "GEB_POPUP_OPEN_CLEAN_TAB" && Boolean(message.manual));
      const cls = await classifyAllVertexTabs();
      const targetUrl = await resolvePreferredVertexHomeUrl(cls.allTabs, message.url || "");
      const created = await chrome.tabs.create({ url: targetUrl, active: true });
      if (wantManual && created && created.id) {
        pendingManualTabIds.add(created.id);
        managedTabOrder.delete(created.id);
        await setTabManualState(created.id, true);
        waitForTabComplete(created.id, 14000)
          .then(() => ensureScriptsInjected(created.id))
          .then(() => reportTabStatusToBackend())
          .catch(() => {});
      }
      sendResponse({
        ok: true,
        handled: true,
        manual: wantManual,
        tabId: created ? created.id : null,
        url: targetUrl
      });
      return;
    }

    if (msgType === "GEB_POPUP_SAVE_SETTINGS") {
      const patch = { ...(message.settings || {}) };
      if (patch.maxParallelTabs !== undefined) {
        patch.maxParallelTabs = normalizeMaxParallelTabs(patch.maxParallelTabs, 10);
      }
      const current = await getSettings();
      const updated = { ...current, ...patch };
      await chrome.storage.local.set(updated);
      if (message.preferredTabId !== undefined) {
        await chrome.storage.local.set({ preferredTabId: message.preferredTabId });
        await chrome.storage.session.set({ preferredTabId: message.preferredTabId });
      }
      const wsChanged = patch.wsUrl !== undefined && patch.wsUrl !== current.wsUrl;
      const enabledChanged = patch.enabled !== undefined && patch.enabled !== current.enabled;
      await ensureWebSocketConnected(wsChanged || enabledChanged);
      await reportTabStatusToBackend();
      sendResponse({ ok: true });
      return;
    }

    if (msgType === "GEB_POPUP_RECONNECT") {
      duplicateStandby = false;
      try {
        await chrome.storage.session.set({ duplicateStandby: false });
      } catch (_) {}
      await ensureWebSocketConnected(true);
      sendResponse({ ok: true });
      return;
    }

    if (msgType === "GEB_POPUP_DIAGNOSE_TAB") {
      const tab = await findBestVertexTab();
      if (!tab || !tab.id) {
        sendResponse({ ok: false, error: "未打开 vertexaisearch.cloud.google.com 页面" });
        return;
      }
      await ensureScriptsInjected(tab.id);
      try {
        const diag = await chrome.tabs.sendMessage(tab.id, { type: "GEB_DIAGNOSE_PAGE" });
        sendResponse({ ok: true, diagnosis: diag });
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
      return;
    }

    if (msgType === "GEB_POPUP_NEW_CHAT") {
      const tab = await findBestVertexTab();
      if (!tab || !tab.id) {
        sendResponse({ ok: false, error: "未打开 vertexaisearch.cloud.google.com 页面" });
        return;
      }
      await ensureScriptsInjected(tab.id);
      try {
        const res = await chrome.tabs.sendMessage(tab.id, { type: "GEB_TRIGGER_NEW_CHAT" });
        sendResponse({ ok: true, result: res });
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
      return;
    }

    if (msgType === "GEB_POPUP_SPAWN_TAB") {
      try {
        const spawned = await spawnParallelWorkerTab("");
        sendResponse({ ok: true, tab: spawned });
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
      return;
    }

    if (msgType === "GEB_POPUP_CLEAR_LOGS") {
      await chrome.storage.session.set({ logs: [] });
      sendResponse({ ok: true });
      return;
    }

    sendResponse({ ok: true, senderTab: sender && sender.tab ? sender.tab.id : null });
  })().catch(async (error) => {
    if (msgType === "GEB_DRIVER_EVENT" && message.payload && message.payload.request_id) {
      await deliverResultToBackend({type: "request_error", request_id: message.payload.request_id,
        tab_id: sender && sender.tab ? sender.tab.id : undefined, error: error.message}).catch(() => {});
    }
    sendResponse({ok: false, error: error.message});
  });
  return true;
});

// Kick off connection check whenever the Service Worker wakes up
void (async () => {
  await setupAlarms();
  await ensureWebSocketConnected(false);
})();
