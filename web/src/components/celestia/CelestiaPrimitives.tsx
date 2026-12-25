import { useId, useMemo, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  RefreshCw,
  RotateCcw,
  Square,
  Wrench,
  XCircle,
} from "lucide-react";
import type {
  CelestiaRunPhase,
  CelestiaRunRecord,
  CelestiaRunStep,
  CelestiaWaitTier,
  ToolTrace,
} from "../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import { MarkdownRenderer } from "../MarkdownRenderer";

export type CelestiaTone =
  | "neutral"
  | "gold"
  | "cyan"
  | "iris"
  | "ok"
  | "warn"
  | "err"
  | "autonomy";

const TONE_VARS: Record<CelestiaTone, { fg: string; soft: string; line: string }> = {
  neutral: {
    fg: "var(--cel-state-idle)",
    soft: "var(--cel-state-idle-soft)",
    line: "var(--cel-state-idle-line)",
  },
  gold: {
    fg: "var(--cel-gold)",
    soft: "var(--cel-gold-soft)",
    line: "var(--cel-gold-line)",
  },
  cyan: {
    fg: "var(--cel-cyan)",
    soft: "var(--cel-cyan-soft)",
    line: "var(--cel-cyan-line)",
  },
  iris: {
    fg: "var(--cel-iris)",
    soft: "var(--cel-iris-soft)",
    line: "var(--cel-iris-line)",
  },
  ok: {
    fg: "var(--cel-state-ok)",
    soft: "var(--cel-state-ok-soft)",
    line: "var(--cel-state-ok-line)",
  },
  warn: {
    fg: "var(--cel-state-warn)",
    soft: "var(--cel-state-warn-soft)",
    line: "var(--cel-state-warn-line)",
  },
  err: {
    fg: "var(--cel-state-err)",
    soft: "var(--cel-state-err-soft)",
    line: "var(--cel-state-err-line)",
  },
  autonomy: {
    fg: "var(--cel-state-autonomy)",
    soft: "var(--cel-state-autonomy-soft)",
    line: "var(--cel-state-autonomy-line)",
  },
};

const PHASE_LABELS: Record<CelestiaRunPhase, string> = {
  queued: "QUEUED",
  connecting: "CONNECTING",
  thinking: "THINKING",
  tool_activity: "TOOL EXEC",
  shade_stage: "SHADE STAGE",
  meeting_round: "DELIBERATING",
  tree_phase: "BRANCH SEARCH",
  arena_round: "ARENA PROBE",
  cycle_phase: "METABOLISM",
  streaming: "STREAMING",
  completed: "COMPLETED",
  cancelled: "CANCELLED",
  errored: "ERROR",
  timed_out: "TIMED OUT",
};

const TERMINAL_PHASES = new Set<CelestiaRunPhase>([
  "completed",
  "cancelled",
  "errored",
  "timed_out",
]);

export function formatCelestiaElapsed(ms: number): string {
  const safe = Math.max(0, Number.isFinite(ms) ? ms : 0);
  const totalSec = safe / 1000;
  if (totalSec < 60) {
    const secs = Math.floor(totalSec);
    const tenths = Math.floor((safe % 1000) / 100);
    return `00:${String(secs).padStart(2, "0")}.${tenths}`;
  }
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function resolvePhaseTone(phase?: CelestiaRunPhase, waitTier?: CelestiaWaitTier): CelestiaTone {
  if (phase === "completed") return "ok";
  if (phase === "errored" || phase === "timed_out") return "err";
  if (phase === "cancelled") return "neutral";
  if (waitTier === "unresponsive") return "err";
  if (waitTier === "extended_wait") return "warn";
  switch (phase) {
    case "streaming":
    case "tool_activity":
    case "arena_round":
      return "cyan";
    case "thinking":
    case "tree_phase":
      return "iris";
    case "shade_stage":
    case "meeting_round":
      return "gold";
    case "cycle_phase":
      return "autonomy";
    default:
      return "cyan";
  }
}

/* ============================================================================
   1. OrbitalBeacon — Precision kinetic orbital status indicator
   ============================================================================ */

export interface OrbitalBeaconProps {
  phase?: CelestiaRunPhase;
  tone?: CelestiaTone;
  waitTier?: CelestiaWaitTier;
  size?: 14 | 16 | 20;
  paused?: boolean;
  className?: string;
}

export function OrbitalBeacon({
  phase,
  tone,
  waitTier,
  size = 16,
  paused = false,
  className = "",
}: OrbitalBeaconProps) {
  const resolvedTone = tone ?? resolvePhaseTone(phase, waitTier);
  const color = TONE_VARS[resolvedTone].fg;
  const isTerminal = phase ? TERMINAL_PHASES.has(phase) : false;
  const animate = !paused && !isTerminal;
  const r = 7.5;
  const circ = 2 * Math.PI * r;
  const arcLen = circ * 0.28;

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 20 20"
      fill="none"
      aria-hidden="true"
      className={`shrink-0 ${className}`}
    >
      <circle cx="10" cy="10" r={r} stroke="var(--cel-hairline-strong)" strokeWidth="1.2" />
      <circle
        cx="10"
        cy="10"
        r={r}
        stroke={color}
        strokeWidth="1.6"
        strokeLinecap="butt"
        strokeDasharray={animate ? `${arcLen} ${circ - arcLen}` : undefined}
        className={animate ? "cel-orbit-spin" : undefined}
      />
      <circle
        cx="10"
        cy="10"
        r="2.1"
        fill={color}
        className={animate ? "cel-beacon-pulse" : undefined}
      />
    </svg>
  );
}

