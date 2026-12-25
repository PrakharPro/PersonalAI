import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  ArrowRight,
  CheckCircle2,
  Cpu,
  Gauge,
  HeartPulse,
  Infinity as InfinityIcon,
  Pause,
  Play,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  X,
  XCircle,
} from "lucide-react";
import { isCelestiaPhaseTerminal, useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type { CelestiaRunRecord } from "../../../types";
import {
  EntityRailHeader,
  OrbitalBeacon,
  PhaseTelemetryRibbon,
  PrecisionArcGauge,
  StatusChip,
  TelemetrySparkline,
} from "../CelestiaPrimitives";
import type { CelestiaModuleSlotProps } from "../types";

const GOV_MODES = [
  { id: "apex", label: "Apex", desc: "Max cloud intelligence" },
  { id: "balanced", label: "Balanced", desc: "Smart tier shifting" },
  { id: "eco", label: "Eco", desc: "Fast + cache priority" },
  { id: "survival_offline", label: "Offline Survival", desc: "100% local Ollama" },
] as const;

const METABOLISM_PHASES = [
  { id: "digest", step: "1", title: "Digest & Consolidate" },
  { id: "evolve", step: "2", title: "Evolve Prompts" },
  { id: "synthesize", step: "3", title: "Synthesize Skills" },
  { id: "heal_and_verify", step: "4", title: "Sentinel & Auto-Heal" },
] as const;

function ActiveVitalityRibbon({ run }: { run: CelestiaRunRecord }) {
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);
  const pollingActive = useWorkbenchStore((s) => s.celestiaPollingActive);
  const elapsed = useCelestiaElapsed(run);

  return (
    <PhaseTelemetryRibbon
      run={run}
      elapsedMs={elapsed.elapsedMs}
      waitTier={elapsed.waitTier}
      entityId={run.entityId || "heavenly_principles"}
      pollingActive={pollingActive}
      onCancel={(id) => void cancelCelestiaRun(id)}
      onRetry={(id) => void retryCelestiaRun(id)}
      onCheckStatus={() => void resyncCelestiaJobs()}
    />
  );
}

function scoreTone(score: number, highTone: "ok" | "gold" = "ok") {
  if (score >= 80) return highTone;
  if (score >= 55) return "warn";
  return "err";
}

