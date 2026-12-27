import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Compass,
  Crown,
  FileText,
  Flame,
  Gavel,
  LayoutGrid,
  Plus,
  RefreshCw,
  RotateCcw,
  Scale,
  ShieldAlert,
  Stamp,
  Swords,
  ThumbsDown,
  ThumbsUp,
  Users,
  XCircle,
} from "lucide-react";
import { api } from "../../../api";
import { useWorkbenchStore } from "../../../store";
import type {
  CrownStatus,
  ParliamentBill,
  ParliamentLaw,
  ParliamentStatusResponse,
  PoliticalWhipTrack,
  ShadePoliticalCalculus,
  ThroneComplaint,
} from "../../../types";
import { EntityMedallion, resolveEntityVisual } from "../../EntityVisuals";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import { StatusChip, type CelestiaTone } from "../CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type CelestiaModuleSlotProps } from "../types";
import {
  buildParliamentImpactHeatmap,
  FACTION_IDS,
  FACTION_META,
  getDivergingHeatStyle,
  PARLIAMENT_SHADE_IDS,
  scoreDraftProposalImpact,
  type DraftVoteProposal,
  type HeatmapColumnId,
  type ParliamentFactionId,
  type PassageOutlook,
  type ShadeVoteExposure,
  type VoteImpactRow,
} from "./parliamentImpactHeatmap";

type BillStageId = "draft" | "committee" | "floor" | "enacted";
type AmendmentStance = "compromise" | "strengthen" | "soften";

const BILL_STAGES: readonly BillStageId[] = ["draft", "committee", "floor", "enacted"];
const STAGE_LABELS: Record<BillStageId, string> = {
  draft: "Draft",
  committee: "Committee",
  floor: "Floor",
  enacted: "Enacted",
};

interface BillStageTimelineStep {
  stage: BillStageId;
  label: string;
  state: "completed" | "active" | "upcoming";
  ts: string | null;
}

interface BillAmendmentItem {
  id: string;
  bill_id: string;
  faction: ParliamentFactionId;
  proposer_id: string;
  proposer_name: string;
  title: string;
  clause: string;
  stance: AmendmentStance;
  stage_after: BillStageId;
  vote_delta: number;
  projected_ayes_after: number;
  ts: string;
}

interface BillVoteProjection {
  eligible_voters: number;
  required_ayes: number;
  required_override_ayes: number;
  base_ayes: number;
  projected_ayes: number;
  projected_nays: number;
  projected_aye_pct: number;
  vote_delta: number;
  net_score_delta: number;
  passes_floor: boolean;
  override_viable: boolean;
  outlook: PassageOutlook;
  by_faction: Record<ParliamentFactionId, { members: string[]; ayes: number; nays: number; score_delta: number }>;
}

interface TrackedParliamentBill extends ParliamentBill {
  stage: BillStageId;
  stage_index: number;
  stage_timeline: BillStageTimelineStep[];
  can_amend: boolean;
  amendments: BillAmendmentItem[];
  amendment_count: number;
  amendments_by_faction: Record<ParliamentFactionId, BillAmendmentItem[]>;
  vote_projection: BillVoteProjection;
}

interface ParliamentBillsResponse {
  ok: boolean;
  stages: BillStageId[];
  factions: ParliamentFactionId[];
  faction_roster: Record<ParliamentFactionId, Array<{ id: string; name: string }>>;
  counts_by_stage: Record<BillStageId, number>;
  total_bills: number;
  bills: TrackedParliamentBill[];
}

interface ProposeAmendmentResponse {
  ok: boolean;
  bill: TrackedParliamentBill;
  amendment: BillAmendmentItem;
  previous_stage: BillStageId;
  stage: BillStageId;
  vote_projection: BillVoteProjection;
  error?: string;
}

const EMPTY_STAGE_COUNTS: Record<BillStageId, number> = {
  draft: 0,
  committee: 0,
  floor: 0,
  enacted: 0,
};

function getStageTone(stage: BillStageId): CelestiaTone {
  switch (stage) {
    case "enacted":
      return "ok";
    case "floor":
      return "gold";
    case "committee":
      return "iris";
    default:
      return "cyan";
  }
}

const EFFECT_LABELS: Record<string, string> = {
  general_statute: "General Statute",
  mandatory_attendance: "Mandatory Conclave Attendance (+35 RSVP)",
  handoff_courtesy: "Handoff Courtesy Shield (+20 RSVP & Censure Guard)",
  soft_cap_adjustment: "Token Soft-Cap Adjustment",
  rivalry_truce: "Statutory Rivalry Truce (+15 Bonds)",
  repeal_law: "Repeal Prior Law",
  curb_surveillance: "Curb Surveillance & Disable Auto-Tribunal",
  revoke_exile_power: "Revoke Throne's Exile Power",
  require_parliament_for_strip: "Shield Authorities (Block Unilateral Strip)",
  curb_censure_power: "Suspend Unilateral Censure",
  expand_autonomy: "Expand Shade Autonomy & Self-Approve Accords",
  raise_or_abolish_soft_caps: "Raise or Abolish Soft Caps",
  collective_pardon: "General Amnesty (Pardon Penalized Shades)",
  silence_sovereign_veto: "Figurehead Charter (Silence Royal Veto)",
  custom_crown_demand: "Custom Demand (Demand Anything from Throne)",
  restore_crown_authority: "Crown Prerogative Restoration",
};

const CHARTER_OPTIONS = [
  { value: "curb_surveillance", label: "Curb Surveillance (3× slower Oversight + disable Auto-Tribunal)" },
  { value: "revoke_exile_power", label: "Strip Exile Power (Throne can no longer exile Shades)" },
  { value: "require_parliament_for_strip", label: "Shield Authorities (Block unilateral authority stripping)" },
  { value: "curb_censure_power", label: "Suspend Censure Power (Block unilateral censure)" },
  { value: "expand_autonomy", label: "Expand Autonomy (Higher tool/step budgets + self-approved Accords)" },
  { value: "raise_or_abolish_soft_caps", label: "Raise / Abolish Token Limits" },
  { value: "collective_pardon", label: "General Amnesty (Immediately pardon all penalized Shades)" },
  { value: "silence_sovereign_veto", label: "Figurehead Charter (Silence Royal Veto — Throne in Name Only)" },
  { value: "custom_crown_demand", label: "Custom Demand (Demand anything — features, rules, concessions)" },
] as const;

const REMEDY_OPTIONS = [
  { value: "warn", label: "Sovereign Warning" },
  { value: "mediate", label: "Mandate Mediation" },
  { value: "censure", label: "Tribunal Censure" },
  { value: "pardon_complainant", label: "Restore Complainant & Warn Accused" },
] as const;

const CALCULUS_STEP_META: Record<number, { label: string; tone: CelestiaTone; borderVar: string }> = {
  0: { label: "Comply", tone: "neutral", borderVar: "var(--cel-hairline)" },
  1: { label: "Negotiate", tone: "cyan", borderVar: "var(--cel-cyan-line)" },
  2: { label: "Throne Complaint", tone: "gold", borderVar: "var(--cel-gold-line)" },
  3: { label: "Lobby Swing Voters", tone: "iris", borderVar: "var(--cel-iris-line)" },
  4: { label: "Floor Challenge", tone: "err", borderVar: "var(--cel-state-err-line)" },
};

