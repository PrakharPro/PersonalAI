import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Columns2,
  Crown,
  Download,
  ExternalLink,
  Filter,
  Flame,
  LayoutGrid,
  MessageSquare,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Scale,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
  User,
  X,
  XCircle,
} from "lucide-react";
import { api } from "../../../api";
import { useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type {
  LiveConclaveState,
  MeetingIntervention,
  MeetingRecord,
  MeetingRsvp,
  MeetingTurn,
} from "../../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  OrbitalBeacon,
  PhaseTelemetryRibbon,
  sanitizeCelestiaDisplayText,
  StatusChip,
  StreamingSurface,
  type CelestiaTone,
} from "../CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type CelestiaModuleSlotProps } from "../types";
import {
  dramaKindLabel,
  hasVisibleEffects,
  matchesDramaFilter,
  resolveConclaveDrama,
  severityTone,
  tensionMeta,
  type ConclaveDramaFilter,
  type ConclaveInterventionEffects,
  type InterventionWithEffects,
} from "./conclaveDrama";
import {
  buildConclaveOpinionHeatmap,
  buildConclaveVoteMatrix,
  CONCLAVE_STATUS_FILTERS,
  FACTION_BLOC_META,
  filterVoteMatrixRows,
  getOpinionHeatTileStyle,
  MATRIX_MEMBER_IDS,
  OPINION_STANCE_FILTERS,
  OPINION_STATUS_FILTERS,
  VOTE_POSITION_META,
  type ConclaveOpinionHeatmapModel,
  type ConclaveStatusFilter,
  type FactionBloc,
  type OpinionStanceFilter,
  type OpinionVoteStatusFilter,
  type ShadeOpinionHeatmapEntry,
  type VoteMatrixCell,
  type VoteMatrixModel,
  type VoteMatrixRow,
} from "./conclaveVoteMatrix";

const DRAMA_FILTERS: ReadonlyArray<{ id: ConclaveDramaFilter; label: string }> = [
  { id: "all", label: "All" },
  { id: "snubs", label: "Snubs" },
  { id: "clashes", label: "Clashes" },
  { id: "interventions", label: "Interventions" },
  { id: "accords", label: "Accords" },
];

function EffectPills({
  effects,
  compact = false,
}: {
  effects?: Partial<ConclaveInterventionEffects> | null;
  compact?: boolean;
}) {
  if (!hasVisibleEffects(effects) || !effects) return null;
  const bondDeltas = Array.isArray(effects.bond_deltas) ? effects.bond_deltas : [];
  const psycheEntries = Object.entries(effects.psyche_deltas || {});
  const statusChanged =
    Boolean(effects.target_status_before) &&
    Boolean(effects.target_status_after) &&
    effects.target_status_before !== effects.target_status_after;
  const accordChanged =
    Boolean(effects.accord_status_after) &&
    effects.accord_status_before !== effects.accord_status_after;
  const pad = compact ? "px-1.5 py-[1px] text-[10px]" : "px-2 py-0.5 text-[10.5px]";

  return (
    <div className="flex flex-wrap items-center gap-1 pt-1">
      {effects.edict_id && (
        <span
          className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono ${pad}`}
          style={{
            backgroundColor: "var(--cel-gold-soft)",
            borderColor: "var(--cel-gold-line)",
            color: "var(--cel-gold)",
          }}
        >
          Edict {effects.edict_id}
        </span>
      )}
      {statusChanged && (
        <span
          className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono ${pad}`}
          style={{
            backgroundColor: "var(--cel-state-warn-soft)",
            borderColor: "var(--cel-state-warn-line)",
            color: "var(--cel-state-warn)",
          }}
        >
          Status: {effects.target_status_before}
          <ArrowRight className="w-2.5 h-2.5" />
          {effects.target_status_after}
        </span>
      )}
      {accordChanged && (
        <span
          className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono ${pad}`}
          style={{
            backgroundColor:
              effects.accord_status_after === "vetoed"
                ? "var(--cel-state-err-soft)"
                : effects.accord_status_after === "approved"
                ? "var(--cel-state-ok-soft)"
                : "var(--cel-gold-soft)",
            borderColor:
              effects.accord_status_after === "vetoed"
                ? "var(--cel-state-err-line)"
                : effects.accord_status_after === "approved"
                ? "var(--cel-state-ok-line)"
                : "var(--cel-gold-line)",
            color:
              effects.accord_status_after === "vetoed"
                ? "var(--cel-state-err)"
                : effects.accord_status_after === "approved"
                ? "var(--cel-state-ok)"
                : "var(--cel-gold)",
          }}
        >
          Accord: {effects.accord_status_before || "none"}
          <ArrowRight className="w-2.5 h-2.5" />
          {effects.accord_status_after}
        </span>
      )}
      {effects.accord_rewritten && (
        <span
          className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono ${pad}`}
          style={{
            backgroundColor: "var(--cel-cyan-soft)",
            borderColor: "var(--cel-cyan-line)",
            color: "var(--cel-cyan)",
          }}
        >
          Accord rewritten
        </span>
      )}
      {bondDeltas.map((b, i) => {
        const neg = Number(b.delta || 0) < 0;
        const pos = Number(b.delta || 0) > 0;
        return (
          <span
            key={`bd-${i}`}
            title={b.reason ? `Reason: ${b.reason}` : undefined}
            className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono tabular-nums ${pad}`}
            style={{
              backgroundColor: neg
                ? "var(--cel-state-err-soft)"
                : pos
                ? "var(--cel-state-ok-soft)"
                : "var(--cel-void)",
              borderColor: neg
                ? "var(--cel-state-err-line)"
                : pos
                ? "var(--cel-state-ok-line)"
                : "var(--cel-hairline)",
              color: neg
                ? "var(--cel-state-err)"
                : pos
                ? "var(--cel-state-ok)"
                : "var(--cel-text-2)",
            }}
          >
            <EntitySigil entityId={b.from_id} size={10} />
            <span>{resolveEntityVisual(b.from_id).shortName}</span>
            <ArrowRight className="w-2.5 h-2.5 opacity-70" />
            <EntitySigil entityId={b.to_id} size={10} />
            <span>{resolveEntityVisual(b.to_id).shortName}</span>
            <strong>{b.delta > 0 ? `+${b.delta}` : b.delta}</strong>
          </span>
        );
      })}
      {psycheEntries.flatMap(([sid, metrics]) =>
        Object.entries(metrics || {}).map(([k, v]) => {
          const isBad = k === "resentment" ? v > 0 : v < 0;
          const isGood = k === "resentment" ? v < 0 : v > 0;
          return (
            <span
              key={`ps-${sid}-${k}`}
              className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border font-mono tabular-nums ${pad}`}
              style={{
                backgroundColor: isBad
                  ? "var(--cel-state-err-soft)"
                  : isGood
                  ? "var(--cel-state-ok-soft)"
                  : "var(--cel-void)",
                borderColor: isBad
                  ? "var(--cel-state-err-line)"
                  : isGood
                  ? "var(--cel-state-ok-line)"
                  : "var(--cel-hairline)",
                color: isBad
                  ? "var(--cel-state-err)"
                  : isGood
                  ? "var(--cel-state-ok)"
                  : "var(--cel-text-2)",
              }}
            >
              <EntitySigil entityId={sid} size={10} />
              <span>
                {resolveEntityVisual(sid).shortName} {k.replace("_score", "")}
              </span>
              <strong>{v > 0 ? `+${v}` : v}</strong>
            </span>
          );
        })
      )}
      {!compact &&
        effects.fruit_summary &&
        bondDeltas.length === 0 &&
        psycheEntries.length === 0 && (
          <span
            className={`inline-flex items-center gap-1 rounded-[var(--cel-r-chip)] border ${pad}`}
            style={{
              backgroundColor: "var(--cel-void)",
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-2)",
            }}
          >
            {effects.fruit_summary}
          </span>
        )}
    </div>
  );
}

type ViewTab = "all" | "conclaves" | "sovereign" | "matrix" | "chronicle";
type ConveneMode = "private" | "supervised" | "audience";

const MATRIX_TONE_STYLES: Record<CelestiaTone, { bg: string; line: string; fg: string }> = {
  ok: {
    bg: "var(--cel-state-ok-soft)",
    line: "var(--cel-state-ok-line)",
    fg: "var(--cel-state-ok)",
  },
  err: {
    bg: "var(--cel-state-err-soft)",
    line: "var(--cel-state-err-line)",
    fg: "var(--cel-state-err)",
  },
  warn: {
    bg: "var(--cel-state-warn-soft)",
    line: "var(--cel-state-warn-line)",
    fg: "var(--cel-state-warn)",
  },
  cyan: {
    bg: "var(--cel-cyan-soft)",
    line: "var(--cel-cyan-line)",
    fg: "var(--cel-cyan)",
  },
  iris: {
    bg: "var(--cel-iris-soft)",
    line: "var(--cel-iris-line)",
    fg: "var(--cel-iris)",
  },
  gold: {
    bg: "var(--cel-gold-soft)",
    line: "var(--cel-gold-line)",
    fg: "var(--cel-gold)",
  },
  autonomy: {
    bg: "var(--cel-state-autonomy-soft)",
    line: "var(--cel-state-autonomy-line)",
    fg: "var(--cel-state-autonomy)",
  },
  neutral: {
    bg: "var(--cel-void)",
    line: "var(--cel-hairline)",
    fg: "var(--cel-text-3)",
  },
};

