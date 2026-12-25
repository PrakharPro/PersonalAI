import type {
  ArenaRunResult,
  CelestiaEventLogItem,
  CelestiaRunRecord,
  CelestiaRunStep,
} from "../../../types";
import type { CelestiaTone } from "../CelestiaPrimitives";

export const BRACKET_MATCH_WIDTH = 212;
export const BRACKET_MATCH_HEIGHT = 76;
export const BRACKET_COL_GAP = 56;
export const BRACKET_ROW_GAP = 20;
export const BRACKET_PAD_X = 24;
export const BRACKET_PAD_Y = 38;

export const ARENA_SPARKLINE_WIDTH = 320;
export const ARENA_SPARKLINE_HEIGHT = 56;

export type ArenaBracketKindFilter = "all" | "architecture" | "code" | "claim";
export type ArenaLiveRound = "idle" | "blue_vs_red" | "probe" | "judge" | "completed";
export type ArenaBattleActor = "system" | "blue" | "red" | "probe" | "judge";
export type ArenaBattleActorFilter = "all" | "blue" | "red" | "probe" | "judge";
export type ArenaBattleTurnKind =
  | "dispatch"
  | "blue_defense"
  | "red_attack"
  | "probe"
  | "vulnerability"
  | "counter_patch"
  | "verdict";

export interface ArenaContenderRating {
  rating: number;
  confidence: number;
  verdictBonus: number;
  probeDelta: number;
  vulnPenalty: number;
  patchBonus: number;
  vulnCount: number;
  patchCount: number;
  unresolvedVulns: number;
  iterationDelta: number | null;
  tier: "LIVE" | "FORTRESS" | "HARDENED" | "CONTESTED" | "FRAGILE";
  tone: CelestiaTone;
}

export interface ArenaBracketContender {
  id: string;
  runId: string;
  seed: number;
  target: string;
  shortTarget: string;
  kind: "architecture" | "code" | "claim";
  verdict: string;
  confidence: number;
  rating: number;
  ratingInfo: ArenaContenderRating;
  probePassed: boolean | null;
  vulnCount: number;
  patchCount: number;
  unresolvedVulns: number;
  iterationNumber: number;
  iterationDelta: number | null;
  titleOddsPct: number;
  isLive: boolean;
  liveRound: ArenaLiveRound | null;
  createdAtMs: number;
  durationMs: number;
  tone: CelestiaTone;
  run: ArenaRunResult | null;
}

export interface ArenaMatchupFactor {
  label: string;
  advantage: "a" | "b" | "even";
  detail: string;
}

export interface ArenaMatchupPrediction {
  winProbA: number;
  winProbB: number;
  winnerId: string | null;
  isBye: boolean;
  isProjected: boolean;
  status: "resolved" | "live" | "bye" | "tbd";
  ratingDelta: number;
  factors: ArenaMatchupFactor[];
}

export interface ArenaBracketMatch {
  id: string;
  roundIndex: number;
  matchIndex: number;
  roundLabel: string;
  contenderA: ArenaBracketContender | null;
  contenderB: ArenaBracketContender | null;
  prediction: ArenaMatchupPrediction;
  winnerId: string | null;
  nextMatchId: string | null;
  nextSlot: "a" | "b" | null;
  x: number;
  y: number;
  width: number;
  height: number;
  onSelectedPath: boolean;
}

export interface ArenaBracketRound {
  index: number;
  label: string;
  matches: ArenaBracketMatch[];
}

export interface ArenaBracketEdge {
  id: string;
  fromMatchId: string;
  toMatchId: string;
  contenderId: string | null;
  pathD: string;
  dashed: boolean;
  onSelectedPath: boolean;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface ArenaContenderPath {
  runId: string | null;
  matchIds: string[];
  edgeIds: string[];
  roundsReached: number;
  projectedChampion: boolean;
  eliminatedInMatchId: string | null;
  titleOddsPct: number;
}

export interface ArenaDuelBracketInput {
  arenaRuns?: readonly ArenaRunResult[] | null;
  activeRun?: CelestiaRunRecord | null;
  celestiaEventLog?: readonly CelestiaEventLogItem[] | null;
  kindFilter?: ArenaBracketKindFilter;
  selectedRunId?: string | null;
  maxContenders?: number;
}

export interface ArenaDuelBracketModel {
  kindFilter: ArenaBracketKindFilter;
  kindCounts: Record<ArenaBracketKindFilter, number>;
  contenders: ArenaBracketContender[];
  contendersById: Record<string, ArenaBracketContender>;
  bracketSize: number;
  rounds: ArenaBracketRound[];
  matches: ArenaBracketMatch[];
  edges: ArenaBracketEdge[];
  championId: string | null;
  selectedRunId: string | null;
  selectedPath: ArenaContenderPath;
  svgWidth: number;
  svgHeight: number;
}

export interface ArenaLiveRoundState {
  round: ArenaLiveRound;
  phaseLabel: string;
  blueDone: boolean;
  redDone: boolean;
  hasProbe: boolean;
  blueText: string;
  redText: string;
  steps: CelestiaRunStep[];
  roleFinishOrder: Array<"blue" | "red">;
  matchedEvents: CelestiaEventLogItem[];
}

export interface ArenaBattleTurn {
  id: string;
  index: number;
  actor: ArenaBattleActor;
  actorLabel: string;
  kind: ArenaBattleTurnKind;
  phaseLabel: string;
  title: string;
  body: string;
  badge?: string;
  tone: CelestiaTone;
  momentumAfter: number;
  momentumDelta: number;
  offsetMs: number;
  offsetLabel: string;
  isLive: boolean;
  patchText?: string;
  vulnerabilityText?: string;
}

export interface ArenaBattleLogInput {
  arena?: ArenaRunResult | null;
  activeRun?: CelestiaRunRecord | null;
  celestiaEventLog?: readonly CelestiaEventLogItem[] | null;
}

export interface ArenaBattleLogModel {
  runId: string | null;
  isLive: boolean;
  turns: ArenaBattleTurn[];
  actorCounts: Record<ArenaBattleActorFilter, number>;
  momentumSeries: number[];
  finalMomentum: number;
  momentumLeader: "blue" | "red" | "even";
  sparklineWidth: number;
  sparklineHeight: number;
  sparklinePoints: Array<{ x: number; y: number; value: number; turnIndex: number }>;
  sparklinePolyline: string;
}

const TERMINAL_RUN_PHASES = new Set(["completed", "cancelled", "errored", "timed_out"]);

const ROUND_STAGE_RANK: Record<ArenaLiveRound, number> = {
  idle: 0,
  blue_vs_red: 1,
  probe: 2,
  judge: 3,
  completed: 4,
};

function clamp(value: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, value));
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

function normKind(raw: unknown): "architecture" | "code" | "claim" {
  const k = String(raw || "").trim().toLowerCase();
  if (k === "code" || k === "claim") return k;
  return "architecture";
}

function normVerdict(raw: unknown, isLive = false): string {
  if (isLive) return "LIVE";
  const v = String(raw || "").trim().toUpperCase();
  if (v === "HARDENED" || v === "VULNERABLE" || v === "CONDITIONAL") return v;
  return "CONDITIONAL";
}

function verdictRank(verdict: string, isLive = false): number {
  if (isLive) return 1.5;
  const v = String(verdict || "").trim().toUpperCase();
  if (v === "HARDENED") return 3;
  if (v === "CONDITIONAL") return 2;
  if (v === "VULNERABLE") return 1;
  return 1.5;
}

function verdictTone(verdict: string, isLive = false): CelestiaTone {
  if (isLive) return "cyan";
  const v = String(verdict || "").trim().toUpperCase();
  if (v === "HARDENED") return "ok";
  if (v === "VULNERABLE") return "err";
  return "warn";
}

