"use strict";

const HOST_NAME = "com.desktop_friend.bridge";
const RECONNECT_ALARM = "df_reconnect";
const KEEPALIVE_ALARM = "df_keepalive";

let port = null;
let reconnectTimerId = null;
let reconnectAttempt = 0;
let lastPushedTabSig = "";

function extractDomain(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl) return "";
  try {
    return new URL(rawUrl).hostname.slice(0, 160).toLowerCase();
  } catch (_err) {
    return "";
  }
}

function sendToNative(payload) {
  if (!port) {
    connectNativeBridge();
    if (!port) return false;
  }
  try {
    port.postMessage(payload);
    return true;
  } catch (_err) {
    port = null;
    scheduleReconnect();
    return false;
  }
}

function scheduleReconnect() {
  if (port !== null) return;
  const attempt = Math.min(reconnectAttempt, 5);
  const delayMs = Math.min(30000, 1500 * (2 ** attempt));
  reconnectAttempt += 1;

  if (reconnectTimerId !== null) {
    clearTimeout(reconnectTimerId);
    reconnectTimerId = null;
  }
  reconnectTimerId = setTimeout(() => {
    reconnectTimerId = null;
    connectNativeBridge();
  }, delayMs);

  if (chrome.alarms) {
    try {
      chrome.alarms.create(RECONNECT_ALARM, { delayInMinutes: 0.5 });
    } catch (_err) {}
  }
}

async function pushActiveTabState() {
  if (!chrome.tabs || !chrome.tabs.query) return;
  try {
    const active = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (!Array.isArray(active) || active.length === 0 || !active[0]) return;
    const t = active[0];
    const url = String(t.url || "");
    const title = String(t.title || "").slice(0, 300);
    const sig = `${t.id}|${title}|${url}`;
    if (sig === lastPushedTabSig) return;
    lastPushedTabSig = sig;
    sendToNative({
      type: "active_tab",
      tab_id: Number(t.id || 0),
      window_id: Number(t.windowId || 0),
      title,
      url: url.slice(0, 2048),
      domain: extractDomain(url),
    });
  } catch (_err) {}
}

function connectNativeBridge() {
  if (port !== null) return;
  try {
    const nextPort = chrome.runtime.connectNative(HOST_NAME);
    port = nextPort;
    reconnectAttempt = 0;
    lastPushedTabSig = "";
    if (chrome.alarms) {
      void chrome.alarms.clear(RECONNECT_ALARM);
      try {
        chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.45 });
      } catch (_err) {}
    }

    nextPort.onMessage.addListener((msg) => {
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "rpc_request" && msg.rpc_id) {
        void handleRpcRequest(msg);
      }
    });

    nextPort.onDisconnect.addListener(() => {
      if (port === nextPort) {
        port = null;
      }
      void chrome.runtime.lastError;
      scheduleReconnect();
    });

    void pushActiveTabState();
  } catch (_err) {
    port = null;
    scheduleReconnect();
  }
}

async function resolveTargetTab(rawTabId) {
  if (typeof rawTabId === "number" && Number.isFinite(rawTabId) && rawTabId > 0) {
    return await chrome.tabs.get(rawTabId);
  }
  const active = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (Array.isArray(active) && active.length > 0 && active[0].id) {
    return active[0];
  }
  const anyTabs = await chrome.tabs.query({});
  const webTab = (anyTabs || []).find((t) => t.id && /^https?:/i.test(String(t.url || "")));
  if (webTab) return webTab;
  if (Array.isArray(anyTabs) && anyTabs.length > 0 && anyTabs[0].id) {
    return anyTabs[0];
  }
  throw new Error("No open browser tabs found.");
}

