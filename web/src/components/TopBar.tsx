import {
  Bell,
  BellOff,
  FolderGit2,
  PanelLeft,
  PanelRight,
  Palette,
  Shield,
  ShieldAlert,
  Sparkles,
  CircleDot,
} from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { ThemeId, TrustMode } from "../types";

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
    inspectorOpen,
    toggleRail,
    setInspector,
    setTrustMode,
    setDndMode,
    setOverlayCompact,
    setTheme,
  } = useWorkbenchStore();

  return (
    <header className="h-12 px-3 flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] shrink-0">
      <div className="flex items-center gap-2.5 min-w-0">
        <button
          onClick={toggleRail}
          className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          title="Toggle Sidebar"
        >
          <PanelLeft className="w-4 h-4" />
        </button>

        <div className="flex items-center gap-2">
          <span
            className={`w-2.5 h-2.5 rounded-full ${
              wsConnected ? "bg-[var(--ok)] shadow-[0_0_8px_var(--ok)]" : "bg-[var(--warn)]"
            }`}
            title={wsConnected ? "Connected to Kiri Core" : "Reconnecting..."}
          />
          <span className="font-semibold text-sm tracking-tight">Kiri</span>
          <span className="text-[11px] px-2 py-0.5 rounded-full bg-[var(--accent-soft)] text-[var(--accent)] font-medium capitalize">
            {runtime.mood}
          </span>
        </div>

        {runtime.active_workspace_path && (
          <div
            className="hidden md:flex items-center gap-1.5 text-xs text-[var(--text-secondary)] px-2.5 py-1 rounded-md bg-[var(--bg-panel)] border border-[var(--border-subtle)] truncate max-w-[260px]"
            title={runtime.active_workspace_path}
          >
            <FolderGit2 className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />
            <span className="truncate">{runtime.active_workspace_path}</span>
          </div>
        )}
      </div>

      <div className="flex items-center gap-2">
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
                onClick={() => void setTrustMode(opt.id)}
                title={opt.hint}
                className={`px-2.5 py-1 rounded-md text-xs font-medium transition flex items-center gap-1 ${
                  active
                    ? "bg-[var(--accent)] text-white shadow-sm"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                {opt.id === "plan" && <Shield className="w-3 h-3" />}
                {opt.id === "supervised" && <ShieldAlert className="w-3 h-3" />}
                {opt.id === "full_auto" && <Sparkles className="w-3 h-3" />}
                {opt.label}
              </button>
            );
          })}
        </div>

        <button
          onClick={() => void setDndMode(!runtime.dnd_mode)}
          title={runtime.dnd_mode ? "Do Not Disturb is ON" : "Enable Do Not Disturb"}
          className={`p-1.5 rounded-lg border transition ${
            runtime.dnd_mode
              ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)]"
              : "border-transparent hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          }`}
        >
          {runtime.dnd_mode ? <BellOff className="w-4 h-4" /> : <Bell className="w-4 h-4" />}
        </button>

        <button
          onClick={() => void setOverlayCompact(!runtime.compact_overlay_mode)}
          title="Toggle Compact Overlay Orb Mode (Ctrl+Alt+M)"
          className={`p-1.5 rounded-lg border transition ${
            runtime.compact_overlay_mode
              ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)]"
              : "border-transparent hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          }`}
        >
          <CircleDot className="w-4 h-4" />
        </button>

        <div className="flex items-center gap-1 px-1.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Palette className="w-3.5 h-3.5 text-[var(--text-secondary)]" />
          <select
            value={theme}
            onChange={(e) => setTheme(e.target.value as ThemeId)}
            className="bg-transparent text-xs text-[var(--text-primary)] outline-none cursor-pointer"
            aria-label="Theme"
          >
            {THEMES.map((t) => (
              <option key={t.id} value={t.id} className="bg-[#111520] text-white">
                {t.label}
              </option>
            ))}
          </select>
        </div>

        <button
          onClick={() => setInspector(!inspectorOpen)}
          title="Toggle Inspector Drawer"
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
