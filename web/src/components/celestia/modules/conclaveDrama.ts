import type {
  MeetingAccord,
  MeetingIntervention,
  MeetingRecord,
  MeetingRsvp,
  MeetingTurn,
} from "../../../types";
import { resolveEntityVisual } from "../../EntityVisuals";
import type { CelestiaTone } from "../CelestiaPrimitives";

export type ConclaveTensionLevel = "calm" | "strained" | "volatile" | "crisis";
export type ConclaveDramaSeverity = "low" | "medium" | "high" | "critical";
export type ConclaveDramaEventKind =
  | "rsvp_snub"
  | "throne_crash"
  | "stance_clash"
  | "intervention"
  | "bond_shift"
  | "accord_ruling";
export type ConclaveDramaCategory = "snubs" | "clashes" | "interventions" | "accords";
export type ConclaveDramaFilter = "all" | ConclaveDramaCategory;

export interface ConclaveBondDelta {
  from_id: string;
  to_id: string;
  delta: number;
  reason?: string;
}

export interface ConclaveInterventionEffects {
  bond_deltas: ConclaveBondDelta[];
  psyche_deltas: Record<string, Record<string, number>>;
  accord_status_before: string | null;
  accord_status_after: string | null;
  accord_rewritten: boolean;
  target_status_before: string | null;
  target_status_after: string | null;
  edict_id: string | null;
  fruit_summary: string;
  stance?: string | null;
  rsvp_score?: number | null;
}

export interface ConclaveDramaEvent {
  kind: ConclaveDramaEventKind;
  category: ConclaveDramaCategory;
  severity: ConclaveDramaSeverity;
  actor_id: string;
  target_id: string | null;
  ts: string;
  title: string;
  detail: string;
  effects: ConclaveInterventionEffects;
}

export interface ConclaveDramaCounts {
  snubs: number;
  throne_crashes: number;
  clashes: number;
  interventions: number;
  vetoes: number;
  bond_fractures: number;
}

export interface ConclaveDramaSummary {
  tension_score: number;
  tension_level: ConclaveTensionLevel;
  tension_drivers: string[];
  counts: ConclaveDramaCounts;
  total_events: number;
}

export interface ConclaveDramaBundle {
  drama_summary: ConclaveDramaSummary;
  drama_timeline: ConclaveDramaEvent[];
}

export type InterventionWithEffects = MeetingIntervention & {
  edict_id?: string | null;
  effects?: Partial<ConclaveInterventionEffects>;
};

export type MeetingRecordWithDrama = MeetingRecord & Partial<ConclaveDramaBundle>;

export interface ConclaveDramaSessionInput {
  id: string;
  callerId: string;
  status: string;
  rsvps: Record<string, MeetingRsvp>;
  turns: MeetingTurn[];
  interventions: MeetingIntervention[];
  accord?: MeetingAccord | null;
  isLive?: boolean;
  record?: MeetingRecord | null;
}

const CLASH_STANCE_WEIGHTS: Record<string, [number, ConclaveDramaSeverity]> = {
  rebel: [20, "critical"],
  refuse: [16, "high"],
  reluctant: [8, "medium"],
  appeal: [8, "medium"],
};

const INTERVENTION_TENSION: Record<string, [number, ConclaveDramaSeverity]> = {
  exile: [28, "critical"],
  veto_accord: [18, "high"],
  strip: [18, "high"],
  transfer: [18, "high"],
  censure: [16, "high"],
  hp_arbitrate: [10, "medium"],
  user_message: [8, "medium"],
  statement: [3, "low"],
  commend: [0, "low"],
  pardon: [0, "low"],
  grant: [0, "low"],
  approve_accord: [0, "low"],
};

function entityName(eid?: string | null): string {
  if (!eid) return "Unknown";
  if (eid === "heavenly_principles") return "The Throne";
  if (eid === "user") return "User";
  return resolveEntityVisual(eid).shortName;
}

function emptyEffects(
  overrides: Partial<ConclaveInterventionEffects> = {}
): ConclaveInterventionEffects {
  return {
    bond_deltas: [],
    psyche_deltas: {},
    accord_status_before: null,
    accord_status_after: null,
    accord_rewritten: false,
    target_status_before: null,
    target_status_after: null,
    edict_id: null,
    fruit_summary: "",
    stance: null,
    rsvp_score: null,
    ...overrides,
  };
}

