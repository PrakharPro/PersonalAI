import type { CelestiaRunRecord, MeetingRecord, OuroborosOverview, ShadeInfo, ShadesStatusResponse } from "../../../types";
import type { CelestiaTone } from "../CelestiaPrimitives";

export const CYCLE_PHASE_IDS = ["digest", "evolve", "synthesize", "heal_and_verify", "darwinian_backlog_sync"] as const;
export type CyclePhaseId = (typeof CYCLE_PHASE_IDS)[number];
export type CycleStatus = "running" | "regression" | "failed" | "degraded" | "healthy";
export type PhaseEventStatus = "running" | "completed" | "failed" | "skipped" | "pending";
export type CycleCausalLinkKind = "sequence" | "regression_rollback" | "heal_recovery" | "skill_evolution" | "backlog_to_rsi";
export type CycleFilterCategory = "all" | "healthy" | "issues" | "evolved" | "healed" | "backlog";

export interface CycleEvolveDetail { domain: string; promoted: boolean; fitness: number | null; }
export interface CycleSkillRejection { slug: string; title: string; errors: string[]; }
export interface CyclePhaseMetrics {
  factsLinked?: number; indexedFiles?: number; twinRulesUpserted?: number;
  domainsEvolved?: string[]; evolveDetails?: CycleEvolveDetail[];
  skillsSynthesized?: string[]; shortcutsRegistered?: number; shortcutIds?: number[];
  skippedEphemeral?: number; skippedTrivial?: number; clustersEvaluated?: number; skillsRejectedValidation?: CycleSkillRejection[];
  issuesHealed?: number; healActions?: string[]; sentinelScore?: number | null; regressionDetected?: boolean; rolledBackDomains?: string[];
  backlogEnqueued?: number;
}
export interface CyclePhaseEvent {
  id: CyclePhaseId; step: number; title: string; shortTitle: string; status: PhaseEventStatus; tone: CelestiaTone;
  stewardShadeId: string; stewardShadeName: string; durationMs: number | null; summary: string; error: string | null;
  hasActivity: boolean; metrics: CyclePhaseMetrics;
}
export interface CycleShadeParticipant { shadeId: string; name: string; title: string; status: string; roles: string[]; fromConclave: boolean; }
export interface CycleLinkedConclave {
  meetingId: string; topic: string; status: string; trigger: string; callerId: string; attendeeIds: string[]; ts: string;
  matchReason: "cycle_id" | "timestamp_proximity";
}
export interface CycleMatchedRsiRun { id: number | string; title: string; slug: string; status: string; ts: string; }
export interface CycleNode {
  cycleId: string; displayId: string; index: number; trigger: string; workspacePath: string;
  status: CycleStatus; statusLabel: string; tone: CelestiaTone; ok: boolean; rawOk: boolean | null; isRunning: boolean;
  activePhaseId: CyclePhaseId | null; startedAtMs: number | null; finishedAtMs: number | null; durationMs: number | null;
  sentinelScore: number | null; sentinelDelta: number | null; factsLinked: number; indexedFiles: number;
  domainsEvolved: string[]; skillsSynthesized: string[]; shortcutsRegistered: number; issuesHealed: number;
  rolledBackDomains: string[]; regressionDetected: boolean; backlogEnqueued: number; errorCount: number; errors: string[];
  phases: CyclePhaseEvent[]; participants: CycleShadeParticipant[]; linkedConclaves: CycleLinkedConclave[]; matchedRsiRuns: CycleMatchedRsiRun[];
  x: number; y: number; width: number; height: number; cx: number; cy: number;
}
export interface CycleCausalLink {
  id: string; kind: CycleCausalLinkKind; fromCycleId: string; toCycleId: string; label: string; detail: string;
  tone: CelestiaTone; isSelfLoop: boolean; sentinelDelta: number | null; durationDeltaMs: number | null;
  domains?: string[]; skills?: string[]; rsiRunIds?: Array<number | string>; dashed: boolean;
  lane: number; side: "spine" | "top" | "bottom"; pathD: string; labelX: number; labelY: number;
}
export interface OuroborosCycleExplorerInput {
  overview?: OuroborosOverview | null; activeCycleRun?: CelestiaRunRecord | null;
  celestiaRuns?: Record<string, CelestiaRunRecord> | null; celestiaRunOrder?: readonly string[] | null;
  meetingsCache?: readonly MeetingRecord[] | null; shadesStatus?: ShadesStatusResponse | null;
  filter?: CycleFilterCategory; triggerFilter?: string;
}
export interface OuroborosCycleExplorerModel {
  allNodes: CycleNode[]; nodes: CycleNode[]; allLinks: CycleCausalLink[]; links: CycleCausalLink[];
  availableTriggers: string[];
  counts: { total: number; healthy: number; issues: number; regression: number; failed: number; degraded: number; running: number; evolved: number; healed: number; backlog: number; };
  svgWidth: number; svgHeight: number; architectShadeId: string; defaultSelectedCycleId: string | null;
}
export interface CycleStatusClassification { status: CycleStatus; label: string; tone: CelestiaTone; ok: boolean; }

