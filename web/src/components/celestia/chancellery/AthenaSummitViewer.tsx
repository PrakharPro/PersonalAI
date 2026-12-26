import { useState } from "react";
import { Gavel, Loader2, Sparkles } from "lucide-react";
import type { AthenaSummitRecord } from "../../../types";
import { EntitySigil } from "../../EntityVisuals";
import { StatusChip, type CelestiaTone } from "../CelestiaPrimitives";

const VERDICT_TONE: Record<string, CelestiaTone> = {
  APPROVED: "ok",
  DEFERRED: "warn",
  REJECTED: "err",
};

const TRACK_META: Record<string, { label: string; tone: CelestiaTone }> = {
  feature: { label: "FEATURE", tone: "cyan" },
  wiring_polish: { label: "WIRING & POLISH", tone: "gold" },
  monolith_split: { label: "MONOLITH SPLIT", tone: "iris" },
};

export function AthenaSummitViewer({
  summits,
  summitBusy,
  onConveneSummit,
}: {
  summits: AthenaSummitRecord[];
  summitBusy: boolean;
  onConveneSummit: (userPitch: string) => Promise<void>;
}) {
  const [pitchDraft, setPitchDraft] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [convening, setConvening] = useState(false);

  const activeSummit = summits.find((s) => s.id === selectedId) || summits[0] || null;

  const handleConvene = async () => {
    if (summitBusy || convening) return;
    setConvening(true);
    try {
      await onConveneSummit(pitchDraft.trim());
      setPitchDraft("");
    } finally {
      setConvening(false);
    }
  };

  return (
    <div className="space-y-3" data-testid="athena-summit-viewer">
      {/* Summit Convene Bar */}
      <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1.5">
            <Gavel className="w-3.5 h-3.5 text-[var(--cel-iris)]" />
            UPGRADE CABINET SUMMIT (ALL 6 SHADES + THRONE + YOU)
          </span>
          {summits.length > 1 && (
            <select
              aria-label="Select Cabinet Summit"
              value={activeSummit?.id || ""}
              onChange={(e) => setSelectedId(e.target.value)}
              className="rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)] px-2 py-0.5 text-[11px] font-mono text-[var(--cel-text-2)]"
            >
              {summits.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.created_at.slice(0, 16).replace("T", " ")} · {s.approved_count}✓ / {s.rejected_count}✕
                </option>
              ))}
            </select>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            value={pitchDraft}
            onChange={(e) => setPitchDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void handleConvene();
            }}
            placeholder="Optional pitch or focus for Athena's Cabinet (e.g., wire RAG cache & split steward.py)..."
            className="flex-1 min-w-[220px] rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)] px-2.5 py-1.5 text-[11.5px] text-[var(--cel-text-1)] placeholder:text-[var(--cel-text-3)]"
          />
          <button
            type="button"
            disabled={summitBusy || convening}
            onClick={() => void handleConvene()}
            className="cel-btn px-3 py-1.5 text-[11.5px] font-semibold shrink-0"
            style={{
              borderColor: "var(--cel-iris-line)",
              backgroundColor: "var(--cel-iris-soft)",
              color: "var(--cel-iris)",
            }}
          >
            {summitBusy || convening ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Sparkles className="w-3.5 h-3.5" />
            )}
            {summitBusy || convening ? "Cabinet in Session..." : "Convene Upgrade Cabinet"}
          </button>
        </div>
      </div>

      {/* Transcript View */}
      {!activeSummit ? (
        <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-4 text-[12px] text-[var(--cel-text-3)]">
          No Upgrade Cabinet Summits recorded yet. Click <strong className="text-[var(--cel-iris)]">Convene Upgrade Cabinet</strong> to summon all 6 Shades &amp; the Throne so Athena can cross-examine their pitches and stock the 3-track queue.
        </div>
      ) : (
        <div className="rounded-[var(--cel-r-control)] border border-[var(--cel-hairline)] bg-[var(--cel-surface-2)] p-3 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[var(--cel-hairline)]">
            <div className="text-[12px] text-[var(--cel-iris)] font-medium">
              “{activeSummit.opening_statement}”
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              <StatusChip label={`${activeSummit.approved_count} APPROVED`} tone="ok" size="sm" />
              <StatusChip label={`${activeSummit.deferred_count} DEFERRED`} tone="warn" size="sm" />
              <StatusChip label={`${activeSummit.rejected_count} REJECTED`} tone="err" size="sm" />
            </div>
          </div>

          <div className="space-y-2 max-h-[360px] overflow-y-auto pr-1">
            {activeSummit.pitches.map((p, idx) => {
              const v = String(p.verdict || "DEFERRED").toUpperCase();
              const tr = TRACK_META[String(p.track || "feature")] || TRACK_META.feature;
              return (
                <article
                  key={`${activeSummit.id}-${p.speaker_id}-${idx}`}
                  className="rounded border border-[var(--cel-hairline)] bg-[var(--cel-void)]/50 p-2.5 space-y-1.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <EntitySigil entityId={p.speaker_id} size={14} />
                      <span className="text-[11.5px] font-semibold text-[var(--cel-text-1)]">
                        {p.speaker_name}
                      </span>
                      <StatusChip label={tr.label} tone={tr.tone} size="sm" />
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {typeof p.score === "number" && (
                        <span className="text-[10.5px] font-mono text-[var(--cel-text-3)]">
                          {p.score.toFixed(1)}/10
                        </span>
                      )}
                      <StatusChip label={v} tone={VERDICT_TONE[v] || "neutral"} size="sm" />
                      {p.queued_backlog_id != null && (
                        <span className="text-[10px] font-mono text-[var(--cel-state-ok)]">
                          → #{p.queued_backlog_id}
                        </span>
                      )}
                    </div>
                  </div>
                  <p className="text-[11.5px] text-[var(--cel-text-2)] leading-relaxed">
                    {p.pitch_dialogue}
                  </p>
                  {p.athena_response && (
                    <div className="pl-2.5 border-l-2 border-[var(--cel-iris-line)] text-[11px] text-[var(--cel-text-2)]">
                      <span className="font-semibold text-[var(--cel-iris)]">Athena: </span>
                      {p.athena_response}
                    </div>
                  )}
                </article>
              );
            })}
          </div>

          {activeSummit.closing_decree && (
            <div className="pt-2 border-t border-[var(--cel-hairline)] text-[11.5px] text-[var(--cel-text-2)]">
              <span className="font-mono text-[10px] uppercase tracking-wider text-[var(--cel-iris)] mr-1.5">
                Closing Verdict:
              </span>
              {activeSummit.closing_decree}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