function VoteMatrixGrid({
  model,
  statusFilter,
  onStatusFilterChange,
  lastSyncedAt,
  loading,
  onSync,
  onInspectRow,
  onInspectShade,
  onOpenChamber,
}: {
  model: VoteMatrixModel;
  statusFilter: ConclaveStatusFilter;
  onStatusFilterChange: (next: ConclaveStatusFilter) => void;
  lastSyncedAt: string;
  loading: boolean;
  onSync: () => void;
  onInspectRow: (row: VoteMatrixRow) => void;
  onInspectShade: (conclaveId: string, shadeId: string) => void;
  onOpenChamber: (conclaveId: string) => void;
}) {
  const filteredRows = useMemo(
    () => filterVoteMatrixRows(model.rows, statusFilter),
    [model.rows, statusFilter]
  );

  const renderVoteChip = (row: VoteMatrixRow, cell: VoteMatrixCell) => {
    if (cell.position === "uninvolved") {
      return (
        <span
          className="inline-flex items-center justify-center min-w-[44px] text-[11px] font-mono"
          style={{ color: "var(--cel-text-3)" }}
          title={cell.reason}
        >
          —
        </span>
      );
    }
    const st = MATRIX_TONE_STYLES[cell.tone] || MATRIX_TONE_STYLES.neutral;
    return (
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          onInspectShade(row.conclaveId, cell.shadeId);
        }}
        title={`${model.factions[cell.shadeId].shortName} · ${cell.label} (${cell.reason})`}
        aria-label={`${model.factions[cell.shadeId].shortName} voted ${cell.label} on ${row.topic}`}
        className="inline-flex items-center justify-center gap-1 min-w-[56px] px-2 py-0.5 rounded-[var(--cel-r-chip)] border font-mono text-[10px] font-semibold tracking-[0.04em] transition hover:brightness-110"
        style={{
          backgroundColor: st.bg,
          borderColor: st.line,
          color: st.fg,
        }}
      >
        {cell.isSpeaking && (
          <span
            className="w-1.5 h-1.5 rounded-full animate-pulse shrink-0"
            style={{ backgroundColor: "var(--cel-cyan)" }}
          />
        )}
        <span>{cell.label}</span>
      </button>
    );
  };

  return (
    <div className="cel-panel flex-1 min-h-0 flex flex-col overflow-hidden">
      <div className="cel-coord-bar shrink-0">
        <span>
          LIVE VOTE MATRIX · {filteredRows.length}/{model.rows.length} CONCLAVES
        </span>
        <div className="flex items-center gap-2">
          {model.statusCounts.active > 0 ? (
            <span
              className="inline-flex items-center gap-1 font-mono"
              style={{ color: "var(--cel-cyan)" }}
            >
              <OrbitalBeacon phase="meeting_round" size={14} />
              {model.statusCounts.active} LIVE
            </span>
          ) : (
            <span style={{ color: "var(--cel-state-ok)" }}>WS LIVE SYNC</span>
          )}
          <span className="hidden sm:inline tabular-nums">SYNCED {lastSyncedAt}</span>
          <button
            type="button"
            onClick={onSync}
            className="cel-btn px-2 py-0.5 text-[10px]"
            aria-label="Sync vote matrix"
          >
            <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin" : ""}`} />
            Sync
          </button>
        </div>
      </div>

      {/* Filter Pills + Faction Alignment & Vote Legend */}
      <div
        className="px-3 py-2 border-b flex flex-wrap items-center justify-between gap-2 shrink-0"
        style={{
          borderColor: "var(--cel-hairline)",
          backgroundColor: "var(--cel-deck)",
        }}
      >
        <div
          role="group"
          aria-label="Filter conclaves by status"
          className="flex flex-wrap items-center gap-1"
        >
          {CONCLAVE_STATUS_FILTERS.map((f) => {
            const active = statusFilter === f.id;
            const count = model.statusCounts[f.id];
            return (
              <button
                key={f.id}
                type="button"
                aria-pressed={active}
                onClick={() => onStatusFilterChange(f.id)}
                className={`cel-btn px-2.5 py-1 text-[11px] ${
                  active ? "cel-btn-gold font-semibold" : ""
                }`}
              >
                <span>{f.label}</span>
                <span className="font-mono text-[10px] tabular-nums opacity-80">
                  {count}
                </span>
              </button>
            );
          })}
        </div>

        <div
          aria-label="Faction alignment and vote legend"
          className="flex flex-wrap items-center gap-1.5"
        >
          <span className="cel-telemetry mr-0.5">Votes:</span>
          {(["for", "against", "abstain"] as const).map((pos) => (
            <StatusChip
              key={pos}
              label={VOTE_POSITION_META[pos].label}
              tone={VOTE_POSITION_META[pos].tone}
              size="sm"
            />
          ))}
          <span
            className="mx-1 h-3 w-px"
            style={{ backgroundColor: "var(--cel-hairline-strong)" }}
          />
          <span className="cel-telemetry mr-0.5">Factions:</span>
          {(["loyalist", "swing", "opposition", "advisory"] as FactionBloc[]).map(
            (bloc) => {
              const meta = FACTION_BLOC_META[bloc];
              return (
                <StatusChip
                  key={bloc}
                  label={`${meta.label} ${model.factionCounts[bloc]}`}
                  tone={meta.tone}
                  dot
                  size="sm"
                  title={meta.description}
                />
              );
            }
          )}
        </div>
      </div>

      {/* Matrix Table */}
      <div className="flex-1 min-h-0 overflow-auto">
        {filteredRows.length === 0 ? (
          <div
            className="py-16 px-4 text-center space-y-2.5 text-[12px]"
            style={{ color: "var(--cel-text-3)" }}
          >
            <div>
              No conclaves match the <strong>{statusFilter}</strong> status filter.
            </div>
            {statusFilter !== "all" && (
              <button
                type="button"
                onClick={() => onStatusFilterChange("all")}
                className="cel-btn cel-btn-gold px-3 py-1 text-[11px]"
              >
                Show All Statuses
              </button>
            )}
          </div>
        ) : (
          <table
            role="grid"
            aria-label="Conclave Live Vote Matrix Grid"
            className="w-full min-w-[920px] border-collapse text-left"
          >
            <thead
              className="sticky top-0 z-10"
              style={{
                backgroundColor: "var(--cel-surface)",
                borderBottom: "1px solid var(--cel-hairline-strong)",
              }}
            >
              <tr>
                <th className="cel-telemetry px-3 py-2 text-left w-[240px]">Conclave</th>
                <th className="cel-telemetry px-2 py-2 text-center w-[92px]">Status</th>
                {MATRIX_MEMBER_IDS.map((sid) => {
                  const fac = model.factions[sid];
                  return (
                    <th key={sid} className="px-1.5 py-2 text-center w-[92px]">
                      <button
                        type="button"
                        onClick={() => onInspectShade(filteredRows[0]?.conclaveId || "", sid)}
                        title={`Inspect ${fac.shortName} (${fac.label})`}
                        className="inline-flex flex-col items-center gap-0.5 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] transition hover:bg-[var(--cel-hover)]"
                      >
                        <div className="inline-flex items-center gap-1">
                          <EntityMedallion entityId={sid} size="xs" variant="orbital" />
                          <span
                            className="text-[11px] font-semibold"
                            style={{ color: "var(--cel-text-1)" }}
                          >
                            {fac.shortName}
                          </span>
                        </div>
                        <StatusChip label={fac.shortLabel} tone={fac.tone} size="sm" />
                      </button>
                    </th>
                  );
                })}
                <th className="cel-telemetry px-2.5 py-2 text-left w-[156px]">
                  Faction Alignment
                </th>
                <th className="cel-telemetry px-3 py-2 text-right w-[136px]">Detail</th>
              </tr>
            </thead>
            <tbody>
              {filteredRows.map((row) => {
                const mm = modeMeta(row.mode, row.trigger);
                const statusChip =
                  row.statusBucket === "active"
                    ? { label: "Active", tone: "cyan" as CelestiaTone, pulse: true }
                    : row.statusBucket === "pending"
                    ? { label: "Pending", tone: "warn" as CelestiaTone, pulse: false }
                    : row.accordStatus === "vetoed"
                    ? { label: "Closed", tone: "err" as CelestiaTone, pulse: false }
                    : row.accordStatus === "approved"
                    ? { label: "Closed", tone: "ok" as CelestiaTone, pulse: false }
                    : { label: "Closed", tone: "neutral" as CelestiaTone, pulse: false };

                return (
                  <tr
                    key={row.conclaveId}
                    tabIndex={0}
                    onClick={() => onInspectRow(row)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        onInspectRow(row);
                      }
                    }}
                    className="border-b transition cursor-pointer hover:bg-[var(--cel-hover)] focus:outline-none focus:bg-[var(--cel-hover)]"
                    style={{
                      borderColor: "var(--cel-hairline)",
                      backgroundColor: row.isLive ? "var(--cel-cyan-soft)" : undefined,
                    }}
                  >
                    <td className="px-3 py-2.5 align-middle">
                      <div className="space-y-1 min-w-0 max-w-[230px]">
                        <div
                          className="text-[12px] font-medium truncate"
                          style={{ color: "var(--cel-text-1)" }}
                          title={row.topic}
                        >
                          {row.topic}
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <StatusChip label={mm.label} tone={mm.tone} size="sm" />
                          <span
                            className="font-mono text-[10px] tabular-nums"
                            style={{ color: "var(--cel-text-3)" }}
                          >
                            R{row.activeRound}/{row.maxRounds} · {row.turnCount}t
                          </span>
                          <span
                            className="font-mono text-[10px] tabular-nums"
                            style={{ color: "var(--cel-text-2)" }}
                          >
                            {row.tally.forCount}F·{row.tally.againstCount}A·{row.tally.abstainCount}Ab
                          </span>
                        </div>
                      </div>
                    </td>

                    <td className="px-2 py-2.5 text-center align-middle">
                      <StatusChip
                        label={statusChip.label}
                        tone={statusChip.tone}
                        dot
                        pulse={statusChip.pulse}
                        size="sm"
                      />
                    </td>

                    {MATRIX_MEMBER_IDS.map((sid) => (
                      <td key={sid} className="px-1.5 py-2.5 text-center align-middle">
                        {renderVoteChip(row, row.cells[sid])}
                      </td>
                    ))}

                    <td className="px-2.5 py-2.5 align-middle">
                      <div className="flex flex-col items-start gap-1">
                        <StatusChip
                          label={row.alignment.label}
                          tone={row.alignment.tone}
                          dot
                          size="sm"
                        />
                        <StatusChip
                          label={row.alignmentShift.label}
                          tone={row.alignmentShift.tone}
                          size="sm"
                        />
                      </div>
                    </td>

                    <td className="px-3 py-2.5 align-middle">
                      <div className="flex items-center justify-end gap-1">
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onInspectRow(row);
                          }}
                          className="cel-btn cel-btn-gold px-2 py-1 text-[10.5px]"
                        >
                          <ExternalLink className="w-3 h-3" />
                          View Detail
                        </button>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenChamber(row.conclaveId);
                          }}
                          title="Open transcript chamber"
                          aria-label={`Open chamber for ${row.topic}`}
                          className="cel-btn p-1"
                        >
                          <MessageSquare className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

const OPINION_STANCE_DOT_COLOR: Record<Exclude<OpinionStanceFilter, "all">, string> = {
  for: "var(--cel-state-ok)",
  against: "var(--cel-state-err)",
  abstain: "var(--cel-state-warn)",
};

function ConclaveOpinionHeatmap({
  heatmap,
  statusFilter,
  stanceFilter,
  collapsed,
  onToggleCollapsed,
  onStatusFilterChange,
  onStanceFilterChange,
  onInspectShade,
}: {
  heatmap: ConclaveOpinionHeatmapModel;
  statusFilter: OpinionVoteStatusFilter;
  stanceFilter: OpinionStanceFilter;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  onStatusFilterChange: (next: OpinionVoteStatusFilter) => void;
  onStanceFilterChange: (next: OpinionStanceFilter) => void;
  onInspectShade: (conclaveId: string | null, shadeId: string) => void;
}) {
  const agg = heatmap.aggregateBars;

  const renderShadeTile = (entry: ShadeOpinionHeatmapEntry) => {
    const tileStyle = getOpinionHeatTileStyle(entry.currentStance, entry.heatIntensity);
    const pulseBar = entry.hasLiveVote || entry.isSpeaking;
    const momentumLabel =
      entry.participatingCount === 0
        ? "0"
        : entry.momentumScore > 0
        ? `+${entry.momentumScore}`
        : `${entry.momentumScore}`;

    return (
      <button
        key={entry.shadeId}
        type="button"
        onClick={() => onInspectShade(entry.latestConclaveId, entry.shadeId)}
        title={`${entry.shortName} · ${entry.currentStanceLabel} (${entry.currentReason}) · ${entry.forCount}F / ${entry.againstCount}A / ${entry.abstainCount}Ab`}
        aria-label={`${entry.shortName} stance ${entry.currentStanceLabel}, ${entry.bars.forPct}% for, ${entry.bars.againstPct}% against, ${entry.bars.abstainPct}% abstain`}
        className="w-full text-left rounded-[var(--cel-r-control)] border px-2 py-1.5 flex flex-col gap-1.5 transition hover:brightness-110"
        style={{
          backgroundColor: tileStyle.backgroundColor,
          borderColor: tileStyle.borderColor,
        }}
      >
        <div className="flex items-center justify-between gap-1.5 min-w-0">
          <div className="flex items-center gap-1.5 min-w-0">
            <EntityMedallion
              entityId={entry.shadeId}
              size="xs"
              variant="orbital"
              working={entry.isSpeaking}
            />
            <span
              className="text-[11px] font-semibold truncate"
              style={{ color: "var(--cel-text-1)" }}
            >
              {entry.shortName}
            </span>
          </div>
          <StatusChip
            label={entry.currentStance === "uninvolved" ? "—" : entry.currentStanceLabel}
            tone={entry.currentTone}
            dot={entry.currentStance !== "uninvolved"}
            pulse={pulseBar}
            size="sm"
          />
        </div>

        {/* Animated live polling bar */}
        <div
          className={`h-2 w-full rounded-full overflow-hidden flex ${
            pulseBar ? "cel-beacon-pulse" : ""
          }`}
          style={{ backgroundColor: "var(--cel-void)" }}
          aria-hidden="true"
        >
          {entry.bars.total > 0 && (
            <>
              {entry.bars.forPct > 0 && (
                <div
                  className="h-full transition-all duration-300 ease-out"
                  style={{
                    width: `${entry.bars.forPct}%`,
                    backgroundColor: "var(--cel-state-ok)",
                  }}
                />
              )}
              {entry.bars.againstPct > 0 && (
                <div
                  className="h-full transition-all duration-300 ease-out"
                  style={{
                    width: `${entry.bars.againstPct}%`,
                    backgroundColor: "var(--cel-state-err)",
                  }}
                />
              )}
              {entry.bars.abstainPct > 0 && (
                <div
                  className="h-full transition-all duration-300 ease-out"
                  style={{
                    width: `${entry.bars.abstainPct}%`,
                    backgroundColor: "var(--cel-state-warn)",
                  }}
                />
              )}
            </>
          )}
        </div>

        {/* Bottom micro-telemetry row */}
        <div className="flex items-center justify-between gap-1 text-[10px] font-mono tabular-nums">
          <span style={{ color: "var(--cel-text-2)" }}>
            {entry.bars.total > 0
              ? `${entry.bars.forPct}%F · ${entry.bars.againstPct}%A`
              : "Idle"}
          </span>
          <div className="flex items-center gap-0.5 shrink-0">
            {entry.recentCells.slice(0, 4).map((rc, idx) => {
              const segColor =
                rc.position === "for"
                  ? "var(--cel-state-ok)"
                  : rc.position === "against"
                  ? "var(--cel-state-err)"
                  : rc.position === "abstain"
                  ? "var(--cel-state-warn)"
                  : "var(--cel-hairline-strong)";
              return (
                <span
                  key={`${rc.conclaveId}-${idx}`}
                  title={`${rc.topic}: ${rc.position}`}
                  className="w-1.5 h-1.5 rounded-[1px]"
                  style={{ backgroundColor: segColor }}
                />
              );
            })}
            <span
              className="ml-1 font-semibold"
              style={{
                color:
                  entry.momentumScore > 0
                    ? "var(--cel-state-ok)"
                    : entry.momentumScore < 0
                    ? "var(--cel-state-err)"
                    : "var(--cel-text-3)",
              }}
            >
              {momentumLabel}
            </span>
          </div>
        </div>
      </button>
    );
  };

  return (
    <section
      role="region"
      aria-label="Conclave Live Opinion Heatmap"
      className="cel-panel shrink-0 overflow-hidden"
    >
      <div className="cel-coord-bar">
        <div className="flex items-center gap-2 min-w-0">
          <Activity className="w-3 h-3 shrink-0" style={{ color: "var(--cel-gold)" }} />
          <span className="truncate">
            LIVE OPINION HEATMAP · {heatmap.matchedConclaves}/{heatmap.totalConclaves} CONCLAVES
          </span>
          {heatmap.activeConclavesCount > 0 && (
            <span
              className="inline-flex items-center gap-1 shrink-0"
              style={{ color: "var(--cel-cyan)" }}
            >
              <OrbitalBeacon phase="meeting_round" size={14} />
              {heatmap.activeConclavesCount} LIVE
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <div
            className="hidden sm:flex items-center gap-1.5"
            aria-label="Aggregate opinion polling bar"
          >
            <div
              className="w-24 h-1.5 rounded-full overflow-hidden flex"
              style={{ backgroundColor: "var(--cel-void)" }}
            >
              {agg.total > 0 && (
                <>
                  {agg.forPct > 0 && (
                    <div
                      className="h-full transition-all duration-300 ease-out"
                      style={{
                        width: `${agg.forPct}%`,
                        backgroundColor: "var(--cel-state-ok)",
                      }}
                    />
                  )}
                  {agg.againstPct > 0 && (
                    <div
                      className="h-full transition-all duration-300 ease-out"
                      style={{
                        width: `${agg.againstPct}%`,
                        backgroundColor: "var(--cel-state-err)",
                      }}
                    />
                  )}
                  {agg.abstainPct > 0 && (
                    <div
                      className="h-full transition-all duration-300 ease-out"
                      style={{
                        width: `${agg.abstainPct}%`,
                        backgroundColor: "var(--cel-state-warn)",
                      }}
                    />
                  )}
                </>
              )}
            </div>
            <span className="tabular-nums" style={{ color: "var(--cel-text-2)" }}>
              {agg.forPct}%F · {agg.againstPct}%A · {agg.abstainPct}%Ab
            </span>
          </div>

          <button
            type="button"
            onClick={onToggleCollapsed}
            aria-expanded={!collapsed}
            aria-label={collapsed ? "Expand opinion heatmap" : "Collapse opinion heatmap"}
            className="cel-btn px-1.5 py-0.5 text-[10px]"
          >
            {collapsed ? (
              <ChevronDown className="w-3 h-3" />
            ) : (
              <ChevronUp className="w-3 h-3" />
            )}
          </button>
        </div>
      </div>

      {!collapsed && (
        <>
          <div
            className="px-3 py-1.5 border-b flex flex-wrap items-center justify-between gap-2"
            style={{
              borderColor: "var(--cel-hairline)",
              backgroundColor: "var(--cel-deck)",
            }}
          >
            <div
              role="group"
              aria-label="Filter opinion heatmap by status"
              className="flex flex-wrap items-center gap-1"
            >
              {OPINION_STATUS_FILTERS.map((f) => {
                const active = statusFilter === f.id;
                return (
                  <button
                    key={f.id}
                    type="button"
                    aria-pressed={active}
                    onClick={() => onStatusFilterChange(f.id)}
                    className={`cel-btn px-2 py-0.5 text-[10.5px] ${
                      active ? "cel-btn-gold font-semibold" : ""
                    }`}
                  >
                    <span>{f.label}</span>
                    <span className="font-mono text-[10px] tabular-nums opacity-80">
                      {heatmap.statusCounts[f.id]}
                    </span>
                  </button>
                );
              })}
            </div>

            <div
              role="group"
              aria-label="Filter opinion heatmap by stance"
              className="flex flex-wrap items-center gap-1"
            >
              {OPINION_STANCE_FILTERS.map((f) => {
                const active = stanceFilter === f.id;
                const dotColor = f.id === "all" ? null : OPINION_STANCE_DOT_COLOR[f.id];
                return (
                  <button
                    key={f.id}
                    type="button"
                    aria-pressed={active}
                    onClick={() => onStanceFilterChange(f.id)}
                    className={`cel-btn px-2 py-0.5 text-[10.5px] ${
                      active ? "cel-btn-cyan font-semibold" : ""
                    }`}
                  >
                    {dotColor && (
                      <span
                        aria-hidden="true"
                        className="w-1.5 h-1.5 rounded-full shrink-0"
                        style={{ backgroundColor: dotColor }}
                      />
                    )}
                    <span>{f.label}</span>
                    <span className="font-mono text-[10px] tabular-nums opacity-80">
                      {heatmap.stanceCounts[f.id]}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <div
            data-testid="conclave-opinion-heatmap-grid"
            className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-1.5 p-2"
          >
            {heatmap.visibleShades.length === 0 ? (
              <div
                className="col-span-full py-3 px-3 flex flex-wrap items-center justify-center gap-2 text-[11.5px]"
                style={{ color: "var(--cel-text-3)" }}
              >
                <span>
                  No shades match <strong>{stanceFilter}</strong> stance under{" "}
                  <strong>{statusFilter}</strong> votes.
                </span>
                <button
                  type="button"
                  onClick={() => {
                    onStatusFilterChange("all");
                    onStanceFilterChange("all");
                  }}
                  className="cel-btn cel-btn-gold px-2.5 py-0.5 text-[10.5px]"
                >
                  Reset Filters
                </button>
              </div>
            ) : (
              heatmap.visibleShades.map(renderShadeTile)
            )}
          </div>
        </>
      )}
    </section>
  );
}

type StreamEntry =
  | { kind: "turn"; ts: string; seq: number; data: MeetingTurn }
  | { kind: "intervention"; ts: string; seq: number; data: MeetingIntervention };

const NON_DEFAULT_STANCES: Record<string, { label: string; tone: CelestiaTone }> = {
  negotiate: { label: "Negotiating", tone: "warn" },
  reluctant: { label: "Reluctant", tone: "warn" },
  refuse: { label: "Refused", tone: "err" },
  rebel: { label: "Rebelled", tone: "err" },
  appeal: { label: "Appealing", tone: "iris" },
  sovereign: { label: "Sovereign", tone: "gold" },
  decree: { label: "Primordial Decree", tone: "cyan" },
};

function modeMeta(mode: string, trigger?: string): { label: string; tone: CelestiaTone } {
  if (mode === "sovereign_audience") return { label: "Audience", tone: "gold" };
  if (mode === "council_of_shades") return { label: "Council", tone: "gold" };
  if (mode === "supervised_conclave") return { label: "Supervised", tone: "cyan" };
  if (String(trigger || "").startsWith("auto:")) return { label: "Auto Private", tone: "iris" };
  return { label: "Private", tone: "autonomy" };
}

function accordChip(
  accord: MeetingRecord["accord"],
  callerId: string
): { label: string; tone: CelestiaTone } | null {
  if (!accord) return null;
  if (accord.approval_status === "vetoed") {
    return { label: "Vetoed", tone: "err" };
  }
  if (accord.approved) {
    const by = accord.approved_by || accord.approver_id || "heavenly_principles";
    const byName = by === "heavenly_principles" ? "Throne" : resolveEntityVisual(by).shortName;
    return {
      label: by === "heavenly_principles" ? "Ratified · Throne" : `Approved · ${byName}`,
      tone: "ok",
    };
  }
  const owner =
    accord.approval_authority === "initiator_shade"
      ? resolveEntityVisual(callerId).shortName
      : "Throne";
  return { label: `Pending · ${owner}`, tone: "warn" };
}

interface UnifiedSessionView {
  id: string;
  mode: string;
  trigger?: string;
  topic: string;
  callerId: string;
  inviteeIds: string[];
  attendees: string[];
  supervised: boolean;
  status: string;
  rsvps: Record<string, MeetingRsvp>;
  turns: MeetingTurn[];
  interventions: MeetingIntervention[];
  accord?: MeetingRecord["accord"] | null;
  isLive: boolean;
  live?: LiveConclaveState;
  record?: MeetingRecord;
}

function mergeSessionView(
  record?: MeetingRecord | null,
  live?: LiveConclaveState | null
): UnifiedSessionView | null {
  if (!record && !live) return null;
  if (live) {
    const liveActive = live.status === "inviting" || live.status === "streaming";
    const recTurns = Array.isArray(record?.transcript) ? record.transcript : [];
    const liveTurns = Array.isArray(live.turns) ? live.turns : [];
    // Merge turns atomically by turn_seq (falling back to round+speaker+text)
    const mergedTurns: MeetingTurn[] = [];
    const seenSeq = new Set<number>();
    const seenKey = new Set<string>();
    const pushTurn = (t: MeetingTurn) => {
      if (typeof t.turn_seq === "number") {
        if (seenSeq.has(t.turn_seq)) {
          const idx = mergedTurns.findIndex((x) => x.turn_seq === t.turn_seq);
          if (idx >= 0) mergedTurns[idx] = { ...mergedTurns[idx], ...t };
          return;
        }
        seenSeq.add(t.turn_seq);
        mergedTurns.push(t);
        return;
      }
      const key = `${t.round}|${t.speaker_id}|${t.text}`;
      if (seenKey.has(key)) return;
      seenKey.add(key);
      mergedTurns.push(t);
    };
    recTurns.forEach(pushTurn);
    liveTurns.forEach(pushTurn);
    mergedTurns.sort((a, b) => {
      if (typeof a.turn_seq === "number" && typeof b.turn_seq === "number") {
        return a.turn_seq - b.turn_seq;
      }
      return 0;
    });

    const interventions =
      live.interventions.length >= (record?.interventions?.length ?? 0)
        ? live.interventions
        : record?.interventions || [];
    const rsvps =
      Object.keys(live.rsvps || {}).length > 0 ? live.rsvps : record?.rsvps || {};

    const attendees = Array.from(
      new Set([
        ...(Array.isArray(record?.attendees) ? record.attendees : []),
        ...mergedTurns
          .map((t) => t.speaker_id)
          .filter((id) => Boolean(id) && id !== "user"),
      ])
    );

    return {
      id: live.meetingId,
      mode: live.mode || record?.mode || "unsupervised_conclave",
      trigger: record?.trigger,
      topic: live.topic || record?.topic || "Conclave Session",
      callerId: live.callerId || record?.caller_id || "reason",
      inviteeIds:
        live.inviteeIds.length > 0 ? live.inviteeIds : record?.invitee_ids || [],
      attendees,
      supervised: live.supervised || Boolean(record?.supervised),
      status: liveActive ? live.status : record?.status || live.status,
      rsvps,
      turns: mergedTurns,
      interventions,
      accord: live.accord ?? record?.accord ?? null,
      isLive: liveActive,
      live,
      record: record ?? undefined,
    };
  }
  const rec = record!;
  const attendees = Array.from(
    new Set([
      ...(Array.isArray(rec.attendees) ? rec.attendees : []),
      ...(Array.isArray(rec.transcript)
        ? rec.transcript
            .map((t) => t.speaker_id)
            .filter((id) => Boolean(id) && id !== "user")
        : []),
    ])
  );
  return {
    id: rec.id,
    mode: rec.mode,
    trigger: rec.trigger,
    topic: rec.topic,
    callerId: rec.caller_id,
    inviteeIds: rec.invitee_ids || [],
    attendees,
    supervised: Boolean(rec.supervised),
    status: rec.status,
    rsvps: rec.rsvps || {},
    turns: rec.transcript || [],
    interventions: rec.interventions || [],
    accord: rec.accord ?? null,
    isLive: rec.status === "inviting" || rec.status === "streaming" || rec.status === "in_progress",
    record: rec,
  };
}

export function ConclavesWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const setShadeFilter = useWorkbenchStore((s) => s.setCelestiaShadeFilter);
  const selectedMeetingId = useWorkbenchStore((s) => s.selectedMeetingId);
  const setSelectedMeetingId = useWorkbenchStore((s) => s.setSelectedMeetingId);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);

  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const meetingsLoading = useWorkbenchStore((s) => s.meetingsLoading);
  const chronicleEvents = useWorkbenchStore((s) => s.chronicleEvents);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const autonomyStatus = useWorkbenchStore((s) => s.autonomyStatus);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const celestiaPollingActive = useWorkbenchStore((s) => s.celestiaPollingActive);

  const refreshConclaves = useWorkbenchStore((s) => s.refreshConclaves);
  const refreshChronicle = useWorkbenchStore((s) => s.refreshChronicle);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);
  const loadMeetingDetail = useWorkbenchStore((s) => s.loadMeetingDetail);
  const startConclave = useWorkbenchStore((s) => s.startConclave);
  const startSovereignAudience = useWorkbenchStore((s) => s.startSovereignAudience);
  const interveneMeeting = useWorkbenchStore((s) => s.interveneMeeting);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);

  const activeModal = useCelestiaLayoutStore((s) => s.activeModal);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);
  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);
  const setDetailFocus = useCelestiaLayoutStore((s) => s.setDetailFocus);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);

  const [tab, setTab] = useState<ViewTab>("all");
  const [matrixStatusFilter, setMatrixStatusFilter] = useState<ConclaveStatusFilter>("all");
  const [heatmapStatusFilter, setHeatmapStatusFilter] = useState<OpinionVoteStatusFilter>("all");
  const [heatmapStanceFilter, setHeatmapStanceFilter] = useState<OpinionStanceFilter>("all");
  const [heatmapCollapsed, setHeatmapCollapsed] = useState<boolean>(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<string>(() =>
    new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
  );
  const [search, setSearch] = useState("");
  const [onlyRejected, setOnlyRejected] = useState(false);
  const [onlyInterventions, setOnlyInterventions] = useState(false);
  const [showFilters, setShowFilters] = useState(false);
  const [showRsvps, setShowRsvps] = useState(false);
  const [showOverflow, setShowOverflow] = useState(false);
  const [showReceipt, setShowReceipt] = useState(false);
  const [chamberView, setChamberView] = useState<"transcript" | "drama">("transcript");
  const [dramaFilter, setDramaFilter] = useState<ConclaveDramaFilter>("all");
  const [hydratedDetail, setHydratedDetail] = useState<MeetingRecord | null>(null);

  // Chamber Composer
  const [userTarget, setUserTarget] = useState("");
  const [userMessage, setUserMessage] = useState("");
  const [enforceNow, setEnforceNow] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [accordMsg, setAccordMsg] = useState<string | null>(null);
  const [accordTone, setAccordTone] = useState<CelestiaTone>("gold");
  const [exportNote, setExportNote] = useState<string | null>(null);

  // Convene Modal form state (visibility driven by activeModal.kind === "convene")
  const [conveneMode, setConveneMode] = useState<ConveneMode>("private");
  const [conveneCaller, setConveneCaller] = useState<string>("reason");
  const [conveneInvitees, setConveneInvitees] = useState<string[]>(["space", "time"]);
  const [conveneTopic, setConveneTopic] = useState("");
  const [conveneAutoApprove, setConveneAutoApprove] = useState(true);
  const [conveneShowOpts, setConveneShowOpts] = useState(false);
  const [conveneRounds, setConveneRounds] = useState(2);
  const [convenePurpose, setConvenePurpose] = useState("counsel");
  const [convening, setConvening] = useState(false);

  const conveneOpen = activeModal.kind === "convene";

  const filterRef = useRef<HTMLDivElement>(null);
  const rsvpRef = useRef<HTMLDivElement>(null);
  const overflowRef = useRef<HTMLDivElement>(null);
  const streamEndRef = useRef<HTMLDivElement>(null);
  const streamScrollRef = useRef<HTMLDivElement>(null);
  const stickBottomRef = useRef(true);
  const userPickedMeetingRef = useRef(false);

  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (filterRef.current && !filterRef.current.contains(e.target as Node)) setShowFilters(false);
      if (rsvpRef.current && !rsvpRef.current.contains(e.target as Node)) setShowRsvps(false);
      if (overflowRef.current && !overflowRef.current.contains(e.target as Node)) setShowOverflow(false);
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, []);

  // Load filtered meetings or chronicle
  const loadList = useCallback(
    async (silent = false) => {
      if (tab === "chronicle") {
        await refreshChronicle(
          { limit: 120, shade_id: shadeFilter || undefined },
          silent
        );
      } else {
        await refreshConclaves(
          {
            limit: 60,
            shade_id: shadeFilter || undefined,
            search: search.trim() || undefined,
            has_rejections: onlyRejected || undefined,
            has_interventions: onlyInterventions || undefined,
            mode: tab === "conclaves" ? "unsupervised_conclave" : undefined,
          },
          silent
        );
      }
    },
    [tab, shadeFilter, search, onlyRejected, onlyInterventions, refreshChronicle, refreshConclaves]
  );

  useEffect(() => {
    void loadList(false);
  }, [loadList]);

  useEffect(() => {
    if (celestiaVersion > 0) {
      void loadList(true);
    }
  }, [celestiaVersion, loadList]);

  useEffect(() => {
    setLastSyncedAt(
      new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    );
  }, [celestiaVersion, meetingsCache, liveConclaves]);

  // Build merged session list (live in-flight first, then archived filtered by tab)
  const visibleMeetings = useMemo<UnifiedSessionView[]>(() => {
    const map = new Map<string, UnifiedSessionView>();

    const matchesSearch = (topic: string, callerId: string, inviteeIds: string[]) => {
      const q = search.trim().toLowerCase();
      if (!q) return true;
      return `${topic} ${callerId} ${inviteeIds.join(" ")}`.toLowerCase().includes(q);
    };
    const matchesShade = (callerId: string, inviteeIds: string[]) => {
      if (!shadeFilter) return true;
      return callerId === shadeFilter || inviteeIds.includes(shadeFilter);
    };
    const matchesTab = (mode: string) => {
      if (tab === "conclaves") return mode === "unsupervised_conclave";
      if (tab === "sovereign") return mode !== "unsupervised_conclave";
      return true;
    };

    // Active live conclaves
    for (const lc of Object.values(liveConclaves || {})) {
      const rec = meetingsCache.find((m) => m.id === lc.meetingId) || null;
      const merged = mergeSessionView(rec, lc);
      if (!merged) continue;
      if (!matchesTab(merged.mode)) continue;
      if (!matchesShade(merged.callerId, merged.inviteeIds)) continue;
      if (!matchesSearch(merged.topic, merged.callerId, merged.inviteeIds)) continue;
      if (onlyRejected && !Object.values(merged.rsvps).some((r) => r.decision === "rejected")) {
        continue;
      }
      if (onlyInterventions && merged.interventions.length === 0) continue;
      map.set(merged.id, merged);
    }

    // Archived meetings
    for (const rec of meetingsCache) {
      if (map.has(rec.id)) continue;
      if (!matchesTab(rec.mode)) continue;
      const merged = mergeSessionView(rec, null);
      if (merged) map.set(merged.id, merged);
    }

    const list = Array.from(map.values());
    list.sort((a, b) => {
      if (a.isLive !== b.isLive) return a.isLive ? -1 : 1;
      const tsA = a.record?.ts_start || "";
      const tsB = b.record?.ts_start || "";
      if (tsA && tsB && tsA !== tsB) return tsB.localeCompare(tsA);
      return 0;
    });
    return list;
  }, [liveConclaves, meetingsCache, tab, shadeFilter, search, onlyRejected, onlyInterventions]);

  const voteMatrixModel = useMemo(
    () => buildConclaveVoteMatrix(visibleMeetings, shadesStatus),
    [visibleMeetings, shadesStatus]
  );

  // Keep selectedMeetingId pointing to a valid session; auto-focus live sessions unless user explicitly picked another
  const firstLiveMeeting = useMemo(
    () => visibleMeetings.find((m) => m.isLive) || null,
    [visibleMeetings]
  );

  useEffect(() => {
    if (tab === "chronicle") return;
    if (firstLiveMeeting && !userPickedMeetingRef.current && selectedMeetingId !== firstLiveMeeting.id) {
      setSelectedMeetingId(firstLiveMeeting.id);
      return;
    }
    if (selectedMeetingId) {
      const inLive = Boolean(liveConclaves?.[selectedMeetingId]);
      const inCache = meetingsCache.some((m) => m.id === selectedMeetingId);
      if (inLive || inCache) return;
    }
    if (visibleMeetings.length > 0 && !selectedMeetingId) {
      setSelectedMeetingId(visibleMeetings[0].id);
    }
  }, [tab, firstLiveMeeting, selectedMeetingId, liveConclaves, meetingsCache, visibleMeetings, setSelectedMeetingId]);

  const effectiveMeetingId =
    selectedMeetingId &&
    (liveConclaves?.[selectedMeetingId] || meetingsCache.some((m) => m.id === selectedMeetingId))
      ? selectedMeetingId
      : visibleMeetings[0]?.id || "";

  const opinionHeatmapModel = useMemo(
    () =>
      buildConclaveOpinionHeatmap(voteMatrixModel, {
        statusFilter: heatmapStatusFilter,
        stanceFilter: heatmapStanceFilter,
        focusConclaveId: effectiveMeetingId || null,
      }),
    [voteMatrixModel, heatmapStatusFilter, heatmapStanceFilter, effectiveMeetingId]
  );

  // Fetch full detail if selected meeting isn't fully hydrated yet
  useEffect(() => {
    if (!effectiveMeetingId) {
      setHydratedDetail(null);
      return;
    }
    const cached = meetingsCache.find((m) => m.id === effectiveMeetingId);
    if (cached && Array.isArray(cached.transcript)) {
      setHydratedDetail(cached);
    }
    let cancelled = false;
    void loadMeetingDetail(effectiveMeetingId).then((rec) => {
      if (!cancelled && rec) setHydratedDetail(rec);
    });
    return () => {
      cancelled = true;
    };
  }, [effectiveMeetingId, meetingsCache, loadMeetingDetail]);

  const activeSession = useMemo<UnifiedSessionView | null>(() => {
    if (!effectiveMeetingId) return null;
    const live = liveConclaves?.[effectiveMeetingId] || null;
    const rec =
      meetingsCache.find((m) => m.id === effectiveMeetingId) ||
      (hydratedDetail?.id === effectiveMeetingId ? hydratedDetail : null);
    return mergeSessionView(rec, live);
  }, [effectiveMeetingId, liveConclaves, meetingsCache, hydratedDetail]);

  // Find associated CelestiaRunRecord for live PhaseTelemetryRibbon
  const activeRun = useMemo(() => {
    if (!activeSession) return null;
    if (activeSession.live?.runId && celestiaRuns[activeSession.live.runId]) {
      return celestiaRuns[activeSession.live.runId];
    }
    for (const rid of celestiaRunOrder) {
      const r = celestiaRuns[rid];
      if (r && r.meetingId === activeSession.id) return r;
    }
    return null;
  }, [activeSession, celestiaRuns, celestiaRunOrder]);

  const elapsed = useCelestiaElapsed(activeRun);

  // Atomic deduplication: hide activeTurnDelta if a finalized turn with matching turn_seq already exists
  const liveStreamingTurn = useMemo(() => {
    const live = activeSession?.live;
    if (!live || !activeSession?.isLive) return null;
    if (!live.activeSpeakerId && !live.activeTurnDelta) return null;
    if (
      typeof live.activeTurnSeq === "number" &&
      activeSession.turns.some((t) => t.turn_seq === live.activeTurnSeq)
    ) {
      return null;
    }
    return {
      speakerId: live.activeSpeakerId || activeSession.callerId,
      round: live.activeRound || 1,
      turnSeq: live.activeTurnSeq,
      text: live.activeTurnDelta || "",
    };
  }, [activeSession]);

  const chronologicalStream = useMemo<StreamEntry[]>(() => {
    if (!activeSession) return [];
    const items: StreamEntry[] = [];
    activeSession.turns.forEach((t, i) => {
      items.push({ kind: "turn", ts: t.ts || "", seq: t.turn_seq ?? i, data: t });
    });
    activeSession.interventions.forEach((iv, i) => {
      items.push({ kind: "intervention", ts: iv.ts || "", seq: 10000 + i, data: iv });
    });
    items.sort((a, b) => {
      if (a.ts && b.ts && a.ts !== b.ts) return a.ts.localeCompare(b.ts);
      return a.seq - b.seq;
    });
    return items;
  }, [activeSession]);

  const activeDrama = useMemo(
    () => (activeSession ? resolveConclaveDrama(activeSession) : null),
    [activeSession]
  );

  const filteredDramaEvents = useMemo(() => {
    if (!activeDrama) return [];
    return activeDrama.drama_timeline.filter((ev) => matchesDramaFilter(ev, dramaFilter));
  }, [activeDrama, dramaFilter]);

  // Stick-to-bottom on live token updates
  useEffect(() => {
    if (stickBottomRef.current) {
      streamEndRef.current?.scrollIntoView({ behavior: "auto", block: "end" });
    }
  }, [chronologicalStream.length, liveStreamingTurn?.text]);

  const handleExportMd = async (meetingId: string) => {
    try {
      const res = await api.exportShadeMeeting(meetingId);
      const blob = new Blob([res.markdown], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = res.filename || `${meetingId}.md`;
      a.click();
      URL.revokeObjectURL(url);
      setExportNote(`Exported ${res.filename || `${meetingId}.md`}`);
      window.setTimeout(() => setExportNote(null), 2600);
    } catch {
      setExportNote("Export failed.");
      window.setTimeout(() => setExportNote(null), 2600);
    } finally {
      setShowOverflow(false);
    }
  };

  const handleChamberAction = async (opts: {
    action: string;
    actor: string;
    target_shade_id?: string;
    authority?: string;
    transfer_to?: string;
    statement?: string;
    enforce_now?: boolean;
  }) => {
    if (!activeSession || busyAction) return;
    setBusyAction(true);
    setAccordMsg(null);
    try {
      const res = await interveneMeeting(activeSession.id, opts);
      if (!res.ok) {
        setAccordTone("err");
        setAccordMsg(res.error || "Action blocked.");
        return;
      }
      if (res.meeting) {
        setHydratedDetail(res.meeting);
      }
      if (opts.action === "user_message") {
        setUserMessage("");
        if (res.liveQueued) {
          setAccordTone("cyan");
          setAccordMsg("Injected into live deliberation — all remaining speakers & Throne notified.");
        } else {
          setAccordTone(opts.enforce_now ? "ok" : "cyan");
          setAccordMsg(
            res.fruitSummary || "Chamber responded and rewrote the Accord around your directive."
          );
        }
      } else if (opts.action === "approve_accord" || opts.action === "auto_review_accord") {
        setAccordTone("ok");
        setAccordMsg(
          res.meeting?.accord?.approval_rationale || "Accord reviewed and updated."
        );
      } else if (opts.action === "veto_accord") {
        setAccordTone("err");
        setAccordMsg("Accord vetoed.");
      } else if (opts.action === "hp_arbitrate") {
        setAccordTone("gold");
        setAccordMsg(
          res.liveQueued
            ? "Sovereign arbitration queued into live stream."
            : "The Heavenly Principles ruled."
        );
      }
      await loadList(true);
    } finally {
      setBusyAction(false);
    }
  };

  const handleConveneSubmit = async () => {
    const cleanTopic =
      conveneTopic.trim() || "Align on active workspace priorities & risks";
    const targets = conveneInvitees.filter(
      (s) => conveneMode === "audience" || s !== conveneCaller
    );
    if (targets.length === 0 || convening) return;
    setConvening(true);
    setActiveModal({ kind: "none" });
    setAccordMsg(null);
    try {
      if (conveneMode === "audience") {
        await startSovereignAudience({
          target_shade_ids: targets,
          purpose: convenePurpose,
          agenda: cleanTopic,
          auto_approve: conveneAutoApprove,
        });
      } else {
        await startConclave({
          caller_id: conveneCaller,
          invitee_ids: targets,
          topic: cleanTopic,
          supervised: conveneMode === "supervised",
          max_rounds: conveneRounds,
          auto_approve: conveneAutoApprove,
        });
      }
      setConveneTopic("");
      setTab("all");
      setDetailFocus("module");
    } finally {
      setConvening(false);
    }
  };

  const activeFiltersCount =
    (shadeFilter ? 1 : 0) + (onlyRejected ? 1 : 0) + (onlyInterventions ? 1 : 0);

  const activeRsvps = activeSession ? Object.entries(activeSession.rsvps || {}) : [];
  const rejectedRsvpCount = activeRsvps.filter(([, r]) => r.decision === "rejected").length;
  const isPrivateMeeting = activeSession?.mode === "unsupervised_conclave";
  const accordApproverId =
    activeSession?.accord?.approval_authority === "initiator_shade"
      ? activeSession.callerId
      : "heavenly_principles";
  const accordApproverLabel =
    accordApproverId === "heavenly_principles"
      ? "Throne"
      : resolveEntityVisual(accordApproverId).shortName;

  const autonomyLive =
    autonomyStatus !== null ? Boolean(autonomyStatus.enabled) : null;
  const padCls = density === "compact" ? "p-2.5" : "p-3.5";

  return (
    <div className="flex flex-col h-full min-h-0 gap-2.5 p-3">
      {/* Header Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div
          role="tablist"
          aria-label="Conclave views"
          className="inline-flex items-center gap-0.5 p-0.5 rounded-[var(--cel-r-control)] border"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          {(
            [
              { id: "all", label: "All" },
              { id: "conclaves", label: "Conclaves" },
              { id: "sovereign", label: "Sovereign" },
              { id: "matrix", label: "Vote Matrix" },
              { id: "chronicle", label: "Chronicle" },
            ] as const
          ).map((f) => {
            const active = tab === f.id;
            return (
              <button
                key={f.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setTab(f.id)}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-[var(--cel-r-chip)] text-[11.5px] font-medium transition"
                style={{
                  backgroundColor: active ? "var(--cel-gold-soft)" : "transparent",
                  color: active ? "var(--cel-gold)" : "var(--cel-text-2)",
                  boxShadow: active ? "inset 0 0 0 1px var(--cel-gold-line)" : undefined,
                }}
              >
                {f.id === "matrix" && <LayoutGrid className="w-3 h-3" />}
                <span>{f.label}</span>
                {f.id === "matrix" && voteMatrixModel.statusCounts.active > 0 && (
                  <span
                    className="font-mono text-[9.5px] tabular-nums px-1 rounded"
                    style={{
                      backgroundColor: "var(--cel-cyan-soft)",
                      color: "var(--cel-cyan)",
                    }}
                  >
                    {voteMatrixModel.statusCounts.active}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-1.5 flex-1 justify-end min-w-[220px]">
          <div className="relative flex-1 max-w-[220px]">
            <Search
              className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: "var(--cel-text-3)" }}
            />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search sessions..."
              aria-label="Search conclaves"
              className="cel-input w-full pl-8 pr-2.5 py-1"
            />
          </div>

          <div ref={filterRef} className="relative">
            <button
              type="button"
              onClick={() => setShowFilters((v) => !v)}
              aria-label="Filter meetings"
              aria-expanded={showFilters}
              className={`cel-btn px-2.5 py-1 ${activeFiltersCount > 0 ? "cel-btn-gold" : ""}`}
            >
              <Filter className="w-3.5 h-3.5" />
              {activeFiltersCount > 0 && (
                <span className="font-mono text-[10px] tabular-nums">{activeFiltersCount}</span>
              )}
            </button>
            {showFilters && (
              <div className="cel-glass-overlay absolute right-0 mt-1.5 w-60 p-3 z-30 space-y-3">
                <div className="space-y-1.5">
                  <div className="cel-telemetry">Shade</div>
                  <div className="flex flex-wrap gap-1">
                    <button
                      type="button"
                      onClick={() => setShadeFilter("")}
                      className={`cel-btn px-2 py-0.5 text-[10.5px] ${
                        !shadeFilter ? "cel-btn-gold" : ""
                      }`}
                    >
                      All
                    </button>
                    {CELESTIA_SHADE_IDS.map((sid) => {
                      const active = shadeFilter === sid;
                      return (
                        <button
                          key={sid}
                          type="button"
                          onClick={() => setShadeFilter(active ? "" : sid)}
                          title={resolveEntityVisual(sid).name}
                          className={`cel-btn p-1 ${active ? "cel-btn-gold" : ""}`}
                        >
                          <EntitySigil entityId={sid} size={13} />
                        </button>
                      );
                    })}
                  </div>
                </div>
                <div
                  className="space-y-1.5 pt-2 border-t"
                  style={{ borderColor: "var(--cel-hairline)" }}
                >
                  <label
                    className="flex items-center gap-2 text-[11.5px] cursor-pointer"
                    style={{ color: "var(--cel-text-2)" }}
                  >
                    <input
                      type="checkbox"
                      checked={onlyRejected}
                      onChange={(e) => setOnlyRejected(e.target.checked)}
                    />
                    Rejected invites only
                  </label>
                  <label
                    className="flex items-center gap-2 text-[11.5px] cursor-pointer"
                    style={{ color: "var(--cel-text-2)" }}
                  >
                    <input
                      type="checkbox"
                      checked={onlyInterventions}
                      onChange={(e) => setOnlyInterventions(e.target.checked)}
                    />
                    With rulings / interventions
                  </label>
                </div>
              </div>
            )}
          </div>

          {autonomyLive !== null && (
            <StatusChip
              label={autonomyLive ? "AUTO" : "PAUSED"}
              tone={autonomyLive ? "autonomy" : "neutral"}
              dot
              pulse={autonomyLive}
              size="md"
              className="hidden sm:inline-flex"
              title="Autonomous private conclaves & Sovereign oversight"
            />
          )}

          <button
            type="button"
            onClick={() => void loadList(false)}
            aria-label="Refresh conclaves"
            className="cel-btn p-1.5"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${meetingsLoading ? "animate-spin" : ""}`} />
          </button>

          <button
            type="button"
            onClick={() => setActiveModal({ kind: "convene" })}
            className="cel-btn cel-btn-gold px-3 py-1 font-semibold"
          >
            <Plus className="w-3.5 h-3.5" />
            Convene
          </button>
        </div>
      </div>

      {exportNote && (
        <div
          className="px-3 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-mono shrink-0"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-cyan-line)",
            color: "var(--cel-cyan)",
          }}
        >
          {exportNote}
        </div>
      )}

      {tab !== "chronicle" && firstLiveMeeting && activeSession?.id !== firstLiveMeeting.id && (
        <div
          className="px-3 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2 shrink-0"
          style={{
            backgroundColor: "var(--cel-cyan-soft)",
            borderColor: "var(--cel-cyan-line)",
          }}
        >
          <div className="flex items-center gap-2 min-w-0">
            <OrbitalBeacon phase="meeting_round" size={14} />
            <span className="cel-telemetry shrink-0" style={{ color: "var(--cel-cyan)" }}>
              Live stream active
            </span>
            <span className="text-[11.5px] truncate" style={{ color: "var(--cel-text-1)" }}>
              {firstLiveMeeting.topic}
            </span>
          </div>
          <button
            type="button"
            onClick={() => {
              userPickedMeetingRef.current = true;
              setSelectedMeetingId(firstLiveMeeting.id);
              setDetailFocus("module");
              if (tab === "matrix") setTab("all");
            }}
            className="cel-btn cel-btn-cyan px-2.5 py-0.5 text-[11px] shrink-0"
          >
            Jump to chamber
          </button>
        </div>
      )}

      {tab !== "chronicle" && (
        <ConclaveOpinionHeatmap
          heatmap={opinionHeatmapModel}
          statusFilter={heatmapStatusFilter}
          stanceFilter={heatmapStanceFilter}
          collapsed={heatmapCollapsed}
          onToggleCollapsed={() => setHeatmapCollapsed((v) => !v)}
          onStatusFilterChange={setHeatmapStatusFilter}
          onStanceFilterChange={setHeatmapStanceFilter}
          onInspectShade={(conclaveId, shadeId) => {
            if (conclaveId) {
              userPickedMeetingRef.current = true;
              setSelectedMeetingId(conclaveId);
            }
            selectShade(shadeId, true);
          }}
        />
      )}

      {/* Main Content Area */}
      {tab === "matrix" ? (
        <VoteMatrixGrid
          model={voteMatrixModel}
          statusFilter={matrixStatusFilter}
          onStatusFilterChange={setMatrixStatusFilter}
          lastSyncedAt={lastSyncedAt}
          loading={meetingsLoading}
          onSync={() => {
            void loadList(false);
            void refreshShadesStatus(true);
          }}
          onInspectRow={(row) => {
            userPickedMeetingRef.current = true;
            setSelectedMeetingId(row.conclaveId);
            selectShade(row.leadShadeId, true);
          }}
          onInspectShade={(conclaveId, shadeId) => {
            if (conclaveId) {
              userPickedMeetingRef.current = true;
              setSelectedMeetingId(conclaveId);
            }
            selectShade(shadeId, true);
          }}
          onOpenChamber={(conclaveId) => {
            userPickedMeetingRef.current = true;
            setSelectedMeetingId(conclaveId);
            setDetailFocus("module");
            setTab("all");
          }}
        />
      ) : tab === "chronicle" ? (
        <div className="cel-panel flex-1 min-h-0 overflow-y-auto p-3 space-y-1.5">
          {chronicleEvents.length === 0 ? (
            <div
              className="py-16 text-center text-[12px]"
              style={{ color: "var(--cel-text-3)" }}
            >
              No chronicle events recorded yet.
            </div>
          ) : (
            chronicleEvents.map((ev) => (
              <div
                key={ev.id}
                className="px-3 py-2.5 rounded-[var(--cel-r-control)] border flex items-start gap-3 transition hover:bg-[var(--cel-hover)]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                }}
              >
                <EntitySigil
                  entityId={ev.shade_id || "heavenly_principles"}
                  size={15}
                  className="mt-0.5 shrink-0"
                />
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className="text-[12px] font-medium truncate"
                      style={{ color: "var(--cel-text-1)" }}
                    >
                      {ev.title}
                    </span>
                    <StatusChip
                      label={ev.kind}
                      tone={
                        ev.kind === "edict"
                          ? "gold"
                          : ev.kind === "intervention"
                          ? "cyan"
                          : "neutral"
                      }
                      size="sm"
                    />
                  </div>
                  <p
                    className="text-[11.5px] leading-relaxed line-clamp-2"
                    style={{ color: "var(--cel-text-2)" }}
                  >
                    {ev.summary}
                  </p>
                  {ev.ts && (
                    <div
                      className="font-mono text-[10px] tabular-nums"
                      style={{ color: "var(--cel-text-3)" }}
                    >
                      {ev.ts}
                    </div>
                  )}
                </div>
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="flex-1 min-h-0 flex gap-3 overflow-hidden">
          {/* Session Archive Strip (hidden when compact split stage is active — LeftDock already lists sessions) */}
          {!isCompactStage && (
            <div className="hidden xl:flex flex-col w-[264px] shrink-0 cel-panel overflow-hidden min-h-0">
              <div className="cel-coord-bar shrink-0">
                <span>SESSIONS · {visibleMeetings.length}</span>
                <div className="flex items-center gap-1.5">
                  <span>{visibleMeetings.filter((m) => m.isLive).length} LIVE</span>
                  <button
                    type="button"
                    onClick={() => setTab("matrix")}
                    className="inline-flex items-center gap-0.5 font-mono text-[9.5px] px-1 py-[1px] rounded border transition hover:brightness-110"
                    style={{
                      backgroundColor: "var(--cel-gold-soft)",
                      borderColor: "var(--cel-gold-line)",
                      color: "var(--cel-gold)",
                    }}
                    title="Open Live Vote Matrix Grid"
                  >
                    <LayoutGrid className="w-2.5 h-2.5" />
                    Matrix
                  </button>
                </div>
              </div>
              <div className="flex-1 min-h-0 overflow-y-auto p-2 space-y-1">
                {visibleMeetings.length === 0 ? (
                  <div
                    className="py-12 px-3 text-center text-[11.5px]"
                    style={{ color: "var(--cel-text-3)" }}
                  >
                    No sessions match. Click <strong>Convene</strong> to open a chamber.
                  </div>
                ) : (
                  visibleMeetings.map((m) => {
                    const selected = activeSession?.id === m.id;
                    const mm = modeMeta(m.mode, m.trigger);
                    const acc = accordChip(m.accord, m.callerId);
                    const mDrama = resolveConclaveDrama(m);
                    const tMeta = tensionMeta(mDrama.drama_summary.tension_level);
                    return (
                      <button
                        key={m.id}
                        type="button"
                        onClick={() => {
                          userPickedMeetingRef.current = true;
                          setSelectedMeetingId(m.id);
                          setDetailFocus("module");
                          setAccordMsg(null);
                          setShowRsvps(false);
                          setShowReceipt(false);
                        }}
                        className="w-full text-left px-2.5 py-2 rounded-[var(--cel-r-control)] border transition space-y-1.5 hover:bg-[var(--cel-hover)]"
                        style={{
                          backgroundColor: selected
                            ? m.isLive
                              ? "var(--cel-cyan-soft)"
                              : "var(--cel-elevated)"
                            : "transparent",
                          borderColor: selected
                            ? m.isLive
                              ? "var(--cel-cyan-line)"
                              : "var(--cel-gold-line)"
                            : "transparent",
                        }}
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <div className="flex items-center gap-1.5 min-w-0">
                            {m.isLive ? (
                              <>
                                <OrbitalBeacon phase="meeting_round" size={14} />
                                <span
                                  className="cel-telemetry truncate"
                                  style={{ color: "var(--cel-cyan)" }}
                                >
                                  {mm.label}
                                </span>
                              </>
                            ) : (
                              <StatusChip label={mm.label} tone={mm.tone} dot size="sm" />
                            )}
                          </div>
                          {acc ? (
                            <StatusChip label={acc.label} tone={acc.tone} size="sm" />
                          ) : m.isLive ? (
                            <StatusChip label="LIVE" tone="cyan" pulse size="sm" />
                          ) : null}
                        </div>
                        <div
                          className="text-[12px] font-medium line-clamp-1"
                          style={{ color: "var(--cel-text-1)" }}
                        >
                          {m.topic}
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center -space-x-1">
                            <EntityMedallion entityId={m.callerId} size="xs" variant="orbital" />
                            {m.inviteeIds.slice(0, 4).map((id) => (
                              <EntityMedallion
                                key={id}
                                entityId={id}
                                size="xs"
                                variant="orbital"
                              />
                            ))}
                          </div>
                          <div className="flex items-center gap-1.5">
                            <StatusChip
                              label={`${tMeta.label} ${mDrama.drama_summary.tension_score}`}
                              tone={tMeta.tone}
                              dot={mDrama.drama_summary.tension_score >= 20}
                              size="sm"
                              title={
                                mDrama.drama_summary.tension_drivers.join(" · ") ||
                                "Calm deliberation"
                              }
                            />
                            <span
                              className="font-mono text-[10px] tabular-nums"
                              style={{ color: "var(--cel-text-3)" }}
                            >
                              {m.turns.length}t
                            </span>
                          </div>
                        </div>
                      </button>
                    );
                  })
                )}
              </div>
            </div>
          )}

          {/* Primary Conclave Chamber Stream Viewport */}
          <div
            className="flex-1 min-w-0 min-h-0 flex flex-col cel-reticle-frame overflow-hidden"
            data-active={activeSession?.isLive ? "true" : "false"}
            data-tone={
              activeSession?.mode === "sovereign_audience" ? "gold" : undefined
            }
          >
            {!activeSession ? (
              <div
                className="flex-1 flex flex-col items-center justify-center gap-2.5 p-8 text-center"
                style={{ color: "var(--cel-text-3)" }}
              >
                <Crown className="w-7 h-7" style={{ color: "var(--cel-gold)", opacity: 0.55 }} />
                <div className="text-[13px] font-medium" style={{ color: "var(--cel-text-2)" }}>
                  No session selected
                </div>
                <p className="text-[11.5px] max-w-[300px]">
                  Pick a session from the archive or click <strong>Convene</strong> to open a live inter-Shade deliberation.
                </p>
              </div>
            ) : (
              <>
                <div className="cel-coord-bar shrink-0">
                  <span className="truncate">
                    CHAMBER · {activeSession.id.slice(0, 12).toUpperCase()}
                  </span>
                  <div className="flex items-center gap-2 shrink-0">
                    <span>
                      {modeMeta(activeSession.mode, activeSession.trigger).label}
                    </span>
                    {activeSession.isLive && activeSession.live && (
                      <span style={{ color: "var(--cel-cyan)" }}>
                        R{activeSession.live.activeRound}/{activeSession.live.maxRounds}
                      </span>
                    )}
                    <span>{activeSession.turns.length} TURNS</span>
                  </div>
                </div>

                {/* Chamber Header */}
                <div
                  className="px-3.5 py-2.5 border-b flex items-center justify-between gap-2 shrink-0"
                  style={{
                    borderColor: "var(--cel-hairline)",
                    backgroundColor: "var(--cel-surface)",
                  }}
                >
                  <div className="min-w-0 flex-1">
                    <h3
                      className="cel-pane-title truncate"
                      title={activeSession.topic}
                    >
                      {activeSession.topic}
                    </h3>
                    <div
                      className="flex flex-wrap items-center gap-2 mt-0.5 text-[11px]"
                      style={{ color: "var(--cel-text-3)" }}
                    >
                      <span>
                        Approval:{" "}
                        <strong style={{ color: "var(--cel-text-2)" }}>
                          {accordApproverLabel}
                        </strong>
                      </span>
                      {activeDrama && (() => {
                        const tMeta = tensionMeta(activeDrama.drama_summary.tension_level);
                        return (
                          <>
                            <StatusChip
                              label={`${tMeta.label} · ${activeDrama.drama_summary.tension_score}`}
                              tone={tMeta.tone}
                              dot
                              pulse={activeDrama.drama_summary.tension_level === "crisis"}
                              size="sm"
                              title={
                                activeDrama.drama_summary.tension_drivers.join(" · ") ||
                                "Calm deliberation"
                              }
                            />
                            {activeDrama.drama_summary.tension_drivers.length > 0 && (
                              <button
                                type="button"
                                onClick={() => setChamberView("drama")}
                                className="text-[10.5px] truncate max-w-[300px] hover:underline text-left"
                                style={{ color: "var(--cel-text-2)" }}
                                title={activeDrama.drama_summary.tension_drivers.join(" · ")}
                              >
                                {activeDrama.drama_summary.tension_drivers.slice(0, 2).join(" · ")}
                              </button>
                            )}
                          </>
                        );
                      })()}
                      {activeSession.isLive && activeSession.live?.activeSpeakerId && (
                        <span
                          className="inline-flex items-center gap-1 font-mono text-[10px] uppercase"
                          style={{ color: "var(--cel-cyan)" }}
                        >
                          <OrbitalBeacon phase="streaming" size={14} />
                          {resolveEntityVisual(activeSession.live.activeSpeakerId).shortName} speaking
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    {/* Chamber Subview Toggle */}
                    <div
                      role="tablist"
                      aria-label="Chamber view mode"
                      className="inline-flex items-center gap-0.5 p-0.5 rounded-[var(--cel-r-control)] border"
                      style={{
                        backgroundColor: "var(--cel-elevated)",
                        borderColor: "var(--cel-hairline)",
                      }}
                    >
                      <button
                        type="button"
                        role="tab"
                        aria-selected={chamberView === "transcript"}
                        onClick={() => setChamberView("transcript")}
                        className="px-2 py-0.5 rounded-[var(--cel-r-chip)] text-[10.5px] font-medium transition"
                        style={{
                          backgroundColor:
                            chamberView === "transcript" ? "var(--cel-gold-soft)" : "transparent",
                          color:
                            chamberView === "transcript" ? "var(--cel-gold)" : "var(--cel-text-2)",
                        }}
                      >
                        Transcript
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={chamberView === "drama"}
                        onClick={() => setChamberView("drama")}
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] text-[10.5px] font-medium transition"
                        style={{
                          backgroundColor:
                            chamberView === "drama" ? "var(--cel-gold-soft)" : "transparent",
                          color:
                            chamberView === "drama" ? "var(--cel-gold)" : "var(--cel-text-2)",
                        }}
                      >
                        <Activity className="w-3 h-3" />
                        Drama Timeline
                        {activeDrama && (
                          <span className="font-mono text-[9.5px] tabular-nums opacity-80">
                            {activeDrama.drama_timeline.length}
                          </span>
                        )}
                      </button>
                    </div>
                    {/* Participant Stack -> RSVP Popover */}
                    <div ref={rsvpRef} className="relative">
                      <button
                        type="button"
                        onClick={() => setShowRsvps((v) => !v)}
                        title="View participant RSVPs"
                        aria-label="Participant RSVPs"
                        className="cel-btn px-2 py-1 gap-1"
                      >
                        <div className="flex items-center -space-x-1">
                          <EntityMedallion
                            entityId={activeSession.callerId}
                            size="xs"
                            variant="orbital"
                          />
                          {activeSession.inviteeIds.slice(0, 4).map((id) => (
                            <EntityMedallion
                              key={id}
                              entityId={id}
                              size="xs"
                              variant="orbital"
                              working={
                                activeSession.isLive &&
                                activeSession.live?.activeSpeakerId === id
                              }
                            />
                          ))}
                        </div>
                        {rejectedRsvpCount > 0 && (
                          <span
                            className="font-mono text-[10px] font-semibold"
                            style={{ color: "var(--cel-state-err)" }}
                          >
                            -{rejectedRsvpCount}
                          </span>
                        )}
                      </button>
                      {showRsvps && (
                        <div className="cel-glass-overlay absolute right-0 mt-1.5 w-72 p-3 z-30 space-y-2">
                          <div className="cel-telemetry">Participant RSVPs</div>
                          {activeRsvps.length === 0 ? (
                            <div
                              className="text-[11px]"
                              style={{ color: "var(--cel-text-3)" }}
                            >
                              No invitees recorded.
                            </div>
                          ) : (
                            activeRsvps.map(([sid, r]) => (
                              <div key={sid} className="flex items-start gap-2 text-[11px]">
                                <EntitySigil entityId={sid} size={13} className="mt-0.5 shrink-0" />
                                <div className="min-w-0 flex-1">
                                  <div className="flex items-center gap-1.5">
                                    <span
                                      className="font-medium"
                                      style={{ color: "var(--cel-text-1)" }}
                                    >
                                      {resolveEntityVisual(sid).shortName}
                                    </span>
                                    <StatusChip
                                      label={r.decision}
                                      tone={
                                        r.decision === "rejected" || r.decision === "blocked_exile"
                                          ? "err"
                                          : r.decision === "mandatory"
                                          ? "gold"
                                          : "ok"
                                      }
                                      size="sm"
                                    />
                                  </div>
                                  {r.reply && (
                                    <p
                                      className="text-[10.5px] leading-snug mt-0.5"
                                      style={{ color: "var(--cel-text-2)" }}
                                    >
                                      &ldquo;{r.reply}&rdquo;
                                    </p>
                                  )}
                                </div>
                              </div>
                            ))
                          )}
                        </div>
                      )}
                    </div>

                    {!(activeSession.attendees || []).includes("heavenly_principles") &&
                      !activeSession.turns.some((t) => t.speaker_id === "heavenly_principles") &&
                      activeSession.callerId !== "heavenly_principles" && (
                        <button
                          type="button"
                          disabled={busyAction}
                          onClick={() =>
                            void handleChamberAction({
                              action: "hp_arbitrate",
                              actor: "heavenly_principles",
                            })
                          }
                          title="Summon The Heavenly Principles onto the floor to fight the Shades"
                          className="cel-btn cel-btn-gold px-2 py-1 text-[11px]"
                        >
                          <Crown className="w-3.5 h-3.5" />
                          <span className="hidden sm:inline">Summon Throne</span>
                        </button>
                      )}

                    <button
                      type="button"
                      onClick={() =>
                        pinSplit({ kind: "conclave", targetId: activeSession.id })
                      }
                      title="Pin conclave to Split-Stage"
                      aria-label="Pin Split"
                      className="cel-btn px-2 py-1 text-[11px]"
                    >
                      <Columns2 className="w-3.5 h-3.5" />
                      <span className="hidden sm:inline">Pin</span>
                    </button>

                    <div ref={overflowRef} className="relative">
                      <button
                        type="button"
                        onClick={() => setShowOverflow((v) => !v)}
                        aria-label="Meeting options"
                        className="cel-btn p-1.5"
                      >
                        <MoreHorizontal className="w-3.5 h-3.5" />
                      </button>
                      {showOverflow && (
                        <div className="cel-glass-overlay absolute right-0 mt-1.5 w-52 p-1.5 z-30 space-y-0.5">
                          <button
                            type="button"
                            onClick={() => {
                              setDetailFocus("module");
                              setRightInspectorTab("detail", true);
                              setShowOverflow(false);
                            }}
                            className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)] flex items-center gap-2 text-[11.5px] text-left"
                            style={{ color: "var(--cel-text-1)" }}
                          >
                            <Sparkles className="w-3.5 h-3.5" style={{ color: "var(--cel-cyan)" }} />
                            Inspect Session Metadata
                          </button>
                          <button
                            type="button"
                            onClick={() => void handleExportMd(activeSession.id)}
                            className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)] flex items-center gap-2 text-[11.5px] text-left"
                            style={{ color: "var(--cel-text-1)" }}
                          >
                            <Download className="w-3.5 h-3.5" />
                            Export Markdown
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setShowOverflow(false);
                              setActiveModal({
                                kind: "conclave_admin",
                                meetingId: activeSession.id,
                              });
                            }}
                            className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-state-err-soft)] flex items-center gap-2 text-[11.5px] text-left"
                            style={{ color: "var(--cel-state-err)" }}
                          >
                            <Scale className="w-3.5 h-3.5" />
                            Admin Tribunal Override
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                </div>

                {/* Live Phase Telemetry Ribbon */}
                {activeRun && (activeSession.isLive || activeRun.phase === "errored" || activeRun.phase === "cancelled") && (
                  <div className="px-3 pt-2.5 shrink-0">
                    <PhaseTelemetryRibbon
                      run={activeRun}
                      elapsedMs={elapsed.elapsedMs}
                      waitTier={elapsed.waitTier}
                      pollingActive={celestiaPollingActive}
                      onCancel={(rid) => void cancelCelestiaRun(rid)}
                      onRetry={(rid) => void retryCelestiaRun(rid)}
                      onCheckStatus={() => void resyncCelestiaJobs()}
                      compact={isCompactStage}
                    />
                  </div>
                )}

                {/* Full-Height Chronological Stream OR Drama Timeline & Intervention Effects */}
                {chamberView === "drama" && activeDrama ? (
                  <div className={`flex-1 min-h-0 overflow-y-auto ${padCls} space-y-3`}>
                    {/* Tension Diagnostics Summary */}
                    {(() => {
                      const ds = activeDrama.drama_summary;
                      const tMeta = tensionMeta(ds.tension_level);
                      const barColor =
                        ds.tension_level === "crisis"
                          ? "var(--cel-state-err)"
                          : ds.tension_level === "volatile"
                          ? "var(--cel-state-warn)"
                          : ds.tension_level === "strained"
                          ? "var(--cel-gold)"
                          : "var(--cel-state-ok)";
                      return (
                        <div
                          className="p-3 rounded-[var(--cel-r-control)] border space-y-2.5"
                          style={{
                            backgroundColor: "var(--cel-deck)",
                            borderColor: "var(--cel-hairline-strong)",
                          }}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                              <Flame className="w-4 h-4 shrink-0" style={{ color: barColor }} />
                              <span
                                className="text-[12px] font-semibold"
                                style={{ color: "var(--cel-text-1)" }}
                              >
                                Tension Diagnostics
                              </span>
                              <StatusChip
                                label={`${tMeta.label} · ${ds.tension_score}/100`}
                                tone={tMeta.tone}
                                dot
                                pulse={ds.tension_level === "crisis"}
                                size="sm"
                              />
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              <StatusChip label={`${ds.counts.snubs} Snubs`} tone={ds.counts.snubs > 0 ? "warn" : "neutral"} size="sm" />
                              <StatusChip label={`${ds.counts.clashes} Clashes`} tone={ds.counts.clashes > 0 ? "err" : "neutral"} size="sm" />
                              <StatusChip label={`${ds.counts.interventions} Interventions`} tone={ds.counts.interventions > 0 ? "cyan" : "neutral"} size="sm" />
                              <StatusChip label={`${ds.counts.vetoes} Vetoes`} tone={ds.counts.vetoes > 0 ? "err" : "neutral"} size="sm" />
                              <StatusChip label={`${ds.counts.bond_fractures} Fractures`} tone={ds.counts.bond_fractures > 0 ? "warn" : "neutral"} size="sm" />
                            </div>
                          </div>

                          <div
                            className="h-1.5 w-full rounded-full overflow-hidden"
                            style={{ backgroundColor: "var(--cel-void)" }}
                          >
                            <div
                              className="h-full transition-all duration-300"
                              style={{
                                width: `${ds.tension_score}%`,
                                backgroundColor: barColor,
                              }}
                            />
                          </div>

                          {ds.tension_drivers.length > 0 ? (
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="cel-telemetry mr-1">Why tense:</span>
                              {ds.tension_drivers.map((drv, idx) => (
                                <span
                                  key={idx}
                                  className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px]"
                                  style={{
                                    backgroundColor: "var(--cel-surface)",
                                    borderColor: "var(--cel-hairline)",
                                    color: "var(--cel-text-2)",
                                  }}
                                >
                                  {drv}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <div className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                              Calm chamber — no snubs, defiant stances, or punitive interventions detected.
                            </div>
                          )}
                        </div>
                      );
                    })()}

                    {/* Category Filter Chips */}
                    <div className="flex flex-wrap items-center gap-1.5">
                      {DRAMA_FILTERS.map((f) => {
                        const count = activeDrama.drama_timeline.filter((ev) =>
                          matchesDramaFilter(ev, f.id)
                        ).length;
                        const active = dramaFilter === f.id;
                        return (
                          <button
                            key={f.id}
                            type="button"
                            aria-pressed={active}
                            onClick={() => setDramaFilter(f.id)}
                            className={`cel-btn px-2.5 py-1 text-[11px] ${
                              active ? "cel-btn-gold font-semibold" : ""
                            }`}
                          >
                            {f.label}
                            <span className="font-mono text-[10px] tabular-nums opacity-75">
                              {count}
                            </span>
                          </button>
                        );
                      })}
                    </div>

                    {/* Chronological Drama Timeline */}
                    {filteredDramaEvents.length === 0 ? (
                      <div
                        className="py-12 text-center text-[12px] rounded-[var(--cel-r-control)] border"
                        style={{
                          color: "var(--cel-text-3)",
                          borderColor: "var(--cel-hairline)",
                          backgroundColor: "var(--cel-deck)",
                        }}
                      >
                        No drama events match the <strong>{dramaFilter}</strong> filter.
                      </div>
                    ) : (
                      <div className="space-y-2">
                        {filteredDramaEvents.map((ev, idx) => (
                          <div
                            key={`${ev.kind}-${ev.ts}-${idx}`}
                            className="px-3 py-2.5 rounded-[var(--cel-r-control)] border flex items-start gap-2.5"
                            style={{
                              backgroundColor: "var(--cel-deck)",
                              borderColor:
                                ev.severity === "critical"
                                  ? "var(--cel-state-err-line)"
                                  : ev.severity === "high"
                                  ? "var(--cel-state-warn-line)"
                                  : "var(--cel-hairline)",
                            }}
                          >
                            <div className="mt-0.5 shrink-0">
                              {ev.actor_id === "user" ? (
                                <User className="w-4 h-4" style={{ color: "var(--cel-cyan)" }} />
                              ) : ev.actor_id === "heavenly_principles" ? (
                                <Crown className="w-4 h-4" style={{ color: "var(--cel-gold)" }} />
                              ) : (
                                <EntityMedallion entityId={ev.actor_id} size="xs" variant="orbital" />
                              )}
                            </div>
                            <div className="min-w-0 flex-1 space-y-1">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                                  <StatusChip
                                    label={dramaKindLabel(ev.kind)}
                                    tone={severityTone(ev.severity)}
                                    size="sm"
                                  />
                                  <StatusChip
                                    label={ev.severity}
                                    tone={severityTone(ev.severity)}
                                    dot
                                    size="sm"
                                  />
                                  <span
                                    className="text-[12px] font-medium"
                                    style={{ color: "var(--cel-text-1)" }}
                                  >
                                    {ev.title}
                                  </span>
                                </div>
                                {ev.ts && (
                                  <span
                                    className="font-mono text-[10px] tabular-nums shrink-0"
                                    style={{ color: "var(--cel-text-3)" }}
                                  >
                                    {ev.ts}
                                  </span>
                                )}
                              </div>
                              {ev.detail && (
                                <p
                                  className="text-[11.5px] leading-relaxed"
                                  style={{ color: "var(--cel-text-2)" }}
                                >
                                  {ev.detail}
                                </p>
                              )}
                              <EffectPills effects={ev.effects} />
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                <div
                  ref={streamScrollRef}
                  onScroll={(e) => {
                    const el = e.currentTarget;
                    stickBottomRef.current =
                      el.scrollHeight - el.scrollTop - el.clientHeight < 64;
                  }}
                  className={`flex-1 min-h-0 overflow-y-auto ${padCls} space-y-3`}
                >
                  {chronologicalStream.length === 0 && !liveStreamingTurn && (
                    <div
                      className="py-12 flex flex-col items-center justify-center gap-2 text-[12px]"
                      style={{ color: "var(--cel-text-3)" }}
                    >
                      {activeSession.isLive ? (
                        <>
                          <OrbitalBeacon phase="meeting_round" size={20} />
                          <span>Awaiting RSVPs and opening statements...</span>
                        </>
                      ) : (
                        <span>No transcript turns recorded.</span>
                      )}
                    </div>
                  )}

                  {chronologicalStream.map((entry, idx) => {
                    if (entry.kind === "intervention") {
                      const iv = entry.data as InterventionWithEffects;
                      const isUser = iv.actor === "user" || iv.action === "user_message";
                      const hasMatchingUserTurn =
                        isUser &&
                        activeSession.turns.some(
                          (ut) =>
                            ut.speaker_id === "user" &&
                            ut.text.trim() === String(iv.statement || iv.edict_text || "").trim()
                        );
                      if (hasMatchingUserTurn) {
                        if (!iv.fruit_summary && !hasVisibleEffects(iv.effects)) return null;
                        return (
                          <div
                            key={`iv-${idx}`}
                            className="mx-1 px-3 py-1.5 rounded-[var(--cel-r-control)] border space-y-1 text-[11px]"
                            style={{
                              backgroundColor: "var(--cel-gold-soft)",
                              borderColor: "var(--cel-gold-line)",
                              color: "var(--cel-gold)",
                            }}
                          >
                            <div className="flex items-center gap-2">
                              <Sparkles className="w-3.5 h-3.5 shrink-0" />
                              <span className="font-mono text-[10px] uppercase tracking-[0.06em] font-semibold shrink-0">
                                CHAMBER IMPACT
                              </span>
                              <span style={{ color: "var(--cel-text-1)" }}>
                                {iv.fruit_summary || "Measured intervention effects"}
                              </span>
                            </div>
                            <EffectPills effects={iv.effects} compact />
                          </div>
                        );
                      }
                      const isShade = CELESTIA_SHADE_IDS.includes(
                        iv.actor as (typeof CELESTIA_SHADE_IDS)[number]
                      );
                      const bg = isUser
                        ? "var(--cel-cyan-soft)"
                        : isShade
                        ? "var(--cel-state-ok-soft)"
                        : "var(--cel-gold-soft)";
                      const line = isUser
                        ? "var(--cel-cyan-line)"
                        : isShade
                        ? "var(--cel-state-ok-line)"
                        : "var(--cel-gold-line)";
                      const fg = isUser
                        ? "var(--cel-cyan)"
                        : isShade
                        ? "var(--cel-state-ok)"
                        : "var(--cel-gold)";
                      return (
                        <div
                          key={`iv-${idx}`}
                          className="mx-1 px-3 py-2 rounded-[var(--cel-r-control)] border flex items-start gap-2.5"
                          style={{ backgroundColor: bg, borderColor: line }}
                        >
                          {isUser ? (
                            <User className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: fg }} />
                          ) : isShade ? (
                            <EntitySigil entityId={iv.actor} size={14} className="mt-0.5 shrink-0" />
                          ) : (
                            <Sparkles className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: fg }} />
                          )}
                          <div className="min-w-0 text-[12px] leading-relaxed">
                            <span
                              className="font-mono text-[10px] uppercase font-semibold tracking-[0.06em] mr-2"
                              style={{ color: fg }}
                            >
                              {isUser
                                ? "YOU"
                                : isShade
                                ? `${resolveEntityVisual(iv.actor).shortName} (${iv.action.replace(/_/g, " ")})`
                                : `THRONE (${iv.action.replace(/_/g, " ")})`}
                            </span>
                            <span style={{ color: "var(--cel-text-1)" }}>
                              {iv.edict_text || iv.statement}
                            </span>
                            <EffectPills effects={iv.effects} compact />
                          </div>
                        </div>
                      );
                    }

                    const t = entry.data;
                    const isUserTurn = t.speaker_id === "user";
                    const vis = resolveEntityVisual(t.speaker_id);
                    const stanceBadge = t.stance
                      ? NON_DEFAULT_STANCES[String(t.stance).toLowerCase()]
                      : undefined;
                    if (isUserTurn) {
                      return (
                        <div
                          key={`t-${t.turn_seq ?? idx}`}
                          className="mx-1 px-3.5 py-2.5 rounded-[var(--cel-r-control)] border flex items-start gap-3"
                          style={{
                            backgroundColor: "var(--cel-cyan-soft)",
                            borderColor: "var(--cel-cyan-line)",
                          }}
                        >
                          <div
                            className="w-7 h-7 rounded-full border flex items-center justify-center shrink-0"
                            style={{
                              borderColor: "var(--cel-cyan-line)",
                              backgroundColor: "var(--cel-void)",
                              color: "var(--cel-cyan)",
                            }}
                          >
                            <User className="w-3.5 h-3.5" />
                          </div>
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span
                                className="font-mono text-[10.5px] font-semibold uppercase tracking-[0.08em]"
                                style={{ color: "var(--cel-cyan)" }}
                              >
                                YOU · PRIMORDIAL DIRECTIVE
                              </span>
                              <span
                                className="font-mono text-[10px] tabular-nums"
                                style={{ color: "var(--cel-text-3)" }}
                              >
                                R{t.round}
                                {typeof t.turn_seq === "number" ? ` · #${t.turn_seq}` : ""}
                              </span>
                              {stanceBadge && (
                                <StatusChip
                                  label={stanceBadge.label}
                                  tone={stanceBadge.tone}
                                  size="sm"
                                />
                              )}
                            </div>
                            <div className="max-w-[76ch] text-[12.5px]" style={{ color: "var(--cel-text-1)" }}>
                              <MarkdownRenderer content={sanitizeCelestiaDisplayText(t.text)} />
                            </div>
                          </div>
                        </div>
                      );
                    }
                    return (
                      <div key={`t-${t.turn_seq ?? idx}`} className="flex items-start gap-3">
                        <EntityMedallion
                          entityId={t.speaker_id}
                          size="sm"
                          variant="orbital"
                          mood={t.mood_state}
                        />
                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span
                              className="text-[12.5px] font-semibold"
                              style={{ color: vis.accentVar }}
                            >
                              {vis.name}
                            </span>
                            <span
                              className="font-mono text-[10px] tabular-nums"
                              style={{ color: "var(--cel-text-3)" }}
                            >
                              R{t.round}
                              {typeof t.turn_seq === "number" ? ` · #${t.turn_seq}` : ""}
                            </span>
                            {stanceBadge && (
                              <StatusChip
                                label={stanceBadge.label}
                                tone={stanceBadge.tone}
                                size="sm"
                              />
                            )}
                          </div>
                          <div className="max-w-[76ch]">
                            <MarkdownRenderer content={sanitizeCelestiaDisplayText(t.text)} />
                          </div>
                        </div>
                      </div>
                    );
                  })}

                  {/* Live Token-by-Token Streaming Turn */}
                  {liveStreamingTurn && (
                    <div className="flex items-start gap-3">
                      <EntityMedallion
                        entityId={liveStreamingTurn.speakerId}
                        size="sm"
                        variant="orbital"
                        working
                      />
                      <div className="min-w-0 flex-1">
                        <StreamingSurface
                          entityId={liveStreamingTurn.speakerId}
                          run={activeRun}
                          elapsedMs={elapsed.elapsedMs}
                          waitTier={elapsed.waitTier}
                          text={liveStreamingTurn.text}
                          isStreaming
                          isWaitingFirstToken={!liveStreamingTurn.text.trim()}
                          headerMeta={
                            <div className="flex items-center gap-2">
                              <span
                                className="text-[12px] font-semibold"
                                style={{
                                  color: resolveEntityVisual(liveStreamingTurn.speakerId).accentVar,
                                }}
                              >
                                {resolveEntityVisual(liveStreamingTurn.speakerId).name}
                              </span>
                              <StatusChip
                                label={`R${liveStreamingTurn.round} · LIVE`}
                                tone="cyan"
                                pulse
                                size="sm"
                              />
                            </div>
                          }
                        />
                      </div>
                    </div>
                  )}
                  <div ref={streamEndRef} />
                </div>
                )}

                {/* Inline Accord Governance Footer */}
                {activeSession.accord && (
                  <div
                    className="mx-3 mb-2 px-3 py-2 rounded-[var(--cel-r-control)] border space-y-1.5 shrink-0"
                    style={{
                      backgroundColor: "var(--cel-gold-soft)",
                      borderColor: "var(--cel-gold-line)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div
                        className="flex items-center gap-1.5 text-[11.5px] font-semibold min-w-0"
                        style={{ color: "var(--cel-gold)" }}
                      >
                        <ShieldCheck className="w-3.5 h-3.5 shrink-0" />
                        <span className="truncate">{activeSession.accord.summary}</span>
                      </div>

                      {activeSession.accord.approval_status === "vetoed" ? (
                        <StatusChip
                          label={`Vetoed · ${
                            activeSession.accord.approved_by === "heavenly_principles"
                              ? "Throne"
                              : resolveEntityVisual(activeSession.accord.approved_by || "").shortName
                          }`}
                          tone="err"
                          size="md"
                        />
                      ) : activeSession.accord.approved ? (
                        <button
                          type="button"
                          onClick={() => setShowReceipt((v) => !v)}
                          className="cel-btn px-2 py-0.5 text-[10.5px]"
                          style={{
                            borderColor: "var(--cel-state-ok-line)",
                            backgroundColor: "var(--cel-state-ok-soft)",
                            color: "var(--cel-state-ok)",
                          }}
                        >
                          <CheckCircle2 className="w-3 h-3" />
                          {activeSession.accord.approved_by === "heavenly_principles"
                            ? "Ratified by Throne"
                            : `Approved by ${
                                resolveEntityVisual(
                                  activeSession.accord.approved_by || activeSession.callerId
                                ).shortName
                              }`}
                          {showReceipt ? (
                            <ChevronUp className="w-3 h-3" />
                          ) : (
                            <ChevronDown className="w-3 h-3" />
                          )}
                        </button>
                      ) : (
                        <div className="flex items-center gap-1.5 shrink-0">
                          <button
                            type="button"
                            disabled={busyAction}
                            onClick={() =>
                              void handleChamberAction({
                                action: "auto_review_accord",
                                actor: isPrivateMeeting
                                  ? activeSession.callerId
                                  : "heavenly_principles",
                              })
                            }
                            className="cel-btn cel-btn-gold px-2.5 py-1 text-[11px] font-semibold"
                          >
                            Let {accordApproverLabel} Decide
                          </button>
                          <button
                            type="button"
                            disabled={busyAction}
                            onClick={() =>
                              void handleChamberAction({
                                action: "veto_accord",
                                actor: isPrivateMeeting
                                  ? activeSession.callerId
                                  : "heavenly_principles",
                              })
                            }
                            className="cel-btn cel-btn-danger px-2 py-1 text-[11px]"
                          >
                            <XCircle className="w-3 h-3" />
                            Veto
                          </button>
                        </div>
                      )}
                    </div>

                    {Array.isArray(activeSession.accord.steps) &&
                      activeSession.accord.steps.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {activeSession.accord.steps.map((st, idx) => (
                            <span
                              key={idx}
                              title={st.task}
                              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px]"
                              style={{
                                backgroundColor: "var(--cel-surface)",
                                borderColor: "var(--cel-hairline)",
                                color: "var(--cel-text-2)",
                              }}
                            >
                              <EntitySigil entityId={st.shade_id} size={10} />
                              {resolveEntityVisual(st.shade_id).shortName}: {st.task.slice(0, 44)}
                            </span>
                          ))}
                        </div>
                      )}

                    {showReceipt && activeSession.accord.execution_result && (
                      <div
                        className="pt-1.5 border-t text-[11px]"
                        style={{
                          borderColor: "var(--cel-hairline)",
                          color: "var(--cel-text-2)",
                        }}
                      >
                        {activeSession.accord.execution_result.summary || "Executed."}
                      </div>
                    )}
                    {accordMsg && (
                      <div
                        className="text-[11px] font-medium"
                        style={{
                          color:
                            accordTone === "ok"
                              ? "var(--cel-state-ok)"
                              : accordTone === "err"
                              ? "var(--cel-state-err)"
                              : accordTone === "cyan"
                              ? "var(--cel-cyan)"
                              : "var(--cel-gold)",
                        }}
                      >
                        {accordMsg}
                      </div>
                    )}
                  </div>
                )}

                {!activeSession.accord && accordMsg && (
                  <div
                    className="mx-3 mb-2 px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[11px] shrink-0"
                    style={{
                      backgroundColor: "var(--cel-elevated)",
                      borderColor:
                        accordTone === "err"
                          ? "var(--cel-state-err-line)"
                          : "var(--cel-cyan-line)",
                      color:
                        accordTone === "err"
                          ? "var(--cel-state-err)"
                          : "var(--cel-cyan)",
                    }}
                  >
                    {accordMsg}
                  </div>
                )}

                {/* Live Mid-Stream Chamber Composer (KEPT ENABLED while status === "streaming") */}
                <div
                  className="px-3 pb-3 pt-1.5 border-t shrink-0"
                  style={{
                    borderColor: "var(--cel-hairline)",
                    backgroundColor: "var(--cel-deck)",
                  }}
                >
                  <div
                    className="flex items-center gap-1.5 px-2 py-1.5 rounded-[var(--cel-r-control)] border"
                    style={{
                      backgroundColor: "var(--cel-void)",
                      borderColor: activeSession.isLive
                        ? "var(--cel-cyan-line)"
                        : "var(--cel-hairline-strong)",
                    }}
                  >
                    <select
                      aria-label="Target Shade"
                      value={userTarget}
                      onChange={(e) => setUserTarget(e.target.value)}
                      className="cel-input px-2 py-1 text-[11px]"
                    >
                      <option value="">All</option>
                      <option value="heavenly_principles">The Throne (HP)</option>
                      {CELESTIA_SHADE_IDS.map((sid) => (
                        <option key={sid} value={sid}>
                          {resolveEntityVisual(sid).shortName}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      value={userMessage}
                      onChange={(e) => setUserMessage(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && userMessage.trim() && !busyAction) {
                          void handleChamberAction({
                            action: "user_message",
                            actor: "user",
                            target_shade_id: userTarget || undefined,
                            statement: userMessage.trim(),
                            enforce_now: enforceNow,
                          });
                        }
                      }}
                      placeholder={
                        activeSession.isLive
                          ? "Interject live into the active deliberation..."
                          : "Issue a binding directive to the chamber..."
                      }
                      aria-label="Chamber message input"
                      className="flex-1 min-w-0 bg-transparent outline-none text-[12px] px-1.5"
                      style={{ color: "var(--cel-text-1)" }}
                    />
                    <button
                      type="button"
                      onClick={() => setEnforceNow((v) => !v)}
                      title="Immediately approve and execute the rewritten Accord when sending"
                      aria-pressed={enforceNow}
                      className={
                        enforceNow
                          ? "cel-btn cel-btn-gold px-2 py-1 text-[10.5px] font-semibold"
                          : "cel-btn px-2 py-1 text-[10.5px]"
                      }
                    >
                      <ShieldCheck className="w-3 h-3" />
                      <span className="hidden sm:inline">Enforce</span>
                    </button>
                    <button
                      type="button"
                      disabled={busyAction}
                      onClick={() =>
                        void handleChamberAction({
                          action: "hp_arbitrate",
                          actor: "heavenly_principles",
                          target_shade_id: userTarget || undefined,
                          statement: userMessage.trim() || undefined,
                        })
                      }
                      title="Ask The Heavenly Principles to Arbitrate"
                      className="cel-btn cel-btn-gold px-2.5 py-1 text-[11px]"
                    >
                      <Scale className="w-3 h-3" />
                      <span className="hidden sm:inline">Arbitrate</span>
                    </button>
                    <button
                      type="button"
                      disabled={busyAction || !userMessage.trim()}
                      onClick={() =>
                        void handleChamberAction({
                          action: "user_message",
                          actor: "user",
                          target_shade_id: userTarget || undefined,
                          statement: userMessage.trim(),
                          enforce_now: enforceNow,
                        })
                      }
                      aria-label="Send message to chamber"
                      className="cel-btn cel-btn-cyan px-2.5 py-1 text-[11px]"
                    >
                      {busyAction ? (
                        <OrbitalBeacon size={14} tone="cyan" />
                      ) : (
                        <Send className="w-3.5 h-3.5" />
                      )}
                      <span className="hidden sm:inline">Send</span>
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* Unified Convene Session Modal (driven by useCelestiaLayoutStore activeModal.kind === "convene") */}
      {conveneOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: "rgba(4, 6, 12, 0.72)", backdropFilter: "blur(6px)" }}
          role="dialog"
          aria-modal="true"
          aria-label="Convene Session"
        >
          <div className="cel-glass-overlay w-full max-w-lg p-5 space-y-4">
            <div className="flex items-center justify-between">
              <div
                className="flex items-center gap-2 text-[14px] font-semibold"
                style={{ color: "var(--cel-gold)" }}
              >
                <Crown className="w-4 h-4" />
                Convene Session
              </div>
              <button
                type="button"
                onClick={() => setActiveModal({ kind: "none" })}
                aria-label="Close convene modal"
                className="cel-btn p-1"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {/* Mode Switcher */}
            <div
              className="grid grid-cols-3 gap-1.5 p-1 rounded-[var(--cel-r-control)] border"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              {(
                [
                  { id: "private", label: "Private", sub: "Initiator approves" },
                  { id: "supervised", label: "Supervised", sub: "Throne approves" },
                  { id: "audience", label: "Audience", sub: "Mandatory summons" },
                ] as const
              ).map((m) => {
                const active = conveneMode === m.id;
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => setConveneMode(m.id)}
                    className="px-2 py-2 rounded-[var(--cel-r-chip)] border text-center transition"
                    style={{
                      backgroundColor: active ? "var(--cel-gold-soft)" : "transparent",
                      borderColor: active ? "var(--cel-gold-line)" : "transparent",
                      color: active ? "var(--cel-gold)" : "var(--cel-text-2)",
                    }}
                  >
                    <div className="font-semibold text-[11.5px]">{m.label}</div>
                    <div
                      className="text-[10px]"
                      style={{ color: active ? "var(--cel-text-1)" : "var(--cel-text-3)" }}
                    >
                      {m.sub}
                    </div>
                  </button>
                );
              })}
            </div>

            {/* Caller Selection */}
            {conveneMode !== "audience" && (
              <div className="space-y-1.5">
                <div className="cel-telemetry">Initiator Shade</div>
                <div className="flex flex-wrap gap-1.5">
                  {CELESTIA_SHADE_IDS.map((sid) => {
                    const active = conveneCaller === sid;
                    return (
                      <button
                        key={sid}
                        type="button"
                        onClick={() => {
                          setConveneCaller(sid);
                          setConveneInvitees((prev) => prev.filter((p) => p !== sid));
                        }}
                        className={`cel-btn px-2 py-1 text-[11.5px] ${
                          active ? "cel-btn-gold" : ""
                        }`}
                      >
                        <EntityMedallion entityId={sid} size="xs" variant="orbital" />
                        {resolveEntityVisual(sid).shortName}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Invitees / Summoned Targets */}
            <div className="space-y-1.5">
              <div className="cel-telemetry">
                {conveneMode === "audience" ? "Summon Shades" : "Invite Peers"}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {CELESTIA_SHADE_IDS.filter(
                  (s) => conveneMode === "audience" || s !== conveneCaller
                ).map((sid) => {
                  const active = conveneInvitees.includes(sid);
                  return (
                    <button
                      key={sid}
                      type="button"
                      onClick={() =>
                        setConveneInvitees((prev) =>
                          active ? prev.filter((i) => i !== sid) : [...prev, sid]
                        )
                      }
                      className={`cel-btn px-2 py-1 text-[11.5px] ${
                        active ? "cel-btn-cyan" : ""
                      }`}
                    >
                      <EntityMedallion entityId={sid} size="xs" variant="orbital" />
                      {resolveEntityVisual(sid).shortName}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Topic */}
            <textarea
              rows={2}
              value={conveneTopic}
              onChange={(e) => setConveneTopic(e.target.value)}
              placeholder={
                conveneMode === "audience"
                  ? "Agenda before The Heavenly Principles..."
                  : "Topic for the Shades to deliberate..."
              }
              aria-label="Convene session topic"
              className="cel-input w-full px-3 py-2 resize-none"
            />

            {/* Auto-Approve Toggle */}
            <label
              className="flex items-start gap-2.5 p-2.5 rounded-[var(--cel-r-control)] border cursor-pointer"
              style={{
                backgroundColor: "var(--cel-elevated)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              <input
                type="checkbox"
                checked={conveneAutoApprove}
                onChange={(e) => setConveneAutoApprove(e.target.checked)}
                className="mt-0.5"
              />
              <div className="space-y-0.5">
                <div
                  className="text-[11.5px] font-medium"
                  style={{ color: "var(--cel-text-1)" }}
                >
                  Autonomous Accord Approval
                </div>
                <div className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                  {conveneMode === "private"
                    ? `${resolveEntityVisual(conveneCaller).name} will review & self-approve the private accord.`
                    : "The Heavenly Principles will autonomously review, approve, or veto the directive."}
                </div>
              </div>
            </label>

            {/* Optional Settings */}
            <div>
              <button
                type="button"
                onClick={() => setConveneShowOpts((v) => !v)}
                className="inline-flex items-center gap-1 text-[11px] hover:underline"
                style={{ color: "var(--cel-text-2)" }}
              >
                {conveneShowOpts ? (
                  <ChevronUp className="w-3.5 h-3.5" />
                ) : (
                  <ChevronDown className="w-3.5 h-3.5" />
                )}
                Options
              </button>
              {conveneShowOpts && (
                <div className="mt-2 flex items-center gap-3">
                  {conveneMode === "audience" ? (
                    <select
                      aria-label="Audience purpose"
                      value={convenePurpose}
                      onChange={(e) => setConvenePurpose(e.target.value)}
                      className="cel-input px-2.5 py-1.5"
                    >
                      <option value="counsel">Counsel</option>
                      <option value="commend">Commend</option>
                      <option value="discipline">Discipline</option>
                      <option value="mediate">Mediate</option>
                    </select>
                  ) : (
                    <label
                      className="inline-flex items-center gap-2 text-[11.5px]"
                      style={{ color: "var(--cel-text-2)" }}
                    >
                      Rounds
                      <select
                        aria-label="Conclave rounds"
                        value={conveneRounds}
                        onChange={(e) => setConveneRounds(Number(e.target.value))}
                        className="cel-input px-2 py-1"
                      >
                        <option value={1}>1</option>
                        <option value={2}>2</option>
                        <option value={3}>3</option>
                      </select>
                    </label>
                  )}
                </div>
              )}
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setActiveModal({ kind: "none" })}
                className="cel-btn px-3.5 py-1.5"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={
                  convening ||
                  conveneInvitees.filter(
                    (s) => conveneMode === "audience" || s !== conveneCaller
                  ).length === 0
                }
                onClick={() => void handleConveneSubmit()}
                className="cel-btn cel-btn-gold px-4 py-1.5 font-semibold"
              >
                <Plus className="w-3.5 h-3.5" />
                {conveneMode === "audience" ? "Summon Shades" : "Convene"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
