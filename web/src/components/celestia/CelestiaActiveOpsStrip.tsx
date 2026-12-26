import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Columns2,
  Eye,
  PanelBottom,
  RefreshCw,
  RotateCcw,
  Square,
  X,
} from "lucide-react";
import { useCelestiaElapsed } from "../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../store";
import type { CelestiaRunRecord } from "../../types";
import { EntitySigil } from "../EntityVisuals";
import { buildActiveOpsItems, type ActiveOpItem } from "./activeOpsTelemetry";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { OrbitalBeacon, StatusChip } from "./CelestiaPrimitives";
import type { CelestiaSplitKind } from "./types";

function splitKindForRun(run: CelestiaRunRecord): CelestiaSplitKind | null {
  switch (run.kind) {
    case "chamber":
      return "chamber";
    case "decree":
      return "decree";
    case "conclave":
    case "audience":
    case "conclave_action":
      return "conclave";
    case "tot":
      return "tot";
    case "arena":
      return "arena";
    default:
      return null;
  }
}

function ActiveOpRow({
  item,
  run,
  selected,
  onSelect,
}: {
  item: ActiveOpItem;
  run: CelestiaRunRecord;
  selected: boolean;
  onSelect: () => void;
}) {
  const { formatted, waitTier, isActive } = useCelestiaElapsed(run);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const dismissCelestiaRun = useWorkbenchStore((s) => s.dismissCelestiaRun);
  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);
  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const setSelectedMeetingId = useWorkbenchStore((s) => s.setSelectedMeetingId);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);

  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);

  const isErr = item.isError;
  const isWarn = isActive && (waitTier === "extended_wait" || waitTier === "unresponsive");
  const liveStatusLabel = isActive
    ? waitTier === "unresponsive"
      ? "UNRESPONSIVE"
      : waitTier === "extended_wait"
      ? "EXTENDED WAIT"
      : item.statusLabel
    : item.statusLabel;
  const liveStatusTone = isActive && waitTier === "unresponsive"
    ? "err"
    : isActive && waitTier === "extended_wait"
    ? "warn"
    : item.statusTone;
  const splitKind = splitKindForRun(run);

  const focusRun = () => {
    if (run.kind === "chamber" && run.entityId) {
      openChamberSession?.(run.entityId);
      openChamberFor(run.entityId, "inspector");
      return;
    }
    if (run.kind === "oversight" || run.kind === "pulse") {
      setRightInspectorTab("oversight", true);
      return;
    }
    if (run.meetingId && (run.kind === "conclave" || run.kind === "audience" || run.kind === "conclave_action")) {
      setSelectedMeetingId(run.meetingId);
    }
    setCelestiaTab(item.targetTab);
  };

  const handlePinSplit = () => {
    if (!splitKind) return;
    if (run.kind === "chamber" && run.entityId) {
      openChamberSession?.(run.entityId);
    }
    if (run.meetingId) setSelectedMeetingId(run.meetingId);
    pinSplit({
      kind: splitKind,
      targetId: run.entityId || run.meetingId || run.runId,
    });
  };

  return (
    <div
      data-selected={selected ? "true" : undefined}
      className="px-2 py-1 rounded-[var(--cel-r-control)] border flex flex-wrap items-center justify-between gap-2 text-[11.5px] transition"
      style={{
        backgroundColor: selected
          ? "var(--cel-elevated)"
          : isErr
          ? "var(--cel-ops-strip-err-bg)"
          : isWarn
          ? "var(--cel-ops-strip-warn-bg)"
          : "var(--cel-surface)",
        borderColor: selected
          ? "var(--cel-cyan-line)"
          : isErr
          ? "var(--cel-state-err-line)"
          : isWarn
          ? "var(--cel-state-warn-line)"
          : "var(--cel-hairline)",
      }}
    >
      <button
        type="button"
        onClick={onSelect}
        aria-pressed={selected}
        title="Inspect live telemetry drawer"
        className="flex items-center gap-1.5 min-w-0 flex-1 text-left rounded-[var(--cel-r-chip)] hover:opacity-95 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[var(--cel-cyan)]"
      >
        {isActive ? (
          <OrbitalBeacon size={14} phase={run.phase} waitTier={waitTier} />
        ) : (
          <AlertTriangle
            className="w-3.5 h-3.5 shrink-0"
            style={{ color: "var(--cel-state-err)" }}
          />
        )}

        {item.entityId && <EntitySigil entityId={item.entityId} size={13} className="shrink-0" />}

        <StatusChip label={item.categoryLabel} tone={item.statusTone} size="sm" />
        <StatusChip label={liveStatusLabel} tone={liveStatusTone} dot pulse={isActive} size="sm" />

        <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
          {item.label}
        </span>

        <span
          className="hidden lg:inline font-mono text-[10.5px] truncate"
          style={{
            color: isErr
              ? "var(--cel-state-err)"
              : isWarn
              ? "var(--cel-state-warn)"
              : "var(--cel-text-3)",
          }}
        >
          {item.detail}
        </span>
      </button>

      <div className="flex items-center gap-1 shrink-0">
        <span
          className="font-mono text-[10.5px] px-1.5 py-0.5 rounded-[var(--cel-r-chip)]"
          style={{
            color: isWarn ? "var(--cel-state-warn)" : "var(--cel-text-2)",
            backgroundColor: "var(--cel-elevated)",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {formatted}
        </span>

        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            focusRun();
          }}
          title="Jump to operation"
          className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
          style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
        >
          <Eye className="w-3 h-3" />
          Focus
        </button>

        {splitKind && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              handlePinSplit();
            }}
            title="Pin side-by-side in Split Stage"
            className="hidden md:inline-flex h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] items-center gap-1 transition hover:bg-[var(--cel-hover)]"
            style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-cyan)" }}
          >
            <Columns2 className="w-3 h-3" />
            Pin
          </button>
        )}

        {waitTier === "unresponsive" && isActive && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void resyncCelestiaJobs?.();
            }}
            title="Check job status on server"
            className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1"
            style={{
              backgroundColor: "var(--cel-state-warn-soft)",
              borderColor: "var(--cel-state-warn-line)",
              color: "var(--cel-state-warn)",
            }}
          >
            <RefreshCw className="w-3 h-3" />
            Check
          </button>
        )}

        {isActive && run.cancellable && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void cancelCelestiaRun?.(run.runId);
            }}
            title="Cancel running operation"
            className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1"
            style={{
              backgroundColor: "var(--cel-state-err-soft)",
              borderColor: "var(--cel-state-err-line)",
              color: "var(--cel-state-err)",
            }}
          >
            <Square className="w-2.5 h-2.5" />
            Stop
          </button>
        )}

        {(isErr || isWarn) && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void retryCelestiaRun?.(run.runId);
            }}
            title="Retry operation with original input"
            className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1"
            style={{
              backgroundColor: "var(--cel-cyan-soft)",
              borderColor: "var(--cel-cyan-line)",
              color: "var(--cel-cyan)",
            }}
          >
            <RotateCcw className="w-3 h-3" />
            Retry
          </button>
        )}

        {!isActive && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              dismissCelestiaRun?.(run.runId);
            }}
            aria-label="Dismiss failed operation"
            className="p-1 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-text-3)" }}
          >
            <X className="w-3 h-3" />
          </button>
        )}
      </div>
    </div>
  );
}

