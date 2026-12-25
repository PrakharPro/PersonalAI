import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  BarChart3,
  Camera,
  Check,
  Clock,
  Crown,
  Database,
  Eye,
  Globe,
  Hammer,
  HeartPulse,
  History,
  Infinity as InfinityIcon,
  LayoutGrid,
  Loader2,
  Network,
  Orbit,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Scale,
  Shield,
  Smartphone,
  Sparkles,
  Terminal,
  Users,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import { EntityMedallion } from "../components/EntityVisuals";
import { useWorkbenchStore } from "../store";
import type { CommandCenterOverview, ForesightPrediction, MissionFinding, OuroborosOverview, ShadesStatusResponse, StewardStatusResponse, UserTwinStatusResponse } from "../types";

type ActivityCategory = "all" | "self_rag" | "steward" | "memory" | "tool";

interface ActivityFeedItem {
  id: string;
  category: Exclude<ActivityCategory, "all">;
  topic: string;
  title: string;
  summary: string;
  status: string;
  ts: number;
  iso_ts: string;
  source: string;
  details: Record<string, unknown>;
}

interface ActivitySnapshotPayload {
  ok?: boolean;
  events?: ActivityFeedItem[];
  counts?: Record<string, number>;
  self_rag?: Record<string, unknown>;
  brain_stats?: Record<string, number>;
}

const ACTIVITY_CATEGORY_META: Record<
  Exclude<ActivityCategory, "all">,
  { label: string; pill: string; dot: string }
> = {
  self_rag: { label: "Self-RAG", pill: "bg-amber-500/15 text-amber-300 border-amber-400/30", dot: "bg-amber-400" },
  steward: { label: "Steward", pill: "bg-cyan-500/15 text-cyan-300 border-cyan-400/30", dot: "bg-cyan-400" },
  memory: { label: "Memory", pill: "bg-emerald-500/15 text-emerald-300 border-emerald-400/30", dot: "bg-emerald-400" },
  tool: { label: "Tool", pill: "bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/30", dot: "bg-[var(--accent)]" },
};

function formatActivityTime(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "--:--:--";
  try {
    return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return "--:--:--";
  }
}

