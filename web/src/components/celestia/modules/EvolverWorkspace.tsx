import { useEffect, useMemo, useState } from "react";
import { ArrowUpRight, CheckCircle2, Dna, GitCommitHorizontal, RefreshCw, RotateCcw } from "lucide-react";
import { isCelestiaPhaseTerminal, useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type { CelestiaRunRecord, PromptGenome } from "../../../types";
import { EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import {
  OrbitalBeacon,
  PhaseTelemetryRibbon,
  StatusChip,
  TelemetrySparkline,
} from "../CelestiaPrimitives";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import type { CelestiaModuleSlotProps, EvolverLineageInspectorProps } from "../types";

function ActiveEvolverRibbon({ run }: { run: CelestiaRunRecord }) {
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
      entityId="life"
      pollingActive={pollingActive}
      onCancel={(id) => void cancelCelestiaRun(id)}
      onRetry={(id) => void retryCelestiaRun(id)}
      onCheckStatus={() => void resyncCelestiaJobs()}
    />
  );
}

interface DiffLine {
  kind: "same" | "add" | "del";
  text: string;
}

/** Lightweight line diff comparing candidate historical genome vs active champion. */
function computeLineDiff(baseText: string, nextText: string): DiffLine[] {
  const a = String(baseText || "").split(/\r?\n/);
  const b = String(nextText || "").split(/\r?\n/);
  const aSet = new Set(a);
  const bSet = new Set(b);
  const lines: DiffLine[] = [];
  const maxLen = Math.max(a.length, b.length);
  if (a.join("\n") === b.join("\n")) {
    return a.map((text) => ({ kind: "same", text }));
  }
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      lines.push({ kind: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (i < a.length && !bSet.has(a[i])) {
      lines.push({ kind: "del", text: a[i] });
      i += 1;
    } else if (j < b.length && !aSet.has(b[j])) {
      lines.push({ kind: "add", text: b[j] });
      j += 1;
    } else if (i < a.length) {
      lines.push({ kind: "del", text: a[i] });
      i += 1;
    } else if (j < b.length) {
      lines.push({ kind: "add", text: b[j] });
      j += 1;
    }
    if (lines.length > maxLen * 2 + 20) break;
  }
  return lines;
}

function formatWinRate(rate?: number): string {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return "—";
  const pct = rate <= 1 ? rate * 100 : rate;
  return `${Math.round(pct)}%`;
}

function formatTokens(tok?: number): string {
  if (typeof tok !== "number" || !Number.isFinite(tok) || tok <= 0) return "—";
  return Math.round(tok).toLocaleString();
}

export function EvolverWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const evolverStatus = useWorkbenchStore((s) => s.evolverStatus);
  const loading = useWorkbenchStore((s) => s.evolverLoading);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const refreshEvolver = useWorkbenchStore((s) => s.refreshEvolver);
  const startEvolverDomain = useWorkbenchStore((s) => s.startEvolverDomain);
  const rollbackEvolverDomain = useWorkbenchStore((s) => s.rollbackEvolverDomain);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);

  const selectedEvolverDomain = useCelestiaLayoutStore((s) => s.selectedEvolverDomain);
  const selectEvolverDomain = useCelestiaLayoutStore((s) => s.selectEvolverDomain);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);

  const [curveScope, setCurveScope] = useState<"all" | "selected">("all");
  const [rollingDomain, setRollingDomain] = useState<string | null>(null);

  useEffect(() => {
    void refreshEvolver(Boolean(evolverStatus));
  }, [refreshEvolver]); // eslint-disable-line react-hooks/exhaustive-deps

  const champions = evolverStatus?.champions || [];
  const lineageByDomain = evolverStatus?.lineage_by_domain || {};
  const recentRuns = evolverStatus?.recent_runs || [];
  const totalGenerations = evolverStatus?.total_generations ?? 0;

  // Keep selected domain valid when champions load
  useEffect(() => {
    if (champions.length === 0) return;
    if (!champions.some((c) => c.domain === selectedEvolverDomain)) {
      selectEvolverDomain(champions[0].domain, false);
    }
  }, [champions, selectedEvolverDomain, selectEvolverDomain]);

  // Active async Evolver runs keyed by domain
  const activeRunByDomain = useMemo(() => {
    const map = new Map<string, CelestiaRunRecord>();
    for (const id of celestiaRunOrder) {
      const r = celestiaRuns[id];
      if (!r || r.kind !== "evolver" || isCelestiaPhaseTerminal(r.phase)) continue;
      if (r.domain && !map.has(r.domain)) {
        map.set(r.domain, r);
      }
    }
    return map;
  }, [celestiaRunOrder, celestiaRuns]);

  const activeEvolverRuns = useMemo(() => Array.from(activeRunByDomain.values()), [activeRunByDomain]);

  // Fitness progression curve points
  const curveSeries = useMemo(() => {
    const pts: number[] = [];
    if (curveScope === "selected" && selectedEvolverDomain) {
      const list = lineageByDomain[selectedEvolverDomain] || [];
      [...list]
        .sort((a, b) => Number(a.generation || 0) - Number(b.generation || 0))
        .forEach((g) => pts.push(Number(g.fitness_score || 0)));
    } else {
      Object.values(lineageByDomain).forEach((list) => {
        list.forEach((g) => pts.push(Number(g.fitness_score || 0)));
      });
    }
    if (pts.length === 0) {
      champions.forEach((c) => pts.push(Number(c.fitness_score || 0)));
    }
    return pts;
  }, [curveScope, selectedEvolverDomain, lineageByDomain, champions]);

  const curveStats = useMemo(() => {
    if (curveSeries.length === 0) return { peak: 0, latest: 0, mean: 0 };
    const peak = Math.max(...curveSeries);
    const latest = curveSeries[curveSeries.length - 1];
    const mean = curveSeries.reduce((a, b) => a + b, 0) / curveSeries.length;
    return { peak, latest, mean };
  }, [curveSeries]);

  const handleRollback = async (domain: string) => {
    setRollingDomain(domain);
    try {
      await rollbackEvolverDomain(domain);
    } finally {
      setRollingDomain(null);
    }
  };

  const isCompact = density === "compact" || isCompactStage;
  const lifeMeta = resolveEntityVisual("life");

  return (
    <div
      className={`flex-1 overflow-y-auto ${isCompact ? "p-3 space-y-3" : "p-5 space-y-5"}`}
      data-module="evolver"
    >
      {/* Header & Compact Inline Naberius Attribution */}
      <div className="cel-panel px-4 py-3 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="cel-deck-title">Evolution Lab</h3>
            <StatusChip label={`${totalGenerations} GENS`} tone="autonomy" size="sm" />
            <StatusChip label={`${champions.length} DOMAINS`} tone="neutral" size="sm" />
          </div>
          <p className="text-[12px] text-[var(--cel-text-2)]">
            Autonomous prompt genome mutation, champion benchmarking, and instant lineage rollback.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {!isCompactStage && (
            <div
              className="inline-flex items-center gap-1.5 pl-2 pr-1 py-1 rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-elevated)] text-[11px]"
              title={`${lifeMeta.name} — Prompt evolution & synthesis domain`}
            >
              <EntitySigil entityId="life" size={12} />
              <button
                type="button"
                onClick={() => {
                  openChamberSession("life");
                  openChamberFor("life", "inspector");
                }}
                className="font-mono text-[11px] hover:underline"
                style={{ color: lifeMeta.accentVar }}
              >
                @naberius
              </button>
              <button
                type="button"
                onClick={() => openCelestiaTab("throne", "life")}
                className="p-1 rounded-[var(--cel-r-chip)] text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)] hover:bg-[var(--cel-hover)]"
                aria-label="Inspect Naberius on Throne"
                title="View on Throne"
              >
                <ArrowUpRight className="w-3 h-3" />
              </button>
            </div>
          )}

          <button
            type="button"
            onClick={() => void refreshEvolver(false)}
            className="cel-btn px-3 py-1.5 text-[12px]"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "cel-orbit-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      {/* Live Evolver Run Ribbons */}
      {activeEvolverRuns.length > 0 && (
        <div className="space-y-2">
          {activeEvolverRuns.map((run) => (
            <ActiveEvolverRibbon key={run.runId} run={run} />
          ))}
        </div>
      )}

      {/* Primary Analytical Panel: Fitness Progression Curve */}
      <section className="cel-reticle-frame overflow-hidden">
        <div className="cel-coord-bar">
          <span>
            EVOLVER · FITNESS PROGRESSION{" "}
            {curveScope === "selected" && selectedEvolverDomain
              ? `(${selectedEvolverDomain.toUpperCase()})`
              : "(ALL DOMAINS)"}
          </span>
          <div className="flex items-center gap-3 shrink-0">
            <span>PEAK {Math.round(curveStats.peak)}</span>
            <span>MEAN {Math.round(curveStats.mean)}</span>
            <span>LATEST {Math.round(curveStats.latest)}</span>
          </div>
        </div>

        <div className={`${isCompact ? "p-3 space-y-2.5" : "p-4 space-y-3"}`}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h4 className="cel-pane-title">Fitness Progression Curve</h4>
              <span className="text-[11px] font-mono text-[var(--cel-text-3)] tabular-nums">
                Total Generations: {totalGenerations} · Samples: {curveSeries.length}
              </span>
            </div>

            <div className="inline-flex items-center rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-void)] p-0.5">
              <button
                type="button"
                onClick={() => setCurveScope("all")}
                className={`px-2.5 py-1 rounded-[var(--cel-r-chip)] text-[11px] font-mono transition ${
                  curveScope === "all"
                    ? "bg-[var(--cel-elevated)] text-[var(--cel-text-1)]"
                    : "text-[var(--cel-text-3)] hover:text-[var(--cel-text-2)]"
                }`}
              >
                ALL
              </button>
              <button
                type="button"
                onClick={() => setCurveScope("selected")}
                disabled={!selectedEvolverDomain}
                className={`px-2.5 py-1 rounded-[var(--cel-r-chip)] text-[11px] font-mono uppercase transition disabled:opacity-40 ${
                  curveScope === "selected"
                    ? "bg-[var(--cel-elevated)] text-[var(--cel-gold)]"
                    : "text-[var(--cel-text-3)] hover:text-[var(--cel-text-2)]"
                }`}
              >
                {selectedEvolverDomain || "DOMAIN"}
              </button>
            </div>
          </div>

          <TelemetrySparkline
            points={curveSeries}
            min={0}
            max={100}
            tone="gold"
            height={isCompact ? 96 : 124}
            referenceLines={[25, 50, 75]}
            ariaLabel="Prompt Fitness Progression Curve"
            emptyLabel="Evolve a domain to plot fitness progression"
          />

          <div className="flex items-center justify-between text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
            <span>EARLIEST</span>
            <span>GENERATION SEQUENCE</span>
            <span>LATEST ({Math.round(curveStats.latest)} PTS)</span>
          </div>
        </div>
      </section>

      {/* Domain Champions Grid */}
      {loading && champions.length === 0 ? (
        <div
          className={`grid gap-3 ${isCompactStage ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2"}`}
          aria-busy="true"
          aria-label="Loading domain champions"
        >
          {[0, 1, 2, 3].map((i) => (
            <div key={i} className="cel-panel p-4 space-y-3">
              <div className="cel-skeleton-bar w-1/3" />
              <div className="cel-skeleton-bar w-full" />
              <div className="cel-skeleton-bar w-5/6" />
            </div>
          ))}
        </div>
      ) : champions.length === 0 ? (
        <div className="cel-panel cel-dot-grid p-8 text-center space-y-2">
          <div className="cel-telemetry inline-flex items-center gap-1.5">
            <Dna className="w-3.5 h-3.5 text-[var(--cel-state-autonomy)]" />
            GENOME POOL EMPTY
          </div>
          <p className="text-[12.5px] text-[var(--cel-text-2)]">
            Prompt evolution champions will appear once the evolver registry initializes.
          </p>
        </div>
      ) : (
        <div
          className={`grid gap-3 ${
            isCompactStage ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2 2xl:grid-cols-3"
          }`}
        >
          {champions.map((champ) => {
            const activeRun = activeRunByDomain.get(champ.domain);
            const isBusy = Boolean(activeRun) || rollingDomain === champ.domain;
            const isSelected = selectedEvolverDomain === champ.domain;
            const fit = Math.max(0, Math.min(100, Math.round(Number(champ.fitness_score || 0))));
            const lineageCount = (lineageByDomain[champ.domain] || []).length;

            return (
              <article
                key={champ.domain}
                role="button"
                tabIndex={0}
                onClick={() => selectEvolverDomain(champ.domain, true)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    selectEvolverDomain(champ.domain, true);
                  }
                }}
                className="cel-panel flex flex-col justify-between gap-3 p-4 text-left cursor-pointer transition hover:border-[var(--cel-hairline-strong)] focus:outline-none focus:ring-1 focus:ring-[var(--cel-cyan-line)]"
                style={{
                  borderColor: activeRun
                    ? "var(--cel-state-autonomy-line)"
                    : isSelected
                    ? "var(--cel-cyan-line)"
                    : undefined,
                }}
              >
                <div className="space-y-2.5 min-w-0">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {activeRun ? (
                        <OrbitalBeacon phase={activeRun.phase} tone="autonomy" size={14} />
                      ) : (
                        <Dna
                          className="w-3.5 h-3.5 shrink-0"
                          style={{ color: isSelected ? "var(--cel-cyan)" : "var(--cel-state-autonomy)" }}
                        />
                      )}
                      <span className="text-[13px] font-semibold capitalize text-[var(--cel-text-1)] truncate">
                        {champ.domain}
                      </span>
                    </div>
                    <StatusChip
                      label={`GEN ${champ.generation} · ${fit} PTS`}
                      tone={activeRun ? "autonomy" : isSelected ? "cyan" : "gold"}
                      size="sm"
                    />
                  </div>

                  {/* Fitness Bar */}
                  <div className="h-[3px] w-full rounded-[1px] bg-[var(--cel-void)] border border-[var(--cel-hairline)] overflow-hidden">
                    <div
                      className="h-full transition-all duration-300"
                      style={{
                        width: `${Math.max(4, fit)}%`,
                        backgroundColor:
                          fit >= 80 ? "var(--cel-state-ok)" : fit >= 55 ? "var(--cel-gold)" : "var(--cel-iris)",
                      }}
                    />
                  </div>

                  {/* Mini Tabular Telemetry */}
                  <div className="grid grid-cols-3 gap-1.5 text-[10.5px] font-mono tabular-nums">
                    <div className="px-2 py-1 rounded-[var(--cel-r-chip)] bg-[var(--cel-void)] border border-[var(--cel-hairline)]">
                      <span className="block text-[10px] text-[var(--cel-text-3)]">WIN</span>
                      <span className="text-[var(--cel-text-1)]">{formatWinRate(champ.win_rate)}</span>
                    </div>
                    <div className="px-2 py-1 rounded-[var(--cel-r-chip)] bg-[var(--cel-void)] border border-[var(--cel-hairline)]">
                      <span className="block text-[10px] text-[var(--cel-text-3)]">TOKENS</span>
                      <span className="text-[var(--cel-text-1)]">{formatTokens(champ.avg_tokens)}</span>
                    </div>
                    <div className="px-2 py-1 rounded-[var(--cel-r-chip)] bg-[var(--cel-void)] border border-[var(--cel-hairline)]">
                      <span className="block text-[10px] text-[var(--cel-text-3)]">LINEAGE</span>
                      <span className="text-[var(--cel-text-1)]">{lineageCount || 1}</span>
                    </div>
                  </div>

                  <div className="bg-[var(--cel-void)] border border-[var(--cel-hairline)] rounded-[var(--cel-r-control)] px-2.5 py-2">
                    <p className="text-[11px] font-mono text-[var(--cel-text-2)] line-clamp-3 leading-[1.45]">
                      {champ.prompt_text}
                    </p>
                  </div>
                </div>

                <div
                  className="flex items-center justify-between gap-2 pt-2.5 border-t border-[var(--cel-hairline)]"
                  onClick={(e) => e.stopPropagation()}
                >
                  <button
                    type="button"
                    disabled={isBusy || champ.generation <= 0}
                    onClick={() => void handleRollback(champ.domain)}
                    className="cel-btn px-2.5 py-1 text-[11px]"
                  >
                    <RotateCcw className="w-3 h-3" />
                    Rollback
                  </button>

                  <div className="flex items-center gap-1.5">
                    {isSelected && (
                      <StatusChip label="INSPECT" tone="cyan" size="sm" />
                    )}
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => {
                        selectEvolverDomain(champ.domain, false);
                        void startEvolverDomain(champ.domain);
                      }}
                      className="cel-btn cel-btn-gold px-3 py-1 text-[11px] font-semibold"
                    >
                      {activeRun ? (
                        <OrbitalBeacon phase={activeRun.phase} tone="gold" size={14} />
                      ) : (
                        <Dna className="w-3 h-3" />
                      )}
                      Evolve
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* Recent Evolution Runs History */}
      {recentRuns.length > 0 && (
        <section className="cel-panel overflow-hidden">
          <div className="cel-coord-bar">
            <span>RECENT EVOLUTION RUNS</span>
            <span>{recentRuns.length} RECORDED</span>
          </div>
          <div className="divide-y divide-[var(--cel-hairline)] max-h-52 overflow-y-auto">
            {recentRuns.slice(0, 8).map((r, idx) => {
              const domainName = String(r.domain || "—");
              const promoted = Boolean(r.promoted);
              const delta = r.delta_score ?? r.delta ?? null;
              return (
                <div
                  key={String(r.run_id ?? idx)}
                  className="px-3.5 py-2 flex flex-wrap items-center justify-between gap-2 text-[11.5px] hover:bg-[var(--cel-hover)]"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <GitCommitHorizontal className="w-3.5 h-3.5 text-[var(--cel-text-3)] shrink-0" />
                    <button
                      type="button"
                      onClick={() => selectEvolverDomain(domainName, true)}
                      className="font-semibold capitalize text-[var(--cel-text-1)] hover:text-[var(--cel-cyan)] truncate"
                    >
                      {domainName}
                    </button>
                    <span className="text-[var(--cel-text-3)] font-mono text-[10.5px] truncate">
                      {String(r.mutation_notes || r.summary || r.status || "evaluation")}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 shrink-0 font-mono tabular-nums text-[10.5px]">
                    {delta !== null && delta !== undefined && (
                      <span
                        style={{
                          color: Number(delta) >= 0 ? "var(--cel-state-ok)" : "var(--cel-state-err)",
                        }}
                      >
                        {Number(delta) >= 0 ? "+" : ""}
                        {Number(delta).toFixed(1)}
                      </span>
                    )}
                    <StatusChip
                      label={promoted ? "PROMOTED" : "RETAINED"}
                      tone={promoted ? "ok" : "neutral"}
                      size="sm"
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      )}
    </div>
  );
}

/* ============================================================================
   EvolverLineageInspector — Right Inspector Domain Lineage & Prompt Diff
   ============================================================================ */

export function EvolverLineageInspector({ domain }: EvolverLineageInspectorProps) {
  const evolverStatus = useWorkbenchStore((s) => s.evolverStatus);
  const rollbackEvolverDomain = useWorkbenchStore((s) => s.rollbackEvolverDomain);
  const startEvolverDomain = useWorkbenchStore((s) => s.startEvolverDomain);
  const selectedEvolverDomain = useCelestiaLayoutStore((s) => s.selectedEvolverDomain);
  const selectEvolverDomain = useCelestiaLayoutStore((s) => s.selectEvolverDomain);

  const champions = evolverStatus?.champions || [];
  const lineageByDomain = evolverStatus?.lineage_by_domain || {};

  const activeDomain =
    domain || selectedEvolverDomain || champions[0]?.domain || "";

  const activeChampion: PromptGenome | undefined = useMemo(
    () => champions.find((c) => c.domain === activeDomain),
    [champions, activeDomain]
  );

  const lineage: PromptGenome[] = useMemo(() => {
    const raw = lineageByDomain[activeDomain] || [];
    if (raw.length > 0) {
      return [...raw].sort((a, b) => Number(b.generation || 0) - Number(a.generation || 0));
    }
    return activeChampion ? [activeChampion] : [];
  }, [lineageByDomain, activeDomain, activeChampion]);

  const sparkPts = useMemo(() => {
    return [...lineage]
      .sort((a, b) => Number(a.generation || 0) - Number(b.generation || 0))
      .map((g) => Number(g.fitness_score || 0));
  }, [lineage]);

  const [compareGenomeId, setCompareGenomeId] = useState<number | null>(null);
  const [rollingId, setRollingId] = useState<number | null>(null);

  // Pick most recent non-champion genome as default diff target
  useEffect(() => {
    const fallback = lineage.find((g) => g.id !== activeChampion?.id) || lineage[0] || null;
    setCompareGenomeId(fallback ? fallback.id : null);
  }, [activeDomain, activeChampion?.id, lineage.length]); // eslint-disable-line react-hooks/exhaustive-deps

  const comparedGenome = useMemo(() => {
    if (compareGenomeId === null) return null;
    return lineage.find((g) => g.id === compareGenomeId) || null;
  }, [lineage, compareGenomeId]);

  const diffLines = useMemo(() => {
    if (!activeChampion || !comparedGenome) return [];
    if (activeChampion.id === comparedGenome.id) {
      return String(activeChampion.prompt_text || "")
        .split(/\r?\n/)
        .map((text) => ({ kind: "same" as const, text }));
    }
    return computeLineDiff(comparedGenome.prompt_text, activeChampion.prompt_text);
  }, [activeChampion, comparedGenome]);

  const handleRollbackTo = async (genomeId: number) => {
    if (!activeDomain) return;
    setRollingId(genomeId);
    try {
      await rollbackEvolverDomain(activeDomain, genomeId);
    } finally {
      setRollingId(null);
    }
  };

  if (!evolverStatus || champions.length === 0) {
    return (
      <div className="p-4 text-[12px] text-[var(--cel-text-3)]">
        No prompt evolution lineage available yet. Select a domain in Evolution Lab once loaded.
      </div>
    );
  }

  return (
    <div className="p-3.5 space-y-4 text-[12px]">
      {/* Domain Selector & Header */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry">DOMAIN LINEAGE</span>
          {activeChampion && (
            <StatusChip
              label={`GEN ${activeChampion.generation} ACTIVE`}
              tone="ok"
              size="sm"
            />
          )}
        </div>

        <div className="flex items-center gap-1.5">
          <select
            aria-label="Inspect evolver domain"
            value={activeDomain}
            onChange={(e) => selectEvolverDomain(e.target.value, false)}
            className="cel-input flex-1 px-2.5 py-1.5 capitalize"
          >
            {champions.map((c) => (
              <option key={c.domain} value={c.domain}>
                {c.domain} (Gen {c.generation} · {Math.round(c.fitness_score)})
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => void startEvolverDomain(activeDomain)}
            className="cel-btn cel-btn-gold px-2.5 py-1.5 text-[11px] shrink-0"
            title={`Evolve ${activeDomain}`}
          >
            <Dna className="w-3 h-3" />
            Evolve
          </button>
        </div>

        <TelemetrySparkline
          points={sparkPts}
          min={0}
          max={100}
          tone="autonomy"
          height={72}
          referenceLines={[50, 75]}
          ariaLabel={`${activeDomain} fitness trend`}
          emptyLabel="Single baseline genome"
        />
      </div>

      {/* Lineage Genome List */}
      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <span className="cel-telemetry">GENOME HISTORY ({lineage.length})</span>
          <span className="text-[10px] font-mono text-[var(--cel-text-3)]">Click to compare</span>
        </div>

        <div className="space-y-1.5 max-h-56 overflow-y-auto pr-0.5">
          {lineage.map((g) => {
            const isChamp = Boolean(g.is_champion) || g.id === activeChampion?.id;
            const isPicked = comparedGenome?.id === g.id;
            return (
              <div
                key={g.id}
                role="button"
                tabIndex={0}
                onClick={() => setCompareGenomeId(g.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    setCompareGenomeId(g.id);
                  }
                }}
                className="p-2.5 rounded-[var(--cel-r-control)] border cursor-pointer transition space-y-1.5"
                style={{
                  backgroundColor: isPicked ? "var(--cel-elevated)" : "var(--cel-void)",
                  borderColor: isPicked
                    ? "var(--cel-cyan-line)"
                    : isChamp
                    ? "var(--cel-state-ok-line)"
                    : "var(--cel-hairline)",
                }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <span className="font-mono font-semibold text-[var(--cel-text-1)] tabular-nums">
                      Gen {g.generation}
                    </span>
                    {isChamp && <StatusChip label="CHAMPION" tone="ok" size="sm" />}
                  </div>
                  <span className="font-mono tabular-nums text-[11px] font-semibold text-[var(--cel-gold)] shrink-0">
                    {Number(g.fitness_score || 0).toFixed(1)} pts
                  </span>
                </div>

                {g.mutation_notes && (
                  <p className="text-[11px] text-[var(--cel-text-2)] leading-snug line-clamp-2">
                    {g.mutation_notes}
                  </p>
                )}

                <div className="flex items-center justify-between gap-2 text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                  <span>
                    WIN {formatWinRate(g.win_rate)} · TOK {formatTokens(g.avg_tokens)}
                  </span>
                  {!isChamp && (
                    <button
                      type="button"
                      disabled={rollingId !== null}
                      onClick={(e) => {
                        e.stopPropagation();
                        void handleRollbackTo(g.id);
                      }}
                      className="cel-btn px-2 py-0.5 text-[10.5px]"
                    >
                      <RotateCcw className="w-2.5 h-2.5" />
                      {rollingId === g.id ? "Restoring…" : "Restore"}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Active vs Historical Prompt Diff */}
      {activeChampion && comparedGenome && (
        <div className="space-y-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry">
              {comparedGenome.id === activeChampion.id
                ? `ACTIVE GEN ${activeChampion.generation} PROMPT`
                : `DIFF · GEN ${comparedGenome.generation} → GEN ${activeChampion.generation}`}
            </span>
            {comparedGenome.id === activeChampion.id ? (
              <CheckCircle2 className="w-3.5 h-3.5 text-[var(--cel-state-ok)]" />
            ) : (
              <button
                type="button"
                disabled={rollingId !== null}
                onClick={() => void handleRollbackTo(comparedGenome.id)}
                className="cel-btn cel-btn-gold px-2 py-0.5 text-[10.5px]"
              >
                <RotateCcw className="w-2.5 h-2.5" />
                Rollback to Gen {comparedGenome.generation}
              </button>
            )}
          </div>

          <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-void)] overflow-hidden">
            <div className="max-h-64 overflow-y-auto font-mono text-[11px] leading-relaxed divide-y divide-[var(--cel-hairline)]">
              {diffLines.map((line, i) => {
                const bg =
                  line.kind === "add"
                    ? "var(--cel-state-ok-soft)"
                    : line.kind === "del"
                    ? "var(--cel-state-err-soft)"
                    : "transparent";
                const fg =
                  line.kind === "add"
                    ? "var(--cel-state-ok)"
                    : line.kind === "del"
                    ? "var(--cel-state-err)"
                    : "var(--cel-text-2)";
                const prefix = line.kind === "add" ? "+" : line.kind === "del" ? "-" : " ";
                return (
                  <div
                    key={i}
                    className="px-2.5 py-1 whitespace-pre-wrap break-words flex gap-2"
                    style={{ backgroundColor: bg, color: fg }}
                  >
                    <span className="select-none opacity-75 shrink-0">{prefix}</span>
                    <span className="min-w-0 flex-1">{line.text || " "}</span>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
