import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowLeftRight,
  Award,
  BarChart3,
  ExternalLink,
  Filter,
  MessageSquare,
  Plus,
  RotateCcw,
  ShieldAlert,
  ShieldOff,
  Sparkles,
  Star,
  TrendingDown,
  TrendingUp,
  Users,
  X,
} from "lucide-react";
import { useWorkbenchStore } from "../../../store";
import type { MeetingRecord, ShadeInfo } from "../../../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  PrecisionArcGauge,
  StatusChip,
  type CelestiaTone,
} from "../CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type ShadeDetailInspectorProps } from "../types";
import {
  deriveFallbackShadeDossier,
  FACTION_BLOC_META,
  fetchShadeDossier,
  formatChannelLabel,
  formatCompactTs,
  INTERACTION_KIND_META,
  RELATIONSHIP_TIER_META,
  type ShadeDossier,
} from "./shadeRelationships";

const MEMORY_FILTERS = ["all", "grievance", "triumph", "rivalry", "redemption", "edict"] as const;
const SIBLING_SHADE_SET = new Set<string>(CELESTIA_SHADE_IDS);

type ShadeConclaveRole =
  | "convener"
  | "arbiter"
  | "lead_delegate"
  | "attendee"
  | "invitee"
  | "declined";

interface ShadeConclaveTurnExcerpt {
  round: number;
  ts: string;
  stance: string;
  mood_state: string;
  text: string;
}

interface ShadeConclaveScoreBreakdown {
  role_base: number;
  speaking: number;
  accord: number;
  momentum: number;
  interventions: number;
  rsvp: number;
}

interface ShadeConclaveMembershipItem {
  conclave_id: string;
  topic: string;
  mode: string;
  status: string;
  supervised: boolean;
  ts: string;
  ts_start: string;
  ts_end: string;
  caller_id: string | null;
  role: ShadeConclaveRole;
  rsvp_decision: string | null;
  participants: string[];
  other_participants: string[];
  turn_count: number;
  total_turns: number;
  turn_share_pct: number;
  accord_status: string | null;
  accord_summary: string;
  incoming_bond_delta: number;
  interventions_count: number;
  tension_score: number | null;
  influence_score: number;
  influence_delta: number | null;
  score_breakdown: ShadeConclaveScoreBreakdown;
  recent_turns: ShadeConclaveTurnExcerpt[];
}

interface ShadeInfluenceScoreItem {
  conclave_id: string;
  topic: string;
  ts: string;
  role: ShadeConclaveRole;
  influence_score: number;
  influence_delta: number | null;
  turn_share_pct: number;
  status: string;
  score_breakdown: ShadeConclaveScoreBreakdown;
}

interface ShadeConclaveMembershipResponse {
  ok: boolean;
  shade_id: string;
  alias: string;
  name: string;
  total_conclaves: number;
  conclave_ids: string[];
  conclaves: ShadeConclaveMembershipItem[];
  role_counts: Record<string, number>;
  influence_scores: ShadeInfluenceScoreItem[];
  average_influence: number;
  latest_influence: number | null;
  peak_influence: number;
  peak_conclave_id: string | null;
  influence_trend: "rising" | "falling" | "steady";
}

interface ShadeInfluenceResponse {
  ok: boolean;
  shade_id: string;
  alias: string;
  name: string;
  total_conclaves: number;
  filtered_conclave_id: string | null;
  average_influence: number;
  latest_influence: number | null;
  peak_influence: number;
  peak_conclave_id: string | null;
  influence_trend: "rising" | "falling" | "steady";
  scores: ShadeInfluenceScoreItem[];
}

const CONCLAVE_ROLE_META: Record<
  ShadeConclaveRole,
  { label: string; shortLabel: string; tone: CelestiaTone; base: number }
> = {
  convener: { label: "Convener", shortLabel: "Convener", tone: "gold", base: 30 },
  arbiter: { label: "Arbiter", shortLabel: "Arbiter", tone: "iris", base: 26 },
  lead_delegate: { label: "Lead Delegate", shortLabel: "Lead", tone: "cyan", base: 22 },
  attendee: { label: "Attendee", shortLabel: "Member", tone: "ok", base: 18 },
  invitee: { label: "Invitee", shortLabel: "Invited", tone: "neutral", base: 8 },
  declined: { label: "Declined", shortLabel: "Declined", tone: "err", base: 4 },
};

const SHADE_ALIAS_NORM: Record<string, string> = {
  logos: "reason",
  asmoday: "space",
  istaroth: "time",
  naberius: "life",
  ronova: "death",
  gremory: "economy",
  hp: "heavenly_principles",
  throne: "heavenly_principles",
  sovereign: "heavenly_principles",
};

function normEntityKey(raw?: string | null): string {
  const s = String(raw || "").trim().replace(/^@/, "").toLowerCase();
  return SHADE_ALIAS_NORM[s] || s;
}

