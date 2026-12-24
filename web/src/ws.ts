import { useWorkbenchStore } from "./store";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export function resolveAvatarWsUrl(configuredUrl: string, preferSameOriginProxy = false): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const sameOriginUrl = `${proto}//${window.location.host}/ws`;
  const raw = String(configuredUrl || "").trim();
  if (!raw) return sameOriginUrl;
  if (raw.startsWith("/")) return `${proto}//${window.location.host}${raw}`;

  try {
    const parsed = new URL(raw);
    const targetIsLoopback = LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
    const pageIsLoopback = LOOPBACK_HOSTS.has(window.location.hostname.toLowerCase());
    const pageIsHttps = window.location.protocol === "https:";
    if (targetIsLoopback && (preferSameOriginProxy || pageIsHttps || !pageIsLoopback)) {
      return sameOriginUrl;
    }
  } catch {
    return sameOriginUrl;
  }
  return raw;
}

class WorkbenchWsClient {
  private ws: WebSocket | null = null;
  private eventsWs: WebSocket | null = null;
  private timer: number | null = null;
  private eventsTimer: number | null = null;
  private eventsPingTimer: number | null = null;
  private stopped = false;
  private attempt = 0;
  private eventsAttempt = 0;
  private hadConnectedBefore = false;
  private hadEventsConnectedBefore = false;
  private preferSameOriginProxy = false;

  connect(url: string) {
    this.stopped = false;
    this.closeSocket();
    this.connectV6Events();
    const targetUrl = resolveAvatarWsUrl(url, this.preferSameOriginProxy);
    const proxyUrl = resolveAvatarWsUrl(url, true);
    let openedThisAttempt = false;
    try {
      const ws = new WebSocket(targetUrl);
      this.ws = ws;
      ws.onopen = () => {
        openedThisAttempt = true;
        const isReconnect = this.hadConnectedBefore;
        this.hadConnectedBefore = true;
        this.attempt = 0;

        const st = useWorkbenchStore.getState();
        st.setWsConnected(true);
        ws.send(
          JSON.stringify({
            type: "hello",
            pid: 0,
            pose: st.runtime.mood || "chill",
            client: "chat",
          })
        );
        ws.send(
          JSON.stringify({
            type: "chat_history_request",
            limit: 120,
            thread_id: st.runtime.active_thread_id || "default",
          })
        );
        if (isReconnect) {
          void st.resyncAfterReconnect();
        }
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data || "{}"));
          if (parsed && typeof parsed === "object") {
            useWorkbenchStore.getState().handleWsMessage(parsed as Record<string, unknown>);
          }
        } catch {
          // ignore malformed frames
        }
      };
      ws.onclose = () => {
        if (!openedThisAttempt && targetUrl !== proxyUrl) {
          this.preferSameOriginProxy = true;
        }
        useWorkbenchStore.getState().setWsConnected(false);
        this.scheduleReconnect(url);
      };
      ws.onerror = () => {
        ws.close();
      };
    } catch {
      if (targetUrl !== proxyUrl) {
        this.preferSameOriginProxy = true;
      }
      useWorkbenchStore.getState().setWsConnected(false);
      this.scheduleReconnect(url);
    }
  }

  private scheduleReconnect(url: string) {
    if (this.stopped) return;
    if (this.timer !== null) {
      window.clearTimeout(this.timer);
    }
    const base = Math.min(10_000, 900 * Math.pow(1.8, this.attempt));
    const jitter = Math.round(Math.random() * 400);
    this.attempt = Math.min(this.attempt + 1, 8);
    this.timer = window.setTimeout(() => this.connect(url), base + jitter);
  }

  send(payload: Record<string, unknown>) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
    }
  }

  private clearEventsPing() {
    if (this.eventsPingTimer !== null) {
      window.clearInterval(this.eventsPingTimer);
      this.eventsPingTimer = null;
    }
  }

  private scheduleEventsReconnect() {
    if (this.stopped) return;
    if (this.eventsTimer !== null) {
      window.clearTimeout(this.eventsTimer);
    }
    const base = Math.min(10_000, 900 * Math.pow(1.8, this.eventsAttempt));
    const jitter = Math.round(Math.random() * 400);
    this.eventsAttempt = Math.min(this.eventsAttempt + 1, 8);
    this.eventsTimer = window.setTimeout(() => this.connectV6Events(), base + jitter);
  }

  private connectV6Events() {
    if (this.stopped) return;
    this.clearEventsPing();
    if (this.eventsWs) {
      try {
        this.eventsWs.close();
      } catch {
        // ignore
      }
      this.eventsWs = null;
    }
    try {
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const evUrl = `${proto}//${window.location.host}/ws/events`;
      const evWs = new WebSocket(evUrl);
      this.eventsWs = evWs;
      evWs.onopen = () => {
        const isReconnect = this.hadEventsConnectedBefore;
        this.hadEventsConnectedBefore = true;
        this.eventsAttempt = 0;
        const st = useWorkbenchStore.getState();
        st.setEventsWsConnected(true);
        this.clearEventsPing();
        this.eventsPingTimer = window.setInterval(() => {
          if (this.eventsWs && this.eventsWs.readyState === WebSocket.OPEN) {
            try {
              this.eventsWs.send(JSON.stringify({ type: "ping" }));
            } catch {
              // ignore
            }
          }
        }, 20_000);
        if (isReconnect) {
          void st.resyncCelestiaJobs();
        }
      };
      evWs.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data || "{}"));
          if (parsed && typeof parsed === "object" && parsed.type && parsed.type !== "hello" && parsed.type !== "pong") {
            useWorkbenchStore.getState().handleV6Event(parsed as Record<string, unknown>);
          }
        } catch {
          // ignore
        }
      };
      evWs.onclose = () => {
        this.clearEventsPing();
        useWorkbenchStore.getState().setEventsWsConnected(false);
        this.scheduleEventsReconnect();
      };
      evWs.onerror = () => {
        evWs.close();
      };
    } catch {
      useWorkbenchStore.getState().setEventsWsConnected(false);
      this.scheduleEventsReconnect();
    }
  }

  stop() {
    this.stopped = true;
    this.clearEventsPing();
    if (this.timer !== null) {
      window.clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.eventsTimer !== null) {
      window.clearTimeout(this.eventsTimer);
      this.eventsTimer = null;
    }
    this.closeSocket();
    if (this.eventsWs) {
      try {
        this.eventsWs.close();
      } catch {
        // ignore
      }
      this.eventsWs = null;
    }
    useWorkbenchStore.getState().setEventsWsConnected(false);
  }

  private closeSocket() {
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // ignore
      }
      this.ws = null;
    }
  }
}

export const wsClient = new WorkbenchWsClient();
