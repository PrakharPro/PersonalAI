import { useCallback, useEffect, useRef, useState, type KeyboardEvent, type MouseEvent as ReactMouseEvent } from "react";
import {
  FolderGit2,
  Plus,
  Send,
  Sparkles,
  Square,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { useWorkbenchStore } from "../store";

interface AnsiSegment {
  text: string;
  color?: string;
  bold?: boolean;
}

const ANSI_COLORS: Record<number, string> = {
  30: "#6b7280",
  31: "#f87171",
  32: "#34d399",
  33: "#fbbf24",
  34: "#60a5fa",
  35: "#c084fc",
  36: "#38bdf8",
  37: "#e5e7eb",
  90: "#9ca3af",
  91: "#fca5a5",
  92: "#6ee7b7",
  93: "#fde68a",
  94: "#93c5fd",
  95: "#d8b4fe",
  96: "#7dd3fc",
  97: "#ffffff",
};

function parseAnsiLine(raw: string): AnsiSegment[] {
  const re = /\x1b\[([0-9;]*)m/g;
  const segments: AnsiSegment[] = [];
  let lastIndex = 0;
  let color: string | undefined;
  let bold = false;
  let m: RegExpExecArray | null;

  while ((m = re.exec(raw)) !== null) {
    if (m.index > lastIndex) {
      segments.push({ text: raw.slice(lastIndex, m.index), color, bold });
    }
    const codes = (m[1] || "0")
      .split(";")
      .map((s) => Number.parseInt(s, 10))
      .filter((n) => !Number.isNaN(n));
    for (const c of codes) {
      if (c === 0) {
        color = undefined;
        bold = false;
      } else if (c === 1) {
        bold = true;
      } else if (c === 22) {
        bold = false;
      } else if (c === 39) {
        color = undefined;
      } else if (ANSI_COLORS[c]) {
        color = ANSI_COLORS[c];
      }
    }
    lastIndex = re.lastIndex;
  }
  if (lastIndex < raw.length) {
    segments.push({ text: raw.slice(lastIndex), color, bold });
  }
  return segments;
}

interface ShellTab {
  id: string;
  label: string;
  cwd: string;
  shell: string;
  connected: boolean;
  exitedCode: number | null;
  output: string;
}

export function TerminalDrawer() {
  const open = useWorkbenchStore((s) => s.terminalOpen);
  const setOpen = useWorkbenchStore((s) => s.setTerminalOpen);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);

  const [height, setHeight] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem("kiri_terminal_height") || 0);
      if (Number.isFinite(saved) && saved >= 200 && saved <= 600) return saved;
    } catch {
      // ignore
    }
    return 260;
  });

  const [tabs, setTabs] = useState<ShellTab[]>([]);
  const [activeTabId, setActiveTabId] = useState<string>("");
  const [cmdInput, setCmdInput] = useState("");
  const [history, setHistory] = useState<string[]>([]);
  const [historyIdx, setHistoryIdx] = useState(-1);

  const socketsRef = useRef<Record<string, WebSocket>>({});
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const tabCounterRef = useRef(1);

  const appendOutput = useCallback((tabId: string, chunk: string) => {
    setTabs((prev) =>
      prev.map((t) => {
        if (t.id !== tabId) return t;
        const next = (t.output + chunk).slice(-80_000);
        return { ...t, output: next };
      })
    );
  }, []);

  const spawnTab = useCallback(
    (workspaceOverride?: string) => {
      const num = tabCounterRef.current++;
      const tabId = `term_${num}_${Date.now().toString(36)}`;
      const wsPath = workspaceOverride ?? activeWorkspace ?? "";
      const newTab: ShellTab = {
        id: tabId,
        label: `Shell ${num}`,
        cwd: wsPath || "workspace",
        shell: "powershell",
        connected: false,
        exitedCode: null,
        output: "",
      };
      setTabs((prev) => [...prev, newTab]);
      setActiveTabId(tabId);

      try {
        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const qs = wsPath ? `?workspace=${encodeURIComponent(wsPath)}` : "";
        const ws = new WebSocket(`${proto}//${window.location.host}/ws/terminal${qs}`);
        socketsRef.current[tabId] = ws;

        ws.onopen = () => {
          setTabs((prev) =>
            prev.map((t) => (t.id === tabId ? { ...t, connected: true, exitedCode: null } : t))
          );
        };
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data || "{}")) as Record<string, unknown>;
            const mtype = String(msg.type || "");
            if (mtype === "ready") {
              setTabs((prev) =>
                prev.map((t) =>
                  t.id === tabId
                    ? {
                        ...t,
                        connected: true,
                        cwd: String(msg.cwd || t.cwd),
                        shell: String(msg.shell || t.shell),
                      }
                    : t
                )
              );
            } else if (mtype === "cwd") {
              setTabs((prev) =>
                prev.map((t) => (t.id === tabId ? { ...t, cwd: String(msg.cwd || t.cwd) } : t))
              );
            } else if (mtype === "output") {
              appendOutput(tabId, String(msg.data || ""));
            } else if (mtype === "exit") {
              const code = Number(msg.code ?? 0);
              setTabs((prev) =>
                prev.map((t) =>
                  t.id === tabId
                    ? {
                        ...t,
                        connected: false,
                        exitedCode: code,
                        output: `${t.output}\n[Process exited with code ${code}]\n`,
                      }
                    : t
                )
              );
            }
          } catch {
            // ignore malformed frame
          }
        };
        ws.onclose = () => {
          delete socketsRef.current[tabId];
          setTabs((prev) => prev.map((t) => (t.id === tabId ? { ...t, connected: false } : t)));
        };
        ws.onerror = () => {
          ws.close();
        };
      } catch {
        appendOutput(tabId, "[Failed to connect terminal WebSocket]\n");
      }
    },
    [activeWorkspace, appendOutput]
  );

  // Auto-create initial shell tab when opened for the first time
  useEffect(() => {
    if (open && tabs.length === 0) {
      spawnTab();
    }
  }, [open, tabs.length, spawnTab]);

  // Clean up sockets on unmount
  useEffect(() => {
    return () => {
      for (const ws of Object.values(socketsRef.current)) {
        try {
          ws.close();
        } catch {
          // ignore
        }
      }
      socketsRef.current = {};
    };
  }, []);

  const activeTab = tabs.find((t) => t.id === activeTabId) || tabs[0] || null;

  useEffect(() => {
    if (!open || !scrollRef.current) return;
    scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [open, activeTab?.output]);

  const sendCommand = (rawCmd?: string) => {
    if (!activeTab) return;
    const cmd = rawCmd !== undefined ? rawCmd : cmdInput;
    const ws = socketsRef.current[activeTab.id];
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const trimmed = cmd.trim();
    if (trimmed) {
      setHistory((prev) => [trimmed, ...prev.slice(0, 49)]);
      setHistoryIdx(-1);
    }
    appendOutput(activeTab.id, `\x1b[36m❯\x1b[0m ${cmd}\n`);
    ws.send(JSON.stringify({ type: "input", data: `${cmd}\r\n` }));
    if (rawCmd === undefined) setCmdInput("");
    inputRef.current?.focus();
  };

  const killActiveShell = () => {
    if (!activeTab) return;
    const ws = socketsRef.current[activeTab.id];
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "kill" }));
      ws.close();
    }
  };

  const closeTab = (tabId: string) => {
    const ws = socketsRef.current[tabId];
    if (ws) {
      try {
        ws.send(JSON.stringify({ type: "kill" }));
      } catch {
        // ignore
      }
      ws.close();
      delete socketsRef.current[tabId];
    }
    setTabs((prev) => {
      const next = prev.filter((t) => t.id !== tabId);
      if (activeTabId === tabId) {
        setActiveTabId(next[0]?.id || "");
      }
      return next;
    });
  };

  const clearOutput = () => {
    if (!activeTab) return;
    setTabs((prev) => prev.map((t) => (t.id === activeTab.id ? { ...t, output: "" } : t)));
  };

  const askKiriToFix = () => {
    if (!activeTab) return;
    const clean = activeTab.output.replace(/\x1b\[[0-9;]*m/g, "");
    const tail = clean.split(/\r?\n/).slice(-40).join("\n").trim();
    const prompt = tail
      ? `Diagnose and fix this terminal output from \`${activeTab.cwd}\`:\n\n\`\`\`text\n${tail}\n\`\`\``
      : `Help me troubleshoot my current terminal session in \`${activeTab.cwd}\`.`;
    injectComposerPrompt(prompt);
  };

  const onDragStart = (e: ReactMouseEvent) => {
    e.preventDefault();
    const startY = e.clientY;
    const startH = height;
    const maxH = Math.round(window.innerHeight * 0.55);

    const onMove = (ev: MouseEvent) => {
      const nextH = Math.max(200, Math.min(maxH, startH + (startY - ev.clientY)));
      setHeight(nextH);
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      try {
        localStorage.setItem("kiri_terminal_height", String(height));
      } catch {
        // ignore
      }
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };

  const onInputKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter") {
      e.preventDefault();
      sendCommand();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (history.length === 0) return;
      const nextIdx = Math.min(history.length - 1, historyIdx + 1);
      setHistoryIdx(nextIdx);
      setCmdInput(history[nextIdx] || "");
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (historyIdx <= 0) {
        setHistoryIdx(-1);
        setCmdInput("");
      } else {
        const nextIdx = historyIdx - 1;
        setHistoryIdx(nextIdx);
        setCmdInput(history[nextIdx] || "");
      }
    }
  };

  if (!open) return null;

  const lines = (activeTab?.output || "").split(/\r?\n/);

  return (
    <section
      aria-label="Interactive Terminal Drawer"
      style={{ height: `${height}px` }}
      className="shrink-0 border-t border-[var(--border-strong)] bg-[var(--bg-elevated)] flex flex-col relative z-20"
    >
      {/* Top Drag Resize Handle */}
      <div
        role="separator"
        aria-orientation="horizontal"
        aria-label="Resize terminal drawer"
        onMouseDown={onDragStart}
        className="h-1.5 -mt-0.5 cursor-row-resize hover:bg-[var(--accent)]/50 transition-colors shrink-0"
      />

      {/* Header & Shell Tabs */}
      <div className="h-9 px-3 border-b border-[var(--border-subtle)] bg-[var(--bg-rail)] flex items-center justify-between gap-2 shrink-0 select-none">
        <div className="flex items-center gap-1.5 min-w-0 overflow-x-auto">
          <Terminal className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
          {tabs.map((t) => {
            const isAct = activeTab?.id === t.id;
            return (
              <div
                key={t.id}
                className={`group inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md text-[11px] font-medium cursor-pointer transition ${
                  isAct
                    ? "bg-[var(--bg-panel)] text-[var(--text-primary)] ring-1 ring-[var(--border-strong)]"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                }`}
                onClick={() => setActiveTabId(t.id)}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full ${
                    t.connected ? "bg-[var(--ok)]" : "bg-[var(--text-muted)]"
                  }`}
                />
                <span>{t.label}</span>
                <span className="text-[10px] font-mono opacity-60">{t.shell}</span>
                {tabs.length > 1 && (
                  <button
                    type="button"
                    onClick={(ev) => {
                      ev.stopPropagation();
                      closeTab(t.id);
                    }}
                    aria-label={`Close ${t.label}`}
                    className="p-0.5 rounded hover:bg-[var(--bg-base)] text-[var(--text-muted)]"
                  >
                    <X className="w-2.5 h-2.5" />
                  </button>
                )}
              </div>
            );
          })}
          <button
            type="button"
            onClick={() => spawnTab()}
            aria-label="New Shell"
            title="New Shell"
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] transition"
          >
            <Plus className="w-3 h-3" /> New Shell
          </button>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {activeTab?.cwd && (
            <span
              title={activeTab.cwd}
              className="hidden md:inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10.5px] font-mono text-[var(--text-muted)] bg-[var(--bg-base)] border border-[var(--border-subtle)] max-w-[220px] truncate"
            >
              <FolderGit2 className="w-3 h-3 text-[var(--accent-2)] shrink-0" />
              <span className="truncate">{activeTab.cwd.split(/[\\/]/).filter(Boolean).pop() || activeTab.cwd}</span>
            </span>
          )}
          <button
            type="button"
            onClick={askKiriToFix}
            className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-semibold bg-[var(--accent-soft)] text-[var(--accent)] hover:brightness-110 transition"
          >
            <Sparkles className="w-3 h-3" />
            Ask Kiri to Fix
          </button>
          <button
            type="button"
            onClick={clearOutput}
            title="Clear output"
            aria-label="Clear terminal"
            className="p-1 rounded-md text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={killActiveShell}
            title="Kill shell process"
            aria-label="Kill shell"
            className="p-1 rounded-md text-[var(--danger)] hover:bg-[var(--danger)]/15"
          >
            <Square className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setOpen(false)}
            title="Close Terminal (Ctrl+J)"
            aria-label="Close terminal drawer"
            className="p-1 rounded-md text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {/* Scrollable ANSI Output */}
      <div
        ref={scrollRef}
        onClick={() => inputRef.current?.focus()}
        className="flex-1 overflow-y-auto px-3.5 py-2 font-mono text-[12px] leading-relaxed bg-[var(--code-bg)] text-[var(--code-text)] select-text"
      >
        {activeTab?.output ? (
          lines.map((line, i) => (
            <div key={i} className="whitespace-pre-wrap break-all min-h-[1.25em]">
              {parseAnsiLine(line).map((seg, j) => (
                <span
                  key={j}
                  style={{
                    color: seg.color,
                    fontWeight: seg.bold ? 600 : undefined,
                  }}
                >
                  {seg.text}
                </span>
              ))}
            </div>
          ))
        ) : (
          <div className="text-[11.5px] text-[var(--text-muted)]">
            Interactive shell ready ({activeTab?.shell || "powershell"}). Type a command below and press Enter.
          </div>
        )}
      </div>

      {/* Command Prompt Bar */}
      <div className="h-9 px-3 border-t border-[var(--border-subtle)] bg-[var(--bg-panel)] flex items-center gap-2 shrink-0">
        <span className="font-mono text-xs font-bold text-[var(--accent)] select-none">❯</span>
        <input
          ref={inputRef}
          value={cmdInput}
          onChange={(e) => setCmdInput(e.target.value)}
          onKeyDown={onInputKeyDown}
          placeholder={
            activeTab?.connected
              ? "Run shell command (↑/↓ history)..."
              : "Shell disconnected — click + New Shell"
          }
          aria-label="Terminal command input"
          disabled={!activeTab?.connected}
          className="flex-1 bg-transparent font-mono text-xs text-[var(--text-primary)] placeholder:text-[var(--text-muted)] outline-none disabled:opacity-50"
        />
        <button
          type="button"
          onClick={() => sendCommand()}
          disabled={!activeTab?.connected || !cmdInput.trim()}
          aria-label="Execute terminal command"
          className="px-2.5 py-1 rounded-md text-[11px] font-medium bg-[var(--accent)] text-white disabled:opacity-40 inline-flex items-center gap-1"
        >
          <Send className="w-3 h-3" /> Run
        </button>
      </div>
    </section>
  );
}