function deriveFallbackConclaveMembership(
  shadeId: string,
  meetingsCache: MeetingRecord[]
): ShadeConclaveMembershipResponse {
  const canon = normEntityKey(shadeId);
  const vis = resolveEntityVisual(canon);
  const entries: ShadeConclaveMembershipItem[] = [];
  const seen = new Set<string>();

  for (const m of meetingsCache) {
    const cid = String(m.id || "").trim();
    if (!cid || seen.has(cid)) continue;
    const callerId = normEntityKey(m.caller_id);
    const invitees = (m.invitee_ids || []).map(normEntityKey).filter(Boolean);
    const attendees = (m.attendees || []).map(normEntityKey).filter(Boolean);
    const transcript = m.transcript || [];
    const speakers = transcript.map((t) => normEntityKey(t.speaker_id)).filter(Boolean);
    const rsvpKeys = Object.keys(m.rsvps || {}).map(normEntityKey);
    const participants = Array.from(
      new Set([callerId, ...invitees, ...attendees, ...speakers].filter(Boolean))
    );
    if (!participants.includes(canon) && !rsvpKeys.includes(canon)) continue;
    seen.add(cid);

    let rsvpDecision: string | null = null;
    let accepted = 0;
    let rejected = 0;
    for (const [k, v] of Object.entries(m.rsvps || {})) {
      const dec = String(v?.decision || "").toLowerCase();
      if (dec === "accepted" || dec === "mandatory") accepted += 1;
      else if (dec === "rejected" || dec === "blocked_exile") rejected += 1;
      if (normEntityKey(k) === canon) rsvpDecision = dec || null;
    }

    const myTurns = transcript.filter((t) => normEntityKey(t.speaker_id) === canon);
    const totalTurns = transcript.length;
    const turnShare = totalTurns > 0 ? Math.round((myTurns.length / totalTurns) * 1000) / 10 : 0;

    const acc = m.accord ?? null;
    const accStatus = acc
      ? String(acc.approval_status || (acc.approved ? "approved" : "pending")).toLowerCase()
      : null;
    const inDispatch = Boolean(acc?.dispatch?.shade_id && normEntityKey(acc.dispatch.shade_id) === canon);
    const inSteps = Boolean(acc?.steps?.some((st) => normEntityKey(st.shade_id) === canon));
    const isApprover = Boolean(
      acc && normEntityKey(acc.approver_id || acc.approved_by) === canon
    );

    let role: ShadeConclaveRole = "invitee";
    if (callerId === canon) role = "convener";
    else if (isApprover) role = "arbiter";
    else if (
      attendees.includes(canon) &&
      myTurns.length > 0 &&
      (inDispatch || inSteps || (totalTurns > 0 && myTurns.length / totalTurns >= 0.4))
    ) {
      role = "lead_delegate";
    } else if (attendees.includes(canon)) role = "attendee";
    else if (rsvpDecision === "rejected" || rsvpDecision === "blocked_exile") role = "declined";

    const roleBase = CONCLAVE_ROLE_META[role].base;
    const speaking =
      totalTurns > 0 && myTurns.length > 0
        ? Math.min(30, Math.round(((myTurns.length / totalTurns) * 26 + Math.min(4, myTurns.length * 1.5)) * 10) / 10)
        : 0;
    let accordPts = 0;
    if (accStatus === "approved") {
      accordPts = callerId === canon || isApprover ? 18 : inDispatch || inSteps ? 14 : attendees.includes(canon) ? 8 : 0;
    } else if (accStatus === "vetoed") {
      accordPts = callerId === canon ? -8 : inDispatch || inSteps ? -4 : 0;
    } else if (accStatus === "pending") {
      accordPts = callerId === canon || inDispatch || inSteps ? 6 : attendees.includes(canon) ? 3 : 0;
    }

    const incomingBond = (m.bond_deltas || []).reduce(
      (sum, bd) => sum + (normEntityKey(bd.to_id) === canon ? Number(bd.delta || 0) : 0),
      0
    );
    const pVals = m.psyche_deltas?.[canon] || {};
    const bondPts = Math.max(-8, Math.min(8, incomingBond * 0.5));
    const psychePts = Math.max(
      -4,
      Math.min(6, Number(pVals.merit_score || 0) * 0.6 - Math.max(0, Number(pVals.resentment || 0)) * 0.2)
    );
    const momentum = Math.round((bondPts + psychePts) * 10) / 10;
    const rsvpPts = callerId === canon ? Math.max(-6, Math.min(6, accepted * 2 - rejected * 3)) : 0;
    const score = Math.round(Math.max(0, Math.min(100, roleBase + speaking + accordPts + momentum + rsvpPts)) * 10) / 10;

    entries.push({
      conclave_id: cid,
      topic: m.topic || "Conclave Session",
      mode: m.mode || "unsupervised_conclave",
      status: m.status || "completed",
      supervised: Boolean(m.supervised),
      ts: m.ts_end || m.ts_start || "",
      ts_start: m.ts_start || "",
      ts_end: m.ts_end || "",
      caller_id: callerId || null,
      role,
      rsvp_decision: rsvpDecision,
      participants,
      other_participants: participants.filter((p) => p !== canon),
      turn_count: myTurns.length,
      total_turns: totalTurns,
      turn_share_pct: turnShare,
      accord_status: accStatus,
      accord_summary: String(acc?.summary || "").slice(0, 200),
      incoming_bond_delta: Math.round(incomingBond * 10) / 10,
      interventions_count: (m.interventions || []).length,
      tension_score: null,
      influence_score: score,
      influence_delta: null,
      score_breakdown: {
        role_base: roleBase,
        speaking,
        accord: accordPts,
        momentum,
        interventions: 0,
        rsvp: rsvpPts,
      },
      recent_turns: myTurns.slice(-3).map((t) => ({
        round: t.round || 0,
        ts: t.ts || "",
        stance: t.stance || "",
        mood_state: t.mood_state || "",
        text: String(t.text || "").slice(0, 200),
      })),
    });
  }

  entries.sort((a, b) => a.ts.localeCompare(b.ts) || a.conclave_id.localeCompare(b.conclave_id));
  let prev: number | null = null;
  for (const e of entries) {
    if (prev !== null) e.influence_delta = Math.round((e.influence_score - prev) * 10) / 10;
    prev = e.influence_score;
  }
  entries.reverse();

  const roleCounts: Record<string, number> = {};
  for (const e of entries) roleCounts[e.role] = (roleCounts[e.role] || 0) + 1;
  const influenceScores: ShadeInfluenceScoreItem[] = entries.map((e) => ({
    conclave_id: e.conclave_id,
    topic: e.topic,
    ts: e.ts,
    role: e.role,
    influence_score: e.influence_score,
    influence_delta: e.influence_delta,
    turn_share_pct: e.turn_share_pct,
    status: e.status,
    score_breakdown: e.score_breakdown,
  }));

  const avg = entries.length
    ? Math.round((entries.reduce((s, e) => s + e.influence_score, 0) / entries.length) * 10) / 10
    : 0;
  const peak = entries.reduce<ShadeConclaveMembershipItem | null>(
    (best, e) => (!best || e.influence_score > best.influence_score ? e : best),
    null
  );
  const latestDelta = entries[0]?.influence_delta ?? null;
  const trend: "rising" | "falling" | "steady" =
    latestDelta !== null && latestDelta >= 3
      ? "rising"
      : latestDelta !== null && latestDelta <= -3
      ? "falling"
      : "steady";

  return {
    ok: true,
    shade_id: canon,
    alias: canon,
    name: vis.name,
    total_conclaves: entries.length,
    conclave_ids: entries.map((e) => e.conclave_id),
    conclaves: entries,
    role_counts: roleCounts,
    influence_scores: influenceScores,
    average_influence: avg,
    latest_influence: entries[0]?.influence_score ?? null,
    peak_influence: peak?.influence_score ?? 0,
    peak_conclave_id: peak?.conclave_id ?? null,
    influence_trend: trend,
  };
}

function influenceBarColor(score: number, selected: boolean): string {
  if (selected) return "var(--cel-cyan)";
  if (score >= 70) return "var(--cel-gold)";
  if (score >= 45) return "var(--cel-state-ok)";
  if (score >= 25) return "var(--cel-iris)";
  return "var(--cel-state-err)";
}

function formatSignedFloat(val: number): string {
  const fixed = Number.isInteger(val) ? `${val}` : val.toFixed(1);
  return val >= 0 ? `+${fixed}` : fixed;
}

function dispositionChip(shade: ShadeInfo): { label: string; tone: CelestiaTone } {
  if (shade.status === "exiled") return { label: "In Exile", tone: "neutral" };
  if (shade.resentment >= 65) return { label: "Defiant", tone: "err" };
  if (shade.resentment >= 40 || shade.status === "stripped") return { label: "Resentful", tone: "err" };
  if (shade.status === "censured") return { label: "Guarded", tone: "warn" };
  if (shade.loyalty >= 85) return { label: "Loyal", tone: "ok" };
  return { label: "Independent", tone: "cyan" };
}

function memoryKindTone(kind: string): CelestiaTone {
  if (kind === "grievance") return "err";
  if (kind === "redemption" || kind === "triumph") return "ok";
  if (kind === "rivalry") return "warn";
  return "gold";
}

function formatSigned(val: number): string {
  return val >= 0 ? `+${val}` : `${val}`;
}

