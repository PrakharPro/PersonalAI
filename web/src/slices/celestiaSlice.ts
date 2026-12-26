import type { StateCreator } from "zustand";
import { api } from "../api";
import { isCelestiaPhaseTerminal } from "../hooks/useCelestiaElapsed";
import type { WorkbenchStore } from "../store";
import type {
  ActiveDecreeState,
  ActiveTrialState,
  ArenaRunResult,
  AuditLedgerEntry,
  BlackboardItem,
  CelestiaAutonomyStatus,
  CelestiaEventLogItem,
  CelestiaJobSnapshot,
  CelestiaRunKind,
  CelestiaRunPhase,
  CelestiaRunRecord,
  CelestiaRunStep,
  CelestiaTab,
  CelestiaTreeRun,
  ChamberSessionState,
  ChamberTurn,
  ChronicleEvent,
  EvolverStatus,
  ForesightPrediction,
  ForesightWeight,
  LiveConclaveState,
  MeetingAccord,
  MeetingIntervention,
  MeetingRecord,
  MeetingRsvp,
  MeetingTurn,
  OuroborosOverview,
  OversightReport,
  ShadesStatusResponse,
  ToolTrace,
} from "../types";

export interface ConclaveListParams {
  mode?: string;
  shade_id?: string;
  supervised?: boolean;
  has_rejections?: boolean;
  has_interventions?: boolean;
  search?: string;
  limit?: number;
  offset?: number;
}

export interface CelestiaSlice {
  // Transport & fallback polling health
  eventsWsConnected: boolean;
  celestiaPollingActive: boolean;
  lastCelestiaEventAtMs: number;

  // Unified async job registry
  celestiaRuns: Record<string, CelestiaRunRecord>;
  celestiaRunOrder: string[];

  // Live streaming chambers, decree, trials & conclaves
  chamberSessions: Record<string, ChamberSessionState>;
  activeChamberEntity: string | null;
  activeDecree: ActiveDecreeState | null;
  activeTrialByShade: Record<string, ActiveTrialState | null>;
  liveConclaves: Record<string, LiveConclaveState>;
  liveMeetingTranscript: Record<string, MeetingTurn[]>;

  // Persistent module caches
  shadesStatus: ShadesStatusResponse | null;
  shadesLoading: boolean;
  shadesError: string | null;
  autonomyStatus: CelestiaAutonomyStatus | null;
  blackboardItems: BlackboardItem[];
  auditEntries: AuditLedgerEntry[];
  oversightReports: OversightReport[];
  meetingsCache: MeetingRecord[];
  meetingsTotal: number;
  meetingsStats: Record<string, number>;
  meetingsLoading: boolean;
  chronicleEvents: ChronicleEvent[];
  totRuns: CelestiaTreeRun[];
  activeTree: CelestiaTreeRun | null;
  selectedTreeNodeId: string | null;
  totLoading: boolean;
  arenaRuns: ArenaRunResult[];
  activeArena: ArenaRunResult | null;
  arenaLoading: boolean;
  foresightPredictions: ForesightPrediction[];
  foresightWeights: ForesightWeight[];
  foresightLoading: boolean;
  evolverStatus: EvolverStatus | null;
  evolverLoading: boolean;
  ouroborosOverview: OuroborosOverview | null;
  ouroborosLoading: boolean;
  ouroborosNotice: string | null;

  // Telemetry bus ring buffer
  celestiaEventLog: CelestiaEventLogItem[];

  // Transport & run lifecycle actions
  setEventsWsConnected: (connected: boolean) => void;
  resyncCelestiaJobs: () => Promise<void>;
  cancelCelestiaRun: (runId: string) => Promise<void>;
  retryCelestiaRun: (runId: string) => Promise<void>;
  dismissCelestiaRun: (runId: string) => void;
  clearFinishedCelestiaRuns: () => void;
  clearCelestiaEventLog: () => void;
  handleCelestiaEvent: (topic: string, payload: Record<string, unknown>) => boolean;

  // Chamber session actions
  openChamberSession: (entityId: string) => void;
  closeChamberSession: () => void;
  setChamberDraft: (entityId: string, draft: string) => void;
  loadChamberHistory: (entityId: string, force?: boolean) => Promise<void>;
  sendChamberMessage: (
    entityId: string,
    text: string,
    opts?: { allowExiledDialogue?: boolean; sovereignAuthorized?: boolean; workspacePath?: string }
  ) => Promise<string | null>;
  clearChamberHistory: (entityId: string) => Promise<void>;

  // Sovereign decree & tribunal actions
  startDecree: (payload: {
    goal: string;
    shadeIds?: string[];
    workspacePath?: string;
    threadId?: string;
  }) => Promise<string | null>;
  dismissActiveDecree: () => void;
  runTribunalAction: (payload: {
    action: string;
    shade_id?: string;
    authority?: string;
    transfer_to?: string;
    reason?: string;
    custom_challenge?: string;
    reclaim_transferred?: boolean;
    enabled?: boolean;
  }) => Promise<{ ok: boolean; edict?: Record<string, unknown>; error?: string }>;
  startRedemptionTrial: (shadeId: string, customChallenge?: string) => Promise<string | null>;
  clearActiveTrial: (shadeId: string) => void;

  // Conclave & Sovereign Audience actions
  startConclave: (payload: {
    caller_id: string;
    invitee_ids: string[];
    topic: string;
    supervised?: boolean;
    max_rounds?: number;
    auto_approve?: boolean;
  }) => Promise<string | null>;
  startSovereignAudience: (payload: {
    target_shade_ids: string[];
    purpose?: string;
    agenda: string;
    reward_or_discipline?: Record<string, unknown>;
    auto_approve?: boolean;
  }) => Promise<string | null>;
  interveneMeeting: (
    meetingId: string,
    payload: {
      action: string;
      actor?: string;
      target_shade_id?: string;
      authority?: string;
      transfer_to?: string;
      statement?: string;
      reason?: string;
      enforce_now?: boolean;
    }
  ) => Promise<{
    ok: boolean;
    runId?: string;
    liveQueued?: boolean;
    meeting?: MeetingRecord;
    fruitSummary?: string;
    intervention?: Record<string, unknown>;
    error?: string;
  }>;
  loadMeetingDetail: (meetingId: string) => Promise<MeetingRecord | null>;

  // Reasoning labs (ToT, Arena, Foresight, Evolver)
  startTreeOfThought: (payload: {
    problem: string;
    branches?: number;
    depth?: number;
    verify?: boolean;
    verify_code?: boolean;
    workspace?: string;
    threadId?: string;
    persistChat?: boolean;
  }) => Promise<string | null>;
  setActiveTree: (tree: CelestiaTreeRun | null) => void;
  setSelectedTreeNodeId: (nodeId: string | null) => void;
  startArenaStressTest: (payload: {
    target: string;
    kind?: "code" | "architecture" | "claim";
    test_code?: string;
    threadId?: string;
  }) => Promise<string | null>;
  setActiveArena: (arena: ArenaRunResult | null) => void;
  submitForesightFeedback: (payload: {
    prediction_id: string;
    action_kind: string;
    accepted: boolean;
  }) => Promise<void>;
  startEvolverDomain: (domain: string) => Promise<string | null>;
  rollbackEvolverDomain: (domain: string, targetGenomeId?: number) => Promise<boolean>;

  // Ouroboros, Immune, Governor, Sentinel & Sovereign Oversight
  startOuroborosCycle: (opts?: { trigger?: string; workspacePath?: string }) => Promise<string | null>;
  startImmuneHeal: () => Promise<string | null>;
  startSentinelBenchmark: () => Promise<string | null>;
  setOuroborosNotice: (msg: string | null) => void;
  updateOuroborosConfig: (patch: { enabled?: boolean; cadence_s?: number }) => Promise<void>;
  updateConveyorConfig: (patch: {
    enabled?: boolean;
    auto_refill?: boolean;
    auto_drain?: boolean;
    architect_shade_id?: string;
    scope_mode?: string;
    low_watermark?: number;
    high_watermark?: number;
    max_parallel_per_wave?: number;
    reset_circuit_breaker?: boolean;
  }) => Promise<void>;
  triggerConveyorRefill: () => Promise<void>;
  triggerConveyorDrain: () => Promise<void>;
  manageConveyorItem: (itemId: number, action: "prioritize" | "dismiss" | "retry", priority?: number) => Promise<void>;
  setGovernorMode: (mode: string) => Promise<void>;
  saveGovernorBudget: (budgetUsd: number) => Promise<void>;
  startOversightAudit: (opts?: { trigger?: string; workspacePath?: string }) => Promise<string | null>;
  startAutonomyPulse: (payload: {
    kind: "shade" | "conclave";
    shade_id?: string;
    caller_id?: string;
    invitee_ids?: string[];
    summary?: string;
  }) => Promise<string | null>;
  updateAutonomyConfig: (patch: {
    enabled?: boolean;
    oversight_cadence_s?: number;
    shade_pulse_cadence_s?: number;
    conclave_cadence_s?: number;
    auto_approve_accords?: boolean;
    auto_remediate?: boolean;
  }) => Promise<void>;
  postBlackboardItem: (payload: {
    action: "post" | "claim" | "resolve";
    item_id?: string;
    author_id?: string;
    title?: string;
    body?: string;
    kind?: string;
    target_shade_id?: string;
    priority?: string;
    resolution?: string;
  }) => Promise<boolean>;
  updateTokenSavings: (patch: {
    enabled?: boolean;
    prefer_cheapest_for_easy?: boolean;
    dynamic_schema_pruning?: boolean;
    tool_output_compression?: boolean;
  }) => Promise<void>;

  // Silent-capable refreshers (monotonic nonce protected)
  refreshShadesStatus: (silent?: boolean) => Promise<void>;
  refreshAutonomyDrawer: (silent?: boolean) => Promise<void>;
  refreshAutonomyData: (silent?: boolean) => Promise<void>;
  refreshConclaves: (params?: ConclaveListParams, silent?: boolean) => Promise<void>;
  refreshChronicle: (
    params?: { limit?: number; kind?: string; shade_id?: string },
    silent?: boolean
  ) => Promise<void>;
  refreshTotHistory: (silent?: boolean) => Promise<void>;
  refreshArenaHistory: (silent?: boolean) => Promise<void>;
  refreshForesight: (workspace?: string, silent?: boolean) => Promise<void>;
  refreshEvolver: (silent?: boolean) => Promise<void>;
  refreshOuroboros: (silent?: boolean) => Promise<void>;
}

// ---------------------------------------------------------------------------
// Module-scoped non-serializable helpers (rAF buffers, controllers, nonces)
// ---------------------------------------------------------------------------

const MAX_RUN_HISTORY = 60;
const MAX_EVENT_LOG = 150;
const ASYNC_ACK_TIMEOUT_MS = 15_000;
const POLL_INTERVAL_MS = 1_500;
const POLL_SILENCE_THRESHOLD_MS = 4_000;
const STALL_SILENCE_THRESHOLD_MS = 12_000;

interface PendingRunDelta {
  text: string;
  thinking: string;
}

interface PendingConclaveDelta {
  speakerId: string;
  round: number;
  turnSeq: number | null;
  text: string;
}

const pendingRunDeltas: Record<string, PendingRunDelta> = {};
const pendingConclaveDeltas: Record<string, PendingConclaveDelta> = {};
let celestiaRafId: number | null = null;

const runAbortControllers = new Map<string, AbortController>();
const committedRunIds = new Set<string>();
const refreshNonces: Record<string, number> = {};
let lastConclaveQueryParams: ConclaveListParams | undefined;

let pollIntervalId: number | null = null;
let pollInFlight = false;

function makeRunId(prefix: string): string {
  const rand = Math.random().toString(36).slice(2, 8);
  return `cel_${prefix}_${Date.now().toString(36)}_${rand}`;
}

function nextNonce(key: string): number {
  const next = (refreshNonces[key] || 0) + 1;
  refreshNonces[key] = next;
  return next;
}

function isLatestNonce(key: string, nonce: number): boolean {
  return refreshNonces[key] === nonce;
}

function markRunCommitted(runId: string): boolean {
  if (committedRunIds.has(runId)) return false;
  committedRunIds.add(runId);
  if (committedRunIds.size > 250) {
    const first = committedRunIds.values().next().value;
    if (first) committedRunIds.delete(first);
  }
  return true;
}

function epochToMs(raw: unknown, fallbackMs: number): number {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return fallbackMs;
  return raw < 1e12 ? Math.round(raw * 1000) : Math.round(raw);
}

function extractTeamText(val: unknown): string {
  if (!val) return "";
  if (typeof val === "string") return val;
  if (typeof val === "object") {
    const obj = val as Record<string, unknown>;
    const candidate = obj.summary ?? obj.defense ?? obj.attack ?? obj.text ?? obj.analysis;
    if (typeof candidate === "string") return candidate;
  }
  return "";
}

export function normalizeArenaRun(raw: ArenaRunResult | Record<string, unknown>): ArenaRunResult {
  const obj = (raw || {}) as Record<string, unknown>;
  const blue =
    String(
      obj.blue_defense ?? obj.blue_summary ?? extractTeamText(obj.blue_team) ?? ""
    ).trim();
  const red =
    String(
      obj.red_attack ?? obj.red_summary ?? extractTeamText(obj.red_team) ?? ""
    ).trim();
  return {
    ...(obj as unknown as ArenaRunResult),
    run_id: String(obj.run_id || ""),
    target: String(obj.target || ""),
    verdict: String(obj.verdict || "CONDITIONAL"),
    blue_defense: blue,
    blue_summary: blue,
    red_attack: red,
    red_summary: red,
    vulnerabilities: Array.isArray(obj.vulnerabilities) ? (obj.vulnerabilities as string[]) : [],
    hardening_patches: Array.isArray(obj.hardening_patches) ? (obj.hardening_patches as string[]) : [],
  };
}

function defaultChamberSession(entityId: string): ChamberSessionState {
  return {
    entityId,
    messages: [],
    draft: "",
    loaded: false,
    loading: false,
    activeRunId: null,
    error: null,
  };
}

function clampRunOrder(
  order: string[],
  runs: Record<string, CelestiaRunRecord>
): { order: string[]; runs: Record<string, CelestiaRunRecord> } {
  if (order.length <= MAX_RUN_HISTORY) return { order, runs };
  const kept: string[] = [];
  const nextRuns: Record<string, CelestiaRunRecord> = {};
  for (const id of order) {
    const r = runs[id];
    if (!r) continue;
    if (kept.length < MAX_RUN_HISTORY || !isCelestiaPhaseTerminal(r.phase)) {
      kept.push(id);
      nextRuns[id] = r;
    }
  }
  return { order: kept, runs: nextRuns };
}

function upsertRun(
  runs: Record<string, CelestiaRunRecord>,
  order: string[],
  record: CelestiaRunRecord
): { celestiaRuns: Record<string, CelestiaRunRecord>; celestiaRunOrder: string[] } {
  const nextRuns = { ...runs, [record.runId]: record };
  const nextOrder = order.includes(record.runId) ? order : [record.runId, ...order];
  const clamped = clampRunOrder(nextOrder, nextRuns);
  return { celestiaRuns: clamped.runs, celestiaRunOrder: clamped.order };
}

function coerceRunPhase(raw: unknown, fallback: CelestiaRunPhase = "thinking"): CelestiaRunPhase {
  const s = String(raw || "").trim().toLowerCase();
  switch (s) {
    case "queued":
    case "connecting":
    case "thinking":
    case "tool_activity":
    case "shade_stage":
    case "meeting_round":
    case "tree_phase":
    case "arena_round":
    case "cycle_phase":
    case "streaming":
    case "completed":
    case "cancelled":
    case "errored":
    case "timed_out":
      return s;
    default:
      return fallback;
  }
}

