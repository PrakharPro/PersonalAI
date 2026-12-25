import type {
  BlackboardItem,
  GremoryDossier,
  MeetingRecord,
  ShadeInfo,
  ShadesStatusResponse,
  TreasurySanction,
} from "../../../types";
import type { CelestiaTone } from "../CelestiaPrimitives";

export type RelationshipTier =
  | "trusted_ally"
  | "warm_bond"
  | "neutral"
  | "friction"
  | "bitter_rival";

export type FactionBloc = "loyalist" | "swing" | "opposition" | "advisory";

export type ShadeInteractionKind =
  | "conclave"
  | "edict"
  | "bill"
  | "complaint"
  | "blackboard";

export interface ShadeMemoryHighlight {
  id: string;
  ts: string;
  kind: string;
  weight: number;
  pinned: boolean;
  count: number;
  actors: string[];
  summary: string;
  salience_score: number;
}

export interface ShadePeerRelationship {
  shade_id: string;
  alias: string;
  name: string;
  title: string;
  status: string;
  outgoing_bond: number;
  incoming_bond: number;
  mutual_bond: number;
  asymmetry: number;
  tier: RelationshipTier;
  holds_my_stripped_authorities: string[];
  i_hold_their_stripped_authorities: string[];
  shared_bills: number;
  aligned_votes: number;
  alignment_pct: number | null;
  complaints_filed_by_me: number;
  complaints_filed_against_me: number;
  complaints_total: number;
}

export interface ShadeAllySummary {
  shade_id: string;
  name: string;
  outgoing_bond: number;
  incoming_bond: number;
  tier: RelationshipTier;
  alignment_pct: number | null;
}

export interface ShadeRivalSummary {
  shade_id: string;
  name: string;
  outgoing_bond: number;
  incoming_bond: number;
  tier: RelationshipTier;
  holds_my_stripped_authorities: string[];
  i_hold_their_stripped_authorities: string[];
  complaints_total: number;
}

export interface AuthorityGrudge {
  authority: string;
  direction: "stolen_by" | "held_from";
  other_shade_id: string;
  other_name: string;
}

export interface ShadeRelationshipsBundle {
  peers: ShadePeerRelationship[];
  trusted_allies: ShadeAllySummary[];
  rivals: ShadeRivalSummary[];
  authority_grudges: AuthorityGrudge[];
}

export interface FactionCoalitionPartner {
  shade_id: string;
  name: string;
  reason: "whip_ally" | "co_vote_ally" | "bond_ally" | string;
  alignment_pct: number | null;
  mutual_bond: number;
}

export interface ShadeFactionTies {
  archetype: string;
  preferred_channel: string;
  credibility: number;
  cry_wolf_strikes: number;
  bloc: FactionBloc;
  is_advisory: boolean;
  is_voting: boolean;
  recommended_step: number;
  recommended_step_label: string;
  recommended_action: string;
  coalition_partners: FactionCoalitionPartner[];
  active_sanctions: TreasurySanction[];
  gremory_dossiers: GremoryDossier[];
  bills_sponsored_count: number;
  laws_enacted_count: number;
  crown_authority?: number | null;
  political_era?: string | null;
}

export interface ShadeInteractionItem {
  kind: ShadeInteractionKind;
  id: string;
  ts: string;
  title: string;
  summary: string;
  status: string;
  actors: string[];
  meeting_id?: string | null;
  meta?: Record<string, unknown>;
}

export interface ShadeDossier {
  ok: boolean;
  shade_id: string;
  alias: string;
  name: string;
  title: string;
  status: string;
  mood_state: string;
  memory_highlights: ShadeMemoryHighlight[];
  memory_kind_counts: Record<string, number>;
  memory_total: number;
  memory_pinned_count: number;
  faction: ShadeFactionTies;
  relationships: ShadeRelationshipsBundle;
  recent_interactions: ShadeInteractionItem[];
}

export const RELATIONSHIP_TIER_META: Record<
  RelationshipTier,
  { label: string; tone: CelestiaTone }