function bondKey(d: ConclaveBondDelta): string {
  return `${d.from_id}|${d.to_id}|${Math.trunc(Number(d.delta || 0))}|${d.reason || ""}`;
}

export function tensionMeta(level: ConclaveTensionLevel): {
  label: string;
  tone: CelestiaTone;
} {
  if (level === "crisis") return { label: "Crisis", tone: "err" };
  if (level === "volatile") return { label: "Volatile", tone: "warn" };
  if (level === "strained") return { label: "Strained", tone: "gold" };
  return { label: "Calm", tone: "ok" };
}

export function severityTone(sev: ConclaveDramaSeverity): CelestiaTone {
  if (sev === "critical") return "err";
  if (sev === "high") return "warn";
  if (sev === "medium") return "gold";
  return "cyan";
}

export function dramaKindLabel(kind: ConclaveDramaEventKind): string {
  switch (kind) {
    case "rsvp_snub":
      return "RSVP SNUB";
    case "throne_crash":
      return "THRONE CRASH";
    case "stance_clash":
      return "STANCE CLASH";
    case "intervention":
      return "INTERVENTION";
    case "bond_shift":
      return "BOND SHIFT";
    case "accord_ruling":
      return "ACCORD RULING";
  }
}

export function hasVisibleEffects(
  effects?: Partial<ConclaveInterventionEffects> | null
): boolean {
  if (!effects) return false;
  if (Array.isArray(effects.bond_deltas) && effects.bond_deltas.length > 0) return true;
  if (effects.psyche_deltas && Object.keys(effects.psyche_deltas).length > 0) return true;
  if (effects.edict_id) return true;
  if (
    effects.target_status_before &&
    effects.target_status_after &&
    effects.target_status_before !== effects.target_status_after
  ) {
    return true;
  }
  if (
    effects.accord_status_after &&
    effects.accord_status_before !== effects.accord_status_after
  ) {
    return true;
  }
  if (effects.accord_rewritten) return true;
  if (effects.fruit_summary && effects.fruit_summary.trim().length > 0) return true;
  return false;
}

export function matchesDramaFilter(
  ev: ConclaveDramaEvent,
  filter: ConclaveDramaFilter
): boolean {
  if (filter === "all") return true;
  if (ev.category === filter) return true;
  if (filter === "accords" && ev.kind === "intervention") {
    const eff = ev.effects;
    if (
      eff?.accord_rewritten ||
      (eff?.accord_status_after && eff.accord_status_before !== eff.accord_status_after)
    ) {
      return true;
    }
  }
  return false;
}

