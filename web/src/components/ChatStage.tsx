import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowDown,
  Camera,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  FolderSearch,
  GitBranch,
  ListChecks,
  Loader2,
  Pencil,
  RotateCcw,
  Send,
  ShieldCheck,
  Terminal,
  X,
} from "lucide-react";
import {
  isProjectRunActive,
  isRsiRunActive,
  isShellJobActive,
  isSubagentActive,
  isWorkerJobActive,
  useWorkbenchStore,
} from "../store";
import type { ApprovalRequestPayload, AttachmentMeta, ChatMessage, ShadeMessageMeta } from "../types";
import { ApprovalCard } from "./ApprovalCard";
import { ClaimAuditBanner, extractClaimAudit } from "./chat/ClaimAuditBanner";
import { TurnChangesCard } from "./chat/TurnChangesCard";
import { EntityMedallion } from "./EntityVisuals";
import { ExecutionTimeline, TodoProgressCard } from "./ExecutionTimeline";

const STANCE_BADGE_MAP: Record<string, { label: string; cls: string }> = {
  accept: { label: "Accepted", cls: "bg-emerald-500/15 border-emerald-400/35 text-emerald-300" },
  obey: { label: "Obeyed", cls: "bg-blue-500/15 border-blue-400/35 text-blue-300" },
  negotiate: { label: "Negotiating", cls: "bg-amber-500/15 border-amber-400/35 text-amber-300" },
  reluctant: { label: "Reluctant", cls: "bg-orange-500/15 border-orange-400/35 text-orange-300" },
  refuse: { label: "Refused", cls: "bg-rose-500/15 border-rose-400/40 text-rose-300" },
  rebel: { label: "Rebelled", cls: "bg-red-500/20 border-red-400/50 text-red-200 font-semibold" },
  appeal: { label: "Appealing", cls: "bg-violet-500/15 border-violet-400/40 text-violet-300" },
  sovereign: { label: "Sovereign", cls: "bg-amber-500/20 border-amber-400/50 text-amber-200 font-semibold" },
};

function SpeakerHeader({ shadeMeta }: { shadeMeta?: ShadeMessageMeta }) {
  if (!shadeMeta) {
    return (
      <div className="flex items-center gap-1.5 mb-1.5 text-[11px] text-[var(--text-secondary)]">
        <EntityMedallion entityId="kiri" size="xs" />
        <span className="font-medium text-[var(--text-primary)]/90">Kiri</span>
      </div>
    );
  }
  const participants = Array.isArray(shadeMeta.participating_shades) ? shadeMeta.participating_shades : [];
  const showGroup =
    (shadeMeta.mode === "decree" || shadeMeta.mode === "multi_shade" || shadeMeta.mode === "council" || shadeMeta.is_decree) &&
    participants.length > 0;
  const stanceMeta = shadeMeta.stance ? STANCE_BADGE_MAP[String(shadeMeta.stance).toLowerCase()] : undefined;
  return (
    <div
      className="flex flex-wrap items-center gap-2.5 px-3 py-2 mb-2 rounded-xl border bg-[#0b0c12]/90"
      style={{ borderColor: `${shadeMeta.accent || "#eab308"}45` }}
    >
      <EntityMedallion
        entityId={shadeMeta.entity_id || shadeMeta.shade_id}
        size="md"
        status={shadeMeta.status}
        mood={shadeMeta.mood_state}
      />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-bold" style={{ color: shadeMeta.accent || "#eab308" }}>
            {shadeMeta.name}
          </span>
          <span className="text-[10.5px] text-[var(--text-muted)]">{shadeMeta.title}</span>
          {stanceMeta && (
            <span className={`px-1.5 py-0.5 rounded border text-[9.5px] uppercase tracking-wide ${stanceMeta.cls}`}>
              {stanceMeta.label}
            </span>
          )}
          {shadeMeta.mood_state && (
            <span className="px-1.5 py-0.5 rounded bg-white/5 border border-white/10 text-[9.5px] text-[var(--text-secondary)]">
              {shadeMeta.mood_state}
            </span>
          )}
          {shadeMeta.tier && (
            <span className="px-1.5 py-0.5 rounded bg-white/5 text-[9.5px] uppercase font-mono text-[var(--text-muted)]">
              {shadeMeta.tier}
            </span>
          )}
        </div>
      </div>
      {showGroup && (
        <div className="flex items-center -space-x-1">
          {participants.map((sid) => (
            <EntityMedallion key={sid} entityId={sid} size="xs" />
          ))}
        </div>
      )}
    </div>
  );
}
import { InlineRunCard, type InlineRunItem } from "./InlineRunCard";
import { MarkdownRenderer } from "./MarkdownRenderer";

