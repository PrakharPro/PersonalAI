import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  ArrowLeft,
  CheckCircle2,
  Eye,
  Radio,
  RefreshCw,
  RotateCcw,
  ScrollText,
  Search,
  Square,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { useCelestiaElapsed } from "../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../store";
import type { CelestiaEventLogItem, CelestiaRunPhase, CelestiaRunRecord, ParliamentBill } from "../../types";
import { EntitySigil } from "../EntityVisuals";
import {
  buildOpTelemetryCard,
  classifyRunCategory,
  formatTelemetryDuration,
  type OpTelemetryCardModel,
} from "./activeOpsTelemetry";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { OrbitalBeacon, StatusChip } from "./CelestiaPrimitives";
import { ResizeHandle } from "./ResizeHandle";
import { CELESTIA_SHADE_IDS, LAYOUT_LIMITS, type CelestiaDrawerTab } from "./types";

const TERMINAL_PHASES = new Set<CelestiaRunPhase>(["completed", "cancelled", "errored", "timed_out"]);

function formatTimeShort(ms: number): string {
  try {
    return new Date(ms).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function DrawerRunRow({
  run,
  selected,
  onSelect,
}: {
  run: CelestiaRunRecord;
  selected: boolean;
  onSelect: () => void;
}) {
  const { formatted, waitTier, isActive } = useCelestiaElapsed(run);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const dismissCelestiaRun = useWorkbenchStore((s) => s.dismissCelestiaRun);

  const isErr = run.phase === "errored" || run.phase === "timed_out";
  const isOk = run.phase === "completed";
  const cat = classifyRunCategory(run.kind);

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect();
        }
      }}
      data-selected={selected ? "true" : undefined}
      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[11px] cursor-pointer transition hover:bg-[var(--cel-hover)]"
      style={{
        backgroundColor: selected ? "var(--cel-elevated)" : "var(--cel-deck)",
        borderColor: selected
          ? "var(--cel-cyan-line)"
          : isErr
          ? "var(--cel-state-err-line)"
          : "var(--cel-hairline)",
      }}
    >
      <div className="flex items-center gap-2 min-w-0 flex-1">
        {isActive ? (
          <OrbitalBeacon size={14} phase={run.phase} waitTier={waitTier} />
        ) : isOk ? (
          <CheckCircle2 className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-state-ok)" }} />
        ) : (
          <XCircle
            className="w-3.5 h-3.5 shrink-0"
            style={{ color: isErr ? "var(--cel-state-err)" : "var(--cel-state-idle)" }}
          />
        )}
        {run.entityId && <EntitySigil entityId={run.entityId} size={12} className="shrink-0" />}
        <span className="font-mono text-[9.5px] uppercase shrink-0" style={{ color: "var(--cel-text-3)" }}>
          {cat.label}
        </span>
        <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
          {run.label}
        </span>
        <span
          className="font-mono text-[10px] uppercase px-1.5 py-0.5 rounded-[var(--cel-r-chip)] shrink-0"
          style={{
            backgroundColor: "var(--cel-elevated)",
            color: isErr
              ? "var(--cel-state-err)"
              : isActive
              ? "var(--cel-cyan)"
              : "var(--cel-text-3)",
          }}
        >
          {run.phase}
        </span>
      </div>

      <div className="flex items-center gap-1 shrink-0">
        <span
          className="font-mono text-[10.5px]"
          style={{ color: "var(--cel-text-2)", fontVariantNumeric: "tabular-nums" }}
        >
          {formatted}
        </span>
        {isActive && run.cancellable && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void cancelCelestiaRun?.(run.runId);
            }}
            title="Cancel run"
            className="p-1 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-state-err)" }}
          >
            <Square className="w-3 h-3" />
          </button>
        )}
        {(isErr || run.phase === "cancelled") && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              void retryCelestiaRun?.(run.runId);
            }}
            title="Retry run"
            className="p-1 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-cyan)" }}
          >
            <RotateCcw className="w-3 h-3" />
          </button>
        )}
        {!isActive && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              dismissCelestiaRun?.(run.runId);
            }}
            title="Dismiss"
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

