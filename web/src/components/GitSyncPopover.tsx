import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, Check, FileDiff, GitBranch, Loader2, Upload } from "lucide-react";
import { api, type GitStatusResponse } from "../api";
import { useWorkbenchStore } from "../store";

export function GitSyncPopover() {
  const workspacePath = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const mergedCount = rsiRuns.filter((r) => String(r.status || "").toLowerCase() === "merged").length;

  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<GitStatusResponse | null>(null);
  const [commitMsg, setCommitMsg] = useState("");
  const [pushing, setPushing] = useState(false);
  const [feedback, setFeedback] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);

  const refreshStatus = useCallback(async () => {
    try {
      const data = await api.gitStatus(workspacePath || "");
      setStatus(data);
    } catch {
      // keep previous state on transient failure
    }
  }, [workspacePath]);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus, mergedCount]);

  useEffect(() => {
    if (!open) return;
    void refreshStatus();
    const onOutside = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener("mousedown", onOutside);
    return () => window.removeEventListener("mousedown", onOutside);
  }, [open, refreshStatus]);

  const pendingCount = (status?.dirty_count ?? 0) + (status?.ahead_count ?? 0);

  const inspectFileDiff = async (file: string) => {
    try {
      const res = await api.gitDiff(workspacePath || "", file);
      openArtifact(
        {
          kind: "diff",
          title: `Diff: ${file}`,
          language: "diff",
          file_path: file,
          content: res.diff || "(Empty diff)",
        },
        "diff"
      );
      setOpen(false);
    } catch {
      // ignore
    }
  };

  const handlePush = async () => {
    if (pushing) return;
    setPushing(true);
    setFeedback(null);
    try {
      const res = await api.gitPush({
        workspace: workspacePath || undefined,
        message: commitMsg.trim() || undefined,
      });
      if (res.ok) {
        setCommitMsg("");
        setFeedback({
          kind: "ok",
          text: res.already_up_to_date ? "Already up to date" : `Synced @ ${res.commit_sha || ""}`,
        });
      } else {
        setFeedback({ kind: "error", text: res.error || "Push failed" });
      }
      await refreshStatus();
    } catch (err) {
      setFeedback({ kind: "error", text: err instanceof Error ? err.message : "Push failed" });
    } finally {
      setPushing(false);
    }
  };

  return (
    <div ref={rootRef} className="relative" data-no-drag="true">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label="Git sync status and push"
        className={`h-7 px-2 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1.5 transition ${
          pendingCount > 0
            ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
            : "bg-transparent border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]"
        }`}
      >
        <GitBranch className="w-3.5 h-3.5 shrink-0" />
        <span className="hidden sm:inline font-mono max-w-[90px] truncate">
          {status?.branch || "git"}
        </span>
        {pendingCount > 0 && (
          <span className="font-mono text-[10px] font-semibold px-1 rounded bg-[var(--accent)] text-white">
            {pendingCount}
          </span>
        )}
      </button>

      {open && (
        <div className="absolute right-0 top-full mt-2 w-80 rounded-xl glass-panel p-3 space-y-2.5 z-50 text-xs">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
              <GitBranch className="w-3.5 h-3.5 text-[var(--accent)]" />
              <span className="font-mono">{status?.branch || "unknown"}</span>
              {status?.head_sha && (
                <span className="text-[10px] font-mono text-[var(--text-muted)]">@{status.head_sha}</span>
              )}
            </div>
            <span className="text-[10px] text-[var(--text-muted)] font-mono">
              ↑{status?.ahead_count ?? 0} ↓{status?.behind_count ?? 0}
            </span>
          </div>

          {status?.dirty_files && status.dirty_files.length > 0 ? (
            <div className="max-h-40 overflow-y-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-base)] divide-y divide-[var(--border-subtle)]">
              {status.dirty_files.map((f) => (
                <button
                  key={f}
                  type="button"
                  onClick={() => void inspectFileDiff(f)}
                  className="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 text-left hover:bg-[var(--bg-hover)] text-[11px] font-mono"
                >
                  <span className="truncate text-[var(--text-primary)]">{f}</span>
                  <FileDiff className="w-3 h-3 text-[var(--accent-2)] shrink-0" />
                </button>
              ))}
            </div>
          ) : (
            <div className="text-[11px] text-[var(--text-muted)] py-1">
              Working tree clean{status?.ahead_count ? ` • ${status.ahead_count} unpushed commit(s)` : ""}.
            </div>
          )}

          {status && status.dirty_count > 0 && (
            <input
              value={commitMsg}
              onChange={(e) => setCommitMsg(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void handlePush();
              }}
              placeholder="Commit message (optional)"
              className="w-full px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11.5px] outline-none focus:border-[var(--accent)]"
            />
          )}

          {feedback && (
            <div
              className={`px-2.5 py-1.5 rounded-lg text-[11px] flex items-center gap-1.5 ${
                feedback.kind === "ok"
                  ? "bg-[var(--ok)]/15 text-[var(--ok)]"
                  : "bg-[var(--danger)]/15 text-[var(--danger)]"
              }`}
            >
              {feedback.kind === "ok" ? <Check className="w-3.5 h-3.5 shrink-0" /> : <AlertCircle className="w-3.5 h-3.5 shrink-0" />}
              <span className="truncate">{feedback.text}</span>
            </div>
          )}

          <button
            type="button"
            disabled={pushing || (status !== null && !status.on_target_branch)}
            onClick={() => void handlePush()}
            className="w-full h-8 rounded-lg bg-[var(--accent)] text-white font-semibold flex items-center justify-center gap-1.5 hover:opacity-90 disabled:opacity-50 transition"
          >
            {pushing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Upload className="w-3.5 h-3.5" />}
            {pushing ? "Syncing..." : status?.dirty_count ? "Commit & Push" : "Push Origin"}
          </button>
        </div>
      )}
    </div>
  );
}