export function ShadeDetailInspector({ shadeId }: ShadeDetailInspectorProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const blackboardItems = useWorkbenchStore((s) => s.blackboardItems);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);

  const adminMode = useCelestiaLayoutStore((s) => s.adminMode);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);

  const [memFilter, setMemFilter] = useState<string>("all");
  const [grantInput, setGrantInput] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [remoteDossier, setRemoteDossier] = useState<ShadeDossier | null>(null);
  const [remoteConclaves, setRemoteConclaves] = useState<ShadeConclaveMembershipResponse | null>(null);
  const [remoteInfluence, setRemoteInfluence] = useState<ShadeInfluenceResponse | null>(null);
  const [selectedConclaveId, setSelectedConclaveId] = useState<string | null>(null);

  const shade = shadesStatus?.shades?.[shadeId];
  const meta = resolveEntityVisual(shadeId);

  const fallbackDossier = useMemo(
    () => deriveFallbackShadeDossier(shadeId, shadesStatus, meetingsCache, blackboardItems),
    [shadeId, shadesStatus, meetingsCache, blackboardItems]
  );

  const fallbackConclaves = useMemo(
    () => deriveFallbackConclaveMembership(shadeId, meetingsCache),
    [shadeId, meetingsCache]
  );

  // Reset active conclave filter when switching shades
  useEffect(() => {
    setSelectedConclaveId(null);
  }, [shadeId]);

  // Strictly event-driven fetch on shadeId or celestiaVersion change (zero polling)
  useEffect(() => {
    if (!shadeId || !SIBLING_SHADE_SET.has(shadeId)) return;
    const ctrl = new AbortController();
    fetchShadeDossier(shadeId, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted && data?.ok) {
          setRemoteDossier(data);
        }
      })
      .catch((err) => {
        if (ctrl.signal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        // Fallback dossier stays displayed cleanly
      });

    const safeId = encodeURIComponent(shadeId);
    Promise.allSettled([
      fetch(`/api/celestia/shade/${safeId}/conclaves`, { signal: ctrl.signal }).then((r) =>
        r.ok ? (r.json() as Promise<ShadeConclaveMembershipResponse>) : null
      ),
      fetch(`/api/celestia/shade/${safeId}/influence`, { signal: ctrl.signal }).then((r) =>
        r.ok ? (r.json() as Promise<ShadeInfluenceResponse>) : null
      ),
    ]).then(([conclavesRes, influenceRes]) => {
      if (ctrl.signal.aborted) return;
      if (conclavesRes.status === "fulfilled" && conclavesRes.value?.ok) {
        setRemoteConclaves(conclavesRes.value);
      }
      if (influenceRes.status === "fulfilled" && influenceRes.value?.ok) {
        setRemoteInfluence(influenceRes.value);
      }
    });

    return () => {
      ctrl.abort();
    };
  }, [shadeId, celestiaVersion]);

  const dossier =
    (remoteDossier && remoteDossier.shade_id === shadeId ? remoteDossier : null) ??
    fallbackDossier;

  const activeConclaves =
    (remoteConclaves && remoteConclaves.shade_id === shadeId ? remoteConclaves : null) ??
    fallbackConclaves;

  const activeInfluenceScores =
    remoteInfluence && remoteInfluence.shade_id === shadeId
      ? remoteInfluence.scores
      : activeConclaves.influence_scores;

  const selectedConclave = useMemo(
    () =>
      selectedConclaveId
        ? activeConclaves.conclaves.find((c) => c.conclave_id === selectedConclaveId) ?? null
        : null,
    [activeConclaves.conclaves, selectedConclaveId]
  );

  const displayedPeers = useMemo(() => {
    const allPeers = dossier?.relationships.peers || [];
    if (!selectedConclave || selectedConclave.other_participants.length === 0) return allPeers;
    const memberSet = new Set(selectedConclave.other_participants);
    const filtered = allPeers.filter((p) => memberSet.has(p.shade_id));
    return filtered.length > 0 ? filtered : allPeers;
  }, [dossier?.relationships.peers, selectedConclave]);

  const displayedInteractions = useMemo(() => {
    const allItems = dossier?.recent_interactions || [];
    if (!selectedConclave) return allItems;
    return allItems.filter(
      (item) =>
        item.meeting_id === selectedConclave.conclave_id ||
        item.id === selectedConclave.conclave_id
    );
  }, [dossier?.recent_interactions, selectedConclave]);

  const filteredMemories = useMemo(() => {
    const raw = [...(shade?.memories || [])].reverse();
    if (memFilter === "all") return raw;
    return raw.filter((m) => m.kind === memFilter);
  }, [shade?.memories, memFilter]);

  if (!shade) {
    return (
      <div className="p-4 text-center space-y-2.5">
        <div className="inline-flex">
          <EntityMedallion entityId={shadeId} size="md" variant="orbital" />
        </div>
        <div className="text-[12.5px] font-semibold" style={{ color: meta.accentVar }}>
          {meta.name}
        </div>
        <p className="text-[11px] text-[var(--cel-text-3)]">
          Awaiting Pantheon telemetry snapshot for {meta.title}.
        </p>
      </div>
    );
  }

  const disp = dispositionChip(shade);
  const isExiled = shade.status === "exiled";
  const strippedEntries = Object.entries(shade.stripped_authorities || {});
  const factionMeta = dossier ? FACTION_BLOC_META[dossier.faction.bloc] : null;
  const kindCountEntries = dossier
    ? Object.entries(dossier.memory_kind_counts || {}).sort((a, b) => b[1] - a[1])
    : [];

  const handleTribunal = async (payload: Parameters<typeof runTribunalAction>[0]) => {
    const key = `${payload.action}:${payload.authority || payload.shade_id || ""}`;
    setBusyKey(key);
    setActionError(null);
    const res = await runTribunalAction(payload);
    setBusyKey(null);
    if (!res.ok) setActionError(res.error || "Tribunal action failed.");
  };

  const handleGrantCustom = async () => {
    const auth = grantInput.trim();
    if (!auth) return;
    await handleTribunal({
      action: "grant",
      shade_id: shade.id,
      authority: auth,
      reason: "Granted via admin inspector",
    });
    setGrantInput("");
  };

  const renderActorChip = (actorId: string, keyPrefix: string) => {
    const vis = resolveEntityVisual(actorId);
    const clickable = SIBLING_SHADE_SET.has(actorId) && actorId !== shade.id;
    if (clickable) {
      return (
        <button
          key={`${keyPrefix}:${actorId}`}
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            selectShade(actorId, true);
          }}
          title={`Inspect ${vis.name}`}
          className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-medium transition hover:border-[var(--cel-cyan-line)] hover:text-[var(--cel-cyan)]"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-hairline)",
            color: "var(--cel-text-2)",
          }}
        >
          <EntitySigil entityId={actorId} size={10} className="shrink-0" />
          <span>{vis.shortName}</span>
        </button>
      );
    }
    return (
      <span
        key={`${keyPrefix}:${actorId}`}
        className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-medium"
        style={{
          backgroundColor: "var(--cel-elevated)",
          borderColor: "var(--cel-hairline)",
          color: "var(--cel-text-3)",
        }}
      >
        <EntitySigil entityId={actorId} size={10} className="shrink-0" />
        <span>{vis.shortName}</span>
      </span>
    );
  };

  return (
    <div className="p-3.5 space-y-4">
      {/* Orbital Medallion Header */}
      <div className="cel-panel p-3 space-y-2.5">
        <div className="flex items-start gap-3">
          <EntityMedallion
            entityId={shade.id}
            size="lg"
            variant="orbital"
            status={shade.status}
            mood={shade.mood_state}
          />
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex items-center justify-between gap-2">
              <h3
                className="text-[14px] font-semibold tracking-[-0.015em] truncate"
                style={{ color: meta.accentVar }}
              >
                {shade.name}
              </h3>
              <StatusChip label={shade.current_tier} tone="neutral" size="sm" />
            </div>
            <div className="text-[11px] text-[var(--cel-text-3)] truncate">{shade.title}</div>
            <div className="flex flex-wrap items-center gap-1">
              <StatusChip label={disp.label} tone={disp.tone} size="sm" />
              <StatusChip label={shade.mood_state} tone="neutral" mono={false} size="sm" />
              {shade.error_streak > 0 && (
                <StatusChip label={`streak ${shade.error_streak}`} tone="warn" size="sm" />
              )}
            </div>
          </div>
        </div>

        <p className="text-[11.5px] italic leading-relaxed text-[var(--cel-text-2)]">
          &ldquo;{shade.motto}&rdquo;
        </p>

        {/* Quick Actions */}
        <div className="flex flex-wrap gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
          <button
            type="button"
            onClick={() => {
              openChamberSession(shade.id);
              openChamberFor(shade.id, "inspector");
            }}
            className="cel-btn cel-btn-cyan h-7 px-2.5 text-[11px]"
          >
            <MessageSquare className="w-3 h-3" />
            Converse
          </button>
          <button
            type="button"
            onClick={() => injectComposerPrompt(`@${shade.alias} `)}
            className="cel-btn h-7 px-2.5 text-[11px]"
          >
            Summon
          </button>
          <button
            type="button"
            onClick={() => openCelestiaTab("conclaves", shade.id)}
            className="cel-btn h-7 px-2.5 text-[11px]"
          >
            Meetings
          </button>
        </div>
      </div>

      {/* Psyche Telemetry (2x2 Precision Arc Gauges) */}
      <div className="space-y-2">
        <div className="cel-telemetry">Psyche Telemetry</div>
        <div className="grid grid-cols-2 gap-2">
          {[
            { label: "Merit", value: shade.merit_score, tone: "cyan" as CelestiaTone },
            { label: "Pride", value: shade.pride, tone: "iris" as CelestiaTone },
            { label: "Resentment", value: shade.resentment, tone: "err" as CelestiaTone },
            { label: "Loyalty", value: shade.loyalty, tone: "ok" as CelestiaTone },
          ].map((g) => (
            <div key={g.label} className="cel-panel p-2 flex items-center justify-center">
              <PrecisionArcGauge label={g.label} value={g.value} tone={g.tone} size={52} />
            </div>
          ))}
        </div>
      </div>

      {/* Memory Highlights */}
      {dossier && (dossier.memory_highlights.length > 0 || kindCountEntries.length > 0) && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry inline-flex items-center gap-1">
              <Sparkles className="w-3 h-3" style={{ color: "var(--cel-gold)" }} />
              Memory Highlights
            </span>
            <span className="text-[10px] font-mono text-[var(--cel-text-3)] tabular-nums">
              {dossier.memory_pinned_count} pinned · {dossier.memory_total} total
            </span>
          </div>
          {kindCountEntries.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {kindCountEntries.map(([kind, cnt]) => (
                <StatusChip
                  key={kind}
                  label={`${kind} ${cnt}`}
                  tone={memoryKindTone(kind)}
                  size="sm"
                />
              ))}
            </div>
          )}
          <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
            {dossier.memory_highlights.slice(0, 5).map((m) => (
              <div
                key={`hl:${m.id}`}
                className="p-2.5 space-y-1.5 text-[11px]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-1.5 flex-wrap">
                  <div className="flex items-center gap-1">
                    <StatusChip label={m.kind} tone={memoryKindTone(m.kind)} size="sm" />
                    {m.pinned && (
                      <span
                        title="Pinned memory"
                        className="inline-flex items-center gap-0.5 px-1 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-gold-soft)",
                          borderColor: "var(--cel-gold-line)",
                          color: "var(--cel-gold)",
                        }}
                      >
                        <Star className="w-2.5 h-2.5 fill-current" />
                        Pinned
                      </span>
                    )}
                    <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                      W{m.weight}
                      {m.count > 1 ? ` ×${m.count}` : ""}
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-[var(--cel-text-4)]">
                    {formatCompactTs(m.ts)}
                  </span>
                </div>
                <p className="leading-relaxed text-[var(--cel-text-2)]">{m.summary}</p>
                {m.actors.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1">
                    {m.actors.map((aid) => renderActorChip(aid, `hl:${m.id}`))}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Faction & Coalition Ties */}
      {dossier && factionMeta && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry">Faction &amp; Coalition Ties</span>
            <StatusChip label={factionMeta.label} tone={factionMeta.tone} size="sm" dot />
          </div>
          <div className="cel-panel p-2.5 space-y-2 text-[11px]">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Archetype</span>
              <span className="font-medium text-[var(--cel-text-1)] truncate">
                {dossier.faction.archetype}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Preferred Channel</span>
              <span className="font-mono text-[10.5px] text-[var(--cel-text-2)]">
                {formatChannelLabel(dossier.faction.preferred_channel)}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--cel-text-3)]">Credibility</span>
              <div className="flex items-center gap-1.5">
                <span className="font-mono tabular-nums font-semibold text-[var(--cel-text-1)]">
                  {dossier.faction.credibility}/100
                </span>
                {dossier.faction.cry_wolf_strikes > 0 && (
                  <StatusChip
                    label={`${dossier.faction.cry_wolf_strikes} strike${
                      dossier.faction.cry_wolf_strikes > 1 ? "s" : ""
                    }`}
                    tone="warn"
                    size="sm"
                  />
                )}
              </div>
            </div>
            <div className="flex items-center justify-between gap-2 text-[10.5px]">
              <span className="text-[var(--cel-text-3)]">Legislature</span>
              <span className="font-mono tabular-nums text-[var(--cel-text-2)]">
                {dossier.faction.bills_sponsored_count} bills · {dossier.faction.laws_enacted_count} laws
              </span>
            </div>

            {dossier.faction.coalition_partners.length > 0 && (
              <div
                className="pt-2 border-t space-y-1.5"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="text-[10px] font-mono uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                  Coalition Partners
                </div>
                <div className="flex flex-wrap gap-1">
                  {dossier.faction.coalition_partners.map((partner) => {
                    const vis = resolveEntityVisual(partner.shade_id);
                    return (
                      <button
                        key={partner.shade_id}
                        type="button"
                        onClick={() => selectShade(partner.shade_id, true)}
                        title={`${partner.reason.replace(/_/g, " ")}${
                          partner.alignment_pct !== null ? ` · ${partner.alignment_pct}% co-vote` : ""
                        }`}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-medium transition hover:border-[var(--cel-cyan-line)]"
                        style={{
                          backgroundColor: "var(--cel-elevated)",
                          borderColor: "var(--cel-hairline-strong)",
                          color: "var(--cel-text-1)",
                        }}
                      >
                        <EntitySigil entityId={partner.shade_id} size={11} className="shrink-0" />
                        <span>{vis.shortName}</span>
                        {partner.alignment_pct !== null && (
                          <span className="font-mono tabular-nums text-[var(--cel-cyan)]">
                            {Math.round(partner.alignment_pct)}%
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {dossier.faction.active_sanctions.length > 0 && (
              <div
                className="pt-2 border-t space-y-1"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                {dossier.faction.active_sanctions.map((sanc) => (
                  <div
                    key={sanc.id}
                    className="px-2 py-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] flex items-start gap-1.5"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <AlertTriangle className="w-3 h-3 shrink-0 mt-0.5" />
                    <span className="leading-snug">
                      Sanctioned: {sanc.reason || "Treasury sanction active"}
                    </span>
                  </div>
                ))}
              </div>
            )}

            {dossier.faction.gremory_dossiers.length > 0 && (
              <div
                className="pt-2 border-t space-y-1"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="text-[10px] font-mono uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                  Gremory Dossiers ({dossier.faction.gremory_dossiers.length})
                </div>
                {dossier.faction.gremory_dossiers.slice(0, 2).map((gd) => (
                  <div
                    key={gd.id}
                    className="px-2 py-1 rounded-[var(--cel-r-chip)] border text-[10.5px] text-[var(--cel-text-2)]"
                    style={{
                      backgroundColor: "var(--cel-iris-soft)",
                      borderColor: "var(--cel-iris-line)",
                    }}
                  >
                    <span className="font-mono text-[var(--cel-iris)] uppercase mr-1">
                      {gd.channel}
                    </span>
                    {gd.evidence}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Conclave Membership & Influence Tracker */}
      <div className="space-y-2" data-testid="conclave-membership-section">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1">
            <Users className="w-3 h-3" style={{ color: "var(--cel-iris)" }} />
            Conclave Membership &amp; Influence
          </span>
          <div className="flex items-center gap-1.5">
            {activeConclaves.total_conclaves > 0 && (
              <StatusChip
                label={`${activeConclaves.influence_trend} · avg ${activeConclaves.average_influence.toFixed(1)}`}
                tone={
                  activeConclaves.influence_trend === "rising"
                    ? "ok"
                    : activeConclaves.influence_trend === "falling"
                    ? "err"
                    : "neutral"
                }
                size="sm"
              />
            )}
            <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
              {activeConclaves.total_conclaves}
            </span>
          </div>
        </div>

        <div className="cel-panel p-2.5 space-y-2.5 text-[11px]">
          {activeConclaves.conclaves.length === 0 ? (
            <div className="py-1.5 text-center text-[var(--cel-text-3)]">
              No conclave memberships recorded yet.
            </div>
          ) : (
            <>
              {/* Clickable Conclave Membership Chips */}
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[10px] font-mono uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                    Memberships (click to filter)
                  </span>
                  {selectedConclave && (
                    <button
                      type="button"
                      onClick={() => setSelectedConclaveId(null)}
                      className="inline-flex items-center gap-0.5 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
                    >
                      <X className="w-2.5 h-2.5" />
                      Clear filter
                    </button>
                  )}
                </div>
                <div className="flex flex-wrap gap-1">
                  {activeConclaves.conclaves.slice(0, 8).map((c) => {
                    const isSelected = selectedConclaveId === c.conclave_id;
                    const rMeta = CONCLAVE_ROLE_META[c.role] || CONCLAVE_ROLE_META.invitee;
                    return (
                      <button
                        key={c.conclave_id}
                        type="button"
                        aria-pressed={isSelected}
                        data-conclave-id={c.conclave_id}
                        onClick={() =>
                          setSelectedConclaveId((prev) =>
                            prev === c.conclave_id ? null : c.conclave_id
                          )
                        }
                        title={`${c.topic} · ${rMeta.label} · Influence ${c.influence_score.toFixed(1)}`}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] transition max-w-full"
                        style={{
                          backgroundColor: isSelected
                            ? "var(--cel-cyan-soft)"
                            : "var(--cel-elevated)",
                          borderColor: isSelected
                            ? "var(--cel-cyan-line)"
                            : "var(--cel-hairline-strong)",
                          color: isSelected ? "var(--cel-cyan)" : "var(--cel-text-1)",
                        }}
                      >
                        <StatusChip label={rMeta.shortLabel} tone={rMeta.tone} size="sm" />
                        <span className="truncate max-w-[108px] font-medium">{c.topic}</span>
                        <span className="font-mono tabular-nums font-semibold shrink-0">
                          {Math.round(c.influence_score)}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Influence Mini-Bar Chart */}
              <div
                className="pt-2 border-t space-y-1.5"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-2 text-[10px] font-mono">
                  <span className="inline-flex items-center gap-1 uppercase tracking-[0.04em] text-[var(--cel-text-3)]">
                    <BarChart3 className="w-3 h-3" style={{ color: "var(--cel-cyan)" }} />
                    Influence Across Conclaves
                  </span>
                  <span className="tabular-nums text-[var(--cel-text-2)]">
                    Avg {activeConclaves.average_influence.toFixed(1)} · Peak{" "}
                    {activeConclaves.peak_influence.toFixed(1)}
                  </span>
                </div>

                <div className="space-y-1.5" role="list" aria-label="Conclave influence scores">
                  {activeInfluenceScores.slice(0, 6).map((sc) => {
                    const isSelected = selectedConclaveId === sc.conclave_id;
                    const rMeta = CONCLAVE_ROLE_META[sc.role] || CONCLAVE_ROLE_META.invitee;
                    const widthPct = Math.max(4, Math.min(100, sc.influence_score));
                    const barColor = influenceBarColor(sc.influence_score, isSelected);
                    return (
                      <button
                        key={`bar:${sc.conclave_id}`}
                        type="button"
                        role="listitem"
                        onClick={() =>
                          setSelectedConclaveId((prev) =>
                            prev === sc.conclave_id ? null : sc.conclave_id
                          )
                        }
                        className="w-full text-left rounded-[var(--cel-r-chip)] px-1.5 py-1 transition hover:bg-[var(--cel-elevated)]"
                        style={{
                          boxShadow: isSelected ? "inset 0 0 0 1px var(--cel-cyan-line)" : undefined,
                          backgroundColor: isSelected ? "var(--cel-cyan-soft)" : "transparent",
                        }}
                      >
                        <div className="flex items-center justify-between gap-2 text-[10px] mb-0.5">
                          <span className="truncate text-[var(--cel-text-2)]">
                            <span className="font-medium text-[var(--cel-text-1)]">
                              {sc.topic}
                            </span>{" "}
                            <span className="font-mono text-[var(--cel-text-4)]">
                              · {rMeta.shortLabel}
                            </span>
                          </span>
                          <span className="inline-flex items-center gap-1 font-mono tabular-nums shrink-0">
                            <span className="font-semibold text-[var(--cel-text-1)]">
                              {sc.influence_score.toFixed(1)}
                            </span>
                            {sc.influence_delta !== null && (
                              <span
                                className="inline-flex items-center gap-0.5"
                                style={{
                                  color:
                                    sc.influence_delta > 0
                                      ? "var(--cel-state-ok)"
                                      : sc.influence_delta < 0
                                      ? "var(--cel-state-err)"
                                      : "var(--cel-text-3)",
                                }}
                              >
                                {sc.influence_delta > 0 ? (
                                  <TrendingUp className="w-2.5 h-2.5" />
                                ) : sc.influence_delta < 0 ? (
                                  <TrendingDown className="w-2.5 h-2.5" />
                                ) : null}
                                {formatSignedFloat(sc.influence_delta)}
                              </span>
                            )}
                          </span>
                        </div>
                        <div
                          className="h-1.5 w-full rounded-full overflow-hidden"
                          style={{ backgroundColor: "var(--cel-elevated)" }}
                        >
                          <div
                            className="h-full rounded-full transition-all duration-200"
                            style={{ width: `${widthPct}%`, backgroundColor: barColor }}
                          />
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Filtered Conclave Activity Context Card */}
              {selectedConclave && (
                <div
                  className="pt-2 border-t space-y-2"
                  style={{ borderColor: "var(--cel-hairline)" }}
                  data-testid="conclave-filter-context"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-1 text-[10px] font-mono uppercase text-[var(--cel-cyan)]">
                        <Filter className="w-2.5 h-2.5 shrink-0" />
                        Filtered Context
                      </div>
                      <div className="font-semibold text-[var(--cel-text-1)] leading-snug truncate">
                        {selectedConclave.topic}
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <button
                        type="button"
                        onClick={() =>
                          openCelestiaTab("conclaves", shade.id, selectedConclave.conclave_id)
                        }
                        className="inline-flex items-center gap-0.5 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
                      >
                        Open Conclave
                        <ExternalLink className="w-2.5 h-2.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => setSelectedConclaveId(null)}
                        aria-label="Clear conclave filter"
                        className="p-0.5 rounded hover:bg-[var(--cel-elevated)] text-[var(--cel-text-3)] hover:text-[var(--cel-text-1)]"
                      >
                        <X className="w-3 h-3" />
                      </button>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-1">
                    <StatusChip
                      label={(CONCLAVE_ROLE_META[selectedConclave.role] || CONCLAVE_ROLE_META.invitee).label}
                      tone={(CONCLAVE_ROLE_META[selectedConclave.role] || CONCLAVE_ROLE_META.invitee).tone}
                      size="sm"
                    />
                    <StatusChip
                      label={selectedConclave.status.replace(/_/g, " ")}
                      tone="neutral"
                      size="sm"
                    />
                    {selectedConclave.accord_status && (
                      <StatusChip
                        label={`Accord ${selectedConclave.accord_status}`}
                        tone={
                          selectedConclave.accord_status === "approved"
                            ? "ok"
                            : selectedConclave.accord_status === "vetoed"
                            ? "err"
                            : "warn"
                        }
                        size="sm"
                      />
                    )}
                  </div>

                  <div className="grid grid-cols-2 gap-1.5 text-[10px] font-mono tabular-nums">
                    <div
                      className="px-2 py-1 rounded-[var(--cel-r-chip)] border"
                      style={{
                        backgroundColor: "var(--cel-elevated)",
                        borderColor: "var(--cel-hairline)",
                      }}
                    >
                      <span className="text-[var(--cel-text-3)]">Turns </span>
                      <span className="text-[var(--cel-text-1)] font-semibold">
                        {selectedConclave.turn_count}/{selectedConclave.total_turns} (
                        {Math.round(selectedConclave.turn_share_pct)}%)
                      </span>
                    </div>
                    <div
                      className="px-2 py-1 rounded-[var(--cel-r-chip)] border"
                      style={{
                        backgroundColor: "var(--cel-elevated)",
                        borderColor: "var(--cel-hairline)",
                      }}
                    >
                      <span className="text-[var(--cel-text-3)]">Bond Δ </span>
                      <span
                        className="font-semibold"
                        style={{
                          color:
                            selectedConclave.incoming_bond_delta > 0
                              ? "var(--cel-state-ok)"
                              : selectedConclave.incoming_bond_delta < 0
                              ? "var(--cel-state-err)"
                              : "var(--cel-text-2)",
                        }}
                      >
                        {formatSignedFloat(selectedConclave.incoming_bond_delta)}
                      </span>
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-x-2.5 gap-y-0.5 text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                    <span>Role {selectedConclave.score_breakdown.role_base}</span>
                    <span>Speech {selectedConclave.score_breakdown.speaking}</span>
                    <span>Accord {formatSignedFloat(selectedConclave.score_breakdown.accord)}</span>
                    <span>Momentum {formatSignedFloat(selectedConclave.score_breakdown.momentum)}</span>
                  </div>

                  {selectedConclave.accord_summary && (
                    <p className="text-[10.5px] leading-relaxed text-[var(--cel-text-2)]">
                      {selectedConclave.accord_summary}
                    </p>
                  )}

                  {selectedConclave.other_participants.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="text-[10px] font-mono text-[var(--cel-text-3)] mr-0.5">
                        With
                      </span>
                      {selectedConclave.other_participants.map((aid) =>
                        renderActorChip(aid, `cc:${selectedConclave.conclave_id}`)
                      )}
                    </div>
                  )}

                  {selectedConclave.recent_turns.length > 0 && (
                    <div className="space-y-1">
                      {selectedConclave.recent_turns.slice(-2).map((turn, idx) => (
                        <div
                          key={`rt:${selectedConclave.conclave_id}:${idx}`}
                          className="px-2 py-1.5 rounded-[var(--cel-r-chip)] border text-[10.5px] space-y-0.5"
                          style={{
                            backgroundColor: "var(--cel-elevated)",
                            borderColor: "var(--cel-hairline)",
                          }}
                        >
                          <div className="flex items-center justify-between text-[9.5px] font-mono text-[var(--cel-text-3)]">
                            <span>
                              R{turn.round || idx + 1}
                              {turn.stance ? ` · ${turn.stance}` : ""}
                            </span>
                            <span>{formatCompactTs(turn.ts)}</span>
                          </div>
                          <p className="text-[var(--cel-text-2)] line-clamp-2 leading-snug">
                            {turn.text}
                          </p>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </div>

      {/* Soft-Cap Token Stewardship (Gremory) */}
      {shade.soft_cap && (
        <div className="space-y-2">
          <div className="cel-telemetry">Soft-Cap Token Ledger · Gremory</div>
          <div className="cel-panel p-2.5 space-y-1.5 text-[11px]">
            <div className="flex items-center justify-between font-mono tabular-nums">
              <span className="text-[var(--cel-text-3)]">Daily Allowance</span>
              <span className="text-[var(--cel-text-1)] font-semibold">
                {shade.soft_cap.daily_used_tokens.toLocaleString()} / {shade.soft_cap.effective_daily_cap_tokens.toLocaleString()} tok ({shade.soft_cap.daily_pct}%)
              </span>
            </div>
            <div className="flex items-center justify-between font-mono tabular-nums">
              <span className="text-[var(--cel-text-3)]">Per-Run Soft Cap</span>
              <span className="text-[var(--cel-text-2)]">
                {shade.soft_cap.effective_run_cap_tokens.toLocaleString()} tok · Essential Safe
              </span>
            </div>
            {shade.soft_cap.active_dispensation && (
              <div className="pt-1 border-t text-[10.5px] text-[var(--cel-cyan)]" style={{ borderColor: "var(--cel-hairline)" }}>
                Dispensation Active ({shade.soft_cap.active_dispensation.runs_remaining} run left): {shade.soft_cap.active_dispensation.rationale}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Allies, Rivals & Reciprocal Matrix */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry inline-flex items-center gap-1">
            <ArrowLeftRight className="w-3 h-3" />
            Allies, Rivals &amp; Reciprocal Matrix
          </span>
          {selectedConclave && selectedConclave.other_participants.length > 0 && (
            <div className="flex items-center gap-1">
              <StatusChip label="Conclave members" tone="cyan" size="sm" />
              <button
                type="button"
                onClick={() => setSelectedConclaveId(null)}
                className="text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
              >
                Show all
              </button>
            </div>
          )}
        </div>

        {dossier &&
          (dossier.relationships.trusted_allies.length > 0 ||
            dossier.relationships.rivals.length > 0) && (
            <div className="cel-panel p-2 space-y-1.5 text-[10.5px]">
              {dossier.relationships.trusted_allies.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[10px] font-mono uppercase text-[var(--cel-state-ok)] mr-1">
                    Allies
                  </span>
                  {dossier.relationships.trusted_allies.map((ally) => (
                    <button
                      key={`ally:${ally.shade_id}`}
                      type="button"
                      onClick={() => selectShade(ally.shade_id, true)}
                      className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border transition hover:opacity-85"
                      style={{
                        backgroundColor: "var(--cel-state-ok-soft)",
                        borderColor: "var(--cel-state-ok-line)",
                        color: "var(--cel-state-ok)",
                      }}
                    >
                      <EntitySigil entityId={ally.shade_id} size={10} />
                      <span>{ally.name}</span>
                    </button>
                  ))}
                </div>
              )}
              {dossier.relationships.rivals.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[10px] font-mono uppercase text-[var(--cel-state-err)] mr-1">
                    Rivals
                  </span>
                  {dossier.relationships.rivals.map((rival) => (
                    <button
                      key={`rival:${rival.shade_id}`}
                      type="button"
                      onClick={() => selectShade(rival.shade_id, true)}
                      className="inline-flex items-center gap-1 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border transition hover:opacity-85"
                      style={{
                        backgroundColor: "var(--cel-state-err-soft)",
                        borderColor: "var(--cel-state-err-line)",
                        color: "var(--cel-state-err)",
                      }}
                    >
                      <EntitySigil entityId={rival.shade_id} size={10} />
                      <span>{rival.name}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

        {dossier && dossier.relationships.authority_grudges.length > 0 && (
          <div
            className="px-2.5 py-2 rounded-[var(--cel-r-panel)] border text-[10.5px] space-y-1"
            style={{
              backgroundColor: "var(--cel-state-err-soft)",
              borderColor: "var(--cel-state-err-line)",
              color: "var(--cel-state-err)",
            }}
          >
            <div className="flex items-center gap-1 font-mono uppercase text-[10px] font-semibold">
              <ShieldOff className="w-3 h-3 shrink-0" />
              Authority-Theft Grudges ({dossier.relationships.authority_grudges.length})
            </div>
            {dossier.relationships.authority_grudges.map((g, i) => (
              <div key={`${g.authority}:${g.direction}:${i}`} className="text-[var(--cel-text-2)]">
                {g.direction === "stolen_by" ? (
                  <>
                    <span className="font-mono text-[var(--cel-state-err)]">{g.authority}</span> held
                    by{" "}
                    {SIBLING_SHADE_SET.has(g.other_shade_id) ? (
                      <button
                        type="button"
                        onClick={() => selectShade(g.other_shade_id, true)}
                        className="underline font-medium hover:text-[var(--cel-cyan)]"
                      >
                        {g.other_name}
                      </button>
                    ) : (
                      <span className="font-medium">{g.other_name}</span>
                    )}
                  </>
                ) : (
                  <>
                    Holds <span className="font-mono text-[var(--cel-gold)]">{g.authority}</span> from{" "}
                    <button
                      type="button"
                      onClick={() => selectShade(g.other_shade_id, true)}
                      className="underline font-medium hover:text-[var(--cel-cyan)]"
                    >
                      {g.other_name}
                    </button>
                  </>
                )}
              </div>
            ))}
          </div>
        )}

        <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
          {displayedPeers.map((peer) => {
            const tierMeta = RELATIONSHIP_TIER_META[peer.tier];
            const outClamped = Math.max(-100, Math.min(100, peer.outgoing_bond));
            const inClamped = Math.max(-100, Math.min(100, peer.incoming_bond));
            const asymLarge = Math.abs(peer.asymmetry) >= 15;
            const hasTheft =
              peer.holds_my_stripped_authorities.length > 0 ||
              peer.i_hold_their_stripped_authorities.length > 0;

            return (
              <button
                key={peer.shade_id}
                type="button"
                onClick={() => selectShade(peer.shade_id, true)}
                className="w-full text-left px-2.5 py-2 space-y-1.5 text-[11px] transition hover:bg-[var(--cel-elevated)]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <EntitySigil entityId={peer.shade_id} size={13} className="shrink-0" />
                    <span className="font-medium text-[var(--cel-text-1)] truncate">
                      {peer.name}
                    </span>
                    <StatusChip label={tierMeta.label} tone={tierMeta.tone} size="sm" />
                  </div>
                  {asymLarge && (
                    <span
                      title={`Asymmetry Δ${formatSigned(peer.asymmetry)} (outgoing minus incoming)`}
                      className="font-mono text-[10px] px-1 py-[1px] rounded-[var(--cel-r-chip)] border shrink-0"
                      style={{
                        backgroundColor: "var(--cel-state-warn-soft)",
                        borderColor: "var(--cel-state-warn-line)",
                        color: "var(--cel-state-warn)",
                      }}
                    >
                      Δ{formatSigned(peer.asymmetry)}
                    </span>
                  )}
                </div>

                {/* Bidirectional bars */}
                <div className="space-y-1">
                  {[
                    { arrow: "→", val: outClamped, label: "Out" },
                    { arrow: "←", val: inClamped, label: "In" },
                  ].map((row) => {
                    const widthPct = Math.abs(row.val) / 2;
                    const positive = row.val >= 0;
                    return (
                      <div key={row.label} className="flex items-center gap-1.5">
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)] w-3">
                          {row.arrow}
                        </span>
                        <div
                          className="relative h-1 flex-1 rounded-full overflow-hidden"
                          style={{ backgroundColor: "var(--cel-elevated)" }}
                        >
                          <div
                            className="absolute top-0 bottom-0 w-px"
                            style={{ left: "50%", backgroundColor: "var(--cel-hairline-strong)" }}
                          />
                          <div
                            className="absolute top-0 bottom-0 rounded-full"
                            style={{
                              left: positive ? "50%" : `${50 - widthPct}%`,
                              width: `${widthPct}%`,
                              backgroundColor: positive
                                ? "var(--cel-state-ok)"
                                : "var(--cel-state-err)",
                            }}
                          />
                        </div>
                        <span
                          className="text-[10px] font-mono tabular-nums w-7 text-right shrink-0"
                          style={{
                            color:
                              row.val >= 15
                                ? "var(--cel-state-ok)"
                                : row.val <= -15
                                ? "var(--cel-state-err)"
                                : "var(--cel-text-3)",
                          }}
                        >
                          {formatSigned(row.val)}
                        </span>
                      </div>
                    );
                  })}
                </div>

                {(peer.shared_bills > 0 || peer.complaints_total > 0 || hasTheft) && (
                  <div className="flex flex-wrap items-center gap-1 pt-0.5">
                    {peer.shared_bills > 0 && peer.alignment_pct !== null && (
                      <StatusChip
                        label={`Co-vote ${Math.round(peer.alignment_pct)}% (${peer.aligned_votes}/${peer.shared_bills})`}
                        tone={peer.alignment_pct >= 60 ? "cyan" : "warn"}
                        size="sm"
                      />
                    )}
                    {peer.complaints_total > 0 && (
                      <StatusChip
                        label={`${peer.complaints_total} complaint${
                          peer.complaints_total > 1 ? "s" : ""
                        }`}
                        tone="err"
                        size="sm"
                      />
                    )}
                    {peer.holds_my_stripped_authorities.map((auth) => (
                      <span
                        key={`sm:${auth}`}
                        className="inline-flex items-center gap-0.5 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-state-err-soft)",
                          borderColor: "var(--cel-state-err-line)",
                          color: "var(--cel-state-err)",
                        }}
                      >
                        <ShieldOff className="w-2.5 h-2.5" />
                        holds {auth}
                      </span>
                    ))}
                    {peer.i_hold_their_stripped_authorities.map((auth) => (
                      <span
                        key={`ih:${auth}`}
                        className="inline-flex items-center gap-0.5 px-1.5 py-[1px] rounded-[var(--cel-r-chip)] border text-[10px] font-mono"
                        style={{
                          backgroundColor: "var(--cel-gold-soft)",
                          borderColor: "var(--cel-gold-line)",
                          color: "var(--cel-gold)",
                        }}
                      >
                        took {auth}
                      </span>
                    ))}
                  </div>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Interactive Authorities */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry">
            {adminMode ? "Authorities · Strip / Restore / Grant" : "Authorities"}
          </span>
          {strippedEntries.length > 0 && (
            <span
              className="inline-flex items-center gap-1 text-[10px] font-mono"
              style={{ color: "var(--cel-state-err)" }}
            >
              <AlertTriangle className="w-3 h-3" />
              {strippedEntries.length} stripped
            </span>
          )}
        </div>

        <div className="cel-panel p-2.5 space-y-2.5">
          <div className="flex flex-wrap gap-1.5">
            {shade.authorities.map((auth) => {
              const holder = shade.stripped_authorities?.[auth];
              if (holder) {
                const holderName = resolveEntityVisual(holder).shortName;
                return adminMode ? (
                  <button
                    key={auth}
                    type="button"
                    disabled={busyKey === `grant:${auth}`}
                    onClick={() =>
                      void handleTribunal({
                        action: "grant",
                        shade_id: shade.id,
                        authority: auth,
                        reason: "Restored by admin override",
                      })
                    }
                    title={`Stripped — held by ${holderName}. Click to restore.`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono line-through transition hover:opacity-85"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <ShieldOff className="w-2.5 h-2.5 shrink-0" />
                    <span>{auth}</span>
                    <span className="no-underline text-[10px]">({holderName})</span>
                  </button>
                ) : (
                  <span
                    key={auth}
                    title={`Stripped — held by ${holderName}`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono line-through"
                    style={{
                      backgroundColor: "var(--cel-state-err-soft)",
                      borderColor: "var(--cel-state-err-line)",
                      color: "var(--cel-state-err)",
                    }}
                  >
                    <ShieldOff className="w-2.5 h-2.5 shrink-0" />
                    <span>{auth}</span>
                    <span className="no-underline text-[10px]">→ {holderName}</span>
                  </span>
                );
              }
              return adminMode ? (
                <button
                  key={auth}
                  type="button"
                  onClick={() =>
                    setActiveModal({
                      kind: "strip",
                      shadeId: shade.id,
                      authority: auth,
                      transferTo: "heavenly_principles",
                      reason: "",
                    })
                  }
                  title="Click to strip & transfer this authority"
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono transition hover:border-[var(--cel-state-err-line)] hover:text-[var(--cel-state-err)]"
                  style={{
                    backgroundColor: "var(--cel-elevated)",
                    borderColor: "var(--cel-hairline-strong)",
                    color: "var(--cel-text-1)",
                  }}
                >
                  {auth}
                </button>
              ) : (
                <span
                  key={auth}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono"
                  style={{
                    backgroundColor: "var(--cel-elevated)",
                    borderColor: "var(--cel-hairline)",
                    color: "var(--cel-text-2)",
                  }}
                >
                  {auth}
                </span>
              );
            })}

            {shade.granted_authorities.map((auth) => (
              <span
                key={`g:${auth}`}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-mono"
                style={{
                  backgroundColor: "var(--cel-gold-soft)",
                  borderColor: "var(--cel-gold-line)",
                  color: "var(--cel-gold)",
                }}
              >
                + {auth}
              </span>
            ))}
          </div>

          {adminMode && (
            <div
              className="pt-2 border-t flex items-center gap-1.5"
              style={{ borderColor: "var(--cel-hairline)" }}
            >
              <input
                type="text"
                value={grantInput}
                onChange={(e) => setGrantInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleGrantCustom();
                }}
                placeholder="Grant authority key..."
                aria-label="Grant authority"
                className="cel-input flex-1 h-7 px-2 text-[11px] font-mono"
              />
              <button
                type="button"
                disabled={!grantInput.trim() || busyKey?.startsWith("grant:")}
                onClick={() => void handleGrantCustom()}
                className="cel-btn cel-btn-gold h-7 px-2 text-[11px]"
              >
                <Plus className="w-3 h-3" />
                Grant
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Admin Override Actions */}
      {adminMode && (
        <div className="space-y-2">
          <div className="cel-telemetry" style={{ color: "var(--cel-state-err)" }}>
            Admin Tribunal Controls
          </div>
          <div className="cel-panel p-2.5 flex flex-wrap gap-1.5">
            <button
              type="button"
              disabled={busyKey === `commend:${shade.id}`}
              onClick={() =>
                void handleTribunal({
                  action: "commend",
                  shade_id: shade.id,
                  reason: "Exemplary service",
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-state-ok-line)",
                backgroundColor: "var(--cel-state-ok-soft)",
                color: "var(--cel-state-ok)",
              }}
            >
              <Award className="w-3 h-3" />
              Commend
            </button>
            <button
              type="button"
              disabled={busyKey === `censure:${shade.id}`}
              onClick={() =>
                void handleTribunal({
                  action: "censure",
                  shade_id: shade.id,
                  reason: "Discipline demanded",
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-state-warn-line)",
                backgroundColor: "var(--cel-state-warn-soft)",
                color: "var(--cel-state-warn)",
              }}
            >
              Censure
            </button>
            {isExiled ? (
              <button
                type="button"
                onClick={() =>
                  void handleTribunal({
                    action: "pardon",
                    shade_id: shade.id,
                    reason: "Sovereign grace",
                  })
                }
                className="cel-btn h-7 px-2 text-[11px]"
                style={{
                  borderColor: "var(--cel-state-ok-line)",
                  backgroundColor: "var(--cel-state-ok-soft)",
                  color: "var(--cel-state-ok)",
                }}
              >
                Pardon
              </button>
            ) : (
              <button
                type="button"
                onClick={() =>
                  void handleTribunal({
                    action: "exile",
                    shade_id: shade.id,
                    reason: "Cast from Throne",
                  })
                }
                className="cel-btn cel-btn-danger h-7 px-2 text-[11px]"
              >
                Exile
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                setActiveModal({ kind: "trial", shadeId: shade.id, customChallenge: "" })
              }
              className="cel-btn h-7 px-2 text-[11px]"
              style={{
                borderColor: "var(--cel-iris-line)",
                backgroundColor: "var(--cel-iris-soft)",
                color: "var(--cel-iris)",
              }}
            >
              <ShieldAlert className="w-3 h-3" />
              Trial
            </button>
            <button
              type="button"
              onClick={() =>
                void handleTribunal({
                  action: "reset_shade",
                  shade_id: shade.id,
                })
              }
              className="cel-btn h-7 px-2 text-[11px]"
            >
              <RotateCcw className="w-3 h-3" />
              Reset Shade
            </button>
          </div>
          {actionError && (
            <div className="text-[11px]" style={{ color: "var(--cel-state-err)" }}>
              {actionError}
            </div>
          )}
        </div>
      )}

      {/* Recent Cross-System Interactions */}
      {dossier && (
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry">
              Recent Interactions ({displayedInteractions.length})
            </span>
            {selectedConclave && (
              <div className="flex items-center gap-1">
                <StatusChip label="Filtered by conclave" tone="cyan" size="sm" />
                <button
                  type="button"
                  onClick={() => setSelectedConclaveId(null)}
                  className="text-[10px] font-mono text-[var(--cel-cyan)] hover:underline"
                >
                  Show all
                </button>
              </div>
            )}
          </div>
          <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
            {displayedInteractions.length === 0 ? (
              <div className="p-3 text-[11px] text-center text-[var(--cel-text-3)]">
                {selectedConclave
                  ? "No interactions recorded for this conclave."
                  : "No recent cross-engine interactions recorded."}
              </div>
            ) : (
              displayedInteractions.map((item) => {
                const kMeta = INTERACTION_KIND_META[item.kind];
                return (
                  <div
                    key={`${item.kind}:${item.id}`}
                    className="p-2.5 space-y-1 text-[11px]"
                    style={{ borderColor: "var(--cel-hairline)" }}
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <div className="flex items-center gap-1 min-w-0">
                        <StatusChip label={kMeta.label} tone={kMeta.tone} size="sm" />
                        <span className="text-[10px] font-mono text-[var(--cel-text-3)] truncate">
                          {item.status.replace(/_/g, " ")}
                        </span>
                      </div>
                      <span className="text-[10px] font-mono text-[var(--cel-text-4)] shrink-0">
                        {formatCompactTs(item.ts)}
                      </span>
                    </div>
                    <div className="font-medium text-[var(--cel-text-1)] leading-snug">
                      {item.title}
                    </div>
                    {item.summary && (
                      <p className="leading-relaxed text-[var(--cel-text-2)] line-clamp-2">
                        {item.summary}
                      </p>
                    )}
                    <div className="flex flex-wrap items-center justify-between gap-1.5 pt-0.5">
                      <div className="flex flex-wrap items-center gap-1">
                        {item.actors.map((aid) => renderActorChip(aid, `int:${item.id}`))}
                      </div>
                      {item.meeting_id ? (
                        <button
                          type="button"
                          onClick={() => openCelestiaTab("conclaves", shade.id, item.meeting_id!)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Open Conclave
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : item.kind === "bill" || item.kind === "complaint" ? (
                        <button
                          type="button"
                          onClick={() => openCelestiaTab("parliament", shade.id)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Parliament
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : item.kind === "blackboard" ? (
                        <button
                          type="button"
                          onClick={() => setRightInspectorTab("oversight", true)}
                          className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--cel-cyan)] hover:underline shrink-0"
                        >
                          Oversight
                          <ExternalLink className="w-2.5 h-2.5" />
                        </button>
                      ) : null}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Memory Ledger */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span className="cel-telemetry">Memory Ledger ({shade.memories?.length || 0})</span>
        </div>
        <div className="flex flex-wrap gap-1">
          {MEMORY_FILTERS.map((kind) => (
            <button
              key={kind}
              type="button"
              onClick={() => setMemFilter(kind)}
              className="px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition"
              style={{
                borderColor: memFilter === kind ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                backgroundColor: memFilter === kind ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                color: memFilter === kind ? "var(--cel-cyan)" : "var(--cel-text-3)",
              }}
            >
              {kind}
            </button>
          ))}
        </div>
        <div className="cel-panel divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
          {filteredMemories.length === 0 ? (
            <div className="p-3 text-[11px] text-center text-[var(--cel-text-3)]">
              No ledger entries match filter.
            </div>
          ) : (
            filteredMemories.map((m) => (
              <div
                key={m.id}
                className="p-2.5 space-y-1 text-[11px]"
                style={{ borderColor: "var(--cel-hairline)" }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <StatusChip
                      label={`${m.kind}${m.pinned ? " ★" : ""}`}
                      tone={memoryKindTone(m.kind)}
                      size="sm"
                    />
                    <span className="text-[10px] font-mono tabular-nums text-[var(--cel-text-3)]">
                      W{m.weight ?? 0}
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-[var(--cel-text-4)] truncate">
                    {formatCompactTs(m.ts) || m.ts}
                  </span>
                </div>
                <p className="leading-relaxed text-[var(--cel-text-2)]">{m.summary}</p>
                {Array.isArray(m.actors) && m.actors.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1 pt-0.5">
                    {m.actors.map((aid) => renderActorChip(aid, `mem:${m.id}`))}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
