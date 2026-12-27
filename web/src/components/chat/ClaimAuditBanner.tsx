import { useState } from "react";
import { ChevronDown, ChevronRight, ShieldAlert, ShieldCheck } from "lucide-react";

export interface ClaimFindingItem {
  kind?: string;
  raw?: string;
  status?: string;
  path?: string;
  symbol?: string;
  line_start?: number | null;
  line_end?: number | null;
  reason?: string;
}

export interface ClaimAuditPayload {
  passed?: boolean;
  checked_count?: number;
  verified_count?: number;
  falsified_count?: number;
  verified?: ClaimFindingItem[];
  falsified?: ClaimFindingItem[];
  findings?: ClaimFindingItem[];
  summary?: string;
  belief_topic?: string;
  belief_rows_recorded?: number;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asFindingList(value: unknown): ClaimFindingItem[] {
  if (!Array.isArray(value)) return [];
  const items: ClaimFindingItem[] = [];
  for (const entry of value) {
    const rec = asRecord(entry);
    if (!rec) continue;
    items.push({
      kind: typeof rec.kind === "string" ? rec.kind : undefined,
      raw: typeof rec.raw === "string" ? rec.raw : undefined,
      status: typeof rec.status === "string" ? rec.status : undefined,
      path: typeof rec.path === "string" ? rec.path : undefined,
      symbol: typeof rec.symbol === "string" ? rec.symbol : undefined,
      line_start: typeof rec.line_start === "number" ? rec.line_start : null,
      line_end: typeof rec.line_end === "number" ? rec.line_end : null,
      reason: typeof rec.reason === "string" ? rec.reason : undefined,
    });
  }
  return items;
}

function asCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.floor(value)
    : undefined;
}

function normalizeAuditObject(raw: Record<string, unknown>): ClaimAuditPayload {
  const findings = asFindingList(raw.findings);
  let verified = asFindingList(raw.verified);
  let falsified = asFindingList(raw.falsified);
  if (findings.length > 0 && verified.length === 0 && falsified.length === 0) {
    verified = findings.filter((f) => f.status === "verified");
    falsified = findings.filter((f) => f.status === "falsified");
  }
  const verifiedCount = asCount(raw.verified_count) ?? verified.length;
  const falsifiedCount = asCount(raw.falsified_count) ?? falsified.length;
  const checkedCount = asCount(raw.checked_count) ?? (verifiedCount + falsifiedCount || findings.length);
  return {
    passed: typeof raw.passed === "boolean" ? raw.passed : falsifiedCount === 0,
    checked_count: checkedCount,
    verified_count: verifiedCount,
    falsified_count: falsifiedCount,
    verified,
    falsified,
    findings,
    summary: typeof raw.summary === "string" ? raw.summary : undefined,
    belief_topic: typeof raw.belief_topic === "string" ? raw.belief_topic : undefined,
    belief_rows_recorded: asCount(raw.belief_rows_recorded),
  };
}

export function extractClaimAudit(message: unknown): ClaimAuditPayload | null {
  const rec = asRecord(message);
  if (!rec) return null;
  const metaRec = asRecord(rec.metadata);
  const shadeRec = asRecord(rec.shade_meta);
  const candidate =
    asRecord(rec.claim_audit) ??
    asRecord(rec.claim_guard) ??
    (metaRec ? asRecord(metaRec.claim_audit) : null) ??
    (shadeRec ? asRecord(shadeRec.claim_audit) : null);
  if (candidate) {
    return normalizeAuditObject(candidate);
  }
  const topFindings = asFindingList(rec.claim_findings);
  const topFalsified = asFindingList(rec.falsified_claims);
  if (topFindings.length === 0 && topFalsified.length === 0) return null;
  return normalizeAuditObject({
    findings: topFindings,
    falsified: topFalsified.length > 0 ? topFalsified : undefined,
  });
}

function formatTargetLabel(item: ClaimFindingItem): string {
  const base = item.raw || item.path || item.symbol || item.kind || "claim";
  if (item.line_start && !base.includes(`:${item.line_start}`) && !base.includes(`#L${item.line_start}`)) {
    return `${base}:${item.line_start}`;
  }
  return base;
}