export function CommandCenterView() {
  const setNav = useWorkbenchStore((s) => s.setNav);
  const setCapabilitiesTab = useWorkbenchStore((s) => s.setCapabilitiesTab);
  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const setCouncilMode = useWorkbenchStore((s) => s.setCouncilMode);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const refreshCheckpoints = useWorkbenchStore((s) => s.refreshCheckpoints);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);

  const [data, setData] = useState<CommandCenterOverview | null>(null);
  const [foresight, setForesight] = useState<ForesightPrediction[]>([]);
  const [vitality, setVitality] = useState<OuroborosOverview | null>(null);
  const [shadesStatus, setShadesStatus] = useState<ShadesStatusResponse | null>(null);
  const [steward, setSteward] = useState<StewardStatusResponse | null>(null);
  const [userTwin, setUserTwin] = useState<UserTwinStatusResponse | null>(null);
  const [stewardBusy, setStewardBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [snapBusy, setSnapBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [activityEvents, setActivityEvents] = useState<ActivityFeedItem[]>([]);
  const [activityFilter, setActivityFilter] = useState<ActivityCategory>("all");
  const [selectedActivityId, setSelectedActivityId] = useState<string | null>(null);
  const [streamState, setStreamState] = useState<"connecting" | "live" | "reconnecting" | "paused">("connecting");
  const [feedPaused, setFeedPaused] = useState(false);
  const [liveSelfRag, setLiveSelfRag] = useState<Record<string, unknown> | null>(null);
  const [brainStats, setBrainStats] = useState<Record<string, number> | null>(null);

  const fetchActivitySnapshot = useCallback(async () => {
    try {
      const res = await fetch("/api/command-center/activity?limit=50");
      if (!res.ok) return;
      const snap = (await res.json()) as ActivitySnapshotPayload;
      if (Array.isArray(snap.events)) setActivityEvents(snap.events);
      if (snap.self_rag && typeof snap.self_rag === "object") setLiveSelfRag(snap.self_rag);
      if (snap.brain_stats && typeof snap.brain_stats === "object") setBrainStats(snap.brain_stats);
    } catch {
      // ignore transient fetch errors
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [res, fRes, vRes, shRes, stRes, utRes] = await Promise.all([
        api.commandCenterOverview(),
        api.celestiaForesight(activeWorkspace, 3).catch(() => ({ predictions: [] })),
        api.ouroborosOverview().catch(() => null),
        api.shadesStatus().catch(() => null),
        api.stewardStatus().catch(() => null),
        api.userTwinStatus().catch(() => null),
        fetchActivitySnapshot(),
      ]);
      setData(res);
      setForesight(fRes.predictions || []);
      setVitality(vRes);
      setShadesStatus(shRes);
      setSteward(stRes?.status ?? null);
      setUserTwin(utRes?.status ?? null);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [activeWorkspace]);

  const actForesight = async (pred: ForesightPrediction, accepted: boolean) => {
    void api
      .celestiaForesightFeedback({ prediction_id: pred.id, action_kind: pred.action_kind, accepted })
      .catch(() => {});
    if (accepted) {
      if (pred.prompt_payload) injectComposerPrompt(pred.prompt_payload);
      else setNav("celestia");
    } else {
      setForesight((prev) => prev.filter((p) => p.id !== pred.id));
    }
  };

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (feedPaused) {
      setStreamState("paused");
      return;
    }
    let closed = false;
    let hasSnapshot = false;
    setStreamState("connecting");
    const es = new EventSource("/api/command-center/activity/stream?limit=50");

    const onSnapshot = (ev: MessageEvent) => {
      if (closed) return;
      try {
        const snap = JSON.parse(String(ev.data || "{}")) as ActivitySnapshotPayload;
        hasSnapshot = true;
        if (Array.isArray(snap.events)) setActivityEvents(snap.events);
        if (snap.self_rag && typeof snap.self_rag === "object") setLiveSelfRag(snap.self_rag);
        if (snap.brain_stats && typeof snap.brain_stats === "object") setBrainStats(snap.brain_stats);
        setStreamState("live");
      } catch {
        // ignore malformed snapshot
      }
    };

    const onActivity = (ev: MessageEvent) => {
      if (closed) return;
      try {
        const item = JSON.parse(String(ev.data || "{}")) as ActivityFeedItem;
        if (!item || !item.id) return;
        setActivityEvents((prev) => {
          const idx = prev.findIndex((p) => p.id === item.id);
          if (idx >= 0) {
            const next = prev.slice();
            next[idx] = item;
            return next.sort((a, b) => b.ts - a.ts).slice(0, 80);
          }
          return [item, ...prev].slice(0, 80);
        });
        setStreamState("live");
      } catch {
        // ignore malformed event
      }
    };

    es.addEventListener("snapshot", onSnapshot as EventListener);
    es.addEventListener("activity", onActivity as EventListener);
    es.onopen = () => {
      if (!closed) setStreamState("live");
    };
    es.onerror = () => {
      if (closed) return;
      setStreamState("reconnecting");
      if (!hasSnapshot) void fetchActivitySnapshot();
    };

    return () => {
      closed = true;
      es.removeEventListener("snapshot", onSnapshot as EventListener);
      es.removeEventListener("activity", onActivity as EventListener);
      es.close();
    };
  }, [feedPaused, fetchActivitySnapshot]);

  const activeMissions = (data?.missions || []).filter((m) => String(m.status).toLowerCase() === "active").length;
  const forgedCount = (data?.forged_tools || []).length;
  const fixesCount = Number(data?.experience_stats?.total_fixes ?? 0);
  const nodesCount = Number(data?.experience_stats?.total_nodes ?? 0);
  const ragChunks = Number(
    liveSelfRag?.chunks ??
      liveSelfRag?.total_chunks ??
      data?.knowledge_status?.chunks ??
      data?.knowledge_status?.total_chunks ??
      data?.knowledge_status?.chunk_count ??
      0
  );
  const ragFiles = Number(
    liveSelfRag?.files ??
      liveSelfRag?.total_files ??
      data?.knowledge_status?.files ??
      data?.knowledge_status?.total_files ??
      data?.knowledge_status?.file_count ??
      0
  );
  const ckptCount = (data?.checkpoints || []).length;
  const findings = data?.findings || [];
  const recentFixes = data?.recent_fixes || [];
  const activityCounts = activityEvents.reduce(
    (acc, ev) => {
      acc.all += 1;
      if (ev.category in acc) acc[ev.category] += 1;
      return acc;
    },
    { all: 0, self_rag: 0, steward: 0, memory: 0, tool: 0 }
  );
  const filteredActivity =
    activityFilter === "all" ? activityEvents : activityEvents.filter((ev) => ev.category === activityFilter);
  const selectedActivity = activityEvents.find((ev) => ev.id === selectedActivityId) || null;
  const selectedChunks = Array.isArray(selectedActivity?.details?.chunks)
    ? (selectedActivity.details.chunks as Array<Record<string, unknown>>)
    : [];

  const createQuickSnapshot = async () => {
    setSnapBusy(true);
    try {
      await api.createCheckpoint({
        workspace: activeWorkspace || undefined,
        label: `Cockpit snapshot ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`,
        source: "command_center",
      });
      await Promise.all([load(), refreshCheckpoints()]);
      setToast("Workspace checkpoint saved.");
      window.setTimeout(() => setToast(null), 2200);
    } catch (e) {
      setToast(e instanceof Error ? e.message : "Snapshot failed");
    } finally {
      setSnapBusy(false);
    }
  };

  const ackFinding = async (f: MissionFinding) => {
    await api.ackMissionFinding(f.id).catch(() => {});
    await load();
  };

  const flashToast = (msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(null), 2400);
  };

  const runStewardSweep = async () => {
    setStewardBusy(true);
    try {
      const res = await api.stewardSweep({ kind: "all", workspace_path: activeWorkspace || undefined, force: true });
      if (res.status) setSteward(res.status);
      flashToast("Steward sweep completed on Key-2.");
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Steward sweep failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const toggleStewardFlag = async (
    key:
      | "enabled"
      | "auto_quarantine_temp"
      | "auto_reap_orphans"
      | "ghost_shift_enabled"
      | "visual_struggle_enabled"
      | "auto_apply_verified_patches"
  ) => {
    if (!steward) return;
    try {
      const res = await api.stewardConfigure({ [key]: !Boolean(steward.config[key]) });
      setSteward(res.status);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Update failed");
    }
  };

  const actUserTwinRule = async (action: "pin" | "unpin" | "forget", id: string) => {
    try {
      const res = await api.userTwinManage({ action, id });
      setUserTwin(res.status);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "User Twin update failed");
    }
  };

  const resolveStewardProposal = async (id: string, approve: boolean) => {
    setStewardBusy(true);
    try {
      if (approve) await api.stewardApproveProposal(id);
      else await api.stewardDismissProposal(id);
      const st = await api.stewardStatus();
      setSteward(st.status);
      flashToast(approve ? "Proposal applied." : "Proposal dismissed (threshold raised).");
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Action failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const undoStewardAction = async (id: string) => {
    setStewardBusy(true);
    try {
      const res = await api.stewardUndoAction(id);
      const st = await api.stewardStatus();
      setSteward(st.status);
      flashToast(`Restored ${(res.restored || []).length} file(s).`);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Undo failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const ackStewardHandover = async (resumePrompt?: string) => {
    await api.stewardAckHandover().catch(() => {});
    const st = await api.stewardStatus().catch(() => null);
    if (st) setSteward(st.status);
    if (resumePrompt) injectComposerPrompt(resumePrompt);
  };

  const openFindingArtifact = (f: MissionFinding) => {
    setNav("chat");
    openArtifact(
      {
        id: `finding:${f.id}`,
        kind: f.artifact_html ? "html" : "markdown",
        title: f.title,
        language: f.artifact_html ? "html" : "markdown",
        file_path: "",
        content: f.artifact_html || `# ${f.title}\n\n${f.summary}`,
      },
      "preview"
    );
  };

  const kpis = [
    {
      label: "Active Missions",
      value: activeMissions,
      sub: `${(data?.missions || []).length} total`,
      icon: Orbit,
      accent: "text-[var(--accent)]",
      onClick: () => setNav("runs"),
    },
    {
      label: "Forged Tools",
      value: forgedCount,
      sub: "Hot-loaded live",
      icon: Hammer,
      accent: "text-[var(--accent-2)]",
      onClick: () => {
        setCapabilitiesTab("forge");
        setNav("capabilities");
      },
    },
    {
      label: "Fixes & Graph",
      value: `${fixesCount} / ${nodesCount}`,
      sub: "Fixes • Entities",
      icon: Network,
      accent: "text-[var(--ok)]",
      onClick: () => setNav("memory"),
    },
    {
      label: "RAG Chunks",
      value: ragChunks,
      sub: `${ragFiles} files`,
      icon: Database,
      accent: "text-[var(--warn)]",
      onClick: () => setNav("memory"),
    },
    {
      label: "Checkpoints",
      value: ckptCount,
      sub: "Time-travel ready",
      icon: History,
      accent: "text-[var(--accent)]",
      onClick: () => void createQuickSnapshot(),
    },
  ];

  const superpowers = [
    {
      title: "Deep Research",
      desc: "Multi-query web research with cited interactive HTML report in Canvas.",
      icon: Globe,
      onClick: () => injectComposerPrompt("Run deep research on: "),
    },
    {
      title: "Multi-Agent Team",
      desc: "Orchestrate Architect, Coder, Reviewer & Tester specialists in parallel.",
      icon: Users,
      onClick: () => setNav("runs"),
    },
    {
      title: "Multi-Model Council",
      desc: "3-seat parallel deliberation, adversarial critique & Decision Matrix.",
      icon: Scale,
      onClick: () => {
        setCouncilMode(true);
        setNav("chat");
      },
    },
    {
      title: "New Autonomous Mission",
      desc: "Persistent background goal with evolving scratchpad & findings feed.",
      icon: Orbit,
      onClick: () => setNav("runs"),
    },
    {
      title: "Forge New Tool",
      desc: "Write, self-test, and hot-load permanent Python tools live.",
      icon: Wrench,
      onClick: () => {
        setCapabilitiesTab("forge");
        setNav("capabilities");
      },
    },
    {
      title: "Snapshot Workspace",
      desc: "Capture an instant content-addressed checkpoint for 1-click rollback.",
      icon: Camera,
      onClick: () => void createQuickSnapshot(),
    },
    {
      title: "App Studio",
      desc: "Launch persistent interactive Mini-Apps built by Kiri with saved state.",
      icon: LayoutGrid,
      onClick: () => {
        setCapabilitiesTab("apps");
        setNav("capabilities");
      },
    },
    {
      title: "Photographic Recall",
      desc: "Search past windows, browser tabs, terminal logs, and clipboard vault.",
      icon: Clock,
      onClick: () => setNav("memory"),
    },
    {
      title: "Goal Planner & Analytics",
      desc: "Decompose milestone DAG plans and track LLM cost, TTFT & cache hit rate.",
      icon: BarChart3,
      onClick: () => setNav("runs"),
    },
    {
      title: "Phone / Remote Bridge",
      desc: "Scan LAN QR code for Kiri Mobile PWA or pair Telegram & Discord alerts.",
      icon: Smartphone,
      onClick: () => openSettingsModal("remote"),
    },
  ];

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header */}
      <div className="px-6 py-3.5 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-2.5">
          <Sparkles className="w-4 h-4 text-[var(--accent)]" />
          <h2 className="text-sm font-semibold tracking-tight text-[var(--text-primary)]">
            Kiri APEX Command Center
          </h2>
          <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
            LIVE COCKPIT
          </span>
        </div>
        <div className="flex items-center gap-2">
          {toast && (
            <span className="px-2.5 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] text-[11px] font-medium">
              {toast}
            </span>
          )}
          <button
            type="button"
            onClick={() => void load()}
            className="h-7 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-xs inline-flex items-center gap-1.5"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-6 space-y-6">
        {/* Live Intelligence KPI Strip */}
        <section aria-label="Live Intelligence KPIs" className="grid grid-cols-2 md:grid-cols-5 gap-3">
          {kpis.map((k) => {
            const Icon = k.icon;
            return (
              <button
                key={k.label}
                type="button"
                onClick={k.onClick}
                className="p-4 rounded-2xl glass-card hover:border-[var(--accent)]/50 text-left transition space-y-2"
              >
                <div className="flex items-center justify-between text-[11px] text-[var(--text-muted)]">
                  <span>{k.label}</span>
                  <Icon className={`w-4 h-4 ${k.accent}`} />
                </div>
                <div className="text-2xl font-bold font-mono tracking-tight text-[var(--text-primary)]">
                  {k.value}
                </div>
                <div className="text-[10.5px] text-[var(--text-secondary)]">{k.sub}</div>
              </button>
            );
          })}
        </section>

        {/* Live Self-RAG & Activity Feed (Event-Driven SSE) */}
        <section
          aria-label="Live Self-RAG and Activity Feed"
          className="p-4 rounded-2xl glass-card border-[var(--accent)]/25 space-y-3 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className={`w-2 h-2 rounded-full ${
                  streamState === "live"
                    ? "bg-emerald-400 animate-pulse"
                    : streamState === "reconnecting"
                    ? "bg-amber-400 animate-pulse"
                    : "bg-[var(--text-muted)]"
                }`}
              />
              <Activity className="w-4 h-4 text-[var(--accent)]" />
              <span className="font-semibold text-[var(--text-primary)]">Live Self-RAG &amp; Activity Feed</span>
              <span
                className={`px-2 py-0.5 rounded-full text-[10px] font-mono border ${
                  streamState === "live"
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"
                    : streamState === "reconnecting"
                    ? "bg-amber-500/15 text-amber-300 border-amber-400/30"
                    : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                }`}
              >
                {streamState === "live"
                  ? "LIVE SSE"
                  : streamState === "reconnecting"
                  ? "RECONNECTING"
                  : streamState === "paused"
                  ? "PAUSED"
                  : "CONNECTING"}
              </span>
              <span className="font-mono text-[10.5px] text-[var(--text-muted)]">
                RAG {ragChunks} chunks • {ragFiles} files
                {typeof brainStats?.tool_calls_executed === "number"
                  ? ` • Tools: ${brainStats.tool_calls_executed}`
                  : ""}
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setFeedPaused((p) => !p)}
                className="px-2.5 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[10.5px] font-medium inline-flex items-center gap-1"
              >
                {feedPaused ? <Play className="w-3 h-3" /> : <Pause className="w-3 h-3" />}
                {feedPaused ? "Resume" : "Pause"}
              </button>
              <button
                type="button"
                onClick={() => void fetchActivitySnapshot()}
                className="px-2.5 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[10.5px] font-medium inline-flex items-center gap-1"
              >
                <RefreshCw className="w-3 h-3" />
                Sync
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                ["all", "All"],
                ["self_rag", "Self-RAG"],
                ["steward", "Steward"],
                ["memory", "Memory"],
                ["tool", "Tools"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setActivityFilter(key)}
                className={`px-2.5 py-1 rounded-lg text-[10.5px] font-medium border transition ${
                  activityFilter === key
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/40"
                    : "bg-[var(--bg-base)] text-[var(--text-muted)] border-[var(--border-subtle)] hover:text-[var(--text-primary)]"
                }`}
              >
                {label} <span className="font-mono opacity-80">({activityCounts[key]})</span>
              </button>
            ))}
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-5 gap-3">
            <div className="lg:col-span-3 max-h-80 overflow-y-auto space-y-1.5 pr-1">
              {filteredActivity.length === 0 ? (
                <div className="p-6 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-center text-[11px] text-[var(--text-muted)]">
                  No activity events in this view yet. Self-RAG retrievals, steward actions, memory writes, and tool calls stream here live.
                </div>
              ) : (
                filteredActivity.map((ev) => {
                  const meta = ACTIVITY_CATEGORY_META[ev.category] || ACTIVITY_CATEGORY_META.tool;
                  const active = ev.id === selectedActivityId;
                  const statusCls =
                    ev.status === "error"
                      ? "bg-[var(--danger)]"
                      : ev.status === "running" || ev.status === "pending"
                      ? "bg-amber-400"
                      : "bg-emerald-400";
                  return (
                    <button
                      key={ev.id}
                      type="button"
                      onClick={() => setSelectedActivityId(ev.id)}
                      className={`w-full p-2.5 rounded-xl border text-left transition space-y-1 ${
                        active
                          ? "bg-[var(--accent-soft)]/50 border-[var(--accent)]/60"
                          : "bg-[var(--bg-base)] border-[var(--border-subtle)] hover:border-[var(--accent)]/40"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${statusCls}`} />
                          <span className={`px-1.5 py-0 rounded border text-[9.5px] font-mono shrink-0 ${meta.pill}`}>
                            {meta.label}
                          </span>
                          <span className="font-semibold text-[var(--text-primary)] truncate">{ev.title}</span>
                        </div>
                        <span className="font-mono text-[10px] text-[var(--text-muted)] shrink-0">
                          {formatActivityTime(ev.ts)}
                        </span>
                      </div>
                      <div className="text-[11px] text-[var(--text-secondary)] truncate">{ev.summary}</div>
                    </button>
                  );
                })
              )}
            </div>

            <div className="lg:col-span-2 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] p-3 max-h-80 overflow-y-auto space-y-2.5">
              {!selectedActivity ? (
                <div className="h-full min-h-[12rem] flex flex-col items-center justify-center text-center text-[11px] text-[var(--text-muted)] gap-1.5 px-3">
                  <Terminal className="w-4 h-4 opacity-60" />
                  <span>Click any activity entry to inspect its Self-RAG chunks, metadata, and JSON payload.</span>
                </div>
              ) : (
                <>
                  <div className="flex items-start justify-between gap-2">
                    <div className="space-y-1 min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={`px-1.5 py-0 rounded border text-[9.5px] font-mono ${
                            (ACTIVITY_CATEGORY_META[selectedActivity.category] || ACTIVITY_CATEGORY_META.tool).pill
                          }`}
                        >
                          {(ACTIVITY_CATEGORY_META[selectedActivity.category] || ACTIVITY_CATEGORY_META.tool).label}
                        </span>
                        <span className="px-1.5 py-0 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[9.5px] font-mono uppercase text-[var(--text-secondary)]">
                          {selectedActivity.status}
                        </span>
                      </div>
                      <div className="font-semibold text-[var(--text-primary)] break-words">
                        {selectedActivity.title}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => setSelectedActivityId(null)}
                      title="Close detail"
                      className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] shrink-0"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>

                  <div className="text-[10px] font-mono text-[var(--text-muted)] flex flex-wrap gap-x-2 gap-y-0.5">
                    <span>{selectedActivity.topic}</span>
                    <span>•</span>
                    <span>{selectedActivity.source}</span>
                    <span>•</span>
                    <span>{selectedActivity.iso_ts}</span>
                  </div>

                  <p className="text-[11px] text-[var(--text-secondary)] leading-relaxed break-words">
                    {selectedActivity.summary}
                  </p>

                  {selectedChunks.length > 0 && (
                    <div className="space-y-1.5 pt-1 border-t border-[var(--border-subtle)]">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-amber-300">
                        Retrieved Chunks ({selectedChunks.length})
                      </div>
                      {selectedChunks.map((ch, idx) => {
                        const fp = String(ch.file_path || "");
                        const sl = ch.start_line ?? 1;
                        const el = ch.end_line ?? sl;
                        const sym = String(ch.symbol || "");
                        const score = typeof ch.score === "number" ? ch.score.toFixed(3) : "";
                        const snippet = String(ch.snippet || ch.content || "").slice(0, 260);
                        return (
                          <div
                            key={`${fp}:${String(sl)}:${idx}`}
                            className="p-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] space-y-1"
                          >
                            <div className="flex items-center justify-between gap-2 font-mono text-[9.5px]">
                              <span className="text-amber-200 truncate" title={fp}>
                                {fp.split(/[\\/]/).pop() || fp}:{String(sl)}-{String(el)}
                                {sym ? ` (${sym})` : ""}
                              </span>
                              {score && <span className="text-[var(--text-muted)] shrink-0">{score}</span>}
                            </div>
                            {snippet && (
                              <pre className="text-[9.5px] font-mono text-[var(--text-secondary)] whitespace-pre-wrap break-words max-h-20 overflow-hidden">
                                {snippet}
                              </pre>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  <div className="space-y-1 pt-1 border-t border-[var(--border-subtle)]">
                    <div className="text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      Payload Details
                    </div>
                    <pre className="p-2 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] text-[var(--text-secondary)] max-h-44 whitespace-pre-wrap break-words">
                      {JSON.stringify(selectedActivity.details, null, 2)}
                    </pre>
                  </div>
                </>
              )}
            </div>
          </div>
        </section>

        {/* Throne of Celestia — Five Shades Strip (v11) */}
        {shadesStatus && (
          <section
            aria-label="Throne of Celestia Five Shades Strip"
            className="p-4 rounded-2xl border border-amber-500/30 bg-[#0b0c12] flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex items-center gap-3">
              <EntityMedallion entityId="heavenly_principles" size="md" mood="sovereign_pride" />
              <div>
                <div className="text-xs font-bold text-amber-300">Throne of Celestia — Six Shades</div>
                <div className="text-[10.5px] text-[var(--text-muted)]">
                  Auto-Tribunal {shadesStatus.auto_tribunal ? "ON" : "OFF"} • {shadesStatus.edicts?.length ?? 0} edicts • Soft Caps via Gremory
                </div>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {["reason", "space", "time", "life", "death", "economy"].map((sid) => {
                const sh = shadesStatus.shades?.[sid];
                if (!sh) return null;
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => openCelestiaTab("throne", sid)}
                    className="px-2.5 py-1.5 rounded-xl bg-white/[0.03] hover:bg-white/[0.08] border border-white/10 inline-flex items-center gap-2 text-left transition"
                  >
                    <EntityMedallion entityId={sid} size="sm" status={sh.status} mood={sh.mood_state} />
                    <div className="text-[10px] leading-tight">
                      <div className="font-semibold" style={{ color: sh.accent }}>{sh.name}</div>
                      <div className="text-[var(--text-muted)]">{sh.status} • {sh.merit_score}</div>
                    </div>
                  </button>
                );
              })}
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => openCelestiaTab("throne")}
                className="px-2.5 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/40 text-amber-200 text-[11px] font-medium"
              >
                Open Throne
              </button>
              <button
                type="button"
                onClick={() => openCelestiaTab("conclaves")}
                className="px-2.5 py-1.5 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[11px]"
              >
                Conclaves
              </button>
            </div>
          </section>
        )}

        {/* Self-Sustaining Vitality Strip (Ouroboros v10) */}
        <section
          aria-label="Self-Sustaining Vitality Strip"
          className="px-4 py-3 rounded-2xl glass-card border-emerald-400/25 flex flex-wrap items-center justify-between gap-3 text-xs"
        >
          <div className="flex flex-wrap items-center gap-4">
            <span className="inline-flex items-center gap-1.5 font-semibold text-emerald-300">
              <HeartPulse className="w-4 h-4" />
              Health {Math.round(Number(vitality?.immune?.health_score ?? 100))}/100
            </span>
            <span className="font-mono text-[11px] text-[var(--text-secondary)]">
              Governor: <strong className="capitalize text-[var(--text-primary)]">{String(vitality?.governor?.mode || "balanced").replace("_", " ")}</strong>
            </span>
            <span className="font-mono text-[11px] text-[var(--text-muted)]">
              Cycles: {vitality?.ouroboros?.total_cycles ?? 0} • Sentinel IQ: {Math.round(Number(vitality?.sentinel?.latest?.score ?? 100))}
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() =>
                void api.immuneHealNow().then(() => {
                  setToast("Immune auto-heal complete.");
                  return load();
                })
              }
              className="px-2.5 py-1 rounded-lg bg-emerald-500/15 text-emerald-300 border border-emerald-400/30 font-semibold text-[11px]"
            >
              Heal
            </button>
            <button
              type="button"
              onClick={() => {
                setCelestiaTab("ouroboros");
                setNav("celestia");
              }}
              className="px-2.5 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-semibold text-[11px] inline-flex items-center gap-1"
            >
              <InfinityIcon className="w-3 h-3" />
              Open Ouroboros
            </button>
          </div>
        </section>

        {/* Autonomous Steward — Subconscious Key-2 Cockpit (Phase 1) */}
        {steward && (
          <section
            aria-label="Autonomous Steward Strip"
            className="p-4 rounded-2xl glass-card border-cyan-400/25 space-y-3 text-xs"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <Shield className="w-4 h-4 text-cyan-300" />
                <span className="font-semibold text-[var(--text-primary)]">
                  Autonomous Steward — Subconscious Key-2 Cockpit
                </span>
                <span
                  className={`px-2 py-0.5 rounded-full text-[10px] font-mono ${
                    steward.enabled
                      ? "bg-emerald-500/15 text-emerald-300 border border-emerald-400/30"
                      : "bg-[var(--bg-panel)] text-[var(--text-muted)] border border-[var(--border-subtle)]"
                  }`}
                >
                  {steward.enabled ? "ACTIVE" : "PAUSED"}
                </span>
                <span className="font-mono text-[10.5px] text-[var(--text-muted)]">
                  {steward.rpm_used}/{steward.config.max_rpm} RPM • {Number(steward.stats?.subconscious_calls_today ?? 0)}/{steward.config.daily_call_cap} today • Regime: {steward.current_regime} • Vagus: {steward.vagus_regime || "baseline"}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {(
                  [
                    ["enabled", "Enabled"],
                    ["auto_quarantine_temp", "Auto-Quarantine Temp"],
                    ["auto_reap_orphans", "Auto-Reap Orphans"],
                    ["ghost_shift_enabled", "Ghost Shift"],
                    ["visual_struggle_enabled", "Visual Guard (120B VL)"],
                    ["auto_apply_verified_patches", "Auto-Apply Patches"],
                  ] as const
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => void toggleStewardFlag(key)}
                    className={`px-2 py-1 rounded-lg text-[10.5px] font-medium border transition ${
                      Boolean(steward.config[key])
                        ? "bg-cyan-500/15 text-cyan-200 border-cyan-400/40"
                        : "bg-[var(--bg-base)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                    }`}
                  >
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  disabled={stewardBusy}
                  onClick={() => void runStewardSweep()}
                  className="px-2.5 py-1 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-200 border border-cyan-400/40 text-[11px] font-semibold inline-flex items-center gap-1"
                >
                  {stewardBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />}
                  Run Sweep
                </button>
              </div>
            </div>

            {steward.handover && !steward.handover.acked && (
              <div className="p-3 rounded-xl bg-cyan-500/10 border border-cyan-400/30 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="font-semibold text-cyan-200">
                    Morning / Return Handover — {steward.handover.where_you_left_off}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => void ackStewardHandover(steward.handover?.resume_prompt)}
                      className="px-2 py-0.5 rounded bg-cyan-400/25 hover:bg-cyan-400/35 text-cyan-100 text-[10.5px] font-semibold"
                    >
                      Resume in Chat
                    </button>
                    <button
                      type="button"
                      onClick={() => void ackStewardHandover()}
                      className="px-2 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[var(--text-secondary)] text-[10.5px]"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
                <div className="text-[11px] text-[var(--text-secondary)] leading-relaxed">
                  {steward.handover.ghost_shift_summary}
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Ring-1 Proposals ({steward.pending_proposals.length})
                </div>
                {steward.pending_proposals.length === 0 ? (
                  <div className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] text-[var(--text-muted)]">
                    No pending approvals — system is clean.
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {steward.pending_proposals.slice(0, 5).map((p) => {
                      const diffText = typeof p.payload?.unified_diff === "string" ? p.payload.unified_diff : "";
                      const applyLabel = p.kind === "apply_shadow_patch" ? "Apply Tested Patch" : "Apply";
                      return (
                        <div
                          key={p.id}
                          className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-2"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0 space-y-0.5">
                              <div className="font-semibold text-[var(--text-primary)] truncate">{p.title}</div>
                              <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">{p.summary}</div>
                            </div>
                            <div className="flex items-center gap-1 shrink-0">
                              <button
                                type="button"
                                disabled={stewardBusy}
                                onClick={() => void resolveStewardProposal(p.id, true)}
                                className="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-200 border border-emerald-400/30 text-[10.5px] font-semibold"
                              >
                                {applyLabel}
                              </button>
                              <button
                                type="button"
                                disabled={stewardBusy}
                                onClick={() => void resolveStewardProposal(p.id, false)}
                                className="px-2 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-muted)] text-[10.5px]"
                              >
                                Dismiss
                              </button>
                            </div>
                          </div>
                          {diffText && (
                            <details className="text-[10.5px]">
                              <summary className="cursor-pointer text-cyan-300 font-mono">
                                View verified unified diff
                              </summary>
                              <pre className="mt-1.5 p-2 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] text-emerald-200 max-h-44">
                                {diffText}
                              </pre>
                            </details>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              <div className="space-y-1.5">
                <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Handled For You ({steward.recent_ledger.length})
                </div>
                {steward.recent_ledger.length === 0 ? (
                  <div className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] text-[var(--text-muted)]">
                    Silent Ring-0 actions (crash checkpoints, indexed docs, quarantined junk) will appear here.
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {steward.recent_ledger.slice(0, 6).map((act) => (
                      <div
                        key={act.id}
                        className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-2"
                      >
                        <div className="min-w-0 space-y-0.5">
                          <div className="font-medium text-[var(--text-primary)] flex items-center gap-1.5 truncate">
                            <span className="px-1 py-0 rounded text-[9px] font-mono bg-white/10 text-[var(--text-muted)]">
                              R{act.ring}
                            </span>
                            <span className={act.undone ? "line-through text-[var(--text-muted)]" : ""}>{act.title}</span>
                          </div>
                          <div className="text-[10.5px] text-[var(--text-secondary)] truncate">{act.summary}</div>
                        </div>
                        {act.undoable && !act.undone && (
                          <button
                            type="button"
                            disabled={stewardBusy}
                            onClick={() => void undoStewardAction(act.id)}
                            className="px-2 py-0.5 rounded bg-amber-500/15 text-amber-200 border border-amber-400/30 text-[10.5px] font-semibold inline-flex items-center gap-1 shrink-0"
                          >
                            <RotateCcw className="w-2.5 h-2.5" />
                            Undo
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {userTwin && (
              <div className="pt-2 border-t border-[var(--border-subtle)] space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px]">
                  <span className="font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                    Counterfactual User Twin — Learned Taste &amp; Invariants ({userTwin.rules.length})
                  </span>
                  <span className="font-mono text-[var(--text-secondary)]">
                    First-Shot Survival: {Math.round(Number(userTwin.survival_rate ?? 1) * 100)}% • Patches Verified: {Number(steward.stats?.shadow_patches_verified ?? 0)} • VL Diagnoses: {Number(steward.stats?.visual_diagnoses ?? 0)}
                  </span>
                </div>
                {userTwin.rules.length === 0 ? (
                  <div className="text-[11px] text-[var(--text-muted)]">
                    Passively learns your coding &amp; workflow taste whenever you rewrite Kiri&apos;s edits or correct a turn (guarded by Ronova anti-sycophancy veto).
                  </div>
                ) : (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5">
                    {userTwin.rules.slice(0, 4).map((r) => (
                      <div
                        key={r.id}
                        className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between gap-2"
                      >
                        <span className="text-[11px] text-[var(--text-primary)] truncate" title={r.text}>
                          {r.pinned ? "📌 " : ""}{r.text}
                        </span>
                        <div className="flex items-center gap-1 shrink-0">
                          <button
                            type="button"
                            onClick={() => void actUserTwinRule(r.pinned ? "unpin" : "pin", r.id)}
                            className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] text-[var(--text-secondary)]"
                          >
                            {r.pinned ? "Unpin" : "Pin"}
                          </button>
                          <button
                            type="button"
                            onClick={() => void actUserTwinRule("forget", r.id)}
                            className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] text-[var(--text-muted)]"
                          >
                            Forget
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </section>
        )}

        {/* Celestia Neural Foresight Strip + Cockpit Banner */}
        <section
          aria-label="Celestia Neural Foresight Strip"
          className="p-4 rounded-2xl glass-card border-amber-400/25 space-y-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="inline-flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)]">
              <Eye className="w-4 h-4 text-amber-400" />
              Celestia Neural Foresight
              <span className="px-1.5 py-0.5 rounded-full font-mono text-[10px] bg-amber-500/15 text-amber-300">
                ANTICIPATED NEXT
              </span>
            </div>
            <button
              type="button"
              onClick={() => setNav("celestia")}
              className="px-2.5 py-1 rounded-lg bg-amber-500/15 text-amber-300 border border-amber-400/30 text-[11px] font-semibold inline-flex items-center gap-1 hover:brightness-110"
            >
              <Crown className="w-3 h-3" />
              Open Celestia Cockpit (Ctrl+5)
            </button>
          </div>
          {foresight.length === 0 ? (
            <div className="text-[11.5px] text-[var(--text-secondary)]">
              Launch Celestia Cockpit for Tree-of-Thought reasoning, Evolution Lab, and Red/Blue Adversarial Arena.
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
              {foresight.slice(0, 3).map((pred) => (
                <div
                  key={pred.id}
                  className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex flex-col justify-between gap-2 text-xs"
                >
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)] truncate">{pred.title}</span>
                      <span className="font-mono text-[10px] text-amber-300 shrink-0">
                        {Math.round(pred.confidence * 100)}%
                      </span>
                    </div>
                    <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">{pred.rationale}</div>
                  </div>
                  <div className="flex items-center justify-end gap-1">
                    <button
                      type="button"
                      onClick={() => void actForesight(pred, false)}
                      className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                      title="Dismiss"
                    >
                      <X className="w-3 h-3" />
                    </button>
                    <button
                      type="button"
                      onClick={() => void actForesight(pred, true)}
                      className="px-2 py-0.5 rounded bg-[var(--accent)] text-white text-[10.5px] font-semibold inline-flex items-center gap-1"
                    >
                      <Play className="w-2.5 h-2.5" /> Execute
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* 6 Quick-Launch Superpower Cards */}
        <section className="space-y-2.5">
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Quick-Launch Superpowers
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            {superpowers.map((sp) => {
              const Icon = sp.icon;
              return (
                <button
                  key={sp.title}
                  type="button"
                  disabled={sp.title === "Snapshot Workspace" && snapBusy}
                  onClick={sp.onClick}
                  className="p-4 rounded-2xl glass-card hover:border-[var(--accent)]/60 hover:bg-[var(--bg-hover)] text-left transition group space-y-1.5"
                >
                  <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)] group-hover:text-[var(--accent)] transition">
                    {sp.title === "Snapshot Workspace" && snapBusy ? (
                      <Loader2 className="w-4 h-4 animate-spin text-[var(--accent)]" />
                    ) : (
                      <Icon className="w-4 h-4 text-[var(--accent)] shrink-0" />
                    )}
                    {sp.title}
                  </div>
                  <div className="text-[11.5px] text-[var(--text-secondary)] leading-relaxed">{sp.desc}</div>
                </button>
              );
            })}
          </div>
        </section>

        {/* Autonomous Findings & System Pulse Grid */}
        <section className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          {/* Left 2 cols: Live Autonomous Findings Feed */}
          <div className="lg:col-span-2 p-4 rounded-2xl glass-card space-y-3">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                <Orbit className="w-3.5 h-3.5 text-[var(--accent)]" />
                Autonomous Mission Findings ({findings.length})
              </div>
              <button
                type="button"
                onClick={() => setNav("runs")}
                className="text-[11px] text-[var(--accent)] hover:underline"
              >
                Manage Missions →
              </button>
            </div>

            {findings.length === 0 ? (
              <div className="py-10 text-center text-xs text-[var(--text-muted)]">
                No autonomous findings yet. Launch a background Mission in Runs to continuously monitor repos, docs, or systems.
              </div>
            ) : (
              <div className="space-y-2">
                {findings.slice(0, 8).map((f) => {
                  const urg = String(f.urgency || "info").toLowerCase();
                  const pillCls =
                    urg === "actionable"
                      ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                      : urg === "important"
                      ? "bg-[var(--warn)]/15 text-[var(--warn)]"
                      : "bg-[var(--accent-soft)] text-[var(--accent)]";
                  return (
                    <div
                      key={String(f.id)}
                      className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-3 text-xs"
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className={`px-1.5 py-0.5 rounded text-[10px] font-mono uppercase ${pillCls}`}>
                            {urg}
                          </span>
                          <span className="font-semibold text-[var(--text-primary)]">{f.title}</span>
                        </div>
                        <p className="text-[11.5px] text-[var(--text-secondary)]">{f.summary}</p>
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        <button
                          type="button"
                          onClick={() => openFindingArtifact(f)}
                          className="px-2 py-1 rounded-md bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--accent)] text-[10.5px]"
                        >
                          Open
                        </button>
                        {!f.acknowledged && (
                          <button
                            type="button"
                            onClick={() => void ackFinding(f)}
                            title="Acknowledge finding"
                            className="p-1 rounded-md text-[var(--ok)] hover:bg-[var(--ok)]/15"
                          >
                            <Check className="w-3.5 h-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Right col: System Vitals + Recent Learned Fixes */}
          <div className="space-y-4">
            <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
              <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                <Activity className="w-3.5 h-3.5 text-[var(--ok)]" />
                Workspace &amp; System Pulse
              </div>
              <div className="space-y-1.5 text-[11px] font-mono text-[var(--text-secondary)]">
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Mode</span>
                  <span>{data?.vitals?.trust_mode || "full_auto"}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Active Teams</span>
                  <span>{(data?.active_teams || []).length}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Workflows</span>
                  <span>{(data?.workflows || []).length}</span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-[var(--text-muted)] shrink-0">Workspace</span>
                  <span className="truncate" title={data?.vitals?.workspace || activeWorkspace}>
                    {(data?.vitals?.workspace || activeWorkspace || "default").split(/[\\/]/).filter(Boolean).pop()}
                  </span>
                </div>
              </div>
            </div>

            <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-[var(--text-primary)]">Recent Learned Fixes</span>
                <button
                  type="button"
                  onClick={() => setNav("memory")}
                  className="text-[11px] text-[var(--accent)] hover:underline"
                >
                  Graph →
                </button>
              </div>
              {recentFixes.length === 0 ? (
                <div className="text-[11px] text-[var(--text-muted)]">
                  Fixes distilled from tool fail→retry cycles will appear here automatically.
                </div>
              ) : (
                <div className="space-y-1.5">
                  {recentFixes.slice(0, 4).map((fix) => (
                    <div
                      key={fix.id}
                      className="p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-0.5"
                    >
                      <div className="font-mono text-[10.5px] text-[var(--warn)] truncate">
                        {fix.error_signature}
                      </div>
                      <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">
                        {fix.winning_fix}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
