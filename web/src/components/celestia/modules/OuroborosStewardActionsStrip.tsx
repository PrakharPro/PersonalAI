import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle, AppWindow, CheckCircle2, FilePenLine, FolderOpen,
  Play, RefreshCw, RotateCcw, SlidersHorizontal, Sparkles, X,
} from "lucide-react";
import { StatusChip, type CelestiaTone } from "../CelestiaPrimitives";

export interface StewardPendingAction {
  action_id: string;
  id: string;
  kind: string;
  category: string;
  title: string;
  summary: string;
  status: string;
  ts: string;
  undoable: boolean;
  target: string;
  payload: Record<string, unknown>;
}

export interface StewardExecutedAction {
  action_id: string;
  proposal_id?: string;
  kind: string;
  title: string;
  summary: string;
  undoable: boolean;
  undone: boolean;
  before_snapshot?: Record<string, unknown>;
  after_snapshot?: Record<string, unknown>;
  undo_dialog?: string;
}

interface StewardActionToast { id: number; tone: "ok" | "err"; message: string; }

export interface OuroborosStewardActionsStripProps {
  compact?: boolean;
  onActionFeedback?: (message: string) => void;
}

export function stewardActionMeta(kind: string): { label: string; tone: CelestiaTone } {
  switch (String(kind || "").toLowerCase()) {
    case "open_file": return { label: "FILE", tone: "cyan" };
    case "launch_app": return { label: "APP", tone: "gold" };
    case "write_note":
    case "write_file": return { label: "NOTE", tone: "iris" };
    case "toggle_setting": return { label: "SETTING", tone: "warn" };
    case "workspace_sync": return { label: "WORKSPACE", tone: "ok" };
    default: return { label: "OS ACTION", tone: "neutral" };
  }
}

function ActionIcon({ kind }: { kind: string }) {
  const k = String(kind || "").toLowerCase();
  if (k === "open_file") return <FolderOpen className="w-3.5 h-3.5 shrink-0 text-[var(--cel-cyan)]" />;
  if (k === "launch_app") return <AppWindow className="w-3.5 h-3.5 shrink-0 text-[var(--cel-gold)]" />;
  if (k === "write_note" || k === "write_file") return <FilePenLine className="w-3.5 h-3.5 shrink-0 text-[var(--cel-iris)]" />;
  if (k === "toggle_setting") return <SlidersHorizontal className="w-3.5 h-3.5 shrink-0 text-[var(--cel-state-warn)]" />;
  return <Sparkles className="w-3.5 h-3.5 shrink-0 text-[var(--cel-text-3)]" />;
}

