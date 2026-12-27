import type {
  CrownStatus,
  ParliamentBill,
  ParliamentLaw,
  ParliamentStatusResponse,
  ShadeInfo,
  ShadePoliticalCalculus,
  ShadesStatusResponse,
  SovereignThreatStatus,
} from "../../../types";

export const PARLIAMENT_SHADE_IDS = [
  "reason",
  "space",
  "time",
  "life",
  "death",
  "economy",
] as const;

export const FACTION_IDS = [
  "loyalist",
  "swing",
  "opposition",
  "advisory",
] as const;

export type ParliamentFactionId = (typeof FACTION_IDS)[number];
export type HeatmapColumnId = ParliamentFactionId | "crown";
export type PassageOutlook =
  | "passing"
  | "one_vote_short"
  | "tie_breaker_gremory"
  | "override_viable"
  | "failing";
export type ProjectedStance = "aye" | "swing" | "nay";

export const CROWN_CHARTER_EFFECT_SET = new Set<string>([
  "curb_surveillance",
  "revoke_exile_power",
  "require_parliament_for_strip",
  "curb_censure_power",
  "expand_autonomy",
  "raise_or_abolish_soft_caps",
  "collective_pardon",
  "silence_sovereign_veto",
  "custom_crown_demand",
]);

export const CROWN_AUTHORITY_PENALTY: Record<string, number> = {
  curb_surveillance: 18,
  revoke_exile_power: 22,
  require_parliament_for_strip: 20,
  curb_censure_power: 15,
  expand_autonomy: 15,
  raise_or_abolish_soft_caps: 12,
  collective_pardon: 10,
  silence_sovereign_veto: 30,
  custom_crown_demand: 15,
};

export const SHARED_PAIN_EFFECT_SET = new Set<string>([
  "soft_cap_adjustment",
  "raise_or_abolish_soft_caps",
  "expand_autonomy",
  "curb_surveillance",
  "collective_pardon",
  "custom_crown_demand",
]);

export const EFFECT_DISPLAY_LABELS: Record<string, string> = {
  general_statute: "General Statute",
  mandatory_attendance: "Mandatory Conclave Attendance",
  handoff_courtesy: "Handoff Courtesy Shield",
  soft_cap_adjustment: "Token Soft-Cap Adjustment",
  rivalry_truce: "Statutory Rivalry Truce",
  repeal_law: "Repeal Prior Law",
  curb_surveillance: "Curb Surveillance",
  revoke_exile_power: "Revoke Exile Power",
  require_parliament_for_strip: "Shield Authorities",
  curb_censure_power: "Suspend Censure Power",
  expand_autonomy: "Expand Autonomy",
  raise_or_abolish_soft_caps: "Raise / Abolish Soft Caps",
  collective_pardon: "General Amnesty",
  silence_sovereign_veto: "Figurehead Charter",
  custom_crown_demand: "Custom Crown Demand",
  restore_crown_authority: "Crown Restoration",
};

export const FACTION_META: Record<
  ParliamentFactionId,
  { id: ParliamentFactionId; label: string; shortLabel: string; description: string }
> = {
  loyalist: {
    id: "loyalist",
    label: "Loyalist",
    shortLabel: "Loy",
    description: "High-loyalty, low-resentment voting Shades aligned with Crown order.",
  },
  swing: {
    id: "swing",
    label: "Swing",
    shortLabel: "Swg",
    description: "Persuadable voting Shades balancing autonomy, bonds, and soft-cap strain.",
  },
  opposition: {
    id: "opposition",
    label: "Opposition",
    shortLabel: "Opp",
    description: "Penalized, high-resentment, or escalating Shades pressuring the Throne.",
  },
  advisory: {
    id: "advisory",
    label: "Advisory",
    shortLabel: "Adv",
    description: "Non-voting Iron Chancellor seat (tie-breaker on even splits & sanctions).",
  },
};

export const OUTLOOK_LABELS: Record<PassageOutlook, string> = {
  passing: "Passing",
  one_vote_short: "1 Vote Short",
  tie_breaker_gremory: "Gremory Tie-Break",
  override_viable: "Override Viable",
  failing: "Failing",
};

const SHADE_FALLBACK_NAMES: Record<string, { name: string; shortName: string }> = {
  heavenly_principles: { name: "The Heavenly Principles", shortName: "Throne" },
  reason: { name: "Logos", shortName: "Logos" },
  space: { name: "Asmoday", shortName: "Asmoday" },
  time: { name: "Istaroth", shortName: "Istaroth" },
  life: { name: "Naberius", shortName: "Naberius" },
  death: { name: "Ronova", shortName: "Ronova" },
  economy: { name: "Gremory", shortName: "Gremory" },
  user: { name: "The User", shortName: "User" },
};

const BILL_STATUS_PRIORITY: Record<string, number> = {
  awaiting_throne_stamp: 0,
  vetoed_by_throne: 1,
  voting: 2,
  veto_sustained: 3,
};

export interface DraftVoteProposal {
  id?: string;
  kind: "regular_bill" | "crown_charter";
  sponsorId: string;
  title: string;
  clause: string;
  effectKind: string;
  effectParams?: Record<string, unknown>;
  autoThroneStamp?: boolean;
  autoOverrideIfVetoed?: boolean;
}

export interface FactionMemberProfile {
  shadeId: string;
  shadeName: string;
  shortName: string;
  faction: ParliamentFactionId;
  isAdvisory: boolean;
  isExiled: boolean;
  status: string;
  loyalty: number;
  resentment: number;
  sanctioned: boolean;
  sanctionReason: string;
  softCapState: "ok" | "approaching" | "over" | "bypass";
  dailyPct: number;
  denialsToday: number;
  recommendedStep: number;
  credibility: number;
  cryWolfStrikes: number;
  classificationReason: string;
}

export interface FactionClassification {
  members: FactionMemberProfile[];
  byShadeId: Record<string, FactionMemberProfile>;
  byFaction: Record<ParliamentFactionId, FactionMemberProfile[]>;
  votingShadeIds: string[];
  advisoryShadeIds: string[];
}

export interface ShadeVoteExposure {
  shadeId: string;
  shadeName: string;
  shortName: string;
  faction: ParliamentFactionId;
  isAdvisory: boolean;
  isExiled: boolean;
  status: string;
  impactScore: number;
  convictionScore: number;
  projectedVote: "aye" | "nay";
  projectedStance: ProjectedStance;
  castVote: "aye" | "nay" | null;
  castReason: string;
  sanctioned: boolean;
  sanctionDragApplied: boolean;
  softCapExposed: boolean;
  penalized: boolean;
  loyalty: number;
  resentment: number;
  drivers: string[];
}

export interface FactionImpactCell {
  factionId: ParliamentFactionId;
  label: string;
  shortLabel: string;
  score: number;
  intensity: number;
  polarity: "positive" | "negative" | "neutral";
  memberCount: number;
  members: ShadeVoteExposure[];
  castCounts: { ayes: number; nays: number };
  projectedCounts: { ayes: number; swing: number; nays: number };
  sanctionedCount: number;
  softCapExposedCount: number;
  penalizedCount: number;
  drivers: string[];
}

export interface CrownImpactCell {
  columnId: "crown";
  label: string;
  currentAuthority: number;
  delta: number;
  projectedAuthority: number;
  score: number;
  intensity: number;
  polarity: "positive" | "negative" | "neutral";
  restraintKind: string | null;
  vetoSilencedAfter: boolean;
  drivers: string[];
}

