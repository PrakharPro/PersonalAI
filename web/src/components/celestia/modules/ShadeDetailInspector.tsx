import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowLeftRight,
  Award,
  ExternalLink,
  MessageSquare,
  Plus,
  RotateCcw,
  ShieldAlert,
  ShieldOff,
  Sparkles,
  Star,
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
import { CELESTIA_SHADE_IDS, type ShadeDetailInspectorProps } from "../types";
import {
  deriveFallbackShadeDossier,
  FACTION_BLOC_META,
  fetchShadeDossier,
  formatChannelLabel,
  formatCompactTs,
  INTERACTION_KIND_META,
  RELATIONSHIP_TIER_META,
  type ShadeDossier,
} from "./shadeRelationships";

const MEMORY_FILTERS = ["all", "grievance", "triumph", "rivalry", "redemption", "edict"] as const;
const SIBLING_SHADE_SET = new Set<string>(CELESTIA_SHADE_IDS);

function dispositionChip(shade: ShadeInfo): { label: string; tone: CelestiaTone } {
  if (shade.status === "exiled") return { label: "In Exile", tone: "neutral" };
  if (shade.resentment >= 65) return { label: "Defiant", tone: "err" };
  if (shade.resentment >= 40 || shade.status === "stripped") return { label: "Resentful", tone: "err" };
  if (shade.status === "censured") return { label: "Guarded", tone: "warn" };
  if (shade.loyalty >= 85) return { label: "Loyal", tone: "ok" };
  return { label: "Independent", tone: "cyan" };
}

function memoryKindTone(kind: string): CelestiaTone {
  if (kind === "grievance") return "err";
  if (kind === "redemption" || kind === "triumph") return "ok";
  if (kind === "rivalry") return "warn";
  return "gold";
}

function formatSigned(val: number): string {
  return val >= 0 ? `+${val}` : `${val}`;
}

