import type {
  LiveConclaveState,
  MeetingAccord,
  MeetingIntervention,
  MeetingRecord,
  MeetingRsvp,
  MeetingTurn,
  ShadeInfo,
  ShadesStatusResponse,
} from "../../../types";

export const MATRIX_MEMBER_IDS = [
  "reason",
  "space",
  "time",
  "life",
  "death",
  "economy",
] as const;

export type MatrixMemberId = (typeof MATRIX_MEMBER_IDS)[number];
export type VoteMatrixTone =
  | "neutral"
  | "gold"
  | "cyan"
  | "iris"
  | "ok"
  | "warn"
  | "err"
  | "autonomy";
export type VotePosition = "for" | "against" | "abstain" | "uninvolved";
export type ConclaveStatusBucket = "active" | "pending" | "closed";
export type ConclaveStatusFilter = "all" | ConclaveStatusBucket;
export type FactionBloc = "loyalist" | "swing" | "opposition" | "advisory";
export type AlignmentShiftKind = "converging" | "fracturing" | "stable";

export const VOTE_POSITION_META: Record<
  VotePosition,
  { label: string; shortLabel: string; tone: VoteMatrixTone }
> = {
  for: { label: "For", shortLabel: "FOR", tone: "ok" },
  against: { label: "Against", shortLabel: "AGN", tone: "err" },
  abstain: { label: "Abstain", shortLabel: "ABS", tone: "warn" },
  uninvolved: { label: "Not Participating", shortLabel: "—", tone: "neutral" },
};

export const FACTION_BLOC_META: Record<
  FactionBloc,
  { label: string; shortLabel: string; tone: VoteMatrixTone; description: string }
> = {
  loyalist: {
    label: "Loyalist",
    shortLabel: "LOY",
    tone: "ok",
    description: "High-loyalty Shades aligned with Crown order",
  },
  swing: {
    label: "Swing",
    shortLabel: "SWG",
    tone: "cyan",
    description: "Persuadable Shades balancing autonomy and bonds",
  },
  opposition: {
    label: "Opposition",
    shortLabel: "OPP",
    tone: "err",
    description: "Penalized or high-resentment Shades pressuring the Throne",
  },
  advisory: {
    label: "Advisory",
    shortLabel: "ADV",
    tone: "iris",
    description: "Iron Chancellor advisory & fiscal seat",
  },
};

export const CONCLAVE_STATUS_FILTERS: ReadonlyArray<{
  id: ConclaveStatusFilter;
  label: string;
}> = [
  { id: "all", label: "All" },
  { id: "active", label: "Active" },
  { id: "pending", label: "Pending" },
  { id: "closed", label: "Closed" },
];

export interface ShadeFactionInfo {
  shadeId: MatrixMemberId;
  shortName: string;
  bloc: FactionBloc;
  label: string;
  shortLabel: string;
  tone: VoteMatrixTone;
  loyalty: number;
  resentment: number;
  status: string;
}

export interface VoteMatrixCell {
  shadeId: MatrixMemberId;
  position: VotePosition;
  label: string;
  shortLabel: string;
  tone: VoteMatrixTone;
  participated: boolean;
  isSpeaking: boolean;
  stance: string | null;
  rsvpDecision: string | null;
  turnCount: number;
  faction: FactionBloc;
  reason: string;
}

export interface VoteMatrixBondDelta {
  from_id?: string;
  to_id?: string;
  delta?: number;
  reason?: string;
}

export interface VoteMatrixSessionInput {
  id: string;
  mode?: string;
  trigger?: string;
  topic?: string;
  callerId?: string;
  caller_id?: string;
  inviteeIds?: string[];
  invitee_ids?: string[];
  attendees?: string[];
  supervised?: boolean;
  status?: string;
  rsvps?: Record<string, MeetingRsvp>;
  turns?: MeetingTurn[];
  transcript?: MeetingTurn[];
  interventions?: MeetingIntervention[];
  bond_deltas?: VoteMatrixBondDelta[];
  accord?: MeetingAccord | null;
  isLive?: boolean;
  live?: LiveConclaveState | null;
  record?: MeetingRecord | null;
  ts_start?: string;
  ts_end?: string;
}