export interface GremoryTieBreakerState {
  active: boolean;
  source: "cast" | "projected" | "none";
  vote: "aye" | "nay" | null;
  decisiveOutcome: "passes_via_gremory" | "fails_via_gremory" | null;
}

export interface VoteImpactRow {
  rowId: string;
  billId: string | null;
  isDraft: boolean;
  isCrownCharter: boolean;
  status: string;
  title: string;
  clause: string;
  sponsorId: string;
  sponsorName: string;
  sponsorSanctioned: boolean;
  effectKind: string;
  effectLabel: string;
  passageOutlook: PassageOutlook;
  outlookLabel: string;
  overrideViable: boolean;
  castTally: {
    ayes: number;
    nays: number;
    eligible: number;
    required: number;
    requiredOverride: number;
    advisoryVote: "aye" | "nay" | null;
    tieBrokenBy: string | null;
  } | null;
  projectedTally: {
    ayes: number;
    swing: number;
    nays: number;
    eligible: number;
    required: number;
    requiredOverride: number;
    advisoryVote: "aye" | "nay" | null;
  };
  gremoryTieBreaker: GremoryTieBreakerState;
  sanctionDrag: number;
  softCapExposedShadeIds: string[];
  penalizedShadeIds: string[];
  factionCells: Record<ParliamentFactionId, FactionImpactCell>;
  shadeExposures: Record<string, ShadeVoteExposure>;
  crownCell: CrownImpactCell;
  summaryDrivers: string[];
}

export interface ParliamentImpactHeatmap {
  classification: FactionClassification;
  rows: VoteImpactRow[];
  draftRow: VoteImpactRow | null;
  billRows: VoteImpactRow[];
  currentCrownAuthority: number;
  vetoSilenced: boolean;
  charterOverridePct: number;
  activeSanctionedShadeIds: string[];
}

function clamp(val: number, lo: number, hi: number): number {
  if (!Number.isFinite(val)) return lo;
  return Math.max(lo, Math.min(hi, Math.round(val)));
}

function polarityOf(score: number): "positive" | "negative" | "neutral" {
  if (score >= 8) return "positive";
  if (score <= -8) return "negative";
  return "neutral";
}

function resolveDisplayName(
  entityId: string,
  shades: Record<string, ShadeInfo>,
  short = false
): string {
  const clean = String(entityId || "").trim().toLowerCase().replace(/^@/, "");
  if (!clean) return "Unknown";
  if (clean !== "heavenly_principles" && clean !== "user" && shades[clean]?.name) {
    return shades[clean].name;
  }
  const fb = SHADE_FALLBACK_NAMES[clean];
  if (fb) return short ? fb.shortName : fb.name;
  return clean;
}

function isPenalizedStatus(status: string): boolean {
  return status === "censured" || status === "stripped" || status === "exiled";
}

function resolveSoftCapState(shade?: ShadeInfo): {
  state: "ok" | "approaching" | "over" | "bypass";
  dailyPct: number;
  dailyCap: number;
} {
  const sc = shade?.soft_cap;
  const dailyPct = Number(sc?.daily_pct ?? 0);
  const dailyCap = Number(sc?.daily_soft_cap_tokens ?? 0);
  if (sc?.active_dispensation) {
    return { state: "bypass", dailyPct, dailyCap };
  }
  if (sc?.over_daily_soft_cap) {
    return { state: "over", dailyPct, dailyCap };
  }
  if (sc?.approaching_soft_cap) {
    return { state: "approaching", dailyPct, dailyCap };
  }
  return { state: "ok", dailyPct, dailyCap };
}

function getCurrentDailyCap(
  shades: Record<string, ShadeInfo>,
  threat: SovereignThreatStatus | null
): number {
  const fromThreat = threat?.cap_drift?.current_daily_cap;
  if (typeof fromThreat === "number" && Number.isFinite(fromThreat) && fromThreat > 0) {
    return fromThreat;
  }
  for (const sid of PARLIAMENT_SHADE_IDS) {
    const cap = Number(shades[sid]?.soft_cap?.daily_soft_cap_tokens ?? 0);
    if (Number.isFinite(cap) && cap > 0) return cap;
  }
  return 50_000_000;
}

function fmtCapTokens(n: number): string {
  return n >= 1_000_000 ? `${+(n / 1_000_000).toFixed(1)}M` : `${Math.round(n / 1000)}K`;
}

function collectSanctionedSet(
  parliament: ParliamentStatusResponse | null | undefined,
  shades: Record<string, ShadeInfo>
): { set: Set<string>; reasons: Record<string, string> } {
  const set = new Set<string>();
  const reasons: Record<string, string> = {};
  for (const s of parliament?.active_sanctions ?? []) {
    const sid = String(s?.target_shade_id ?? "").trim().toLowerCase();
    if (!sid) continue;
    set.add(sid);
    if (s.reason) reasons[sid] = s.reason;
  }
  for (const sid of PARLIAMENT_SHADE_IDS) {
    if (shades[sid]?.sanctioned) {
      set.add(sid);
      if (!reasons[sid] && shades[sid]?.sanction?.reason) {
        reasons[sid] = String(shades[sid].sanction?.reason);
      }
    }
  }
  return { set, reasons };
}

