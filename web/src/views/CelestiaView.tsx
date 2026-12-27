import { useEffect, useMemo, useRef, useState } from "react";
import { Brain, Columns2, X } from "lucide-react";
import { CelestiaActiveOpsStrip } from "../components/celestia/CelestiaActiveOpsStrip";
import { CelestiaCommandBar } from "../components/celestia/CelestiaCommandBar";
import { CelestiaInspectorDock } from "../components/celestia/CelestiaInspectorDock";
import {
  resolveLeftDockCompact,
  useCelestiaLayoutStore,
} from "../components/celestia/celestiaLayoutStore";
import { CelestiaLeftDock } from "../components/celestia/CelestiaLeftDock";
import { CelestiaQuickPalette } from "../components/celestia/CelestiaQuickPalette";
import { CelestiaTelemetryDrawer } from "../components/celestia/CelestiaTelemetryDrawer";
import { ArenaWorkspace } from "../components/celestia/modules/ArenaWorkspace";
import { ConclavesWorkspace } from "../components/celestia/modules/ConclavesWorkspace";
import { EvolverWorkspace } from "../components/celestia/modules/EvolverWorkspace";
import { ForesightWorkspace } from "../components/celestia/modules/ForesightWorkspace";
import { MindExplorerPanel } from "../components/celestia/modules/MindExplorerPanel";
import { OuroborosWorkspace } from "../components/celestia/modules/OuroborosWorkspace";
import { ParliamentWorkspace } from "../components/celestia/modules/ParliamentWorkspace";
import { ThroneWorkspace } from "../components/celestia/modules/ThroneWorkspace";
import { TreeOfThoughtWorkspace } from "../components/celestia/modules/TreeOfThoughtWorkspace";
import { PantheonChamberPane } from "../components/celestia/PantheonChamberPane";
import { ResizeHandle } from "../components/celestia/ResizeHandle";
import { TribunalModals } from "../components/celestia/TribunalModals";
import { CELESTIA_MODULES, LAYOUT_LIMITS } from "../components/celestia/types";
import { useCelestiaShortcuts } from "../components/celestia/useCelestiaShortcuts";
import { useWorkbenchStore } from "../store";

function readViewport(): { w: number; h: number } {
  if (typeof window === "undefined") return { w: 1440, h: 900 };
  return { w: window.innerWidth, h: window.innerHeight };
}

