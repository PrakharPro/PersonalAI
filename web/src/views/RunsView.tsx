import { useEffect, useMemo, useState } from "react";
import {
  Bot,
  Cpu,
  FileDiff,
  FolderCode,
  GitBranch,
  GitMerge,
  Loader2,
  MessageSquare,
  Orbit,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  StopCircle,
  Terminal,
  Trash2,
  Users,
  X,
} from "lucide-react";
import { api } from "../api";
import { DiffLinesView } from "../components/CodeBlock";
import { GoalPlannerPanel } from "../components/GoalPlannerPanel";
import { MarkdownRenderer } from "../components/MarkdownRenderer";
import { RsiBundleBadge, RsiBundleInlinePills, RsiBundleRatchetCard } from "../components/RsiBundleRatchetBar";
import { RsiFailureDiagnosisCard } from "../components/RsiFailureDiagnosisCard";
import { TelemetryDashboard } from "../components/TelemetryDashboard";
import {
  isProjectRunActive,
  isRsiRunActive,
  isShellJobActive,
  isSubagentActive,
  isWorkerJobActive,
  useWorkbenchStore,
} from "../store";
import type { RsiBundleInfo, RsiFailureAnalysis, RunFilterKind, TeamBoardMessage, TeamRunInfo } from "../types";
import { KiriRunsViewLivePanel, RunStatusBadge } from "./KiriRunsViewLivePanel";
import {
  AUTO_REFRESH_INTERVAL_MS,
  createAutoRefreshController,
  normalizeRunStatus,
  summarizeLiveStatuses,
  type LiveRunStatus,
} from "./runsLiveStatus";

const TEAM_ROLES = ["researcher", "architect", "coder", "reviewer", "tester", "designer"];

interface UnifiedRun {
  key: string;
  kind: "subagent" | "project" | "shell" | "worker" | "rsi";
  rawId: string | number;
  title: string;
  subtitle: string;
  status: string;
  active: boolean;
  isError: boolean;
  threadId: string;
  sortMs: number;
  output?: string;
  error?: string;
  failureAnalysis?: RsiFailureAnalysis | null;
  bundle?: RsiBundleInfo | null;
  diffStat?: string;
  changedFiles?: string[];
  builderBackend?: string;
  phase?: string;
  branchName?: string;
}

