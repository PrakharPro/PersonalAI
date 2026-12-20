import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Loader2,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  XCircle,
} from "lucide-react";
import type { ApprovalRequestPayload } from "../types";

interface ApprovalCardProps {
  card: ApprovalRequestPayload;
  onRespond?: (decision: "approve" | "deny") => void;
  onApproveAndAuto?: () => void;
}

const RISK_STYLES: Record<string, string> = {
  low: "bg-[var(--ok)]/15 text-[var(--ok)] border-[var(--ok)]/30",
  medium: "bg-[var(--warn)]/15 text-[var(--warn)] border-[var(--warn)]/30",
  high: "bg-[var(--danger)]/15 text-[var(--danger)] border-[var(--danger)]/35",
};

const OUTCOME_LABELS: Record<string, { label: string; badge: string }> = {
  approved: {
    label: "Approved",
    badge: "bg-[var(--ok)]/15 text-[var(--ok)] border-[var(--ok)]/35",
  },
  denied: {
    label: "Denied",
    badge: "bg-[var(--danger)]/15 text-[var(--danger)] border-[var(--danger)]/35",
  },
  expired: {
    label: "Expired",
    badge: "bg-[var(--warn)]/15 text-[var(--warn)] border-[var(--warn)]/35",
  },
  superseded: {
    label: "Superseded",
    badge: "bg-[var(--bg-subtle)] text-[var(--text-secondary)] border-[var(--border-subtle)]",
  },
  stale: {
    label: "Stale",
    badge: "bg-[var(--bg-subtle)] text-[var(--text-muted)] border-[var(--border-subtle)]",
  },
};

