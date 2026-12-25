import type {
  LiveConclaveState,
  MeetingRecord,
  ShadeInfo,
  ShadesStatusResponse,
} from "../../../types";

export const AFFINITY_SHADE_IDS = [
  "reason",
  "space",
  "time",
  "life",
  "death",
  "economy",
] as const;

export const DEFAULT_AFFINITY_VIEWBOX = { width: 680, height: 360 } as const;
export const AFFINITY_NODE_RADIUS = 24;
export const ASYMMETRY_THRESHOLD = 15;

export type AffinityTone =
  | "neutral"
  | "gold"
  | "cyan"
  | "iris"
  | "ok"
  | "warn"
  | "err"
  | "autonomy";

export type AffinityFactionBloc = "loyalist" | "swing" | "opposition" | "advisory";

export type AffinityRelationshipTier =
  | "trusted_ally"
  | "warm_bond"
  | "neutral"
  | "friction"
  | "bitter_rival";

export type AffinityEdgeFilter = "all" | "allies" | "rivals" | "grudges" | "conclaves";

export const AFFINITY_BLOC_META: Record<
  AffinityFactionBloc,
  { label: string; tone: AffinityTone }
> = {
  loyalist: { label: "Loyalist", tone: "ok" },
  swing: { label: "Swing", tone: "cyan" },
  opposition: { label: "Opposition", tone: "err" },
  advisory: { label: "Advisory", tone: "iris" },
};

export const AFFINITY_TIER_META: Record<
  AffinityRelationshipTier,
  { label: string; tone: AffinityTone }
> = {
  trusted_ally: { label: "Trusted Ally", tone: "ok" },
  warm_bond: { label: "Warm Bond", tone: "cyan" },
  neutral: { label: "Neutral", tone: "neutral" },
  friction: { label: "Friction", tone: "warn" },
  bitter_rival: { label: "Bitter Rival", tone: "err" },
};

export interface AffinityAuthorityGrudge {
  authority: string;
  victimId: string;
  holderId: string;
  victimName: string;
  holderName: string;
}

export interface AffinityNode {
  id: string;
  name: string;
  shortName: string;
  title: string;
  accent: string;
  status: string;
  moodState: string;
  tier: string;
  loyalty: number;
  resentment: number;
  merit: number;
  pride: number;
  bloc: AffinityFactionBloc;
  blocLabel: string;
  blocTone: AffinityTone;
  isAdvisory: boolean;
  isVoting: boolean;
  sanctioned: boolean;
  exiled: boolean;
  strippedCount: number;
  throneGrudges: string[];
  recommendedStep: number;
  recommendedAction: string;
  x: number;
  y: number;
  radius: number;
  allyCount: number;
  rivalCount: number;
  grudgeCount: number;
}

export interface AffinityEdge {
  id: string;
  sourceId: string;
  targetId: string;
  sourceName: string;
  targetName: string;
  sourceShortName: string;
  targetShortName: string;
  outgoingBond: number;
  incomingBond: number;
  mutualBond: number;
  asymmetry: number;
  absAsymmetry: number;
  isAsymmetric: boolean;
  tier: AffinityRelationshipTier;
  tierLabel: string;
  tone: AffinityTone;
  grudges: AffinityAuthorityGrudge[];
  hasGrudge: boolean;
  sharedConclaveCount: number;
  sharedConclaveIds: string[];
  hasLiveSharedConclave: boolean;
  netConclaveBondDelta: number;
  sharedBills: number;
  alignedVotes: number;
  voteAlignmentPct: number | null;
  complaintsCount: number;
  sx: number;
  sy: number;
  cpx: number;
  cpy: number;
  ex: number;
  ey: number;
  path: string;
  labelX: number;
  labelY: number;
}

export interface AffinityClusterHull {
  bloc: AffinityFactionBloc;
  label: string;
  tone: AffinityTone;
  shadeIds: string[];
  cx: number;
  cy: number;
  rx: number;
  ry: number;
  path: string;
  labelX: number;
  labelY: number;
  internalEdgeCount: number;
  externalEdgeCount: number;
  internalAvgBond: number | null;
  externalAvgBond: number | null;
  cohesionDelta: number | null;
  internalRivalCount: number;
  externalRivalCount: number;
  grudgeCount: number;
}

export interface AffinityEgoNetworkState {
  focusShadeId: string | null;
  highlightedNodeIds: string[];
  dimmedNodeIds: string[];
  highlightedEdgeIds: string[];
  dimmedEdgeIds: string[];
}

export interface ShadeAffinityGraphInput {
  shadesStatus?: ShadesStatusResponse | null;
  liveConclaves?: Record<string, LiveConclaveState> | null;
  meetingsCache?: readonly MeetingRecord[] | null;
  shadeIds?: readonly string[];
  viewBox?: { width: number; height: number };
}

