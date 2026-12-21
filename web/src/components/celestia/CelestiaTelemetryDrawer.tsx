import { useMemo, useState } from "react";
import {
  Activity,
  CheckCircle2,
  Radio,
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
import type { CelestiaEventLogItem, CelestiaRunPhase, CelestiaRunRecord } from "../../types";
import { EntitySigil } from "../EntityVisuals";
import { OrbitalBeacon } from "./CelestiaPrimitives";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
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

function DrawerRunRow({ run }: { run: CelestiaRunRecord }) {
  const { formatted, waitTier, isActive } = useCelestiaElapsed(run);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const dismissCelestiaRun = useWorkbenchStore((s) => s.dismissCelestiaRun);

  const isErr = run.phase === "errored" || run.phase === "timed_out";
  const isOk = run.phase === "completed";

  return (
    <div
      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 text-[11px]"
      style={{
        backgroundColor: "var(--cel-deck)",
        borderColor: isErr ? "var(--cel-state-err-line)" : "var(--cel-hairline)",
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
        <span className="truncate text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
          {run.error || run.statusDetail}
        </span>
      </div>

      <div className="flex items-center gap-1.5 shrink-0">
        <span
          className="font-mono text-[10.5px]"
          style={{ color: "var(--cel-text-2)", fontVariantNumeric: "tabular-nums" }}
        >
          {formatted}
        </span>
        {isActive && run.cancellable && (
          <button
            type="button"
            onClick={() => void cancelCelestiaRun?.(run.runId)}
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
            onClick={() => void retryCelestiaRun?.(run.runId)}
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
            onClick={() => dismissCelestiaRun?.(run.runId)}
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

interface CelestiaTelemetryDrawerProps {
  maxHeight: number;
}

export function CelestiaTelemetryDrawer({ maxHeight }: CelestiaTelemetryDrawerProps) {
  const bottomDrawerOpen = useCelestiaLayoutStore((s) => s.bottomDrawerOpen);
  const bottomDrawerHeight = useCelestiaLayoutStore((s) => s.bottomDrawerHeight);
  const bottomDrawerTab = useCelestiaLayoutStore((s) => s.bottomDrawerTab);
  const setBottomDrawerOpen = useCelestiaLayoutStore((s) => s.setBottomDrawerOpen);
  const setBottomDrawerHeight = useCelestiaLayoutStore((s) => s.setBottomDrawerHeight);
  const setBottomDrawerTab = useCelestiaLayoutStore((s) => s.setBottomDrawerTab);

  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const celestiaEventLog = useWorkbenchStore((s) => s.celestiaEventLog);
  const clearCelestiaEventLog = useWorkbenchStore((s) => s.clearCelestiaEventLog);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const auditEntries = useWorkbenchStore((s) => s.auditEntries);

  const [search, setSearch] = useState("");
  const [opsFilter, setOpsFilter] = useState<"all" | "running" | "failed" | "done">("all");
  const [eventCat, setEventCat] = useState<string>("all");
  const [auditShade, setAuditShade] = useState<string>("");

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
    { id: "operations", label: "Active Streams & Jobs", icon: Activity, count: orderedRuns.length },
    { id: "events", label: "Live Event Bus", icon: Radio, count: (celestiaEventLog || []).length },
    { id: "audit", label: "Audit & Edicts", icon: ScrollText, count: unifiedAudit.length },
  ];

  return (
    <section
      data-celestia-region="telemetry-drawer"
      aria-label="Celestia Live Telemetry Drawer"
      className="shrink-0 flex flex-col relative z-20"
      style={{
        height: `${effHeight}px`,
        backgroundColor: "var(--cel-surface)",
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
            title="Close Telemetry Drawer (Alt+T)"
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
            <div className="flex-1 overflow-y-auto px-3 py-2 space-y-1">
              {orderedRuns.length === 0 ? (
                <div className="py-6 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                  No Celestia operations recorded in this view.
                </div>
              ) : (
                orderedRuns.map((run) => <DrawerRunRow key={run.runId} run={run} />)
              )}
            </div>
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
  );
}