> = {
  trusted_ally: { label: "Trusted Ally", tone: "ok" },
  warm_bond: { label: "Warm Bond", tone: "cyan" },
  neutral: { label: "Neutral", tone: "neutral" },
  friction: { label: "Friction", tone: "warn" },
  bitter_rival: { label: "Bitter Rival", tone: "err" },
};

export const FACTION_BLOC_META: Record<
  FactionBloc,
  { label: string; tone: CelestiaTone }
> = {
  loyalist: { label: "Loyalist", tone: "ok" },
  swing: { label: "Swing", tone: "cyan" },
  opposition: { label: "Opposition", tone: "err" },
  advisory: { label: "Advisory", tone: "iris" },
};

export const INTERACTION_KIND_META: Record<
  ShadeInteractionKind,
  { label: string; tone: CelestiaTone }
> = {
  conclave: { label: "Conclave", tone: "iris" },
  edict: { label: "Edict", tone: "gold" },
  bill: { label: "Bill", tone: "cyan" },
  complaint: { label: "Complaint", tone: "err" },
  blackboard: { label: "Blackboard", tone: "autonomy" },
};

const ALIAS_MAP: Record<string, string> = {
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
};

const SOVEREIGN_SET = new Set([
  "heavenly_principles",
  "hp",
  "celestia",
  "throne",
  "sovereign",
]);

const DEFAULT_ARCHETYPES: Record<string, { archetype: string; preferred_channel: string }> = {
  reason: { archetype: "Legalistic Architect", preferred_channel: "regular_bill" },
  time: { archetype: "Patient Strategist", preferred_channel: "throne_complaint" },
  life: { archetype: "Proud & Territorial", preferred_channel: "crown_charter" },
  death: { archetype: "Institutional Enforcer", preferred_channel: "throne_complaint" },
  space: { archetype: "Pragmatic Executor", preferred_channel: "regular_bill" },
  economy: { archetype: "Fiscal Steward", preferred_channel: "regular_bill" },
};

function normActor(raw: unknown): string {
  const s = String(raw || "")
    .trim()
    .replace(/^@/, "")
    .toLowerCase();
  if (!s) return "";
  if (SOVEREIGN_SET.has(s)) return "heavenly_principles";
  return ALIAS_MAP[s] || s;
}

function normActorList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  for (const item of raw) {
    const n = normActor(item);
    if (n && !out.includes(n)) out.push(n);
  }
  return out;
}

function entityName(id: string, shades?: Record<string, ShadeInfo>): string {
  if (id === "heavenly_principles") return "The Heavenly Principles";
  return shades?.[id]?.name || id;
}

export function formatChannelLabel(raw?: string | null): string {
  const s = String(raw || "").trim();
  if (!s) return "Regular Bill";
  return s
    .split("_")
    .filter(Boolean)
    .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
    .join(" ");
}

export function formatCompactTs(ts?: string | null): string {
  const raw = String(ts || "").trim();
  if (!raw) return "";
  const dt = new Date(raw);
  if (Number.isNaN(dt.getTime())) return raw.slice(0, 16).replace("T", " ");
  const month = String(dt.getMonth() + 1).padStart(2, "0");
  const day = String(dt.getDate()).padStart(2, "0");
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  return `${month}-${day} ${hh}:${mm}`;
}

export async function fetchShadeDossier(
  shadeId: string,
  signal?: AbortSignal,
  limitInteractions = 12
): Promise<ShadeDossier> {
  const safeId = encodeURIComponent(shadeId);
  const url = `/api/shades/${safeId}/dossier?limit_interactions=${encodeURIComponent(
    String(limitInteractions)
  )}`;
  const res = await fetch(url, { signal });
  if (!res.ok) {
    const txt = await res.text().catch(() => "");
    let msg = txt || res.statusText;
    try {
      const parsed = JSON.parse(txt) as { error?: string };
      if (parsed?.error) msg = parsed.error;
    } catch {
      // keep raw message
    }
    throw new Error(`HTTP ${res.status}: ${msg}`);
  }
  return (await res.json()) as ShadeDossier;
}