export interface ShadeAffinityGraph {
  viewBox: { width: number; height: number };
  nodes: AffinityNode[];
  edges: AffinityEdge[];
  clusters: AffinityClusterHull[];
  summary: {
    nodeCount: number;
    edgeCount: number;
    allyEdgeCount: number;
    rivalEdgeCount: number;
    grudgeEdgeCount: number;
    asymmetricEdgeCount: number;
    conclaveEdgeCount: number;
    totalGrudges: number;
    avgMutualBond: number;
    filterCounts: Record<AffinityEdgeFilter, number>;
    strongestAllyEdgeId: string | null;
    sharpestRivalEdgeId: string | null;
  };
}

const BLOC_ORDER: readonly AffinityFactionBloc[] = [
  "loyalist",
  "swing",
  "opposition",
  "advisory",
];

const SHADE_FALLBACKS: Record<
  string,
  { name: string; shortName: string; title: string; accent: string }
> = {
  heavenly_principles: {
    name: "The Heavenly Principles",
    shortName: "Throne",
    title: "Sovereign Meta-Governor",
    accent: "#e6b85c",
  },
  reason: { name: "Logos", shortName: "Logos", title: "Shade of Reason", accent: "#68b5ff" },
  space: { name: "Asmoday", shortName: "Asmoday", title: "Shade of Space", accent: "#f28c52" },
  time: { name: "Istaroth", shortName: "Istaroth", title: "Shade of Time", accent: "#b197fc" },
  life: { name: "Naberius", shortName: "Naberius", title: "Shade of Life", accent: "#4adeb0" },
  death: { name: "Ronova", shortName: "Ronova", title: "Shade of Death", accent: "#f0627c" },
  economy: {
    name: "Gremory",
    shortName: "Gremory",
    title: "Iron Chancellor",
    accent: "#22d3ee",
  },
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
  heavenly_principles: "heavenly_principles",
  hp: "heavenly_principles",
  throne: "heavenly_principles",
  sovereign: "heavenly_principles",
  celestia: "heavenly_principles",
};

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

function clamp(value: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, value));
}

function normActor(raw: unknown): string {
  const s = String(raw ?? "")
    .trim()
    .replace(/^@/, "")
    .toLowerCase();
  return s ? ALIAS_MAP[s] || s : "";
}

function shadeDisplay(
  id: string,
  shades: Record<string, ShadeInfo>
): { name: string; shortName: string; title: string; accent: string } {
  const s = shades[id];
  const fb = SHADE_FALLBACKS[id] || {
    name: id,
    shortName: id,
    title: "Shade",
    accent: "#8594ae",
  };
  return {
    name: s?.name || fb.name,
    shortName: s?.name || fb.shortName,
    title: s?.title || fb.title,
    accent: s?.accent || fb.accent,
  };
}

function voteChoice(raw: unknown): string {
  const v =
    raw && typeof raw === "object" && "vote" in raw
      ? String((raw as { vote?: unknown }).vote ?? "")
      : String(raw ?? "");
  const norm = v.trim().toLowerCase();
  return norm === "aye" || norm === "nay" ? norm : "";
}

function classifyBloc(
  sid: string,
  shade: ShadeInfo | undefined,
  advisorySet: Set<string>,
  imminentSet: Set<string>,
  recStep: number
): AffinityFactionBloc {
  if (advisorySet.has(sid)) return "advisory";
  const status = String(shade?.status || "active").toLowerCase();
  const loyalty = typeof shade?.loyalty === "number" ? shade.loyalty : 70;
  const resentment = typeof shade?.resentment === "number" ? shade.resentment : 0;
  if (
    imminentSet.has(sid) ||
    resentment >= 45 ||
    status === "exiled" ||
    status === "stripped" ||
    (recStep >= 4 && resentment >= 25)
  ) {
    return "opposition";
  }
  if (loyalty >= 75 && resentment <= 20 && status === "active") {
    return "loyalist";
  }
  return "swing";
}

function classifyEdgeTier(
  outgoing: number,
  incoming: number,
  mutual: number,
  sourceVictim: boolean,
  targetVictim: boolean
): AffinityRelationshipTier {
  const hasGrudge = sourceVictim || targetVictim;
  if (mutual >= 25 && outgoing >= 15 && incoming >= 15 && !hasGrudge) {
    return "trusted_ally";
  }
  if (
    mutual <= -25 ||
    (outgoing <= -25 && incoming <= -10) ||
    (incoming <= -25 && outgoing <= -10) ||
    (sourceVictim && outgoing <= -20) ||
    (targetVictim && incoming <= -20)
  ) {
    return "bitter_rival";
  }
  if (mutual >= 10 && outgoing >= 0 && incoming >= 0 && !hasGrudge) {
    return "warm_bond";
  }
  if (mutual <= -10 || outgoing <= -20 || incoming <= -20 || hasGrudge) {
    return "friction";
  }
  return "neutral";
}