export function OuroborosWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const data = useWorkbenchStore((s) => s.ouroborosOverview);
  const loading = useWorkbenchStore((s) => s.ouroborosLoading);
  const notice = useWorkbenchStore((s) => s.ouroborosNotice);
  const setNotice = useWorkbenchStore((s) => s.setOuroborosNotice);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);

  const refreshOuroboros = useWorkbenchStore((s) => s.refreshOuroboros);
  const startOuroborosCycle = useWorkbenchStore((s) => s.startOuroborosCycle);
  const startImmuneHeal = useWorkbenchStore((s) => s.startImmuneHeal);
  const startSentinelBenchmark = useWorkbenchStore((s) => s.startSentinelBenchmark);
  const updateOuroborosConfig = useWorkbenchStore((s) => s.updateOuroborosConfig);
  const updateConveyorConfig = useWorkbenchStore((s) => s.updateConveyorConfig);
  const triggerConveyorRefill = useWorkbenchStore((s) => s.triggerConveyorRefill);
  const triggerConveyorDrain = useWorkbenchStore((s) => s.triggerConveyorDrain);
  const manageConveyorItem = useWorkbenchStore((s) => s.manageConveyorItem);
  const setGovernorMode = useWorkbenchStore((s) => s.setGovernorMode);
  const saveGovernorBudget = useWorkbenchStore((s) => s.saveGovernorBudget);

  const [budgetDraft, setBudgetDraft] = useState("5.00");
  const [ledgerFilter, setLedgerFilter] = useState<"all" | "incidents" | "clusters">("all");
  const [ledgerQuery, setLedgerQuery] = useState("");
  const [savingBudget, setSavingBudget] = useState(false);

  useEffect(() => {
    void refreshOuroboros(Boolean(data));
  }, [refreshOuroboros]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (typeof data?.governor?.daily_budget_usd === "number") {
      setBudgetDraft(String(data.governor.daily_budget_usd));
    }
  }, [data?.governor?.daily_budget_usd]);

  // Active vitality runs (ouroboros, immune, sentinel)
  const activeVitalityRuns = useMemo(() => {
    const out: CelestiaRunRecord[] = [];
    for (const id of celestiaRunOrder) {
      const r = celestiaRuns[id];
      if (!r || isCelestiaPhaseTerminal(r.phase)) continue;
      if (r.kind === "ouroboros" || r.kind === "immune" || r.kind === "sentinel") {
        out.push(r);
      }
    }
    return out;
  }, [celestiaRunOrder, celestiaRuns]);

  const activeCycleRun = activeVitalityRuns.find((r) => r.kind === "ouroboros") || null;
  const activeHealRun = activeVitalityRuns.find((r) => r.kind === "immune") || null;
  const activeSentinelRun = activeVitalityRuns.find((r) => r.kind === "sentinel") || null;

  const healthScore = Number(data?.immune?.health_score ?? 100);
  const sentinelScore = Number(data?.sentinel?.latest?.score ?? 100);
  const govMode = String(data?.governor?.mode || "balanced");
  const spend = Number(data?.governor?.daily_spend_usd ?? 0);
  const budget = Number(data?.governor?.daily_budget_usd ?? 5);
  const budgetPct = budget > 0 ? Math.min(100, Math.round((spend / budget) * 100)) : 0;
  const survivalActive = Boolean(data?.governor?.survival_active);
  const probes = data?.sentinel?.latest?.probes || [];
  const trend = data?.sentinel?.trend || [];
  const incidents = data?.immune?.recent_incidents || [];
  const clusters = data?.immune?.error_clusters || [];
  const recentCycles = data?.ouroboros?.recent_cycles || [];
  const cum = data?.ouroboros?.cumulative || {};
  const darwinian = data?.darwinian;
  const openBacklog = darwinian?.open_backlog || [];
  const openBacklogCount = Number(darwinian?.open_backlog_count ?? openBacklog.length);
  const recentRsiRuns = darwinian?.recent_rsi_runs || [];
  const recentArena = darwinian?.recent_arena || [];
  const workPulses = Number(darwinian?.work_pulses_count ?? 0);
  const politicalPulses = Number(darwinian?.political_pulses_count ?? 0);
  const autoMergeRsi = darwinian?.auto_merge_verified_rsi !== false;
  const lastTribunal = darwinian?.last_royal_tribunal || [];
  const ragChunks = Number(darwinian?.rag_chunks ?? 0);
  const ragFiles = Number(darwinian?.rag_files ?? 0);
  const conveyor = darwinian?.conveyor || null;
  const conveyorPile = conveyor?.pile_items || [];
  const conveyorOpenCount = Number(conveyor?.open_count ?? openBacklogCount);
  const conveyorHighWatermark = Number(conveyor?.high_watermark ?? 8);
  const conveyorActive = Boolean(conveyor?.auto_drain_active ?? (conveyor?.enabled && conveyor?.auto_drain && !conveyor?.circuit_breaker_tripped));
  const conveyorArchitectId = String(conveyor?.architect_shade_id || "reason");
  const conveyorScopeMode = String(conveyor?.scope_mode || "celestia_first");
  const daemonEnabled = data?.ouroboros?.enabled !== false;
  const cadenceMin = data?.ouroboros?.cadence_s
    ? Math.max(1, Math.round(Number(data.ouroboros.cadence_s) / 60))
    : 30;

  // Determine live active phase index (0..3) during a running metabolism cycle
  const livePhaseInfo = useMemo(() => {
    if (!activeCycleRun) return { activeIdx: -1, status: "idle" as const };
    const pd = (activeCycleRun.partialData || {}) as Record<string, unknown>;
    const rawPhase = String(pd.phase || "").toLowerCase();
    const rawStatus = String(pd.status || "running").toLowerCase();
    const idx = METABOLISM_PHASES.findIndex((p) => p.id === rawPhase);
    return {
      activeIdx: idx >= 0 ? idx : 0,
      status: rawStatus === "failed" ? ("failed" as const) : rawStatus === "completed" ? ("completed" as const) : ("running" as const),
    };
  }, [activeCycleRun]);

  const sparkPoints = useMemo(() => {
    if (trend.length >= 2) {
      return trend.map((t) => Number(t.score || 0));
    }
    return [sentinelScore, sentinelScore];
  }, [trend, sentinelScore]);

  const phaseStats: Record<string, string> = {
    digest: `${cum.facts_linked ?? 0} linked`,
    evolve: `${cum.domains_evolved ?? 0} evolved`,
    synthesize: `${cum.skills_synthesized ?? 0} skills`,
    heal_and_verify: `${cum.issues_healed ?? 0} healed`,
  };

  // Filtered Immune Ledger combining incidents + error clusters
  const ledgerRows = useMemo(() => {
    const q = ledgerQuery.trim().toLowerCase();
    const combined: Array<{ id: string; kind: "incident" | "cluster"; label: string; detail: string; status: string }> = [];

    if (ledgerFilter !== "clusters") {
      incidents.forEach((inc, i) => {
        const label = String(inc.summary || inc.action || inc.kind || `Incident #${i + 1}`);
        const detail = String(inc.detail || inc.target || inc.ts || "");
        const status = String(inc.status || "healed");
        combined.push({ id: `inc-${i}`, kind: "incident", label, detail, status });
      });
    }
    if (ledgerFilter !== "incidents") {
      clusters.forEach((cl, i) => {
        const label = String(cl.signature || cl.error || cl.summary || `Cluster #${i + 1}`);
        const count = Number(cl.count ?? 0);
        const detail = count > 0 ? `${count} occurrences` : String(cl.last_seen || "");
        const status = String(cl.status || "tracked");
        combined.push({ id: `cl-${i}`, kind: "cluster", label, detail, status });
      });
    }

    if (!q) return combined;
    return combined.filter(
      (r) =>
        r.label.toLowerCase().includes(q) ||
        r.detail.toLowerCase().includes(q) ||
        r.status.toLowerCase().includes(q)
    );
  }, [incidents, clusters, ledgerFilter, ledgerQuery]);

  const handleSaveBudget = async () => {
    const val = Number.parseFloat(budgetDraft);
    if (Number.isNaN(val) || val < 0) return;
    setSavingBudget(true);
    try {
      await saveGovernorBudget(val);
    } finally {
      setSavingBudget(false);
    }
  };

  const isCompact = density === "compact" || isCompactStage;
  const busyAny = activeVitalityRuns.length > 0;

  return (
    <div
      className={`flex-1 overflow-y-auto ${isCompact ? "p-3 space-y-3" : "p-5 space-y-5"}`}
      data-module="ouroboros"
    >
      {/* Prominent Playwright Notice Banner (v10 contract) */}
      {notice && (
        <div
          role="status"
          aria-live="polite"
          className="px-3.5 py-2.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[12px] font-medium"
          style={{
            backgroundColor: "var(--cel-state-ok-soft)",
            borderColor: "var(--cel-state-ok-line)",
            color: "var(--cel-state-ok)",
          }}
        >
          <span className="inline-flex items-center gap-2 min-w-0">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span className="truncate">{notice}</span>
          </span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            aria-label="Dismiss notice"
            className="p-0.5 rounded hover:opacity-80 shrink-0"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Vitality Hero Panel */}
      <section className="cel-reticle-frame overflow-hidden" data-tone="gold">
        <div className="cel-coord-bar">
          <span>OUROBOROS · VITALITY TELEMETRY</span>
          <div className="flex items-center gap-3 shrink-0">
            <span>CYCLES {data?.ouroboros?.total_cycles ?? 0}</span>
            <span>DAEMON {daemonEnabled ? "ON" : "PAUSED"}</span>
            <span>GOV {govMode.replace(/_/g, " ").toUpperCase()}</span>
          </div>
        </div>

        <div className={`${isCompact ? "p-3" : "p-4"} flex flex-wrap items-center justify-between gap-4`}>
          <div className="flex flex-wrap items-center gap-5">
            <PrecisionArcGauge
              label="Immune Health"
              value={healthScore}
              tone={scoreTone(healthScore, "ok")}
              size={isCompact ? 62 : 72}
              sublabel={`${Math.round(healthScore)}/100`}
            />
            <PrecisionArcGauge
              label="Sentinel IQ"
              value={sentinelScore}
              tone={scoreTone(sentinelScore, "gold")}
              size={isCompact ? 62 : 72}
              sublabel={`${Math.round(sentinelScore)}/100`}
            />

            <div className="space-y-1.5 min-w-[120px]">
              <div className="cel-telemetry">Governor Mode</div>
              <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-[var(--cel-r-chip)] border border-[var(--cel-cyan-line)] bg-[var(--cel-cyan-soft)] text-[var(--cel-cyan)] font-mono text-[11px] font-medium">
                <Gauge className="w-3.5 h-3.5 shrink-0" />
                <span>{govMode.replace(/_/g, " ")}</span>
              </div>
              {survivalActive && (
                <StatusChip label="SURVIVAL SHIELD" tone="warn" dot size="sm" />
              )}
            </div>

            {!isCompactStage && (
              <div className="hidden xl:block pl-4 border-l border-[var(--cel-hairline)]">
                <EntityRailHeader
                  entityId="heavenly_principles"
                  size="sm"
                  subtitle="Throne Oversight"
                />
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busyAny}
              onClick={() =>
                void startOuroborosCycle({
                  trigger: "manual",
                  workspacePath: activeWorkspace || undefined,
                })
              }
              className="cel-btn cel-btn-gold px-3.5 py-2 text-[12px] font-semibold"
            >
              {activeCycleRun ? (
                <OrbitalBeacon phase="cycle_phase" tone="gold" size={14} />
              ) : (
                <InfinityIcon className="w-3.5 h-3.5" />
              )}
              Run Metabolism Cycle
            </button>

            <button
              type="button"
              disabled={busyAny}
              onClick={() => void startImmuneHeal()}
              className="cel-btn px-3 py-2 text-[12px]"
              style={{
                borderColor: "var(--cel-state-ok-line)",
                backgroundColor: "var(--cel-state-ok-soft)",
                color: "var(--cel-state-ok)",
              }}
            >
              {activeHealRun ? (
                <OrbitalBeacon phase="tool_activity" tone="ok" size={14} />
              ) : (
                <HeartPulse className="w-3.5 h-3.5" />
              )}
              Auto-Heal Now
            </button>

            <button
              type="button"
              disabled={busyAny}
              onClick={() => void startSentinelBenchmark()}
              className="cel-btn cel-btn-cyan px-3 py-2 text-[12px]"
            >
              {activeSentinelRun ? (
                <OrbitalBeacon phase="arena_round" tone="cyan" size={14} />
              ) : (
                <ShieldCheck className="w-3.5 h-3.5" />
              )}
              Run Sentinel Benchmark
            </button>

            <button
              type="button"
              onClick={() => void refreshOuroboros(false)}
              className="cel-btn p-2"
              title="Refresh vitality"
              aria-label="Refresh vitality"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "cel-orbit-spin" : ""}`} />
            </button>
          </div>
        </div>
      </section>

      {/* Live Active Run Ribbons */}
      {activeVitalityRuns.length > 0 && (
        <div className="space-y-2">
          {activeVitalityRuns.map((run) => (
            <ActiveVitalityRibbon key={run.runId} run={run} />
          ))}
        </div>
      )}

      {/* Ouroboros-Prime: Grand Architect & 24/7 Perpetual RSI Conveyor */}
      <section className="cel-panel p-4 space-y-3" data-testid="darwinian-rsi-pipeline">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <Activity className="w-4 h-4 text-[var(--cel-cyan)] shrink-0" />
            <h3 className="cel-pane-title truncate">
              Grand Architect &amp; 24/7 Perpetual RSI Conveyor
            </h3>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 shrink-0">
            <StatusChip
              label={
                conveyor?.circuit_breaker_tripped
                  ? "BREAKER TRIPPED"
                  : conveyorActive
                  ? "24/7 CONVEYOR ON"
                  : "CONVEYOR PAUSED"
              }
              tone={conveyor?.circuit_breaker_tripped ? "err" : conveyorActive ? "ok" : "warn"}
              dot
              size="sm"
            />
            <StatusChip
              label={autoMergeRsi ? "ROYAL AUTO-MERGE ON" : "MANUAL MERGE"}
              tone={autoMergeRsi ? "gold" : "neutral"}
              size="sm"
            />
            <StatusChip
              label={`SELF-RAG ${ragChunks} CHUNKS (${ragFiles}F)`}
              tone={ragChunks > 0 ? "cyan" : "warn"}
              size="sm"
            />
          </div>
        </div>

        {/* Grand Architect Conveyor Control Bar */}
        {conveyor && (
          <div
            className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2.5"
            data-testid="architect-conveyor-controls"
          >
            {conveyor.circuit_breaker_tripped && (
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
                  {conveyor.circuit_breaker_reason || "Conveyor paused after consecutive failed waves."}
                </span>
                <button
                  type="button"
                  onClick={() => void updateConveyorConfig({ enabled: true, auto_drain: true, auto_refill: true, reset_circuit_breaker: true })}
                  className="cel-btn px-2.5 py-1 text-[11px] font-medium"
                >
                  Reset Breaker &amp; Resume
                </button>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2.5">
              <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
                <label className="inline-flex items-center gap-1.5 text-[var(--cel-text-2)]">
                  <span className="cel-telemetry">ARCHITECT (POLITICS-EXEMPT)</span>
                  <select
                    aria-label="Grand Architect Shade"
                    value={conveyorArchitectId}
                    onChange={(e) => void updateConveyorConfig({ architect_shade_id: e.target.value })}
                    className="rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)] px-2 py-1 text-[11.5px] text-[var(--cel-gold)] font-medium"
                  >
                    <option value="reason">Logos (Reason)</option>
                    <option value="life">Naberius (Life)</option>
                    <option value="space">Asmoday (Space)</option>
                    <option value="time">Istaroth (Time)</option>
                    <option value="death">Ronova (Death)</option>
                    <option value="economy">Gremory (Economy)</option>
                  </select>
                </label>

                <label className="inline-flex items-center gap-1.5 text-[var(--cel-text-2)]">
                  <span className="cel-telemetry">SCOPE</span>
                  <select
                    aria-label="Blueprint Scope Mode"
                    value={conveyorScopeMode}
                    onChange={(e) => void updateConveyorConfig({ scope_mode: e.target.value })}
                    className="rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)] px-2 py-1 text-[11.5px] text-[var(--cel-text-1)]"
                  >
                    <option value="celestia_first">Celestia-First (70/30)</option>
                    <option value="celestia_only">100% Celestia Only</option>
                    <option value="balanced">Balanced (50/50)</option>
                  </select>
                </label>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => void triggerConveyorRefill()}
                  disabled={Boolean(conveyor.architect_busy)}
                  className="cel-btn px-2.5 py-1 text-[11px] font-medium"
                >
                  <Sparkles className="w-3 h-3 text-[var(--cel-gold)]" />
                  {conveyor.architect_busy ? "Architect Scouting..." : "Stock Pile Now"}
                </button>
                <button
                  type="button"
                  onClick={() => void triggerConveyorDrain()}
                  disabled={Boolean(conveyor.drainer_busy) || conveyorOpenCount === 0}
                  className="cel-btn px-2.5 py-1 text-[11px] font-medium"
                >
                  <ArrowRight className="w-3 h-3 text-[var(--cel-cyan)]" />
                  Drain Wave Now
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void updateConveyorConfig({
                      enabled: !conveyorActive,
                      auto_drain: !conveyorActive,
                      auto_refill: !conveyorActive,
                      ...(conveyor.circuit_breaker_tripped ? { reset_circuit_breaker: true } : {}),
                    })
                  }
                  className="cel-btn px-2.5 py-1 text-[11px] font-medium"
                  style={
                    conveyorActive
                      ? {
                          borderColor: "var(--cel-state-ok-line)",
                          backgroundColor: "var(--cel-state-ok-soft)",
                          color: "var(--cel-state-ok)",
                        }
                      : undefined
                  }
                >
                  {conveyorActive ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
                  {conveyorActive ? "Pause 24/7 Loop" : "Resume 24/7 Loop"}
                </button>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px] font-mono text-[var(--cel-text-3)]">
              <span>
                PILE {conveyorOpenCount}/{conveyorHighWatermark} OPEN · {conveyor.in_progress_count ?? 0} BUILDING ·{" "}
                {conveyor.blocked_count ?? 0} BLOCKED · WAVES {conveyor.waves_launched_total ?? 0} · MERGED{" "}
                {conveyor.upgrades_merged_total ?? 0}
              </span>
              <span className="truncate max-w-[420px]" title={conveyor.last_architect_summary || conveyor.last_wave_summary || ""}>
                {conveyor.last_architect_summary || conveyor.last_wave_summary || `WORK ${workPulses} · POLITICS ${politicalPulses}`}
              </span>
            </div>
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          {/* Column 1: Grand Architect Blueprint Pile */}
          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="cel-telemetry">Architect Blueprint Pile</span>
              <span className="text-[11px] font-mono tabular-nums text-[var(--cel-gold)]">
                {conveyorOpenCount}/{conveyorHighWatermark} queued
              </span>
            </div>
            {conveyorPile.length === 0 && openBacklog.length === 0 ? (
              <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
                Blueprint pile empty — {conveyor?.architect_shade_name || "Logos"} stocks Celestia-First upgrades automatically.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {(conveyorPile.length > 0 ? conveyorPile : openBacklog).slice(0, 6).map((item, idx) => {
                  const st = String(item.status || "open").toLowerCase();
                  const bpItem = item as {
                    id?: number;
                    title?: string;
                    priority?: number;
                    domain?: string;
                    files_in_scope?: string[];
                    strikes?: number;
                    max_strikes?: number;
                    last_error?: string;
                    source?: string;
                  };
                  const isCel = bpItem.domain === "celestia";
                  return (
                    <li
                      key={item.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-1"
                    >
                      <div className="flex items-center justify-between gap-1.5">
                        <span className="font-mono text-[10px] text-[var(--cel-gold)]">
                          #{item.id ?? idx + 1} · P{item.priority ?? 5}
                        </span>
                        <div className="flex items-center gap-1">
                          {bpItem.domain && (
                            <StatusChip
                              label={isCel ? "CELESTIA" : "CORE"}
                              tone={isCel ? "gold" : "cyan"}
                              size="sm"
                            />
                          )}
                          <StatusChip
                            label={st === "in_progress" ? "BUILDING" : st === "blocked" ? `BLOCKED (${bpItem.strikes ?? 2})` : "QUEUED"}
                            tone={st === "in_progress" ? "cyan" : st === "blocked" ? "err" : "ok"}
                            size="sm"
                          />
                        </div>
                      </div>
                      <div className="text-[var(--cel-text-1)] truncate" title={item.title || ""}>
                        {item.title || "Untitled blueprint"}
                      </div>
                      {bpItem.files_in_scope && bpItem.files_in_scope.length > 0 && (
                        <div className="text-[10px] font-mono text-[var(--cel-text-3)] truncate">
                          {bpItem.files_in_scope.slice(0, 2).join(", ")}
                        </div>
                      )}
                      {item.id != null && st !== "in_progress" && (
                        <div className="flex items-center gap-1.5 pt-0.5">
                          {st === "blocked" ? (
                            <button
                              type="button"
                              onClick={() => void manageConveyorItem(Number(item.id), "retry")}
                              className="text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
                            >
                              Retry
                            </button>
                          ) : (
                            <button
                              type="button"
                              onClick={() => void manageConveyorItem(Number(item.id), "prioritize")}
                              className="text-[10px] font-mono text-[var(--cel-gold)] hover:underline"
                            >
                              +Priority
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => void manageConveyorItem(Number(item.id), "dismiss")}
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

          {/* Column 2: Active / Merged Worktree Upgrades */}
          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="cel-telemetry">Worktree Runs &amp; Merge Tribunal</span>
              <span className="text-[11px] font-mono tabular-nums text-[var(--cel-cyan)]">
                {recentRsiRuns.length} recent
              </span>
            </div>
            {recentRsiRuns.length === 0 ? (
              <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
                No isolated `.rsi_worktrees/` upgrades recorded yet. Naberius builds top open backlog hypotheses automatically.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {recentRsiRuns.slice(0, 5).map((run, idx) => {
                  const st = String(run.status || "unknown").toLowerCase();
                  const stTone =
                    st === "merged"
                      ? "ok"
                      : st === "ready_to_merge"
                      ? "gold"
                      : st === "failed" || st === "rejected" || st === "rolled_back"
                      ? "err"
                      : "cyan";
                  return (
                    <li
                      key={run.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-0.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-[10.5px] text-[var(--cel-text-2)]">
                          RSI #{run.id ?? idx + 1}
                        </span>
                        <StatusChip label={st.replace(/_/g, " ")} tone={stTone} size="sm" />
                      </div>
                      <div className="text-[var(--cel-text-1)] truncate" title={run.title || run.slug || ""}>
                        {run.title || run.slug || "RSI upgrade"}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
            {lastTribunal.length > 0 && (
              <div className="pt-1 border-t border-[var(--cel-hairline)] text-[10.5px] font-mono text-[var(--cel-text-3)] truncate">
                Last Tribunal: RSI #{lastTribunal[lastTribunal.length - 1]?.run_id} →{" "}
                {String(lastTribunal[lastTribunal.length - 1]?.decision || "").replace(/_/g, " ")}
              </div>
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
                No Red-Team proof probes logged yet. Ronova rotates core subsystems to falsify edge-case bugs.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {recentArena.slice(0, 3).map((ar, idx) => {
                  const v = String(ar.verdict || "UNKNOWN").toUpperCase();
                  const vTone = v === "HARDENED" ? "ok" : v === "CONDITIONAL" ? "warn" : "err";
                  return (
                    <li
                      key={ar.id ?? idx}
                      className="rounded border border-[var(--cel-hairline)] px-2.5 py-1.5 text-[11.5px] space-y-0.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <StatusChip label={v} tone={vTone} size="sm" />
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                          {ar.probe_passed === true
                            ? "probe pass"
                            : ar.probe_passed === false
                            ? "probe FAIL"
                            : "no probe"}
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
      </section>

      {/* 4-Phase Self-Sustaining Metabolism Loop + Daemon Control */}
      <section className="cel-panel p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <Sparkles className="w-4 h-4 text-[var(--cel-gold)] shrink-0" />
            <h3 className="cel-pane-title truncate">
              Ouroboros 4-Phase Self-Sustaining Metabolism ({data?.ouroboros?.total_cycles ?? 0} cycles)
            </h3>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <span className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
              Cadence {cadenceMin}m
            </span>
            <button
              type="button"
              onClick={() => void updateOuroborosConfig({ enabled: !daemonEnabled })}
              className="cel-btn px-3 py-1 text-[11px] font-medium"
              style={
                daemonEnabled
                  ? {
                      borderColor: "var(--cel-state-ok-line)",
                      backgroundColor: "var(--cel-state-ok-soft)",
                      color: "var(--cel-state-ok)",
                    }
                  : undefined
              }
            >
              {daemonEnabled ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
              {daemonEnabled ? "Autonomous Daemon ON" : "Daemon Paused"}
            </button>
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2 items-stretch">
          {METABOLISM_PHASES.map((p, idx) => {
            const isActivePhase = activeCycleRun !== null && idx === livePhaseInfo.activeIdx;
            const isCompletedPhase =
              activeCycleRun !== null &&
              (idx < livePhaseInfo.activeIdx || (idx === livePhaseInfo.activeIdx && livePhaseInfo.status === "completed"));
            const isFailedPhase =
              activeCycleRun !== null && idx === livePhaseInfo.activeIdx && livePhaseInfo.status === "failed";

            const borderColor = isFailedPhase
              ? "var(--cel-state-err-line)"
              : isActivePhase
              ? "var(--cel-gold-line)"
              : isCompletedPhase
              ? "var(--cel-state-ok-line)"
              : "var(--cel-hairline)";
            const bgColor = isActivePhase
              ? "var(--cel-gold-soft)"
              : isCompletedPhase
              ? "var(--cel-state-ok-soft)"
              : "var(--cel-void)";

            return (
              <div key={p.id} className="flex items-center gap-1.5 min-w-0">
                <div
                  className="flex-1 h-full p-3 rounded-[var(--cel-r-control)] border transition-colors space-y-1.5"
                  style={{ borderColor, backgroundColor: bgColor }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className="cel-telemetry"
                      style={{
                        color: isFailedPhase
                          ? "var(--cel-state-err)"
                          : isActivePhase
                          ? "var(--cel-gold)"
                          : isCompletedPhase
                          ? "var(--cel-state-ok)"
                          : "var(--cel-text-3)",
                      }}
                    >
                      PHASE {p.step}
                    </span>
                    {isActivePhase && livePhaseInfo.status === "running" && (
                      <OrbitalBeacon phase="cycle_phase" tone="gold" size={14} />
                    )}
                    {isCompletedPhase && (
                      <CheckCircle2 className="w-3.5 h-3.5 text-[var(--cel-state-ok)]" />
                    )}
                    {isFailedPhase && (
                      <XCircle className="w-3.5 h-3.5 text-[var(--cel-state-err)]" />
                    )}
                  </div>
                  <div className="text-[12.5px] font-semibold text-[var(--cel-text-1)] leading-snug">
                    {p.title}
                  </div>
                  <div className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
                    {phaseStats[p.id]}
                  </div>
                </div>
                {idx < METABOLISM_PHASES.length - 1 && (
                  <ArrowRight
                    className="w-3.5 h-3.5 text-[var(--cel-text-4)] hidden lg:block shrink-0"
                    aria-hidden="true"
                  />
                )}
              </div>
            );
          })}
        </div>

        {/* Recent Metabolism Cycles History */}
        {recentCycles.length > 0 && (
          <div className="pt-2 border-t border-[var(--cel-hairline)] space-y-1.5">
            <span className="cel-telemetry">RECENT METABOLISM CYCLES</span>
            <div className="flex flex-wrap gap-1.5">
              {recentCycles.slice(0, 6).map((c, i) => {
                const st = String(c.status || "ok").toLowerCase();
                const ok = st === "ok" || st === "completed" || Boolean(c.ok);
                return (
                  <span
                    key={String(c.cycle_id ?? i)}
                    className="px-2 py-1 rounded-[var(--cel-r-chip)] border border-[var(--cel-hairline)] bg-[var(--cel-void)] font-mono tabular-nums text-[10.5px] text-[var(--cel-text-2)] inline-flex items-center gap-1.5"
                  >
                    <span
                      className="w-1.5 h-1.5 rounded-full shrink-0"
                      style={{ backgroundColor: ok ? "var(--cel-state-ok)" : "var(--cel-state-err)" }}
                    />
                    #{String(c.cycle_id ?? i + 1)} · {String(c.trigger || "manual")} · {String(c.status || "ok")}
                  </span>
                );
              })}
            </div>
          </div>
        )}
      </section>

      {/* Bottom 2-Column Telemetry Grid: Governor + Sentinel/Immune */}
      <div className={`grid gap-4 ${isCompactStage ? "grid-cols-1" : "grid-cols-1 lg:grid-cols-2"}`}>
        {/* Compute Governor & Survival Shield */}
        <section className="cel-panel p-4 space-y-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="cel-pane-title inline-flex items-center gap-1.5">
              <Cpu className="w-4 h-4 text-[var(--cel-cyan)]" />
              Compute Governor &amp; Survival Shield
            </span>
            <StatusChip
              label={`${data?.governor?.cache_hits ?? 0} HITS · $${Number(
                data?.governor?.est_usd_saved ?? 0
              ).toFixed(3)} SAVED`}
              tone="ok"
              size="sm"
            />
          </div>

          <div className="grid grid-cols-2 gap-2">
            {GOV_MODES.map((m) => {
              const active = govMode === m.id;
              return (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => void setGovernorMode(m.id)}
                  aria-pressed={active}
                  className="p-2.5 rounded-[var(--cel-r-control)] border text-left transition"
                  style={{
                    backgroundColor: active ? "var(--cel-cyan-soft)" : "var(--cel-void)",
                    borderColor: active ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                    color: active ? "var(--cel-text-1)" : "var(--cel-text-2)",
                  }}
                >
                  <div className="flex items-center justify-between gap-1.5">
                    <span className="text-[12px] font-semibold">{m.label}</span>
                    {active && (
                      <span
                        className="w-1.5 h-1.5 rounded-full shrink-0"
                        style={{ backgroundColor: "var(--cel-cyan)" }}
                      />
                    )}
                  </div>
                  <div className="text-[10.5px] text-[var(--cel-text-3)] mt-0.5">{m.desc}</div>
                </button>
              );
            })}
          </div>

          <div className="pt-2 border-t border-[var(--cel-hairline)] space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12px] text-[var(--cel-text-2)]">Daily USD Budget</span>
              <div className="flex items-center gap-1.5">
                <input
                  value={budgetDraft}
                  onChange={(e) => setBudgetDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void handleSaveBudget();
                  }}
                  aria-label="Daily USD budget"
                  className="cel-input w-20 px-2 py-1 font-mono tabular-nums text-right"
                />
                <button
                  type="button"
                  disabled={savingBudget}
                  onClick={() => void handleSaveBudget()}
                  className="cel-btn cel-btn-cyan px-3 py-1 text-[11.5px] font-semibold"
                >
                  Save
                </button>
              </div>
            </div>

            <div className="h-[4px] rounded-[1px] bg-[var(--cel-void)] border border-[var(--cel-hairline)] overflow-hidden">
              <div
                className="h-full transition-all duration-300"
                style={{
                  width: `${budgetPct}%`,
                  backgroundColor:
                    budgetPct >= 90
                      ? "var(--cel-state-err)"
                      : budgetPct >= 70
                      ? "var(--cel-state-warn)"
                      : "var(--cel-state-ok)",
                }}
              />
            </div>

            <div className="flex justify-between text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
              <span>Spent today: ${spend.toFixed(4)}</span>
              <span>Limit: ${budget.toFixed(2)} ({budgetPct}%)</span>
            </div>
          </div>
        </section>

        {/* Capability Sentinel & Immune Ledger */}
        <section className="cel-panel p-4 space-y-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="cel-pane-title inline-flex items-center gap-1.5">
              <Activity className="w-4 h-4 text-[var(--cel-state-ok)]" />
              Capability Sentinel &amp; Immune Ledger
            </span>
            <div className="flex items-center gap-2 font-mono tabular-nums text-[10.5px] text-[var(--cel-text-3)]">
              {data?.sentinel?.latest?.regression_detected && (
                <StatusChip label="REGRESSION" tone="err" dot size="sm" />
              )}
              <span>Healed: {data?.immune?.total_healed ?? 0}</span>
            </div>
          </div>

          {/* Exact Playwright SVG Label via TelemetrySparkline */}
          <TelemetrySparkline
            points={sparkPoints}
            min={0}
            max={100}
            tone="ok"
            height={92}
            referenceLines={[50, 75, 90]}
            ariaLabel="Sentinel IQ Trend Sparkline"
            emptyLabel="Awaiting Sentinel benchmark samples"
          />

          {/* 6 Sentinel Probes Grid */}
          <div className="space-y-1.5">
            <span className="cel-telemetry">
              SENTINEL PROBES ({probes.filter((p) => p.ok).length}/{probes.length || 6})
            </span>
            {probes.length === 0 ? (
              <div className="py-2.5 px-3 rounded-[var(--cel-r-control)] border border-dashed border-[var(--cel-hairline)] text-[11.5px] text-[var(--cel-text-3)]">
                Run Sentinel Benchmark to verify all 6 core subsystems.
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
                {probes.map((pr) => (
                  <div
                    key={pr.name}
                    title={pr.detail || (pr.ok ? "Probe nominal" : "Probe failed")}
                    className="px-2.5 py-1.5 rounded-[var(--cel-r-chip)] border font-mono text-[10.5px] flex items-center justify-between gap-2 min-w-0"
                    style={{
                      backgroundColor: pr.ok ? "var(--cel-state-ok-soft)" : "var(--cel-state-err-soft)",
                      borderColor: pr.ok ? "var(--cel-state-ok-line)" : "var(--cel-state-err-line)",
                      color: pr.ok ? "var(--cel-state-ok)" : "var(--cel-state-err)",
                    }}
                  >
                    <span className="inline-flex items-center gap-1 min-w-0">
                      {pr.ok ? (
                        <CheckCircle2 className="w-3 h-3 shrink-0" />
                      ) : (
                        <XCircle className="w-3 h-3 shrink-0" />
                      )}
                      <span className="truncate">{pr.name}</span>
                    </span>
                    {typeof pr.duration_ms === "number" && pr.duration_ms > 0 && (
                      <span className="tabular-nums opacity-75 shrink-0">{pr.duration_ms}ms</span>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Searchable / Filterable Immune Ledger */}
          <div className="pt-2 border-t border-[var(--cel-hairline)] space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1">
                {(["all", "incidents", "clusters"] as const).map((k) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setLedgerFilter(k)}
                    className={`px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition ${
                      ledgerFilter === k
                        ? "border-[var(--cel-cyan-line)] bg-[var(--cel-cyan-soft)] text-[var(--cel-cyan)]"
                        : "border-[var(--cel-hairline)] bg-[var(--cel-void)] text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]"
                    }`}
                  >
                    {k}
                  </button>
                ))}
              </div>

              <div className="relative flex-1 min-w-[140px] max-w-[220px]">
                <Search className="w-3 h-3 text-[var(--cel-text-3)] absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  value={ledgerQuery}
                  onChange={(e) => setLedgerQuery(e.target.value)}
                  placeholder="Filter immune ledger…"
                  aria-label="Filter immune ledger"
                  className="cel-input w-full pl-6 pr-2 py-1 text-[11px]"
                />
              </div>
            </div>

            <div className="space-y-1 max-h-32 overflow-y-auto pr-0.5">
              {ledgerRows.length === 0 ? (
                <div className="text-[11.5px] text-[var(--cel-text-3)] py-2">
                  {incidents.length === 0 && clusters.length === 0
                    ? "Immune ledger nominal — zero unresolved faults."
                    : "No ledger entries match your filter."}
                </div>
              ) : (
                ledgerRows.slice(0, 12).map((row) => (
                  <div
                    key={row.id}
                    className="px-2.5 py-1.5 rounded-[var(--cel-r-chip)] bg-[var(--cel-void)] border border-[var(--cel-hairline)] flex items-center justify-between gap-2 text-[11px] font-mono"
                  >
                    <div className="flex items-center gap-1.5 min-w-0">
                      {row.kind === "cluster" ? (
                        <ShieldAlert className="w-3 h-3 text-[var(--cel-state-warn)] shrink-0" />
                      ) : (
                        <CheckCircle2 className="w-3 h-3 text-[var(--cel-state-ok)] shrink-0" />
                      )}
                      <span className="text-[var(--cel-text-2)] truncate">{row.label}</span>
                    </div>
                    <span className="text-[10px] text-[var(--cel-text-3)] shrink-0 tabular-nums">
                      {row.detail || row.status}
                    </span>
                  </div>
                ))
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