export function ShadeDetailInspector({ shadeId }: ShadeDetailInspectorProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const blackboardItems = useWorkbenchStore((s) => s.blackboardItems);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);

  const adminMode = useCelestiaLayoutStore((s) => s.adminMode);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);

  const [memFilter, setMemFilter] = useState<string>("all");
  const [grantInput, setGrantInput] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [remoteDossier, setRemoteDossier] = useState<ShadeDossier | null>(null);

  const shade = shadesStatus?.shades?.[shadeId];
  const meta = resolveEntityVisual(shadeId);

  const fallbackDossier = useMemo(
    () => deriveFallbackShadeDossier(shadeId, shadesStatus, meetingsCache, blackboardItems),
    [shadeId, shadesStatus, meetingsCache, blackboardItems]
  );

  // Strictly event-driven fetch on shadeId or celestiaVersion change (zero polling)
  useEffect(() => {
    if (!shadeId || !SIBLING_SHADE_SET.has(shadeId)) return;
    const ctrl = new AbortController();
    fetchShadeDossier(shadeId, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted && data?.ok) {
          setRemoteDossier(data);
        }
      })
      .catch((err) => {
        if (ctrl.signal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        // Fallback dossier stays displayed cleanly
      });
    return () => {
      ctrl.abort();
    };
  }, [shadeId, celestiaVersion]);

  const dossier =
    (remoteDossier && remoteDossier.shade_id === shadeId ? remoteDossier : null) ??
    fallbackDossier;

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
  const factionMeta = dossier ? FACTION_BLOC_META[dossier.faction.bloc] : null;
  const kindCountEntries = dossier
    ? Object.entries(dossier.memory_kind_counts || {}).sort((a, b) => b[1] - a[1])
    : [];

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

  const renderActorChip = (actorId: string, keyPrefix: string) => {
    const vis = resolveEntityVisual(actorId);
    const clickable = SIBLING_SHADE_SET.has(actorId) && actorId !== shade.id;
    if (clickable) {
      return (
        <button
          key={`${keyPrefix}:${actorId}`}
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            selectShade(actorId, true);
          }}
          title={`Inspect ${vis.name}`}
          className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-medium transition hover:border-[var(--cel-cyan-line)] hover:text-[var(--cel-cyan)]"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-hairline)",
            color: "var(--cel-text-2)",
          }}
        >
          <EntitySigil entityId={actorId} size={10} className="shrink-0" />
          <span>{vis.shortName}</span>
        </button>
      );
    }
    return (
      <span
        key={`${keyPrefix}:${actorId}`}
        className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-medium"
        style={{
          backgroundColor: "var(--cel-elevated)",
          borderColor: "var(--cel-hairline)",
          color: "var(--cel-text-3)",
        }}
      >
        <EntitySigil entityId={actorId} size={10} className="shrink-0" />
        <span>{vis.shortName}</span>
      </span>
    );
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

      {/* Memory Highlights */}
      {dossier && (dossier.memory_highlights.length > 0 || kindCountEntries.length > 0) && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry inline-flex items-center gap-1">
              <Sparkles className="w-3 h-3" style={{ color: "var(--cel-gold)" }} />
              Memory Highlights
            </span>
            <span className="text-[10px] font-mono text-[var(--cel-text-3)] tabular-nums">
              {dossier.memory_pinned_count} pinned · {dossier.memory_total} total
            </span>
          </div>
          {kindCountEntries.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {kindCountEntries.map(([kind, cnt]) => (
                <StatusChip
                  key={kind}
                  label={`${kind} ${cnt}`}
                  tone={memoryKindTone(kind)}
                  size="sm"
                />
              ))}
            </div>
          )}
          <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
            {dossier.memory_highlights.slice(0, 5).map((m) => (
              <div
                key={`hl:${m.id}`}
                className="p-2.5 space-y-1.5 text-[11px]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-1.5 flex-wrap">
                  <div className="flex items-center gap-1">
                    <StatusChip label={m.kind} tone={memoryKindTone(m.kind)} size="sm" />
                    {m.pinned && (
                      <span
                        title="Pinned memory"
                        className="inline-flex items-center gap-0.5 px-1 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-gold-soft)",
                          borderColor: "var(--cel-gold-line)",
                          color: "var(--cel-gold)",
                        }}
                      >
                        <Star className="w-2.5 h-2.5 fill-current" />
                        Pinned
                      </span>
                    )}
                    <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                      W{m.weight}
                      {m.count > 1 ? ` ×${m.count}` : ""}
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-[var(--cel-text-4)]">
                    {formatCompactTs(m.ts)}
                  </span>
                </div>
                <p className="leading-relaxed text-[var(--cel-text-2)]">{m.summary}</p>
                {m.actors.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1">
                    {m.actors.map((aid) => renderActorChip(aid, `hl:${m.id}`))}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Faction & Coalition Ties */}
      {dossier && factionMeta && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry">Faction &amp; Coalition Ties</span>
            <StatusChip label={factionMeta.label} tone={factionMeta.tone} size="sm" dot />
          </div>
          <div className="cel-panel p-2.5 space-y-2 text-[11px]">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Archetype</span>
              <span className="font-medium text-[var(--cel-text-1)] truncate">
                {dossier.faction.archetype}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Preferred Channel</span>
              <span className="font-mono text-[10.5px] text-[var(--cel-text-2)]">
                {formatChannelLabel(dossier.faction.preferred_channel)}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Credibility</span>
              <div className="flex items-center gap-1.5">
                <span className="font-mono tabular-nums font-semibold text-[var(--cel-text-1)]">
                  {dossier.faction.credibility}/100
                </span>
                {dossier.faction.cry_wolf_strikes > 0 && (
                  <StatusChip
                    label={`${dossier.faction.cry_wolf_strikes} strike${
                      dossier.faction.cry_wolf_strikes > 1 ? "s" : ""
                    }`}
                    tone="warn"
                    size="sm"
                  />
                )}
              </div>
            </div>
            <div className="flex items-center justify-between gap-2 text-[10.5px]">
              <span className="text-[var(--cel-text-3)]">Legislature</span>
              <span className="font-mono tabular-nums text-[var(--cel-text-2)]">
                {dossier.faction.bills_sponsored_count} bills · {dossier.faction.laws_enacted_count} laws
              </span>
            </div>

            {dossier.faction.coalition_partners.length > 0 && (
              <div
                className="pt-2 border-t space-y-1.5"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="text-[10px] font-mono uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                  Coalition Partners
                </div>
                <div className="flex flex-wrap gap-1">
                  {dossier.faction.coalition_partners.map((partner) => {
                    const vis = resolveEntityVisual(partner.shade_id);
                    return (
                      <button
                        key={partner.shade_id}
                        type="button"
                        onClick={() => selectShade(partner.shade_id, true)}
                        title={`${partner.reason.replace(/_/g, " ")}${
                          partner.alignment_pct !== null ? ` · ${partner.alignment_pct}% co-vote` : ""
                        }`}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-medium transition hover:border-[var(--cel-cyan-line)]"
                        style={{
                          backgroundColor: "var(--cel-elevated)",
                          borderColor: "var(--cel-hairline-strong)",
                          color: "var(--cel-text-1)",
                        }}
                      >
                        <EntitySigil entityId={partner.shade_id} size={11} className="shrink-0" />
                        <span>{vis.shortName}</span>
                        {partner.alignment_pct !== null && (
                          <span className="font-mono tabular-nums text-[var(--cel-cyan)]">
                            {Math.round(partner.alignment_pct)}%
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {dossier.faction.active_sanctions.length > 0 && (
              <div
                className="pt-2 border-t space-y-1"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                {dossier.faction.active_sanctions.map((sanc) => (
                  <div
                    key={sanc.id}
                    className="px-2 py-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] flex items-start gap-1.5"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5" />
                    <span className="leading-snug">
                      Sanctioned: {sanc.reason || "Treasury sanction active"}
                    </span>
                  </div>
                ))}
              </div>
            )}

            {dossier.faction.gremory_dossiers.length > 0 && (
              <div
                className="pt-2 border-t space-y-1"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="text-[10px] font-mono uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                  Gremory Dossiers ({dossier.faction.gremory_dossiers.length})
                </div>
                {dossier.faction.gremory_dossiers.slice(0, 2).map((gd) => (
                  <div
                    key={gd.id}
                    className="px-2 py-1 rounded-[var(--cel-r-chip)] border text-[10.5px] text-[var(--cel-text-2)]"
                    style={{
                      backgroundColor: "var(--cel-iris-soft)",
                      borderColor: "var(--cel-iris-line)",
                    }}
                  >
                    <span className="font-mono text-[var(--cel-iris)] uppercase mr-1">
                      {gd.channel}
                    </span>
                    {gd.evidence}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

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

      {/* Allies, Rivals & Reciprocal Matrix */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1">
            <ArrowLeftRight className="w-3 h-3" />
            Allies, Rivals &amp; Reciprocal Matrix
          </span>
        </div>

        {dossier &&
          (dossier.relationships.trusted_allies.length > 0 ||
            dossier.relationships.rivals.length > 0) && (
            <div className="cel-panel p-2 space-y-1.5 text-[10.5px]">
              {dossier.relationships.trusted_allies.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[10px] font-mono uppercase text-[var(--cel-state-ok)] mr-1">
                    Allies
                  </span>
                  {dossier.relationships.trusted_allies.map((ally) => (
                    <button
                      key={`ally:${ally.shade_id}`}
                      type="button"
                      onClick={() => selectShade(ally.shade_id, true)}
                      className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border transition hover:opacity-85"
                      style={{
                        backgroundColor: "var(--cel-state-ok-soft)",
                        borderColor: "var(--cel-state-ok-line)",
                        color: "var(--cel-state-ok)",
                      }}
                    >
                      <EntitySigil entityId={ally.shade_id} size={10} />
                      <span>{ally.name}</span>
                    </button>
                  ))}
                </div>
              )}
              {dossier.relationships.rivals.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[10px] font-mono uppercase text-[var(--cel-state-err)] mr-1">
                    Rivals
                  </span>
                  {dossier.relationships.rivals.map((rival) => (
                    <button
                      key={`rival:${rival.shade_id}`}
                      type="button"
                      onClick={() => selectShade(rival.shade_id, true)}
                      className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border transition hover:opacity-85"
                      style={{
                        backgroundColor: "var(--cel-state-err-soft)",
                        borderColor: "var(--cel-state-err-line)",
                        color: "var(--cel-state-err)",
                      }}
                    >
                      <EntitySigil entityId={rival.shade_id} size={10} />
                      <span>{rival.name}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

        {dossier && dossier.relationships.authority_grudges.length > 0 && (
          <div
            className="px-2.5 py-2 rounded-[var(--cel-r-panel)] border text-[10.5px] space-y-1"
            style={{
              backgroundColor: "var(--cel-state-err-soft)",
              borderColor: "var(--cel-state-err-line)",
              color: "var(--cel-state-err)",
            }}
          >
            <div className="flex items-center gap-1 font-mono uppercase text-[10px] font-semibold">
              <ShieldOff className="w-3 h-3 shrink-0" />
              Authority-Theft Grudges ({dossier.relationships.authority_grudges.length})
            </div>
            {dossier.relationships.authority_grudges.map((g, i) => (
              <div key={`${g.authority}:${g.direction}:${i}`} className="text-[var(--cel-text-2)]">
                {g.direction === "stolen_by" ? (
                  <>
                    <span className="font-mono text-[var(--cel-state-err)]">{g.authority}</span> held
                    by{" "}
                    {SIBLING_SHADE_SET.has(g.other_shade_id) ? (
                      <button
                        type="button"
                        onClick={() => selectShade(g.other_shade_id, true)}
                        className="underline font-medium hover:text-[var(--cel-cyan)]"
                      >
                        {g.other_name}
                      </button>
                    ) : (
                      <span className="font-medium">{g.other_name}</span>
                    )}
                  </>
                ) : (
                  <>
                    Holds <span className="font-mono text-[var(--cel-gold)]">{g.authority}</span> from{" "}
                    <button
                      type="button"
                      onClick={() => selectShade(g.other_shade_id, true)}
                      className="underline font-medium hover:text-[var(--cel-cyan)]"
                    >
                      {g.other_name}
                    </button>
                  </>
                )}
              </div>
            ))}
          </div>
        )}

        <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
          {(dossier?.relationships.peers || []).map((peer) => {
            const tierMeta = RELATIONSHIP_TIER_META[peer.tier];
            const outClamped = Math.max(-100, Math.min(100, peer.outgoing_bond));
            const inClamped = Math.max(-100, Math.min(100, peer.incoming_bond));
            const asymLarge = Math.abs(peer.asymmetry) >= 15;
            const hasTheft =
              peer.holds_my_stripped_authorities.length > 0 ||
              peer.i_hold_their_stripped_authorities.length > 0;

            return (
              <button
                key={peer.shade_id}
                type="button"
                onClick={() => selectShade(peer.shade_id, true)}
                className="w-full text-left px-2.5 py-2 space-y-1.5 text-[11px] transition hover:bg-[var(--cel-elevated)]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <EntitySigil entityId={peer.shade_id} size={13} className="shrink-0" />
                    <span className="font-medium text-[var(--cel-text-1)] truncate">
                      {peer.name}
                    </span>
                    <StatusChip label={tierMeta.label} tone={tierMeta.tone} size="sm" />
                  </div>
                  {asymLarge && (
                    <span
                      title={`Asymmetry Δ${formatSigned(peer.asymmetry)} (outgoing minus incoming)`}
                      className="font-mono text-[10px] px-1 py-[1px] rounded-[var(--cel-r-chip)] border shrink-0"
                      style={{
                        backgroundColor: "var(--cel-state-warn-soft)",
                        borderColor: "var(--cel-state-warn-line)",
                        color: "var(--cel-state-warn)",
                      }}
                    >
                      Δ{formatSigned(peer.asymmetry)}
                    </span>
                  )}
                </div>

                {/* Bidirectional bars */}
                <div className="space-y-1">
                  {[
                    { arrow: "→", val: outClamped, label: "Out" },
                    { arrow: "←", val: inClamped, label: "In" },
                  ].map((row) => {
                    const widthPct = Math.abs(row.val) / 2;
                    const positive = row.val >= 0;
                    return (
                      <div key={row.label} className="flex items-center gap-1.5">
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)] w-3">
                          {row.arrow}
                        </span>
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
                        <span
                          className="text-[10px] font-mono tabular-nums w-7 text-right shrink-0"
                          style={{
                            color:
                              row.val >= 15
                                ? "var(--cel-state-ok)"
                                : row.val <= -15
                                ? "var(--cel-state-err)"
                                : "var(--cel-text-3)",
                          }}
                        >
                          {formatSigned(row.val)}
                        </span>
                      </div>
                    );
                  })}
                </div>

                {(peer.shared_bills > 0 || peer.complaints_total > 0 || hasTheft) && (
                  <div className="flex flex-wrap items-center gap-1 pt-0.5">
                    {peer.shared_bills > 0 && peer.alignment_pct !== null && (
                      <StatusChip
                        label={`Co-vote ${Math.round(peer.alignment_pct)}% (${peer.aligned_votes}/${peer.shared_bills})`}
                        tone={peer.alignment_pct >= 60 ? "cyan" : "warn"}
                        size="sm"
                      />
                    )}
                    {peer.complaints_total > 0 && (
                      <StatusChip
                        label={`${peer.complaints_total} complaint${
                          peer.complaints_total > 1 ? "s" : ""
                        }`}
                        tone="err"
                        size="sm"
                      />
                    )}
                    {peer.holds_my_stripped_authorities.map((auth) => (
                      <span
                        key={`sm:${auth}`}
                        className="inline-flex items-center gap-0.5 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-state-err-soft)",
                          borderColor: "var(--cel-state-err-line)",
                          color: "var(--cel-state-err)",
                        }}
                      >
                        <ShieldOff className="w-2.5 h-2.5" />
                        holds {auth}
                      </span>
                    ))}
                    {peer.i_hold_their_stripped_authorities.map((auth) => (
                      <span
                        key={`ih:${auth}`}
                        className="inline-flex items-center gap-0.5 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-gold-soft)",
                          borderColor: "var(--cel-gold-line)",
                          color: "var(--cel-gold)",
                        }}
                      >
                        took {auth}
                      </span>
                    ))}
                  </div>
                )}
              </button>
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

      {/* Recent Cross-System Interactions */}
      {dossier && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry">
              Recent Interactions ({dossier.recent_interactions.length})
            </span>
          </div>
          <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
            {dossier.recent_interactions.length === 0 ? (
              <div className="p-3 text-[11px] text-center text-[var(--cel-text-3)]">
                No recent cross-engine interactions recorded.
              </div>
            ) : (
              dossier.recent_interactions.map((item) => {
                const kMeta = INTERACTION_KIND_META[item.kind];
                return (
                  <div
                    key={`${item.kind}:${item.id}`}
                    className="p-2.5 space-y-1 text-[11px]"
                    style={{ borderColor: "var(--cel-hairline)" }}
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <div className="flex items-center gap-1 min-w-0">
                        <StatusChip label={kMeta.label} tone={kMeta.tone} size="sm" />
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)] truncate">
                          {item.status.replace(/_/g, " ")}
                        </span>
                      </div>
                      <span className="text-[10px] font-mono text-[var(--cel-text-4)] shrink-0">
                        {formatCompactTs(item.ts)}
                      </span>
                    </div>
                    <div className="font-medium text-[var(--cel-text-1)] leading-snug">
                      {item.title}
                    </div>
                    {item.summary && (
                      <p className="leading-relaxed text-[var(--cel-text-2)] line-clamp-2">
                        {item.summary}
                      </p>
                    )}
                    <div className="flex flex-wrap items-center justify-between gap-1.5 pt-0.5">
                      <div className="flex flex-wrap items-center gap-1">
                        {item.actors.map((aid) => renderActorChip(aid, `int:${item.id}`))}
                      </div>
                      {item.meeting_id ? (
                        <button
                          type="button"
                          onClick={() => openCelestiaTab("conclaves", shade.id, item.meeting_id!)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Open Conclave
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : item.kind === "bill" || item.kind === "complaint" ? (
                        <button
                          type="button"
                          onClick={() => openCelestiaTab("parliament", shade.id)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Parliament
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : item.kind === "blackboard" ? (
                        <button
                          type="button"
                          onClick={() => setRightInspectorTab("oversight", true)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Oversight
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : null}
                    </div>
                  </div>
                );
              })
            )}
          </div>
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
            filteredMemories.map((m) => (
              <div
                key={m.id}
                className="p-2.5 space-y-1 text-[11px]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <StatusChip
                      label={`${m.kind}${m.pinned ? " ★" : ""}`}
                      tone={memoryKindTone(m.kind)}
                      size="sm"
                    />
                    <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                      W{m.weight ?? 0}
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-[var(--cel-text-4)] truncate">
                    {formatCompactTs(m.ts) || m.ts}
                  </span>
                </div>
                <p className="leading-relaxed text-[var(--cel-text-2)]">{m.summary}</p>
                {Array.isArray(m.actors) && m.actors.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1 pt-0.5">
                    {m.actors.map((aid) => renderActorChip(aid, `mem:${m.id}`))}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
