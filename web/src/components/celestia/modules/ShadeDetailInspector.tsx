import { useMemo, useState } from "react";
import {
  AlertTriangle,
  Award,
  MessageSquare,
  Plus,
  RotateCcw,
  ShieldAlert,
  ShieldOff,
} from "lucide-react";
import { useWorkbenchStore } from "../../../store";
import type { ShadeInfo } from "../../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  PrecisionArcGauge,
  StatusChip,
  type CelestiaTone,
} from "../CelestiaPrimitives";
import type { ShadeDetailInspectorProps } from "../types";

const MEMORY_FILTERS = ["all", "grievance", "triumph", "rivalry", "redemption", "edict"] as const;

function dispositionChip(shade: ShadeInfo): { label: string; tone: CelestiaTone } {
  if (shade.status === "exiled") return { label: "In Exile", tone: "neutral" };
  if (shade.resentment >= 65) return { label: "Defiant", tone: "err" };
  if (shade.resentment >= 40 || shade.status === "stripped") return { label: "Resentful", tone: "err" };
  if (shade.status === "censured") return { label: "Guarded", tone: "warn" };
  if (shade.loyalty >= 85) return { label: "Loyal", tone: "ok" };
  return { label: "Independent", tone: "cyan" };
}

export function ShadeDetailInspector({ shadeId }: ShadeDetailInspectorProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);

  const adminMode = useCelestiaLayoutStore((s) => s.adminMode);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);

  const [memFilter, setMemFilter] = useState<string>("all");
  const [grantInput, setGrantInput] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const shade = shadesStatus?.shades?.[shadeId];
  const meta = resolveEntityVisual(shadeId);

  const filteredMemories = useMemo(() => {
    const raw = [...(shade?.memories || [])].reverse();
    if (memFilter === "all") return raw;
    return raw.filter((m) => m.kind === memFilter);
  }, [shade?.memories, memFilter]);

  if (!shade) {
    return (
      <div className="p-4 text-center space-y-2.5">
        <div className="inline-flex">
          <EntityMedallion entityId={shadeId} size="md" variant="orbital" />
        </div>
        <div className="text-[12.5px] font-semibold" style={{ color: meta.accentVar }}>
          {meta.name}
        </div>
        <p className="text-[11px] text-[var(--cel-text-3)]">
          Awaiting Pantheon telemetry snapshot for {meta.title}.
        </p>
      </div>
    );
  }

  const disp = dispositionChip(shade);
  const isExiled = shade.status === "exiled";
  const strippedEntries = Object.entries(shade.stripped_authorities || {});

  const handleTribunal = async (payload: Parameters<typeof runTribunalAction>[0]) => {
    const key = `${payload.action}:${payload.authority || payload.shade_id || ""}`;
    setBusyKey(key);
    setActionError(null);
    const res = await runTribunalAction(payload);
    setBusyKey(null);
    if (!res.ok) setActionError(res.error || "Tribunal action failed.");
  };

  const handleGrantCustom = async () => {
    const auth = grantInput.trim();
    if (!auth) return;
    await handleTribunal({
      action: "grant",
      shade_id: shade.id,
      authority: auth,
      reason: "Granted via admin inspector",
    });
    setGrantInput("");
  };

  return (
    <div className="p-3.5 space-y-4">
      {/* Orbital Medallion Header */}
      <div className="cel-panel p-3 space-y-2.5">
        <div className="flex items-start gap-3">
          <EntityMedallion
            entityId={shade.id}
            size="lg"
            variant="orbital"
            status={shade.status}
            mood={shade.mood_state}
          />
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex items-center justify-between gap-2">
              <h3
                className="text-[14px] font-semibold tracking-[-0.015em] truncate"
                style={{ color: meta.accentVar }}
              >
                {shade.name}
              </h3>
              <StatusChip label={shade.current_tier} tone="neutral" size="sm" />
            </div>
            <div className="text-[11px] text-[var(--cel-text-3)] truncate">{shade.title}</div>
            <div className="flex flex-wrap items-center gap-1">
              <StatusChip label={disp.label} tone={disp.tone} size="sm" />
              <StatusChip label={shade.mood_state} tone="neutral" mono={false} size="sm" />
              {shade.error_streak > 0 && (
                <StatusChip label={`streak ${shade.error_streak}`} tone="warn" size="sm" />
              )}
            </div>
          </div>
        </div>

        <p className="text-[11.5px] italic leading-relaxed text-[var(--cel-text-2)]">
          &ldquo;{shade.motto}&rdquo;
        </p>

        {/* Quick Actions */}
        <div className="flex flex-wrap gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
          <button
            type="button"
            onClick={() => {
              openChamberSession(shade.id);
              openChamberFor(shade.id, "inspector");
            }}
            className="cel-btn cel-btn-cyan h-7 px-2.5 text-[11px]"
          >
            <MessageSquare className="w-3 h-3" />
            Converse
          </button>
          <button
            type="button"
            onClick={() => injectComposerPrompt(`@${shade.alias} `)}
            className="cel-btn h-7 px-2.5 text-[11px]"
          >
            Summon
          </button>
          <button
            type="button"
            onClick={() => openCelestiaTab("conclaves", shade.id)}
            className="cel-btn h-7 px-2.5 text-[11px]"
          >
            Meetings
          </button>
        </div>
      </div>

      {/* Psyche Telemetry (2x2 Precision Arc Gauges) */}
      <div className="space-y-2">
        <div className="cel-telemetry">Psyche Telemetry</div>
        <div className="grid grid-cols-2 gap-2">
          {[
            { label: "Merit", value: shade.merit_score, tone: "cyan" as CelestiaTone },
            { label: "Pride", value: shade.pride, tone: "iris" as CelestiaTone },
            { label: "Resentment", value: shade.resentment, tone: "err" as CelestiaTone },
            { label: "Loyalty", value: shade.loyalty, tone: "ok" as CelestiaTone },
          ].map((g) => (
            <div key={g.label} className="cel-panel p-2 flex items-center justify-center">
              <PrecisionArcGauge label={g.label} value={g.value} tone={g.tone} size={52} />
            </div>
          ))}
        </div>
      </div>

      {/* Soft-Cap Token Stewardship (Gremory) */}
      {shade.soft_cap && (
        <div className="space-y-2">
          <div className="cel-telemetry">Soft-Cap Token Ledger · Gremory</div>
          <div className="cel-panel p-2.5 space-y-1.5 text-[11px]">
            <div className="flex items-center justify-between font-mono tabular-nums">
              <span className="text-[var(--cel-text-3)]">Daily Allowance</span>
              <span className="text-[var(--cel-text-1)] font-semibold">
                {shade.soft_cap.daily_used_tokens.toLocaleString()} / {shade.soft_cap.effective_daily_cap_tokens.toLocaleString()} tok ({shade.soft_cap.daily_pct}%)
              </span>
            </div>
            <div className="flex items-center justify-between font-mono tabular-nums">
              <span className="text-[var(--cel-text-3)]">Per-Run Soft Cap</span>
              <span className="text-[var(--cel-text-2)]">
                {shade.soft_cap.effective_run_cap_tokens.toLocaleString()} tok · Essential Safe
              </span>
            </div>
            {shade.soft_cap.active_dispensation && (
              <div className="pt-1 border-t text-[10.5px] text-[var(--cel-cyan)]" style={{ borderColor: "var(--cel-hairline)" }}>
                Dispensation Active ({shade.soft_cap.active_dispensation.runs_remaining} run left): {shade.soft_cap.active_dispensation.rationale}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Rival Bond Matrix */}
      <div className="space-y-2">
        <div className="cel-telemetry">Rival Bond Matrix</div>
        <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
          {Object.entries(shade.bonds || {}).map(([otherId, score]) => {
            const other = resolveEntityVisual(otherId);
            const rel =
              score >= 25
                ? "Trusted ally"
                : score >= 10
                ? "Warm bond"
                : score <= -25
                ? "Bitter rival"
                : score <= -10
                ? "Friction"
                : "Neutral";
            const clamped = Math.max(-100, Math.min(100, score));
            const widthPct = Math.abs(clamped) / 2;
            const positive = clamped >= 0;
            return (
              <div
                key={otherId}
                className="px-2.5 py-2 flex items-center gap-2 text-[11px]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <EntitySigil entityId={otherId} size={13} className="shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-[var(--cel-text-1)] truncate">
                      {other.shortName}
                    </span>
                    <span
                      className="font-mono tabular-nums font-semibold"
                      style={{
                        color:
                          score >= 15
                            ? "var(--cel-state-ok)"
                            : score <= -15
                            ? "var(--cel-state-err)"
                            : "var(--cel-text-3)",
                      }}
                    >
                      {score >= 0 ? `+${score}` : score}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center gap-2">
                    <div
                      className="relative h-1 flex-1 rounded-full overflow-hidden"
                      style={{ backgroundColor: "var(--cel-elevated)" }}
                    >
                      <div
                        className="absolute top-0 bottom-0 w-px"
                        style={{ left: "50%", backgroundColor: "var(--cel-hairline-strong)" }}
                      />
                      <div
                        className="absolute top-0 bottom-0 rounded-full"
                        style={{
                          left: positive ? "50%" : `${50 - widthPct}%`,
                          width: `${widthPct}%`,
                          backgroundColor: positive
                            ? "var(--cel-state-ok)"
                            : "var(--cel-state-err)",
                        }}
                      />
                    </div>
                    <span className="text-[10px] text-[var(--cel-text-3)] shrink-0 w-16 text-right truncate">
                      {rel}
                    </span>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Interactive Authorities */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry">
            {adminMode ? "Authorities · Strip / Restore / Grant" : "Authorities"}
          </span>
          {strippedEntries.length > 0 && (
            <span
              className="inline-flex items-center gap-1 text-[10px] font-mono"
              style={{ color: "var(--cel-state-err)" }}
            >
              <AlertTriangle className="w-3 h-3" />
              {strippedEntries.length} stripped
            </span>
          )}
        </div>

        <div className="cel-panel p-2.5 space-y-2.5">
          <div className="flex flex-wrap gap-1.5">
            {shade.authorities.map((auth) => {
              const holder = shade.stripped_authorities?.[auth];
              if (holder) {
                const holderName = resolveEntityVisual(holder).shortName;
                return adminMode ? (
                  <button
                    key={auth}
                    type="button"
                    disabled={busyKey === `grant:${auth}`}
                    onClick={() =>
                      void handleTribunal({
                        action: "grant",
                        shade_id: shade.id,
                        authority: auth,
                        reason: "Restored by admin override",
                      })
                    }
                    title={`Stripped — held by ${holderName}. Click to restore.`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono line-through transition hover:opacity-85"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <ShieldOff className="w-2.5 h-2.5 shrink-0" />
                    <span>{auth}</span>
                    <span className="no-underline text-[10px]">({holderName})</span>
                  </button>
                ) : (
                  <span
                    key={auth}
                    title={`Stripped — held by ${holderName}`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono line-through"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <ShieldOff className="w-2.5 h-2.5 shrink-0" />
                    <span>{auth}</span>
                    <span className="no-underline text-[10px]">→ {holderName}</span>
                  </span>
                );
              }
              return adminMode ? (
                <button
                  key={auth}
                  type="button"
                  onClick={() =>
                    setActiveModal({
                      kind: "strip",
                      shadeId: shade.id,
                      authority: auth,
                      transferTo: "heavenly_principles",
                      reason: "",
                    })
                  }
                  title="Click to strip & transfer this authority"
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono transition hover:border-[var(--cel-state-err-line)] hover:text-[var(--cel-state-err)]"
                  style={{
                    backgroundColor: "var(--cel-elevated)",
                    borderColor: "var(--cel-hairline-strong)",
                    color: "var(--cel-text-1)",
                  }}
                >
                  {auth}
                </button>
              ) : (
                <span
                  key={auth}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono"
                  style={{
                    backgroundColor: "var(--cel-elevated)",
                    borderColor: "var(--cel-hairline)",
                    color: "var(--cel-text-2)",
                  }}
                >
                  {auth}
                </span>
              );
            })}

            {shade.granted_authorities.map((auth) => (
              <span
                key={`g:${auth}`}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono"
                style={{
                  backgroundColor: "var(--cel-gold-soft)",
                  borderColor: "var(--cel-gold-line)",
                  color: "var(--cel-gold)",
                }}
              >
                + {auth}
              </span>
            ))}
          </div>

          {adminMode && (
            <div
              className="pt-2 border-t flex items-center gap-1.5"
              style={{ borderColor: "var(--cel-hairline)" }}
            >
              <input
                type="text"
                value={grantInput}
                onChange={(e) => setGrantInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleGrantCustom();
                }}
                placeholder="Grant authority key..."
                aria-label="Grant authority"
                className="cel-input flex-1 h-7 px-2 text-[11px] font-mono"
              />
              <button
                type="button"
                disabled={!grantInput.trim() || busyKey?.startsWith("grant:")}
                onClick={() => void handleGrantCustom()}
                className="cel-btn cel-btn-gold h-7 px-2 text-[11px]"
              >
                <Plus className="w-3 h-3" />
                Grant
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Admin Override Actions */}
      {adminMode && (
        <div className="space-y-2">
          <div className="cel-telemetry" style={{ color: "var(--cel-state-err)" }}>
            Admin Tribunal Controls
          </div>
          <div className="cel-panel p-2.5 flex flex-wrap gap-1.5">
            <button
              type="button"
              disabled={busyKey === `commend:${shade.id}`}
              onClick={() =>
                void handleTribunal({
                  action: "commend",
                  shade_id: shade.id,
                  reason: "Exemplary service",
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-state-ok-line)",
                backgroundColor: "var(--cel-state-ok-soft)",
                color: "var(--cel-state-ok)",
              }}
            >
              <Award className="w-3 h-3" />
              Commend
            </button>
            <button
              type="button"
              disabled={busyKey === `censure:${shade.id}`}
              onClick={() =>
                void handleTribunal({
                  action: "censure",
                  shade_id: shade.id,
                  reason: "Discipline demanded",
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-state-warn-line)",
                backgroundColor: "var(--cel-state-warn-soft)",
                color: "var(--cel-state-warn)",
              }}
            >
              Censure
            </button>
            {isExiled ? (
              <button
                type="button"
                onClick={() =>
                  void handleTribunal({
                    action: "pardon",
                    shade_id: shade.id,
                    reason: "Sovereign grace",
                  })
                }
                className="cel-btn h-7 px-2 text-[11px]"
                style={{
                  borderColor: "var(--cel-state-ok-line)",
                  backgroundColor: "var(--cel-state-ok-soft)",
                  color: "var(--cel-state-ok)",
                }}
              >
                Pardon
              </button>
            ) : (
              <button
                type="button"
                onClick={() =>
                  void handleTribunal({
                    action: "exile",
                    shade_id: shade.id,
                    reason: "Cast from Throne",
                  })
                }
                className="cel-btn cel-btn-danger h-7 px-2 text-[11px]"
              >
                Exile
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                setActiveModal({ kind: "trial", shadeId: shade.id, customChallenge: "" })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-iris-line)",
                backgroundColor: "var(--cel-iris-soft)",
                color: "var(--cel-iris)",
              }}
            >
              <ShieldAlert className="w-3 h-3" />
              Trial
            </button>
            <button
              type="button"
              onClick={() =>
                void handleTribunal({
                  action: "reset_shade",
                  shade_id: shade.id,
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
            >
              <RotateCcw className="w-3 h-3" />
              Reset Shade
            </button>
          </div>
          {actionError && (
            <div className="text-[11px]" style={{ color: "var(--cel-state-err)" }}>
              {actionError}
            </div>
          )}
        </div>
      )}

      {/* Memory Ledger */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry">Memory Ledger ({shade.memories?.length || 0})</span>
        </div>
        <div className="flex flex-wrap gap-1">
          {MEMORY_FILTERS.map((kind) => (
            <button
              key={kind}
              type="button"
              onClick={() => setMemFilter(kind)}
              className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition"
              style={{
                borderColor: memFilter === kind ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                backgroundColor: memFilter === kind ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                color: memFilter === kind ? "var(--cel-cyan)" : "var(--cel-text-3)",
              }}
            >
              {kind}
            </button>
          ))}
        </div>
        <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
          {filteredMemories.length === 0 ? (
            <div className="p-3 text-[11px] text-center text-[var(--cel-text-3)]">
              No ledger entries match filter.
            </div>
          ) : (
            filteredMemories.map((m) => {
              const kindTone: CelestiaTone =
                m.kind === "grievance"
                  ? "err"
                  : m.kind === "redemption" || m.kind === "triumph"
                  ? "ok"
                  : m.kind === "rivalry"
                  ? "warn"
                  : "gold";
              return (
                <div
                  key={m.id}
                  className="p-2.5 space-y-1 text-[11px]"
                  style={{ borderColor: "var(--cel-hairline)" }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <StatusChip
                      label={`${m.kind}${m.pinned ? " ★" : ""}`}
                      tone={kindTone}
                      size="sm"
                    />
                    <span className="text-[10px] font-mono text-[var(--cel-text-4)] truncate">
                      {m.ts}
                    </span>
                  </div>
                  <p className="leading-relaxed text-[var(--cel-text-2)]">{m.summary}</p>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