function computeClusteredPositions(
  orderedIds: string[],
  blocById: Map<string, AffinityFactionBloc>,
  width: number,
  height: number
): Map<string, { x: number; y: number }> {
  const pos = new Map<string, { x: number; y: number }>();
  if (orderedIds.length === 0) return pos;

  const grouped = new Map<AffinityFactionBloc, string[]>();
  for (const bloc of BLOC_ORDER) grouped.set(bloc, []);
  for (const id of orderedIds) {
    const b = blocById.get(id) || "swing";
    grouped.get(b)!.push(id);
  }
  const activeBlocs = BLOC_ORDER.filter((b) => (grouped.get(b)?.length || 0) > 0);
  const cxAll = width / 2;
  const cyAll = height / 2;

  if (activeBlocs.length === 1) {
    const members = grouped.get(activeBlocs[0])!;
    const rx = width * 0.34;
    const ry = height * 0.32;
    members.forEach((id, i) => {
      const ang = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(1, members.length);
      pos.set(id, {
        x: cxAll + Math.cos(ang) * rx,
        y: cyAll + Math.sin(ang) * ry,
      });
    });
  } else {
    const quadrantAnchors: Record<AffinityFactionBloc, { x: number; y: number }> = {
      loyalist: { x: 0.25 * width, y: 0.3 * height },
      swing: { x: 0.75 * width, y: 0.3 * height },
      opposition: { x: 0.26 * width, y: 0.72 * height },
      advisory: { x: 0.74 * width, y: 0.72 * height },
    };
    activeBlocs.forEach((bloc, blocIdx) => {
      const members = grouped.get(bloc)!;
      const base =
        activeBlocs.length === 2
          ? blocIdx === 0
            ? { x: 0.28 * width, y: 0.5 * height }
            : { x: 0.72 * width, y: 0.5 * height }
          : quadrantAnchors[bloc];
      const anchor =
        members.length >= 3
          ? {
              x: base.x + (cxAll - base.x) * 0.16,
              y: base.y + (cyAll - base.y) * 0.16,
            }
          : base;

      if (members.length === 1) {
        pos.set(members[0], { x: anchor.x, y: anchor.y });
      } else {
        const rx = members.length === 2 ? 56 : members.length === 3 ? 68 : 78;
        const ry = members.length === 2 ? 32 : members.length === 3 ? 52 : 62;
        const startAng = blocIdx * (Math.PI / 6) - Math.PI / 2;
        members.forEach((id, i) => {
          const ang = startAng + (2 * Math.PI * i) / members.length;
          pos.set(id, {
            x: anchor.x + Math.cos(ang) * rx,
            y: anchor.y + Math.sin(ang) * ry,
          });
        });
      }
    });
  }

  const minX = 62;
  const maxX = width - 62;
  const minY = 54;
  const maxY = height - 54;
  const minDist = 92;

  for (let iter = 0; iter < 32; iter += 1) {
    let moved = false;
    for (let i = 0; i < orderedIds.length; i += 1) {
      const a = pos.get(orderedIds[i])!;
      for (let j = i + 1; j < orderedIds.length; j += 1) {
        const b = pos.get(orderedIds[j])!;
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        let dist = Math.hypot(dx, dy);
        if (dist < 0.001) {
          dx = 1;
          dy = 0;
          dist = 1;
        }
        if (dist < minDist) {
          const push = (minDist - dist) / 2;
          const ux = dx / dist;
          const uy = dy / dist;
          a.x = clamp(a.x - ux * push, minX, maxX);
          a.y = clamp(a.y - uy * push, minY, maxY);
          b.x = clamp(b.x + ux * push, minX, maxX);
          b.y = clamp(b.y + uy * push, minY, maxY);
          moved = true;
        }
      }
    }
    if (!moved) break;
  }

  for (const id of orderedIds) {
    const p = pos.get(id)!;
    p.x = round1(clamp(p.x, minX, maxX));
    p.y = round1(clamp(p.y, minY, maxY));
  }
  return pos;
}

function ellipsePath(cx: number, cy: number, rx: number, ry: number): string {
  const x0 = round1(cx - rx);
  const y0 = round1(cy);
  const rrx = round1(rx);
  const rry = round1(ry);
  return `M ${x0} ${y0} A ${rrx} ${rry} 0 1 0 ${round1(cx + rx)} ${y0} A ${rrx} ${rry} 0 1 0 ${x0} ${y0} Z`;
}

