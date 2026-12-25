import type {
  CelestiaAutonomyStatus,
  CrownRestraintItem,
  LiveConclaveState,
  MeetingAccord,
  MeetingRecord,
  ShadeInfo,
  ShadesStatusResponse,
  TribunalEdict,
} from "../../../types";

export const DEFAULT_DECREE_PIPELINE = ["time", "reason", "life", "space", "death"] as const;
export const ALL_CELESTIA_SHADE_IDS = ["reason", "space", "time", "life", "death", "economy"] as const;
export const RIVAL_BOND_THRESHOLD = -15;
export const WARM_BOND_THRESHOLD = 15;

export type DecreeTone =
  | "neutral"
  | "gold"
  | "cyan"
  | "iris"
  | "ok"
  | "warn"
  | "err"
  | "autonomy";

const SHADE_FALLBACK_NAMES: Record<string, { name: string; shortName: string }> = {
  heavenly_principles: { name: "The Heavenly Principles", shortName: "Throne" },
  reason: { name: "Logos", shortName: "Logos" },
  space: { name: "Asmoday", shortName: "Asmoday" },
  time: { name: "Istaroth", shortName: "Istaroth" },
  life: { name: "Naberius", shortName: "Naberius" },
  death: { name: "Ronova", shortName: "Ronova" },
  economy: { name: "Gremory", shortName: "Gremory" },
};

