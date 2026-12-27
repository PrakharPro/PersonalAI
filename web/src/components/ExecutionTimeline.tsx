import { useMemo, useState } from "react";
import {
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  Eye,
  FileDiff,
  Globe,
  ListTodo,
  Loader2,
  Search,
  Sparkles,
  Terminal,
  Wrench,
  XCircle,
} from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { AgentTodoItem, ToolTrace } from "../types";
import { DiffLinesView } from "./CodeBlock";

function classifyTool(name: string): "diff" | "shell" | "search" | "vision" | "generic" {
  const n = (name || "").toLowerCase();
  if (n.includes("edit") || n.includes("write") || n.includes("patch") || n.includes("diff")) return "diff";
  if (n.includes("shell") || n.includes("exec") || n.includes("terminal") || n.includes("python")) return "shell";
  if (n.includes("search") || n.includes("grep") || n.includes("web_") || n.includes("fetch") || n.includes("symbol")) return "search";
  if (n.includes("screen") || n.includes("vision") || n.includes("capture") || n.includes("som") || n.includes("screenshot")) return "vision";
  return "generic";
}

function StepIcon({ kind, status }: { kind: ReturnType<typeof classifyTool>; status: string }) {
  if (status === "running") {
    return <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0" />;
  }
  if (status === "err" || status === "error" || status === "failed") {
    return <XCircle className="w-3.5 h-3.5 text-[var(--danger)] shrink-0" />;
  }
  if (kind === "diff") return <FileDiff className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />;
  if (kind === "shell") return <Terminal className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />;
  if (kind === "search") return <Search className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
  if (kind === "vision") return <Eye className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />;
  return <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />;
}

function ToolStepCard({ trace }: { trace: ToolTrace }) {
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const [open, setOpen] = useState(trace.status === "err" || trace.status === "error");
  const kind = classifyTool(trace.tool_name);
  const output = trace.output_preview || "";
  const looksLikeDiff = output.includes("@@") || (output.includes("\n+") && output.includes("\n-"));
  const imageMatch = /data:image\/[a-zA-Z+]+;base64,[A-Za-z0-9+/=]+/.exec(output);

  return (
    <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-base)]/60 overflow-hidden text-xs">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="w-full px-2.5 py-1.5 flex items-center justify-between gap-2 hover:bg-[var(--bg-hover)] text-left transition"
      >
        <div className="flex items-center gap-2 min-w-0">
          <StepIcon kind={kind} status={trace.status} />
          <span className="font-mono font-medium text-[var(--text-primary)] shrink-0">
            {trace.tool_name}
          </span>
          <span className="truncate text-[11px] text-[var(--text-secondary)]">
            {trace.summary || trace.args_preview}
          </span>
        </div>
        <div className="flex items-center gap-2 text-[10px] font-mono text-[var(--text-muted)] shrink-0">
          {trace.duration_ms > 0 && <span>{trace.duration_ms}ms</span>}
          {open ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
        </div>
      </button>

      {open && (
        <div className="border-t border-[var(--border-subtle)] bg-[var(--code-bg)] text-[var(--code-text)]">
          {trace.args_preview && (
            <div className="px-3 py-1.5 border-b border-[var(--border-subtle)] font-mono text-[10.5px] text-[var(--text-secondary)] break-all select-text">
              <span className="text-[var(--text-muted)] uppercase mr-1.5">args</span>
              {trace.args_preview}
            </div>
          )}

          {imageMatch && (
            <div className="p-2.5 flex items-center gap-3 border-b border-[var(--border-subtle)]">
              <button
                type="button"
                onClick={() =>
                  openArtifact(
                    {
                      kind: "image",
                      title: `${trace.tool_name} capture`,
                      language: "text",
                      file_path: "",
                      content: "",
                      preview_url: imageMatch[0],
                    },
                    "preview"
                  )
                }
                className="rounded-lg overflow-hidden border border-[var(--border-strong)] hover:opacity-90 transition"
              >
                <img src={imageMatch[0]} alt="Tool capture" className="h-20 w-auto object-cover" />
              </button>
              <span className="text-[11px] text-[var(--text-muted)]">Click thumbnail to inspect in Canvas</span>
            </div>
          )}

          {output && (kind === "diff" && looksLikeDiff ? (
            <DiffLinesView diffText={output} compact />
          ) : kind === "shell" ? (
            <pre className="p-2.5 font-mono text-[11px] leading-relaxed max-h-56 overflow-y-auto whitespace-pre-wrap break-words select-text text-[var(--ok)]/90">
              {output}
            </pre>
          ) : kind === "search" ? (
            <div className="p-2.5 space-y-1 max-h-48 overflow-y-auto text-[11px] font-mono select-text">
              <div className="inline-flex items-center gap-1 text-[var(--accent-2)] text-[10px] mb-1">
                <Globe className="w-3 h-3" /> Output Preview
              </div>
              <pre className="whitespace-pre-wrap break-words text-[var(--code-text)]">{output}</pre>
            </div>
          ) : (
            <pre className="p-2.5 font-mono text-[11px] leading-relaxed max-h-48 overflow-y-auto whitespace-pre-wrap break-words select-text">
              {output}
            </pre>
          ))}
        </div>
      )}
    </div>
  );
}