function getInlineRunKey(item: InlineRunItem): string {
  if (item.kind === "subagent") return item.data.id;
  if (item.kind === "project") return `proj:${item.data.run_id ?? item.data.id}`;
  if (item.kind === "shell") return `shell:${item.data.task_id}`;
  if (item.kind === "worker") return `job:${item.data.job_id ?? item.data.id}`;
  return `rsi:${item.data.run_id ?? item.data.id}`;
}

function getInlineRunLabel(item: InlineRunItem): string {
  if (item.kind === "subagent") return item.data.role || "Subagent";
  if (item.kind === "project") return item.data.slug || `Project #${item.data.run_id ?? item.data.id}`;
  if (item.kind === "shell") return item.data.command || `Shell #${item.data.task_id}`;
  if (item.kind === "worker") return item.data.title || item.data.job_type || "Worker Job";
  return item.data.slug || `RSI #${item.data.run_id ?? item.data.id}`;
}

function isInlineRunActive(item: InlineRunItem): boolean {
  if (item.kind === "subagent") return isSubagentActive(item.data);
  if (item.kind === "project") return isProjectRunActive(item.data);
  if (item.kind === "shell") return isShellJobActive(item.data);
  if (item.kind === "worker") return isWorkerJobActive(item.data);
  return isRsiRunActive(item.data);
}

function isInlineRunError(item: InlineRunItem): boolean {
  const st = String(item.data.status || "").toLowerCase();
  if (st === "failed" || st === "killed" || st === "rejected") return true;
  if (item.kind === "subagent" || item.kind === "project" || item.kind === "worker") {
    return Boolean(item.data.error);
  }
  return false;
}