export interface VoteMatrixRow {
  conclaveId: string;
  topic: string;
  mode: string;
  trigger?: string;
  rawStatus: string;
  statusBucket: ConclaveStatusBucket;
  isLive: boolean;
  activeRound: number;
  maxRounds: number;
  turnCount: number;
  callerId: string;
  leadShadeId: MatrixMemberId;
  accordStatus: "approved" | "vetoed" | "pending" | null;
  cells: Record<MatrixMemberId, VoteMatrixCell>;
  tally: {
    forCount: number;
    againstCount: number;
    abstainCount: number;
    participatingCount: number;
  };
  blocTallies: Record<
    FactionBloc,
    { forCount: number; againstCount: number; abstainCount: number }
  >;
  alignment: {
    label: string;
    tone: VoteMatrixTone;
  };
  alignmentShift: {
    kind: AlignmentShiftKind;
    delta: number;
    label: string;
    tone: VoteMatrixTone;
  };
}

export interface VoteMatrixModel {
  members: ReadonlyArray<MatrixMemberId>;
  factions: Record<MatrixMemberId, ShadeFactionInfo>;
  factionCounts: Record<FactionBloc, number>;
  rows: VoteMatrixRow[];
  statusCounts: Record<ConclaveStatusFilter, number>;
  totals: {
    forCount: number;
    againstCount: number;
    abstainCount: number;
  };
}

const SHADE_ALIAS_MAP: Record<string, string> = {
  reason: "reason",
  logos: "reason",
  space: "space",
  asmoday: "space",
  time: "time",
  istaroth: "time",
  life: "life",
  naberius: "life",
  death: "death",
  ronova: "death",
  economy: "economy",
  gremory: "economy",
  hp: "heavenly_principles",
  throne: "heavenly_principles",
  sovereign: "heavenly_principles",
  celestia: "heavenly_principles",
  heavenly_principles: "heavenly_principles",
};

const FALLBACK_SHORT_NAMES: Record<MatrixMemberId, string> = {
  reason: "Logos",
  space: "Asmoday",
  time: "Istaroth",
  life: "Naberius",
  death: "Ronova",
  economy: "Gremory",
};

const DEFAULT_FACTIONS: Record<MatrixMemberId, FactionBloc> = {
  reason: "loyalist",
  time: "loyalist",
  space: "swing",
  life: "opposition",
  death: "opposition",
  economy: "advisory",
};

const ACTIVE_STATUSES = new Set([
  "inviting",
  "streaming",
  "in_progress",
  "active",
  "deliberating",
  "voting",
]);

const PENDING_STATUSES = new Set([
  "pending",
  "queued",
  "awaiting_approval",
  "awaiting_throne_stamp",
]);

const AGAINST_STANCES = new Set([
  "refuse",
  "rebel",
  "veto",
  "oppose",
  "reject",
  "counter",
  "nay",
  "against",
]);

const ABSTAIN_STANCES = new Set([
  "negotiate",
  "reluctant",
  "appeal",
  "abstain",
  "defer",
  "neutral",
  "undecided",
]);

const FOR_STANCES = new Set([
  "accept",
  "obey",
  "agree",
  "support",
  "approve",
  "resolve",
  "propose",
  "assert",
  "sovereign",
  "decree",
  "aye",
  "for",
]);

const MEMBER_ID_SET = new Set<string>(MATRIX_MEMBER_IDS);

function isMatrixMemberId(id: string): id is MatrixMemberId {
  return MEMBER_ID_SET.has(id);
}

export function normalizeShadeKey(raw?: string | null): string {
  const clean = String(raw || "")
    .trim()
    .replace(/^@/, "")
    .toLowerCase();
  if (!clean) return "";
  return SHADE_ALIAS_MAP[clean] || clean;
}

export function classifyShadeFactions(
  shadesStatus?: ShadesStatusResponse | null
): Record<MatrixMemberId, ShadeFactionInfo> {
  const shades: Record<string, ShadeInfo | undefined> = shadesStatus?.shades || {};
  const advisoryRaw = shadesStatus?.parliament?.advisory_shades || ["economy"];
  const advisorySet = new Set(advisoryRaw.map((id) => normalizeShadeKey(id)));
  const calcMap = shadesStatus?.parliament?.political_calculus || {};

  const out = {} as Record<MatrixMemberId, ShadeFactionInfo>;
  for (const sid of MATRIX_MEMBER_IDS) {
    const shade = shades[sid];
    const calc = calcMap[sid];
    const loyalty = typeof shade?.loyalty === "number" ? shade.loyalty : 60;
    const resentment = typeof shade?.resentment === "number" ? shade.resentment : 20;
    const status = String(shade?.status || "active").toLowerCase();
    const shortName = shade?.name ? String(shade.name).trim() : FALLBACK_SHORT_NAMES[sid];

    let bloc: FactionBloc;
    if (sid === "economy" || advisorySet.has(sid)) {
      bloc = "advisory";
    } else if (!shade) {
      bloc = DEFAULT_FACTIONS[sid];
    } else if (
      status === "censured" ||
      status === "stripped" ||
      status === "exiled" ||
      resentment >= 45 ||
      (typeof calc?.recommended_step === "number" && calc.recommended_step >= 3)
    ) {
      bloc = "opposition";
    } else if (loyalty >= 75 && resentment <= 25) {
      bloc = "loyalist";
    } else {
      bloc = "swing";
    }

    const meta = FACTION_BLOC_META[bloc];
    out[sid] = {
      shadeId: sid,
      shortName,
      bloc,
      label: meta.label,
      shortLabel: meta.shortLabel,
      tone: meta.tone,
      loyalty,
      resentment,
      status,
    };
  }
  return out;
}