function probeRank(passed: boolean | null): number {
  if (passed === true) return 2;
  if (passed === false) return 0;
  return 1;
}

function shortText(text: string, maxLen = 28): string {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`;
}

function toEpochMs(raw: unknown, fallback = 0): number {
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    return raw < 1e12 ? Math.round(raw * 1000) : Math.round(raw);
  }
  if (typeof raw === "string" && raw.trim()) {
    const num = Number(raw.trim());
    if (Number.isFinite(num) && num > 0) {
      return num < 1e12 ? Math.round(num * 1000) : Math.round(num);
    }
    const parsed = Date.parse(raw.trim());
    if (Number.isFinite(parsed) && parsed > 0) return parsed;
  }
  return fallback;
}

function formatOffset(ms: number): string {
  const safe = Math.max(0, Number.isFinite(ms) ? ms : 0);
  return `T+${(safe / 1000).toFixed(1)}s`;
}

function isLiveArenaRun(run?: CelestiaRunRecord | null): run is CelestiaRunRecord {
  return Boolean(run && run.kind === "arena" && !TERMINAL_RUN_PHASES.has(run.phase));
}

function cleanEventRunId(ev: CelestiaEventLogItem): string {
  const fromField = typeof ev.runId === "string" ? ev.runId.trim() : "";
  if (fromField) return fromField;
  const payload = isRecord(ev.payload) ? ev.payload : {};
  const fromPayload = typeof payload.run_id === "string" ? payload.run_id.trim() : "";
  return fromPayload;
}

function collectChronologicalArenaEvents(
  runId: string,
  startedAtMs: number | null,
  celestiaEventLog?: readonly CelestiaEventLogItem[] | null
): CelestiaEventLogItem[] {
  if (!celestiaEventLog || celestiaEventLog.length === 0) return [];
  const indexed: Array<{ ev: CelestiaEventLogItem; origIdx: number }> = [];
  for (let i = 0; i < celestiaEventLog.length; i += 1) {
    const ev = celestiaEventLog[i];
    if (!ev || typeof ev.topic !== "string" || !ev.topic.startsWith("arena.")) continue;
    const evRunId = cleanEventRunId(ev);
    const exactMatch = Boolean(runId && evRunId && evRunId === runId);
    const untaggedMatch =
      !evRunId &&
      typeof startedAtMs === "number" &&
      Number.isFinite(startedAtMs) &&
      ev.ts >= startedAtMs - 1000;
    if (exactMatch || untaggedMatch) {
      indexed.push({ ev, origIdx: i });
    }
  }
  // celestiaEventLog is stored newest-first; tie-break by reverse original index to preserve emission order.
  indexed.sort((a, b) => {
    const dt = (Number(a.ev.ts) || 0) - (Number(b.ev.ts) || 0);
    if (dt !== 0) return dt;
    return b.origIdx - a.origIdx;
  });
  return indexed.map((entry) => entry.ev);
}

function parseRoundToken(raw: unknown): ArenaLiveRound | null {
  const token = String(raw || "").trim().toLowerCase();
  if (!token) return null;
  if (token === "completed" || token === "complete" || token === "done" || token === "finished") {
    return "completed";
  }
  if (token.includes("judge") || token.includes("verdict") || token.includes("calibrat")) {
    return "judge";
  }
  if (token.includes("probe") && !token.includes("arena probe")) {
    return "probe";
  }
  if (token.includes("blue") || token.includes("red") || token.includes("duel") || token.includes("engage")) {
    return "blue_vs_red";
  }
  return null;
}

export function computeContenderRating(
  run: Partial<ArenaRunResult> & { verdict?: string; confidence?: number },
  opts?: {
    previousRating?: number | null;
    isLive?: boolean;
    blueDone?: boolean;
    redDone?: boolean;
  }
): ArenaContenderRating {
  const isLive = Boolean(opts?.isLive);
  const rawConf = Number(run.confidence ?? 50);
  const confidence = clamp(Number.isFinite(rawConf) ? rawConf : 50, 0, 100);
  const v = normVerdict(run.verdict, isLive);

  let verdictBonus = 0;
  if (isLive) {
    if (opts?.blueDone && !opts?.redDone) verdictBonus = 3;
    else if (opts?.redDone && !opts?.blueDone) verdictBonus = -3;
  } else if (v === "HARDENED") {
    verdictBonus = 12;
  } else if (v === "VULNERABLE") {
    verdictBonus = -16;
  }

  const probeDelta =
    run.probe_passed === true ? 8 : run.probe_passed === false ? -14 : 0;

  const vulnCount = Array.isArray(run.vulnerabilities)
    ? run.vulnerabilities.filter((x) => Boolean(String(x || "").trim())).length
    : 0;
  const patchCount = Array.isArray(run.hardening_patches)
    ? run.hardening_patches.filter((x) => Boolean(String(x || "").trim())).length
    : 0;
  const unresolvedVulns = Math.max(0, vulnCount - patchCount);

  const vulnPenalty = -Math.min(18, vulnCount * 2 + unresolvedVulns * 3);
  const patchBonus =
    vulnCount > 0
      ? Math.round(Math.min(1, patchCount / vulnCount) * 6)
      : patchCount > 0
      ? 4
      : 0;

  const rating = Math.round(
    clamp(0.72 * confidence + 14 + verdictBonus + probeDelta + vulnPenalty + patchBonus, 0, 100)
  );

  const iterationDelta =
    typeof opts?.previousRating === "number" && Number.isFinite(opts.previousRating)
      ? round1(rating - opts.previousRating)
      : null;

  const tier: ArenaContenderRating["tier"] = isLive
    ? "LIVE"
    : rating >= 85
    ? "FORTRESS"
    : rating >= 70
    ? "HARDENED"
    : rating >= 45
    ? "CONTESTED"
    : "FRAGILE";

  const tone: CelestiaTone = isLive
    ? "cyan"
    : rating >= 75
    ? "ok"
    : rating >= 48
    ? "warn"
    : "err";

  return {
    rating,
    confidence,
    verdictBonus,
    probeDelta,
    vulnPenalty,
    patchBonus,
    vulnCount,
    patchCount,
    unresolvedVulns,
    iterationDelta,
    tier,
    tone,
  };
}

export function predictMatchupAdvancement(
  contenderA: ArenaBracketContender | null,
  contenderB: ArenaBracketContender | null
): ArenaMatchupPrediction {
  if (!contenderA && !contenderB) {
    return {
      winProbA: 50,
      winProbB: 50,
      winnerId: null,
      isBye: false,
      isProjected: true,
      status: "tbd",
      ratingDelta: 0,
      factors: [{ label: "Awaiting Contenders", advantage: "even", detail: "Feeder duels undecided" }],
    };
  }
  if (contenderA && !contenderB) {
    return {
      winProbA: 100,
      winProbB: 0,
      winnerId: contenderA.id,
      isBye: true,
      isProjected: false,
      status: "bye",
      ratingDelta: contenderA.rating,
      factors: [
        {
          label: "Seeded BYE",
          advantage: "a",
          detail: `#${contenderA.seed} advances automatically`,
        },
      ],
    };
  }
  if (!contenderA && contenderB) {
    return {
      winProbA: 0,
      winProbB: 100,
      winnerId: contenderB.id,
      isBye: true,
      isProjected: false,
      status: "bye",
      ratingDelta: -contenderB.rating,
      factors: [
        {
          label: "Seeded BYE",
          advantage: "b",
          detail: `#${contenderB.seed} advances automatically`,
        },
      ],
    };
  }

  const a = contenderA!;
  const b = contenderB!;
  const hasLive = a.isLive || b.isLive;
  const delta = a.rating - b.rating;
  const rawP = 1 / (1 + Math.exp(-delta / 11));
  const effP = hasLive ? 0.5 + (rawP - 0.5) * 0.55 : rawP;
  const winProbA = clamp(Math.round(effP * 100), 1, 99);
  const winProbB = 100 - winProbA;

  let winnerId = a.id;
  if (a.rating !== b.rating) {
    winnerId = a.rating > b.rating ? a.id : b.id;
  } else {
    const vDiff = verdictRank(a.verdict, a.isLive) - verdictRank(b.verdict, b.isLive);
    if (vDiff !== 0) winnerId = vDiff > 0 ? a.id : b.id;
    else {
      const pDiff = probeRank(a.probePassed) - probeRank(b.probePassed);
      if (pDiff !== 0) winnerId = pDiff > 0 ? a.id : b.id;
      else if (a.unresolvedVulns !== b.unresolvedVulns) {
        winnerId = a.unresolvedVulns < b.unresolvedVulns ? a.id : b.id;
      } else if (a.confidence !== b.confidence) {
        winnerId = a.confidence > b.confidence ? a.id : b.id;
      } else if (a.seed !== b.seed) {
        winnerId = a.seed < b.seed ? a.id : b.id;
      } else {
        winnerId = a.id.localeCompare(b.id) <= 0 ? a.id : b.id;
      }
    }
  }

  const factors: ArenaMatchupFactor[] = [];
  if (delta !== 0) {
    factors.push({
      label: `Resilience ${delta > 0 ? "+" : ""}${delta}`,
      advantage: delta > 0 ? "a" : "b",
      detail: `${a.rating} vs ${b.rating}`,
    });
  } else {
    factors.push({
      label: "Resilience Even",
      advantage: "even",
      detail: `${a.rating} vs ${b.rating}`,
    });
  }

  const vDiff = verdictRank(a.verdict, a.isLive) - verdictRank(b.verdict, b.isLive);
  if (vDiff !== 0) {
    factors.push({
      label: "Verdict Edge",
      advantage: vDiff > 0 ? "a" : "b",
      detail: `${a.verdict} vs ${b.verdict}`,
    });
  }

  const pDiff = probeRank(a.probePassed) - probeRank(b.probePassed);
  if (pDiff !== 0) {
    const pStr = (p: boolean | null) => (p === true ? "PASS" : p === false ? "FAIL" : "NONE");
    factors.push({
      label: "Proof Probe",
      advantage: pDiff > 0 ? "a" : "b",
      detail: `${pStr(a.probePassed)} vs ${pStr(b.probePassed)}`,
    });
  }

  if (a.unresolvedVulns !== b.unresolvedVulns) {
    factors.push({
      label: "Open Vulns",
      advantage: a.unresolvedVulns < b.unresolvedVulns ? "a" : "b",
      detail: `${a.unresolvedVulns} vs ${b.unresolvedVulns}`,
    });
  }

  if (hasLive) {
    factors.push({
      label: "Live Uncertainty",
      advantage: "even",
      detail: "Damped 55% while in flight",
    });
  }

  return {
    winProbA,
    winProbB,
    winnerId,
    isBye: false,
    isProjected: hasLive,
    status: hasLive ? "live" : "resolved",
    ratingDelta: delta,
    factors,
  };
}