export const CYCLE_NODE_WIDTH = 144;
export const CYCLE_NODE_HEIGHT = 68;
const NODE_GAP_X = 56, PADDING_X = 36, LANE_HEIGHT = 32;
const TERMINAL_RUN_PHASES = new Set(["completed", "cancelled", "errored", "timed_out"]);
const SHADE_ALIASES: Record<string, string> = {
  throne: "heavenly_principles", sovereign: "heavenly_principles", heavenly_principles: "heavenly_principles",
  reason: "reason", logos: "reason", space: "space", asmoday: "space",
  time: "time", istaroth: "time", life: "life", naberius: "life", death: "death", ronova: "death", economy: "economy", gremory: "economy",
};
const SHADE_META: Record<string, { name: string; title: string }> = {
  heavenly_principles: { name: "The Heavenly Principles", title: "Sovereign Meta-Governor" },
  reason: { name: "Logos", title: "Shade of Reason" }, space: { name: "Asmoday", title: "Shade of Space" },
  time: { name: "Istaroth", title: "Shade of Time" }, life: { name: "Naberius", title: "Shade of Life" },
  death: { name: "Ronova", title: "Shade of Death" }, economy: { name: "Gremory", title: "Iron Chancellor" },
};
const PHASE_META: Record<CyclePhaseId, { step: number; title: string; shortTitle: string }> = {
  digest: { step: 1, title: "Digest & Consolidate", shortTitle: "Digest" },
  evolve: { step: 2, title: "Evolve Prompts", shortTitle: "Evolve" },
  synthesize: { step: 3, title: "Synthesize Skills", shortTitle: "Skills" },
  heal_and_verify: { step: 4, title: "Sentinel & Auto-Heal", shortTitle: "Heal" },
  darwinian_backlog_sync: { step: 5, title: "Darwinian Backlog Sync", shortTitle: "RSI" },
};

const isRec = (v: unknown): v is Record<string, unknown> => Boolean(v && typeof v === "object" && !Array.isArray(v));
const numOrNull = (v: unknown): number | null => {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim() !== "") { const n = Number(v); return Number.isFinite(n) ? n : null; }
  return null;
};
const strArr = (v: unknown): string[] =>
  Array.isArray(v)
    ? v.map((x) => (typeof x === "string" ? x.trim() : isRec(x) ? String(x.summary || x.kind || x.name || x.slug || "").trim() : x != null ? String(x).trim() : "")).filter(Boolean)
    : [];
const normShade = (raw: unknown): string => { const c = String(raw || "").trim().toLowerCase().replace(/^@/, ""); return c ? SHADE_ALIASES[c] || c : ""; };
const shadeMeta = (id: string, shades?: Record<string, ShadeInfo> | null) => {
  const c = normShade(id) || "reason", info = shades?.[c], fb = SHADE_META[c];
  return { name: info?.name || fb?.name || c, title: info?.title || fb?.title || "Shade", status: String(info?.status || "active") };
};
const toEpochMs = (raw: unknown): number | null => {
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) return raw < 1e12 ? Math.round(raw * 1000) : Math.round(raw);
  if (typeof raw === "string" && raw.trim()) {
    const n = Number(raw.trim());
    if (Number.isFinite(n) && n > 0) return n < 1e12 ? Math.round(n * 1000) : Math.round(n);
    const p = Date.parse(raw.trim());
    if (Number.isFinite(p) && p > 0) return p;
  }
  return null;
};
const round1 = (n: number) => Math.round(n * 10) / 10;
const fmtDelta = (d: number | null, unit = "") => (d === null || !Number.isFinite(d) ? "" : round1(d) === 0 ? `±0${unit}` : `${round1(d) > 0 ? "+" : ""}${round1(d)}${unit}`);
const fmtId = (id: string) => (id.startsWith("ouro_") ? `#${id.slice(5, 13)}` : `#${id}`);
const phaseTone = (s: PhaseEventStatus, reg = false): CelestiaTone =>
  reg ? "err" : s === "running" ? "gold" : s === "completed" ? "ok" : s === "failed" ? "err" : s === "skipped" ? "warn" : "neutral";
const stewardFor = (pid: CyclePhaseId, archId: string) =>
  pid === "digest" ? "time" : pid === "evolve" || pid === "synthesize" ? "life" : pid === "heal_and_verify" ? "death" : archId || "reason";
const normPhaseStatus = (raw: unknown): PhaseEventStatus => {
  const s = String(raw || "").trim().toLowerCase();
  if (s === "running" || s === "in_progress" || s === "queued") return "running";
  if (s === "completed" || s === "complete" || s === "ok" || s === "done" || s === "passed") return "completed";
  if (s === "failed" || s === "error" || s === "errored" || s === "timed_out") return "failed";
  if (s === "skipped" || s === "cancelled") return "skipped";
  return "pending";
};

export function formatCycleDuration(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  return sec < 60 ? `${sec.toFixed(1)}s` : `${Math.round(sec)}s`;
}

export function classifyCycleStatus(args: {
  rawOk?: boolean | null; rawStatus?: string | null; regressionDetected?: boolean;
  rolledBackDomains?: readonly string[]; phaseStatuses?: readonly string[];
  sentinelScore?: number | null; isRunning?: boolean;
}): CycleStatusClassification {
  const rs = String(args.rawStatus || "").trim().toLowerCase();
  const ps = (args.phaseStatuses || []).map((s) => String(s || "").trim().toLowerCase());
  const failed = ps.filter((s) => s === "failed" || s === "error" || s === "errored" || s === "timed_out").length;
  const done = ps.filter((s) => s === "completed" || s === "complete" || s === "ok" || s === "done").length;
  const score = typeof args.sentinelScore === "number" && Number.isFinite(args.sentinelScore) ? args.sentinelScore : null;
  if (args.isRunning || rs === "running" || rs === "in_progress" || rs === "queued" || ps.some((s) => s === "running" || s === "in_progress" || s === "queued"))
    return { status: "running", label: "Running", tone: "gold", ok: true };
  if (args.regressionDetected || (args.rolledBackDomains || []).length > 0 || rs === "regression")
    return { status: "regression", label: "Regression", tone: "err", ok: false };
  if (["failed", "error", "errored", "cancelled", "timed_out"].includes(rs) || (args.rawOk === false && done === 0) || (failed > 0 && failed >= done))
    return { status: "failed", label: "Failed", tone: "err", ok: false };
  if ((failed > 0 && done > failed) || (args.rawOk === false && done > 0) || ["degraded", "partial", "warn", "warning"].includes(rs) || ps.some((s) => ["degraded", "warn", "warning", "partial"].includes(s)) || (score !== null && score < 70))
    return { status: "degraded", label: "Degraded", tone: "warn", ok: false };
  return { status: "healthy", label: "Healthy", tone: "ok", ok: true };
}