function resolveAccord(session: VoteMatrixSessionInput): MeetingAccord | null {
  return session.accord ?? session.record?.accord ?? null;
}

function resolveAccordStatus(
  accord: MeetingAccord | null
): "approved" | "vetoed" | "pending" | null {
  if (!accord) return null;
  const raw = String(
    accord.approval_status || (accord.approved ? "approved" : "pending")
  )
    .trim()
    .toLowerCase();
  if (raw === "vetoed") return "vetoed";
  if (raw === "approved" || accord.approved) return "approved";
  return "pending";
}

export function classifyConclaveStatus(
  session: VoteMatrixSessionInput
): ConclaveStatusBucket {
  const st = String(session.status || "").trim().toLowerCase();
  if (session.isLive === true || ACTIVE_STATUSES.has(st)) {
    return "active";
  }
  if (PENDING_STATUSES.has(st)) {
    return "pending";
  }
  const accord = resolveAccord(session);
  const accStatus = resolveAccordStatus(accord);
  if (accStatus === "pending") {
    return "pending";
  }
  return "closed";
}

function makeCell(
  shadeId: MatrixMemberId,
  position: VotePosition,
  faction: FactionBloc,
  extra: {
    participated: boolean;
    isSpeaking: boolean;
    stance: string | null;
    rsvpDecision: string | null;
    turnCount: number;
    reason: string;
  }
): VoteMatrixCell {
  const meta = VOTE_POSITION_META[position];
  return {
    shadeId,
    position,
    label: meta.label,
    shortLabel: meta.shortLabel,
    tone: meta.tone,
    faction,
    ...extra,
  };
}

