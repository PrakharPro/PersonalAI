"use strict";

const HOST_NAME = "com.desktop_friend.bridge";
const RECONNECT_ALARM = "df_reconnect";
const TAB_DEBOUNCE_MS = 1500;
const ALLOWED_CONTENT_TYPES = new Set([
  "video_play",
  "video_paused",
  "video_ended",
  "video_rewind_loop",
]);

const DEFAULT_STATE = {
  tabThreshold: 25,
  tabResetThreshold: 20,
  tabCooldownMs: 1800000,
  tabAlertActive: false,
  lastTabAlertTs: 0,
  reconnectAttempt: 0,
};

let port = null;
let reconnectTimerId = null;
let tabDebounceTimerId = null;
let memoryState = { ...DEFAULT_STATE };

async function loadSessionState() {
  if (!chrome.storage || !chrome.storage.session) {
    return { ...memoryState };
  }
  try {
    const stored = await chrome.storage.session.get(DEFAULT_STATE);
    memoryState = { ...DEFAULT_STATE, ...stored };
    return { ...memoryState };
  } catch (_err) {
    return { ...memoryState };
  }
}

async function saveSessionState(patch) {
  memoryState = { ...memoryState, ...patch };
  if (!chrome.storage || !chrome.storage.session) {
    return;
  }
  try {
    await chrome.storage.session.set(patch);
  } catch (_err) {
    // Fallback to in-memory copy if session storage is unavailable.
  }
}

function sanitizeDomain(rawDomain, senderUrl) {
  const candidate = typeof rawDomain === "string" ? rawDomain.trim() : "";
  if (candidate && !candidate.includes("/") && !candidate.includes("?")) {
    return candidate.slice(0, 120);
  }
  if (typeof senderUrl === "string" && senderUrl) {
    try {
      return new URL(senderUrl).hostname.slice(0, 120);
    } catch (_err) {
      return "";
    }
  }
  return "";
}

function sendToNative(payload) {
  if (!port) {
    return false;
  }
  try {
    port.postMessage(payload);
    return true;
  } catch (_err) {
    port = null;
    void scheduleReconnect();
    return false;
  }
}

async function scheduleReconnect() {
  if (port !== null) {
    return;
  }
  const st = await loadSessionState();
  const attempt = Math.min(Number(st.reconnectAttempt || 0), 5);
  const delayMs = Math.min(60000, 2000 * (2 ** attempt));
  await saveSessionState({ reconnectAttempt: attempt + 1 });

  if (reconnectTimerId !== null) {
    clearTimeout(reconnectTimerId);
    reconnectTimerId = null;
  }
  if (delayMs < 30000) {
    reconnectTimerId = setTimeout(() => {
      reconnectTimerId = null;
      connectNativeBridge();
    }, delayMs);
  }
  if (chrome.alarms) {
    try {
      chrome.alarms.create(RECONNECT_ALARM, {
        delayInMinutes: Math.max(0.5, delayMs / 60000),
      });
    } catch (_err) {
      // Ignore alarm failures in restricted test environments.
    }
  }
}

function connectNativeBridge() {
  if (port !== null) {
    return;
  }
  try {
    const nextPort = chrome.runtime.connectNative(HOST_NAME);
    port = nextPort;
    void saveSessionState({ reconnectAttempt: 0 });
    if (chrome.alarms) {
      void chrome.alarms.clear(RECONNECT_ALARM);
    }

    nextPort.onMessage.addListener((msg) => {
      if (!msg || typeof msg !== "object") {
        return;
      }
      if (msg.ok === true) {
        void saveSessionState({ reconnectAttempt: 0 });
        return;
      }
      if (msg.type === "rpc_request" && msg.rpc_id) {
        void handleRpcRequest(msg);
      }
    });

    nextPort.onDisconnect.addListener(() => {
      if (port === nextPort) {
        port = null;
      }
      void chrome.runtime.lastError;
      void scheduleReconnect();
    });
  } catch (_err) {
    port = null;
    void scheduleReconnect();
  }
}