function resolveActiveRun(input: OuroborosCycleExplorerInput): CelestiaRunRecord | null {
  if (input.activeCycleRun && !TERMINAL_RUN_PHASES.has(String(input.activeCycleRun.phase || ""))) return input.activeCycleRun;
  const runs = input.celestiaRuns;
  if (!runs) return null;
  for (const id of input.celestiaRunOrder?.length ? input.celestiaRunOrder : Object.keys(runs)) {
    const r = runs[id];
    if (r?.kind === "ouroboros" && !TERMINAL_RUN_PHASES.has(String(r.phase || ""))) return r;
  }
  return null;
}

function synthesizeLiveRecord(run: CelestiaRunRecord): Record<string, unknown> {
  const pd = isRec(run.partialData) ? run.partialData : {};
  const idx = Math.max(0, CYCLE_PHASE_IDS.indexOf(String(pd.phase || "digest").trim().toLowerCase() as CyclePhaseId));
  const phases: Record<string, Record<string, unknown>> = {};
  CYCLE_PHASE_IDS.forEach((pid, i) => {
    const ps = String(pd.status || "running").trim().toLowerCase();
    phases[pid] = i < idx ? { status: "completed" } : i === idx ? { ...pd, status: ps === "failed" ? "failed" : ps === "completed" ? "completed" : "running" } : { status: "pending" };
  });
  const req = isRec(run.requestPayload) ? run.requestPayload : {};
  return {
    cycle_id: String(pd.cycle_id || run.runId || "live"), trigger: String(pd.trigger || req.trigger || "manual"),
    workspace_path: String(pd.workspace_path || req.workspacePath || ""), started_at: run.startedAtMs,
    status: "running", is_live_running: true, active_phase_id: CYCLE_PHASE_IDS[idx], phases,
  };
}