function ParliamentOpRow({
  item,
  selected,
  onSelect,
}: {
  item: ActiveOpItem;
  selected: boolean;
  onSelect: () => void;
}) {
  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);

  return (
    <div
      data-selected={selected ? "true" : undefined}
      className="px-2 py-1 rounded-[var(--cel-r-control)] border flex flex-wrap items-center justify-between gap-2 text-[11.5px] transition"
      style={{
        backgroundColor: selected ? "var(--cel-elevated)" : "var(--cel-surface)",
        borderColor: selected ? "var(--cel-gold-line)" : "var(--cel-hairline)",
      }}
    >
      <button
        type="button"
        onClick={onSelect}
        aria-pressed={selected}
        title="Inspect live Parliament bill telemetry"
        className="flex items-center gap-1.5 min-w-0 flex-1 text-left rounded-[var(--cel-r-chip)] hover:opacity-95 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[var(--cel-gold)]"
      >
        <OrbitalBeacon size={14} tone={item.statusTone} />
        {item.entityId && <EntitySigil entityId={item.entityId} size={13} className="shrink-0" />}
        <StatusChip label={item.categoryLabel} tone="gold" size="sm" />
        <StatusChip label={item.statusLabel} tone={item.statusTone} dot pulse size="sm" />
        <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
          {item.label}
        </span>
        <span
          className="hidden sm:inline font-mono text-[10.5px] truncate"
          style={{ color: "var(--cel-text-3)" }}
        >
          {item.detail}
        </span>
      </button>

      <div className="flex items-center gap-1 shrink-0">
        {item.progressPct !== null && (
          <span
            className="font-mono text-[10.5px] px-1.5 py-0.5 rounded-[var(--cel-r-chip)]"
            style={{
              color: "var(--cel-gold)",
              backgroundColor: "var(--cel-gold-soft)",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {item.progressPct}%
          </span>
        )}
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            setCelestiaTab("parliament");
          }}
          title="Open Parliament tab"
          className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
          style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
        >
          <Eye className="w-3 h-3" />
          Focus
        </button>
      </div>
    </div>
  );
}

/**
 * Persistent glanceable bottom strip showing active Celestia operations
 * (conclaves, parliament votes, arena duels, ouroboros cycles, decrees, ToT).
 * Clicking any op opens the Live Telemetry Drawer drilled into that operation.
 */