/* ============================================================================
   2. StatusChip — Engineered 4px micro-telemetry badge (hard >=10px floor)
   ============================================================================ */

export interface StatusChipProps {
  label: string;
  tone?: CelestiaTone;
  dot?: boolean;
  pulse?: boolean;
  mono?: boolean;
  size?: "sm" | "md";
  title?: string;
  className?: string;
}

export function StatusChip({
  label,
  tone = "neutral",
  dot = false,
  pulse = false,
  mono = true,
  size = "sm",
  title,
  className = "",
}: StatusChipProps) {
  const palette = TONE_VARS[tone];
  const sizeCls =
    size === "md"
      ? "px-2 py-0.5 text-[11px] gap-1.5"
      : "px-1.5 py-[2px] text-[10px] gap-1";

  return (
    <span
      title={title}
      className={`inline-flex items-center rounded-[var(--cel-r-chip)] border font-medium leading-tight tracking-[0.04em] whitespace-nowrap shrink-0 ${
        mono ? "font-mono tabular-nums uppercase" : ""
      } ${sizeCls} ${className}`}
      style={{
        color: palette.fg,
        backgroundColor: palette.soft,
        borderColor: palette.line,
      }}
    >
      {dot && (
        <span
          aria-hidden="true"
          className={`w-1.5 h-1.5 rounded-full shrink-0 ${pulse ? "cel-beacon-pulse" : ""}`}
          style={{ backgroundColor: palette.fg }}
        />
      )}
      {label}
    </span>
  );
}

/* ============================================================================
   3. PhaseTelemetryRibbon — Unified live phase stepper, elapsed clock & controls
   ============================================================================ */

export interface PhaseTelemetryRibbonProps {
  run: CelestiaRunRecord;
  elapsedMs?: number;
  waitTier?: CelestiaWaitTier;
  steps?: CelestiaRunStep[];
  entityId?: string;
  tokenRateLabel?: string;
  pollingActive?: boolean;
  onCancel?: (runId: string) => void;
  onRetry?: (runId: string) => void;
  onCheckStatus?: (runId: string) => void;
  compact?: boolean;
  className?: string;
}