function classifyTier(
  outgoing: number,
  incoming: number,
  mutual: number,
  holdsMy: string[]
): RelationshipTier {
  if (mutual >= 25 && outgoing >= 15 && incoming >= 15 && holdsMy.length === 0) {
    return "trusted_ally";
  }
  if (
    mutual <= -25 ||
    (outgoing <= -25 && incoming <= -10) ||
    (incoming <= -25 && outgoing <= -10) ||
    (holdsMy.length > 0 && outgoing <= -20)
  ) {
    return "bitter_rival";
  }
  if (mutual >= 10 && outgoing >= 0 && incoming >= 0 && holdsMy.length === 0) {
    return "warm_bond";
  }
  if (mutual <= -10 || outgoing <= -20 || incoming <= -20 || holdsMy.length > 0) {
    return "friction";
  }
  return "neutral";
}

function voteChoice(raw: unknown): string {
  const v =
    raw && typeof raw === "object" && "vote" in raw
      ? String((raw as { vote?: unknown }).vote || "")
      : String(raw || "");
  const norm = v.trim().toLowerCase();
  return norm === "aye" || norm === "nay" ? norm : "";
}

export function deriveFallbackShadeDossier(
  shadeId: string,
  shadesStatus: ShadesStatusResponse | null,
  meetingsCache: MeetingRecord[] = [],
  blackboardItems: BlackboardItem[] = [],
  limitInteractions = 12
): ShadeDossier | null {
  const canon = normActor(shadeId);
  const shades = shadesStatus?.shades;
  const shade = shades?.[canon];
  if (!shade || !shades) return null;

  // 1. Memory highlights
  const rawMems = Array.isArray(shade.memories) ? shade.memories : [];
  const kindCounts: Record<string, number> = {};
  let pinnedCount = 0;
  const highlights: ShadeMemoryHighlight[] = rawMems
    .map((m) => {
      const kind = String(m.kind || "edict").toLowerCase();
      kindCounts[kind] = (kindCounts[kind] || 0) + 1;
      const pinned = Boolean(m.pinned);
      if (pinned) pinnedCount += 1;
      const weight = Number(m.weight || 0) || 0;
      const count = Math.max(1, Number(m.count || 1) || 1);
      return {
        id: String(m.id || ""),
        ts: String(m.ts || ""),
        kind,
        weight,
        pinned,
        count,
        actors: normActorList(m.actors),
        summary: String(m.summary || ""),
        salience_score: weight + (pinned ? 10 : 0) + Math.min(5, Math.max(0, count - 1)),
      };
    })
    .sort((a, b) => {
      if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
      if (a.weight !== b.weight) return b.weight - a.weight;
      if (a.count !== b.count) return b.count - a.count;
      return b.ts.localeCompare(a.ts);
    })
    .slice(0, 8);

  const parl = shadesStatus?.parliament ?? null;
  const bills = Array.isArray(parl?.bills) ? parl.bills : [];
  const complaints = Array.isArray(parl?.complaints) ? parl.complaints : [];

  // 2. Relationships
  const myBonds = shade.bonds || {};
  const myStripped = shade.stripped_authorities || {};
  const authorityGrudges: AuthorityGrudge[] = [];

  for (const [auth, holder] of Object.entries(myStripped).sort(([a], [b]) => a.localeCompare(b))) {
    if (normActor(holder) === "heavenly_principles") {
      authorityGrudges.push({
        authority: auth,
        direction: "stolen_by",
        other_shade_id: "heavenly_principles",
        other_name: "The Heavenly Principles",
      });
    }
  }

  const peers: ShadePeerRelationship[] = [];
  for (const [otherId, other] of Object.entries(shades)) {
    if (otherId === canon) continue;
    const outgoing = Number(myBonds[otherId] ?? 0);
    const incoming = Number(other.bonds?.[canon] ?? 0);
    const mutual = Math.round(((outgoing + incoming) / 2) * 10) / 10;
    const asymmetry = outgoing - incoming;
    const otherStripped = other.stripped_authorities || {};

    const holdsMy = Object.entries(myStripped)
      .filter(([, h]) => normActor(h) === otherId)
      .map(([a]) => a)
      .sort();
    const iHoldTheirs = Object.entries(otherStripped)
      .filter(([, h]) => normActor(h) === canon)
      .map(([a]) => a)
      .sort();

    for (const auth of holdsMy) {
      authorityGrudges.push({
        authority: auth,
        direction: "stolen_by",
        other_shade_id: otherId,
        other_name: other.name,
      });
    }
    for (const auth of iHoldTheirs) {
      authorityGrudges.push({
        authority: auth,
        direction: "held_from",
        other_shade_id: otherId,
        other_name: other.name,
      });
    }

    let sharedBills = 0;
    let alignedVotes = 0;
    for (const bill of bills) {
      const votes = bill.votes || {};
      const myV = voteChoice(votes[canon]);
      const otherV = voteChoice(votes[otherId]);
      if (myV && otherV) {
        sharedBills += 1;
        if (myV === otherV) alignedVotes += 1;
      }
    }
    const alignmentPct =
      sharedBills > 0 ? Math.round((alignedVotes / sharedBills) * 1000) / 10 : null;

    let filedByMe = 0;
    let filedAgainstMe = 0;
    for (const c of complaints) {
      const compId = normActor(c.complainant_id);
      const accId = normActor(c.accused_id);
      if (compId === canon && accId === otherId) filedByMe += 1;
      else if (compId === otherId && accId === canon) filedAgainstMe += 1;
    }

    peers.push({
      shade_id: otherId,
      alias: other.alias,
      name: other.name,
      title: other.title,
      status: other.status,
      outgoing_bond: outgoing,
      incoming_bond: incoming,
      mutual_bond: mutual,
      asymmetry,
      tier: classifyTier(outgoing, incoming, mutual, holdsMy),
      holds_my_stripped_authorities: holdsMy,
      i_hold_their_stripped_authorities: iHoldTheirs,
      shared_bills: sharedBills,
      aligned_votes: alignedVotes,
      alignment_pct: alignmentPct,
      complaints_filed_by_me: filedByMe,
      complaints_filed_against_me: filedAgainstMe,
      complaints_total: filedByMe + filedAgainstMe,
    });
  }

  peers.sort((a, b) => {
    if (b.mutual_bond !== a.mutual_bond) return b.mutual_bond - a.mutual_bond;
    if (b.outgoing_bond !== a.outgoing_bond) return b.outgoing_bond - a.outgoing_bond;
    return a.shade_id.localeCompare(b.shade_id);
  });

  const trustedAllies: ShadeAllySummary[] = peers
    .filter(
      (p) =>
        (p.tier === "trusted_ally" || p.tier === "warm_bond") &&
        p.outgoing_bond >= 15 &&
        p.incoming_bond >= 10
    )
    .map((p) => ({
      shade_id: p.shade_id,
      name: p.name,
      outgoing_bond: p.outgoing_bond,
      incoming_bond: p.incoming_bond,
      tier: p.tier,
      alignment_pct: p.alignment_pct,
    }));

  const rivals: ShadeRivalSummary[] = peers
    .filter(
      (p) =>
        p.tier === "bitter_rival" ||
        p.tier === "friction" ||
        p.holds_my_stripped_authorities.length > 0 ||
        p.i_hold_their_stripped_authorities.length > 0
    )
    .map((p) => ({
      shade_id: p.shade_id,
      name: p.name,
      outgoing_bond: p.outgoing_bond,
      incoming_bond: p.incoming_bond,
      tier: p.tier,
      holds_my_stripped_authorities: p.holds_my_stripped_authorities,
      i_hold_their_stripped_authorities: p.i_hold_their_stripped_authorities,
      complaints_total: p.complaints_total,
    }));

  // 3. Faction ties
  const calc = parl?.political_calculus?.[canon];
  const threat = parl?.sovereign_threat;
  const advisorySet = new Set(parl?.advisory_shades || ["economy"]);
  const votingSet = new Set(
    parl?.voting_shades ||
      Object.keys(shades).filter((sid) => sid !== "economy" && shades[sid].status !== "exiled")
  );
  const isAdvisory = advisorySet.has(canon);
  const isVoting = votingSet.has(canon);
  const recStep = Number(calc?.recommended_step ?? 0);

  let bloc: FactionBloc;
  if (isAdvisory) {
    bloc = "advisory";
  } else {
    const imminent = new Set([
      ...(threat?.imminent_charter_shades || []),
      ...(threat?.imminent_override_shades || []),
      ...(threat?.hardliner_ringleaders || []),
    ]);
    if (
      imminent.has(canon) ||
      shade.resentment >= 45 ||
      shade.status === "exiled" ||
      shade.status === "stripped" ||
      (recStep >= 4 && shade.resentment >= 25)
    ) {
      bloc = "opposition";
    } else if (shade.loyalty >= 75 && shade.resentment <= 20 && shade.status === "active") {
      bloc = "loyalist";
    } else {
      bloc = "swing";
    }
  }

  const whipAyes = new Set([
    ...(calc?.whip_counts?.regular_bill?.likely_ayes || []).map(normActor),
    ...(calc?.whip_counts?.crown_charter?.likely_ayes || []).map(normActor),
  ]);
  whipAyes.delete(canon);

  const reasonOrder: Record<string, number> = {
    whip_ally: 0,
    co_vote_ally: 1,
    bond_ally: 2,
  };
  const coalitionPartners: FactionCoalitionPartner[] = [];
  for (const p of peers) {
    let reason = "";
    if (whipAyes.has(p.shade_id)) reason = "whip_ally";
    else if (p.shared_bills >= 1 && (p.alignment_pct ?? 0) >= 60) reason = "co_vote_ally";
    else if (p.tier === "trusted_ally") reason = "bond_ally";
    if (reason) {
      coalitionPartners.push({
        shade_id: p.shade_id,
        name: p.name,
        reason,
        alignment_pct: p.alignment_pct,
        mutual_bond: p.mutual_bond,
      });
    }
  }
  coalitionPartners.sort((a, b) => {
    const ra = reasonOrder[a.reason] ?? 9;
    const rb = reasonOrder[b.reason] ?? 9;
    if (ra !== rb) return ra - rb;
    if (b.mutual_bond !== a.mutual_bond) return b.mutual_bond - a.mutual_bond;
    return a.shade_id.localeCompare(b.shade_id);
  });

  const activeSanctions = (parl?.active_sanctions || []).filter(
    (s) => normActor(s.target_shade_id) === canon
  );
  const gremoryDossiers = (parl?.gremory_dossiers || []).filter((d) => {
    const tgt = normActor(d.target_shade_id);
    const iss = normActor(d.issued_by);
    return tgt === canon || (canon === "economy" && iss === "economy");
  });
  const archFallback = DEFAULT_ARCHETYPES[canon] || {
    archetype: "Shade",
    preferred_channel: "regular_bill",
  };

  // 4. Recent interactions
  const interactions: ShadeInteractionItem[] = [];
  const seenKeys = new Set<string>();
  const pushItem = (it: ShadeInteractionItem) => {
    const key = `${it.kind}:${it.id}`;
    if (!it.id || seenKeys.has(key)) return;
    seenKeys.add(key);
    interactions.push(it);
  };

  for (const m of meetingsCache) {
    const participants = normActorList([
      m.caller_id,
      ...(m.invitee_ids || []),
      ...(m.attendees || []),
    ]);
    if (!participants.includes(canon)) continue;
    pushItem({
      kind: "conclave",
      id: m.id,
      ts: m.ts_end || m.ts_start || "",
      title: m.topic || "Conclave Session",
      summary:
        m.accord?.summary ||
        `${String(m.mode || "conclave").replace(/_/g, " ")} · ${(m.transcript || []).length} turn(s)`,
      status: m.status || "completed",
      actors: participants.filter((a) => a !== canon),
      meeting_id: m.id,
      meta: { mode: m.mode, supervised: m.supervised },
    });
  }

  for (const e of shadesStatus?.edicts || []) {
    const tId = normActor(e.shade_id);
    const trId = normActor(e.transfer_to);
    if (canon !== tId && canon !== trId) continue;
    const other = tId === canon ? trId : tId;
    const actors = ["heavenly_principles"];
    if (other && other !== canon && !actors.includes(other)) actors.push(other);
    pushItem({
      kind: "edict",
      id: e.id,
      ts: e.ts || "",
      title: e.authority
        ? `${e.action.replace(/_/g, " ")}: ${e.authority}`
        : `Throne Edict · ${e.action.replace(/_/g, " ")}`,
      summary: e.proclamation || e.reason || "",
      status: e.action,
      actors,
      meeting_id: null,
    });
  }

  for (const b of bills) {
    const sponsorId = normActor(b.sponsor_id);
    const myV = voteChoice(b.votes?.[canon]);
    if (sponsorId !== canon && !myV) continue;
    const actors: string[] = [];
    if (sponsorId && sponsorId !== canon) actors.push(sponsorId);
    for (const sid of Object.keys(b.votes || {})) {
      const n = normActor(sid);
      if (n && n !== canon && !actors.includes(n)) actors.push(n);
      if (actors.length >= 3) break;
    }
    pushItem({
      kind: "bill",
      id: b.id,
      ts: b.ts_updated || b.ts_created || "",
      title: b.title,
      summary: `${sponsorId === canon ? "Sponsored" : `Voted ${myV.toUpperCase()}`} · ${b.clause || b.rationale || ""}`,
      status: b.status,
      actors,
      meeting_id: null,
    });
  }

  for (const c of complaints) {
    const compId = normActor(c.complainant_id);
    const accId = normActor(c.accused_id);
    if (canon !== compId && canon !== accId) continue;
    const isComp = compId === canon;
    const otherId = isComp ? accId : compId;
    pushItem({
      kind: "complaint",
      id: c.id,
      ts: c.ts_ruled || c.ts_filed || "",
      title: isComp
        ? `Complaint vs ${entityName(otherId, shades)}`
        : `Complaint by ${entityName(otherId, shades)}`,
      summary: c.ruling?.decision
        ? `${c.grievance} [Ruling: ${c.ruling.decision}]`
        : c.grievance,
      status: c.status,
      actors: otherId ? [otherId] : [],
      meeting_id: null,
    });
  }

  for (const it of blackboardItems) {
    const authId = normActor(it.author_id);
    const tgtId = normActor(it.target_shade_id);
    const clmId = normActor(it.claimed_by);
    if (canon !== authId && canon !== tgtId && canon !== clmId) continue;
    const actors = [authId, tgtId, clmId].filter(
      (id, idx, arr) => Boolean(id) && id !== canon && arr.indexOf(id) === idx
    );
    pushItem({
      kind: "blackboard",
      id: it.id,
      ts: it.ts || "",
      title: it.title,
      summary: it.body || it.resolution || "",
      status: it.status,
      actors,
      meeting_id: it.related_meeting_id || null,
    });
  }

  interactions.sort((a, b) => {
    const cmp = b.ts.localeCompare(a.ts);
    return cmp !== 0 ? cmp : b.id.localeCompare(a.id);
  });

  return {
    ok: true,
    shade_id: canon,
    alias: shade.alias,
    name: shade.name,
    title: shade.title,
    status: shade.status,
    mood_state: shade.mood_state,
    memory_highlights: highlights,
    memory_kind_counts: kindCounts,
    memory_total: rawMems.length,
    memory_pinned_count: pinnedCount,
    faction: {
      archetype: calc?.archetype || archFallback.archetype,
      preferred_channel: calc?.preferred_channel || archFallback.preferred_channel,
      credibility: calc?.credibility ?? 100,
      cry_wolf_strikes: calc?.cry_wolf_strikes ?? 0,
      bloc,
      is_advisory: isAdvisory,
      is_voting: isVoting,
      recommended_step: recStep,
      recommended_step_label: calc?.recommended_step_label || "Comply",
      recommended_action: calc?.recommended_action || "comply",
      coalition_partners: coalitionPartners.slice(0, 4),
      active_sanctions: activeSanctions,
      gremory_dossiers: gremoryDossiers,
      bills_sponsored_count: bills.filter((b) => normActor(b.sponsor_id) === canon).length,
      laws_enacted_count: (parl?.active_laws || []).filter((l) => normActor(l.sponsor_id) === canon)
        .length,
      crown_authority: parl?.crown?.crown_authority ?? null,
      political_era: null,
    },
    relationships: {
      peers,
      trusted_allies: trustedAllies,
      rivals,
      authority_grudges: authorityGrudges,
    },
    recent_interactions: interactions.slice(0, limitInteractions),
  };
}