export function CelestiaActiveOpsStrip() {
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);

  const bottomDrawerOpen = useCelestiaLayoutStore((s) => s.bottomDrawerOpen);
  const selectedTelemetryOpId = useCelestiaLayoutStore((s) => s.selectedTelemetryOpId);
  const openTelemetryForOp = useCelestiaLayoutStore((s) => s.openTelemetryForOp);
  const toggleBottomDrawer = useCelestiaLayoutStore((s) => s.toggleBottomDrawer);

  const [collapsed, setCollapsed] = useState(false);

  const ops = useMemo(
    () => buildActiveOpsItems({ celestiaRuns, celestiaRunOrder, shadesStatus }),
    [celestiaRuns, celestiaRunOrder, shadesStatus]
  );

  const activeCount = ops.filter((op) => op.isActive).length;
  const errorCount = ops.filter((op) => op.isError).length;
  const parliamentCount = ops.filter((op) => op.category === "parliament").length;

  return (
    <div
      data-celestia-region="active-ops-strip"
      aria-label="Celestia Active Operations Strip"
      className="shrink-0 px-3 py-1.5 z-30 relative backdrop-blur-sm space-y-1.5"
      style={{
        backgroundColor: "var(--cel-ops-strip-bg)",
        borderTop: "1px solid var(--cel-ops-strip-border)",
      }}
    >
      {/* Persistent compact status bar */}
      <div className="flex items-center justify-between gap-2 min-h-[24px]">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className={`w-1.5 h-1.5 rounded-full shrink-0 ${activeCount > 0 ? "animate-pulse" : ""}`}
            style={{
              backgroundColor:
                errorCount > 0
                  ? "var(--cel-state-err)"
                  : activeCount > 0
                  ? "var(--cel-cyan)"
                  : "var(--cel-state-idle)",
            }}
          />
          <span
            className="font-mono text-[10px] uppercase tracking-[0.08em] inline-flex items-center gap-1 shrink-0"
            style={{ color: "var(--cel-text-2)" }}
          >
            <Activity className="w-3 h-3 shrink-0" style={{ color: activeCount > 0 ? "var(--cel-cyan)" : "var(--cel-text-3)" }} />
            Active Ops
          </span>

          {activeCount > 0 ? (
            <StatusChip label={`${activeCount} LIVE`} tone="cyan" dot pulse size="sm" />
          ) : errorCount > 0 ? (
            <StatusChip label={`${errorCount} ATTENTION`} tone="err" dot size="sm" />
          ) : (
            <StatusChip label="IDLE · 0 ACTIVE" tone="neutral" size="sm" />
          )}

          {parliamentCount > 0 && (
            <StatusChip
              label={`${parliamentCount} VOTE${parliamentCount === 1 ? "" : "S"}`}
              tone="gold"
              dot
              size="sm"
            />
          )}

          {ops.length === 0 && (
            <span className="hidden sm:inline text-[11px] truncate" style={{ color: "var(--cel-text-3)" }}>
              All Celestia systems standing by
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {ops.length > 2 && (
            <button
              type="button"
              onClick={() => setCollapsed((v) => !v)}
              aria-expanded={!collapsed}
              className="h-6 px-2 rounded-[var(--cel-r-chip)] border font-mono text-[10px] uppercase inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
              style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
            >
              {collapsed ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
              {collapsed ? `Show ${ops.length}` : "Collapse"}
            </button>
          )}

          <button
            type="button"
            onClick={() => toggleBottomDrawer("operations")}
            aria-expanded={bottomDrawerOpen}
            title="Toggle Live Telemetry Drawer (Alt+T)"
            className="h-6 px-2 rounded-[var(--cel-r-chip)] border font-mono text-[10px] uppercase inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
            style={{
              backgroundColor: bottomDrawerOpen ? "var(--cel-active)" : "transparent",
              borderColor: bottomDrawerOpen ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
              color: bottomDrawerOpen ? "var(--cel-cyan)" : "var(--cel-text-2)",
            }}
          >
            <PanelBottom className="w-3 h-3" />
            Telemetry · Alt+T
          </button>
        </div>
      </div>

      {/* Clickable active operation pills/rows */}
      {ops.length > 0 && (!collapsed || ops.length <= 2) && (
        <div className="space-y-1 max-h-32 overflow-y-auto">
          {ops.map((item) =>
            item.source === "parliament" ? (
              <ParliamentOpRow
                key={item.id}
                item={item}
                selected={bottomDrawerOpen && selectedTelemetryOpId === item.id}
                onSelect={() => openTelemetryForOp(item.id)}
              />
            ) : item.run ? (
              <ActiveOpRow
                key={item.id}
                item={item}
                run={item.run}
                selected={bottomDrawerOpen && selectedTelemetryOpId === item.id}
                onSelect={() => openTelemetryForOp(item.id)}
              />
            ) : null
          )}
        </div>
      )}
    </div>
  );
}
