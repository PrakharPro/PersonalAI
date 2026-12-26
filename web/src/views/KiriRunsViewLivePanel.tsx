import { CheckCircle2, Clock, Loader2, Pause, Play, Radio, XCircle } from "lucide-react";
import {
  getLiveStatusBadgeSpec,
  type LiveRunStatus,
  type LiveStatusCounts,
} from "./runsLiveStatus";

const BADGE_CLASSES: Record<LiveRunStatus, string> = {
  queued:
    "bg-[var(--warn)]/15 text-[var(--warn)] border border-[var(--warn)]/35",
  running:
    "bg-[var(--accent-soft)] text-[var(--accent)] border border-[var(--accent)]/35",
  completed:
    "bg-[var(--ok)]/15 text-[var(--ok)] border border-[var(--ok)]/35",
  failed:
    "bg-[var(--danger)]/15 text-[var(--danger)] border border-[var(--danger)]/35",
};

const ACTIVE_PILL_CLASSES: Record<LiveRunStatus, string> = {
  queued:
    "bg-[var(--warn)]/20 border-[var(--warn)]/50 text-[var(--warn)]",
  running:
    "bg-[var(--accent-soft)] border-[var(--accent)]/50 text-[var(--accent)]",
  completed:
    "bg-[var(--ok)]/20 border-[var(--ok)]/50 text-[var(--ok)]",
  failed:
    "bg-[var(--danger)]/20 border-[var(--danger)]/50 text-[var(--danger)]",
};

const STATUS_ORDER: LiveRunStatus[] = [
  "queued",
  "running",
  "completed",
  "failed",
];

const STATUS_PILL_LABELS: Record<LiveRunStatus, string> = {
  queued: "Queued",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
};

export interface RunStatusBadgeProps {
  status: string;
  active?: boolean;
  isError?: boolean;
  size?: "sm" | "md";
}

export function RunStatusBadge({
  status,
  active,
  isError,
  size = "sm",
}: RunStatusBadgeProps) {
  const spec = getLiveStatusBadgeSpec(status, { active, isError });
  const sizeClass =
    size === "md"
      ? "px-2.5 py-0.5 text-[11px] gap-1.5"
      : "px-1.5 py-0.5 text-[10px] gap-1";

  return (
    <span
      data-live-status={spec.normalized}
      data-raw-status={spec.rawStatus}
      title={spec.rawStatus}
      className={`inline-flex items-center rounded-full font-mono font-semibold whitespace-nowrap shrink-0 ${sizeClass} ${BADGE_CLASSES[spec.normalized]}`}
    >
      {spec.showSpinner ? (
        <Loader2
          className="w-3 h-3 animate-spin shrink-0"
          data-testid="run-status-spinner"
        />
      ) : spec.normalized === "queued" ? (
        <>
          <span
            className="w-1.5 h-1.5 rounded-full bg-[var(--warn)] animate-pulse shrink-0"
            aria-hidden="true"
          />
          <Clock className="w-3 h-3 shrink-0" />
        </>
      ) : spec.normalized === "completed" ? (
        <CheckCircle2 className="w-3 h-3 shrink-0" />
      ) : (
        <XCircle className="w-3 h-3 shrink-0" />
      )}
      <span>{spec.label}</span>
    </span>
  );
}

export interface KiriRunsViewLivePanelProps {
  counts: LiveStatusCounts;
  activeStatusFilter: LiveRunStatus | "all";
  onSelectStatusFilter: (status: LiveRunStatus | "all") => void;
  autoRefreshEnabled: boolean;
  onToggleAutoRefresh: () => void;
  refreshing: boolean;
  lastRefreshedAt: number | null;
  intervalMs: number;
}

function formatLastUpdated(ts: number | null, refreshing: boolean): string {
  if (refreshing) return "Syncing...";
  if (!ts) return "Waiting for sync";
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `Updated ${hh}:${mm}:${ss}`;
}

export function KiriRunsViewLivePanel({
  counts,
  activeStatusFilter,
  onSelectStatusFilter,
  autoRefreshEnabled,
  onToggleAutoRefresh,
  refreshing,
  lastRefreshedAt,
  intervalMs,
}: KiriRunsViewLivePanelProps) {
  const intervalSeconds = Math.max(1, Math.round(intervalMs / 1000));

  return (
    <div
      data-testid="runs-live-status-panel"
      className="px-5 py-2 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)]/60 flex flex-wrap items-center justify-between gap-2 shrink-0 text-[11px]"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="inline-flex items-center gap-1.5 pr-1 font-semibold text-[var(--text-secondary)]">
          <Radio
            className={`w-3.5 h-3.5 ${
              counts.running > 0
                ? "text-[var(--accent)] animate-pulse"
                : autoRefreshEnabled
                  ? "text-[var(--ok)]"
                  : "text-[var(--text-muted)]"
            }`}
          />
          Live Status
        </span>

        {STATUS_ORDER.map((status) => {
          const isSelected = activeStatusFilter === status;
          const count = counts[status];
          return (
            <button
              key={status}
              type="button"
              data-status-filter={status}
              aria-pressed={isSelected}
              onClick={() =>
                onSelectStatusFilter(isSelected ? "all" : status)
              }
              className={`px-2 py-0.5 rounded-full border font-medium transition inline-flex items-center gap-1.5 ${
                isSelected
                  ? ACTIVE_PILL_CLASSES[status]
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              {status === "running" && count > 0 ? (
                <Loader2 className="w-3 h-3 animate-spin text-[var(--accent)] shrink-0" />
              ) : status === "queued" ? (
                <Clock className="w-3 h-3 text-[var(--warn)] shrink-0" />
              ) : status === "completed" ? (
                <CheckCircle2 className="w-3 h-3 text-[var(--ok)] shrink-0" />
              ) : status === "failed" ? (
                <XCircle className="w-3 h-3 text-[var(--danger)] shrink-0" />
              ) : (
                <span className="w-1.5 h-1.5 rounded-full bg-[var(--accent)]/60 shrink-0" />
              )}
              <span>{STATUS_PILL_LABELS[status]}</span>
              <span className="font-mono text-[10px] opacity-80">{count}</span>
            </button>
          );
        })}

        {activeStatusFilter !== "all" && (
          <button
            type="button"
            onClick={() => onSelectStatusFilter("all")}
            className="px-2 py-0.5 rounded-full text-[10.5px] font-medium text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] transition"
          >
            Clear
          </button>
        )}
      </div>

      <div className="flex items-center gap-2.5">
        <span
          data-testid="runs-last-updated"
          className="font-mono text-[10.5px] text-[var(--text-muted)]"
        >
          {formatLastUpdated(lastRefreshedAt, refreshing)}
        </span>

        <button
          type="button"
          data-testid="runs-auto-refresh-toggle"
          aria-pressed={autoRefreshEnabled}
          onClick={onToggleAutoRefresh}
          className={`px-2.5 py-0.5 rounded-full border text-[10.5px] font-medium inline-flex items-center gap-1.5 transition ${
            autoRefreshEnabled
              ? "bg-[var(--ok)]/10 border-[var(--ok)]/35 text-[var(--ok)] hover:bg-[var(--ok)]/20"
              : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
          }`}
        >
          {autoRefreshEnabled ? (
            <Pause className="w-3 h-3 shrink-0" />
          ) : (
            <Play className="w-3 h-3 shrink-0" />
          )}
          <span>
            Auto-refresh {intervalSeconds}s{" "}
            {autoRefreshEnabled ? "ON" : "Paused"}
          </span>
        </button>
      </div>
    </div>
  );
}
