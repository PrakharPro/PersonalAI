import { useEffect, useRef, useState } from "react";
import {
  Activity,
  AudioWaveform,
  Bell,
  BellOff,
  Check,
  CircleDot,
  FolderGit2,
  Minus,
  PanelLeft,
  PanelRight,
  Pin,
  Square,
  Terminal,
  X,
} from "lucide-react";
import { countActiveRuns, useWorkbenchStore } from "../store";
import { CheckpointsPopover } from "./CheckpointsPopover";
import { GitSyncPopover } from "./GitSyncPopover";

export function TopBar() {
  const runtime = useWorkbenchStore((s) => s.runtime);
  const threads = useWorkbenchStore((s) => s.threads);
  const wsConnected = useWorkbenchStore((s) => s.wsConnected);
  const canvasOpen = useWorkbenchStore((s) => s.canvasOpen);
  const mobileRailOpen = useWorkbenchStore((s) => s.mobileRailOpen);
  const activityStatus = useWorkbenchStore((s) => s.activityStatus);
  const subagents = useWorkbenchStore((s) => s.subagents);
  const projectRuns = useWorkbenchStore((s) => s.projectRuns);
  const shellJobs = useWorkbenchStore((s) => s.shellJobs);
  const workerJobs = useWorkbenchStore((s) => s.workerJobs);
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);

  const toggleRail = useWorkbenchStore((s) => s.toggleRail);
  const setMobileRailOpen = useWorkbenchStore((s) => s.setMobileRailOpen);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const setCanvasOpen = useWorkbenchStore((s) => s.setCanvasOpen);
  const terminalOpen = useWorkbenchStore((s) => s.terminalOpen);
  const toggleTerminal = useWorkbenchStore((s) => s.toggleTerminal);
  const voiceOrbOpen = useWorkbenchStore((s) => s.voiceOrbOpen);
  const setVoiceOrbOpen = useWorkbenchStore((s) => s.setVoiceOrbOpen);
  const setDndMode = useWorkbenchStore((s) => s.setDndMode);
  const setOverlayCompact = useWorkbenchStore((s) => s.setOverlayCompact);
  const renameThread = useWorkbenchStore((s) => s.renameThread);
  const setThreadWorkspace = useWorkbenchStore((s) => s.setThreadWorkspace);

  const activeThread = threads.find((t) => t.id === (runtime.active_thread_id || "default"));
  const activeTaskCount = countActiveRuns({
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
  });

  const [editingTitle, setEditingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [wsPopoverOpen, setWsPopoverOpen] = useState(false);
  const [wsDraft, setWsDraft] = useState("");
  const [presenceOpen, setPresenceOpen] = useState(false);
  const [isFramelessHost, setIsFramelessHost] = useState(false);
  const [alwaysOnTop, setAlwaysOnTop] = useState(false);

  const wsPopRef = useRef<HTMLDivElement | null>(null);
  const presPopRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    let cancelled = false;
    const checkHost = async () => {
      const api = window.pywebview?.api;
      if (!api) return;
      try {
        const framelessRaw = await api.is_frameless?.();
        const state = await api.get_window_state?.();
        if (cancelled) return;
        setIsFramelessHost(Boolean(framelessRaw ?? state?.frameless ?? false));
        setAlwaysOnTop(Boolean(state?.pinned));
      } catch {
        if (!cancelled) setIsFramelessHost(false);
      }
    };
    void checkHost();
    const onReady = () => void checkHost();
    window.addEventListener("pywebviewready", onReady);
    return () => {
      cancelled = true;
      window.removeEventListener("pywebviewready", onReady);
    };
  }, []);

  // Frameless window drag via native host (easy_drag is disabled in ui/workbench_host.py)
  const handleHeaderMouseDown = (e: React.MouseEvent<HTMLElement>) => {
    if (!isFramelessHost || e.button !== 0) return;
    const target = e.target as HTMLElement;
    if (target.closest("button, input, select, textarea, a, [data-no-drag='true']")) return;
    void window.pywebview?.api?.start_drag?.();
  };

  const handleHeaderDoubleClick = (e: React.MouseEvent<HTMLElement>) => {
    if (!isFramelessHost) return;
    const target = e.target as HTMLElement;
    if (target.closest("button, input, select, textarea, a, [data-no-drag='true']")) return;
    void window.pywebview?.api?.toggle_maximize?.();
  };

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (wsPopRef.current && !wsPopRef.current.contains(e.target as Node)) {
        setWsPopoverOpen(false);
      }
      if (presPopRef.current && !presPopRef.current.contains(e.target as Node)) {
        setPresenceOpen(false);
      }
    };
    window.addEventListener("mousedown", onOutside);
    return () => window.removeEventListener("mousedown", onOutside);
  }, []);

  const handleRailToggle = () => {
    if (window.innerWidth < 768) {
      setMobileRailOpen(!mobileRailOpen);
    } else {
      toggleRail();
    }
  };

  const recentWorkspaces = Array.from(
    new Set(threads.map((t) => t.workspace_path).filter(Boolean))
  ).slice(0, 6);

  const wsBasename = runtime.active_workspace_path
    ? runtime.active_workspace_path.split(/[\\/]/).filter(Boolean).pop() || runtime.active_workspace_path
    : "";

  const hostApi = window.pywebview?.api;

  return (
    <header
      onMouseDown={handleHeaderMouseDown}
      onDoubleClick={handleHeaderDoubleClick}
      className="h-10 px-2.5 flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] shrink-0 pywebview-drag-region select-none z-30"
    >
      {/* Left: Rail toggle + Breadcrumb + Workspace Switcher */}
      <div className="flex items-center gap-2 min-w-0">
        <button
          type="button"
          onClick={handleRailToggle}
          className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition"
          title="Toggle Sidebar (Ctrl+B)"
          aria-label="Toggle navigation sidebar"
        >
          <PanelLeft className="w-4 h-4" />
        </button>

        <span
          className={`w-2 h-2 rounded-full shrink-0 ${
            wsConnected ? "bg-[var(--ok)] shadow-[0_0_6px_var(--ok)]" : "bg-[var(--warn)] animate-pulse"
          }`}
          title={wsConnected ? "Connected to Kiri Core" : "Reconnecting..."}
        />

        {editingTitle && activeThread ? (
          <input
            autoFocus
            value={titleDraft}
            onChange={(e) => setTitleDraft(e.target.value)}
            onBlur={() => {
              setEditingTitle(false);
              if (titleDraft.trim()) void renameThread(activeThread.id, titleDraft.trim());
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                setEditingTitle(false);
                if (titleDraft.trim()) void renameThread(activeThread.id, titleDraft.trim());
              } else if (e.key === "Escape") {
                setEditingTitle(false);
              }
            }}
            className="text-xs font-semibold px-2 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-[var(--text-primary)] outline-none max-w-[200px]"
          />
        ) : (
          <button
            type="button"
            onClick={() => {
              if (!activeThread) return;
              setTitleDraft(activeThread.title);
              setEditingTitle(true);
            }}
            title="Click to rename thread"
            className="text-xs font-semibold text-[var(--text-primary)] truncate max-w-[200px] sm:max-w-[260px] hover:text-[var(--accent)] transition"
          >
            {activeThread?.title || "Kiri Workbench"}
          </button>
        )}

        {/* Interactive Workspace Switcher */}
        <div ref={wsPopRef} className="relative hidden md:block" data-no-drag="true">
          <button
            type="button"
            onClick={() => {
              setWsDraft(runtime.active_workspace_path || "");
              setWsPopoverOpen((v) => !v);
            }}
            className="h-6 px-2 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-panel)] hover:border-[var(--border-strong)] text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1.5 max-w-[200px] transition"
            title={runtime.active_workspace_path || "Bind workspace folder"}
          >
            <FolderGit2 className="w-3 h-3 text-[var(--accent-2)] shrink-0" />
            <span className="truncate font-mono">{wsBasename || "No workspace"}</span>
          </button>

          {wsPopoverOpen && (
            <div className="absolute left-0 top-full mt-1.5 w-80 rounded-xl glass-panel p-2.5 space-y-2 z-50 text-xs">
              <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)] px-1">
                Bind Thread Workspace
              </div>
              <div className="flex gap-1.5">
                <input
                  autoFocus
                  value={wsDraft}
                  onChange={(e) => setWsDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      setWsPopoverOpen(false);
                      void setThreadWorkspace(runtime.active_thread_id || "default", wsDraft);
                    }
                  }}
                  placeholder="C:\path\to\repo"
                  className="flex-1 min-w-0 px-2 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[11px] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  onClick={() => {
                    setWsPopoverOpen(false);
                    void setThreadWorkspace(runtime.active_thread_id || "default", wsDraft);
                  }}
                  className="px-2 py-1.5 rounded-lg bg-[var(--accent)] text-white hover:opacity-90"
                  title="Save workspace"
                >
                  <Check className="w-3.5 h-3.5" />
                </button>
              </div>
              {recentWorkspaces.length > 0 && (
                <div className="space-y-0.5 pt-1 border-t border-[var(--border-subtle)]">
                  <div className="text-[10px] text-[var(--text-muted)] px-1">Recent</div>
                  {recentWorkspaces.map((ws) => (
                    <button
                      key={ws}
                      type="button"
                      onClick={() => {
                        setWsPopoverOpen(false);
                        void setThreadWorkspace(runtime.active_thread_id || "default", ws);
                      }}
                      className="w-full px-2 py-1 rounded-md text-left font-mono text-[10.5px] truncate hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    >
                      {ws}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Right: Auto-hidden live activity pill + Git + Presence + Canvas + Native Caption Controls */}
      <div className="flex items-center gap-1.5 shrink-0" data-no-drag="true">
        {activeTaskCount > 0 && (
          <button
            type="button"
            onClick={() => setNav("runs")}
            data-active-tasks={activeTaskCount}
            aria-label={`Active background tasks: ${activeTaskCount}`}
            className="h-7 px-2.5 rounded-full text-[11px] font-medium bg-[var(--accent-soft)] border border-[var(--accent)]/40 text-[var(--accent)] inline-flex items-center gap-1.5 transition hover:opacity-90"
            title={activityStatus?.detail || "View running background tasks"}
          >
            <span className="relative flex h-1.5 w-1.5">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-[var(--accent)] opacity-75" />
              <span className="relative inline-flex rounded-full h-1.5 w-1.5 bg-[var(--accent)]" />
            </span>
            <Activity className="w-3 h-3" />
            <span className="hidden sm:inline max-w-[140px] truncate">
              {activityStatus?.label || `${activeTaskCount} Running`}
            </span>
            <span className="font-mono font-semibold">{activeTaskCount}</span>
          </button>
        )}

        <CheckpointsPopover />
        <GitSyncPopover />

        {/* Companion / DND quick popover */}
        <div ref={presPopRef} className="relative">
          <button
            type="button"
            onClick={() => setPresenceOpen((v) => !v)}
            className={`p-1.5 rounded-lg transition ${
              runtime.dnd_mode || runtime.compact_overlay_mode
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
            title="Companion & Quiet Controls"
            aria-label="Companion & Quiet Controls"
          >
            {runtime.dnd_mode ? <BellOff className="w-3.5 h-3.5" /> : <Bell className="w-3.5 h-3.5" />}
          </button>
          {presenceOpen && (
            <div className="absolute right-0 top-full mt-2 w-56 rounded-xl glass-panel p-2 space-y-1 z-50 text-xs">
              <button
                type="button"
                onClick={() => void setDndMode(!runtime.dnd_mode)}
                className="w-full px-2.5 py-2 rounded-lg hover:bg-[var(--bg-hover)] flex items-center justify-between"
              >
                <span className="inline-flex items-center gap-2">
                  {runtime.dnd_mode ? <BellOff className="w-3.5 h-3.5 text-[var(--accent)]" /> : <Bell className="w-3.5 h-3.5" />}
                  Do Not Disturb
                </span>
                <span className="font-mono text-[10px] text-[var(--text-muted)]">
                  {runtime.dnd_mode ? "ON" : "OFF"}
                </span>
              </button>
              <button
                type="button"
                onClick={() => void setOverlayCompact(!runtime.compact_overlay_mode)}
                className="w-full px-2.5 py-2 rounded-lg hover:bg-[var(--bg-hover)] flex items-center justify-between"
              >
                <span className="inline-flex items-center gap-2">
                  <CircleDot className="w-3.5 h-3.5 text-[var(--accent-2)]" />
                  Compact HUD Pill
                </span>
                <span className="font-mono text-[10px] text-[var(--text-muted)]">
                  {runtime.compact_overlay_mode ? "ON" : "OFF"}
                </span>
              </button>
            </div>
          )}
        </div>

        <button
          type="button"
          onClick={toggleTerminal}
          title="Toggle Interactive Terminal (Ctrl+J)"
          aria-label="Toggle Terminal Drawer"
          aria-expanded={terminalOpen}
          className={`p-1.5 rounded-lg transition ${
            terminalOpen
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          }`}
        >
          <Terminal className="w-4 h-4" />
        </button>

        <button
          type="button"
          onClick={() => setVoiceOrbOpen(!voiceOrbOpen)}
          title="Open Voice Orb HUD (Ctrl+Shift+V)"
          aria-label="Open Voice Orb"
          aria-expanded={voiceOrbOpen}
          className={`p-1.5 rounded-lg transition ${
            voiceOrbOpen
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          }`}
        >
          <AudioWaveform className="w-4 h-4" />
        </button>

        <button
          type="button"
          onClick={() => setCanvasOpen(!canvasOpen)}
          title="Toggle Live Canvas Split-Pane (Ctrl+\)"
          aria-label="Toggle Live Canvas"
          aria-expanded={canvasOpen}
          className={`p-1.5 rounded-lg transition ${
            canvasOpen
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          }`}
        >
          <PanelRight className="w-4 h-4" />
        </button>

        {/* Native PyWebView Frameless Caption Controls */}
        {isFramelessHost && hostApi && (
          <div className="flex items-center ml-1 pl-1.5 border-l border-[var(--border-subtle)] gap-0.5">
            <button
              type="button"
              onClick={async () => {
                const res = await hostApi.toggle_always_on_top?.();
                if (typeof res === "boolean") setAlwaysOnTop(res);
                else if (res && typeof res === "object" && "pinned" in res) setAlwaysOnTop(Boolean((res as { pinned?: boolean }).pinned));
                else setAlwaysOnTop(!alwaysOnTop);
              }}
              title="Pin window always on top"
              className={`p-1.5 rounded-md transition ${
                alwaysOnTop ? "text-[var(--accent)] bg-[var(--accent-soft)]" : "text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
              }`}
            >
              <Pin className="w-3 h-3" />
            </button>
            <button
              type="button"
              onClick={() => void hostApi.minimize?.()}
              title="Minimize"
              className="p-1.5 rounded-md text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
            >
              <Minus className="w-3 h-3" />
            </button>
            <button
              type="button"
              onClick={() => void hostApi.toggle_maximize?.()}
              title="Maximize / Restore"
              className="p-1.5 rounded-md text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
            >
              <Square className="w-2.5 h-2.5" />
            </button>
            <button
              type="button"
              onClick={() => void hostApi.close_or_hide?.()}
              title="Hide to tray"
              className="p-1.5 rounded-md text-[var(--text-muted)] hover:bg-[var(--danger)] hover:text-white transition"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}
      </div>
    </header>
  );
}