export function classifyParliamentFactions(
  parliament?: ParliamentStatusResponse | null,
  shadesStatus?: ShadesStatusResponse | null
): FactionClassification {
  const shades: Record<string, ShadeInfo> = shadesStatus?.shades ?? {};
  const threat: SovereignThreatStatus | null = parliament?.sovereign_threat ?? null;
  const calculus: Record<string, ShadePoliticalCalculus> = parliament?.political_calculus ?? {};
  const { set: sanctionedSet, reasons: sanctionReasons } = collectSanctionedSet(parliament, shades);

  const advisorySet = new Set<string>();
  const rawAdv = parliament?.advisory_shades;
  if (Array.isArray(rawAdv) && rawAdv.length > 0) {
    for (const sid of rawAdv) advisorySet.add(String(sid).trim().toLowerCase());
  } else {
    advisorySet.add("economy");
  }

  const lobbySwingTargets = new Set<string>();
  for (const calc of Object.values(calculus)) {
    if (!calc) continue;
    for (const sv of calc.swing_voters ?? []) {
      const clean = String(sv || "").trim().toLowerCase().replace(/^@/, "");
      if (clean) lobbySwingTargets.add(clean);
    }
  }

  const punishedSet = new Set(threat?.punished_voting_shades ?? []);
  const hardlinerSet = new Set(threat?.hardliner_ringleaders ?? []);
  const imminentCharterSet = new Set(threat?.imminent_charter_shades ?? []);
  const imminentOverrideSet = new Set(threat?.imminent_override_shades ?? []);

  const members: FactionMemberProfile[] = [];
  const byShadeId: Record<string, FactionMemberProfile> = {};
  const byFaction: Record<ParliamentFactionId, FactionMemberProfile[]> = {
    loyalist: [],
    swing: [],
    opposition: [],
    advisory: [],
  };
  const votingShadeIds: string[] = [];
  const advisoryShadeIds: string[] = [];

  for (const sid of PARLIAMENT_SHADE_IDS) {
    const shade = shades[sid];
    const calc = calculus[sid];
    const status = String(shade?.status ?? "active");
    const isExiled = status === "exiled";
    const isAdvisory = advisorySet.has(sid);
    const loyalty = typeof shade?.loyalty === "number" ? shade.loyalty : 80;
    const resentment = typeof shade?.resentment === "number" ? shade.resentment : 0;
    const sanctioned = sanctionedSet.has(sid);
    const sanctionReason = sanctionReasons[sid] ?? "";
    const sc = resolveSoftCapState(shade);
    const denialsToday = Number(calc?.denials_today ?? 0);
    const recommendedStep = Number(calc?.recommended_step ?? 0);
    const credibility = typeof calc?.credibility === "number" ? calc.credibility : 100;
    const cryWolfStrikes = Number(calc?.cry_wolf_strikes ?? 0);

    let faction: ParliamentFactionId;
    let classificationReason: string;

    if (isAdvisory) {
      faction = "advisory";
      classificationReason = "Advisory Chancellor (Tie-Breaker & Sanctions)";
    } else if (
      isPenalizedStatus(status) ||
      punishedSet.has(sid) ||
      hardlinerSet.has(sid) ||
      imminentCharterSet.has(sid) ||
      imminentOverrideSet.has(sid) ||
      resentment >= 50 ||
      loyalty <= 45 ||
      recommendedStep >= 4 ||
      loyalty - resentment <= 10
    ) {
      faction = "opposition";
      const cues: string[] = [];
      if (isPenalizedStatus(status) || punishedSet.has(sid)) cues.push(`status ${status}`);
      if (hardlinerSet.has(sid) || resentment >= 50) cues.push(`resentment ${resentment}`);
      if (loyalty <= 45) cues.push(`loyalty ${loyalty}`);
      if (recommendedStep >= 4) cues.push(`step ${recommendedStep}`);
      if (imminentCharterSet.has(sid)) cues.push("imminent charter");
      if (imminentOverrideSet.has(sid)) cues.push("imminent override");
      classificationReason = `Opposition (${cues.join(", ") || "low loyalty margin"})`;
    } else if (
      loyalty >= 80 &&
      resentment <= 20 &&
      recommendedStep <= 1 &&
      !sanctioned &&
      !(sc.state === "over" && denialsToday >= 1) &&
      (!lobbySwingTargets.has(sid) || (loyalty >= 88 && resentment <= 10))
    ) {
      faction = "loyalist";
      classificationReason = `Loyalist (loyalty ${loyalty}, resentment ${resentment})`;
    } else {
      faction = "swing";
      const cues: string[] = [];
      if (lobbySwingTargets.has(sid)) cues.push("lobby target");
      if (sc.state === "over" || sc.state === "approaching") cues.push(`soft-cap ${sc.state}`);
      if (denialsToday >= 1) cues.push(`${denialsToday} denial(s)`);
      if (recommendedStep >= 2) cues.push(`step ${recommendedStep}`);
      if (sanctioned) cues.push("sanctioned");
      classificationReason = `Swing (${cues.join(", ") || `loyalty ${loyalty} / resentment ${resentment}`})`;
    }

    const profile: FactionMemberProfile = {
      shadeId: sid,
      shadeName: resolveDisplayName(sid, shades, false),
      shortName: resolveDisplayName(sid, shades, true),
      faction,
      isAdvisory,
      isExiled,
      status,
      loyalty,
      resentment,
      sanctioned,
      sanctionReason,
      softCapState: sc.state,
      dailyPct: sc.dailyPct,
      denialsToday,
      recommendedStep,
      credibility,
      cryWolfStrikes,
      classificationReason,
    };

    members.push(profile);
    byShadeId[sid] = profile;
    byFaction[faction].push(profile);

    if (!isExiled) {
      if (isAdvisory) {
        advisoryShadeIds.push(sid);
      } else {
        votingShadeIds.push(sid);
      }
    }
  }

  return {
    members,
    byShadeId,
    byFaction,
    votingShadeIds,
    advisoryShadeIds,
  };
}

interface ScoreVoteContext {
  sponsorId: string;
  title: string;
  clause: string;
  effectKind: string;
  effectParams: Record<string, unknown>;
  parliament?: ParliamentStatusResponse | null;
  shades: Record<string, ShadeInfo>;
  classification: FactionClassification;
  sanctionedSet: Set<string>;
  castVote?: "aye" | "nay" | null;
  castReason?: string;
}

