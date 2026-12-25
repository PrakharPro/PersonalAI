import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Award,
  ChevronDown,
  ChevronUp,
  Columns2,
  Crown,
  GitBranch,
  Loader2,
  MessageSquare,
  Radio,
  RefreshCw,
  RotateCcw,
  Scale,
  ShieldAlert,
  ShieldOff,
  SlidersHorizontal,
  Sparkles,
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
import {
  buildEdictImpactLineage,
  computeDecreeImpact,
  DEFAULT_DECREE_PIPELINE,
  type DecreeTone,
} from "./decreeImpact";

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
      {/* 1. Sovereign Command Console */}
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
                      {Math.round((shade.soft_cap.daily_used_tokens || 0) / 1000)}K / {Math.round((shade.soft_cap.effective_daily_cap_tokens || 600000) / 1000)}K tok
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