function coerceRunKind(raw: unknown, fallback: CelestiaRunKind = "chamber"): CelestiaRunKind {
  const s = String(raw || "").trim().toLowerCase();
  switch (s) {
    case "chamber":
    case "decree":
    case "conclave":
    case "audience":
    case "conclave_action":
    case "tot":
    case "arena":
    case "evolver":
    case "ouroboros":
    case "immune":
    case "sentinel":
    case "oversight":
    case "pulse":
    case "trial":
      return s;
    default:
      return fallback;
  }
}

function categorizeTopic(topic: string): CelestiaEventLogItem["category"] {
  if (topic.startsWith("celestia.job.")) return "job";
  if (topic.startsWith("celestia.meeting.")) return "meeting";
  if (
    topic.startsWith("celestia.oversight.") ||
    topic.startsWith("celestia.autonomy.") ||
    topic.startsWith("celestia.blackboard.")
  ) {
    return "oversight";
  }
  if (topic.startsWith("celestia.tree.") || topic.startsWith("evolver.") || topic.startsWith("foresight.")) {
    return "tree";
  }
  if (topic.startsWith("arena.")) return "arena";
  if (
    topic.startsWith("ouroboros.") ||
    topic.startsWith("immune.") ||
    topic.startsWith("governor.") ||
    topic.startsWith("sentinel.")
  ) {
    return "ouroboros";
  }
  if (topic.startsWith("celestia.shade.") || topic.startsWith("celestia.edict.")) return "shade";
  return "system";
}

function summarizeEvent(topic: string, payload: Record<string, unknown>): string {
  if (payload.status_detail) return String(payload.status_detail);
  if (topic === "celestia.job.started") {
    return `Started ${String(payload.label || payload.kind || "operation")}`;
  }
  if (topic === "celestia.job.finished") {
    return `Completed ${String(payload.label || payload.kind || "operation")}`;
  }
  if (topic === "celestia.job.failed") {
    return `Failed: ${String(payload.error || "Unknown error").slice(0, 140)}`;
  }
  if (topic === "celestia.job.cancelled") {
    return `Cancelled ${String(payload.label || payload.run_id || "operation")}`;
  }
  if (topic === "celestia.shade.decree_started") {
    return `Decree issued: ${String(payload.goal || "").slice(0, 110)}`;
  }
  if (topic === "celestia.shade.decree_stage_started") {
    return `Stage ${Number(payload.stage_index ?? 0) + 1} started (${String(payload.shade_id || "shade")})`;
  }
  if (topic === "celestia.shade.decree_stage") {
    return `Stage ${Number(payload.stage_index ?? 0) + 1} completed (${String(payload.name || payload.shade_id || "shade")})`;
  }
  if (topic === "celestia.shade.decree_complete") {
    return `Decree verdict ready (${String(payload.verdict || "").slice(0, 90)})`;
  }
  if (topic === "celestia.meeting.invite") {
    return `Conclave convened: ${String(payload.topic || payload.meeting_id || "")}`;
  }
  if (topic === "celestia.meeting.speaker_started") {
    return `Round ${payload.round ?? 1}: ${String(payload.speaker_id || "shade")} speaking`;
  }
  if (topic === "celestia.meeting.turn") {
    return `Round ${payload.round ?? 1} turn from ${String(payload.speaker_id || "shade")}`;
  }
  if (topic === "celestia.meeting.closed") {
    return `Conclave closed: ${String(payload.topic || payload.meeting_id || "")}`;
  }
  if (topic === "celestia.tree.branch_done") {
    return `ToT branch ${String(payload.title || payload.node_id || "")} scored ${payload.score ?? "?"}`;
  }
  if (topic === "celestia.tree.update") {
    return `ToT phase: ${String(payload.phase || payload.status || "updating")}`;
  }
  if (topic === "arena.role.done") {
    return `Arena ${String(payload.role || "team")} team finished`;
  }
  if (topic === "arena.round.update") {
    return `Arena round ${String(payload.round || payload.phase || "updating")}`;
  }
  if (topic === "ouroboros.cycle.progress") {
    return `Ouroboros phase: ${String(payload.phase || "running")}`;
  }
  if (topic === "celestia.edict.issued") {
    const edict = (payload.edict || {}) as Record<string, unknown>;
    return String(edict.proclamation || "Tribunal edict recorded").slice(0, 140);
  }
  return String(payload.message || payload.summary || payload.phase || topic);
}

function isCelestiaTopic(topic: string): boolean {
  return (
    topic.startsWith("celestia.") ||
    topic.startsWith("arena.") ||
    topic.startsWith("ouroboros.") ||
    topic.startsWith("immune.") ||
    topic.startsWith("governor.") ||
    topic.startsWith("sentinel.") ||
    topic.startsWith("evolver.") ||
    topic.startsWith("foresight.")
  );
}

function dedupeMeetingTurns(existing: MeetingTurn[], incoming: MeetingTurn): MeetingTurn[] {
  if (typeof incoming.turn_seq === "number") {
    const idx = existing.findIndex((t) => t.turn_seq === incoming.turn_seq);
    if (idx >= 0) {
      const next = [...existing];
      next[idx] = { ...existing[idx], ...incoming };
      return next;
    }
    return [...existing, incoming].sort((a, b) => (a.turn_seq ?? 0) - (b.turn_seq ?? 0));
  }
  const dup = existing.some(
    (t) => t.round === incoming.round && t.speaker_id === incoming.speaker_id && t.text === incoming.text
  );
  if (dup) return existing;
  return [...existing, incoming];
}

function upsertDecreeStage(
  stages: ActiveDecreeState["stages"],
  incoming: ActiveDecreeState["stages"][number]
): ActiveDecreeState["stages"] {
  const idx = stages.findIndex((s) => s.stage_index === incoming.stage_index);
  if (idx >= 0) {
    const next = [...stages];
    next[idx] = incoming;
    return next;
  }
  return [...stages, incoming].sort((a, b) => a.stage_index - b.stage_index);
}

function mergeServerSnapshotIntoRun(
  existing: CelestiaRunRecord | undefined,
  snap: CelestiaJobSnapshot
): CelestiaRunRecord {
  const now = Date.now();
  const serverPhase = coerceRunPhase(snap.phase, existing?.phase || "thinking");
  // Monotonic terminal lock: once locally terminal (especially cancelled), never resurrect to active
  let phase = serverPhase;
  if (existing && isCelestiaPhaseTerminal(existing.phase) && !isCelestiaPhaseTerminal(serverPhase)) {
    phase = existing.phase;
  } else if (existing?.phase === "cancelled" && serverPhase === "completed") {
    phase = "cancelled";
  }

  const serverStartedMs = epochToMs(snap.started_at, 0);
  const startedAtMs =
    existing?.startedAtMs && serverStartedMs > 0
      ? Math.min(existing.startedAtMs, serverStartedMs)
      : serverStartedMs > 0
      ? serverStartedMs
      : existing?.startedAtMs ?? now;
  const serverUpdatedMs = epochToMs(snap.updated_at, now);
  const lastEventAtMs = Math.max(existing?.lastEventAtMs ?? 0, serverUpdatedMs);
  const finishedAtMs = snap.finished_at
    ? epochToMs(snap.finished_at, now)
    : isCelestiaPhaseTerminal(phase)
    ? existing?.finishedAtMs ?? now
    : undefined;

  const streamText =
    (snap.stream_text && snap.stream_text.length >= (existing?.streamText.length ?? 0)
      ? snap.stream_text
      : existing?.streamText) || "";
  const streamThinking =
    (snap.stream_thinking && snap.stream_thinking.length >= (existing?.streamThinking.length ?? 0)
      ? snap.stream_thinking
      : existing?.streamThinking) || "";

  const traces =
    Array.isArray(snap.traces) && snap.traces.length >= (existing?.liveTraces.length ?? 0)
      ? snap.traces
      : existing?.liveTraces || [];

  const steps =
    Array.isArray(snap.steps) && snap.steps.length >= (existing?.steps.length ?? 0)
      ? snap.steps
      : existing?.steps || [];

  const partialData =
    snap.partial_data && typeof snap.partial_data === "object"
      ? { ...(existing?.partialData || {}), ...snap.partial_data }
      : existing?.partialData;

  return {
    runId: snap.run_id,
    kind: coerceRunKind(snap.kind, existing?.kind || "chamber"),
    phase,
    label: snap.label || existing?.label || snap.kind || "Celestia Operation",
    entityId: snap.entity_id ?? existing?.entityId,
    meetingId: snap.meeting_id ?? existing?.meetingId,
    domain: snap.domain ?? existing?.domain,
    requestPayload: existing?.requestPayload || {},
    startedAtMs,
    lastEventAtMs,
    finishedAtMs,
    statusDetail: snap.status_detail || existing?.statusDetail || "",
    steps,
    liveTraces: traces,
    streamText,
    streamThinking,
    partialData,
    result: snap.result !== undefined ? snap.result : existing?.result,
    error: snap.error ?? existing?.error,
    cancellable: snap.cancellable !== undefined ? Boolean(snap.cancellable) : existing?.cancellable ?? true,
    stalled: isCelestiaPhaseTerminal(phase) ? false : now - lastEventAtMs >= STALL_SILENCE_THRESHOLD_MS,
  };
}

function hydrateLiveConclaveFromRecord(
  existing: LiveConclaveState | undefined,
  rec: MeetingRecord,
  runId?: string
): LiveConclaveState {
  const turns = Array.isArray(rec.transcript) ? rec.transcript : existing?.turns || [];
  const active =
    rec.status === "inviting" || rec.status === "in_progress" || rec.status === "streaming";
  const status: LiveConclaveState["status"] =
    rec.status === "cancelled"
      ? "cancelled"
      : rec.status === "errored" || rec.status === "failed"
      ? "errored"
      : active
      ? turns.length > 0
        ? "streaming"
        : "inviting"
      : "completed";

  return {
    meetingId: rec.id,
    runId: runId || existing?.runId,
    mode: rec.mode || existing?.mode || "unsupervised_conclave",
    topic: rec.topic || existing?.topic || "",
    callerId: rec.caller_id || existing?.callerId || "reason",
    inviteeIds: Array.isArray(rec.invitee_ids) ? rec.invitee_ids : existing?.inviteeIds || [],
    supervised: Boolean(rec.supervised),
    rsvps: rec.rsvps && Object.keys(rec.rsvps).length > 0 ? rec.rsvps : existing?.rsvps || {},
    turns: turns.length >= (existing?.turns.length ?? 0) ? turns : existing?.turns || [],
    interventions:
      Array.isArray(rec.interventions) &&
      rec.interventions.length >= (existing?.interventions.length ?? 0)
        ? rec.interventions
        : existing?.interventions || [],
    activeSpeakerId: active ? existing?.activeSpeakerId ?? null : null,
    activeRound:
      turns.length > 0 ? turns[turns.length - 1].round || existing?.activeRound || 1 : existing?.activeRound || 1,
    maxRounds: existing?.maxRounds || 3,
    activeTurnSeq: active ? existing?.activeTurnSeq ?? null : null,
    activeTurnDelta: active ? existing?.activeTurnDelta || "" : "",
    status,
    accord: rec.accord ?? existing?.accord ?? null,
  };
}

// ---------------------------------------------------------------------------
// Slice factory
// ---------------------------------------------------------------------------