function buildEdgeCurve(
  a: { id: string; x: number; y: number },
  b: { id: string; x: number; y: number },
  allNodes: ReadonlyArray<{ id: string; x: number; y: number }>,
  width: number,
  height: number
): {
  sx: number;
  sy: number;
  cpx: number;
  cpy: number;
  ex: number;
  ey: number;
  path: string;
  labelX: number;
  labelY: number;
} {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const dist = Math.hypot(dx, dy) || 1;
  const nx = -dy / dist;
  const ny = dx / dist;
  const mx = (a.x + b.x) / 2;
  const my = (a.y + b.y) / 2;
  const outX = mx - width / 2;
  const outY = my - height / 2;
  const baseSign = nx * outX + ny * outY >= 0 ? 1 : -1;
  const baseMag = clamp(dist * 0.11, 14, 34);
  const candidates = [
    baseSign * baseMag,
    -baseSign * baseMag,
    baseSign * (baseMag + 26),
    -baseSign * (baseMag + 26),
    baseSign * (baseMag + 48),
  ];

  let cpx = mx + nx * candidates[0];
  let cpy = my + ny * candidates[0];
  const minClear = AFFINITY_NODE_RADIUS + 18;
  let bestScore = -Infinity;

  for (const offset of candidates) {
    const tcx = mx + nx * offset;
    const tcy = my + ny * offset;
    const midX = 0.25 * a.x + 0.5 * tcx + 0.25 * b.x;
    const midY = 0.25 * a.y + 0.5 * tcy + 0.25 * b.y;
    let minNodeDist = Infinity;
    for (const n of allNodes) {
      if (n.id === a.id || n.id === b.id) continue;
      const d = Math.hypot(midX - n.x, midY - n.y);
      if (d < minNodeDist) minNodeDist = d;
    }
    const inBounds = midX >= 28 && midX <= width - 28 && midY >= 18 && midY <= height - 18;
    const score = (inBounds ? 1000 : 0) + Math.min(minNodeDist, 120);
    if (minNodeDist >= minClear && inBounds) {
      cpx = tcx;
      cpy = tcy;
      break;
    }
    if (score > bestScore) {
      bestScore = score;
      cpx = tcx;
      cpy = tcy;
    }
  }

  const trim = AFFINITY_NODE_RADIUS + 2;
  const sdx = cpx - a.x;
  const sdy = cpy - a.y;
  const sLen = Math.hypot(sdx, sdy) || 1;
  const sx = round1(a.x + (sdx / sLen) * trim);
  const sy = round1(a.y + (sdy / sLen) * trim);

  const edx = cpx - b.x;
  const edy = cpy - b.y;
  const eLen = Math.hypot(edx, edy) || 1;
  const ex = round1(b.x + (edx / eLen) * trim);
  const ey = round1(b.y + (edy / eLen) * trim);

  const rcpx = round1(cpx);
  const rcpy = round1(cpy);
  return {
    sx,
    sy,
    cpx: rcpx,
    cpy: rcpy,
    ex,
    ey,
    path: `M ${sx} ${sy} Q ${rcpx} ${rcpy} ${ex} ${ey}`,
    labelX: round1(0.25 * sx + 0.5 * rcpx + 0.25 * ex),
    labelY: round1(0.25 * sy + 0.5 * rcpy + 0.25 * ey),
  };
}

interface MergedMeetingEntry {
  meetingId: string;
  ts: string;
  isLive: boolean;
  participants: Set<string>;
  bondDeltas: Array<{ from_id: string; to_id: string; delta: number }>;
}

function mergeConclaves(
  liveConclaves?: Record<string, LiveConclaveState> | null,
  meetingsCache?: readonly MeetingRecord[] | null
): MergedMeetingEntry[] {
  const byId = new Map<string, MergedMeetingEntry>();

  for (const rec of meetingsCache || []) {
    if (!rec?.id) continue;
    const participants = new Set<string>();
    const add = (raw: unknown) => {
      const n = normActor(raw);
      if (n && n !== "user") participants.add(n);
    };
    add(rec.caller_id);
    for (const p of rec.invitee_ids || []) add(p);
    for (const p of rec.attendees || []) add(p);
    for (const t of rec.transcript || []) add(t?.speaker_id);
    const status = String(rec.status || "").toLowerCase();
    byId.set(rec.id, {
      meetingId: rec.id,
      ts: String(rec.ts_end || rec.ts_start || ""),
      isLive: status === "inviting" || status === "streaming" || status === "in_progress",
      participants,
      bondDeltas: Array.isArray(rec.bond_deltas) ? rec.bond_deltas : [],
    });
  }

  for (const [key, live] of Object.entries(liveConclaves || {})) {
    const meetingId = live?.meetingId || key;
    if (!meetingId || !live) continue;
    const existing = byId.get(meetingId);
    const participants = new Set<string>(existing ? existing.participants : []);
    const add = (raw: unknown) => {
      const n = normActor(raw);
      if (n && n !== "user") participants.add(n);
    };
    add(live.callerId);
    for (const p of live.inviteeIds || []) add(p);
    for (const t of live.turns || []) add(t?.speaker_id);
    const liveStatus = String(live.status || "").toLowerCase();
    const isLive = liveStatus === "inviting" || liveStatus === "streaming";
    const lastTs =
      live.turns && live.turns.length > 0 ? String(live.turns[live.turns.length - 1]?.ts || "") : "";
    byId.set(meetingId, {
      meetingId,
      ts: lastTs || existing?.ts || "",
      isLive,
      participants,
      bondDeltas: existing?.bondDeltas || [],
    });
  }

  return Array.from(byId.values());
}

