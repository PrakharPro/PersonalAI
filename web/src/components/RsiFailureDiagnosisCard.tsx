import { useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Info,
  RefreshCw,
  ShieldAlert,
  XCircle,
} from "lucide-react";
import type { RsiFailureAnalysis } from "../types";

function verdictBadgeClass(verdictType: string): string {
  switch (verdictType) {
    case "real_defect":
      return "bg-rose-500/15 text-rose-300 border-rose-500/35";
    case "false_positive_or_transient":
      return "bg-amber-500/15 text-amber-300 border-amber-500/35";
    case "not_required":
      return "bg-sky-500/15 text-sky-300 border-sky-500/35";
    case "policy_guard":
      return "bg-purple-500/15 text-purple-300 border-purple-500/35";
    default:
      return "bg-slate-500/15 text-slate-300 border-slate-500/35";
  }
}

function retryBannerClass(willRetry: boolean, retryStatus: string): string {
  if (willRetry) {
    return "bg-cyan-500/10 border-cyan-500/30 text-cyan-200";
  }
  if (retryStatus === "resolved_elsewhere" || retryStatus === "will_not_retry") {
    return "bg-slate-500/10 border-slate-500/25 text-slate-300";
  }
  return "bg-amber-500/10 border-amber-500/30 text-amber-200";
}

export function RsiFailureDiagnosisCard({
  diagnosis,
  compact = false,
}: {
  diagnosis: RsiFailureAnalysis;
  compact?: boolean;
}) {
  const [showRaw, setShowRaw] = useState(false);

  const Icon =
    diagnosis.verdict_type === "real_defect"
      ? ShieldAlert
      : diagnosis.verdict_type === "false_positive_or_transient"
      ? AlertTriangle
      : diagnosis.verdict_type === "not_required"
      ? Info
      : XCircle;

  return (
    <div
      className={`rounded-xl border border-rose-500/30 bg-rose-950/20 ${
        compact ? "p-2.5 space-y-2 text-[11px]" : "p-3.5 space-y-2.5 text-xs"
      }`}
      data-testid="rsi-failure-diagnosis-card"
    >
      {/* Header: Category + Verdict Classification */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="inline-flex items-center gap-1.5 font-semibold text-rose-200">
          <Icon className="w-3.5 h-3.5 text-rose-400 shrink-0" />
          <span>{diagnosis.category_label}</span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={`px-2 py-0.5 rounded-full border text-[10px] font-semibold ${verdictBadgeClass(
              diagnosis.verdict_type
            )}`}
          >
            {diagnosis.verdict_badge}
          </span>
          <span
            className={`px-2 py-0.5 rounded-full border text-[10px] font-mono font-semibold ${
              diagnosis.will_retry
                ? "bg-cyan-500/15 text-cyan-300 border-cyan-500/35"
                : "bg-slate-500/15 text-slate-300 border-slate-500/30"
            }`}
          >
            {diagnosis.will_retry ? "WILL RETRY" : "NO AUTO-RETRY"}
          </span>
        </div>
      </div>

      {/* Plain-English Why */}
      <p className="text-[var(--text-primary)] leading-relaxed">{diagnosis.plain_explanation}</p>

      {/* Concrete Evidence / Violations */}
      {diagnosis.evidence_points && diagnosis.evidence_points.length > 0 && (
        <ul className="space-y-1 pl-3 list-disc text-[11px] text-[var(--text-secondary)]">
          {diagnosis.evidence_points.map((pt, idx) => (
            <li key={idx} className="leading-snug break-words">
              {pt}
            </li>
          ))}
        </ul>
      )}

      {/* Will It Be Taken Again in Future? */}
      <div
        className={`rounded-lg border px-2.5 py-1.5 flex items-start gap-2 text-[11px] leading-snug ${retryBannerClass(
          diagnosis.will_retry,
          diagnosis.retry_status
        )}`}
      >
        <RefreshCw className="w-3.5 h-3.5 shrink-0 mt-0.5 opacity-85" />
        <div>
          <span className="font-semibold mr-1">Future Action:</span>
          <span>{diagnosis.retry_plan}</span>
        </div>
      </div>

      {/* Collapsible Raw Error */}
      {diagnosis.raw_error && (
        <div className="pt-0.5">
          <button
            type="button"
            onClick={() => setShowRaw((v) => !v)}
            className="inline-flex items-center gap-1 text-[10.5px] font-mono text-[var(--text-muted)] hover:text-[var(--text-primary)]"
          >
            {showRaw ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
            {showRaw ? "Hide raw technical error" : "Show raw technical error"}
          </button>
          {showRaw && (
            <pre className="mt-1.5 p-2 rounded-lg bg-black/35 border border-white/10 font-mono text-[10.5px] text-rose-300/90 whitespace-pre-wrap break-words">
              {diagnosis.raw_error}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
