import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Eraser,
  Eye,
  EyeOff,
  FileText,
  Loader2,
  Pencil,
  RotateCcw,
  Send,
  Wrench,
  X,
  XCircle,
} from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { AttachmentMeta, ToolTrace } from "../types";
import { ApprovalCard } from "./ApprovalCard";
import { InlineRunCard, type InlineRunItem } from "./InlineRunCard";
import { MarkdownRenderer } from "./MarkdownRenderer";

function ToolTraceCard({ trace }: { trace: ToolTrace }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)] text-xs overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 hover:bg-[var(--bg-hover)] text-left"
      >
        <div className="flex items-center gap-2 min-w-0">
          {trace.status === "running" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0" />
          ) : trace.status === "ok" ? (
            <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />
          ) : (
            <XCircle className="w-3.5 h-3.5 text-[var(--danger)] shrink-0" />
          )}
          <Wrench className="w-3 h-3 text-[var(--text-muted)] shrink-0" />
          <span className="font-mono font-medium text-[var(--text-primary)]">{trace.tool_name}</span>
          <span className="truncate text-[var(--text-secondary)]">{trace.summary || trace.args_preview}</span>
        </div>
        <div className="flex items-center gap-1.5 text-[var(--text-muted)] shrink-0">
          {trace.duration_ms > 0 && <span>{trace.duration_ms}ms</span>}
          {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
        </div>
      </button>
      {open && (
        <div className="px-3 py-2 border-t border-[var(--border-subtle)] space-y-1.5 font-mono text-[11px] bg-[var(--code-bg)] text-[var(--code-text)]">
          {trace.args_preview && (
            <div className="text-[var(--text-secondary)] break-all select-text">
              <span className="text-[var(--text-muted)]">args: </span>
              {trace.args_preview}
            </div>
          )}
          {trace.output_preview && (
            <pre className="whitespace-pre-wrap break-words text-[var(--code-text)] max-h-48 overflow-y-auto select-text">
              {trace.output_preview}
            </pre>
          )}
        </div>
      )}
    </div>
  );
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
  isUser,
  onPreview,
}: {
  attachments: AttachmentMeta[];
  isUser: boolean;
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
              className="group relative rounded-xl overflow-hidden border border-white/20 bg-black/20 hover:opacity-95 transition"
            >
              <img
                src={src}
                alt={att.name || "Uploaded image"}
                className="h-24 w-24 object-cover"
              />
              <span className="absolute inset-x-0 bottom-0 px-1.5 py-0.5 text-[10px] bg-black/60 text-white truncate">
                {att.name || "image"}
              </span>
            </button>
          );
        }
        return (
          <div
            key={att.id || i}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] border ${
              isUser
                ? "bg-white/15 border-white/25 text-white"
                : "bg-[var(--bg-subtle)] border-[var(--border-subtle)] text-[var(--text-primary)]"
            }`}
          >
            <FileText className="w-3.5 h-3.5 shrink-0" />
            {att.url ? (
              <a
                href={att.url}
                download={att.name}
                className="underline underline-offset-2 truncate max-w-[180px]"
              >
                {att.name || "file"}
              </a>
            ) : (
              <span className="truncate max-w-[180px]">{att.name || "file"}</span>
            )}
            {att.size ? <span className="opacity-75 text-[10px]">{formatBytes(att.size)}</span> : null}
          </div>
        );
      })}
    </div>
  );
}

export function ChatStage() {
  const {
    runtime,
    threads,
    messages,
    streamingId,
    streamingText,
    statusText,
    liveTraces,
    pendingApproval,
    settledApprovalsByThread,
    chatLinkedRunIdsByThread,
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
    showSubvocal,
    toggleSubvocal,
    respondApproval,
    sendMessage,
    clearThread,
    cancelRun,
  } = useWorkbenchStore();

  const activeTid = runtime.active_thread_id || "default";
  const activeThread = threads.find((t) => t.id === activeTid);
  const settledApprovals = settledApprovalsByThread[activeTid] || [];

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const [autoStick, setAutoStick] = useState(true);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [editingIdx, setEditingIdx] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState("");
  const [lightboxAtt, setLightboxAtt] = useState<AttachmentMeta | null>(null);

  const threadRuns = useMemo<InlineRunItem[]>(() => {
    const linkedIds = new Set(chatLinkedRunIdsByThread[activeTid] || []);
    const items: InlineRunItem[] = [];
    for (const s of subagents) {
      if (s.thread_id === activeTid || linkedIds.has(s.id)) {
        items.push({ kind: "subagent", data: s });
      }
    }
    for (const p of projectRuns) {
      const pid = p.run_id ?? p.id;
      if (p.thread_id === activeTid || (pid !== undefined && linkedIds.has(`proj:${pid}`))) {
        items.push({ kind: "project", data: p });
      }
    }
    for (const sh of shellJobs) {
      if (sh.thread_id === activeTid || linkedIds.has(`shell:${sh.task_id}`)) {
        items.push({ kind: "shell", data: sh });
      }
    }
    for (const w of workerJobs) {
      const wid = w.job_id ?? w.id;
      if (w.thread_id === activeTid || (wid !== undefined && linkedIds.has(`job:${wid}`))) {
        items.push({ kind: "worker", data: w });
      }
    }
    for (const r of rsiRuns) {
      const rid = r.run_id ?? r.id;
      if (r.thread_id === activeTid || (rid !== undefined && linkedIds.has(`rsi:${rid}`))) {
        items.push({ kind: "rsi", data: r });
      }
    }
    return items.slice(0, 6);
  }, [activeTid, chatLinkedRunIdsByThread, subagents, projectRuns, shellJobs, workerJobs, rsiRuns]);

  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    setAutoStick(dist < 80);
  }, []);

  const jumpToBottom = useCallback(() => {
    setAutoStick(true);
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, []);

  useEffect(() => {
    if (autoStick) {
      bottomRef.current?.scrollIntoView({ behavior: "auto" });
    }
  }, [
    autoStick,
    messages.length,
    streamingText,
    liveTraces.length,
    pendingApproval?.approval_id,
    settledApprovals.length,
    threadRuns.length,
  ]);

  useEffect(() => {
    setEditingIdx(null);
    setEditDraft("");
    setLightboxAtt(null);
  }, [activeTid]);

  useEffect(() => {
    if (!lightboxAtt) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setLightboxAtt(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightboxAtt]);

  const copyMessage = (key: string, text: string) => {
    void navigator.clipboard.writeText(text);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1400);
  };

  const retryAt = async (idx: number) => {
    const target = messages[idx];
    if (!target) return;
    if (target.role === "user") {
      await sendMessage({ text: target.content || target.text || "", attachments: target.attachments || [] });
      return;
    }
    // Find nearest preceding user message
    for (let i = idx - 1; i >= 0; i -= 1) {
      if (messages[i].role === "user") {
        await sendMessage({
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
    await sendMessage({ text: clean, attachments: orig?.attachments || [] });
  };

  const isStreamingBubbleActive = Boolean(streamingId || statusText || liveTraces.length > 0);

  return (
    <div className="flex-1 flex flex-col min-h-0 relative">
      {/* Sticky Stage Header (accessible Subvocal & Clear controls) */}
      <div className="px-4 md:px-8 py-1.5 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)]/70 backdrop-blur-sm flex items-center justify-between gap-2 shrink-0 z-10">
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-xs font-semibold text-[var(--text-primary)] truncate">
            {activeThread?.title || "Main Chat"}
          </span>
          {activeThread?.workspace_path && (
            <span className="hidden sm:inline-block text-[10px] font-mono text-[var(--text-muted)] truncate max-w-[260px]">
              {activeThread.workspace_path}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <button
            type="button"
            onClick={toggleSubvocal}
            aria-pressed={showSubvocal}
            aria-label={showSubvocal ? "Hide subvocal thoughts" : "Show subvocal thoughts"}
            className={`text-[11px] px-2 py-1 rounded-md flex items-center gap-1 transition ${
              showSubvocal
                ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                : "text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]"
            }`}
          >
            {showSubvocal ? <Eye className="w-3.5 h-3.5" /> : <EyeOff className="w-3.5 h-3.5" />}
            <span>{showSubvocal ? "Subvocal On" : "Subvocal Hidden"}</span>
          </button>

          {messages.length > 0 && (
            <button
              type="button"
              onClick={() => void clearThread(activeTid)}
              aria-label="Clear current thread messages"
              title="Clear thread messages (/clear)"
              className="text-[11px] px-2 py-1 rounded-md text-[var(--text-muted)] hover:text-[var(--danger)] hover:bg-[var(--bg-hover)] flex items-center gap-1 transition"
            >
              <Eraser className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">Clear</span>
            </button>
          )}
        </div>
      </div>

      {/* Scrollable Conversation Area */}
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto px-3 sm:px-4 md:px-8 py-5 space-y-4 select-text"
      >
        {messages.length === 0 && !isStreamingBubbleActive && threadRuns.length === 0 && !pendingApproval && (
          <div className="max-w-2xl mx-auto pt-10 text-center space-y-3">
            <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[var(--accent-soft)] text-[var(--accent)] text-xs font-medium">
              Kiri Workbench v4
            </div>
            <h1 className="text-2xl font-semibold tracking-tight">What are we building or fixing?</h1>
            <p className="text-sm text-[var(--text-secondary)]">
              Full laptop control, live streaming, multi-model routing, parallel subagents, and precision GUI/browser
              automation. Use <code className="px-1 py-0.5 rounded bg-[var(--bg-panel)]">@file</code>,{" "}
              <code className="px-1 py-0.5 rounded bg-[var(--bg-panel)]">@window</code>,{" "}
              <code className="px-1 py-0.5 rounded bg-[var(--bg-panel)]">@tab</code>, or{" "}
              <code className="px-1 py-0.5 rounded bg-[var(--bg-panel)]">/</code> commands.
            </p>
          </div>
        )}

        <div className="max-w-3xl mx-auto space-y-3">
          {messages.map((m, idx) => {
            const isUser = m.role === "user";
            const body = m.content || m.text || "";
            const prev = idx > 0 ? messages[idx - 1] : null;
            const sameSenderAsPrev = Boolean(prev && prev.role === m.role);
            const msgKey = String(m.id ?? idx);
            const tsLabel = formatTime(m.created_at || m.ts);
            const isEditing = editingIdx === idx;

            return (
              <div
                key={msgKey}
                className={`group flex flex-col ${isUser ? "items-end" : "items-start"} ${
                  sameSenderAsPrev ? "mt-1" : "mt-3"
                }`}
              >
                {!sameSenderAsPrev && (
                  <div className="flex items-center gap-2 px-1 mb-1 text-[10px] text-[var(--text-muted)]">
                    <span className="font-semibold uppercase tracking-wider">
                      {isUser ? "You" : "Kiri"}
                    </span>
                    {tsLabel && <span>{tsLabel}</span>}
                  </div>
                )}

                <div
                  className={`max-w-[92%] sm:max-w-[88%] rounded-2xl px-4 py-3 select-text ${
                    isUser
                      ? "bg-[var(--accent)] text-white"
                      : "glass-card text-[var(--text-primary)] w-full"
                  }`}
                >
                  {!isUser && showSubvocal && m.subvocal && (
                    <div className="mb-2 text-[11px] italic text-[var(--text-muted)] border-l-2 border-[var(--accent)] pl-2">
                      {m.subvocal}
                    </div>
                  )}

                  {!isUser && m.tool_traces && m.tool_traces.length > 0 && (
                    <div className="mb-2.5 space-y-1.5">
                      {m.tool_traces.map((tr, i) => (
                        <ToolTraceCard key={tr.trace_id || i} trace={tr} />
                      ))}
                    </div>
                  )}

                  {m.attachments && m.attachments.length > 0 && (
                    <AttachmentStrip
                      attachments={m.attachments}
                      isUser={isUser}
                      onPreview={setLightboxAtt}
                    />
                  )}

                  {isEditing ? (
                    <div className="space-y-2 min-w-[240px]">
                      <textarea
                        autoFocus
                        value={editDraft}
                        onChange={(e) => setEditDraft(e.target.value)}
                        rows={3}
                        aria-label="Edit message text"
                        className="w-full rounded-lg p-2 text-sm bg-[var(--bg-base)] text-[var(--text-primary)] border border-[var(--border-strong)] outline-none"
                      />
                      <div className="flex items-center justify-end gap-1.5">
                        <button
                          type="button"
                          onClick={() => setEditingIdx(null)}
                          className="px-2.5 py-1 rounded-md text-xs bg-black/25 hover:bg-black/40"
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          onClick={() => void submitEdit(idx)}
                          className="px-2.5 py-1 rounded-md text-xs font-semibold bg-white text-slate-900 inline-flex items-center gap-1"
                        >
                          <Send className="w-3 h-3" /> Resend
                        </button>
                      </div>
                    </div>
                  ) : isUser ? (
                    <div className="text-sm whitespace-pre-wrap select-text">{body}</div>
                  ) : (
                    <MarkdownRenderer content={body} />
                  )}

                  {!isUser && (m.model || m.mood || m.cancelled) && (
                    <div className="mt-2 pt-1.5 border-t border-[var(--border-subtle)] flex flex-wrap items-center gap-2 text-[10px] text-[var(--text-muted)]">
                      {m.mood && <span className="capitalize">{m.mood}</span>}
                      {m.provider && <span>• {m.provider}</span>}
                      {m.model && <span className="font-mono">{m.model}</span>}
                      {m.cancelled && (
                        <span className="px-1.5 py-0.5 rounded bg-[var(--warn)]/15 text-[var(--warn)] font-medium">
                          Stopped
                        </span>
                      )}
                    </div>
                  )}

                  {isUser && m.status === "error" && (
                    <div className="mt-2 pt-1.5 border-t border-white/20 flex items-center justify-between gap-2 text-[11px] text-red-100">
                      <span className="truncate">{m.error || "Failed to send message"}</span>
                      <button
                        type="button"
                        onClick={() => void retryAt(idx)}
                        className="px-2 py-0.5 rounded bg-white/20 hover:bg-white/30 text-white font-semibold shrink-0"
                      >
                        Retry
                      </button>
                    </div>
                  )}
                </div>

                {/* Message Actions (Copy, Retry, Edit & Resend) */}
                {!isEditing && (
                  <div className="flex items-center gap-1 mt-1 px-1 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
                    <button
                      type="button"
                      onClick={() => copyMessage(msgKey, body)}
                      aria-label="Copy message"
                      className="px-1.5 py-0.5 rounded text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                    >
                      {copiedKey === msgKey ? (
                        <>
                          <Check className="w-3 h-3 text-[var(--ok)]" />
                          <span className="text-[var(--ok)]">Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy className="w-3 h-3" />
                          <span>Copy</span>
                        </>
                      )}
                    </button>

                    <button
                      type="button"
                      onClick={() => void retryAt(idx)}
                      aria-label="Retry message"
                      className="px-1.5 py-0.5 rounded text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                    >
                      <RotateCcw className="w-3 h-3" />
                      <span>Retry</span>
                    </button>

                    {isUser && (
                      <button
                        type="button"
                        onClick={() => {
                          setEditingIdx(idx);
                          setEditDraft(body);
                        }}
                        aria-label="Edit and resend message"
                        className="px-1.5 py-0.5 rounded text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
                      >
                        <Pencil className="w-3 h-3" />
                        <span>Edit</span>
                      </button>
                    )}
                  </div>
                )}
              </div>
            );
          })}

          {/* Inline R1 Background Task Cards for Active Thread */}
          {threadRuns.length > 0 && (
            <div className="space-y-2" aria-label="Background tasks for this thread">
              {threadRuns.map((item) => {
                const key =
                  item.kind === "subagent"
                    ? item.data.id
                    : item.kind === "project"
                    ? `proj:${item.data.run_id ?? item.data.id}`
                    : item.kind === "shell"
                    ? `shell:${item.data.task_id}`
                    : item.kind === "worker"
                    ? `job:${item.data.job_id ?? item.data.id}`
                    : `rsi:${item.data.run_id ?? item.data.id}`;
                return <InlineRunCard key={key} item={item} onCancel={cancelRun} />;
              })}
            </div>
          )}

          {/* Settled Approval Audit Cards */}
          {settledApprovals.map((card) => (
            <ApprovalCard key={card.approval_id} card={card} />
          ))}

          {/* Active Pending Approval Card */}
          {pendingApproval && (
            <ApprovalCard
              card={pendingApproval}
              onRespond={(decision) => void respondApproval(decision, activeTid)}
            />
          )}

          {/* Unified Active Streaming Bubble (traces + status + deltas inside one bubble) */}
          {isStreamingBubbleActive && (
            <div
              className="glass-card rounded-2xl px-4 py-3 space-y-2.5 select-text"
              aria-live="polite"
            >
              {liveTraces.length > 0 && (
                <div className="space-y-1.5">
                  {liveTraces.map((tr, i) => (
                    <ToolTraceCard key={tr.trace_id || i} trace={tr} />
                  ))}
                </div>
              )}

              {streamingText ? (
                <>
                  <MarkdownRenderer content={streamingText} />
                  {statusText && (
                    <div className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)] pt-1">
                      <Loader2 className="w-3 h-3 animate-spin text-[var(--accent)]" />
                      <span>{statusText}</span>
                    </div>
                  )}
                </>
              ) : (
                <div className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
                  <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)]" />
                  <span>{statusText || "Streaming..."}</span>
                </div>
              )}
            </div>
          )}

          <div ref={bottomRef} />
        </div>
      </div>

      {/* Smart Scroll Jump-to-Bottom Pill */}
      {!autoStick && (
        <button
          type="button"
          onClick={jumpToBottom}
          aria-label="Jump to bottom"
          className="absolute bottom-4 right-6 z-20 px-3 py-1.5 rounded-full bg-[var(--bg-elevated)] border border-[var(--border-strong)] shadow-lg text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] inline-flex items-center gap-1.5 transition"
        >
          <ArrowDown className="w-3.5 h-3.5 text-[var(--accent)]" />
          Jump to bottom
        </button>
      )}

      {/* Image Lightbox Modal */}
      {lightboxAtt && (
        <div
          className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label={`Image preview: ${lightboxAtt.name}`}
          onClick={() => setLightboxAtt(null)}
        >
          <div
            className="relative max-w-4xl max-h-[90vh] flex flex-col items-center gap-2"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              type="button"
              onClick={() => setLightboxAtt(null)}
              aria-label="Close image preview"
              className="self-end p-1.5 rounded-full bg-white/15 text-white hover:bg-white/25"
            >
              <X className="w-4 h-4" />
            </button>
            <img
              src={lightboxAtt.preview_url || lightboxAtt.url || lightboxAtt.data_url}
              alt={lightboxAtt.name || "Preview"}
              className="max-h-[82vh] max-w-full rounded-xl object-contain border border-white/20"
            />
            <div className="text-xs text-white/80 font-mono">{lightboxAtt.name}</div>
          </div>
        </div>
      )}
    </div>
  );
}