function DrawerParliamentRow({
  bill,
  selected,
  onSelect,
}: {
  bill: ParliamentBill;
  selected: boolean;
  onSelect: () => void;
}) {
  const isStamp = bill.status === "awaiting_throne_stamp";
  const aye = bill.tally?.aye_count ?? 0;
  const nay = bill.tally?.nay_count ?? 0;
  return (
    <button
      type="button"
      onClick={onSelect}
      data-selected={selected ? "true" : undefined}
      className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[11px] text-left transition hover:bg-[var(--cel-hover)]"
      style={{
        backgroundColor: selected ? "var(--cel-elevated)" : "var(--cel-deck)",
        borderColor: selected ? "var(--cel-gold-line)" : "var(--cel-hairline)",
      }}
    >
      <div className="flex items-center gap-2 min-w-0 flex-1">
        <OrbitalBeacon size={14} tone={isStamp ? "warn" : "gold"} />
        <EntitySigil entityId={bill.sponsor_id || "heavenly_principles"} size={12} className="shrink-0" />
        <StatusChip label="PARLIAMENT" tone="gold" size="sm" />
        <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
          {bill.title}
        </span>
      </div>
      <span
        className="font-mono text-[10px] shrink-0"
        style={{ color: isStamp ? "var(--cel-state-warn)" : "var(--cel-gold)", fontVariantNumeric: "tabular-nums" }}
      >
        {isStamp ? "STAMP" : `${aye}A/${nay}N`}
      </span>
    </button>
  );
}

