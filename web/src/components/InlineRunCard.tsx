import { useEffect, useState } from "react";
import {
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cpu,
  FolderCode,
  Loader2,
  Sparkles,
  StopCircle,
  Terminal,
  X,
  XCircle,
} from "lucide-react";
import { api } from "../api";
import {
  isProjectRunActive,
  isRsiRunActive,
  isShellJobActive,
  isSubagentActive,
  isWorkerJobActive,
} from "../store";
import type {
  ProjectRunInfo,
  RsiRunInfo,
  ShellJobInfo,
  SubagentInfo,
  WorkerJobInfo,
} from "../types";

export type InlineRunItem =
  | { kind: "subagent"; data: SubagentInfo }
  | { kind: "project"; data: ProjectRunInfo }
  | { kind: "shell"; data: ShellJobInfo }
  | { kind: "worker"; data: WorkerJobInfo }
  | { kind: "rsi"; data: RsiRunInfo };

function getRunMeta(item: InlineRunItem): {
  runId: string;
  kindLabel: string;
  title: string;
  status: string;
  active: boolean;
  summary: string;
  error: string;
  detailText?: string;
} {
  if (item.kind === "subagent") {
    const s = item.data;
    return {
      runId: s.id,
      kindLabel: "Subagent",
      title: s.role || "Subagent",
      status: s.status || "running",
      active: isSubagentActive(s),
      summary: s.task || "",
      error: s.error || "",
      detailText: s.output || "",
    };
  }
  if (item.kind === "project") {
    const p = item.data;
    const pid = p.run_id ?? p.id;
    return {
      runId: `proj:${pid}`,
      kindLabel: "Project",
      title: p.slug ? `Project: ${p.slug} (#${pid})` : `Project Run #${pid}`,
      status: p.status || "running",
      active: isProjectRunActive(p),
      summary: p.summary || p.task || "",
      error: p.error || "",
    };
  }
  if (item.kind === "shell") {
    const sh = item.data;
    return {
      runId: `shell:${sh.task_id}`,
      kindLabel: "Shell Job",
      title: sh.command || `Shell #${sh.task_id}`,
      status: sh.status || "running",
      active: isShellJobActive(sh),
      summary: sh.pid ? `PID ${sh.pid}${sh.returncode !== undefined && sh.returncode !== null ? ` • exit ${sh.returncode}` : ""}` : "",
      error: sh.stderr_tail || "",
      detailText: sh.stdout_tail || "",
    };
  }
  if (item.kind === "worker") {
    const w = item.data;
    const wid = w.job_id ?? w.id;
    return {
      runId: `job:${wid}`,
      kindLabel: "Worker Job",
      title: w.title || `${w.job_type || "worker"} #${wid}`,
      status: w.status || "queued",
      active: isWorkerJobActive(w),
      summary: w.result_summary || w.summary || "",
      error: w.error || "",
    };
  }
  const r = item.data;
  const rid = r.run_id ?? r.id;
  return {
    runId: `rsi:${rid}`,
    kindLabel: r.builder_backend ? `RSI (${r.builder_backend})` : "RSI Run",
    title: r.slug ? `RSI: ${r.slug} (#${rid})` : `RSI Upgrade #${rid}`,
    status: r.status || "diagnosing",
    active: isRsiRunActive(r),
    summary: [
      r.campaign_id ? `Campaign #${r.campaign_id}` : "",
      r.phase ? `Phase: ${r.phase}` : "",
      r.summary || "",
    ]
      .filter(Boolean)
      .join(" • "),
    error: "",
  };
}

function KindIcon({ kind }: { kind: InlineRunItem["kind"] }) {
  if (kind === "subagent") return <Bot className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
  if (kind === "project") return <FolderCode className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />;
  if (kind === "shell") return <Terminal className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />;
  if (kind === "worker") return <Cpu className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />;
  return <Sparkles className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
}