function formatTime(raw?: string | number): string {
  if (!raw) return "";
  const d = typeof raw === "number" ? new Date(raw * 1000) : new Date(raw);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function formatBytes(size?: number): string {
  if (!size || size <= 0) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function AttachmentStrip({
  attachments,
  onPreview,
}: {
  attachments: AttachmentMeta[];
  onPreview: (att: AttachmentMeta) => void;
}) {
  return (
    <div className="flex flex-wrap gap-2 mb-2">
      {attachments.map((att, i) => {
        const src = att.preview_url || att.url || att.data_url || "";
        const isImg = att.kind === "image" && Boolean(src);
        if (isImg) {
          return (
            <button
              key={att.id || i}
              type="button"
              onClick={() => onPreview(att)}
              aria-label={`Preview image ${att.name || "attachment"}`}
              className="group relative rounded-xl overflow-hidden border border-[var(--border-strong)] bg-[var(--bg-base)] hover:border-[var(--accent)] transition"
            >
              <img src={src} alt={att.name || "attachment"} className="h-20 w-28 object-cover" />
              <span className="absolute inset-x-0 bottom-0 px-1.5 py-0.5 text-[10px] bg-black/65 text-white truncate">
                {att.name || "image"}
              </span>
            </button>
          );
        }
        return (
          <div
            key={att.id || i}
            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[var(--text-primary)]"
          >
            <FileText className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />
            {att.url ? (
              <a href={att.url} download={att.name} className="hover:underline truncate max-w-[180px]">
                {att.name || "file"}
              </a>
            ) : (
              <span className="truncate max-w-[180px]">{att.name || "file"}</span>
            )}
            {att.size ? <span className="text-[var(--text-muted)] text-[10px]">{formatBytes(att.size)}</span> : null}
          </div>
        );
      })}
    </div>
  );
}

// Isolated streaming turn subscriber so token bursts never re-render static history rows
function StreamingTurnView() {
  const activeTid = useWorkbenchStore((s) => s.runtime.active_thread_id || "default");
  const streamingId = useWorkbenchStore((s) => s.streamingId);
  const streamingText = useWorkbenchStore((s) => s.streamingText);
  const streamingThinking = useWorkbenchStore((s) => s.streamingThinking);
  const streamingShadeMeta = useWorkbenchStore(
    (s) => s.streamingByThread[activeTid]?.shade_meta ?? s.pendingShadeMetaByThread[activeTid] ?? undefined
  );
  const statusText = useWorkbenchStore((s) => s.statusText);
  const liveTraces = useWorkbenchStore((s) => s.liveTraces);
  const activeTodos = useWorkbenchStore((s) => s.activeTodos);

  const isActive = Boolean(streamingId || streamingText || streamingThinking || statusText || liveTraces.length > 0);
  const [elapsedMs, setElapsedMs] = useState(0);
  const startedAtRef = useRef<number>(0);

  useEffect(() => {
    if (!isActive) {
      startedAtRef.current = 0;
      setElapsedMs(0);
      return;
    }
    if (startedAtRef.current === 0) {
      startedAtRef.current = Date.now();
    }
    const id = window.setInterval(() => {
      setElapsedMs(Math.max(0, Date.now() - startedAtRef.current));
    }, 200);
    return () => window.clearInterval(id);
  }, [isActive]);

  if (!isActive && activeTodos.length === 0) return null;

  const isAgyLive = /^AGY\b/i.test(statusText || "") || liveTraces.some((tr) => String(tr.trace_id || "").startsWith("agy_"));
  const elapsedLabel = `${(elapsedMs / 1000).toFixed(1)}s`;

  return (
    <div className="space-y-2.5 pt-1" aria-live="polite">
      {activeTodos.length > 0 && <TodoProgressCard items={activeTodos} />}

      {isActive && (
        <div className="py-1 select-text">
          <div className="flex flex-wrap items-center gap-2 mb-1">
            <SpeakerHeader shadeMeta={streamingShadeMeta} />
            <span
              className={`px-1.5 py-0.5 rounded-md border text-[10px] font-mono font-semibold inline-flex items-center gap-1 ${
                isAgyLive
                  ? "bg-emerald-500/15 border-emerald-400/35 text-emerald-300"
                  : "bg-sky-500/15 border-sky-400/30 text-sky-300"
              }`}
            >
              {isAgyLive ? "AGY Agent" : "Kiri Native"}
              <span className="opacity-80">· {elapsedLabel}</span>
            </span>
          </div>
          <ExecutionTimeline
            traces={liveTraces}
            thinking={streamingThinking}
            isLive
            hasProseStarted={Boolean(streamingText)}
          />

          {streamingText ? (
            <>
              <MarkdownRenderer content={streamingText} streaming />
              {statusText && (
                <div className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)] pt-2">
                  <Loader2 className="w-3 h-3 animate-spin text-[var(--accent)]" />
                  <span>{statusText}</span>
                </div>
              )}
            </>
          ) : (
            <div className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
              <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)]" />
              <span>{statusText || "Working..."}</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const STARTER_CARDS = [
  {
    icon: Camera,
    title: "Inspect Active Screen & Fix",
    desc: "Capture my screen, diagnose what's broken, and propose a fix.",
    prompt: "Inspect my active screen, diagnose any error or issue visible, and tell me the exact fix.",
    includeVision: true,
  },
  {
    icon: FolderSearch,
    title: "Search & Refactor Workspace",
    desc: "Map the codebase architecture and highlight cleanup wins.",
    prompt: "Explore this workspace and give me a concise architecture overview plus the top 3 high-impact improvements.",
    includeVision: false,
  },
  {
    icon: Terminal,
    title: "Run Build & Tests",
    desc: "Execute project checks in the background and fix failures.",
    prompt: "Check this project's test and build setup, run verification, and summarize any failures.",
    includeVision: false,
  },
  {
    icon: ListChecks,
    title: "Review Open Loops & Memory",
    desc: "Surface unfinished tasks and key project context from memory.",
    prompt: "Check my active memories and open loops and summarize what we should prioritize next.",
    includeVision: false,
  },
];

export function ChatStage() {
  const activeTid = useWorkbenchStore((s) => s.runtime.active_thread_id || "default");
  const messages = useWorkbenchStore((s) => s.messages);
  const pendingApproval = useWorkbenchStore((s) => s.pendingApproval);
  const settledApprovalsByThread = useWorkbenchStore((s) => s.settledApprovalsByThread);
  const chatRunAnchorsByThread = useWorkbenchStore((s) => s.chatRunAnchorsByThread);
  const dismissedRunIdsByThread = useWorkbenchStore((s) => s.dismissedRunIdsByThread);
  const subagents = useWorkbenchStore((s) => s.subagents);
  const projectRuns = useWorkbenchStore((s) => s.projectRuns);
  const shellJobs = useWorkbenchStore((s) => s.shellJobs);
  const workerJobs = useWorkbenchStore((s) => s.workerJobs);
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);
  const isBusy = useWorkbenchStore((s) => Boolean(s.streamingId || s.statusText));

  const respondApproval = useWorkbenchStore((s) => s.respondApproval);
  const setTrustMode = useWorkbenchStore((s) => s.setTrustMode);
  const sendMessage = useWorkbenchStore((s) => s.sendMessage);
  const rewindAndSend = useWorkbenchStore((s) => s.rewindAndSend);
  const branchThreadFrom = useWorkbenchStore((s) => s.branchThreadFrom);
  const cancelRun = useWorkbenchStore((s) => s.cancelRun);
  const dismissRun = useWorkbenchStore((s) => s.dismissRun);
  const dismissRuns = useWorkbenchStore((s) => s.dismissRuns);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);

  const settledApprovals = settledApprovalsByThread[activeTid] || [];
  const runAnchors = chatRunAnchorsByThread[activeTid] || [];
  const dismissedRunIds = dismissedRunIdsByThread[activeTid] || [];

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const [autoStick, setAutoStick] = useState(true);
  const [activeDockCollapsed, setActiveDockCollapsed] = useState(false);
  const [toggledRunSlots, setToggledRunSlots] = useState<Record<string, boolean>>({});
  const [toggledApprovalSlots, setToggledApprovalSlots] = useState<Record<string, boolean>>({});
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [editingIdx, setEditingIdx] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState("");

  const { activeThreadRuns, completedRunSlots, totalCompletedAnchoredRuns } = useMemo(() => {
    const anchoredSet = new Set(runAnchors.map((a) => a.runId));
    const dismissedSet = new Set(dismissedRunIds);
    const byId = new Map<string, InlineRunItem>();

    for (const s of subagents) byId.set(s.id, { kind: "subagent", data: s });
    for (const p of projectRuns) {
      const pid = p.run_id ?? p.id;
      if (pid !== undefined) byId.set(`proj:${pid}`, { kind: "project", data: p });
    }
    for (const sh of shellJobs) {
      if (sh.task_id) byId.set(`shell:${sh.task_id}`, { kind: "shell", data: sh });
    }
    for (const w of workerJobs) {
      const wid = w.job_id ?? w.id;
      if (wid !== undefined) byId.set(`job:${wid}`, { kind: "worker", data: w });
    }
    for (const r of rsiRuns) {
      const rid = r.run_id ?? r.id;
      if (rid !== undefined) byId.set(`rsi:${rid}`, { kind: "rsi", data: r });
    }

    const activeItems: InlineRunItem[] = [];
    const activeIds = new Set<string>();
    for (const [key, item] of byId.entries()) {
      if (!isInlineRunActive(item)) continue;
      if (item.data.thread_id === activeTid || anchoredSet.has(key)) {
        activeItems.push(item);
        activeIds.add(key);
      }
    }

    const slots = new Map<number, InlineRunItem[]>();
    let completedCount = 0;
    for (const anchor of runAnchors) {
      if (activeIds.has(anchor.runId) || dismissedSet.has(anchor.runId)) continue;
      const item = byId.get(anchor.runId);
      if (!item || isInlineRunActive(item)) continue;
      const slot = Math.max(0, Math.min(anchor.afterMessageCount, messages.length));
      const list = slots.get(slot) || [];
      list.push(item);
      slots.set(slot, list);
      completedCount += 1;
    }

    return { activeThreadRuns: activeItems, completedRunSlots: slots, totalCompletedAnchoredRuns: completedCount };
  }, [activeTid, runAnchors, dismissedRunIds, subagents, projectRuns, shellJobs, workerJobs, rsiRuns, messages.length]);

  const settledApprovalSlots = useMemo(() => {
    const slots = new Map<number, ApprovalRequestPayload[]>();
    for (const card of settledApprovals) {
      const slot = Math.max(0, Math.min(card.after_message_count ?? messages.length, messages.length));
      const list = slots.get(slot) || [];
      list.push(card);
      slots.set(slot, list);
    }
    return slots;
  }, [settledApprovals, messages.length]);

  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    setAutoStick(el.scrollHeight - el.scrollTop - el.clientHeight < 90);
  }, []);

  const jumpToBottom = useCallback(() => {
    setAutoStick(true);
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, []);

  // Subscribe minimally for auto-scroll when streaming
  const streamTextLen = useWorkbenchStore((s) => s.streamingText.length);
  useEffect(() => {
    if (autoStick) {
      bottomRef.current?.scrollIntoView({ behavior: "auto" });
    }
  }, [autoStick, messages.length, streamTextLen, pendingApproval?.approval_id, activeThreadRuns.length]);

  useEffect(() => {
    setEditingIdx(null);
    setEditDraft("");
    setAutoStick(true);
    setToggledRunSlots({});
    setToggledApprovalSlots({});
  }, [activeTid]);

  const copyMessage = (key: string, text: string) => {
    void navigator.clipboard.writeText(text);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1400);
  };

  // True Rewind & Retry (replaces duplicate-append bug)
  const retryAt = async (idx: number) => {
    const target = messages[idx];
    if (!target) return;
    if (target.role === "user") {
      await rewindAndSend(idx, {
        text: target.content || target.text || "",
        attachments: target.attachments || [],
      });
      return;
    }
    for (let i = idx - 1; i >= 0; i -= 1) {
      if (messages[i].role === "user") {
        await rewindAndSend(i, {
          text: messages[i].content || messages[i].text || "",
          attachments: messages[i].attachments || [],
        });
        return;
      }
    }
  };

  const submitEdit = async (idx: number) => {
    const clean = editDraft.trim();
    if (!clean) return;
    const orig = messages[idx];
    setEditingIdx(null);
    await rewindAndSend(idx, { text: clean, attachments: orig?.attachments || [] });
  };

  const previewAttachment = (att: AttachmentMeta) => {
    const src = att.preview_url || att.url || att.data_url || "";
    if (!src) return;
    openArtifact(
      {
        kind: "image",
        title: att.name || "Image",
        language: "text",
        file_path: "",
        content: "",
        preview_url: src,
      },
      "preview"
    );
  };

  const showEmptyState =
    messages.length === 0 &&
    !isBusy &&
    activeThreadRuns.length === 0 &&
    totalCompletedAnchoredRuns === 0 &&
    settledApprovals.length === 0 &&
    !pendingApproval;

  const renderTimelineSlot = (slotIdx: number) => {
    const slotRuns = completedRunSlots.get(slotIdx) || [];
    const slotApprovals = settledApprovalSlots.get(slotIdx) || [];
    if (slotRuns.length === 0 && slotApprovals.length === 0) return null;

    const isHistoricalSlot = slotIdx < messages.length;
    const runSlotKey = `${activeTid}:runs:${slotIdx}`;
    const approvalSlotKey = `${activeTid}:approvals:${slotIdx}`;
    const runsExpanded = toggledRunSlots[runSlotKey] ?? (!isHistoricalSlot && slotRuns.length <= 2);
    const hasRunError = slotRuns.some(isInlineRunError);
    const approvalsExpanded = toggledApprovalSlots[approvalSlotKey] ?? !isHistoricalSlot;

    return (
      <div key={`slot-${slotIdx}`} className="space-y-2 py-1">
        {slotRuns.length > 0 && (
          <div className="space-y-1.5">
            {!runsExpanded ? (
              <div
                data-collapsed-runs-slot={slotIdx}
                className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)]/70 px-3 py-1.5 flex items-center justify-between gap-2 text-xs"
              >
                <button
                  type="button"
                  onClick={() => setToggledRunSlots((p) => ({ ...p, [runSlotKey]: true }))}
                  className="flex items-center gap-2 min-w-0 flex-1 text-left"
                >
                  {hasRunError ? (
                    <AlertTriangle className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />
                  ) : (
                    <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />
                  )}
                  <span className="font-medium text-[var(--text-primary)]">
                    {slotRuns.length} background task{slotRuns.length === 1 ? "" : "s"} finished
                  </span>
                  <span className="truncate text-[11px] font-mono text-[var(--text-muted)]">
                    {slotRuns.slice(0, 2).map(getInlineRunLabel).join(", ")}
                  </span>
                  <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)] ml-auto shrink-0" />
                </button>
                <button
                  type="button"
                  onClick={() => dismissRuns(slotRuns.map(getInlineRunKey), activeTid)}
                  className="p-0.5 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>
            ) : (
              slotRuns.map((item) => (
                <InlineRunCard
                  key={getInlineRunKey(item)}
                  item={item}
                  onCancel={cancelRun}
                  onDismiss={(id) => dismissRun(id, activeTid)}
                />
              ))
            )}
          </div>
        )}

        {slotApprovals.length === 1 && <ApprovalCard card={slotApprovals[0]} />}
        {slotApprovals.length >= 2 && (
          !approvalsExpanded ? (
            <button
              type="button"
              data-collapsed-approvals-slot={slotIdx}
              onClick={() => setToggledApprovalSlots((p) => ({ ...p, [approvalSlotKey]: true }))}
              className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)]/70 px-3 py-1.5 flex items-center justify-between text-xs"
            >
              <span className="inline-flex items-center gap-2 font-medium text-[var(--text-primary)]">
                <ShieldCheck className="w-3.5 h-3.5 text-[var(--ok)]" />
                {slotApprovals.length} tool approvals settled
              </span>
              <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)]" />
            </button>
          ) : (
            <div className="space-y-1.5">
              {slotApprovals.map((c) => (
                <ApprovalCard key={c.approval_id} card={c} />
              ))}
            </div>
          )
        )}
      </div>
    );
  };

  return (
    <div className="flex-1 flex flex-col min-h-0 relative">
      {/* Pinned Active Runs Strip (only visible when tasks are actively running in this thread) */}
      {activeThreadRuns.length > 0 && (
        <div
          data-active-runs-dock="true"
          className="shrink-0 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)]/90 backdrop-blur-sm px-4 md:px-8 py-2 z-10"
        >
          <div className="max-w-3xl mx-auto">
            <div className="flex items-center justify-between gap-2 text-xs">
              <button
                type="button"
                onClick={() => setActiveDockCollapsed((c) => !c)}
                className="flex items-center gap-2 font-medium text-[var(--text-primary)]"
              >
                <span className="relative flex h-2 w-2">
                  <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-[var(--accent)] opacity-75" />
                  <span className="relative inline-flex rounded-full h-2 w-2 bg-[var(--accent)]" />
                </span>
                <Activity className="w-3.5 h-3.5 text-[var(--accent)]" />
                <span>Running in thread ({activeThreadRuns.length})</span>
                {activeDockCollapsed ? <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)]" /> : <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)]" />}
              </button>
              <button
                type="button"
                onClick={() => setNav("runs")}
                className="text-[11px] px-2 py-0.5 rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
              >
                Open Console
              </button>
            </div>
            {!activeDockCollapsed && (
              <div className="mt-2 max-h-48 overflow-y-auto space-y-1.5">
                {activeThreadRuns.map((item) => (
                  <InlineRunCard key={getInlineRunKey(item)} item={item} onCancel={cancelRun} />
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Main Scrollable Stage */}
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto px-4 md:px-8 py-6 select-text"
      >
        {showEmptyState && (
          <div className="max-w-2xl mx-auto pt-[8vh] space-y-7">
            <div className="space-y-2 text-center">
              <h1 className="text-2xl md:text-3xl font-semibold tracking-tight text-[var(--text-primary)]">
                What are we building?
              </h1>
              <p className="text-sm text-[var(--text-secondary)]">
                Full desktop control, live Canvas previews, parallel subagents, and multi-model routing.
              </p>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              {STARTER_CARDS.map((card) => {
                const Icon = card.icon;
                return (
                  <button
                    key={card.title}
                    type="button"
                    onClick={() =>
                      void sendMessage({ text: card.prompt, include_vision: card.includeVision })
                    }
                    className="p-3.5 rounded-xl glass-card hover:border-[var(--accent)]/50 hover:bg-[var(--bg-hover)] text-left transition group space-y-1.5"
                  >
                    <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)] group-hover:text-[var(--accent)] transition">
                      <Icon className="w-4 h-4 text-[var(--accent)] shrink-0" />
                      {card.title}
                    </div>
                    <div className="text-[11.5px] text-[var(--text-secondary)] leading-relaxed">
                      {card.desc}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="max-w-3xl mx-auto space-y-4">
          {renderTimelineSlot(0)}

          {messages.map((m: ChatMessage, idx: number) => {
            const isUser = m.role === "user";
            const body = m.content || m.text || "";
            const msgKey = String(m.id ?? idx);
            const tsLabel = formatTime(m.created_at || m.ts);
            const isEditing = editingIdx === idx;
            const reasoning = m.thinking || m.subvocal || "";
            const claimAudit = !isUser ? extractClaimAudit(m) : null;

            return (
              <div key={msgKey} className="space-y-3">
                <div
                  data-message-role={m.role}
                  className={`group flex flex-col ${isUser ? "items-end" : "items-start"}`}
                >
                  {isUser ? (
                    <div className="w-full max-w-[88%] sm:max-w-[82%] rounded-2xl px-4 py-3 bg-[var(--bg-panel)] border border-[var(--border-strong)] shadow-sm text-[var(--text-primary)]">
                      {m.attachments && m.attachments.length > 0 && (
                        <AttachmentStrip attachments={m.attachments} onPreview={previewAttachment} />
                      )}

                      {isEditing ? (
                        <div className="space-y-2">
                          <textarea
                            autoFocus
                            value={editDraft}
                            onChange={(e) => setEditDraft(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                                void submitEdit(idx);
                              } else if (e.key === "Escape") {
                                setEditingIdx(null);
                              }
                            }}
                            rows={3}
                            className="w-full rounded-lg p-2.5 text-sm bg-[var(--bg-base)] text-[var(--text-primary)] border border-[var(--accent)] outline-none"
                          />
                          <div className="flex items-center justify-end gap-1.5">
                            <button
                              type="button"
                              onClick={() => setEditingIdx(null)}
                              className="px-2.5 py-1 rounded-md text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                            >
                              Cancel
                            </button>
                            <button
                              type="button"
                              onClick={() => void submitEdit(idx)}
                              className="px-3 py-1 rounded-md text-xs font-semibold bg-[var(--accent)] text-white inline-flex items-center gap-1"
                            >
                              <Send className="w-3 h-3" /> Rewind &amp; Send
                            </button>
                          </div>
                        </div>
                      ) : (
                        <div className="text-[13.75px] leading-relaxed whitespace-pre-wrap select-text">{body}</div>
                      )}

                      {m.status === "error" && (
                        <div className="mt-2 pt-1.5 border-t border-[var(--danger)]/30 flex items-center justify-between gap-2 text-[11px] text-[var(--danger)]">
                          <span className="truncate">{m.error || "Failed to send"}</span>
                          <button
                            type="button"
                            onClick={() => void retryAt(idx)}
                            className="px-2 py-0.5 rounded bg-[var(--danger)]/20 font-semibold shrink-0"
                          >
                            Retry
                          </button>
                        </div>
                      )}
                    </div>
                  ) : (
                    /* Editorial Full-Width Assistant Prose (zero box clutter) */
                    <div className="w-full py-1 space-y-1">
                      <SpeakerHeader shadeMeta={m.shade_meta} />
                      <ExecutionTimeline
                        traces={m.tool_traces}
                        thinking={reasoning}
                        isLive={false}
                        hasProseStarted
                      />

                      {m.attachments && m.attachments.length > 0 && (
                        <AttachmentStrip attachments={m.attachments} onPreview={previewAttachment} />
                      )}

                      <MarkdownRenderer content={body} />

                      <TurnChangesCard traces={m.tool_traces} />

                      {claimAudit && <ClaimAuditBanner audit={claimAudit} />}

                      {(m.model || m.cancelled || tsLabel) && (
                        <div className="pt-1.5 flex flex-wrap items-center gap-2 text-[10.5px] text-[var(--text-muted)]">
                          {tsLabel && <span>{tsLabel}</span>}
                          {m.provider && (
                            <span
                              className={`px-1.5 py-0 rounded border font-mono text-[9.5px] font-semibold ${
                                m.provider === "agy"
                                  ? "bg-emerald-500/15 border-emerald-400/35 text-emerald-300"
                                  : "border-transparent"
                              }`}
                            >
                              {m.provider === "agy" ? "AGY Agent" : `• ${m.provider}`}
                            </span>
                          )}
                          {m.model && <span className="font-mono">{m.model}</span>}
                          {m.cancelled && (
                            <span className="px-1.5 py-0.5 rounded bg-[var(--warn)]/15 text-[var(--warn)] font-medium">
                              Stopped
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Subtle Hover Actions */}
                  {!isEditing && (
                    <div className="flex items-center gap-1 mt-1 px-1 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
                      <button
                        type="button"
                        onClick={() => copyMessage(msgKey, body)}
                        className="px-1.5 py-0.5 rounded text-[10.5px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                      >
                        {copiedKey === msgKey ? <Check className="w-3 h-3 text-[var(--ok)]" /> : <Copy className="w-3 h-3" />}
                        {copiedKey === msgKey ? "Copied" : "Copy"}
                      </button>

                      <button
                        type="button"
                        onClick={() => void retryAt(idx)}
                        title="Rewind thread to here and regenerate"
                        className="px-1.5 py-0.5 rounded text-[10.5px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                      >
                        <RotateCcw className="w-3 h-3" />
                        Retry
                      </button>

                      {isUser && (
                        <button
                          type="button"
                          onClick={() => {
                            setEditingIdx(idx);
                            setEditDraft(body);
                          }}
                          className="px-1.5 py-0.5 rounded text-[10.5px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                        >
                          <Pencil className="w-3 h-3" />
                          Edit
                        </button>
                      )}

                      <button
                        type="button"
                        onClick={() => void branchThreadFrom(idx + 1)}
                        title="Fork conversation into a new thread from here"
                        className="px-1.5 py-0.5 rounded text-[10.5px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                      >
                        <GitBranch className="w-3 h-3" />
                        Branch
                      </button>
                    </div>
                  )}
                </div>
                {renderTimelineSlot(idx + 1)}
              </div>
            );
          })}

          <StreamingTurnView />

          {pendingApproval && (
            <ApprovalCard
              card={pendingApproval}
              onRespond={(decision) => void respondApproval(decision, activeTid)}
              onApproveAndAuto={() => {
                void setTrustMode("full_auto").then(() => respondApproval("approve", activeTid));
              }}
            />
          )}

          <div ref={bottomRef} className="h-2" />
        </div>
      </div>

      {!autoStick && (
        <button
          type="button"
          onClick={jumpToBottom}
          aria-label="Jump to bottom"
          className="absolute bottom-4 left-1/2 -translate-x-1/2 z-20 px-3 py-1.5 rounded-full glass-panel text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1.5 transition"
        >
          <ArrowDown className="w-3.5 h-3.5 text-[var(--accent)]" />
          Jump to bottom
        </button>
      )}
    </div>
  );
}