export function deriveMemberVoteCell(
  session: VoteMatrixSessionInput,
  shadeId: MatrixMemberId,
  faction: ShadeFactionInfo
): VoteMatrixCell {
  const callerId = normalizeShadeKey(session.callerId ?? session.caller_id);
  const inviteeIds = (session.inviteeIds ?? session.invitee_ids ?? [])
    .map((id) => normalizeShadeKey(id))
    .filter(Boolean);
  const attendees = (session.attendees ?? [])
    .map((id) => normalizeShadeKey(id))
    .filter(Boolean);
  const turns = Array.isArray(session.turns)
    ? session.turns
    : Array.isArray(session.transcript)
    ? session.transcript
    : [];
  const interventions = Array.isArray(session.interventions) ? session.interventions : [];
  const rsvps = session.rsvps ?? {};
  const accord = resolveAccord(session);
  const isLive = Boolean(session.isLive) || ACTIVE_STATUSES.has(String(session.status || "").toLowerCase());
  const activeSpeakerId = normalizeShadeKey(session.live?.activeSpeakerId);

  const rsvpMap = new Map<string, MeetingRsvp>();
  for (const [k, v] of Object.entries(rsvps)) {
    const nk = normalizeShadeKey(k);
    if (nk && v) rsvpMap.set(nk, v);
  }

  const indexedMyTurns = turns
    .map((t, idx) => ({ t, idx }))
    .filter(({ t }) => normalizeShadeKey(t.speaker_id) === shadeId);
  indexedMyTurns.sort((a, b) => {
    const sa = typeof a.t.turn_seq === "number" ? a.t.turn_seq : a.idx;
    const sb = typeof b.t.turn_seq === "number" ? b.t.turn_seq : b.idx;
    return sa - sb;
  });
  const myTurns = indexedMyTurns.map((x) => x.t);

  const accordInterventions = interventions.filter((iv) => {
    const act = String(iv.action || "").trim().toLowerCase();
    return (
      normalizeShadeKey(iv.actor) === shadeId &&
      (act === "approve_accord" || act === "veto_accord")
    );
  });

  const isAccordRuler =
    Boolean(accord) && normalizeShadeKey(accord?.approved_by) === shadeId;

  const participated =
    callerId === shadeId ||
    inviteeIds.includes(shadeId) ||
    attendees.includes(shadeId) ||
    rsvpMap.has(shadeId) ||
    myTurns.length > 0 ||
    accordInterventions.length > 0 ||
    isAccordRuler;

  if (!participated) {
    return makeCell(shadeId, "uninvolved", faction.bloc, {
      participated: false,
      isSpeaking: false,
      stance: null,
      rsvpDecision: null,
      turnCount: 0,
      reason: "Not in conclave",
    });
  }

  const isSpeaking = isLive && activeSpeakerId === shadeId;
  const rsvpDecision = rsvpMap.get(shadeId)?.decision
    ? String(rsvpMap.get(shadeId)!.decision).trim().toLowerCase()
    : null;
  const lastTurn = myTurns.length > 0 ? myTurns[myTurns.length - 1] : null;
  const lastStance = lastTurn?.stance ? String(lastTurn.stance).trim().toLowerCase() : null;

  const baseExtra = {
    participated: true,
    isSpeaking,
    stance: lastStance,
    rsvpDecision,
    turnCount: myTurns.length,
  };

  // 1. Latest explicit accord intervention by this Shade
  if (accordInterventions.length > 0) {
    const lastIv = accordInterventions[accordInterventions.length - 1];
    const act = String(lastIv.action || "").trim().toLowerCase();
    if (act === "veto_accord") {
      return makeCell(shadeId, "against", faction.bloc, {
        ...baseExtra,
        reason: "Vetoed accord",
      });
    }
    return makeCell(shadeId, "for", faction.bloc, {
      ...baseExtra,
      reason: "Approved accord",
    });
  }

  // 2. Explicit accord ruling recorded under approved_by
  if (accord && isAccordRuler) {
    const accStatus = resolveAccordStatus(accord);
    if (accStatus === "vetoed") {
      return makeCell(shadeId, "against", faction.bloc, {
        ...baseExtra,
        reason: "Vetoed accord",
      });
    }
    if (accStatus === "approved") {
      return makeCell(shadeId, "for", faction.bloc, {
        ...baseExtra,
        reason: "Ratified accord",
      });
    }
  }

  // 3. Latest transcript turn stance
  if (lastTurn) {
    if (lastStance && AGAINST_STANCES.has(lastStance)) {
      return makeCell(shadeId, "against", faction.bloc, {
        ...baseExtra,
        reason: `Stance: ${lastStance}`,
      });
    }
    if (lastStance && ABSTAIN_STANCES.has(lastStance)) {
      return makeCell(shadeId, "abstain", faction.bloc, {
        ...baseExtra,
        reason: `Stance: ${lastStance}`,
      });
    }
    if (lastStance && FOR_STANCES.has(lastStance)) {
      return makeCell(shadeId, "for", faction.bloc, {
        ...baseExtra,
        reason: `Stance: ${lastStance}`,
      });
    }
    return makeCell(shadeId, "for", faction.bloc, {
      ...baseExtra,
      reason: lastStance ? `Stance: ${lastStance} (default support)` : "Attended & spoke",
    });
  }

  // 4. RSVP decision when no turns exist yet
  if (rsvpDecision === "rejected" || rsvpDecision === "blocked_exile") {
    return makeCell(shadeId, "against", faction.bloc, {
      ...baseExtra,
      reason: rsvpDecision === "blocked_exile" ? "Blocked (exile)" : "Declined invite",
    });
  }
  if (rsvpDecision === "accepted" || rsvpDecision === "mandatory") {
    return makeCell(shadeId, "abstain", faction.bloc, {
      ...baseExtra,
      reason: isLive ? "Accepted · awaiting turn" : "Attended · no recorded stance",
    });
  }

  // 5. Convener without turns yet
  if (callerId === shadeId) {
    return makeCell(shadeId, "for", faction.bloc, {
      ...baseExtra,
      reason: "Convener",
    });
  }

  // 6. Invited with no response yet
  return makeCell(shadeId, "abstain", faction.bloc, {
    ...baseExtra,
    reason: "Pending response",
  });
}