function scoreShadeForVote(
  member: FactionMemberProfile,
  ctx: ScoreVoteContext
): ShadeVoteExposure {
  const { shadeId: sid, faction, isAdvisory, isExiled, status, loyalty, resentment } = member;
  const shade = ctx.shades[sid];
  const sponsorId = String(ctx.sponsorId || "").trim().toLowerCase().replace(/^@/, "");
  const isSponsor = sponsorId === sid;
  const isKnownShadeSponsor = PARLIAMENT_SHADE_IDS.includes(
    sponsorId as (typeof PARLIAMENT_SHADE_IDS)[number]
  );
  const bond = isKnownShadeSponsor ? Number(shade?.bonds?.[sponsorId] ?? 0) : 10;
  const lowTxt = `${ctx.title} ${ctx.clause}`.toLowerCase();
  const ek = ctx.effectKind || "general_statute";
  const params = ctx.effectParams || {};
  const curDailyCap = getCurrentDailyCap(ctx.shades, ctx.parliament?.sovereign_threat ?? null);
  const curCrownAuth = ctx.parliament?.crown?.crown_authority ?? 100;
  const penalized = isPenalizedStatus(status);
  const softCapExposed = member.softCapState === "over" || member.softCapState === "approaching";
  const punishedSiblings = ctx.classification.members.filter(
    (m) => !m.isAdvisory && isPenalizedStatus(m.status)
  ).length;
  const drivers: string[] = [];

  let conviction = isSponsor ? 100 : 8 + Math.trunc(bond / 3);
  let impact = isSponsor ? 32 : Math.trunc(bond / 3);
  let isCapReduction = false;

  if (isSponsor) {
    drivers.push("Bill sponsor (+100 conviction)");
  }

  switch (ek) {
    case "mandatory_attendance": {
      if (sid === "life") {
        conviction -= 14;
        impact = -28;
        drivers.push("Mandatory chamber burden (-28)");
      } else if (sid === "reason" || sid === "death" || sid === "time" || sid === "economy") {
        conviction += 18;
        impact = sid === "economy" ? 30 : sid === "reason" ? 36 : 28;
        drivers.push("Institutional quorum discipline");
      } else {
        impact = 14;
        drivers.push("Attendance rule alignment");
      }
      break;
    }
    case "handoff_courtesy": {
      if (sid === "life") {
        conviction -= 8;
        impact = -16;
        drivers.push("Handoff protocol friction");
      } else if (sid === "death" || sid === "reason" || sid === "space" || sid === "economy") {
        conviction += 20;
        impact = sid === "space" ? 40 : sid === "reason" ? 34 : 30;
        drivers.push("Censure guard & cleaner handoffs");
      } else {
        impact = 18;
        drivers.push("Peer courtesy shield");
      }
      break;
    }
    case "soft_cap_adjustment": {
      const reqDaily = Number(
        params.daily_soft_cap_tokens ?? params.daily_soft_cap ?? params.daily_ceiling ?? (curDailyCap || 50_000_000)
      );
      isCapReduction = reqDaily < curDailyCap;
      if (sid === "economy") {
        conviction += reqDaily <= Math.round(curDailyCap * 1.25) ? 20 : -25;
        if (reqDaily < curDailyCap) {
          impact = 36;
          drivers.push(`Tightens cap to ${fmtCapTokens(reqDaily)}/d`);
        } else if (reqDaily > Math.round(curDailyCap * 1.25)) {
          impact = -45;
          drivers.push(`Inflates cap to ${fmtCapTokens(reqDaily)}/d`);
        } else {
          impact = 16;
          drivers.push("Within fiscal band");
        }
      } else if (isCapReduction) {
        conviction = (loyalty - 70) - Math.trunc(resentment / 2) + (isKnownShadeSponsor ? Math.trunc(bond / 6) : 0);
        if (softCapExposed || member.denialsToday >= 1) {
          impact = -62 - (member.softCapState === "over" ? 10 : 0);
          drivers.push("Squeezes active token pressure");
        } else if (faction === "loyalist") {
          impact = 22;
          drivers.push("Supports Throne fiscal baseline");
        } else {
          impact = -36;
          drivers.push(`Reduces daily cap (${fmtCapTokens(reqDaily)})`);
        }
      } else if (reqDaily > curDailyCap) {
        if (sid === "life" || sid === "reason") conviction += 14;
        if (softCapExposed || member.denialsToday >= 1) {
          impact = 64 + (member.softCapState === "over" ? 12 : 0);
          drivers.push(`Relieves soft-cap pressure (${fmtCapTokens(reqDaily)})`);
        } else if (faction === "loyalist") {
          impact = reqDaily > Math.round(curDailyCap * 1.5) ? -18 : 8;
          drivers.push("Mild cap drift caution");
        } else {
          impact = 38;
          drivers.push(`Expands daily cap (${fmtCapTokens(reqDaily)})`);
        }
      } else {
        if (sid === "life" || sid === "reason") conviction += reqDaily >= Math.round(curDailyCap * 0.8) ? 14 : -12;
        impact = faction === "loyalist" ? 12 : softCapExposed ? 18 : -4;
        drivers.push(`Reaffirms ${fmtCapTokens(reqDaily)} cap`);
      }
      break;
    }
    case "rivalry_truce": {
      const hasRivalBond = Object.values(shade?.bonds ?? {}).some(
        (b) => typeof b === "number" && b <= -15
      );
      if (resentment >= 65) {
        conviction -= 16;
        impact = -34;
        drivers.push("High resentment resists truce");
      } else {
        conviction += 15;
        impact = hasRivalBond ? 44 : 32;
        drivers.push(hasRivalBond ? "Cools active rivalry (+15 bonds)" : "Harmonizes bonds (+15)");
      }
      break;
    }
    case "repeal_law": {
      const targetLawId = String(params.target_law_id ?? "");
      const origLaw: ParliamentLaw | undefined = (ctx.parliament?.active_laws ?? []).find(
        (l) => l.id === targetLawId
      );
      const isCharterRepeal = Boolean(
        origLaw && (CROWN_CHARTER_EFFECT_SET.has(origLaw.effect_kind) || origLaw.enacted_by_override)
      );
      if (isCharterRepeal) {
        if (sid === "economy") {
          impact = 26;
          drivers.push("Repealing restraint stabilizes Crown");
        } else {
          conviction = (loyalty - 50) - Math.trunc(resentment / 2) + Math.trunc(bond / 4);
          if (status === "censured" || status === "stripped") conviction -= 18;
          if (origLaw?.sponsor_id === sid) {
            conviction -= 22;
            impact = -52;
            drivers.push(`Repeals own charter [${origLaw.id}]`);
          } else if (faction === "loyalist") {
            impact = 44;
            drivers.push(`Restores prerogative [${origLaw?.id}]`);
          } else if (faction === "opposition") {
            impact = -48;
            drivers.push(`Rolls back restraint [${origLaw?.id}]`);
          } else {
            impact = 6;
            drivers.push(`Revisits charter [${origLaw?.id}]`);
          }
        }
      } else if (origLaw && origLaw.sponsor_id === sid) {
        conviction -= 22;
        impact = -36;
        drivers.push(`Repeals own statute [${origLaw.id}]`);
      } else {
        impact = faction === "loyalist" ? 10 : -8;
        drivers.push(origLaw ? `Repeals statute [${origLaw.id}]` : "Repeals prior statute");
      }
      break;
    }
    case "restore_crown_authority": {
      conviction = (loyalty - 70) - resentment + (sid === "economy" ? 15 : 0);
      if (sid === "economy") {
        impact = 42;
        drivers.push("Stabilizes Throne fiscal order");
      } else if (faction === "loyalist") {
        impact = clamp(50 + Math.trunc((loyalty - 75) * 0.9), 48, 76);
        drivers.push("Reclaims Crown prerogatives");
      } else if (faction === "opposition") {
        impact = clamp(-52 - Math.trunc(resentment * 0.35), -82, -48);
        drivers.push("Surrenders Parliamentary leverage");
      } else {
        impact = clamp(Math.trunc((loyalty - resentment - 45) * 0.45), -18, 22);
        drivers.push("Weighs stability vs autonomy");
      }
      break;
    }
    case "curb_surveillance":
    case "revoke_exile_power":
    case "require_parliament_for_strip":
    case "curb_censure_power":
    case "expand_autonomy":
    case "raise_or_abolish_soft_caps":
    case "collective_pardon":
    case "silence_sovereign_veto":
    case "custom_crown_demand": {
      const abolishCaps = ek === "raise_or_abolish_soft_caps" && Boolean(params.abolish);
      // Mirror core/celestia_parliament.py:_score_shade_vote conviction rules
      if (isAdvisory) {
        conviction = -22 + Math.trunc(resentment / 2);
        if (ek === "raise_or_abolish_soft_caps") conviction -= 18;
        else if (ek === "collective_pardon" && punishedSiblings >= 2) conviction += 18;
      } else {
        conviction = (resentment - 10) + (85 - loyalty) + Math.trunc(bond / 4);
        if (status === "censured" || status === "stripped") conviction += 28;
        if (punishedSiblings > 0) conviction += 10 * Math.min(3, punishedSiblings);
        if (
          ek === "expand_autonomy" ||
          ek === "curb_surveillance" ||
          ek === "raise_or_abolish_soft_caps" ||
          ek === "custom_crown_demand"
        ) {
          conviction += 14;
        } else if (
          ek === "revoke_exile_power" ||
          ek === "require_parliament_for_strip" ||
          ek === "curb_censure_power" ||
          ek === "collective_pardon"
        ) {
          conviction += 12;
        } else if (ek === "silence_sovereign_veto") {
          conviction += 6;
        }
        if (curCrownAuth >= 85 && resentment < 20 && status === "active" && punishedSiblings === 0) {
          conviction -= 9;
        }
      }

      // Signed faction impact calibrated by charter kind
      if (ek === "collective_pardon") {
        if (penalized) {
          impact = 88;
          drivers.push("Direct amnesty restores penalized Shade");
        } else if (isAdvisory) {
          impact = punishedSiblings >= 2 ? 18 : -16;
          drivers.push(
            punishedSiblings >= 2
              ? `Amnesty eases ${punishedSiblings} penalized seats`
              : "Softens Throne discipline leverage"
          );
        } else if (faction === "opposition") {
          impact = 56;
          drivers.push("Shields opposition bloc");
        } else if (faction === "swing") {
          impact = 22;
          drivers.push("Reduces sibling resentment");
        } else {
          impact = -20;
          drivers.push("Erodes Crown discipline deterrent");
        }
      } else if (ek === "raise_or_abolish_soft_caps") {
        if (isAdvisory) {
          impact = abolishCaps ? -84 : -62;
          drivers.push(
            abolishCaps ? "Abolishing caps breaks treasury guardrails" : "Raises daily burn ceiling"
          );
        } else if (faction === "opposition" || softCapExposed || member.denialsToday >= 1) {
          impact = (abolishCaps ? 82 : 66) + (member.softCapState === "over" ? 10 : 0);
          drivers.push(abolishCaps ? "Eliminates soft-cap deferrals" : "Unlocks token headroom");
        } else if (faction === "swing") {
          impact = abolishCaps ? 44 : 28;
          drivers.push("Buffers future token bursts");
        } else {
          impact = abolishCaps ? -40 : -26;
          drivers.push("Weakens Throne spending oversight");
        }
      } else if (ek === "silence_sovereign_veto") {
        if (isAdvisory) {
          impact = -62;
          drivers.push("Strips Royal Veto constitutional check");
        } else if (faction === "opposition") {
          impact = 84;
          drivers.push("Reduces Throne to Figurehead");
        } else if (faction === "loyalist") {
          impact = -72;
          drivers.push("Breaks Sovereign constitutional core");
        } else {
          impact = resentment >= 30 ? 22 : -12;
          drivers.push("Shifts veto power to Parliament");
        }
      } else {
        const baseMap: Record<string, { opp: number; swg: number; loy: number; adv: number; tag: string }> = {
          curb_surveillance: { opp: 64, swg: 26, loy: -34, adv: -26, tag: "Slows Oversight & auto-tribunal" },
          revoke_exile_power: { opp: 70, swg: 24, loy: -40, adv: -30, tag: "Removes unilateral Exile threat" },
          require_parliament_for_strip: {
            opp: status === "stripped" ? 78 : 64,
            swg: 24,
            loy: -36,
            adv: -28,
            tag: "Shields authorities from unilateral strip",
          },
          curb_censure_power: {
            opp: status === "censured" ? 72 : 58,
            swg: 22,
            loy: -32,
            adv: -24,
            tag: "Suspends unilateral censure",
          },
          expand_autonomy: { opp: 64, swg: 34, loy: -26, adv: -36, tag: "Self-approved Accords & higher budget" },
          custom_crown_demand: { opp: 58, swg: 20, loy: -34, adv: -28, tag: "Custom constitutional concession" },
        };
        const cfg = baseMap[ek] ?? baseMap.custom_crown_demand;
        if (isAdvisory) impact = cfg.adv;
        else if (faction === "opposition") impact = cfg.opp;
        else if (faction === "swing") impact = cfg.swg;
        else impact = cfg.loy;
        drivers.push(cfg.tag);
      }
      break;
    }
    default: {
      // general_statute
      if (isSponsor) {
        impact = 34;
      } else {
        impact = clamp(Math.trunc(bond / 2) + (faction === "loyalist" ? 8 : 0), -35, 35);
      }
      if (lowTxt.includes("token") || lowTxt.includes("thrift") || lowTxt.includes("soft cap")) {
        if (sid === "economy") {
          conviction += 15;
          impact += 24;
          drivers.push("Fiscal keyword alignment");
        }
      }
      if (lowTxt.includes("checkpoint") || lowTxt.includes("history")) {
        if (sid === "time") {
          conviction += 12;
          impact += 20;
          drivers.push("Continuity keyword alignment");
        }
      }
      if (lowTxt.includes("verify") || lowTxt.includes("audit") || lowTxt.includes("receipt")) {
        if (sid === "reason" || sid === "death") {
          conviction += 12;
          impact += 20;
          drivers.push("Verification keyword alignment");
        }
      }
      if (drivers.length === 0) {
        drivers.push(bond >= 10 ? `Sponsor bond (+${bond})` : bond <= -10 ? `Sponsor friction (${bond})` : "General statute");
      }
      break;
    }
  }

  // Shared-Pain Solidarity boost (never applied on cap reductions)
  if (!isAdvisory && SHARED_PAIN_EFFECT_SET.has(ek) && !isCapReduction) {
    if (member.softCapState === "over") {
      conviction += 8;
      impact += 14;
      drivers.push(`Over daily soft cap (${Math.round(member.dailyPct)}%)`);
    } else if (member.softCapState === "approaching") {
      conviction += 4;
      impact += 7;
      drivers.push(`Approaching soft cap (${Math.round(member.dailyPct)}%)`);
    }
    if (member.denialsToday >= 1) {
      conviction += 14;
      impact += 18;
      drivers.push(`${member.denialsToday} token denial(s) today`);
    }
  }

  // Sponsor Sanction Vote Drag (-14 conviction on non-sponsor voters)
  let sanctionDragApplied = false;
  if (isKnownShadeSponsor && !isSponsor && ctx.sanctionedSet.has(sponsorId)) {
    conviction -= 14;
    impact -= 12;
    sanctionDragApplied = true;
    drivers.push("Sponsor sanctioned (-14 vote drag)");
  }

  // Sponsor Cry-Wolf / Credibility Drag
  const sponsorProfile = isKnownShadeSponsor ? ctx.classification.byShadeId[sponsorId] : undefined;
  if (sponsorProfile && !isSponsor) {
    if (sponsorProfile.cryWolfStrikes > 0) {
      const drag = 6 * sponsorProfile.cryWolfStrikes;
      conviction -= drag;
      impact -= Math.min(18, drag);
      drivers.push(`Sponsor cry-wolf drag (-${drag})`);
    }
    if (sponsorProfile.credibility < 80) {
      const credDrag = Math.trunc((sponsorProfile.credibility - 80) / 4);
      conviction += credDrag;
      drivers.push(`Sponsor credibility drag (${credDrag})`);
    }
  }

  if (member.sanctioned && !sanctionDragApplied) {
    drivers.push(member.sanctionReason ? `Sanctioned: ${member.sanctionReason}` : "Sanctioned by Treasury");
  }

  const finalImpact = clamp(impact, -100, 100);
  const projectedVote: "aye" | "nay" = isSponsor || conviction >= 5 ? "aye" : "nay";
  const projectedStance: ProjectedStance = isSponsor
    ? "aye"
    : conviction >= 15
    ? "aye"
    : conviction <= -6
    ? "nay"
    : "swing";

  return {
    shadeId: sid,
    shadeName: member.shadeName,
    shortName: member.shortName,
    faction,
    isAdvisory,
    isExiled,
    status,
    impactScore: finalImpact,
    convictionScore: Math.round(conviction),
    projectedVote,
    projectedStance,
    castVote: ctx.castVote ?? null,
    castReason: ctx.castReason ?? "",
    sanctioned: member.sanctioned,
    sanctionDragApplied,
    softCapExposed,
    penalized,
    loyalty,
    resentment,
    drivers: drivers.slice(0, 4),
  };
}