function extractPhases(raw: Record<string, unknown>, isRunning: boolean, archId: string, shades?: Record<string, ShadeInfo> | null) {
  const rawPh = isRec(raw.phases) ? raw.phases : {};
  const legacyOk = raw.ok !== false && !["failed", "error", "errored"].includes(String(raw.status || "").toLowerCase());
  const topFacts = numOrNull(raw.facts_linked) ?? 0;
  let domainsEvolved = strArr(raw.domains_evolved), skillsSynthesized = strArr(raw.skills_synthesized), rolledBackDomains = strArr(raw.rolled_back_domains);
  let shortcutsRegistered = numOrNull(raw.shortcuts_registered) ?? 0, issuesHealed = numOrNull(raw.issues_healed) ?? 0;
  let regressionDetected = Boolean(raw.regression_detected), sentinelScore = numOrNull(raw.sentinel_score);
  let factsLinked = topFacts, indexedFiles = 0, backlogEnqueued = 0;
  const phases: CyclePhaseEvent[] = [], rawPhaseStatuses: string[] = [], errors: string[] = [];

  for (const pid of CYCLE_PHASE_IDS) {
    const meta = PHASE_META[pid], pd = isRec(rawPh[pid]) ? rawPh[pid] : null;
    if (pd && pd.status) rawPhaseStatuses.push(String(pd.status));
    const status: PhaseEventStatus = pd ? normPhaseStatus(pd.status) : isRunning ? "pending" : legacyOk && !Object.keys(rawPh).length ? "skipped" : "pending";
    const err = pd && typeof pd.error === "string" && pd.error.trim() ? pd.error.trim() : null;
    if (err) errors.push(`${meta.shortTitle}: ${err}`);
    const stewardShadeId = stewardFor(pid, archId), metrics: CyclePhaseMetrics = {};
    let summary = "No telemetry recorded", hasActivity = false, reg = false;

    if (pid === "digest") {
      const f = pd ? numOrNull(pd.facts_linked) ?? topFacts : topFacts, ix = pd ? numOrNull(pd.indexed_files) ?? 0 : 0, tw = pd ? numOrNull(pd.twin_rules_upserted) ?? 0 : 0;
      factsLinked = Math.max(factsLinked, f); indexedFiles = ix; Object.assign(metrics, { factsLinked: f, indexedFiles: ix, twinRulesUpserted: tw });
      hasActivity = f > 0 || ix > 0 || tw > 0;
      summary = err ? `Failed: ${err}` : status === "running" ? "Consolidating recall & index…" : pd || hasActivity ? `${f} linked · ${ix} indexed${tw > 0 ? ` · ${tw} twin rule${tw === 1 ? "" : "s"}` : ""}` : summary;
    } else if (pid === "evolve") {
      const doms = pd ? strArr(pd.domains_evolved) : domainsEvolved;
      if (doms.length || !domainsEvolved.length) domainsEvolved = doms;
      const details: CycleEvolveDetail[] = pd && Array.isArray(pd.details) ? pd.details.filter(isRec).map((d) => ({ domain: String(d.domain || "").trim(), promoted: Boolean(d.promoted), fitness: numOrNull(d.fitness) })).filter((d) => d.domain) : [];
      Object.assign(metrics, { domainsEvolved, evolveDetails: details }); hasActivity = domainsEvolved.length > 0 || details.length > 0;
      summary = err ? `Failed: ${err}` : status === "running" ? "Evaluating prompt mutations…" : domainsEvolved.length ? `Promoted ${domainsEvolved.join(", ")}` : details.length ? `Evaluated ${details.length} domain${details.length === 1 ? "" : "s"}` : pd ? "No prompt promotions" : summary;
    } else if (pid === "synthesize") {
      const sy = pd ? strArr(pd.skills_synthesized) : skillsSynthesized;
      if (sy.length || !skillsSynthesized.length) skillsSynthesized = sy;
      shortcutsRegistered = Math.max(shortcutsRegistered, pd ? numOrNull(pd.shortcuts_registered) ?? shortcutsRegistered : shortcutsRegistered);
      const scIds = pd && Array.isArray(pd.shortcut_ids) ? pd.shortcut_ids.map(Number).filter(Number.isFinite) : [];
      const evals = pd ? numOrNull(pd.clusters_evaluated) ?? 0 : 0;
      const rej: CycleSkillRejection[] = pd && Array.isArray(pd.skills_rejected_validation) ? pd.skills_rejected_validation.filter(isRec).map((r) => ({ slug: String(r.slug || ""), title: String(r.title || r.slug || "Rejected skill"), errors: strArr(r.errors) })) : [];
      Object.assign(metrics, { skillsSynthesized, shortcutsRegistered, shortcutIds: scIds, skippedEphemeral: pd ? numOrNull(pd.skipped_ephemeral) ?? 0 : 0, skippedTrivial: pd ? numOrNull(pd.skipped_trivial) ?? 0 : 0, clustersEvaluated: evals, skillsRejectedValidation: rej });
      hasActivity = skillsSynthesized.length > 0 || shortcutsRegistered > 0 || rej.length > 0;
      const parts = [skillsSynthesized.length ? `${skillsSynthesized.length} skill${skillsSynthesized.length === 1 ? "" : "s"}` : "", shortcutsRegistered ? `${shortcutsRegistered} shortcut${shortcutsRegistered === 1 ? "" : "s"}` : "", rej.length ? `${rej.length} rejected` : ""].filter(Boolean);
      summary = err ? `Failed: ${err}` : status === "running" ? "Crystallizing workflow SOPs…" : pd || hasActivity ? parts.join(" · ") || (evals ? `${evals} cluster${evals === 1 ? "" : "s"} checked` : "0 new skills") : summary;
    } else if (pid === "heal_and_verify") {
      issuesHealed = Math.max(issuesHealed, pd ? numOrNull(pd.issues_healed) ?? issuesHealed : issuesHealed);
      const actions = pd ? strArr(pd.heal_actions) : [], sc = pd ? numOrNull(pd.sentinel_score) ?? sentinelScore : sentinelScore;
      if (sc !== null) sentinelScore = sc;
      regressionDetected = Boolean(pd?.regression_detected || regressionDetected);
      const rb = pd ? strArr(pd.rolled_back_domains) : rolledBackDomains;
      if (rb.length || !rolledBackDomains.length) rolledBackDomains = rb;
      reg = regressionDetected || rolledBackDomains.length > 0;
      Object.assign(metrics, { issuesHealed, healActions: actions, sentinelScore, regressionDetected, rolledBackDomains });
      hasActivity = issuesHealed > 0 || actions.length > 0 || sentinelScore !== null || reg;
      summary = err ? `Failed: ${err}` : status === "running" ? "Running auto-heal & Sentinel…" : pd || hasActivity
        ? [`${issuesHealed} healed`, sentinelScore !== null ? `Sentinel ${round1(sentinelScore)}` : "", rolledBackDomains.length ? `rolled back ${rolledBackDomains.join(", ")}` : regressionDetected ? "regression detected" : ""].filter(Boolean).join(" · ") : summary;
    } else {
      backlogEnqueued = pd ? numOrNull(pd.backlog_enqueued) ?? 0 : 0; metrics.backlogEnqueued = backlogEnqueued; hasActivity = backlogEnqueued > 0;
      summary = err ? `Failed: ${err}` : status === "running" ? "Syncing findings to RSI backlog…" : pd ? (backlogEnqueued > 0 ? `${backlogEnqueued} RSI item${backlogEnqueued === 1 ? "" : "s"} enqueued` : "Backlog unchanged") : summary;
    }
    phases.push({ id: pid, step: meta.step, title: meta.title, shortTitle: meta.shortTitle, status, tone: phaseTone(status, reg), stewardShadeId, stewardShadeName: shadeMeta(stewardShadeId, shades).name, durationMs: pd ? numOrNull(pd.duration_ms) : null, summary, error: err, hasActivity, metrics });
  }
  return { phases, rawPhaseStatuses, errors, factsLinked, indexedFiles, domainsEvolved, skillsSynthesized, shortcutsRegistered, issuesHealed, rolledBackDomains, regressionDetected, sentinelScore, backlogEnqueued };
}