export function PhaseTelemetryRibbon({
  run,
  elapsedMs,
  waitTier,
  steps,
  entityId,
  tokenRateLabel,
  pollingActive = false,
  onCancel,
  onRetry,
  onCheckStatus,
  compact = false,
  className = "",
}: PhaseTelemetryRibbonProps) {
  const effectiveSteps = steps ?? run.steps ?? [];
  const effectiveEntity = entityId ?? run.entityId;
  const effectiveElapsedMs =
    typeof elapsedMs === "number"
      ? elapsedMs
      : Math.max(0, (run.finishedAtMs ?? Date.now()) - run.startedAtMs);
  const effectiveWaitTier: CelestiaWaitTier =
    waitTier ?? (run.stalled ? "extended_wait" : effectiveElapsedMs >= 3000 ? "deep_compute" : "active");
  const isTerminal = TERMINAL_PHASES.has(run.phase);
  const tone = resolvePhaseTone(run.phase, effectiveWaitTier);
  const palette = TONE_VARS[tone];

  const phaseHeadline =
    !isTerminal && effectiveWaitTier === "unresponsive"
      ? "UNRESPONSIVE"
      : !isTerminal && effectiveWaitTier === "extended_wait"
      ? "EXTENDED COMPUTE"
      : PHASE_LABELS[run.phase] || String(run.phase || "running").toUpperCase();

  const showSubline =
    !compact &&
    (Boolean(run.error) ||
      (!isTerminal && (effectiveWaitTier !== "active" || Boolean(run.statusDetail))));

  const showEscalationActions =
    !isTerminal && (effectiveWaitTier === "extended_wait" || effectiveWaitTier === "unresponsive");
  const showTerminalRetry =
    (run.phase === "errored" || run.phase === "timed_out" || run.phase === "cancelled") &&
    Boolean(onRetry);

  return (
    <div
      role="status"
      aria-live="polite"
      className={`overflow-hidden rounded-[var(--cel-r-control)] border ${className}`}
      style={{
        backgroundColor: "var(--cel-elevated)",
        borderColor: isTerminal ? "var(--cel-hairline)" : palette.line,
      }}
    >
      {/* Top 2px travelling specular scan beam while running */}
      {!isTerminal && (
        <div
          className="cel-scan-edge"
          style={{ ["--cel-scan-color" as string]: palette.fg }}
        />
      )}

      <div
        className={`flex flex-wrap items-center justify-between gap-2 ${
          compact ? "px-2.5 py-1.5" : "px-3 py-2"
        }`}
      >
        {/* Left: Orbital Beacon + Entity Sigil + Phase Callsign + Label */}
        <div className="flex items-center gap-2 min-w-0">
          <OrbitalBeacon phase={run.phase} waitTier={effectiveWaitTier} size={compact ? 14 : 16} />
          {effectiveEntity && <EntitySigil entityId={effectiveEntity} size={13} className="shrink-0" />}
          <span
            className="cel-telemetry font-semibold shrink-0"
            style={{ color: palette.fg }}
          >
            {phaseHeadline}
          </span>
          <span className="text-[12px] font-medium text-[var(--cel-text-1)] truncate max-w-[240px]">
            {run.label}
          </span>
          {pollingActive && !isTerminal && (
            <StatusChip label="SYNC" tone="neutral" dot size="sm" title="Polling /api/celestia/jobs fallback" />
          )}
        </div>

        {/* Center: Precision 2px Segmented Phase Stepper */}
        {effectiveSteps.length > 0 && !compact && (
          <div
            className="flex items-center gap-1 flex-1 min-w-[120px] max-w-[300px]"
            aria-label="Execution phases"
          >
            {effectiveSteps.map((st) => {
              const segColor =
                st.status === "completed"
                  ? "var(--cel-state-ok)"
                  : st.status === "failed"
                  ? "var(--cel-state-err)"
                  : st.status === "running"
                  ? palette.fg
                  : "var(--cel-hairline-strong)";
              return (
                <div
                  key={st.id}
                  title={`${st.label} (${st.status})${st.detail ? ` — ${st.detail}` : ""}`}
                  className="flex-1 flex flex-col gap-1 min-w-0"
                >
                  <div
                    className={`h-[2px] w-full rounded-[1px] overflow-hidden ${
                      st.status === "running" ? "cel-beacon-pulse" : ""
                    }`}
                    style={{ backgroundColor: segColor }}
                  />
                  {effectiveSteps.length <= 5 && (
                    <span
                      className="text-[10px] font-mono uppercase tracking-[0.06em] truncate"
                      style={{
                        color:
                          st.status === "running"
                            ? palette.fg
                            : st.status === "completed"
                            ? "var(--cel-text-2)"
                            : "var(--cel-text-3)",
                      }}
                    >
                      {st.label}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {/* Right: Tabular Elapsed Clock + Metrics + Controls */}
        <div className="flex items-center gap-2 shrink-0">
          {tokenRateLabel && (
            <span className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
              {tokenRateLabel}
            </span>
          )}
          <span
            className="text-[11px] font-mono tabular-nums font-medium px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border"
            style={{
              color:
                !isTerminal && (effectiveWaitTier === "extended_wait" || effectiveWaitTier === "unresponsive")
                  ? palette.fg
                  : "var(--cel-text-2)",
              backgroundColor: "var(--cel-void)",
              borderColor: "var(--cel-hairline)",
            }}
          >
            {formatCelestiaElapsed(effectiveElapsedMs)}
          </span>

          {!isTerminal && effectiveWaitTier === "unresponsive" && onCheckStatus && (
            <button
              type="button"
              onClick={() => onCheckStatus(run.runId)}
              className="cel-btn cel-btn-cyan px-2 py-1 text-[11px]"
            >
              <RefreshCw className="w-3 h-3" />
              Check Status
            </button>
          )}

          {(showEscalationActions || showTerminalRetry) && onRetry && (
            <button
              type="button"
              onClick={() => onRetry(run.runId)}
              className="cel-btn px-2 py-1 text-[11px]"
            >
              <RotateCcw className="w-3 h-3" />
              Retry
            </button>
          )}

          {!isTerminal && run.cancellable && onCancel && (
            <button
              type="button"
              onClick={() => onCancel(run.runId)}
              className="cel-btn cel-btn-danger px-2 py-1 text-[11px]"
              aria-label={`Cancel ${run.label}`}
            >
              <Square className="w-2.5 h-2.5 fill-current" />
              Stop
            </button>
          )}
        </div>
      </div>

      {/* Sub-telemetry bar for deep_compute / extended_wait / unresponsive / errors */}
      {showSubline && (
        <div
          className="px-3 py-1.5 border-t flex items-center gap-2 text-[11px] font-mono"
          style={{
            borderColor: "var(--cel-hairline)",
            backgroundColor: run.error
              ? "var(--cel-state-err-soft)"
              : effectiveWaitTier === "extended_wait" || effectiveWaitTier === "unresponsive"
              ? "var(--cel-state-warn-soft)"
              : "var(--cel-void)",
            color: run.error
              ? "var(--cel-state-err)"
              : effectiveWaitTier === "extended_wait" || effectiveWaitTier === "unresponsive"
              ? "var(--cel-state-warn)"
              : "var(--cel-text-2)",
          }}
        >
          {(run.error || effectiveWaitTier === "extended_wait" || effectiveWaitTier === "unresponsive") && (
            <AlertTriangle className="w-3 h-3 shrink-0" />
          )}
          <span className="truncate">
            {run.error
              ? run.error
              : effectiveWaitTier === "unresponsive"
              ? "No telemetry received for >90s — check server status, retry, or cancel."
              : effectiveWaitTier === "extended_wait"
              ? `${run.statusDetail || "Deep synthesis in progress"} · Heartbeat syncing`
              : run.statusDetail || "Processing request..."}
          </span>
        </div>
      )}
    </div>
  );
}

/* ============================================================================
   4. StreamingSurface — Structured reasoning rail, calibrated shimmer & prose
   ============================================================================ */

export interface StreamingSurfaceProps {
  entityId?: string;
  run?: CelestiaRunRecord | null;
  elapsedMs?: number;
  waitTier?: CelestiaWaitTier;
  text: string;
  thinking?: string;
  traces?: ToolTrace[];
  isStreaming: boolean;
  isWaitingFirstToken?: boolean;
  headerMeta?: ReactNode;
  reticle?: boolean;
  coordLabel?: string;
  onCancel?: () => void;
  onRetry?: () => void;
  onCheckStatus?: () => void;
  className?: string;
}

function CollapsibleTraceRail({
  thinking,
  traces,
  isLive,
  hasProse,
}: {
  thinking?: string;
  traces?: ToolTrace[];
  isLive: boolean;
  hasProse: boolean;
}) {
  const [manualOpen, setManualOpen] = useState<boolean | null>(null);
  const safeTraces = traces || [];
  const hasThinking = Boolean(thinking && thinking.trim());
  const hasTraces = safeTraces.length > 0;

  if (!hasThinking && !hasTraces) return null;

  const open = manualOpen ?? (isLive && !hasProse);
  const totalMs = safeTraces.reduce((acc, t) => acc + Number(t.duration_ms || 0), 0);
  const runningStep = safeTraces.find((t) => t.status === "running");
  const errCount = safeTraces.filter((t) =>
    ["err", "error", "failed"].includes(String(t.status).toLowerCase())
  ).length;

  const summary = runningStep
    ? `EXECUTING · ${runningStep.tool_name}`
    : hasTraces && hasThinking
    ? `REASONING · ${safeTraces.length} STEP${safeTraces.length === 1 ? "" : "S"}`
    : hasTraces
    ? `TOOLS · ${safeTraces.length} STEP${safeTraces.length === 1 ? "" : "S"}`
    : isLive
    ? "REASONING TRACE · LIVE"
    : "REASONING TRACE";

  return (
    <div className="mb-2.5">
      <button
        type="button"
        onClick={() => setManualOpen(!open)}
        aria-expanded={open}
        className="inline-flex items-center gap-2 px-2 py-1 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono uppercase tracking-[0.06em] transition"
        style={{
          backgroundColor: "var(--cel-elevated)",
          borderColor: runningStep
            ? "var(--cel-cyan-line)"
            : errCount > 0
            ? "var(--cel-state-err-line)"
            : "var(--cel-hairline)",
          color: runningStep
            ? "var(--cel-cyan)"
            : errCount > 0
            ? "var(--cel-state-err)"
            : "var(--cel-text-2)",
        }}
      >
        {runningStep ? (
          <OrbitalBeacon phase="tool_activity" size={14} />
        ) : hasThinking && !hasTraces ? (
          <Brain className="w-3 h-3 shrink-0" />
        ) : (
          <Wrench className="w-3 h-3 shrink-0" />
        )}
        <span>{summary}</span>
        {totalMs > 0 && (
          <span className="tabular-nums text-[var(--cel-text-3)]">
            · {totalMs >= 1000 ? `${(totalMs / 1000).toFixed(1)}s` : `${totalMs}ms`}
          </span>
        )}
        {open ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
      </button>

      {open && (
        <div
          className="mt-2 ml-1.5 pl-3 border-l space-y-2"
          style={{ borderColor: "var(--cel-hairline-strong)" }}
        >
          {hasThinking && (
            <div
              className="rounded-[var(--cel-r-control)] border px-3 py-2 text-[12px] text-[var(--cel-text-2)] leading-relaxed whitespace-pre-wrap max-h-44 overflow-y-auto select-text"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              <div className="cel-telemetry mb-1 flex items-center gap-1.5">
                <span
                  aria-hidden="true"
                  className="inline-block w-1.5 h-1.5 rotate-45 border"
                  style={{ borderColor: "var(--cel-iris)" }}
                />
                Reasoning Trace
              </div>
              {thinking}
            </div>
          )}

          {hasTraces && (
            <div className="space-y-1">
              {safeTraces.map((tr, idx) => {
                const st = String(tr.status || "").toLowerCase();
                const isErr = st === "err" || st === "error" || st === "failed";
                const isRun = st === "running";
                return (
                  <div
                    key={tr.trace_id || idx}
                    className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-[var(--cel-r-chip)] border text-[11px] font-mono"
                    style={{
                      backgroundColor: "var(--cel-void)",
                      borderColor: isErr ? "var(--cel-state-err-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      {isRun ? (
                        <OrbitalBeacon phase="tool_activity" size={14} />
                      ) : isErr ? (
                        <XCircle className="w-3.5 h-3.5 shrink-0 text-[var(--cel-state-err)]" />
                      ) : (
                        <CheckCircle2 className="w-3.5 h-3.5 shrink-0 text-[var(--cel-state-ok)]" />
                      )}
                      <span className="text-[var(--cel-text-1)] font-medium shrink-0">
                        {tr.tool_name}
                      </span>
                      <span className="text-[var(--cel-text-3)] truncate">
                        {tr.summary || tr.args_preview}
                      </span>
                    </div>
                    {tr.duration_ms > 0 && (
                      <span className="tabular-nums text-[10px] text-[var(--cel-text-3)] shrink-0">
                        {tr.duration_ms}ms
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function sanitizeCelestiaDisplayText(text: string, isStreaming = false): string {
  if (!text) return "";
  let out = String(text);
  // Strip Nemotron nested call blocks, argument/thought blocks, framing & special tokens
  out = out.replace(/<\|open\|>\s*call\b[\s\S]*?<\|close\|>\s*call(?:\s*<\|sep\|>)?/gi, "");
  out = out.replace(/<\|open\|>\s*(?:argument|thought)\b[\s\S]*?<\|close\|>\s*(?:argument|thought)(?:\s*<\|sep\|>)?/gi, "");
  out = out.replace(/<\|open\|>\s*(?:call|argument)\b[\s\S]*$/gi, "");
  out = out.replace(/<\|(?:open|close)\|>\s*(?:response|message|call|argument|thought)\b(?:\s*<\|sep\|>)?/gi, "");
  out = out.replace(/<[|｜][a-zA-Z0-9_▁ -]{1,32}[|｜]>/gi, "");
  // Strip DeepSeek DSML & legacy tool markup
  out = out.replace(/<[|｜]+DSML[|｜]+[\s\S]*$/gi, "");
  out = out.replace(/<[|｜]+tool[_▁ ]?calls?[_▁ ]?begin[|｜]+>[\s\S]*?<[|｜]+tool[_▁ ]?calls?[_▁ ]?end[|｜]+>/gi, "");
  // Strip reasoning, stance, and meta XML tags
  out = out.replace(/<think\b[^>]*>[\s\S]*?<\/think>\s*/gi, "");
  out = out.replace(/<\/?think\b[^>]*>/gi, "");
  out = out.replace(/<shade-stance\b[^>]*\/?>/gi, "");
  out = out.replace(/<kiri-meta\b[^>]*\/?>/gi, "");
  if (isStreaming) {
    out = out.replace(/<think\b[^>]*>[\s\S]*$/gi, "");
    out = out.replace(/<(?:shade-stance|kiri-meta|\/?think|[|｜])[^>\n]*$/gi, "");
  }
  out = out.replace(/\n{3,}/g, "\n\n").replace(/^\s+/, "");
  return isStreaming ? out : out.trimEnd();
}

export function StreamingSurface({
  entityId,
  run,
  elapsedMs,
  waitTier = "active",
  text,
  thinking,
  traces,
  isStreaming,
  isWaitingFirstToken = false,
  headerMeta,
  reticle = false,
  coordLabel,
  onCancel,
  onRetry,
  onCheckStatus,
  className = "",
}: StreamingSurfaceProps) {
  const meta = entityId ? resolveEntityVisual(entityId) : null;
  const active = isStreaming || isWaitingFirstToken;
  const effectiveThinking = thinking ?? run?.streamThinking;
  const effectiveTraces = traces ?? run?.liveTraces;
  const displayText = useMemo(
    () => sanitizeCelestiaDisplayText(text || "", isStreaming),
    [text, isStreaming]
  );
  const hasProse = Boolean(displayText && displayText.trim());
  const tone = resolvePhaseTone(run?.phase, waitTier);

  const containerCls = reticle
    ? "cel-reticle-frame overflow-hidden"
    : "cel-panel overflow-hidden";

  const reticleToneAttr =
    run?.phase === "errored" || run?.phase === "timed_out" || waitTier === "unresponsive"
      ? "err"
      : waitTier === "extended_wait"
      ? "warn"
      : entityId === "heavenly_principles"
      ? "gold"
      : undefined;

  return (
    <div
      className={`${containerCls} ${className}`}
      data-active={active ? "true" : "false"}
      data-tone={reticleToneAttr}
    >
      {coordLabel && (
        <div className="cel-coord-bar">
          <span className="truncate">{coordLabel}</span>
          <div className="flex items-center gap-2 shrink-0">
            {run?.runId && <span>RUN·{run.runId.slice(-6).toUpperCase()}</span>}
            {typeof elapsedMs === "number" && (
              <span>{formatCelestiaElapsed(elapsedMs)}</span>
            )}
          </div>
        </div>
      )}

      {active && (
        <div
          className="cel-scan-edge"
          style={{ ["--cel-scan-color" as string]: TONE_VARS[tone].fg }}
        />
      )}

      <div
        className="p-3.5 border-l-2"
        style={{
          borderLeftColor: meta ? meta.accentVar : active ? TONE_VARS[tone].fg : "var(--cel-hairline-strong)",
        }}
      >
        {headerMeta && <div className="mb-2">{headerMeta}</div>}

        <CollapsibleTraceRail
          thinking={effectiveThinking}
          traces={effectiveTraces}
          isLive={active}
          hasProse={hasProse}
        />

        {isWaitingFirstToken && !hasProse ? (
          <div className="space-y-2.5 py-1" aria-busy="true" aria-label="Awaiting response stream">
            <div className="cel-skeleton-bar w-[78%]" />
            <div className="cel-skeleton-bar w-[92%]" />
            <div className="cel-skeleton-bar w-[54%]" />
            <div className="pt-1 flex items-center gap-2 text-[11px] font-mono text-[var(--cel-text-3)]">
              <OrbitalBeacon phase={run?.phase || "thinking"} waitTier={waitTier} size={14} />
              <span className="truncate">
                {run?.statusDetail ||
                  (meta ? `${meta.name} is synthesizing response...` : "Synthesizing response...")}
              </span>
            </div>
          </div>
        ) : (
          <div className="max-w-[72ch]">
            {/* V2 Single Cursor Guarantee: passes streaming directly to MarkdownRenderer */}
            <MarkdownRenderer content={displayText} streaming={isStreaming} />
          </div>
        )}

        {(run?.error || (active && (waitTier === "extended_wait" || waitTier === "unresponsive"))) && (
          <div
            className="mt-3 pt-2 border-t flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono"
            style={{ borderColor: "var(--cel-hairline)" }}
          >
            <span
              className="truncate"
              style={{
                color: run?.error || waitTier === "unresponsive"
                  ? "var(--cel-state-err)"
                  : "var(--cel-state-warn)",
              }}
            >
              {run?.error ||
                (waitTier === "unresponsive"
                  ? "Stream silent >90s — verify backend status or retry."
                  : "Extended compute in progress — still awaiting tokens.")}
            </span>
            <div className="flex items-center gap-1.5 shrink-0">
              {waitTier === "unresponsive" && onCheckStatus && (
                <button type="button" onClick={onCheckStatus} className="cel-btn cel-btn-cyan px-2 py-1 text-[11px]">
                  <RefreshCw className="w-3 h-3" /> Check Status
                </button>
              )}
              {onRetry && (
                <button type="button" onClick={onRetry} className="cel-btn px-2 py-1 text-[11px]">
                  <RotateCcw className="w-3 h-3" /> Retry
                </button>
              )}
              {active && onCancel && (
                <button type="button" onClick={onCancel} className="cel-btn cel-btn-danger px-2 py-1 text-[11px]">
                  <Square className="w-2.5 h-2.5 fill-current" /> Stop
                </button>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/* ============================================================================
   5. PrecisionArcGauge — 270° calibrated orbital telemetry arc
   ============================================================================ */

export interface PrecisionArcGaugeProps {
  label: string;
  value: number;
  tone?: CelestiaTone;
  size?: number;
  sublabel?: string;
  ariaLabel?: string;
  className?: string;
}

export function PrecisionArcGauge({
  label,
  value,
  tone = "cyan",
  size = 72,
  sublabel,
  ariaLabel,
  className = "",
}: PrecisionArcGaugeProps) {
  const clamped = Math.max(0, Math.min(100, Math.round(Number.isFinite(value) ? value : 0)));
  const color = TONE_VARS[tone].fg;
  const r = 27;
  const circ = 2 * Math.PI * r;
  const arcTotal = circ * 0.75; // 270° open telemetry sweep
  const filledLen = arcTotal * (clamped / 100);
  const ticks = [0, 0.25, 0.5, 0.75, 1];

  return (
    <div className={`inline-flex items-center gap-3 ${className}`}>
      <svg
        width={size}
        height={size}
        viewBox="0 0 72 72"
        aria-label={ariaLabel || `${label} ${clamped}%`}
        className="shrink-0"
      >
        {/* 5 Cardinal Calibration Ticks (0 / 25 / 50 / 75 / 100%) */}
        {ticks.map((pct, i) => {
          const deg = 135 + pct * 270;
          const rad = (deg * Math.PI) / 180;
          const x1 = 36 + Math.cos(rad) * 31.5;
          const y1 = 36 + Math.sin(rad) * 31.5;
          const x2 = 36 + Math.cos(rad) * 34;
          const y2 = 36 + Math.sin(rad) * 34;
          return (
            <line
              key={i}
              x1={x1}
              y1={y1}
              x2={x2}
              y2={y2}
              stroke="var(--cel-text-4)"
              strokeWidth="1"
            />
          );
        })}

        {/* Background 270° Track */}
        <circle
          cx="36"
          cy="36"
          r={r}
          fill="none"
          stroke="var(--cel-hairline-strong)"
          strokeWidth="3.2"
          strokeLinecap="butt"
          strokeDasharray={`${arcTotal} ${circ - arcTotal}`}
          transform="rotate(135 36 36)"
        />

        {/* Active Telemetry Sweep */}
        <circle
          cx="36"
          cy="36"
          r={r}
          fill="none"
          stroke={color}
          strokeWidth="3.2"
          strokeLinecap="butt"
          strokeDasharray={`${filledLen} ${circ - filledLen}`}
          transform="rotate(135 36 36)"
        />

        {/* Tabular Center Readout (cleanly centered inside 270° arc, zero sub-10px text) */}
        <text
          x="36"
          y="36.5"
          textAnchor="middle"
          dominantBaseline="central"
          fill="var(--cel-text-1)"
          fontSize="16"
          fontWeight="650"
          fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
          style={{ fontVariantNumeric: "tabular-nums" }}
        >
          {clamped}
        </text>
      </svg>

      <div className="min-w-0">
        <div className="cel-telemetry truncate">{label}</div>
        <div className="text-[14px] font-mono tabular-nums font-semibold text-[var(--cel-text-1)] mt-0.5">
          {sublabel ?? `${clamped}/100`}
        </div>
      </div>
    </div>
  );
}

/* ============================================================================
   6. TelemetrySparkline — Calibrated gradient-area sparkline with ref gridlines
   ============================================================================ */

export interface TelemetrySparklineProps {
  points: number[];
  min?: number;
  max?: number;
  tone?: CelestiaTone;
  height?: number;
  referenceLines?: number[];
  ariaLabel: string;
  emptyLabel?: string;
  className?: string;
}

export function TelemetrySparkline({
  points,
  min = 0,
  max = 100,
  tone = "gold",
  height = 96,
  referenceLines = [25, 50, 75],
  ariaLabel,
  emptyLabel = "Awaiting telemetry samples",
  className = "",
}: TelemetrySparklineProps) {
  const gradId = useId().replace(/:/g, "_");
  const color = TONE_VARS[tone].fg;
  const W = 440;
  const H = 104;
  const padX = 14;
  const padTop = 12;
  const padBottom = 14;
  const plotW = W - padX * 2;
  const plotH = H - padTop - padBottom;

  const { coords, polylineStr, areaPath, lastPt, lo, hi } = useMemo(() => {
    const clean = (points || []).filter((n) => Number.isFinite(n));
    const low = Math.min(min, ...(clean.length ? clean : [min]));
    const high = Math.max(max, ...(clean.length ? clean : [max]));
    const span = Math.max(1, high - low);

    if (clean.length === 0) {
      return { coords: [], polylineStr: "", areaPath: "", lastPt: null, lo: low, hi: high };
    }

    const series = clean.length === 1 ? [clean[0], clean[0]] : clean;
    const pts = series.map((v, idx) => {
      const x = padX + (idx / Math.max(1, series.length - 1)) * plotW;
      const y = padTop + plotH - ((v - low) / span) * plotH;
      return { x, y, v };
    });

    const line = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    const baseY = (padTop + plotH).toFixed(1);
    const area = `M ${pts[0].x.toFixed(1)} ${baseY} L ${pts
      .map((p) => `${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
      .join(" L ")} L ${pts[pts.length - 1].x.toFixed(1)} ${baseY} Z`;

    return {
      coords: pts,
      polylineStr: line,
      areaPath: area,
      lastPt: pts[pts.length - 1],
      lo: low,
      hi: high,
    };
  }, [points, min, max, plotW, plotH]);

  const span = Math.max(1, hi - lo);

  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      aria-label={ariaLabel}
      style={{ height }}
      className={`w-full rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-void)] ${className}`}
    >
      <defs>
        <linearGradient id={`cel_spark_${gradId}`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.18" />
          <stop offset="100%" stopColor={color} stopOpacity="0" />
        </linearGradient>
      </defs>

      {/* Dashed reference gridlines */}
      {referenceLines.map((refVal) => {
        const y = padTop + plotH - ((refVal - lo) / span) * plotH;
        if (y < padTop - 2 || y > padTop + plotH + 2) return null;
        return (
          <line
            key={refVal}
            x1={padX}
            y1={y}
            x2={W - padX}
            y2={y}
            stroke="var(--cel-hairline)"
            strokeWidth="1"
            strokeDasharray="3 4"
          />
        );
      })}

      {/* Baseline hairline */}
      <line
        x1={padX}
        y1={padTop + plotH}
        x2={W - padX}
        y2={padTop + plotH}
        stroke="var(--cel-hairline-strong)"
        strokeWidth="1"
      />

      {coords.length === 0 ? (
        <text
          x={W / 2}
          y={H / 2 + 2}
          textAnchor="middle"
          fill="var(--cel-text-3)"
          fontSize="10.5"
          fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
        >
          {emptyLabel}
        </text>
      ) : (
        <>
          <path d={areaPath} fill={`url(#cel_spark_${gradId})`} />
          <polyline
            fill="none"
            stroke={color}
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
            points={polylineStr}
          />
          {lastPt && (
            <>
              <circle cx={lastPt.x} cy={lastPt.y} r="5.5" fill={color} opacity="0.2" />
              <circle cx={lastPt.x} cy={lastPt.y} r="2.75" fill={color} />
            </>
          )}
        </>
      )}
    </svg>
  );
}

/* ============================================================================
   7. EntityRailHeader — Crisp Orbital Portrait + Entity Callsign + Actions
   ============================================================================ */

export interface EntityRailHeaderProps {
  entityId: string;
  title?: string;
  subtitle?: string;
  status?: string;
  mood?: string;
  working?: boolean;
  badges?: ReactNode;
  actions?: ReactNode;
  size?: "sm" | "md";
  className?: string;
}

export function EntityRailHeader({
  entityId,
  title,
  subtitle,
  status,
  mood,
  working = false,
  badges,
  actions,
  size = "md",
  className = "",
}: EntityRailHeaderProps) {
  const meta = resolveEntityVisual(entityId);

  return (
    <div className={`flex items-center justify-between gap-2.5 min-w-0 ${className}`}>
      <div className="flex items-center gap-2.5 min-w-0">
        <EntityMedallion
          entityId={entityId}
          size={size}
          status={status}
          mood={mood}
          variant="orbital"
          working={working}
        />
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            <span
              className="text-[13px] font-semibold tracking-[-0.015em] truncate"
              style={{ color: meta.accentVar }}
            >
              {title || meta.name}
            </span>
            {badges}
          </div>
          {(subtitle || meta.title) && (
            <div className="text-[11px] text-[var(--cel-text-3)] truncate">
              {subtitle || meta.title}
            </div>
          )}
        </div>
      </div>

      {actions && <div className="flex items-center gap-1.5 shrink-0">{actions}</div>}
    </div>
  );
}
