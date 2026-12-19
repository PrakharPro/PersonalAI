import { useWorkbenchStore } from "./store";

class WorkbenchWsClient {
  private ws: WebSocket | null = null;
  private timer: number | null = null;
  private stopped = false;

  connect(url: string) {
    this.stopped = false;
    this.closeSocket();
    try {
      const ws = new WebSocket(url);
      this.ws = ws;
      ws.onopen = () => {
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
            limit: 100,
            thread_id: st.runtime.active_thread_id || "default",
          })
        );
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
        useWorkbenchStore.getState().setWsConnected(false);
        if (!this.stopped) {
          this.timer = window.setTimeout(() => this.connect(url), 1800);
        }
      };
      ws.onerror = () => {
        ws.close();
      };
    } catch {
      useWorkbenchStore.getState().setWsConnected(false);
      if (!this.stopped) {
        this.timer = window.setTimeout(() => this.connect(url), 2500);
      }
    }
  }

  send(payload: Record<string, unknown>) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
    }
  }

  stop() {
    this.stopped = true;
    if (this.timer !== null) {
      window.clearTimeout(this.timer);
      this.timer = null;
    }
    this.closeSocket();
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