export function TodoProgressCard({ items }: { items: AgentTodoItem[] }) {
  const [collapsed, setCollapsed] = useState(false);
  if (!items || items.length === 0) return null;
  const doneCount = items.filter((i) => String(i.status).toLowerCase() === "done").length;
  const pct = Math.round((doneCount / items.length) * 100);

  return (
    <div className="rounded-xl glass-card px-3.5 py-2.5 space-y-2 text-xs">
      <button
        type="button"
        onClick={() => setCollapsed((c) => !c)}
        aria-expanded={!collapsed}
        className="w-full flex items-center justify-between gap-2 text-left"
      >
        <div className="flex items-center gap-2 min-w-0">
          <ListTodo className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
          <span className="font-semibold text-[var(--text-primary)]">Execution Plan</span>
          <span className="text-[11px] font-mono text-[var(--text-muted)]">
            {doneCount}/{items.length} completed
          </span>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <div className="w-16 h-1.5 rounded-full bg-[var(--bg-base)] overflow-hidden">
            <div
              className="h-full bg-[var(--accent)] transition-all duration-300"
              style={{ width: `${pct}%` }}
            />
          </div>
          {collapsed ? <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)]" /> : <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)]" />}
        </div>
      </button>

      {!collapsed && (
        <div className="space-y-1 pt-0.5">
          {items.map((item, idx) => {
            const st = String(item.status || "pending").toLowerCase();
            return (
              <div key={item.id || idx} className="flex items-start gap-2 text-[11.5px]">
                {st === "done" ? (
                  <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok)] shrink-0 mt-0.5" />
                ) : st === "in_progress" ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0 mt-0.5" />
                ) : st === "blocked" ? (
                  <XCircle className="w-3.5 h-3.5 text-[var(--danger)] shrink-0 mt-0.5" />
                ) : (
                  <Circle className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0 mt-0.5" />
                )}
                <span className={st === "done" ? "text-[var(--text-muted)] line-through" : "text-[var(--text-primary)]"}>
                  {item.content}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

interface ExecutionTimelineProps {
  traces?: ToolTrace[];
  thinking?: string;
  isLive?: boolean;
  hasProseStarted?: boolean;
}

export function ExecutionTimeline({
  traces = [],
  thinking = "",
  isLive = false,
  hasProseStarted = false,
}: ExecutionTimelineProps) {
  const defaultOpen = isLive && !hasProseStarted;
  const [manualOpen, setManualOpen] = useState<boolean | null>(null);
  const open = manualOpen ?? defaultOpen;

  const visibleTraces = useMemo(
    () => traces.filter((t) => t?.tool_name !== "__turn_changes__"),
    [traces]
  );
  const hasTraces = visibleTraces.length > 0;
  const hasThinking = Boolean(thinking && thinking.trim());

  const { totalMs, runningCount, errCount } = useMemo(() => {
    let ms = 0;
    let running = 0;
    let errs = 0;
    for (const t of visibleTraces) {
      ms += Number(t.duration_ms || 0);
      if (t.status === "running") running += 1;
      else if (t.status === "err" || t.status === "error" || t.status === "failed") errs += 1;
    }
    return { totalMs: ms, runningCount: running, errCount: errs };
  }, [visibleTraces]);

  if (!hasTraces && !hasThinking) return null;

  const summaryLabel = (() => {
    if (runningCount > 0) {
      const cur = visibleTraces.find((t) => t.status === "running");
      return `Running ${cur?.tool_name || "tool"} (${visibleTraces.length} step${visibleTraces.length === 1 ? "" : "s"})`;
    }
    if (hasTraces && hasThinking) {
      return `Thought & executed ${visibleTraces.length} step${visibleTraces.length === 1 ? "" : "s"}`;
    }
    if (hasTraces) {
      return `Executed ${visibleTraces.length} tool step${visibleTraces.length === 1 ? "" : "s"}`;
    }
    return isLive ? "Thinking..." : "Thought process";
  })();

  const durationLabel = totalMs >= 1000 ? `${(totalMs / 1000).toFixed(1)}s` : totalMs > 0 ? `${totalMs}ms` : "";

  return (
    <div className="mb-2.5">
      <button
        type="button"
        onClick={() => setManualOpen(!open)}
        aria-expanded={open}
        className={`inline-flex items-center gap-2 px-2.5 py-1 rounded-lg border text-[11.5px] font-medium transition ${
          runningCount > 0 || (isLive && !hasProseStarted)
            ? "bg-[var(--accent-soft)] border-[var(--accent)]/35 text-[var(--accent)]"
            : errCount > 0
            ? "bg-[var(--danger)]/10 border-[var(--danger)]/30 text-[var(--danger)]"
            : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)]"
        }`}
      >
        {runningCount > 0 || (isLive && !hasProseStarted && !hasTraces) ? (
          <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
        ) : hasThinking && !hasTraces ? (
          <Brain className="w-3.5 h-3.5 shrink-0" />
        ) : hasTraces ? (
          <Sparkles className="w-3.5 h-3.5 shrink-0" />
        ) : (
          <Wrench className="w-3.5 h-3.5 shrink-0" />
        )}
        <span>{summaryLabel}</span>
        {durationLabel && (
          <span className="font-mono text-[10px] opacity-75">• {durationLabel}</span>
        )}
        {errCount > 0 && (
          <span className="px-1.5 py-0 rounded bg-[var(--danger)]/20 text-[var(--danger)] text-[10px] font-mono">
            {errCount} err
          </span>
        )}
        {open ? <ChevronDown className="w-3.5 h-3.5 opacity-75" /> : <ChevronRight className="w-3.5 h-3.5 opacity-75" />}
      </button>

      {open && (
        <div className="mt-2 ml-2 pl-3 border-l-2 border-[var(--border-subtle)] space-y-2">
          {hasThinking && (
            <div className="rounded-lg bg-[var(--bg-subtle)] border border-[var(--border-subtle)] px-3 py-2 text-[12px] text-[var(--text-secondary)] leading-relaxed whitespace-pre-wrap select-text max-h-48 overflow-y-auto">
              <div className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)] mb-1">
                <Brain className="w-3 h-3" /> Reasoning
              </div>
              {thinking}
            </div>
          )}

          {hasTraces && (
            <div className="space-y-1.5">
              {visibleTraces.map((tr, i) => (
                <ToolStepCard key={tr.trace_id || i} trace={tr} />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