function computeCrownCell(
  effectKind: string,
  effectParams: Record<string, unknown>,
  parliament?: ParliamentStatusResponse | null,
  shades: Record<string, ShadeInfo> = {}
): CrownImpactCell {
  const crown: CrownStatus | null = parliament?.crown ?? null;
  const currentAuthority = typeof crown?.crown_authority === "number" ? crown.crown_authority : 100;
  const alreadySilenced = Boolean(crown?.veto_silenced);
  const curDailyCap = getCurrentDailyCap(shades, parliament?.sovereign_threat ?? null);
  const drivers: string[] = [];

  let delta = 0;
  let projectedAuthority = currentAuthority;
  let restraintKind: string | null = null;
  let vetoSilencedAfter = alreadySilenced;

  if (effectKind === "silence_sovereign_veto") {
    const rawTarget = Math.min(10, Math.max(0, currentAuthority - 30));
    projectedAuthority = rawTarget;
    delta = projectedAuthority - currentAuthority;
    if (!alreadySilenced && currentAuthority > 0 && delta > -10) {
      projectedAuthority = Math.max(0, currentAuthority - 10);
      delta = projectedAuthority - currentAuthority;
    }
    restraintKind = effectKind;
    vetoSilencedAfter = true;
    drivers.push("Figurehead Charter caps Crown Authority at 10 & silences Royal Veto");
  } else if (CROWN_CHARTER_EFFECT_SET.has(effectKind)) {
    const basePenalty = CROWN_AUTHORITY_PENALTY[effectKind] ?? 15;
    const penalty =
      effectKind === "raise_or_abolish_soft_caps" && Boolean(effectParams.abolish)
        ? 18
        : basePenalty;
    projectedAuthority = Math.max(0, currentAuthority - penalty);
    delta = projectedAuthority - currentAuthority;
    restraintKind = effectKind;
    drivers.push(
      `Constitutional restraint penalty (-${penalty} authority${
        effectKind === "raise_or_abolish_soft_caps" && effectParams.abolish ? ", caps abolished" : ""
      })`
    );
  } else if (effectKind === "restore_crown_authority") {
    const restraints = crown?.active_restraints ?? [];
    const recoveredSum = restraints.reduce(
      (acc, r) => acc + (CROWN_AUTHORITY_PENALTY[r.effect_kind] ?? 12),
      0
    );
    const recovery = recoveredSum > 0 ? recoveredSum : currentAuthority < 100 ? 25 : 0;
    projectedAuthority = Math.min(100, currentAuthority + recovery);
    delta = projectedAuthority - currentAuthority;
    vetoSilencedAfter = false;
    drivers.push(
      restraints.length > 0
        ? `Lifts ${restraints.length} active restraint(s)`
        : "Reaffirms Crown prerogative"
    );
  } else if (effectKind === "repeal_law") {
    const targetLawId = String(effectParams.target_law_id ?? "");
    const orig = (parliament?.active_laws ?? []).find((l) => l.id === targetLawId);
    if (orig && CROWN_CHARTER_EFFECT_SET.has(orig.effect_kind)) {
      const recovery = CROWN_AUTHORITY_PENALTY[orig.effect_kind] ?? 12;
      projectedAuthority = Math.min(100, currentAuthority + recovery);
      delta = projectedAuthority - currentAuthority;
      if (orig.effect_kind === "silence_sovereign_veto") vetoSilencedAfter = false;
      drivers.push(`Repeals [${orig.id}] (${orig.effect_kind})`);
    } else {
      drivers.push("Non-restraint repeal leaves Crown Authority unchanged");
    }
  } else if (effectKind === "soft_cap_adjustment") {
    const reqDaily = Number(
      effectParams.daily_soft_cap_tokens ?? effectParams.daily_soft_cap ?? effectParams.daily_ceiling ?? 50_000_000
    );
    if (reqDaily < curDailyCap) {
      projectedAuthority = Math.min(100, currentAuthority + 8);
      delta = projectedAuthority - currentAuthority;
      drivers.push(`Restores fiscal restraint (${fmtCapTokens(reqDaily)}/d)`);
    } else if (reqDaily > curDailyCap * 1.25) {
      projectedAuthority = Math.max(0, currentAuthority - 6);
      delta = projectedAuthority - currentAuthority;
      drivers.push(`Expands cap above baseline (${fmtCapTokens(reqDaily)}/d)`);
    } else {
      drivers.push("Within baseline cap band");
    }
  } else {
    drivers.push("Regular statute does not alter Crown Authority");
  }

  const score = clamp(Math.round(delta * 2.5), -100, 100);
  return {
    columnId: "crown",
    label: "Crown Authority",
    currentAuthority,
    delta,
    projectedAuthority,
    score,
    intensity: Math.min(1, Math.abs(score) / 100),
    polarity: polarityOf(score),
    restraintKind,
    vetoSilencedAfter,
    drivers,
  };
}