// In-page script: Structured DOM-to-Markdown + Selection + Visible-First [kiri_id] Grounding
function inPageReadDom(maxChars, maxInteractive) {
  const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "SVG", "TEMPLATE", "IFRAME", "HEAD"]);
  const NOISE_ROLES = new Set(["banner", "contentinfo"]);

  function isVisibleNode(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hasAttribute("hidden") || el.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) {
      return false;
    }
    return true;
  }

  function convertNodeToMd(node, depth) {
    if (!node || depth > 28) return "";
    if (node.nodeType === 3) {
      return String(node.nodeValue || "").replace(/[ \t]+/g, " ");
    }
    if (node.nodeType !== 1) return "";
    const tag = node.tagName.toUpperCase();
    if (SKIP_TAGS.has(tag)) return "";
    const idCls = `${node.id || ""} ${typeof node.className === "string" ? node.className : ""}`.toLowerCase();
    if (/(cookie-banner|consent-banner|gdpr|onetrust)/.test(idCls)) return "";
    if (!isVisibleNode(node)) return "";

    if (tag === "BR") return "\n";
    if (tag === "HR") return "\n---\n";

    if (tag === "PRE") {
      const codeEl = node.querySelector("code");
      const cls = codeEl && typeof codeEl.className === "string" ? codeEl.className : "";
      const langMatch = cls.match(/language-([a-z0-9_+-]+)/i);
      const lang = langMatch ? langMatch[1] : "";
      const rawCode = String(node.innerText || node.textContent || "").replace(/\r\n/g, "\n").trimEnd();
      return rawCode ? `\n\`\`\`${lang}\n${rawCode}\n\`\`\`\n` : "";
    }

    if (tag === "CODE") {
      const t = String(node.textContent || "").trim();
      return t ? `\`${t}\`` : "";
    }

    if (tag === "TABLE") {
      const rows = Array.from(node.querySelectorAll("tr")).slice(0, 60);
      if (!rows.length) return "";
      const mdRows = [];
      rows.forEach((tr, rIdx) => {
        const cells = Array.from(tr.querySelectorAll("th,td")).map((c) =>
          String(c.innerText || c.textContent || "").replace(/\s+/g, " ").replace(/\|/g, "\\|").trim()
        );
        if (!cells.length) return;
        mdRows.push(`| ${cells.join(" | ")} |`);
        if (rIdx === 0) {
          mdRows.push(`| ${cells.map(() => "---").join(" | ")} |`);
        }
      });
      return mdRows.length ? `\n${mdRows.join("\n")}\n` : "";
    }

    let childrenMd = "";
    const childNodes = node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes;
    for (let i = 0; i < childNodes.length; i++) {
      childrenMd += convertNodeToMd(childNodes[i], depth + 1);
      if (childrenMd.length > maxChars * 1.4) break;
    }

    if (/^H[1-6]$/.test(tag)) {
      const lvl = Number(tag[1]);
      const clean = childrenMd.replace(/\s+/g, " ").trim();
      return clean ? `\n${"#".repeat(lvl)} ${clean}\n` : "";
    }
    if (tag === "A") {
      const clean = childrenMd.replace(/\s+/g, " ").trim();
      const href = node.getAttribute("href") || "";
      if (!clean) return "";
      if (href && !href.startsWith("javascript:") && !href.startsWith("#")) {
        return `[${clean}](${href})`;
      }
      return clean;
    }
    if (tag === "LI") {
      const clean = childrenMd.replace(/\n+/g, " ").replace(/\s+/g, " ").trim();
      return clean ? `\n- ${clean}` : "";
    }
    if (tag === "BLOCKQUOTE") {
      const clean = childrenMd.trim().replace(/\n/g, "\n> ");
      return clean ? `\n> ${clean}\n` : "";
    }
    if (tag === "P" || tag === "DIV" || tag === "SECTION" || tag === "ARTICLE" || tag === "MAIN" || tag === "HEADER") {
      const role = (node.getAttribute("role") || "").toLowerCase();
      if (NOISE_ROLES.has(role) && childrenMd.length < 250) return "";
      return `\n${childrenMd.trim()}\n`;
    }
    return childrenMd;
  }

  const selection = String(window.getSelection ? window.getSelection().toString() : "").trim().slice(0, 12000);
  const rootEl = document.querySelector("main, article, [role='main']") || document.body;
  let markdown = rootEl ? convertNodeToMd(rootEl, 0) : "";
  markdown = markdown.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  if (!markdown && document.body) {
    markdown = String(document.body.innerText || "").replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  }
  if (markdown.length > maxChars) {
    markdown = markdown.slice(0, maxChars) + "\n...[truncated]";
  }

  // Collect interactive elements across document + open Shadow Roots, filtering visible BEFORE capping!
  const selectors = "a[href],button,input,textarea,select,[role='button'],[role='link'],[role='tab'],[role='menuitem'],[role='checkbox'],[role='combobox'],[contenteditable='true']";
  const rawNodes = [];
  function collectInteractive(root) {
    if (!root || !root.querySelectorAll) return;
    const found = root.querySelectorAll(selectors);
    for (const el of found) {
      rawNodes.push(el);
    }
    const all = root.querySelectorAll("*");
    for (const node of all) {
      if (node.shadowRoot) collectInteractive(node.shadowRoot);
    }
  }
  collectInteractive(document);

  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const candidates = [];

  for (const el of rawNodes) {
    if (!isVisibleNode(el)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 2 || rect.height <= 2) continue;
    const inViewport = rect.bottom > 0 && rect.right > 0 && rect.top < vh && rect.left < vw;
    const label = String(
      el.getAttribute("aria-label") ||
      el.innerText ||
      el.value ||
      el.getAttribute("placeholder") ||
      el.getAttribute("title") ||
      el.getAttribute("name") ||
      ""
    ).replace(/\s+/g, " ").trim().slice(0, 120);
    const tag = el.tagName.toLowerCase();
    if (!label && tag === "a" && !el.getAttribute("href")) continue;
    candidates.push({
      el,
      inViewport,
      top: rect.top,
      left: rect.left,
      tag,
      role: el.getAttribute("role") || "",
      type: el.getAttribute("type") || "",
      label,
      value: "value" in el && tag !== "button" ? String(el.value || "").slice(0, 120) : "",
      href: tag === "a" ? String(el.getAttribute("href") || "").slice(0, 300) : "",
      checked: "checked" in el ? Boolean(el.checked) : null,
      disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true"),
      rect: [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)],
    });
  }

  // Prioritize in-viewport controls first in visual reading order, then off-screen controls
  candidates.sort((a, b) => {
    if (a.inViewport !== b.inViewport) return a.inViewport ? -1 : 1;
    if (Math.abs(a.top - b.top) > 12) return a.top - b.top;
    return a.left - b.left;
  });

  const interactive = [];
  const limit = Math.min(candidates.length, maxInteractive);
  for (let i = 0; i < limit; i++) {
    const c = candidates[i];
    const kid = i + 1;
    c.el.setAttribute("data-kiri-id", String(kid));
    const entry = {
      kiri_id: kid,
      tag: c.tag,
      type: c.type,
      text: c.label,
      label: c.label,
      in_viewport: c.inViewport,
      rect: c.rect,
    };
    if (c.role) entry.role = c.role;
    if (c.value) entry.value = c.value;
    if (c.href) entry.href = c.href;
    if (c.checked !== null) entry.checked = c.checked;
    if (c.disabled) entry.disabled = true;
    interactive.push(entry);
  }

  return {
    title: document.title,
    url: location.href,
    selection,
    markdown,
    text: markdown,
    interactive,
    viewport: {
      scroll_y: Math.round(window.scrollY || 0),
      scroll_height: Math.round(document.documentElement.scrollHeight || 0),
      inner_height: vh,
    },
  };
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
        audible: Boolean(t.audible),
        title: String(t.title || "").slice(0, 240),
        url: String(t.url || "").slice(0, 1024),
        domain: extractDomain(t.url || ""),
      }));
    } else if (action === "open_tab") {
      const created = await chrome.tabs.create({
        url: String(params.url || "about:blank"),
        active: params.active !== false,
      });
      result = { id: created.id, url: created.url || params.url, active: Boolean(created.active) };
    } else if (action === "close_tab") {
      const tab = await resolveTargetTab(params.tab_id);
      await chrome.tabs.remove(tab.id);
      result = { closed_tab_id: tab.id };
    } else if (action === "focus_tab") {
      const tab = await resolveTargetTab(params.tab_id);
      const updated = await chrome.tabs.update(tab.id, { active: true });
      if (updated && updated.windowId) {
        await chrome.windows.update(updated.windowId, { focused: true });
      }
      result = { focused_tab_id: tab.id };
    } else if (action === "navigate") {
      const tab = await resolveTargetTab(params.tab_id);
      const updated = await chrome.tabs.update(tab.id, { url: String(params.url || "") });
      result = { id: updated.id, url: updated.url || params.url };
    } else if (action === "read_page") {
      const tab = await resolveTargetTab(params.tab_id);
      const maxChars = Math.max(500, Math.min(120000, Number(params.max_chars || 20000)));
      const maxInteractive = Math.max(20, Math.min(250, Number(params.max_interactive || 160)));
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [maxChars, maxInteractive],
        func: inPageReadDom,
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "click") {
      const tab = await resolveTargetTab(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [
          params.kiri_id || null,
          params.selector || null,
          params.text || null,
          Boolean(params.double_click),
        ],
        func: (kiriId, selector, textQuery, dblClick) => {
          function findEl() {
            if (kiriId) {
              const byKid = document.querySelector(`[data-kiri-id="${kiriId}"]`);
              if (byKid) return byKid;
            }
            if (selector) {
              const bySel = document.querySelector(selector);
              if (bySel) return bySel;
            }
            if (textQuery) {
              const q = String(textQuery).toLowerCase();
              const candidates = Array.from(
                document.querySelectorAll("a,button,[role='button'],[role='link'],[role='tab'],[role='menuitem'],input[type='submit'],input[type='button']")
              );
              return (
                candidates.find((n) => String(n.innerText || n.value || n.getAttribute("aria-label") || "").trim().toLowerCase() === q) ||
                candidates.find((n) => String(n.innerText || n.value || n.getAttribute("aria-label") || "").toLowerCase().includes(q))
              );
            }
            return null;
          }
          const el = findEl();
          if (!el) return { clicked: false, ok: false, error: "Element not found" };
          el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
          const rect = el.getBoundingClientRect();
          const cx = rect.left + rect.width / 2;
          const cy = rect.top + rect.height / 2;
          const evInit = { bubbles: true, cancelable: true, view: window, clientX: cx, clientY: cy, button: 0 };
          el.dispatchEvent(new PointerEvent("pointerdown", evInit));
          el.dispatchEvent(new MouseEvent("mousedown", evInit));
          if (typeof el.focus === "function") el.focus({ preventScroll: true });
          el.dispatchEvent(new PointerEvent("pointerup", evInit));
          el.dispatchEvent(new MouseEvent("mouseup", evInit));
          el.click();
          if (dblClick) {
            el.dispatchEvent(new MouseEvent("dblclick", evInit));
          }
          return {
            ok: true,
            clicked: true,
            tag: el.tagName.toLowerCase(),
            label: String(el.innerText || el.value || el.getAttribute("aria-label") || "").trim().slice(0, 100),
            url: location.href,
          };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "type") {
      const tab = await resolveTargetTab(params.tab_id);
      const clearFirst = params.clear !== false;
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [
          params.kiri_id || null,
          params.selector || null,
          String(params.text || ""),
          Boolean(params.submit),
          clearFirst,
        ],
        func: (kiriId, selector, val, submit, clear) => {
          let el = null;
          if (kiriId) el = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!el && selector) el = document.querySelector(selector);
          if (!el) el = document.activeElement;
          if (!el) return { ok: false, typed: false, error: "Input element not found" };
          el.scrollIntoView({ block: "center", behavior: "instant" });
          el.focus();

          if (el.isContentEditable) {
            if (clear) {
              document.execCommand("selectAll", false, null);
              document.execCommand("delete", false, null);
            }
            if (!document.execCommand("insertText", false, val)) {
              el.textContent = clear ? val : (el.textContent || "") + val;
            }
            el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: val }));
          } else if ("value" in el) {
            const proto =
              el instanceof HTMLTextAreaElement
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const desc = Object.getOwnPropertyDescriptor(proto, "value");
            const nextVal = clear ? val : String(el.value || "") + val;
            if (desc && typeof desc.set === "function") {
              desc.set.call(el, nextVal);
            } else {
              el.value = nextVal;
            }
            el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: val }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
          } else {
            return { ok: false, typed: false, error: `Element <${el.tagName.toLowerCase()}> is not editable` };
          }

          if (submit) {
            const kbInit = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true };
            el.dispatchEvent(new KeyboardEvent("keydown", kbInit));
            el.dispatchEvent(new KeyboardEvent("keypress", kbInit));
            el.dispatchEvent(new KeyboardEvent("keyup", kbInit));
            if (el.form) {
              if (typeof el.form.requestSubmit === "function") {
                el.form.requestSubmit();
              } else {
                el.form.submit();
              }
            }
          }
          return { ok: true, typed: true, chars: val.length };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "scroll") {
      const tab = await resolveTargetTab(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [
          String(params.direction || "down").toLowerCase(),
          Number(params.pixels || params.amount || 650),
          params.kiri_id || null,
          params.selector || null,
        ],
        func: (dir, px, kiriId, selector) => {
          let target = null;
          if (kiriId) target = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!target && selector) target = document.querySelector(selector);
          const scroller = target || document.scrollingElement || document.documentElement;
          const step = Number.isFinite(px) && px > 0 ? px : Math.round(window.innerHeight * 0.8);
          if (dir === "top") {
            scroller.scrollTo({ top: 0, behavior: "instant" });
          } else if (dir === "bottom") {
            scroller.scrollTo({ top: scroller.scrollHeight, behavior: "instant" });
          } else if (dir === "up") {
            scroller.scrollBy({ top: -step, behavior: "instant" });
          } else {
            scroller.scrollBy({ top: step, behavior: "instant" });
          }
          const sy = Math.round(window.scrollY || scroller.scrollTop || 0);
          const sh = Math.round(scroller.scrollHeight || 1);
          const ih = Math.round(window.innerHeight || scroller.clientHeight || 1);
          return {
            ok: true,
            scroll_y: sy,
            scroll_height: sh,
            inner_height: ih,
            progress_pct: Math.min(100, Math.round(((sy + ih) / Math.max(1, sh)) * 100)),
          };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "wait" || action === "wait_for") {
      const tab = await resolveTargetTab(params.tab_id);
      const timeoutMs = Math.max(200, Math.min(30000, Number(params.timeout_ms || 8000)));
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [params.selector || null, params.text || null, timeoutMs, String(params.state || "visible")],
        func: (selector, textQuery, timeout, wantState) =>
          new Promise((resolve) => {
            function check() {
              let matched = false;
              if (selector) {
                const el = document.querySelector(selector);
                if (el) {
                  const r = el.getBoundingClientRect();
                  matched = r.width > 0 && r.height > 0;
                }
              } else if (textQuery) {
                matched = String(document.body ? document.body.innerText : "")
                  .toLowerCase()
                  .includes(String(textQuery).toLowerCase());
              } else {
                matched = document.readyState === "complete";
              }
              return wantState === "hidden" ? !matched : matched;
            }
            if (check()) {
              resolve({ ok: true, matched: true, elapsed_ms: 0 });
              return;
            }
            const t0 = Date.now();
            let done = false;
            const obs = new MutationObserver(() => {
              if (!done && check()) {
                done = true;
                obs.disconnect();
                clearTimeout(timer);
                resolve({ ok: true, matched: true, elapsed_ms: Date.now() - t0 });
              }
            });
            obs.observe(document.documentElement || document.body, {
              childList: true,
              subtree: true,
              attributes: true,
              characterData: true,
            });
            const timer = setTimeout(() => {
              if (!done) {
                done = true;
                obs.disconnect();
                resolve({ ok: false, matched: false, error: "Timed out waiting for condition", elapsed_ms: timeout });
              }
            }, timeout);
          }),
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "select" || action === "select_option") {
      const tab = await resolveTargetTab(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [params.kiri_id || null, params.selector || null, String(params.value ?? params.label ?? "")],
        func: (kiriId, selector, targetVal) => {
          let el = null;
          if (kiriId) el = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!el && selector) el = document.querySelector(selector);
          if (!el || el.tagName.toUpperCase() !== "SELECT") {
            return { ok: false, error: "<select> element not found" };
          }
          const q = targetVal.toLowerCase();
          const opt =
            Array.from(el.options).find((o) => o.value === targetVal || o.text.trim() === targetVal) ||
            Array.from(el.options).find((o) => o.value.toLowerCase() === q || o.text.trim().toLowerCase().includes(q));
          if (!opt) return { ok: false, error: `Option ${targetVal} not found` };
          const desc = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, "value");
          if (desc && typeof desc.set === "function") {
            desc.set.call(el, opt.value);
          } else {
            el.value = opt.value;
          }
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
          return { ok: true, selected_value: opt.value, selected_text: opt.text.trim() };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "press_key" || action === "key") {
      const tab = await resolveTargetTab(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        args: [String(params.key || "Enter"), params.kiri_id || null, params.selector || null],
        func: (keyName, kiriId, selector) => {
          let el = null;
          if (kiriId) el = document.querySelector(`[data-kiri-id="${kiriId}"]`);
          if (!el && selector) el = document.querySelector(selector);
          if (!el) el = document.activeElement || document.body;
          if (el && typeof el.focus === "function") el.focus({ preventScroll: true });
          const init = { key: keyName, code: keyName, bubbles: true, cancelable: true };
          el.dispatchEvent(new KeyboardEvent("keydown", init));
          el.dispatchEvent(new KeyboardEvent("keypress", init));
          el.dispatchEvent(new KeyboardEvent("keyup", init));
          return { ok: true, key: keyName };
        },
      });
      result = injected && injected[0] ? injected[0].result : null;
    } else if (action === "screenshot") {
      const tab = await resolveTargetTab(params.tab_id);
      if (!tab.active) {
        await chrome.tabs.update(tab.id, { active: true });
      }
      const annotateSom = params.annotate_som !== false;
      let interactive = [];
      if (annotateSom) {
        const marked = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          args: [120],
          func: (maxItems) => {
            const old = document.getElementById("__kiri_som_layer__");
            if (old) old.remove();
            const layer = document.createElement("div");
            layer.id = "__kiri_som_layer__";
            layer.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647;overflow:hidden;";
            const selectors = "a[href],button,input,textarea,select,[role='button'],[role='link'],[role='tab'],[contenteditable='true']";
            const vw = window.innerWidth;
            const vh = window.innerHeight;
            const items = [];
            let kid = 0;
            for (const el of document.querySelectorAll(selectors)) {
              if (kid >= maxItems) break;
              const st = window.getComputedStyle(el);
              if (!st || st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) continue;
              const r = el.getBoundingClientRect();
              if (r.width <= 4 || r.height <= 4 || r.bottom <= 0 || r.right <= 0 || r.top >= vh || r.left >= vw) continue;
              kid += 1;
              el.setAttribute("data-kiri-id", String(kid));
              const box = document.createElement("div");
              box.style.cssText = `position:fixed;left:${Math.round(r.left)}px;top:${Math.round(r.top)}px;width:${Math.round(r.width)}px;height:${Math.round(r.height)}px;border:2px solid #7C6CFF;box-sizing:border-box;border-radius:3px;`;
              const badge = document.createElement("span");
              badge.textContent = String(kid);
              badge.style.cssText = "position:absolute;left:-2px;top:-17px;background:#7C6CFF;color:#fff;font:bold 11px/14px Segoe UI,sans-serif;padding:0 4px;border-radius:3px;border:1px solid #fff;";
              if (r.top < 18) badge.style.top = "0px";
              box.appendChild(badge);
              layer.appendChild(box);
              items.push({
                kiri_id: kid,
                tag: el.tagName.toLowerCase(),
                label: String(el.getAttribute("aria-label") || el.innerText || el.value || el.getAttribute("placeholder") || "").replace(/\s+/g, " ").trim().slice(0, 100),
                rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
              });
            }
            document.documentElement.appendChild(layer);
            return new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve(items))));
          },
        });
        interactive = marked && marked[0] && Array.isArray(marked[0].result) ? marked[0].result : [];
      }
      try {
        const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 82 });
        const b64 = typeof dataUrl === "string" && dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
        result = {
          ok: Boolean(b64),
          image_b64: b64,
          mime: "image/jpeg",
          title: tab.title || "",
          url: tab.url || "",
          interactive,
        };
      } finally {
        if (annotateSom) {
          await chrome.scripting.executeScript({
            target: { tabId: tab.id },
            func: () => {
              const old = document.getElementById("__kiri_som_layer__");
              if (old) old.remove();
            },
          });
        }
      }
    } else if (action === "eval") {
      const tab = await resolveTargetTab(params.tab_id);
      const injected = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        world: "MAIN",
        args: [String(params.code || "")],
        func: async (code) => {
          const val = await (0, eval)(code);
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

if (chrome.tabs) {
  chrome.tabs.onActivated.addListener(() => {
    connectNativeBridge();
    void pushActiveTabState();
  });
  chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
    if (tab && tab.active && (changeInfo.status === "complete" || changeInfo.title)) {
      connectNativeBridge();
      void pushActiveTabState();
    }
  });
}

if (chrome.windows && chrome.windows.onFocusChanged) {
  chrome.windows.onFocusChanged.addListener(() => {
    connectNativeBridge();
    void pushActiveTabState();
  });
}

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (!alarm) return;
    if (alarm.name === RECONNECT_ALARM && port === null) {
      connectNativeBridge();
    } else if (alarm.name === KEEPALIVE_ALARM) {
      if (port === null) {
        connectNativeBridge();
      } else {
        sendToNative({ type: "ping", ts: Math.floor(Date.now() / 1000) });
      }
    }
  });
}

chrome.runtime.onStartup.addListener(() => {
  connectNativeBridge();
});

chrome.runtime.onInstalled.addListener(() => {
  connectNativeBridge();
});

connectNativeBridge();
