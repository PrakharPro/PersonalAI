import {
  Activity,
  Bell,
  BellOff,
  CircleDot,
  FolderGit2,
  Palette,
  PanelLeft,
  PanelRight,
  Shield,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import { countActiveRuns, useWorkbenchStore } from "../store";
import type { ThemeId, TrustMode } from "../types";
import { GitPushButton } from "./GitPushButton";

const TRUST_OPTIONS: Array<{ id: TrustMode; label: string; hint: string }> = [
  { id: "plan", label: "Plan", hint: "Read-only — asks before any edit or command" },
  { id: "supervised", label: "Supervised", hint: "Asks before mutating actions" },
  { id: "full_auto", label: "Full Auto", hint: "Acts freely; prompts only on catastrophic/UAC/payment" },
];

const THEMES: Array<{ id: ThemeId; label: string }> = [
  { id: "obsidian", label: "Obsidian" },
  { id: "midnight", label: "Midnight" },
  { id: "paper", label: "Paper" },
  { id: "sakura", label: "Sakura" },
];

export function TopBar() {
  const {
    runtime,
    wsConnected,
    theme,
    nav,
    inspectorOpen,
    mobileRailOpen,
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
    activityStatus,
    toggleRail,
    setMobileRailOpen,
    setNav,
    setInspector,
    setTrustMode,
    setDndMode,
    setOverlayCompact,
    setTheme,
  } = useWorkbenchStore();

  const activeTaskCount = countActiveRuns({
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
  });

  const handleRailToggle = () => {
    if (window.innerWidth < 768) {
      setMobileRailOpen(!mobileRailOpen);
    } else {
      toggleRail();
    }
  };

  return (
    <header className="min-h-12 px-2.5 md:px-3 py-1.5 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] shrink-0">
      <div className="flex items-center gap-2 min-w-0">
        <button
          type="button"
          onClick={handleRailToggle}
          className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          title="Toggle Sidebar"
          aria-label="Toggle navigation sidebar"
        >
          <PanelLeft className="w-4 h-4" />
        </button>

        <div className="flex items-center gap-2 shrink-0">
          <span
            className={`w-2.5 h-2.5 rounded-full ${
              wsConnected ? "bg-[var(--ok)] shadow-[0_0_8px_var(--ok)]" : "bg-[var(--warn)]"
            }`}
            title={wsConnected ? "Connected to Kiri Core" : "Reconnecting..."}
            aria-label={wsConnected ? "WebSocket connected" : "WebSocket reconnecting"}
          />
          <span className="font-semibold text-sm tracking-tight">Kiri</span>
          <span className="hidden sm:inline-block text-[11px] px-2 py-0.5 rounded-full bg-[var(--accent-soft)] text-[var(--accent)] font-medium capitalize">
            {runtime.mood}
          </span>
        </div>

        {runtime.active_workspace_path && (
          <div
            className="hidden lg:flex items-center gap-1.5 text-xs text-[var(--text-secondary)] px-2.5 py-1 rounded-md bg-[var(--bg-panel)] border border-[var(--border-subtle)] truncate max-w-[240px]"
            title={runtime.active_workspace_path}
          >
            <FolderGit2 className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />
            <span className="truncate">{runtime.active_workspace_path}</span>
          </div>
        )}
      </div>

      <div className="flex items-center gap-1.5 md:gap-2 flex-wrap justify-end">
        <button
          type="button"
          onClick={() => setNav(nav === "runs" ? "chat" : "runs")}
          aria-label={`Active background tasks: ${activeTaskCount}`}
          title={
            activityStatus?.label
              ? `${activityStatus.label}${activityStatus.detail ? `: ${activityStatus.detail}` : ""}`
              : "View active background tasks and runs"
          }
          data-active-tasks={activeTaskCount}
          className={`px-2.5 py-1 rounded-full text-xs font-medium border transition inline-flex items-center gap-1.5 ${
            activeTaskCount > 0
              ? "bg-[var(--accent-soft)] border-[var(--accent)]/50 text-[var(--accent)]"
              : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          }`}
        >
          <span className="relative flex h-2 w-2">
            {activeTaskCount > 0 && (
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-[var(--accent)] opacity-75" />
            )}
            <span
              className={`relative inline-flex rounded-full h-2 w-2 ${
                activeTaskCount > 0 ? "bg-[var(--accent)]" : "bg-[var(--text-muted)]"
              }`}
            />
          </span>
          <Activity className="w-3.5 h-3.5" />
          <span className="hidden sm:inline">Active Tasks</span>
          <span className="font-mono font-semibold">{activeTaskCount}</span>
        </button>

        <GitPushButton compact />

        <div
          className="flex items-center p-0.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]"
          role="group"
          aria-label="Trust Mode"
        >
          {TRUST_OPTIONS.map((opt) => {
            const active = runtime.trust_mode === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                onClick={() => void setTrustMode(opt.id)}
                title={opt.hint}
                aria-label={`Trust mode: ${opt.label}`}
                aria-pressed={active}
                className={`px-2 py-1 rounded-md text-xs font-medium transition flex items-center gap-1 ${
                  active
                    ? "bg-[var(--accent)] text-white shadow-sm"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                {opt.id === "plan" && <Shield className="w-3 h-3" />}
                {opt.id === "supervised" && <ShieldAlert className="w-3 h-3" />}
                {opt.id === "full_auto" && <Sparkles className="w-3 h-3" />}
                <span className="hidden sm:inline">{opt.label}</span>
              </button>
            );
          })}
        </div>

        <button
          type="button"
          onClick={() => void setDndMode(!runtime.dnd_mode)}
          title={runtime.dnd_mode ? "Do Not Disturb is ON" : "Enable Do Not Disturb"}
          aria-label={runtime.dnd_mode ? "Disable Do Not Disturb" : "Enable Do Not Disturb"}
          aria-pressed={runtime.dnd_mode}
          className={`p-1.5 rounded-lg border transition ${
            runtime.dnd_mode
              ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)]"
              : "border-transparent hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          }`}
        >
          {runtime.dnd_mode ? <BellOff className="w-4 h-4" /> : <Bell className="w-4 h-4" />}
        </button>

        <button
          type="button"
          onClick={() => void setOverlayCompact(!runtime.compact_overlay_mode)}
          title="Toggle Compact Overlay Orb Mode (Ctrl+Alt+M)"
          aria-label="Toggle Compact Overlay Orb Mode"
          aria-pressed={runtime.compact_overlay_mode}
          className={`hidden sm:inline-flex p-1.5 rounded-lg border transition ${
            runtime.compact_overlay_mode
              ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)]"
              : "border-transparent hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          }`}
        >
          <CircleDot className="w-4 h-4" />
        </button>

        <div className="flex items-center gap-1 px-1.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Palette className="w-3.5 h-3.5 text-[var(--text-secondary)] shrink-0" />
          <select
            value={theme}
            onChange={(e) => setTheme(e.target.value as ThemeId)}
            className="bg-transparent text-xs text-[var(--text-primary)] outline-none cursor-pointer"
            aria-label="Color Theme"
          >
            {THEMES.map((t) => (
              <option
                key={t.id}
                value={t.id}
                className="bg-[var(--select-bg)] text-[var(--select-text)]"
              >
                {t.label}
              </option>
            ))}
          </select>
        </div>

        <button
          type="button"
          onClick={() => setInspector(!inspectorOpen)}
          title="Toggle Inspector Drawer"
          aria-label={inspectorOpen ? "Close Inspector Drawer" : "Open Inspector Drawer"}
          aria-expanded={inspectorOpen}
          className={`p-1.5 rounded-lg transition ${
            inspectorOpen
              ? "bg-[var(--accent-soft)] text-[var(--accent)]"
              : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          }`}
        >
          <PanelRight className="w-4 h-4" />
        </button>
      </div>
    </header>
  );
}