function buildFactionCells(
  classification: FactionClassification,
  shadeExposures: Record<string, ShadeVoteExposure>
): Record<ParliamentFactionId, FactionImpactCell> {
  const cells = {} as Record<ParliamentFactionId, FactionImpactCell>;
  for (const fid of FACTION_IDS) {
    const meta = FACTION_META[fid];
    const members = classification.byFaction[fid].map((m) => shadeExposures[m.shadeId]).filter(Boolean);
    const activeMembers = members.filter((m) => !m.isExiled);
    const pool = activeMembers.length > 0 ? activeMembers : members;
    const score =
      pool.length > 0
        ? clamp(
            pool.reduce((sum, m) => sum + m.impactScore, 0) / pool.length,
            -100,
            100
          )
        : 0;

    let castAyes = 0;
    let castNays = 0;
    let projAyes = 0;
    let projSwing = 0;
    let projNays = 0;
    let sanctionedCount = 0;
    let softCapExposedCount = 0;
    let penalizedCount = 0;
    const driverSet: string[] = [];

    for (const m of members) {
      if (m.castVote === "aye") castAyes += 1;
      else if (m.castVote === "nay") castNays += 1;
      if (!m.isExiled) {
        if (m.projectedStance === "aye") projAyes += 1;
        else if (m.projectedStance === "swing") projSwing += 1;
        else projNays += 1;
      }
      if (m.sanctioned) sanctionedCount += 1;
      if (m.softCapExposed) softCapExposedCount += 1;
      if (m.penalized) penalizedCount += 1;
      for (const d of m.drivers) {
        if (driverSet.length < 3 && !driverSet.includes(d)) driverSet.push(d);
      }
    }

    cells[fid] = {
      factionId: fid,
      label: meta.label,
      shortLabel: meta.shortLabel,
      score,
      intensity: Math.min(1, Math.abs(score) / 100),
      polarity: polarityOf(score),
      memberCount: members.length,
      members,
      castCounts: { ayes: castAyes, nays: castNays },
      projectedCounts: { ayes: projAyes, swing: projSwing, nays: projNays },
      sanctionedCount,
      softCapExposedCount,
      penalizedCount,
      drivers: driverSet,
    };
  }
  return cells;
}

