import { useEffect, useState } from "react";
import { ArrowRight, MessageSquare, ShieldCheck } from "lucide-react";
import { api } from "../../../api";
import { useWorkbenchStore } from "../../../store";
import type { AthenaStatusSnapshot } from "../../../types";
import { EntityMedallion } from "../../EntityVisuals";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import { StatusChip } from "../CelestiaPrimitives";

export function AthenaPrimeMinisterCard({ compact = false }: { compact?: boolean }) {
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const ouroborosOverview = useWorkbenchStore((s) => s.ouroborosOverview);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);

  const [fetched, setFetched] = useState<AthenaStatusSnapshot | null>(null);
  const athena = ouroborosOverview?.darwinian?.athena || fetched;

  useEffect(() => {
    let alive = true;
    if (!ouroborosOverview?.darwinian?.athena) {
      api
        .athenaStatus()
        .then((res) => {
          if (alive && res.athena) setFetched(res.athena);
        })
        .catch(() => {});
    }
    return () => {
      alive = false;
    };
  }, [ouroborosOverview?.darwinian?.athena]);

  const active = Boolean(athena?.auto_drain_active);
  const healthScore = athena?.codebase_health?.health_score ?? 100;
  const openCount = athena?.open_count ?? 0;
  const highWm = athena?.high_watermark ?? 8;
  const avgScore = athena?.avg_pr_review_score;

  return (
    <section
      className="cel-panel overflow-visible"
      style={{ borderTop: "2px solid var(--cel-iris-line)" }}
      data-testid="athena-prime-minister-card"
    >
      <div className={`${compact ? "p-3" : "p-3.5"} flex flex-wrap items-center justify-between gap-3`}>
        <div className="flex items-center gap-3 min-w-0">
          <EntityMedallion
            entityId="athena"
            size={compact ? "md" : "lg"}
            variant="orbital"
            mood="focused"
            working={Boolean(athena?.summit_busy || athena?.drainer_busy)}
          />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2
                className="text-[14.5px] font-semibold tracking-[0.04em]"
                style={{ color: "var(--cel-iris)" }}
              >
                ATHENA · PRIME MINISTER
              </h2>
              <StatusChip label="Independent Engineering Executive" tone="iris" mono={false} size="sm" />
              <StatusChip
                label={athena?.circuit_breaker_tripped ? "BREAKER TRIPPED" : active ? "2-WIDE LIVE" : "CHANCELLERY STANDBY"}
                tone={athena?.circuit_breaker_tripped ? "err" : active ? "ok" : "warn"}
                dot
                size="sm"
              />
            </div>
            <p className="text-[11.5px] text-[var(--cel-text-3)] mt-0.5 line-clamp-2">
              Co-equal beside the Throne &amp; immune to Shade politics. Chairs Upgrade Cabinet Summits, guards codebase modularity, and reviews every PR before merge.
            </p>
            <div className="flex flex-wrap items-center gap-2 mt-1.5 text-[10.5px] font-mono text-[var(--cel-text-3)]">
              <span>QUEUE {openCount}/{highWm}</span>
              <span>·</span>
              <span>CODE HEALTH {healthScore}/100</span>
              {avgScore != null && (
                <>
                  <span>·</span>
                  <span className="inline-flex items-center gap-1 text-[var(--cel-state-ok)]">
                    <ShieldCheck className="w-3 h-3" />
                    PR AVG {avgScore.toFixed(1)}/10
                  </span>
                </>
              )}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          <button
            type="button"
            onClick={() => {
              openChamberSession("athena");
              openChamberFor("athena", "inspector");
            }}
            className="cel-btn h-8 px-3 font-semibold text-[11.5px]"
            style={{
              borderColor: "var(--cel-iris-line)",
              backgroundColor: "var(--cel-iris-soft)",
              color: "var(--cel-iris)",
            }}
          >
            <MessageSquare className="w-3.5 h-3.5" />
            Converse with Athena
          </button>

          <button
            type="button"
            onClick={() => openCelestiaTab("ouroboros")}
            className="cel-btn cel-btn-cyan h-8 px-2.5 text-[11.5px]"
          >
            Open Chancellery
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </section>
  );
}
