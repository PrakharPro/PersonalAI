import { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, GitMerge, Layers, RefreshCw } from "lucide-react";
import { GitPushButton } from "../components/GitPushButton";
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
    rsiCampaigns,
    rsiBacklog,
    mergeQueue,
    refreshRuns,
    cancelRun,
  } = useWorkbenchStore();

  const [filter, setFilter] = useState<RunFilterKind>("all");
  const [refreshing, setRefreshing] = useState(false);
  const [backlogOpen, setBacklogOpen] = useState(false);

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
        <div className="flex items-center gap-2">
          <GitPushButton />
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
        <section className="space-y-3">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            RSI Self-Upgrade Runs ({rsiRuns.length})
          </h3>

          {/* Live Merge Queue & Campaigns Summary */}
          {(rsiCampaigns.length > 0 ||
            mergeQueue.merging_run_id !== null ||
            mergeQueue.queued_run_ids.length > 0 ||
            mergeQueue.pending_restart) && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              <div className="p-3 rounded-xl glass-card border border-[var(--border-subtle)] space-y-2 text-xs">
                <div className="flex items-center justify-between">
                  <span className="font-semibold inline-flex items-center gap-1.5 text-[var(--text-primary)]">
                    <GitMerge className="w-3.5 h-3.5 text-[var(--accent)]" />
                    Local Merge Queue
                  </span>
                  {mergeQueue.pending_restart && (
                    <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[var(--warn)]/20 text-[var(--warn)]">
                      Hot-Swap Pending
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap gap-3 text-[11px] text-[var(--text-secondary)] font-mono">
                  <span>
                    Merging:{" "}
                    {mergeQueue.merging_run_id !== null ? `#${mergeQueue.merging_run_id}` : "idle"}
                  </span>
                  <span>
                    Queued:{" "}
                    {mergeQueue.queued_run_ids.length > 0
                      ? mergeQueue.queued_run_ids.map((id) => `#${id}`).join(", ")
                      : "none"}
                  </span>
                  <span>
                    Batch Merged: {mergeQueue.merged_run_ids.length}
                  </span>
                </div>
              </div>

              {rsiCampaigns.length > 0 && (
                <div className="p-3 rounded-xl glass-card border border-[var(--border-subtle)] space-y-2 text-xs">
                  <div className="font-semibold inline-flex items-center gap-1.5 text-[var(--text-primary)]">
                    <Layers className="w-3.5 h-3.5 text-[var(--accent)]" />
                    RSI Campaigns ({rsiCampaigns.length})
                  </div>
                  <div className="space-y-1.5 max-h-28 overflow-y-auto">
                    {rsiCampaigns.slice(0, 4).map((c) => {
                      const cid = c.campaign_id ?? c.id;
                      return (
                        <div
                          key={cid}
                          className="flex items-center justify-between gap-2 text-[11px] text-[var(--text-secondary)]"
                        >
                          <span className="truncate font-medium text-[var(--text-primary)]">
                            #{cid}: {c.goal || "Autonomous campaign"}
                          </span>
                          <span className="shrink-0 font-mono text-[10px] px-1.5 py-0.5 rounded bg-[var(--bg-subtle)]">
                            {c.status}
                            {typeof c.total_runs === "number"
                              ? ` • ${c.merged_runs ?? 0}/${c.total_runs} merged`
                              : ""}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Collapsible Autonomous RSI Backlog */}
          {rsiBacklog.length > 0 && (
            <div className="rounded-xl glass-card border border-[var(--border-subtle)] text-xs">
              <button
                type="button"
                onClick={() => setBacklogOpen((prev) => !prev)}
                className="w-full px-3 py-2 flex items-center justify-between text-left hover:bg-[var(--bg-hover)] rounded-xl"
              >
                <span className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                  {backlogOpen ? (
                    <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                  ) : (
                    <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                  )}
                  Autonomous RSI Backlog ({rsiBacklog.length})
                </span>
                <span className="text-[10px] font-mono text-[var(--text-muted)]">
                  {rsiBacklog.filter((b) => b.status === "open").length} open
                </span>
              </button>
              {backlogOpen && (
                <div className="px-3 pb-3 space-y-1.5 border-t border-[var(--border-subtle)] pt-2">
                  {rsiBacklog.slice(0, 12).map((item) => (
                    <div
                      key={item.id}
                      className="flex items-center justify-between gap-2 text-[11px] text-[var(--text-secondary)]"
                    >
                      <span className="truncate">
                        <span className="font-mono text-[var(--text-muted)] mr-1.5">
                          [P{item.priority}]
                        </span>
                        {item.title}
                      </span>
                      <span className="shrink-0 font-mono text-[10px] px-1.5 py-0.5 rounded bg-[var(--bg-subtle)] capitalize">
                        {item.status}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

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