export function buildConclaveVoteMatrix(
  sessions: ReadonlyArray<VoteMatrixSessionInput>,
  shadesStatus?: ShadesStatusResponse | null
): VoteMatrixModel {
  const factions = classifyShadeFactions(shadesStatus);
  const factionCounts: Record<FactionBloc, number> = {
    loyalist: 0,
    swing: 0,
    opposition: 0,
    advisory: 0,
  };
  for (const sid of MATRIX_MEMBER_IDS) {
    factionCounts[factions[sid].bloc] += 1;
  }

  const statusCounts: Record<ConclaveStatusFilter, number> = {
    all: 0,
    active: 0,
    pending: 0,
    closed: 0,
  };
  const totals = { forCount: 0, againstCount: 0, abstainCount: 0 };

  const rows: VoteMatrixRow[] = sessions.map((session) => {
    const statusBucket = classifyConclaveStatus(session);
    statusCounts.all += 1;
    statusCounts[statusBucket] += 1;

    const callerId = normalizeShadeKey(session.callerId ?? session.caller_id);
    const turns = Array.isArray(session.turns)
      ? session.turns
      : Array.isArray(session.transcript)
      ? session.transcript
      : [];
    const accord = resolveAccord(session);
    const accordStatus = resolveAccordStatus(accord);
    const isLive = statusBucket === "active";

    const cells = {} as Record<MatrixMemberId, VoteMatrixCell>;
    const blocTallies: Record<
      FactionBloc,
      { forCount: number; againstCount: number; abstainCount: number }
    > = {
      loyalist: { forCount: 0, againstCount: 0, abstainCount: 0 },
      swing: { forCount: 0, againstCount: 0, abstainCount: 0 },
      opposition: { forCount: 0, againstCount: 0, abstainCount: 0 },
      advisory: { forCount: 0, againstCount: 0, abstainCount: 0 },
    };

    let forCount = 0;
    let againstCount = 0;
    let abstainCount = 0;
    let participatingCount = 0;
    let firstParticipant: MatrixMemberId | null = null;

    for (const sid of MATRIX_MEMBER_IDS) {
      const cell = deriveMemberVoteCell(session, sid, factions[sid]);
      cells[sid] = cell;
      if (!cell.participated) continue;
      participatingCount += 1;
      if (!firstParticipant) firstParticipant = sid;
      if (cell.position === "for") {
        forCount += 1;
        totals.forCount += 1;
        blocTallies[cell.faction].forCount += 1;
      } else if (cell.position === "against") {
        againstCount += 1;
        totals.againstCount += 1;
        blocTallies[cell.faction].againstCount += 1;
      } else if (cell.position === "abstain") {
        abstainCount += 1;
        totals.abstainCount += 1;
        blocTallies[cell.faction].abstainCount += 1;
      }
    }

    const loy = blocTallies.loyalist;
    const opp = blocTallies.opposition;

    let alignment: { label: string; tone: VoteMatrixTone };
    if (forCount > 0 && againstCount === 0) {
      alignment = { label: "Consensus", tone: "ok" };
    } else if (againstCount > 0 && forCount === 0) {
      alignment = { label: "Unified Defiance", tone: "err" };
    } else if (forCount === 0 && againstCount === 0) {
      alignment = { label: "Pending Quorum", tone: "warn" };
    } else if (
      (loy.forCount > loy.againstCount && opp.againstCount > opp.forCount) ||
      (loy.againstCount > loy.forCount && opp.forCount > opp.againstCount)
    ) {
      alignment = { label: "Bloc Split", tone: "warn" };
    } else if (opp.forCount > loy.forCount) {
      alignment = { label: "Opposition Lead", tone: "err" };
    } else if (loy.forCount > opp.forCount) {
      alignment = { label: "Loyalist Lead", tone: "ok" };
    } else {
      alignment = { label: "Cross-Bloc", tone: "cyan" };
    }

    const bondDeltas = session.record?.bond_deltas ?? session.bond_deltas ?? [];
    const netBondDelta = Math.round(
      bondDeltas.reduce((sum, b) => sum + Number(b?.delta || 0), 0)
    );
    const crossBlocAligned =
      (loy.forCount > 0 && opp.forCount > 0) ||
      (loy.againstCount > 0 && opp.againstCount > 0);

    let alignmentShift: {
      kind: AlignmentShiftKind;
      delta: number;
      label: string;
      tone: VoteMatrixTone;
    };
    if (netBondDelta < 0 || alignment.label === "Bloc Split") {
      alignmentShift = {
        kind: "fracturing",
        delta: netBondDelta,
        label: netBondDelta < 0 ? `${netBondDelta} Drift` : "Bloc Drift",
        tone: "err",
      };
    } else if (
      netBondDelta > 0 ||
      (crossBlocAligned && alignment.label === "Consensus")
    ) {
      alignmentShift = {
        kind: "converging",
        delta: netBondDelta,
        label: netBondDelta > 0 ? `+${netBondDelta} Align` : "Cross-Bloc Align",
        tone: "ok",
      };
    } else {
      alignmentShift = {
        kind: "stable",
        delta: 0,
        label: "Steady",
        tone: "neutral",
      };
    }

    const leadShadeId: MatrixMemberId = isMatrixMemberId(callerId)
      ? callerId
      : firstParticipant ?? "reason";

    const maxTurnRound = turns.reduce(
      (max, t) => Math.max(max, typeof t.round === "number" ? t.round : 0),
      0
    );
    const activeRound =
      typeof session.live?.activeRound === "number" && session.live.activeRound > 0
        ? session.live.activeRound
        : maxTurnRound;
    const maxRounds =
      typeof session.live?.maxRounds === "number" && session.live.maxRounds > 0
        ? session.live.maxRounds
        : Math.max(activeRound, 1);

    return {
      conclaveId: session.id,
      topic: session.topic || "Conclave Session",
      mode: session.mode || "unsupervised_conclave",
      trigger: session.trigger,
      rawStatus: String(session.status || "completed"),
      statusBucket,
      isLive,
      activeRound,
      maxRounds,
      turnCount: turns.length,
      callerId: callerId || "reason",
      leadShadeId,
      accordStatus,
      cells,
      tally: {
        forCount,
        againstCount,
        abstainCount,
        participatingCount,
      },
      blocTallies,
      alignment,
      alignmentShift,
    };
  });

  return {
    members: MATRIX_MEMBER_IDS,
    factions,
    factionCounts,
    rows,
    statusCounts,
    totals,
  };
}