async function resolveTargetTabId(rawTabId) {
  if (typeof rawTabId === "number" && Number.isFinite(rawTabId) && rawTabId > 0) {
    return rawTabId;
  }
  const active = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (Array.isArray(active) && active.length > 0 && active[0].id) {
    return active[0].id;
  }
  const anyTabs = await chrome.tabs.query({});
  if (Array.isArray(anyTabs) && anyTabs.length > 0 && anyTabs[0].id) {
    return anyTabs[0].id;
  }
  throw new Error("No open browser tabs found.");
}

async function handleRpcRequest(msg) {
  const rpcId = String(msg.rpc_id || "");
  const action = String(msg.action || "");
  const params = msg.params && typeof msg.params === "object" ? msg.params : {};
  try {
    let result = null;
    if (action === "list_tabs") {
      const tabs = await chrome.tabs.query({});
      result = (tabs || []).map((t) => ({
        id: t.id,
        window_id: t.windowId,
        active: Boolean(t.active),
        pinned: Boolean(t.pinned),
        title: String(t.title || "").slice(0, 200),
        url: String(t.url || "").slice(0, 500),
      }));
    } else if (action === "open_tab") {
      const created = await chrome.tabs.create({
        url: String(params.url || "about:blank"),
        active: params.active !== false,
      });
      result = { id: created.id, url: created.url || params.url, active: Boolean(created.active) };
    } else if (action === "close_tab") {
      const tid = await resolveTargetTabId(params.tab_id);
      await chrome.tabs.remove(tid);
      result = { closed_tab_id: tid };
    } else if (action === "focus_tab") {
      const tid = await resolveTargetTabId(params.tab_id);
      const tab = await chrome.tabs.update(tid, { active: true });
      if (tab && tab.windowId) {
        await chrome.windows.update(tab.windowId, { focused: true });
      }
      result = { focused_tab_id: tid };
    } else if (action === "navigate") {
      const tid = await resolveTargetTabId(params.tab_id);
      const updated = await chrome.tabs.update(tid, { url: String(params.url || "") });
      result = { id: updated.id, url: updated.url || params.url };
    } else if (action === "read_page") {
      const tid = await resolveTargetTabId(params.tab_id);
      const maxChars = Math.max(500, Math.min(30000, Number(params.max_chars || 16000)));
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tid },
        args: [maxChars],
        func: (limit) => {
          const text = String(document.body ? document.body.innerText : "").replace(/\s+\n/g, "\n").trim().slice(0, limit);
          const selectors = "a,button,input,textarea,select,[role='button'],[role='link'],[contenteditable='true']";
          const els = Array.from(document.querySelectorAll(selectors)).slice(0, 120);
          const interactive = [];
          els.forEach((el, idx) => {
            const rect = el.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) return;
            const kid = idx + 1;
            el.setAttribute("data-kiri-id", String(kid));
            interactive.push({
              kiri_id: kid,
              tag: el.tagName.toLowerCase(),
              type: el.getAttribute("type") || "",
              text: String(el.innerText || el.value || el.getAttribute("aria-label") || el.getAttribute("placeholder") || "").trim().slice(0, 100),
              href: el.getAttribute("href") || "",
            });
          });
          return { title: document.title, url: location.href, text, interactive };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "click") {
      const tid = await resolveTargetTabId(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tid },
        args: [params.kiri_id || null, params.selector || null, params.text || null],
        func: (kiriId, selector, textQuery) => {
          let el = null;
          if (kiriId) el = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!el && selector) el = document.querySelector(selector);
          if (!el && textQuery) {
            const q = String(textQuery).toLowerCase();
            el = Array.from(document.querySelectorAll("a,button,[role='button'],input[type='submit']")).find((n) =>
              String(n.innerText || n.value || n.getAttribute("aria-label") || "").toLowerCase().includes(q)
            );
          }
          if (!el) return { clicked: false, error: "Element not found" };
          el.scrollIntoView({ block: "center", behavior: "instant" });
          el.click();
          return { clicked: true, tag: el.tagName.toLowerCase() };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "type") {
      const tid = await resolveTargetTabId(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tid },
        args: [params.kiri_id || null, params.selector || null, String(params.text || ""), Boolean(params.submit)],
        func: (kiriId, selector, val, submit) => {
          let el = null;
          if (kiriId) el = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!el && selector) el = document.querySelector(selector);
          if (!el) el = document.activeElement;
          if (!el) return { typed: false, error: "Input element not found" };
          el.focus();
          if ("value" in el) {
            el.value = val;
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
          } else if (el.isContentEditable) {
            el.textContent = val;
            el.dispatchEvent(new Event("input", { bubbles: true }));
          }
          if (submit) {
            el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true }));
            if (el.form && typeof el.form.requestSubmit === "function") {
              el.form.requestSubmit();
            }
          }
          return { typed: true, chars: val.length };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "eval") {
      const tid = await resolveTargetTabId(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tid },
        world: "MAIN",
        args: [String(params.code || "")],
        func: (code) => {
          const val = (0, eval)(code);
          try {
            return JSON.parse(JSON.stringify(val));
          } catch (_e) {
            return String(val);
          }
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else {
      throw new Error(`Unknown browser RPC action: ${action}`);
    }
    sendToNative({ type: "rpc_response", rpc_id: rpcId, ok: true, result });
  } catch (err) {
    sendToNative({
      type: "rpc_response",
      rpc_id: rpcId,
      ok: false,
      error: err && err.message ? String(err.message) : String(err),
    });
  }
}

