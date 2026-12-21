import { useEffect, useMemo, useState } from "react";
import { ArrowUpRight, Filter, Play, RefreshCw, Sparkles, X } from "lucide-react";
import { useWorkbenchStore } from "../../../store";
import { EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { StatusChip } from "../CelestiaPrimitives";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import type { CelestiaModuleSlotProps } from "../types";
import type { ForesightPrediction } from "../../../types";

function formatActionLabel(kind: string): string {
  return String(kind || "action")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatRouteBadge(pred: ForesightPrediction): string {
  if (pred.route_hint === "memory") return "→ Memory";
  if (pred.route_hint === "runs") return "→ Runs";
  if (pred.route_hint) return `→ ${formatActionLabel(pred.route_hint)}`;
  if (pred.prompt_payload) return "→ Chat";
  return "Signal";
}

export function ForesightWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const predictions = useWorkbenchStore((s) => s.foresightPredictions);
  const weights = useWorkbenchStore((s) => s.foresightWeights);
  const loading = useWorkbenchStore((s) => s.foresightLoading);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const refreshForesight = useWorkbenchStore((s) => s.refreshForesight);
  const submitForesightFeedback = useWorkbenchStore((s) => s.submitForesightFeedback);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);

  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const [activeFilter, setActiveFilter] = useState<string>("all");

  useEffect(() => {
    void refreshForesight(activeWorkspace || "", predictions.length > 0);
  }, [activeWorkspace, refreshForesight]); // eslint-disable-line react-hooks/exhaustive-deps

  const timeMeta = resolveEntityVisual("time");
  const isCompact = density === "compact" || isCompactStage;

  // Sorted predictions (highest confidence first)
  const sortedPredictions = useMemo(() => {
    return [...predictions].sort((a, b) => Number(b.confidence || 0) - Number(a.confidence || 0));
  }, [predictions]);

  // Unique action kinds & signals for precision filtering
  const filterChips = useMemo(() => {
    const counts = new Map<string, { key: string; label: string; kind: "action" | "signal"; count: number }>();
    for (const pred of sortedPredictions) {
      if (pred.action_kind) {
        const key = `action:${pred.action_kind}`;
        const prev = counts.get(key);
        counts.set(key, {
          key,
          label: formatActionLabel(pred.action_kind),
          kind: "action",
          count: (prev?.count ?? 0) + 1,
        });
      }
      for (const sig of pred.signals || []) {
        const clean = String(sig || "").trim();
        if (!clean) continue;
        const key = `signal:${clean}`;
        const prev = counts.get(key);
        counts.set(key, {
          key,
          label: clean,
          kind: "signal",
          count: (prev?.count ?? 0) + 1,
        });
      }
    }
    return Array.from(counts.values())
      .sort((a, b) => {
        if (a.kind !== b.kind) return a.kind === "action" ? -1 : 1;
        if (b.count !== a.count) return b.count - a.count;
        return a.label.localeCompare(b.label);
      })
      .slice(0, 10);
  }, [sortedPredictions]);

  // Reset filter if active chip disappears after optimistic dismiss/execute
  useEffect(() => {
    if (activeFilter === "all") return;
    const stillExists = filterChips.some((c) => c.key === activeFilter);
    if (!stillExists) setActiveFilter("all");
  }, [activeFilter, filterChips]);

  const filteredPredictions = useMemo(() => {
    if (activeFilter === "all") return sortedPredictions;
    if (activeFilter.startsWith("action:")) {
      const target = activeFilter.slice(7);
      return sortedPredictions.filter((p) => p.action_kind === target);
    }
    if (activeFilter.startsWith("signal:")) {
      const target = activeFilter.slice(7);
      return sortedPredictions.filter((p) => (p.signals || []).includes(target));
    }
    return sortedPredictions;
  }, [sortedPredictions, activeFilter]);

  const sortedWeights = useMemo(() => {
    return [...weights].sort((a, b) => Number(b.weight || 0) - Number(a.weight || 0));
  }, [weights]);

  const handleAction = async (pred: ForesightPrediction, accepted: boolean) => {
    await submitForesightFeedback({
      prediction_id: pred.id,
      action_kind: pred.action_kind,
      accepted,
    });
    if (accepted) {
      if (pred.prompt_payload) {
        injectComposerPrompt(pred.prompt_payload);
      } else if (pred.route_hint === "memory") {
        setNav("memory");
      } else if (pred.route_hint === "runs") {
        setNav("runs");
      }
    }
  };

  const totalFeedback = useMemo(() => {
    return weights.reduce(
      (acc, w) => ({
        accepted: acc.accepted + Number(w.accepted || 0),
        dismissed: acc.dismissed + Number(w.dismissed || 0),
      }),
      { accepted: 0, dismissed: 0 }
    );
  }, [weights]);

  return (
    <div
      className={`flex-1 overflow-y-auto ${isCompact ? "p-3 space-y-3" : "p-5 space-y-5"}`}
      data-module="foresight"
    >
      {/* Header & Compact Inline Ruling Shade Attribution */}
      <div className="cel-panel px-4 py-3 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="cel-deck-title">Anticipated Next Actions</h3>
            <StatusChip
              label={`${sortedPredictions.length} ACTIVE`}
              tone={sortedPredictions.length > 0 ? "iris" : "neutral"}
              dot={sortedPredictions.length > 0}
              size="sm"
            />
          </div>
          <p className="text-[12px] text-[var(--cel-text-2)] max-w-[68ch]">
            Zero-latency multi-signal intent predictions synthesized from git state, recall errors, open loops, and personal feedback weights.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {!isCompactStage && (
            <div
              className="inline-flex items-center gap-1.5 pl-2 pr-1 py-1 rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-elevated)] text-[11px]"
              title={`${timeMeta.name} — Temporal foresight & trajectory domain`}
            >
              <EntitySigil entityId="time" size={12} />
              <button
                type="button"
                onClick={() => {
                  openChamberSession("time");
                  openChamberFor("time", "inspector");
                }}
                className="font-mono text-[11px] hover:underline"
                style={{ color: timeMeta.accentVar }}
              >
                @istaroth
              </button>
              <button
                type="button"
                onClick={() => openCelestiaTab("throne", "time")}
                className="p-1 rounded-[var(--cel-r-chip)] text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)] hover:bg-[var(--cel-hover)]"
                aria-label="Inspect Istaroth on Throne"
                title="View on Throne"
              >
                <ArrowUpRight className="w-3 h-3" />
              </button>
            </div>
          )}

          <button
            type="button"
            onClick={() => void refreshForesight(activeWorkspace || "", false)}
            className="cel-btn px-3 py-1.5 text-[12px]"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "cel-orbit-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      {/* Signal / Action-Kind Filter Strip */}
      {filterChips.length > 0 && (
        <div
          className="flex flex-wrap items-center gap-1.5"
          role="group"
          aria-label="Filter foresight predictions"
        >
          <span className="cel-telemetry inline-flex items-center gap-1 mr-1">
            <Filter className="w-3 h-3" />
            Filter
          </span>
          <button
            type="button"
            onClick={() => setActiveFilter("all")}
            aria-pressed={activeFilter === "all"}
            className={`px-2.5 py-1 rounded-[var(--cel-r-chip)] border text-[11px] font-mono transition ${
              activeFilter === "all"
                ? "border-[var(--cel-cyan-line)] bg-[var(--cel-cyan-soft)] text-[var(--cel-cyan)]"
                : "border-[var(--cel-hairline)] bg-[var(--cel-surface)] text-[var(--cel-text-2)] hover:border-[var(--cel-hairline-strong)] hover:text-[var(--cel-text-1)]"
            }`}
          >
            ALL <span className="opacity-70 ml-1 tabular-nums">{sortedPredictions.length}</span>
          </button>
          {filterChips.map((chip) => {
            const active = activeFilter === chip.key;
            return (
              <button
                key={chip.key}
                type="button"
                onClick={() => setActiveFilter(active ? "all" : chip.key)}
                aria-pressed={active}
                className={`px-2 py-1 rounded-[var(--cel-r-chip)] border text-[11px] font-mono transition ${
                  active
                    ? chip.kind === "action"
                      ? "border-[var(--cel-gold-line)] bg-[var(--cel-gold-soft)] text-[var(--cel-gold)]"
                      : "border-[var(--cel-iris-line)] bg-[var(--cel-iris-soft)] text-[var(--cel-iris)]"
                    : "border-[var(--cel-hairline)] bg-[var(--cel-surface)] text-[var(--cel-text-2)] hover:border-[var(--cel-hairline-strong)] hover:text-[var(--cel-text-1)]"
                }`}
              >
                {chip.kind === "signal" ? `#${chip.label}` : chip.label}
                <span className="opacity-65 ml-1 tabular-nums">{chip.count}</span>
              </button>
            );
          })}
        </div>
      )}

      {/* Prediction Cards Grid */}
      {loading && sortedPredictions.length === 0 ? (
        <div
          className={`grid gap-3 ${isCompactStage ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2"}`}
          aria-busy="true"
          aria-label="Loading predictions"
        >
          {[0, 1, 2, 3].map((i) => (
            <div key={i} className="cel-panel p-4 space-y-3">
              <div className="cel-skeleton-bar w-3/4" />
              <div className="cel-skeleton-bar w-full" />
              <div className="cel-skeleton-bar w-5/6" />
              <div className="cel-skeleton-bar w-1/3" />
            </div>
          ))}
        </div>
      ) : filteredPredictions.length === 0 ? (
        <div className="cel-panel cel-dot-grid p-8 text-center space-y-2">
          <div className="cel-telemetry inline-flex items-center gap-1.5">
            <Sparkles className="w-3.5 h-3.5 text-[var(--cel-iris)]" />
            HORIZON NOMINAL
          </div>
          <p className="text-[12.5px] text-[var(--cel-text-2)]">
            {sortedPredictions.length === 0
              ? "No high-confidence predictions queued for this workspace yet. Refresh after new git or runtime activity."
              : "No predictions match the active filter chip."}
          </p>
          {activeFilter !== "all" && (
            <button
              type="button"
              onClick={() => setActiveFilter("all")}
              className="cel-btn px-3 py-1.5 text-[11px] mt-1"
            >
              Clear Filter
            </button>
          )}
        </div>
      ) : (
        <div
          className={`grid gap-3 ${
            isCompactStage ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2 2xl:grid-cols-3"
          }`}
        >
          {filteredPredictions.map((pred) => {
            const pct = Math.round(Math.max(0, Math.min(1, Number(pred.confidence || 0))) * 100);
            const confTone = pct >= 80 ? "gold" : pct >= 55 ? "cyan" : "neutral";
            const barColor =
              pct >= 80
                ? "var(--cel-gold)"
                : pct >= 55
                ? "var(--cel-cyan)"
                : "var(--cel-state-idle)";

            return (
              <article
                key={pred.id}
                className="cel-panel flex flex-col justify-between gap-3 p-4 transition hover:border-[var(--cel-hairline-strong)]"
              >
                <div className="space-y-2.5 min-w-0">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 space-y-1">
                      <span className="cel-telemetry block truncate">
                        {formatActionLabel(pred.action_kind)}
                      </span>
                      <h4 className="text-[13px] font-semibold leading-snug text-[var(--cel-text-1)]">
                        {pred.title}
                      </h4>
                    </div>
                    <StatusChip label={`${pct}%`} tone={confTone} size="sm" />
                  </div>

                  {/* Precision Confidence Meter */}
                  <div
                    className="h-[3px] w-full rounded-[1px] overflow-hidden bg-[var(--cel-void)] border border-[var(--cel-hairline)]"
                    aria-label={`Confidence ${pct}%`}
                  >
                    <div
                      className="h-full transition-all duration-300"
                      style={{ width: `${pct}%`, backgroundColor: barColor }}
                    />
                  </div>

                  <p className="text-[12px] text-[var(--cel-text-2)] leading-relaxed">
                    {pred.rationale}
                  </p>

                  {(pred.signals || []).length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-0.5">
                      {(pred.signals || []).slice(0, 5).map((sig) => (
                        <StatusChip
                          key={sig}
                          label={sig}
                          tone="neutral"
                          mono
                          size="sm"
                        />
                      ))}
                    </div>
                  )}
                </div>

                <div className="flex items-center justify-between gap-2 pt-2.5 border-t border-[var(--cel-hairline)]">
                  <StatusChip
                    label={formatRouteBadge(pred)}
                    tone="neutral"
                    size="sm"
                    mono
                  />
                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => void handleAction(pred, false)}
                      className="cel-btn px-2.5 py-1 text-[11px]"
                    >
                      <X className="w-3 h-3" />
                      Dismiss
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleAction(pred, true)}
                      className="cel-btn cel-btn-cyan px-3 py-1 text-[11px] font-semibold"
                    >
                      <Play className="w-3 h-3" />
                      Execute
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* Learned Personal Preference Weights Matrix */}
      <section className="cel-reticle-frame overflow-hidden">
        <div className="cel-coord-bar">
          <span>FORESIGHT · WEIGHT MATRIX</span>
          <div className="flex items-center gap-3 shrink-0">
            <span>+{totalFeedback.accepted} ACCEPTED</span>
            <span>-{totalFeedback.dismissed} DISMISSED</span>
            <span>{sortedWeights.length} KINDS</span>
          </div>
        </div>

        <div className={`${isCompact ? "p-3 space-y-2.5" : "p-4 space-y-3"}`}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="cel-pane-title">Learned Personal Preference Weights</h4>
            <span className="text-[10.5px] font-mono text-[var(--cel-text-3)] tabular-nums">
              BASELINE 1.00× · RANGE 0.20×–1.80×
            </span>
          </div>

          {sortedWeights.length === 0 ? (
            <div className="py-4 text-[12px] text-[var(--cel-text-3)] border border-dashed border-[var(--cel-hairline)] rounded-[var(--cel-r-control)] text-center">
              Execute or dismiss predictions above to calibrate your personal anticipation weights.
            </div>
          ) : (
            <div
              className={`grid gap-2.5 ${
                isCompactStage ? "grid-cols-1" : "grid-cols-1 sm:grid-cols-2 lg:grid-cols-3"
              }`}
            >
              {sortedWeights.map((w) => {
                const val = Number(w.weight || 0);
                const pct = Math.min(100, Math.max(4, Math.round((val / 1.8) * 100)));
                const baselinePct = Math.round((1.0 / 1.8) * 100);
                const barColor =
                  val >= 1.15
                    ? "var(--cel-state-ok)"
                    : val <= 0.8
                    ? "var(--cel-state-warn)"
                    : "var(--cel-cyan)";

                return (
                  <div
                    key={w.action_kind}
                    className="p-3 rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-void)] space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2 font-mono text-[11px]">
                      <span className="text-[var(--cel-text-1)] truncate">
                        {formatActionLabel(w.action_kind)}
                      </span>
                      <span className="tabular-nums font-semibold shrink-0" style={{ color: barColor }}>
                        {val.toFixed(2)}×
                      </span>
                    </div>

                    <div className="relative h-[4px] rounded-[1px] bg-[var(--cel-elevated)] overflow-hidden">
                      <div
                        className="h-full transition-all duration-300"
                        style={{ width: `${pct}%`, backgroundColor: barColor }}
                      />
                      <span
                        aria-hidden="true"
                        title="Baseline 1.00×"
                        className="absolute top-0 bottom-0 w-px bg-[var(--cel-text-4)]"
                        style={{ left: `${baselinePct}%` }}
                      />
                    </div>

                    <div className="flex items-center justify-between text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                      <span>+{w.accepted} accepted</span>
                      <span>-{w.dismissed} dismissed</span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