export function OuroborosStewardActionsStrip({ compact = false, onActionFeedback }: OuroborosStewardActionsStripProps) {
  const [pending, setPending] = useState<StewardPendingAction[]>([]);
  const [executed, setExecuted] = useState<StewardExecutedAction[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [toast, setToast] = useState<StewardActionToast | null>(null);

  const pushToast = useCallback((tone: "ok" | "err", message: string) => {
    setToast({ id: Date.now(), tone, message });
    if (tone === "ok") onActionFeedback?.(message);
  }, [onActionFeedback]);

  const loadActions = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    try {
      const res = await fetch("/api/steward/pending_actions", { signal });
      if (!res.ok) return;
      const body = (await res.json()) as {
        ok?: boolean;
        pending_actions?: StewardPendingAction[];
        actions?: StewardPendingAction[];
        recent_actions?: StewardExecutedAction[];
      };
      if (body.ok) {
        const nextPending = Array.isArray(body.pending_actions)
          ? body.pending_actions
          : Array.isArray(body.actions) ? body.actions : [];
        setPending(nextPending);
        if (Array.isArray(body.recent_actions)) setExecuted(body.recent_actions);
      }
    } catch (err) {
      if ((err as { name?: string })?.name === "AbortError") return;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    void loadActions(ctrl.signal);
    return () => ctrl.abort();
  }, [loadActions]);

  const handleExecute = async (act: StewardPendingAction) => {
    setBusyId(act.action_id);
    try {
      const res = await fetch("/api/steward/execute_action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action_id: act.action_id }),
      });
      const data = (await res.json().catch(() => ({}))) as {
        ok?: boolean;
        error?: string;
        ledger_action_id?: string;
        undoable?: boolean;
        before_snapshot?: Record<string, unknown>;
        after_snapshot?: Record<string, unknown>;
      };
      if (!res.ok || !data.ok) {
        pushToast("err", data.error || `Failed to execute ${act.title}`);
        return;
      }
      const nextExec: StewardExecutedAction = {
        action_id: data.ledger_action_id || act.action_id,
        proposal_id: act.action_id,
        kind: act.kind,
        title: act.title,
        summary: act.summary,
        undoable: Boolean(data.undoable ?? act.undoable),
        undone: false,
        before_snapshot: data.before_snapshot,
        after_snapshot: data.after_snapshot,
      };
      setPending((cur) => cur.filter((p) => p.action_id !== act.action_id));
      setExecuted((cur) => [nextExec, ...cur.filter((x) => x.action_id !== nextExec.action_id)].slice(0, 8));
      setSelectedId((cur) => (cur === act.action_id ? null : cur));
      pushToast("ok", `Executed: ${act.title}`);
    } catch {
      pushToast("err", `Network error executing ${act.title}`);
    } finally {
      setBusyId(null);
    }
  };

  const handleUndo = async (item: StewardExecutedAction) => {
    setBusyId(item.action_id);
    try {
      const res = await fetch("/api/steward/undo_action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action_id: item.action_id }),
      });
      const data = (await res.json().catch(() => ({}))) as {
        ok?: boolean;
        error?: string;
        undo_dialog?: string;
      };
      if (!res.ok || !data.ok) {
        pushToast("err", data.error || `Failed to undo ${item.title}`);
        return;
      }
      setExecuted((cur) =>
        cur.map((entry) =>
          entry.action_id === item.action_id
            ? { ...entry, undone: true, undo_dialog: data.undo_dialog || entry.undo_dialog }
            : entry
        )
      );
      pushToast("ok", data.undo_dialog || `Reversed: ${item.title}`);
    } catch {
      pushToast("err", `Network error undoing ${item.title}`);
    } finally {
      setBusyId(null);
    }
  };

  const selected = pending.find((p) => p.action_id === selectedId) || null;
  const isEmpty = pending.length === 0 && executed.length === 0;
  const toastVars = toast?.tone === "ok"
    ? { backgroundColor: "var(--cel-state-ok-soft)", borderColor: "var(--cel-state-ok-line)", color: "var(--cel-state-ok)" }
    : { backgroundColor: "var(--cel-state-err-soft)", borderColor: "var(--cel-state-err-line)", color: "var(--cel-state-err)" };

  return (
    <section
      className={`cel-panel ${compact ? "p-3" : "p-4"} space-y-2.5`}
      data-testid="ouroboros-steward-actions-strip"
      aria-label="Steward Windows OS Actions"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <SlidersHorizontal className="w-4 h-4 text-[var(--cel-gold)] shrink-0" />
          <h3 className="cel-pane-title truncate">Steward Windows OS Actions</h3>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <StatusChip
            label={pending.length > 0 ? `${pending.length} PENDING` : "STANDBY"}
            tone={pending.length > 0 ? "gold" : "neutral"}
            dot={pending.length > 0}
            size="sm"
          />
          {executed.length > 0 && <StatusChip label={`${executed.length} RECENT`} tone="cyan" size="sm" />}
          <button
            type="button"
            onClick={() => void loadActions()}
            disabled={loading}
            aria-label="Refresh steward actions"
            className="cel-btn p-1.5"
            title="Refresh steward actions"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "cel-orbit-spin" : ""}`} />
          </button>
        </div>
      </div>

      {toast && (
        <div
          key={toast.id}
          role="status"
          aria-live="polite"
          data-testid="steward-action-toast"
          className="px-3 py-2 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[11.5px] font-medium"
          style={toastVars}
        >
          <span className="inline-flex items-center gap-1.5 min-w-0">
            {toast.tone === "ok" ? <CheckCircle2 className="w-3.5 h-3.5 shrink-0" /> : <AlertTriangle className="w-3.5 h-3.5 shrink-0" />}
            <span className="truncate">{toast.message}</span>
          </span>
          <button type="button" aria-label="Dismiss toast" onClick={() => setToast(null)} className="p-0.5 rounded hover:opacity-80 shrink-0">
            <X className="w-3 h-3" />
          </button>
        </div>
      )}

      {isEmpty ? (
        <div className="px-3 py-2.5 rounded-[var(--cel-r-control)] border border-dashed border-[var(--cel-hairline)] text-[11.5px] text-[var(--cel-text-3)]">
          No pending Steward OS actions — open file, launch app, write note, and toggle setting proposals appear here for one-click control and undo.
        </div>
      ) : (
        <div className="space-y-2">
          {pending.length > 0 && (
            <div className="flex flex-wrap gap-2">
              {pending.map((act) => {
                const meta = stewardActionMeta(act.kind);
                const isSelected = selectedId === act.action_id;
                const isBusy = busyId === act.action_id;
                const toggleSel = () => setSelectedId((cur) => (cur === act.action_id ? null : act.action_id));
                return (
                  <div
                    key={act.action_id}
                    role="button"
                    tabIndex={0}
                    data-testid="steward-action-chip"
                    data-action-id={act.action_id}
                    data-action-kind={act.kind}
                    aria-pressed={isSelected}
                    onClick={toggleSel}
                    onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleSel(); } }}
                    className={`px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center gap-2 transition cursor-pointer min-w-0 max-w-full ${
                      isSelected ? "border-[var(--cel-gold-line)] bg-[var(--cel-gold-soft)]" : "border-[var(--cel-hairline)] bg-[var(--cel-void)] hover:border-[var(--cel-cyan-line)]"
                    }`}
                  >
                    <ActionIcon kind={act.kind} />
                    <StatusChip label={meta.label} tone={meta.tone} size="sm" />
                    <span className="text-[11.5px] font-medium text-[var(--cel-text-1)] truncate max-w-[200px]" title={act.title}>{act.title}</span>
                    <button
                      type="button"
                      data-testid="steward-execute-btn"
                      disabled={isBusy}
                      onClick={(e) => { e.stopPropagation(); void handleExecute(act); }}
                      className="cel-btn cel-btn-gold px-2 py-0.5 text-[10.5px] font-semibold shrink-0"
                    >
                      <Play className="w-2.5 h-2.5" />
                      {isBusy ? "Running..." : "Execute"}
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {selected && (
            <div className="px-3 py-2 rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] flex flex-wrap items-center justify-between gap-2 text-[11px]">
              <div className="min-w-0 space-y-0.5">
                <div className="text-[var(--cel-text-1)] font-medium">{selected.summary || selected.title}</div>
                <div className="font-mono text-[10px] text-[var(--cel-text-3)] truncate">
                  {selected.category.toUpperCase()}{selected.target ? ` · ${selected.target}` : ""}{selected.undoable ? " · REVERSIBLE" : ""}
                </div>
              </div>
              <button type="button" aria-label="Close action details" onClick={() => setSelectedId(null)} className="p-0.5 rounded text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]">
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {executed.length > 0 && (
            <div className="pt-2 border-t border-[var(--cel-hairline)] space-y-1.5" data-testid="steward-executed-actions">
              <span className="cel-telemetry">RECENT EXECUTED &amp; UNDO</span>
              <div className="flex flex-wrap gap-2">
                {executed.slice(0, 6).map((item) => {
                  const isBusy = busyId === item.action_id;
                  return (
                    <div key={item.action_id} className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] flex items-center gap-2 min-w-0 max-w-full">
                      <ActionIcon kind={item.kind} />
                      <span className={`text-[11px] truncate max-w-[180px] ${item.undone ? "line-through text-[var(--cel-text-3)]" : "text-[var(--cel-text-1)] font-medium"}`} title={item.title}>{item.title}</span>
                      <StatusChip label={item.undone ? "UNDONE" : "EXECUTED"} tone={item.undone ? "neutral" : "ok"} size="sm" />
                      {item.undoable && !item.undone && (
                        <button
                          type="button"
                          data-testid="steward-undo-btn"
                          disabled={isBusy}
                          onClick={() => void handleUndo(item)}
                          className="cel-btn px-2 py-0.5 text-[10.5px] font-semibold shrink-0"
                          style={{ borderColor: "var(--cel-state-warn-line)", backgroundColor: "var(--cel-state-warn-soft)", color: "var(--cel-state-warn)" }}
                        >
                          <RotateCcw className="w-2.5 h-2.5" />
                          {isBusy ? "Reversing..." : "Undo"}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
