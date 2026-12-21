import { useMemo, useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Columns2,
  Eye,
  RefreshCw,
  RotateCcw,
  Square,
  X,
} from "lucide-react";
import { useCelestiaElapsed } from "../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../store";
import type { CelestiaRunPhase, CelestiaRunRecord } from "../../types";
import { EntitySigil } from "../EntityVisuals";
import { OrbitalBeacon } from "./CelestiaPrimitives";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import type { CelestiaSplitKind } from "./types";

const TERMINAL_PHASES = new Set<CelestiaRunPhase>(["completed", "cancelled", "errored", "timed_out"]);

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

function ActiveOpRow({ run }: { run: CelestiaRunRecord }) {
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

  const isErr = run.phase === "errored" || run.phase === "timed_out";
  const isWarn = isActive && (waitTier === "extended_wait" || waitTier === "unresponsive");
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
    if (run.kind === "decree" || run.kind === "trial") {
      setCelestiaTab("throne");
    } else if (run.kind === "conclave" || run.kind === "audience" || run.kind === "conclave_action") {
      if (run.meetingId) setSelectedMeetingId(run.meetingId);
      setCelestiaTab("conclaves");
    } else if (run.kind === "tot") {
      setCelestiaTab("tot");
    } else if (run.kind === "arena") {
      setCelestiaTab("arena");
    } else if (run.kind === "evolver") {
      setCelestiaTab("evolver");
    } else if (run.kind === "ouroboros" || run.kind === "immune" || run.kind === "sentinel") {
      setCelestiaTab("ouroboros");
    }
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
      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex flex-wrap items-center justify-between gap-2 text-[11.5px]"
      style={{
        backgroundColor: isErr
          ? "var(--cel-ops-strip-err-bg)"
          : isWarn
          ? "var(--cel-ops-strip-warn-bg)"
          : "var(--cel-surface)",
        borderColor: isErr
          ? "var(--cel-state-err-line)"
          : isWarn
          ? "var(--cel-state-warn-line)"
          : "var(--cel-hairline)",
      }}
    >
      <div className="flex items-center gap-2 min-w-0 flex-1">
        {isActive ? (
          <OrbitalBeacon
            size={14}
            phase={run.phase}
            waitTier={waitTier}
          />
        ) : (
          <AlertTriangle
            className="w-3.5 h-3.5 shrink-0"
            style={{ color: "var(--cel-state-err)" }}
          />
        )}

        {run.entityId && <EntitySigil entityId={run.entityId} size={13} className="shrink-0" />}

        <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
          {run.label}
        </span>

        <span
          className="font-mono text-[10.5px] truncate"
          style={{
            color: isErr
              ? "var(--cel-state-err)"
              : isWarn
              ? "var(--cel-state-warn)"
              : "var(--cel-text-3)",
          }}
        >
          {isErr
            ? run.error || "Operation failed"
            : waitTier === "unresponsive"
            ? "UNRESPONSIVE · Check Status"
            : waitTier === "extended_wait"
            ? `EXTENDED WAIT · ${run.statusDetail || run.phase}`
            : run.statusDetail || run.phase}
        </span>
      </div>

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
          onClick={focusRun}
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
            onClick={handlePinSplit}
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
            onClick={() => void resyncCelestiaJobs?.()}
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
            onClick={() => void cancelCelestiaRun?.(run.runId)}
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
            onClick={() => void retryCelestiaRun?.(run.runId)}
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
            onClick={() => dismissCelestiaRun?.(run.runId)}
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

/**
 * Sticky non-blocking active operations banner inside Main Stage.
 * Renders null when idle (zero chrome overhead when nothing is running/errored).
 */
export function CelestiaActiveOpsStrip() {
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const [collapsed, setCollapsed] = useState(false);

  const visibleRuns = useMemo(() => {
    const out: CelestiaRunRecord[] = [];
    for (const id of celestiaRunOrder || []) {
      const r = celestiaRuns?.[id];
      if (!r) continue;
      if (!TERMINAL_PHASES.has(r.phase) || r.phase === "errored" || r.phase === "timed_out") {
        out.push(r);
      }
    }
    return out;
  }, [celestiaRuns, celestiaRunOrder]);

  if (visibleRuns.length === 0) return null;

  const activeCount = visibleRuns.filter((r) => !TERMINAL_PHASES.has(r.phase)).length;

  return (
    <div
      data-celestia-region="active-ops-strip"
      className="shrink-0 px-3 py-2 space-y-1.5 z-10 backdrop-blur-sm"
      style={{
        backgroundColor: "var(--cel-ops-strip-bg)",
        borderBottom: "1px solid var(--cel-ops-strip-border)",
      }}
    >
      {visibleRuns.length > 1 && (
        <button
          type="button"
          onClick={() => setCollapsed((v) => !v)}
          className="w-full flex items-center justify-between font-mono text-[10px] uppercase tracking-[0.08em]"
          style={{ color: "var(--cel-text-2)" }}
        >
          <span className="inline-flex items-center gap-1.5">
            <span
              className="w-1.5 h-1.5 rounded-full animate-pulse"
              style={{ backgroundColor: activeCount > 0 ? "var(--cel-cyan)" : "var(--cel-state-err)" }}
            />
            {activeCount > 0
              ? `${activeCount} Active · ${visibleRuns.length} Total Operations`
              : `${visibleRuns.length} Operations Need Attention`}
          </span>
          {collapsed ? <ChevronRight className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
        </button>
      )}

      {(!collapsed || visibleRuns.length === 1) && (
        <div className="space-y-1 max-h-36 overflow-y-auto">
          {visibleRuns.map((run) => (
            <ActiveOpRow key={run.runId} run={run} />
          ))}
        </div>
      )}
    </div>
  );
}