export function CelestiaView() {
  useCelestiaShortcuts();

  const tab = useWorkbenchStore((s) => s.celestiaTab);
  const railCollapsed = useWorkbenchStore((s) => s.railCollapsed);
  const terminalOpen = useWorkbenchStore((s) => s.terminalOpen);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const activeChamberEntity = useWorkbenchStore((s) => s.activeChamberEntity);
  const celestiaShadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);

  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);
  const refreshAutonomyDrawer = useWorkbenchStore((s) => s.refreshAutonomyDrawer);
  const refreshConclaves = useWorkbenchStore((s) => s.refreshConclaves);
  const refreshTotHistory = useWorkbenchStore((s) => s.refreshTotHistory);
  const refreshForesight = useWorkbenchStore((s) => s.refreshForesight);
  const refreshEvolver = useWorkbenchStore((s) => s.refreshEvolver);
  const refreshArenaHistory = useWorkbenchStore((s) => s.refreshArenaHistory);
  const refreshOuroboros = useWorkbenchStore((s) => s.refreshOuroboros);

  const leftDockOpen = useCelestiaLayoutStore((s) => s.leftDockOpen);
  const leftDockUserOverride = useCelestiaLayoutStore((s) => s.leftDockUserOverride);
  const leftDockWidth = useCelestiaLayoutStore((s) => s.leftDockWidth);
  const rightInspectorOpen = useCelestiaLayoutStore((s) => s.rightInspectorOpen);
  const rightInspectorWidth = useCelestiaLayoutStore((s) => s.rightInspectorWidth);
  const rightInspectorPinned = useCelestiaLayoutStore((s) => s.rightInspectorPinned);
  const pinnedSplit = useCelestiaLayoutStore((s) => s.pinnedSplit);
  const density = useCelestiaLayoutStore((s) => s.density);
  const isResizing = useCelestiaLayoutStore((s) => s.isResizing);
  const mobileLeftDrawerOpen = useCelestiaLayoutStore((s) => s.mobileLeftDrawerOpen);
  const mobileRightDrawerOpen = useCelestiaLayoutStore((s) => s.mobileRightDrawerOpen);

  const setLeftDockWidth = useCelestiaLayoutStore((s) => s.setLeftDockWidth);
  const setRightInspectorWidth = useCelestiaLayoutStore((s) => s.setRightInspectorWidth);
  const setSplitRatio = useCelestiaLayoutStore((s) => s.setSplitRatio);
  const clearSplit = useCelestiaLayoutStore((s) => s.clearSplit);
  const setDetailFocus = useCelestiaLayoutStore((s) => s.setDetailFocus);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const closeMobileDrawers = useCelestiaLayoutStore((s) => s.closeMobileDrawers);

  const [viewport, setViewport] = useState(readViewport);
  const [mindExplorerOpen, setMindExplorerOpen] = useState(false);
  const splitStageRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setMindExplorerOpen(false);
  }, [tab]);

  useEffect(() => {
    const onResize = () => setViewport(readViewport());
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // Close Quick-Switch Palette on unmount so leaving Celestia never leaves stale open state
  useEffect(
    () => () => {
      useCelestiaLayoutStore.getState().setQuickPaletteOpen(false);
    },
    []
  );

  // Hydrate live/recent backend jobs + baseline Pantheon state on mount
  useEffect(() => {
    void resyncCelestiaJobs?.();
    void refreshShadesStatus?.(false);
    void refreshAutonomyDrawer?.(true);
  }, [resyncCelestiaJobs, refreshShadesStatus, refreshAutonomyDrawer]);

  // Load active module data silently when tab or workspace changes
  useEffect(() => {
    if (tab === "throne" || tab === "parliament") {
      void refreshShadesStatus?.(true);
    } else if (tab === "conclaves") {
      void refreshConclaves?.({ shade_id: celestiaShadeFilter || undefined }, false);
    } else if (tab === "tot") {
      void refreshTotHistory?.(false);
    } else if (tab === "foresight") {
      void refreshForesight?.(activeWorkspace || "", false);
    } else if (tab === "evolver") {
      void refreshEvolver?.(false);
    } else if (tab === "arena") {
      void refreshArenaHistory?.(false);
    } else if (tab === "ouroboros") {
      void refreshOuroboros?.(false);
    }
  }, [
    tab,
    activeWorkspace,
    celestiaShadeFilter,
    refreshShadesStatus,
    refreshConclaves,
    refreshTotHistory,
    refreshForesight,
    refreshEvolver,
    refreshArenaHistory,
    refreshOuroboros,
  ]);

  // Silent background refresh on celestiaVersion bump (zero loading flicker)
  useEffect(() => {
    if (celestiaVersion === 0) return;
    void refreshShadesStatus?.(true);
    void refreshAutonomyDrawer?.(true);
    if (tab === "conclaves") {
      void refreshConclaves?.({ shade_id: celestiaShadeFilter || undefined }, true);
    }
  }, [celestiaVersion, tab, celestiaShadeFilter, refreshShadesStatus, refreshAutonomyDrawer, refreshConclaves]);

  // Sync unpinned Right Inspector context when module changes
  useEffect(() => {
    if (rightInspectorPinned) return;
    if (tab === "conclaves" || tab === "tot" || tab === "evolver") {
      setDetailFocus("module");
      return;
    }
    const mod = CELESTIA_MODULES.find((m) => m.id === tab);
    if (mod?.rulingEntityId && mod.rulingEntityId !== "heavenly_principles") {
      selectShade(mod.rulingEntityId, false);
    }
  }, [tab, rightInspectorPinned, setDetailFocus, selectShade]);

  // Responsive viewport & dynamic stage-floor clamp math
  const isDesktop = viewport.w >= 1024;
  const globalRailW = viewport.w >= 768 && !railCollapsed ? 256 : 0;
  const deckAvailW = Math.max(320, viewport.w - globalRailW);
  const splitActive = isDesktop && pinnedSplit.kind !== "none" && deckAvailW >= 920;

  const leftCompact = resolveLeftDockCompact(
    leftDockUserOverride,
    viewport.w,
    railCollapsed,
    splitActive
  );

  const { effLeftW, effRightW, maxLeftW, maxRightW, stageW } = useMemo(() => {
    if (!isDesktop) {
      return {
        effLeftW: 0,
        effRightW: 0,
        maxLeftW: LAYOUT_LIMITS.LEFT_MAX,
        maxRightW: LAYOUT_LIMITS.RIGHT_MAX,
        stageW: deckAvailW,
      };
    }

    const baseLeft = !leftDockOpen ? 0 : leftCompact ? LAYOUT_LIMITS.LEFT_COMPACT : leftDockWidth;
    const baseRight = rightInspectorOpen ? rightInspectorWidth : 0;

    // Guarantee Main Stage never drops below STAGE_MIN (420px)
    const maxBudgetForDocks = Math.max(0, deckAvailW - LAYOUT_LIMITS.STAGE_MIN);
    let rW = baseRight;
    let lW = baseLeft;

    if (lW + rW > maxBudgetForDocks) {
      rW = rightInspectorOpen
        ? Math.max(LAYOUT_LIMITS.RIGHT_MIN, Math.min(rW, maxBudgetForDocks - lW))
        : 0;
      if (lW + rW > maxBudgetForDocks && !leftCompact && leftDockOpen) {
        lW = Math.max(LAYOUT_LIMITS.LEFT_MIN, maxBudgetForDocks - rW);
      }
      if (lW + rW > maxBudgetForDocks && rightInspectorOpen) {
        rW = Math.max(240, maxBudgetForDocks - lW);
      }
    }

    const computedMaxLeft = Math.max(
      LAYOUT_LIMITS.LEFT_MIN,
      Math.min(LAYOUT_LIMITS.LEFT_MAX, deckAvailW - LAYOUT_LIMITS.STAGE_MIN - rW)
    );
    const computedMaxRight = Math.max(
      LAYOUT_LIMITS.RIGHT_MIN,
      Math.min(LAYOUT_LIMITS.RIGHT_MAX, deckAvailW - LAYOUT_LIMITS.STAGE_MIN - lW)
    );

    return {
      effLeftW: lW,
      effRightW: rW,
      maxLeftW: computedMaxLeft,
      maxRightW: computedMaxRight,
      stageW: Math.max(LAYOUT_LIMITS.STAGE_MIN, deckAvailW - lW - rW),
    };
  }, [isDesktop, deckAvailW, leftDockOpen, leftCompact, leftDockWidth, rightInspectorOpen, rightInspectorWidth]);

  const drawerMaxHeight = terminalOpen
    ? Math.min(LAYOUT_LIMITS.BOTTOM_MAX, Math.floor(viewport.h * 0.32))
    : Math.min(LAYOUT_LIMITS.BOTTOM_MAX, Math.floor(viewport.h * 0.46));

  const primaryStageWidth = splitActive ? stageW * pinnedSplit.ratio : stageW;
  const isCompactStage = primaryStageWidth < 640;

  const renderPrimaryModule = () => {
    const slotProps = { density, isCompactStage };
    switch (tab) {
      case "throne":
        return <ThroneWorkspace {...slotProps} />;
      case "conclaves":
        return <ConclavesWorkspace {...slotProps} />;
      case "parliament":
        return <ParliamentWorkspace {...slotProps} />;
      case "tot":
        return <TreeOfThoughtWorkspace {...slotProps} />;
      case "foresight":
        return <ForesightWorkspace {...slotProps} />;
      case "evolver":
        return <EvolverWorkspace {...slotProps} />;
      case "arena":
        return <ArenaWorkspace {...slotProps} />;
      case "ouroboros":
        return <OuroborosWorkspace {...slotProps} />;
      default:
        return <ThroneWorkspace {...slotProps} />;
    }
  };

  const renderPinnedSplit = () => {
    const splitProps = { density, isCompactStage: true };
    switch (pinnedSplit.kind) {
      case "chamber":
        return (
          <PantheonChamberPane
            entityId={pinnedSplit.targetId || activeChamberEntity || "heavenly_principles"}
            surface="split"
            onRequestClose={clearSplit}
          />
        );
      case "decree":
        return <ThroneWorkspace {...splitProps} onlyDecreeTheatre />;
      case "conclave":
        return <ConclavesWorkspace {...splitProps} />;
      case "tot":
        return <TreeOfThoughtWorkspace {...splitProps} />;
      case "arena":
        return <ArenaWorkspace {...splitProps} />;
      default:
        return null;
    }
  };

  const splitStagePx = splitStageRef.current?.clientWidth || stageW;
  const splitLeftPx = Math.round(splitStagePx * pinnedSplit.ratio);

  return (
    <div
      className="celestia-deck relative flex-1 flex flex-col min-h-0 h-full overflow-hidden"
      data-celestia-density={density}
      data-celestia-resizing={isResizing ? "true" : undefined}
    >
      {/* Region A: 2-Tier Slim Command Bar */}
      <CelestiaCommandBar />

      {/* Middle 3-Pane Spatial Deck */}
      <div className="flex-1 flex min-h-0 min-w-0 relative overflow-hidden">
        {/* Region B: Left Pantheon & Navigator Dock (Desktop) */}
        {isDesktop && leftDockOpen && (
          <>
            <CelestiaLeftDock compact={leftCompact} width={effLeftW} />
            {!leftCompact && (
              <ResizeHandle
                orientation="vertical"
                ariaLabel="Resize Celestia Navigator Dock"
                value={effLeftW}
                min={LAYOUT_LIMITS.LEFT_MIN}
                max={maxLeftW}
                defaultValue={LAYOUT_LIMITS.LEFT_DEFAULT}
                onResize={(next) => setLeftDockWidth(next, false)}
                onResizeEnd={(finalVal) => setLeftDockWidth(finalVal, true)}
              />
            )}
          </>
        )}

        {/* Region C: Primary Command & Deliberation Stage (+ Optional Split-Stage Pin) */}
        <div
          data-celestia-region="main-stage"
          className="flex-1 flex flex-col min-w-0 min-h-0 overflow-hidden"
        >
          <div
            className="h-7 px-3 flex items-center justify-end gap-2 shrink-0 select-none"
            style={{
              backgroundColor: "var(--cel-surface)",
              borderBottom: "1px solid var(--cel-hairline)",
            }}
          >
            <button
              type="button"
              data-celestia-mind-toggle="true"
              onClick={() => setMindExplorerOpen((open) => !open)}
              className="px-2 py-0.5 rounded-[var(--cel-r-chip)] font-mono text-[10px] uppercase tracking-[0.08em] inline-flex items-center gap-1.5 transition hover:bg-[var(--cel-hover)]"
              style={{
                color: mindExplorerOpen ? "var(--cel-cyan)" : "var(--cel-text-2)",
                backgroundColor: mindExplorerOpen ? "var(--cel-hover)" : "transparent",
              }}
            >
              <Brain className="w-3 h-3" />
              {mindExplorerOpen ? "Close Mind Explorer" : "Mind Explorer"}
            </button>
          </div>
          <div ref={splitStageRef} className="flex-1 flex min-w-0 min-h-0 overflow-hidden">
            {/* Primary Workstage */}
            <div
              className="min-w-0 min-h-0 flex flex-col overflow-hidden"
              style={splitActive ? { width: `${pinnedSplit.ratio * 100}%` } : { flex: "1 1 0%" }}
            >
              {mindExplorerOpen ? (
                <MindExplorerPanel
                  density={density}
                  isCompactStage={isCompactStage}
                  onClose={() => setMindExplorerOpen(false)}
                />
              ) : (
                renderPrimaryModule()
              )}
            </div>

            {/* Optional Pinned Split-Stage Slot */}
            {splitActive && (
              <>
                <ResizeHandle
                  orientation="vertical"
                  ariaLabel="Resize Celestia Split Stage"
                  value={splitLeftPx}
                  min={Math.round(splitStagePx * LAYOUT_LIMITS.SPLIT_RATIO_MIN)}
                  max={Math.round(splitStagePx * LAYOUT_LIMITS.SPLIT_RATIO_MAX)}
                  defaultValue={Math.round(splitStagePx * LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT)}
                  onResize={(px) => setSplitRatio(px / Math.max(1, splitStagePx), false)}
                  onResizeEnd={(px) => setSplitRatio(px / Math.max(1, splitStagePx), true)}
                />
                <div
                  data-celestia-region="split-pane"
                  className="flex-1 min-w-0 min-h-0 flex flex-col overflow-hidden"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderLeft: "1px solid var(--cel-hairline)",
                  }}
                >
                  {pinnedSplit.kind !== "chamber" && (
                    <div
                      className="h-8 px-3 flex items-center justify-between gap-2 shrink-0 select-none"
                      style={{
                        backgroundColor: "var(--cel-surface)",
                        borderBottom: "1px solid var(--cel-hairline)",
                      }}
                    >
                      <span
                        className="font-mono text-[10px] uppercase tracking-[0.09em] inline-flex items-center gap-1.5"
                        style={{ color: "var(--cel-cyan)" }}
                      >
                        <Columns2 className="w-3 h-3" />
                        PINNED SPLIT · {pinnedSplit.kind}
                      </span>
                      <button
                        type="button"
                        onClick={clearSplit}
                        title="Close Pinned Split (Alt+P)"
                        aria-label="Close Pinned Split"
                        className="p-1 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
                        style={{ color: "var(--cel-text-3)" }}
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  )}
                  <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
                    {renderPinnedSplit()}
                  </div>
                </div>
              </>
            )}
          </div>
        </div>

        {/* Region D: Right Contextual Inspector Dock (Desktop) */}
        {isDesktop && rightInspectorOpen && (
          <>
            <ResizeHandle
              orientation="vertical"
              ariaLabel="Resize Celestia Inspector Dock"
              value={effRightW}
              min={LAYOUT_LIMITS.RIGHT_MIN}
              max={maxRightW}
              defaultValue={LAYOUT_LIMITS.RIGHT_DEFAULT}
              invertDelta
              onResize={(next) => setRightInspectorWidth(next, false)}
              onResizeEnd={(finalVal) => setRightInspectorWidth(finalVal, true)}
            />
            <CelestiaInspectorDock width={effRightW} />
          </>
        )}

        {/* Mobile / Tablet Slide-Over Drawers (<1024px) */}
        {!isDesktop && (mobileLeftDrawerOpen || mobileRightDrawerOpen) && (
          <div className="fixed inset-0 z-40 flex">
            <div
              className="fixed inset-0 bg-black/55 backdrop-blur-[2px]"
              onClick={closeMobileDrawers}
              aria-hidden="true"
            />
            {mobileLeftDrawerOpen && (
              <div className="relative z-10 h-full shadow-2xl">
                <CelestiaLeftDock compact={false} width={280} isMobileDrawer />
              </div>
            )}
            {mobileRightDrawerOpen && (
              <div className="relative z-10 h-full ml-auto shadow-2xl">
                <CelestiaInspectorDock width={360} isMobileDrawer />
              </div>
            )}
          </div>
        )}
      </div>

      {/* Region E: Slide-Out Live Telemetry Drawer + Persistent Bottom Active Ops Strip */}
      <CelestiaTelemetryDrawer maxHeight={drawerMaxHeight} />
      <CelestiaActiveOpsStrip />

      {/* Region F: Quick-Switch Palette & Consolidated Tribunal Modals */}
      <CelestiaQuickPalette />
      <TribunalModals />
    </div>
  );
}
