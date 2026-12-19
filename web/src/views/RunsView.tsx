import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { InlineRunCard } from "../components/InlineRunCard";
import {
  countActiveRuns,
  isProjectRunActive,
  isRsiRunActive,
  isShellJobActive,
  isSubagentActive,
  isWorkerJobActive,
  useWorkbenchStore,
} from "../store";
import type { RunFilterKind } from "../types";

export function RunsView() {
  const {
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
    refreshRuns,
    cancelRun,
  } = useWorkbenchStore();

  const [filter, setFilter] = useState<RunFilterKind>("all");
  const [refreshing, setRefreshing] = useState(false);

  useEffect(() => {
    void refreshRuns();
  }, [refreshRuns]);

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      await refreshRuns();
    } finally {
      setRefreshing(false);
    }
  };

  const totalActive = countActiveRuns({
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
  });

  const tabs: Array<{ id: RunFilterKind; label: string; count: number; activeCount: number }> = [
    {
      id: "all",
      label: "All",
      count:
        subagents.length +
        projectRuns.length +
        shellJobs.length +
        workerJobs.length +
        rsiRuns.length,
      activeCount: totalActive,
    },
    {
      id: "subagents",
      label: "Subagents",
      count: subagents.length,
      activeCount: subagents.filter(isSubagentActive).length,
    },
    {
      id: "project_runs",
      label: "Projects",
      count: projectRuns.length,
      activeCount: projectRuns.filter(isProjectRunActive).length,
    },
    {
      id: "shell_jobs",
      label: "Shell Jobs",
      count: shellJobs.length,
      activeCount: shellJobs.filter(isShellJobActive).length,
    },
    {
      id: "worker_jobs",
      label: "Worker Jobs",
      count: workerJobs.length,
      activeCount: workerJobs.filter(isWorkerJobActive).length,
    },
    {
      id: "rsi_runs",
      label: "RSI Runs",
      count: rsiRuns.length,
      activeCount: rsiRuns.filter(isRsiRunActive).length,
    },
  ];

  const showSubagents = filter === "all" || filter === "subagents";
  const showProjects = filter === "all" || filter === "project_runs";
  const showShell = filter === "all" || filter === "shell_jobs";
  const showWorker = filter === "all" || filter === "worker_jobs";
  const showRsi = filter === "all" || filter === "rsi_runs";

  return (
    <div className="flex-1 overflow-y-auto p-4 md:p-6 space-y-6 select-text">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">Live Runs, Background Tasks &amp; Shell Jobs</h2>
          <p className="text-xs text-[var(--text-secondary)]">
            Real-time telemetry across parallel subagents, project runs, background shell processes, worker jobs, and RSI upgrades.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void handleRefresh()}
          aria-label="Refresh background runs"
          className="px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-xs flex items-center gap-1.5 hover:bg-[var(--bg-hover)]"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </div>

      {/* Filter Bar */}
      <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="Filter run types">
        {tabs.map((tab) => {
          const active = filter === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setFilter(tab.id)}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium border transition inline-flex items-center gap-1.5 ${
                active
                  ? "bg-[var(--accent-soft)] border-[var(--accent)]/50 text-[var(--accent)]"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              <span>{tab.label}</span>
              <span className="text-[10px] font-mono px-1.5 py-0.2 rounded-full bg-[var(--bg-base)]/60">
                {tab.count}
              </span>
              {tab.activeCount > 0 && (
                <span className="w-2 h-2 rounded-full bg-[var(--ok)] animate-pulse" title={`${tab.activeCount} active`} />
              )}
            </button>
          );
        })}
      </div>

      {showSubagents && (
        <section className="space-y-2.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Subagents ({subagents.length})
          </h3>
          {subagents.length === 0 ? (
            <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No subagents spawned yet.</div>
          ) : (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              {subagents.map((s) => (
                <InlineRunCard key={s.id} item={{ kind: "subagent", data: s }} onCancel={cancelRun} />
              ))}
            </div>
          )}
        </section>
      )}

      {showProjects && (
        <section className="space-y-2.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Project Runs ({projectRuns.length})
          </h3>
          {projectRuns.length === 0 ? (
            <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No project runs recorded.</div>
          ) : (
            <div className="space-y-2">
              {projectRuns.map((r, i) => (
                <InlineRunCard
                  key={String(r.run_id ?? r.id ?? i)}
                  item={{ kind: "project", data: r }}
                  onCancel={cancelRun}
                />
              ))}
            </div>
          )}
        </section>
      )}

      {showShell && (
        <section className="space-y-2.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Background Shell Jobs ({shellJobs.length})
          </h3>
          {shellJobs.length === 0 ? (
            <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No background shell jobs.</div>
          ) : (
            <div className="space-y-2">
              {shellJobs.map((j, i) => (
                <InlineRunCard
                  key={String(j.task_id || i)}
                  item={{ kind: "shell", data: j }}
                  onCancel={cancelRun}
                />
              ))}
            </div>
          )}
        </section>
      )}

      {showWorker && (
        <section className="space-y-2.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Background Worker Jobs ({workerJobs.length})
          </h3>
          {workerJobs.length === 0 ? (
            <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No worker jobs recorded.</div>
          ) : (
            <div className="space-y-2">
              {workerJobs.map((w, i) => (
                <InlineRunCard
                  key={String(w.job_id ?? w.id ?? i)}
                  item={{ kind: "worker", data: w }}
                  onCancel={cancelRun}
                />
              ))}
            </div>
          )}
        </section>
      )}

      {showRsi && (
        <section className="space-y-2.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            RSI Self-Upgrade Runs ({rsiRuns.length})
          </h3>
          {rsiRuns.length === 0 ? (
            <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">No RSI runs recorded.</div>
          ) : (
            <div className="space-y-2">
              {rsiRuns.map((r, i) => (
                <InlineRunCard
                  key={String(r.run_id ?? r.id ?? i)}
                  item={{ kind: "rsi", data: r }}
                  onCancel={cancelRun}
                />
              ))}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
