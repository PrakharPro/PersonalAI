import { useEffect, useRef, useState } from "react";
import { Camera, FileDiff, History, Loader2, RotateCcw, Trash2 } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { CheckpointInfo } from "../types";

export function CheckpointsPopover() {
  const checkpoints = useWorkbenchStore((s) => s.checkpoints);
  const refreshCheckpoints = useWorkbenchStore((s) => s.refreshCheckpoints);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const setNav = useWorkbenchStore((s) => s.setNav);

  const [open, setOpen] = useState(false);
  const [labelDraft, setLabelDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    void refreshCheckpoints();
  }, [refreshCheckpoints, activeWorkspace]);

  useEffect(() => {
    if (!open) return;
    void refreshCheckpoints();
    const onOut = (e: MouseEvent) => {
      if (popRef.current && !popRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener("mousedown", onOut);
    return () => window.removeEventListener("mousedown", onOut);
  }, [open, refreshCheckpoints]);

  const createSnapshot = async () => {
    if (busy) return;
    setBusy(true);
    setStatusMsg(null);
    try {
      await api.createCheckpoint({
        workspace: activeWorkspace || undefined,
        label: labelDraft.trim() || `Snapshot ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`,
        source: "manual",
      });
      setLabelDraft("");
      await refreshCheckpoints();
      setStatusMsg("Checkpoint saved");
      window.setTimeout(() => setStatusMsg(null), 1800);
    } catch (e) {
      setStatusMsg(e instanceof Error ? e.message : "Failed");
    } finally {
      setBusy(false);
    }
  };

  const viewDiffInCanvas = async (ckpt: CheckpointInfo) => {
    const cid = String(ckpt.checkpoint_id || ckpt.id);
    try {
      const res = await api.diffCheckpoint(cid);
      setNav("chat");
      openArtifact(
        {
          id: `ckpt-diff:${cid}`,
          kind: "diff",
          title: `Checkpoint Diff: ${ckpt.label || cid}`,
          language: "diff",
          file_path: "",
          content: res.unified_diff || "(No differences from checkpoint)",
        },
        "diff"
      );
      setOpen(false);
    } catch (e) {
      setStatusMsg(e instanceof Error ? e.message : "Diff failed");
    }
  };

  const restoreCkpt = async (ckpt: CheckpointInfo) => {
    const cid = String(ckpt.checkpoint_id || ckpt.id);
    setBusy(true);
    setStatusMsg(null);
    try {
      await api.restoreCheckpoint(cid, true);
      await refreshCheckpoints();
      setStatusMsg("Restored (safety backup saved)");
      window.setTimeout(() => setStatusMsg(null), 2400);
    } catch (e) {
      setStatusMsg(e instanceof Error ? e.message : "Restore failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div ref={popRef} className="relative" data-no-drag="true">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        title="Workspace Time-Travel Checkpoints"
        aria-label="Workspace Checkpoints"
        aria-expanded={open}
        className={`h-7 px-2 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1.5 transition ${
          open
            ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
            : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
        }`}
      >
        <History className="w-3.5 h-3.5" />
        {checkpoints.length > 0 && (
          <span className="font-mono text-[10px] px-1 rounded bg-[var(--bg-base)]">{checkpoints.length}</span>
        )}
      </button>

      {open && (
        <div
          role="dialog"
          aria-label="Workspace Checkpoints Popover"
          className="absolute right-0 top-full mt-2 w-80 sm:w-96 rounded-2xl glass-panel p-3 space-y-3 z-50 text-xs shadow-2xl"
        >
          <div className="flex items-center justify-between">
            <span className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
              <History className="w-3.5 h-3.5 text-[var(--accent)]" />
              Time-Travel Checkpoints
            </span>
            {statusMsg && <span className="text-[10.5px] text-[var(--ok)] font-medium">{statusMsg}</span>}
          </div>

          <div className="flex gap-1.5">
            <input
              value={labelDraft}
              onChange={(e) => setLabelDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void createSnapshot();
              }}
              placeholder="Snapshot label (optional)..."
              className="flex-1 min-w-0 px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
            />
            <button
              type="button"
              disabled={busy}
              onClick={() => void createSnapshot()}
              className="px-2.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1 shrink-0 disabled:opacity-50"
            >
              {busy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Camera className="w-3 h-3" />}
              Snapshot
            </button>
          </div>

          <div className="max-h-64 overflow-y-auto space-y-1.5">
            {checkpoints.length === 0 ? (
              <div className="py-6 text-center text-[11px] text-[var(--text-muted)]">
                No checkpoints yet. Click Snapshot to capture a content-addressed backup.
              </div>
            ) : (
              checkpoints.map((c) => {
                const cid = String(c.checkpoint_id || c.id);
                return (
                  <div
                    key={cid}
                    className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between gap-2"
                  >
                    <div className="min-w-0">
                      <div className="font-medium text-[var(--text-primary)] truncate">{c.label || cid}</div>
                      <div className="text-[10px] font-mono text-[var(--text-muted)]">
                        {c.file_count ?? 0} files • {c.source || "manual"}
                      </div>
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => void viewDiffInCanvas(c)}
                        title="Diff in Canvas"
                        className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--accent-2)]"
                      >
                        <FileDiff className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void restoreCkpt(c)}
                        title="Restore Checkpoint"
                        className="p-1 rounded hover:bg-[var(--ok)]/15 text-[var(--ok)]"
                      >
                        <RotateCcw className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => void api.deleteCheckpoint(cid).then(() => refreshCheckpoints())}
                        title="Delete Checkpoint"
                        className="p-1 rounded hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}
