import { useMemo, useState } from "react";
import {
  CheckCircle2,
  Crown,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Search,
  ShieldAlert,
  ShieldCheck,
  X,
  XCircle,
} from "lucide-react";
import { useWorkbenchStore } from "../../store";
import type { CelestiaRunPhase } from "../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { CELESTIA_PANTHEON_IDS, CELESTIA_SHADE_IDS } from "./types";

const TERMINAL_PHASES = new Set<CelestiaRunPhase>(["completed", "cancelled", "errored", "timed_out"]);

interface CelestiaLeftDockProps {
  compact: boolean;
  width: number;
  isMobileDrawer?: boolean;
}

export function CelestiaLeftDock({ compact, width, isMobileDrawer = false }: CelestiaLeftDockProps) {
  const tab = useWorkbenchStore((s) => s.celestiaTab);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const selectedMeetingId = useWorkbenchStore((s) => s.selectedMeetingId);
  const setSelectedMeetingId = useWorkbenchStore((s) => s.setSelectedMeetingId);
  const celestiaShadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const setCelestiaShadeFilter = useWorkbenchStore((s) => s.setCelestiaShadeFilter);
  const totRuns = useWorkbenchStore((s) => s.totRuns);
  const activeTree = useWorkbenchStore((s) => s.activeTree);
  const setActiveTree = useWorkbenchStore((s) => s.setActiveTree);
  const arenaRuns = useWorkbenchStore((s) => s.arenaRuns);
  const activeArena = useWorkbenchStore((s) => s.activeArena);
  const setActiveArena = useWorkbenchStore((s) => s.setActiveArena);
  const foresightPredictions = useWorkbenchStore((s) => s.foresightPredictions);
  const foresightWeights = useWorkbenchStore((s) => s.foresightWeights);
  const evolverStatus = useWorkbenchStore((s) => s.evolverStatus);
  const ouroborosOverview = useWorkbenchStore((s) => s.ouroborosOverview);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);

  const selectedShadeId = useCelestiaLayoutStore((s) => s.selectedShadeId);
  const selectedEvolverDomain = useCelestiaLayoutStore((s) => s.selectedEvolverDomain);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const selectEvolverDomain = useCelestiaLayoutStore((s) => s.selectEvolverDomain);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setLeftDockOverride = useCelestiaLayoutStore((s) => s.setLeftDockOverride);
  const setQuickPaletteOpen = useCelestiaLayoutStore((s) => s.setQuickPaletteOpen);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);
  const setDetailFocus = useCelestiaLayoutStore((s) => s.setDetailFocus);
  const setMobileLeftDrawerOpen = useCelestiaLayoutStore((s) => s.setMobileLeftDrawerOpen);

  const [query, setQuery] = useState("");
  const [arenaVerdictFilter, setArenaVerdictFilter] = useState<string>("ALL");
  const [totVerifiedOnly, setTotVerifiedOnly] = useState(false);

  const shades = shadesStatus?.shades || {};

  // Detect entities with active runs for Orbital Astrolabe working animation
  const workingEntities = useMemo(() => {
    const activeSet = new Set<string>();
    for (const rid of celestiaRunOrder || []) {
      const r = celestiaRuns?.[rid];
      if (!r || TERMINAL_PHASES.has(r.phase)) continue;
      if (r.entityId) activeSet.add(r.entityId);
    }
    if (activeDecree?.running) {
      activeSet.add("heavenly_principles");
      if (activeDecree.activeStageShadeId) activeSet.add(activeDecree.activeStageShadeId);
    }
    return activeSet;
  }, [celestiaRuns, celestiaRunOrder, activeDecree]);

  const handleEntityOrbClick = (entityId: string, openChat = false) => {
    if (openChat || entityId === "heavenly_principles") {
      openChamberSession?.(entityId);
      openChamberFor(entityId, "inspector");
    } else {
      selectShade(entityId, true);
    }
    if (isMobileDrawer) setMobileLeftDrawerOpen(false);
  };

  // Compact 48px Orbital Pantheon Rail
  if (compact && !isMobileDrawer) {
    return (
      <aside
        data-celestia-region="left-dock"
        aria-label="Celestia Orbital Pantheon Rail"
        className="w-12 shrink-0 flex flex-col items-center py-2.5 gap-2 select-none"
        style={{
          backgroundColor: "var(--cel-surface)",
          borderRight: "1px solid var(--cel-hairline)",
        }}
      >
        <button
          type="button"
          onClick={() => setLeftDockOverride("expanded")}
          title="Expand Context Navigator (Alt+[)"
          aria-label="Expand Left Dock"
          className="w-8 h-7 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition hover:bg-[var(--cel-hover)]"
          style={{ color: "var(--cel-text-3)" }}
        >
          <PanelLeftOpen className="w-3.5 h-3.5" />
        </button>

        <div className="w-6 h-px" style={{ backgroundColor: "var(--cel-hairline)" }} />

        <div className="flex-1 flex flex-col items-center gap-2 overflow-y-auto py-0.5">
          {CELESTIA_PANTHEON_IDS.map((eid) => {
            const meta = resolveEntityVisual(eid);
            const shade = shades[eid];
            const isWorking = workingEntities.has(eid);
            const isSelected = selectedShadeId === eid && eid !== "heavenly_principles";
            return (
              <button
                key={eid}
                type="button"
                onClick={(ev) => handleEntityOrbClick(eid, ev.shiftKey)}
                title={`${meta.name} — ${meta.title} (click to ${
                  eid === "heavenly_principles" ? "converse" : "inspect"
                }; Shift+click to converse)`}
                aria-label={`Select ${meta.name}`}
                className="relative p-0.5 rounded-full transition hover:scale-105"
                style={{
                  boxShadow: isSelected ? "0 0 0 1.5px var(--cel-cyan)" : undefined,
                }}
              >
                <EntityMedallion
                  entityId={eid}
                  size="sm"
                  variant="orbital"
                  status={shade?.status || "active"}
                  mood={eid === "heavenly_principles" ? "sovereign_pride" : shade?.mood_state}
                  working={isWorking}
                />
              </button>
            );
          })}
        </div>

        <div className="w-6 h-px" style={{ backgroundColor: "var(--cel-hairline)" }} />

        <div className="flex flex-col items-center gap-1">
          <button
            type="button"
            onClick={() => handleEntityOrbClick("heavenly_principles", true)}
            title="Open Pantheon Conversation Chamber (Alt+C)"
            aria-label="Open Conversation Chamber"
            className="w-8 h-7 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-gold)" }}
          >
            <MessageSquare className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setQuickPaletteOpen(true)}
            title="Celestia Quick-Switch Palette (Ctrl+K / Alt+K)"
            aria-label="Quick-Switch Palette"
            className="w-8 h-7 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-text-3)" }}
          >
            <Search className="w-3.5 h-3.5" />
          </button>
        </div>
      </aside>
    );
  }

  // Expanded Left Dock (200..380px or Mobile Slide-Over)
  const q = query.trim().toLowerCase();

  const headerTitle =
    tab === "throne"
      ? "Edict & Decree Archive"
      : tab === "conclaves"
      ? "Conclave Sessions"
      : tab === "parliament"
      ? "Laws & Petitions"
      : tab === "tot"
      ? "Reasoning Trees"
      : tab === "arena"
      ? "Stress-Test Archive"
      : tab === "foresight"
      ? "Signals & Weights"
      : tab === "evolver"
      ? "Domain Champions"
      : "Metabolism & Probes";

  const filteredEdicts = (shadesStatus?.edicts || []).filter((e) => {
    if (celestiaShadeFilter && e.shade_id !== celestiaShadeFilter) return false;
    if (!q) return true;
    return `${e.proclamation} ${e.action} ${e.shade_id || ""}`.toLowerCase().includes(q);
  });

  const liveList = Object.values(liveConclaves || {}).filter(
    (lc) => lc.status === "inviting" || lc.status === "streaming"
  );
  const filteredMeetings = (meetingsCache || []).filter((m) => {
    if (liveList.some((lc) => lc.meetingId === m.id)) return false;
    if (celestiaShadeFilter && m.caller_id !== celestiaShadeFilter && !m.invitee_ids.includes(celestiaShadeFilter)) {
      return false;
    }
    if (!q) return true;
    return `${m.topic} ${m.mode} ${m.caller_id}`.toLowerCase().includes(q);
  });

  const filteredTrees = (totRuns || []).filter((r) => {
    if (totVerifiedOnly && !(r.nodes || []).some((n) => n.verification_ok === true)) return false;
    if (!q) return true;
    return (r.problem || "").toLowerCase().includes(q);
  });

  const filteredArena = (arenaRuns || []).filter((r) => {
    if (arenaVerdictFilter !== "ALL" && String(r.verdict || "").toUpperCase() !== arenaVerdictFilter) {
      return false;
    }
    if (!q) return true;
    return `${r.target} ${r.kind || ""} ${r.verdict}`.toLowerCase().includes(q);
  });

  return (
    <aside
      data-celestia-region="left-dock"
      aria-label="Celestia Navigator"
      className="shrink-0 flex flex-col min-h-0 h-full select-none"
      style={{
        width: isMobileDrawer ? "280px" : `${width}px`,
        backgroundColor: "var(--cel-surface)",
        borderRight: "1px solid var(--cel-hairline)",
      }}
    >
      {/* Dock Header */}
      <div
        className="h-9 px-2.5 flex items-center justify-between gap-2 shrink-0"
        style={{ borderBottom: "1px solid var(--cel-hairline)" }}
      >
        <span
          className="font-mono text-[10px] uppercase tracking-[0.09em] font-semibold truncate"
          style={{ color: "var(--cel-text-2)" }}
        >
          {headerTitle}
        </span>
        <div className="flex items-center gap-1 shrink-0">
          {tab === "conclaves" && (
            <button
              type="button"
              onClick={() => setActiveModal({ kind: "convene" })}
              title="Convene new session"
              className="h-6 px-1.5 rounded-[var(--cel-r-control)] border inline-flex items-center gap-1 text-[10.5px] font-medium transition hover:brightness-110"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Plus className="w-3 h-3" />
              New
            </button>
          )}
          {isMobileDrawer ? (
            <button
              type="button"
              onClick={() => setMobileLeftDrawerOpen(false)}
              aria-label="Close navigator"
              className="p-1 rounded-[var(--cel-r-control)] hover:bg-[var(--cel-hover)]"
              style={{ color: "var(--cel-text-3)" }}
            >
              <X className="w-3.5 h-3.5" />
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setLeftDockOverride("compact")}
              title="Collapse to 48px Orbital Rail (Alt+[)"
              aria-label="Compact Left Dock"
              className="p-1 rounded-[var(--cel-r-control)] hover:bg-[var(--cel-hover)]"
              style={{ color: "var(--cel-text-3)" }}
            >
              <PanelLeftClose className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>

      {/* Non-Throne Compact Single-Row Pantheon Quick Strip (zero redundancy on throne tab per L2!) */}
      {tab !== "throne" && (
        <div
          className="px-2.5 py-2 flex items-center justify-between gap-1 shrink-0"
          style={{
            backgroundColor: "var(--cel-deck)",
            borderBottom: "1px solid var(--cel-hairline)",
          }}
        >
          {CELESTIA_PANTHEON_IDS.map((eid) => {
            const meta = resolveEntityVisual(eid);
            const shade = shades[eid];
            const isWorking = workingEntities.has(eid);
            return (
              <button
                key={eid}
                type="button"
                onClick={(ev) => handleEntityOrbClick(eid, ev.shiftKey)}
                title={`${meta.name} (${meta.title}) — click to ${
                  eid === "heavenly_principles" ? "converse" : "inspect"
                }`}
                className="p-0.5 rounded-full transition hover:scale-105"
              >
                <EntityMedallion
                  entityId={eid}
                  size="xs"
                  variant="orbital"
                  status={shade?.status || "active"}
                  mood={eid === "heavenly_principles" ? "sovereign_pride" : shade?.mood_state}
                  working={isWorking}
                />
              </button>
            );
          })}
        </div>
      )}

      {/* Search Bar (for searchable list tabs) */}
      {(tab === "throne" || tab === "conclaves" || tab === "tot" || tab === "arena") && (
        <div className="p-2 shrink-0" style={{ borderBottom: "1px solid var(--cel-hairline)" }}>
          <div
            className="flex items-center gap-1.5 px-2 py-1 rounded-[var(--cel-r-control)] border"
            style={{
              backgroundColor: "var(--cel-void)",
              borderColor: "var(--cel-hairline)",
            }}
          >
            <Search className="w-3 h-3 shrink-0" style={{ color: "var(--cel-text-3)" }} />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={`Filter ${headerTitle.toLowerCase()}...`}
              aria-label={`Filter ${headerTitle}`}
              className="flex-1 min-w-0 bg-transparent text-[11.5px] outline-none"
              style={{ color: "var(--cel-text-1)" }}
            />
            {query && (
              <button
                type="button"
                onClick={() => setQuery("")}
                aria-label="Clear filter"
                style={{ color: "var(--cel-text-3)" }}
              >
                <X className="w-3 h-3" />
              </button>
            )}
          </div>

          {/* Shade filter chips for Throne & Conclaves */}
          {(tab === "throne" || tab === "conclaves") && (
            <div className="flex items-center gap-1 mt-1.5 flex-wrap">
              <button
                type="button"
                onClick={() => setCelestiaShadeFilter("")}
                className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border font-mono text-[10px] transition"
                style={{
                  backgroundColor: !celestiaShadeFilter ? "var(--cel-gold-soft)" : "transparent",
                  borderColor: !celestiaShadeFilter ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                  color: !celestiaShadeFilter ? "var(--cel-gold)" : "var(--cel-text-3)",
                }}
              >
                ALL
              </button>
              {CELESTIA_SHADE_IDS.map((sid) => {
                const act = celestiaShadeFilter === sid;
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => setCelestiaShadeFilter(act ? "" : sid)}
                    title={resolveEntityVisual(sid).name}
                    className="p-1 rounded-[var(--cel-r-chip)] border transition"
                    style={{
                      backgroundColor: act ? "var(--cel-active)" : "transparent",
                      borderColor: act ? "var(--cel-hairline-strong)" : "var(--cel-hairline)",
                    }}
                  >
                    <EntitySigil entityId={sid} size={11} />
                  </button>
                );
              })}
            </div>
          )}

          {/* Arena verdict filter chips */}
          {tab === "arena" && (
            <div className="flex items-center gap-1 mt-1.5 flex-wrap">
              {(["ALL", "HARDENED", "CONDITIONAL", "VULNERABLE"] as const).map((v) => {
                const act = arenaVerdictFilter === v;
                return (
                  <button
                    key={v}
                    type="button"
                    onClick={() => setArenaVerdictFilter(v)}
                    className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border font-mono text-[10px] transition"
                    style={{
                      backgroundColor: act ? "var(--cel-cyan-soft)" : "transparent",
                      borderColor: act ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                      color: act ? "var(--cel-cyan)" : "var(--cel-text-3)",
                    }}
                  >
                    {v === "CONDITIONAL" ? "COND" : v === "VULNERABLE" ? "VULN" : v}
                  </button>
                );
              })}
            </div>
          )}

          {/* ToT Verified-only filter */}
          {tab === "tot" && (
            <label
              className="mt-1.5 inline-flex items-center gap-1.5 text-[11px] cursor-pointer"
              style={{ color: "var(--cel-text-2)" }}
            >
              <input
                type="checkbox"
                checked={totVerifiedOnly}
                onChange={(e) => setTotVerifiedOnly(e.target.checked)}
              />
              Verified branches only
            </label>
          )}
        </div>
      )}

      {/* Context-Aware Scrollable Body */}
      <div className="flex-1 overflow-y-auto p-2 space-y-1.5 min-h-0">
        {/* THRONE: Edict & Decree Archive */}
        {tab === "throne" && (
          <>
            {activeDecree && (
              <div
                className="p-2 rounded-[var(--cel-r-control)] border space-y-1"
                style={{
                  backgroundColor: "var(--cel-gold-soft)",
                  borderColor: "var(--cel-gold-line)",
                }}
              >
                <div className="flex items-center justify-between gap-1 font-mono text-[10px] uppercase">
                  <span className="inline-flex items-center gap-1" style={{ color: "var(--cel-gold)" }}>
                    <Crown className="w-3 h-3" />
                    {activeDecree.running ? "LIVE DECREE" : "LAST DECREE"}
                  </span>
                  <span style={{ color: "var(--cel-text-2)", fontVariantNumeric: "tabular-nums" }}>
                    {activeDecree.stages.length}/{activeDecree.pipeline.length || 5}
                  </span>
                </div>
                <div
                  className="text-[11.5px] font-medium line-clamp-2"
                  style={{ color: "var(--cel-text-1)" }}
                >
                  {activeDecree.goal}
                </div>
              </div>
            )}

            {filteredEdicts.length === 0 ? (
              <div className="py-8 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                No Sovereign edicts match filter.
              </div>
            ) : (
              filteredEdicts.map((ed) => (
                <button
                  key={ed.id}
                  type="button"
                  onClick={() => {
                    if (ed.shade_id && ed.shade_id !== "heavenly_principles") {
                      selectShade(ed.shade_id, true);
                    }
                  }}
                  className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition hover:bg-[var(--cel-hover)] space-y-1"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-hairline)",
                  }}
                >
                  <div className="flex items-center justify-between gap-1.5">
                    <span className="inline-flex items-center gap-1 font-mono text-[10px] uppercase">
                      <EntitySigil entityId={ed.shade_id || "heavenly_principles"} size={11} />
                      <span style={{ color: "var(--cel-gold)" }}>{ed.action}</span>
                    </span>
                    <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                      {ed.id.slice(0, 8)}
                    </span>
                  </div>
                  <div className="text-[11px] line-clamp-2" style={{ color: "var(--cel-text-2)" }}>
                    {ed.proclamation}
                  </div>
                </button>
              ))
            )}
          </>
        )}

        {/* CONCLAVES: Live & Archived Sessions */}
        {tab === "conclaves" && (
          <>
            {liveList.map((lc) => {
              const selected = selectedMeetingId === lc.meetingId;
              return (
                <button
                  key={lc.meetingId}
                  type="button"
                  onClick={() => {
                    setSelectedMeetingId(lc.meetingId);
                    setDetailFocus("module");
                    if (isMobileDrawer) setMobileLeftDrawerOpen(false);
                  }}
                  className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition space-y-1"
                  style={{
                    backgroundColor: selected ? "var(--cel-cyan-soft)" : "var(--cel-deck)",
                    borderColor: selected ? "var(--cel-cyan-line)" : "var(--cel-gold-line)",
                  }}
                >
                  <div className="flex items-center justify-between gap-1 font-mono text-[10px] uppercase">
                    <span className="inline-flex items-center gap-1" style={{ color: "var(--cel-cyan)" }}>
                      <span
                        className="w-1.5 h-1.5 rounded-full animate-pulse"
                        style={{ backgroundColor: "var(--cel-cyan)" }}
                      />
                      LIVE · R{lc.activeRound || 1}/{lc.maxRounds || 2}
                    </span>
                    <span style={{ color: "var(--cel-text-3)" }}>{lc.turns.length} turns</span>
                  </div>
                  <div className="text-[11.5px] font-medium line-clamp-1" style={{ color: "var(--cel-text-1)" }}>
                    {lc.topic}
                  </div>
                </button>
              );
            })}

            {filteredMeetings.length === 0 && liveList.length === 0 ? (
              <div className="py-8 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                No conclave sessions match.
              </div>
            ) : (
              filteredMeetings.map((m) => {
                const selected = selectedMeetingId === m.id;
                const modeShort =
                  m.mode === "sovereign_audience"
                    ? "Audience"
                    : m.mode === "supervised_conclave"
                    ? "Supervised"
                    : m.mode === "council_of_shades"
                    ? "Council"
                    : "Private";
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => {
                      setSelectedMeetingId(m.id);
                      setDetailFocus("module");
                      if (isMobileDrawer) setMobileLeftDrawerOpen(false);
                    }}
                    className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition hover:bg-[var(--cel-hover)] space-y-1.5"
                    style={{
                      backgroundColor: selected ? "var(--cel-elevated)" : "transparent",
                      borderColor: selected ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-1 font-mono text-[10px]">
                      <span style={{ color: "var(--cel-text-3)" }}>{modeShort}</span>
                      {m.accord && (
                        <span
                          style={{
                            color:
                              m.accord.approval_status === "vetoed"
                                ? "var(--cel-state-err)"
                                : m.accord.approved
                                ? "var(--cel-state-ok)"
                                : "var(--cel-state-warn)",
                          }}
                        >
                          {m.accord.approval_status === "vetoed"
                            ? "VETOED"
                            : m.accord.approved
                            ? "APPROVED"
                            : "PENDING"}
                        </span>
                      )}
                    </div>
                    <div className="text-[11.5px] font-medium line-clamp-1" style={{ color: "var(--cel-text-1)" }}>
                      {m.topic}
                    </div>
                    <div className="flex items-center gap-1">
                      <EntitySigil entityId={m.caller_id} size={11} />
                      {m.invitee_ids.slice(0, 4).map((id) => (
                        <EntitySigil key={id} entityId={id} size={11} />
                      ))}
                    </div>
                  </button>
                );
              })
            )}
          </>
        )}

        {/* TREE OF THOUGHT: Recent Trees */}
        {tab === "tot" && (
          <>
            {filteredTrees.length === 0 ? (
              <div className="py-8 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                No reasoning trees recorded yet.
              </div>
            ) : (
              filteredTrees.map((run) => {
                const selected = activeTree?.run_id === run.run_id;
                return (
                  <button
                    key={run.run_id}
                    type="button"
                    onClick={() => {
                      setActiveTree?.(run);
                      setDetailFocus("module");
                      if (isMobileDrawer) setMobileLeftDrawerOpen(false);
                    }}
                    className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition hover:bg-[var(--cel-hover)] space-y-1"
                    style={{
                      backgroundColor: selected ? "var(--cel-elevated)" : "transparent",
                      borderColor: selected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-1 font-mono text-[10px]">
                      <span style={{ color: "var(--cel-state-ok)", fontVariantNumeric: "tabular-nums" }}>
                        {run.confidence !== undefined ? `${run.confidence}% CONF` : "TREE"}
                      </span>
                      <span style={{ color: "var(--cel-text-3)", fontVariantNumeric: "tabular-nums" }}>
                        {(run.nodes || []).length} nodes
                      </span>
                    </div>
                    <div className="text-[11.5px] font-medium line-clamp-2" style={{ color: "var(--cel-text-1)" }}>
                      {run.problem}
                    </div>
                  </button>
                );
              })
            )}
          </>
        )}

        {/* ARENA: Full Stress-Test Archive (no .slice(0, 6) cap) */}
        {tab === "arena" && (
          <>
            {filteredArena.length === 0 ? (
              <div className="py-8 text-center text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                No Arena stress tests match filter.
              </div>
            ) : (
              filteredArena.map((run) => {
                const selected = activeArena?.run_id === run.run_id;
                const v = String(run.verdict || "").toUpperCase();
                const verdictColor =
                  v === "HARDENED"
                    ? "var(--cel-state-ok)"
                    : v === "VULNERABLE"
                    ? "var(--cel-state-err)"
                    : "var(--cel-state-warn)";
                return (
                  <button
                    key={run.run_id}
                    type="button"
                    onClick={() => {
                      setActiveArena?.(run);
                      if (isMobileDrawer) setMobileLeftDrawerOpen(false);
                    }}
                    className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition hover:bg-[var(--cel-hover)] space-y-1"
                    style={{
                      backgroundColor: selected ? "var(--cel-elevated)" : "transparent",
                      borderColor: selected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-1 font-mono text-[10px]">
                      <span className="inline-flex items-center gap-1" style={{ color: verdictColor }}>
                        {v === "HARDENED" ? (
                          <ShieldCheck className="w-3 h-3" />
                        ) : (
                          <ShieldAlert className="w-3 h-3" />
                        )}
                        {v}
                      </span>
                      <span style={{ color: "var(--cel-text-3)", fontVariantNumeric: "tabular-nums" }}>
                        {run.confidence ?? 0}%
                      </span>
                    </div>
                    <div className="text-[11.5px] font-medium line-clamp-2" style={{ color: "var(--cel-text-1)" }}>
                      {run.target}
                    </div>
                  </button>
                );
              })
            )}
          </>
        )}

        {/* FORESIGHT: Signals & Weight Summary */}
        {tab === "foresight" && (
          <div className="space-y-3 p-1">
            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Active Predictions ({(foresightPredictions || []).length})
              </div>
              <div className="text-[11px]" style={{ color: "var(--cel-text-2)" }}>
                Ranked by real-time git, recall, and learned personal preference multipliers.
              </div>
            </div>
            <div className="space-y-1.5">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Preference Weights ({(foresightWeights || []).length})
              </div>
              {(foresightWeights || []).map((w) => (
                <div
                  key={w.action_kind}
                  className="p-2 rounded-[var(--cel-r-control)] border space-y-1"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-hairline)",
                  }}
                >
                  <div className="flex justify-between font-mono text-[10.5px]">
                    <span className="truncate" style={{ color: "var(--cel-text-1)" }}>
                      {w.action_kind}
                    </span>
                    <span style={{ color: "var(--cel-gold)", fontVariantNumeric: "tabular-nums" }}>
                      {w.weight.toFixed(2)}x
                    </span>
                  </div>
                  <div className="h-[2px] rounded-full overflow-hidden" style={{ backgroundColor: "var(--cel-hairline)" }}>
                    <div
                      className="h-full"
                      style={{
                        width: `${Math.min(100, Math.round((w.weight / 1.8) * 100))}%`,
                        backgroundColor: "var(--cel-iris)",
                      }}
                    />
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* EVOLVER: Domain Champions */}
        {tab === "evolver" && (
          <div className="space-y-1.5">
            {(evolverStatus?.champions || []).map((c) => {
              const selected = selectedEvolverDomain === c.domain;
              return (
                <button
                  key={c.domain}
                  type="button"
                  onClick={() => {
                    selectEvolverDomain(c.domain, true);
                    if (isMobileDrawer) setMobileLeftDrawerOpen(false);
                  }}
                  className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition hover:bg-[var(--cel-hover)] space-y-1"
                  style={{
                    backgroundColor: selected ? "var(--cel-elevated)" : "transparent",
                    borderColor: selected ? "var(--cel-iris-line)" : "var(--cel-hairline)",
                  }}
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-[12px] font-medium capitalize" style={{ color: "var(--cel-text-1)" }}>
                      {c.domain}
                    </span>
                    <span
                      className="font-mono text-[10px]"
                      style={{ color: "var(--cel-gold)", fontVariantNumeric: "tabular-nums" }}
                    >
                      G{c.generation} · {Math.round(c.fitness_score)}
                    </span>
                  </div>
                  <div className="h-[2px] rounded-full overflow-hidden" style={{ backgroundColor: "var(--cel-hairline)" }}>
                    <div
                      className="h-full"
                      style={{
                        width: `${Math.min(100, Math.max(6, Math.round(c.fitness_score)))}%`,
                        backgroundColor: "var(--cel-iris)",
                      }}
                    />
                  </div>
                </button>
              );
            })}
          </div>
        )}

        {/* PARLIAMENT: Active Laws & Recent Petitions */}
        {tab === "parliament" && (
          <div className="space-y-2.5 p-0.5">
            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Enacted Laws ({shadesStatus?.parliament?.active_laws_count ?? 0})
              </div>
              {(shadesStatus?.parliament?.active_laws || []).length === 0 ? (
                <div className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                  No statutes enacted yet.
                </div>
              ) : (
                (shadesStatus?.parliament?.active_laws || []).slice(0, 6).map((law) => (
                  <div
                    key={law.id}
                    className="p-2 rounded-[var(--cel-r-control)] border space-y-0.5"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: "var(--cel-state-ok-line)",
                    }}
                  >
                    <div className="text-[11.5px] font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
                      {law.title}
                    </div>
                    <div className="font-mono text-[10px]" style={{ color: "var(--cel-gold)" }}>
                      {law.aye_count}/{law.eligible_voters} Ayes · Stamped
                    </div>
                  </div>
                ))
              )}
            </div>

            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Throne Complaints ({(shadesStatus?.parliament?.complaints || []).length})
              </div>
              {(shadesStatus?.parliament?.complaints || []).slice(0, 6).map((cmp) => (
                <div
                  key={cmp.id}
                  className="p-2 rounded-[var(--cel-r-control)] border space-y-0.5"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-hairline)",
                  }}
                >
                  <div className="text-[11px] font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
                    {cmp.complainant_name} vs. {cmp.accused_name}
                  </div>
                  <div className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                    {cmp.ruling ? cmp.ruling.decision.replace(/_/g, " ") : "awaiting Throne"}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* OUROBOROS: Cycles & Sentinel Probes */}
        {tab === "ouroboros" && (
          <div className="space-y-3 p-0.5">
            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Sentinel Probes
              </div>
              {(ouroborosOverview?.sentinel?.latest?.probes || []).length === 0 ? (
                <div className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                  No probes executed yet.
                </div>
              ) : (
                (ouroborosOverview?.sentinel?.latest?.probes || []).map((pr) => (
                  <div
                    key={pr.name}
                    className="px-2 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 font-mono text-[10.5px]"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: "var(--cel-hairline)",
                    }}
                  >
                    <span className="truncate" style={{ color: "var(--cel-text-1)" }}>
                      {pr.name}
                    </span>
                    {pr.ok ? (
                      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-state-ok)" }} />
                    ) : (
                      <XCircle className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-state-err)" }} />
                    )}
                  </div>
                ))
              )}
            </div>

            <div className="space-y-1">
              <div className="font-mono text-[10px] uppercase tracking-[0.08em]" style={{ color: "var(--cel-text-3)" }}>
                Recent Cycles ({ouroborosOverview?.ouroboros?.total_cycles ?? 0})
              </div>
              {(ouroborosOverview?.ouroboros?.recent_cycles || []).slice(0, 8).map((cy, idx) => (
                <div
                  key={String(cy.cycle_id ?? idx)}
                  className="px-2 py-1.5 rounded-[var(--cel-r-control)] border font-mono text-[10.5px] flex items-center justify-between"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-hairline)",
                    color: "var(--cel-text-2)",
                  }}
                >
                  <span>#{String(cy.cycle_id ?? idx + 1)} · {String(cy.trigger || "manual")}</span>
                  <span style={{ color: "var(--cel-state-ok)" }}>{String(cy.status || "ok")}</span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </aside>
  );
}