export function ApprovalCard({ card, onRespond, onApproveAndAuto }: ApprovalCardProps) {
  const isSettled = card.status === "settled";
  const isSubmitting = card.status === "submitting";
  const [remainingS, setRemainingS] = useState<number>(() => Math.max(0, Math.round(card.expires_in_s || 0)));

  useEffect(() => {
    if (isSettled) return;
    const baseMs = card.received_at_ms || Date.now();
    const deadlineMs = baseMs + Math.max(0, card.expires_in_s || 0) * 1000;
    const update = () => {
      setRemainingS(Math.max(0, Math.ceil((deadlineMs - Date.now()) / 1000)));
    };
    update();
    const id = window.setInterval(update, 1000);
    return () => window.clearInterval(id);
  }, [card.approval_id, card.expires_in_s, card.received_at_ms, isSettled]);

  // Keyboard shortcuts: Y approve, N deny (when not typing in an input)
  useEffect(() => {
    if (isSettled || isSubmitting || !onRespond) return;
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key.toLowerCase() === "y") {
        e.preventDefault();
        onRespond("approve");
      } else if (e.key.toLowerCase() === "n") {
        e.preventDefault();
        onRespond("deny");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isSettled, isSubmitting, onRespond]);

  if (isSettled) {
    const outcomeKey = String(card.outcome || "approved").toLowerCase();
    const meta = OUTCOME_LABELS[outcomeKey] || {
      label: outcomeKey,
      badge: "bg-[var(--bg-subtle)] text-[var(--text-secondary)] border-[var(--border-subtle)]",
    };
    return (
      <div
        className="rounded-lg px-3 py-1.5 border border-[var(--border-subtle)] bg-[var(--bg-panel)]/70 flex items-center justify-between gap-3 text-xs"
        data-approval-id={card.approval_id}
        data-approval-status="settled"
      >
        <div className="flex items-center gap-2 min-w-0">
          {outcomeKey === "approved" ? (
            <CheckCircle2 className="w-4 h-4 text-[var(--ok)] shrink-0" />
          ) : outcomeKey === "denied" ? (
            <XCircle className="w-4 h-4 text-[var(--danger)] shrink-0" />
          ) : (
            <AlertTriangle className="w-4 h-4 text-[var(--warn)] shrink-0" />
          )}
          <div className="min-w-0">
            <div className="font-medium text-[var(--text-primary)] truncate">{card.title}</div>
            {card.reason && <div className="text-[11px] text-[var(--text-muted)] truncate">{card.reason}</div>}
          </div>
        </div>
        <span className={`px-2 py-0.5 rounded-full text-[11px] font-semibold border shrink-0 ${meta.badge}`}>
          {meta.label}
        </span>
      </div>
    );
  }

  const riskKey = String(card.risk || "medium").toLowerCase();
  const riskStyle = RISK_STYLES[riskKey] || RISK_STYLES.medium;

  return (
    <div
      className="rounded-2xl p-4 border border-[var(--warn)]/50 glass-modal space-y-3"
      role="region"
      aria-label={`Tool approval request: ${card.title}`}
      data-approval-id={card.approval_id}
      data-approval-status={card.status || "pending"}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex items-start gap-2.5 min-w-0">
          <ShieldAlert className="w-5 h-5 text-[var(--warn)] shrink-0 mt-0.5" />
          <div className="min-w-0">
            <div className="text-sm font-semibold text-[var(--text-primary)] leading-snug">
              {card.title || `Approve ${card.tool_name}`}
            </div>
            <div className="text-[11px] font-mono text-[var(--text-muted)] mt-0.5">{card.tool_name}</div>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <span className={`px-2 py-0.5 rounded-full text-[10.5px] font-semibold uppercase border ${riskStyle}`}>
            {riskKey} risk
          </span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-mono bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-secondary)]">
            <Clock className="w-3 h-3" />
            {remainingS}s
          </span>
        </div>
      </div>

      {card.summary && (
        <p className="text-xs text-[var(--text-secondary)] leading-relaxed select-text">{card.summary}</p>
      )}

      {card.details && card.details.length > 0 && (
        <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--code-bg)] overflow-hidden">
          <table className="w-full text-xs border-collapse">
            <tbody>
              {card.details.map((row, i) => (
                <tr key={i} className="border-b border-[var(--border-subtle)] last:border-b-0">
                  <td className="px-3 py-1.5 font-medium text-[var(--text-muted)] whitespace-nowrap align-top w-28">
                    {row.label}
                  </td>
                  <td className="px-3 py-1.5 font-mono text-[11px] text-[var(--accent-2)] break-all select-text whitespace-pre-wrap">
                    {row.value}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {card.error && (
        <div className="px-3 py-2 rounded-lg bg-[var(--danger)]/15 border border-[var(--danger)]/35 text-xs text-[var(--danger)]">
          {card.error}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2 pt-0.5">
        <button
          type="button"
          disabled={isSubmitting || remainingS <= 0}
          onClick={() => onRespond?.("approve")}
          className="px-3.5 py-1.5 rounded-lg bg-[var(--ok)] text-slate-950 text-xs font-semibold inline-flex items-center gap-1.5 hover:opacity-90 disabled:opacity-50 transition"
        >
          {isSubmitting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <ShieldCheck className="w-3.5 h-3.5" />}
          {isSubmitting ? "Submitting..." : "Approve & Run"}
          <kbd className="text-[10px] font-mono px-1 rounded bg-black/15">Y</kbd>
        </button>

        {onApproveAndAuto && (
          <button
            type="button"
            disabled={isSubmitting || remainingS <= 0}
            onClick={onApproveAndAuto}
            className="px-3 py-1.5 rounded-lg bg-[var(--accent-soft)] border border-[var(--accent)]/40 text-[var(--accent)] text-xs font-medium inline-flex items-center gap-1.5 hover:opacity-90 disabled:opacity-50 transition"
          >
            <Sparkles className="w-3.5 h-3.5" />
            Approve &amp; Full Auto
          </button>
        )}

        <button
          type="button"
          disabled={isSubmitting || remainingS <= 0}
          onClick={() => onRespond?.("deny")}
          className="px-3.5 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-strong)] text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-50 inline-flex items-center gap-1.5 transition"
        >
          Deny
          <kbd className="text-[10px] font-mono px-1 rounded bg-[var(--bg-base)]">N</kbd>
        </button>
      </div>
    </div>
  );
}