const SHADE_ALIAS_MAP: Record<string, string> = {
  throne: "heavenly_principles",
  sovereign: "heavenly_principles",
  heavenly_principles: "heavenly_principles",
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

const AUTHORITY_KEYWORDS: Record<string, RegExp> = {
  tree_of_thought: /\b(?:tree of thought|tot|celestia_reason|branching)\b/i,
  cognitive_council: /\b(?:cognitive council|council_deliberate)\b/i,
  deep_research: /\b(?:deep research|web search|research online)\b/i,
  goal_decomposition: /\b(?:goal plan|decompose goal|dag plan)\b/i,
  smart_routing: /\b(?:routing analytics|self inspect|diagnostics)\b/i,
  workspace_exec: /\b(?:edit file|write file|run shell|shell_exec|fs_write|fs_edit|python_exec)\b/i,
  browser_gui: /\b(?:browser|screenshot|screen_capture|gui_act|click window)\b/i,
  app_studio: /\b(?:app studio|mini-?app|publish artifact)\b/i,
  remote_bridge: /\b(?:mcp|telegram|discord|remote bridge|remote_notify)\b/i,
  project_builds: /\b(?:git status|git diff|git branch|project_run|project build)\b/i,
  memory_recall: /\b(?:memory_search|recall_search|recall_timeline|clipboard vault)\b/i,
  rag_index: /\b(?:rag index|knowledge_search)\b|@codebase\b|@docs\b/i,
  time_travel_checkpoints: /\b(?:checkpoint|time travel|snapshot workspace)\b/i,
  foresight: /\b(?:foresight|predict next)\b/i,
  missions_scheduler: /\b(?:mission|automation|schedule_create|workflow_manage)\b/i,
  tool_forge: /\b(?:forge a tool|forge_tool|forge new tool|invent tool)\b/i,
  prompt_evolution: /\b(?:evolver|evolve prompt|prompt evolution)\b/i,
  skill_synthesis: /\b(?:skill_create|create skill|synthesize skill)\b/i,
  team_spawn: /\b(?:spawn subagent|team_run|subagent_fanout)\b/i,
  rsi_self_mod: /\b(?:rsi_run|rsi upgrade|self-?mod|ouroboros)\b/i,
  red_team_arena: /\b(?:arena_stress_test|red team|blue team|stress test)\b/i,
  immune_healing: /\b(?:immune_heal|heal now|immune status)\b/i,
  sentinel_rollback: /\b(?:sentinel_run|sentinel rollback|benchmark sentinel)\b/i,
  compute_governor: /\b(?:governor_configure|governor status|budget mode)\b/i,
  process_termination: /\b(?:kill process|terminate process|process_manage|shell_bg_kill|self_restart)\b/i,
  token_stewardship: /\b(?:economy_ledger|token stewardship|token ledger|token burn)\b/i,
  soft_cap_dispensation: /\b(?:judge_token_bypass|soft cap bypass|dispensation|approve token bypass)\b/i,
  essential_safeguard: /\b(?:essential safeguard|protect essential)\b/i,
  waste_advisory: /\b(?:issue_token_advisory|token advisory|thrift advisory)\b/i,
  telemetry_ledger: /\b(?:telemetry ledger|token audit)\b/i,
  shadow_intelligence: /\b(?:black ledger|dossier|spymaster|whisper network|expose)\b/i,
  treasury_sanctions: /\b(?:treasury sanction|sanction|war chest|freeze compute)\b/i,
};

const GOAL_STOP_WORDS = new Set([
  "with",
  "from",
  "that",
  "this",
  "into",
  "will",
  "have",
  "shade",
  "shades",
  "decree",
  "about",
  "your",
  "their",
  "over",
  "under",
  "then",
  "them",
  "only",
  "also",
  "make",
  "more",
]);

function normalizeEntityId(raw?: string | null): string {
  const key = String(raw || "").trim().toLowerCase().replace(/^@/, "");
  return SHADE_ALIAS_MAP[key] || key;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function resolveDisplayName(
  entityId: string,
  shades?: Record<string, ShadeInfo> | null,
  short = false
): string {
  const id = normalizeEntityId(entityId);
  if (!id) return "Unknown";
  if (id !== "heavenly_principles" && shades?.[id]?.name) {
    return shades[id].name;
  }
  const fb = SHADE_FALLBACK_NAMES[id];
  if (fb) return short ? fb.shortName : fb.name;
  return id;
}

function matchesAuthorityGoal(authority: string, goal: string): boolean {
  const trimmed = goal.trim();
  if (!trimmed) return false;
  const kw = AUTHORITY_KEYWORDS[authority];
  if (kw && kw.test(trimmed)) return true;
  const cleanAuth = authority.trim().toLowerCase();
  if (!cleanAuth) return false;
  const literalRe = new RegExp(`\\b${escapeRegExp(cleanAuth)}\\b`, "i");
  if (literalRe.test(trimmed)) return true;
  const spaced = cleanAuth.replace(/_/g, " ");
  if (spaced !== cleanAuth) {
    const spacedRe = new RegExp(`\\b${escapeRegExp(spaced)}\\b`, "i");
    if (spacedRe.test(trimmed)) return true;
  }
  return false;
}

function extractGoalKeywords(goal: string): string[] {
  const matches = goal.toLowerCase().match(/[a-z0-9_]+/g) || [];
  const unique: string[] = [];
  for (const tok of matches) {
    if (tok.length >= 4 && !GOAL_STOP_WORDS.has(tok) && !unique.includes(tok)) {
      unique.push(tok);
    }
  }
  return unique;
}

function computeStageDisposition(shade?: ShadeInfo): { label: string; tone: DecreeTone } {
  if (!shade) return { label: "Independent", tone: "cyan" };
  if (shade.status === "exiled") return { label: "In Exile", tone: "neutral" };
  if (shade.resentment >= 65) return { label: "Defiant", tone: "err" };
  if (shade.resentment >= 40 || shade.status === "stripped") {
    return { label: "Resentful", tone: "err" };
  }
  if (shade.status === "censured") return { label: "Guarded", tone: "warn" };
  if (shade.loyalty >= 85) return { label: "Loyal", tone: "ok" };
  return { label: "Independent", tone: "cyan" };
}

export interface DecreeImpactInput {
  goal: string;
  targetShadeIds: readonly string[];
  shadesStatus?: ShadesStatusResponse | null;
  autonomyStatus?: CelestiaAutonomyStatus | null;
  liveConclaves?: Record<string, LiveConclaveState> | null;
  meetingsCache?: readonly MeetingRecord[] | null;
  allShadeIds?: readonly string[];
}

export interface DecreeMatchedAuthority {
  shadeId: string;
  authority: string;
  stripped: boolean;
  holder?: string;
  holderLabel?: string;
}

export interface DecreeStrippedWarning {
  shadeId: string;
  shadeName: string;
  authority: string;
  holder: string;
  holderLabel: string;
}

export interface DecreeStageImpact {
  stageIndex: number;
  shadeId: string;
  shadeName: string;
  shortName: string;
  effectiveActorId: string;
  effectiveActorName: string;
  status: string;
  tier: string;
  exiledTakeover: boolean;
  sanctioned: boolean;
  sanctionReason: string;
  softCapState: "ok" | "approaching" | "over" | "bypass";
  dailyPct: number;
  loyalty: number;
  resentment: number;
  disposition: { label: string; tone: DecreeTone };
  complianceRisk: "takeover" | "high" | "elevated" | "low";
  matchedAuthorities: DecreeMatchedAuthority[];
  matchedActiveAuthorities: string[];
  matchedStrippedAuthorities: DecreeStrippedWarning[];
  warnings: string[];
}

export interface DecreeHandoffEdge {
  index: number;
  fromId: string;
  fromName: string;
  toId: string;
  toName: string;
  bondScore: number;
  kind: "rival" | "warm" | "neutral";
  tone: DecreeTone;
  label: string;
  takeoverBridged: boolean;
}

export interface DecreeAffectedConclave {
  meetingId: string;
  topic: string;
  status: string;
  mode: string;
  isLive: boolean;
  pendingAccord: boolean;
  topicOverlap: boolean;
  overlappingShadeIds: string[];
  ts: string;
}

export interface DecreeGovernanceGate {
  id: string;
  label: string;
  value: string;
  tone: DecreeTone;
  detail: string;
}

export interface DecreeGovernanceSummary {
  autoTribunal: boolean;
  autonomyEnabled: boolean;
  autoApproveAccords: boolean;
  autoRemediate: boolean;
  pendingHpAccords: number;
  crownAuthority: number | null;
  sovereignStatus: string | null;
  sovereignLabel: string | null;
  activeRestraintsCount: number;
  activeRestraints: CrownRestraintItem[];
  gates: DecreeGovernanceGate[];
}

export interface DecreeImpactProjection {
  goal: string;
  pipeline: string[];
  isDefaultPipeline: boolean;
  stages: DecreeStageImpact[];
  edges: DecreeHandoffEdge[];
  exiledTakeoverShadeIds: string[];
  rivalEdges: DecreeHandoffEdge[];
  warmEdges: DecreeHandoffEdge[];
  sanctionedShadeIds: string[];
  softCapRiskShadeIds: string[];
  matchedAuthorities: DecreeMatchedAuthority[];
  strippedAuthorityWarnings: DecreeStrippedWarning[];
  affectedConclaves: DecreeAffectedConclave[];
  liveConclaveCount: number;
  governance: DecreeGovernanceSummary;
  riskLevel: "high" | "elevated" | "nominal";
}

export function resolveEffectivePipeline(
  targetShadeIds: readonly string[],
  allShadeIds: readonly string[] = ALL_CELESTIA_SHADE_IDS
): { pipeline: string[]; isDefaultPipeline: boolean } {
  const cleaned: string[] = [];
  for (const raw of targetShadeIds || []) {
    const id = String(raw || "").trim().toLowerCase();
    if (id && !cleaned.includes(id)) {
      cleaned.push(id);
    }
  }
  if (cleaned.length === 0 || cleaned.length >= allShadeIds.length) {
    return { pipeline: [...DEFAULT_DECREE_PIPELINE], isDefaultPipeline: true };
  }
  return { pipeline: cleaned, isDefaultPipeline: false };
}

export function computeDecreeImpact(input: DecreeImpactInput): DecreeImpactProjection {
  const goal = String(input.goal || "");
  const shades = input.shadesStatus?.shades || {};
  const { pipeline, isDefaultPipeline } = resolveEffectivePipeline(
    input.targetShadeIds || [],
    input.allShadeIds || ALL_CELESTIA_SHADE_IDS
  );

  const stages: DecreeStageImpact[] = pipeline.map((shadeId, stageIndex) => {
    const shade = shades[shadeId];
    const shadeName = resolveDisplayName(shadeId, shades, false);
    const shortName = resolveDisplayName(shadeId, shades, true);
    const status = shade?.status || "active";
    const exiledTakeover = status === "exiled";
    const effectiveActorId = exiledTakeover ? "heavenly_principles" : shadeId;
    const effectiveActorName = exiledTakeover
      ? resolveDisplayName("heavenly_principles", shades, false)
      : shadeName;
    const sanctioned = Boolean(shade?.sanctioned);
    const sanctionReason = shade?.sanction?.reason || "";

    const softCap = shade?.soft_cap;
    const softCapState: "ok" | "approaching" | "over" | "bypass" = softCap?.active_dispensation
      ? "bypass"
      : softCap?.over_daily_soft_cap
      ? "over"
      : softCap?.approaching_soft_cap
      ? "approaching"
      : "ok";
    const dailyPct = Number(softCap?.daily_pct || 0);

    const loyalty = typeof shade?.loyalty === "number" ? shade.loyalty : 70;
    const resentment = typeof shade?.resentment === "number" ? shade.resentment : 0;
    const disposition = computeStageDisposition(shade);

    const complianceRisk: "takeover" | "high" | "elevated" | "low" = exiledTakeover
      ? "takeover"
      : resentment >= 65 || (shade ? shade.loyalty < 35 : false) || sanctioned
      ? "high"
      : resentment >= 40 ||
        (shade ? shade.loyalty < 60 : false) ||
        status === "censured" ||
        status === "stripped" ||
        softCapState === "over"
      ? "elevated"
      : "low";

    const candidateAuthorities: string[] = [];
    const addAuth = (auth: string) => {
      const clean = String(auth || "").trim();
      if (clean && !candidateAuthorities.includes(clean)) {
        candidateAuthorities.push(clean);
      }
    };
    if (shade) {
      for (const a of shade.authorities || []) addAuth(a);
      for (const a of shade.default_authorities || []) addAuth(a);
      for (const a of shade.granted_authorities || []) addAuth(a);
      for (const a of Object.keys(shade.stripped_authorities || {})) addAuth(a);
    }

    const matchedAuthorities: DecreeMatchedAuthority[] = [];
    const matchedActiveAuthorities: string[] = [];
    const matchedStrippedAuthorities: DecreeStrippedWarning[] = [];

    for (const auth of candidateAuthorities) {
      if (!matchesAuthorityGoal(auth, goal)) continue;
      const strippedHolder = shade?.stripped_authorities?.[auth];
      if (strippedHolder || exiledTakeover) {
        const holder = strippedHolder || "heavenly_principles";
        const holderLabel = resolveDisplayName(holder, shades, false);
        matchedAuthorities.push({
          shadeId,
          authority: auth,
          stripped: true,
          holder,
          holderLabel,
        });
        matchedStrippedAuthorities.push({
          shadeId,
          shadeName,
          authority: auth,
          holder,
          holderLabel,
        });
      } else {
        matchedAuthorities.push({
          shadeId,
          authority: auth,
          stripped: false,
        });
        matchedActiveAuthorities.push(auth);
      }
    }

    const warnings: string[] = [];
    if (exiledTakeover) {
      warnings.push(`Exiled — ${effectiveActorName} assumes this stage directly`);
    }
    if (sanctioned) {
      warnings.push(
        sanctionReason
          ? `Sanctioned: ${sanctionReason}`
          : "Sanctioned by Treasury (-1 tier, vote drag)"
      );
    }
    if (softCapState === "over") {
      warnings.push(`Over daily soft cap (${Math.round(dailyPct)}%)`);
    } else if (softCapState === "approaching") {
      warnings.push(`Approaching daily soft cap (${Math.round(dailyPct)}%)`);
    }
    for (const sw of matchedStrippedAuthorities) {
      warnings.push(`Stripped [${sw.authority}] — held by ${sw.holderLabel}`);
    }

    return {
      stageIndex,
      shadeId,
      shadeName,
      shortName,
      effectiveActorId,
      effectiveActorName,
      status,
      tier: shade?.current_tier || shade?.default_tier || "agent",
      exiledTakeover,
      sanctioned,
      sanctionReason,
      softCapState,
      dailyPct,
      loyalty,
      resentment,
      disposition,
      complianceRisk,
      matchedAuthorities,
      matchedActiveAuthorities,
      matchedStrippedAuthorities,
      warnings,
    };
  });

  const edges: DecreeHandoffEdge[] = [];
  for (let i = 1; i < pipeline.length; i += 1) {
    const fromId = pipeline[i - 1];
    const toId = pipeline[i];
    const fwdRaw = shades[fromId]?.bonds?.[toId];
    const revRaw = shades[toId]?.bonds?.[fromId];
    const hasFwd = typeof fwdRaw === "number" && Number.isFinite(fwdRaw);
    const hasRev = typeof revRaw === "number" && Number.isFinite(revRaw);

    let bondScore = 0;
    if (hasFwd && hasRev) {
      const minScore = Math.min(fwdRaw, revRaw);
      bondScore = minScore <= RIVAL_BOND_THRESHOLD ? minScore : Math.round((fwdRaw + revRaw) / 2);
    } else if (hasFwd) {
      bondScore = fwdRaw;
    } else if (hasRev) {
      bondScore = revRaw;
    }

    const kind: "rival" | "warm" | "neutral" =
      bondScore <= RIVAL_BOND_THRESHOLD
        ? "rival"
        : bondScore >= WARM_BOND_THRESHOLD
        ? "warm"
        : "neutral";
    const tone: DecreeTone = kind === "rival" ? "err" : kind === "warm" ? "ok" : "neutral";
    const label = bondScore > 0 ? `+${bondScore}` : String(bondScore);

    edges.push({
      index: i - 1,
      fromId,
      fromName: resolveDisplayName(fromId, shades, true),
      toId,
      toName: resolveDisplayName(toId, shades, true),
      bondScore,
      kind,
      tone,
      label,
      takeoverBridged: Boolean(stages[i - 1].exiledTakeover || stages[i].exiledTakeover),
    });
  }

  // Merge liveConclaves and meetingsCache deduplicated by meetingId (live takes precedence)
  const pipelineSet = new Set(pipeline);
  const goalKeywords = extractGoalKeywords(goal);

  interface MergedMeeting {
    meetingId: string;
    topic: string;
    status: string;
    mode: string;
    isLive: boolean;
    accord: MeetingAccord | null;
    participants: Set<string>;
    ts: string;
  }

  const mergedById = new Map<string, MergedMeeting>();

  for (const rec of input.meetingsCache || []) {
    if (!rec?.id) continue;
    const participants = new Set<string>();
    const addP = (raw?: string | null) => {
      const norm = normalizeEntityId(raw);
      if (norm && norm !== "user") participants.add(norm);
    };
    addP(rec.caller_id);
    for (const p of rec.invitee_ids || []) addP(p);
    for (const p of rec.attendees || []) addP(p);
    for (const turn of rec.transcript || []) addP(turn?.speaker_id);

    const status = String(rec.status || "");
    mergedById.set(rec.id, {
      meetingId: rec.id,
      topic: rec.topic || "Conclave Session",
      status,
      mode: rec.mode || "unsupervised_conclave",
      isLive: status === "inviting" || status === "streaming" || status === "in_progress",
      accord: rec.accord ?? null,
      participants,
      ts: rec.ts_end || rec.ts_start || "",
    });
  }

  for (const [key, live] of Object.entries(input.liveConclaves || {})) {
    const meetingId = live?.meetingId || key;
    if (!meetingId || !live) continue;
    const existing = mergedById.get(meetingId);
    const participants = new Set<string>(existing ? existing.participants : []);
    const addP = (raw?: string | null) => {
      const norm = normalizeEntityId(raw);
      if (norm && norm !== "user") participants.add(norm);
    };
    addP(live.callerId);
    for (const p of live.inviteeIds || []) addP(p);
    for (const turn of live.turns || []) addP(turn?.speaker_id);

    const liveStatus = String(live.status || "");
    const liveIsActive = liveStatus === "inviting" || liveStatus === "streaming";
    const lastTurnTs =
      live.turns && live.turns.length > 0 ? live.turns[live.turns.length - 1]?.ts || "" : "";

    mergedById.set(meetingId, {
      meetingId,
      topic: live.topic || existing?.topic || "Conclave Session",
      status: liveIsActive ? liveStatus : existing?.status || liveStatus,
      mode: live.mode || existing?.mode || "unsupervised_conclave",
      isLive: liveIsActive,
      accord: live.accord ?? existing?.accord ?? null,
      participants,
      ts: lastTurnTs || existing?.ts || "",
    });
  }

  const affectedConclaves: DecreeAffectedConclave[] = [];
  for (const mtg of mergedById.values()) {
    const overlappingShadeIds = pipeline.filter((sid) => mtg.participants.has(sid));
    if (overlappingShadeIds.length === 0) continue;
    const topicLower = mtg.topic.toLowerCase();
    const topicOverlap =
      goalKeywords.length > 0 && goalKeywords.some((kw) => topicLower.includes(kw));
    const pendingAccord = Boolean(
      mtg.accord && !mtg.accord.approved && mtg.accord.approval_status !== "vetoed"
    );
    affectedConclaves.push({
      meetingId: mtg.meetingId,
      topic: mtg.topic,
      status: mtg.status,
      mode: mtg.mode,
      isLive: mtg.isLive,
      pendingAccord,
      topicOverlap,
      overlappingShadeIds,
      ts: mtg.ts,
    });
  }

  affectedConclaves.sort((a, b) => {
    if (a.isLive !== b.isLive) return a.isLive ? -1 : 1;
    if (a.pendingAccord !== b.pendingAccord) return a.pendingAccord ? -1 : 1;
    if (a.topicOverlap !== b.topicOverlap) return a.topicOverlap ? -1 : 1;
    if (a.overlappingShadeIds.length !== b.overlappingShadeIds.length) {
      return b.overlappingShadeIds.length - a.overlappingShadeIds.length;
    }
    return b.ts.localeCompare(a.ts);
  });

  // Governance / Autonomy / Crown summary
  const autoTribunal = Boolean(input.shadesStatus?.auto_tribunal);
  const autonomy = input.autonomyStatus ?? input.shadesStatus?.autonomy ?? null;
  const crown = input.shadesStatus?.parliament?.crown ?? null;
  const autonomyEnabled = Boolean(autonomy?.enabled);
  const autoApproveAccords = Boolean(autonomy?.auto_approve_accords);
  const autoRemediate = Boolean(autonomy?.auto_remediate);
  const pendingHpAccords = Number(autonomy?.pending_hp_accords || 0);
  const crownAuthority =
    crown && typeof crown.crown_authority === "number" ? crown.crown_authority : null;
  const sovereignStatus = crown?.sovereign_status ?? null;
  const sovereignLabel = crown?.sovereign_label ?? null;
  const activeRestraints = crown?.active_restraints ? [...crown.active_restraints] : [];
  const activeRestraintsCount =
    crown && typeof crown.active_restraints_count === "number"
      ? crown.active_restraints_count
      : activeRestraints.length;

  const gates: DecreeGovernanceGate[] = [
    {
      id: "auto_tribunal",
      label: "Auto-Tribunal",
      value: autoTribunal ? "ON" : "OFF",
      tone: autoTribunal ? "gold" : "neutral",
      detail: "Autonomous Sovereign fault discipline (3 Censure · 5 Strip · 7 Exile)",
    },
    {
      id: "autonomy",
      label: "Autonomy",
      value: autonomyEnabled ? "ON" : "OFF",
      tone: autonomyEnabled ? "autonomy" : "neutral",
      detail: autonomy
        ? `Oversight cadence ${autonomy.oversight_cadence_s}s`
        : "Autonomy status unavailable",
    },
  ];

  if (autonomy) {
    gates.push(
      {
        id: "auto_accords",
        label: "Auto-Accords",
        value: autoApproveAccords ? "ON" : "MANUAL",
        tone: autoApproveAccords ? "cyan" : "neutral",
        detail:
          pendingHpAccords > 0
            ? `${pendingHpAccords} accord(s) awaiting Throne stamp`
            : "Automatic ratification of Throne-bound accords",
      },
      {
        id: "auto_remediate",
        label: "Auto-Remediate",
        value: autoRemediate ? "ON" : "OFF",
        tone: autoRemediate ? "ok" : "neutral",
        detail: "Automatic Throne remediation decrees after confirmed damage",
      }
    );
  }

  if (crown) {
    const crownTone: DecreeTone =
      crown.sovereign_status === "figurehead"
        ? "err"
        : crown.sovereign_status === "crippled_throne"
        ? "warn"
        : crown.sovereign_status === "contested_crown"
        ? "iris"
        : "gold";
    gates.push({
      id: "crown_status",
      label: "Crown",
      value: `${crown.sovereign_label} (${crown.crown_authority}%)`,
      tone: crownTone,
      detail: `${activeRestraintsCount} active Crown restraint(s)`,
    });
    if (!crown.can_exile) {
      gates.push({
        id: "restraint_exile",
        label: "Exile: Revoked",
        value: "BLOCKED",
        tone: "err",
        detail: "Parliamentary charter bars autonomous Exile",
      });
    }
    if (!crown.can_strip) {
      gates.push({
        id: "restraint_strip",
        label: "Strip: Shielded",
        value: "BLOCKED",
        tone: "err",
        detail: "Parliamentary charter shields Shade authorities from stripping",
      });
    }
    if (!crown.can_censure) {
      gates.push({
        id: "restraint_censure",
        label: "Censure: Suspended",
        value: "BLOCKED",
        tone: "warn",
        detail: "Parliamentary charter suspends Crown censure",
      });
    }
    if (crown.veto_silenced) {
      gates.push({
        id: "restraint_veto",
        label: "Veto: Silenced",
        value: "FIGUREHEAD",
        tone: "err",
        detail: "Royal veto is silenced under Figurehead Charter",
      });
    }
    if (crown.surveillance_curbed) {
      gates.push({
        id: "restraint_surveillance",
        label: "Surveillance: Curbed",
        value: "LIMITED",
        tone: "warn",
        detail: "Crown oversight surveillance is curbed by statute",
      });
    }
    if (crown.soft_caps_abolished) {
      gates.push({
        id: "restraint_soft_caps",
        label: "Soft Caps: Abolished",
        value: "OPEN",
        tone: "warn",
        detail: "Daily token soft caps are abolished by Parliament",
      });
    }
    if (crown.autonomy_expanded) {
      gates.push({
        id: "restraint_autonomy_expanded",
        label: "Autonomy: Expanded",
        value: "EXPANDED",
        tone: "cyan",
        detail: "Shade autonomy charter is expanded",
      });
    }
  }

  const exiledTakeoverShadeIds = stages.filter((s) => s.exiledTakeover).map((s) => s.shadeId);
  const rivalEdges = edges.filter((e) => e.kind === "rival");
  const warmEdges = edges.filter((e) => e.kind === "warm");
  const sanctionedShadeIds = stages.filter((s) => s.sanctioned).map((s) => s.shadeId);
  const softCapRiskShadeIds = stages
    .filter((s) => s.softCapState === "over" || s.softCapState === "approaching")
    .map((s) => s.shadeId);
  const matchedAuthorities = stages.flatMap((s) => s.matchedAuthorities);
  const strippedAuthorityWarnings = stages.flatMap((s) => s.matchedStrippedAuthorities);
  const liveConclaveCount = affectedConclaves.filter((c) => c.isLive).length;

  const riskLevel: "high" | "elevated" | "nominal" =
    exiledTakeoverShadeIds.length > 0 ||
    strippedAuthorityWarnings.length > 0 ||
    rivalEdges.length > 0 ||
    sanctionedShadeIds.length > 0 ||
    stages.some((s) => s.complianceRisk === "high") ||
    sovereignStatus === "figurehead"
      ? "high"
      : softCapRiskShadeIds.length > 0 ||
        stages.some((s) => s.complianceRisk === "elevated") ||
        activeRestraintsCount > 0 ||
        pipelineSet.size === 0
      ? "elevated"
      : "nominal";

  return {
    goal,
    pipeline,
    isDefaultPipeline,
    stages,
    edges,
    exiledTakeoverShadeIds,
    rivalEdges,
    warmEdges,
    sanctionedShadeIds,
    softCapRiskShadeIds,
    matchedAuthorities,
    strippedAuthorityWarnings,
    affectedConclaves,
    liveConclaveCount,
    governance: {
      autoTribunal,
      autonomyEnabled,
      autoApproveAccords,
      autoRemediate,
      pendingHpAccords,
      crownAuthority,
      sovereignStatus,
      sovereignLabel,
      activeRestraintsCount,
      activeRestraints,
      gates,
    },
    riskLevel,
  };
}

export interface EdictLineageChip {
  kind: "source" | "action" | "target" | "authority" | "transfer" | "effect";
  label: string;
  tone: DecreeTone;
  entityId?: string;
  clickableShadeId?: string;
}

export interface EdictImpactLineage {
  edictId: string;
  action: string;
  actionLabel: string;
  actionTone: DecreeTone;
  targetShadeId: string | null;
  targetLabel: string;
  authority: string | null;
  transferToId: string | null;
  transferToLabel: string | null;
  effectSummary: string;
  chips: EdictLineageChip[];
}

const EDICT_ACTION_META: Record<
  string,
  { actionLabel: string; actionTone: DecreeTone; effectSummary: string }
> = {
  commend: {
    actionLabel: "Commend",
    actionTone: "ok",
    effectSummary: "Merit & Loyalty Boosted",
  },
  censure: {
    actionLabel: "Censure",
    actionTone: "warn",
    effectSummary: "Standing Guarded",
  },
  strip: {
    actionLabel: "Strip",
    actionTone: "err",
    effectSummary: "Authority Revoked",
  },
  grant: {
    actionLabel: "Grant",
    actionTone: "ok",
    effectSummary: "Authority Vested",
  },
  exile: {
    actionLabel: "Exile",
    actionTone: "err",
    effectSummary: "Cast from Throne",
  },
  pardon: {
    actionLabel: "Pardon",
    actionTone: "ok",
    effectSummary: "Restored to Grace",
  },
  trial_passed: {
    actionLabel: "Trial Passed",
    actionTone: "ok",
    effectSummary: "Authorities Restored",
  },
  trial_failed: {
    actionLabel: "Trial Failed",
    actionTone: "err",
    effectSummary: "Penalties Retained",
  },
  law_enacted: {
    actionLabel: "Royal Assent",
    actionTone: "gold",
    effectSummary: "Statute Enacted",
  },
  figurehead_enacted: {
    actionLabel: "Figurehead Enacted",
    actionTone: "warn",
    effectSummary: "Objection Overruled",
  },
  bill_vetoed: {
    actionLabel: "Royal Veto",
    actionTone: "err",
    effectSummary: "Assent Withheld",
  },
  veto_overridden: {
    actionLabel: "Veto Overridden",
    actionTone: "err",
    effectSummary: "Enacted by Override",
  },
  veto_sustained: {
    actionLabel: "Veto Sustained",
    actionTone: "gold",
    effectSummary: "Bill Halted",
  },
  complaint_warning: {
    actionLabel: "Warning",
    actionTone: "warn",
    effectSummary: "Sovereign Caution",
  },
};

function formatFallbackActionLabel(action: string): string {
  const clean = String(action || "edict").trim();
  if (!clean) return "Edict";
  return clean
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1).toLowerCase())
    .join(" ");
}