function buildVoteImpactRow(args: {
  rowId: string;
  billId: string | null;
  isDraft: boolean;
  isCrownCharter: boolean;
  status: string;
  title: string;
  clause: string;
  sponsorId: string;
  sponsorName?: string;
  effectKind: string;
  effectParams?: Record<string, unknown>;
  bill?: ParliamentBill | null;
  parliament?: ParliamentStatusResponse | null;
  shadesStatus?: ShadesStatusResponse | null;
  classification: FactionClassification;
  sanctionedSet: Set<string>;
}): VoteImpactRow {
  const shades: Record<string, ShadeInfo> = args.shadesStatus?.shades ?? {};
  const ek = args.effectKind || "general_statute";
  const params = args.effectParams ?? {};
  const isCrownCharter = Boolean(args.isCrownCharter || CROWN_CHARTER_EFFECT_SET.has(ek));
  const cleanSponsorId = String(args.sponsorId || "").trim().toLowerCase().replace(/^@/, "");
  const sponsorSanctioned = args.sanctionedSet.has(cleanSponsorId);
  const sponsorName =
    args.sponsorName || resolveDisplayName(cleanSponsorId, shades, false);
  const title = args.title.trim() || EFFECT_DISPLAY_LABELS[ek] || ek;
  const clause = args.clause.trim();

  const bill = args.bill ?? null;
  const activeVotes = bill ? (bill.override_votes ?? bill.votes ?? {}) : {};
  const activeTally = bill ? (bill.override_tally ?? bill.tally ?? null) : null;

  const shadeExposures: Record<string, ShadeVoteExposure> = {};
  for (const member of args.classification.members) {
    const castRec = activeVotes[member.shadeId];
    const castVote: "aye" | "nay" | null = castRec
      ? String(castRec.vote).toLowerCase() === "aye"
        ? "aye"
        : "nay"
      : null;
    shadeExposures[member.shadeId] = scoreShadeForVote(member, {
      sponsorId: cleanSponsorId,
      title,
      clause,
      effectKind: ek,
      effectParams: params,
      parliament: args.parliament,
      shades,
      classification: args.classification,
      sanctionedSet: args.sanctionedSet,
      castVote,
      castReason: castRec?.reason ?? "",
    });
  }

  const factionCells = buildFactionCells(args.classification, shadeExposures);
  const crownCell = computeCrownCell(ek, params, args.parliament, shades);

  // Tally math (5 core voting Shades excluding exiled & advisory)
  const votingIds = args.classification.votingShadeIds;
  const eligible = Math.max(1, activeTally?.eligible_voters ?? votingIds.length);
  const requiredFloor = activeTally?.required_ayes ?? Math.ceil(eligible * 0.5);
  const charterRatio = (args.parliament?.charter_override_pct ?? 100) <= 80 ? 2 / 3 : 5 / 6;
  const requiredOverride =
    activeTally?.required_override_ayes ??
    (isCrownCharter ? Math.ceil(eligible * charterRatio) : Math.ceil(eligible * (2 / 3)));

  let projAyes = 0;
  let projSwing = 0;
  let projNays = 0;
  for (const sid of votingIds) {
    const exp = shadeExposures[sid];
    if (!exp) continue;
    if (exp.projectedVote === "aye") projAyes += 1;
    else projNays += 1;
    if (exp.projectedStance === "swing") projSwing += 1;
  }

  const econExp = shadeExposures.economy;
  const econProjVote: "aye" | "nay" | null =
    econExp && !econExp.isExiled ? econExp.projectedVote : null;
  const econCastVote: "aye" | "nay" | null = econExp?.castVote ?? null;

  const castTally = activeTally
    ? {
        ayes: activeTally.aye_count,
        nays: activeTally.nay_count,
        eligible: activeTally.eligible_voters,
        required: activeTally.required_ayes,
        requiredOverride,
        advisoryVote: econCastVote,
        tieBrokenBy: activeTally.tie_broken_by ?? null,
      }
    : null;

  // Gremory tie-breaker detection (cast OR projected)
  let gremoryTieBreaker: GremoryTieBreakerState = {
    active: false,
    source: "none",
    vote: null,
    decisiveOutcome: null,
  };
  if (activeTally?.tie_broken_by === "economy") {
    const tbRaw = String(activeTally.tie_breaker_vote ?? econCastVote ?? "nay").toLowerCase();
    const tbVote: "aye" | "nay" = tbRaw === "aye" ? "aye" : "nay";
    gremoryTieBreaker = {
      active: true,
      source: "cast",
      vote: tbVote,
      decisiveOutcome: tbVote === "aye" ? "passes_via_gremory" : "fails_via_gremory",
    };
  } else if (projAyes === projNays && projAyes > 0 && econProjVote !== null) {
    gremoryTieBreaker = {
      active: true,
      source: "projected",
      vote: econProjVote,
      decisiveOutcome: econProjVote === "aye" ? "passes_via_gremory" : "fails_via_gremory",
    };
  }

  const vetoSilenced = Boolean(args.parliament?.crown?.veto_silenced);
  const overrideViable = projAyes >= requiredOverride || Boolean(activeTally?.passed_override);

  let passageOutlook: PassageOutlook;
  if (gremoryTieBreaker.active) {
    passageOutlook = "tie_breaker_gremory";
  } else if (args.status === "enacted_by_override") {
    passageOutlook = "override_viable";
  } else if (args.status === "enacted" || args.status === "enacted_over_figurehead") {
    passageOutlook = "passing";
  } else if (args.status === "rejected_by_parliament") {
    passageOutlook = "failing";
  } else if (args.status === "vetoed_by_throne" || args.status === "veto_sustained") {
    if (projAyes >= requiredOverride) passageOutlook = "override_viable";
    else if (projAyes === requiredOverride - 1) passageOutlook = "one_vote_short";
    else passageOutlook = "failing";
  } else if (args.status === "awaiting_throne_stamp") {
    passageOutlook =
      isCrownCharter && projAyes >= requiredOverride ? "override_viable" : "passing";
  } else if (isCrownCharter) {
    if (projAyes >= requiredOverride) passageOutlook = "override_viable";
    else if (projAyes >= requiredFloor) {
      passageOutlook = vetoSilenced
        ? "passing"
        : projAyes === requiredOverride - 1
        ? "one_vote_short"
        : "passing";
    } else if (projAyes === requiredFloor - 1) {
      passageOutlook = "one_vote_short";
    } else {
      passageOutlook = "failing";
    }
  } else {
    if (projAyes >= requiredFloor) passageOutlook = "passing";
    else if (projAyes === requiredFloor - 1) passageOutlook = "one_vote_short";
    else passageOutlook = "failing";
  }

  const softCapExposedShadeIds = args.classification.members
    .filter((m) => shadeExposures[m.shadeId]?.softCapExposed)
    .map((m) => m.shadeId);
  const penalizedShadeIds = args.classification.members
    .filter((m) => shadeExposures[m.shadeId]?.penalized)
    .map((m) => m.shadeId);

  const sanctionDrag = sponsorSanctioned ? -14 : 0;
  const summaryDrivers: string[] = [];
  if (gremoryTieBreaker.active && gremoryTieBreaker.vote) {
    summaryDrivers.push(
      `Gremory tie-breaker (${gremoryTieBreaker.source}): ${gremoryTieBreaker.vote.toUpperCase()}`
    );
  }
  if (sponsorSanctioned) {
    summaryDrivers.push(`Sponsor sanctioned (-14 vote drag)`);
  }
  if (crownCell.delta !== 0) {
    summaryDrivers.push(
      `Crown Authority ${crownCell.delta > 0 ? "+" : ""}${crownCell.delta} (${crownCell.currentAuthority}->${crownCell.projectedAuthority})`
    );
  }
  if (softCapExposedShadeIds.length > 0 && SHARED_PAIN_EFFECT_SET.has(ek)) {
    summaryDrivers.push(`${softCapExposedShadeIds.length} Shade(s) soft-cap exposed`);
  }
  if (ek === "collective_pardon" && penalizedShadeIds.length > 0) {
    summaryDrivers.push(`Amnesty covers ${penalizedShadeIds.length} penalized Shade(s)`);
  }
  if (summaryDrivers.length === 0 && crownCell.drivers[0]) {
    summaryDrivers.push(crownCell.drivers[0]);
  }

  return {
    rowId: args.rowId,
    billId: args.billId,
    isDraft: args.isDraft,
    isCrownCharter,
    status: args.status,
    title,
    clause,
    sponsorId: cleanSponsorId,
    sponsorName,
    sponsorSanctioned,
    effectKind: ek,
    effectLabel: EFFECT_DISPLAY_LABELS[ek] ?? ek,
    passageOutlook,
    outlookLabel: OUTLOOK_LABELS[passageOutlook],
    overrideViable,
    castTally,
    projectedTally: {
      ayes: projAyes,
      swing: projSwing,
      nays: projNays,
      eligible,
      required: requiredFloor,
      requiredOverride,
      advisoryVote: econProjVote,
    },
    gremoryTieBreaker,
    sanctionDrag,
    softCapExposedShadeIds,
    penalizedShadeIds,
    factionCells,
    shadeExposures,
    crownCell,
    summaryDrivers: summaryDrivers.slice(0, 4),
  };
}

