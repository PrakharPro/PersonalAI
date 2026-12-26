import { AlertTriangle, FileWarning, RefreshCw, ShieldCheck, ShieldX } from "lucide-react";
import type { AthenaCodebaseHealth, AthenaPRReviewRecord } from "../../../types";
import { StatusChip } from "../CelestiaPrimitives";

export function AthenaHealthAndReviews({
  health,
  reviews,
  trackCounts,
  onRefreshHealth,
  refreshingHealth,
}: {
  health?: AthenaCodebaseHealth;
  reviews: AthenaPRReviewRecord[];
  trackCounts?: Record<string, number>;
  onRefreshHealth: () => Promise<void>;
  refreshingHealth: boolean;
}) {
  const monoliths = health?.monoliths || [];
  const islands = health?.island_candidates || [];
  const shortcutCollisions = health?.shortcut_collisions || [];
  const routeCollisions = health?.route_collisions || [];
  const healthScore = health?.health_score ?? 100;

  const tcCog = (trackCounts?.cognitive_intelligence ?? 0) + (trackCounts?.synaptogenesis ?? 0);
  const tcInst = (trackCounts?.new_instruments ?? 0) + (trackCounts?.feature ?? 0) + (trackCounts?.wiring_polish ?? 0);
  const tcIq = trackCounts?.iq_gauntlet ?? 0;
  const tcSplit = trackCounts?.monolith_split ?? 0;
  const tcTotal = Math.max(1, tcCog + tcInst + tcIq + tcSplit);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-3" data-testid="athena-health-and-reviews">
      {/* Left: Codebase Health Map & 3-Track Portfolio */}
      <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1.5">
            <FileWarning className="w-3.5 h-3.5 text-[var(--cel-gold)]" />
            CODEBASE HEALTH MAP ({healthScore}/100)
          </span>
          <button
            type="button"
            onClick={() => void onRefreshHealth()}
            className="cel-btn px-2 py-0.5 text-[10.5px]"
            title="Rescan repository health"
          >
            <RefreshCw className={`w-3 h-3 ${refreshingHealth ? "cel-orbit-spin" : ""}`} />
            Rescan
          </button>
        </div>

        {/* Noosphere 4-Track Evolution Genome Mix Bar */}
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[10.5px] font-mono text-[var(--cel-text-3)]">
            <span>NOOSPHERE GENOME (45% COG · 35% INST · 15% IQ · 5% SPL)</span>
            <span>
              COG:{tcCog} · INST:{tcInst} · IQ:{tcIq} · SPL:{tcSplit}
            </span>
          </div>
          <div className="h-2 rounded-full overflow-hidden flex bg-[var(--cel-void)] border border-[var(--cel-hairline)]">
            <div
              style={{ width: `${(tcCog / tcTotal) * 100}%`, backgroundColor: "var(--cel-iris)" }}
              title={`Cognitive Intelligence & Synaptogenesis: ${tcCog}`}
            />
            <div
              style={{ width: `${(tcInst / tcTotal) * 100}%`, backgroundColor: "var(--cel-cyan)" }}
              title={`New Instruments, Senses & Features: ${tcInst}`}
            />
            <div
              style={{ width: `${(tcIq / tcTotal) * 100}%`, backgroundColor: "var(--cel-state-ok)" }}
              title={`Behavioral IQ Gauntlet: ${tcIq}`}
            />
            <div
              style={{ width: `${(tcSplit / tcTotal) * 100}%`, backgroundColor: "var(--cel-gold)" }}
              title={`Monolith Splits: ${tcSplit}`}
            />
          </div>
        </div>

        {/* Monolith Hotspots */}
        <div className="space-y-1.5">
          <div className="flex items-center justify-between text-[10.5px] font-mono text-[var(--cel-text-3)]">
            <span>MONOLITH HOTSPOTS (&gt;= 2,000 LOC)</span>
            <span>{health?.monolith_count ?? monoliths.length} files</span>
          </div>
          {monoliths.length === 0 ? (
            <p className="text-[11px] text-[var(--cel-state-ok)]">Zero monolith files over 2,000 lines.</p>
          ) : (
            <div className="space-y-1 max-h-[155px] overflow-y-auto pr-1">
              {monoliths.slice(0, 7).map((m) => {
                const pct = Math.min(100, Math.round((m.loc / 10000) * 100));
                const crit = m.severity === "critical";
                return (
                  <div key={m.path} className="space-y-0.5">
                    <div className="flex items-center justify-between gap-2 text-[10.5px] font-mono">
                      <span className="truncate text-[var(--cel-text-2)]" title={m.path}>
                        {m.path}
                      </span>
                      <span className={crit ? "text-[var(--cel-state-err)] shrink-0" : "text-[var(--cel-state-warn)] shrink-0"}>
                        {m.loc.toLocaleString()}L
                      </span>
                    </div>
                    <div className="h-1 rounded-full bg-[var(--cel-void)] overflow-hidden">
                      <div
                        className="h-full"
                        style={{
                          width: `${pct}%`,
                          backgroundColor: crit ? "var(--cel-state-err)" : "var(--cel-state-warn)",
                        }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Collisions & Island Symbols Summary */}
        <div className="flex flex-wrap items-center gap-1.5 pt-1 border-t border-[var(--cel-hairline)]">
          <StatusChip
            label={`${health?.island_count ?? islands.length} ISLAND SYMBOLS`}
            tone={(health?.island_count ?? islands.length) > 0 ? "warn" : "ok"}
            size="sm"
          />
          <StatusChip
            label={`${shortcutCollisions.length} SHORTCUT COLLISIONS`}
            tone={shortcutCollisions.length > 0 ? "err" : "ok"}
            size="sm"
          />
          <StatusChip
            label={`${routeCollisions.length} ROUTE COLLISIONS`}
            tone={routeCollisions.length > 0 ? "err" : "ok"}
            size="sm"
          />
        </div>

        {shortcutCollisions.length > 0 && (
          <div className="text-[10.5px] font-mono text-[var(--cel-state-err)] flex items-start gap-1.5">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <span>
              {shortcutCollisions.map((c) => `${c.combo} (${c.files.join(" vs ")})`).join("; ")}
            </span>
          </div>
        )}
      </div>

      {/* Right: Athena Pre-Merge PR Review Ledger */}
      <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1.5">
            <ShieldCheck className="w-3.5 h-3.5 text-[var(--cel-iris)]" />
            ATHENA PR REVIEW LEDGER (GATE &gt;= 7.5/10)
          </span>
          <span className="text-[10.5px] font-mono text-[var(--cel-text-3)]">
            {reviews.length} reviewed
          </span>
        </div>

        {reviews.length === 0 ? (
          <p className="text-[11.5px] text-[var(--cel-text-3)] leading-relaxed">
            No PR reviews logged yet. Every future RSI worktree diff must pass Athena&apos;s static monolith/wiring gates and Staff-Engineer LLM score (&gt;= 7.5/10) before merging to <code className="font-mono">main</code>.
          </p>
        ) : (
          <div className="space-y-2 max-h-[270px] overflow-y-auto pr-1">
            {reviews.slice(0, 8).map((rev, idx) => {
              const ok = rev.decision === "APPROVED";
              return (
                <article
                  key={`${rev.run_id ?? idx}-${rev.reviewed_at ?? idx}`}
                  className="rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)]/50 p-2.5 space-y-1"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11px] font-mono text-[var(--cel-text-2)] truncate">
                      {rev.run_id != null ? `RSI #${rev.run_id}` : "PR"} · {rev.title || rev.slug || "Upgrade"}
                    </span>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <span className="text-[10.5px] font-mono font-semibold text-[var(--cel-text-1)]">
                        {rev.overall_score.toFixed(1)}/10
                      </span>
                      <StatusChip
                        label={ok ? "SEAL APPROVED" : "REQUEST CHANGES"}
                        tone={ok ? "ok" : "err"}
                        size="sm"
                      />
                    </div>
                  </div>
                  <p className="text-[11px] text-[var(--cel-text-3)] leading-snug">{rev.summary}</p>
                  <div className="flex flex-wrap items-center gap-2 text-[10px] font-mono text-[var(--cel-text-3)]">
                    <span>LOC {rev.net_non_test_loc >= 0 ? `+${rev.net_non_test_loc}` : rev.net_non_test_loc}</span>
                    <span>W:{rev.scores?.wiring_completeness?.toFixed?.(1) ?? "-"}</span>
                    <span>V:{rev.scores?.user_value?.toFixed?.(1) ?? "-"}</span>
                    <span>M:{rev.scores?.modularity?.toFixed?.(1) ?? "-"}</span>
                    <span>NR:{rev.scores?.non_redundancy?.toFixed?.(1) ?? "-"}</span>
                    {!rev.static_passed && (
                      <span className="inline-flex items-center gap-0.5 text-[var(--cel-state-err)]">
                        <ShieldX className="w-3 h-3" />
                        static gate failed
                      </span>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
