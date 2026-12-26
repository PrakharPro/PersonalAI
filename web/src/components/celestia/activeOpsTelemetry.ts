import type {
  ArenaRunResult,
  CelestiaEventLogItem,
  CelestiaRunKind,
  CelestiaRunPhase,
  CelestiaRunRecord,
  CelestiaTab,
  CelestiaTreeRun,
  CelestiaWaitTier,
  LiveConclaveState,
  MeetingRecord,
  OuroborosOverview,
  ParliamentBill,
  ShadesStatusResponse,
} from "../../types";
import type { CelestiaTone } from "./CelestiaPrimitives";

export type ActiveOpCategory =
  | "conclave"
  | "parliament"
  | "arena"
  | "ouroboros"
  | "decree"
  | "tot"
  | "chamber"
  | "evolver"
  | "oversight"
  | "other";

export interface ActiveOpItem {
  id: string;
  source: "run" | "parliament";
  runId?: string;
  billId?: string;
  meetingId?: string;
  entityId?: string;
  category: ActiveOpCategory;
  categoryLabel: string;
  statusLabel: string;
  statusTone: CelestiaTone;
  label: string;
  detail: string;
  isActive: boolean;
  isError: boolean;
  isWarning: boolean;
  waitTier: CelestiaWaitTier;
  targetTab: CelestiaTab;
  startedAtMs: number | null;
  progressPct: number | null;
  run?: CelestiaRunRecord;
  bill?: ParliamentBill;
}

export interface OpTelemetryMetric {
  id: string;
  label: string;
  value: string;
  sublabel?: string;
  tone?: CelestiaTone;
}

export interface OpTelemetryStep {
  id: string;
  label: string;
  status: string;
  detail?: string;
  durationMs?: number;
}

export interface OpTelemetryTrace {
  id: string;
  toolName: string;
  status: string;
  summary: string;
  durationMs?: number;
}

export interface OpTelemetryEvent {
  id: string;
  ts: number;
  topic: string;
  summary: string;
}

export interface OpTelemetryCardModel {
  opId: string;
  source: "run" | "parliament";
  title: string;
  subtitle: string;
  category: ActiveOpCategory;
  categoryLabel: string;
  statusLabel: string;
  statusTone: CelestiaTone;
  entityId?: string;
  targetTab: CelestiaTab;
  meetingId?: string;
  runId?: string;
  billId?: string;
  isActive: boolean;
  isError: boolean;
  isWarning: boolean;
  waitTier: CelestiaWaitTier;
  elapsedMs: number;
  silenceMs: number;
  progressPct: number | null;
  metrics: OpTelemetryMetric[];
  steps: OpTelemetryStep[];
  recentTraces: OpTelemetryTrace[];
  recentEvents: OpTelemetryEvent[];
  streamPreview: string;
  endpointHint: string;
  error?: string;
  cancellable: boolean;
}

export interface BuildActiveOpsInput {
  celestiaRuns?: Record<string, CelestiaRunRecord> | null;
  celestiaRunOrder?: readonly string[] | null;
  shadesStatus?: ShadesStatusResponse | null;
  nowMs?: number;
}

export interface BuildOpTelemetryCardInput {
  opId: string;
  celestiaRuns?: Record<string, CelestiaRunRecord> | null;
  shadesStatus?: ShadesStatusResponse | null;
  liveConclaves?: Record<string, LiveConclaveState> | null;
  meetingsCache?: readonly MeetingRecord[] | null;
  activeArena?: ArenaRunResult | null;
  arenaRuns?: readonly ArenaRunResult[] | null;
  ouroborosOverview?: OuroborosOverview | null;
  activeTree?: CelestiaTreeRun | null;
  celestiaEventLog?: readonly CelestiaEventLogItem[] | null;
  nowMs?: number;
}

const TERMINAL_PHASES = new Set<CelestiaRunPhase>(["completed", "cancelled", "errored", "timed_out"]);
const ACTIVE_BILL_STATUSES = new Set<string>(["voting", "awaiting_throne_stamp"]);