export function InlineRunCard({
  item,
  onCancel,
  onDismiss,
}: {
  item: InlineRunItem;
  onCancel: (runId: string) => Promise<unknown>;
  onDismiss?: (runId: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [fullLogs, setFullLogs] = useState<{ stdout: string; stderr: string } | null>(null);
  const meta = getRunMeta(item);
  const stLower = meta.status.toLowerCase();
  const isErr = stLower === "failed" || stLower === "killed" || stLower === "rejected" || Boolean(meta.error && !meta.active);

  const shellTaskId = item.kind === "shell" ? item.data.task_id : "";
  const shellStdoutTail = item.kind === "shell" ? item.data.stdout_tail || "" : "";
  const shellStderrTail = item.kind === "shell" ? item.data.stderr_tail || "" : "";

  useEffect(() => {
    if (!expanded || item.kind !== "shell" || !shellTaskId) return;
    let cancelled = false;
    void api
      .getShellLogs(shellTaskId)
      .then((res) => {
        if (!cancelled) {
          setFullLogs({ stdout: res.stdout || "", stderr: res.stderr || "" });
        }
      })
      .catch(() => {
        // fallback to live WS tails
      });
    return () => {
      cancelled = true;
    };
  }, [expanded, item.kind, shellTaskId, meta.status, shellStdoutTail, shellStderrTail]);

  const handleCancel = async () => {
    setCancelling(true);
    try {
      await onCancel(meta.runId);
    } finally {
      setCancelling(false);
    }
  };

  const toggleExpand = () => {
    setExpanded((prev) => !prev);
  };

  return (
    <div
      className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-panel)] px-3 py-2.5 text-xs space-y-1.5"
      data-run-id={meta.runId}
      data-run-status={meta.status}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          {meta.active ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0" />
          ) : isErr ? (
            <XCircle className="w-3.5 h-3.5 text-[var(--danger)] shrink-0" />
          ) : (
            <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />
          )}
          <KindIcon kind={item.kind} />
          <span className="px-1.5 py-0.5 rounded bg-[var(--bg-subtle)] text-[10px] font-medium text-[var(--text-secondary)] shrink-0">
            {meta.kindLabel}
          </span>
          <span className="font-medium text-[var(--text-primary)] truncate font-mono">{meta.title}</span>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <span
            className={`px-2 py-0.5 rounded-full text-[10px] font-semibold capitalize ${
              meta.active
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : isErr
                ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                : "bg-[var(--ok)]/15 text-[var(--ok)]"
            }`}
          >
            {meta.status}
          </span>
          {meta.active && (
            <button
              type="button"
              disabled={cancelling}
              onClick={() => void handleCancel()}
              aria-label={`Cancel ${meta.kindLabel}`}
              className="px-2 py-0.5 rounded-md bg-[var(--danger)]/15 text-[var(--danger)] hover:bg-[var(--danger)]/25 inline-flex items-center gap-1 text-[11px] font-medium disabled:opacity-50"
            >
              <StopCircle className="w-3 h-3" />
              {item.kind === "shell" ? "Kill" : "Cancel"}
            </button>
          )}
          {(meta.detailText || meta.error || item.kind === "shell") && (
            <button
              type="button"
              onClick={toggleExpand}
              aria-label="Toggle run details"
              className="p-0.5 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
            >
              {expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            </button>
          )}
          {!meta.active && onDismiss && (
            <button
              type="button"
              onClick={() => onDismiss(meta.runId)}
              aria-label={`Dismiss ${meta.kindLabel}`}
              title="Hide from chat (still available in Runs)"
              className="p-0.5 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>

      {meta.summary && (
        <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2 select-text">{meta.summary}</div>
      )}

      {!expanded && item.kind === "shell" && (item.data.stdout_tail || item.data.stderr_tail) && (
        <pre className="p-2 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11px] max-h-20 overflow-y-auto whitespace-pre-wrap select-text">
          {item.data.stdout_tail || item.data.stderr_tail}
        </pre>
      )}

      {meta.error && !meta.active && item.kind !== "shell" && (
        <div className="text-[11px] text-[var(--danger)] font-mono break-words select-text">{meta.error}</div>
      )}

      {expanded && (
        <div className="space-y-1.5 pt-1">
          {item.kind === "shell" ? (
            (() => {
              const displayStdout = meta.active
                ? item.data.stdout_tail || fullLogs?.stdout || ""
                : fullLogs?.stdout || item.data.stdout_tail || "";
              const displayStderr = meta.active
                ? item.data.stderr_tail || fullLogs?.stderr || ""
                : fullLogs?.stderr || item.data.stderr_tail || "";
              return (
                <>
                  {displayStdout && (
                    <div>
                      <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mb-0.5">stdout</div>
                      <pre className="p-2 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11px] max-h-40 overflow-y-auto whitespace-pre-wrap select-text">
                        {displayStdout}
                      </pre>
                    </div>
                  )}
                  {displayStderr && (
                    <div>
                      <div className="text-[10px] uppercase tracking-wider text-[var(--danger)] mb-0.5">stderr</div>
                      <pre className="p-2 rounded-lg bg-[var(--code-bg)] text-[var(--danger)] border border-[var(--danger)]/30 font-mono text-[11px] max-h-32 overflow-y-auto whitespace-pre-wrap select-text">
                        {displayStderr}
                      </pre>
                    </div>
                  )}
                </>
              );
            })()
          ) : (
            meta.detailText && (
              <pre className="p-2 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11px] max-h-40 overflow-y-auto whitespace-pre-wrap select-text">
                {meta.detailText}
              </pre>
            )
          )}
        </div>
      )}
    </div>
  );
}