function matchConclaves(nodes: CycleNode[], meetings?: readonly MeetingRecord[] | null): void {
  if (!meetings?.length || !nodes.length) return;
  for (const mtg of meetings) {
    if (!mtg?.id) continue;
    const topic = String(mtg.topic || ""), purpose = String(mtg.purpose || ""), trigger = String(mtg.trigger || ""), hay = `${topic} ${purpose}`;
    const isAuto = trigger.toLowerCase().includes("ouroboros") || topic.toLowerCase().includes("[ouroboros_cycle]") || purpose.toLowerCase().includes("ouroboros");
    let target: CycleNode | null = null, matchReason: "cycle_id" | "timestamp_proximity" = "cycle_id";
    for (const n of nodes) {
      if ((n.cycleId.length >= 4 && hay.includes(n.cycleId)) || new RegExp(`\\bcycle\\s+#?${n.cycleId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").test(hay)) { target = n; break; }
    }
    if (!target && isAuto && !/\bouro_[0-9a-f]{4,}\b/i.test(hay)) {
      const mt = toEpochMs(mtg.ts_start || mtg.ts_end);
      if (mt !== null) {
        let best = Infinity;
        for (const n of nodes) {
          const s = n.startedAtMs ?? n.finishedAtMs, e = n.finishedAtMs ?? n.startedAtMs;
          if (s !== null && e !== null && mt >= s - 10_000 && mt <= e + 180_000 && Math.abs(mt - e) < best) { best = Math.abs(mt - e); target = n; matchReason = "timestamp_proximity"; }
        }
      }
    }
    if (!target) continue;
    const callerId = normShade(mtg.caller_id) || "time", attendees = new Set<string>([callerId]);
    for (const raw of [...(mtg.invitee_ids || []), ...(mtg.attendees || [])]) { const id = normShade(raw); if (id && id !== "user") attendees.add(id); }
    target.linkedConclaves.push({ meetingId: mtg.id, topic: topic || "Ouroboros Auto-Conclave", status: String(mtg.status || "completed"), trigger: trigger || "auto:ouroboros_cycle", callerId, attendeeIds: [...attendees], ts: String(mtg.ts_end || mtg.ts_start || ""), matchReason });
  }
}

function attributeParticipants(node: CycleNode, archId: string, shades?: Record<string, ShadeInfo> | null): void {
  const map = new Map<string, CycleShadeParticipant>();
  const add = (rawId: string, role: string, fromConclave = false) => {
    const id = normShade(rawId); if (!id || id === "user") return;
    const ex = map.get(id);
    if (ex) { if (!ex.roles.includes(role)) ex.roles.push(role); if (fromConclave) ex.fromConclave = true; return; }
    const m = shadeMeta(id, shades);
    map.set(id, { shadeId: id, name: m.name, title: m.title, status: m.status, roles: [role], fromConclave });
  };
  for (const ph of node.phases) {
    if (ph.status === "pending" && !ph.hasActivity && !node.isRunning) continue;
    if (ph.id === "digest") add("time", "Digest & Consolidation");
    else if (ph.id === "evolve") add("life", ph.metrics.domainsEvolved?.length ? "Prompt Evolution" : "Evolve Check");
    else if (ph.id === "synthesize") add("life", ph.metrics.skillsSynthesized?.length ? "Skill Synthesis" : "Skill Scan");
    else if (ph.id === "heal_and_verify") add("death", node.rolledBackDomains.length ? "Sentinel Rollback" : node.regressionDetected ? "Sentinel Regression" : "Auto-Heal & Sentinel");
    else if (ph.hasActivity || ["completed", "failed", "running"].includes(ph.status)) add(archId, ph.metrics.backlogEnqueued ? "RSI Backlog Sync" : "Conveyor Architect");
  }
  for (const c of node.linkedConclaves) { add(c.callerId, "Auto-Conclave Caller", true); for (const a of c.attendeeIds) if (a !== c.callerId) add(a, "Auto-Conclave Attendee", true); }
  node.participants = [...map.values()];
}

function inferCausalLinks(nodes: CycleNode[]): CycleCausalLink[] {
  const links: CycleCausalLink[] = [], seen = new Set<string>();
  const push = (r: Omit<CycleCausalLink, "lane" | "side" | "pathD" | "labelX" | "labelY">) => {
    const k = `${r.kind}:${r.fromCycleId}->${r.toCycleId}`;
    if (!seen.has(k)) { seen.add(k); links.push({ ...r, lane: 0, side: "spine", pathD: "", labelX: 0, labelY: 0 }); }
  };
  const sDiff = (a: CycleNode, b: CycleNode) => (a.sentinelScore !== null && b.sentinelScore !== null ? round1(b.sentinelScore - a.sentinelScore) : null);

  for (let i = 1; i < nodes.length; i += 1) {
    const prev = nodes[i - 1], curr = nodes[i], sd = sDiff(prev, curr);
    const dd = prev.durationMs !== null && curr.durationMs !== null ? Math.round(curr.durationMs - prev.durationMs) : null;
    curr.sentinelDelta = sd;
    const parts = [sd !== null ? `IQ ${fmtDelta(sd)}` : "", dd !== null ? (Math.abs(dd) < 1000 ? `${dd >= 0 ? "+" : ""}${dd}ms` : `${dd >= 0 ? "+" : ""}${(dd / 1000).toFixed(1)}s`) : ""].filter(Boolean);
    push({ id: `seq:${prev.cycleId}->${curr.cycleId}`, kind: "sequence", fromCycleId: prev.cycleId, toCycleId: curr.cycleId, label: sd !== null ? `${fmtDelta(sd)} IQ` : "", detail: parts.length ? `Next cycle · ${parts.join(" · ")}` : "Sequential cycle transition", tone: sd === null ? "neutral" : sd > 0 ? "ok" : sd < 0 ? "err" : "neutral", isSelfLoop: false, sentinelDelta: sd, durationDeltaMs: dd, dashed: false });
  }
  for (let i = 0; i < nodes.length; i += 1) {
    const curr = nodes[i]; if (!curr.regressionDetected && !curr.rolledBackDomains.length) continue;
    const rbSet = new Set(curr.rolledBackDomains); let linked = false;
    for (let j = i - 1; j >= 0; j -= 1) {
      const prev = nodes[j], overlap = prev.domainsEvolved.length ? (rbSet.size ? prev.domainsEvolved.filter((d) => rbSet.has(d)) : prev.domainsEvolved) : [];
      if (overlap.length) { push({ id: `rb:${prev.cycleId}->${curr.cycleId}`, kind: "regression_rollback", fromCycleId: prev.cycleId, toCycleId: curr.cycleId, label: `Rollback: ${overlap.slice(0, 2).join(", ")}`, detail: `Prompt promotion in ${prev.displayId} rolled back in ${curr.displayId} (${overlap.join(", ")})`, tone: "err", isSelfLoop: false, sentinelDelta: sDiff(prev, curr), durationDeltaMs: null, domains: overlap, dashed: true }); linked = true; break; }
    }
    if (!linked && curr.rolledBackDomains.length && curr.domainsEvolved.length) {
      const selfOverlap = curr.domainsEvolved.filter((d) => rbSet.has(d));
      if (selfOverlap.length) { push({ id: `rb:${curr.cycleId}->${curr.cycleId}`, kind: "regression_rollback", fromCycleId: curr.cycleId, toCycleId: curr.cycleId, label: "In-cycle rollback", detail: `Promoted & rolled back ${selfOverlap.join(", ")} within ${curr.displayId}`, tone: "err", isSelfLoop: true, sentinelDelta: null, durationDeltaMs: null, domains: selfOverlap, dashed: true }); linked = true; }
    }
    if (!linked && i > 0 && curr.regressionDetected) {
      const prev = nodes[i - 1], sd = sDiff(prev, curr);
      if (sd === null || sd < 0) push({ id: `rb:${prev.cycleId}->${curr.cycleId}`, kind: "regression_rollback", fromCycleId: prev.cycleId, toCycleId: curr.cycleId, label: sd !== null ? `Regression ${fmtDelta(sd)}` : "Regression", detail: `Sentinel regression detected relative to ${prev.displayId}`, tone: "err", isSelfLoop: false, sentinelDelta: sd, durationDeltaMs: null, dashed: true });
    }
  }
  let troubled: CycleNode | null = null;
  for (const curr of nodes) {
    if (curr.status === "failed" || curr.status === "regression" || curr.status === "degraded" || curr.issuesHealed > 0) {
      if (troubled && troubled.status !== "healthy" && curr.status === "healthy" && curr.issuesHealed > 0) {
        push({ id: `heal:${troubled.cycleId}->${curr.cycleId}`, kind: "heal_recovery", fromCycleId: troubled.cycleId, toCycleId: curr.cycleId, label: `Healed ${curr.issuesHealed}`, detail: `Recovered from ${troubled.displayId} (${troubled.statusLabel}) with ${curr.issuesHealed} issue(s) healed`, tone: "ok", isSelfLoop: false, sentinelDelta: sDiff(troubled, curr), durationDeltaMs: null, dashed: false });
        troubled = null;
      } else troubled = curr;
    } else if (troubled && curr.status === "healthy") {
      const sd = sDiff(troubled, curr);
      if (troubled.status !== "healthy" || (sd !== null && sd > 0)) push({ id: `heal:${troubled.cycleId}->${curr.cycleId}`, kind: "heal_recovery", fromCycleId: troubled.cycleId, toCycleId: curr.cycleId, label: sd !== null && sd > 0 ? `Recovered +${sd}` : "Recovered", detail: `System stabilized after ${troubled.displayId} (${troubled.statusLabel})`, tone: "ok", isSelfLoop: false, sentinelDelta: sd, durationDeltaMs: null, dashed: false });
      troubled = null;
    }
  }
  let evolved: CycleNode | null = null;
  for (const curr of nodes) {
    const progressed = curr.skillsSynthesized.length > 0 || curr.domainsEvolved.length > 0;
    if (evolved && evolved.cycleId !== curr.cycleId && (curr.status === "healthy" || curr.status === "running")) {
      const sd = sDiff(evolved, curr);
      if (progressed || (evolved.skillsSynthesized.length > 0 && sd !== null && sd > 0)) {
        const items = [...evolved.skillsSynthesized.slice(0, 2), ...evolved.domainsEvolved.slice(0, 1)];
        push({ id: `evo:${evolved.cycleId}->${curr.cycleId}`, kind: "skill_evolution", fromCycleId: evolved.cycleId, toCycleId: curr.cycleId, label: evolved.skillsSynthesized.length ? `Skills ×${evolved.skillsSynthesized.length}` : `Evolved: ${evolved.domainsEvolved[0] || "prompt"}`, detail: `Evolution carried from ${evolved.displayId} (${items.join(", ")}) to ${curr.displayId}`, tone: "iris", isSelfLoop: false, sentinelDelta: sd, durationDeltaMs: null, skills: evolved.skillsSynthesized, domains: evolved.domainsEvolved, dashed: false });
      }
    }
    if (progressed) evolved = curr;
  }
  for (let i = 0; i < nodes.length; i += 1) {
    const curr = nodes[i]; if (curr.backlogEnqueued <= 0 || !curr.matchedRsiRuns.length) continue;
    const rsiTs = toEpochMs(curr.matchedRsiRuns[0]?.ts);
    const target = i < nodes.length - 1 ? ((rsiTs !== null ? nodes.slice(i + 1).find((n) => (n.startedAtMs ?? n.finishedAtMs ?? -1) >= rsiTs) : null) || nodes[i + 1]) : null;
    const rsiIds = curr.matchedRsiRuns.map((r) => r.id);
    push({ id: `rsi:${curr.cycleId}->${target ? target.cycleId : curr.cycleId}`, kind: "backlog_to_rsi", fromCycleId: curr.cycleId, toCycleId: target ? target.cycleId : curr.cycleId, label: `RSI ×${curr.matchedRsiRuns.length}`, detail: `Enqueued ${curr.backlogEnqueued} item(s) → RSI ${rsiIds.map((id) => `#${id}`).join(", ")}`, tone: "cyan", isSelfLoop: !target, sentinelDelta: null, durationDeltaMs: null, rsiRunIds: rsiIds, dashed: true });
  }
  return links;
}

function layoutGraph(nodes: CycleNode[], links: CycleCausalLink[]): { svgWidth: number; svgHeight: number } {
  if (!nodes.length) return { svgWidth: 420, svgHeight: 140 };
  const idxMap = new Map(nodes.map((n, i) => [n.cycleId, i])), topEnds: number[] = [], botEnds: number[] = [];
  let maxTop = 0, maxBot = 0;
  for (const l of links) {
    if (l.kind === "sequence") { l.side = "spine"; l.lane = 0; continue; }
    const a = idxMap.get(l.fromCycleId) ?? 0, b = idxMap.get(l.toCycleId) ?? 0, start = Math.min(a, b), end = Math.max(a, b);
    const isTop = l.kind === "regression_rollback" || l.kind === "skill_evolution", arr = isTop ? topEnds : botEnds;
    let lane = arr.findIndex((e) => e <= start);
    if (lane === -1) { lane = arr.length; arr.push(end); } else arr[lane] = end;
    l.side = isTop ? "top" : "bottom"; l.lane = lane + 1;
    if (isTop) maxTop = Math.max(maxTop, l.lane); else maxBot = Math.max(maxBot, l.lane);
  }
  const topSpace = maxTop ? 32 + maxTop * LANE_HEIGHT + 12 : 32, botSpace = maxBot ? 32 + maxBot * LANE_HEIGHT + 12 : 32;
  nodes.forEach((n, i) => { n.x = PADDING_X + i * (CYCLE_NODE_WIDTH + NODE_GAP_X); n.y = topSpace; n.width = CYCLE_NODE_WIDTH; n.height = CYCLE_NODE_HEIGHT; n.cx = n.x + n.width / 2; n.cy = n.y + n.height / 2; });
  const byId = new Map(nodes.map((n) => [n.cycleId, n]));
  for (const l of links) {
    const s = byId.get(l.fromCycleId), d = byId.get(l.toCycleId); if (!s || !d) continue;
    if (l.kind === "sequence") { l.pathD = `M ${s.x + s.width} ${s.cy} L ${d.x} ${s.cy}`; l.labelX = Math.round((s.x + s.width + d.x) / 2); l.labelY = s.cy - 10; }
    else if (l.isSelfLoop || s.cycleId === d.cycleId) {
      const dir = l.side === "top" ? -1 : 1, ay = l.side === "top" ? s.y : s.y + s.height, py = ay + dir * (22 + l.lane * (LANE_HEIGHT - 4));
      l.pathD = `M ${s.cx - 22} ${ay} C ${s.cx - 34} ${py}, ${s.cx + 34} ${py}, ${s.cx + 22} ${ay}`; l.labelX = s.cx; l.labelY = l.side === "top" ? py + 2 : py - 2;
    } else {
      const x1 = s.cx + 12, x2 = d.cx - 12, mx = (x1 + x2) / 2, ay = l.side === "top" ? s.y : s.y + s.height, off = 24 + l.lane * LANE_HEIGHT;
      l.pathD = `M ${x1} ${ay} Q ${mx} ${l.side === "top" ? ay - 2 * off : ay + 2 * off} ${x2} ${ay}`; l.labelX = Math.round(mx); l.labelY = l.side === "top" ? ay - off - 4 : ay + off + 11;
    }
  }
  const last = nodes[nodes.length - 1];
  return { svgWidth: Math.max(420, last.x + last.width + PADDING_X), svgHeight: Math.max(140, topSpace + CYCLE_NODE_HEIGHT + botSpace) };
}

export function buildOuroborosCycleExplorer(input: OuroborosCycleExplorerInput): OuroborosCycleExplorerModel {
  const ov = input.overview, shades = input.shadesStatus?.shades || null, archId = normShade(ov?.darwinian?.conveyor?.architect_shade_id) || "reason";
  const entries: Array<{ raw: Record<string, unknown>; srcIdx: number }> = [], byKey = new Map<string, number>();
  const ingest = (item: unknown, srcIdx: number) => {
    if (!isRec(item)) return;
    const key = String(item.cycle_id ?? item.id ?? `idx_${srcIdx}`).trim() || `idx_${srcIdx}`, pos = byKey.get(key);
    if (pos !== undefined) {
      if ((isRec(item.phases) ? Object.keys(item.phases).length : 0) > (isRec(entries[pos].raw.phases) ? Object.keys(entries[pos].raw.phases).length : 0)) entries[pos] = { raw: item, srcIdx };
      return;
    }
    byKey.set(key, entries.length); entries.push({ raw: item, srcIdx });
  };
  const recent = ov?.ouroboros?.recent_cycles || [];
  recent.forEach((c, i) => ingest(c, i));
  if (ov?.ouroboros?.last_cycle) ingest(ov.ouroboros.last_cycle, recent.length);
  const liveRun = resolveActiveRun(input);
  if (liveRun) ingest(synthesizeLiveRecord(liveRun), recent.length + 1);
  entries.sort((a, b) => {
    const ar = Boolean(a.raw.is_live_running) || String(a.raw.status || "").toLowerCase() === "running";
    const br = Boolean(b.raw.is_live_running) || String(b.raw.status || "").toLowerCase() === "running";
    if (ar !== br) return ar ? 1 : -1;
    const at = toEpochMs(a.raw.started_at ?? a.raw.finished_at ?? a.raw.ts), bt = toEpochMs(b.raw.started_at ?? b.raw.finished_at ?? b.raw.ts);
    if (at !== null && bt !== null && at !== bt) return at - bt;
    const an = /^\d+$/.test(String(a.raw.cycle_id ?? "")) ? Number(a.raw.cycle_id) : null, bn = /^\d+$/.test(String(b.raw.cycle_id ?? "")) ? Number(b.raw.cycle_id) : null;
    return an !== null && bn !== null && an !== bn ? an - bn : b.srcIdx - a.srcIdx;
  });

  const allNodes: CycleNode[] = entries.map(({ raw }, index) => {
    const cycleId = String(raw.cycle_id ?? raw.id ?? index + 1), isRunning = Boolean(raw.is_live_running) || String(raw.status || "").toLowerCase() === "running";
    const ex = extractPhases(raw, isRunning, archId, shades), rawOk = typeof raw.ok === "boolean" ? raw.ok : null;
    const cls = classifyCycleStatus({ rawOk, rawStatus: typeof raw.status === "string" ? raw.status : null, regressionDetected: ex.regressionDetected, rolledBackDomains: ex.rolledBackDomains, phaseStatuses: ex.rawPhaseStatuses, sentinelScore: ex.sentinelScore, isRunning });
    const startedAtMs = toEpochMs(raw.started_at ?? raw.ts), finishedAtMs = toEpochMs(raw.finished_at);
    const dur = numOrNull(raw.duration_ms) ?? (startedAtMs !== null && finishedAtMs !== null && finishedAtMs >= startedAtMs ? finishedAtMs - startedAtMs : null);
    return {
      cycleId, displayId: fmtId(cycleId), index, trigger: String(raw.trigger || "manual").trim() || "manual", workspacePath: String(raw.workspace_path || raw.workspace || ""),
      status: cls.status, statusLabel: cls.label, tone: cls.tone, ok: cls.ok, rawOk, isRunning: cls.status === "running",
      activePhaseId: isRunning && typeof raw.active_phase_id === "string" ? (raw.active_phase_id as CyclePhaseId) : null,
      startedAtMs, finishedAtMs, durationMs: dur, sentinelScore: ex.sentinelScore, sentinelDelta: null, factsLinked: ex.factsLinked, indexedFiles: ex.indexedFiles,
      domainsEvolved: ex.domainsEvolved, skillsSynthesized: ex.skillsSynthesized, shortcutsRegistered: ex.shortcutsRegistered, issuesHealed: ex.issuesHealed,
      rolledBackDomains: ex.rolledBackDomains, regressionDetected: ex.regressionDetected, backlogEnqueued: ex.backlogEnqueued, errorCount: ex.errors.length,
      errors: ex.errors, phases: ex.phases, participants: [], linkedConclaves: [], matchedRsiRuns: [], x: 0, y: 0, width: CYCLE_NODE_WIDTH, height: CYCLE_NODE_HEIGHT, cx: 0, cy: 0,
    };
  });
  matchConclaves(allNodes, input.meetingsCache);
  for (const n of allNodes) attributeParticipants(n, archId, shades);
  const rsiRuns = ov?.darwinian?.recent_rsi_runs;
  if (rsiRuns?.length) {
    for (const n of allNodes) {
      if (n.backlogEnqueued <= 0) continue;
      const anchor = n.startedAtMs ?? n.finishedAtMs;
      n.matchedRsiRuns = rsiRuns.filter((r) => { const rt = toEpochMs(r.ts); return anchor === null || rt === null || rt >= anchor - 60_000; }).slice(0, 4)
        .map((r, i) => ({ id: r.id ?? r.slug ?? i + 1, title: String(r.title || r.slug || "RSI Upgrade"), slug: String(r.slug || ""), status: String(r.status || "unknown"), ts: String(r.ts || "") }));
    }
  }
  const allLinks = inferCausalLinks(allNodes), triggers = new Set<string>();
  const counts = { total: allNodes.length, healthy: 0, issues: 0, regression: 0, failed: 0, degraded: 0, running: 0, evolved: 0, healed: 0, backlog: 0 };
  for (const n of allNodes) {
    triggers.add(n.trigger);
    if (n.status === "healthy") counts.healthy += 1; else if (n.status === "running") counts.running += 1; else { counts.issues += 1; counts[n.status] += 1; }
    if (n.domainsEvolved.length || n.skillsSynthesized.length) counts.evolved += 1;
    if (n.issuesHealed > 0) counts.healed += 1;
    if (n.backlogEnqueued > 0) counts.backlog += 1;
  }
  const cat = input.filter || "all", trig = String(input.triggerFilter || "all").trim();
  const nodes = allNodes.filter((n) => (!trig || trig === "all" || n.trigger === trig) && (cat === "all" ? true : cat === "healthy" ? n.status === "healthy" : cat === "issues" ? ["regression", "failed", "degraded"].includes(n.status) : cat === "evolved" ? n.domainsEvolved.length > 0 || n.skillsSynthesized.length > 0 : cat === "healed" ? n.issuesHealed > 0 : n.backlogEnqueued > 0));
  const visIds = new Set(nodes.map((n) => n.cycleId)), links = allLinks.filter((l) => visIds.has(l.fromCycleId) && visIds.has(l.toCycleId)).map((l) => ({ ...l }));
  const { svgWidth, svgHeight } = layoutGraph(nodes, links);
  return { allNodes, nodes, allLinks, links, availableTriggers: [...triggers].sort(), counts, svgWidth, svgHeight, architectShadeId: archId, defaultSelectedCycleId: nodes.length ? nodes[nodes.length - 1].cycleId : allNodes.length ? allNodes[allNodes.length - 1].cycleId : null };
}

export function getCycleLinksForNode(links: readonly CycleCausalLink[], cycleId: string) {
  const incoming: CycleCausalLink[] = [], outgoing: CycleCausalLink[] = [], selfLinks: CycleCausalLink[] = [];
  for (const l of links) {
    if (l.fromCycleId === cycleId && l.toCycleId === cycleId) selfLinks.push(l);
    else if (l.toCycleId === cycleId) incoming.push(l);
    else if (l.fromCycleId === cycleId) outgoing.push(l);
  }
  return { incoming, outgoing, selfLinks };
}