export function deriveLiveArenaRound(
  activeRun?: CelestiaRunRecord | null,
  celestiaEventLog?: readonly CelestiaEventLogItem[] | null
): ArenaLiveRoundState {
  if (!activeRun) {
    return {
      round: "idle",
      phaseLabel: "Idle",
      blueDone: false,
      redDone: false,
      hasProbe: false,
      blueText: "",
      redText: "",
      steps: [
        { id: "blue", label: "Blue Team", status: "pending" },
        { id: "red", label: "Red Team", status: "pending" },
        { id: "probe", label: "Probe", status: "pending" },
        { id: "judge", label: "Chief Judge", status: "pending" },
      ],
      roleFinishOrder: [],
      matchedEvents: [],
    };
  }

  const pd = isRecord(activeRun.partialData) ? activeRun.partialData : {};
  const req = isRecord(activeRun.requestPayload) ? activeRun.requestPayload : {};
  const matchedEvents = collectChronologicalArenaEvents(
    activeRun.runId,
    activeRun.startedAtMs,
    celestiaEventLog
  );

  let blueDone = Boolean(pd.blue_done);
  let redDone = Boolean(pd.red_done);
  let blueText = typeof pd.blue_defense === "string" ? pd.blue_defense : "";
  let redText = typeof pd.red_attack === "string" ? pd.red_attack : "";
  let hasProbe =
    Boolean(typeof req.test_code === "string" && req.test_code.trim()) ||
    Boolean(typeof pd.test_code === "string" && pd.test_code.trim()) ||
    pd.probe_passed !== undefined;

  const roleFinishOrder: Array<"blue" | "red"> = [];
  const pickRound = (cur: ArenaLiveRound, cand: ArenaLiveRound | null): ArenaLiveRound =>
    cand && ROUND_STAGE_RANK[cand] > ROUND_STAGE_RANK[cur] ? cand : cur;
  let maxRound: ArenaLiveRound = "idle";

  if (activeRun.phase === "completed") {
    maxRound = pickRound(maxRound, "completed");
  }

  for (const ev of matchedEvents) {
    const payload = isRecord(ev.payload) ? ev.payload : {};
    if (ev.topic === "arena.role.done") {
      const role = String(payload.role || "").trim().toLowerCase();
      const text = String(payload.summary || payload.text || "").trim();
      if (role === "blue") {
        blueDone = true;
        if (!blueText && text) blueText = text;
        if (!roleFinishOrder.includes("blue")) roleFinishOrder.push("blue");
      } else if (role === "red") {
        redDone = true;
        if (!redText && text) redText = text;
        if (!roleFinishOrder.includes("red")) roleFinishOrder.push("red");
      }
      maxRound = pickRound(maxRound, "blue_vs_red");
    } else if (ev.topic === "arena.round.update") {
      const parsed = parseRoundToken(payload.round ?? payload.phase);
      if (parsed === "probe") hasProbe = true;
      maxRound = pickRound(maxRound, parsed);
    } else if (ev.topic === "arena.finished") {
      maxRound = pickRound(maxRound, "completed");
    }
  }

  const pdRound = parseRoundToken(pd.round ?? pd.phase);
  if (pdRound === "probe") hasProbe = true;
  maxRound = pickRound(maxRound, pdRound);

  const detailStr = String(activeRun.statusDetail || "");
  const detailRound = parseRoundToken(detailStr);
  if (detailRound === "probe") hasProbe = true;
  maxRound = pickRound(maxRound, detailRound);

  const isRunning = !TERMINAL_RUN_PHASES.has(activeRun.phase);
  if (maxRound === "idle" || (maxRound === "blue_vs_red" && blueDone && redDone)) {
    if (blueDone && redDone) {
      maxRound = pickRound(maxRound, hasProbe ? "probe" : "judge");
    } else if (isRunning || blueDone || redDone) {
      maxRound = pickRound(maxRound, "blue_vs_red");
    }
  }

  let blueStatus: CelestiaRunStep["status"] = "pending";
  let redStatus: CelestiaRunStep["status"] = "pending";
  let probeStatus: CelestiaRunStep["status"] = "pending";
  let judgeStatus: CelestiaRunStep["status"] = "pending";

  const wasActive =
    isRunning ||
    activeRun.phase === "errored" ||
    activeRun.phase === "timed_out" ||
    activeRun.phase === "cancelled";

  if (maxRound === "completed") {
    blueStatus = "completed";
    redStatus = "completed";
    probeStatus = hasProbe ? "completed" : "skipped";
    judgeStatus = "completed";
  } else if (maxRound === "judge") {
    blueStatus = "completed";
    redStatus = "completed";
    probeStatus = hasProbe ? "completed" : "skipped";
    judgeStatus = "running";
  } else if (maxRound === "probe") {
    blueStatus = "completed";
    redStatus = "completed";
    probeStatus = "running";
    judgeStatus = "pending";
  } else {
    blueStatus = blueDone ? "completed" : wasActive ? "running" : "pending";
    redStatus = redDone ? "completed" : wasActive ? "running" : "pending";
    probeStatus = "pending";
    judgeStatus = "pending";
  }

  const finalizeStatus = (st: CelestiaRunStep["status"]): CelestiaRunStep["status"] => {
    if (st !== "running") return st;
    if (activeRun.phase === "errored" || activeRun.phase === "timed_out") return "failed";
    if (activeRun.phase === "cancelled") return "skipped";
    return st;
  };

  const steps: CelestiaRunStep[] = [
    { id: "blue", label: "Blue Team", status: finalizeStatus(blueStatus) },
    { id: "red", label: "Red Team", status: finalizeStatus(redStatus) },
    { id: "probe", label: "Probe", status: finalizeStatus(probeStatus) },
    { id: "judge", label: "Chief Judge", status: finalizeStatus(judgeStatus) },
  ];

  const phaseLabel =
    maxRound === "completed"
      ? "Completed"
      : maxRound === "judge"
      ? "Chief Judge"
      : maxRound === "probe"
      ? "Proof Probe"
      : maxRound === "blue_vs_red"
      ? "Blue vs Red"
      : "Idle";

  return {
    round: maxRound,
    phaseLabel,
    blueDone: maxRound === "completed" || maxRound === "judge" || maxRound === "probe" || blueDone,
    redDone: maxRound === "completed" || maxRound === "judge" || maxRound === "probe" || redDone,
    hasProbe,
    blueText,
    redText,
    steps,
    roleFinishOrder,
    matchedEvents,
  };
}

