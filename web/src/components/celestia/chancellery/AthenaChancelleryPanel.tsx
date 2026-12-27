import { useEffect, useState } from "react";
import {
  ArrowRight,
  Gavel,
  MessageSquare,
  Pause,
  Play,
  Plus,
  ShieldAlert,
  ShieldCheck,
  X,
} from "lucide-react";
import { api } from "../../../api";
import { useWorkbenchStore } from "../../../store";
import type { AthenaStatusSnapshot } from "../../../types";
import { EntitySigil } from "../../EntityVisuals";
import { RsiFailureDiagnosisCard } from "../../RsiFailureDiagnosisCard";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import { StatusChip, type CelestiaTone } from "../CelestiaPrimitives";
import { AthenaHealthAndReviews } from "./AthenaHealthAndReviews";
import { AthenaSummitViewer } from "./AthenaSummitViewer";

type ChancellerySubTab = "queue" | "summits" | "health";

const TRACK_BADGE: Record<string, { label: string; tone: CelestiaTone }> = {
  cognitive_intelligence: { label: "COGNITION", tone: "iris" },
  new_instruments: { label: "INSTRUMENT", tone: "cyan" },
  synaptogenesis: { label: "SYNAPSE", tone: "gold" },
  feature: { label: "FEATURE", tone: "cyan" },
  iq_gauntlet: { label: "IQ GAUNTLET", tone: "ok" },
  wiring_polish: { label: "WIRING", tone: "gold" },
  monolith_split: { label: "SPLIT", tone: "iris" },
};