export function matchesAffinityFilter(
  edge: AffinityEdge,
  filter: AffinityEdgeFilter
): boolean {
  switch (filter) {
    case "all":
      return true;
    case "allies":
      return edge.tier === "trusted_ally" || edge.tier === "warm_bond";
    case "rivals":
      return edge.tier === "bitter_rival" || edge.tier === "friction";
    case "grudges":
      return edge.hasGrudge;
    case "conclaves":
      return edge.sharedConclaveCount > 0;
  }
}

export function filterAffinityEdges(
  edges: readonly AffinityEdge[],
  filter: AffinityEdgeFilter
): AffinityEdge[] {
  return edges.filter((edge) => matchesAffinityFilter(edge, filter));
}

export function computeEgoNetworkHighlight(
  graph: ShadeAffinityGraph,
  focusShadeId?: string | null
): AffinityEgoNetworkState {
  const focus = normActor(focusShadeId);
  const allNodeIds = graph.nodes.map((n) => n.id);
  const allEdgeIds = graph.edges.map((e) => e.id);
  if (!focus || !allNodeIds.includes(focus)) {
    return {
      focusShadeId: null,
      highlightedNodeIds: allNodeIds,
      dimmedNodeIds: [],
      highlightedEdgeIds: allEdgeIds,
      dimmedEdgeIds: [],
    };
  }

  const highlightedNodes = new Set<string>([focus]);
  const highlightedEdges: string[] = [];
  const dimmedEdges: string[] = [];

  for (const edge of graph.edges) {
    if (edge.sourceId === focus || edge.targetId === focus) {
      highlightedEdges.push(edge.id);
      highlightedNodes.add(edge.sourceId);
      highlightedNodes.add(edge.targetId);
    } else {
      dimmedEdges.push(edge.id);
    }
  }

  return {
    focusShadeId: focus,
    highlightedNodeIds: allNodeIds.filter((id) => highlightedNodes.has(id)),
    dimmedNodeIds: allNodeIds.filter((id) => !highlightedNodes.has(id)),
    highlightedEdgeIds: highlightedEdges,
    dimmedEdgeIds: dimmedEdges,
  };
}