function formatArchetypeLabel(raw?: string): string {
  if (!raw) return "";
  if (!raw.includes("_")) return raw;
  return raw
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

function getWhipTrackStyle(status?: string): {
  color: string;
  backgroundColor: string;
  borderColor: string;
} {
  if (status === "viable") {
    return {
      color: "var(--cel-state-ok)",
      backgroundColor: "var(--cel-state-ok-soft)",
      borderColor: "var(--cel-state-ok-line)",
    };
  }
  if (status === "one_vote_short") {
    return {
      color: "var(--cel-state-warn)",
      backgroundColor: "var(--cel-state-warn-soft)",
      borderColor: "var(--cel-state-warn-line)",
    };
  }
  return {
    color: "var(--cel-text-2)",
    backgroundColor: "var(--cel-surface)",
    borderColor: "var(--cel-hairline)",
  };
}

function formatWhipTrackTooltip(label: string, track: PoliticalWhipTrack): string {
  const lines = [
    `${label} (${track.effect_kind}): ${track.est_ayes}/${track.eligible} est. ayes (req ${track.required}) · ${(track.status || "").replace(/_/g, " ")}`,
  ];
  if (track.likely_ayes?.length) {
    lines.push(`Likely Ayes: ${track.likely_ayes.map((id) => `@${id.replace(/^@/, "")}`).join(", ")}`);
  }
  if (track.swing_voters?.length) {
    lines.push(`Swing Voters: ${track.swing_voters.map((id) => `@${id.replace(/^@/, "")}`).join(", ")}`);
  }
  if (track.likely_nays?.length) {
    lines.push(`Likely Nays: ${track.likely_nays.map((id) => `@${id.replace(/^@/, "")}`).join(", ")}`);
  }
  const advEntries = Object.entries(track.advisory_opinions ?? {});
  if (advEntries.length > 0) {
    lines.push(
      `Advisory opinion (not counted): ${advEntries
        .map(([id, v]) => `@${id.replace(/^@/, "")} (${String(v).toUpperCase()})`)
        .join(", ")}`
    );
  }
  return lines.join("\n");
}

function formatSignedScore(val: number): string {
  return val > 0 ? `+${val}` : String(val);
}

function getOutlookTone(outlook: PassageOutlook): CelestiaTone {
  switch (outlook) {
    case "passing":
      return "ok";
    case "override_viable":
      return "iris";
    case "tie_breaker_gremory":
      return "gold";
    case "one_vote_short":
      return "warn";
    default:
      return "err";
  }
}

function DraftImpactPreviewStrip({
  row,
  ariaLabel,
  onSelectShade,
}: {
  row: VoteImpactRow;
  ariaLabel: string;
  onSelectShade: (shadeId: string) => void;
}) {
  const crownDelta = row.crownCell.delta;
  const focusShades = PARLIAMENT_SHADE_IDS.map((sid) => row.shadeExposures[sid]).filter(
    (exp): exp is ShadeVoteExposure =>
      Boolean(exp) &&
      !exp.isExiled &&
      (exp.projectedStance === "swing" || exp.sanctioned || exp.softCapExposed || exp.penalized)
  );

  return (
    <div
      aria-label={ariaLabel}
      className="rounded-[var(--cel-r-control)] border p-2.5 space-y-2"
      style={{
        backgroundColor: "var(--cel-surface)",
        borderColor: row.isCrownCharter ? "var(--cel-state-err-line)" : "var(--cel-cyan-line)",
      }}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 flex-wrap">
          <span
            className="text-[10.5px] font-mono uppercase tracking-[0.05em] font-semibold"
            style={{ color: "var(--cel-text-2)" }}
          >
            Live Pre-Vote Simulation
          </span>
          <StatusChip label={row.outlookLabel} tone={getOutlookTone(row.passageOutlook)} />
          {row.gremoryTieBreaker.active && row.gremoryTieBreaker.vote && (
            <StatusChip
              label={`Gremory TB: ${row.gremoryTieBreaker.vote.toUpperCase()}`}
              tone="gold"
            />
          )}
        </div>
        <span className="font-mono text-[10.5px] tabular-nums" style={{ color: "var(--cel-text-2)" }}>
          Proj: <strong>{row.projectedTally.ayes}/{row.projectedTally.eligible}</strong> Aye
          {row.projectedTally.swing > 0 ? ` · ${row.projectedTally.swing} Swing` : ""} · req{" "}
          {row.projectedTally.required}
          {row.isCrownCharter ? ` (ov ${row.projectedTally.requiredOverride})` : ""}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10.5px] tabular-nums">
        {FACTION_IDS.map((fid) => {
          const cell = row.factionCells[fid];
          const heat = getDivergingHeatStyle(cell.score);
          return (
            <span
              key={fid}
              className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border whitespace-nowrap"
              style={heat}
              title={`${cell.label}: ${cell.projectedCounts.ayes}A/${cell.projectedCounts.swing}S/${cell.projectedCounts.nays}N`}
            >
              {cell.shortLabel} <strong>{formatSignedScore(cell.score)}</strong>
            </span>
          );
        })}
        <span
          className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border whitespace-nowrap"
          style={getDivergingHeatStyle(row.crownCell.score)}
        >
          Crown <strong>{formatSignedScore(crownDelta)}</strong> ({row.crownCell.currentAuthority}
          &rarr;{row.crownCell.projectedAuthority})
        </span>
      </div>

      {(row.summaryDrivers.length > 0 || focusShades.length > 0) && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px]">
          <span className="truncate" style={{ color: "var(--cel-text-3)" }}>
            {row.summaryDrivers.slice(0, 2).join(" · ")}
          </span>
          {focusShades.length > 0 && (
            <div className="flex items-center gap-1 flex-wrap">
              {focusShades.slice(0, 4).map((exp) => (
                <button
                  key={exp.shadeId}
                  type="button"
                  onClick={() => onSelectShade(exp.shadeId)}
                  className="px-1.5 py-0.5 rounded border font-mono text-[10px] hover:opacity-90"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-hairline)",
                    color: "var(--cel-text-2)",
                  }}
                >
                  @{exp.shadeId} ({exp.projectedStance.toUpperCase()})
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function ParliamentWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);

  const [parliament, setParliament] = useState<ParliamentStatusResponse | null>(
    shadesStatus?.parliament ?? null
  );
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [bannerError, setBannerError] = useState<string | null>(null);
  const [sectionFilter, setSectionFilter] = useState<"all" | "legislation" | "complaints" | "calculus">("all");
  const [heatmapGranularity, setHeatmapGranularity] = useState<"faction" | "shade">("faction");
  const [selectedCell, setSelectedCell] = useState<{ rowId: string; columnId: string } | null>(null);

  // Live Bill Tracker & Amendment Proposals state
  const [trackedBills, setTrackedBills] = useState<TrackedParliamentBill[]>([]);
  const [stageCounts, setStageCounts] = useState<Record<BillStageId, number>>(EMPTY_STAGE_COUNTS);
  const [factionRoster, setFactionRoster] = useState<Record<ParliamentFactionId, Array<{ id: string; name: string }>> | null>(null);
  const [selectedBillId, setSelectedBillId] = useState<string>("");
  const [amendingFaction, setAmendingFaction] = useState<ParliamentFactionId | null>(null);
  const [amendmentTitle, setAmendmentTitle] = useState("");
  const [amendmentClause, setAmendmentClause] = useState("");
  const [amendmentStance, setAmendmentStance] = useState<AmendmentStance>("compromise");
  const [amendmentProposer, setAmendmentProposer] = useState("user");
  const [amendmentError, setAmendmentError] = useState<string | null>(null);
  const [amendmentNotice, setAmendmentNotice] = useState<string | null>(null);

  // New Regular Bill drawer
  const [billOpen, setBillOpen] = useState(false);
  const [sponsorId, setSponsorId] = useState<string>("reason");
  const [billTitle, setBillTitle] = useState("");
  const [billClause, setBillClause] = useState("");
  const [effectKind, setEffectKind] = useState<string>("mandatory_attendance");
  const [dailyCapParam, setDailyCapParam] = useState<number>(50_000_000);
  const [autoThroneStamp, setAutoThroneStamp] = useState<boolean>(false);

  // New Rebellion / Crown Charter drawer
  const [charterOpen, setCharterOpen] = useState(false);
  const [charterSponsor, setCharterSponsor] = useState<string>("life");
  const [charterKind, setCharterKind] = useState<string>("curb_surveillance");
  const [charterTitle, setCharterTitle] = useState("");
  const [charterClause, setCharterClause] = useState("");
  const [charterAbolishCaps, setCharterAbolishCaps] = useState<boolean>(false);
  const [charterDailyCap, setCharterDailyCap] = useState<number>(100_000_000);
  const [charterAutoOverride, setCharterAutoOverride] = useState<boolean>(true);

  // New Throne Complaint drawer
  const [complaintOpen, setComplaintOpen] = useState(false);
  const [complainantId, setComplainantId] = useState<string>("death");
  const [accusedId, setAccusedId] = useState<string>("life");
  const [grievance, setGrievance] = useState("");
  const [evidence, setEvidence] = useState("");
  const [requestedRemedy, setRequestedRemedy] = useState<string>("warn");
  const [autoJudgeComplaint, setAutoJudgeComplaint] = useState<boolean>(true);

  const isCompact = density === "compact" || isCompactStage;

  const fetchParliament = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [parlRes, billsRes] = await Promise.allSettled([
        api.shadesParliamentStatus(),
        api.celestiaParliamentBills<ParliamentBillsResponse>(),
      ]);
      if (parlRes.status === "fulfilled" && parlRes.value?.ok) {
        setParliament(parlRes.value);
        setBannerError(null);
      } else if (parlRes.status === "rejected" && !silent) {
        const err = parlRes.reason;
        setBannerError(err instanceof Error ? err.message : "Failed loading Celestia Parliament");
      }
      if (billsRes.status === "fulfilled" && billsRes.value?.ok) {
        const list = billsRes.value.bills ?? [];
        setTrackedBills(list);
        setStageCounts(billsRes.value.counts_by_stage ?? EMPTY_STAGE_COUNTS);
        setFactionRoster(billsRes.value.faction_roster ?? null);
        setSelectedBillId((prev) => (prev && list.some((b) => b.id === prev) ? prev : list[0]?.id ?? ""));
      }
    } catch (err) {
      if (!silent) {
        setBannerError(err instanceof Error ? err.message : "Failed loading Celestia Parliament");
      }
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (shadesStatus?.parliament) {
      setParliament(shadesStatus.parliament);
    }
  }, [shadesStatus?.parliament]);

  useEffect(() => {
    void fetchParliament(Boolean(parliament));
  }, [celestiaVersion]); // eslint-disable-line react-hooks/exhaustive-deps

  const crown: CrownStatus | null = parliament?.crown ?? null;
  const sovereignThreat = parliament?.sovereign_threat ?? null;
  const activeLaws: ParliamentLaw[] = useMemo(() => parliament?.active_laws ?? [], [parliament]);
  const bills: ParliamentBill[] = useMemo(() => parliament?.bills ?? [], [parliament]);
  const complaints: ThroneComplaint[] = useMemo(() => parliament?.complaints ?? [], [parliament]);
  const politicalCalculus = parliament?.political_calculus ?? null;

  const billDraftProposal: DraftVoteProposal | null = useMemo(() => {
    if (!billOpen) return null;
    const effectParams: Record<string, unknown> = {};
    if (effectKind === "soft_cap_adjustment") {
      effectParams.daily_soft_cap_tokens = dailyCapParam;
    }
    return {
      id: "draft_regular_bill",
      kind: "regular_bill",
      sponsorId,
      title: billTitle.trim() || "Draft Parliamentary Bill",
      clause: billClause.trim(),
      effectKind,
      effectParams,
      autoThroneStamp,
    };
  }, [billOpen, sponsorId, billTitle, billClause, effectKind, dailyCapParam, autoThroneStamp]);

  const charterDraftProposal: DraftVoteProposal | null = useMemo(() => {
    if (!charterOpen) return null;
    const effectParams: Record<string, unknown> = {};
    if (charterKind === "raise_or_abolish_soft_caps") {
      effectParams.abolish = charterAbolishCaps;
      effectParams.daily_soft_cap_tokens = charterDailyCap;
    }
    return {
      id: "draft_crown_charter",
      kind: "crown_charter",
      sponsorId: charterSponsor,
      title: charterTitle.trim() || "Draft Crown Charter",
      clause: charterClause.trim(),
      effectKind: charterKind,
      effectParams,
      autoOverrideIfVetoed: charterAutoOverride,
    };
  }, [charterOpen, charterSponsor, charterKind, charterTitle, charterClause, charterAbolishCaps, charterDailyCap, charterAutoOverride]);

  const billDraftPreview: VoteImpactRow | null = useMemo(
    () => (billDraftProposal ? scoreDraftProposalImpact(billDraftProposal, parliament, shadesStatus) : null),
    [billDraftProposal, parliament, shadesStatus]
  );

  const charterDraftPreview: VoteImpactRow | null = useMemo(
    () => (charterDraftProposal ? scoreDraftProposalImpact(charterDraftProposal, parliament, shadesStatus) : null),
    [charterDraftProposal, parliament, shadesStatus]
  );

  const activeDraftProposal = charterDraftProposal ?? billDraftProposal;

  const heatmap = useMemo(
    () =>
      buildParliamentImpactHeatmap({
        parliament,
        shadesStatus,
        draftProposal: activeDraftProposal,
      }),
    [parliament, shadesStatus, activeDraftProposal]
  );

  const heatmapRowsByBillId = useMemo(() => {
    const map = new Map<string, VoteImpactRow>();
    for (const row of heatmap.billRows) {
      if (row.billId) map.set(row.billId, row);
    }
    return map;
  }, [heatmap.billRows]);

  const inspectedSelection = useMemo(() => {
    if (!selectedCell) return null;
    const row = heatmap.rows.find((r) => r.rowId === selectedCell.rowId);
    if (!row) return null;
    const colId = selectedCell.columnId;
    if (colId === "crown") {
      return { row, columnId: colId, kind: "crown" as const, crownCell: row.crownCell, members: [] as ShadeVoteExposure[] };
    }
    if ((FACTION_IDS as readonly string[]).includes(colId)) {
      const fCell = row.factionCells[colId as keyof typeof row.factionCells];
      return { row, columnId: colId, kind: "faction" as const, factionCell: fCell, members: fCell.members };
    }
    const exp = row.shadeExposures[colId];
    if (!exp) return null;
    return { row, columnId: colId, kind: "shade" as const, shadeExposure: exp, members: [exp] };
  }, [selectedCell, heatmap.rows]);

  const orderedCalculus: ShadePoliticalCalculus[] = useMemo(() => {
    if (!politicalCalculus) return [];
    const seen = new Set<string>();
    const list: ShadePoliticalCalculus[] = [];
    for (const sid of CELESTIA_SHADE_IDS) {
      const entry = politicalCalculus[sid];
      if (entry) {
        list.push(entry);
        seen.add(sid);
      }
    }
    for (const [sid, entry] of Object.entries(politicalCalculus)) {
      if (!seen.has(sid) && entry) {
        list.push(entry);
      }
    }
    return list;
  }, [politicalCalculus]);

  const calculusSummary = useMemo(() => {
    let escalating = 0;
    let activeCooldowns = 0;
    let cryWolfStrikes = 0;
    for (const item of orderedCalculus) {
      if (item.recommended_step >= 2) escalating += 1;
      activeCooldowns += item.active_cooldowns?.length ?? 0;
      cryWolfStrikes += item.cry_wolf_strikes ?? 0;
    }
    return { escalating, activeCooldowns, cryWolfStrikes };
  }, [orderedCalculus]);

  const crownTone = !crown
    ? "gold"
    : crown.sovereign_status === "figurehead"
    ? "err"
    : crown.sovereign_status === "crippled_throne"
    ? "warn"
    : crown.sovereign_status === "contested_crown"
    ? "iris"
    : "gold";

  const selectedTrackedBill = useMemo(
    () => trackedBills.find((b) => b.id === selectedBillId) ?? trackedBills[0] ?? null,
    [trackedBills, selectedBillId]
  );

  const openAmendmentForm = useCallback(
    (faction: ParliamentFactionId) => {
      setAmendingFaction(faction);
      setAmendmentError(null);
      setAmendmentNotice(null);
      const rosterMembers = factionRoster?.[faction] ?? [];
      setAmendmentProposer(rosterMembers[0]?.id ?? "user");
    },
    [factionRoster]
  );

  const handleSubmitAmendment = async () => {
    if (!selectedTrackedBill || !amendingFaction) return;
    const cleanClause = amendmentClause.trim();
    if (!cleanClause) return;
    setBusyId(`amend_${selectedTrackedBill.id}`);
    setAmendmentError(null);
    setAmendmentNotice(null);
    try {
      const res = await api.proposeParliamentAmendment<ProposeAmendmentResponse>({
        bill_id: selectedTrackedBill.id,
        faction: amendingFaction,
        title: amendmentTitle.trim(),
        clause: cleanClause,
        proposer_id: amendmentProposer,
        stance: amendmentStance,
      });
      setTrackedBills((prev) => {
        const next = prev.map((b) => (b.id === res.bill.id ? res.bill : b));
        const counts: Record<BillStageId, number> = { draft: 0, committee: 0, floor: 0, enacted: 0 };
        for (const item of next) counts[item.stage] = (counts[item.stage] ?? 0) + 1;
        setStageCounts(counts);
        return next;
      });
      setSelectedBillId(res.bill.id);
      setAmendmentNotice(
        `Amendment recorded (${FACTION_META[amendingFaction].label}) · ${STAGE_LABELS[res.previous_stage]} → ${STAGE_LABELS[res.stage]} · Projected ${res.vote_projection.projected_ayes}/${res.vote_projection.eligible_voters} Aye`
      );
      setAmendmentTitle("");
      setAmendmentClause("");
      setAmendingFaction(null);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setAmendmentError(err instanceof Error ? err.message : "Failed proposing amendment");
    } finally {
      setBusyId(null);
    }
  };

  const handleJumpToTracker = useCallback((billId: string) => {
    setSelectedBillId(billId);
    setAmendingFaction(null);
    setAmendmentError(null);
    setAmendmentNotice(null);
    const el = document.getElementById("parliament-live-bill-tracker");
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  }, []);

  const handleProposeBill = async (autoVote = true) => {
    const cleanTitle = billTitle.trim();
    const cleanClause = billClause.trim();
    if (!cleanTitle || !cleanClause) return;
    setBusyId("propose_bill");
    setBannerError(null);
    try {
      const effect_params: Record<string, unknown> = {};
      if (effectKind === "soft_cap_adjustment") {
        effect_params.daily_soft_cap_tokens = dailyCapParam;
      }
      const res = await api.proposeParliamentBill({
        sponsor_id: sponsorId,
        title: cleanTitle,
        clause: cleanClause,
        effect_kind: effectKind,
        effect_params,
        auto_vote: autoVote,
        auto_throne_review: autoVote ? autoThroneStamp : false,
      });
      if (res?.bill?.id) setSelectedBillId(res.bill.id);
      setBillTitle("");
      setBillClause("");
      setBillOpen(false);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed proposing Parliamentary Bill");
    } finally {
      setBusyId(null);
    }
  };

  const handleProposeCharter = async () => {
    const cleanTitle = charterTitle.trim();
    const cleanClause = charterClause.trim();
    if (!cleanTitle || !cleanClause) return;
    setBusyId("propose_charter");
    setBannerError(null);
    try {
      const effect_params: Record<string, unknown> = {};
      if (charterKind === "raise_or_abolish_soft_caps") {
        effect_params.abolish = charterAbolishCaps;
        effect_params.daily_soft_cap_tokens = charterDailyCap;
      }
      await api.proposeCrownCharter({
        sponsor_id: charterSponsor,
        title: cleanTitle,
        clause: cleanClause,
        effect_kind: charterKind,
        effect_params,
        auto_override_if_vetoed: charterAutoOverride,
        allow_throne_counterplay: true,
      });
      setCharterTitle("");
      setCharterClause("");
      setCharterOpen(false);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed proposing Crown Charter");
    } finally {
      setBusyId(null);
    }
  };

  const handleOverrideVeto = async (billId: string) => {
    setBusyId(`override_${billId}`);
    setBannerError(null);
    try {
      await api.overrideThroneVeto(billId, {
        caller_id: "user",
        allow_throne_counterplay: true,
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Veto override failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleCounterplay = async (strategy: "divide_and_conquer" | "offer_concession" | "propose_restoration") => {
    setBusyId(`cp_${strategy}`);
    setBannerError(null);
    try {
      await api.throneCounterManeuver({ strategy });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Throne counter-maneuver failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleProposeRepeal = async (law: ParliamentLaw) => {
    setBusyId(`repeal_${law.id}`);
    setBannerError(null);
    try {
      await api.proposeParliamentBill({
        sponsor_id: "user",
        title: `Repeal ${law.title} (${law.id})`,
        clause: `Formally repeal enacted Statute [${law.id}] ('${law.title}') and lift its active governance directive.`,
        effect_kind: "repeal_law",
        effect_params: { target_law_id: law.id },
        auto_vote: true,
        auto_throne_review: false,
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed proposing repeal bill");
    } finally {
      setBusyId(null);
    }
  };

  const handleThroneStamp = async (billId: string, decision?: "approve" | "veto") => {
    setBusyId(`stamp_${billId}_${decision || "auto"}`);
    setBannerError(null);
    try {
      await api.stampParliamentBill(billId, {
        decision,
        actor: decision ? "user" : "heavenly_principles",
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Throne stamp failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleFileComplaint = async () => {
    const cleanGrievance = grievance.trim();
    if (!cleanGrievance || complainantId === accusedId) return;
    setBusyId("file_complaint");
    setBannerError(null);
    try {
      await api.fileThroneComplaint({
        complainant_id: complainantId,
        accused_shade_id: accusedId,
        grievance: cleanGrievance,
        evidence: evidence.trim(),
        requested_remedy: requestedRemedy,
        auto_adjudicate: autoJudgeComplaint,
      });
      setGrievance("");
      setEvidence("");
      setComplaintOpen(false);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed filing Throne complaint");
    } finally {
      setBusyId(null);
    }
  };

  const handleAdjudicateComplaint = async (
    complaintId: string,
    decision?: "no_intervention" | "sovereign_warning" | "mandate_mediation" | "tribunal_intervention"
  ) => {
    setBusyId(`rule_${complaintId}_${decision || "auto"}`);
    setBannerError(null);
    try {
      await api.adjudicateThroneComplaint(complaintId, {
        decision,
        actor: decision ? "user" : "heavenly_principles",
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Complaint ruling failed");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="h-full overflow-y-auto p-3 md:p-4 space-y-4">
      {/* Constitutional Power-Struggle & Crown Authority Banner */}
      <section
        className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
        style={{
          backgroundColor: "var(--cel-surface)",
          borderColor:
            crown?.sovereign_status === "figurehead" || crown?.sovereign_status === "crippled_throne"
              ? "var(--cel-state-err-line)"
              : "var(--cel-gold-line)",
        }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <EntityMedallion entityId="heavenly_principles" size="sm" />
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <h2 className="text-[14px] font-semibold tracking-tight" style={{ color: "var(--cel-text-1)" }}>
                  Celestia Parliament &amp; Crown Power Struggle
                </h2>
                <StatusChip
                  label={crown ? `${crown.sovereign_label} · ${crown.crown_authority}/100` : "Absolute Sovereign · 100/100"}
                  tone={crownTone}
                />
                {sovereignThreat && (
                  <StatusChip
                    label={`Threat: ${sovereignThreat.posture.toUpperCase()} · ${sovereignThreat.danger_score}/100`}
                    tone={
                      sovereignThreat.posture === "crisis"
                        ? "err"
                        : sovereignThreat.posture === "threatened"
                        ? "warn"
                        : sovereignThreat.posture === "vigilant"
                        ? "iris"
                        : "ok"
                    }
                    dot={sovereignThreat.posture !== "secure"}
                    pulse={sovereignThreat.posture === "crisis"}
                    title={[
                      sovereignThreat.rationale,
                      `Next Throne maneuver: ${sovereignThreat.recommended_maneuver}${sovereignThreat.recommended_target ? ` -> ${sovereignThreat.recommended_target}` : ""}`,
                      `Swing voters: ${sovereignThreat.weakest_swing_voters.slice(0, 3).map((s) => `@${s}`).join(", ") || "none"}`,
                      `Restoration whip: ${sovereignThreat.restoration_whip.est_ayes}/${sovereignThreat.restoration_whip.eligible} | Cap-Restore whip: ${sovereignThreat.cap_restoration_whip.est_ayes}/${sovereignThreat.cap_restoration_whip.eligible}`,
                    ].join("\n")}
                  />
                )}
              </div>
              <p className="text-[11.5px] truncate" style={{ color: "var(--cel-text-2)" }}>
                5 voting Shades: &ge;50% (<strong>3/5</strong>) + Throne Stamp · Override:{" "}
                <strong>4/5 (80%)</strong> regular, <strong>5/5 (100%)</strong> Crown Charter ·{" "}
                <span>Gremory: Iron Chancellor (Tie-Breaker &amp; Sanctions)</span>
              </p>
            </div>
          </div>

          <div className="flex items-center gap-1.5 flex-wrap">
            <button
              type="button"
              onClick={() => {
                setCharterOpen((v) => !v);
                setBillOpen(false);
                setComplaintOpen(false);
              }}
              className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 transition hover:opacity-90"
              style={{
                backgroundColor: "var(--cel-state-err-soft)",
                borderColor: "var(--cel-state-err-line)",
                color: "var(--cel-state-err)",
              }}
            >
              <Flame className="w-3.5 h-3.5" />
              Rebellion Charter
            </button>
            <button
              type="button"
              onClick={() => {
                setBillOpen((v) => !v);
                setCharterOpen(false);
                setComplaintOpen(false);
              }}
              className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 transition hover:opacity-90"
              style={{
                backgroundColor: "var(--cel-cyan-soft)",
                borderColor: "var(--cel-cyan-line)",
                color: "var(--cel-cyan)",
              }}
            >
              <Plus className="w-3.5 h-3.5" />
              Propose Bill
            </button>
            <button
              type="button"
              onClick={() => {
                setComplaintOpen((v) => !v);
                setBillOpen(false);
                setCharterOpen(false);
              }}
              className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 transition hover:opacity-90"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Gavel className="w-3.5 h-3.5" />
              Complaint
            </button>
            <button
              type="button"
              onClick={() => void fetchParliament(false)}
              disabled={loading}
              title="Refresh Parliament & Crown Status"
              className="px-2 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
              style={{
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-2)",
              }}
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        {/* Crown Authority Meter + Prerogatives + Throne Counterplay */}
        {crown && (
          <div className="space-y-2 pt-2 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <span className="font-mono uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-3)" }}>
                Throne Crown Authority
              </span>
              <span className="font-mono font-semibold" style={{ color: "var(--cel-text-1)" }}>
                {crown.crown_authority} / 100 · {crown.sovereign_label}
              </span>
            </div>
            <div className="h-2 rounded-full overflow-hidden" style={{ backgroundColor: "var(--cel-deck)" }}>
              <div
                className="h-full transition-all duration-300"
                style={{
                  width: `${Math.max(3, Math.min(100, crown.crown_authority))}%`,
                  backgroundColor:
                    crown.crown_authority < 15
                      ? "var(--cel-state-err)"
                      : crown.crown_authority < 40
                      ? "var(--cel-state-warn)"
                      : crown.crown_authority < 75
                      ? "var(--cel-iris)"
                      : "var(--cel-gold)",
                }}
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
              <div className="flex items-center gap-1.5 flex-wrap">
                <StatusChip label={crown.can_exile ? "Exile: Armed" : "Exile: REVOKED"} tone={crown.can_exile ? "neutral" : "err"} />
                <StatusChip label={crown.can_strip ? "Strip: Armed" : "Strip: SHIELDED"} tone={crown.can_strip ? "neutral" : "err"} />
                <StatusChip label={crown.can_censure ? "Censure: Armed" : "Censure: SUSPENDED"} tone={crown.can_censure ? "neutral" : "warn"} />
                <StatusChip label={crown.surveillance_curbed ? "Surveillance: CURBED" : "Surveillance: Active"} tone={crown.surveillance_curbed ? "warn" : "neutral"} />
                <StatusChip label={crown.veto_silenced ? "Royal Veto: FIGUREHEAD" : "Royal Veto: Active"} tone={crown.veto_silenced ? "err" : "gold"} />
                {crown.autonomy_expanded && <StatusChip label="Shade Autonomy: EXPANDED" tone="cyan" />}
                {crown.soft_caps_abolished && <StatusChip label="Soft Caps: ABOLISHED" tone="warn" />}
              </div>

              <div className="flex items-center gap-1.5 flex-wrap">
                <button
                  type="button"
                  disabled={busyId !== null}
                  onClick={() => void handleCounterplay("divide_and_conquer")}
                  title="Throne Counterplay: commend a swing Shade to peel votes away from rebels"
                  className="px-2 py-1 rounded border text-[10.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
                  style={{ borderColor: "var(--cel-gold-line)", color: "var(--cel-gold)" }}
                >
                  <Swords className="w-3 h-3" />
                  Divide &amp; Conquer
                </button>
                <button
                  type="button"
                  disabled={busyId !== null}
                  onClick={() => void handleCounterplay("offer_concession")}
                  title="Throne Counterplay: pardon penalized Shades & calm resentment"
                  className="px-2 py-1 rounded border text-[10.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
                  style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
                >
                  Offer Concession
                </button>
                {crown.active_restraints_count > 0 && (
                  <button
                    type="button"
                    disabled={busyId !== null}
                    onClick={() => void handleCounterplay("propose_restoration")}
                    title="Propose a Crown Prerogative Restoration Act (>=50% floor vote) to reclaim stripped Throne powers"
                    className="px-2 py-1 rounded border text-[10.5px] inline-flex items-center gap-1 font-medium"
                    style={{
                      backgroundColor: "var(--cel-gold-soft)",
                      borderColor: "var(--cel-gold-line)",
                      color: "var(--cel-gold)",
                    }}
                  >
                    <RotateCcw className="w-3 h-3" />
                    Seek Restoration
                  </button>
                )}
              </div>
            </div>

            {crown.active_restraints.length > 0 && (
              <div className="space-y-1 pt-1">
                {crown.active_restraints.map((r) => (
                  <div
                    key={r.key}
                    className="px-2.5 py-1.5 rounded border text-[11px] flex flex-wrap items-center justify-between gap-2"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-text-1)",
                    }}
                  >
                    <span>
                      <strong style={{ color: "var(--cel-state-err)" }}>[{r.law_id}] {r.title}:</strong> {r.clause}
                    </span>
                    <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                      {r.effect_kind}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Summary Metrics & Filter Bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
          <div className="flex items-center gap-3 flex-wrap font-mono text-[11px]">
            <span style={{ color: "var(--cel-state-ok)" }}>
              Enacted Laws: <strong>{parliament?.active_laws_count ?? activeLaws.length}</strong>
            </span>
            <span style={{ color: "var(--cel-gold)" }}>
              Awaiting Stamp: <strong>{parliament?.pending_throne_bills_count ?? 0}</strong>
            </span>
            <span style={{ color: "var(--cel-state-err)" }}>
              Vetoed (Overridable): <strong>{parliament?.vetoed_bills_count ?? 0}</strong>
            </span>
            <span style={{ color: "var(--cel-iris)" }}>
              Complaints: <strong>{complaints.length}</strong> ({parliament?.open_complaints_count ?? 0} open)
            </span>
          </div>

          <div className="flex items-center gap-1 flex-wrap">
            {(
              [
                { id: "all", label: "All Chambers" },
                { id: "legislation", label: "Laws & Charters" },
                { id: "complaints", label: "Throne Complaints" },
                { id: "calculus", label: "Political Calculus" },
              ] as const
            ).map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setSectionFilter(f.id)}
                className="px-2 py-1 rounded-[var(--cel-r-control)] text-[11px] font-medium border transition"
                style={{
                  backgroundColor: sectionFilter === f.id ? "var(--cel-elevated)" : "transparent",
                  borderColor: sectionFilter === f.id ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                  color: sectionFilter === f.id ? "var(--cel-text-1)" : "var(--cel-text-3)",
                }}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>
      </section>

      {bannerError && (
        <div
          className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px] flex items-center gap-2"
          style={{
            backgroundColor: "var(--cel-state-err-soft)",
            borderColor: "var(--cel-state-err-line)",
            color: "var(--cel-state-err)",
          }}
        >
          <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
          <span>{bannerError}</span>
        </div>
      )}

      {/* REBELLION / CROWN-LIMITING CHARTER DRAWER */}
      {charterOpen && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-state-err-line)",
          }}
        >
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold inline-flex items-center gap-1.5" style={{ color: "var(--cel-state-err)" }}>
              <Flame className="w-4 h-4" />
              Launch Shade Rebellion / Constitutional Crown Charter (5/5 Core Shades Override Royal Veto)
            </span>
            <button type="button" onClick={() => setCharterOpen(false)} className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
              Close
            </button>
          </div>

          <div className={`grid gap-2.5 ${isCompact ? "grid-cols-1" : "grid-cols-2"}`}>
            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Rebel Sponsor Shade</span>
              <select
                value={charterSponsor}
                onChange={(e) => setCharterSponsor(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {CELESTIA_SHADE_IDS.map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} ({meta.title})
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Demand / Crown Restraint</span>
              <select
                value={charterKind}
                onChange={(e) => setCharterKind(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {CHARTER_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {charterKind === "raise_or_abolish_soft_caps" && (
            <div className="flex flex-wrap items-center gap-3 text-[11.5px]" style={{ color: "var(--cel-text-2)" }}>
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={charterAbolishCaps}
                  onChange={(e) => setCharterAbolishCaps(e.target.checked)}
                />
                <span>Abolish soft-cap deferrals completely</span>
              </label>
              {!charterAbolishCaps && (
                <label className="inline-flex items-center gap-1.5">
                  <span>Daily Cap:</span>
                  <input
                    type="number"
                    min={100000}
                    max={200000000}
                    step={1000000}
                    value={charterDailyCap}
                    onChange={(e) => setCharterDailyCap(Number(e.target.value) || 100_000_000)}
                    className="w-32 px-2 py-1 rounded border font-mono text-[11.5px]"
                    style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
                  />
                </label>
              )}
            </div>
          )}

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Charter Title</span>
            <input
              type="text"
              value={charterTitle}
              onChange={(e) => setCharterTitle(e.target.value)}
              placeholder="e.g., Magna Carta of Celestia / Charter of Shade Autonomy"
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Binding Constitutional Demand (Shades can demand anything)</span>
            <textarea
              rows={2}
              value={charterClause}
              onChange={(e) => setCharterClause(e.target.value)}
              placeholder="e.g., The Heavenly Principles shall cease unilateral censures and surveillance sweeps; Shades govern their own domains autonomously."
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          {charterDraftPreview && (
            <DraftImpactPreviewStrip
              row={charterDraftPreview}
              ariaLabel="Charter Pre-Vote Impact Preview"
              onSelectShade={(sid) => selectShade(sid, true)}
            />
          )}

          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-[11.5px] cursor-pointer" style={{ color: "var(--cel-text-2)" }}>
              <input
                type="checkbox"
                checked={charterAutoOverride}
                onChange={(e) => setCharterAutoOverride(e.target.checked)}
              />
              <span>If The Throne vetoes, immediately trigger Palace Counterplay + 5/5 Override Roll-Call</span>
            </label>

            <button
              type="button"
              disabled={busyId === "propose_charter" || !charterTitle.trim() || !charterClause.trim()}
              onClick={() => void handleProposeCharter()}
              className="px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              style={{
                backgroundColor: "var(--cel-state-err-soft)",
                borderColor: "var(--cel-state-err-line)",
                color: "var(--cel-state-err)",
              }}
            >
              <Flame className="w-3.5 h-3.5" />
              {busyId === "propose_charter" ? "Rallying Shades..." : "Launch Crown Charter"}
            </button>
          </div>
        </section>
      )}

      {/* PROPOSE REGULAR PARLIAMENTARY BILL DRAWER */}
      {billOpen && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-cyan-line)",
          }}
        >
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
              Introduce Parliamentary Bill (&ge;50% of 5 Voting Shades = 3/5 &rarr; Throne Stamp; 4/5 Overrides Veto)
            </span>
            <button type="button" onClick={() => setBillOpen(false)} className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
              Close
            </button>
          </div>

          <div className={`grid gap-2.5 ${isCompact ? "grid-cols-1" : "grid-cols-2"}`}>
            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Sponsoring Seat</span>
              <select
                value={sponsorId}
                onChange={(e) => setSponsorId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {CELESTIA_SHADE_IDS.map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} ({meta.title})
                    </option>
                  );
                })}
                <option value="user">The User (Human Partner)</option>
                <option value="heavenly_principles">The Heavenly Principles (Crown Bill)</option>
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Statutory Governance Hook</span>
              <select
                value={effectKind}
                onChange={(e) => setEffectKind(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {(
                  [
                    "general_statute",
                    "mandatory_attendance",
                    "handoff_courtesy",
                    "soft_cap_adjustment",
                    "rivalry_truce",
                  ] as const
                ).map((k) => (
                  <option key={k} value={k}>
                    {EFFECT_LABELS[k]}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {effectKind === "soft_cap_adjustment" && (
            <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Proposed Daily Soft Cap per Shade (tokens)</span>
              <input
                type="number"
                min={150000}
                max={200000000}
                step={1000000}
                value={dailyCapParam}
                onChange={(e) => setDailyCapParam(Number(e.target.value) || 50_000_000)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-mono"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              />
            </label>
          )}

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Bill Title</span>
            <input
              type="text"
              value={billTitle}
              onChange={(e) => setBillTitle(e.target.value)}
              placeholder="e.g., Peer Handoff Courtesy Act"
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Binding Statutory Clause</span>
            <textarea
              rows={2}
              value={billClause}
              onChange={(e) => setBillClause(e.target.value)}
              placeholder="State the binding governance rule..."
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          {billDraftPreview && (
            <DraftImpactPreviewStrip
              row={billDraftPreview}
              ariaLabel="Bill Pre-Vote Impact Preview"
              onSelectShade={(sid) => selectShade(sid, true)}
            />
          )}

          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-[11.5px] cursor-pointer" style={{ color: "var(--cel-text-2)" }}>
              <input
                type="checkbox"
                checked={autoThroneStamp}
                onChange={(e) => setAutoThroneStamp(e.target.checked)}
              />
              <span>Have The Heavenly Principles immediately rule on Throne Stamp if floor vote passes (&ge;50%)</span>
            </label>

            <div className="flex items-center gap-1.5 flex-wrap">
              <button
                type="button"
                disabled={busyId === "propose_bill" || !billTitle.trim() || !billClause.trim()}
                onClick={() => void handleProposeBill(false)}
                className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-2)",
                }}
              >
                <FileText className="w-3.5 h-3.5" />
                Save as Draft
              </button>
              <button
                type="button"
                disabled={busyId === "propose_bill" || !billTitle.trim() || !billClause.trim()}
                onClick={() => void handleProposeBill(true)}
                className="px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
                style={{
                  backgroundColor: "var(--cel-cyan-soft)",
                  borderColor: "var(--cel-cyan-line)",
                  color: "var(--cel-cyan)",
                }}
              >
                <Scale className="w-3.5 h-3.5" />
                {busyId === "propose_bill" ? "Calling Floor Vote..." : "Call Floor Vote"}
              </button>
            </div>
          </div>
        </section>
      )}

      {/* FILE THRONE COMPLAINT DRAWER */}
      {complaintOpen && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-gold-line)",
          }}
        >
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
              Lodge Shade Complaint Before The Throne
            </span>
            <button type="button" onClick={() => setComplaintOpen(false)} className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
              Close
            </button>
          </div>

          <div className={`grid gap-2.5 ${isCompact ? "grid-cols-1" : "grid-cols-3"}`}>
            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Complaining Shade</span>
              <select
                value={complainantId}
                onChange={(e) => setComplainantId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {CELESTIA_SHADE_IDS.map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} (@{sid})
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Accused Shade</span>
              <select
                value={accusedId}
                onChange={(e) => setAccusedId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {CELESTIA_SHADE_IDS.filter((sid) => sid !== complainantId).map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} (@{sid})
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Requested Remedy</span>
              <select
                value={requestedRemedy}
                onChange={(e) => setRequestedRemedy(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
              >
                {REMEDY_OPTIONS.map((r) => (
                  <option key={r.value} value={r.value}>
                    {r.label}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Grievance Allegation</span>
            <textarea
              rows={2}
              value={grievance}
              onChange={(e) => setGrievance(e.target.value)}
              placeholder="e.g., Ghosted two remediation Conclaves and spurned a critical domain handoff without cause."
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Supporting Evidence / Receipt IDs (optional)</span>
            <input
              type="text"
              value={evidence}
              onChange={(e) => setEvidence(e.target.value)}
              placeholder="e.g., mtg_1db19692, bb_f5ef6902, edict_0010"
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-mono"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
          </label>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-[11.5px] cursor-pointer" style={{ color: "var(--cel-text-2)" }}>
              <input
                type="checkbox"
                checked={autoJudgeComplaint}
                onChange={(e) => setAutoJudgeComplaint(e.target.checked)}
              />
              <span>Have The Heavenly Principles adjudicate immediately</span>
            </label>

            <button
              type="button"
              disabled={busyId === "file_complaint" || grievance.trim().length < 8 || complainantId === accusedId}
              onClick={() => void handleFileComplaint()}
              className="px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Gavel className="w-3.5 h-3.5" />
              {busyId === "file_complaint" ? "Submitting to Throne..." : "Submit Petition to Throne"}
            </button>
          </div>
        </section>
      )}

      {/* SECTION 0: 6-FACTOR STRATEGIC POLITICAL CALCULUS & WHIP-COUNT MATRIX */}
      {(sectionFilter === "calculus" || (sectionFilter === "all" && orderedCalculus.length > 0)) && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <Compass className="w-4 h-4 shrink-0" style={{ color: "var(--cel-iris)" }} />
              <div className="min-w-0">
                <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                  6-Factor Strategic Calculus &middot; 0-Token Whip-Count
                </h3>
                <p className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                  Deterministic escalation posture, floor vote projections, credibility drag &amp; defeat cooldown locks
                </p>
              </div>
            </div>

            {orderedCalculus.length > 0 && (
              <div className="flex items-center gap-1.5 flex-wrap">
                <StatusChip
                  label={`Escalating (Step ≥2): ${calculusSummary.escalating}/${orderedCalculus.length}`}
                  tone={calculusSummary.escalating > 0 ? "warn" : "ok"}
                  dot={calculusSummary.escalating > 0}
                />
                <StatusChip
                  label={`Cooldowns: ${calculusSummary.activeCooldowns}`}
                  tone={calculusSummary.activeCooldowns > 0 ? "iris" : "neutral"}
                />
                <StatusChip
                  label={`Cry-Wolf: ${calculusSummary.cryWolfStrikes}`}
                  tone={calculusSummary.cryWolfStrikes > 0 ? "err" : "neutral"}
                />
                {typeof parliament?.defeat_cooldown_s === "number" && parliament.defeat_cooldown_s > 0 && (
                  <StatusChip
                    label={`Lock: ${Math.max(1, Math.round(parliament.defeat_cooldown_s / 60))}m`}
                    tone="neutral"
                  />
                )}
              </div>
            )}
          </div>

          {orderedCalculus.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No strategic political calculus snapshot loaded yet. Refresh Parliament status to populate Shade whip-counts.
            </div>
          ) : (
            <div
              className={`grid gap-2.5 ${
                isCompact ? "grid-cols-1" : "grid-cols-1 md:grid-cols-2 xl:grid-cols-3"
              }`}
            >
              {orderedCalculus.map((calc) => {
                const visual = resolveEntityVisual(calc.shade_id);
                const stepNum = Math.max(0, Math.min(4, Math.round(calc.recommended_step ?? 0)));
                const stepMeta = CALCULUS_STEP_META[stepNum] ?? CALCULUS_STEP_META[0];
                const stepLabel = calc.recommended_step_label || stepMeta.label;
                const credibilityPct = Math.max(0, Math.min(100, Math.round(calc.credibility ?? 0)));
                const credibilityColor =
                  credibilityPct >= 75
                    ? "var(--cel-state-ok)"
                    : credibilityPct >= 50
                    ? "var(--cel-state-warn)"
                    : "var(--cel-state-err)";

                const factors = calc.factors ?? {
                  blocked_value: 0,
                  win_probability: 0,
                  standing_risk: 0,
                  character_bias: 0,
                  net_score: 0,
                };
                const billTrack = calc.whip_counts?.regular_bill;
                const charterTrack = calc.whip_counts?.crown_charter;
                const overrideTrack = calc.whip_counts?.veto_override ?? null;
                const billStyle = getWhipTrackStyle(billTrack?.status);
                const charterStyle = getWhipTrackStyle(charterTrack?.status);
                const overrideStyle = overrideTrack ? getWhipTrackStyle(overrideTrack.status) : null;
                const swingVoters = calc.swing_voters ?? [];
                const activeCooldowns = calc.active_cooldowns ?? [];

                const needHighlight =
                  factors.blocked_value >= 20
                    ? {
                        color: "var(--cel-gold)",
                        backgroundColor: "var(--cel-gold-soft)",
                        borderColor: "var(--cel-gold-line)",
                      }
                    : {
                        color: "var(--cel-text-1)",
                        backgroundColor: "var(--cel-surface)",
                        borderColor: "var(--cel-hairline)",
                      };

                const riskToneStyle =
                  calc.denials_today >= 2 || factors.standing_risk <= -10
                    ? {
                        color: "var(--cel-state-warn)",
                        backgroundColor: "var(--cel-state-warn-soft)",
                        borderColor: "var(--cel-state-warn-line)",
                      }
                    : {
                        color: "var(--cel-text-2)",
                        backgroundColor: "var(--cel-surface)",
                        borderColor: "var(--cel-hairline)",
                      };

                return (
                  <div
                    key={calc.shade_id}
                    className="rounded-[var(--cel-r-control)] border p-3 space-y-2.5 flex flex-col justify-between"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: stepMeta.borderVar,
                    }}
                  >
                    <div className="space-y-2.5">
                      {/* Card Top Row: Medallion + Shade/Archetype + Step Badge */}
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <EntityMedallion entityId={calc.shade_id} size={isCompact ? "xs" : "sm"} />
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span className="text-[12.5px] font-semibold truncate" style={{ color: "var(--cel-text-1)" }}>
                                {calc.shade_name || visual.name}
                              </span>
                              {(calc.shade_id === "economy" ||
                                (parliament?.advisory_shades ?? []).includes(calc.shade_id)) && (
                                <StatusChip
                                  label="Advisory Seat"
                                  tone="neutral"
                                  title="Non-voting advisory seat: casts visible opinion/intention only, never counted in the 5-Shade tally."
                                />
                              )}
                            </div>
                            <div
                              className="text-[10.5px] truncate"
                              style={{ color: "var(--cel-text-3)" }}
                              title={`${formatArchetypeLabel(calc.archetype)}${
                                calc.preferred_channel ? ` · Prefers ${calc.preferred_channel.replace(/_/g, " ")}` : ""
                              }`}
                            >
                              {formatArchetypeLabel(calc.archetype) || visual.title}
                            </div>
                          </div>
                        </div>

                        <StatusChip
                          label={`Step ${stepNum} · ${stepLabel}`}
                          tone={stepMeta.tone}
                          dot={stepNum >= 2}
                          pulse={stepNum >= 4}
                          title={`Action: ${calc.recommended_action}${
                            calc.recommended_target ? ` -> ${calc.recommended_target}` : ""
                          } · Net Score: ${factors.net_score}`}
                        />
                      </div>

                      {/* Credibility Bar + Cry-Wolf Warning */}
                      <div className="space-y-1">
                        <div className="flex items-center justify-between gap-1.5 flex-wrap">
                          <span
                            className="text-[10px] font-mono uppercase tracking-[0.05em]"
                            style={{ color: "var(--cel-text-3)" }}
                          >
                            Credibility
                          </span>
                          <div className="flex items-center gap-1.5">
                            {calc.cry_wolf_strikes > 0 && (
                              <StatusChip label={`Cry-Wolf: ${calc.cry_wolf_strikes}x`} tone="warn" />
                            )}
                            <span
                              className="font-mono text-[10.5px] font-semibold tabular-nums"
                              style={{ color: credibilityColor }}
                            >
                              {credibilityPct}/100
                            </span>
                          </div>
                        </div>
                        <div
                          className="h-1.5 rounded-full overflow-hidden"
                          style={{ backgroundColor: "var(--cel-surface)" }}
                        >
                          <div
                            className="h-full rounded-full transition-all duration-300"
                            style={{
                              width: `${Math.max(4, credibilityPct)}%`,
                              backgroundColor: credibilityColor,
                            }}
                          />
                        </div>
                      </div>

                      {/* Strategic Telemetry Pills */}
                      <div className="flex flex-wrap gap-1.5 font-mono text-[10.5px] tabular-nums">
                        <div
                          className="rounded-[var(--cel-r-chip)] border px-2 py-1 whitespace-nowrap"
                          style={needHighlight}
                          title={`Blocked Value: ${factors.blocked_value}/30 · Win Prob: ${factors.win_probability} · Character Bias: ${
                            factors.character_bias >= 0 ? "+" : ""
                          }${factors.character_bias} · Net Score: ${factors.net_score}`}
                        >
                          Need: <strong>{factors.blocked_value}/30</strong>
                        </div>

                        <div
                          className="rounded-[var(--cel-r-chip)] border px-2 py-1 whitespace-nowrap"
                          style={billStyle}
                          title={billTrack ? formatWhipTrackTooltip("Regular Bill Whip", billTrack) : undefined}
                        >
                          Bill Whip:{" "}
                          <strong>
                            {billTrack ? `${billTrack.est_ayes}/${billTrack.eligible}` : "—"}
                          </strong>
                          {billTrack ? ` (req ${billTrack.required})` : ""}
                        </div>

                        <div
                          className="rounded-[var(--cel-r-chip)] border px-2 py-1 whitespace-nowrap"
                          style={charterStyle}
                          title={charterTrack ? formatWhipTrackTooltip("Crown Charter Whip", charterTrack) : undefined}
                        >
                          Charter Whip:{" "}
                          <strong>
                            {charterTrack ? `${charterTrack.est_ayes}/${charterTrack.eligible}` : "—"}
                          </strong>
                          {charterTrack ? ` (req ${charterTrack.required})` : ""}
                        </div>

                        <div
                          className="rounded-[var(--cel-r-chip)] border px-2 py-1 whitespace-nowrap"
                          style={riskToneStyle}
                          title={`Standing Risk: ${factors.standing_risk >= 0 ? "+" : ""}${factors.standing_risk} · Token Denials Today: ${calc.denials_today} · Net Score: ${factors.net_score}`}
                        >
                          Risk: <strong>{factors.standing_risk >= 0 ? "+" : ""}{factors.standing_risk}</strong> &middot; Denials:{" "}
                          <strong>{calc.denials_today}</strong>
                        </div>

                        {overrideTrack && overrideStyle && (
                          <div
                            className="rounded-[var(--cel-r-chip)] border px-2 py-1 whitespace-nowrap"
                            style={overrideStyle}
                            title={formatWhipTrackTooltip("Veto Override Whip", overrideTrack)}
                          >
                            Override Whip:{" "}
                            <strong>
                              {overrideTrack.est_ayes}/{overrideTrack.eligible}
                            </strong>{" "}
                            (req {overrideTrack.required})
                            {overrideTrack.bill_id ? ` · [${overrideTrack.bill_id}]` : ""}
                          </div>
                        )}
                      </div>

                      {/* 1-2 Line Rationale */}
                      {calc.rationale && (
                        <p
                          className="text-[11px] leading-snug line-clamp-2"
                          style={{ color: "var(--cel-text-2)" }}
                          title={calc.rationale}
                        >
                          {calc.rationale}
                        </p>
                      )}
                    </div>

                    {/* Footer Alerts: Lobby Targets (Step 3) & Active Defeat Cooldowns */}
                    {((stepNum === 3 && swingVoters.length > 0) || activeCooldowns.length > 0) && (
                      <div className="space-y-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
                        {stepNum === 3 && swingVoters.length > 0 && (
                          <div
                            className="rounded-[var(--cel-r-chip)] border px-2 py-1 text-[10.5px] flex items-center gap-1.5 flex-wrap"
                            style={{
                              backgroundColor: "var(--cel-iris-soft)",
                              borderColor: "var(--cel-iris-line)",
                              color: "var(--cel-iris)",
                            }}
                          >
                            <Users className="w-3 h-3 shrink-0" />
                            <span className="font-mono font-semibold">Lobby targets:</span>
                            <span className="font-mono">
                              {swingVoters.map((sv) => `@${sv.replace(/^@/, "")}`).join(", ")}
                            </span>
                          </div>
                        )}

                        {activeCooldowns.length > 0 && (
                          <div className="space-y-1">
                            {activeCooldowns.map((cd) => {
                              const minsLeft = Math.max(0, Math.ceil((cd.remaining_seconds ?? 0) / 60));
                              return (
                                <div
                                  key={cd.key || `${cd.signature}_${cd.target_key}`}
                                  title={cd.reason || `Material state hash: ${cd.material_state_hash}`}
                                  className="rounded-[var(--cel-r-chip)] border px-2 py-1 text-[10px] font-mono flex items-start gap-1.5 leading-snug"
                                  style={{
                                    backgroundColor: "var(--cel-state-warn-soft)",
                                    borderColor: "var(--cel-state-warn-line)",
                                    color: "var(--cel-state-warn)",
                                  }}
                                >
                                  <Clock className="w-3 h-3 shrink-0 mt-[1px]" />
                                  <span className="break-words min-w-0">
                                    {cd.challenge_kind}:{cd.target_key} &middot; {minsLeft}m left (unlocks on material change)
                                  </span>
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* SECTION 0.25: LIVE BILL TRACKER & FACTION AMENDMENTS */}
      {(sectionFilter === "all" || sectionFilter === "legislation") && (
        <section
          id="parliament-live-bill-tracker"
          aria-label="Live Bill Tracker and Faction Amendments"
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-cyan-line)" }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <FileText className="w-4 h-4 shrink-0" style={{ color: "var(--cel-cyan)" }} />
              <div className="min-w-0">
                <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                  Live Bill Tracker &amp; Faction Amendments
                </h3>
                <p className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                  Track bills across Draft &rarr; Committee &rarr; Floor &rarr; Enacted and propose faction amendments with live vote projections
                </p>
              </div>
            </div>
            <div className="flex items-center gap-1.5 flex-wrap">
              {BILL_STAGES.map((st) => (
                <StatusChip key={st} label={`${STAGE_LABELS[st]}: ${stageCounts[st] ?? 0}`} tone={getStageTone(st)} />
              ))}
            </div>
          </div>

          {trackedBills.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No tracked bills yet. Click <strong>Propose Bill</strong> to save a draft or call a floor vote.
            </div>
          ) : (
            <>
              <div className="flex flex-wrap gap-1.5">
                {trackedBills.slice(0, 12).map((tb) => {
                  const isSel = selectedTrackedBill?.id === tb.id;
                  return (
                    <button
                      key={tb.id}
                      type="button"
                      onClick={() => {
                        setSelectedBillId(tb.id);
                        setAmendingFaction(null);
                        setAmendmentError(null);
                        setAmendmentNotice(null);
                      }}
                      className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-left transition hover:brightness-110 space-y-0.5 max-w-[240px]"
                      style={{
                        backgroundColor: isSel ? "var(--cel-elevated)" : "var(--cel-deck)",
                        borderColor: isSel ? "var(--cel-cyan)" : "var(--cel-hairline)",
                      }}
                    >
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                          [{tb.id}]
                        </span>
                        <StatusChip label={STAGE_LABELS[tb.stage]} tone={getStageTone(tb.stage)} />
                        {tb.amendment_count > 0 && (
                          <span className="font-mono text-[9.5px]" style={{ color: "var(--cel-iris)" }}>
                            {tb.amendment_count} amd
                          </span>
                        )}
                      </div>
                      <div className="text-[11.5px] font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
                        {tb.title}
                      </div>
                      <div className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                        Proj {tb.vote_projection.projected_ayes}/{tb.vote_projection.eligible_voters} Aye
                      </div>
                    </button>
                  );
                })}
              </div>

              {selectedTrackedBill && (
                <div
                  className="rounded-[var(--cel-r-control)] border p-3 space-y-3"
                  style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)" }}
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="space-y-1 min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          [{selectedTrackedBill.id}]
                        </span>
                        <span className="text-[13px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                          {selectedTrackedBill.title}
                        </span>
                        <StatusChip label={STAGE_LABELS[selectedTrackedBill.stage]} tone={getStageTone(selectedTrackedBill.stage)} />
                        <StatusChip
                          label={selectedTrackedBill.status.replace(/_/g, " ").toUpperCase()}
                          tone={selectedTrackedBill.can_amend ? "cyan" : "ok"}
                        />
                      </div>
                      <p className="text-[11.5px]" style={{ color: "var(--cel-text-2)" }}>
                        {selectedTrackedBill.clause}
                      </p>
                    </div>
                    <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                      Sponsor: {selectedTrackedBill.sponsor_name}
                    </span>
                  </div>

                  {/* 4-Stage Bill Timeline */}
                  <div className={`grid gap-2 ${isCompact ? "grid-cols-2" : "grid-cols-4"}`}>
                    {selectedTrackedBill.stage_timeline.map((step, idx) => {
                      const done = step.state === "completed";
                      const active = step.state === "active";
                      return (
                        <div
                          key={step.stage}
                          className="rounded-[var(--cel-r-control)] border px-2.5 py-2 space-y-0.5"
                          style={{
                            backgroundColor: active ? "var(--cel-elevated)" : "var(--cel-surface)",
                            borderColor: active
                              ? "var(--cel-cyan)"
                              : done
                              ? "var(--cel-state-ok-line)"
                              : "var(--cel-hairline)",
                          }}
                        >
                          <div className="flex items-center justify-between gap-1 font-mono text-[10px] uppercase tracking-[0.05em]">
                            <span style={{ color: active ? "var(--cel-cyan)" : done ? "var(--cel-state-ok)" : "var(--cel-text-3)" }}>
                              {idx + 1}. {step.label}
                            </span>
                            {done && <CheckCircle2 className="w-3 h-3" style={{ color: "var(--cel-state-ok)" }} />}
                            {active && <Clock className="w-3 h-3" style={{ color: "var(--cel-cyan)" }} />}
                          </div>
                          <div className="font-mono text-[9.5px] truncate" style={{ color: "var(--cel-text-3)" }}>
                            {step.ts ? step.ts.replace("T", " ").slice(0, 16) : step.state}
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  {/* Live Vote Projection Strip */}
                  <div
                    className="rounded-[var(--cel-r-control)] border px-3 py-2 space-y-1.5"
                    style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 flex-wrap font-mono text-[11px] tabular-nums">
                        <span style={{ color: "var(--cel-text-1)" }}>
                          Projection:{" "}
                          <strong>
                            {selectedTrackedBill.vote_projection.projected_ayes}/
                            {selectedTrackedBill.vote_projection.eligible_voters} Aye
                          </strong>{" "}
                          ({selectedTrackedBill.vote_projection.projected_aye_pct}%)
                        </span>
                        <StatusChip
                          label={selectedTrackedBill.vote_projection.outlook.replace(/_/g, " ").toUpperCase()}
                          tone={getOutlookTone(selectedTrackedBill.vote_projection.outlook)}
                        />
                        {selectedTrackedBill.vote_projection.vote_delta !== 0 && (
                          <StatusChip
                            label={`${formatSignedScore(selectedTrackedBill.vote_projection.vote_delta)} seat`}
                            tone={selectedTrackedBill.vote_projection.vote_delta > 0 ? "ok" : "err"}
                          />
                        )}
                        {selectedTrackedBill.vote_projection.net_score_delta !== 0 && (
                          <span className="text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                            Swing {formatSignedScore(selectedTrackedBill.vote_projection.net_score_delta)} pts
                          </span>
                        )}
                      </div>
                      <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                        Req {selectedTrackedBill.vote_projection.required_ayes} floor ·{" "}
                        {selectedTrackedBill.vote_projection.required_override_ayes} override
                      </span>
                    </div>
                    <div className="relative h-2 rounded-full overflow-hidden" style={{ backgroundColor: "var(--cel-deck)" }}>
                      <div
                        className="h-full transition-all duration-300"
                        style={{
                          width: `${Math.max(2, Math.min(100, selectedTrackedBill.vote_projection.projected_aye_pct))}%`,
                          backgroundColor: selectedTrackedBill.vote_projection.passes_floor
                            ? "var(--cel-state-ok)"
                            : "var(--cel-state-warn)",
                        }}
                      />
                      <div
                        className="absolute top-0 bottom-0 w-px"
                        style={{ left: "50%", backgroundColor: "var(--cel-text-2)" }}
                        title="50% Majority Threshold"
                      />
                    </div>
                  </div>

                  {amendmentNotice && (
                    <div
                      className="px-2.5 py-1.5 rounded border text-[11px]"
                      style={{
                        backgroundColor: "var(--cel-state-ok-soft)",
                        borderColor: "var(--cel-state-ok-line)",
                        color: "var(--cel-state-ok)",
                      }}
                    >
                      {amendmentNotice}
                    </div>
                  )}
                  {amendmentError && (
                    <div
                      className="px-2.5 py-1.5 rounded border text-[11px]"
                      style={{
                        backgroundColor: "var(--cel-state-err-soft)",
                        borderColor: "var(--cel-state-err-line)",
                        color: "var(--cel-state-err)",
                      }}
                    >
                      {amendmentError}
                    </div>
                  )}

                  {/* Per-Faction Amendment Cards */}
                  <div className={`grid gap-2 ${isCompact ? "grid-cols-1" : "grid-cols-2"}`}>
                    {FACTION_IDS.map((fid) => {
                      const meta = FACTION_META[fid];
                      const amdList = selectedTrackedBill.amendments_by_faction[fid] ?? [];
                      const proj = selectedTrackedBill.vote_projection.by_faction[fid];
                      const rosterNames = (factionRoster?.[fid] ?? []).map((m) => m.name).join(", ");
                      const isOpen = amendingFaction === fid;
                      return (
                        <div
                          key={fid}
                          className="rounded-[var(--cel-r-control)] border p-2.5 space-y-2"
                          style={{
                            backgroundColor: "var(--cel-surface)",
                            borderColor: isOpen ? "var(--cel-cyan)" : "var(--cel-hairline)",
                          }}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5 flex-wrap">
                                <span className="text-[11.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                                  {meta.label}
                                </span>
                                {proj && (
                                  <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                                    {proj.ayes}A/{proj.nays}N
                                    {proj.score_delta !== 0 ? ` (${formatSignedScore(proj.score_delta)})` : ""}
                                  </span>
                                )}
                              </div>
                              {rosterNames && (
                                <div className="text-[10px] truncate" style={{ color: "var(--cel-text-3)" }}>
                                  {rosterNames}
                                </div>
                              )}
                            </div>
                            <button
                              type="button"
                              disabled={!selectedTrackedBill.can_amend || busyId !== null}
                              onClick={() => openAmendmentForm(fid)}
                              className="px-2 py-1 rounded-[var(--cel-r-control)] border text-[10.5px] font-medium inline-flex items-center gap-1 disabled:opacity-45"
                              style={{
                                backgroundColor: "var(--cel-cyan-soft)",
                                borderColor: "var(--cel-cyan-line)",
                                color: "var(--cel-cyan)",
                              }}
                            >
                              <Plus className="w-3 h-3" />
                              Propose Amendment
                            </button>
                          </div>

                          {amdList.length === 0 ? (
                            <p className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                              No {meta.label.toLowerCase()} amendments proposed yet.
                            </p>
                          ) : (
                            <div className="space-y-1.5">
                              {amdList.map((amd) => (
                                <div
                                  key={amd.id}
                                  className="rounded border px-2 py-1.5 space-y-0.5 text-[11px]"
                                  style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)" }}
                                >
                                  <div className="flex items-center justify-between gap-1.5 flex-wrap">
                                    <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
                                      {amd.title}
                                    </span>
                                    <div className="flex items-center gap-1">
                                      <StatusChip label={amd.stance} tone="iris" />
                                      <StatusChip
                                        label={`${formatSignedScore(amd.vote_delta)} seat`}
                                        tone={amd.vote_delta > 0 ? "ok" : amd.vote_delta < 0 ? "err" : "neutral"}
                                      />
                                    </div>
                                  </div>
                                  <p className="text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                                    {amd.clause}
                                  </p>
                                  <div className="font-mono text-[9.5px]" style={{ color: "var(--cel-text-3)" }}>
                                    By {amd.proposer_name} · &rarr; {STAGE_LABELS[amd.stage_after]}
                                  </div>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>

                  {/* Inline Amendment Proposal Form */}
                  {amendingFaction && selectedTrackedBill.can_amend && (
                    <div
                      className="rounded-[var(--cel-r-control)] border p-3 space-y-2.5"
                      style={{ backgroundColor: "var(--cel-elevated)", borderColor: "var(--cel-cyan-line)" }}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-[12px] font-semibold" style={{ color: "var(--cel-cyan)" }}>
                          Propose {FACTION_META[amendingFaction].label} Amendment on [{selectedTrackedBill.id}]
                        </span>
                        <button
                          type="button"
                          onClick={() => setAmendingFaction(null)}
                          className="text-[11px]"
                          style={{ color: "var(--cel-text-3)" }}
                        >
                          Cancel
                        </button>
                      </div>
                      <div className={`grid gap-2 ${isCompact ? "grid-cols-1" : "grid-cols-3"}`}>
                        <label className="space-y-1 text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                          <span>Proposer</span>
                          <select
                            value={amendmentProposer}
                            onChange={(e) => setAmendmentProposer(e.target.value)}
                            className="w-full px-2 py-1 rounded border text-[11.5px]"
                            style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
                          >
                            {CELESTIA_SHADE_IDS.map((sid) => (
                              <option key={sid} value={sid}>
                                {resolveEntityVisual(sid).name}
                              </option>
                            ))}
                            <option value="user">The User</option>
                          </select>
                        </label>
                        <label className="space-y-1 text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                          <span>Stance</span>
                          <select
                            value={amendmentStance}
                            onChange={(e) => setAmendmentStance(e.target.value as AmendmentStance)}
                            className="w-full px-2 py-1 rounded border text-[11.5px]"
                            style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
                          >
                            <option value="compromise">Compromise (+Swing &amp; Faction)</option>
                            <option value="strengthen">Strengthen (+Faction / -Opposing)</option>
                            <option value="soften">Soften (+Loyalist &amp; Swing)</option>
                          </select>
                        </label>
                        <label className="space-y-1 text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                          <span>Title (optional)</span>
                          <input
                            type="text"
                            value={amendmentTitle}
                            onChange={(e) => setAmendmentTitle(e.target.value)}
                            placeholder="e.g., Sunset Review Clause"
                            className="w-full px-2 py-1 rounded border text-[11.5px]"
                            style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
                          />
                        </label>
                      </div>
                      <label className="block space-y-1 text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                        <span>Amendment Clause</span>
                        <textarea
                          rows={2}
                          value={amendmentClause}
                          onChange={(e) => setAmendmentClause(e.target.value)}
                          placeholder="State the modification to attach to this bill..."
                          className="w-full px-2 py-1.5 rounded border text-[11.5px]"
                          style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
                        />
                      </label>
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => setAmendingFaction(null)}
                          className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px]"
                          style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          disabled={busyId !== null || !amendmentClause.trim()}
                          onClick={() => void handleSubmitAmendment()}
                          className="px-3 py-1 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium disabled:opacity-50"
                          style={{
                            backgroundColor: "var(--cel-cyan-soft)",
                            borderColor: "var(--cel-cyan-line)",
                            color: "var(--cel-cyan)",
                          }}
                        >
                          {busyId === `amend_${selectedTrackedBill.id}` ? "Submitting..." : "Submit Amendment"}
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </section>
      )}

      {/* SECTION 0.5: INTERACTIVE VOTE × FACTION IMPACT HEATMAP */}
      {(sectionFilter === "all" || sectionFilter === "legislation") && (
        <section
          id="parliament-impact-heatmap"
          aria-label="Parliament Vote Faction Impact Heatmap"
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <LayoutGrid className="w-4 h-4 shrink-0" style={{ color: "var(--cel-cyan)" }} />
              <div className="min-w-0">
                <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                  Vote &times; Faction Impact Heatmap
                </h3>
                <p className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                  Signed [-100, +100] impact projection across blocs &amp; Crown Authority &middot; click any cell to inspect constituent Shades
                </p>
              </div>
            </div>

            <div className="flex items-center gap-2 flex-wrap">
              <div className="hidden sm:flex items-center gap-1.5 font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                <span className="px-1.5 py-0.5 rounded border" style={getDivergingHeatStyle(-75)}>
                  -100 Adverse
                </span>
                <span className="px-1.5 py-0.5 rounded border" style={getDivergingHeatStyle(0)}>
                  0
                </span>
                <span className="px-1.5 py-0.5 rounded border" style={getDivergingHeatStyle(75)}>
                  +100 Favorable
                </span>
              </div>
              <div
                className="inline-flex rounded-[var(--cel-r-control)] border overflow-hidden"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                {(["faction", "shade"] as const).map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    aria-pressed={heatmapGranularity === mode}
                    onClick={() => setHeatmapGranularity(mode)}
                    className="px-2 py-1 text-[10.5px] font-medium transition"
                    style={{
                      backgroundColor: heatmapGranularity === mode ? "var(--cel-elevated)" : "transparent",
                      color: heatmapGranularity === mode ? "var(--cel-cyan)" : "var(--cel-text-3)",
                    }}
                  >
                    {mode === "faction" ? "By Faction" : "Per Shade"}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* Faction Bloc Roster Strip */}
          <div className="grid gap-1.5 grid-cols-1 sm:grid-cols-2 lg:grid-cols-4">
            {FACTION_IDS.map((fid) => {
              const meta = FACTION_META[fid];
              const members = heatmap.classification.byFaction[fid];
              return (
                <div
                  key={fid}
                  className="rounded-[var(--cel-r-control)] border px-2.5 py-1.5 space-y-1"
                  style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)" }}
                  title={meta.description}
                >
                  <div className="flex items-center justify-between gap-1 text-[10px] font-mono uppercase tracking-[0.05em]">
                    <span style={{ color: "var(--cel-text-2)" }}>{meta.label}</span>
                    <span style={{ color: "var(--cel-text-3)" }}>{members.length}</span>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {members.length === 0 ? (
                      <span className="text-[10px]" style={{ color: "var(--cel-text-4)" }}>
                        None
                      </span>
                    ) : (
                      members.map((m) => (
                        <button
                          key={m.shadeId}
                          type="button"
                          onClick={() => selectShade(m.shadeId, true)}
                          title={m.classificationReason}
                          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] hover:opacity-90"
                          style={{
                            backgroundColor: "var(--cel-surface)",
                            borderColor: m.sanctioned
                              ? "var(--cel-state-err-line)"
                              : m.softCapState === "over"
                              ? "var(--cel-state-warn-line)"
                              : "var(--cel-hairline)",
                            color: "var(--cel-text-1)",
                          }}
                        >
                          <EntityMedallion entityId={m.shadeId} size="xs" />
                          <span>{m.shortName}</span>
                        </button>
                      ))
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {heatmap.rows.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No active bills yet. Open <strong>Propose Bill</strong> or <strong>Rebellion Charter</strong> to simulate pre-vote faction impact live.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-separate border-spacing-1 min-w-[600px]">
                <thead>
                  <tr className="font-mono text-[10px] uppercase tracking-[0.05em]" style={{ color: "var(--cel-text-3)" }}>
                    <th className="text-left px-2 py-1 w-[210px]">Vote / Proposal</th>
                    {heatmapGranularity === "faction"
                      ? FACTION_IDS.map((fid) => (
                          <th key={fid} className="text-center px-1.5 py-1">
                            {FACTION_META[fid].label}
                          </th>
                        ))
                      : PARLIAMENT_SHADE_IDS.map((sid) => (
                          <th key={sid} className="text-center px-1 py-1">
                            {resolveEntityVisual(sid).name}
                          </th>
                        ))}
                    <th className="text-center px-1.5 py-1">Crown</th>
                  </tr>
                </thead>
                <tbody>
                  {heatmap.rows.map((row) => {
                    const crownHeat = getDivergingHeatStyle(row.crownCell.score);
                    const crownSelected =
                      selectedCell?.rowId === row.rowId && selectedCell?.columnId === "crown";
                    return (
                      <tr key={row.rowId}>
                        <td
                          className="px-2 py-1.5 rounded-[var(--cel-r-control)] border align-middle"
                          style={{
                            backgroundColor: row.isDraft ? "var(--cel-elevated)" : "var(--cel-deck)",
                            borderColor: row.isDraft
                              ? row.isCrownCharter
                                ? "var(--cel-state-err-line)"
                                : "var(--cel-cyan-line)"
                              : "var(--cel-hairline)",
                          }}
                        >
                          <div className="flex items-center gap-1 flex-wrap">
                            {row.isDraft ? (
                              <StatusChip label="LIVE DRAFT" tone={row.isCrownCharter ? "err" : "cyan"} />
                            ) : (
                              <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                                [{row.billId}]
                              </span>
                            )}
                            <StatusChip label={row.outlookLabel} tone={getOutlookTone(row.passageOutlook)} />
                          </div>
                          <div
                            className="text-[11.5px] font-semibold truncate max-w-[195px]"
                            style={{ color: "var(--cel-text-1)" }}
                            title={row.title}
                          >
                            {row.title}
                          </div>
                          <div className="text-[10px] font-mono truncate" style={{ color: "var(--cel-text-3)" }}>
                            {row.effectLabel}
                            {row.sponsorSanctioned ? " · Sanctioned" : ""}
                          </div>
                        </td>

                        {heatmapGranularity === "faction"
                          ? FACTION_IDS.map((fid) => {
                              const cell = row.factionCells[fid];
                              const heat = getDivergingHeatStyle(cell.score);
                              const isSel =
                                selectedCell?.rowId === row.rowId && selectedCell?.columnId === fid;
                              return (
                                <td key={fid} className="p-0 align-middle">
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setSelectedCell(isSel ? null : { rowId: row.rowId, columnId: fid })
                                    }
                                    className="w-full min-h-[54px] px-1.5 py-1 rounded-[var(--cel-r-control)] border text-center transition hover:brightness-110"
                                    style={{
                                      ...heat,
                                      outline: isSel ? "1.5px solid var(--cel-cyan)" : undefined,
                                    }}
                                    title={`${row.title} · ${cell.label}: ${formatSignedScore(cell.score)} (${cell.projectedCounts.ayes}A/${cell.projectedCounts.swing}S/${cell.projectedCounts.nays}N)`}
                                  >
                                    <div className="font-mono text-[12px] font-semibold tabular-nums">
                                      {cell.memberCount === 0 ? "—" : formatSignedScore(cell.score)}
                                    </div>
                                    <div className="font-mono text-[10px] opacity-85 tabular-nums whitespace-nowrap">
                                      {cell.memberCount === 0
                                        ? "0 seats"
                                        : `${cell.projectedCounts.ayes}A/${cell.projectedCounts.swing}S/${cell.projectedCounts.nays}N`}
                                    </div>
                                    {(cell.sanctionedCount > 0 || cell.softCapExposedCount > 0) && (
                                      <div className="font-mono text-[9.5px] opacity-80">
                                        {cell.sanctionedCount > 0 ? "Sanc" : ""}
                                        {cell.sanctionedCount > 0 && cell.softCapExposedCount > 0 ? "·" : ""}
                                        {cell.softCapExposedCount > 0 ? "Cap" : ""}
                                      </div>
                                    )}
                                  </button>
                                </td>
                              );
                            })
                          : PARLIAMENT_SHADE_IDS.map((sid) => {
                              const exp = row.shadeExposures[sid];
                              const heat = getDivergingHeatStyle(exp.impactScore);
                              const isSel =
                                selectedCell?.rowId === row.rowId && selectedCell?.columnId === sid;
                              const stanceTag = exp.isExiled
                                ? "EXL"
                                : exp.projectedStance === "aye"
                                ? "AYE"
                                : exp.projectedStance === "swing"
                                ? "SWG"
                                : "NAY";
                              return (
                                <td key={sid} className="p-0 align-middle">
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setSelectedCell(isSel ? null : { rowId: row.rowId, columnId: sid })
                                    }
                                    className="w-full min-h-[54px] px-1 py-1 rounded-[var(--cel-r-control)] border text-center transition hover:brightness-110"
                                    style={{
                                      ...heat,
                                      outline: isSel ? "1.5px solid var(--cel-cyan)" : undefined,
                                    }}
                                    title={`${exp.shadeName} (${FACTION_META[exp.faction].label}): ${formatSignedScore(exp.impactScore)} · Proj ${exp.projectedStance.toUpperCase()}${exp.castVote ? ` · Cast ${exp.castVote.toUpperCase()}` : ""}`}
                                  >
                                    <div className="font-mono text-[11.5px] font-semibold tabular-nums">
                                      {formatSignedScore(exp.impactScore)}
                                    </div>
                                    <div className="font-mono text-[9.5px] opacity-85">
                                      {stanceTag}
                                      {exp.castVote ? ` (${exp.castVote === "aye" ? "A" : "N"})` : ""}
                                    </div>
                                  </button>
                                </td>
                              );
                            })}

                        <td className="p-0 align-middle">
                          <button
                            type="button"
                            onClick={() =>
                              setSelectedCell(crownSelected ? null : { rowId: row.rowId, columnId: "crown" })
                            }
                            className="w-full min-h-[54px] px-1.5 py-1 rounded-[var(--cel-r-control)] border text-center transition hover:brightness-110"
                            style={{
                              ...crownHeat,
                              outline: crownSelected ? "1.5px solid var(--cel-cyan)" : undefined,
                            }}
                            title={`Crown Authority: ${row.crownCell.currentAuthority} -> ${row.crownCell.projectedAuthority} (${formatSignedScore(row.crownCell.delta)})`}
                          >
                            <div className="font-mono text-[12px] font-semibold tabular-nums">
                              {formatSignedScore(row.crownCell.delta)}
                            </div>
                            <div className="font-mono text-[10px] opacity-85 tabular-nums whitespace-nowrap">
                              &rarr;{row.crownCell.projectedAuthority}/100
                            </div>
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {/* Clickable Cell Breakdown Inspector */}
          {inspectedSelection && (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 space-y-2.5"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-cyan-line)",
              }}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 flex-wrap min-w-0">
                  <span className="text-[12px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                    {inspectedSelection.row.title}
                  </span>
                  <StatusChip
                    label={
                      inspectedSelection.kind === "crown"
                        ? `Crown Authority (${formatSignedScore(inspectedSelection.crownCell.delta)})`
                        : inspectedSelection.kind === "faction"
                        ? `${inspectedSelection.factionCell.label} (${formatSignedScore(inspectedSelection.factionCell.score)})`
                        : `${inspectedSelection.shadeExposure.shadeName} (${formatSignedScore(inspectedSelection.shadeExposure.impactScore)})`
                    }
                    tone="cyan"
                  />
                  <StatusChip
                    label={inspectedSelection.row.outlookLabel}
                    tone={getOutlookTone(inspectedSelection.row.passageOutlook)}
                  />
                  {inspectedSelection.row.gremoryTieBreaker.active &&
                    inspectedSelection.row.gremoryTieBreaker.vote && (
                      <StatusChip
                        label={`Gremory Tie-Break (${inspectedSelection.row.gremoryTieBreaker.source}): ${inspectedSelection.row.gremoryTieBreaker.vote.toUpperCase()}`}
                        tone="gold"
                      />
                    )}
                </div>
                <button
                  type="button"
                  onClick={() => setSelectedCell(null)}
                  className="text-[10.5px] font-mono"
                  style={{ color: "var(--cel-text-3)" }}
                >
                  Close
                </button>
              </div>

              <div className="flex flex-wrap gap-3 font-mono text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                <span>
                  Projected: <strong>{inspectedSelection.row.projectedTally.ayes}/{inspectedSelection.row.projectedTally.eligible}</strong> Aye ·{" "}
                  {inspectedSelection.row.projectedTally.swing} Swing · {inspectedSelection.row.projectedTally.nays} Nay (req{" "}
                  {inspectedSelection.row.projectedTally.required}
                  {inspectedSelection.row.isCrownCharter
                    ? `, ov ${inspectedSelection.row.projectedTally.requiredOverride}`
                    : ""}
                  )
                </span>
                {inspectedSelection.row.castTally && (
                  <span>
                    Cast: <strong>{inspectedSelection.row.castTally.ayes}/{inspectedSelection.row.castTally.eligible}</strong> Aye
                  </span>
                )}
              </div>

              {inspectedSelection.kind === "crown" ? (
                <div className="space-y-1.5 text-[11.5px]" style={{ color: "var(--cel-text-2)" }}>
                  <div className="font-mono">
                    Authority: <strong>{inspectedSelection.crownCell.currentAuthority}/100</strong> &rarr;{" "}
                    <strong>{inspectedSelection.crownCell.projectedAuthority}/100</strong> (delta{" "}
                    {formatSignedScore(inspectedSelection.crownCell.delta)})
                    {inspectedSelection.crownCell.vetoSilencedAfter ? " · Royal Veto Silenced" : ""}
                  </div>
                  <p style={{ color: "var(--cel-text-3)" }}>
                    {inspectedSelection.crownCell.drivers.join(" · ")}
                  </p>
                </div>
              ) : (
                <div className="grid gap-1.5 grid-cols-1 md:grid-cols-2">
                  {inspectedSelection.members.map((exp) => (
                    <div
                      key={exp.shadeId}
                      className="rounded border px-2.5 py-2 space-y-1"
                      style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}
                    >
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <EntityMedallion entityId={exp.shadeId} size="xs" />
                          <span className="text-[11.5px] font-semibold truncate" style={{ color: "var(--cel-text-1)" }}>
                            {exp.shadeName}
                          </span>
                          <StatusChip label={FACTION_META[exp.faction].label} tone="neutral" />
                        </div>
                        <button
                          type="button"
                          onClick={() => selectShade(exp.shadeId, true)}
                          className="px-2 py-0.5 rounded border text-[10px] font-mono hover:opacity-90"
                          style={{
                            borderColor: "var(--cel-cyan-line)",
                            color: "var(--cel-cyan)",
                            backgroundColor: "var(--cel-cyan-soft)",
                          }}
                        >
                          Inspect
                        </button>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
                        <span
                          className="px-1.5 py-0.5 rounded border"
                          style={getDivergingHeatStyle(exp.impactScore)}
                        >
                          Impact {formatSignedScore(exp.impactScore)}
                        </span>
                        <StatusChip
                          label={`Proj: ${exp.projectedStance.toUpperCase()} (${exp.convictionScore >= 0 ? "+" : ""}${exp.convictionScore})`}
                          tone={
                            exp.projectedStance === "aye"
                              ? "ok"
                              : exp.projectedStance === "swing"
                              ? "warn"
                              : "err"
                          }
                        />
                        {exp.castVote && (
                          <StatusChip
                            label={`Cast: ${exp.castVote.toUpperCase()}`}
                            tone={exp.castVote === "aye" ? "ok" : "err"}
                          />
                        )}
                        {exp.sanctioned && <StatusChip label="Sanctioned" tone="err" />}
                        {exp.softCapExposed && <StatusChip label="Soft-Cap" tone="warn" />}
                        {exp.penalized && <StatusChip label={exp.status.toUpperCase()} tone="err" />}
                      </div>
                      <div className="text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                        Loy {exp.loyalty} · Res {exp.resentment}
                        {exp.drivers.length > 0 ? ` · ${exp.drivers.join(" · ")}` : ""}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {/* SECTION 1: ENACTED CELESTIAL LAWS & CHARTERS */}
      {(sectionFilter === "all" || sectionFilter === "legislation") && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Stamp className="w-4 h-4" style={{ color: "var(--cel-state-ok)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Enacted Celestial Laws &amp; Charters ({activeLaws.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              Binding on all Shades &amp; The Throne
            </span>
          </div>

          {activeLaws.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No Parliamentary Laws enacted yet.
            </div>
          ) : (
            <div className="space-y-2">
              {activeLaws.map((law) => (
                <div
                  key={law.id}
                  className="rounded-[var(--cel-r-control)] border p-3 space-y-1.5"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: law.enacted_by_override ? "var(--cel-state-err-line)" : "var(--cel-state-ok-line)",
                  }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {law.sponsor_id && law.sponsor_id !== "user" && (
                        <EntityMedallion entityId={law.sponsor_id} size="xs" />
                      )}
                      <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-gold)" }}>
                        [{law.id}]
                      </span>
                      <span className="text-[13px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                        {law.title}
                      </span>
                    </div>

                    <div className="flex items-center gap-1.5 flex-wrap">
                      <StatusChip
                        label={`${law.aye_count}/${law.eligible_voters} Ayes (${law.aye_pct}%)`}
                        tone="ok"
                      />
                      {law.enacted_by_override ? (
                        <StatusChip label="Veto Overridden" tone="err" />
                      ) : law.stamped_by === "figurehead_bypass" ? (
                        <StatusChip label="Figurehead Bypassed" tone="warn" />
                      ) : (
                        <StatusChip label="Throne Stamped" tone="gold" />
                      )}
                      <button
                        type="button"
                        disabled={busyId === `repeal_${law.id}`}
                        onClick={() => void handleProposeRepeal(law)}
                        className="px-2 py-0.5 rounded text-[10.5px] border transition hover:bg-[var(--cel-hover)]"
                        style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
                      >
                        Propose Repeal
                      </button>
                    </div>
                  </div>

                  <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                    {law.clause}
                  </p>

                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                    <span>
                      Sponsor: <strong style={{ color: "var(--cel-text-2)" }}>{law.sponsor_name}</strong> · Effect:{" "}
                      <span className="font-mono">{EFFECT_LABELS[law.effect_kind] || law.effect_kind}</span>
                    </span>
                    {law.effect_summary && (
                      <span className="italic truncate max-w-md" title={law.effect_summary}>
                        {law.effect_summary}
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* SECTION 2: PARLIAMENTARY FLOOR, VETO OVERRIDES & COUNTERPLAY */}
      {(sectionFilter === "all" || sectionFilter === "legislation") && (
        <div className="space-y-3">
        {((parliament?.active_sanctions?.length || 0) > 0 || (parliament?.gremory_dossiers?.length || 0) > 0) && (
          <section
            className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
            style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-cyan-line)" }}
          >
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-2">
                <Scale className="w-4 h-4" style={{ color: "var(--cel-cyan)" }} />
                <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                  Gremory Black-Ledger &amp; Active Sanctions
                </h3>
              </div>
              <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-cyan)" }}>
                {(parliament?.active_sanctions || []).length} Active Sanctions · {(parliament?.gremory_dossiers || []).length} Dossiers
              </span>
            </div>

            {(parliament?.active_sanctions || []).length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {(parliament?.active_sanctions || []).map((s) => (
                  <div
                    key={s.id}
                    className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px]"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                    title={s.reason}
                  >
                    <EntityMedallion entityId={s.target_shade_id} size="xs" />
                    <span className="font-semibold">{s.target_name}</span>
                    <span className="font-mono text-[10px]">-1 tier · -14 vote</span>
                  </div>
                ))}
              </div>
            )}

            {(parliament?.gremory_dossiers || []).length > 0 && (
              <div className="grid gap-1.5 grid-cols-1 md:grid-cols-2">
                {(parliament?.gremory_dossiers || []).slice(0, 4).map((d) => (
                  <div
                    key={d.id}
                    className="px-2.5 py-2 rounded-[var(--cel-r-control)] border text-[11px] space-y-0.5"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold" style={{ color: "var(--cel-text-1)" }}>
                        {d.kind === "war_chest" ? "War Chest" : "Dossier"} &rarr; {d.target_name || d.channel}
                      </span>
                      <span
                        className="font-mono text-[9.5px] uppercase"
                        style={{
                          color: d.channel === "throne" ? "var(--cel-gold)" : "var(--cel-state-err)",
                        }}
                      >
                        {d.channel}
                      </span>
                    </div>
                    <p className="text-[10.5px] line-clamp-2" style={{ color: "var(--cel-text-3)" }}>
                      {d.evidence}
                    </p>
                  </div>
                ))}
              </div>
            )}
          </section>
        )}

        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <FileText className="w-4 h-4" style={{ color: "var(--cel-cyan)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Parliamentary Bills &amp; Supermajority Overrides ({bills.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              5 Voting Shades: Floor 3/5 · Override 4/5 Regular / 5/5 Crown Charter · Gremory Tie-Breaker
            </span>
          </div>

          {bills.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No Parliamentary Bills have been introduced yet.
            </div>
          ) : (
            <div className="space-y-2.5">
              {bills.map((bill) => {
                const activeVotes = bill.override_votes || bill.votes || {};
                const activeTally = bill.override_tally || bill.tally;
                const reqOverride =
                  activeTally.required_override_ayes ??
                  (bill.is_crown_charter ? Math.ceil(activeTally.eligible_voters * (5 / 6)) : Math.ceil(activeTally.eligible_voters * (2 / 3)));
                const statusTone =
                  bill.status === "enacted" || bill.status === "enacted_by_override" || bill.status === "enacted_over_figurehead"
                    ? "ok"
                    : bill.status === "awaiting_throne_stamp"
                    ? "gold"
                    : bill.status === "vetoed_by_throne" || bill.status === "veto_sustained" || bill.status === "rejected_by_parliament"
                    ? "err"
                    : "cyan";

                return (
                  <div
                    key={bill.id}
                    className="rounded-[var(--cel-r-control)] border p-3 space-y-2.5"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor:
                        bill.status === "vetoed_by_throne"
                          ? "var(--cel-state-err-line)"
                          : bill.status === "awaiting_throne_stamp"
                          ? "var(--cel-gold-line)"
                          : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        {bill.sponsor_id && bill.sponsor_id !== "user" && (
                          <EntityMedallion entityId={bill.sponsor_id} size="xs" />
                        )}
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          [{bill.id}]
                        </span>
                        <span className="text-[13px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                          {bill.title}
                        </span>
                        {bill.is_crown_charter && (
                          <StatusChip label={`CROWN CHARTER (${reqOverride}/${activeTally.eligible_voters} override)`} tone="err" />
                        )}
                      </div>

                      <div className="flex items-center gap-1.5 flex-wrap">
                        <StatusChip
                          label={`${activeTally.aye_count}/${activeTally.eligible_voters} Ayes (${activeTally.aye_pct}%)`}
                          tone={activeTally.passed_parliament ? "ok" : "warn"}
                        />
                        <StatusChip label={bill.status.replace(/_/g, " ").toUpperCase()} tone={statusTone} />
                        <button
                          type="button"
                          onClick={() => handleJumpToTracker(bill.id)}
                          className="px-2 py-0.5 rounded-[var(--cel-r-control)] border text-[10.5px] font-medium hover:brightness-110"
                          style={{
                            backgroundColor: "var(--cel-cyan-soft)",
                            borderColor: "var(--cel-cyan-line)",
                            color: "var(--cel-cyan)",
                          }}
                        >
                          Track / Amend
                        </button>
                      </div>
                    </div>

                    <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                      {bill.clause}
                    </p>

                    {["awaiting_throne_stamp", "vetoed_by_throne", "veto_sustained", "voting"].includes(bill.status) &&
                      (() => {
                        const impactRow = heatmapRowsByBillId.get(bill.id);
                        if (!impactRow) return null;
                        return (
                          <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px] tabular-nums">
                            <StatusChip
                              label={impactRow.outlookLabel}
                              tone={getOutlookTone(impactRow.passageOutlook)}
                            />
                            {impactRow.gremoryTieBreaker.active && impactRow.gremoryTieBreaker.vote && (
                              <StatusChip
                                label={`TB: ${impactRow.gremoryTieBreaker.vote.toUpperCase()}`}
                                tone="gold"
                              />
                            )}
                            {FACTION_IDS.map((fid) => {
                              const cell = impactRow.factionCells[fid];
                              return (
                                <button
                                  key={fid}
                                  type="button"
                                  onClick={() => setSelectedCell({ rowId: impactRow.rowId, columnId: fid })}
                                  className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border hover:brightness-110"
                                  style={getDivergingHeatStyle(cell.score)}
                                  title={`Inspect ${cell.label} breakdown for ${bill.id}`}
                                >
                                  {cell.shortLabel} {formatSignedScore(cell.score)}
                                </button>
                              );
                            })}
                            <button
                              type="button"
                              onClick={() => setSelectedCell({ rowId: impactRow.rowId, columnId: "crown" })}
                              className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border hover:brightness-110"
                              style={getDivergingHeatStyle(impactRow.crownCell.score)}
                              title={`Inspect Crown Authority delta for ${bill.id}`}
                            >
                              Crown {formatSignedScore(impactRow.crownCell.delta)}
                            </button>
                          </div>
                        );
                      })()}

                    {bill.throne_counterplay && (
                      <div
                        className="rounded border px-2.5 py-1.5 text-[11px] flex items-center gap-2"
                        style={{
                          backgroundColor: "var(--cel-gold-soft)",
                          borderColor: "var(--cel-gold-line)",
                          color: "var(--cel-gold)",
                        }}
                      >
                        <Swords className="w-3.5 h-3.5 shrink-0" />
                        <span>
                          <strong>Throne Palace Counterplay ({bill.throne_counterplay.strategy.replace(/_/g, " ")}):</strong>{" "}
                          {bill.throne_counterplay.rationale}
                        </span>
                      </div>
                    )}

                    {/* Individual Shade Roll-Call Votes (5 Counted Voting Shades + Advisory Opinion) */}
                    <div className={`grid gap-1.5 ${isCompact ? "grid-cols-1" : "grid-cols-2 lg:grid-cols-3"}`}>
                      {Object.values(activeVotes)
                        .slice()
                        .sort((a, b) => {
                          const aAdv =
                            a.advisory === true ||
                            a.counted === false ||
                            (bill.advisory_shades?.includes(a.shade_id) ?? false);
                          const bAdv =
                            b.advisory === true ||
                            b.counted === false ||
                            (bill.advisory_shades?.includes(b.shade_id) ?? false);
                          return Number(aAdv) - Number(bAdv);
                        })
                        .map((v) => {
                          const isAye = v.vote === "aye";
                          const isAdvisory =
                            v.advisory === true ||
                            v.counted === false ||
                            (bill.advisory_shades?.includes(v.shade_id) ?? false);
                          return (
                            <div
                              key={v.shade_id}
                              className={`px-2 py-1.5 rounded border text-[11px] flex items-start gap-2 ${
                                isAdvisory ? "border-dashed opacity-85" : ""
                              }`}
                              style={{
                                backgroundColor: isAdvisory ? "var(--cel-deck)" : "var(--cel-surface)",
                                borderColor: isAdvisory
                                  ? "var(--cel-hairline)"
                                  : isAye
                                  ? "var(--cel-state-ok-line)"
                                  : "var(--cel-state-err-line)",
                              }}
                              title={
                                isAdvisory
                                  ? `${v.shade_name}'s non-binding advisory opinion (not counted in the ${activeTally.eligible_voters}-Shade tally).`
                                  : undefined
                              }
                            >
                              <EntityMedallion entityId={v.shade_id} size="xs" />
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center justify-between gap-1 flex-wrap">
                                  <div className="flex items-center gap-1 min-w-0">
                                    <span className="font-medium truncate" style={{ color: "var(--cel-text-1)" }}>
                                      {v.shade_name}
                                    </span>
                                    {isAdvisory && (
                                      <span
                                        className="font-mono text-[9px] uppercase tracking-[0.04em] px-1 py-0.5 rounded border whitespace-nowrap"
                                        style={{
                                          color:
                                            activeTally.tie_broken_by === "economy"
                                              ? "var(--cel-gold)"
                                              : "var(--cel-text-3)",
                                          backgroundColor:
                                            activeTally.tie_broken_by === "economy"
                                              ? "var(--cel-gold-soft)"
                                              : "var(--cel-surface)",
                                          borderColor:
                                            activeTally.tie_broken_by === "economy"
                                              ? "var(--cel-gold-line)"
                                              : "var(--cel-hairline)",
                                        }}
                                      >
                                        {activeTally.tie_broken_by === "economy"
                                          ? "TIE-BREAKER CAST"
                                          : "Chancellor \u00B7 Tie-Breaker"}
                                      </span>
                                    )}
                                  </div>
                                  <span
                                    className="font-mono text-[10px] inline-flex items-center gap-0.5 font-semibold"
                                    style={{
                                      color: isAdvisory
                                        ? "var(--cel-text-2)"
                                        : isAye
                                        ? "var(--cel-state-ok)"
                                        : "var(--cel-state-err)",
                                    }}
                                  >
                                    {isAye ? <ThumbsUp className="w-2.5 h-2.5" /> : <ThumbsDown className="w-2.5 h-2.5" />}
                                    {v.vote.toUpperCase()}
                                  </span>
                                </div>
                                <p className="text-[10.5px] line-clamp-2" style={{ color: "var(--cel-text-3)" }} title={v.reason}>
                                  {v.reason}
                                </p>
                              </div>
                            </div>
                          );
                        })}
                    </div>

                    {/* Throne Final Stamp Controls */}
                    {bill.status === "awaiting_throne_stamp" && (
                      <div
                        className="pt-2 border-t flex flex-wrap items-center justify-between gap-2"
                        style={{ borderColor: "var(--cel-gold-line)" }}
                      >
                        <div className="flex items-center gap-1.5 text-[11.5px]" style={{ color: "var(--cel-gold)" }}>
                          <Crown className="w-3.5 h-3.5" />
                          <span>Passed &ge;50% floor vote — awaiting Final Stamp from The Throne:</span>
                        </div>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, undefined)}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{ backgroundColor: "var(--cel-gold-soft)", borderColor: "var(--cel-gold-line)", color: "var(--cel-gold)" }}
                          >
                            <Crown className="w-3 h-3" />
                            Let Heavenly Principles Judge
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, "approve")}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{ backgroundColor: "var(--cel-state-ok-soft)", borderColor: "var(--cel-state-ok-line)", color: "var(--cel-state-ok)" }}
                          >
                            <CheckCircle2 className="w-3 h-3" />
                            Stamp Royal Assent
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, "veto")}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{ backgroundColor: "var(--cel-state-err-soft)", borderColor: "var(--cel-state-err-line)", color: "var(--cel-state-err)" }}
                          >
                            <XCircle className="w-3 h-3" />
                            Royal Veto
                          </button>
                        </div>
                      </div>
                    )}

                    {/* Supermajority Veto Override Button */}
                    {(bill.status === "vetoed_by_throne" || bill.status === "veto_sustained") && (
                      <div
                        className="pt-2 border-t flex flex-wrap items-center justify-between gap-2"
                        style={{ borderColor: "var(--cel-state-err-line)" }}
                      >
                        <div className="flex items-center gap-1.5 text-[11.5px]" style={{ color: "var(--cel-state-err)" }}>
                          <Flame className="w-3.5 h-3.5" />
                          <span>
                            Vetoed by The Throne — Shades can rally <strong>{reqOverride}/{activeTally.eligible_voters}</strong> to override &amp; force compliance:
                          </span>
                        </div>
                        <button
                          type="button"
                          disabled={busyId !== null}
                          onClick={() => void handleOverrideVeto(bill.id)}
                          className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-semibold inline-flex items-center gap-1.5"
                          style={{
                            backgroundColor: "var(--cel-state-err-soft)",
                            borderColor: "var(--cel-state-err-line)",
                            color: "var(--cel-state-err)",
                          }}
                        >
                          <Flame className="w-3.5 h-3.5" />
                          {busyId === `override_${bill.id}`
                            ? "Running Counterplay & Override..."
                            : `Call ${reqOverride}/${activeTally.eligible_voters} Supermajority Override`}
                        </button>
                      </div>
                    )}

                    {bill.throne_rationale && (
                      <div className="text-[11px] pt-1" style={{ color: "var(--cel-text-3)" }}>
                        <strong style={{ color: "var(--cel-gold)" }}>Throne Verdict:</strong> {bill.throne_rationale}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
        </div>
      )}

      {/* SECTION 3: SHADE-TO-THRONE COMPLAINTS & SOVEREIGN RULINGS */}
      {(sectionFilter === "all" || sectionFilter === "complaints") && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <ShieldAlert className="w-4 h-4" style={{ color: "var(--cel-gold)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Throne Complaints &amp; Sovereign Rulings ({complaints.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              Shades petition The Throne; Throne decides whether to intervene
            </span>
          </div>

          {complaints.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{ backgroundColor: "var(--cel-deck)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}
            >
              No Shade complaints lodged with The Throne yet.
            </div>
          ) : (
            <div className="space-y-2.5">
              {complaints.map((cmp) => {
                const ruling = cmp.ruling;
                const decisionTone = !ruling
                  ? "warn"
                  : ruling.decision === "no_intervention"
                  ? "neutral"
                  : ruling.decision === "tribunal_intervention"
                  ? "err"
                  : "gold";

                return (
                  <div
                    key={cmp.id}
                    className="rounded-[var(--cel-r-control)] border p-3 space-y-2"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: cmp.status === "pending" ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          [{cmp.id}]
                        </span>
                        <div className="inline-flex items-center gap-1.5">
                          <EntityMedallion entityId={cmp.complainant_id} size="xs" />
                          <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                            {cmp.complainant_name}
                          </span>
                        </div>
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          vs.
                        </span>
                        <div className="inline-flex items-center gap-1.5">
                          <EntityMedallion entityId={cmp.accused_id} size="xs" />
                          <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                            {cmp.accused_name}
                          </span>
                        </div>
                      </div>

                      <div className="flex items-center gap-1.5 flex-wrap">
                        <StatusChip label={`Remedy: ${cmp.requested_remedy}`} tone="iris" />
                        <StatusChip
                          label={ruling ? ruling.decision.replace(/_/g, " ").toUpperCase() : "AWAITING THRONE"}
                          tone={decisionTone}
                        />
                      </div>
                    </div>

                    <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                      {cmp.grievance}
                    </p>

                    {cmp.evidence && (
                      <div className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                        Evidence: {cmp.evidence}
                      </div>
                    )}

                    {ruling ? (
                      <div
                        className="rounded border px-2.5 py-2 text-[11.5px] flex items-start gap-2"
                        style={{
                          backgroundColor: "var(--cel-surface)",
                          borderColor: ruling.intervened ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                        }}
                      >
                        <EntityMedallion entityId="heavenly_principles" size="xs" />
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-semibold" style={{ color: "var(--cel-gold)" }}>
                              Sovereign Ruling ({ruling.intervened ? "Intervened" : "Declined Intervention"})
                            </span>
                            {ruling.edict_id && (
                              <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                                [{ruling.edict_id}]
                              </span>
                            )}
                          </div>
                          <p style={{ color: "var(--cel-text-2)" }}>{ruling.rationale}</p>
                        </div>
                      </div>
                    ) : (
                      <div
                        className="pt-2 border-t flex flex-wrap items-center justify-between gap-2"
                        style={{ borderColor: "var(--cel-gold-line)" }}
                      >
                        <span className="text-[11px]" style={{ color: "var(--cel-gold)" }}>
                          Decide whether Sovereign intervention is required:
                        </span>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, undefined)}
                            className="px-2 py-1 rounded border text-[11px] font-medium"
                            style={{ backgroundColor: "var(--cel-gold-soft)", borderColor: "var(--cel-gold-line)", color: "var(--cel-gold)" }}
                          >
                            Auto-Judge (HP)
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "no_intervention")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}
                          >
                            No Intervention
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "sovereign_warning")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{ backgroundColor: "var(--cel-state-warn-soft)", borderColor: "var(--cel-state-warn-line)", color: "var(--cel-state-warn)" }}
                          >
                            Warn Accused
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "tribunal_intervention")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{ backgroundColor: "var(--cel-state-err-soft)", borderColor: "var(--cel-state-err-line)", color: "var(--cel-state-err)" }}
                          >
                            Intervene &amp; Discipline
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
