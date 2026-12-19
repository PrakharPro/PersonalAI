import { useEffect, useState } from "react";
import { Code2, Cpu, Eye, RefreshCw, X } from "lucide-react";
import { countActiveRuns, useWorkbenchStore } from "../store";
import type { InspectorTab, RunFilterKind } from "../types";
import { InlineRunCard, type InlineRunItem } from "./InlineRunCard";

const FILTER_OPTIONS: Array<{ id: RunFilterKind; label: string }> = [
  { id: "all", label: "All" },
  { id: "subagents", label: "Subagents" },
  { id: "project_runs", label: "Projects" },
  { id: "shell_jobs", label: "Shell" },
  { id: "worker_jobs", label: "Worker" },
  { id: "rsi_runs", label: "RSI" },
];

export function InspectorDrawer() {
  const {
    inspectorOpen,
    inspectorTab,
    setInspector,
    artifacts,
    activeArtifact,
    openArtifact,
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
    refreshRuns,
    cancelRun,
  } = useWorkbenchStore();

  const [filter, setFilter] = useState<RunFilterKind>("all");

  useEffect(() => {
    if (inspectorOpen && inspectorTab === "runs") {
      void refreshRuns();
    }
  }, [inspectorOpen, inspectorTab, refreshRuns]);

  if (!inspectorOpen) return null;

  const activeCount = countActiveRuns({
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
  });

  const tabs: Array<{ id: InspectorTab; label: string; icon: typeof Code2 }> = [
    { id: "artifacts", label: "Artifacts", icon: Code2 },
    { id: "runs", label: `Live Runs${activeCount > 0 ? ` (${activeCount})` : ""}`, icon: Cpu },
    { id: "vision", label: "Vision", icon: Eye },
  ];

  const shown = activeArtifact || artifacts[0] || null;

  const runItems: InlineRunItem[] = [
    ...(filter === "all" || filter === "subagents"
      ? subagents.map((s) => ({ kind: "subagent" as const, data: s }))
      : []),
    ...(filter === "all" || filter === "project_runs"
      ? projectRuns.map((p) => ({ kind: "project" as const, data: p }))
      : []),
    ...(filter === "all" || filter === "shell_jobs"
      ? shellJobs.map((sh) => ({ kind: "shell" as const, data: sh }))
      : []),
    ...(filter === "all" || filter === "worker_jobs"
      ? workerJobs.map((w) => ({ kind: "worker" as const, data: w }))
      : []),
    ...(filter === "all" || filter === "rsi_runs"
      ? rsiRuns.map((r) => ({ kind: "rsi" as const, data: r }))
      : []),
  ];

  return (
    <aside
      aria-label="Inspector Drawer"
      className="fixed inset-y-0 right-0 z-40 w-full sm:w-96 md:static md:z-auto shrink-0 border-l border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-col h-full shadow-2xl md:shadow-none"
    >
      <div className="h-10 px-3 flex items-center justify-between border-b border-[var(--border-subtle)] shrink-0">
        <div className="flex items-center gap-1" role="tablist" aria-label="Inspector tabs">
          {tabs.map((t) => {
            const Icon = t.icon;
            const active = inspectorTab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setInspector(true, t.id)}
                className={`px-2.5 py-1 rounded-md text-xs font-medium flex items-center gap-1.5 ${
                  active
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {t.label}
              </button>
            );
          })}
        </div>
        <button
          type="button"
          onClick={() => setInspector(false)}
          aria-label="Close Inspector Drawer"
          className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-3 space-y-3">
        {inspectorTab === "artifacts" && (
          <>
            {artifacts.length > 1 && (
              <div className="flex gap-1.5 overflow-x-auto pb-1">
                {artifacts.map((a, idx) => (
                  <button
                    key={a.id || idx}
                    type="button"
                    onClick={() => openArtifact(a)}
                    className={`px-2 py-1 rounded-md text-[11px] shrink-0 border ${
                      shown === a
                        ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                        : "border-[var(--border-subtle)] text-[var(--text-secondary)]"
                    }`}
                  >
                    {a.title || a.file_path || a.kind}
                  </button>
                ))}
              </div>
            )}
            {shown ? (
              <div className="space-y-2">
                <div className="text-xs font-medium text-[var(--text-primary)]">
                  {shown.title || shown.file_path || "Artifact"}
                </div>
                <pre className="p-3 rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)] text-xs font-mono overflow-x-auto whitespace-pre-wrap select-text text-[var(--code-text)]">
                  {shown.content}
                </pre>
              </div>
            ) : (
              <div className="text-xs text-[var(--text-muted)] py-8 text-center">
                Code blocks, diffs, and generated artifacts appear here.
              </div>
            )}
          </>
        )}

        {inspectorTab === "runs" && (
          <div className="space-y-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex flex-wrap gap-1">
                {FILTER_OPTIONS.map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => setFilter(opt.id)}
                    className={`px-2 py-0.5 rounded-md text-[11px] font-medium transition ${
                      filter === opt.id
                        ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                        : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                    }`}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => void refreshRuns()}
                aria-label="Refresh runs"
                className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--accent)] shrink-0"
                title="Refresh runs"
              >
                <RefreshCw className="w-3.5 h-3.5" />
              </button>
            </div>

            {runItems.length === 0 ? (
              <div className="text-xs text-[var(--text-muted)] py-6 text-center">
                No background runs recorded for this filter.
              </div>
            ) : (
              <div className="space-y-2">
                {runItems.map((item) => {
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
          </div>
        )}

        {inspectorTab === "vision" && (
          <div className="text-xs text-[var(--text-muted)] py-8 text-center">
            Annotated Set-of-Mark screenshots and live browser captures appear here when triggered.
          </div>
        )}
      </div>
    </aside>
  );
}