function OpTelemetryCard({
  card,
  onBack,
  onSync,
  onJump,
  onCancel,
  onRetry,
}: {
  card: OpTelemetryCardModel;
  onBack: () => void;
  onSync: () => void;
  onJump: () => void;
  onCancel?: () => void;
  onRetry?: () => void;
}) {
  return (
    <div
      data-celestia-region="op-telemetry-card"
      aria-label="Live Operation Telemetry"
      className="flex-1 min-w-0 overflow-y-auto px-3 py-2 space-y-2.5"
    >
      {/* Card Header */}
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0 flex-1">
          <button
            type="button"
            onClick={onBack}
            title="Back to all operations"
            className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1 hover:bg-[var(--cel-hover)] shrink-0"
            style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
          >
            <ArrowLeft className="w-3 h-3" />
            All Ops
          </button>
          {card.entityId && <EntitySigil entityId={card.entityId} size={15} className="shrink-0" />}
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 flex-wrap">
              <span className="text-[12.5px] font-semibold truncate" style={{ color: "var(--cel-text-1)" }}>
                {card.title}
              </span>
              <StatusChip label={card.categoryLabel} tone={card.statusTone} size="sm" />
              <StatusChip label={card.statusLabel} tone={card.statusTone} dot pulse={card.isActive} size="sm" />
            </div>
            <div className="font-mono text-[10px] truncate mt-0.5" style={{ color: "var(--cel-text-3)" }}>
              {card.subtitle}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1 shrink-0 flex-wrap">
          <span
            title="Telemetry hydrated from existing backend endpoint"
            className="hidden sm:inline-flex font-mono text-[10px] px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border"
            style={{
              backgroundColor: "var(--cel-void)",
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-3)",
            }}
          >
            {card.endpointHint}
          </span>
          <button
            type="button"
            onClick={onSync}
            title="Refresh telemetry from backend"
            className="h-6 px-2 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1 hover:bg-[var(--cel-hover)]"
            style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
          >
            <RefreshCw className="w-3 h-3" />
            Sync
          </button>
          <button
            type="button"
            onClick={onJump}
            title="Jump to owning workspace tab"
            className="h-6 px-2 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1 hover:bg-[var(--cel-hover)]"
            style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-cyan)" }}
          >
            <Eye className="w-3 h-3" />
            Jump
          </button>
          {card.isActive && card.cancellable && onCancel && (
            <button
              type="button"
              onClick={onCancel}
              className="h-6 px-2 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1"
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
          {(card.isError || card.isWarning) && onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="h-6 px-2 rounded-[var(--cel-r-chip)] border text-[10.5px] inline-flex items-center gap-1"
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
        </div>
      </div>

      {/* Optional Progress Bar */}
      {card.progressPct !== null && (
        <div className="space-y-1">
          <div className="flex items-center justify-between font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
            <span>PROGRESS</span>
            <span style={{ fontVariantNumeric: "tabular-nums" }}>{card.progressPct}%</span>
          </div>
          <div
            className="h-1.5 w-full rounded-full overflow-hidden"
            style={{ backgroundColor: "var(--cel-elevated)" }}
          >
            <div
              className="h-full transition-all"
              style={{
                width: `${card.progressPct}%`,
                backgroundColor: card.statusTone === "gold" ? "var(--cel-gold)" : "var(--cel-cyan)",
              }}
            />
          </div>
        </div>
      )}

      {/* Error Banner */}
      {card.error && (
        <div
          className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border font-mono text-[11px]"
          style={{
            backgroundColor: "var(--cel-state-err-soft)",
            borderColor: "var(--cel-state-err-line)",
            color: "var(--cel-state-err)",
          }}
        >
          {card.error}
        </div>
      )}

      {/* Op-Specific KPI Metrics Grid */}
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-1.5">
        {card.metrics.map((m) => (
          <div
            key={m.id}
            className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border min-w-0"
            style={{
              backgroundColor: "var(--cel-deck)",
              borderColor: "var(--cel-hairline)",
            }}
          >
            <div className="font-mono text-[9.5px] uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-3)" }}>
              {m.label}
            </div>
            <div
              className="font-mono text-[12px] font-semibold truncate mt-0.5"
              style={{
                color:
                  m.tone === "ok"
                    ? "var(--cel-state-ok)"
                    : m.tone === "warn"
                    ? "var(--cel-state-warn)"
                    : m.tone === "err"
                    ? "var(--cel-state-err)"
                    : m.tone === "gold"
                    ? "var(--cel-gold)"
                    : m.tone === "cyan"
                    ? "var(--cel-cyan)"
                    : m.tone === "iris"
                    ? "var(--cel-iris)"
                    : m.tone === "autonomy"
                    ? "var(--cel-state-autonomy)"
                    : "var(--cel-text-1)",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {m.value}
            </div>
            {m.sublabel && (
              <div className="font-mono text-[9.5px] truncate" style={{ color: "var(--cel-text-3)" }}>
                {m.sublabel}
              </div>
            )}
          </div>
        ))}
      </div>

      {/* Steps / Shade Votes Strip */}
      {card.steps.length > 0 && (
        <div className="space-y-1">
          <div className="font-mono text-[10px] uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-3)" }}>
            {card.source === "parliament" ? "Shade Votes" : "Execution Steps"}
          </div>
          <div className="flex flex-wrap gap-1.5">
            {card.steps.map((st) => {
              const tone =
                st.status === "completed"
                  ? "ok"
                  : st.status === "failed"
                  ? "err"
                  : st.status === "running"
                  ? "cyan"
                  : "neutral";
              return (
                <StatusChip
                  key={st.id}
                  label={`${st.label} · ${st.status}`}
                  tone={tone}
                  dot={st.status === "running"}
                  pulse={st.status === "running"}
                  title={st.detail || undefined}
                  size="sm"
                />
              );
            })}
          </div>
        </div>
      )}

      {/* Live Output / Clause Preview */}
      {card.streamPreview && (
        <div
          className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11px] leading-relaxed"
          style={{
            backgroundColor: "var(--cel-void)",
            borderColor: "var(--cel-hairline)",
            color: "var(--cel-text-2)",
          }}
        >
          <div className="font-mono text-[9.5px] uppercase tracking-[0.06em] mb-0.5" style={{ color: "var(--cel-text-3)" }}>
            {card.source === "parliament" ? "Bill Clause" : "Latest Stream Snapshot"}
          </div>
          <div className="line-clamp-3">{card.streamPreview}</div>
        </div>
      )}

      {/* Tool Traces & Scoped Events */}
      {(card.recentTraces.length > 0 || card.recentEvents.length > 0) && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-2">
          {card.recentTraces.length > 0 && (
            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-3)" }}>
                Recent Tool Traces
              </div>
              <div className="space-y-1">
                {card.recentTraces.map((tr) => {
                  const bad = ["err", "error", "failed"].includes(String(tr.status || "").toLowerCase());
                  return (
                    <div
                      key={tr.id}
                      className="px-2 py-1 rounded-[var(--cel-r-chip)] border flex items-center justify-between gap-2 text-[10.5px] font-mono"
                      style={{
                        backgroundColor: "var(--cel-deck)",
                        borderColor: bad ? "var(--cel-state-err-line)" : "var(--cel-hairline)",
                      }}
                    >
                      <span className="truncate" style={{ color: bad ? "var(--cel-state-err)" : "var(--cel-text-1)" }}>
                        {tr.toolName} · <span style={{ color: "var(--cel-text-3)" }}>{tr.summary}</span>
                      </span>
                      {typeof tr.durationMs === "number" && tr.durationMs > 0 && (
                        <span className="shrink-0" style={{ color: "var(--cel-text-3)" }}>
                          {formatTelemetryDuration(tr.durationMs)}
                        </span>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {card.recentEvents.length > 0 && (
            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-3)" }}>
                Op Event Feed
              </div>
              <div className="space-y-1">
                {card.recentEvents.slice(0, 6).map((ev) => (
                  <div
                    key={ev.id}
                    className="px-2 py-1 rounded-[var(--cel-r-chip)] border flex items-center gap-2 text-[10.5px]"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: "var(--cel-hairline)",
                    }}
                  >
                    <span className="font-mono text-[9.5px] shrink-0" style={{ color: "var(--cel-text-3)" }}>
                      {formatTimeShort(ev.ts)}
                    </span>
                    <span className="font-mono text-[9.5px] uppercase shrink-0" style={{ color: "var(--cel-cyan)" }}>
                      {ev.topic}
                    </span>
                    <span className="truncate" style={{ color: "var(--cel-text-2)" }}>
                      {ev.summary}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

interface CelestiaTelemetryDrawerProps {
  maxHeight: number;
}

export function CelestiaTelemetryDrawer({ maxHeight }: CelestiaTelemetryDrawerProps) {
  const bottomDrawerOpen = useCelestiaLayoutStore((s) => s.bottomDrawerOpen);
  const bottomDrawerHeight = useCelestiaLayoutStore((s) => s.bottomDrawerHeight);
  const bottomDrawerTab = useCelestiaLayoutStore((s) => s.bottomDrawerTab);
  const selectedTelemetryOpId = useCelestiaLayoutStore((s) => s.selectedTelemetryOpId);
  const setBottomDrawerOpen = useCelestiaLayoutStore((s) => s.setBottomDrawerOpen);
  const setBottomDrawerHeight = useCelestiaLayoutStore((s) => s.setBottomDrawerHeight);
  const setBottomDrawerTab = useCelestiaLayoutStore((s) => s.setBottomDrawerTab);
  const openTelemetryForOp = useCelestiaLayoutStore((s) => s.openTelemetryForOp);
  const clearSelectedTelemetryOp = useCelestiaLayoutStore((s) => s.clearSelectedTelemetryOp);

  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const celestiaEventLog = useWorkbenchStore((s) => s.celestiaEventLog);
  const clearCelestiaEventLog = useWorkbenchStore((s) => s.clearCelestiaEventLog);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const auditEntries = useWorkbenchStore((s) => s.auditEntries);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const activeArena = useWorkbenchStore((s) => s.activeArena);
  const arenaRuns = useWorkbenchStore((s) => s.arenaRuns);
  const ouroborosOverview = useWorkbenchStore((s) => s.ouroborosOverview);
  const activeTree = useWorkbenchStore((s) => s.activeTree);

  const [search, setSearch] = useState("");
  const [opsFilter, setOpsFilter] = useState<"all" | "running" | "failed" | "done">("all");
  const [eventCat, setEventCat] = useState<string>("all");
  const [auditShade, setAuditShade] = useState<string>("");

  const selectedRun =
    selectedTelemetryOpId && !selectedTelemetryOpId.startsWith("parliament:")
      ? celestiaRuns?.[selectedTelemetryOpId] || null
      : null;
  const selectedElapsed = useCelestiaElapsed(selectedRun);

  // ESC dismisses the slide-out drawer cleanly when no modal/palette owns focus.
  useEffect(() => {
    if (!bottomDrawerOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const layout = useCelestiaLayoutStore.getState();
      if (layout.quickPaletteOpen || layout.activeModal.kind !== "none") return;
      e.preventDefault();
      layout.setBottomDrawerOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [bottomDrawerOpen]);

  // One-shot event-driven hydration from existing /api/* endpoints when drilling into an op.
  useEffect(() => {
    if (!bottomDrawerOpen || !selectedTelemetryOpId) return;
    const wb = useWorkbenchStore.getState();
    if (selectedTelemetryOpId.startsWith("parliament:")) {
      void wb.refreshShadesStatus?.(true);
      return;
    }
    void wb.resyncCelestiaJobs?.();
    const run = wb.celestiaRuns?.[selectedTelemetryOpId];
    if (!run) return;
    if (run.meetingId && (run.kind === "conclave" || run.kind === "audience" || run.kind === "conclave_action")) {
      void wb.loadMeetingDetail?.(run.meetingId);
    } else if (run.kind === "arena") {
      void wb.refreshArenaHistory?.(true);
    } else if (run.kind === "ouroboros" || run.kind === "immune" || run.kind === "sentinel") {
      void wb.refreshOuroboros?.(true);
    }
  }, [bottomDrawerOpen, selectedTelemetryOpId]);

  const activeBills = useMemo(() => {
    const q = search.trim().toLowerCase();
    return (shadesStatus?.parliament?.bills || []).filter((bill) => {
      if (bill.status !== "voting" && bill.status !== "awaiting_throne_stamp") return false;
      if (opsFilter === "failed" || opsFilter === "done") return false;
      if (!q) return true;
      return `${bill.title} ${bill.id} ${bill.sponsor_id} ${bill.effect_kind}`.toLowerCase().includes(q);
    });
  }, [shadesStatus?.parliament?.bills, opsFilter, search]);

  const orderedRuns = useMemo(() => {
    const q = search.trim().toLowerCase();
    const out: CelestiaRunRecord[] = [];
    for (const id of celestiaRunOrder || []) {
      const r = celestiaRuns?.[id];
      if (!r) continue;
      const isAct = !TERMINAL_PHASES.has(r.phase);
      const isErr = r.phase === "errored" || r.phase === "timed_out";
      if (opsFilter === "running" && !isAct) continue;
      if (opsFilter === "failed" && !isErr) continue;
      if (opsFilter === "done" && r.phase !== "completed") continue;
      if (q && !`${r.label} ${r.kind} ${r.phase} ${r.statusDetail} ${r.error || ""}`.toLowerCase().includes(q)) {
        continue;
      }
      out.push(r);
    }
    return out;
  }, [celestiaRuns, celestiaRunOrder, opsFilter, search]);

  const telemetryCard = useMemo(() => {
    if (!selectedTelemetryOpId) return null;
    return buildOpTelemetryCard({
      opId: selectedTelemetryOpId,
      celestiaRuns,
      shadesStatus,
      liveConclaves,
      meetingsCache,
      activeArena,
      arenaRuns,
      ouroborosOverview,
      activeTree,
      celestiaEventLog,
      nowMs: selectedRun && selectedElapsed.isActive
        ? selectedRun.startedAtMs + selectedElapsed.elapsedMs
        : undefined,
    });
  }, [
    selectedTelemetryOpId,
    celestiaRuns,
    shadesStatus,
    liveConclaves,
    meetingsCache,
    activeArena,
    arenaRuns,
    ouroborosOverview,
    activeTree,
    celestiaEventLog,
    selectedRun,
    selectedElapsed.isActive,
    selectedElapsed.elapsedMs,
  ]);

  const filteredEvents = useMemo(() => {
    const q = search.trim().toLowerCase();
    return [...(celestiaEventLog || [])]
      .reverse()
      .filter((ev: CelestiaEventLogItem) => {
        if (eventCat !== "all" && ev.category !== eventCat) return false;
        if (!q) return true;
        return `${ev.topic} ${ev.summary} ${ev.entityId || ""}`.toLowerCase().includes(q);
      });
  }, [celestiaEventLog, eventCat, search]);

  const unifiedAudit = useMemo(() => {
    const q = search.trim().toLowerCase();
    const items: Array<{
      id: string;
      kind: "edict" | "audit";
      ts: string;
      shadeId: string;
      title: string;
      badge: string;
      tone: "gold" | "ok" | "warn" | "err";
    }> = [];

    for (const e of shadesStatus?.edicts || []) {
      items.push({
        id: `ed:${e.id}`,
        kind: "edict",
        ts: e.ts || "",
        shadeId: e.shade_id || "heavenly_principles",
        title: e.proclamation,
        badge: e.action,
        tone: "gold",
      });
    }
    for (const a of auditEntries || []) {
      items.push({
        id: `au:${a.id}`,
        kind: "audit",
        ts: a.ts || "",
        shadeId: a.shade_id || "heavenly_principles",
        title: `${a.tool_name} — ${a.summary || a.error || a.args_preview || ""}`,
        badge: a.verdict || (a.denied ? "denied" : a.ok ? "ok" : "error"),
        tone: a.denied || a.verdict === "confirmed_damage" ? "err" : a.verdict === "minor_misuse" ? "warn" : "ok",
      });
    }

    return items
      .filter((it) => {
        if (auditShade && it.shadeId !== auditShade) return false;
        if (!q) return true;
        return `${it.title} ${it.badge} ${it.shadeId}`.toLowerCase().includes(q);
      })
      .sort((a, b) => b.ts.localeCompare(a.ts));
  }, [shadesStatus?.edicts, auditEntries, auditShade, search]);

  if (!bottomDrawerOpen) return null;

  const effMax = Math.max(LAYOUT_LIMITS.BOTTOM_MIN, Math.min(LAYOUT_LIMITS.BOTTOM_MAX, maxHeight));
  const effHeight = Math.max(LAYOUT_LIMITS.BOTTOM_MIN, Math.min(effMax, bottomDrawerHeight));

  const tabs: Array<{ id: CelestiaDrawerTab; label: string; icon: typeof Activity; count?: number }> = [
    {
      id: "operations",
      label: "Active Streams & Jobs",
      icon: Activity,
      count: orderedRuns.length + activeBills.length,
    },
    { id: "events", label: "Live Event Bus", icon: Radio, count: (celestiaEventLog || []).length },
    { id: "audit", label: "Audit & Edicts", icon: ScrollText, count: unifiedAudit.length },
  ];

  const handleSyncCard = (card: OpTelemetryCardModel) => {
    const wb = useWorkbenchStore.getState();
    if (card.source === "parliament") {
      void wb.refreshShadesStatus?.(true);
      return;
    }
    void wb.resyncCelestiaJobs?.();
    if (card.meetingId && card.category === "conclave") {
      void wb.loadMeetingDetail?.(card.meetingId);
    } else if (card.category === "arena") {
      void wb.refreshArenaHistory?.(true);
    } else if (card.category === "ouroboros") {
      void wb.refreshOuroboros?.(true);
    }
  };

  const handleJumpCard = (card: OpTelemetryCardModel) => {
    const wb = useWorkbenchStore.getState();
    if (card.meetingId && card.category === "conclave") {
      wb.setSelectedMeetingId?.(card.meetingId);
    }
    wb.setCelestiaTab(card.targetTab);
  };

  return (
    <>
      <div
        data-celestia-region="telemetry-drawer-backdrop"
        aria-label="Close Telemetry Drawer Backdrop"
        onClick={() => setBottomDrawerOpen(false)}
        className="absolute inset-0 z-20 transition-opacity"
        style={{
          backgroundColor: selectedTelemetryOpId ? "rgba(4, 7, 15, 0.36)" : "rgba(4, 7, 15, 0.16)",
          backdropFilter: selectedTelemetryOpId ? "blur(1px)" : undefined,
        }}
      />

      <section
        data-celestia-region="telemetry-drawer"
        role="region"
        aria-label="Celestia Live Telemetry Drawer"
        className="shrink-0 flex flex-col relative z-30 shadow-2xl"
        style={{
          height: `${effHeight}px`,
          backgroundColor: "var(--cel-surface)",
          borderTop: "1px solid var(--cel-hairline-strong)",
        }}
      >
        <ResizeHandle
          orientation="horizontal"
          ariaLabel="Resize Celestia Telemetry Drawer"
          value={effHeight}
          min={LAYOUT_LIMITS.BOTTOM_MIN}
          max={effMax}
          defaultValue={Math.min(LAYOUT_LIMITS.BOTTOM_DEFAULT, effMax)}
          invertDelta
          onResize={(next) => setBottomDrawerHeight(next, false)}
          onResizeEnd={(finalVal) => setBottomDrawerHeight(finalVal, true)}
        />

        {/* Drawer Header Bar (34px) */}
        <div
          className="h-[34px] px-3 flex items-center justify-between gap-2 shrink-0 select-none"
          style={{ borderBottom: "1px solid var(--cel-hairline)" }}
        >
          <div role="tablist" aria-label="Telemetry drawer tabs" className="flex items-center gap-1 min-w-0 overflow-x-auto">
            {tabs.map((t) => {
              const Icon = t.icon;
              const active = bottomDrawerTab === t.id;
              return (
                <button
                  key={t.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => setBottomDrawerTab(t.id, true)}
                  className="h-6 px-2 rounded-[var(--cel-r-control)] text-[11px] font-medium inline-flex items-center gap-1.5 transition whitespace-nowrap"
                  style={{
                    backgroundColor: active ? "var(--cel-elevated)" : "transparent",
                    color: active ? "var(--cel-text-1)" : "var(--cel-text-3)",
                    boxShadow: active ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
                  }}
                >
                  <Icon
                    className="w-3 h-3 shrink-0"
                    style={{ color: active ? "var(--cel-cyan)" : "var(--cel-text-3)" }}
                  />
                  <span>{t.label}</span>
                  {typeof t.count === "number" && (
                    <span
                      className="font-mono text-[10px] opacity-75"
                      style={{ fontVariantNumeric: "tabular-nums" }}
                    >
                      {t.count}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            <div
              className="hidden sm:flex items-center gap-1 px-2 h-6 rounded-[var(--cel-r-control)] border w-40"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              <Search className="w-3 h-3 shrink-0" style={{ color: "var(--cel-text-3)" }} />
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter..."
                aria-label="Filter telemetry drawer"
                className="flex-1 min-w-0 bg-transparent text-[11px] outline-none"
                style={{ color: "var(--cel-text-1)" }}
              />
            </div>

            {bottomDrawerTab === "events" && (celestiaEventLog || []).length > 0 && (
              <button
                type="button"
                onClick={() => clearCelestiaEventLog?.()}
                title="Clear live event log"
                aria-label="Clear event log"
                className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center hover:bg-[var(--cel-hover)]"
                style={{ color: "var(--cel-text-3)" }}
              >
                <Trash2 className="w-3 h-3" />
              </button>
            )}

            <button
              type="button"
              onClick={() => setBottomDrawerOpen(false)}
              title="Close Telemetry Drawer (ESC or Alt+T)"
              aria-label="Close Telemetry Drawer"
              className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center hover:bg-[var(--cel-hover)]"
              style={{ color: "var(--cel-text-3)" }}
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {/* Contextual Sub-Filters + Body */}
        <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
          {bottomDrawerTab === "operations" && (
            <>
              <div
                className="px-3 py-1 flex items-center gap-1 shrink-0"
                style={{ borderBottom: "1px solid var(--cel-hairline)" }}
              >
                {(["all", "running", "failed", "done"] as const).map((f) => (
                  <button
                    key={f}
                    type="button"
                    onClick={() => setOpsFilter(f)}
                    className="px-2 py-0.5 rounded-[var(--cel-r-chip)] font-mono text-[10px] uppercase transition"
                    style={{
                      backgroundColor: opsFilter === f ? "var(--cel-cyan-soft)" : "transparent",
                      color: opsFilter === f ? "var(--cel-cyan)" : "var(--cel-text-3)",
                    }}
                  >
                    {f}
                  </button>
                ))}
              </div>

              {telemetryCard ? (
                <div className="flex-1 min-h-0 flex overflow-hidden">
                  <div
                    className="w-64 shrink-0 hidden md:flex flex-col overflow-y-auto px-2 py-2 space-y-1"
                    style={{ borderRight: "1px solid var(--cel-hairline)" }}
                  >
                    {activeBills.map((bill) => (
                      <DrawerParliamentRow
                        key={bill.id}
                        bill={bill}
                        selected={selectedTelemetryOpId === `parliament:${bill.id}`}
                        onSelect={() => openTelemetryForOp(`parliament:${bill.id}`)}
                      />
                    ))}
                    {orderedRuns.map((run) => (
                      <DrawerRunRow
                        key={run.runId}
                        run={run}
                        selected={selectedTelemetryOpId === run.runId}
                        onSelect={() => openTelemetryForOp(run.runId)}
                      />
                    ))}
                  </div>
                  <OpTelemetryCard
                    card={telemetryCard}
                    onBack={clearSelectedTelemetryOp}
                    onSync={() => handleSyncCard(telemetryCard)}
                    onJump={() => handleJumpCard(telemetryCard)}
                    onCancel={
                      telemetryCard.runId
                        ? () => void useWorkbenchStore.getState().cancelCelestiaRun?.(telemetryCard.runId!)
                        : undefined
                    }
                    onRetry={
                      telemetryCard.runId
                        ? () => void useWorkbenchStore.getState().retryCelestiaRun?.(telemetryCard.runId!)
                        : undefined
                    }
                  />
                </div>
              ) : (
                <div className="flex-1 overflow-y-auto px-3 py-2 space-y-1">
                  {activeBills.map((bill) => (
                    <DrawerParliamentRow
                      key={bill.id}
                      bill={bill}
                      selected={selectedTelemetryOpId === `parliament:${bill.id}`}
                      onSelect={() => openTelemetryForOp(`parliament:${bill.id}`)}
                    />
                  ))}
                  {orderedRuns.map((run) => (
                    <DrawerRunRow
                      key={run.runId}
                      run={run}
                      selected={selectedTelemetryOpId === run.runId}
                      onSelect={() => openTelemetryForOp(run.runId)}
                    />
                  ))}
                  {orderedRuns.length === 0 && activeBills.length === 0 && (
                    <div className="py-6 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                      No Celestia operations recorded in this view.
                    </div>
                  )}
                </div>
              )}
            </>
          )}

          {bottomDrawerTab === "events" && (
            <>
              <div
                className="px-3 py-1 flex items-center gap-1 overflow-x-auto shrink-0"
                style={{ borderBottom: "1px solid var(--cel-hairline)" }}
              >
                {(["all", "job", "shade", "meeting", "oversight", "tree", "arena", "ouroboros"] as const).map(
                  (cat) => (
                    <button
                      key={cat}
                      type="button"
                      onClick={() => setEventCat(cat)}
                      className="px-2 py-0.5 rounded-[var(--cel-r-chip)] font-mono text-[10px] uppercase transition shrink-0"
                      style={{
                        backgroundColor: eventCat === cat ? "var(--cel-cyan-soft)" : "transparent",
                        color: eventCat === cat ? "var(--cel-cyan)" : "var(--cel-text-3)",
                      }}
                    >
                      {cat}
                    </button>
                  )
                )}
              </div>
              <div className="flex-1 overflow-y-auto px-3 py-1.5 font-mono text-[11px] space-y-1">
                {filteredEvents.length === 0 ? (
                  <div className="py-6 text-center font-sans text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                    Listening for live Celestia event bus frames...
                  </div>
                ) : (
                  filteredEvents.map((ev) => (
                    <div
                      key={ev.id}
                      className="px-2 py-1 rounded-[var(--cel-r-chip)] flex items-center gap-2 hover:bg-[var(--cel-hover)]"
                    >
                      <span
                        className="text-[10px] shrink-0"
                        style={{ color: "var(--cel-text-3)", fontVariantNumeric: "tabular-nums" }}
                      >
                        {formatTimeShort(ev.ts)}
                      </span>
                      <span
                        className="px-1.5 py-0 rounded text-[9.5px] uppercase shrink-0"
                        style={{
                          backgroundColor: "var(--cel-elevated)",
                          color: "var(--cel-cyan)",
                        }}
                      >
                        {ev.topic}
                      </span>
                      <span className="truncate font-sans text-[11px]" style={{ color: "var(--cel-text-2)" }}>
                        {ev.summary}
                      </span>
                    </div>
                  ))
                )}
              </div>
            </>
          )}

          {bottomDrawerTab === "audit" && (
            <>
              <div
                className="px-3 py-1 flex items-center gap-1 shrink-0"
                style={{ borderBottom: "1px solid var(--cel-hairline)" }}
              >
                <button
                  type="button"
                  onClick={() => setAuditShade("")}
                  className="px-2 py-0.5 rounded-[var(--cel-r-chip)] font-mono text-[10px] uppercase"
                  style={{
                    backgroundColor: !auditShade ? "var(--cel-gold-soft)" : "transparent",
                    color: !auditShade ? "var(--cel-gold)" : "var(--cel-text-3)",
                  }}
                >
                  All
                </button>
                {CELESTIA_SHADE_IDS.map((sid) => (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => setAuditShade(auditShade === sid ? "" : sid)}
                    className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] inline-flex items-center gap-1 font-mono text-[10px]"
                    style={{
                      backgroundColor: auditShade === sid ? "var(--cel-active)" : "transparent",
                      color: auditShade === sid ? "var(--cel-text-1)" : "var(--cel-text-3)",
                    }}
                  >
                    <EntitySigil entityId={sid} size={10} />
                    {sid}
                  </button>
                ))}
              </div>
              <div className="flex-1 overflow-y-auto px-3 py-2 space-y-1">
                {unifiedAudit.length === 0 ? (
                  <div className="py-6 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                    No edicts or audit entries recorded.
                  </div>
                ) : (
                  unifiedAudit.slice(0, 60).map((it) => (
                    <div
                      key={it.id}
                      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[11px]"
                      style={{
                        backgroundColor: "var(--cel-deck)",
                        borderColor: "var(--cel-hairline)",
                      }}
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <EntitySigil entityId={it.shadeId} size={12} className="shrink-0" />
                        <span className="truncate" style={{ color: "var(--cel-text-1)" }}>
                          {it.title}
                        </span>
                      </div>
                      <span
                        className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] font-mono text-[10px] uppercase shrink-0"
                        style={{
                          backgroundColor:
                            it.tone === "err"
                              ? "var(--cel-state-err-soft)"
                              : it.tone === "warn"
                              ? "var(--cel-state-warn-soft)"
                              : it.tone === "gold"
                              ? "var(--cel-gold-soft)"
                              : "var(--cel-state-ok-soft)",
                          color:
                            it.tone === "err"
                              ? "var(--cel-state-err)"
                              : it.tone === "warn"
                              ? "var(--cel-state-warn)"
                              : it.tone === "gold"
                              ? "var(--cel-gold)"
                              : "var(--cel-state-ok)",
                        }}
                      >
                        {it.badge}
                      </span>
                    </div>
                  ))
                )}
              </div>
            </>
          )}
        </div>
      </section>
    </>
  );
}
