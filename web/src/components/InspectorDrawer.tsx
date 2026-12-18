import { Code2, Cpu, Eye, X, StopCircle } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { InspectorTab } from "../types";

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
    refreshRuns,
  } = useWorkbenchStore();

  if (!inspectorOpen) return null;

  const tabs: Array<{ id: InspectorTab; label: string; icon: typeof Code2 }> = [
    { id: "artifacts", label: "Artifacts", icon: Code2 },
    { id: "runs", label: "Live Runs", icon: Cpu },
    { id: "vision", label: "Vision", icon: Eye },
  ];

  const shown = activeArtifact || artifacts[0] || null;

  return (
    <aside className="w-96 shrink-0 border-l border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-col h-full">
      <div className="h-10 px-3 flex items-center justify-between border-b border-[var(--border-subtle)]">
        <div className="flex items-center gap-1">
          {tabs.map((t) => {
            const Icon = t.icon;
            const active = inspectorTab === t.id;
            return (
              <button
                key={t.id}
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
          onClick={() => setInspector(false)}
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
                <pre className="p-3 rounded-xl bg-[#090c12] border border-[var(--border-subtle)] text-xs font-mono overflow-x-auto whitespace-pre-wrap select-text text-[#e2e8f0]">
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
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-[var(--text-secondary)]">Parallel Subagents</span>
              <button
                onClick={() => void refreshRuns()}
                className="text-[11px] text-[var(--accent)] hover:underline"
              >
                Refresh
              </button>
            </div>
            {subagents.length === 0 ? (
              <div className="text-xs text-[var(--text-muted)]">No subagent runs yet.</div>
            ) : (
              subagents.map((s) => (
                <div key={s.id} className="p-2.5 rounded-xl glass-card space-y-1 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-semibold">{s.role}</span>
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)]">
                      {s.status}
                    </span>
                  </div>
                  <div className="text-[var(--text-secondary)] line-clamp-2">{s.task}</div>
                  {s.output && (
                    <pre className="text-[11px] font-mono bg-black/30 p-2 rounded max-h-32 overflow-y-auto whitespace-pre-wrap">
                      {s.output}
                    </pre>
                  )}
                  {s.status === "running" && (
                    <button
                      onClick={() => void api.cancelRun(s.id).then(() => refreshRuns())}
                      className="text-[11px] text-[var(--danger)] flex items-center gap-1 hover:underline"
                    >
                      <StopCircle className="w-3 h-3" /> Cancel
                    </button>
                  )}
                </div>
              ))
            )}

            <div className="text-xs font-semibold text-[var(--text-secondary)] pt-2">Agy Project Runs</div>
            {projectRuns.length === 0 ? (
              <div className="text-xs text-[var(--text-muted)]">No active agy coding runs.</div>
            ) : (
              projectRuns.slice(0, 8).map((r, i) => (
                <div key={String(r.id || i)} className="p-2.5 rounded-xl glass-card text-xs space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="font-mono">Run #{String(r.id || i)}</span>
                    <span className="text-[10px] text-[var(--accent-2)]">{String(r.status || "")}</span>
                  </div>
                  <div className="text-[var(--text-secondary)] truncate">{String(r.task || "")}</div>
                </div>
              ))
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