export const createCelestiaSlice: StateCreator<WorkbenchStore, [], [], CelestiaSlice> = (set, get) => {
  const pushToast = (toast: {
    title: string;
    body: string;
    accent?: string;
    entity_id?: string;
    action_label?: string;
    target_tab?: CelestiaTab;
    meeting_id?: string;
    shade_id?: string;
    durationMs?: number;
    incrementUnread?: boolean;
  }) => {
    const tid = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
    set((s) => ({
      celestiaVersion: s.celestiaVersion + 1,
      unreadCelestiaCount:
        toast.incrementUnread === false
          ? s.unreadCelestiaCount
          : s.nav === "celestia"
          ? 0
          : s.unreadCelestiaCount + 1,
      celestiaToasts: [
        ...s.celestiaToasts.slice(-2),
        {
          id: tid,
          title: toast.title,
          body: toast.body,
          accent: toast.accent,
          entity_id: toast.entity_id,
          action_label: toast.action_label,
          target_tab: toast.target_tab,
          meeting_id: toast.meeting_id,
          shade_id: toast.shade_id,
        },
      ],
    }));
    window.setTimeout(() => get().dismissCelestiaToast(tid), toast.durationMs ?? 4500);
  };

  const appendEventLog = (topic: string, payload: Record<string, unknown>) => {
    const entry: CelestiaEventLogItem = {
      id: `ev_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      ts: Date.now(),
      topic,
      category: categorizeTopic(topic),
      entityId: payload.entity_id
        ? String(payload.entity_id)
        : payload.shade_id
        ? String(payload.shade_id)
        : payload.speaker_id
        ? String(payload.speaker_id)
        : undefined,
      runId: payload.run_id ? String(payload.run_id) : undefined,
      summary: summarizeEvent(topic, payload),
      payload,
    };
    set((s) => ({
      lastCelestiaEventAtMs: entry.ts,
      celestiaEventLog: [entry, ...s.celestiaEventLog].slice(0, MAX_EVENT_LOG),
    }));
  };

  const flushCelestiaDeltas = (onlyRunId?: string, onlyMeetingId?: string) => {
    const runKeys = onlyRunId
      ? pendingRunDeltas[onlyRunId]
        ? [onlyRunId]
        : []
      : Object.keys(pendingRunDeltas);
    const meetingKeys = onlyMeetingId
      ? pendingConclaveDeltas[onlyMeetingId]
        ? [onlyMeetingId]
        : []
      : Object.keys(pendingConclaveDeltas);

    if (runKeys.length === 0 && meetingKeys.length === 0) return;

    const runSnap: Record<string, PendingRunDelta> = {};
    for (const rk of runKeys) {
      runSnap[rk] = pendingRunDeltas[rk];
      delete pendingRunDeltas[rk];
    }

    const conclaveSnap: Record<string, PendingConclaveDelta> = {};
    for (const mk of meetingKeys) {
      conclaveSnap[mk] = pendingConclaveDeltas[mk];
      delete pendingConclaveDeltas[mk];
    }

    const now = Date.now();
    set((s) => {
      let nextRuns = s.celestiaRuns;
      let nextDecree = s.activeDecree;
      let nextConclaves = s.liveConclaves;

      if (runKeys.length > 0) {
        nextRuns = { ...s.celestiaRuns };
        for (const [rid, buf] of Object.entries(runSnap)) {
          const cur = nextRuns[rid];
          if (!cur || isCelestiaPhaseTerminal(cur.phase)) continue;
          const nextPhase: CelestiaRunPhase =
            buf.text && cur.kind !== "decree"
              ? "streaming"
              : cur.phase === "queued" || cur.phase === "connecting"
              ? buf.thinking
                ? "thinking"
                : "streaming"
              : cur.phase;
          nextRuns[rid] = {
            ...cur,
            phase: nextPhase,
            streamText: cur.streamText + buf.text,
            streamThinking: cur.streamThinking + buf.thinking,
            lastEventAtMs: now,
            stalled: false,
          };

          if (nextDecree && nextDecree.running && nextDecree.runId === rid) {
            nextDecree = {
              ...nextDecree,
              activeStageStreamText: (nextDecree.activeStageStreamText || "") + buf.text,
              activeStageThinking: (nextDecree.activeStageThinking || "") + buf.thinking,
            };
          }
        }
      }

      if (meetingKeys.length > 0) {
        nextConclaves = { ...s.liveConclaves };
        for (const [mid, buf] of Object.entries(conclaveSnap)) {
          const cur = nextConclaves[mid];
          if (!cur || cur.status === "completed" || cur.status === "cancelled" || cur.status === "errored") {
            continue;
          }
          // Skip stale delta if that turn_seq has already finalized
          if (
            buf.turnSeq !== null &&
            cur.turns.some((t) => typeof t.turn_seq === "number" && t.turn_seq === buf.turnSeq)
          ) {
            continue;
          }
          const seqChanged = buf.turnSeq !== null && cur.activeTurnSeq !== null && buf.turnSeq > cur.activeTurnSeq;
          if (buf.turnSeq !== null && cur.activeTurnSeq !== null && buf.turnSeq < cur.activeTurnSeq) {
            continue;
          }
          nextConclaves[mid] = {
            ...cur,
            status: "streaming",
            activeSpeakerId: buf.speakerId || cur.activeSpeakerId,
            activeRound: buf.round || cur.activeRound,
            activeTurnSeq: buf.turnSeq ?? cur.activeTurnSeq,
            activeTurnDelta: (seqChanged ? "" : cur.activeTurnDelta) + buf.text,
          };
        }
      }

      return {
        celestiaRuns: nextRuns,
        activeDecree: nextDecree,
        liveConclaves: nextConclaves,
        lastCelestiaEventAtMs: now,
      };
    });
  };

  const scheduleDeltaFlush = () => {
    if (celestiaRafId !== null) return;
    if (typeof window === "undefined" || typeof window.requestAnimationFrame !== "function") {
      flushCelestiaDeltas();
      return;
    }
    celestiaRafId = window.requestAnimationFrame(() => {
      celestiaRafId = null;
      flushCelestiaDeltas();
    });
  };

  const hasActiveRuns = (): boolean => {
    const { celestiaRuns } = get();
    for (const r of Object.values(celestiaRuns)) {
      if (!isCelestiaPhaseTerminal(r.phase)) return true;
    }
    return false;
  };

  const stopFallbackPoller = () => {
    if (pollIntervalId !== null) {
      window.clearInterval(pollIntervalId);
      pollIntervalId = null;
    }
    if (get().celestiaPollingActive) {
      set({ celestiaPollingActive: false });
    }
  };

  const ensureFallbackPoller = () => {
    if (typeof window === "undefined") return;
    if (pollIntervalId !== null) return;
    pollIntervalId = window.setInterval(() => {
      if (!hasActiveRuns()) {
        stopFallbackPoller();
        return;
      }
      const st = get();
      const now = Date.now();
      let needPoll = !st.eventsWsConnected;
      let stalledChanged = false;
      const nextRuns = { ...st.celestiaRuns };

      for (const [rid, run] of Object.entries(st.celestiaRuns)) {
        if (isCelestiaPhaseTerminal(run.phase)) continue;
        const silence = now - run.lastEventAtMs;
        if (silence >= POLL_SILENCE_THRESHOLD_MS) {
          needPoll = true;
        }
        const shouldStall = silence >= STALL_SILENCE_THRESHOLD_MS;
        if (Boolean(run.stalled) !== shouldStall) {
          nextRuns[rid] = { ...run, stalled: shouldStall };
          stalledChanged = true;
        }
      }

      if (stalledChanged) {
        set({ celestiaRuns: nextRuns });
      }

      if (needPoll) {
        if (!st.celestiaPollingActive) {
          set({ celestiaPollingActive: true });
        }
        if (!pollInFlight) {
          pollInFlight = true;
          void get()
            .resyncCelestiaJobs()
            .finally(() => {
              pollInFlight = false;
            });
        }
      } else if (st.celestiaPollingActive) {
        set({ celestiaPollingActive: false });
      }
    }, POLL_INTERVAL_MS);
  };

  const commitCelestiaJobFinished = (runId: string, rawResult: unknown) => {
    flushCelestiaDeltas(runId);
    const curRun = get().celestiaRuns[runId];
    if (curRun?.phase === "cancelled") {
      // Never resurrect a cancelled run
      runAbortControllers.delete(runId);
      return;
    }
    if (!markRunCommitted(runId)) return;

    runAbortControllers.delete(runId);
    const now = Date.now();
    const resObj = (rawResult && typeof rawResult === "object" ? rawResult : {}) as Record<string, unknown>;

    set((s) => {
      const existing = s.celestiaRuns[runId];
      if (!existing) return s;
      const updated: CelestiaRunRecord = {
        ...existing,
        phase: "completed",
        finishedAtMs: now,
        lastEventAtMs: now,
        stalled: false,
        result: rawResult,
        statusDetail: existing.statusDetail || "Completed",
      };
      return {
        celestiaRuns: { ...s.celestiaRuns, [runId]: updated },
      };
    });

    const run = get().celestiaRuns[runId];
    if (!run) return;

    if (run.kind === "chamber" && run.entityId) {
      const eid = run.entityId;
      const reply = String(resObj.reply ?? resObj.text ?? run.streamText ?? "").trim();
      const assistantTurn: ChamberTurn = {
        id: `local_a_${runId}`,
        role: "assistant",
        entity_id: eid,
        content: reply || "(No reply returned)",
        stance: resObj.stance ? String(resObj.stance) : undefined,
        mood_state: resObj.mood_state ? String(resObj.mood_state) : undefined,
        model: resObj.model ? String(resObj.model) : undefined,
        ts: new Date().toISOString(),
      };
      set((s) => {
        const curSess = s.chamberSessions[eid] || defaultChamberSession(eid);
        const alreadyHas = curSess.messages.some((m) => m.id === assistantTurn.id);
        return {
          chamberSessions: {
            ...s.chamberSessions,
            [eid]: {
              ...curSess,
              messages: alreadyHas ? curSess.messages : [...curSess.messages, assistantTurn],
              activeRunId: curSess.activeRunId === runId ? null : curSess.activeRunId,
              error: null,
              loaded: true,
            },
          },
        };
      });
      void get().refreshShadesStatus(true);
    } else if (run.kind === "decree") {
      set((s) => {
        const cur = s.activeDecree;
        const stages = Array.isArray(resObj.stages)
          ? (resObj.stages as ActiveDecreeState["stages"])
          : cur?.stages || [];
        return {
          activeDecree: {
            decree_id: String(resObj.decree_id || cur?.decree_id || runId),
            runId,
            goal: String(resObj.goal || cur?.goal || run.requestPayload.goal || ""),
            pipeline: Array.isArray(resObj.participating_shades)
              ? (resObj.participating_shades as string[])
              : Array.isArray(resObj.pipeline)
              ? (resObj.pipeline as string[])
              : cur?.pipeline || [],
            stages,
            verdict: String(resObj.verdict || resObj.reply || cur?.verdict || ""),
            running: false,
            startedAtMs: cur?.startedAtMs ?? run.startedAtMs,
            activeStageStreamText: "",
            activeStageThinking: "",
            error: undefined,
            cancelled: false,
          },
        };
      });
      void get().refreshShadesStatus(true);
    } else if (run.kind === "trial" && run.entityId) {
      const shadeId = run.entityId;
      const trialRes = (resObj.trial_result || resObj) as Record<string, unknown>;
      const passed = Boolean(trialRes.passed ?? trialRes.ok);
      const offlineDeferred = Boolean(trialRes.offline_deferred || trialRes.deferred);
      set((s) => ({
        activeTrialByShade: {
          ...s.activeTrialByShade,
          [shadeId]: {
            runId,
            shadeId,
            phase: "completed",
            passed,
            offlineDeferred,
            resultText: String(
              trialRes.verdict || trialRes.summary || trialRes.reply || trialRes.message || ""
            ),
          },
        },
        ...(resObj.status ? { shadesStatus: resObj.status as ShadesStatusResponse } : {}),
      }));
      void get().refreshShadesStatus(true);
    } else if (run.kind === "conclave" || run.kind === "audience" || run.kind === "conclave_action") {
      const meeting = (resObj.meeting || null) as MeetingRecord | null;
      const mid = String(meeting?.id || resObj.meeting_id || run.meetingId || "");
      if (mid && meeting) {
        set((s) => {
          const exists = s.meetingsCache.some((m) => m.id === mid);
          const nextMeetings = exists
            ? s.meetingsCache.map((m) => (m.id === mid ? meeting : m))
            : [meeting, ...s.meetingsCache];
          return {
            meetingsCache: nextMeetings,
            liveConclaves: {
              ...s.liveConclaves,
              [mid]: hydrateLiveConclaveFromRecord(s.liveConclaves[mid], meeting, runId),
            },
            liveMeetingTranscript: {
              ...s.liveMeetingTranscript,
              [mid]: Array.isArray(meeting.transcript) ? meeting.transcript : s.liveMeetingTranscript[mid] || [],
            },
          };
        });
      } else if (mid) {
        set((s) => {
          const cur = s.liveConclaves[mid];
          if (!cur) return s;
          return {
            liveConclaves: {
              ...s.liveConclaves,
              [mid]: { ...cur, status: "completed", activeSpeakerId: null, activeTurnDelta: "" },
            },
          };
        });
      }
      void get().refreshConclaves(lastConclaveQueryParams, true);
      void get().refreshChronicle(undefined, true);
      void get().refreshShadesStatus(true);
    } else if (run.kind === "tot") {
      const tree = (resObj.result || (resObj.run_id ? resObj : null)) as CelestiaTreeRun | null;
      if (tree) {
        set((s) => {
          const nextRuns = [tree, ...s.totRuns.filter((r) => r.run_id !== tree.run_id)];
          return {
            totRuns: nextRuns,
            activeTree: tree,
            selectedTreeNodeId: tree.winner_id || tree.nodes?.[0]?.id || null,
          };
        });
        // If initiated from main chat Composer with persistChat, append synthesis to the originating thread
        if (run.requestPayload.persistChat) {
          const targetTid = String(run.requestPayload.threadId || get().runtime.active_thread_id || "default");
          const conf = typeof tree.confidence === "number" ? ` (**Confidence: ${tree.confidence}%**)` : "";
          const md =
            tree.synthesis_md ||
            "Celestia Tree-of-Thought completed. Open Canvas to inspect the Reasoning Tree.";
          get().appendLocalMessages(
            [
              {
                id: `local_celestia_a_${runId}`,
                role: "assistant",
                content: `### Logos · Tree-of-Thought Synthesis${conf}\n\n${md}`,
                provider: "celestia",
                model: "tree-of-thought",
                created_at: new Date().toISOString(),
                shade_meta: {
                  entity_id: "reason",
                  shade_id: "reason",
                  name: "Logos",
                  title: "Shade of Reason",
                  accent: "#60a5fa",
                  medallion_url: "/entities/logos.png",
                  mood_state: "focused",
                  tier: "deep",
                  mode: "solo",
                },
              },
            ],
            targetTid
          );
        }
      }
      void get().refreshTotHistory(true);
    } else if (run.kind === "arena") {
      const rawArena = (resObj.result || (resObj.verdict ? resObj : null)) as ArenaRunResult | null;
      if (rawArena) {
        const norm = normalizeArenaRun(rawArena);
        set((s) => ({
          arenaRuns: [norm, ...s.arenaRuns.filter((r) => r.run_id !== norm.run_id)],
          activeArena: norm,
        }));
      }
      void get().refreshArenaHistory(true);
    } else if (run.kind === "evolver") {
      if (resObj.status && typeof resObj.status === "object") {
        set({ evolverStatus: resObj.status as EvolverStatus });
      }
      void get().refreshEvolver(true);
    } else if (run.kind === "ouroboros") {
      set({ ouroborosNotice: "Ouroboros 4-phase metabolism cycle completed." });
      void get().refreshOuroboros(true);
    } else if (run.kind === "immune") {
      const inner = (resObj.result && typeof resObj.result === "object"
        ? resObj.result
        : resObj) as Record<string, unknown>;
      const healedCount = Number(
        inner.healed_count ??
          inner.actions_applied ??
          inner.healed ??
          (Array.isArray(inner.actions) ? inner.actions.length : 0) ??
          0
      );
      set({
        ouroborosNotice: `Immune auto-heal complete (${Number.isFinite(healedCount) ? healedCount : 0} actions applied).`,
      });
      void get().refreshOuroboros(true);
    } else if (run.kind === "sentinel") {
      set({ ouroborosNotice: "Capability Sentinel benchmark finished." });
      void get().refreshOuroboros(true);
    } else if (run.kind === "oversight" || run.kind === "pulse") {
      if (resObj.status && typeof resObj.status === "object") {
        set({ autonomyStatus: resObj.status as CelestiaAutonomyStatus });
      }
      void get().refreshAutonomyDrawer(true);
      void get().refreshShadesStatus(true);
    }

    if (!hasActiveRuns()) {
      stopFallbackPoller();
    }
  };

  const commitCelestiaJobFailed = (
    runId: string,
    errMsg: string,
    timedOut = false
  ) => {
    flushCelestiaDeltas(runId);
    const curRun = get().celestiaRuns[runId];
    if (curRun && isCelestiaPhaseTerminal(curRun.phase)) return;
    runAbortControllers.delete(runId);
    const now = Date.now();
    const nextPhase: CelestiaRunPhase = timedOut ? "timed_out" : "errored";

    set((s) => {
      const existing = s.celestiaRuns[runId];
      if (!existing) return s;
      const updated: CelestiaRunRecord = {
        ...existing,
        phase: nextPhase,
        finishedAtMs: now,
        lastEventAtMs: now,
        stalled: false,
        error: errMsg,
        statusDetail: errMsg,
      };
      const patch: Partial<CelestiaSlice> = {
        celestiaRuns: { ...s.celestiaRuns, [runId]: updated },
      };

      if (existing.kind === "chamber" && existing.entityId) {
        const eid = existing.entityId;
        const sess = s.chamberSessions[eid] || defaultChamberSession(eid);
        const origTask = String(existing.requestPayload.task || "");
        patch.chamberSessions = {
          ...s.chamberSessions,
          [eid]: {
            ...sess,
            activeRunId: sess.activeRunId === runId ? null : sess.activeRunId,
            error: errMsg,
            draft: !sess.draft && origTask ? origTask : sess.draft,
          },
        };
      }
      if (
        existing.kind === "decree" &&
        s.activeDecree &&
        (s.activeDecree.runId === runId || s.activeDecree.decree_id === runId)
      ) {
        patch.activeDecree = {
          ...s.activeDecree,
          running: false,
          error: errMsg,
        };
      }
      if (existing.kind === "trial" && existing.entityId) {
        patch.activeTrialByShade = {
          ...s.activeTrialByShade,
          [existing.entityId]: {
            runId,
            shadeId: existing.entityId,
            phase: nextPhase,
            error: errMsg,
          },
        };
      }
      if (existing.meetingId && s.liveConclaves[existing.meetingId]) {
        delete pendingConclaveDeltas[existing.meetingId];
        const curC = s.liveConclaves[existing.meetingId];
        patch.liveConclaves = {
          ...s.liveConclaves,
          [existing.meetingId]: {
            ...curC,
            status: "errored",
            activeSpeakerId: null,
            activeTurnDelta: "",
          },
        };
      }
      return patch;
    });

    if (!hasActiveRuns()) {
      stopFallbackPoller();
    }
  };

  const commitCelestiaJobCancelled = (
    runId: string,
    statusDetail = "Cancelled"
  ) => {
    flushCelestiaDeltas(runId);
    const controller = runAbortControllers.get(runId);
    if (controller) {
      controller.abort();
      runAbortControllers.delete(runId);
    }

    const now = Date.now();
    set((s) => {
      const cur = s.celestiaRuns[runId];
      if (!cur) return s;
      // Preserve other terminal outcomes (e.g. already completed), while allowing idempotent
      // re-settlement if already marked cancelled (e.g. resync/WS echo after optimistic cancel).
      if (isCelestiaPhaseTerminal(cur.phase) && cur.phase !== "cancelled") {
        return s;
      }

      const cancelledRun: CelestiaRunRecord = {
        ...cur,
        phase: "cancelled",
        finishedAtMs: cur.finishedAtMs ?? now,
        lastEventAtMs: now,
        stalled: false,
        statusDetail: cur.phase === "cancelled" ? cur.statusDetail || statusDetail : statusDetail,
      };
      const patch: Partial<CelestiaSlice> = {
        celestiaRuns: { ...s.celestiaRuns, [runId]: cancelledRun },
      };

      if (cur.kind === "chamber" && cur.entityId) {
        const eid = cur.entityId;
        const sess = s.chamberSessions[eid] || defaultChamberSession(eid);
        const partialText = cur.streamText.trim();
        const cancelMsgId = `local_cancel_${runId}`;
        const hasCancelMsg = sess.messages.some((m) => m.id === cancelMsgId);
        const nextMsgs =
          partialText && !hasCancelMsg
            ? [
                ...sess.messages,
                {
                  id: cancelMsgId,
                  role: "assistant" as const,
                  entity_id: eid,
                  content: `${partialText}\n\n_(cancelled)_`,
                  ts: new Date().toISOString(),
                },
              ]
            : sess.messages;
        patch.chamberSessions = {
          ...s.chamberSessions,
          [eid]: {
            ...sess,
            messages: nextMsgs,
            activeRunId: sess.activeRunId === runId ? null : sess.activeRunId,
            error: null,
          },
        };
      }
      if (
        cur.kind === "decree" &&
        s.activeDecree &&
        (s.activeDecree.runId === runId || s.activeDecree.decree_id === runId)
      ) {
        patch.activeDecree = {
          ...s.activeDecree,
          running: false,
          cancelled: true,
        };
      }
      if (cur.kind === "trial" && cur.entityId) {
        patch.activeTrialByShade = {
          ...s.activeTrialByShade,
          [cur.entityId]: {
            runId,
            shadeId: cur.entityId,
            phase: "cancelled",
          },
        };
      }
      if (cur.meetingId && s.liveConclaves[cur.meetingId]) {
        delete pendingConclaveDeltas[cur.meetingId];
        patch.liveConclaves = {
          ...s.liveConclaves,
          [cur.meetingId]: {
            ...s.liveConclaves[cur.meetingId],
            status: "cancelled",
            activeSpeakerId: null,
            activeTurnDelta: "",
          },
        };
      }
      return patch;
    });

    if (!hasActiveRuns()) {
      stopFallbackPoller();
    }
  };

  // Generic helper to register & dispatch an async Celestia run cleanly
  const dispatchAsyncRun = async <TRes extends { ok?: boolean; accepted?: boolean; run_id?: string; meeting_id?: string }>(opts: {
    prefix: string;
    kind: CelestiaRunKind;
    label: string;
    entityId?: string;
    meetingId?: string;
    domain?: string;
    statusDetail: string;
    requestPayload: Record<string, unknown>;
    exec: (runId: string, signal: AbortSignal) => Promise<TRes>;
    onAccepted?: (runId: string, res: TRes) => void;
    onSyncResult?: (runId: string, res: TRes) => unknown;
  }): Promise<string | null> => {
    const runId = makeRunId(opts.prefix);
    const now = Date.now();
    const controller = new AbortController();
    runAbortControllers.set(runId, controller);

    const record: CelestiaRunRecord = {
      runId,
      kind: opts.kind,
      phase: "queued",
      label: opts.label,
      entityId: opts.entityId,
      meetingId: opts.meetingId,
      domain: opts.domain,
      requestPayload: opts.requestPayload,
      startedAtMs: now,
      lastEventAtMs: now,
      statusDetail: opts.statusDetail,
      steps: [],
      liveTraces: [],
      streamText: "",
      streamThinking: "",
      cancellable: true,
      stalled: false,
    };

    set((s) => upsertRun(s.celestiaRuns, s.celestiaRunOrder, record));
    ensureFallbackPoller();

    try {
      const res = await opts.exec(runId, controller.signal);
      if (controller.signal.aborted || get().celestiaRuns[runId]?.phase === "cancelled") {
        return runId;
      }
      if (res && res.accepted) {
        opts.onAccepted?.(runId, res);
        set((s) => {
          const cur = s.celestiaRuns[runId];
          if (!cur || isCelestiaPhaseTerminal(cur.phase)) return s;
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [runId]: {
                ...cur,
                phase: cur.phase === "queued" ? "connecting" : cur.phase,
                meetingId: res.meeting_id || cur.meetingId,
                lastEventAtMs: Date.now(),
                stalled: false,
              },
            },
          };
        });
        return runId;
      }
      // Synchronous HTTP 200 fallback (backward compat / test doubles without async_mode)
      const resultPayload = opts.onSyncResult ? opts.onSyncResult(runId, res) : res;
      commitCelestiaJobFinished(runId, resultPayload);
      return runId;
    } catch (err) {
      if (controller.signal.aborted || get().celestiaRuns[runId]?.phase === "cancelled") {
        return runId;
      }
      const msg = err instanceof Error ? err.message : String(err || "Request failed");
      const timedOut = /timed out|timeout/i.test(msg);
      commitCelestiaJobFailed(runId, msg, timedOut);
      return null;
    }
  };

  return {
    eventsWsConnected: false,
    celestiaPollingActive: false,
    lastCelestiaEventAtMs: 0,

    celestiaRuns: {},
    celestiaRunOrder: [],

    chamberSessions: {},
    activeChamberEntity: null,
    activeDecree: null,
    activeTrialByShade: {},
    liveConclaves: {},
    liveMeetingTranscript: {},

    shadesStatus: null,
    shadesLoading: false,
    shadesError: null,
    autonomyStatus: null,
    blackboardItems: [],
    auditEntries: [],
    oversightReports: [],
    meetingsCache: [],
    meetingsTotal: 0,
    meetingsStats: {},
    meetingsLoading: false,
    chronicleEvents: [],
    totRuns: [],
    activeTree: null,
    selectedTreeNodeId: null,
    totLoading: false,
    arenaRuns: [],
    activeArena: null,
    arenaLoading: false,
    foresightPredictions: [],
    foresightWeights: [],
    foresightLoading: false,
    evolverStatus: null,
    evolverLoading: false,
    ouroborosOverview: null,
    ouroborosLoading: false,
    ouroborosNotice: null,

    celestiaEventLog: [],

    setEventsWsConnected: (connected) => {
      set({ eventsWsConnected: connected });
      if (!connected && hasActiveRuns()) {
        ensureFallbackPoller();
      }
    },

    resyncCelestiaJobs: async () => {
      try {
        const res = await api.celestiaJobs(40, { timeoutMs: 12_000 });
        const jobs = Array.isArray(res.jobs) ? res.jobs : [];
        const completedToCommit: Array<{ runId: string; result: unknown }> = [];
        const failedToCommit: Array<{ runId: string; error: string; timedOut: boolean }> = [];
        const cancelledToCommit: Array<{ runId: string; statusDetail: string }> = [];

        set((s) => {
          let nextRuns = { ...s.celestiaRuns };
          let nextOrder = [...s.celestiaRunOrder];
          const nextChambers = { ...s.chamberSessions };
          let nextDecree = s.activeDecree;
          const nextConclaves = { ...s.liveConclaves };
          const nextLiveTranscript = { ...s.liveMeetingTranscript };

          for (const snap of jobs) {
            if (!snap || !snap.run_id) continue;
            const existing = nextRuns[snap.run_id];
            const merged = mergeServerSnapshotIntoRun(existing, snap);
            const up = upsertRun(nextRuns, nextOrder, merged);
            nextRuns = up.celestiaRuns;
            nextOrder = up.celestiaRunOrder;

            // Hydrate active chamber pointer
            if (merged.kind === "chamber" && merged.entityId && !isCelestiaPhaseTerminal(merged.phase)) {
              const curSess = nextChambers[merged.entityId] || defaultChamberSession(merged.entityId);
              nextChambers[merged.entityId] = {
                ...curSess,
                activeRunId: merged.runId,
              };
            }

            // Hydrate active decree from partial_data
            if (merged.kind === "decree" && !isCelestiaPhaseTerminal(merged.phase)) {
              const pd = (merged.partialData || {}) as Record<string, unknown>;
              const stages = Array.isArray(pd.stages)
                ? (pd.stages as ActiveDecreeState["stages"])
                : nextDecree?.runId === merged.runId
                ? nextDecree.stages
                : [];
              nextDecree = {
                decree_id: String(pd.decree_id || nextDecree?.decree_id || merged.runId),
                runId: merged.runId,
                goal: String(pd.goal || nextDecree?.goal || merged.label || ""),
                pipeline: Array.isArray(pd.pipeline)
                  ? (pd.pipeline as string[])
                  : nextDecree?.pipeline || [],
                stages,
                running: true,
                startedAtMs: merged.startedAtMs,
                activeStageIndex:
                  typeof pd.active_stage_index === "number"
                    ? pd.active_stage_index
                    : nextDecree?.activeStageIndex,
                activeStageShadeId: pd.active_stage_shade_id
                  ? String(pd.active_stage_shade_id)
                  : nextDecree?.activeStageShadeId,
                activeStageStreamText: merged.streamText || nextDecree?.activeStageStreamText || "",
                activeStageThinking: merged.streamThinking || nextDecree?.activeStageThinking || "",
                activeStageTraces: merged.liveTraces,
              };
            }

            // Hydrate live conclave from backend enriched meeting snapshot
            if (
              (merged.kind === "conclave" || merged.kind === "audience") &&
              merged.meetingId
            ) {
              const pd = (merged.partialData || {}) as Record<string, unknown>;
              const liveRec = pd.meeting as MeetingRecord | undefined;
              if (liveRec && liveRec.id) {
                nextConclaves[merged.meetingId] = hydrateLiveConclaveFromRecord(
                  nextConclaves[merged.meetingId],
                  liveRec,
                  merged.runId
                );
                if (Array.isArray(liveRec.transcript)) {
                  nextLiveTranscript[merged.meetingId] = liveRec.transcript;
                }
              }
            }

            if (snap.phase === "completed" && !committedRunIds.has(snap.run_id) && existing?.phase !== "cancelled") {
              completedToCommit.push({ runId: snap.run_id, result: snap.result });
            } else if (
              (snap.phase === "errored" || snap.phase === "timed_out") &&
              (!existing || !isCelestiaPhaseTerminal(existing.phase))
            ) {
              failedToCommit.push({
                runId: snap.run_id,
                error: String(snap.error || "Operation failed"),
                timedOut: snap.phase === "timed_out",
              });
            } else if (snap.phase === "cancelled") {
              cancelledToCommit.push({
                runId: snap.run_id,
                statusDetail: String(snap.status_detail || "Cancelled"),
              });
            }
          }

          return {
            celestiaRuns: nextRuns,
            celestiaRunOrder: nextOrder,
            chamberSessions: nextChambers,
            activeDecree: nextDecree,
            liveConclaves: nextConclaves,
            liveMeetingTranscript: nextLiveTranscript,
          };
        });

        for (const item of completedToCommit) {
          commitCelestiaJobFinished(item.runId, item.result);
        }
        for (const item of failedToCommit) {
          commitCelestiaJobFailed(item.runId, item.error, item.timedOut);
        }
        for (const item of cancelledToCommit) {
          commitCelestiaJobCancelled(item.runId, item.statusDetail);
        }

        if (hasActiveRuns()) {
          ensureFallbackPoller();
        } else {
          stopFallbackPoller();
        }
      } catch {
        // Ignore transient network failures during resync
      }
    },

    cancelCelestiaRun: async (runId) => {
      commitCelestiaJobCancelled(runId, "Cancelled by Sovereign");

      try {
        await api.cancelCelestiaJob(runId, { timeoutMs: 8_000 });
      } catch {
        // Already marked cancelled optimistically
      }
    },

    retryCelestiaRun: async (runId) => {
      const run = get().celestiaRuns[runId];
      if (!run) return;
      const req = run.requestPayload || {};
      switch (run.kind) {
        case "chamber":
          if (run.entityId && req.task) {
            await get().sendChamberMessage(run.entityId, String(req.task), {
              allowExiledDialogue: Boolean(req.allowExiledDialogue),
              sovereignAuthorized: Boolean(req.sovereignAuthorized),
              workspacePath: req.workspacePath ? String(req.workspacePath) : undefined,
            });
          }
          break;
        case "decree":
          if (req.goal) {
            await get().startDecree({
              goal: String(req.goal),
              shadeIds: Array.isArray(req.shadeIds) ? (req.shadeIds as string[]) : undefined,
              workspacePath: req.workspacePath ? String(req.workspacePath) : undefined,
              threadId: req.threadId ? String(req.threadId) : undefined,
            });
          }
          break;
        case "trial":
          if (run.entityId) {
            await get().startRedemptionTrial(
              run.entityId,
              req.customChallenge ? String(req.customChallenge) : undefined
            );
          }
          break;
        case "conclave":
          await get().startConclave({
            caller_id: String(req.caller_id || "reason"),
            invitee_ids: Array.isArray(req.invitee_ids) ? (req.invitee_ids as string[]) : [],
            topic: String(req.topic || ""),
            supervised: req.supervised !== undefined ? Boolean(req.supervised) : undefined,
            max_rounds: typeof req.max_rounds === "number" ? req.max_rounds : undefined,
            auto_approve: req.auto_approve !== undefined ? Boolean(req.auto_approve) : undefined,
          });
          break;
        case "audience":
          await get().startSovereignAudience({
            target_shade_ids: Array.isArray(req.target_shade_ids)
              ? (req.target_shade_ids as string[])
              : [],
            purpose: req.purpose ? String(req.purpose) : undefined,
            agenda: String(req.agenda || ""),
            reward_or_discipline:
              req.reward_or_discipline && typeof req.reward_or_discipline === "object"
                ? (req.reward_or_discipline as Record<string, unknown>)
                : undefined,
            auto_approve: req.auto_approve !== undefined ? Boolean(req.auto_approve) : undefined,
          });
          break;
        case "conclave_action":
          if (run.meetingId) {
            await get().interveneMeeting(run.meetingId, {
              action: String(req.action || "speak"),
              actor: req.actor ? String(req.actor) : undefined,
              target_shade_id: req.target_shade_id ? String(req.target_shade_id) : undefined,
              authority: req.authority ? String(req.authority) : undefined,
              transfer_to: req.transfer_to ? String(req.transfer_to) : undefined,
              statement: req.statement ? String(req.statement) : undefined,
              reason: req.reason ? String(req.reason) : undefined,
            });
          }
          break;
        case "tot":
          await get().startTreeOfThought({
            problem: String(req.problem || ""),
            branches: typeof req.branches === "number" ? req.branches : undefined,
            depth: typeof req.depth === "number" ? req.depth : undefined,
            verify: req.verify !== undefined ? Boolean(req.verify) : undefined,
            workspace: req.workspace ? String(req.workspace) : undefined,
            threadId: req.threadId ? String(req.threadId) : undefined,
            persistChat: Boolean(req.persistChat),
          });
          break;
        case "arena":
          await get().startArenaStressTest({
            target: String(req.target || ""),
            kind: (req.kind as "code" | "architecture" | "claim") || "architecture",
            test_code: req.test_code ? String(req.test_code) : undefined,
            threadId: req.threadId ? String(req.threadId) : undefined,
          });
          break;
        case "evolver":
          if (run.domain || req.domain) {
            await get().startEvolverDomain(String(run.domain || req.domain));
          }
          break;
        case "ouroboros":
          await get().startOuroborosCycle({
            trigger: req.trigger ? String(req.trigger) : "manual",
            workspacePath: req.workspacePath ? String(req.workspacePath) : undefined,
          });
          break;
        case "immune":
          await get().startImmuneHeal();
          break;
        case "sentinel":
          await get().startSentinelBenchmark();
          break;
        case "oversight":
          await get().startOversightAudit({
            trigger: req.trigger ? String(req.trigger) : "manual",
            workspacePath: req.workspacePath ? String(req.workspacePath) : undefined,
          });
          break;
        case "pulse":
          await get().startAutonomyPulse({
            kind: (req.kind as "shade" | "conclave") || "shade",
            shade_id: req.shade_id ? String(req.shade_id) : undefined,
            caller_id: req.caller_id ? String(req.caller_id) : undefined,
            invitee_ids: Array.isArray(req.invitee_ids) ? (req.invitee_ids as string[]) : undefined,
            summary: req.summary ? String(req.summary) : undefined,
          });
          break;
      }
    },

    dismissCelestiaRun: (runId) => {
      set((s) => {
        const nextRuns = { ...s.celestiaRuns };
        delete nextRuns[runId];
        return {
          celestiaRuns: nextRuns,
          celestiaRunOrder: s.celestiaRunOrder.filter((id) => id !== runId),
        };
      });
    },

    clearFinishedCelestiaRuns: () => {
      set((s) => {
        const nextRuns: Record<string, CelestiaRunRecord> = {};
        const nextOrder: string[] = [];
        for (const id of s.celestiaRunOrder) {
          const r = s.celestiaRuns[id];
          if (r && !isCelestiaPhaseTerminal(r.phase)) {
            nextRuns[id] = r;
            nextOrder.push(id);
          }
        }
        return { celestiaRuns: nextRuns, celestiaRunOrder: nextOrder };
      });
    },

    clearCelestiaEventLog: () => set({ celestiaEventLog: [] }),

    // -----------------------------------------------------------------------
    // Chamber Sessions
    // -----------------------------------------------------------------------

    openChamberSession: (entityId) => {
      set((s) => ({
        activeChamberEntity: entityId,
        chamberSessions: s.chamberSessions[entityId]
          ? s.chamberSessions
          : { ...s.chamberSessions, [entityId]: defaultChamberSession(entityId) },
      }));
      void get().loadChamberHistory(entityId, false);
    },

    closeChamberSession: () => set({ activeChamberEntity: null }),

    setChamberDraft: (entityId, draft) => {
      set((s) => {
        const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
        return {
          chamberSessions: {
            ...s.chamberSessions,
            [entityId]: { ...cur, draft },
          },
        };
      });
    },

    loadChamberHistory: async (entityId, force = false) => {
      const existing = get().chamberSessions[entityId];
      if (!force && existing?.loaded) return;
      const nonce = nextNonce(`chamber:${entityId}`);
      set((s) => {
        const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
        return {
          chamberSessions: {
            ...s.chamberSessions,
            [entityId]: { ...cur, loading: !cur.loaded },
          },
        };
      });
      try {
        const res = await api.getEntityConversation(entityId);
        if (!isLatestNonce(`chamber:${entityId}`, nonce)) return;
        const msgs: ChamberTurn[] = Array.isArray(res.messages) ? res.messages : [];
        set((s) => {
          const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
          // Preserve in-flight optimistic user turn if activeRunId is currently running
          const activeOptimistic = cur.activeRunId
            ? cur.messages.filter((m) => m.id === `local_u_${cur.activeRunId}`)
            : [];
          const merged =
            activeOptimistic.length > 0 &&
            !msgs.some((m) => m.role === "user" && m.content === activeOptimistic[0].content)
              ? [...msgs, ...activeOptimistic]
              : msgs;
          return {
            chamberSessions: {
              ...s.chamberSessions,
              [entityId]: {
                ...cur,
                messages: merged,
                loaded: true,
                loading: false,
                error: null,
              },
            },
          };
        });
      } catch (err) {
        if (!isLatestNonce(`chamber:${entityId}`, nonce)) return;
        const msg = err instanceof Error ? err.message : "Failed to load conversation";
        set((s) => {
          const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
          return {
            chamberSessions: {
              ...s.chamberSessions,
              [entityId]: { ...cur, loading: false, error: msg },
            },
          };
        });
      }
    },

    sendChamberMessage: async (entityId, text, opts = {}) => {
      const clean = text.trim();
      if (!clean) return null;
      const ws = opts.workspacePath ?? get().runtime.active_workspace_path ?? "";
      const tid = get().runtime.active_thread_id || "default";
      const shadeName =
        entityId === "heavenly_principles"
          ? "The Heavenly Principles"
          : entityId === "athena"
          ? "Athena · Prime Minister"
          : get().shadesStatus?.shades?.[entityId]?.name || entityId;

      return dispatchAsyncRun({
        prefix: "chm",
        kind: "chamber",
        label: `Chamber · ${shadeName}`,
        entityId,
        statusDetail: `Invoking ${shadeName}...`,
        requestPayload: {
          entityId,
          task: clean,
          allowExiledDialogue: opts.allowExiledDialogue ?? true,
          sovereignAuthorized: opts.sovereignAuthorized ?? false,
          workspacePath: ws,
        },
        exec: (runId, signal) => {
          // Immediately insert optimistic user turn and clear draft
          const userTurn: ChamberTurn = {
            id: `local_u_${runId}`,
            role: "user",
            entity_id: entityId,
            content: clean,
            ts: new Date().toISOString(),
          };
          set((s) => {
            const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
            return {
              activeChamberEntity: s.activeChamberEntity || entityId,
              chamberSessions: {
                ...s.chamberSessions,
                [entityId]: {
                  ...cur,
                  messages: [...cur.messages, userTurn],
                  draft: "",
                  loaded: true,
                  activeRunId: runId,
                  error: null,
                },
              },
            };
          });
          return api.invokeShade(
            entityId,
            {
              task: clean,
              workspace_path: ws || undefined,
              thread_id: tid,
              allow_exiled_dialogue: opts.allowExiledDialogue ?? true,
              record_chamber: true,
              sovereign_authorized: opts.sovereignAuthorized ?? false,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          );
        },
      });
    },

    clearChamberHistory: async (entityId) => {
      await api.clearEntityConversation(entityId);
      set((s) => {
        const cur = s.chamberSessions[entityId] || defaultChamberSession(entityId);
        return {
          chamberSessions: {
            ...s.chamberSessions,
            [entityId]: { ...cur, messages: [], error: null, loaded: true },
          },
        };
      });
    },

    // -----------------------------------------------------------------------
    // Sovereign Decree & Tribunal
    // -----------------------------------------------------------------------

    startDecree: async ({ goal, shadeIds, workspacePath, threadId }) => {
      const clean = goal.trim();
      if (!clean) return null;
      const ws = workspacePath ?? get().runtime.active_workspace_path ?? "";
      const tid = threadId ?? get().runtime.active_thread_id ?? "default";
      const pipeline = Array.isArray(shadeIds) && shadeIds.length > 0 ? shadeIds : [];

      return dispatchAsyncRun({
        prefix: "dec",
        kind: "decree",
        label: `Sovereign Decree · ${clean.slice(0, 44)}`,
        entityId: "heavenly_principles",
        statusDetail: "Convening Sovereign Decree pipeline...",
        requestPayload: { goal: clean, shadeIds: pipeline, workspacePath: ws, threadId: tid },
        exec: (runId, signal) => {
          // Mount ActiveDecree Theatre immediately at t=0ms
          set({
            activeDecree: {
              decree_id: runId,
              runId,
              goal: clean,
              pipeline,
              stages: [],
              running: true,
              startedAtMs: Date.now(),
              activeStageIndex: 0,
              activeStageShadeId: pipeline[0],
              activeStageStreamText: "",
              activeStageThinking: "",
              activeStageTraces: [],
              error: undefined,
              cancelled: false,
            },
          });
          return api.issueDecree(
            {
              goal: clean,
              shade_ids: pipeline.length > 0 ? pipeline : undefined,
              workspace_path: ws || undefined,
              thread_id: tid,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          );
        },
        onAccepted: (runId, res) => {
          if (res.decree_id || Array.isArray(res.pipeline)) {
            set((s) => {
              if (!s.activeDecree || s.activeDecree.runId !== runId) return s;
              const nextPipe = Array.isArray(res.pipeline) && res.pipeline.length > 0
                ? res.pipeline
                : s.activeDecree.pipeline;
              return {
                activeDecree: {
                  ...s.activeDecree,
                  decree_id: res.decree_id || s.activeDecree.decree_id,
                  pipeline: nextPipe,
                  activeStageShadeId: s.activeDecree.activeStageShadeId || nextPipe[0],
                },
              };
            });
          }
        },
      });
    },

    dismissActiveDecree: () => set({ activeDecree: null }),

    runTribunalAction: async (payload) => {
      try {
        const res = await api.shadeTribunal(payload);
        if (res.status) {
          set({ shadesStatus: res.status });
        } else {
          void get().refreshShadesStatus(true);
        }
        return { ok: Boolean(res.ok), edict: res.edict };
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Tribunal action failed";
        return { ok: false, error: msg };
      }
    },

    startRedemptionTrial: async (shadeId, customChallenge) => {
      const shadeName = get().shadesStatus?.shades?.[shadeId]?.name || shadeId;
      return dispatchAsyncRun({
        prefix: "tri",
        kind: "trial",
        label: `Redemption Trial · ${shadeName}`,
        entityId: shadeId,
        statusDetail: `Conducting Redemption Trial for ${shadeName}...`,
        requestPayload: { shadeId, customChallenge },
        exec: (runId, signal) => {
          set((s) => ({
            activeTrialByShade: {
              ...s.activeTrialByShade,
              [shadeId]: { runId, shadeId, phase: "queued" },
            },
          }));
          return api.shadeTribunal(
            {
              action: "redemption_trial",
              shade_id: shadeId,
              custom_challenge: customChallenge || undefined,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          );
        },
      });
    },

    clearActiveTrial: (shadeId) => {
      set((s) => {
        const next = { ...s.activeTrialByShade };
        delete next[shadeId];
        return { activeTrialByShade: next };
      });
    },

    // -----------------------------------------------------------------------
    // Conclaves & Sovereign Audiences
    // -----------------------------------------------------------------------

    startConclave: async (payload) => {
      const cleanTopic = payload.topic.trim();
      if (!cleanTopic) return null;
      return dispatchAsyncRun({
        prefix: "cnc",
        kind: "conclave",
        label: `Conclave · ${cleanTopic.slice(0, 44)}`,
        entityId: payload.caller_id,
        statusDetail: "Dispatching conclave invitations...",
        requestPayload: { ...payload, topic: cleanTopic },
        exec: (runId, signal) =>
          api.callShadeMeeting(
            {
              ...payload,
              topic: cleanTopic,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
        onAccepted: (runId, res) => {
          const mid = res.meeting_id || res.meeting?.id;
          if (mid) {
            set((s) => ({
              selectedMeetingId: mid,
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: s.liveConclaves[mid] || {
                  meetingId: mid,
                  runId,
                  mode: payload.supervised ? "supervised_conclave" : "unsupervised_conclave",
                  topic: cleanTopic,
                  callerId: payload.caller_id,
                  inviteeIds: payload.invitee_ids,
                  supervised: Boolean(payload.supervised),
                  rsvps: {},
                  turns: [],
                  interventions: [],
                  activeSpeakerId: null,
                  activeRound: 1,
                  maxRounds: payload.max_rounds ?? 3,
                  activeTurnSeq: null,
                  activeTurnDelta: "",
                  status: "inviting",
                },
              },
            }));
          }
        },
      });
    },

    startSovereignAudience: async (payload) => {
      const cleanAgenda = payload.agenda.trim();
      if (!cleanAgenda) return null;
      return dispatchAsyncRun({
        prefix: "aud",
        kind: "audience",
        label: `Sovereign Audience · ${cleanAgenda.slice(0, 40)}`,
        entityId: "heavenly_principles",
        statusDetail: "Summoning Shades to Sovereign Audience...",
        requestPayload: { ...payload, agenda: cleanAgenda },
        exec: (runId, signal) =>
          api.conveneSovereignAudience(
            {
              ...payload,
              agenda: cleanAgenda,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
        onAccepted: (runId, res) => {
          const mid = res.meeting_id || res.meeting?.id;
          if (mid) {
            set((s) => ({
              selectedMeetingId: mid,
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: s.liveConclaves[mid] || {
                  meetingId: mid,
                  runId,
                  mode: "sovereign_audience",
                  topic: cleanAgenda,
                  callerId: "heavenly_principles",
                  inviteeIds: payload.target_shade_ids,
                  supervised: true,
                  rsvps: {},
                  turns: [],
                  interventions: [],
                  activeSpeakerId: null,
                  activeRound: 1,
                  maxRounds: 2,
                  activeTurnSeq: null,
                  activeTurnDelta: "",
                  status: "inviting",
                },
              },
            }));
          }
        },
      });
    },

    interveneMeeting: async (meetingId, payload) => {
      const isHeavy =
        payload.action === "approve_accord" ||
        payload.action === "speak" ||
        payload.action === "sovereign_review";

      if (isHeavy) {
        const runId = await dispatchAsyncRun({
          prefix: "int",
          kind: "conclave_action",
          label: `Conclave ${payload.action.replace(/_/g, " ")}`,
          meetingId,
          entityId: payload.target_shade_id || payload.actor || "heavenly_principles",
          statusDetail: `Executing ${payload.action.replace(/_/g, " ")}...`,
          requestPayload: { meetingId, ...payload },
          exec: (rid, signal) =>
            api.interveneShadeMeeting(
              meetingId,
              { ...payload, run_id: rid, async_mode: true },
              { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
            ),
        });
        return { ok: Boolean(runId), runId: runId || undefined };
      }

      try {
        const reqOpts =
          payload.action === "user_message" || payload.action === "hp_arbitrate"
            ? { timeoutMs: 90_000 }
            : undefined;
        const res = await api.interveneShadeMeeting(meetingId, payload, reqOpts);
        if (res.meeting) {
          const meeting = res.meeting;
          set((s) => ({
            meetingsCache: s.meetingsCache.some((m) => m.id === meeting.id)
              ? s.meetingsCache.map((m) => (m.id === meeting.id ? meeting : m))
              : [meeting, ...s.meetingsCache],
            liveConclaves: s.liveConclaves[meeting.id]
              ? {
                  ...s.liveConclaves,
                  [meeting.id]: hydrateLiveConclaveFromRecord(s.liveConclaves[meeting.id], meeting),
                }
              : s.liveConclaves,
          }));
        }
        void get().refreshConclaves(lastConclaveQueryParams, true);
        void get().refreshShadesStatus(true);
        const ivFruit =
          typeof res.fruit_summary === "string" && res.fruit_summary.trim()
            ? res.fruit_summary
            : typeof res.intervention?.fruit_summary === "string"
            ? String(res.intervention.fruit_summary)
            : undefined;
        return {
          ok: Boolean(res.ok),
          liveQueued: Boolean(res.live_queued),
          meeting: res.meeting,
          fruitSummary: ivFruit,
          intervention: res.intervention,
          error: res.error,
        };
      } catch (err) {
        return { ok: false, error: err instanceof Error ? err.message : "Intervention failed" };
      }
    },

    loadMeetingDetail: async (meetingId) => {
      try {
        const res = await api.getShadeMeeting(meetingId);
        if (res.meeting) {
          const meeting = res.meeting;
          set((s) => ({
            meetingsCache: s.meetingsCache.some((m) => m.id === meeting.id)
              ? s.meetingsCache.map((m) => (m.id === meeting.id ? meeting : m))
              : [meeting, ...s.meetingsCache],
            liveConclaves:
              meeting.status === "inviting" || meeting.status === "in_progress"
                ? {
                    ...s.liveConclaves,
                    [meeting.id]: hydrateLiveConclaveFromRecord(s.liveConclaves[meeting.id], meeting),
                  }
                : s.liveConclaves,
          }));
          return meeting;
        }
      } catch {
        // ignore
      }
      return null;
    },

    // -----------------------------------------------------------------------
    // Reasoning Labs: ToT, Arena, Foresight, Evolver
    // -----------------------------------------------------------------------

    startTreeOfThought: async (payload) => {
      const clean = payload.problem.trim();
      if (!clean) return null;
      const ws = payload.workspace ?? get().runtime.active_workspace_path ?? "";
      const tid = payload.threadId ?? get().runtime.active_thread_id ?? "default";
      const verifyCode = payload.verify ?? payload.verify_code ?? true;

      return dispatchAsyncRun({
        prefix: "tot",
        kind: "tot",
        label: `Tree-of-Thought · ${clean.slice(0, 42)}`,
        entityId: "reason",
        statusDetail: `Expanding ${payload.branches ?? 3} branches (depth ${payload.depth ?? 2})...`,
        requestPayload: {
          problem: clean,
          branches: payload.branches ?? 3,
          depth: payload.depth ?? 2,
          verify: verifyCode,
          workspace: ws,
          threadId: tid,
          persistChat: Boolean(payload.persistChat),
        },
        exec: (runId, signal) =>
          api.celestiaReason(
            {
              problem: clean,
              branches: payload.branches ?? 3,
              depth: payload.depth ?? 2,
              verify_code: verifyCode,
              workspace: ws || undefined,
              thread_id: tid,
              persist_chat: Boolean(payload.persistChat),
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    setActiveTree: (tree) =>
      set({
        activeTree: tree,
        selectedTreeNodeId: tree?.winner_id || tree?.nodes?.[0]?.id || null,
      }),

    setSelectedTreeNodeId: (nodeId) => set({ selectedTreeNodeId: nodeId }),

    startArenaStressTest: async (payload) => {
      const clean = payload.target.trim();
      if (!clean) return null;
      const tid = payload.threadId ?? get().runtime.active_thread_id ?? "default";

      return dispatchAsyncRun({
        prefix: "arn",
        kind: "arena",
        label: `Arena · ${clean.slice(0, 46)}`,
        entityId: "death",
        statusDetail: "Launching parallel Blue vs Red team engagement...",
        requestPayload: {
          target: clean,
          kind: payload.kind || "architecture",
          test_code: payload.test_code || "",
          threadId: tid,
        },
        exec: (runId, signal) =>
          api.celestiaArenaRun(
            {
              target: clean,
              kind: payload.kind || "architecture",
              test_code: payload.test_code || undefined,
              thread_id: tid,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    setActiveArena: (arena) =>
      set({ activeArena: arena ? normalizeArenaRun(arena) : null }),

    submitForesightFeedback: async (payload) => {
      // Optimistically remove accepted/dismissed prediction from active list
      set((s) => ({
        foresightPredictions: s.foresightPredictions.filter((p) => p.id !== payload.prediction_id),
      }));
      try {
        const res = await api.celestiaForesightFeedback(payload);
        if (Array.isArray(res.weights)) {
          set({ foresightWeights: res.weights });
        }
      } catch {
        void get().refreshForesight(get().runtime.active_workspace_path || "", true);
      }
    },

    startEvolverDomain: async (domain) => {
      const clean = domain.trim();
      if (!clean) return null;
      return dispatchAsyncRun({
        prefix: "evo",
        kind: "evolver",
        label: `Prompt Evolver · ${clean}`,
        entityId: "life",
        domain: clean,
        statusDetail: `Mutating & benchmarking ${clean} prompt genome...`,
        requestPayload: { domain: clean },
        exec: (runId, signal) =>
          api.celestiaEvolverEvolve(
            { domain: clean, run_id: runId, async_mode: true },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    rollbackEvolverDomain: async (domain, targetGenomeId) => {
      try {
        const res = await api.celestiaEvolverRollback(domain, targetGenomeId);
        if (res.status) {
          set({ evolverStatus: res.status });
        } else {
          void get().refreshEvolver(true);
        }
        return Boolean(res.ok);
      } catch {
        return false;
      }
    },

    // -----------------------------------------------------------------------
    // Ouroboros, Immune, Governor, Sentinel & Sovereign Oversight
    // -----------------------------------------------------------------------

    startOuroborosCycle: async (opts = {}) => {
      const ws = opts.workspacePath ?? get().runtime.active_workspace_path ?? "";
      return dispatchAsyncRun({
        prefix: "our",
        kind: "ouroboros",
        label: "Ouroboros 4-Phase Metabolism",
        entityId: "life",
        statusDetail: "Starting 4-phase metabolism cycle...",
        requestPayload: { trigger: opts.trigger || "manual", workspacePath: ws },
        exec: (runId, signal) =>
          api.ouroborosRunCycle(
            {
              trigger: opts.trigger || "manual",
              workspace_path: ws || undefined,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    startImmuneHeal: async () => {
      return dispatchAsyncRun({
        prefix: "imm",
        kind: "immune",
        label: "Immune Auto-Heal",
        entityId: "life",
        statusDetail: "Scanning error clusters & applying remediations...",
        requestPayload: {},
        exec: (runId, signal) =>
          api.immuneHealNow(
            { run_id: runId, async_mode: true },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    startSentinelBenchmark: async () => {
      return dispatchAsyncRun({
        prefix: "snt",
        kind: "sentinel",
        label: "Capability Sentinel Benchmark",
        entityId: "death",
        statusDetail: "Running capability regression probes...",
        requestPayload: {},
        exec: (runId, signal) =>
          api.sentinelRun(
            { run_id: runId, async_mode: true },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    setOuroborosNotice: (msg) => set({ ouroborosNotice: msg }),

    updateOuroborosConfig: async (patch) => {
      set((s) => {
        if (!s.ouroborosOverview) return s;
        return {
          ouroborosOverview: {
            ...s.ouroborosOverview,
            ouroboros: { ...s.ouroborosOverview.ouroboros, ...patch },
          },
        };
      });
      await api.ouroborosConfig(patch);
      void get().refreshOuroboros(true);
    },

    updateConveyorConfig: async (patch) => {
      const res = await api.rsiConveyorConfig(patch);
      if (res.conveyor) {
        set((s) => {
          if (!s.ouroborosOverview) return s;
          return {
            ouroborosNotice: patch.reset_circuit_breaker
              ? "24/7 Conveyor circuit-breaker reset and resumed."
              : "Grand Architect Conveyor updated.",
            ouroborosOverview: {
              ...s.ouroborosOverview,
              darwinian: { ...(s.ouroborosOverview.darwinian || {}), conveyor: res.conveyor },
            },
          };
        });
      }
      void get().refreshOuroboros(true);
    },

    triggerConveyorRefill: async () => {
      const res = await api.rsiConveyorRefill({ async_mode: true });
      set((s) => ({
        ouroborosNotice: "Grand Architect sweep dispatched — stocking Celestia-First blueprints...",
        ...(s.ouroborosOverview && res.conveyor
          ? {
              ouroborosOverview: {
                ...s.ouroborosOverview,
                darwinian: { ...(s.ouroborosOverview.darwinian || {}), conveyor: res.conveyor },
              },
            }
          : {}),
      }));
      void get().refreshOuroboros(true);
    },

    triggerConveyorDrain: async () => {
      const res = await api.rsiConveyorDrain();
      set((s) => ({
        ouroborosNotice: res.ok
          ? "Conveyor wave drain triggered."
          : String((res.result as Record<string, unknown> | undefined)?.reason || "Conveyor drain skipped."),
        ...(s.ouroborosOverview && res.conveyor
          ? {
              ouroborosOverview: {
                ...s.ouroborosOverview,
                darwinian: { ...(s.ouroborosOverview.darwinian || {}), conveyor: res.conveyor },
              },
            }
          : {}),
      }));
      void get().refreshOuroboros(true);
    },

    manageConveyorItem: async (itemId, action, priority) => {
      const res = await api.rsiConveyorManageItem(itemId, { action, ...(priority != null ? { priority } : {}) });
      if (res.conveyor) {
        set((s) => {
          if (!s.ouroborosOverview) return s;
          return {
            ouroborosNotice: `Blueprint #${itemId}: ${action} applied.`,
            ouroborosOverview: {
              ...s.ouroborosOverview,
              darwinian: { ...(s.ouroborosOverview.darwinian || {}), conveyor: res.conveyor },
            },
          };
        });
      }
      void get().refreshOuroboros(true);
    },

    setGovernorMode: async (mode) => {
      // Optimistic update so UI reflects mode immediately (matches v10 Playwright expectation)
      set((s) => {
        if (!s.ouroborosOverview) return s;
        return {
          ouroborosOverview: {
            ...s.ouroborosOverview,
            governor: { ...s.ouroborosOverview.governor, mode },
          },
        };
      });
      await api.governorConfig({ mode });
      void get().refreshOuroboros(true);
    },

    saveGovernorBudget: async (budgetUsd) => {
      const val = Number(budgetUsd);
      if (!Number.isFinite(val) || val < 0) return;
      set((s) => ({
        ouroborosNotice: `Daily budget set to $${val.toFixed(2)}`,
        ...(s.ouroborosOverview
          ? {
              ouroborosOverview: {
                ...s.ouroborosOverview,
                governor: { ...s.ouroborosOverview.governor, daily_budget_usd: val },
              },
            }
          : {}),
      }));
      await api.governorConfig({ daily_budget_usd: val });
      void get().refreshOuroboros(true);
    },

    startOversightAudit: async (opts = {}) => {
      const ws = opts.workspacePath ?? get().runtime.active_workspace_path ?? "";
      return dispatchAsyncRun({
        prefix: "ovr",
        kind: "oversight",
        label: "Sovereign Oversight Audit",
        entityId: "heavenly_principles",
        statusDetail: "Auditing Shade ledger & pending accords...",
        requestPayload: { trigger: opts.trigger || "manual", workspacePath: ws },
        exec: (runId, signal) =>
          api.celestiaRunOversight(
            {
              trigger: opts.trigger || "manual",
              workspace_path: ws || undefined,
              run_id: runId,
              async_mode: true,
            },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    startAutonomyPulse: async (payload) => {
      return dispatchAsyncRun({
        prefix: "pls",
        kind: "pulse",
        label:
          payload.kind === "conclave"
            ? "Autonomous Conclave Pulse"
            : `Shade Pulse · ${payload.shade_id || "auto"}`,
        entityId: payload.shade_id || payload.caller_id || "heavenly_principles",
        statusDetail:
          payload.kind === "conclave"
            ? "Triggering autonomous conclave pulse..."
            : "Triggering autonomous Shade work pulse...",
        requestPayload: { ...payload },
        exec: (runId, signal) =>
          api.celestiaTriggerPulse(
            { ...payload, run_id: runId, async_mode: true },
            { signal, timeoutMs: ASYNC_ACK_TIMEOUT_MS }
          ),
      });
    },

    updateAutonomyConfig: async (patch) => {
      try {
        const res = await api.celestiaAutonomyConfig(patch);
        if (res.status) {
          set((s) => ({
            autonomyStatus: res.status,
            shadesStatus: s.shadesStatus ? { ...s.shadesStatus, autonomy: res.status } : s.shadesStatus,
          }));
        }
      } catch {
        void get().refreshAutonomyDrawer(true);
      }
    },

    postBlackboardItem: async (payload) => {
      try {
        const res = await api.celestiaBlackboardAction(payload);
        if (res.ok) {
          void get().refreshAutonomyDrawer(true);
        }
        return Boolean(res.ok);
      } catch {
        return false;
      }
    },

    updateTokenSavings: async (patch) => {
      try {
        const res = await api.updateTokenSavings(patch);
        if (res.stats) {
          set((s) => ({
            shadesStatus: s.shadesStatus
              ? { ...s.shadesStatus, token_optimizer: res.stats }
              : s.shadesStatus,
          }));
        }
      } catch {
        void get().refreshShadesStatus(true);
      }
    },

    // -----------------------------------------------------------------------
    // Silent-capable Data Refreshers (monotonic nonce protected)
    // -----------------------------------------------------------------------

    refreshShadesStatus: async (silent = false) => {
      const nonce = nextNonce("shadesStatus");
      if (!silent && !get().shadesStatus) {
        set({ shadesLoading: true, shadesError: null });
      }
      try {
        const res = await api.shadesStatus();
        if (!isLatestNonce("shadesStatus", nonce)) return;
        set((s) => ({
          shadesStatus: res,
          autonomyStatus: res.autonomy ?? s.autonomyStatus,
          shadesLoading: false,
          shadesError: null,
        }));
      } catch (err) {
        if (!isLatestNonce("shadesStatus", nonce)) return;
        set({
          shadesLoading: false,
          shadesError: err instanceof Error ? err.message : "Failed to load Shades status",
        });
      }
    },

    refreshAutonomyDrawer: async (_silent = false) => {
      const nonce = nextNonce("autonomy");
      try {
        const [stRes, bbRes, auRes] = await Promise.all([
          api.celestiaAutonomyStatus().catch(() => null),
          api.celestiaBlackboardList({ limit: 40 }).catch(() => null),
          api.celestiaAuditList({ limit: 40, reports_limit: 12 }).catch(() => null),
        ]);
        if (!isLatestNonce("autonomy", nonce)) return;
        set((s) => ({
          autonomyStatus: stRes?.status ?? s.autonomyStatus,
          blackboardItems: Array.isArray(bbRes?.items) ? bbRes.items : s.blackboardItems,
          auditEntries: Array.isArray(auRes?.entries) ? auRes.entries : s.auditEntries,
          oversightReports: Array.isArray(auRes?.reports) ? auRes.reports : s.oversightReports,
        }));
      } catch {
        // Keep last good snapshot
      }
    },

    refreshAutonomyData: async (silent = false) => get().refreshAutonomyDrawer(silent),

    refreshConclaves: async (params, silent = false) => {
      lastConclaveQueryParams = params;
      const nonce = nextNonce("conclaves");
      if (!silent && get().meetingsCache.length === 0) {
        set({ meetingsLoading: true });
      }
      try {
        const res = await api.listShadeMeetings(params);
        if (!isLatestNonce("conclaves", nonce)) return;
        const list = Array.isArray(res.meetings) ? res.meetings : [];
        set((s) => ({
          meetingsCache: list,
          meetingsTotal: Number(res.total ?? list.length),
          meetingsStats: res.stats || {},
          meetingsLoading: false,
          selectedMeetingId: s.selectedMeetingId || list[0]?.id || "",
        }));
      } catch {
        if (!isLatestNonce("conclaves", nonce)) return;
        set({ meetingsLoading: false });
      }
    },

    refreshChronicle: async (params, _silent = false) => {
      const nonce = nextNonce("chronicle");
      try {
        const res = await api.shadeChronicle(params);
        if (!isLatestNonce("chronicle", nonce)) return;
        set({ chronicleEvents: Array.isArray(res.events) ? res.events : [] });
      } catch {
        // Keep last good snapshot
      }
    },

    refreshTotHistory: async (silent = false) => {
      const nonce = nextNonce("tot");
      if (!silent && get().totRuns.length === 0) {
        set({ totLoading: true });
      }
      try {
        const res = await api.celestiaHistory(20);
        if (!isLatestNonce("tot", nonce)) return;
        const runs = Array.isArray(res.runs) ? res.runs : [];
        set((s) => ({
          totRuns: runs,
          totLoading: false,
          activeTree: s.activeTree ?? runs[0] ?? null,
          selectedTreeNodeId:
            s.selectedTreeNodeId ??
            (s.activeTree ?? runs[0])?.winner_id ??
            (s.activeTree ?? runs[0])?.nodes?.[0]?.id ??
            null,
        }));
      } catch {
        if (!isLatestNonce("tot", nonce)) return;
        set({ totLoading: false });
      }
    },

    refreshArenaHistory: async (silent = false) => {
      const nonce = nextNonce("arena");
      if (!silent && get().arenaRuns.length === 0) {
        set({ arenaLoading: true });
      }
      try {
        const res = await api.celestiaArenaHistory(20);
        if (!isLatestNonce("arena", nonce)) return;
        const runs = (Array.isArray(res.runs) ? res.runs : []).map(normalizeArenaRun);
        set((s) => ({
          arenaRuns: runs,
          arenaLoading: false,
          activeArena: s.activeArena ?? runs[0] ?? null,
        }));
      } catch {
        if (!isLatestNonce("arena", nonce)) return;
        set({ arenaLoading: false });
      }
    },

    refreshForesight: async (workspace = "", silent = false) => {
      const nonce = nextNonce("foresight");
      if (!silent && get().foresightPredictions.length === 0) {
        set({ foresightLoading: true });
      }
      try {
        const res = await api.celestiaForesight(workspace, 8);
        if (!isLatestNonce("foresight", nonce)) return;
        set({
          foresightPredictions: Array.isArray(res.predictions) ? res.predictions : [],
          foresightWeights: Array.isArray(res.weights) ? res.weights : [],
          foresightLoading: false,
        });
      } catch {
        if (!isLatestNonce("foresight", nonce)) return;
        set({ foresightLoading: false });
      }
    },

    refreshEvolver: async (silent = false) => {
      const nonce = nextNonce("evolver");
      if (!silent && !get().evolverStatus) {
        set({ evolverLoading: true });
      }
      try {
        const res = await api.celestiaEvolverStatus();
        if (!isLatestNonce("evolver", nonce)) return;
        set({
          evolverStatus: {
            champions: Array.isArray(res.champions) ? res.champions : [],
            lineage_by_domain: res.lineage_by_domain || {},
            recent_runs: Array.isArray(res.recent_runs) ? res.recent_runs : [],
            total_generations: Number(res.total_generations || 0),
          },
          evolverLoading: false,
        });
      } catch {
        if (!isLatestNonce("evolver", nonce)) return;
        set({ evolverLoading: false });
      }
    },

    refreshOuroboros: async (silent = false) => {
      const nonce = nextNonce("ouroboros");
      if (!silent && !get().ouroborosOverview) {
        set({ ouroborosLoading: true });
      }
      try {
        const res = await api.ouroborosOverview();
        if (!isLatestNonce("ouroboros", nonce)) return;
        set({ ouroborosOverview: res, ouroborosLoading: false });
      } catch {
        if (!isLatestNonce("ouroboros", nonce)) return;
        set({ ouroborosLoading: false });
      }
    },

    // -----------------------------------------------------------------------
    // Unified Event Bus Handler (called by store.ts handleV6Event)
    // -----------------------------------------------------------------------

    handleCelestiaEvent: (topic, payload) => {
      if (!isCelestiaTopic(topic)) return false;

      const now = Date.now();
      const runId = payload.run_id ? String(payload.run_id) : "";

      // High-frequency token deltas: rAF-batched, NOT logged to event ring buffer
      if (topic === "celestia.stream.delta" || topic === "celestia.stream.thinking") {
        if (!runId) return true;
        const chunk = String(payload.delta ?? payload.text ?? "");
        if (!chunk) return true;
        const buf = pendingRunDeltas[runId] || { text: "", thinking: "" };
        if (topic === "celestia.stream.delta") buf.text += chunk;
        else buf.thinking += chunk;
        pendingRunDeltas[runId] = buf;
        scheduleDeltaFlush();
        return true;
      }

      if (topic === "celestia.meeting.turn_delta") {
        const mid = String(payload.meeting_id || "");
        const chunk = String(payload.delta ?? payload.text ?? "");
        if (!mid || !chunk) return true;
        const turnSeq =
          typeof payload.turn_seq === "number" ? payload.turn_seq : null;
        const curBuf = pendingConclaveDeltas[mid];
        const seqReset =
          curBuf && turnSeq !== null && curBuf.turnSeq !== null && turnSeq > curBuf.turnSeq;
        pendingConclaveDeltas[mid] = {
          speakerId: String(payload.speaker_id || curBuf?.speakerId || ""),
          round: Number(payload.round ?? curBuf?.round ?? 1),
          turnSeq: turnSeq ?? curBuf?.turnSeq ?? null,
          text: (seqReset ? "" : curBuf?.text || "") + chunk,
        };
        scheduleDeltaFlush();
        return true;
      }

      // Record lifecycle & domain events into the telemetry event log
      appendEventLog(topic, payload);

      // --- Unified job lifecycle topics ---
      if (topic === "celestia.job.started" && runId) {
        set((s) => {
          const existing = s.celestiaRuns[runId];
          if (existing && isCelestiaPhaseTerminal(existing.phase)) return s;
          const serverStartedMs = epochToMs(payload.started_at, 0);
          const mergedStartedAtMs =
            existing?.startedAtMs && serverStartedMs > 0
              ? Math.min(existing.startedAtMs, serverStartedMs)
              : serverStartedMs > 0
              ? serverStartedMs
              : existing?.startedAtMs ?? now;
          const next: CelestiaRunRecord = existing
            ? {
                ...existing,
                phase:
                  existing.phase === "queued" || existing.phase === "connecting"
                    ? coerceRunPhase(payload.phase, "thinking")
                    : existing.phase,
                label: String(payload.label || existing.label),
                entityId: payload.entity_id ? String(payload.entity_id) : existing.entityId,
                meetingId: payload.meeting_id ? String(payload.meeting_id) : existing.meetingId,
                domain: payload.domain ? String(payload.domain) : existing.domain,
                startedAtMs: mergedStartedAtMs,
                statusDetail: String(payload.status_detail || existing.statusDetail || "Running..."),
                lastEventAtMs: now,
                stalled: false,
              }
            : {
                runId,
                kind: coerceRunKind(payload.kind, "chamber"),
                phase: coerceRunPhase(payload.phase, "thinking"),
                label: String(payload.label || payload.kind || "Celestia Operation"),
                entityId: payload.entity_id ? String(payload.entity_id) : undefined,
                meetingId: payload.meeting_id ? String(payload.meeting_id) : undefined,
                domain: payload.domain ? String(payload.domain) : undefined,
                requestPayload: {},
                startedAtMs: epochToMs(payload.started_at, now),
                lastEventAtMs: now,
                statusDetail: String(payload.status_detail || "Running..."),
                steps: [],
                liveTraces: [],
                streamText: "",
                streamThinking: "",
                cancellable: true,
                stalled: false,
              };
          return upsertRun(s.celestiaRuns, s.celestiaRunOrder, next);
        });
        ensureFallbackPoller();
        return true;
      }

      if (topic === "celestia.job.progress" && runId) {
        set((s) => {
          const cur = s.celestiaRuns[runId];
          if (!cur || isCelestiaPhaseTerminal(cur.phase)) return s;
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [runId]: {
                ...cur,
                phase: payload.phase ? coerceRunPhase(payload.phase, cur.phase) : cur.phase,
                statusDetail: payload.status_detail
                  ? String(payload.status_detail)
                  : cur.statusDetail,
                steps: Array.isArray(payload.steps)
                  ? (payload.steps as CelestiaRunStep[])
                  : cur.steps,
                partialData:
                  payload.partial_data && typeof payload.partial_data === "object"
                    ? { ...(cur.partialData || {}), ...(payload.partial_data as Record<string, unknown>) }
                    : cur.partialData,
                lastEventAtMs: now,
                stalled: false,
              },
            },
          };
        });
        return true;
      }

      if (topic === "celestia.stream.tool" && runId) {
        const trace = (payload.trace || payload) as Record<string, unknown>;
        const toolName = String(trace.tool_name || trace.tool || "tool");
        const traceId = String(
          trace.trace_id || `tr_${now}_${Math.random().toString(36).slice(2, 6)}`
        );
        const argsPreview =
          typeof trace.args_preview === "string"
            ? trace.args_preview
            : trace.args && typeof trace.args === "object"
            ? JSON.stringify(trace.args).slice(0, 160)
            : "";
        const toolTrace: ToolTrace = {
          trace_id: traceId,
          tool_name: toolName,
          status: String(trace.status || "running"),
          args_preview: argsPreview,
          summary: String(trace.summary || ""),
          output_preview: String(trace.output_preview || trace.preview || ""),
          duration_ms:
            typeof trace.duration_ms === "number" && Number.isFinite(trace.duration_ms)
              ? trace.duration_ms
              : 0,
          ts: typeof trace.ts === "number" ? trace.ts : now / 1000,
        };
        const upsertTrace = (list: ToolTrace[], limit: number): ToolTrace[] => {
          const idx = list.findIndex((t) => t.trace_id === toolTrace.trace_id);
          if (idx >= 0) {
            const next = [...list];
            next[idx] = toolTrace;
            return next;
          }
          return [...list, toolTrace].slice(-limit);
        };
        set((s) => {
          const cur = s.celestiaRuns[runId];
          if (!cur || isCelestiaPhaseTerminal(cur.phase)) return s;
          const nextTraces = upsertTrace(cur.liveTraces, 40);
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [runId]: {
                ...cur,
                phase: "tool_activity",
                statusDetail: `Tool: ${toolTrace.tool_name} (${toolTrace.status || "running"})`,
                liveTraces: nextTraces,
                lastEventAtMs: now,
                stalled: false,
              },
            },
            ...(s.activeDecree && s.activeDecree.running && s.activeDecree.runId === runId
              ? {
                  activeDecree: {
                    ...s.activeDecree,
                    activeStageTraces: upsertTrace(s.activeDecree.activeStageTraces || [], 25),
                  },
                }
              : {}),
          };
        });
        return true;
      }

      if (topic === "celestia.job.finished" && runId) {
        commitCelestiaJobFinished(runId, payload.result);
        return true;
      }

      if (topic === "celestia.job.failed" && runId) {
        const errMsg = String(payload.error || "Operation failed");
        const timedOut = String(payload.phase || "") === "timed_out" || /timed out|ceiling/i.test(errMsg);
        commitCelestiaJobFailed(runId, errMsg, timedOut);
        return true;
      }

      if (topic === "celestia.job.cancelled" && runId) {
        commitCelestiaJobCancelled(runId, String(payload.status_detail || "Cancelled"));
        return true;
      }

      // --- Sovereign Decree lifecycle ---
      if (topic === "celestia.shade.decree_started") {
        const decreeId = String(payload.decree_id || runId || "");
        const pipeline = Array.isArray(payload.pipeline) ? (payload.pipeline as string[]) : [];
        set((s) => {
          const prev = s.activeDecree;
          const sameRun = Boolean(prev && ((runId && prev.runId === runId) || (decreeId && prev.decree_id === decreeId)));
          return {
            activeDecree: {
              decree_id: decreeId || prev?.decree_id || "",
              runId: runId || prev?.runId,
              goal: String(payload.goal || prev?.goal || ""),
              pipeline: pipeline.length > 0 ? pipeline : prev?.pipeline || [],
              stages: sameRun ? prev?.stages || [] : [],
              running: true,
              startedAtMs: sameRun ? prev?.startedAtMs ?? now : now,
              activeStageIndex: sameRun ? prev?.activeStageIndex ?? 0 : 0,
              activeStageShadeId: pipeline[0] || prev?.activeStageShadeId,
              activeStageStreamText: sameRun ? prev?.activeStageStreamText || "" : "",
              activeStageThinking: sameRun ? prev?.activeStageThinking || "" : "",
              activeStageTraces: sameRun ? prev?.activeStageTraces || [] : [],
            },
          };
        });
        return true;
      }

      if (topic === "celestia.shade.decree_stage_started") {
        const stageIdx = Number(payload.stage_index ?? 0);
        const shadeId = String(payload.shade_id || "");
        const total = Number(payload.total_stages ?? 0);
        set((s) => {
          const cur = s.activeDecree;
          const matchDecree =
            cur &&
            ((runId && cur.runId === runId) ||
              !payload.decree_id ||
              cur.decree_id === String(payload.decree_id));
          const nextDecree = matchDecree && cur
            ? {
                ...cur,
                decree_id: payload.decree_id ? String(payload.decree_id) : cur.decree_id,
                activeStageIndex: stageIdx,
                activeStageShadeId: shadeId,
                activeStageStreamText: "",
                activeStageThinking: "",
                activeStageTraces: [],
              }
            : cur;
          const curRun = runId ? s.celestiaRuns[runId] : undefined;
          return {
            activeDecree: nextDecree,
            ...(curRun && !isCelestiaPhaseTerminal(curRun.phase)
              ? {
                  celestiaRuns: {
                    ...s.celestiaRuns,
                    [runId]: {
                      ...curRun,
                      phase: "shade_stage" as CelestiaRunPhase,
                      statusDetail: `Stage ${stageIdx + 1}${total ? `/${total}` : ""}: ${shadeId}`,
                      lastEventAtMs: now,
                      stalled: false,
                    },
                  },
                }
              : {}),
          };
        });
        return true;
      }

      if (topic === "celestia.shade.decree_stage") {
        if (runId) flushCelestiaDeltas(runId);
        set((s) => {
          const cur = s.activeDecree;
          if (
            !cur ||
            (payload.decree_id &&
              cur.decree_id !== String(payload.decree_id) &&
              (!runId || cur.runId !== runId))
          ) {
            return s;
          }
          const stage = {
            stage_index: Number(payload.stage_index ?? cur.stages.length),
            shade_id: String(payload.shade_id || ""),
            actor: String(payload.actor || ""),
            name: String(payload.name || ""),
            mood_state: String(payload.mood_state || "focused"),
            stance: payload.stance ? String(payload.stance) : undefined,
            exiled_takeover: Boolean(payload.exiled_takeover),
            text: String(payload.text || ""),
            tool_calls: Number(payload.tool_calls || 0),
            ok: payload.ok !== undefined ? Boolean(payload.ok) : true,
          };
          return {
            activeDecree: {
              ...cur,
              decree_id: payload.decree_id ? String(payload.decree_id) : cur.decree_id,
              stages: upsertDecreeStage(cur.stages, stage),
              activeStageStreamText: "",
              activeStageThinking: "",
            },
          };
        });
        return true;
      }

      if (topic === "celestia.shade.decree_complete") {
        if (runId) flushCelestiaDeltas(runId);
        set((s) => {
          const cur = s.activeDecree;
          return {
            activeDecree: {
              decree_id: String(payload.decree_id || cur?.decree_id || ""),
              runId: runId || cur?.runId,
              goal: String(payload.goal || cur?.goal || ""),
              pipeline: Array.isArray(payload.participating_shades)
                ? (payload.participating_shades as string[])
                : cur?.pipeline || [],
              stages: Array.isArray(payload.stages)
                ? (payload.stages as ActiveDecreeState["stages"])
                : cur?.stages || [],
              verdict: String(payload.verdict || ""),
              running: false,
              startedAtMs: cur?.startedAtMs,
              activeStageStreamText: "",
              activeStageThinking: "",
            },
          };
        });
        void get().refreshShadesStatus(true);
        return true;
      }

      // --- Edict, Oversight, Autonomy & Blackboard ---
      if (topic === "celestia.edict.issued") {
        const edict = (payload.edict || {}) as Record<string, unknown>;
        pushToast({
          title: "Heavenly Edict Issued",
          body: String(edict.proclamation || "Tribunal action recorded.").slice(0, 140),
          accent: "#eab308",
          entity_id: String(edict.shade_id || "heavenly_principles"),
          action_label: "View Throne",
          target_tab: "throne",
          shade_id: edict.shade_id ? String(edict.shade_id) : undefined,
        });
        return true;
      }

      if (topic === "celestia.oversight.misuse_detected") {
        pushToast({
          title: "Sovereign Oversight Alert",
          body: `${String(payload.offending_shade_id || "Shade")} disciplined (${String(payload.discipline_action || "audit")}) — peer remediation dispatched.`,
          accent: "#f43f5e",
          entity_id: "heavenly_principles",
          action_label: "Inspect",
          target_tab: "throne",
          shade_id: payload.offending_shade_id ? String(payload.offending_shade_id) : undefined,
          durationMs: 5500,
        });
        return true;
      }

      if (topic === "celestia.oversight.remediation_completed") {
        pushToast({
          title: "Peer Remediation Complete",
          body: String(payload.verdict || "Remediation directive finished.").slice(0, 120),
          accent: "#34d399",
          entity_id: "heavenly_principles",
          action_label: "View Throne",
          target_tab: "throne",
          incrementUnread: false,
        });
        return true;
      }

      if (topic.startsWith("celestia.parliament.")) {
        if (topic === "celestia.parliament.law_enacted") {
          const law = (payload.law || {}) as Record<string, unknown>;
          pushToast({
            title: "Celestial Law Enacted",
            body: `${String(law.title || "Parliamentary Statute")} stamped by The Throne.`,
            entity_id: "heavenly_principles",
            action_label: "Open Parliament",
            target_tab: "parliament",
          });
        } else if (topic === "celestia.parliament.veto_overridden") {
          const law = (payload.law || {}) as Record<string, unknown>;
          const cr = (payload.crown || {}) as Record<string, unknown>;
          pushToast({
            title: "Throne Veto Overridden!",
            body: `${String(law.title || "Charter")} forced into law — Crown Authority: ${String(cr.crown_authority ?? "?")}/100 (${String(cr.sovereign_label || "")}).`,
            entity_id: "life",
            action_label: "Inspect Power",
            target_tab: "parliament",
          });
        } else if (topic === "celestia.parliament.veto_sustained") {
          const bill = (payload.bill || {}) as Record<string, unknown>;
          pushToast({
            title: "Throne Defeated Override",
            body: `Supermajority fell short on '${String(bill.title || "Charter")}' — Crown Authority holds.`,
            entity_id: "heavenly_principles",
            action_label: "View Vote",
            target_tab: "parliament",
          });
        } else if (topic === "celestia.parliament.complaint_ruled") {
          const cmp = (payload.complaint || {}) as Record<string, unknown>;
          const rul = (payload.ruling || {}) as Record<string, unknown>;
          pushToast({
            title: "Throne Complaint Ruling",
            body: `${String(cmp.complainant_name || "Shade")} vs ${String(cmp.accused_name || "Shade")}: ${String(rul.decision || "ruled").replace(/_/g, " ")}.`,
            entity_id: "heavenly_principles",
            action_label: "View Ruling",
            target_tab: "parliament",
          });
        } else {
          set((s) => ({ celestiaVersion: s.celestiaVersion + 1 }));
        }
        return true;
      }

      if (
        topic.startsWith("celestia.economy.") ||
        topic.startsWith("celestia.oversight.") ||
        topic.startsWith("celestia.autonomy.") ||
        topic.startsWith("celestia.blackboard.")
      ) {
        set((s) => ({ celestiaVersion: s.celestiaVersion + 1 }));
        return true;
      }

      // --- Conclave / Sovereign Audience Streaming ---
      if (topic === "celestia.meeting.invite") {
        const mid = String(payload.meeting_id || "");
        if (mid) {
          set((s) => {
            const prev = s.liveConclaves[mid];
            return {
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: {
                  meetingId: mid,
                  runId: runId || prev?.runId,
                  mode: String(payload.mode || prev?.mode || "unsupervised_conclave"),
                  topic: String(payload.topic || prev?.topic || ""),
                  callerId: String(payload.caller_id || prev?.callerId || "reason"),
                  inviteeIds: Array.isArray(payload.invitee_ids)
                    ? (payload.invitee_ids as string[])
                    : prev?.inviteeIds || [],
                  supervised: Boolean(payload.supervised ?? prev?.supervised),
                  rsvps: prev?.rsvps || {},
                  turns: prev?.turns || [],
                  interventions: prev?.interventions || [],
                  activeSpeakerId: prev?.activeSpeakerId || null,
                  activeRound: prev?.activeRound || 1,
                  maxRounds: Number(payload.max_rounds ?? prev?.maxRounds ?? 3),
                  activeTurnSeq: prev?.activeTurnSeq ?? null,
                  activeTurnDelta: prev?.activeTurnDelta || "",
                  status: prev?.status === "streaming" ? "streaming" : "inviting",
                  accord: prev?.accord ?? null,
                },
              },
            };
          });
        }
        return true;
      }

      if (topic === "celestia.meeting.rsvp") {
        const mid = String(payload.meeting_id || "");
        const sid = String(payload.shade_id || "");
        if (mid && sid) {
          const rsvp: MeetingRsvp = {
            decision: String(payload.decision || "accepted"),
            reply: String(payload.reply || ""),
            score: Number(payload.score ?? 1),
            ts: new Date().toISOString(),
          };
          set((s) => {
            const prev = s.liveConclaves[mid];
            if (!prev) return s;
            return {
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: { ...prev, rsvps: { ...prev.rsvps, [sid]: rsvp } },
              },
            };
          });
        }
        return true;
      }

      if (topic === "celestia.meeting.speaker_started") {
        const mid = String(payload.meeting_id || "");
        if (mid) {
          delete pendingConclaveDeltas[mid];
          const speakerId = String(payload.speaker_id || "");
          const round = Number(payload.round || 1);
          const turnSeq = typeof payload.turn_seq === "number" ? payload.turn_seq : null;
          set((s) => {
            const prev = s.liveConclaves[mid];
            const nextRunMap =
              runId && s.celestiaRuns[runId] && !isCelestiaPhaseTerminal(s.celestiaRuns[runId].phase)
                ? {
                    ...s.celestiaRuns,
                    [runId]: {
                      ...s.celestiaRuns[runId],
                      phase: "meeting_round" as CelestiaRunPhase,
                      statusDetail: `Round ${round} · ${speakerId} speaking...`,
                      lastEventAtMs: now,
                      stalled: false,
                    },
                  }
                : s.celestiaRuns;
            return {
              celestiaRuns: nextRunMap,
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: prev
                  ? {
                      ...prev,
                      status: "streaming",
                      activeSpeakerId: speakerId,
                      activeRound: round,
                      activeTurnSeq: turnSeq,
                      activeTurnDelta: "",
                    }
                  : {
                      meetingId: mid,
                      runId: runId || undefined,
                      mode: "unsupervised_conclave",
                      topic: String(payload.topic || `Conclave ${mid}`),
                      callerId: speakerId || "reason",
                      inviteeIds: [],
                      supervised: false,
                      rsvps: {},
                      turns: [],
                      interventions: [],
                      activeSpeakerId: speakerId,
                      activeRound: round,
                      maxRounds: 3,
                      activeTurnSeq: turnSeq,
                      activeTurnDelta: "",
                      status: "streaming",
                      accord: null,
                    },
              },
            };
          });
        }
        return true;
      }

      if (topic === "celestia.meeting.turn") {
        const mid = String(payload.meeting_id || "");
        if (mid) {
          delete pendingConclaveDeltas[mid];
          const turn: MeetingTurn = {
            round: Number(payload.round || 1),
            turn_seq: typeof payload.turn_seq === "number" ? payload.turn_seq : undefined,
            ts: String(payload.ts || new Date().toISOString()),
            speaker_id: String(payload.speaker_id || "reason"),
            mood_state: String(payload.mood_state || "focused"),
            stance: payload.stance ? String(payload.stance) : undefined,
            tier: String(payload.tier || "nano"),
            model: payload.model ? String(payload.model) : undefined,
            text: String(payload.text || ""),
          };
          set((s) => {
            const prevLive = s.liveConclaves[mid];
            const prevLegacy = s.liveMeetingTranscript[mid] || [];
            const nextLegacy = dedupeMeetingTurns(prevLegacy, turn);
            return {
              liveMeetingTranscript: { ...s.liveMeetingTranscript, [mid]: nextLegacy },
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: prevLive
                  ? {
                      ...prevLive,
                      status: "streaming",
                      turns: dedupeMeetingTurns(prevLive.turns, turn),
                      activeSpeakerId: null,
                      activeTurnDelta: "",
                    }
                  : {
                      meetingId: mid,
                      runId: runId || undefined,
                      mode: "unsupervised_conclave",
                      topic: String(payload.topic || `Conclave ${mid}`),
                      callerId: turn.speaker_id || "reason",
                      inviteeIds: [],
                      supervised: false,
                      rsvps: {},
                      turns: [turn],
                      interventions: [],
                      activeSpeakerId: null,
                      activeRound: turn.round,
                      maxRounds: 3,
                      activeTurnSeq: turn.turn_seq ?? null,
                      activeTurnDelta: "",
                      status: "streaming",
                      accord: null,
                    },
              },
            };
          });
        }
        return true;
      }

      if (topic === "celestia.meeting.intervened" || topic === "celestia.meeting.intervention") {
        const mid = String(payload.meeting_id || "");
        const iv = (payload.intervention || payload) as Record<string, unknown>;
        if (mid) {
          const entry: MeetingIntervention = {
            ts: String(iv.ts || new Date().toISOString()),
            actor: String(iv.actor || "heavenly_principles"),
            action: String(iv.action || "intervene"),
            target_shade_id: iv.target_shade_id ? String(iv.target_shade_id) : undefined,
            authority: iv.authority ? String(iv.authority) : undefined,
            transfer_to: iv.transfer_to ? String(iv.transfer_to) : undefined,
            statement: iv.statement ? String(iv.statement) : undefined,
            edict_text: iv.edict_text ? String(iv.edict_text) : undefined,
          };
          set((s) => {
            const prev = s.liveConclaves[mid];
            if (!prev) return s;
            return {
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: { ...prev, interventions: [...prev.interventions, entry] },
              },
            };
          });
        }
        return true;
      }

      if (topic === "celestia.meeting.closed") {
        const mid = String(payload.meeting_id || "");
        delete pendingConclaveDeltas[mid];
        const hasAccord = Boolean(payload.accord);
        if (mid) {
          set((s) => {
            const prev = s.liveConclaves[mid];
            if (!prev) return s;
            return {
              liveConclaves: {
                ...s.liveConclaves,
                [mid]: {
                  ...prev,
                  status: "completed",
                  activeSpeakerId: null,
                  activeTurnDelta: "",
                  accord: (payload.accord as MeetingAccord | null | undefined) ?? prev.accord,
                },
              },
            };
          });
        }
        pushToast({
          title: hasAccord ? "Conclave Accord Ready" : "Shade Conclave Closed",
          body: String(payload.topic || `Meeting ${mid} recorded.`).slice(0, 120),
          accent: "#eab308",
          entity_id: "heavenly_principles",
          action_label: hasAccord ? "Step In" : "Open Conclave",
          target_tab: "conclaves",
          meeting_id: mid,
        });
        return true;
      }

      // --- Reasoning Labs progress events (ToT, Arena, Ouroboros) ---
      if (topic === "celestia.tree.update" || topic === "celestia.tree.branch_done") {
        set((s) => {
          const targetId =
            runId ||
            s.celestiaRunOrder.find(
              (id) => s.celestiaRuns[id]?.kind === "tot" && !isCelestiaPhaseTerminal(s.celestiaRuns[id].phase)
            ) ||
            "";
          if (!targetId || !s.celestiaRuns[targetId]) return s;
          const cur = s.celestiaRuns[targetId];
          if (isCelestiaPhaseTerminal(cur.phase)) return s;
          const partialNodes = Array.isArray((cur.partialData || {}).nodes)
            ? [...((cur.partialData || {}).nodes as Array<Record<string, unknown>>)]
            : [];
          if (topic === "celestia.tree.branch_done") {
            const rawNode =
              payload.node && typeof payload.node === "object"
                ? (payload.node as Record<string, unknown>)
                : payload;
            const nid = String(rawNode.id || rawNode.node_id || "");
            if (nid) {
              const nodeObj = {
                id: nid,
                title: String(rawNode.title || nid),
                strategy: rawNode.strategy ? String(rawNode.strategy) : undefined,
                score: Number(rawNode.score ?? 0),
                depth: Number(rawNode.depth ?? 0),
                parent_id: rawNode.parent_id ? String(rawNode.parent_id) : null,
                pruned: Boolean(rawNode.pruned),
                verification_ok: rawNode.verification_ok ?? null,
              };
              const idx = partialNodes.findIndex((n) => String(n.id) === nid);
              if (idx >= 0) partialNodes[idx] = nodeObj;
              else partialNodes.push(nodeObj);
            }
          }
          const branchNode =
            payload.node && typeof payload.node === "object"
              ? (payload.node as Record<string, unknown>)
              : payload;
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [targetId]: {
                ...cur,
                phase: "tree_phase",
                statusDetail:
                  topic === "celestia.tree.branch_done"
                    ? `Branch ${String(branchNode.title || branchNode.id || branchNode.node_id || "")} · score ${branchNode.score ?? "?"}`
                    : `ToT: ${String(payload.phase || payload.status || "expanding")}`,
                partialData: {
                  ...(cur.partialData || {}),
                  phase: payload.phase || (cur.partialData || {}).phase,
                  nodes: partialNodes,
                },
                lastEventAtMs: now,
                stalled: false,
              },
            },
          };
        });
        return true;
      }

      if (topic === "arena.round.update" || topic === "arena.role.done") {
        set((s) => {
          const targetId =
            runId ||
            s.celestiaRunOrder.find(
              (id) => s.celestiaRuns[id]?.kind === "arena" && !isCelestiaPhaseTerminal(s.celestiaRuns[id].phase)
            ) ||
            "";
          if (!targetId || !s.celestiaRuns[targetId]) return s;
          const cur = s.celestiaRuns[targetId];
          if (isCelestiaPhaseTerminal(cur.phase)) return s;
          const pd: Record<string, unknown> = { ...(cur.partialData || {}) };
          if (topic === "arena.role.done") {
            const role = String(payload.role || "").toLowerCase();
            if (role === "blue") {
              pd.blue_done = true;
              pd.blue_defense = String(payload.summary || payload.text || "");
            } else if (role === "red") {
              pd.red_done = true;
              pd.red_attack = String(payload.summary || payload.text || "");
            }
          }
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [targetId]: {
                ...cur,
                phase: "arena_round",
                statusDetail:
                  topic === "arena.role.done"
                    ? `${String(payload.role || "Team").toUpperCase()} team completed`
                    : `Arena: ${String(payload.phase || payload.round || "engaged")}`,
                partialData: pd,
                lastEventAtMs: now,
                stalled: false,
              },
            },
          };
        });
        return true;
      }

      if (topic === "ouroboros.cycle.progress") {
        set((s) => {
          const targetId =
            runId ||
            s.celestiaRunOrder.find(
              (id) =>
                s.celestiaRuns[id]?.kind === "ouroboros" && !isCelestiaPhaseTerminal(s.celestiaRuns[id].phase)
            ) ||
            "";
          if (!targetId || !s.celestiaRuns[targetId]) return s;
          const cur = s.celestiaRuns[targetId];
          if (isCelestiaPhaseTerminal(cur.phase)) return s;
          return {
            celestiaRuns: {
              ...s.celestiaRuns,
              [targetId]: {
                ...cur,
                phase: "cycle_phase",
                statusDetail: `Ouroboros: ${String(payload.phase || "running")}`,
                partialData: { ...(cur.partialData || {}), ...payload },
                lastEventAtMs: now,
                stalled: false,
              },
            },
          };
        });
        return true;
      }

      if (
        topic === "ouroboros.cycle.finished" ||
        topic === "ouroboros.cycle.complete" ||
        topic === "immune.healed" ||
        topic === "governor.mode.changed" ||
        topic === "governor.updated" ||
        topic === "sentinel.run.finished" ||
        topic === "sentinel.complete"
      ) {
        void get().refreshOuroboros(true);
        return true;
      }

      if (topic.startsWith("evolver.")) {
        void get().refreshEvolver(true);
        return true;
      }

      return true;
    },
  };
};
