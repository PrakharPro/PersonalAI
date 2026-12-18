import { useEffect, useRef, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Eye,
  EyeOff,
  Loader2,
  ShieldAlert,
  Wrench,
  XCircle,
} from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { ToolTrace } from "../types";
import { MarkdownRenderer } from "./MarkdownRenderer";

function ToolTraceCard({ trace }: { trace: ToolTrace }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)] text-xs overflow-hidden">
      <button
        onClick={() => setOpen((o) => !o)}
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
        <div className="px-3 py-2 border-t border-[var(--border-subtle)] space-y-1.5 font-mono text-[11px] bg-black/25">
          {trace.args_preview && (
            <div className="text-[var(--text-secondary)] break-all">
              <span className="text-[var(--text-muted)]">args: </span>
              {trace.args_preview}
            </div>
          )}
          {trace.output_preview && (
            <pre className="whitespace-pre-wrap break-words text-[var(--text-primary)] max-h-48 overflow-y-auto">
              {trace.output_preview}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}

export function ChatStage() {
  const {
    messages,
    streamingId,
    streamingText,
    statusText,
    liveTraces,
    pendingApproval,
    showSubvocal,
    toggleSubvocal,
    respondApproval,
  } = useWorkbenchStore();
  const bottomRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, streamingText, liveTraces.length, pendingApproval]);

  return (
    <div className="flex-1 overflow-y-auto px-4 md:px-8 py-5 space-y-4">
      <div className="max-w-3xl mx-auto flex justify-end">
        <button
          onClick={toggleSubvocal}
          className="text-[11px] px-2 py-1 rounded-md text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] flex items-center gap-1"
        >
          {showSubvocal ? <Eye className="w-3.5 h-3.5" /> : <EyeOff className="w-3.5 h-3.5" />}
          {showSubvocal ? "Subvocal On" : "Subvocal Hidden"}
        </button>
      </div>

      {messages.length === 0 && !streamingId && (
        <div className="max-w-2xl mx-auto pt-12 text-center space-y-3">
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

      <div className="max-w-3xl mx-auto space-y-4">
        {messages.map((m, idx) => {
          const isUser = m.role === "user";
          const body = m.content || m.text || "";
          return (
            <div key={m.id || idx} className={`flex flex-col ${isUser ? "items-end" : "items-start"}`}>
              <div
                className={`max-w-[88%] rounded-2xl px-4 py-3 ${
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

                {isUser ? (
                  <div className="text-sm whitespace-pre-wrap select-text">{body}</div>
                ) : (
                  <MarkdownRenderer content={body} />
                )}

                {!isUser && (m.model || m.mood) && (
                  <div className="mt-2 pt-1.5 border-t border-[var(--border-subtle)] flex items-center gap-2 text-[10px] text-[var(--text-muted)]">
                    {m.mood && <span className="capitalize">{m.mood}</span>}
                    {m.provider && <span>• {m.provider}</span>}
                    {m.model && <span className="font-mono">{m.model}</span>}
                  </div>
                )}
              </div>
            </div>
          );
        })}

        {liveTraces.length > 0 && (
          <div className="space-y-1.5">
            {liveTraces.map((tr, i) => (
              <ToolTraceCard key={tr.trace_id || i} trace={tr} />
            ))}
          </div>
        )}

        {pendingApproval && (
          <div className="rounded-2xl p-4 border border-[var(--warn)] bg-[rgba(251,191,36,0.08)] space-y-3">
            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--warn)]">
              <ShieldAlert className="w-4 h-4" />
              Approval Required: <span className="font-mono">{pendingApproval.tool_name}</span>
            </div>
            <pre className="text-xs font-mono bg-black/30 p-2.5 rounded-lg overflow-x-auto text-[var(--text-primary)]">
              {pendingApproval.arguments_preview}
            </pre>
            <div className="flex items-center gap-2">
              <button
                onClick={() => void respondApproval("approve")}
                className="px-3.5 py-1.5 rounded-lg bg-[var(--ok)] text-black text-xs font-semibold hover:opacity-90"
              >
                Approve &amp; Run
              </button>
              <button
                onClick={() => void respondApproval("deny")}
                className="px-3.5 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-strong)] text-xs font-medium hover:bg-[var(--bg-hover)]"
              >
                Deny
              </button>
            </div>
          </div>
        )}

        {(streamingId || statusText) && (
          <div className="glass-card rounded-2xl px-4 py-3 space-y-2">
            {streamingText ? (
              <MarkdownRenderer content={streamingText} />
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
  );
}