const PHASE_BADGE_LABELS: Record<CelestiaRunPhase, string> = {
  queued: "QUEUED",
  connecting: "CONNECTING",
  thinking: "THINKING",
  tool_activity: "TOOL EXEC",
  shade_stage: "SHADE STAGE",
  meeting_round: "DELIBERATING",
  tree_phase: "BRANCH SEARCH",
  arena_round: "ARENA PROBE",
  cycle_phase: "METABOLISM",
  streaming: "STREAMING",
  completed: "COMPLETED",
  cancelled: "CANCELLED",
  errored: "ERROR",
  timed_out: "TIMED OUT",
};

const isRec = (v: unknown): v is Record<string, unknown> =>
  Boolean(v && typeof v === "object" && !Array.isArray(v));

const numOrNull = (v: unknown): number | null => {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim() !== "") {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  return null;
};

const clipText = (raw: string, maxLen = 600): string => {
  const clean = raw.replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, maxLen - 1)}…`;
};

const computeWaitTier = (elapsedMs: number, silenceMs: number, isActive: boolean): CelestiaWaitTier => {
  if (!isActive) return "active";
  if (silenceMs >= 90_000) return "unresponsive";
  if (silenceMs >= 12_000) return "extended_wait";
  if (elapsedMs >= 3_000) return "deep_compute";
  return "active";
};

const computeProgressPct = (run: CelestiaRunRecord): number | null => {
  const steps = run.steps || [];
  if (steps.length === 0) return null;
  const completed = steps.filter((st) => st.status === "completed" || st.status === "skipped").length;
  return Math.max(0, Math.min(100, Math.round((completed / steps.length) * 100)));
};

const resolveRunTone = (
  category: ActiveOpCategory,
  phase: CelestiaRunPhase,
  waitTier: CelestiaWaitTier
): CelestiaTone => {
  if (phase === "completed") return "ok";
  if (phase === "errored" || phase === "timed_out") return "err";
  if (phase === "cancelled") return "neutral";
  if (waitTier === "unresponsive") return "err";
  if (waitTier === "extended_wait") return "warn";
  switch (category) {
    case "conclave":
    case "parliament":
    case "decree":
      return "gold";
    case "ouroboros":
      return "autonomy";
    case "tot":
      return "iris";
    case "arena":
    case "chamber":
      return "cyan";
    case "evolver":
      return "ok";
    case "oversight":
      return "warn";
    default:
      return "cyan";
  }
};

const resolveRunStatusLabel = (
  phase: CelestiaRunPhase,
  waitTier: CelestiaWaitTier,
  isActive: boolean
): string => {
  if (!isActive) return PHASE_BADGE_LABELS[phase] || String(phase).toUpperCase();
  if (waitTier === "unresponsive") return "UNRESPONSIVE";
  if (waitTier === "extended_wait") return "EXTENDED WAIT";
  return PHASE_BADGE_LABELS[phase] || String(phase).toUpperCase();
};

export function formatTelemetryDuration(ms: number): string {
  const safe = Math.max(0, Number.isFinite(ms) ? ms : 0);
  const totalSec = safe / 1000;
  if (totalSec < 60) {
    const secs = Math.floor(totalSec);
    const tenths = Math.floor((safe % 1000) / 100);
    return `00:${String(secs).padStart(2, "0")}.${tenths}`;
  }
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function formatTelemetryAge(ms: number): string {
  const safe = Math.max(0, Number.isFinite(ms) ? ms : 0);
  if (safe < 1_000) return "live";
  const totalSec = safe / 1_000;
  if (totalSec < 60) return `${totalSec.toFixed(1)}s ago`;
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  return `${mins}m ${String(secs).padStart(2, "0")}s ago`;
}

export function classifyRunCategory(
  kind: CelestiaRunKind | string
): { category: ActiveOpCategory; label: string; tab: CelestiaTab } {
  switch (kind) {
    case "conclave":
    case "audience":
    case "conclave_action":
      return { category: "conclave", label: "CONCLAVE", tab: "conclaves" };
    case "arena":
      return { category: "arena", label: "ARENA", tab: "arena" };
    case "ouroboros":
    case "immune":
    case "sentinel":
      return { category: "ouroboros", label: "OUROBOROS", tab: "ouroboros" };
    case "decree":
    case "trial":
      return { category: "decree", label: "DECREE", tab: "throne" };
    case "tot":
      return { category: "tot", label: "TREE", tab: "tot" };
    case "chamber":
      return { category: "chamber", label: "CHAMBER", tab: "throne" };
    case "evolver":
      return { category: "evolver", label: "EVOLVER", tab: "evolver" };
    case "oversight":
    case "pulse":
      return { category: "oversight", label: "OVERSIGHT", tab: "throne" };
    default:
      return { category: "other", label: "OP", tab: "throne" };
  }
}

function buildParliamentOpItem(bill: ParliamentBill): ActiveOpItem {
  const eligibleShades = bill.eligible_shades || [];
  const eligibleCount = bill.tally?.eligible_voters || eligibleShades.length || 0;
  const ayeCount = bill.tally?.aye_count ?? 0;
  const nayCount = bill.tally?.nay_count ?? 0;
  const castCount = Math.max(ayeCount + nayCount, Object.keys(bill.votes || {}).length);
  const isStampWait = bill.status === "awaiting_throne_stamp";
  const parsedTs = bill.ts_updated || bill.ts_created ? Date.parse(bill.ts_updated || bill.ts_created) : NaN;

  return {
    id: `parliament:${bill.id}`,
    source: "parliament",
    billId: bill.id,
    entityId: bill.sponsor_id || "heavenly_principles",
    category: "parliament",
    categoryLabel: "PARLIAMENT",
    statusLabel: isStampWait ? "AWAITING STAMP" : "VOTING",
    statusTone: isStampWait ? "warn" : "gold",
    label: bill.title || bill.id,
    detail: `${ayeCount} Aye · ${nayCount} Nay (${castCount}/${eligibleCount})`,
    isActive: true,
    isError: false,
    isWarning: isStampWait,
    waitTier: "active",
    targetTab: "parliament",
    startedAtMs: Number.isFinite(parsedTs) ? parsedTs : null,
    progressPct: eligibleCount > 0 ? Math.min(100, Math.round((castCount / eligibleCount) * 100)) : null,
    bill,
  };
}

export function buildActiveOpsItems(input: BuildActiveOpsInput): ActiveOpItem[] {
  const runs = input.celestiaRuns || {};
  const order = input.celestiaRunOrder || Object.keys(runs);
  const activeRunItems: ActiveOpItem[] = [];
  const errorRunItems: ActiveOpItem[] = [];
  const seenRunIds = new Set<string>();

  for (const runId of order) {
    if (seenRunIds.has(runId)) continue;
    const run = runs[runId];
    if (!run) continue;
    seenRunIds.add(runId);

    const isActive = !TERMINAL_PHASES.has(run.phase);
    const isError = run.phase === "errored" || run.phase === "timed_out";
    if (!isActive && !isError) continue;

    const refNow =
      typeof input.nowMs === "number" && Number.isFinite(input.nowMs)
        ? input.nowMs
        : Math.max(run.lastEventAtMs || 0, run.startedAtMs || 0);
    const endRef = isActive ? Math.max(refNow, run.startedAtMs) : (run.finishedAtMs ?? run.lastEventAtMs ?? run.startedAtMs);
    const elapsedMs = Math.max(0, endRef - run.startedAtMs);
    const silenceMs = isActive ? Math.max(0, refNow - Math.max(run.lastEventAtMs || 0, run.startedAtMs || 0)) : 0;
    const waitTier = computeWaitTier(elapsedMs, silenceMs, isActive);
    const isWarning = isActive && (waitTier === "extended_wait" || waitTier === "unresponsive");
    const { category, label: categoryLabel, tab: targetTab } = classifyRunCategory(run.kind);

    const item: ActiveOpItem = {
      id: run.runId,
      source: "run",
      runId: run.runId,
      meetingId: run.meetingId,
      entityId: run.entityId,
      category,
      categoryLabel,
      statusLabel: resolveRunStatusLabel(run.phase, waitTier, isActive),
      statusTone: resolveRunTone(category, run.phase, waitTier),
      label: run.label || run.runId,
      detail: isError ? run.error || "Operation failed" : run.statusDetail || run.phase,
      isActive,
      isError,
      isWarning,
      waitTier,
      targetTab,
      startedAtMs: run.startedAtMs || null,
      progressPct: computeProgressPct(run),
      run,
    };

    if (isActive) activeRunItems.push(item);
    else errorRunItems.push(item);
  }

  const parliamentItems: ActiveOpItem[] = [];
  const bills = input.shadesStatus?.parliament?.bills || [];
  for (const bill of bills) {
    if (!bill || !ACTIVE_BILL_STATUSES.has(bill.status)) continue;
    parliamentItems.push(buildParliamentOpItem(bill));
  }

  return [...activeRunItems, ...parliamentItems, ...errorRunItems];
}

function buildParliamentTelemetryCard(
  bill: ParliamentBill,
  input: BuildOpTelemetryCardInput
): OpTelemetryCardModel {
  const eligibleShades = bill.eligible_shades || [];
  const eligibleCount = bill.tally?.eligible_voters || eligibleShades.length || 0;
  const requiredAyes = bill.tally?.required_ayes ?? Math.max(1, Math.ceil(eligibleCount / 2));
  const ayeCount = bill.tally?.aye_count ?? 0;
  const nayCount = bill.tally?.nay_count ?? 0;
  const ayePct = Math.round(bill.tally?.aye_pct ?? (eligibleCount > 0 ? (ayeCount / eligibleCount) * 100 : 0));
  const castCount = Math.max(ayeCount + nayCount, Object.keys(bill.votes || {}).length);
  const isStampWait = bill.status === "awaiting_throne_stamp";
  const crown = input.shadesStatus?.parliament?.crown;
  const parsedStart = bill.ts_created ? Date.parse(bill.ts_created) : NaN;
  const refNow = typeof input.nowMs === "number" && Number.isFinite(input.nowMs) ? input.nowMs : parsedStart;
  const elapsedMs = Number.isFinite(parsedStart) && Number.isFinite(refNow) ? Math.max(0, refNow - parsedStart) : 0;

  const metrics: OpTelemetryMetric[] = [
    {
      id: "tally",
      label: "Tally",
      value: `${ayeCount} Aye / ${nayCount} Nay`,
      sublabel: bill.tally?.passed_parliament ? "Majority reached" : `Need ${requiredAyes} Aye`,
      tone: bill.tally?.passed_parliament ? "ok" : "gold",
    },
    {
      id: "quorum",
      label: "Votes Cast",
      value: `${castCount}/${eligibleCount}`,
      sublabel: `Req ${requiredAyes} Aye`,
      tone: castCount >= eligibleCount ? "ok" : "cyan",
    },
    {
      id: "approval",
      label: "Approval",
      value: `${ayePct}%`,
      sublabel: bill.is_crown_charter ? "Crown Charter" : "Parliament Bill",
      tone: ayePct >= 50 ? "ok" : "warn",
    },
    {
      id: "effect",
      label: "Effect Kind",
      value: bill.effect_kind || "statute",
      sublabel: bill.sponsor_name || bill.sponsor_id,
      tone: "iris",
    },
  ];

  if (crown && typeof crown.crown_authority === "number") {
    metrics.push({
      id: "crown_authority",
      label: "Crown Auth",
      value: `${crown.crown_authority}%`,
      sublabel: crown.sovereign_label || crown.sovereign_status,
      tone: crown.crown_authority >= 60 ? "gold" : "warn",
    });
  }

  const steps: OpTelemetryStep[] = eligibleShades.map((sid) => {
    const v = bill.votes?.[sid];
    const choice = v?.vote ? String(v.vote).toLowerCase() : "pending";
    return {
      id: `vote:${sid}`,
      label: sid,
      status: choice === "aye" ? "completed" : choice === "nay" ? "failed" : "pending",
      detail: v?.reason || (choice === "pending" ? "Awaiting vote" : choice.toUpperCase()),
    };
  });

  const recentEvents: OpTelemetryEvent[] = [...(input.celestiaEventLog || [])]
    .reverse()
    .filter((ev) => {
      if (!ev.topic.startsWith("celestia.parliament.")) return false;
      const pBillId = isRec(ev.payload) ? String(ev.payload.bill_id || "") : "";
      if (pBillId && pBillId === bill.id) return true;
      return ev.summary.toLowerCase().includes(bill.id.toLowerCase()) || ev.summary.toLowerCase().includes(bill.title.toLowerCase());
    })
    .slice(0, 12)
    .map((ev) => ({ id: ev.id, ts: ev.ts, topic: ev.topic, summary: ev.summary }));

  const previewParts = [bill.clause, bill.rationale].filter(Boolean);

  return {
    opId: `parliament:${bill.id}`,
    source: "parliament",
    billId: bill.id,
    title: bill.title || bill.id,
    subtitle: `Sponsored by ${bill.sponsor_name || bill.sponsor_id} · ${bill.id}`,
    category: "parliament",
    categoryLabel: "PARLIAMENT",
    statusLabel: isStampWait ? "AWAITING STAMP" : "VOTING",
    statusTone: isStampWait ? "warn" : "gold",
    entityId: bill.sponsor_id || "heavenly_principles",
    targetTab: "parliament",
    isActive: true,
    isError: false,
    isWarning: isStampWait,
    waitTier: "active",
    elapsedMs,
    silenceMs: 0,
    progressPct: eligibleCount > 0 ? Math.min(100, Math.round((castCount / eligibleCount) * 100)) : null,
    metrics,
    steps,
    recentTraces: [],
    recentEvents,
    streamPreview: clipText(previewParts.join(" — "), 600),
    endpointHint: "/api/shades/parliament",
    cancellable: false,
  };
}

function buildRunTelemetryCard(
  run: CelestiaRunRecord,
  input: BuildOpTelemetryCardInput
): OpTelemetryCardModel {
  const isActive = !TERMINAL_PHASES.has(run.phase);
  const isError = run.phase === "errored" || run.phase === "timed_out";
  const refNow =
    typeof input.nowMs === "number" && Number.isFinite(input.nowMs)
      ? input.nowMs
      : Math.max(run.lastEventAtMs || 0, run.startedAtMs || 0);
  const endRef = isActive ? Math.max(refNow, run.startedAtMs) : (run.finishedAtMs ?? run.lastEventAtMs ?? run.startedAtMs);
  const elapsedMs = Math.max(0, endRef - run.startedAtMs);
  const silenceMs = isActive ? Math.max(0, refNow - Math.max(run.lastEventAtMs || 0, run.startedAtMs || 0)) : 0;
  const waitTier = computeWaitTier(elapsedMs, silenceMs, isActive);
  const isWarning = isActive && (waitTier === "extended_wait" || waitTier === "unresponsive");
  const { category, label: categoryLabel, tab: targetTab } = classifyRunCategory(run.kind);
  const statusTone = resolveRunTone(category, run.phase, waitTier);
  const statusLabel = resolveRunStatusLabel(run.phase, waitTier, isActive);
  const progressPct = computeProgressPct(run);
  const partial = isRec(run.partialData) ? run.partialData : {};
  const result = isRec(run.result) ? run.result : {};
  const reqPayload = isRec(run.requestPayload) ? run.requestPayload : {};
  const traces = run.liveTraces || [];
  const errTraceCount = traces.filter((t) =>
    ["err", "error", "failed"].includes(String(t.status || "").toLowerCase())
  ).length;
  const steps: OpTelemetryStep[] = (run.steps || []).map((st) => ({
    id: st.id,
    label: st.label,
    status: st.status,
    detail: st.detail,
    durationMs: st.duration_ms,
  }));

  let metrics: OpTelemetryMetric[] = [];
  let endpointHint = "/api/celestia/jobs";
  let streamPreview = run.streamText || run.streamThinking || "";

  if (category === "conclave") {
    endpointHint = "/api/shades/meetings";
    const mid = run.meetingId || String(partial.meeting_id || result.id || "");
    const liveMtg = mid ? input.liveConclaves?.[mid] : undefined;
    const archivedMtg = mid ? (input.meetingsCache || []).find((m) => m.id === mid) : undefined;
    const activeRound = liveMtg?.activeRound ?? (numOrNull(partial.round) ?? 0);
    const maxRounds = liveMtg?.maxRounds ?? (numOrNull(partial.max_rounds) ?? (numOrNull(reqPayload.max_rounds) ?? 0));
    const turnCount = liveMtg?.turns?.length ?? archivedMtg?.transcript?.length ?? (numOrNull(partial.turns_count) ?? 0);
    const invitees = liveMtg?.inviteeIds || archivedMtg?.invitee_ids || (Array.isArray(reqPayload.invitee_ids) ? reqPayload.invitee_ids : []);
    const speaker = liveMtg?.activeSpeakerId || String(partial.speaker_id || "") || (archivedMtg ? "Complete" : "Syncing");

    metrics = [
      {
        id: "round",
        label: "Round",
        value: maxRounds > 0 ? `${activeRound}/${maxRounds}` : `${activeRound || 1}`,
        sublabel: liveMtg?.supervised ? "Supervised" : "Autonomous",
        tone: "gold",
      },
      {
        id: "turns",
        label: "Turns",
        value: String(turnCount),
        sublabel: `${invitees.length + 1} participants`,
        tone: "cyan",
      },
      {
        id: "speaker",
        label: "Speaker",
        value: speaker,
        sublabel: mid || run.runId,
        tone: "iris",
      },
      {
        id: "elapsed",
        label: "Elapsed",
        value: formatTelemetryDuration(elapsedMs),
        sublabel: isActive ? formatTelemetryAge(silenceMs) : statusLabel,
        tone: isWarning ? "warn" : "neutral",
      },
    ];
    if (liveMtg?.activeTurnDelta) streamPreview = liveMtg.activeTurnDelta;
    else if (liveMtg && liveMtg.turns.length > 0) streamPreview = liveMtg.turns[liveMtg.turns.length - 1].text || streamPreview;
    else if (archivedMtg && archivedMtg.transcript.length > 0) streamPreview = archivedMtg.transcript[archivedMtg.transcript.length - 1].text || streamPreview;
  } else if (category === "arena") {
    endpointHint = "/api/celestia/arena/history";
    const matchedArena =
      (input.activeArena && input.activeArena.run_id === run.runId ? input.activeArena : null) ||
      (input.arenaRuns || []).find((a) => a.run_id === run.runId) ||
      null;
    const arenaKind = String(matchedArena?.kind || partial.kind || reqPayload.kind || "architecture");
    const verdict = String(matchedArena?.verdict || result.verdict || partial.verdict || (isActive ? "Engaging" : "Unresolved"));
    const confidence = numOrNull(matchedArena?.confidence ?? result.confidence ?? partial.confidence);
    const blueDone = Boolean(matchedArena?.blue_defense || matchedArena?.blue_summary || partial.blue_done || partial.blue_defense);
    const redDone = Boolean(matchedArena?.red_attack || matchedArena?.red_summary || partial.red_done || partial.red_attack);
    const vulnCount = Array.isArray(matchedArena?.vulnerabilities)
      ? matchedArena.vulnerabilities.length
      : Array.isArray(result.vulnerabilities)
      ? result.vulnerabilities.length
      : 0;
    const patchCount = Array.isArray(matchedArena?.hardening_patches)
      ? matchedArena.hardening_patches.length
      : Array.isArray(result.hardening_patches)
      ? result.hardening_patches.length
      : 0;

    metrics = [
      { id: "mode", label: "Mode", value: arenaKind.toUpperCase(), sublabel: "Red vs Blue", tone: "cyan" },
      {
        id: "verdict",
        label: "Verdict",
        value: verdict.toUpperCase(),
        sublabel: confidence !== null ? `${Math.round(confidence)}% confidence` : "Calibrating",
        tone: verdict.toUpperCase() === "HARDENED" ? "ok" : verdict.toUpperCase() === "VULNERABLE" ? "err" : "gold",
      },
      {
        id: "teams",
        label: "Teams",
        value: `B:${blueDone ? "OK" : "…"} R:${redDone ? "OK" : "…"}`,
        sublabel: matchedArena?.probe_passed === true ? "Probe pass" : matchedArena?.probe_passed === false ? "Probe fail" : "Probe pending",
        tone: blueDone && redDone ? "ok" : "cyan",
      },
      {
        id: "findings",
        label: "Findings",
        value: `${vulnCount}V / ${patchCount}P`,
        sublabel: "Vulns / Patches",
        tone: vulnCount > 0 ? "warn" : "neutral",
      },
      {
        id: "elapsed",
        label: "Elapsed",
        value: formatTelemetryDuration(elapsedMs),
        sublabel: isActive ? formatTelemetryAge(silenceMs) : statusLabel,
        tone: isWarning ? "warn" : "neutral",
      },
    ];
    if (!streamPreview && matchedArena?.summary_md) streamPreview = matchedArena.summary_md;
  } else if (category === "ouroboros") {
    endpointHint = "/api/ouroboros/overview";
    const activePhase = String(partial.phase || result.phase || run.phase);
    const trigger = String(partial.trigger || reqPayload.trigger || result.trigger || "manual");
    const sentinelScore = numOrNull(
      result.sentinel_score ?? partial.sentinel_score ?? input.ouroborosOverview?.sentinel?.latest?.score
    );
    const evolvedCount = Array.isArray(result.domains_evolved)
      ? result.domains_evolved.length
      : numOrNull(partial.domains_evolved ?? input.ouroborosOverview?.ouroboros?.cumulative?.domains_evolved) ?? 0;
    const healedCount = numOrNull(
      result.issues_healed ?? partial.issues_healed ?? input.ouroborosOverview?.ouroboros?.cumulative?.issues_healed
    ) ?? 0;

    metrics = [
      { id: "phase", label: "Cycle Phase", value: activePhase.toUpperCase(), sublabel: `Trigger: ${trigger}`, tone: "autonomy" },
      {
        id: "sentinel",
        label: "Sentinel",
        value: sentinelScore !== null ? `${Math.round(sentinelScore)}%` : "—",
        sublabel: input.ouroborosOverview?.immune?.status || "Health check",
        tone: sentinelScore !== null && sentinelScore >= 80 ? "ok" : sentinelScore !== null ? "warn" : "neutral",
      },
      {
        id: "evolved",
        label: "Evolved",
        value: String(evolvedCount),
        sublabel: `${healedCount} healed`,
        tone: "cyan",
      },
      {
        id: "elapsed",
        label: "Elapsed",
        value: formatTelemetryDuration(elapsedMs),
        sublabel: isActive ? formatTelemetryAge(silenceMs) : statusLabel,
        tone: isWarning ? "warn" : "neutral",
      },
    ];
  } else {
    const doneSteps = steps.filter((st) => st.status === "completed" || st.status === "skipped").length;
    metrics = [
      { id: "phase", label: "Phase", value: statusLabel, sublabel: run.kind, tone: statusTone },
      {
        id: "elapsed",
        label: "Elapsed",
        value: formatTelemetryDuration(elapsedMs),
        sublabel: isActive ? `Wait: ${waitTier}` : statusLabel,
        tone: isWarning ? "warn" : "neutral",
      },
      {
        id: "heartbeat",
        label: "Heartbeat",
        value: isActive ? formatTelemetryAge(silenceMs) : "finished",
        sublabel: isActive ? `${Math.round(silenceMs / 1000)}s quiet` : "Terminal",
        tone: waitTier === "unresponsive" ? "err" : waitTier === "extended_wait" ? "warn" : "ok",
      },
      {
        id: "tools",
        label: "Tool Traces",
        value: String(traces.length),
        sublabel: errTraceCount > 0 ? `${errTraceCount} failed` : `${doneSteps}/${steps.length || 0} steps`,
        tone: errTraceCount > 0 ? "err" : traces.length > 0 ? "cyan" : "neutral",
      },
    ];

    if (category === "tot") {
      const matchedTree =
        (input.activeTree && input.activeTree.run_id === run.runId ? input.activeTree : null) || null;
      const conf = numOrNull(matchedTree?.confidence ?? result.confidence);
      const nodes = matchedTree?.nodes?.length ?? (Array.isArray(result.nodes) ? result.nodes.length : numOrNull(reqPayload.branches) ?? 0);
      metrics.push({
        id: "tot_branches",
        label: "Branches",
        value: String(nodes),
        sublabel: conf !== null ? `${Math.round(conf)}% winner conf` : "Searching",
        tone: "iris",
      });
      if (!streamPreview && matchedTree?.synthesis_md) streamPreview = matchedTree.synthesis_md;
    } else if (category === "decree") {
      const pipe = Array.isArray(reqPayload.shade_ids)
        ? reqPayload.shade_ids.length
        : Array.isArray(partial.pipeline)
        ? partial.pipeline.length
        : steps.length;
      metrics.push({
        id: "pipeline",
        label: "Pipeline",
        value: `${pipe} Shades`,
        sublabel: run.streamText ? `${run.streamText.length} chars` : "Executing",
        tone: "gold",
      });
    } else if (run.streamText) {
      metrics.push({
        id: "stream",
        label: "Stream",
        value: `${run.streamText.length} chars`,
        sublabel: run.streamThinking ? "Has thinking trace" : "Text delta",
        tone: "cyan",
      });
    }
  }

  const recentTraces: OpTelemetryTrace[] = traces.slice(-8).reverse().map((tr, idx) => ({
    id: tr.trace_id || `tr_${idx}`,
    toolName: tr.tool_name,
    status: tr.status,
    summary: tr.summary || tr.args_preview || tr.output_preview || "",
    durationMs: tr.duration_ms,
  }));

  const recentEvents: OpTelemetryEvent[] = [...(input.celestiaEventLog || [])]
    .reverse()
    .filter((ev) => {
      if (ev.runId && ev.runId === run.runId) return true;
      const pMeeting = isRec(ev.payload) ? String(ev.payload.meeting_id || "") : "";
      if (run.meetingId && pMeeting && pMeeting === run.meetingId) return true;
      return false;
    })
    .slice(0, 12)
    .map((ev) => ({ id: ev.id, ts: ev.ts, topic: ev.topic, summary: ev.summary }));

  return {
    opId: run.runId,
    source: "run",
    runId: run.runId,
    meetingId: run.meetingId,
    title: run.label || run.runId,
    subtitle: `${run.kind.toUpperCase()} · ${run.statusDetail || run.phase}`,
    category,
    categoryLabel,
    statusLabel,
    statusTone,
    entityId: run.entityId,
    targetTab,
    isActive,
    isError,
    isWarning,
    waitTier,
    elapsedMs,
    silenceMs,
    progressPct,
    metrics,
    steps,
    recentTraces,
    recentEvents,
    streamPreview: clipText(streamPreview, 600),
    endpointHint,
    error: run.error,
    cancellable: Boolean(run.cancellable),
  };
}

export function buildOpTelemetryCard(input: BuildOpTelemetryCardInput): OpTelemetryCardModel | null {
  const opId = String(input.opId || "").trim();
  if (!opId) return null;

  if (opId.startsWith("parliament:")) {
    const billId = opId.slice("parliament:".length);
    const bill = (input.shadesStatus?.parliament?.bills || []).find((b) => b.id === billId);
    return bill ? buildParliamentTelemetryCard(bill, input) : null;
  }

  const run = input.celestiaRuns?.[opId];
  return run ? buildRunTelemetryCard(run, input) : null;
}
