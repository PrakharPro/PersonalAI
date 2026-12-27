import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowLeftRight,
  ArrowRight,
  Award,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Columns2,
  Crown,
  ExternalLink,
  Flame,
  GitBranch,
  Layers,
  Loader2,
  MessageSquare,
  Network,
  Radio,
  RefreshCw,
  RotateCcw,
  Scale,
  ShieldAlert,
  ShieldOff,
  SlidersHorizontal,
  Sparkles,
  Star,
  Tag,
  UserMinus,
  X,
  Zap,
} from "lucide-react";
import { useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type { CelestiaRunStep, ShadeInfo } from "../../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  OrbitalBeacon,
  PhaseTelemetryRibbon,
  StatusChip,
  StreamingSurface,
  type CelestiaTone,
} from "../CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type CelestiaModuleSlotProps } from "../types";
import { AthenaPrimeMinisterCard } from "../chancellery/AthenaPrimeMinisterCard";
import {
  buildEdictImpactLineage,
  computeDecreeImpact,
  DEFAULT_DECREE_PIPELINE,
  type DecreeTone,
} from "./decreeImpact";
import {
  buildShadeAffinityGraph,
  computeEgoNetworkHighlight,
  filterAffinityEdges,
  type AffinityEdgeFilter,
  type AffinityTone,
} from "./shadeAffinityGraph";
import {
  deriveFallbackShadeDossier,
  fetchShadeDossier,
  formatCompactTs,
  type ShadeDossier,
} from "./shadeRelationships";
import {
  advanceRitualProgress,
  applySummonableRoster,
  beginSummonRitual,
  completeSummonRitual,
  createInitialSummonRitualState,
  failSummonRitual,
  formatCooldownLabel,
  hasActiveCooldowns,
  invokeSummonRitual,
  loadSummonableShades,
  tickCooldowns,
  type SummonRitualUiState,
} from "./summoningRituals";

const AFFINITY_FILTERS: ReadonlyArray<{ id: AffinityEdgeFilter; label: string }> = [
  { id: "all", label: "All" },
  { id: "allies", label: "Allies" },
  { id: "rivals", label: "Rivals" },
  { id: "grudges", label: "Grudges" },
  { id: "conclaves", label: "Conclaves" },
];

const AFFINITY_TONE_VARS: Record<AffinityTone, { stroke: string; soft: string; line: string }> = {
  neutral: {
    stroke: "var(--cel-hairline-strong)",
    soft: "var(--cel-state-idle-soft)",
    line: "var(--cel-state-idle-line)",
  },
  gold: {
    stroke: "var(--cel-gold)",
    soft: "var(--cel-gold-soft)",
    line: "var(--cel-gold-line)",
  },
  cyan: {
    stroke: "var(--cel-cyan)",
    soft: "var(--cel-cyan-soft)",
    line: "var(--cel-cyan-line)",
  },
  iris: {
    stroke: "var(--cel-iris)",
    soft: "var(--cel-iris-soft)",
    line: "var(--cel-iris-line)",
  },
  ok: {
    stroke: "var(--cel-state-ok)",
    soft: "var(--cel-state-ok-soft)",
    line: "var(--cel-state-ok-line)",
  },
  warn: {
    stroke: "var(--cel-state-warn)",
    soft: "var(--cel-state-warn-soft)",
    line: "var(--cel-state-warn-line)",
  },
  err: {
    stroke: "var(--cel-state-err)",
    soft: "var(--cel-state-err-soft)",
    line: "var(--cel-state-err-line)",
  },
  autonomy: {
    stroke: "var(--cel-state-autonomy)",
    soft: "var(--cel-state-autonomy-soft)",
    line: "var(--cel-state-autonomy-line)",
  },
};

function fmtSigned(value: number): string {
  return value > 0 ? `+${value}` : String(value);
}

const STANCE_TONES: Record<string, { label: string; tone: CelestiaTone }> = {
  accept: { label: "Accepted", tone: "ok" },
  obey: { label: "Obeyed", tone: "cyan" },
  negotiate: { label: "Negotiating", tone: "warn" },
  reluctant: { label: "Reluctant", tone: "warn" },
  refuse: { label: "Refused", tone: "err" },
  rebel: { label: "Rebelled", tone: "err" },
  appeal: { label: "Appealing", tone: "iris" },
  sovereign: { label: "Sovereign", tone: "gold" },
};

function computeDisposition(shade: ShadeInfo): { label: string; tone: CelestiaTone } {
  if (shade.status === "exiled") return { label: "In Exile", tone: "neutral" };
  if (shade.resentment >= 65) return { label: "Defiant", tone: "err" };
  if (shade.resentment >= 40 || shade.status === "stripped") {
    return { label: "Resentful", tone: "err" };
  }
  if (shade.status === "censured") return { label: "Guarded", tone: "warn" };
  if (shade.loyalty >= 85) return { label: "Loyal", tone: "ok" };
  return { label: "Independent", tone: "cyan" };
}