function buildSeedSlots(bracketSize: number): number[] {
  let slots = [1, 2];
  while (slots.length < bracketSize) {
    const nextSize = slots.length * 2;
    const expanded: number[] = [];
    for (const s of slots) {
      expanded.push(s, nextSize + 1 - s);
    }
    slots = expanded;
  }
  return slots;
}

function roundLabelFor(roundIndex: number, totalRounds: number): string {
  const remaining = totalRounds - roundIndex;
  if (totalRounds === 1) return "Title Duel";
  if (remaining === 1) return "Grand Final";
  if (remaining === 2) return "Semifinals";
  if (remaining === 3) return "Quarterfinals";
  return `Round ${roundIndex + 1}`;
}

export function getContenderAdvancementPath(
  bracket: ArenaDuelBracketModel,
  runId?: string | null
): ArenaContenderPath {
  const targetId = String(runId || "").trim();
  if (!targetId || !bracket.contendersById[targetId]) {
    return {
      runId: null,
      matchIds: [],
      edgeIds: [],
      roundsReached: 0,
      projectedChampion: false,
      eliminatedInMatchId: null,
      titleOddsPct: 0,
    };
  }

  const byId = new Map<string, ArenaBracketMatch>(bracket.matches.map((m) => [m.id, m]));
  const startMatch = bracket.matches.find(
    (m) =>
      m.roundIndex === 0 &&
      (m.contenderA?.id === targetId || m.contenderB?.id === targetId)
  );
  if (!startMatch) {
    return {
      runId: targetId,
      matchIds: [],
      edgeIds: [],
      roundsReached: 0,
      projectedChampion: false,
      eliminatedInMatchId: null,
      titleOddsPct: bracket.contendersById[targetId].titleOddsPct,
    };
  }

  const matchIds: string[] = [];
  const edgeIds: string[] = [];
  let eliminatedInMatchId: string | null = null;
  let cur: ArenaBracketMatch | undefined = startMatch;

  while (cur) {
    const isInMatch = cur.contenderA?.id === targetId || cur.contenderB?.id === targetId;
    if (!isInMatch) break;
    matchIds.push(cur.id);
    if (cur.winnerId !== targetId) {
      eliminatedInMatchId = cur.id;
      break;
    }
    if (!cur.nextMatchId) break;
    const edge = bracket.edges.find(
      (e) => e.fromMatchId === cur!.id && e.toMatchId === cur!.nextMatchId
    );
    if (edge) edgeIds.push(edge.id);
    cur = byId.get(cur.nextMatchId);
  }

  return {
    runId: targetId,
    matchIds,
    edgeIds,
    roundsReached: matchIds.length,
    projectedChampion: bracket.championId === targetId,
    eliminatedInMatchId,
    titleOddsPct: bracket.contendersById[targetId].titleOddsPct,
  };
}