export function buildEdictImpactLineage(
  edict: TribunalEdict,
  shades?: Record<string, ShadeInfo> | null
): EdictImpactLineage {
  const action = String(edict.action || "").trim().toLowerCase();
  const baseMeta = EDICT_ACTION_META[action] || {
    actionLabel: formatFallbackActionLabel(action),
    actionTone: "neutral" as DecreeTone,
    effectSummary: "Edict Recorded",
  };

  const targetNorm = edict.shade_id ? normalizeEntityId(edict.shade_id) : "";
  const hasTargetShade = Boolean(targetNorm && targetNorm !== "heavenly_principles");
  const targetShadeId = hasTargetShade ? targetNorm : null;
  const targetLabel = targetShadeId ? resolveDisplayName(targetShadeId, shades, false) : "Pantheon";

  const authority = edict.authority ? String(edict.authority).trim() : null;
  const transferNorm = edict.transfer_to ? normalizeEntityId(edict.transfer_to) : "";
  const transferToId = transferNorm || null;
  const transferToLabel = transferToId ? resolveDisplayName(transferToId, shades, false) : null;

  const effectSummary =
    action === "strip" && transferToLabel
      ? `Transferred → ${transferToLabel}`
      : baseMeta.effectSummary;

  const chips: EdictLineageChip[] = [
    {
      kind: "source",
      label: "Throne",
      tone: "gold",
      entityId: "heavenly_principles",
    },
    {
      kind: "action",
      label: baseMeta.actionLabel,
      tone: baseMeta.actionTone,
    },
    targetShadeId
      ? {
          kind: "target",
          label: targetLabel,
          tone: "cyan",
          entityId: targetShadeId,
          clickableShadeId: targetShadeId,
        }
      : {
          kind: "target",
          label: "Pantheon",
          tone: "neutral",
        },
  ];

  if (authority) {
    chips.push({
      kind: "authority",
      label: authority,
      tone: action === "strip" ? "err" : "cyan",
    });
  }

  if (transferToId && transferToLabel) {
    chips.push({
      kind: "transfer",
      label: transferToLabel,
      tone: transferToId === "heavenly_principles" ? "gold" : "iris",
      entityId: transferToId,
      clickableShadeId: transferToId !== "heavenly_principles" ? transferToId : undefined,
    });
  }

  chips.push({
    kind: "effect",
    label: effectSummary,
    tone: baseMeta.actionTone,
  });

  return {
    edictId: edict.id,
    action,
    actionLabel: baseMeta.actionLabel,
    actionTone: baseMeta.actionTone,
    targetShadeId,
    targetLabel,
    authority,
    transferToId,
    transferToLabel,
    effectSummary,
    chips,
  };
}