function SovereignDecreeTheatre({
  isCompactStage,
  pinnedView = false,
}: {
  isCompactStage: boolean;
  pinnedView?: boolean;
}) {
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const dismissActiveDecree = useWorkbenchStore((s) => s.dismissActiveDecree);
  const startDecree = useWorkbenchStore((s) => s.startDecree);

  const pinnedSplit = useCelestiaLayoutStore((s) => s.pinnedSplit);
  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);
  const clearSplit = useCelestiaLayoutStore((s) => s.clearSplit);

  const decreeRun = activeDecree?.runId ? celestiaRuns[activeDecree.runId] : undefined;
  const elapsed = useCelestiaElapsed(decreeRun);

  if (!activeDecree) {
    if (!pinnedView) return null;
    return (
      <div className="flex-1 flex flex-col items-center justify-center p-6 text-center gap-2.5">
        <Crown className="w-6 h-6 opacity-50" style={{ color: "var(--cel-gold)" }} />
        <div className="text-[13px] font-semibold text-[var(--cel-text-1)]">
          Sovereign Decree Theatre
        </div>
        <p className="text-[11.5px] text-[var(--cel-text-3)] max-w-[32ch]">
          Issue a 5-Shade or targeted Decree from the Throne command console to watch each stage
          stream live here.
        </p>
        <button type="button" onClick={clearSplit} className="cel-btn h-7 px-3 text-[11px] mt-1">
          Unpin Split
        </button>
      </div>
    );
  }

  const pipelineIds =
    activeDecree.pipeline && activeDecree.pipeline.length > 0
      ? activeDecree.pipeline
      : [...DEFAULT_DECREE_PIPELINE];

  const completedByIndex = new Map(activeDecree.stages.map((st) => [st.stage_index, st]));
  const totalStages = pipelineIds.length;
  const completedCount = activeDecree.stages.length;
  const isRunning = activeDecree.running && !activeDecree.cancelled;
  const activeStageIdx = activeDecree.activeStageIndex ?? completedCount;
  const activeStageShadeId =
    activeDecree.activeStageShadeId || pipelineIds[activeStageIdx] || "heavenly_principles";
  const activeStageMeta = resolveEntityVisual(activeStageShadeId);

  const steps: CelestiaRunStep[] = pipelineIds.map((sid, idx) => {
    const done = completedByIndex.get(idx);
    const meta = resolveEntityVisual(sid);
    return {
      id: `stage_${idx}_${sid}`,
      label: meta.shortName,
      entity_id: sid,
      status: done
        ? done.ok === false
          ? "failed"
          : "completed"
        : isRunning && idx === activeStageIdx
        ? "running"
        : "pending",
    };
  });

  const isPinned = pinnedSplit.kind === "decree";

  const stageHeaderStatus = isRunning
    ? `Stage ${Math.min(activeStageIdx + 1, totalStages)}/${totalStages}`
    : activeDecree.cancelled
    ? `${completedCount}/${totalStages} Cancelled`
    : activeDecree.error
    ? `${completedCount}/${totalStages} Error`
    : `${completedCount}/${totalStages} Complete`;

  if (isPinned && !pinnedView) {
    return (
      <div
        aria-label="Sovereign Decree Theatre"
        className="cel-panel px-3.5 py-2 flex items-center justify-between gap-2.5"
        style={{ borderLeft: "2px solid var(--cel-gold-line)" }}
      >
        <div className="flex items-center gap-2 min-w-0">
          {isRunning ? (
            <OrbitalBeacon phase="shade_stage" tone="gold" size={14} />
          ) : (
            <Crown className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-gold)" }} />
          )}
          <span className="text-[11.5px] text-[var(--cel-text-2)] truncate">
            <strong className="font-semibold text-[var(--cel-text-1)]">
              Sovereign Decree Theatre
            </strong>{" "}
            pinned in Split Stage ({stageHeaderStatus})
          </span>
        </div>
        <button
          type="button"
          onClick={clearSplit}
          className="cel-btn h-6 px-2 text-[10.5px] shrink-0 whitespace-nowrap"
        >
          Unpin to view inline
        </button>
      </div>
    );
  }

  const handleCancel = () => {
    if (activeDecree.runId) void cancelCelestiaRun(activeDecree.runId);
  };

  const handleRetry = () => {
    if (activeDecree.runId && decreeRun) {
      void retryCelestiaRun(activeDecree.runId);
    } else {
      void startDecree({
        goal: activeDecree.goal,
        shadeIds: activeDecree.pipeline?.length ? activeDecree.pipeline : undefined,
      });
    }
  };

  const fallbackRun = decreeRun ?? {
    runId: activeDecree.runId || activeDecree.decree_id,
    kind: "decree" as const,
    phase: activeDecree.cancelled
      ? ("cancelled" as const)
      : activeDecree.error
      ? ("errored" as const)
      : activeDecree.running
      ? ("shade_stage" as const)
      : ("completed" as const),
    label: `Stage ${Math.min(completedCount + (isRunning ? 1 : 0), totalStages)}/${totalStages}`,
    entityId: activeStageShadeId,
    requestPayload: {},
    startedAtMs: activeDecree.startedAtMs || Date.now(),
    lastEventAtMs: Date.now(),
    statusDetail: isRunning ? `${activeStageMeta.name} deliberating...` : "",
    steps,
    liveTraces: activeDecree.activeStageTraces || [],
    streamText: activeDecree.activeStageStreamText || "",
    streamThinking: activeDecree.activeStageThinking || "",
    error: activeDecree.error,
    cancellable: isRunning,
  };

  return (
    <section
      aria-label="Sovereign Decree Theatre"
      className={`cel-reticle-frame overflow-hidden ${pinnedView ? "m-3 flex flex-col max-h-full" : ""}`}
      data-active={isRunning ? "true" : "false"}
      data-tone={activeDecree.error ? "err" : "gold"}
    >
      {/* Coordinate Telemetry Header */}
      <div className="cel-coord-bar">
        <span className="inline-flex items-center gap-1.5 min-w-0">
          <Crown className="w-3 h-3 shrink-0" style={{ color: "var(--cel-gold)" }} />
          <span className="truncate">
            Sovereign Decree Theatre · {stageHeaderStatus}
          </span>
        </span>
        <div className="flex items-center gap-1.5 shrink-0">
          {!pinnedView && (
            <button
              type="button"
              onClick={() => (isPinned ? clearSplit() : pinSplit({ kind: "decree" }))}
              title={isPinned ? "Unpin Decree Theatre from Split-Stage" : "Pin Decree Theatre to Split-Stage"}
              className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] hover:text-[var(--cel-text-1)] transition"
              style={{
                borderColor: isPinned ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                color: isPinned ? "var(--cel-cyan)" : "var(--cel-text-3)",
              }}
            >
              <Columns2 className="w-2.5 h-2.5" />
              <span>{isPinned ? "Pinned" : "Pin Split"}</span>
            </button>
          )}
          {pinnedView && (
            <button
              type="button"
              onClick={clearSplit}
              title="Unpin Split"
              aria-label="Unpin Decree Theatre"
              className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px]"
              style={{
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-3)",
              }}
            >
              <X className="w-2.5 h-2.5" />
            </button>
          )}
          <button
            type="button"
            onClick={dismissActiveDecree}
            title="Dismiss Decree Theatre"
            aria-label="Dismiss Decree Theatre"
            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] hover:text-[var(--cel-text-1)] transition"
            style={{
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-3)",
            }}
          >
            <X className="w-2.5 h-2.5" />
            <span>Dismiss</span>
          </button>
        </div>
      </div>

      <div className={`p-3.5 space-y-3 ${pinnedView ? "overflow-y-auto flex-1 min-h-0" : ""}`}>
        {/* Goal + Pipeline Metadata */}
        <div className="min-w-0">
          <div className="text-[13.5px] font-semibold text-[var(--cel-text-1)] truncate">
            {activeDecree.goal}
          </div>
          <div className="text-[10.5px] font-mono text-[var(--cel-text-3)]">
            {activeDecree.decree_id} · Pipeline:{" "}
            {pipelineIds.map((id) => resolveEntityVisual(id).shortName).join(" → ")}
          </div>
        </div>

        {/* Phase Telemetry Ribbon (always visible, including Stage 0/5) */}
        <PhaseTelemetryRibbon
          run={fallbackRun}
          elapsedMs={elapsed.elapsedMs}
          waitTier={elapsed.waitTier}
          steps={steps}
          entityId={activeStageShadeId}
          compact={isCompactStage}
          onCancel={isRunning ? handleCancel : undefined}
          onRetry={handleRetry}
        />

        {/* Completed Stages */}
        {activeDecree.stages.length > 0 && (
          <div className="space-y-2">
            {activeDecree.stages.map((st, idx) => {
              const sid = st.exiled_takeover ? "heavenly_principles" : st.shade_id;
              const vis = resolveEntityVisual(sid);
              const stanceBadge = st.stance ? STANCE_TONES[st.stance.toLowerCase()] : undefined;
              return (
                <article
                  key={`${st.shade_id}-${st.stage_index}-${idx}`}
                  className="rounded-[var(--cel-r-control)] border border-l-2 p-3 space-y-1.5"
                  style={{
                    backgroundColor: st.exiled_takeover
                      ? "var(--cel-gold-soft)"
                      : "var(--cel-void)",
                    borderColor: st.exiled_takeover
                      ? "var(--cel-gold-line)"
                      : "var(--cel-hairline)",
                    borderLeftColor: vis.accentVar,
                  }}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <EntityMedallion
                      entityId={sid}
                      size="sm"
                      variant="orbital"
                      mood={st.mood_state}
                    />
                    <span className="text-[12px] font-semibold" style={{ color: vis.accentVar }}>
                      {st.name || vis.name}
                    </span>
                    <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                      STAGE {st.stage_index + 1}/{totalStages}
                    </span>
                    {stanceBadge && (
                      <StatusChip label={stanceBadge.label} tone={stanceBadge.tone} size="sm" />
                    )}
                    {st.mood_state && (
                      <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                        {st.mood_state}
                      </span>
                    )}
                    {Number(st.tool_calls || 0) > 0 && (
                      <span className="ml-auto text-[10px] font-mono text-[var(--cel-text-3)]">
                        {st.tool_calls} tool{st.tool_calls === 1 ? "" : "s"}
                      </span>
                    )}
                  </div>
                  <MarkdownRenderer content={st.text || ""} />
                </article>
              );
            })}
          </div>
        )}

        {/* Active Live Streaming Stage (including Stage 0/5 before first stage completes!) */}
        {isRunning && !completedByIndex.has(activeStageIdx) && (
          <StreamingSurface
            entityId={activeStageShadeId}
            run={fallbackRun}
            elapsedMs={elapsed.elapsedMs}
            waitTier={elapsed.waitTier}
            text={activeDecree.activeStageStreamText || ""}
            thinking={activeDecree.activeStageThinking}
            traces={activeDecree.activeStageTraces}
            isStreaming={isRunning}
            isWaitingFirstToken={!activeDecree.activeStageStreamText?.trim()}
            coordLabel={`STAGE ${Math.min(activeStageIdx + 1, totalStages)}/${totalStages} · ${activeStageMeta.shortName.toUpperCase()}`}
            headerMeta={
              <div className="flex items-center gap-2">
                <EntityMedallion
                  entityId={activeStageShadeId}
                  size="sm"
                  variant="orbital"
                  working
                />
                <span
                  className="text-[12px] font-semibold"
                  style={{ color: activeStageMeta.accentVar }}
                >
                  {activeStageMeta.name}
                </span>
                <StatusChip label="DELIBERATING" tone="gold" dot pulse size="sm" />
              </div>
            }
            onCancel={handleCancel}
            onRetry={handleRetry}
          />
        )}

        {/* Verdict Banner */}
        {activeDecree.verdict && (
          <div
            className="rounded-[var(--cel-r-control)] border px-3 py-2.5 flex items-start gap-2.5 text-[12px]"
            style={{
              backgroundColor: "var(--cel-gold-soft)",
              borderColor: "var(--cel-gold-line)",
              color: "var(--cel-text-1)",
            }}
          >
            <Sparkles className="w-4 h-4 shrink-0 mt-0.5" style={{ color: "var(--cel-gold)" }} />
            <div className="min-w-0 flex-1">
              <div className="cel-telemetry mb-0.5" style={{ color: "var(--cel-gold)" }}>
                Sovereign Verdict
              </div>
              <div className="leading-relaxed">{activeDecree.verdict}</div>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

// @shade-command-center-pure:start
export type ShadeCommandActionId = "summon" | "dismiss" | "status_check" | "memory_recall";

export type ShadeLiveBadgeTone = "ok" | "cyan" | "gold" | "warn" | "err" | "neutral";

export interface ShadeLiveStatusBadge {
  shadeId: string;
  label: string;
  detail: string;
  tone: ShadeLiveBadgeTone;
  dot: boolean;
  pulse: boolean;
  isWorking: boolean;
  isExiled: boolean;
  inConclave: boolean;
  cooldownRemainingS: number;
  activeRunId: string | null;
}

export interface ShadeLiveStatusInput {
  shadeId: string;
  status?: string | null;
  moodState?: string | null;
  loyalty?: number | null;
  resentment?: number | null;
  sanctioned?: boolean | null;
  overSoftCap?: boolean | null;
  cooldownRemainingS?: number | null;
  inLiveConclave?: boolean | null;
  activeRunId?: string | null;
  activeRunPhase?: string | null;
  activeDecreeStage?: boolean | null;
}

export interface ShadeCommandCenterSummary {
  totalCount: number;
  activeCount: number;
  workingCount: number;
  inConclaveCount: number;
  exiledCount: number;
  alertCount: number;
}

export interface ShadeCommandResult {
  ok: boolean;
  action: ShadeCommandActionId;
  shadeId: string;
  message: string;
  error?: string;
}

export interface ShadeCommandHandlers {
  summonActive: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
  pardonExiled: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
  cancelActiveRun: (runId: string) => Promise<void>;
  exileShade: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
  checkStatus: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
  recallMemory: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
}

const TERMINAL_RUN_PHASES = new Set(["completed", "cancelled", "errored", "timed_out"]);

export function computeShadeLiveStatus(input: ShadeLiveStatusInput): ShadeLiveStatusBadge {
  const shadeId = String(input.shadeId || "").trim();
  const status = String(input.status || "active").trim().toLowerCase();
  const mood = String(input.moodState || "").trim();
  const phase = String(input.activeRunPhase || "").trim().toLowerCase();
  const hasLiveRun = Boolean(input.activeRunId) && !TERMINAL_RUN_PHASES.has(phase);
  const activeRunId = hasLiveRun ? String(input.activeRunId) : null;
  const isWorking = Boolean(input.activeDecreeStage) || hasLiveRun;
  const isExiled = status === "exiled";
  const inConclave = Boolean(input.inLiveConclave);
  const cooldownRemainingS = Math.max(0, Math.ceil(Number(input.cooldownRemainingS || 0)));
  const sanctioned = Boolean(input.sanctioned);
  const overSoftCap = Boolean(input.overSoftCap);

  if (isWorking) {
    const label = input.activeDecreeStage
      ? "DECREE"
      : phase === "streaming"
      ? "STREAMING"
      : "WORKING";
    const tone: ShadeLiveBadgeTone = input.activeDecreeStage ? "gold" : "cyan";
    return {
      shadeId,
      label,
      detail: input.activeDecreeStage ? "Active decree stage" : `Live run (${phase || "active"})`,
      tone,
      dot: true,
      pulse: true,
      isWorking: true,
      isExiled,
      inConclave,
      cooldownRemainingS,
      activeRunId,
    };
  }
  if (isExiled) {
    return {
      shadeId,
      label: "EXILED",
      detail: "Cast from Throne — summon to recall",
      tone: "err",
      dot: true,
      pulse: false,
      isWorking: false,
      isExiled: true,
      inConclave: false,
      cooldownRemainingS,
      activeRunId: null,
    };
  }
  if (inConclave) {
    return {
      shadeId,
      label: "CONCLAVE",
      detail: "Deliberating in a live conclave",
      tone: "gold",
      dot: true,
      pulse: true,
      isWorking: false,
      isExiled: false,
      inConclave: true,
      cooldownRemainingS,
      activeRunId: null,
    };
  }
  if (cooldownRemainingS > 0) {
    return {
      shadeId,
      label: `CD ${cooldownRemainingS}s`,
      detail: `Summoning cooldown (${cooldownRemainingS}s remaining)`,
      tone: "warn",
      dot: true,
      pulse: false,
      isWorking: false,
      isExiled: false,
      inConclave: false,
      cooldownRemainingS,
      activeRunId: null,
    };
  }
  if (sanctioned) {
    return {
      shadeId,
      label: "SANCTIONED",
      detail: "Under active treasury sanction",
      tone: "err",
      dot: true,
      pulse: false,
      isWorking: false,
      isExiled: false,
      inConclave: false,
      cooldownRemainingS: 0,
      activeRunId: null,
    };
  }
  if (status === "stripped") {
    return {
      shadeId,
      label: "STRIPPED",
      detail: "One or more authorities stripped",
      tone: "err",
      dot: true,
      pulse: false,
      isWorking: false,
      isExiled: false,
      inConclave: false,
      cooldownRemainingS: 0,
      activeRunId: null,
    };
  }
  if (status === "censured" || overSoftCap) {
    const isCensured = status === "censured";
    return {
      shadeId,
      label: isCensured ? "CENSURED" : "OVER CAP",
      detail: isCensured ? "Under Sovereign censure" : "Over daily token soft cap",
      tone: "warn",
      dot: true,
      pulse: false,
      isWorking: false,
      isExiled: false,
      inConclave: false,
      cooldownRemainingS: 0,
      activeRunId: null,
    };
  }
  return {
    shadeId,
    label: "ACTIVE",
    detail: mood ? `Ready · ${mood}` : "Ready",
    tone: "ok",
    dot: true,
    pulse: false,
    isWorking: false,
    isExiled: false,
    inConclave: false,
    cooldownRemainingS: 0,
    activeRunId: null,
  };
}

export function summarizeCommandCenterStatus(
  badges: readonly ShadeLiveStatusBadge[]
): ShadeCommandCenterSummary {
  let activeCount = 0;
  let workingCount = 0;
  let inConclaveCount = 0;
  let exiledCount = 0;
  let alertCount = 0;
  for (const b of badges) {
    if (b.isExiled) {
      exiledCount += 1;
    } else {
      activeCount += 1;
      if (b.tone === "warn" || b.tone === "err") alertCount += 1;
    }
    if (b.isWorking) workingCount += 1;
    if (b.inConclave) inConclaveCount += 1;
  }
  return {
    totalCount: badges.length,
    activeCount,
    workingCount,
    inConclaveCount,
    exiledCount,
    alertCount,
  };
}

export async function dispatchShadeQuickCommand(
  action: ShadeCommandActionId,
  badge: ShadeLiveStatusBadge,
  handlers: ShadeCommandHandlers
): Promise<ShadeCommandResult> {
  const shadeId = badge.shadeId;
  try {
    if (action === "summon") {
      const res = badge.isExiled
        ? await handlers.pardonExiled(shadeId)
        : await handlers.summonActive(shadeId);
      return { ok: res.ok, action, shadeId, message: res.message, error: res.error };
    }
    if (action === "dismiss") {
      if (badge.activeRunId) {
        await handlers.cancelActiveRun(badge.activeRunId);
      }
      if (badge.isExiled) {
        return {
          ok: true,
          action,
          shadeId,
          message: badge.activeRunId
            ? "Active run cancelled; Shade remains exiled."
            : "Shade is already exiled.",
        };
      }
      const res = await handlers.exileShade(shadeId);
      return { ok: res.ok, action, shadeId, message: res.message, error: res.error };
    }
    if (action === "status_check") {
      const res = await handlers.checkStatus(shadeId);
      return { ok: res.ok, action, shadeId, message: res.message, error: res.error };
    }
    const res = await handlers.recallMemory(shadeId);
    return { ok: res.ok, action, shadeId, message: res.message, error: res.error };
  } catch (err) {
    const errMsg = err instanceof Error ? err.message : String(err || "Command failed");
    return { ok: false, action, shadeId, message: errMsg, error: errMsg };
  }
}
// @shade-command-center-pure:end

const VALID_SHADE_ID_SET = new Set<string>(CELESTIA_SHADE_IDS);

export interface ShadeCommandCenterProps {
  ritualState: SummonRitualUiState;
  onSummonShade: (shadeId: string) => Promise<{ ok: boolean; message: string; error?: string }>;
  onRefreshRoster: () => Promise<void>;
  isCompact: boolean;
}

export function ShadeCommandCenter({
  ritualState,
  onSummonShade,
  onRefreshRoster,
  isCompact,
}: ShadeCommandCenterProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const shadesLoading = useWorkbenchStore((s) => s.shadesLoading);
  const eventsWsConnected = useWorkbenchStore((s) => s.eventsWsConnected);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const blackboardItems = useWorkbenchStore((s) => s.blackboardItems);
  const activeChamberEntity = useWorkbenchStore((s) => s.activeChamberEntity);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);
  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const closeChamberSession = useWorkbenchStore((s) => s.closeChamberSession);

  const selectedShadeId = useCelestiaLayoutStore((s) => s.selectedShadeId);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);

  const [open, setOpen] = useState(true);
  const [targetShadeId, setTargetShadeId] = useState<string>(() =>
    selectedShadeId && VALID_SHADE_ID_SET.has(selectedShadeId) ? selectedShadeId : "reason"
  );
  const [busyAction, setBusyAction] = useState<ShadeCommandActionId | null>(null);
  const [feedback, setFeedback] = useState<(ShadeCommandResult & { ts: string }) | null>(null);
  const [recalledDossier, setRecalledDossier] = useState<ShadeDossier | null>(null);
  const [lastCheckedAt, setLastCheckedAt] = useState<string | null>(null);

  useEffect(() => {
    if (selectedShadeId && VALID_SHADE_ID_SET.has(selectedShadeId)) {
      setTargetShadeId(selectedShadeId);
    }
  }, [selectedShadeId]);

  const activeRunByShade = useMemo(() => {
    const map: Record<string, { runId: string; phase: string }> = {};
    for (const runId of celestiaRunOrder || []) {
      const r = celestiaRuns?.[runId];
      if (!r || !r.entityId || map[r.entityId]) continue;
      if (!TERMINAL_RUN_PHASES.has(String(r.phase || "").toLowerCase())) {
        map[r.entityId] = { runId: r.runId, phase: String(r.phase || "") };
      }
    }
    return map;
  }, [celestiaRuns, celestiaRunOrder]);

  const liveConclaveShadeSet = useMemo(() => {
    const set = new Set<string>();
    for (const c of Object.values(liveConclaves || {})) {
      if (c.status === "inviting" || c.status === "streaming") {
        if (c.callerId) set.add(c.callerId);
        for (const id of c.inviteeIds || []) {
          if (id) set.add(id);
        }
      }
    }
    return set;
  }, [liveConclaves]);

  const cooldownByShade = useMemo(() => {
    const map: Record<string, number> = {};
    for (const s of ritualState.shades || []) {
      map[s.id] = Number(s.cooldown_remaining_s || 0);
    }
    return map;
  }, [ritualState.shades]);

  const liveBadges = useMemo(() => {
    const shades = shadesStatus?.shades || {};
    const decreeShadeId =
      activeDecree?.running && !activeDecree.cancelled ? activeDecree.activeStageShadeId : null;
    return CELESTIA_SHADE_IDS.map((sid) => {
      const info = shades[sid];
      const run = activeRunByShade[sid];
      return computeShadeLiveStatus({
        shadeId: sid,
        status: info?.status,
        moodState: info?.mood_state,
        loyalty: info?.loyalty,
        resentment: info?.resentment,
        sanctioned: info?.sanctioned,
        overSoftCap: Boolean(
          info?.soft_cap?.over_daily_soft_cap && !info?.soft_cap?.active_dispensation
        ),
        cooldownRemainingS: cooldownByShade[sid] ?? 0,
        inLiveConclave: liveConclaveShadeSet.has(sid),
        activeRunId: run?.runId ?? null,
        activeRunPhase: run?.phase ?? null,
        activeDecreeStage: decreeShadeId === sid,
      });
    });
  }, [shadesStatus, activeDecree, activeRunByShade, cooldownByShade, liveConclaveShadeSet]);

  const summary = useMemo(() => summarizeCommandCenterStatus(liveBadges), [liveBadges]);
  const activeBadge = useMemo(
    () => liveBadges.find((b) => b.shadeId === targetShadeId) ?? liveBadges[0],
    [liveBadges, targetShadeId]
  );

  const targetShade = shadesStatus?.shades?.[activeBadge.shadeId];
  const targetVis = resolveEntityVisual(activeBadge.shadeId);
  const targetDisp = targetShade ? computeDisposition(targetShade) : null;
  const visibleMemoryDossier =
    recalledDossier && recalledDossier.shade_id === activeBadge.shadeId ? recalledDossier : null;

  const runCommand = async (action: ShadeCommandActionId) => {
    if (busyAction !== null) return;
    setBusyAction(action);
    const tsLabel = () => {
      const d = new Date();
      return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
    };
    try {
      const result = await dispatchShadeQuickCommand(action, activeBadge, {
        summonActive: (sid) => onSummonShade(sid),
        pardonExiled: async (sid) => {
          const res = await runTribunalAction({
            action: "pardon",
            shade_id: sid,
            reason: "Recalled via Throne Shade Command Center",
          });
          void onRefreshRoster();
          return res.ok
            ? { ok: true, message: `${resolveEntityVisual(sid).name} recalled from exile.` }
            : { ok: false, message: res.error || "Failed to recall exiled Shade.", error: res.error };
        },
        cancelActiveRun: async (runId) => {
          await cancelCelestiaRun(runId);
        },
        exileShade: async (sid) => {
          if (activeChamberEntity === sid) closeChamberSession();
          const res = await runTribunalAction({
            action: "exile",
            shade_id: sid,
            reason: "Dismissed via Throne Shade Command Center",
          });
          void onRefreshRoster();
          return res.ok
            ? { ok: true, message: `${resolveEntityVisual(sid).name} dismissed to exile.` }
            : { ok: false, message: res.error || "Failed to dismiss Shade.", error: res.error };
        },
        checkStatus: async (sid) => {
          await Promise.all([refreshShadesStatus(false), onRefreshRoster()]);
          const storeState = useWorkbenchStore.getState();
          if (storeState.shadesError) {
            return {
              ok: false,
              message: storeState.shadesError,
              error: storeState.shadesError,
            };
          }
          const refreshed = storeState.shadesStatus?.shades || {};
          const count = Object.keys(refreshed).length;
          const info = refreshed[sid];
          setLastCheckedAt(tsLabel());
          const detail = info
            ? `${info.name}: ${info.status} (Loy ${info.loyalty} · Res ${info.resentment})`
            : resolveEntityVisual(sid).name;
          return {
            ok: true,
            message: `Synced ${count} Shade${count === 1 ? "" : "s"} — ${detail}.`,
          };
        },
        recallMemory: async (sid) => {
          let dossier: ShadeDossier | null = null;
          let usedFallback = false;
          try {
            const remote = await fetchShadeDossier(sid, undefined, 8);
            if (remote?.ok) dossier = remote;
          } catch {
            usedFallback = true;
          }
          if (!dossier) {
            dossier = deriveFallbackShadeDossier(
              sid,
              shadesStatus,
              meetingsCache,
              blackboardItems,
              8
            );
            usedFallback = true;
          }
          if (!dossier) {
            return {
              ok: false,
              message: `No memory dossier available for ${resolveEntityVisual(sid).name}.`,
              error: "Dossier unavailable",
            };
          }
          setRecalledDossier(dossier);
          return {
            ok: true,
            message: `Recalled ${dossier.memory_total} memor${dossier.memory_total === 1 ? "y" : "ies"} for ${dossier.name} (${dossier.memory_pinned_count} pinned${usedFallback ? ", cached" : ""}).`,
          };
        },
      });
      setFeedback({ ...result, ts: tsLabel() });
    } finally {
      setBusyAction(null);
    }
  };

  return (
    <section
      aria-label="Shade Command Center"
      data-testid="shade-command-center"
      className="cel-panel overflow-hidden"
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="w-full px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-left hover:bg-[var(--cel-hover)] transition"
      >
        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
          <Zap className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-cyan)" }} />
          <span className="text-[12.5px] font-semibold text-[var(--cel-text-1)]">
            Shade Command Center
          </span>
          <StatusChip
            label={eventsWsConnected ? "LIVE" : "STANDBY"}
            tone={eventsWsConnected ? "ok" : "warn"}
            dot
            pulse={eventsWsConnected}
            size="sm"
          />
          <StatusChip
            label={`${summary.activeCount}/${summary.totalCount} Active`}
            tone={summary.activeCount > 0 ? "cyan" : "neutral"}
            size="sm"
          />
          {summary.workingCount > 0 && (
            <StatusChip
              label={`${summary.workingCount} Working`}
              tone="cyan"
              dot
              pulse
              size="sm"
            />
          )}
          {summary.inConclaveCount > 0 && (
            <StatusChip
              label={`${summary.inConclaveCount} In Conclave`}
              tone="gold"
              size="sm"
            />
          )}
          {summary.exiledCount > 0 && (
            <StatusChip label={`${summary.exiledCount} Exiled`} tone="err" size="sm" />
          )}
          {lastCheckedAt && (
            <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
              Checked {lastCheckedAt}
            </span>
          )}
        </div>
        {open ? (
          <ChevronUp className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
        ) : (
          <ChevronDown className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
        )}
      </button>

      {open && (
        <div
          className="px-3.5 pb-3.5 pt-2.5 border-t space-y-2.5"
          style={{ borderColor: "var(--cel-hairline)" }}
        >
          {/* 6-Shade Quick-Select & Live Status Badge Strip */}
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Shade live status badges">
            {liveBadges.map((b) => {
              const vis = resolveEntityVisual(b.shadeId);
              const selected = activeBadge.shadeId === b.shadeId;
              return (
                <button
                  key={b.shadeId}
                  type="button"
                  onClick={() => setTargetShadeId(b.shadeId)}
                  aria-pressed={selected}
                  title={`${vis.name} — ${b.detail}`}
                  className="inline-flex items-center gap-1.5 px-2 py-1 rounded-[var(--cel-r-control)] border text-[11px] transition"
                  style={{
                    backgroundColor: selected ? "var(--cel-cyan-soft)" : "var(--cel-void)",
                    borderColor: selected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                    color: selected ? "var(--cel-text-1)" : "var(--cel-text-2)",
                  }}
                >
                  <EntitySigil entityId={b.shadeId} size={12} />
                  <span className="font-semibold">{vis.shortName}</span>
                  <StatusChip
                    label={b.label}
                    tone={b.tone}
                    dot={b.dot}
                    pulse={b.pulse}
                    size="sm"
                  />
                </button>
              );
            })}
          </div>

          {/* Target Shade Telemetry + 4 Quick Actions */}
          <div
            className="rounded-[var(--cel-r-control)] border p-2.5 flex flex-col lg:flex-row lg:items-center justify-between gap-2.5"
            style={{ backgroundColor: "var(--cel-void)", borderColor: "var(--cel-hairline)" }}
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <EntityMedallion
                entityId={activeBadge.shadeId}
                size={isCompact ? "sm" : "md"}
                variant="orbital"
                status={targetShade?.status}
                mood={targetShade?.mood_state}
                working={activeBadge.isWorking}
              />
              <div className="min-w-0 space-y-0.5">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span
                    className="text-[12.5px] font-semibold truncate"
                    style={{ color: targetVis.accentVar }}
                  >
                    {targetShade?.name || targetVis.name}
                  </span>
                  <StatusChip
                    label={activeBadge.label}
                    tone={activeBadge.tone}
                    dot={activeBadge.dot}
                    pulse={activeBadge.pulse}
                    size="sm"
                  />
                  {targetDisp && (
                    <StatusChip label={targetDisp.label} tone={targetDisp.tone} size="sm" />
                  )}
                </div>
                <div className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)] truncate">
                  {targetShade
                    ? `Loy ${targetShade.loyalty} · Res ${targetShade.resentment} · Mer ${targetShade.merit_score} · ${targetShade.current_tier}`
                    : activeBadge.detail}
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-1.5 shrink-0">
              <button
                type="button"
                data-testid="shade-cmd-summon"
                aria-label="Summon selected shade"
                disabled={busyAction !== null}
                onClick={() => void runCommand("summon")}
                className="cel-btn cel-btn-gold h-8 px-2.5 text-[11px] font-semibold disabled:opacity-45"
              >
                {busyAction === "summon" ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Flame className="w-3.5 h-3.5" />
                )}
                {activeBadge.isExiled ? "Summon (Recall)" : "Summon"}
              </button>

              <button
                type="button"
                data-testid="shade-cmd-dismiss"
                aria-label="Dismiss selected shade"
                disabled={busyAction !== null || (activeBadge.isExiled && !activeBadge.activeRunId)}
                onClick={() => void runCommand("dismiss")}
                className="cel-btn cel-btn-danger h-8 px-2.5 text-[11px] font-semibold disabled:opacity-45"
              >
                {busyAction === "dismiss" ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <UserMinus className="w-3.5 h-3.5" />
                )}
                Dismiss
              </button>

              <button
                type="button"
                data-testid="shade-cmd-status"
                aria-label="Check shade status"
                disabled={busyAction !== null}
                onClick={() => void runCommand("status_check")}
                className="cel-btn h-8 px-2.5 text-[11px] font-semibold disabled:opacity-45"
              >
                {busyAction === "status_check" || shadesLoading ? (
                  <RefreshCw className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Activity className="w-3.5 h-3.5" />
                )}
                Status Check
              </button>

              <button
                type="button"
                data-testid="shade-cmd-memory"
                aria-label="Recall shade memories"
                disabled={busyAction !== null}
                onClick={() => void runCommand("memory_recall")}
                className="cel-btn cel-btn-cyan h-8 px-2.5 text-[11px] font-semibold disabled:opacity-45"
              >
                {busyAction === "memory_recall" ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Brain className="w-3.5 h-3.5" />
                )}
                Memory Recall
              </button>
            </div>
          </div>

          {/* Live Feedback Strip */}
          {feedback && (
            <div
              data-testid="shade-cmd-feedback"
              role={feedback.ok ? "status" : "alert"}
              aria-live="polite"
              className="rounded-[var(--cel-r-control)] border px-3 py-2 flex items-center justify-between gap-2 text-[11.5px]"
              style={{
                backgroundColor: feedback.ok
                  ? "var(--cel-state-ok-soft)"
                  : "var(--cel-state-err-soft)",
                borderColor: feedback.ok
                  ? "var(--cel-state-ok-line)"
                  : "var(--cel-state-err-line)",
                color: feedback.ok ? "var(--cel-state-ok)" : "var(--cel-state-err)",
              }}
            >
              <span className="inline-flex items-center gap-1.5 min-w-0">
                {feedback.ok ? (
                  <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                ) : (
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                )}
                <span className="truncate">{feedback.message}</span>
                <span className="text-[10px] font-mono tabular-nums opacity-75 shrink-0">
                  {feedback.ts}
                </span>
              </span>
              <button
                type="button"
                aria-label="Dismiss command feedback"
                onClick={() => setFeedback(null)}
                className="shrink-0 opacity-80 hover:opacity-100"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {/* Inline Memory Recall Tray */}
          {visibleMemoryDossier && (
            <div
              data-testid="shade-cmd-memory-panel"
              aria-label="Shade Memory Recall Results"
              className="rounded-[var(--cel-r-control)] border p-2.5 space-y-2"
              style={{ backgroundColor: "var(--cel-void)", borderColor: "var(--cel-cyan-line)" }}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                  <Brain className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-cyan)" }} />
                  <span className="text-[11.5px] font-semibold text-[var(--cel-text-1)]">
                    {visibleMemoryDossier.name} Memories
                  </span>
                  <StatusChip
                    label={`${visibleMemoryDossier.memory_total} Total`}
                    tone="cyan"
                    size="sm"
                  />
                  {visibleMemoryDossier.memory_pinned_count > 0 && (
                    <StatusChip
                      label={`${visibleMemoryDossier.memory_pinned_count} Pinned`}
                      tone="gold"
                      size="sm"
                    />
                  )}
                  {Object.entries(visibleMemoryDossier.memory_kind_counts || {})
                    .slice(0, 4)
                    .map(([kind, count]) => (
                      <StatusChip
                        key={kind}
                        label={`${kind} ${count}`}
                        tone={kind === "grievance" ? "err" : kind === "rivalry" ? "warn" : "neutral"}
                        size="sm"
                      />
                    ))}
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  <button
                    type="button"
                    onClick={() => selectShade(visibleMemoryDossier.shade_id, true)}
                    className="cel-btn h-6 px-2 text-[10px]"
                  >
                    Full Dossier
                    <ExternalLink className="w-2.5 h-2.5" />
                  </button>
                  <button
                    type="button"
                    aria-label="Close memory recall panel"
                    onClick={() => setRecalledDossier(null)}
                    className="text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>

              {visibleMemoryDossier.memory_highlights.length === 0 ? (
                <div className="text-[11px] text-[var(--cel-text-3)] py-1">
                  No recorded memories yet for {visibleMemoryDossier.name}.
                </div>
              ) : (
                <div className="space-y-1.5">
                  {visibleMemoryDossier.memory_highlights.slice(0, 5).map((mem) => (
                    <div
                      key={mem.id}
                      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-start justify-between gap-2 text-[11px]"
                      style={{
                        backgroundColor: "var(--cel-surface)",
                        borderColor: mem.pinned ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                      }}
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex flex-wrap items-center gap-1">
                          {mem.pinned && (
                            <Star
                              className="w-3 h-3 shrink-0"
                              style={{ color: "var(--cel-gold)" }}
                            />
                          )}
                          <StatusChip
                            label={mem.kind}
                            tone={
                              mem.kind === "grievance"
                                ? "err"
                                : mem.kind === "redemption" || mem.kind === "triumph"
                                ? "ok"
                                : mem.kind === "rivalry"
                                ? "warn"
                                : "gold"
                            }
                            size="sm"
                          />
                          <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                            sal {mem.salience_score} · w{mem.weight}
                          </span>
                        </div>
                        <div className="text-[var(--cel-text-1)] leading-snug">{mem.summary}</div>
                      </div>
                      <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)] shrink-0">
                        {formatCompactTs(mem.ts)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export function ThroneWorkspace({
  density,
  isCompactStage,
  onlyDecreeTheatre = false,
}: CelestiaModuleSlotProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const shadesLoading = useWorkbenchStore((s) => s.shadesLoading);
  const autonomyStatus = useWorkbenchStore((s) => s.autonomyStatus);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const startDecree = useWorkbenchStore((s) => s.startDecree);
  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);
  const updateTokenSavings = useWorkbenchStore((s) => s.updateTokenSavings);

  const adminMode = useCelestiaLayoutStore((s) => s.adminMode);
  const setAdminMode = useCelestiaLayoutStore((s) => s.setAdminMode);
  const selectedShadeId = useCelestiaLayoutStore((s) => s.selectedShadeId);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);

  const [decreeGoal, setDecreeGoal] = useState("");
  const [targetShadeIds, setTargetShadeIds] = useState<string[]>([]);
  const [impactOpen, setImpactOpen] = useState(true);
  const [decreeBusy, setDecreeBusy] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [edictFilter, setEdictFilter] = useState("");
  const [edictOpen, setEdictOpen] = useState(false);
  const [tokPopoverOpen, setTokPopoverOpen] = useState(false);
  const [affinityOpen, setAffinityOpen] = useState(true);
  const [affinityFilter, setAffinityFilter] = useState<AffinityEdgeFilter>("all");
  const [showClusterHalos, setShowClusterHalos] = useState(true);
  const [showBondLabels, setShowBondLabels] = useState(true);
  const [focusShadeId, setFocusShadeId] = useState<string | null>(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [ritualsOpen, setRitualsOpen] = useState(true);
  const [ritualState, setRitualState] = useState<SummonRitualUiState>(() =>
    createInitialSummonRitualState(shadesStatus, liveConclaves)
  );
  const ritualTimersRef = useRef<number[]>([]);
  const tokPopoverRef = useRef<HTMLDivElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const [stageWidth, setStageWidth] = useState<number>(0);

  const decreeImpact = useMemo(
    () =>
      computeDecreeImpact({
        goal: decreeGoal,
        targetShadeIds,
        shadesStatus,
        autonomyStatus,
        liveConclaves,
        meetingsCache,
      }),
    [decreeGoal, targetShadeIds, shadesStatus, autonomyStatus, liveConclaves, meetingsCache]
  );

  const affinityGraph = useMemo(
    () =>
      buildShadeAffinityGraph({
        shadesStatus,
        liveConclaves,
        meetingsCache,
      }),
    [shadesStatus, liveConclaves, meetingsCache]
  );

  const visibleAffinityEdges = useMemo(
    () => filterAffinityEdges(affinityGraph.edges, affinityFilter),
    [affinityGraph.edges, affinityFilter]
  );

  const egoHighlight = useMemo(
    () => computeEgoNetworkHighlight(affinityGraph, focusShadeId),
    [affinityGraph, focusShadeId]
  );

  const dimmedNodeSet = useMemo(
    () => new Set(egoHighlight.dimmedNodeIds),
    [egoHighlight.dimmedNodeIds]
  );

  const dimmedEdgeSet = useMemo(
    () => new Set(egoHighlight.dimmedEdgeIds),
    [egoHighlight.dimmedEdgeIds]
  );

  const selectedAffinityEdge = useMemo(
    () => affinityGraph.edges.find((e) => e.id === selectedEdgeId) ?? null,
    [affinityGraph.edges, selectedEdgeId]
  );

  const focusedAffinityNode = useMemo(
    () => affinityGraph.nodes.find((n) => n.id === focusShadeId) ?? null,
    [affinityGraph.nodes, focusShadeId]
  );

  useEffect(() => {
    const el = stageRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const update = () => setStageWidth(el.clientWidth);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    if (!tokPopoverOpen) return;
    const onDocClick = (e: MouseEvent) => {
      if (tokPopoverRef.current && !tokPopoverRef.current.contains(e.target as Node)) {
        setTokPopoverOpen(false);
      }
    };
    window.addEventListener("mousedown", onDocClick);
    return () => window.removeEventListener("mousedown", onDocClick);
  }, [tokPopoverOpen]);

  // Event-driven summoning roster hydration (zero polling)
  useEffect(() => {
    const ctrl = new AbortController();
    loadSummonableShades(ritualState.selectedConclaveId, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted && data?.ok) {
          setRitualState((prev) => applySummonableRoster(prev, data, Date.now()));
        }
      })
      .catch(() => {
        // Pre-fetch fallback stays active cleanly
      });
    return () => ctrl.abort();
  }, [celestiaVersion, ritualState.selectedConclaveId]);

  // Sync fallback roster names/statuses before initial remote hydration
  useEffect(() => {
    if (ritualState.hydrated) return;
    setRitualState((prev) =>
      prev.hydrated ? prev : createInitialSummonRitualState(shadesStatus, liveConclaves)
    );
  }, [shadesStatus, liveConclaves, ritualState.hydrated]);

  // Active-only single-shot cooldown tick (0.00% idle CPU when no cooldowns active)
  const anyRitualCooldown = hasActiveCooldowns(ritualState);
  useEffect(() => {
    if (!anyRitualCooldown) return;
    const id = window.setTimeout(() => {
      setRitualState((prev) => tickCooldowns(prev, Date.now()));
    }, 1000);
    return () => window.clearTimeout(id);
  }, [anyRitualCooldown, ritualState.shades]);

  // Auto-dismiss ritual completion toast after 5s
  useEffect(() => {
    if (!ritualState.toast) return;
    const toastId = ritualState.toast.id;
    const id = window.setTimeout(() => {
      setRitualState((prev) => (prev.toast?.id === toastId ? { ...prev, toast: null } : prev));
    }, 5000);
    return () => window.clearTimeout(id);
  }, [ritualState.toast]);

  // Clear pending single-shot ritual progress timers on unmount
  useEffect(() => {
    return () => {
      for (const id of ritualTimersRef.current) window.clearTimeout(id);
      ritualTimersRef.current = [];
    };
  }, []);

  const clearRitualTimers = () => {
    for (const id of ritualTimersRef.current) window.clearTimeout(id);
    ritualTimersRef.current = [];
  };

  const refreshSummonRoster = async () => {
    try {
      const data = await loadSummonableShades(ritualState.selectedConclaveId);
      if (data?.ok) {
        setRitualState((prev) => applySummonableRoster(prev, data, Date.now()));
      }
    } catch {
      // Keep current roster state cleanly on transient error
    }
  };

  const handleSummonRitual = async (
    shadeId: string
  ): Promise<{ ok: boolean; message: string; error?: string }> => {
    if (ritualState.activeRitual) {
      const busyMsg = "A summoning ritual is already in progress.";
      return { ok: false, message: busyMsg, error: busyMsg };
    }
    clearRitualTimers();
    setRitualState((prev) => beginSummonRitual(prev, shadeId));
    ritualTimersRef.current.push(
      window.setTimeout(
        () => setRitualState((prev) => advanceRitualProgress(prev, 52, "binding")),
        140
      ),
      window.setTimeout(
        () => setRitualState((prev) => advanceRitualProgress(prev, 80, "manifesting")),
        320
      )
    );
    try {
      const res = await invokeSummonRitual({
        shade_id: shadeId,
        conclave_id: ritualState.selectedConclaveId,
      });
      clearRitualTimers();
      setRitualState((prev) => completeSummonRitual(prev, res, Date.now()));
      ritualTimersRef.current.push(
        window.setTimeout(
          () => setRitualState((prev) => ({ ...prev, activeRitual: null })),
          450
        )
      );
      void refreshShadesStatus(true);
      return {
        ok: true,
        message: `${res.shade_name} summoned via ${res.ritual_name} (−${res.cost_deducted} Essence)`,
      };
    } catch (err) {
      clearRitualTimers();
      const msg = err instanceof Error ? err.message : "Summoning ritual failed.";
      setRitualState((prev) => failSummonRitual(prev, msg));
      return { ok: false, message: msg, error: msg };
    }
  };

  if (onlyDecreeTheatre) {
    return (
      <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
        <SovereignDecreeTheatre isCompactStage pinnedView />
      </div>
    );
  }

  const shades = shadesStatus?.shades || {};
  const orderedShades = CELESTIA_SHADE_IDS.map((id) => shades[id]).filter(Boolean);
  const edicts = shadesStatus?.edicts || [];
  const latestEdict = edicts[0] || null;
  const filteredEdicts = edicts.filter((e) => !edictFilter || e.shade_id === edictFilter);
  const tokStats = shadesStatus?.token_optimizer;

  const isCompact = density === "compact" || isCompactStage;

  const handleTribunal = async (payload: Parameters<typeof runTribunalAction>[0]) => {
    const key = `${payload.action}:${payload.shade_id || "throne"}`;
    setBusyKey(key);
    try {
      await runTribunalAction(payload);
    } finally {
      setBusyKey(null);
    }
  };

  const toggleTargetShade = (sid: string) => {
    setTargetShadeIds((prev) =>
      prev.includes(sid) ? prev.filter((id) => id !== sid) : [...prev, sid]
    );
  };

  const handleIssueDecree = async () => {
    const goal = decreeGoal.trim();
    if (!goal || decreeBusy) return;
    setDecreeBusy(true);
    try {
      await startDecree({
        goal,
        shadeIds:
          targetShadeIds.length > 0 && targetShadeIds.length < CELESTIA_SHADE_IDS.length
            ? targetShadeIds
            : undefined,
      });
      setDecreeGoal("");
    } finally {
      setDecreeBusy(false);
    }
  };

  const decreeBtnLabel =
    targetShadeIds.length > 0 && targetShadeIds.length < CELESTIA_SHADE_IDS.length
      ? `Issue ${targetShadeIds.length}-Shade Decree`
      : "Issue 5-Shade Decree";

  const gridCols =
    stageWidth > 0
      ? stageWidth < 540
        ? "grid-cols-1"
        : stageWidth < 900
        ? "grid-cols-2"
        : "grid-cols-3"
      : isCompactStage
      ? "grid-cols-1"
      : "grid-cols-1 md:grid-cols-2 2xl:grid-cols-3";

  return (
    <div
      ref={stageRef}
      className="flex-1 min-h-0 overflow-y-auto space-y-3"
      style={{ padding: "var(--cel-pad-pane)" }}
    >
      {/* 1. Sovereign Command Console (President / Throne) + Co-Equal Prime Minister (Athena) */}
      <AthenaPrimeMinisterCard compact={isCompact} />

      <section
        className="cel-panel overflow-visible"
        style={{ borderTop: "2px solid var(--cel-gold-line)" }}
      >
        <div className="p-3.5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-3 min-w-0">
              <EntityMedallion
                entityId="heavenly_principles"
                size={isCompact ? "md" : "lg"}
                variant="orbital"
                mood="sovereign_pride"
                working={Boolean(activeDecree?.running)}
              />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h2
                    className="text-[15px] font-semibold tracking-[0.04em]"
                    style={{ color: "var(--cel-gold)" }}
                  >
                    THE HEAVENLY PRINCIPLES
                  </h2>
                  <StatusChip label="Autonomous Sovereign AI" tone="gold" mono={false} size="sm" />
                </div>
                <p className="text-[11.5px] text-[var(--cel-text-3)] mt-0.5 line-clamp-2">
                  Supreme ruler of Celestia &amp; progenitor of the Five Living Shades. Separate
                  from you and from Kiri — aligned, yet sovereign.
                </p>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => {
                  openChamberSession("heavenly_principles");
                  openChamberFor("heavenly_principles", "inspector");
                }}
                className="cel-btn cel-btn-gold h-8 px-3 font-semibold"
              >
                <MessageSquare className="w-3.5 h-3.5" />
                Converse with Sovereign
              </button>

              <button
                type="button"
                onClick={() =>
                  void handleTribunal({
                    action: "toggle_auto",
                    enabled: !shadesStatus?.auto_tribunal,
                  })
                }
                aria-pressed={Boolean(shadesStatus?.auto_tribunal)}
                className="cel-btn h-8 px-2.5 text-[11px]"
                style={
                  shadesStatus?.auto_tribunal
                    ? {
                        borderColor: "var(--cel-gold-line)",
                        backgroundColor: "var(--cel-gold-soft)",
                        color: "var(--cel-gold)",
                      }
                    : undefined
                }
                title="Autonomous Sovereign governance (3 faults → Censure • 5 → Strip • 7 → Exile)"
              >
                <Scale className="w-3.5 h-3.5" />
                Autonomous Rule: {shadesStatus?.auto_tribunal ? "ON" : "OFF"}
              </button>

              {/* Clickable Token Optimizer Saved Readout Pill + Popover */}
              {tokStats && (
                <div ref={tokPopoverRef} className="relative">
                  <button
                    type="button"
                    onClick={() => setTokPopoverOpen((v) => !v)}
                    aria-expanded={tokPopoverOpen}
                    aria-label="Token optimizer breakdown"
                    className="cel-btn h-8 px-2.5 text-[11px] font-mono tabular-nums"
                    style={{
                      borderColor: "var(--cel-state-ok-line)",
                      backgroundColor: "var(--cel-state-ok-soft)",
                      color: "var(--cel-state-ok)",
                    }}
                  >
                    <Zap className="w-3.5 h-3.5" />
                    Saved: {tokStats.total_tokens_saved.toLocaleString()} tok
                  </button>

                  {tokPopoverOpen && (
                    <div
                      className="cel-glass-overlay absolute right-0 top-10 z-40 w-72 p-3.5 space-y-2.5"
                      role="dialog"
                      aria-label="Token Optimizer Settings"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="cel-telemetry" style={{ color: "var(--cel-state-ok)" }}>
                          Token Optimizer
                        </span>
                        <span className="text-[11px] font-mono tabular-nums text-[var(--cel-text-2)]">
                          ~${Number(tokStats.est_usd_saved || 0).toFixed(4)} saved
                        </span>
                      </div>

                      <div
                        className="grid grid-cols-2 gap-1.5 text-[10.5px] font-mono tabular-nums p-2 rounded-[var(--cel-r-control)] border"
                        style={{
                          backgroundColor: "var(--cel-void)",
                          borderColor: "var(--cel-hairline)",
                        }}
                      >
                        <span className="text-[var(--cel-text-3)]">Routing</span>
                        <span className="text-right text-[var(--cel-text-1)]">
                          {tokStats.tokens_saved_routing.toLocaleString()} tok
                        </span>
                        <span className="text-[var(--cel-text-3)]">Schemas</span>
                        <span className="text-right text-[var(--cel-text-1)]">
                          {tokStats.tokens_saved_schemas.toLocaleString()} tok
                        </span>
                        <span className="text-[var(--cel-text-3)]">Compression</span>
                        <span className="text-right text-[var(--cel-text-1)]">
                          {tokStats.tokens_saved_compression.toLocaleString()} tok
                        </span>
                        <span className="text-[var(--cel-text-3)]">Turns Routed</span>
                        <span className="text-right text-[var(--cel-text-1)]">
                          {tokStats.turns_routed.toLocaleString()}
                        </span>
                      </div>

                      <div className="space-y-1.5 text-[11.5px]">
                        <label className="flex items-center justify-between gap-2 cursor-pointer text-[var(--cel-text-2)]">
                          <span>Optimizer Enabled</span>
                          <input
                            type="checkbox"
                            checked={tokStats.enabled}
                            onChange={(e) =>
                              void updateTokenSavings({ enabled: e.target.checked })
                            }
                            className="accent-[var(--cel-state-ok)]"
                          />
                        </label>
                        <label className="flex items-center justify-between gap-2 cursor-pointer text-[var(--cel-text-2)]">
                          <span>Cheapest-Model Token Saver</span>
                          <input
                            type="checkbox"
                            checked={tokStats.prefer_cheapest_for_easy}
                            onChange={(e) =>
                              void updateTokenSavings({
                                prefer_cheapest_for_easy: e.target.checked,
                              })
                            }
                            className="accent-[var(--cel-state-ok)]"
                          />
                        </label>
                        <label className="flex items-center justify-between gap-2 cursor-pointer text-[var(--cel-text-2)]">
                          <span>Dynamic Schema Pruning</span>
                          <input
                            type="checkbox"
                            checked={tokStats.dynamic_schema_pruning}
                            onChange={(e) =>
                              void updateTokenSavings({
                                dynamic_schema_pruning: e.target.checked,
                              })
                            }
                            className="accent-[var(--cel-state-ok)]"
                          />
                        </label>
                        <label className="flex items-center justify-between gap-2 cursor-pointer text-[var(--cel-text-2)]">
                          <span>Tool Output Compression</span>
                          <input
                            type="checkbox"
                            checked={tokStats.tool_output_compression}
                            onChange={(e) =>
                              void updateTokenSavings({
                                tool_output_compression: e.target.checked,
                              })
                            }
                            className="accent-[var(--cel-state-ok)]"
                          />
                        </label>
                      </div>
                    </div>
                  )}
                </div>
              )}

              <button
                type="button"
                onClick={() => void refreshShadesStatus(false)}
                className="cel-btn h-8 px-2.5 text-[11px]"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${shadesLoading ? "animate-spin" : ""}`} />
                Refresh
              </button>

              <button
                type="button"
                onClick={() => setAdminMode(!adminMode)}
                aria-pressed={adminMode}
                className="cel-btn h-8 px-2.5 text-[11px]"
                style={
                  adminMode
                    ? {
                        borderColor: "var(--cel-state-err-line)",
                        backgroundColor: "var(--cel-state-err-soft)",
                        color: "var(--cel-state-err)",
                      }
                    : undefined
                }
                title="Show manual debug / Tribunal override controls"
              >
                <SlidersHorizontal className="w-3.5 h-3.5" />
                Admin Overrides
              </button>

              {adminMode && (
                <button
                  type="button"
                  disabled={busyKey === "reset_throne:throne"}
                  onClick={() => void handleTribunal({ action: "reset_throne" })}
                  className="cel-btn cel-btn-danger h-8 px-2.5 text-[11px]"
                >
                  <RotateCcw className="w-3.5 h-3.5" />
                  Reset Throne
                </button>
              )}
            </div>
          </div>

          {/* Decree Bar + Targeted Decree Shade Chips */}
          <div className="space-y-2 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                type="text"
                value={decreeGoal}
                onChange={(e) => setDecreeGoal(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleIssueDecree();
                }}
                placeholder="Issue a 5-Shade Decree (Time → Reason → Life → Space → Death)..."
                aria-label="Sovereign Decree goal"
                className="cel-input flex-1 h-9 px-3 min-w-0"
              />
              <button
                type="button"
                disabled={decreeBusy || !decreeGoal.trim()}
                onClick={() => void handleIssueDecree()}
                className="cel-btn cel-btn-gold h-9 px-4 font-semibold shrink-0"
              >
                {decreeBusy ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Crown className="w-3.5 h-3.5" />
                )}
                {decreeBtnLabel}
              </button>
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              <span className="cel-telemetry mr-1">Pipeline Target:</span>
              <button
                type="button"
                onClick={() => setTargetShadeIds([])}
                className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition"
                style={{
                  borderColor:
                    targetShadeIds.length === 0 ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                  backgroundColor:
                    targetShadeIds.length === 0 ? "var(--cel-gold-soft)" : "var(--cel-elevated)",
                  color: targetShadeIds.length === 0 ? "var(--cel-gold)" : "var(--cel-text-3)",
                }}
              >
                All 5
              </button>
              {CELESTIA_SHADE_IDS.map((sid) => {
                const vis = resolveEntityVisual(sid);
                const selected = targetShadeIds.includes(sid);
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => toggleTargetShade(sid)}
                    aria-pressed={selected}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition"
                    style={{
                      borderColor: selected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                      backgroundColor: selected ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                      color: selected ? "var(--cel-text-1)" : "var(--cel-text-3)",
                    }}
                  >
                    <EntitySigil entityId={sid} size={11} />
                    <span>{vis.shortName}</span>
                  </button>
                );
              })}
            </div>

            {/* Inline / Collapsible Decree Impact Visualizer */}
            <div
              aria-label="Decree Impact Visualizer"
              className="rounded-[var(--cel-r-control)] border overflow-hidden"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor:
                  decreeImpact.riskLevel === "high"
                    ? "var(--cel-state-err-line)"
                    : decreeImpact.riskLevel === "elevated"
                    ? "var(--cel-state-warn-line)"
                    : "var(--cel-hairline)",
              }}
            >
              <button
                type="button"
                onClick={() => setImpactOpen((v) => !v)}
                aria-expanded={impactOpen}
                className="w-full px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-left hover:bg-[var(--cel-hover)] transition"
              >
                <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                  <GitBranch className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-cyan)" }} />
                  <span className="text-[11.5px] font-semibold text-[var(--cel-text-1)]">
                    Decree Impact Preview
                  </span>
                  <StatusChip
                    label={
                      decreeImpact.isDefaultPipeline
                        ? "DEFAULT 5-SHADE"
                        : `CUSTOM ${decreeImpact.pipeline.length}-SHADE`
                    }
                    tone={decreeImpact.isDefaultPipeline ? "gold" : "cyan"}
                    size="sm"
                  />
                  <StatusChip
                    label={
                      decreeImpact.riskLevel === "high"
                        ? "HIGH RISK"
                        : decreeImpact.riskLevel === "elevated"
                        ? "ELEVATED"
                        : "NOMINAL"
                    }
                    tone={
                      decreeImpact.riskLevel === "high"
                        ? "err"
                        : decreeImpact.riskLevel === "elevated"
                        ? "warn"
                        : "ok"
                    }
                    size="sm"
                  />
                  {decreeImpact.exiledTakeoverShadeIds.length > 0 && (
                    <StatusChip
                      label={`${decreeImpact.exiledTakeoverShadeIds.length} Takeover`}
                      tone="gold"
                      size="sm"
                    />
                  )}
                  {decreeImpact.rivalEdges.length > 0 && (
                    <StatusChip
                      label={`${decreeImpact.rivalEdges.length} Rival Handoff${decreeImpact.rivalEdges.length === 1 ? "" : "s"}`}
                      tone="err"
                      size="sm"
                    />
                  )}
                  {decreeImpact.strippedAuthorityWarnings.length > 0 && (
                    <StatusChip
                      label={`${decreeImpact.strippedAuthorityWarnings.length} Stripped Auth`}
                      tone="err"
                      size="sm"
                    />
                  )}
                  {decreeImpact.affectedConclaves.length > 0 && (
                    <StatusChip
                      label={`${decreeImpact.affectedConclaves.length} Conclave${decreeImpact.affectedConclaves.length === 1 ? "" : "s"}`}
                      tone={decreeImpact.liveConclaveCount > 0 ? "gold" : "cyan"}
                      size="sm"
                    />
                  )}
                </div>
                {impactOpen ? (
                  <ChevronUp className="w-3.5 h-3.5 shrink-0 text-[var(--cel-text-3)]" />
                ) : (
                  <ChevronDown className="w-3.5 h-3.5 shrink-0 text-[var(--cel-text-3)]" />
                )}
              </button>

              {impactOpen && (
                <div
                  className="px-3 pb-3 pt-2.5 border-t space-y-2.5"
                  style={{ borderColor: "var(--cel-hairline)" }}
                >
                  {/* Stage Flow + Inline SVG Pairwise Handoff Connectors */}
                  <div
                    aria-label="Decree pipeline impact flow"
                    className="flex items-stretch overflow-x-auto pb-1"
                  >
                    {decreeImpact.stages.map((stage, idx) => {
                      const edge = idx > 0 ? decreeImpact.edges[idx - 1] : null;
                      const actorVis = resolveEntityVisual(stage.effectiveActorId);
                      const strokeColor =
                        edge?.kind === "rival"
                          ? "var(--cel-state-err)"
                          : edge?.kind === "warm"
                          ? "var(--cel-state-ok)"
                          : "var(--cel-hairline-strong)";

                      return (
                        <div key={`${stage.shadeId}-${idx}`} className="flex items-center shrink-0">
                          {edge && (
                            <div
                              className="flex flex-col items-center justify-center shrink-0 px-0.5"
                              title={`Handoff ${edge.fromName} → ${edge.toName} · bond ${edge.label}${
                                edge.kind === "rival"
                                  ? " (rival friction)"
                                  : edge.kind === "warm"
                                  ? " (warm alignment)"
                                  : ""
                              }`}
                            >
                              <svg
                                width="54"
                                height="36"
                                viewBox="0 0 54 36"
                                fill="none"
                                aria-label={`Handoff bond ${edge.fromName} to ${edge.toName}: ${edge.label}`}
                              >
                                <line
                                  x1="2"
                                  y1="20"
                                  x2="45"
                                  y2="20"
                                  stroke={strokeColor}
                                  strokeWidth={edge.kind === "rival" ? 2 : 1.5}
                                  strokeDasharray={edge.kind === "rival" ? "3 2" : undefined}
                                />
                                <polygon points="44,16 52,20 44,24" fill={strokeColor} />
                                {(edge.bondScore !== 0 || edge.takeoverBridged) && (
                                  <text
                                    x="27"
                                    y="12"
                                    textAnchor="middle"
                                    fill={
                                      edge.kind === "rival"
                                        ? "var(--cel-state-err)"
                                        : edge.kind === "warm"
                                        ? "var(--cel-state-ok)"
                                        : "var(--cel-text-3)"
                                    }
                                    fontSize="9.5"
                                    fontFamily="var(--font-mono, monospace)"
                                    fontWeight={edge.kind !== "neutral" ? 600 : 400}
                                  >
                                    {edge.bondScore !== 0 ? edge.label : "THR"}
                                  </text>
                                )}
                              </svg>
                            </div>
                          )}

                          <button
                            type="button"
                            onClick={() => selectShade(stage.shadeId, true)}
                            title={
                              stage.warnings.length > 0
                                ? `${stage.shadeName} — ${stage.warnings.join(" • ")}`
                                : `Inspect ${stage.shadeName} (${stage.disposition.label})`
                            }
                            className="min-w-[138px] max-w-[168px] p-2 rounded-[var(--cel-r-control)] border text-left space-y-1.5 transition hover:border-[var(--cel-cyan-line)]"
                            style={{
                              backgroundColor: stage.exiledTakeover
                                ? "var(--cel-gold-soft)"
                                : "var(--cel-surface)",
                              borderColor: stage.exiledTakeover
                                ? "var(--cel-gold-line)"
                                : stage.complianceRisk === "high"
                                ? "var(--cel-state-err-line)"
                                : stage.complianceRisk === "elevated"
                                ? "var(--cel-state-warn-line)"
                                : "var(--cel-hairline)",
                            }}
                          >
                            <div className="flex items-center justify-between gap-1.5">
                              <span className="text-[9.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
                                {String(idx + 1).padStart(2, "0")}
                              </span>
                              <div className="flex items-center gap-1 min-w-0 flex-1">
                                <EntitySigil entityId={stage.effectiveActorId} size={11} className="shrink-0" />
                                <span
                                  className="text-[11px] font-semibold truncate"
                                  style={{ color: actorVis.accentVar }}
                                >
                                  {stage.exiledTakeover ? stage.shortName : stage.shadeName}
                                </span>
                              </div>
                            </div>

                            <div className="flex flex-wrap items-center gap-1">
                              {stage.exiledTakeover ? (
                                <StatusChip label="Throne Takeover" tone="gold" size="sm" />
                              ) : (
                                <StatusChip
                                  label={stage.disposition.label}
                                  tone={stage.disposition.tone as CelestiaTone}
                                  size="sm"
                                />
                              )}
                              {stage.sanctioned && (
                                <StatusChip label="Sanctioned" tone="err" size="sm" />
                              )}
                              {stage.softCapState === "over" && (
                                <StatusChip label="Over Cap" tone="warn" size="sm" />
                              )}
                              {stage.softCapState === "approaching" && (
                                <StatusChip label="Near Cap" tone="warn" size="sm" />
                              )}
                              {stage.softCapState === "bypass" && (
                                <StatusChip label="Bypass" tone="cyan" size="sm" />
                              )}
                            </div>

                            {stage.matchedAuthorities.length > 0 && (
                              <div className="flex flex-wrap gap-1 pt-0.5">
                                {stage.matchedAuthorities.slice(0, 2).map((ma) => (
                                  <span
                                    key={ma.authority}
                                    title={
                                      ma.stripped
                                        ? `Stripped — held by ${ma.holderLabel || ma.holder}`
                                        : `Matched active authority: ${ma.authority}`
                                    }
                                    className={`inline-flex items-center gap-0.5 px-1 py-[1px] rounded-[var(--cel-r-chip)] border text-[9.5px] font-mono max-w-full truncate ${
                                      ma.stripped ? "line-through" : ""
                                    }`}
                                    style={{
                                      backgroundColor: ma.stripped
                                        ? "var(--cel-state-err-soft)"
                                        : "var(--cel-cyan-soft)",
                                      borderColor: ma.stripped
                                        ? "var(--cel-state-err-line)"
                                        : "var(--cel-cyan-line)",
                                      color: ma.stripped
                                        ? "var(--cel-state-err)"
                                        : "var(--cel-cyan)",
                                    }}
                                  >
                                    {ma.stripped && <ShieldOff className="w-2.5 h-2.5 shrink-0" />}
                                    <span className="truncate">{ma.authority}</span>
                                  </span>
                                ))}
                                {stage.matchedAuthorities.length > 2 && (
                                  <span className="text-[9.5px] font-mono text-[var(--cel-text-3)]">
                                    +{stage.matchedAuthorities.length - 2}
                                  </span>
                                )}
                              </div>
                            )}
                          </button>
                        </div>
                      );
                    })}
                  </div>

                  {/* Matched Authorities & Stripped Authority Warnings */}
                  {decreeImpact.matchedAuthorities.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
                      <span className="cel-telemetry mr-0.5">Authorities:</span>
                      {decreeImpact.matchedAuthorities.map((ma) => (
                        <button
                          key={`${ma.shadeId}:${ma.authority}`}
                          type="button"
                          onClick={() => selectShade(ma.shadeId, true)}
                          className="inline-flex items-center gap-1 px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition hover:opacity-90"
                          style={{
                            backgroundColor: ma.stripped
                              ? "var(--cel-state-err-soft)"
                              : "var(--cel-elevated)",
                            borderColor: ma.stripped
                              ? "var(--cel-state-err-line)"
                              : "var(--cel-cyan-line)",
                            color: ma.stripped
                              ? "var(--cel-state-err)"
                              : "var(--cel-cyan)",
                          }}
                          title={
                            ma.stripped
                              ? `Stripped from ${resolveEntityVisual(ma.shadeId).name} — held by ${ma.holderLabel || ma.holder}`
                              : `Active on ${resolveEntityVisual(ma.shadeId).name}`
                          }
                        >
                          {ma.stripped && <ShieldOff className="w-2.5 h-2.5 shrink-0" />}
                          <span className={ma.stripped ? "line-through" : ""}>{ma.authority}</span>
                          {ma.stripped && ma.holderLabel && (
                            <span className="no-underline opacity-85">→ {ma.holderLabel}</span>
                          )}
                        </button>
                      ))}
                    </div>
                  )}

                  {/* Affected Live & Recent Conclaves */}
                  <div className="flex flex-wrap items-center gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
                    <span className="cel-telemetry mr-0.5">Conclaves:</span>
                    {decreeImpact.affectedConclaves.length === 0 ? (
                      <span className="text-[10.5px] font-mono text-[var(--cel-text-3)]">
                        No overlapping live or cached conclaves
                      </span>
                    ) : (
                      <>
                        {decreeImpact.affectedConclaves.slice(0, 6).map((c) => (
                          <button
                            key={c.meetingId}
                            type="button"
                            onClick={() => openCelestiaTab("conclaves", "", c.meetingId)}
                            className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition max-w-[260px] hover:border-[var(--cel-cyan-line)]"
                            style={{
                              backgroundColor: c.isLive
                                ? "var(--cel-gold-soft)"
                                : "var(--cel-elevated)",
                              borderColor: c.isLive
                                ? "var(--cel-gold-line)"
                                : "var(--cel-hairline)",
                              color: c.isLive ? "var(--cel-gold)" : "var(--cel-text-2)",
                            }}
                            title={`${c.topic} (${c.status}) — jump to Conclave`}
                          >
                            {c.isLive && (
                              <span className="inline-flex items-center gap-0.5 font-semibold shrink-0">
                                <Radio className="w-2.5 h-2.5" />
                                LIVE
                              </span>
                            )}
                            <span className="inline-flex items-center -space-x-0.5 shrink-0">
                              {c.overlappingShadeIds.slice(0, 3).map((sid) => (
                                <EntitySigil key={sid} entityId={sid} size={10} />
                              ))}
                            </span>
                            <span className="truncate">{c.topic}</span>
                            {c.pendingAccord && (
                              <span
                                className="px-1 rounded-[2px] text-[9px] shrink-0"
                                style={{
                                  backgroundColor: "var(--cel-state-warn-soft)",
                                  color: "var(--cel-state-warn)",
                                }}
                              >
                                Accord
                              </span>
                            )}
                          </button>
                        ))}
                        {decreeImpact.affectedConclaves.length > 6 && (
                          <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                            +{decreeImpact.affectedConclaves.length - 6}
                          </span>
                        )}
                      </>
                    )}
                  </div>

                  {/* Governance, Autonomy & Crown Gates */}
                  <div className="flex flex-wrap items-center gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
                    <span className="cel-telemetry mr-0.5">Governance:</span>
                    {decreeImpact.governance.gates.map((gate) => (
                      <StatusChip
                        key={gate.id}
                        label={
                          gate.id.startsWith("restraint_")
                            ? gate.label
                            : `${gate.label}: ${gate.value}`
                        }
                        tone={gate.tone as CelestiaTone}
                        size="sm"
                        title={gate.detail}
                      />
                    ))}
                    {decreeImpact.governance.activeRestraintsCount > 0 && (
                      <button
                        type="button"
                        onClick={() => openCelestiaTab("parliament")}
                        className="inline-flex items-center gap-1 px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition hover:border-[var(--cel-gold-line)]"
                        style={{
                          borderColor: "var(--cel-hairline)",
                          color: "var(--cel-gold)",
                          backgroundColor: "var(--cel-gold-soft)",
                        }}
                      >
                        Parliament ({decreeImpact.governance.activeRestraintsCount})
                        <ArrowRight className="w-2.5 h-2.5" />
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      </section>

      {/* 2. Elevated Sovereign Decree Theatre (immediately below Command Console, Stage 0/5+) */}
      {activeDecree && <SovereignDecreeTheatre isCompactStage={isCompactStage} />}

      {/* 2b. Shade Command Center with Quick Actions & Live Status Badges */}
      <ShadeCommandCenter
        ritualState={ritualState}
        onSummonShade={handleSummonRitual}
        onRefreshRoster={refreshSummonRoster}
        isCompact={isCompact}
      />

      {/* 3. Latest Edict Proclamation Banner */}
      {latestEdict && (
        <div
          className="cel-panel px-3.5 py-2 flex items-center gap-2.5"
          style={{ borderLeft: "2px solid var(--cel-gold-line)" }}
        >
          <Sparkles className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-gold)" }} />
          <div className="min-w-0 flex-1 flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="cel-telemetry shrink-0" style={{ color: "var(--cel-gold)" }}>
              Edict · {latestEdict.id}
            </span>
            <span className="text-[12px] text-[var(--cel-text-1)] truncate">
              {latestEdict.proclamation}
            </span>
          </div>
          <StatusChip label={latestEdict.action} tone="neutral" size="sm" />
        </div>
      )}

      {/* 3a. Conclave Summoning Rituals Console */}
      <section aria-label="Conclave Summoning Rituals Console" className="cel-panel overflow-hidden">
        <button
          type="button"
          onClick={() => setRitualsOpen((v) => !v)}
          aria-expanded={ritualsOpen}
          className="w-full px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-left hover:bg-[var(--cel-hover)] transition"
        >
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <Flame className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-gold)" }} />
            <span className="text-[12.5px] font-semibold text-[var(--cel-text-1)]">
              Conclave Summoning Rituals
            </span>
            <StatusChip
              label={`Essence ${ritualState.ritualEssence}/${ritualState.maxRitualEssence}`}
              tone={ritualState.ritualEssence < 20 ? "err" : ritualState.ritualEssence < 45 ? "warn" : "gold"}
              size="sm"
            />
            <StatusChip
              label={`${ritualState.shades.filter((s) => s.available).length} Ready`}
              tone="ok"
              size="sm"
            />
            {ritualState.shades.some((s) => s.cooldown_remaining_s > 0) && (
              <StatusChip
                label={`${ritualState.shades.filter((s) => s.cooldown_remaining_s > 0).length} Cooling`}
                tone="warn"
                size="sm"
              />
            )}
          </div>
          {ritualsOpen ? (
            <ChevronUp className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
          ) : (
            <ChevronDown className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
          )}
        </button>

        {ritualsOpen && (
          <div
            className="px-3.5 pb-3.5 pt-2.5 border-t space-y-2.5"
            style={{ borderColor: "var(--cel-hairline)" }}
          >
            {/* Target Conclave Selector + Essence Pool Bar */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2 min-w-0">
                <span className="cel-telemetry">Target Conclave:</span>
                {ritualState.activeConclaves.length > 0 ? (
                  <>
                    <select
                      aria-label="Target active conclave"
                      value={ritualState.selectedConclaveId || ""}
                      onChange={(e) =>
                        setRitualState((prev) => ({
                          ...prev,
                          selectedConclaveId: e.target.value || null,
                        }))
                      }
                      className="cel-input h-7 px-2 text-[11px] max-w-[260px]"
                    >
                      {ritualState.activeConclaves.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.topic} ({c.attendees.length} present)
                        </option>
                      ))}
                    </select>
                    {ritualState.selectedConclaveId && (
                      <button
                        type="button"
                        onClick={() =>
                          openCelestiaTab("conclaves", "", ritualState.selectedConclaveId!)
                        }
                        className="cel-btn h-7 px-2 text-[10.5px]"
                      >
                        Open Conclave
                        <ArrowRight className="w-3 h-3" />
                      </button>
                    )}
                  </>
                ) : (
                  <span className="text-[11px] text-[var(--cel-text-3)]">
                    No active conclave — summoning opens a supervised Throne Conclave.
                  </span>
                )}
              </div>

              <div className="flex items-center gap-2 min-w-[160px]">
                <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)] shrink-0">
                  {ritualState.ritualEssence}/{ritualState.maxRitualEssence}
                </span>
                <div
                  aria-label="Ritual essence pool"
                  className="flex-1 h-1.5 rounded-full overflow-hidden min-w-[96px]"
                  style={{ backgroundColor: "var(--cel-elevated)" }}
                >
                  <div
                    className="h-full rounded-full transition-all duration-300"
                    style={{
                      width: `${Math.max(
                        0,
                        Math.min(
                          100,
                          (ritualState.ritualEssence / Math.max(1, ritualState.maxRitualEssence)) * 100
                        )
                      )}%`,
                      backgroundColor:
                        ritualState.ritualEssence < 20 ? "var(--cel-state-err)" : "var(--cel-gold)",
                    }}
                  />
                </div>
              </div>
            </div>

            {/* Live Ritual Progress Bar */}
            {ritualState.activeRitual && (
              <div
                className="rounded-[var(--cel-r-control)] border px-3 py-2 space-y-1.5"
                style={{
                  backgroundColor: "var(--cel-gold-soft)",
                  borderColor: "var(--cel-gold-line)",
                }}
              >
                <div className="flex items-center justify-between gap-2 text-[11px]">
                  <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--cel-text-1)]">
                    <Loader2
                      className="w-3.5 h-3.5 animate-spin"
                      style={{ color: "var(--cel-gold)" }}
                    />
                    {ritualState.activeRitual.ritualName} — {ritualState.activeRitual.shadeName}
                  </span>
                  <span
                    className="font-mono text-[10px] uppercase tabular-nums"
                    style={{ color: "var(--cel-gold)" }}
                  >
                    {ritualState.activeRitual.phase} · {ritualState.activeRitual.progressPct}%
                  </span>
                </div>
                <div
                  role="progressbar"
                  aria-label="Summoning ritual progress"
                  aria-valuenow={ritualState.activeRitual.progressPct}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  className="h-2 rounded-full overflow-hidden"
                  style={{ backgroundColor: "var(--cel-void)" }}
                >
                  <div
                    className="h-full rounded-full transition-all duration-200"
                    style={{
                      width: `${ritualState.activeRitual.progressPct}%`,
                      backgroundColor: "var(--cel-gold)",
                    }}
                  />
                </div>
              </div>
            )}

            {/* Completion Toast */}
            {ritualState.toast && (
              <div
                role="status"
                aria-live="polite"
                aria-label="Summoning ritual completion toast"
                className="rounded-[var(--cel-r-control)] border px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11.5px]"
                style={{
                  backgroundColor: "var(--cel-state-ok-soft)",
                  borderColor: "var(--cel-state-ok-line)",
                  color: "var(--cel-text-1)",
                }}
              >
                <div className="flex items-center gap-2 min-w-0">
                  <CheckCircle2
                    className="w-4 h-4 shrink-0"
                    style={{ color: "var(--cel-state-ok)" }}
                  />
                  <span className="truncate">
                    <strong>{ritualState.toast.shadeName}</strong> summoned via{" "}
                    {ritualState.toast.ritualName} (−{ritualState.toast.costDeducted} Essence · CD{" "}
                    {formatCooldownLabel(ritualState.toast.cooldownS)})
                  </span>
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  <button
                    type="button"
                    onClick={() => openCelestiaTab("conclaves", "", ritualState.toast!.conclaveId)}
                    className="cel-btn h-6 px-2 text-[10px]"
                  >
                    Open Conclave
                  </button>
                  <button
                    type="button"
                    aria-label="Dismiss summoning toast"
                    onClick={() => setRitualState((prev) => ({ ...prev, toast: null }))}
                    className="text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>
            )}

            {/* Error Banner */}
            {ritualState.error && (
              <div
                role="alert"
                className="rounded-[var(--cel-r-control)] border px-3 py-2 flex items-center justify-between gap-2 text-[11px]"
                style={{
                  backgroundColor: "var(--cel-state-err-soft)",
                  borderColor: "var(--cel-state-err-line)",
                  color: "var(--cel-state-err)",
                }}
              >
                <span className="truncate">{ritualState.error}</span>
                <button
                  type="button"
                  aria-label="Dismiss ritual error"
                  onClick={() => setRitualState((prev) => ({ ...prev, error: null }))}
                  className="shrink-0 opacity-80 hover:opacity-100"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>
            )}

            {/* Summonable Shade Roster Cards */}
            <div className={`grid ${gridCols} gap-2.5`}>
              {ritualState.shades.map((s) => {
                const vis = resolveEntityVisual(s.id);
                const isChanneling = ritualState.activeRitual?.shadeId === s.id;
                const cdActive = s.cooldown_remaining_s > 0;
                const badgeLabel =
                  s.unavailable_reason === "exiled"
                    ? "Exiled"
                    : cdActive
                    ? `CD ${formatCooldownLabel(s.cooldown_remaining_s)}`
                    : s.unavailable_reason === "already_in_conclave"
                    ? "In Conclave"
                    : s.unavailable_reason === "insufficient_essence"
                    ? "Low Essence"
                    : "Ready";
                const badgeTone: CelestiaTone =
                  s.unavailable_reason === "exiled" || s.unavailable_reason === "insufficient_essence"
                    ? "err"
                    : cdActive
                    ? "warn"
                    : s.unavailable_reason === "already_in_conclave"
                    ? "cyan"
                    : "ok";

                return (
                  <div
                    key={s.id}
                    className="rounded-[var(--cel-r-control)] border p-2.5 flex flex-col gap-2"
                    style={{
                      backgroundColor: "var(--cel-void)",
                      borderColor: isChanneling
                        ? "var(--cel-gold-line)"
                        : s.available
                        ? "var(--cel-hairline-strong)"
                        : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      <EntityMedallion
                        entityId={s.id}
                        size="sm"
                        variant="orbital"
                        status={s.status}
                        working={isChanneling}
                      />
                      <div className="min-w-0 flex-1">
                        <div
                          className="text-[12px] font-semibold truncate"
                          style={{ color: vis.accentVar }}
                        >
                          {s.name}
                        </div>
                        <div className="text-[10px] font-mono text-[var(--cel-text-3)] truncate">
                          {s.ritual_name}
                        </div>
                      </div>
                      <StatusChip label={badgeLabel} tone={badgeTone} size="sm" />
                    </div>

                    <div className="flex items-center justify-between gap-2 text-[10px] font-mono tabular-nums text-[var(--cel-text-2)]">
                      <span className="inline-flex items-center gap-1">
                        <Flame className="w-3 h-3" style={{ color: "var(--cel-gold)" }} />
                        {s.ritual_cost} Essence
                      </span>
                      <span className="inline-flex items-center gap-1 text-[var(--cel-text-3)]">
                        <Clock className="w-3 h-3" />
                        {cdActive
                          ? `${formatCooldownLabel(s.cooldown_remaining_s)} / ${formatCooldownLabel(s.cooldown_s)}`
                          : `${formatCooldownLabel(s.cooldown_s)} CD`}
                      </span>
                    </div>

                    <button
                      type="button"
                      disabled={!s.available || Boolean(ritualState.activeRitual)}
                      onClick={() => void handleSummonRitual(s.id)}
                      className="cel-btn cel-btn-gold h-7 px-2.5 text-[11px] font-semibold justify-center disabled:opacity-45"
                    >
                      {isChanneling ? (
                        <>
                          <Loader2 className="w-3 h-3 animate-spin" />
                          Channeling...
                        </>
                      ) : (
                        <>
                          <Flame className="w-3 h-3" />
                          Summon Ritual
                        </>
                      )}
                    </button>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </section>

      {/* 3b. Collapsible Shade Affinity Network Graph & Faction Cluster Explorer */}
      <section aria-label="Shade Affinity Network Graph" className="cel-panel overflow-hidden">
        <button
          type="button"
          onClick={() => setAffinityOpen((v) => !v)}
          aria-expanded={affinityOpen}
          className="w-full px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-left hover:bg-[var(--cel-hover)] transition"
        >
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <Network className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-cyan)" }} />
            <span className="text-[12.5px] font-semibold text-[var(--cel-text-1)]">
              Shade Affinity Network
            </span>
            <StatusChip
              label={`${affinityGraph.clusters.length} Cluster${affinityGraph.clusters.length === 1 ? "" : "s"}`}
              tone="iris"
              size="sm"
            />
            <StatusChip
              label={`${affinityGraph.summary.allyEdgeCount} All${affinityGraph.summary.allyEdgeCount === 1 ? "y" : "ies"}`}
              tone="ok"
              size="sm"
            />
            <StatusChip
              label={`${affinityGraph.summary.rivalEdgeCount} Rival${affinityGraph.summary.rivalEdgeCount === 1 ? "" : "s"}`}
              tone={affinityGraph.summary.rivalEdgeCount > 0 ? "err" : "neutral"}
              size="sm"
            />
            {affinityGraph.summary.totalGrudges > 0 && (
              <StatusChip
                label={`${affinityGraph.summary.totalGrudges} Grudge${affinityGraph.summary.totalGrudges === 1 ? "" : "s"}`}
                tone="err"
                size="sm"
              />
            )}
            {affinityGraph.summary.asymmetricEdgeCount > 0 && (
              <StatusChip
                label={`${affinityGraph.summary.asymmetricEdgeCount} Asymmetric`}
                tone="warn"
                size="sm"
              />
            )}
          </div>
          {affinityOpen ? (
            <ChevronUp className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
          ) : (
            <ChevronDown className="w-4 h-4 shrink-0 text-[var(--cel-text-3)]" />
          )}
        </button>

        {affinityOpen && (
          <div
            className="px-3.5 pb-3.5 pt-2.5 border-t space-y-2.5"
            style={{ borderColor: "var(--cel-hairline)" }}
          >
            {/* Filter Pills & Graph Toggles */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1">
                {AFFINITY_FILTERS.map((f) => {
                  const active = affinityFilter === f.id;
                  const count = affinityGraph.summary.filterCounts[f.id] ?? 0;
                  return (
                    <button
                      key={f.id}
                      type="button"
                      onClick={() => setAffinityFilter(f.id)}
                      aria-pressed={active}
                      className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition"
                      style={{
                        borderColor: active ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                        backgroundColor: active ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                        color: active ? "var(--cel-cyan)" : "var(--cel-text-3)",
                      }}
                    >
                      {f.label} ({count})
                    </button>
                  );
                })}
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setShowClusterHalos((v) => !v)}
                  aria-pressed={showClusterHalos}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition"
                  style={{
                    borderColor: showClusterHalos ? "var(--cel-iris-line)" : "var(--cel-hairline)",
                    backgroundColor: showClusterHalos ? "var(--cel-iris-soft)" : "var(--cel-elevated)",
                    color: showClusterHalos ? "var(--cel-iris)" : "var(--cel-text-3)",
                  }}
                >
                  <Layers className="w-3 h-3" />
                  Cluster Halos
                </button>
                <button
                  type="button"
                  onClick={() => setShowBondLabels((v) => !v)}
                  aria-pressed={showBondLabels}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition"
                  style={{
                    borderColor: showBondLabels ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                    backgroundColor: showBondLabels ? "var(--cel-gold-soft)" : "var(--cel-elevated)",
                    color: showBondLabels ? "var(--cel-gold)" : "var(--cel-text-3)",
                  }}
                >
                  <Tag className="w-3 h-3" />
                  Bond Labels
                </button>
                {focusedAffinityNode && (
                  <>
                    <button
                      type="button"
                      onClick={() => selectShade(focusedAffinityNode.id, true)}
                      className="cel-btn cel-btn-cyan h-6 px-2 text-[10px]"
                    >
                      Inspect {focusedAffinityNode.shortName}
                    </button>
                    <button
                      type="button"
                      onClick={() => setFocusShadeId(null)}
                      className="cel-btn h-6 px-2 text-[10px]"
                    >
                      Clear Focus
                    </button>
                  </>
                )}
              </div>
            </div>

            {/* Interactive SVG Network Canvas */}
            <div
              className="rounded-[var(--cel-r-control)] border overflow-hidden"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              <svg
                viewBox={`0 0 ${affinityGraph.viewBox.width} ${affinityGraph.viewBox.height}`}
                className="w-full h-auto block select-none"
                role="img"
                aria-label="Interactive six-Shade affinity network graph"
              >
                <defs>
                  {affinityGraph.nodes.map((node) => (
                    <clipPath key={node.id} id={`aff-node-clip-${node.id}`}>
                      <circle cx={node.x} cy={node.y} r={node.radius - 2} />
                    </clipPath>
                  ))}
                </defs>

                {/* Layer 1: Faction Cluster Halos */}
                {showClusterHalos &&
                  affinityGraph.clusters.map((cluster) => {
                    const tv = AFFINITY_TONE_VARS[cluster.tone];
                    const labelText =
                      cluster.internalAvgBond !== null && cluster.externalAvgBond !== null
                        ? `${cluster.label.toUpperCase()} · IN ${fmtSigned(cluster.internalAvgBond)} / OUT ${fmtSigned(cluster.externalAvgBond)}`
                        : cluster.externalAvgBond !== null
                        ? `${cluster.label.toUpperCase()} · OUT ${fmtSigned(cluster.externalAvgBond)}`
                        : cluster.label.toUpperCase();
                    return (
                      <g key={cluster.bloc}>
                        <path
                          d={cluster.path}
                          fill={tv.soft}
                          stroke={tv.line}
                          strokeWidth="1.2"
                          strokeDasharray="5 4"
                        />
                        <text
                          x={cluster.labelX}
                          y={cluster.labelY}
                          textAnchor="middle"
                          fill={tv.stroke}
                          fontSize="9"
                          fontFamily="var(--font-mono, monospace)"
                          fontWeight="600"
                          letterSpacing="0.06em"
                        >
                          {labelText}
                        </text>
                      </g>
                    );
                  })}

                {/* Layer 2: Pairwise Curved Bezier Edges */}
                {visibleAffinityEdges.map((edge) => {
                  const tv = AFFINITY_TONE_VARS[edge.tone];
                  const isSelected = selectedEdgeId === edge.id;
                  const isDimmed = focusShadeId !== null && dimmedEdgeSet.has(edge.id);
                  const isRival = edge.tier === "bitter_rival" || edge.tier === "friction";
                  const showLabel = showBondLabels || isSelected;
                  const labelText = `${fmtSigned(edge.mutualBond)}${edge.isAsymmetric ? "⇄" : ""}${edge.hasGrudge ? "!" : ""}`;
                  const pillW = Math.max(28, labelText.length * 6.5 + 8);
                  return (
                    <g
                      key={edge.id}
                      role="button"
                      tabIndex={0}
                      aria-label={`${edge.sourceName} and ${edge.targetName}: ${edge.tierLabel}, mutual ${fmtSigned(edge.mutualBond)}`}
                      onClick={() =>
                        setSelectedEdgeId((prev) => (prev === edge.id ? null : edge.id))
                      }
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelectedEdgeId((prev) => (prev === edge.id ? null : edge.id));
                        }
                      }}
                      className="cursor-pointer outline-none"
                      style={{ opacity: isDimmed ? 0.14 : isSelected ? 1 : 0.88 }}
                    >
                      <path
                        d={edge.path}
                        fill="none"
                        stroke="transparent"
                        strokeWidth={14}
                      />
                      <path
                        d={edge.path}
                        fill="none"
                        stroke={isSelected ? "var(--cel-gold)" : tv.stroke}
                        strokeWidth={
                          isSelected
                            ? 3
                            : edge.tier === "trusted_ally" || edge.tier === "bitter_rival"
                            ? 2.2
                            : edge.hasGrudge
                            ? 2
                            : 1.4
                        }
                        strokeDasharray={
                          edge.tier === "bitter_rival"
                            ? "5 3"
                            : edge.tier === "friction"
                            ? "3 3"
                            : undefined
                        }
                      />
                      {showLabel && (
                        <g>
                          <rect
                            x={edge.labelX - pillW / 2}
                            y={edge.labelY - 8.5}
                            width={pillW}
                            height={16}
                            rx={4}
                            fill="var(--cel-surface)"
                            stroke={isSelected ? "var(--cel-gold)" : tv.line}
                            strokeWidth={isSelected ? 1.4 : 0.9}
                          />
                          <text
                            x={edge.labelX}
                            y={edge.labelY + 3}
                            textAnchor="middle"
                            fill={
                              isSelected
                                ? "var(--cel-gold)"
                                : edge.hasGrudge || isRival
                                ? "var(--cel-state-err)"
                                : edge.tier === "trusted_ally" || edge.tier === "warm_bond"
                                ? tv.stroke
                                : "var(--cel-text-2)"
                            }
                            fontSize="9"
                            fontFamily="var(--font-mono, monospace)"
                            fontWeight={isSelected || edge.hasGrudge ? 700 : 500}
                          >
                            {labelText}
                          </text>
                        </g>
                      )}
                    </g>
                  );
                })}

                {/* Layer 3: Six Shade Nodes */}
                {affinityGraph.nodes.map((node) => {
                  const vis = resolveEntityVisual(node.id);
                  const tv = AFFINITY_TONE_VARS[node.blocTone];
                  const isFocused = focusShadeId === node.id;
                  const isDimmed = focusShadeId !== null && dimmedNodeSet.has(node.id);
                  return (
                    <g
                      key={node.id}
                      role="button"
                      tabIndex={0}
                      aria-label={`${node.name} (${node.blocLabel}) — click to focus ego-network, double-click to inspect`}
                      onClick={() => {
                        setSelectedEdgeId(null);
                        setFocusShadeId((prev) => (prev === node.id ? null : node.id));
                      }}
                      onDoubleClick={() => selectShade(node.id, true)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelectedEdgeId(null);
                          setFocusShadeId((prev) => (prev === node.id ? null : node.id));
                        }
                      }}
                      className="cursor-pointer outline-none"
                      style={{ opacity: isDimmed ? 0.28 : 1 }}
                    >
                      <circle
                        cx={node.x}
                        cy={node.y}
                        r={node.radius + (isFocused ? 4 : 1.5)}
                        fill="var(--cel-surface)"
                        stroke={isFocused ? "var(--cel-gold)" : tv.stroke}
                        strokeWidth={isFocused ? 2.4 : 1.6}
                      />
                      <circle
                        cx={node.x}
                        cy={node.y}
                        r={node.radius - 2}
                        fill="var(--cel-elevated)"
                      />
                      <image
                        href={vis.medallion_url}
                        x={node.x - (node.radius - 2)}
                        y={node.y - (node.radius - 2)}
                        width={(node.radius - 2) * 2}
                        height={(node.radius - 2) * 2}
                        clipPath={`url(#aff-node-clip-${node.id})`}
                        preserveAspectRatio="xMidYMid slice"
                      />
                      {node.strippedCount > 0 && (
                        <g>
                          <circle
                            cx={node.x + node.radius * 0.72}
                            cy={node.y - node.radius * 0.72}
                            r={6.5}
                            fill="var(--cel-state-err)"
                            stroke="var(--cel-void)"
                            strokeWidth="1.5"
                          />
                          <text
                            x={node.x + node.radius * 0.72}
                            y={node.y - node.radius * 0.72 + 3}
                            textAnchor="middle"
                            fill="#fff"
                            fontSize="8"
                            fontFamily="var(--font-mono, monospace)"
                            fontWeight="700"
                          >
                            {node.strippedCount}
                          </text>
                        </g>
                      )}
                      <text
                        x={node.x}
                        y={node.y + node.radius + 14}
                        textAnchor="middle"
                        fill={isFocused ? "var(--cel-gold)" : "var(--cel-text-1)"}
                        fontSize="10.5"
                        fontWeight="600"
                      >
                        {node.shortName}
                      </text>
                    </g>
                  );
                })}
              </svg>
            </div>

            {/* Faction Cluster Cohesion Strip */}
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="cel-telemetry mr-0.5">Clusters:</span>
              {affinityGraph.clusters.map((cluster) => (
                <span
                  key={cluster.bloc}
                  className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono tabular-nums"
                  style={{
                    backgroundColor: AFFINITY_TONE_VARS[cluster.tone].soft,
                    borderColor: AFFINITY_TONE_VARS[cluster.tone].line,
                    color: AFFINITY_TONE_VARS[cluster.tone].stroke,
                  }}
                >
                  <span className="font-semibold">{cluster.label}</span>
                  <span className="opacity-80">({cluster.shadeIds.length})</span>
                  {cluster.internalAvgBond !== null && (
                    <span>In {fmtSigned(cluster.internalAvgBond)}</span>
                  )}
                  {cluster.externalAvgBond !== null && (
                    <span>Out {fmtSigned(cluster.externalAvgBond)}</span>
                  )}
                  {cluster.cohesionDelta !== null && (
                    <span className="opacity-85">Δ{fmtSigned(cluster.cohesionDelta)}</span>
                  )}
                </span>
              ))}
            </div>

            {/* Edge / Node Telemetry & Action Bar */}
            <div
              aria-label="Affinity edge and node telemetry"
              className="rounded-[var(--cel-r-control)] border px-3 py-2 text-[11px]"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              {selectedAffinityEdge ? (
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                      <EntitySigil entityId={selectedAffinityEdge.sourceId} size={12} />
                      <span className="font-semibold text-[var(--cel-text-1)]">
                        {selectedAffinityEdge.sourceName}
                      </span>
                      <ArrowLeftRight className="w-3 h-3 text-[var(--cel-text-3)]" />
                      <EntitySigil entityId={selectedAffinityEdge.targetId} size={12} />
                      <span className="font-semibold text-[var(--cel-text-1)]">
                        {selectedAffinityEdge.targetName}
                      </span>
                      <StatusChip
                        label={selectedAffinityEdge.tierLabel}
                        tone={selectedAffinityEdge.tone as CelestiaTone}
                        size="sm"
                      />
                      <span className="font-mono tabular-nums text-[10.5px] text-[var(--cel-text-2)]">
                        Mutual {fmtSigned(selectedAffinityEdge.mutualBond)}
                      </span>
                      {selectedAffinityEdge.isAsymmetric && (
                        <StatusChip
                          label={`Asymmetric Δ${selectedAffinityEdge.absAsymmetry}`}
                          tone="warn"
                          size="sm"
                        />
                      )}
                    </div>
                    <button
                      type="button"
                      onClick={() => setSelectedEdgeId(null)}
                      aria-label="Clear selected edge"
                      className="text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] font-mono tabular-nums text-[var(--cel-text-2)]">
                    <span>
                      {selectedAffinityEdge.sourceShortName} →{" "}
                      {selectedAffinityEdge.targetShortName}:{" "}
                      <strong className="text-[var(--cel-text-1)]">
                        {fmtSigned(selectedAffinityEdge.outgoingBond)}
                      </strong>
                    </span>
                    <span>
                      {selectedAffinityEdge.targetShortName} →{" "}
                      {selectedAffinityEdge.sourceShortName}:{" "}
                      <strong className="text-[var(--cel-text-1)]">
                        {fmtSigned(selectedAffinityEdge.incomingBond)}
                      </strong>
                    </span>
                    <span>
                      Conclaves: {selectedAffinityEdge.sharedConclaveCount}
                      {selectedAffinityEdge.netConclaveBondDelta !== 0 &&
                        ` (Δ${fmtSigned(selectedAffinityEdge.netConclaveBondDelta)})`}
                    </span>
                    {selectedAffinityEdge.hasLiveSharedConclave && (
                      <StatusChip label="LIVE" tone="gold" size="sm" />
                    )}
                    {selectedAffinityEdge.voteAlignmentPct !== null && (
                      <span>
                        Co-Vote: {selectedAffinityEdge.voteAlignmentPct}% (
                        {selectedAffinityEdge.alignedVotes}/{selectedAffinityEdge.sharedBills} bills)
                      </span>
                    )}
                  </div>

                  {selectedAffinityEdge.grudges.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {selectedAffinityEdge.grudges.map((g, gi) => (
                        <span
                          key={`${g.victimId}-${g.holderId}-${g.authority}-${gi}`}
                          className="inline-flex items-center gap-1 px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                          style={{
                            backgroundColor: "var(--cel-state-err-soft)",
                            borderColor: "var(--cel-state-err-line)",
                            color: "var(--cel-state-err)",
                          }}
                        >
                          <ShieldOff className="w-2.5 h-2.5 shrink-0" />
                          <span>
                            {g.authority}: {g.holderName} holds {g.victimName}&rsquo;s authority
                          </span>
                        </span>
                      ))}
                    </div>
                  )}

                  <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                    <button
                      type="button"
                      onClick={() => selectShade(selectedAffinityEdge.sourceId, true)}
                      className="cel-btn cel-btn-cyan h-6 px-2 text-[10.5px]"
                    >
                      Inspect {selectedAffinityEdge.sourceShortName}
                    </button>
                    <button
                      type="button"
                      onClick={() => selectShade(selectedAffinityEdge.targetId, true)}
                      className="cel-btn cel-btn-cyan h-6 px-2 text-[10.5px]"
                    >
                      Inspect {selectedAffinityEdge.targetShortName}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        openCelestiaTab(
                          "conclaves",
                          selectedAffinityEdge.sourceId,
                          selectedAffinityEdge.sharedConclaveIds[0]
                        )
                      }
                      className="cel-btn h-6 px-2 text-[10.5px]"
                    >
                      Filter Conclaves
                      <ArrowRight className="w-3 h-3" />
                    </button>
                  </div>
                </div>
              ) : focusedAffinityNode ? (
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                    <EntitySigil entityId={focusedAffinityNode.id} size={12} />
                    <span className="font-semibold text-[var(--cel-text-1)]">
                      {focusedAffinityNode.name}
                    </span>
                    <StatusChip
                      label={focusedAffinityNode.blocLabel}
                      tone={focusedAffinityNode.blocTone as CelestiaTone}
                      size="sm"
                    />
                    <span className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-2)]">
                      Loy {focusedAffinityNode.loyalty} · Res {focusedAffinityNode.resentment} ·{" "}
                      {focusedAffinityNode.allyCount} ally · {focusedAffinityNode.rivalCount} rival
                    </span>
                    {focusedAffinityNode.throneGrudges.length > 0 && (
                      <StatusChip
                        label={`Throne holds ${focusedAffinityNode.throneGrudges.length}`}
                        tone="err"
                        size="sm"
                      />
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => selectShade(focusedAffinityNode.id, true)}
                      className="cel-btn cel-btn-cyan h-6 px-2 text-[10.5px]"
                    >
                      Inspect Shade
                    </button>
                    <button
                      type="button"
                      onClick={() => openCelestiaTab("conclaves", focusedAffinityNode.id)}
                      className="cel-btn h-6 px-2 text-[10.5px]"
                    >
                      Filter Conclaves
                      <ArrowRight className="w-3 h-3" />
                    </button>
                  </div>
                </div>
              ) : (
                <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px] text-[var(--cel-text-3)]">
                  <span>
                    Click any Shade node to isolate its ego-network (double-click to inspect), or
                    click an edge to compare asymmetric A→B vs. B→A bonds &amp; grudges. Avg bond:{" "}
                    <strong className="font-mono text-[var(--cel-text-1)]">
                      {fmtSigned(affinityGraph.summary.avgMutualBond)}
                    </strong>
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {affinityGraph.summary.strongestAllyEdgeId && (
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedEdgeId(affinityGraph.summary.strongestAllyEdgeId)
                        }
                        className="cel-btn h-6 px-2 text-[10px]"
                      >
                        Top Ally Edge
                      </button>
                    )}
                    {affinityGraph.summary.sharpestRivalEdgeId && (
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedEdgeId(affinityGraph.summary.sharpestRivalEdgeId)
                        }
                        className="cel-btn h-6 px-2 text-[10px]"
                      >
                        Sharpest Rivalry
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>
        )}
      </section>

      {/* 4. Dense Pantheon Matrix (Five Living Shades) */}
      <section aria-label="Five Living Shades" className={`grid ${gridCols} gap-3`}>
        {orderedShades.length === 0 ? (
          // Ensure entity portrait imgs remain discoverable even before status payload resolves
          CELESTIA_SHADE_IDS.map((sid) => {
            const vis = resolveEntityVisual(sid);
            return (
              <article key={sid} className="cel-panel p-3.5 flex items-center gap-3">
                <EntityMedallion entityId={sid} size="lg" variant="orbital" />
                <div className="min-w-0 flex-1">
                  <h3 className="text-[13.5px] font-semibold" style={{ color: vis.accentVar }}>
                    {vis.name}
                  </h3>
                  <div className="text-[11px] text-[var(--cel-text-3)]">{vis.title}</div>
                  <div className="mt-2 cel-skeleton-bar w-3/4" />
                </div>
              </article>
            );
          })
        ) : (
          orderedShades.map((shade) => {
            const vis = resolveEntityVisual(shade.id);
            const isExiled = shade.status === "exiled";
            const isSelected = selectedShadeId === shade.id || shadeFilter === shade.id;
            const disp = computeDisposition(shade);
            const strippedCount = Object.keys(shade.stripped_authorities || {}).length;
            const topAuthorities = shade.authorities.slice(0, 3);
            const extraAuthCount = Math.max(0, shade.authorities.length - 3);
            const bondEntries = Object.entries(shade.bonds || {});

            return (
              <article
                key={shade.id}
                onClick={() => selectShade(shade.id, true)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    selectShade(shade.id, true);
                  }
                }}
                aria-label={`${shade.name} — ${shade.title}`}
                className="cel-panel p-3.5 flex flex-col gap-2.5 text-left cursor-pointer transition hover:border-[var(--cel-hairline-strong)]"
                style={{
                  borderColor: isSelected
                    ? "var(--cel-cyan-line)"
                    : isExiled
                    ? "var(--cel-hairline)"
                    : "var(--cel-hairline)",
                  boxShadow: isSelected
                    ? "inset 0 0 0 1px var(--cel-cyan-line), var(--cel-specular)"
                    : undefined,
                }}
              >
                {/* Header */}
                <div className="flex items-start gap-3">
                  <EntityMedallion
                    entityId={shade.id}
                    size={isCompact ? "md" : "lg"}
                    variant="orbital"
                    status={shade.status}
                    mood={shade.mood_state}
                  />
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <h3
                        className="text-[13.5px] font-semibold tracking-[-0.015em] truncate"
                        style={{ color: vis.accentVar }}
                      >
                        {shade.name}
                      </h3>
                      <StatusChip label={shade.current_tier} tone="neutral" size="sm" />
                    </div>
                    <div className="text-[11px] text-[var(--cel-text-3)] truncate">
                      {shade.title}
                    </div>
                    <div className="flex flex-wrap items-center gap-1">
                      <StatusChip label={disp.label} tone={disp.tone} size="sm" />
                      <StatusChip label={shade.mood_state} tone="neutral" mono={false} size="sm" />
                      {shade.error_streak > 0 && (
                        <StatusChip
                          label={`streak ${shade.error_streak}`}
                          tone="warn"
                          size="sm"
                        />
                      )}
                      {shade.soft_cap?.active_dispensation && (
                        <StatusChip
                          label="Bypass Approved"
                          tone="cyan"
                          size="sm"
                        />
                      )}
                      {shade.soft_cap?.over_daily_soft_cap && !shade.soft_cap?.active_dispensation && (
                        <StatusChip
                          label="Over Soft Cap"
                          tone="warn"
                          size="sm"
                        />
                      )}
                      {shade.sanctioned && (
                        <StatusChip
                          label="Sanctioned"
                          tone="err"
                          size="sm"
                          title={shade.sanction?.reason || "Throttled by Gremory's Treasury Sanction (-1 tier, -14 vote drag)"}
                        />
                      )}
                    </div>
                  </div>
                </div>

                <p className="text-[11px] italic text-[var(--cel-text-2)] leading-relaxed line-clamp-2">
                  &ldquo;{shade.motto}&rdquo;
                </p>

                {shade.soft_cap && (
                  <div className="px-2 py-1 rounded border text-[10px] font-mono tabular-nums flex items-center justify-between gap-2" style={{ borderColor: "var(--cel-hairline)", backgroundColor: "var(--cel-elevated)" }}>
                    <span className="text-[var(--cel-text-3)] truncate">
                      {shade.id === "economy" ? "IRON CHANCELLOR" : "SOFT CAP"}
                    </span>
                    <span className="text-[var(--cel-text-1)] shrink-0">
                      {(() => {
                        const fmtTok = (n: number) =>
                          n >= 1_000_000
                            ? `${+(n / 1_000_000).toFixed(1)}M`
                            : `${Math.round(n / 1000)}K`;
                        return `${fmtTok(shade.soft_cap.daily_used_tokens || 0)} / ${fmtTok(shade.soft_cap.effective_daily_cap_tokens || 50_000_000)} tok`;
                      })()}
                    </span>
                  </div>
                )}

                {/* 2x2 Tabular Psyche Tracks (single refined accent per track) */}
                <div className="grid grid-cols-2 gap-x-3 gap-y-1.5">
                  {[
                    { label: "Merit", val: shade.merit_score, color: "var(--cel-cyan)" },
                    { label: "Pride", val: shade.pride, color: "var(--cel-iris)" },
                    { label: "Resentment", val: shade.resentment, color: "var(--cel-state-err)" },
                    { label: "Loyalty", val: shade.loyalty, color: "var(--cel-state-ok)" },
                  ].map((g) => (
                    <div key={g.label}>
                      <div className="flex justify-between text-[10px] font-mono tabular-nums mb-0.5">
                        <span className="text-[var(--cel-text-3)] uppercase">{g.label}</span>
                        <span className="text-[var(--cel-text-1)] font-medium">{g.val}</span>
                      </div>
                      <div
                        className="h-[3px] rounded-full overflow-hidden"
                        style={{ backgroundColor: "var(--cel-elevated)" }}
                      >
                        <div
                          className="h-full rounded-full transition-all duration-300"
                          style={{
                            width: `${Math.max(0, Math.min(100, g.val))}%`,
                            backgroundColor: g.color,
                          }}
                        />
                      </div>
                    </div>
                  ))}
                </div>

                {/* Inline Mono Rival Bonds */}
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] font-mono tabular-nums">
                  {bondEntries.map(([otherId, score]) => {
                    const other = resolveEntityVisual(otherId);
                    return (
                      <span
                        key={otherId}
                        title={`Bond with ${other.name}: ${score >= 0 ? `+${score}` : score}`}
                        className="inline-flex items-center gap-1"
                        style={{
                          color:
                            score >= 15
                              ? "var(--cel-state-ok)"
                              : score <= -15
                              ? "var(--cel-state-err)"
                              : "var(--cel-text-3)",
                        }}
                      >
                        <EntitySigil entityId={otherId} size={10} />
                        <span>
                          {other.shortName} {score >= 0 ? `+${score}` : score}
                        </span>
                      </span>
                    );
                  })}
                </div>

                {/* Top-3 Authorities (+N) */}
                <div className="flex flex-wrap items-center gap-1">
                  {topAuthorities.map((auth) => {
                    const holder = shade.stripped_authorities?.[auth];
                    return (
                      <span
                        key={auth}
                        className={`px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono ${
                          holder ? "line-through" : ""
                        }`}
                        style={{
                          backgroundColor: holder
                            ? "var(--cel-state-err-soft)"
                            : "var(--cel-elevated)",
                          borderColor: holder
                            ? "var(--cel-state-err-line)"
                            : "var(--cel-hairline)",
                          color: holder ? "var(--cel-state-err)" : "var(--cel-text-2)",
                        }}
                        title={
                          holder
                            ? `Stripped — held by ${resolveEntityVisual(holder).name}`
                            : auth
                        }
                      >
                        {holder && <ShieldOff className="w-2.5 h-2.5 inline mr-1" />}
                        {auth}
                      </span>
                    );
                  })}
                  {extraAuthCount > 0 && (
                    <span className="px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono text-[var(--cel-text-3)]" style={{ borderColor: "var(--cel-hairline)" }}>
                      +{extraAuthCount}
                    </span>
                  )}
                  {strippedCount > 0 && (
                    <span
                      className="ml-auto inline-flex items-center gap-0.5 text-[10px] font-mono"
                      style={{ color: "var(--cel-state-err)" }}
                    >
                      <AlertTriangle className="w-3 h-3" />
                      {strippedCount}
                    </span>
                  )}
                </div>

                {/* Card Actions */}
                <div
                  className="pt-2 mt-auto border-t space-y-1.5"
                  style={{ borderColor: "var(--cel-hairline)" }}
                  onClick={(e) => e.stopPropagation()}
                >
                  <div className="flex items-center gap-1.5 flex-nowrap">
                    <button
                      type="button"
                      onClick={() => {
                        openChamberSession(shade.id);
                        openChamberFor(shade.id, "inspector");
                      }}
                      className="cel-btn cel-btn-cyan h-7 px-2 text-[11px] whitespace-nowrap shrink-0"
                    >
                      <MessageSquare className="w-3 h-3 shrink-0" />
                      Converse
                    </button>
                    <button
                      type="button"
                      onClick={() => injectComposerPrompt(`@${shade.alias} `)}
                      className="cel-btn h-7 px-2 text-[11px] whitespace-nowrap shrink-0"
                    >
                      Summon
                    </button>
                    <button
                      type="button"
                      onClick={() => openCelestiaTab("conclaves", shade.id)}
                      className="cel-btn h-7 px-2 text-[11px] whitespace-nowrap shrink-0"
                    >
                      Meetings
                    </button>
                  </div>

                  {adminMode && (
                    <div className="flex flex-wrap gap-1.5">
                      <button
                        type="button"
                        disabled={busyKey === `commend:${shade.id}`}
                        onClick={() =>
                          void handleTribunal({
                            action: "commend",
                            shade_id: shade.id,
                            reason: "Exemplary service",
                          })
                        }
                        className="cel-btn h-7 px-2 text-[10.5px]"
                        style={{
                          borderColor: "var(--cel-state-ok-line)",
                          backgroundColor: "var(--cel-state-ok-soft)",
                          color: "var(--cel-state-ok)",
                        }}
                      >
                        <Award className="w-3 h-3" />
                        Commend
                      </button>
                      <button
                        type="button"
                        disabled={busyKey === `censure:${shade.id}`}
                        onClick={() =>
                          void handleTribunal({
                            action: "censure",
                            shade_id: shade.id,
                            reason: "Discipline demanded",
                          })
                        }
                        className="cel-btn h-7 px-2 text-[10.5px]"
                        style={{
                          borderColor: "var(--cel-state-warn-line)",
                          backgroundColor: "var(--cel-state-warn-soft)",
                          color: "var(--cel-state-warn)",
                        }}
                      >
                        Censure
                      </button>
                      {isExiled ? (
                        <button
                          type="button"
                          onClick={() =>
                            void handleTribunal({
                              action: "pardon",
                              shade_id: shade.id,
                              reason: "Sovereign grace",
                            })
                          }
                          className="cel-btn h-7 px-2 text-[10.5px]"
                          style={{
                            borderColor: "var(--cel-state-ok-line)",
                            backgroundColor: "var(--cel-state-ok-soft)",
                            color: "var(--cel-state-ok)",
                          }}
                        >
                          Pardon
                        </button>
                      ) : (
                        <button
                          type="button"
                          onClick={() =>
                            void handleTribunal({
                              action: "exile",
                              shade_id: shade.id,
                              reason: "Cast from Throne",
                            })
                          }
                          className="cel-btn cel-btn-danger h-7 px-2 text-[10.5px]"
                        >
                          Exile
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() =>
                          setActiveModal({
                            kind: "trial",
                            shadeId: shade.id,
                            customChallenge: "",
                          })
                        }
                        className="cel-btn h-7 px-2 text-[10.5px]"
                        style={{
                          borderColor: "var(--cel-iris-line)",
                          backgroundColor: "var(--cel-iris-soft)",
                          color: "var(--cel-iris)",
                        }}
                      >
                        <ShieldAlert className="w-3 h-3" />
                        Trial
                      </button>
                      <button
                        type="button"
                        disabled={busyKey === `reset_shade:${shade.id}`}
                        onClick={() =>
                          void handleTribunal({
                            action: "reset_shade",
                            shade_id: shade.id,
                          })
                        }
                        className="cel-btn h-7 px-2 text-[10.5px]"
                      >
                        <RotateCcw className="w-3 h-3" />
                        Reset Shade
                      </button>
                    </div>
                  )}
                </div>
              </article>
            );
          })
        )}
      </section>

      {/* 5. Collapsible Sovereign Edict Audit Trail */}
      <section className="cel-panel overflow-hidden">
        <button
          type="button"
          onClick={() => setEdictOpen((v) => !v)}
          aria-expanded={edictOpen}
          className="w-full px-3.5 py-2.5 flex items-center justify-between gap-2 text-left hover:bg-[var(--cel-hover)] transition"
        >
          <span className="text-[12.5px] font-semibold text-[var(--cel-text-1)]">
            Sovereign Edict Audit Trail{" "}
            <span className="text-[11px] font-mono text-[var(--cel-text-3)] font-normal">
              ({edicts.length})
            </span>
          </span>
          {edictOpen ? (
            <ChevronUp className="w-4 h-4 text-[var(--cel-text-3)]" />
          ) : (
            <ChevronDown className="w-4 h-4 text-[var(--cel-text-3)]" />
          )}
        </button>

        {edictOpen && (
          <div
            className="px-3.5 pb-3.5 pt-2 border-t space-y-2.5"
            style={{ borderColor: "var(--cel-hairline)" }}
          >
            <div className="flex flex-wrap gap-1">
              <button
                type="button"
                onClick={() => setEdictFilter("")}
                className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition"
                style={{
                  borderColor: !edictFilter ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                  backgroundColor: !edictFilter ? "var(--cel-gold-soft)" : "var(--cel-elevated)",
                  color: !edictFilter ? "var(--cel-gold)" : "var(--cel-text-3)",
                }}
              >
                All
              </button>
              {CELESTIA_SHADE_IDS.map((sid) => {
                const active = edictFilter === sid;
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => setEdictFilter(sid)}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition"
                    style={{
                      borderColor: active ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                      backgroundColor: active ? "var(--cel-gold-soft)" : "var(--cel-elevated)",
                      color: active ? "var(--cel-gold)" : "var(--cel-text-3)",
                    }}
                  >
                    <EntitySigil entityId={sid} size={11} />
                    <span>{shades[sid]?.name || resolveEntityVisual(sid).shortName}</span>
                  </button>
                );
              })}
            </div>

            <div className="space-y-1.5 max-h-64 overflow-y-auto pr-1">
              {filteredEdicts.length === 0 ? (
                <div className="py-5 text-center text-[11.5px] text-[var(--cel-text-3)]">
                  No Edicts issued yet.
                </div>
              ) : (
                filteredEdicts.map((e) => {
                  const lineage = buildEdictImpactLineage(e, shades);
                  const showReason =
                    Boolean(e.reason?.trim()) &&
                    !e.proclamation.toLowerCase().includes(String(e.reason || "").trim().toLowerCase());
                  return (
                    <div
                      key={e.id}
                      className="p-2.5 rounded-[var(--cel-r-control)] border space-y-1.5"
                      style={{
                        backgroundColor: "var(--cel-void)",
                        borderColor: "var(--cel-hairline)",
                      }}
                    >
                      <div
                        aria-label="Edict target-effect lineage"
                        className="flex flex-wrap items-center gap-1"
                      >
                        {lineage.chips.map((chip, ci) => (
                          <div
                            key={`${e.id}-${chip.kind}-${ci}`}
                            className="inline-flex items-center gap-1"
                          >
                            {ci > 0 && (
                              <ArrowRight className="w-2.5 h-2.5 shrink-0 text-[var(--cel-text-4)]" />
                            )}
                            {chip.clickableShadeId ? (
                              <button
                                type="button"
                                onClick={() => selectShade(chip.clickableShadeId!, true)}
                                className="inline-flex items-center gap-1 px-1.5 py-[2px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono transition hover:border-[var(--cel-cyan-line)]"
                                style={{
                                  backgroundColor:
                                    chip.kind === "transfer"
                                      ? "var(--cel-iris-soft)"
                                      : "var(--cel-cyan-soft)",
                                  borderColor:
                                    chip.kind === "transfer"
                                      ? "var(--cel-iris-line)"
                                      : "var(--cel-cyan-line)",
                                  color: "var(--cel-text-1)",
                                }}
                                title={`Inspect ${chip.label}`}
                              >
                                {chip.entityId && <EntitySigil entityId={chip.entityId} size={10} />}
                                <span>{chip.label}</span>
                              </button>
                            ) : (
                              <span className="inline-flex items-center gap-1">
                                {chip.entityId && chip.kind === "source" && (
                                  <EntitySigil entityId={chip.entityId} size={10} />
                                )}
                                <StatusChip
                                  label={chip.label}
                                  tone={chip.tone as CelestiaTone}
                                  mono={chip.kind !== "effect"}
                                  size="sm"
                                />
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                      <div className="text-[11.5px] text-[var(--cel-text-1)] leading-snug">
                        {e.proclamation}
                      </div>
                      {showReason && (
                        <div className="text-[10.5px] text-[var(--cel-text-2)] italic">
                          Reason: {e.reason}
                        </div>
                      )}
                      <div className="text-[10px] font-mono text-[var(--cel-text-4)]">
                        {e.id} · {e.action} · {e.ts}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