export function filterVoteMatrixRows(
  rows: ReadonlyArray<VoteMatrixRow>,
  statusFilter: ConclaveStatusFilter
): VoteMatrixRow[] {
  if (statusFilter === "all") return [...rows];
  return rows.filter((r) => r.statusBucket === statusFilter);
}

/* ============================================================================
   Live Opinion Heatmap Helpers (Pure, Event-Driven, Zero Side Effects)
   ============================================================================ */

export type OpinionStance = "for" | "against" | "abstain";
export type OpinionStanceFilter = "all" | OpinionStance;
export type OpinionVoteStatusFilter = "all" | "active" | "concluded";

export const OPINION_STANCE_FILTERS: ReadonlyArray<{
  id: OpinionStanceFilter;
  label: string;
}> = [
  { id: "all", label: "All Stances" },
  { id: "for", label: "For" },
  { id: "against", label: "Against" },
  { id: "abstain", label: "Abstain" },
];

export const OPINION_STATUS_FILTERS: ReadonlyArray<{
  id: OpinionVoteStatusFilter;
  label: string;
}> = [
  { id: "all", label: "All Votes" },
  { id: "active", label: "Active" },
  { id: "concluded", label: "Concluded" },
];

export interface PollingBarWidths {
  forPct: number;
  againstPct: number;
  abstainPct: number;
  total: number;
}

export interface OpinionHeatTileStyle {
  backgroundColor: string;
  borderColor: string;
  color: string;
}

export interface ShadeOpinionHeatmapEntry {
  shadeId: MatrixMemberId;
  shortName: string;
  faction: ShadeFactionInfo;
  currentStance: VotePosition;
  currentStanceLabel: string;
  currentTone: VoteMatrixTone;
  currentReason: string;
  isSpeaking: boolean;
  hasLiveVote: boolean;
  forCount: number;
  againstCount: number;
  abstainCount: number;
  participatingCount: number;
  bars: PollingBarWidths;
  momentumScore: number;
  heatIntensity: number;
  recentCells: Array<{
    conclaveId: string;
    topic: string;
    position: VotePosition;
    tone: VoteMatrixTone;
    isActive: boolean;
  }>;
  latestConclaveId: string | null;
}

export interface ConclaveOpinionHeatmapModel {
  statusFilter: OpinionVoteStatusFilter;
  stanceFilter: OpinionStanceFilter;
  statusCounts: Record<OpinionVoteStatusFilter, number>;
  stanceCounts: Record<OpinionStanceFilter, number>;
  totalConclaves: number;
  matchedConclaves: number;
  activeConclavesCount: number;
  aggregateCounts: {
    forCount: number;
    againstCount: number;
    abstainCount: number;
  };
  aggregateBars: PollingBarWidths;
  allShades: ShadeOpinionHeatmapEntry[];
  visibleShades: ShadeOpinionHeatmapEntry[];
}