async function evaluateTabCount() {
  if (!chrome.tabs || !chrome.tabs.query) {
    return;
  }
  try {
    const tabs = await chrome.tabs.query({});
    const count = Array.isArray(tabs) ? tabs.length : 0;
    const st = await loadSessionState();
    const threshold = Number(st.tabThreshold || 25);
    const resetThreshold = Number(st.tabResetThreshold || 20);
    const cooldownMs = Number(st.tabCooldownMs || 1800000);
    const now = Date.now();

    if (
      count >= threshold &&
      !st.tabAlertActive &&
      now - Number(st.lastTabAlertTs || 0) >= cooldownMs
    ) {
      await saveSessionState({
        tabAlertActive: true,
        lastTabAlertTs: now,
      });
      sendToNative({
        type: "tab_count",
        count,
        threshold,
        ts: Math.floor(now / 1000),
      });
      return;
    }

    if (count <= resetThreshold && st.tabAlertActive) {
      await saveSessionState({ tabAlertActive: false });
    }
  } catch (_err) {
    // Ignore transient tab-query errors.
  }
}

function scheduleTabCountEvaluation() {
  if (tabDebounceTimerId !== null) {
    clearTimeout(tabDebounceTimerId);
  }
  tabDebounceTimerId = setTimeout(() => {
    tabDebounceTimerId = null;
    void evaluateTabCount();
  }, TAB_DEBOUNCE_MS);
}

if (chrome.tabs) {
  chrome.tabs.onCreated.addListener(scheduleTabCountEvaluation);
  chrome.tabs.onRemoved.addListener(scheduleTabCountEvaluation);
}

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm && alarm.name === RECONNECT_ALARM && port === null) {
      connectNativeBridge();
    }
  });
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") {
    return false;
  }
  if (!ALLOWED_CONTENT_TYPES.has(message.type)) {
    return false;
  }

  const domain = sanitizeDomain(message.domain, sender && sender.tab ? sender.tab.url : "");
  const cleanPayload = {
    type: message.type,
    title: typeof message.title === "string" ? message.title.slice(0, 200) : "",
    domain,
    ts: Math.floor(Date.now() / 1000),
  };

  if (typeof message.current_time_s === "number" && Number.isFinite(message.current_time_s)) {
    cleanPayload.current_time_s = Math.max(0, Math.round(message.current_time_s));
  }
  if (typeof message.duration_s === "number" && Number.isFinite(message.duration_s)) {
    cleanPayload.duration_s = Math.max(0, Math.round(message.duration_s));
  }
  if (message.type === "video_rewind_loop") {
    const rw = Number(message.rewind_count || 0);
    cleanPayload.rewind_count = Math.max(1, Math.round(rw));
  }

  if (port === null) {
    connectNativeBridge();
  }
  const sent = sendToNative(cleanPayload);
  sendResponse({ ok: sent });
  return false;
});

chrome.runtime.onStartup.addListener(() => {
  connectNativeBridge();
});

chrome.runtime.onInstalled.addListener(() => {
  connectNativeBridge();
});

connectNativeBridge();