export function buildArenaDuelBracket(input: ArenaDuelBracketInput = {}): ArenaDuelBracketModel {
  const kindFilter: ArenaBracketKindFilter = input.kindFilter ?? "all";
  const maxContenders = Math.max(2, Math.floor(input.maxContenders ?? 8));

  interface RawEntry {
    id: string;
    target: string;
    kind: "architecture" | "code" | "claim";
    verdict: string;
    confidence: number;
    probePassed: boolean | null;
    vulnerabilities: string[];
    hardeningPatches: string[];
    isLive: boolean;
    liveRound: ArenaLiveRound | null;
    blueDone: boolean;
    redDone: boolean;
    createdAtMs: number;
    durationMs: number;
    run: ArenaRunResult | null;
  }

  const seenIds = new Set<string>();
  const rawEntries: RawEntry[] = [];

  for (const run of input.arenaRuns || []) {
    const rid = String(run?.run_id || "").trim();
    if (!rid || seenIds.has(rid)) continue;
    seenIds.add(rid);
    rawEntries.push({
      id: rid,
      target: String(run.target || "Unnamed Target").trim(),
      kind: normKind(run.kind),
      verdict: normVerdict(run.verdict, false),
      confidence: clamp(Number(run.confidence ?? 50), 0, 100),
      probePassed:
        run.probe_passed === true ? true : run.probe_passed === false ? false : null,
      vulnerabilities: Array.isArray(run.vulnerabilities) ? run.vulnerabilities : [],
      hardeningPatches: Array.isArray(run.hardening_patches) ? run.hardening_patches : [],
      isLive: false,
      liveRound: null,
      blueDone: true,
      redDone: true,
      createdAtMs: toEpochMs(run.created_at, rawEntries.length + 1),
      durationMs: Math.max(0, Number(run.duration_ms ?? 0) || 0),
      run,
    });
  }

  let liveContenderId: string | null = null;
  if (isLiveArenaRun(input.activeRun) && !seenIds.has(input.activeRun.runId)) {
    const live = deriveLiveArenaRound(input.activeRun, input.celestiaEventLog);
    const req = isRecord(input.activeRun.requestPayload) ? input.activeRun.requestPayload : {};
    const pd = isRecord(input.activeRun.partialData) ? input.activeRun.partialData : {};
    const target = String(req.target || pd.target || input.activeRun.label || "Live Duel")
      .replace(/^Arena\s*[·-]\s*/i, "")
      .trim();
    liveContenderId = input.activeRun.runId;
    rawEntries.push({
      id: input.activeRun.runId,
      target: target || "Live Duel",
      kind: normKind(req.kind ?? pd.kind),
      verdict: "LIVE",
      confidence: live.blueDone && live.redDone ? 55 : 50,
      probePassed:
        pd.probe_passed === true ? true : pd.probe_passed === false ? false : null,
      vulnerabilities: [],
      hardeningPatches: [],
      isLive: true,
      liveRound: live.round,
      blueDone: live.blueDone,
      redDone: live.redDone,
      createdAtMs: toEpochMs(input.activeRun.startedAtMs, Date.now()),
      durationMs: Math.max(0, (input.activeRun.lastEventAtMs || input.activeRun.startedAtMs) - input.activeRun.startedAtMs),
      run: null,
    });
  }

  // Group by normalized target chronologically for iterationNumber & iterationDelta
  const byTarget = new Map<string, RawEntry[]>();
  for (const e of rawEntries) {
    const key = e.target.toLowerCase();
    const list = byTarget.get(key) || [];
    list.push(e);
    byTarget.set(key, list);
  }
  const iterationById = new Map<string, { num: number; prevRating: number | null }>();
  for (const list of byTarget.values()) {
    list.sort((a, b) => a.createdAtMs - b.createdAtMs || a.id.localeCompare(b.id));
    let prevRating: number | null = null;
    for (let i = 0; i < list.length; i += 1) {
      const entry = list[i];
      iterationById.set(entry.id, { num: i + 1, prevRating });
      const rInfo = computeContenderRating(
        {
          verdict: entry.verdict,
          confidence: entry.confidence,
          probe_passed: entry.probePassed,
          vulnerabilities: entry.vulnerabilities,
          hardening_patches: entry.hardeningPatches,
        },
        {
          isLive: entry.isLive,
          blueDone: entry.blueDone,
          redDone: entry.redDone,
        }
      );
      prevRating = rInfo.rating;
    }
  }

  const kindCounts: Record<ArenaBracketKindFilter, number> = {
    all: rawEntries.length,
    architecture: 0,
    code: 0,
    claim: 0,
  };
  for (const e of rawEntries) {
    kindCounts[e.kind] += 1;
  }

  const filtered =
    kindFilter === "all" ? [...rawEntries] : rawEntries.filter((e) => e.kind === kindFilter);

  const built: ArenaBracketContender[] = filtered.map((e) => {
    const iter = iterationById.get(e.id) || { num: 1, prevRating: null };
    const ratingInfo = computeContenderRating(
      {
        verdict: e.verdict,
        confidence: e.confidence,
        probe_passed: e.probePassed,
        vulnerabilities: e.vulnerabilities,
        hardening_patches: e.hardeningPatches,
      },
      {
        previousRating: iter.prevRating,
        isLive: e.isLive,
        blueDone: e.blueDone,
        redDone: e.redDone,
      }
    );
    return {
      id: e.id,
      runId: e.id,
      seed: 0,
      target: e.target,
      shortTarget: shortText(e.target, 24),
      kind: e.kind,
      verdict: e.verdict,
      confidence: e.confidence,
      rating: ratingInfo.rating,
      ratingInfo,
      probePassed: e.probePassed,
      vulnCount: ratingInfo.vulnCount,
      patchCount: ratingInfo.patchCount,
      unresolvedVulns: ratingInfo.unresolvedVulns,
      iterationNumber: iter.num,
      iterationDelta: ratingInfo.iterationDelta,
      titleOddsPct: 0,
      isLive: e.isLive,
      liveRound: e.liveRound,
      createdAtMs: e.createdAtMs,
      durationMs: e.durationMs,
      tone: verdictTone(e.verdict, e.isLive),
      run: e.run,
    };
  });

  const compareSeed = (a: ArenaBracketContender, b: ArenaBracketContender): number => {
    if (b.rating !== a.rating) return b.rating - a.rating;
    const vd = verdictRank(b.verdict, b.isLive) - verdictRank(a.verdict, a.isLive);
    if (vd !== 0) return vd;
    if (b.confidence !== a.confidence) return b.confidence - a.confidence;
    if (b.createdAtMs !== a.createdAtMs) return b.createdAtMs - a.createdAtMs;
    return a.id.localeCompare(b.id);
  };

  built.sort(compareSeed);

  // Cap contenders while keeping live contender and selectedRunId
  const keepIds = new Set<string>();
  if (liveContenderId && built.some((c) => c.id === liveContenderId)) keepIds.add(liveContenderId);
  if (input.selectedRunId && built.some((c) => c.id === input.selectedRunId)) {
    keepIds.add(input.selectedRunId);
  }
  const capped: ArenaBracketContender[] = [];
  for (const c of built) {
    if (capped.length < maxContenders || keepIds.has(c.id)) {
      capped.push(c);
    }
  }
  if (capped.length > maxContenders) {
    // Trim lowest-ranked non-pinned entries so length <= maxContenders
    for (let i = capped.length - 1; i >= 0 && capped.length > maxContenders; i -= 1) {
      if (!keepIds.has(capped[i].id)) capped.splice(i, 1);
    }
  }
  capped.sort(compareSeed);
  capped.forEach((c, idx) => {
    c.seed = idx + 1;
  });

  const contendersById: Record<string, ArenaBracketContender> = {};
  for (const c of capped) contendersById[c.id] = c;

  if (capped.length === 0) {
    return {
      kindFilter,
      kindCounts,
      contenders: [],
      contendersById,
      bracketSize: 0,
      rounds: [],
      matches: [],
      edges: [],
      championId: null,
      selectedRunId: null,
      selectedPath: {
        runId: null,
        matchIds: [],
        edgeIds: [],
        roundsReached: 0,
        projectedChampion: false,
        eliminatedInMatchId: null,
        titleOddsPct: 0,
      },
      svgWidth: 480,
      svgHeight: 140,
    };
  }

  const bracketSize =
    capped.length === 1 ? 2 : Math.pow(2, Math.ceil(Math.log2(capped.length)));
  const totalRounds = Math.round(Math.log2(bracketSize));
  const seedSlots = buildSeedSlots(bracketSize);

  // Build exact Title Odds via bottom-up tree DP over probability distributions
  type ProbDist = Map<string, number>;
  const combineDists = (left: ProbDist, right: ProbDist): ProbDist => {
    const out: ProbDist = new Map();
    if (left.size === 0 && right.size === 0) return out;
    if (left.size === 0) return new Map(right);
    if (right.size === 0) return new Map(left);
    for (const [idA, pA] of left.entries()) {
      for (const [idB, pB] of right.entries()) {
        const pairWeight = pA * pB;
        const pred = predictMatchupAdvancement(contendersById[idA], contendersById[idB]);
        const winA = pred.winProbA / 100;
        const winB = pred.winProbB / 100;
        out.set(idA, (out.get(idA) || 0) + pairWeight * winA);
        out.set(idB, (out.get(idB) || 0) + pairWeight * winB);
      }
    }
    return out;
  };

  let dpLayer: ProbDist[] = seedSlots.map((seed) => {
    const dist: ProbDist = new Map();
    const contender = capped[seed - 1];
    if (contender) dist.set(contender.id, 1);
    return dist;
  });
  while (dpLayer.length > 1) {
    const nextLayer: ProbDist[] = [];
    for (let i = 0; i < dpLayer.length; i += 2) {
      nextLayer.push(combineDists(dpLayer[i], dpLayer[i + 1]));
    }
    dpLayer = nextLayer;
  }
  const finalOdds = dpLayer[0] || new Map<string, number>();
  let sumOdds = 0;
  for (const c of capped) {
    const pct = round1((finalOdds.get(c.id) || 0) * 100);
    c.titleOddsPct = pct;
    sumOdds += pct;
  }
  if (capped.length > 0 && Math.abs(sumOdds - 100) > 0.01) {
    const drift = round1(100 - sumOdds);
    capped[0].titleOddsPct = round1(clamp(capped[0].titleOddsPct + drift, 0, 100));
  }

  // Build rounds, matches, coordinates, and orthogonal edges
  const rounds: ArenaBracketRound[] = [];
  const allMatches: ArenaBracketMatch[] = [];
  const allEdges: ArenaBracketEdge[] = [];
  const matchByRoundAndIdx = new Map<string, ArenaBracketMatch>();

  for (let r = 0; r < totalRounds; r += 1) {
    const count = bracketSize / Math.pow(2, r + 1);
    const label = roundLabelFor(r, totalRounds);
    const roundMatches: ArenaBracketMatch[] = [];

    for (let m = 0; m < count; m += 1) {
      let contenderA: ArenaBracketContender | null = null;
      let contenderB: ArenaBracketContender | null = null;
      if (r === 0) {
        const seedA = seedSlots[m * 2];
        const seedB = seedSlots[m * 2 + 1];
        contenderA = capped[seedA - 1] || null;
        contenderB = capped[seedB - 1] || null;
      } else {
        const childTop = matchByRoundAndIdx.get(`${r - 1}_${m * 2}`);
        const childBot = matchByRoundAndIdx.get(`${r - 1}_${m * 2 + 1}`);
        contenderA = childTop?.winnerId ? contendersById[childTop.winnerId] || null : null;
        contenderB = childBot?.winnerId ? contendersById[childBot.winnerId] || null : null;
      }

      const prediction = predictMatchupAdvancement(contenderA, contenderB);
      const x = BRACKET_PAD_X + r * (BRACKET_MATCH_WIDTH + BRACKET_COL_GAP);
      let y = BRACKET_PAD_Y + m * (BRACKET_MATCH_HEIGHT + BRACKET_ROW_GAP);
      if (r > 0) {
        const childTop = matchByRoundAndIdx.get(`${r - 1}_${m * 2}`)!;
        const childBot = matchByRoundAndIdx.get(`${r - 1}_${m * 2 + 1}`)!;
        y = Math.round((childTop.y + childBot.y) / 2);
      }

      const matchId = `r${r}_m${m}`;
      const nextMatchId = r < totalRounds - 1 ? `r${r + 1}_m${Math.floor(m / 2)}` : null;
      const nextSlot: "a" | "b" | null = r < totalRounds - 1 ? (m % 2 === 0 ? "a" : "b") : null;

      const match: ArenaBracketMatch = {
        id: matchId,
        roundIndex: r,
        matchIndex: m,
        roundLabel: label,
        contenderA,
        contenderB,
        prediction,
        winnerId: prediction.winnerId,
        nextMatchId,
        nextSlot,
        x,
        y,
        width: BRACKET_MATCH_WIDTH,
        height: BRACKET_MATCH_HEIGHT,
        onSelectedPath: false,
      };
      roundMatches.push(match);
      allMatches.push(match);
      matchByRoundAndIdx.set(`${r}_${m}`, match);
    }

    rounds.push({ index: r, label, matches: roundMatches });
  }

  for (const m of allMatches) {
    if (!m.nextMatchId) continue;
    const parent = allMatches.find((x) => x.id === m.nextMatchId);
    if (!parent) continue;
    const x1 = m.x + m.width;
    const y1 = Math.round(m.y + m.height / 2);
    const x2 = parent.x;
    const y2 = Math.round(parent.y + parent.height / 2);
    const midX = Math.round((x1 + x2) / 2);
    const pathD = `M ${x1} ${y1} H ${midX} V ${y2} H ${x2}`;
    allEdges.push({
      id: `${m.id}__${parent.id}`,
      fromMatchId: m.id,
      toMatchId: parent.id,
      contenderId: m.winnerId,
      pathD,
      dashed: m.prediction.isProjected || m.prediction.status === "live",
      onSelectedPath: false,
      x1,
      y1,
      x2,
      y2,
    });
  }

  const finalMatch = allMatches[allMatches.length - 1];
  const championId = finalMatch?.winnerId || null;

  const r0Matches = rounds[0]?.matches.length ?? 1;
  const svgWidth =
    BRACKET_PAD_X * 2 + totalRounds * BRACKET_MATCH_WIDTH + Math.max(0, totalRounds - 1) * BRACKET_COL_GAP;
  const svgHeight =
    BRACKET_PAD_Y + r0Matches * BRACKET_MATCH_HEIGHT + Math.max(0, r0Matches - 1) * BRACKET_ROW_GAP + 20;

  const effectiveSelectedRunId =
    input.selectedRunId && contendersById[input.selectedRunId]
      ? input.selectedRunId
      : liveContenderId && contendersById[liveContenderId]
      ? liveContenderId
      : capped[0].id;

  const model: ArenaDuelBracketModel = {
    kindFilter,
    kindCounts,
    contenders: capped,
    contendersById,
    bracketSize,
    rounds,
    matches: allMatches,
    edges: allEdges,
    championId,
    selectedRunId: effectiveSelectedRunId,
    selectedPath: {
      runId: null,
      matchIds: [],
      edgeIds: [],
      roundsReached: 0,
      projectedChampion: false,
      eliminatedInMatchId: null,
      titleOddsPct: 0,
    },
    svgWidth,
    svgHeight,
  };

  const selectedPath = getContenderAdvancementPath(model, effectiveSelectedRunId);
  model.selectedPath = selectedPath;
  const pathMatchSet = new Set(selectedPath.matchIds);
  const pathEdgeSet = new Set(selectedPath.edgeIds);
  for (const m of model.matches) m.onSelectedPath = pathMatchSet.has(m.id);
  for (const e of model.edges) e.onSelectedPath = pathEdgeSet.has(e.id);

  return model;
}