export function classifyOpinionStance(input: {
  stance?: string | null;
  rsvpDecision?: string | null;
  accordAction?: string | null;
  accordStatus?: string | null;
  isCaller?: boolean;
  hasTurns?: boolean;
}): OpinionStance {
  const accordAction = String(input.accordAction || "").trim().toLowerCase();
  if (
    accordAction === "veto_accord" ||
    accordAction === "veto" ||
    accordAction === "reject"
  ) {
    return "against";
  }
  if (
    accordAction === "approve_accord" ||
    accordAction === "approve" ||
    accordAction === "ratify"
  ) {
    return "for";
  }

  const accordStatus = String(input.accordStatus || "").trim().toLowerCase();
  if (accordStatus === "vetoed") return "against";
  if (accordStatus === "approved") return "for";

  const stance = String(input.stance || "").trim().toLowerCase();
  if (stance) {
    if (AGAINST_STANCES.has(stance)) return "against";
    if (ABSTAIN_STANCES.has(stance)) return "abstain";
    if (FOR_STANCES.has(stance)) return "for";
    return input.hasTurns ? "for" : "abstain";
  }

  if (input.hasTurns === true) return "for";

  const rsvpDecision = String(input.rsvpDecision || "").trim().toLowerCase();
  if (rsvpDecision === "rejected" || rsvpDecision === "blocked_exile") {
    return "against";
  }
  if (rsvpDecision === "accepted" || rsvpDecision === "mandatory") {
    return "abstain";
  }

  if (input.isCaller === true) return "for";

  return "abstain";
}

export function matchesOpinionStatusFilter(
  statusBucket: ConclaveStatusBucket,
  statusFilter: OpinionVoteStatusFilter
): boolean {
  if (statusFilter === "all") return true;
  if (statusFilter === "active") {
    return statusBucket === "active" || statusBucket === "pending";
  }
  return statusBucket === "closed";
}

function sanitizeVoteCount(raw: number): number {
  return Number.isFinite(raw) ? Math.max(0, Math.floor(raw)) : 0;
}

export function computePollingBarWidths(
  forCount: number,
  againstCount: number,
  abstainCount: number
): PollingBarWidths {
  const counts = [
    sanitizeVoteCount(forCount),
    sanitizeVoteCount(againstCount),
    sanitizeVoteCount(abstainCount),
  ];
  const total = counts[0] + counts[1] + counts[2];
  if (total === 0) {
    return { forPct: 0, againstPct: 0, abstainPct: 0, total: 0 };
  }

  const exact = counts.map((c) => (c / total) * 100);
  const floors = exact.map((p) => Math.floor(p));
  let remainder = 100 - (floors[0] + floors[1] + floors[2]);

  const order = [0, 1, 2]
    .filter((i) => counts[i] > 0)
    .sort((a, b) => {
      const fracDiff = exact[b] - floors[b] - (exact[a] - floors[a]);
      if (Math.abs(fracDiff) > 1e-12) return fracDiff;
      return a - b;
    });

  let cursor = 0;
  while (remainder > 0 && order.length > 0) {
    floors[order[cursor % order.length]] += 1;
    remainder -= 1;
    cursor += 1;
  }

  return {
    forPct: floors[0],
    againstPct: floors[1],
    abstainPct: floors[2],
    total,
  };
}

export function getOpinionHeatTileStyle(
  position: VotePosition,
  heatIntensity: number
): OpinionHeatTileStyle {
  const safe = Number.isFinite(heatIntensity) ? heatIntensity : 0;
  const clamped = Math.min(1, Math.max(0, safe));
  const alpha = (0.08 + clamped * 0.16).toFixed(3);

  if (position === "for") {
    return {
      backgroundColor: `rgba(52, 211, 153, ${alpha})`,
      borderColor: "var(--cel-state-ok-line)",
      color: "var(--cel-state-ok)",
    };
  }
  if (position === "against") {
    return {
      backgroundColor: `rgba(244, 93, 116, ${alpha})`,
      borderColor: "var(--cel-state-err-line)",
      color: "var(--cel-state-err)",
    };
  }
  if (position === "abstain") {
    return {
      backgroundColor: `rgba(240, 180, 41, ${alpha})`,
      borderColor: "var(--cel-state-warn-line)",
      color: "var(--cel-state-warn)",
    };
  }
  return {
    backgroundColor: "var(--cel-void)",
    borderColor: "var(--cel-hairline)",
    color: "var(--cel-text-3)",
  };
}

export function filterOpinionHeatmapShades(
  entries: ReadonlyArray<ShadeOpinionHeatmapEntry>,
  stanceFilter: OpinionStanceFilter
): ShadeOpinionHeatmapEntry[] {
  if (stanceFilter === "all") return [...entries];
  return entries.filter((entry) => entry.currentStance === stanceFilter);
}

