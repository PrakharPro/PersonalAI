import type { RsiBundleInfo, RsiBundleStep } from "../types";

function stepSymbol(status: RsiBundleStep["status"]): string {
  const s = String(status || "pending").toLowerCase();
  if (s === "done" || s === "salvaged") return "✓";
  if (s === "in_progress") return "⟳";
  if (s === "requeued") return "↩";
  if (s === "failed") return "✕";
  return "•";
}

function stepTone(status: RsiBundleStep["status"]): string {
  const s = String(status || "pending").toLowerCase();
  if (s === "done" || s === "salvaged") {
    return "border-[var(--ok)]/40 bg-[var(--ok)]/12 text-[var(--ok)]";
  }
  if (s === "in_progress") {
    return "border-[var(--accent)]/45 bg-[var(--accent-soft)] text-[var(--accent-2)]";
  }
  if (s === "requeued") {
    return "border-amber-500/40 bg-amber-500/10 text-amber-300";
  }
  if (s === "failed") {
    return "border-[var(--danger)]/40 bg-[var(--danger)]/10 text-[var(--danger)]";
  }
  return "border-[var(--border-subtle)] bg-[var(--bg-elevated)] text-[var(--text-muted)]";
}

export function RsiBundleBadge({ bundle }: { bundle?: RsiBundleInfo | null }) {
  const sz = Number(bundle?.bundle_size || bundle?.steps?.length || 0);
  if (!bundle || sz < 2) return null;
  const label = bundle.bundle_kind === "feature_capsule" ? `CAPSULE ${sz}x` : `BUNDLE ${sz}x`;
  const salvaged =
    typeof bundle.salvaged_count === "number" && bundle.salvaged_count > 0 && bundle.salvaged_count < sz
      ? ` · ${bundle.salvaged_count}/${sz} SALVAGED`
      : "";
  return (
    <span className="shrink-0 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold tracking-tight border border-[var(--accent)]/40 bg-[var(--accent-soft)] text-[var(--accent-2)]">
      {label}
      {salvaged}
    </span>
  );
}

export function RsiBundleInlinePills({ bundle }: { bundle?: RsiBundleInfo | null }) {
  const steps = bundle?.steps || [];
  const sz = Number(bundle?.bundle_size || steps.length || 0);
  if (!bundle || sz < 2 || steps.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1 pl-5 pt-0.5">
      {steps.map((st, i) => {
        const idx = st.index || i + 1;
        return (
          <span
            key={`${idx}-${st.slug}`}
            title={`${idx}/${sz}: ${st.title} (${st.status})`}
            className={`px-1.5 py-0.2 rounded text-[10px] font-mono border ${stepTone(st.status)}`}
          >
            [{stepSymbol(st.status)} {idx}/{sz}]
          </span>
        );
      })}
    </div>
  );
}

export function RsiBundleRatchetCard({ bundle }: { bundle?: RsiBundleInfo | null }) {
  const steps = bundle?.steps || [];
  const sz = Number(bundle?.bundle_size || steps.length || 0);
  if (!bundle || sz < 2 || steps.length === 0) return null;
  const kindTitle =
    bundle.bundle_kind === "feature_capsule"
      ? "Full-Stack Feature Capsule · Green-Commit Ratchet"
      : "Same-Lobe Sweep Pack · Green-Commit Ratchet";

  return (
    <div className="p-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-panel)] space-y-2">
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <span className="font-semibold text-[var(--text-primary)]">{kindTitle}</span>
        <RsiBundleBadge bundle={bundle} />
      </div>
      <div className="space-y-1.5">
        {steps.map((st, i) => {
          const idx = st.index || i + 1;
          const sLow = String(st.status || "pending").toLowerCase();
          return (
            <div
              key={`${idx}-${st.slug}`}
              className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-xs"
            >
              <div className="flex items-center gap-2 min-w-0">
                <span className={`px-1.5 py-0.5 rounded text-[10px] font-mono border shrink-0 ${stepTone(st.status)}`}>
                  {stepSymbol(st.status)} {idx}/{sz}
                </span>
                <span className="truncate font-medium text-[var(--text-primary)]">{st.title}</span>
              </div>
              <div className="flex items-center gap-2 shrink-0 text-[10px] font-mono text-[var(--text-muted)]">
                {st.backlog_id ? <span>#{st.backlog_id}</span> : null}
                {st.commit_sha ? <span>{st.commit_sha.slice(0, 7)}</span> : null}
                <span className="uppercase">{sLow === "requeued" ? "requeued (0 strikes)" : sLow}</span>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
