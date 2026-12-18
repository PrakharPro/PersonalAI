import { useEffect } from "react";
import { RefreshCw, StopCircle } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

export function RunsView() {
  const { subagents, projectRuns, shellJobs, refreshRuns } = useWorkbenchStore();

  useEffect(() => {
    void refreshRuns();
  }, [refreshRuns]);

  return (
    <div className="flex-1 overflow-y-auto p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-lg font-semibold">Live Runs, Subagents &amp; Background Shell</h2>
          <p className="text-xs text-[var(--text-secondary)]">
            Monitor parallel subagents, unjailed agy coding tasks, and background dev servers.
          </p>
        </div>
        <button
          onClick={() => void refreshRuns()}
          className="px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-xs flex items-center gap-1.5 hover:bg-[var(--bg-hover)]"
        >
          <RefreshCw className="w-3.5 h-3.5" /> Refresh
        </button>
      </div>

      <section className="space-y-2.5">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">Subagents</h3>
        {subagents.length === 0 ? (
          <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No subagents spawned yet.</div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {subagents.map((s) => (
              <div key={s.id} className="p-4 rounded-xl glass-card space-y-2 text-xs">
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-sm">{s.role}</span>
                  <span className="px-2 py-0.5 rounded-full bg-[var(--accent-soft)] text-[var(--accent)]">
                    {s.status}
                  </span>
                </div>
                <p className="text-[var(--text-secondary)]">{s.task}</p>
                {s.output && (
                  <pre className="p-2 rounded bg-black/30 font-mono text-[11px] max-h-36 overflow-y-auto whitespace-pre-wrap">
                    {s.output}
                  </pre>
                )}
                {s.status === "running" && (
                  <button
                    onClick={() => void api.cancelRun(s.id).then(() => refreshRuns())}
                    className="text-[var(--danger)] flex items-center gap-1 hover:underline"
                  >
                    <StopCircle className="w-3.5 h-3.5" /> Cancel
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-2.5">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">Agy Project Runs</h3>
        {projectRuns.length === 0 ? (
          <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No project runs recorded.</div>
        ) : (
          <div className="space-y-2">
            {projectRuns.map((r, i) => (
              <div key={String(r.id || i)} className="p-3 rounded-xl glass-card flex items-center justify-between text-xs">
                <div>
                  <div className="font-semibold">
                    Run #{String(r.id || i)} — {String(r.status || "")}
                  </div>
                  <div className="text-[var(--text-secondary)]">{String(r.task || "")}</div>
                </div>
                {String(r.status || "") === "running" && (
                  <button
                    onClick={() => void api.cancelRun(String(r.id)).then(() => refreshRuns())}
                    className="px-2.5 py-1 rounded bg-[var(--danger)]/20 text-[var(--danger)]"
                  >
                    Cancel
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-2.5">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Background Shell Jobs
        </h3>
        {shellJobs.length === 0 ? (
          <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No background shell jobs.</div>
        ) : (
          <div className="space-y-2">
            {shellJobs.map((j, i) => (
              <div key={String(j.task_id || i)} className="p-3 rounded-xl glass-card text-xs font-mono">
                {String(j.task_id || i)} — {String(j.status || "")} — {String(j.command || "")}
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