export function buildConclaveOpinionHeatmap(
  model: VoteMatrixModel,
  options?: {
    statusFilter?: OpinionVoteStatusFilter;
    stanceFilter?: OpinionStanceFilter;
    focusConclaveId?: string | null;
  }
): ConclaveOpinionHeatmapModel {
  const statusFilter: OpinionVoteStatusFilter = options?.statusFilter ?? "all";
  const stanceFilter: OpinionStanceFilter = options?.stanceFilter ?? "all";
  const focusConclaveId = options?.focusConclaveId ?? null;

  const statusCounts: Record<OpinionVoteStatusFilter, number> = {
    all: model.rows.length,
    active: 0,
    concluded: 0,
  };
  for (const row of model.rows) {
    if (matchesOpinionStatusFilter(row.statusBucket, "active")) {
      statusCounts.active += 1;
    } else {
      statusCounts.concluded += 1;
    }
  }

  const matchedRows = model.rows.filter((row) =>
    matchesOpinionStatusFilter(row.statusBucket, statusFilter)
  );
  const activeConclavesCount = matchedRows.filter(
    (row) => row.statusBucket === "active"
  ).length;
  const focusRow = focusConclaveId
    ? matchedRows.find((row) => row.conclaveId === focusConclaveId) ?? null
    : null;

  const aggregateCounts = { forCount: 0, againstCount: 0, abstainCount: 0 };
  const stanceCounts: Record<OpinionStanceFilter, number> = {
    all: MATRIX_MEMBER_IDS.length,
    for: 0,
    against: 0,
    abstain: 0,
  };

  const allShades: ShadeOpinionHeatmapEntry[] = MATRIX_MEMBER_IDS.map((sid) => {
    const faction = model.factions[sid];
    let forCount = 0;
    let againstCount = 0;
    let abstainCount = 0;
    let participatingCount = 0;
    let isSpeaking = false;
    let hasLiveVote = false;
    let firstParticipatingRow: VoteMatrixRow | null = null;
    const recentCells: ShadeOpinionHeatmapEntry["recentCells"] = [];

    for (const row of matchedRows) {
      const cell = row.cells[sid];
      if (!cell || !cell.participated) continue;
      if (!firstParticipatingRow) firstParticipatingRow = row;
      participatingCount += 1;
      if (cell.isSpeaking) isSpeaking = true;
      if (row.statusBucket === "active") hasLiveVote = true;

      if (cell.position === "for") {
        forCount += 1;
        aggregateCounts.forCount += 1;
      } else if (cell.position === "against") {
        againstCount += 1;
        aggregateCounts.againstCount += 1;
      } else if (cell.position === "abstain") {
        abstainCount += 1;
        aggregateCounts.abstainCount += 1;
      }

      if (recentCells.length < 6) {
        recentCells.push({
          conclaveId: row.conclaveId,
          topic: row.topic,
          position: cell.position,
          tone: cell.tone,
          isActive: row.statusBucket === "active",
        });
      }
    }

    const activeSourceRow =
      focusRow && focusRow.cells[sid]?.participated
        ? focusRow
        : firstParticipatingRow;
    const currentCell = activeSourceRow ? activeSourceRow.cells[sid] : null;
    const currentStance: VotePosition = currentCell?.position ?? "uninvolved";
    const meta = VOTE_POSITION_META[currentStance];

    if (
      currentStance === "for" ||
      currentStance === "against" ||
      currentStance === "abstain"
    ) {
      stanceCounts[currentStance] += 1;
    }

    const bars = computePollingBarWidths(forCount, againstCount, abstainCount);
    const momentumScore =
      participatingCount === 0
        ? 0
        : Math.round(((forCount - againstCount) / participatingCount) * 100);
    const heatIntensity =
      participatingCount === 0
        ? 0
        : Math.min(1, Math.max(0.2, Math.abs(momentumScore) / 100));

    return {
      shadeId: sid,
      shortName: faction.shortName,
      faction,
      currentStance,
      currentStanceLabel: meta.label,
      currentTone: meta.tone,
      currentReason: currentCell?.reason ?? "No votes in filter",
      isSpeaking,
      hasLiveVote,
      forCount,
      againstCount,
      abstainCount,
      participatingCount,
      bars,
      momentumScore,
      heatIntensity,
      recentCells,
      latestConclaveId: activeSourceRow?.conclaveId ?? null,
    };
  });

  const aggregateBars = computePollingBarWidths(
    aggregateCounts.forCount,
    aggregateCounts.againstCount,
    aggregateCounts.abstainCount
  );
  const visibleShades = filterOpinionHeatmapShades(allShades, stanceFilter);

  return {
    statusFilter,
    stanceFilter,
    statusCounts,
    stanceCounts,
    totalConclaves: model.rows.length,
    matchedConclaves: matchedRows.length,
    activeConclavesCount,
    aggregateCounts,
    aggregateBars,
    allShades,
    visibleShades,
  };
}