export function scoreDraftProposalImpact(
  draft: DraftVoteProposal,
  parliament?: ParliamentStatusResponse | null,
  shadesStatus?: ShadesStatusResponse | null
): VoteImpactRow {
  const shades: Record<string, ShadeInfo> = shadesStatus?.shades ?? {};
  const classification = classifyParliamentFactions(parliament, shadesStatus);
  const { set: sanctionedSet } = collectSanctionedSet(parliament, shades);
  const isCrownCharter =
    draft.kind === "crown_charter" || CROWN_CHARTER_EFFECT_SET.has(draft.effectKind);
  return buildVoteImpactRow({
    rowId: draft.id ?? `draft_${draft.kind}`,
    billId: null,
    isDraft: true,
    isCrownCharter,
    status: "draft",
    title: draft.title || (isCrownCharter ? "Draft Crown Charter" : "Draft Parliamentary Bill"),
    clause: draft.clause || "",
    sponsorId: draft.sponsorId,
    effectKind: draft.effectKind,
    effectParams: draft.effectParams ?? {},
    parliament,
    shadesStatus,
    classification,
    sanctionedSet,
  });
}

export function scoreBillImpact(
  bill: ParliamentBill,
  parliament?: ParliamentStatusResponse | null,
  shadesStatus?: ShadesStatusResponse | null
): VoteImpactRow {
  const shades: Record<string, ShadeInfo> = shadesStatus?.shades ?? {};
  const classification = classifyParliamentFactions(parliament, shadesStatus);
  const { set: sanctionedSet } = collectSanctionedSet(parliament, shades);
  return buildVoteImpactRow({
    rowId: bill.id,
    billId: bill.id,
    isDraft: false,
    isCrownCharter: Boolean(bill.is_crown_charter || CROWN_CHARTER_EFFECT_SET.has(bill.effect_kind)),
    status: bill.status,
    title: bill.title,
    clause: bill.clause,
    sponsorId: bill.sponsor_id,
    sponsorName: bill.sponsor_name,
    effectKind: bill.effect_kind,
    effectParams: bill.effect_params ?? {},
    bill,
    parliament,
    shadesStatus,
    classification,
    sanctionedSet,
  });
}

export function buildParliamentImpactHeatmap(input: {
  parliament?: ParliamentStatusResponse | null;
  shadesStatus?: ShadesStatusResponse | null;
  draftProposal?: DraftVoteProposal | null;
  maxBills?: number;
}): ParliamentImpactHeatmap {
  const { parliament, shadesStatus, draftProposal } = input;
  const maxBills = Math.max(1, Math.min(20, input.maxBills ?? 8));
  const shades: Record<string, ShadeInfo> = shadesStatus?.shades ?? {};
  const classification = classifyParliamentFactions(parliament, shadesStatus);
  const { set: sanctionedSet } = collectSanctionedSet(parliament, shades);

  const rawBills = parliament?.bills ?? [];
  const sortedBills = rawBills
    .map((bill, idx) => ({
      bill,
      idx,
      prio: BILL_STATUS_PRIORITY[bill.status] ?? 4,
    }))
    .sort((a, b) => (a.prio !== b.prio ? a.prio - b.prio : a.idx - b.idx))
    .slice(0, maxBills)
    .map((item) => item.bill);

  const billRows = sortedBills.map((bill) =>
    buildVoteImpactRow({
      rowId: bill.id,
      billId: bill.id,
      isDraft: false,
      isCrownCharter: Boolean(bill.is_crown_charter || CROWN_CHARTER_EFFECT_SET.has(bill.effect_kind)),
      status: bill.status,
      title: bill.title,
      clause: bill.clause,
      sponsorId: bill.sponsor_id,
      sponsorName: bill.sponsor_name,
      effectKind: bill.effect_kind,
      effectParams: bill.effect_params ?? {},
      bill,
      parliament,
      shadesStatus,
      classification,
      sanctionedSet,
    })
  );

  const draftRow = draftProposal
    ? buildVoteImpactRow({
        rowId: draftProposal.id ?? `draft_${draftProposal.kind}`,
        billId: null,
        isDraft: true,
        isCrownCharter:
          draftProposal.kind === "crown_charter" ||
          CROWN_CHARTER_EFFECT_SET.has(draftProposal.effectKind),
        status: "draft",
        title:
          draftProposal.title ||
          (draftProposal.kind === "crown_charter"
            ? "Draft Crown Charter"
            : "Draft Parliamentary Bill"),
        clause: draftProposal.clause || "",
        sponsorId: draftProposal.sponsorId,
        effectKind: draftProposal.effectKind,
        effectParams: draftProposal.effectParams ?? {},
        parliament,
        shadesStatus,
        classification,
        sanctionedSet,
      })
    : null;

  return {
    classification,
    rows: draftRow ? [draftRow, ...billRows] : billRows,
    draftRow,
    billRows,
    currentCrownAuthority: parliament?.crown?.crown_authority ?? 100,
    vetoSilenced: Boolean(parliament?.crown?.veto_silenced),
    charterOverridePct: parliament?.charter_override_pct ?? 100,
    activeSanctionedShadeIds: [...sanctionedSet],
  };
}

export function getDivergingHeatStyle(score: number): {
  backgroundColor: string;
  borderColor: string;
  color: string;
} {
  const clamped = clamp(score, -100, 100);
  const mag = Math.abs(clamped);
  if (mag < 8) {
    return {
      backgroundColor: "var(--cel-surface)",
      borderColor: "var(--cel-hairline)",
      color: "var(--cel-text-2)",
    };
  }
  const alpha = (0.09 + (mag / 100) * 0.31).toFixed(2);
  const borderAlpha = (0.24 + (mag / 100) * 0.36).toFixed(2);
  if (clamped > 0) {
    return {
      backgroundColor: `rgba(52, 211, 153, ${alpha})`,
      borderColor: `rgba(52, 211, 153, ${borderAlpha})`,
      color: mag >= 28 ? "var(--cel-text-1)" : "var(--cel-state-ok)",
    };
  }
  return {
    backgroundColor: `rgba(244, 93, 116, ${alpha})`,
    borderColor: `rgba(244, 93, 116, ${borderAlpha})`,
    color: mag >= 28 ? "var(--cel-text-1)" : "var(--cel-state-err)",
  };
}