export function ClaimAuditBanner({
  audit,
  message,
}: {
  audit?: ClaimAuditPayload | null;
  message?: unknown;
}) {
  const [expanded, setExpanded] = useState(false);
  const data = audit ?? extractClaimAudit(message);
  if (!data) return null;

  const verifiedList = Array.isArray(data.verified) ? data.verified : [];
  const falsifiedList = Array.isArray(data.falsified) ? data.falsified : [];
  const verifiedCount = data.verified_count ?? verifiedList.length;
  const falsifiedCount = data.falsified_count ?? falsifiedList.length;
  const totalCount = data.checked_count ?? verifiedCount + falsifiedCount;
  if (totalCount === 0 && !data.summary && data.passed === undefined) return null;

  const isClean = falsifiedCount === 0;
  const hasDetails = Boolean(data.summary) || falsifiedList.length > 0 || verifiedList.length > 0;

  return (
    <div
      data-claim-audit-banner="true"
      className={`mt-2 rounded-xl border text-[11.5px] transition ${
        isClean
          ? "border-emerald-400/25 bg-emerald-500/5 text-emerald-100"
          : "border-rose-400/35 bg-rose-500/8 text-rose-100"
      }`}
    >
      <button
        type="button"
        onClick={() => hasDetails && setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        className="w-full px-3 py-1.5 flex flex-wrap items-center gap-2 text-left"
      >
        {isClean ? (
          <ShieldCheck className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
        ) : (
          <ShieldAlert className="w-3.5 h-3.5 text-rose-400 shrink-0" />
        )}
        <span className="font-medium text-[var(--text-primary)]">Claim Audit</span>
        <span className="px-1.5 py-0.5 rounded bg-emerald-500/15 border border-emerald-400/30 text-emerald-300 font-mono text-[10px]">
          {verifiedCount} verified
        </span>
        {falsifiedCount > 0 && (
          <span className="px-1.5 py-0.5 rounded bg-rose-500/20 border border-rose-400/40 text-rose-300 font-mono text-[10px]">
            {falsifiedCount} falsified
          </span>
        )}
        {typeof data.belief_rows_recorded === "number" && data.belief_rows_recorded > 0 && (
          <span className="px-1.5 py-0.5 rounded bg-white/5 border border-white/10 text-[var(--text-muted)] font-mono text-[10px]">
            {data.belief_rows_recorded} belief rows
          </span>
        )}
        {hasDetails && (
          <span className="ml-auto inline-flex items-center gap-1 text-[10.5px] text-[var(--text-muted)]">
            {expanded ? "Hide" : "Details"}
            {expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
          </span>
        )}
      </button>

      {expanded && hasDetails && (
        <div className="px-3 pb-2.5 pt-1 border-t border-white/10 space-y-1.5">
          {data.summary && <div className="text-[11px] text-[var(--text-secondary)]">{data.summary}</div>}
          {falsifiedList.map((item, idx) => (
            <div key={`f-${idx}`} className="flex items-start gap-2 rounded-lg px-2 py-1 bg-rose-500/10 border border-rose-400/25">
              <span className="text-[10px] font-mono uppercase text-rose-300 shrink-0">falsified</span>
              <div className="min-w-0 flex-1">
                <span className="font-mono text-[10.5px] text-rose-100 break-all">{formatTargetLabel(item)}</span>
                {item.reason && <div className="text-[10.5px] text-rose-200/80">{item.reason}</div>}
              </div>
            </div>
          ))}
          {verifiedList.map((item, idx) => (
            <div key={`v-${idx}`} className="flex items-start gap-2 rounded-lg px-2 py-1 bg-emerald-500/8 border border-emerald-400/20">
              <span className="text-[10px] font-mono uppercase text-emerald-300 shrink-0">verified</span>
              <span className="font-mono text-[10.5px] text-emerald-100 break-all">{formatTargetLabel(item)}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