export function AthenaChancelleryPanel({
  compact = false,
  onNotice,
}: {
  compact?: boolean;
  onNotice: (msg: string) => void;
}) {
  const data = useWorkbenchStore((s) => s.ouroborosOverview);
  const refreshOuroboros = useWorkbenchStore((s) => s.refreshOuroboros);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);

  const [localAthena, setLocalAthena] = useState<AthenaStatusSnapshot | null>(null);
  const [subTab, setSubTab] = useState<ChancellerySubTab>("queue");
  const [directiveDraft, setDirectiveDraft] = useState("");
  const [refreshingHealth, setRefreshingHealth] = useState(false);
  const [togglingLoop, setTogglingLoop] = useState(false);
  const [expandedRunId, setExpandedRunId] = useState<number | null>(null);

  const athena: AthenaStatusSnapshot | null = localAthena || data?.darwinian?.athena || (data?.darwinian?.conveyor as AthenaStatusSnapshot | undefined) || null;

  useEffect(() => {
    if (data?.darwinian?.athena) {
      setLocalAthena(data.darwinian.athena);
    } else {
      api
        .athenaStatus()
        .then((res) => {
          if (res.athena) setLocalAthena(res.athena);
        })
        .catch(() => {});
    }
  }, [data?.darwinian?.athena]);

  const active = Boolean(athena?.auto_drain_active);
  const maxSlots = athena?.max_slots ?? athena?.max_parallel_per_wave ?? 4;
  const activeSlots = athena?.active_slots ?? athena?.in_progress_count ?? 0;
  const openCount = athena?.open_count ?? data?.darwinian?.open_backlog_count ?? 0;
  const highWm = athena?.high_watermark ?? 10;
  const pileItems = athena?.pile_items || [];
  const recentRsiRuns = data?.darwinian?.recent_rsi_runs || [];
  const recentArena = data?.darwinian?.recent_arena || [];
  const ragChunks = data?.darwinian?.rag_chunks ?? 0;
  const ragFiles = data?.darwinian?.rag_files ?? 0;
  const autoMergeRsi = data?.darwinian?.auto_merge_verified_rsi ?? true;

  const patchConfig = async (patch: Parameters<typeof api.athenaConfig>[0], msg: string) => {
    setTogglingLoop(true);
    try {
      const res = await api.athenaConfig(patch);
      if (res.athena) setLocalAthena(res.athena);
      onNotice(msg);
      void refreshOuroboros(true);
    } catch (err) {
      onNotice(`Athena config update failed: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setTogglingLoop(false);
    }
  };

  const handleAddDirective = async () => {
    const clean = directiveDraft.trim();
    if (!clean) return;
    try {
      const res = await api.athenaAddDirective(clean);
      if (res.athena) setLocalAthena(res.athena);
      setDirectiveDraft("");
      onNotice(`Executive directive delivered to Athena: "${clean}"`);
    } catch (err) {
      onNotice(`Failed recording directive: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDeleteDirective = async (id: string) => {
    try {
      const res = await api.athenaDeleteDirective(id);
      if (res.athena) setLocalAthena(res.athena);
    } catch (err) {
      onNotice(`Failed removing directive: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleConveneSummit = async (userPitch: string) => {
    onNotice("Athena is convening the Upgrade Cabinet Summit...");
    try {
      const res = await api.athenaConveneSummit({ user_pitch: userPitch, async_mode: false });
      if (res.athena) setLocalAthena(res.athena);
      const stocked = res.result?.stocked ?? 0;
      onNotice(
        res.result?.skipped
          ? `Cabinet paused: queue already at watermark (${openCount}/${highWm}).`
          : res.result?.error
          ? `Cabinet Summit error: ${res.result.error}`
          : `Athena concluded the Upgrade Cabinet Summit — ${stocked} blueprint(s) approved.`
      );
      setSubTab("summits");
      void refreshOuroboros(true);
    } catch (err) {
      onNotice(`Cabinet Summit failed: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDrain = async () => {
    try {
      const res = await api.athenaDrain();
      if (res.athena) setLocalAthena(res.athena);
      onNotice(`Athena filled open sliding pool slots (up to ${maxSlots} parallel).`);
      void refreshOuroboros(true);
    } catch (err) {
      onNotice(`Slot fill failed: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleManageItem = async (itemId: number, action: "prioritize" | "dismiss" | "retry") => {
    try {
      const res = await api.athenaManageItem(itemId, { action });
      if (res.athena) setLocalAthena(res.athena);
      onNotice(`Athena ${action}d blueprint #${itemId}.`);
      void refreshOuroboros(true);
    } catch (err) {
      onNotice(`Failed updating blueprint #${itemId}: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleRefreshHealth = async () => {
    setRefreshingHealth(true);
    try {
      const res = await api.athenaCodebaseMap(true);
      if (res.codebase_health && athena) {
        setLocalAthena({ ...athena, codebase_health: res.codebase_health });
      }
    } finally {
      setRefreshingHealth(false);
    }
  };

  return (
    <section
      className="cel-panel p-4 space-y-3"
      style={{ borderTop: "2px solid var(--cel-iris-line)" }}
      data-testid="darwinian-rsi-pipeline"
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <EntitySigil entityId="athena" size={18} />
          <h3 className="cel-pane-title truncate">
            Athena Chancellery · Sovereign Upgrade &amp; PR Review HQ
          </h3>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          <StatusChip
            label={
              athena?.circuit_breaker_tripped
                ? "BREAKER TRIPPED"
                : active
                ? activeSlots > 0
                  ? `${activeSlots}/${maxSlots} SLOTS RUNNING`
                  : `${maxSlots}-SLOT POOL ON`
                : "CHANCELLERY PAUSED"
            }
            tone={athena?.circuit_breaker_tripped ? "err" : active ? "ok" : "warn"}
            dot
            size="sm"
          />
          <StatusChip
            label={`PR GATE >= ${(athena?.min_review_score ?? 7.5).toFixed(1)}/10`}
            tone="iris"
            size="sm"
          />
          <StatusChip
            label={autoMergeRsi ? "VERIFIED AUTO-MERGE" : "MANUAL MERGE"}
            tone={autoMergeRsi ? "gold" : "neutral"}
            size="sm"
          />
          <StatusChip
            label={`RAG ${ragChunks} (${ragFiles}F)`}
            tone={ragChunks > 0 ? "cyan" : "warn"}
            size="sm"
          />
          {athena?.evolution_fitness && (
            <StatusChip
              label={`ORGANS ${athena.evolution_fitness.total_organs} · IQ T${athena.evolution_fitness.unlocked_tier} (${athena.evolution_fitness.gauntlet_score})`}
              tone="ok"
              size="sm"
            />
          )}
          {athena?.evolution_fitness && (athena.evolution_fitness.darwin_total ?? 0) > 0 && (
            <StatusChip
              label={
                (athena.evolution_fitness.darwin_l4_total ?? 0) > 0
                  ? `DARWIN L1:${athena.evolution_fitness.darwin_passed ?? 0}/${athena.evolution_fitness.darwin_total ?? 0} · L2:${athena.evolution_fitness.darwin_l2_passed ?? 0}/${athena.evolution_fitness.darwin_l2_total ?? 0} · L3:${athena.evolution_fitness.darwin_l3_passed ?? 0}/${athena.evolution_fitness.darwin_l3_total ?? 0} · L4:${athena.evolution_fitness.darwin_l4_passed ?? 0}/${athena.evolution_fitness.darwin_l4_total ?? 0} · DEG ${(athena.evolution_fitness.avg_organ_degree ?? 0).toFixed(2)}`
                  : (athena.evolution_fitness.darwin_l3_total ?? 0) > 0
                    ? `DARWIN L1:${athena.evolution_fitness.darwin_passed ?? 0}/${athena.evolution_fitness.darwin_total ?? 0} · L2:${athena.evolution_fitness.darwin_l2_passed ?? 0}/${athena.evolution_fitness.darwin_l2_total ?? 0} · L3:${athena.evolution_fitness.darwin_l3_passed ?? 0}/${athena.evolution_fitness.darwin_l3_total ?? 0} · DEG ${(athena.evolution_fitness.avg_organ_degree ?? 0).toFixed(2)}`
                    : (athena.evolution_fitness.darwin_l2_total ?? 0) > 0
                      ? `DARWIN L1:${athena.evolution_fitness.darwin_passed ?? 0}/${athena.evolution_fitness.darwin_total ?? 0} · L2:${athena.evolution_fitness.darwin_l2_passed ?? 0}/${athena.evolution_fitness.darwin_l2_total ?? 0} · DEG ${(athena.evolution_fitness.avg_organ_degree ?? 0).toFixed(2)}`
                      : `DARWIN ${athena.evolution_fitness.darwin_passed ?? 0}/${athena.evolution_fitness.darwin_total ?? 0} (${Math.round(athena.evolution_fitness.darwin_bench_score ?? 0)}%) · DEG ${(athena.evolution_fitness.avg_organ_degree ?? 0).toFixed(2)}`
              }
              tone={
                (athena.evolution_fitness.darwin_l4_score ?? 0) >= 80
                  ? "gold"
                  : (athena.evolution_fitness.darwin_l3_score ?? athena.evolution_fitness.darwin_l2_score ?? athena.evolution_fitness.darwin_bench_score ?? 0) >= 80
                    ? "cyan"
                    : "warn"
              }
              size="sm"
            />
          )}
        </div>
      </div>

      {/* Circuit Breaker Banner */}
      {athena?.circuit_breaker_tripped && (
        <div
          className="px-3 py-2 rounded border flex flex-wrap items-center justify-between gap-2 text-[11.5px]"
          style={{
            borderColor: "var(--cel-state-err-line)",
            backgroundColor: "var(--cel-state-err-soft)",
            color: "var(--cel-state-err)",
          }}
        >
          <span className="inline-flex items-center gap-1.5 font-medium">
            <ShieldAlert className="w-3.5 h-3.5 shrink-0" />
            {athena.circuit_breaker_reason || "Chancellery paused after consecutive failed waves."}
          </span>
          <button
            type="button"
            onClick={() =>
              void patchConfig(
                { enabled: true, auto_drain: true, auto_summit: true, reset_circuit_breaker: true },
                "Athena circuit-breaker reset and resumed."
              )
            }
            className="cel-btn px-2.5 py-1 text-[11px] font-medium"
          >
            Reset Breaker &amp; Resume
          </button>
        </div>
      )}

      {/* Executive Control Bar & Directives */}
      <div
        className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2.5"
        data-testid="architect-conveyor-controls"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                { id: "queue", label: `Evolution Queue (${openCount}/${highWm})` },
                { id: "summits", label: `Cabinet Summits (${athena?.recent_summits?.length ?? 0})` },
                { id: "health", label: `Health (${athena?.codebase_health?.health_score ?? 100}) & PR Reviews` },
              ] as const
            ).map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => setSubTab(t.id)}
                className="cel-btn px-2.5 py-1 text-[11px] font-medium"
                style={
                  subTab === t.id
                    ? {
                        borderColor: "var(--cel-iris-line)",
                        backgroundColor: "var(--cel-iris-soft)",
                        color: "var(--cel-iris)",
                      }
                    : undefined
                }
              >
                {t.label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                openChamberSession("athena");
                openChamberFor("athena", "inspector");
              }}
              className="cel-btn px-2.5 py-1 text-[11px] font-medium"
              style={{
                borderColor: "var(--cel-iris-line)",
                backgroundColor: "var(--cel-iris-soft)",
                color: "var(--cel-iris)",
              }}
            >
              <MessageSquare className="w-3 h-3" />
              Chat with Athena
            </button>
            <button
              type="button"
              disabled={Boolean(athena?.summit_busy)}
              onClick={() => void handleConveneSummit("")}
              className="cel-btn px-2.5 py-1 text-[11px] font-medium"
            >
              <Gavel className="w-3 h-3 text-[var(--cel-iris)]" />
              {athena?.summit_busy ? "Summit Live..." : "Convene Cabinet"}
            </button>
            <select
              aria-label="Max parallel RSI slots"
              value={maxSlots}
              disabled={togglingLoop}
              onChange={(e) => {
                const next = Number(e.target.value);
                void patchConfig(
                  { max_parallel_per_wave: next },
                  `Athena sliding worker pool set to ${next} parallel slot(s).`
                );
              }}
              className="cel-btn px-2 py-1 text-[11px] font-medium bg-[var(--cel-void)]"
              title="Maximum concurrent sliding RSI slots (file-disjoint)"
            >
              {[1, 2, 3, 4, 5].map((n) => (
                <option key={n} value={n}>
                  {n} slot{n === 1 ? "" : "s"}
                </option>
              ))}
            </select>
            <button
              type="button"
              disabled={Boolean(athena?.drainer_busy) || openCount === 0}
              onClick={() => void handleDrain()}
              className="cel-btn px-2.5 py-1 text-[11px] font-medium"
            >
              <ArrowRight className="w-3 h-3 text-[var(--cel-cyan)]" />
              Fill Slots ({activeSlots}/{maxSlots})
            </button>
            <button
              type="button"
              disabled={togglingLoop}
              onClick={() =>
                void patchConfig(
                  {
                    enabled: !active,
                    auto_drain: !active,
                    auto_summit: !active,
                    ...(athena?.circuit_breaker_tripped ? { reset_circuit_breaker: true } : {}),
                  },
                  active
                    ? "Athena 24/7 Chancellery paused."
                    : `Athena 24/7 Chancellery activated (${maxSlots}-slot continuous sliding pool).`
                )
              }
              className="cel-btn px-2.5 py-1 text-[11px] font-medium"
              style={
                active
                  ? {
                      borderColor: "var(--cel-state-ok-line)",
                      backgroundColor: "var(--cel-state-ok-soft)",
                      color: "var(--cel-state-ok)",
                    }
                  : undefined
              }
            >
              {active ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
              {togglingLoop ? "Updating..." : active ? "Pause Loop" : "Resume Loop"}
            </button>
          </div>
        </div>

        {/* Executive Steering Directives */}
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            value={directiveDraft}
            onChange={(e) => setDirectiveDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void handleAddDirective();
            }}
            placeholder="Issue a persistent Executive Directive to Athena (e.g., Wire RAG cache first; no new Celestia widgets)..."
            className="flex-1 min-w-[220px] rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)] px-2.5 py-1 text-[11.5px] text-[var(--cel-text-1)] placeholder:text-[var(--cel-text-3)]"
          />
          <button
            type="button"
            onClick={() => void handleAddDirective()}
            disabled={!directiveDraft.trim()}
            className="cel-btn px-2.5 py-1 text-[11px] font-medium shrink-0"
          >
            <Plus className="w-3 h-3 text-[var(--cel-iris)]" />
            Add Directive
          </button>
        </div>

        {athena?.directives && athena.directives.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            {athena.directives.map((d) => (
              <span
                key={d.id}
                className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full border border-[var(--cel-iris-line)] bg-[var(--cel-iris-soft)] text-[10.5px] text-[var(--cel-text-1)]"
              >
                <span>{d.text}</span>
                <button
                  type="button"
                  onClick={() => void handleDeleteDirective(d.id)}
                  aria-label="Remove directive"
                  className="hover:text-[var(--cel-state-err)]"
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px] font-mono text-[var(--cel-text-3)]">
          <span>
            2-WIDE (MAX 1 FE + 1 BE) · {openCount}/{highWm} OPEN · {athena?.in_progress_count ?? 0} BUILDING ·{" "}
            {athena?.blocked_count ?? 0} BLOCKED · SUMMITS {athena?.summits_convened_total ?? 0} · MERGED{" "}
            {athena?.upgrades_merged_total ?? 0}
          </span>
          <span className="truncate max-w-[420px]" title={athena?.last_summit_summary || athena?.last_wave_summary || ""}>
            {athena?.last_summit_summary || athena?.last_wave_summary || "All 6 Shades freed to Celestia governance."}
          </span>
        </div>
      </div>

      {/* Sub-Views */}
      {subTab === "summits" ? (
        <AthenaSummitViewer
          summits={athena?.recent_summits || []}
          summitBusy={Boolean(athena?.summit_busy)}
          onConveneSummit={handleConveneSummit}
        />
      ) : subTab === "health" ? (
        <AthenaHealthAndReviews
          health={athena?.codebase_health}
          reviews={athena?.recent_pr_reviews || []}
          trackCounts={athena?.track_counts}
          onRefreshHealth={handleRefreshHealth}
          refreshingHealth={refreshingHealth}
        />
      ) : (
        <div className={`grid grid-cols-1 ${compact ? "lg:grid-cols-2" : "lg:grid-cols-3"} gap-3`}>
          {/* Column 1: 3-Track Engineering Queue */}
          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="cel-telemetry">Athena Evolution Queue</span>
              <span className="text-[11px] font-mono tabular-nums text-[var(--cel-iris)]">
                {openCount}/{highWm} queued
              </span>
            </div>
            {pileItems.length === 0 ? (
              <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
                Queue empty — convene an Upgrade Cabinet Summit so Athena can triage pitches from the Shades &amp; Throne.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {pileItems.slice(0, 6).map((item, idx) => {
                  const st = String(item.status || "open").toLowerCase();
                  const tb = TRACK_BADGE[String(item.track || "feature")] || TRACK_BADGE.feature;
                  return (
                    <li
                      key={item.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-1"
                    >
                      <div className="flex items-center justify-between gap-1.5">
                        <span className="font-mono text-[10px] text-[var(--cel-gold)]">
                          #{item.id ?? idx + 1} · P{item.priority ?? 5}
                          {item.proposer_name ? ` · ${item.proposer_name}` : ""}
                        </span>
                        <div className="flex items-center gap-1">
                          <StatusChip label={tb.label} tone={tb.tone} size="sm" />
                          <StatusChip
                            label={st === "in_progress" ? "BUILDING" : st === "blocked" ? `BLOCKED (${item.strikes ?? 2})` : "QUEUED"}
                            tone={st === "in_progress" ? "cyan" : st === "blocked" ? "err" : "ok"}
                            size="sm"
                          />
                        </div>
                      </div>
                      <div className="text-[var(--cel-text-1)] truncate" title={item.title || ""}>
                        {item.title || "Untitled blueprint"}
                      </div>
                      {item.files_in_scope && item.files_in_scope.length > 0 && (
                        <div className="text-[10px] font-mono text-[var(--cel-text-3)] truncate">
                          {item.files_in_scope.slice(0, 2).join(", ")}
                        </div>
                      )}
                      {item.id != null && st !== "in_progress" && (
                        <div className="flex items-center gap-2 pt-0.5">
                          {st === "blocked" ? (
                            <button
                              type="button"
                              onClick={() => void handleManageItem(Number(item.id), "retry")}
                              className="text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
                            >
                              Retry
                            </button>
                          ) : (
                            <button
                              type="button"
                              onClick={() => void handleManageItem(Number(item.id), "prioritize")}
                              className="text-[10px] font-mono text-[var(--cel-gold)] hover:underline"
                            >
                              +Priority
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => void handleManageItem(Number(item.id), "dismiss")}
                            className="text-[10px] font-mono text-[var(--cel-text-3)] hover:text-[var(--cel-state-err)]"
                          >
                            Dismiss
                          </button>
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          {/* Column 2: Recent Worktree Runs & PR Reviews */}
          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="cel-telemetry">Worktree Runs &amp; PR Gate</span>
              {athena?.avg_pr_review_score != null && (
                <span className="text-[10.5px] font-mono text-[var(--cel-state-ok)] inline-flex items-center gap-1">
                  <ShieldCheck className="w-3 h-3" />
                  Avg {athena.avg_pr_review_score.toFixed(1)}/10
                </span>
              )}
            </div>
            {recentRsiRuns.length === 0 ? (
              <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
                No isolated worktree runs logged yet.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {recentRsiRuns.slice(0, 6).map((run, idx) => {
                  const st = String(run.status || "unknown").toLowerCase();
                  const stTone: CelestiaTone =
                    st === "merged"
                      ? "ok"
                      : st === "ready_to_merge"
                      ? "gold"
                      : st === "failed" || st === "rejected" || st === "rolled_back"
                      ? "err"
                      : "cyan";
                  const diag = run.failure_analysis || null;
                  const runKey = Number(run.id ?? idx + 1);
                  const isExpanded = expandedRunId === runKey;
                  return (
                    <li
                      key={run.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-1"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-[10.5px] text-[var(--cel-text-2)]">
                          RSI #{run.id ?? idx + 1}
                        </span>
                        <div className="flex items-center gap-1">
                          {diag && (
                            <StatusChip
                              label={diag.will_retry ? "WILL RETRY" : "NO RETRY"}
                              tone={diag.will_retry ? "cyan" : "neutral"}
                              size="sm"
                            />
                          )}
                          <StatusChip label={st.replace(/_/g, " ")} tone={stTone} size="sm" />
                        </div>
                      </div>
                      <div className="text-[var(--cel-text-1)] truncate" title={run.title || run.slug || ""}>
                        {run.title || run.slug || "RSI upgrade"}
                      </div>
                      {diag && (
                        <div className="space-y-1.5 pt-0.5">
                          <div className="flex items-center justify-between gap-2 text-[10.5px]">
                            <span className="text-[var(--cel-state-err)] truncate">
                              {diag.category_label} ({diag.verdict_badge})
                            </span>
                            <button
                              type="button"
                              onClick={() => setExpandedRunId(isExpanded ? null : runKey)}
                              className="font-mono text-[10px] text-[var(--cel-cyan)] hover:underline shrink-0"
                            >
                              {isExpanded ? "Hide why" : "Why?"}
                            </button>
                          </div>
                          {isExpanded && <RsiFailureDiagnosisCard diagnosis={diag} compact />}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          {/* Column 3: Red-Team Arena Probes */}
          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="cel-telemetry">Red-Team Arena Probes</span>
              <span className="text-[11px] font-mono tabular-nums text-[var(--cel-text-3)]">
                {recentArena.length} recent
              </span>
            </div>
            {recentArena.length === 0 ? (
              <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
                No Red-Team proof probes logged yet. Ronova rotates core subsystems to surface edge-case bugs for Athena&apos;s Cabinet.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {recentArena.slice(0, 3).map((ar, idx) => {
                  const v = String(ar.verdict || "UNKNOWN").toUpperCase();
                  const vTone: CelestiaTone = v === "HARDENED" ? "ok" : v === "CONDITIONAL" ? "warn" : "err";
                  return (
                    <li
                      key={ar.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-0.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <StatusChip label={v} tone={vTone} size="sm" />
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                          {ar.probe_passed === true ? "probe pass" : ar.probe_passed === false ? "probe FAIL" : "no probe"}
                        </span>
                      </div>
                      <div className="text-[var(--cel-text-1)] truncate" title={ar.target || ""}>
                        {ar.target || "Core target"}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
