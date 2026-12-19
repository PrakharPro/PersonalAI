import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, Check, Loader2, Upload } from "lucide-react";
import { api, type GitStatusResponse } from "../api";
import { useWorkbenchStore } from "../store";

type FeedbackState =
  | { kind: "idle"; text: string }
  | { kind: "ok"; text: string; detail: string }
  | { kind: "error"; text: string; detail: string };

interface GitPushButtonProps {
  compact?: boolean;
}

export function GitPushButton({ compact = false }: GitPushButtonProps) {
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);
  const mergedCount = rsiRuns.filter((r) => String(r.status || "").toLowerCase() === "merged").length;

  const [status, setStatus] = useState<GitStatusResponse | null>(null);
  const [pushing, setPushing] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState>({ kind: "idle", text: "" });
  const timerRef = useRef<number | null>(null);

  const clearFeedbackSoon = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(() => {
      setFeedback({ kind: "idle", text: "" });
      timerRef.current = null;
    }, 4500);
  }, []);

  const refreshStatus = useCallback(async () => {
    try {
      const data = await api.gitStatus();
      setStatus(data);
    } catch {
      // Leave previous status intact on transient network hiccup.
    }
  }, []);

  // Event-driven refresh: on mount and when an RSI run newly merges (zero polling).
  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus, mergedCount]);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const handlePush = async () => {
    if (pushing) return;
    setPushing(true);
    setFeedback({ kind: "idle", text: "" });
    try {
      const res = await api.gitPush();
      if (res.ok) {
        if (res.already_up_to_date) {
          setFeedback({
            kind: "ok",
            text: "Up to date",
            detail: res.message || "Main branch is already up to date with origin/main.",
          });
        } else {
          setFeedback({
            kind: "ok",
            text: "Pushed",
            detail: res.message || `Pushed main @ ${res.commit_sha || ""}`,
          });
        }
      } else {
        setFeedback({
          kind: "error",
          text: "Push failed",
          detail: res.error || "Git push failed.",
        });
      }
      clearFeedbackSoon();
    } catch (err) {
      setFeedback({
        kind: "error",
        text: "Push failed",
        detail: err instanceof Error ? err.message : String(err),
      });
      clearFeedbackSoon();
    } finally {
      setPushing(false);
      void refreshStatus();
    }
  };

  const pendingCount = (status?.dirty_count ?? 0) + (status?.ahead_count ?? 0);
  const wrongBranch = status !== null && !status.on_target_branch;

  const tooltip = (() => {
    if (feedback.kind !== "idle") return feedback.detail;
    if (!status) return "Commit safe local changes and push main to origin/main";
    if (!status.on_target_branch) {
      return `On branch '${status.branch}' (expected '${status.target_branch}'). Switch to ${status.target_branch} to push.`;
    }
    const parts: string[] = [
      `Branch: ${status.branch}${status.head_sha ? ` (${status.head_sha})` : ""}`,
      `Uncommitted safe files: ${status.dirty_count}`,
      `Unpushed commits: ${status.ahead_count}`,
    ];
    if (status.skipped_sensitive.length > 0) {
      parts.push(`Excluded (.env/data/secrets): ${status.skipped_sensitive.length}`);
    }
    parts.push("Click to commit safe changes and push to origin/main");
    return parts.join(" • ");
  })();

  const label = pushing
    ? "Pushing..."
    : feedback.kind !== "idle"
      ? feedback.text
      : "Push Main";

  const colorClasses =
    feedback.kind === "error"
      ? "bg-[var(--danger)]/15 border-[var(--danger)]/50 text-[var(--danger)]"
      : feedback.kind === "ok"
        ? "bg-[var(--ok)]/15 border-[var(--ok)]/50 text-[var(--ok)]"
        : pendingCount > 0 && !wrongBranch
          ? "bg-[var(--accent-soft)] border-[var(--accent)]/50 text-[var(--accent)] hover:bg-[var(--accent)]/20"
          : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]";

  return (
    <button
      type="button"
      onClick={() => void handlePush()}
      disabled={pushing || wrongBranch}
      title={tooltip}
      aria-label="Commit safe local changes and push main branch to git origin"
      className={`${
        compact ? "px-2.5 py-1 rounded-full" : "px-3 py-1.5 rounded-lg"
      } text-xs font-medium border transition inline-flex items-center gap-1.5 disabled:opacity-50 disabled:cursor-not-allowed ${colorClasses}`}
    >
      {pushing ? (
        <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
      ) : feedback.kind === "ok" ? (
        <Check className="w-3.5 h-3.5 shrink-0" />
      ) : feedback.kind === "error" ? (
        <AlertCircle className="w-3.5 h-3.5 shrink-0" />
      ) : (
        <Upload className="w-3.5 h-3.5 shrink-0" />
      )}
      <span className={compact ? "hidden sm:inline" : ""}>{label}</span>
      {!pushing && feedback.kind === "idle" && pendingCount > 0 && !wrongBranch && (
        <span className="font-mono font-semibold text-[11px] px-1.5 py-0.2 rounded-full bg-[var(--bg-base)]/60">
          {pendingCount}
        </span>
      )}
    </button>
  );
}