function stripAnsi(s: string): string {
  return (s || "").replace(/\x1b\[[0-9;]*[a-zA-Z]/g, "");
}

function toMs(raw?: string | number | null): number {
  if (!raw) return 0;
  if (typeof raw === "number") return raw < 1e12 ? raw * 1000 : raw;
  const p = Date.parse(raw);
  return Number.isNaN(p) ? 0 : p;
}

export function RunsView() {
  const subagents = useWorkbenchStore((s) => s.subagents);
  const projectRuns = useWorkbenchStore((s) => s.projectRuns);
  const shellJobs = useWorkbenchStore((s) => s.shellJobs);
  const workerJobs = useWorkbenchStore((s) => s.workerJobs);
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);
  const mergeQueue = useWorkbenchStore((s) => s.mergeQueue);
  const runDiffsByKey = useWorkbenchStore((s) => s.runDiffsByKey);
  const refreshRuns = useWorkbenchStore((s) => s.refreshRuns);
  const cancelRun = useWorkbenchStore((s) => s.cancelRun);
  const teamRuns = useWorkbenchStore((s) => s.teamRuns);
  const refreshTeams = useWorkbenchStore((s) => s.refreshTeams);
  const missions = useWorkbenchStore((s) => s.missions);
  const missionFindings = useWorkbenchStore((s) => s.missionFindings);
  const refreshMissions = useWorkbenchStore((s) => s.refreshMissions);
  const goalPlans = useWorkbenchStore((s) => s.goalPlans);
  const refreshGoalPlans = useWorkbenchStore((s) => s.refreshGoalPlans);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const activeThreadId = useWorkbenchStore((s) => s.runtime.active_thread_id);

  // Autonomous Missions state
  const [missionModalOpen, setMissionModalOpen] = useState(false);
  const [missionName, setMissionName] = useState("");
  const [missionGoal, setMissionGoal] = useState("");
  const [missionCadence, setMissionCadence] = useState(1800);
  const [missionBusyId, setMissionBusyId] = useState<string | null>(null);

  const [filter, setFilter] = useState<RunFilterKind>("all");
  const [search, setSearch] = useState("");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [detailTab, setDetailTab] = useState<"output" | "diff">("output");
  const [refreshing, setRefreshing] = useState(false);
  const [autoRefreshEnabled, setAutoRefreshEnabled] = useState(true);
  const [lastRefreshedAt, setLastRefreshedAt] = useState<number | null>(null);
  const [statusFilter, setStatusFilter] = useState<LiveRunStatus | "all">("all");
  const [detailLogs, setDetailLogs] = useState<string>("");
  const [detailDiff, setDetailDiff] = useState<string>("");
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  // Teams & Swarm state
  const [selectedTeamId, setSelectedTeamId] = useState<string | null>(null);
  const [teamBoard, setTeamBoard] = useState<TeamBoardMessage[]>([]);
  const [launchModalOpen, setLaunchModalOpen] = useState(false);
  const [teamGoal, setTeamGoal] = useState("");
  const [teamMode, setTeamMode] = useState<"parallel_swarm" | "pipeline" | "debate_review">("parallel_swarm");
  const [teamRoles, setTeamRoles] = useState<string[]>(["architect", "coder", "reviewer"]);
  const [launchingTeam, setLaunchingTeam] = useState(false);

  useEffect(() => {
    void refreshRuns().then(() => setLastRefreshedAt(Date.now()));
    void refreshTeams();
    void refreshMissions();
    void refreshGoalPlans();
  }, [refreshRuns, refreshTeams, refreshMissions, refreshGoalPlans]);

  useEffect(() => {
    const controller = createAutoRefreshController({
      intervalMs: AUTO_REFRESH_INTERVAL_MS,
      isDocumentHidden: () =>
        typeof document !== "undefined" && document.hidden,
      onRefresh: async () => {
        setRefreshing(true);
        try {
          await refreshRuns();
          setLastRefreshedAt(Date.now());
        } finally {
          setRefreshing(false);
        }
      },
    });
    if (!autoRefreshEnabled) {
      controller.pause();
    }
    return () => controller.stop();
  }, [autoRefreshEnabled, refreshRuns]);

  const createNewMission = async () => {
    if (!missionName.trim() || !missionGoal.trim()) return;
    await api.createMission({
      name: missionName.trim(),
      goal: missionGoal.trim(),
      workspace_path: activeWorkspace || "",
      cadence_s: missionCadence,
    });
    setMissionModalOpen(false);
    setMissionName("");
    setMissionGoal("");
    setFilter("missions");
    await refreshMissions();
  };

  const selectedTeam: TeamRunInfo | null = useMemo(() => {
    if (teamRuns.length === 0) return null;
    if (selectedTeamId) {
      const f = teamRuns.find((t) => String(t.run_id ?? t.id) === selectedTeamId);
      if (f) return f;
    }
    return teamRuns[0];
  }, [teamRuns, selectedTeamId]);

  useEffect(() => {
    if (filter !== "teams" || !selectedTeam) return;
    const rid = String(selectedTeam.run_id ?? selectedTeam.id ?? "");
    if (!rid) return;
    if (Array.isArray(selectedTeam.board) && selectedTeam.board.length > 0) {
      setTeamBoard(selectedTeam.board);
    }
    void api
      .getTeamDetail(rid)
      .then((res) => {
        if (Array.isArray(res.board)) setTeamBoard(res.board);
      })
      .catch(() => {});
  }, [filter, selectedTeam]);

  const toggleTeamRole = (role: string) => {
    setTeamRoles((prev) =>
      prev.includes(role) ? (prev.length > 1 ? prev.filter((r) => r !== role) : prev) : [...prev, role]
    );
  };

  const launchTeam = async () => {
    if (!teamGoal.trim() || launchingTeam) return;
    setLaunchingTeam(true);
    try {
      const res = await api.runTeam({
        goal: teamGoal.trim(),
        mode: teamMode,
        roles: teamRoles,
        workspace: activeWorkspace || undefined,
        thread_id: activeThreadId || "default",
      });
      setLaunchModalOpen(false);
      setTeamGoal("");
      setFilter("teams");
      const rid = String(res.run?.run_id ?? res.run?.id ?? "");
      if (rid) setSelectedTeamId(rid);
      await refreshTeams();
    } catch (err) {
      setActionMsg(err instanceof Error ? err.message : "Failed to launch team");
    } finally {
      setLaunchingTeam(false);
    }
  };

  const allRuns = useMemo<UnifiedRun[]>(() => {
    const out: UnifiedRun[] = [];
    for (const s of subagents) {
      const st = String(s.status || "running").toLowerCase();
      out.push({
        key: s.id,
        kind: "subagent",
        rawId: s.id,
        title: s.role || "Subagent",
        subtitle: s.task || s.id,
        status: s.status || "running",
        active: isSubagentActive(s),
        isError: st === "failed" || st === "error",
        threadId: s.thread_id || "default",
        sortMs: toMs(s.created_at),
        output: s.output,
        error: s.error,
        diffStat: s.diff_stat,
        changedFiles: s.changed_files,
        branchName: s.branch_name,
      });
    }
    for (const p of projectRuns) {
      const pid = p.run_id ?? p.id;
      const st = String(p.status || "running").toLowerCase();
      out.push({
        key: `proj:${pid}`,
        kind: "project",
        rawId: pid,
        title: p.slug ? `${p.slug} (#${pid})` : `Project #${pid}`,
        subtitle: p.summary || p.task || "",
        status: p.status || "running",
        active: isProjectRunActive(p),
        isError: st === "failed" || st === "timed_out" || st === "cancelled",
        threadId: p.thread_id || "default",
        sortMs: toMs(p.updated_at ?? p.created_at),
        error: p.error,
        changedFiles: p.changed_files,
        phase: p.phase,
      });
    }
    for (const sh of shellJobs) {
      const st = String(sh.status || "running").toLowerCase();
      out.push({
        key: `shell:${sh.task_id}`,
        kind: "shell",
        rawId: sh.task_id,
        title: sh.command || `Shell #${sh.task_id}`,
        subtitle: sh.pid ? `PID ${sh.pid}${sh.returncode != null ? ` • exit ${sh.returncode}` : ""}` : sh.task_id,
        status: sh.status || "running",
        active: isShellJobActive(sh),
        isError: st === "failed" || st === "killed",
        threadId: sh.thread_id || "default",
        sortMs: toMs(sh.started_at),
        output: [sh.stdout_tail, sh.stderr_tail].filter(Boolean).join("\n"),
        error: sh.stderr_tail,
      });
    }
    for (const w of workerJobs) {
      const wid = w.job_id ?? w.id;
      const st = String(w.status || "queued").toLowerCase();
      out.push({
        key: `job:${wid}`,
        kind: "worker",
        rawId: wid,
        title: w.title || `${w.job_type || "worker"} #${wid}`,
        subtitle: w.result_summary || w.summary || w.job_type || "",
        status: w.status || "queued",
        active: isWorkerJobActive(w),
        isError: st === "failed",
        threadId: w.thread_id || "default",
        sortMs: toMs(w.updated_at ?? w.created_at),
        output: w.result_summary || w.summary,
        error: w.error,
      });
    }
    for (const r of rsiRuns) {
      const rid = r.run_id ?? r.id;
      const st = String(r.status || "diagnosing").toLowerCase();
      out.push({
        key: `rsi:${rid}`,
        kind: "rsi",
        rawId: rid,
        title: r.slug ? `${r.slug} (#${rid})` : `RSI #${rid}`,
        subtitle: r.failure_analysis?.category_label
          ? `${r.failure_analysis.category_label} · ${r.failure_analysis.will_retry ? "Will retry" : "No auto-retry"}`
          : r.summary || r.phase || "",
        status: r.status || "diagnosing",
        active: isRsiRunActive(r),
        isError: st === "failed" || st === "rejected" || st === "rolled_back",
        threadId: r.thread_id || "default",
        sortMs: toMs(r.updated_at ?? r.created_at),
        error: r.error,
        failureAnalysis: r.failure_analysis || null,
        bundle: r.bundle || null,
        diffStat: r.diff_stat,
        builderBackend: r.builder_backend,
        phase: r.phase,
      });
    }
    return out.sort((a, b) => Number(b.active) - Number(a.active) || b.sortMs - a.sortMs);
  }, [subagents, projectRuns, shellJobs, workerJobs, rsiRuns]);

  const liveCounts = useMemo(() => summarizeLiveStatuses(allRuns), [allRuns]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allRuns.filter((r) => {
      if (filter === "active" && !r.active) return false;
      if (filter === "subagents" && r.kind !== "subagent") return false;
      if (filter === "project_runs" && r.kind !== "project") return false;
      if (filter === "shell_jobs" && r.kind !== "shell") return false;
      if (filter === "worker_jobs" && r.kind !== "worker") return false;
      if (filter === "rsi_runs" && r.kind !== "rsi") return false;
      if (
        statusFilter !== "all" &&
        normalizeRunStatus(r.status, { active: r.active, isError: r.isError }) !== statusFilter
      ) {
        return false;
      }
      if (q && !`${r.title} ${r.subtitle} ${r.status}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [allRuns, filter, search, statusFilter]);

  const selected = filtered.find((r) => r.key === selectedKey) || filtered[0] || null;

  // Fetch rich detail logs/diff when selection changes
  useEffect(() => {
    setDetailLogs("");
    setDetailDiff("");
    setActionMsg(null);
    if (!selected) return;
    let cancelled = false;

    if (selected.kind === "shell") {
      void api
        .getShellLogs(String(selected.rawId))
        .then((res) => {
          if (!cancelled) {
            setDetailLogs(stripAnsi([res.stdout, res.stderr].filter(Boolean).join("\n")));
          }
        })
        .catch(() => {});
    } else if (selected.kind === "project") {
      void api
        .getProjectRunLogs(selected.rawId)
        .then((res) => {
          if (!cancelled) {
            const parts = [
              res.response || "",
              res.steps?.length ? `\n--- Steps (${res.steps.length}) ---\n${res.steps.join("\n")}` : "",
              res.error ? `\n--- Error ---\n${res.error}` : "",
            ].filter(Boolean);
            setDetailLogs(stripAnsi(parts.join("\n")));
          }
        })
        .catch(() => {});
      void api
        .getProjectRunDiff(selected.rawId)
        .then((res) => {
          if (!cancelled && res.diff) setDetailDiff(res.diff);
        })
        .catch(() => {});
    } else if (selected.kind === "rsi") {
      void api
        .getRsiRunDiff(selected.rawId)
        .then((res) => {
          if (!cancelled) {
            setDetailDiff(res.diff || res.diff_stat || "");
            if (res.transcript?.length) {
              setDetailLogs(
                res.transcript
                  .map((t) => `[${String(t.role || t.stage || "step")}]\n${String(t.content || t.text || "")}`)
                  .join("\n\n")
              );
            }
          }
        })
        .catch(() => {});
    }

    return () => {
      cancelled = true;
    };
  }, [selected?.key, selected?.status]);

  const liveOrFetchedDiff = (selected ? runDiffsByKey[selected.key] : "") || detailDiff;

  const filterChips: Array<{ id: RunFilterKind; label: string; count: number }> = [
    { id: "all", label: "All", count: allRuns.length },
    { id: "active", label: "Active", count: allRuns.filter((r) => r.active).length },
    { id: "missions", label: "Missions", count: missions.length },
    { id: "plans", label: "Goal Plans", count: goalPlans.length },
    { id: "analytics", label: "Analytics", count: 0 },
    { id: "teams", label: "Teams & Swarm", count: teamRuns.length },
    { id: "subagents", label: "Subagents", count: subagents.length },
    { id: "project_runs", label: "Projects", count: projectRuns.length },
    { id: "shell_jobs", label: "Shell", count: shellJobs.length },
    { id: "worker_jobs", label: "Worker", count: workerJobs.length },
    { id: "rsi_runs", label: "RSI", count: rsiRuns.length },
  ];

  const handleRsiDecision = async (runId: string | number, decision: "merge" | "reject") => {
    setActionBusy(decision);
    setActionMsg(null);
    try {
      const res = decision === "merge" ? await api.mergeRsiRun(runId) : await api.rejectRsiRun(runId);
      setActionMsg(res.ok ? `Run #${runId} ${decision === "merge" ? "merged" : "rejected"}.` : res.error || "Action failed");
      await refreshRuns();
    } catch (err) {
      setActionMsg(err instanceof Error ? err.message : "Action failed");
    } finally {
      setActionBusy(null);
    }
  };

  const renderKindIcon = (kind: UnifiedRun["kind"]) => {
    if (kind === "subagent") return <Bot className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
    if (kind === "project") return <FolderCode className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />;
    if (kind === "shell") return <Terminal className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />;
    if (kind === "worker") return <Cpu className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />;
    return <Sparkles className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
  };

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header Toolbar */}
      <div className="px-5 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">Execution Console</h2>
          {(mergeQueue.merging_run_id !== null || mergeQueue.queued_run_ids.length > 0 || mergeQueue.pending_restart) && (
            <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10.5px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
              <GitMerge className="w-3 h-3" />
              {mergeQueue.merging_run_id !== null ? `Merging #${mergeQueue.merging_run_id}` : `${mergeQueue.queued_run_ids.length} queued`}
              {mergeQueue.pending_restart && " • Restart pending"}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex items-center gap-1.5 px-2.5 h-7 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
            <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Filter runs..."
              className="bg-transparent text-xs outline-none w-36"
            />
          </div>
          <button
            type="button"
            onClick={() => setMissionModalOpen(true)}
            className="h-7 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-strong)] text-xs font-medium inline-flex items-center gap-1 hover:bg-[var(--bg-hover)]"
          >
            <Orbit className="w-3.5 h-3.5 text-[var(--accent)]" />
            New Mission
          </button>
          <button
            type="button"
            onClick={() => setLaunchModalOpen(true)}
            className="h-7 px-2.5 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center gap-1 hover:brightness-110 transition"
          >
            <Plus className="w-3.5 h-3.5" />
            Launch Team
          </button>
          <button
            type="button"
            onClick={async () => {
              setRefreshing(true);
              try {
                await Promise.all([refreshRuns(), refreshTeams()]);
                setLastRefreshedAt(Date.now());
              } finally {
                setRefreshing(false);
              }
            }}
            className="h-7 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-xs inline-flex items-center gap-1.5 hover:bg-[var(--bg-hover)]"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      {/* Filter Pills */}
      <div className="px-5 py-2 border-b border-[var(--border-subtle)] flex flex-wrap gap-1.5 shrink-0">
        {filterChips.map((chip) => {
          const active = filter === chip.id;
          return (
            <button
              key={chip.id}
              type="button"
              onClick={() => setFilter(chip.id)}
              className={`px-2.5 py-1 rounded-lg text-[11px] font-medium border transition inline-flex items-center gap-1.5 ${
                active
                  ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              {chip.label}
              <span className="font-mono text-[10px] opacity-75">{chip.count}</span>
            </button>
          );
        })}
      </div>

      {/* Live Status Visualizer Bar */}
      {filter !== "plans" && filter !== "analytics" && filter !== "missions" && filter !== "teams" && (
        <KiriRunsViewLivePanel
          counts={liveCounts}
          activeStatusFilter={statusFilter}
          onSelectStatusFilter={setStatusFilter}
          autoRefreshEnabled={autoRefreshEnabled}
          onToggleAutoRefresh={() => setAutoRefreshEnabled((v) => !v)}
          refreshing={refreshing}
          lastRefreshedAt={lastRefreshedAt}
          intervalMs={AUTO_REFRESH_INTERVAL_MS}
        />
      )}

      {/* Master-Detail Split */}
      {filter === "plans" ? (
        <GoalPlannerPanel />
      ) : filter === "analytics" ? (
        <TelemetryDashboard />
      ) : filter === "missions" ? (
        <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            {missions.length === 0 ? (
              <div className="lg:col-span-2 p-8 rounded-2xl glass-card text-center space-y-3 text-[var(--text-muted)]">
                <Orbit className="w-7 h-7 mx-auto opacity-50" />
                <div>No autonomous missions configured yet.</div>
                <button
                  type="button"
                  onClick={() => setMissionModalOpen(true)}
                  className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
                >
                  <Plus className="w-3.5 h-3.5" /> New Mission
                </button>
              </div>
            ) : (
              missions.map((m) => {
                const isActive = String(m.status).toLowerCase() === "active";
                const running = missionBusyId === String(m.id);
                return (
                  <div key={String(m.id)} className="p-4 rounded-2xl glass-card space-y-2.5">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold text-sm text-[var(--text-primary)]">{m.name}</span>
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-mono uppercase ${
                              isActive
                                ? "bg-[var(--ok)]/15 text-[var(--ok)]"
                                : "bg-[var(--bg-base)] text-[var(--text-muted)]"
                            }`}
                          >
                            {m.status}
                          </span>
                        </div>
                        <p className="text-[11.5px] text-[var(--text-secondary)] mt-0.5">{m.goal}</p>
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        <button
                          type="button"
                          disabled={running}
                          onClick={async () => {
                            setMissionBusyId(String(m.id));
                            try {
                              await api.runMissionNow(m.id);
                              await refreshMissions();
                            } finally {
                              setMissionBusyId(null);
                            }
                          }}
                          className="px-2 py-1 rounded-md bg-[var(--accent-soft)] text-[var(--accent)] font-semibold inline-flex items-center gap-1"
                        >
                          {running ? <Loader2 className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />}
                          Run Now
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            void api
                              .updateMission(m.id, { status: isActive ? "paused" : "active" })
                              .then(() => refreshMissions())
                          }
                          title={isActive ? "Pause mission" : "Resume mission"}
                          className="p-1.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                        >
                          {isActive ? <Pause className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
                        </button>
                        <button
                          type="button"
                          onClick={() => void api.deleteMission(m.id).then(() => refreshMissions())}
                          title="Delete mission"
                          className="p-1.5 rounded-md hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                    <div className="text-[10.5px] font-mono text-[var(--text-muted)]">
                      Runs: {m.run_count ?? 0} • Every {Math.round((m.cadence_s || 1800) / 60)}m
                    </div>
                  </div>
                );
              })
            )}
          </div>

          {missionFindings.length > 0 && (
            <div className="space-y-2">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                Recent Mission Findings ({missionFindings.length})
              </div>
              <div className="space-y-1.5">
                {missionFindings.slice(0, 12).map((f) => (
                  <div
                    key={String(f.id)}
                    className="p-3 rounded-xl glass-card flex items-start justify-between gap-3"
                  >
                    <div className="min-w-0 space-y-0.5">
                      <div className="font-semibold text-[var(--text-primary)]">{f.title}</div>
                      <div className="text-[11.5px] text-[var(--text-secondary)]">{f.summary}</div>
                    </div>
                    <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px] uppercase shrink-0">
                      {f.urgency || "info"}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      ) : filter === "teams" ? (
        <div className="flex-1 flex min-h-0">
          <div className="w-80 lg:w-96 shrink-0 border-r border-[var(--border-subtle)] overflow-y-auto p-2 space-y-1.5 bg-[var(--bg-rail)]">
            {teamRuns.length === 0 ? (
              <div className="p-8 text-center text-xs text-[var(--text-muted)] space-y-3">
                <Users className="w-7 h-7 mx-auto opacity-50" />
                <div>No Multi-Agent Team runs yet.</div>
                <button
                  type="button"
                  onClick={() => setLaunchModalOpen(true)}
                  className="px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
                >
                  <Plus className="w-3.5 h-3.5" /> Launch Team
                </button>
              </div>
            ) : (
              teamRuns.map((t) => {
                const rid = String(t.run_id ?? t.id ?? "");
                const activeSel = String(selectedTeam?.run_id ?? selectedTeam?.id ?? "") === rid;
                return (
                  <button
                    key={rid}
                    type="button"
                    onClick={() => setSelectedTeamId(rid)}
                    className={`w-full p-3 rounded-xl text-left transition space-y-1 ${
                      activeSel
                        ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                        : "hover:bg-[var(--bg-hover)]"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-[var(--text-primary)] truncate">
                        <Users className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
                        {t.mode}
                      </span>
                      <span className="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
                        {t.status}
                      </span>
                    </div>
                    <div className="text-[11.5px] text-[var(--text-secondary)] line-clamp-2">{t.goal}</div>
                    <div className="text-[10px] font-mono text-[var(--text-muted)]">
                      {(t.members || []).length} specialists
                    </div>
                  </button>
                );
              })
            )}
          </div>

          <div className="flex-1 flex flex-col min-w-0 bg-[var(--bg-base)] overflow-y-auto p-5 space-y-5">
            {!selectedTeam ? (
              <div className="h-full flex items-center justify-center text-xs text-[var(--text-muted)]">
                Select or launch a Multi-Agent Team to monitor live specialists and Team Board messages.
              </div>
            ) : (
              <>
                <div className="flex items-start justify-between gap-3 pb-3 border-b border-[var(--border-subtle)]">
                  <div className="space-y-1 min-w-0">
                    <div className="flex items-center gap-2">
                      <h3 className="text-sm font-semibold text-[var(--text-primary)]">{selectedTeam.goal}</h3>
                      <span className="px-2 py-0.5 rounded-full text-[10.5px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
                        {selectedTeam.mode} • {selectedTeam.status}
                      </span>
                    </div>
                    {selectedTeam.workspace_path && (
                      <div className="text-[11px] font-mono text-[var(--text-muted)]">{selectedTeam.workspace_path}</div>
                    )}
                  </div>
                  {(selectedTeam.status === "running" || selectedTeam.status === "queued") && (
                    <button
                      type="button"
                      onClick={() =>
                        void api
                          .cancelTeam(String(selectedTeam.run_id ?? selectedTeam.id))
                          .then(() => refreshTeams())
                      }
                      className="px-2.5 py-1 rounded-lg bg-[var(--danger)]/15 text-[var(--danger)] text-xs font-medium inline-flex items-center gap-1"
                    >
                      <StopCircle className="w-3.5 h-3.5" /> Cancel Team
                    </button>
                  )}
                </div>

                {/* Specialist Status Cards */}
                <div className="space-y-2">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                    Specialists ({(selectedTeam.members || []).length})
                  </div>
                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-2.5">
                    {(selectedTeam.members || []).map((m, i) => (
                      <div key={m.name || i} className="p-3 rounded-xl glass-card space-y-1.5 text-xs">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold text-[var(--text-primary)]">{m.name || m.role}</span>
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--bg-base)] border border-[var(--border-subtle)]">
                            {m.status}
                          </span>
                        </div>
                        <div className="text-[11px] text-[var(--text-secondary)]">{m.summary || "Working..."}</div>
                        {(m.diff_stat || (m.changed_files && m.changed_files.length > 0)) && (
                          <div className="pt-1 flex flex-wrap gap-1 text-[10px] font-mono text-[var(--accent-2)]">
                            <GitBranch className="w-3 h-3 shrink-0" />
                            <span>{m.diff_stat || `${m.changed_files?.length} files changed`}</span>
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>

                {/* Shared Team Board */}
                <div className="space-y-2">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)] inline-flex items-center gap-1.5">
                    <MessageSquare className="w-3.5 h-3.5" />
                    Shared Team Board ({teamBoard.length})
                  </div>
                  <div className="space-y-2">
                    {teamBoard.length === 0 ? (
                      <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">
                        No board posts yet.
                      </div>
                    ) : (
                      teamBoard.map((post, idx) => (
                        <div key={post.seq ?? idx} className="p-3 rounded-xl glass-card space-y-1 text-xs">
                          <div className="flex items-center justify-between text-[10.5px] font-mono text-[var(--accent)]">
                            <span>@{post.member_name || post.sender || post.role || "agent"}</span>
                            {post.seq !== undefined && <span className="text-[var(--text-muted)]">#{post.seq}</span>}
                          </div>
                          <div className="text-[var(--text-primary)] whitespace-pre-wrap">
                            {post.text || post.content || ""}
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                </div>

                {selectedTeam.final_summary && (
                  <div className="p-4 rounded-xl glass-card space-y-2">
                    <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--ok)]">
                      Synthesized Deliverable
                    </div>
                    <MarkdownRenderer content={selectedTeam.final_summary} />
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      ) : (
      <div className="flex-1 flex min-h-0">
        {/* Left List */}
        <div className="w-80 lg:w-96 shrink-0 border-r border-[var(--border-subtle)] overflow-y-auto p-2 space-y-1 bg-[var(--bg-rail)]">
          {filtered.length === 0 ? (
            <div className="p-8 text-center text-xs text-[var(--text-muted)]">
              No runs match this filter.
            </div>
          ) : (
            filtered.map((r) => {
              const activeSel = selected?.key === r.key;
              return (
                <button
                  key={r.key}
                  type="button"
                  data-run-id={r.key}
                  data-run-status={r.status}
                  onClick={() => setSelectedKey(r.key)}
                  className={`w-full p-2.5 rounded-xl text-left border transition space-y-1 ${
                    activeSel
                      ? "bg-[var(--bg-panel)] border-[var(--border-strong)] shadow-sm"
                      : "border-transparent hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      {renderKindIcon(r.kind)}
                      <span className="text-xs font-medium text-[var(--text-primary)] truncate font-mono">
                        {r.title}
                      </span>
                      <RsiBundleBadge bundle={r.bundle} />
                    </div>
                    <RunStatusBadge status={r.status} active={r.active} isError={r.isError} size="sm" />
                  </div>
                  <RsiBundleInlinePills bundle={r.bundle} />
                  {r.subtitle && (
                    <div className="text-[11px] text-[var(--text-secondary)] truncate pl-5">
                      {r.subtitle}
                    </div>
                  )}
                </button>
              );
            })
          )}
        </div>

        {/* Right Detail Inspector */}
        <div className="flex-1 flex flex-col min-w-0 bg-[var(--bg-base)]">
          {!selected ? (
            <div className="flex-1 flex items-center justify-center text-xs text-[var(--text-muted)]">
              Select a run to inspect live logs, markdown output, and diffs.
            </div>
          ) : (
            <>
              <div className="px-5 py-3 border-b border-[var(--border-subtle)] flex flex-wrap items-center justify-between gap-2 shrink-0 bg-[var(--bg-elevated)]">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    {renderKindIcon(selected.kind)}
                    <h3 className="text-sm font-semibold font-mono truncate">{selected.title}</h3>
                    <RsiBundleBadge bundle={selected.bundle} />
                    <RunStatusBadge
                      status={selected.status}
                      active={selected.active}
                      isError={selected.isError}
                      size="md"
                    />
                  </div>
                  {selected.diffStat && (
                    <div className="text-[11px] font-mono text-[var(--text-muted)] mt-0.5">{selected.diffStat}</div>
                  )}
                </div>

                <div className="flex items-center gap-1.5 shrink-0">
                  {(selected.kind === "project" || selected.kind === "rsi") && (
                    <div className="flex p-0.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] mr-1">
                      <button
                        type="button"
                        onClick={() => setDetailTab("output")}
                        className={`px-2 py-0.5 rounded text-[11px] font-medium ${detailTab === "output" ? "bg-[var(--bg-elevated)] text-[var(--text-primary)]" : "text-[var(--text-muted)]"}`}
                      >
                        Output
                      </button>
                      <button
                        type="button"
                        onClick={() => setDetailTab("diff")}
                        className={`px-2 py-0.5 rounded text-[11px] font-medium inline-flex items-center gap-1 ${detailTab === "diff" ? "bg-[var(--bg-elevated)] text-[var(--text-primary)]" : "text-[var(--text-muted)]"}`}
                      >
                        <FileDiff className="w-3 h-3" /> Diff
                      </button>
                    </div>
                  )}

                  {selected.kind === "rsi" && String(selected.status).toLowerCase() === "ready_to_merge" && (
                    <>
                      <button
                        type="button"
                        disabled={Boolean(actionBusy)}
                        onClick={() => void handleRsiDecision(selected.rawId, "merge")}
                        className="px-2.5 py-1 rounded-lg bg-[var(--ok)] text-slate-950 text-xs font-semibold hover:opacity-90 disabled:opacity-50"
                      >
                        {actionBusy === "merge" ? "Merging..." : "Merge"}
                      </button>
                      <button
                        type="button"
                        disabled={Boolean(actionBusy)}
                        onClick={() => void handleRsiDecision(selected.rawId, "reject")}
                        className="px-2.5 py-1 rounded-lg bg-[var(--danger)]/15 text-[var(--danger)] text-xs font-medium hover:bg-[var(--danger)]/25 disabled:opacity-50"
                      >
                        Reject
                      </button>
                    </>
                  )}

                  {selected.active && (
                    <button
                      type="button"
                      onClick={() => void cancelRun(selected.key)}
                      className="px-2.5 py-1 rounded-lg bg-[var(--danger)]/15 text-[var(--danger)] text-xs font-semibold inline-flex items-center gap-1 hover:bg-[var(--danger)]/25"
                    >
                      <StopCircle className="w-3.5 h-3.5" />
                      {selected.kind === "shell" ? "Kill" : "Cancel"}
                    </button>
                  )}
                </div>
              </div>

              {actionMsg && (
                <div className="mx-5 mt-3 px-3 py-2 rounded-lg bg-[var(--accent-soft)] text-xs text-[var(--text-primary)]">
                  {actionMsg}
                </div>
              )}

              <div className="flex-1 overflow-y-auto p-5 select-text space-y-4">
                {detailTab === "diff" && (selected.kind === "project" || selected.kind === "rsi") ? (
                  liveOrFetchedDiff ? (
                    <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--code-bg)] overflow-hidden">
                      <DiffLinesView diffText={liveOrFetchedDiff} />
                    </div>
                  ) : (
                    <div className="text-xs text-[var(--text-muted)]">No diff patch available for this run yet.</div>
                  )
                ) : selected.kind === "subagent" && selected.output ? (
                  <div className="space-y-3">
                    {selected.branchName && (
                      <div className="text-[11px] font-mono text-[var(--accent-2)]">
                        Worktree Branch: {selected.branchName}
                      </div>
                    )}
                    <MarkdownRenderer content={selected.output} />
                  </div>
                ) : (
                  <>
                    <RsiBundleRatchetCard bundle={selected.bundle} />
                    {selected.failureAnalysis ? (
                      <RsiFailureDiagnosisCard diagnosis={selected.failureAnalysis} />
                    ) : (
                      selected.error && (
                        <pre className="p-3 rounded-xl bg-[var(--danger)]/10 border border-[var(--danger)]/30 font-mono text-xs text-[var(--danger)] whitespace-pre-wrap">
                          {stripAnsi(selected.error)}
                        </pre>
                      )
                    )}
                    <pre className="p-3.5 rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)] font-mono text-xs leading-relaxed text-[var(--code-text)] whitespace-pre-wrap min-h-[180px]">
                      {detailLogs || stripAnsi(selected.output || selected.subtitle || "Waiting for output...")}
                    </pre>
                  </>
                )}
              </div>
            </>
          )}
        </div>
      </div>
      )}

      {/* New Autonomous Mission Modal */}
      {missionModalOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/65 backdrop-blur-xs flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="New Autonomous Mission"
          onClick={() => setMissionModalOpen(false)}
        >
          <div className="w-full max-w-md rounded-2xl glass-modal p-5 space-y-3 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <span className="text-sm font-semibold inline-flex items-center gap-1.5">
                <Orbit className="w-4 h-4 text-[var(--accent)]" />
                New Autonomous Mission
              </span>
              <button type="button" onClick={() => setMissionModalOpen(false)}>
                <X className="w-4 h-4" />
              </button>
            </div>
            <input
              autoFocus
              value={missionName}
              onChange={(e) => setMissionName(e.target.value)}
              placeholder="Mission name (e.g. Nightly Security & Test Watch)"
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
            />
            <textarea
              rows={3}
              value={missionGoal}
              onChange={(e) => setMissionGoal(e.target.value)}
              placeholder="Persistent goal & success criteria..."
              className="w-full p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
            />
            <label className="flex items-center justify-between gap-2">
              <span className="text-[var(--text-secondary)]">Check Cadence (minutes)</span>
              <input
                type="number"
                min={1}
                value={Math.max(1, Math.round(missionCadence / 60))}
                onChange={(e) => setMissionCadence(Math.max(60, Number(e.target.value || 30) * 60))}
                className="w-24 px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none"
              />
            </label>
            <div className="flex justify-end gap-2 pt-1">
              <button type="button" onClick={() => setMissionModalOpen(false)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                disabled={!missionName.trim() || !missionGoal.trim()}
                onClick={() => void createNewMission()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40"
              >
                Create Mission
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Launch Multi-Agent Team Modal */}
      {launchModalOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/65 backdrop-blur-xs flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="Launch Multi-Agent Team"
          onClick={() => setLaunchModalOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-2xl glass-modal p-5 space-y-4 text-xs"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <Users className="w-4 h-4 text-[var(--accent)]" />
                Launch Multi-Agent Team
              </div>
              <button type="button" onClick={() => setLaunchModalOpen(false)}>
                <X className="w-4 h-4" />
              </button>
            </div>

            <label className="block space-y-1">
              <span className="text-[var(--text-secondary)] font-medium">Mission Goal</span>
              <textarea
                autoFocus
                rows={3}
                value={teamGoal}
                onChange={(e) => setTeamGoal(e.target.value)}
                placeholder="e.g. Audit authentication flow, implement token refresh tests, and review security edge cases"
                className="w-full p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
              />
            </label>

            <div className="space-y-1.5">
              <span className="text-[var(--text-secondary)] font-medium">Orchestration Mode</span>
              <div className="grid grid-cols-3 gap-2">
                {(
                  [
                    { id: "parallel_swarm", label: "Parallel Swarm", desc: "Concurrent + synthesis" },
                    { id: "pipeline", label: "Pipeline", desc: "Sequential handoffs" },
                    { id: "debate_review", label: "Debate Review", desc: "Build → critique → fix" },
                  ] as const
                ).map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => setTeamMode(m.id)}
                    className={`p-2.5 rounded-xl border text-left transition ${
                      teamMode === m.id
                        ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                        : "border-[var(--border-subtle)] bg-[var(--bg-panel)]"
                    }`}
                  >
                    <div className="font-semibold text-[var(--text-primary)]">{m.label}</div>
                    <div className="text-[10px] text-[var(--text-muted)]">{m.desc}</div>
                  </button>
                ))}
              </div>
            </div>

            <div className="space-y-1.5">
              <span className="text-[var(--text-secondary)] font-medium">Specialist Roles</span>
              <div className="flex flex-wrap gap-1.5">
                {TEAM_ROLES.map((role) => {
                  const active = teamRoles.includes(role);
                  return (
                    <button
                      key={role}
                      type="button"
                      onClick={() => toggleTeamRole(role)}
                      className={`px-2.5 py-1 rounded-full text-[11px] font-medium capitalize border transition ${
                        active
                          ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)]"
                          : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)]"
                      }`}
                    >
                      {role}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setLaunchModalOpen(false)}
                className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={launchingTeam || !teamGoal.trim()}
                onClick={() => void launchTeam()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40 inline-flex items-center gap-1.5"
              >
                {launchingTeam && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                Launch Swarm
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