function computeClientDrama(session: ConclaveDramaSessionInput): ConclaveDramaBundle {
  const tsStart = String(session.record?.ts_start || "");
  const tsEnd = String(session.record?.ts_end || tsStart);
  const callerId = String(session.callerId || "");
  const status = String(session.status || "");
  const recordBonds: ConclaveBondDelta[] = Array.isArray(session.record?.bond_deltas)
    ? session.record!.bond_deltas
    : [];

  let rawScore = 0;
  const counts: ConclaveDramaCounts = {
    snubs: 0,
    throne_crashes: 0,
    clashes: 0,
    interventions: 0,
    vetoes: 0,
    bond_fractures: 0,
  };
  const driverEntries: Array<[number, string]> = [];
  const timelineRaw: Array<{ ts: string; order: number; event: ConclaveDramaEvent }> = [];
  const consumedCounts = new Map<string, number>();

  const consumeBond = (d: ConclaveBondDelta) => {
    const k = bondKey(d);
    consumedCounts.set(k, (consumedCounts.get(k) || 0) + 1);
  };

  // 1. RSVPs (sorted for deterministic ordering)
  const snubbedNames: string[] = [];
  const rsvpEntries = Object.entries(session.rsvps || {}).sort(([a], [b]) =>
    a.localeCompare(b)
  );
  rsvpEntries.forEach(([sid, rsvp], idx) => {
    if (!rsvp) return;
    const dec = String(rsvp.decision || "");
    if (dec === "throne_crash") {
      counts.throne_crashes += 1;
      rawScore += 22;
      driverEntries.push([22, "The Throne crashed a private chamber"]);
      timelineRaw.push({
        ts: String(rsvp.ts || tsStart),
        order: idx,
        event: {
          kind: "throne_crash",
          category: "clashes",
          severity: "high",
          actor_id: "heavenly_principles",
          target_id: callerId || null,
          ts: String(rsvp.ts || tsStart),
          title: "The Throne crashed the private chamber",
          detail: String(rsvp.reply || "").slice(0, 220),
          effects: emptyEffects({ rsvp_score: rsvp.score ?? null }),
        },
      });
    } else if (dec === "rejected" || dec === "blocked_exile") {
      counts.snubs += 1;
      snubbedNames.push(entityName(sid));
      rawScore += dec === "rejected" ? 20 : 15;
      const matched = recordBonds.filter(
        (d) => d.reason === "rsvp_rejected" && d.to_id === sid
      );
      matched.forEach(consumeBond);
      const sev: ConclaveDramaSeverity =
        dec === "blocked_exile" || status === "all_rejected" ? "high" : "medium";
      timelineRaw.push({
        ts: String(rsvp.ts || tsStart),
        order: idx,
        event: {
          kind: "rsvp_snub",
          category: "snubs",
          severity: sev,
          actor_id: sid,
          target_id: callerId || null,
          ts: String(rsvp.ts || tsStart),
          title:
            dec === "blocked_exile"
              ? `${entityName(sid)} blocked by exile`
              : `${entityName(sid)} snubbed ${entityName(callerId)}'s invite`,
          detail: String(rsvp.reply || "").slice(0, 220),
          effects: emptyEffects({ bond_deltas: matched, rsvp_score: rsvp.score ?? null }),
        },
      });
    }
  });
  if (snubbedNames.length > 0) {
    const label =
      snubbedNames.length === 1
        ? `1 invite snubbed (${snubbedNames[0]})`
        : `${snubbedNames.length} invites snubbed (${snubbedNames.slice(0, 3).join(", ")})`;
    driverEntries.push([20 * snubbedNames.length, label]);
  }
  if (status === "all_rejected") {
    rawScore += 15;
    driverEntries.push([25, "Chamber abandoned — all invitees declined"]);
  }

  // 2. Transcript stance clashes
  const clashSpeakers: string[] = [];
  let clashTurnCount = 0;
  (session.turns || []).forEach((t, idx) => {
    const stance = String(t.stance || "accept").trim().toLowerCase();
    const spec = CLASH_STANCE_WEIGHTS[stance];
    if (!spec) return;
    const [w, sev] = spec;
    rawScore += w;
    counts.clashes += 1;
    clashTurnCount += 1;
    const spk = String(t.speaker_id || "");
    const spkName = entityName(spk);
    if (!clashSpeakers.includes(spkName)) clashSpeakers.push(spkName);
    const rnd = Number(t.round || 1);
    timelineRaw.push({
      ts: String(t.ts || tsStart),
      order: 1000 + idx,
      event: {
        kind: "stance_clash",
        category: "clashes",
        severity: sev,
        actor_id: spk,
        target_id: null,
        ts: String(t.ts || tsStart),
        title: `${spkName} took a ${stance} stance (R${rnd})`,
        detail: String(t.text || "").slice(0, 220),
        effects: emptyEffects({ stance }),
      },
    });
  });
  if (clashTurnCount > 0) {
    driverEntries.push([
      18 + clashSpeakers.length * 4,
      `${clashTurnCount} defiant/tense stance${clashTurnCount === 1 ? "" : "s"} (${clashSpeakers.slice(0, 3).join(", ")})`,
    ]);
  }

  // 3. Interventions
  const ivList = (session.interventions || []) as InterventionWithEffects[];
  const punitiveNames: string[] = [];
  ivList.forEach((iv, idx) => {
    const act = String(iv.action || "statement").trim().toLowerCase();
    const actor = String(iv.actor || "heavenly_principles");
    const target = iv.target_shade_id || null;
    const rawEff = iv.effects && typeof iv.effects === "object" ? iv.effects : {};
    const ivBonds = Array.isArray(rawEff.bond_deltas) ? rawEff.bond_deltas : [];
    ivBonds.forEach(consumeBond);
    const eff = emptyEffects({
      bond_deltas: ivBonds,
      psyche_deltas: rawEff.psyche_deltas || {},
      accord_status_before: rawEff.accord_status_before ?? null,
      accord_status_after: rawEff.accord_status_after ?? null,
      accord_rewritten: Boolean(rawEff.accord_rewritten),
      target_status_before: rawEff.target_status_before ?? null,
      target_status_after: rawEff.target_status_after ?? null,
      edict_id: rawEff.edict_id ?? iv.edict_id ?? null,
      fruit_summary: String(rawEff.fruit_summary ?? iv.fruit_summary ?? ""),
    });
    const [wBase, sevBase] = INTERVENTION_TENSION[act] ?? [6, "medium"];
    let sev: ConclaveDramaSeverity = sevBase;
    counts.interventions += 1;
    if (act === "veto_accord") counts.vetoes += 1;
    const negBonds = ivBonds.filter((d) => Number(d.delta || 0) < 0);
    if (negBonds.length > 0) {
      counts.bond_fractures += negBonds.length;
      const bw = Math.min(
        16,
        Math.floor(negBonds.reduce((acc, d) => acc + Math.abs(Number(d.delta || 0)), 0) / 2)
      );
      rawScore += bw;
      if (sev === "low") sev = "medium";
    }
    rawScore += wBase;
    if (wBase >= 10 && act !== "veto_accord") {
      punitiveNames.push(act.replace(/_/g, " "));
    }
    const title =
      `${entityName(actor)} issued ${act.replace(/_/g, " ")}` +
      (target ? ` → ${entityName(target)}` : "");
    timelineRaw.push({
      ts: String(iv.ts || tsEnd || tsStart),
      order: 10000 + idx,
      event: {
        kind: "intervention",
        category: "interventions",
        severity: sev,
        actor_id: actor,
        target_id: target,
        ts: String(iv.ts || tsEnd || tsStart),
        title,
        detail: String(iv.edict_text || iv.statement || "").slice(0, 220),
        effects: eff,
      },
    });
  });
  if (punitiveNames.length > 0) {
    const uniq = Array.from(new Set(punitiveNames));
    driverEntries.push([
      14 + punitiveNames.length * 4,
      `${punitiveNames.length} heavy intervention${punitiveNames.length === 1 ? "" : "s"} (${uniq.slice(0, 3).join(", ")})`,
    ]);
  }

  // 4. Unattributed bond shifts
  const remaining = new Map<string, ConclaveBondDelta[]>();
  const remCopy = new Map(consumedCounts);
  recordBonds.forEach((d) => {
    const k = bondKey(d);
    const left = remCopy.get(k) || 0;
    if (left > 0) {
      remCopy.set(k, left - 1);
      return;
    }
    const rsn = String(d.reason || "deliberation");
    const arr = remaining.get(rsn) || [];
    arr.push(d);
    remaining.set(rsn, arr);
  });
  let gIdx = 0;
  remaining.forEach((deltas, reason) => {
    const neg = deltas.filter((d) => Number(d.delta || 0) < 0);
    if (neg.length > 0) {
      counts.bond_fractures += neg.length;
      if (reason === "ideological_clash_before_throne") counts.clashes += 1;
      const totalDrop = neg.reduce((acc, d) => acc + Number(d.delta || 0), 0);
      const bw = Math.min(20, Math.max(4, Math.floor(Math.abs(totalDrop) / 2)));
      rawScore += bw;
      const sev: ConclaveDramaSeverity = neg.some((d) => Number(d.delta || 0) <= -15)
        ? "high"
        : "medium";
      const title =
        reason === "ideological_clash_before_throne"
          ? "Ideological clash fractured Shade bonds"
          : `Bond fracture (${reason.replace(/_/g, " ")})`;
      driverEntries.push([
        bw + 5,
        `${title} (${totalDrop} across ${neg.length} link${neg.length === 1 ? "" : "s"})`,
      ]);
      timelineRaw.push({
        ts: tsEnd || tsStart,
        order: 5000 + gIdx,
        event: {
          kind: "bond_shift",
          category: "clashes",
          severity: sev,
          actor_id: String(neg[0]?.from_id || callerId),
          target_id: neg[0]?.to_id || null,
          ts: tsEnd || tsStart,
          title,
          detail: `Net ${totalDrop} bond shift across ${neg.length} link(s) (${reason.replace(/_/g, " ")}).`,
          effects: emptyEffects({ bond_deltas: neg }),
        },
      });
    } else {
      const totalGain = deltas.reduce((acc, d) => acc + Number(d.delta || 0), 0);
      timelineRaw.push({
        ts: tsEnd || tsStart,
        order: 5000 + gIdx,
        event: {
          kind: "bond_shift",
          category: "clashes",
          severity: "low",
          actor_id: String(deltas[0]?.from_id || callerId),
          target_id: deltas[0]?.to_id || null,
          ts: tsEnd || tsStart,
          title: `Constructive deliberation strengthened bonds (+${totalGain})`,
          detail: `Net +${totalGain} bond gain across ${deltas.length} link(s) (${reason.replace(/_/g, " ")}).`,
          effects: emptyEffects({ bond_deltas: deltas }),
        },
      });
    }
    gIdx += 1;
  });

  // 5. Accord ruling
  const accord = session.accord;
  if (accord) {
    const accStatus = String(
      accord.approval_status || (accord.approved ? "approved" : "pending")
    );
    const by = String(
      accord.approved_by || accord.approver_id || "heavenly_principles"
    );
    const accTs = String(accord.approved_ts || tsEnd || tsStart);
    if (accStatus === "vetoed") {
      if (counts.vetoes === 0) {
        counts.vetoes += 1;
        rawScore += 18;
      }
      driverEntries.push([24, `Accord vetoed by ${entityName(by)}`]);
      timelineRaw.push({
        ts: accTs,
        order: 20000,
        event: {
          kind: "accord_ruling",
          category: "accords",
          severity: "high",
          actor_id: by,
          target_id: null,
          ts: accTs,
          title: `Accord vetoed by ${entityName(by)}`,
          detail: String(accord.approval_rationale || accord.summary || "").slice(0, 220),
          effects: emptyEffects({ accord_status_after: "vetoed" }),
        },
      });
    } else if (accStatus === "approved" || accord.approved) {
      timelineRaw.push({
        ts: accTs,
        order: 20000,
        event: {
          kind: "accord_ruling",
          category: "accords",
          severity: "low",
          actor_id: by,
          target_id: null,
          ts: accTs,
          title:
            by === "heavenly_principles"
              ? `Accord ratified by ${entityName(by)}`
              : `Accord approved by ${entityName(by)}`,
          detail: String(accord.approval_rationale || accord.summary || "").slice(0, 220),
          effects: emptyEffects({
            accord_status_after: "approved",
            accord_rewritten: Boolean(accord.user_directive_applied),
          }),
        },
      });
    } else if (accord.user_directive_applied) {
      timelineRaw.push({
        ts: tsEnd || tsStart,
        order: 20000,
        event: {
          kind: "accord_ruling",
          category: "accords",
          severity: "medium",
          actor_id: "user",
          target_id: null,
          ts: tsEnd || tsStart,
          title: "Accord rewritten around User directive",
          detail: String(accord.summary || "").slice(0, 220),
          effects: emptyEffects({
            accord_status_after: "pending",
            accord_rewritten: true,
          }),
        },
      });
    }
  }

  const tensionScore = Math.max(0, Math.min(100, Math.trunc(rawScore)));
  const tensionLevel: ConclaveTensionLevel =
    tensionScore >= 70
      ? "crisis"
      : tensionScore >= 45
      ? "volatile"
      : tensionScore >= 20
      ? "strained"
      : "calm";

  driverEntries.sort((a, b) => b[0] - a[0] || a[1].localeCompare(b[1]));
  const tensionDrivers: string[] = [];
  for (const [, text] of driverEntries) {
    if (!tensionDrivers.includes(text)) {
      tensionDrivers.push(text);
      if (tensionDrivers.length >= 5) break;
    }
  }

  timelineRaw.sort((a, b) => {
    if (a.ts && b.ts && a.ts !== b.ts) return a.ts.localeCompare(b.ts);
    return a.order - b.order;
  });
  const dramaTimeline = timelineRaw.map((x) => x.event);

  return {
    drama_summary: {
      tension_score: tensionScore,
      tension_level: tensionLevel,
      tension_drivers: tensionDrivers,
      counts,
      total_events: dramaTimeline.length,
    },
    drama_timeline: dramaTimeline,
  };
}

export function resolveConclaveDrama(
  session: ConclaveDramaSessionInput
): ConclaveDramaBundle {
  if (!session.isLive) {
    const rec = session.record as MeetingRecordWithDrama | null | undefined;
    if (rec?.drama_summary && Array.isArray(rec.drama_timeline)) {
      return {
        drama_summary: rec.drama_summary,
        drama_timeline: rec.drama_timeline,
      };
    }
  }
  return computeClientDrama(session);
}