function extractTextFromField(
  primary?: string,
  secondary?: string,
  fallback?: Record<string, unknown> | string
): string {
  if (primary && primary.trim()) return primary.trim();
  if (secondary && secondary.trim()) return secondary.trim();
  if (typeof fallback === "string" && fallback.trim()) return fallback.trim();
  if (isRecord(fallback)) {
    const pick =
      fallback.summary ?? fallback.defense ?? fallback.attack ?? fallback.text ?? fallback.analysis ?? fallback.argument;
    if (typeof pick === "string" && pick.trim()) return pick.trim();
    const parts: string[] = [];
    for (const [k, v] of Object.entries(fallback)) {
      if (v === null || v === undefined || v === "") continue;
      if (Array.isArray(v)) {
        parts.push(`${k.replace(/_/g, " ")}: ${v.map((x) => String(x)).join("; ")}`);
      } else if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
        parts.push(`${k.replace(/_/g, " ")}: ${String(v)}`);
      }
    }
    return parts.join("\n");
  }
  return "";
}

function splitIntoClauses(rawText: string, maxItems = 3): string[] {
  const clean = String(rawText || "").replace(/\r\n/g, "\n").trim();
  if (!clean) return [];
  const lineParts = clean
    .split(/\n+/)
    .map((line) => line.replace(/^\s*(?:[-*•]|\d+[.)]|#{1,4})\s+/, "").trim())
    .filter((line) => line.length >= 6);
  if (lineParts.length >= 2) {
    return lineParts.slice(0, maxItems);
  }
  const sentences = clean
    .replace(/\n+/g, " ")
    .split(/(?<=[.!?])\s+/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 6);
  if (sentences.length > 0) {
    return sentences.slice(0, maxItems);
  }
  return [clean];
}

function redAttackImpact(clause: string): number {
  const low = clause.toLowerCase();
  if (/critical|injection|race|deadlock|overflow|crash|bypass|corrupt|leak|fail|broken/.test(low)) {
    return -10;
  }
  if (/risk|edge|skew|timeout|cliff|stale|weak|missing|vulnerab|drift/.test(low)) {
    return -8;
  }
  return -6;
}

function blueDefenseImpact(clause: string): number {
  const low = clause.toLowerCase();
  if (/invariant|atomic|bound|lock|monotonic|guarante|verified|proof|isolate|safe/.test(low)) {
    return 7;
  }
  return 5;
}

export function buildArenaBattleLog(input: ArenaBattleLogInput = {}): ArenaBattleLogModel {
  const arena = input.arena ?? null;
  const activeRun = input.activeRun ?? null;
  const isLive = isLiveArenaRun(activeRun) && (!arena || arena.run_id === activeRun.runId);
  const runId = isLive && activeRun ? activeRun.runId : arena?.run_id ?? activeRun?.runId ?? null;

  const emptyCounts: Record<ArenaBattleActorFilter, number> = {
    all: 0,
    blue: 0,
    red: 0,
    probe: 0,
    judge: 0,
  };

  if (!arena && !activeRun) {
    return {
      runId: null,
      isLive: false,
      turns: [],
      actorCounts: emptyCounts,
      momentumSeries: [50],
      finalMomentum: 50,
      momentumLeader: "even",
      sparklineWidth: ARENA_SPARKLINE_WIDTH,
      sparklineHeight: ARENA_SPARKLINE_HEIGHT,
      sparklinePoints: [],
      sparklinePolyline: "",
    };
  }

  const liveState = isLive && activeRun ? deriveLiveArenaRound(activeRun, input.celestiaEventLog) : null;
  const matchedEvents =
    liveState?.matchedEvents ??
    (runId
      ? collectChronologicalArenaEvents(
          runId,
          activeRun?.startedAtMs ?? null,
          input.celestiaEventLog
        )
      : []);

  const pd = isLive && activeRun && isRecord(activeRun.partialData) ? activeRun.partialData : {};
  const req = isLive && activeRun && isRecord(activeRun.requestPayload) ? activeRun.requestPayload : {};
  const target = String(
    isLive ? req.target || pd.target || arena?.target || activeRun?.label || "Arena Target" : arena?.target || "Arena Target"
  )
    .replace(/^Arena\s*[·-]\s*/i, "")
    .trim();
  const kind = normKind(isLive ? req.kind ?? pd.kind ?? arena?.kind : arena?.kind);

  const turns: ArenaBattleTurn[] = [];
  let momentum = 50;
  const t0 =
    matchedEvents.length > 0 && Number.isFinite(matchedEvents[0].ts)
      ? matchedEvents[0].ts
      : isLive && activeRun
      ? activeRun.startedAtMs
      : 0;
  const totalDuration = Math.max(
    1800,
    isLive && activeRun
      ? Math.max(1800, (activeRun.lastEventAtMs || activeRun.startedAtMs) - activeRun.startedAtMs)
      : Number(arena?.duration_ms ?? 0) || 4800
  );

  const pushTurn = (entry: Omit<ArenaBattleTurn, "id" | "index" | "momentumAfter" | "momentumDelta" | "offsetLabel"> & { rawDelta?: number; targetMomentum?: number }) => {
    const prev = momentum;
    const next =
      typeof entry.targetMomentum === "number"
        ? Math.round(clamp(entry.targetMomentum, 0, 100))
        : Math.round(clamp(prev + (entry.rawDelta ?? 0), 0, 100));
    momentum = next;
    const index = turns.length;
    turns.push({
      id: `${runId || "arena"}_t${index}`,
      index,
      actor: entry.actor,
      actorLabel: entry.actorLabel,
      kind: entry.kind,
      phaseLabel: entry.phaseLabel,
      title: entry.title,
      body: entry.body,
      badge: entry.badge,
      tone: entry.tone,
      momentumAfter: next,
      momentumDelta: next - prev,
      offsetMs: Math.max(0, Math.round(entry.offsetMs)),
      offsetLabel: formatOffset(entry.offsetMs),
      isLive: entry.isLive,
      patchText: entry.patchText,
      vulnerabilityText: entry.vulnerabilityText,
    });
  };

  // 1. Opening Dispatch
  pushTurn({
    actor: "system",
    actorLabel: "ARENA",
    kind: "dispatch",
    phaseLabel: "Dispatch",
    title: `Opening Duel · ${kind.toUpperCase()}`,
    body: `Blue-Team Advocate and Red-Team Stress-Tester dispatched on "${target}".`,
    badge: isLive ? "LIVE" : "OPEN",
    tone: "cyan",
    rawDelta: 0,
    offsetMs: 0,
    isLive: false,
  });

  // 2. Blue & Red team clauses (interleaved)
  const blueRaw = isLive
    ? liveState?.blueText || (typeof pd.blue_defense === "string" ? pd.blue_defense : "")
    : extractTextFromField(arena?.blue_defense, arena?.blue_summary, arena?.blue_team);
  const redRaw = isLive
    ? liveState?.redText || (typeof pd.red_attack === "string" ? pd.red_attack : "")
    : extractTextFromField(arena?.red_attack, arena?.red_summary, arena?.red_team);

  const blueClauses = splitIntoClauses(blueRaw, 3);
  const redClauses = splitIntoClauses(redRaw, 3);
  const roleOrder = liveState?.roleFinishOrder || [];
  const redFirst = roleOrder.length > 0 && roleOrder[0] === "red";
  const maxClauses = Math.max(blueClauses.length, redClauses.length);

  const findRoleTs = (role: "blue" | "red"): number | null => {
    const ev = matchedEvents.find(
      (e) =>
        e.topic === "arena.role.done" &&
        isRecord(e.payload) &&
        String(e.payload.role || "").toLowerCase() === role
    );
    return ev && t0 > 0 ? Math.max(0, ev.ts - t0) : null;
  };

  const blueTs = findRoleTs("blue");
  const redTs = findRoleTs("red");

  for (let i = 0; i < maxClauses; i += 1) {
    const emitBlue = () => {
      if (i < blueClauses.length) {
        const clause = blueClauses[i];
        pushTurn({
          actor: "blue",
          actorLabel: "BLUE TEAM",
          kind: "blue_defense",
          phaseLabel: "Defense",
          title: `Invariant Defense #${i + 1}`,
          body: clause,
          badge: "DEFEND",
          tone: "cyan",
          rawDelta: blueDefenseImpact(clause),
          offsetMs: blueTs !== null ? blueTs + i * 250 : Math.round(((i + 0.5) / Math.max(1, maxClauses + 2)) * totalDuration),
          isLive: false,
        });
      }
    };
    const emitRed = () => {
      if (i < redClauses.length) {
        const clause = redClauses[i];
        pushTurn({
          actor: "red",
          actorLabel: "RED TEAM",
          kind: "red_attack",
          phaseLabel: "Attack",
          title: `Adversarial Vector #${i + 1}`,
          body: clause,
          badge: "STRIKE",
          tone: "err",
          rawDelta: redAttackImpact(clause),
          offsetMs: redTs !== null ? redTs + i * 250 : Math.round(((i + 0.8) / Math.max(1, maxClauses + 2)) * totalDuration),
          isLive: false,
        });
      }
    };
    if (redFirst) {
      emitRed();
      emitBlue();
    } else {
      emitBlue();
      emitRed();
    }
  }

  // Live in-flight active turns if teams are still computing
  if (isLive && liveState) {
    if (!liveState.blueDone) {
      pushTurn({
        actor: "blue",
        actorLabel: "BLUE TEAM",
        kind: "blue_defense",
        phaseLabel: "Defense",
        title: "Blue-Team Advocate Synthesizing…",
        body: "Formulating invariants and reliability guarantees in parallel.",
        badge: "ACTIVE",
        tone: "cyan",
        rawDelta: 0,
        offsetMs: Math.round(totalDuration * 0.35),
        isLive: true,
      });
    }
    if (!liveState.redDone) {
      pushTurn({
        actor: "red",
        actorLabel: "RED TEAM",
        kind: "red_attack",
        phaseLabel: "Attack",
        title: "Red-Team Stress-Tester Probing…",
        body: "Searching for race conditions, failure cliffs, and broken assumptions.",
        badge: "ACTIVE",
        tone: "err",
        rawDelta: 0,
        offsetMs: Math.round(totalDuration * 0.4),
        isLive: true,
      });
    }
  }

  // 3. Proof Probe turn
  const probePassed = isLive
    ? pd.probe_passed === true
      ? true
      : pd.probe_passed === false
      ? false
      : null
    : arena?.probe_passed === true
    ? true
    : arena?.probe_passed === false
    ? false
    : null;
  const probeOutput = String(isLive ? pd.probe_output || "" : arena?.probe_output || "").trim();
  const probeEv = matchedEvents.find(
    (e) =>
      e.topic === "arena.round.update" &&
      isRecord(e.payload) &&
      parseRoundToken(e.payload.round ?? e.payload.phase) === "probe"
  );
  const probeOffset =
    probeEv && t0 > 0 ? Math.max(0, probeEv.ts - t0) : Math.round(totalDuration * 0.62);

  if (probePassed !== null || probeOutput) {
    pushTurn({
      actor: "probe",
      actorLabel: "PROBE",
      kind: "probe",
      phaseLabel: "Proof Probe",
      title:
        probePassed === true
          ? "Proof Probe Passed (+Calibration)"
          : probePassed === false
          ? "Proof Probe Failed (Penalty)"
          : "Proof Probe Executed",
      body: probeOutput ? shortText(probeOutput, 220) : probePassed ? "Executable assertions passed." : "Executable assertions failed.",
      badge: probePassed === true ? "PASSED" : probePassed === false ? "FAILED" : "RUN",
      tone: probePassed === true ? "ok" : probePassed === false ? "err" : "gold",
      rawDelta: probePassed === true ? 18 : probePassed === false ? -24 : 0,
      offsetMs: probeOffset,
      isLive: false,
    });
  } else if (isLive && liveState?.round === "probe") {
    pushTurn({
      actor: "probe",
      actorLabel: "PROBE",
      kind: "probe",
      phaseLabel: "Proof Probe",
      title: "Executing Sandboxed Python Probe…",
      body: "Running automated assertion suite to calibrate Chief Judge verdict.",
      badge: "RUNNING",
      tone: "gold",
      rawDelta: 0,
      offsetMs: probeOffset,
      isLive: true,
    });
  }

  // 4. Paired Vulnerability Strike -> Hardening Counter-Patch exchanges
  if (!isLive && arena) {
    const vulns = Array.isArray(arena.vulnerabilities) ? arena.vulnerabilities : [];
    const patches = Array.isArray(arena.hardening_patches) ? arena.hardening_patches : [];
    const pairCount = Math.max(vulns.length, patches.length);
    for (let i = 0; i < pairCount; i += 1) {
      const vuln = String(vulns[i] || "").trim();
      const patch = String(patches[i] || "").trim();
      const baseOff = Math.round(totalDuration * (0.68 + ((i + 0.5) / Math.max(1, pairCount)) * 0.22));
      if (vuln) {
        pushTurn({
          actor: "red",
          actorLabel: "RED TEAM",
          kind: "vulnerability",
          phaseLabel: "Exchange",
          title: `Vulnerability Strike #${String(i + 1).padStart(2, "0")}`,
          body: vuln,
          badge: `VULN #${String(i + 1).padStart(2, "0")}`,
          tone: "err",
          rawDelta: -7,
          offsetMs: baseOff,
          isLive: false,
          vulnerabilityText: vuln,
        });
      }
      if (patch) {
        pushTurn({
          actor: "blue",
          actorLabel: "BLUE TEAM",
          kind: "counter_patch",
          phaseLabel: "Exchange",
          title: `Hardening Counter-Patch #${String(i + 1).padStart(2, "0")}`,
          body: patch,
          badge: `PATCH #${String(i + 1).padStart(2, "0")}`,
          tone: "ok",
          rawDelta: 6,
          offsetMs: baseOff + 180,
          isLive: false,
          patchText: patch,
          vulnerabilityText: vuln || undefined,
        });
      }
    }
  }

  // 5. Chief Judge final ruling
  const judgeEv = matchedEvents.find(
    (e) =>
      e.topic === "arena.round.update" &&
      isRecord(e.payload) &&
      parseRoundToken(e.payload.round ?? e.payload.phase) === "judge"
  );
  const judgeOffset =
    judgeEv && t0 > 0 ? Math.max(0, judgeEv.ts - t0) : totalDuration;

  if (isLive && liveState) {
    if (liveState.round === "judge") {
      pushTurn({
        actor: "judge",
        actorLabel: "JUDGE",
        kind: "verdict",
        phaseLabel: "Calibration",
        title: "Chief Judge Deliberating Verdict…",
        body: "Weighing Blue defenses, Red vectors, and Proof Probe outcome for calibrated ruling.",
        badge: "JUDGING",
        tone: "gold",
        rawDelta: 0,
        offsetMs: judgeOffset,
        isLive: true,
      });
    }
  } else if (arena) {
    const verdict = normVerdict(arena.verdict, false);
    const conf = clamp(Number(arena.confidence ?? 50), 0, 100);
    const targetMomentum =
      verdict === "HARDENED"
        ? 60 + (conf / 100) * 36
        : verdict === "VULNERABLE"
        ? 6 + (conf / 100) * 34
        : 36 + (conf / 100) * 30;
    const summaryText = arena.summary_md
      ? shortText(arena.summary_md.replace(/[#*_`>]+/g, ""), 220)
      : `Issued calibrated ${verdict} ruling at ${Math.round(conf)}% confidence.`;
    pushTurn({
      actor: "judge",
      actorLabel: "JUDGE",
      kind: "verdict",
      phaseLabel: "Verdict",
      title: `Chief Judge Ruling · ${verdict} (${Math.round(conf)}%)`,
      body: summaryText,
      badge: verdict,
      tone: verdictTone(verdict, false),
      targetMomentum,
      offsetMs: judgeOffset,
      isLive: false,
    });
  }

  const actorCounts: Record<ArenaBattleActorFilter, number> = {
    all: turns.length,
    blue: 0,
    red: 0,
    probe: 0,
    judge: 0,
  };
  for (const t of turns) {
    if (t.actor === "blue" || t.actor === "red" || t.actor === "probe" || t.actor === "judge") {
      actorCounts[t.actor] += 1;
    }
  }

  const momentumSeries = turns.map((t) => t.momentumAfter);
  const finalMomentum = momentumSeries.length > 0 ? momentumSeries[momentumSeries.length - 1] : 50;
  const momentumLeader: "blue" | "red" | "even" =
    finalMomentum >= 53 ? "blue" : finalMomentum <= 47 ? "red" : "even";

  const padX = 8;
  const padY = 6;
  const plotW = ARENA_SPARKLINE_WIDTH - padX * 2;
  const plotH = ARENA_SPARKLINE_HEIGHT - padY * 2;
  const sparklinePoints = turns.map((t, idx) => {
    const frac = turns.length <= 1 ? 0.5 : idx / (turns.length - 1);
    const x = round1(padX + frac * plotW);
    const y = round1(padY + (1 - clamp(t.momentumAfter, 0, 100) / 100) * plotH);
    return { x, y, value: t.momentumAfter, turnIndex: idx };
  });
  const sparklinePolyline = sparklinePoints.map((p) => `${p.x},${p.y}`).join(" ");

  return {
    runId,
    isLive,
    turns,
    actorCounts,
    momentumSeries,
    finalMomentum,
    momentumLeader,
    sparklineWidth: ARENA_SPARKLINE_WIDTH,
    sparklineHeight: ARENA_SPARKLINE_HEIGHT,
    sparklinePoints,
    sparklinePolyline,
  };
}

export function filterBattleLogTurns(
  turns: readonly ArenaBattleTurn[],
  actorFilter: ArenaBattleActorFilter
): ArenaBattleTurn[] {
  if (actorFilter === "all") return [...turns];
  return turns.filter((t) => t.actor === actorFilter);
}