export function buildShadeAffinityGraph(
  input: ShadeAffinityGraphInput = {}
): ShadeAffinityGraph {
  const viewBox = {
    width: input.viewBox?.width ?? DEFAULT_AFFINITY_VIEWBOX.width,
    height: input.viewBox?.height ?? DEFAULT_AFFINITY_VIEWBOX.height,
  };
  const shades = input.shadesStatus?.shades || {};
  const parl = input.shadesStatus?.parliament ?? null;
  const bills = Array.isArray(parl?.bills) ? parl!.bills : [];
  const complaints = Array.isArray(parl?.complaints) ? parl!.complaints : [];
  const threat = parl?.sovereign_threat;

  const orderedIds: string[] = [];
  for (const raw of input.shadeIds || AFFINITY_SHADE_IDS) {
    const id = normActor(raw);
    if (id && id !== "heavenly_principles" && !orderedIds.includes(id)) {
      orderedIds.push(id);
    }
  }

  const advisorySet = new Set(
    (Array.isArray(parl?.advisory_shades) ? parl.advisory_shades : ["economy"]).map(normActor)
  );
  const votingSet = new Set(
    parl?.voting_shades && parl.voting_shades.length > 0
      ? parl.voting_shades.map(normActor)
      : orderedIds.filter(
          (sid) => !advisorySet.has(sid) && String(shades[sid]?.status || "active") !== "exiled"
        )
  );
  const imminentSet = new Set<string>(
    [
      ...(threat?.imminent_charter_shades || []),
      ...(threat?.imminent_override_shades || []),
      ...(threat?.hardliner_ringleaders || []),
    ].map(normActor)
  );

  const blocById = new Map<string, AffinityFactionBloc>();
  for (const sid of orderedIds) {
    const recStep = Number(parl?.political_calculus?.[sid]?.recommended_step ?? 0);
    blocById.set(sid, classifyBloc(sid, shades[sid], advisorySet, imminentSet, recStep));
  }

  const positions = computeClusteredPositions(orderedIds, blocById, viewBox.width, viewBox.height);
  const mergedMeetings = mergeConclaves(input.liveConclaves, input.meetingsCache);

  const nodeMap = new Map<string, AffinityNode>();
  const nodes: AffinityNode[] = orderedIds.map((sid) => {
    const shade = shades[sid];
    const disp = shadeDisplay(sid, shades);
    const bloc = blocById.get(sid) || "swing";
    const blocMeta = AFFINITY_BLOC_META[bloc];
    const strippedEntries = Object.entries(shade?.stripped_authorities || {}).sort(([a], [b]) =>
      a.localeCompare(b)
    );
    const throneGrudges = strippedEntries
      .filter(([, holder]) => normActor(holder) === "heavenly_principles")
      .map(([auth]) => auth);
    const calc = parl?.political_calculus?.[sid];
    const pos = positions.get(sid) || { x: viewBox.width / 2, y: viewBox.height / 2 };
    const status = String(shade?.status || "active");

    const node: AffinityNode = {
      id: sid,
      name: disp.name,
      shortName: disp.shortName,
      title: disp.title,
      accent: disp.accent,
      status,
      moodState: String(shade?.mood_state || "focused"),
      tier: String(shade?.current_tier || shade?.default_tier || "agent"),
      loyalty: typeof shade?.loyalty === "number" ? shade.loyalty : 70,
      resentment: typeof shade?.resentment === "number" ? shade.resentment : 0,
      merit: typeof shade?.merit_score === "number" ? shade.merit_score : 50,
      pride: typeof shade?.pride === "number" ? shade.pride : 50,
      bloc,
      blocLabel: blocMeta.label,
      blocTone: blocMeta.tone,
      isAdvisory: advisorySet.has(sid),
      isVoting: votingSet.has(sid),
      sanctioned: Boolean(shade?.sanctioned),
      exiled: status === "exiled",
      strippedCount: strippedEntries.length,
      throneGrudges,
      recommendedStep: Number(calc?.recommended_step ?? 0),
      recommendedAction: String(calc?.recommended_action || "comply"),
      x: pos.x,
      y: pos.y,
      radius: AFFINITY_NODE_RADIUS,
      allyCount: 0,
      rivalCount: 0,
      grudgeCount: 0,
    };
    nodeMap.set(sid, node);
    return node;
  });

  const edges: AffinityEdge[] = [];
  for (let i = 0; i < orderedIds.length; i += 1) {
    const aId = orderedIds[i];
    const aShade = shades[aId];
    const aNode = nodeMap.get(aId)!;
    for (let j = i + 1; j < orderedIds.length; j += 1) {
      const bId = orderedIds[j];
      const bShade = shades[bId];
      const bNode = nodeMap.get(bId)!;

      const outgoingBond = Number(aShade?.bonds?.[bId] ?? 0);
      const incomingBond = Number(bShade?.bonds?.[aId] ?? 0);
      const mutualBond = round1((outgoingBond + incomingBond) / 2);
      const asymmetry = outgoingBond - incomingBond;
      const absAsymmetry = Math.abs(asymmetry);
      const isAsymmetric = absAsymmetry >= ASYMMETRY_THRESHOLD;

      const grudges: AffinityAuthorityGrudge[] = [];
      for (const [auth, holder] of Object.entries(aShade?.stripped_authorities || {}).sort(
        ([x], [y]) => x.localeCompare(y)
      )) {
        if (normActor(holder) === bId) {
          grudges.push({
            authority: auth,
            victimId: aId,
            holderId: bId,
            victimName: aNode.name,
            holderName: bNode.name,
          });
        }
      }
      for (const [auth, holder] of Object.entries(bShade?.stripped_authorities || {}).sort(
        ([x], [y]) => x.localeCompare(y)
      )) {
        if (normActor(holder) === aId) {
          grudges.push({
            authority: auth,
            victimId: bId,
            holderId: aId,
            victimName: bNode.name,
            holderName: aNode.name,
          });
        }
      }

      const sourceVictim = grudges.some((g) => g.victimId === aId);
      const targetVictim = grudges.some((g) => g.victimId === bId);
      const tier = classifyEdgeTier(outgoingBond, incomingBond, mutualBond, sourceVictim, targetVictim);
      const tierMeta = AFFINITY_TIER_META[tier];

      const matchingMeetings = mergedMeetings
        .filter((m) => m.participants.has(aId) && m.participants.has(bId))
        .sort((x, y) => {
          if (x.isLive !== y.isLive) return x.isLive ? -1 : 1;
          const tsCmp = y.ts.localeCompare(x.ts);
          return tsCmp !== 0 ? tsCmp : x.meetingId.localeCompare(y.meetingId);
        });
      const sharedConclaveIds = matchingMeetings.map((m) => m.meetingId);
      const hasLiveSharedConclave = matchingMeetings.some((m) => m.isLive);

      let netConclaveBondDelta = 0;
      for (const mtg of mergedMeetings) {
        for (const bd of mtg.bondDeltas) {
          const from = normActor(bd?.from_id);
          const to = normActor(bd?.to_id);
          if ((from === aId && to === bId) || (from === bId && to === aId)) {
            netConclaveBondDelta += Number(bd?.delta || 0);
          }
        }
      }
      netConclaveBondDelta = round1(netConclaveBondDelta);

      let sharedBills = 0;
      let alignedVotes = 0;
      for (const bill of bills) {
        const av = voteChoice(bill?.votes?.[aId]);
        const bv = voteChoice(bill?.votes?.[bId]);
        if (av && bv) {
          sharedBills += 1;
          if (av === bv) alignedVotes += 1;
        }
      }
      const voteAlignmentPct =
        sharedBills > 0 ? round1((alignedVotes / sharedBills) * 100) : null;

      let complaintsCount = 0;
      for (const c of complaints) {
        const comp = normActor(c?.complainant_id);
        const acc = normActor(c?.accused_id);
        if ((comp === aId && acc === bId) || (comp === bId && acc === aId)) {
          complaintsCount += 1;
        }
      }

      const geom = buildEdgeCurve(aNode, bNode, nodes, viewBox.width, viewBox.height);

      if (tier === "trusted_ally" || tier === "warm_bond") {
        aNode.allyCount += 1;
        bNode.allyCount += 1;
      } else if (tier === "bitter_rival" || tier === "friction") {
        aNode.rivalCount += 1;
        bNode.rivalCount += 1;
      }
      if (grudges.length > 0) {
        aNode.grudgeCount += grudges.length;
        bNode.grudgeCount += grudges.length;
      }

      edges.push({
        id: `${aId}__${bId}`,
        sourceId: aId,
        targetId: bId,
        sourceName: aNode.name,
        targetName: bNode.name,
        sourceShortName: aNode.shortName,
        targetShortName: bNode.shortName,
        outgoingBond,
        incomingBond,
        mutualBond,
        asymmetry,
        absAsymmetry,
        isAsymmetric,
        tier,
        tierLabel: tierMeta.label,
        tone: tierMeta.tone,
        grudges,
        hasGrudge: grudges.length > 0,
        sharedConclaveCount: sharedConclaveIds.length,
        sharedConclaveIds,
        hasLiveSharedConclave,
        netConclaveBondDelta,
        sharedBills,
        alignedVotes,
        voteAlignmentPct,
        complaintsCount,
        ...geom,
      });
    }
  }

  // Deterministic label collision avoidance pass
  for (let iter = 0; iter < 24; iter += 1) {
    let moved = false;
    for (const edge of edges) {
      for (const node of nodes) {
        let dx = edge.labelX - node.x;
        let dy = edge.labelY - node.y;
        let d = Math.hypot(dx, dy);
        if (d < 36) {
          if (d < 0.001) {
            dx = 1;
            dy = -0.35;
            d = Math.hypot(dx, dy);
          }
          const push = 36 - d;
          edge.labelX += (dx / d) * push;
          edge.labelY += (dy / d) * push;
          moved = true;
        }
      }
    }
    for (let i = 0; i < edges.length; i += 1) {
      const e1 = edges[i];
      for (let j = i + 1; j < edges.length; j += 1) {
        const e2 = edges[j];
        let dx = e2.labelX - e1.labelX;
        let dy = e2.labelY - e1.labelY;
        let d = Math.hypot(dx, dy);
        if (d < 28) {
          if (d < 0.001) {
            dx = 1;
            dy = 0.2;
            d = Math.hypot(dx, dy);
          }
          const push = (28 - d) / 2;
          const ux = dx / d;
          const uy = dy / d;
          e1.labelX -= ux * push;
          e1.labelY -= uy * push;
          e2.labelX += ux * push;
          e2.labelY += uy * push;
          moved = true;
        }
      }
    }
    for (const edge of edges) {
      edge.labelX = clamp(edge.labelX, 28, viewBox.width - 28);
      edge.labelY = clamp(edge.labelY, 18, viewBox.height - 18);
    }
    if (!moved) break;
  }
  for (const edge of edges) {
    edge.labelX = round1(edge.labelX);
    edge.labelY = round1(edge.labelY);
  }

  const clusters: AffinityClusterHull[] = [];
  for (const bloc of BLOC_ORDER) {
    const members = nodes.filter((n) => n.bloc === bloc);
    if (members.length === 0) continue;
    const memberSet = new Set(members.map((m) => m.id));
    const cx = round1(members.reduce((sum, m) => sum + m.x, 0) / members.length);
    const cy = round1(members.reduce((sum, m) => sum + m.y, 0) / members.length);
    let maxDx = 0;
    let maxDy = 0;
    for (const m of members) {
      maxDx = Math.max(maxDx, Math.abs(m.x - cx));
      maxDy = Math.max(maxDy, Math.abs(m.y - cy));
    }
    const rx = members.length === 1 ? 48 : round1(Math.max(58, maxDx + 44));
    const ry = members.length === 1 ? 44 : round1(Math.max(48, maxDy + 40));

    const internalEdges = edges.filter(
      (e) => memberSet.has(e.sourceId) && memberSet.has(e.targetId)
    );
    const externalEdges = edges.filter(
      (e) => memberSet.has(e.sourceId) !== memberSet.has(e.targetId)
    );
    const internalAvgBond =
      internalEdges.length > 0
        ? round1(internalEdges.reduce((s, e) => s + e.mutualBond, 0) / internalEdges.length)
        : null;
    const externalAvgBond =
      externalEdges.length > 0
        ? round1(externalEdges.reduce((s, e) => s + e.mutualBond, 0) / externalEdges.length)
        : null;
    const cohesionDelta =
      internalAvgBond !== null && externalAvgBond !== null
        ? round1(internalAvgBond - externalAvgBond)
        : null;
    const internalRivalCount = internalEdges.filter(
      (e) => e.tier === "bitter_rival" || e.tier === "friction"
    ).length;
    const externalRivalCount = externalEdges.filter(
      (e) => e.tier === "bitter_rival" || e.tier === "friction"
    ).length;
    const grudgeCount = [...internalEdges, ...externalEdges].reduce(
      (sum, e) => sum + e.grudges.length,
      0
    );
    const meta = AFFINITY_BLOC_META[bloc];

    clusters.push({
      bloc,
      label: meta.label,
      tone: meta.tone,
      shadeIds: members.map((m) => m.id),
      cx,
      cy,
      rx,
      ry,
      path: ellipsePath(cx, cy, rx, ry),
      labelX: cx,
      labelY: Math.max(16, round1(cy - ry + 13)),
      internalEdgeCount: internalEdges.length,
      externalEdgeCount: externalEdges.length,
      internalAvgBond,
      externalAvgBond,
      cohesionDelta,
      internalRivalCount,
      externalRivalCount,
      grudgeCount,
    });
  }

  const allyEdges = edges.filter((e) => matchesAffinityFilter(e, "allies"));
  const rivalEdges = edges.filter((e) => matchesAffinityFilter(e, "rivals"));
  const grudgeEdges = edges.filter((e) => matchesAffinityFilter(e, "grudges"));
  const conclaveEdges = edges.filter((e) => matchesAffinityFilter(e, "conclaves"));
  const asymmetricEdgeCount = edges.filter((e) => e.isAsymmetric).length;
  const totalGrudges = edges.reduce((sum, e) => sum + e.grudges.length, 0);
  const avgMutualBond =
    edges.length > 0
      ? round1(edges.reduce((sum, e) => sum + e.mutualBond, 0) / edges.length)
      : 0;

  const strongestAlly = [...allyEdges].sort(
    (a, b) => b.mutualBond - a.mutualBond || a.id.localeCompare(b.id)
  )[0];
  const sharpestRival = [...rivalEdges].sort(
    (a, b) =>
      a.mutualBond - b.mutualBond ||
      b.grudges.length - a.grudges.length ||
      a.id.localeCompare(b.id)
  )[0];

  return {
    viewBox,
    nodes,
    edges,
    clusters,
    summary: {
      nodeCount: nodes.length,
      edgeCount: edges.length,
      allyEdgeCount: allyEdges.length,
      rivalEdgeCount: rivalEdges.length,
      grudgeEdgeCount: grudgeEdges.length,
      asymmetricEdgeCount,
      conclaveEdgeCount: conclaveEdges.length,
      totalGrudges,
      avgMutualBond,
      filterCounts: {
        all: edges.length,
        allies: allyEdges.length,
        rivals: rivalEdges.length,
        grudges: grudgeEdges.length,
        conclaves: conclaveEdges.length,
      },
      strongestAllyEdgeId: strongestAlly?.id ?? null,
      sharpestRivalEdgeId: sharpestRival?.id ?? null,
    },
  };
}
