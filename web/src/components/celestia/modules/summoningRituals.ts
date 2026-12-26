import type { LiveConclaveState, ShadesStatusResponse } from "../../../types";

export type SummonUnavailableReason =
  | "exiled"
  | "on_cooldown"
  | "already_in_conclave"
  | "insufficient_essence"
  | null;

export interface SummonableShadeEntry {
  id: string;
  alias: string;
  name: string;
  title: string;
  status: string;
  mood_state: string;
  ritual_name: string;
  ritual_cost: number;
  cooldown_s: number;
  cooldown_remaining_s: number;
  cooldown_expires_at: string | null;
  cooldownExpiresAtMs: number | null;
  last_summoned_at: string | null;
  already_in_conclave: boolean;
  available: boolean;
  unavailable_reason: SummonUnavailableReason;
}

export interface ActiveConclaveOption {
  id: string;
  topic: string;
  status: string;
  mode: string;
  attendees: string[];
}

export interface SummonableShadesResponse {
  ok: boolean;
  ritual_essence: number;
  max_ritual_essence: number;
  active_conclave_id: string | null;
  active_conclaves: ActiveConclaveOption[];
  shades: Array<Omit<SummonableShadeEntry, "cooldownExpiresAtMs"> & { cooldownExpiresAtMs?: number | null }>;
}

export interface SummonRitualResponse {
  ok: boolean;
  ritual_id: string;
  shade_id: string;
  shade_name: string;
  ritual_name: string;
  conclave_id: string;
  conclave_topic: string;
  cost_deducted: number;
  ritual_essence_remaining: number;
  max_ritual_essence: number;
  cooldown_s: number;
  cooldown_remaining_s: number;
  cooldown_expires_at: string | null;
  attendees: string[];
  shade_status: string;
  summoned_at: string;
  roster?: SummonableShadesResponse;
}

export type RitualPhase = "channeling" | "binding" | "manifesting" | "complete";

export interface ActiveRitualState {
  shadeId: string;
  shadeName: string;
  ritualName: string;
  progressPct: number;
  phase: RitualPhase;
}

export interface RitualCompletionToast {
  id: string;
  shadeId: string;
  shadeName: string;
  ritualName: string;
  conclaveId: string;
  conclaveTopic: string;
  costDeducted: number;
  cooldownS: number;
}

export interface SummonRitualUiState {
  hydrated: boolean;
  loading: boolean;
  ritualEssence: number;
  maxRitualEssence: number;
  selectedConclaveId: string | null;
  activeConclaves: ActiveConclaveOption[];
  shades: SummonableShadeEntry[];
  activeRitual: ActiveRitualState | null;
  toast: RitualCompletionToast | null;
  error: string | null;
}

export const DEFAULT_MAX_RITUAL_ESSENCE = 100;

export const DEFAULT_RITUAL_CONFIG: Readonly<
  Record<string, { ritual_cost: number; cooldown_s: number; ritual_name: string }>
> = {
  reason: { ritual_cost: 25, cooldown_s: 45, ritual_name: "Syllogism Invocation" },
  space: { ritual_cost: 20, cooldown_s: 35, ritual_name: "Rift Tether" },
  time: { ritual_cost: 20, cooldown_s: 40, ritual_name: "Astrolabe Recall" },
  life: { ritual_cost: 25, cooldown_s: 45, ritual_name: "Alchemical Summons" },
  death: { ritual_cost: 30, cooldown_s: 50, ritual_name: "Eclipse Call" },
  economy: { ritual_cost: 15, cooldown_s: 30, ritual_name: "Ledger Writ" },
};

const RITUAL_SHADE_ORDER = ["reason", "space", "time", "life", "death", "economy"] as const;

function computeAvailability(
  status: string,
  cooldownRemainingS: number,
  alreadyInConclave: boolean,
  ritualEssence: number,
  ritualCost: number
): { available: boolean; unavailable_reason: SummonUnavailableReason } {
  let reason: SummonUnavailableReason = null;
  if (status === "exiled") reason = "exiled";
  else if (cooldownRemainingS > 0) reason = "on_cooldown";
  else if (alreadyInConclave) reason = "already_in_conclave";
  else if (ritualEssence < ritualCost) reason = "insufficient_essence";
  return { available: reason === null, unavailable_reason: reason };
}

function parseExpiresMs(iso: string | null | undefined, remainingS: number, nowMs: number): number | null {
  if (remainingS <= 0) return null;
  if (iso) {
    const parsed = Date.parse(iso);
    if (Number.isFinite(parsed) && parsed > nowMs - 1000) return parsed;
  }
  return nowMs + remainingS * 1000;
}

export function createInitialSummonRitualState(
  shadesStatus?: ShadesStatusResponse | null,
  liveConclaves?: Record<string, LiveConclaveState> | null
): SummonRitualUiState {
  const conclaves: ActiveConclaveOption[] = Object.values(liveConclaves || {})
    .filter((c) => c.status === "inviting" || c.status === "streaming")
    .map((c) => ({
      id: c.meetingId,
      topic: c.topic || "Active Conclave",
      status: c.status,
      mode: c.mode || "supervised_conclave",
      attendees: Array.from(new Set([c.callerId, ...c.inviteeIds].filter(Boolean))),
    }));
  const selectedId = conclaves[0]?.id ?? null;
  const attendeeSet = new Set(conclaves[0]?.attendees || []);
  const essence = DEFAULT_MAX_RITUAL_ESSENCE;
  const shadesMap = shadesStatus?.shades || {};

  const shades: SummonableShadeEntry[] = RITUAL_SHADE_ORDER.map((sid) => {
    const cfg = DEFAULT_RITUAL_CONFIG[sid];
    const info = shadesMap[sid];
    const status = info?.status || "active";
    const inConclave = attendeeSet.has(sid);
    const avail = computeAvailability(status, 0, inConclave, essence, cfg.ritual_cost);
    return {
      id: sid,
      alias: info?.alias || sid,
      name: info?.name || sid,
      title: info?.title || "",
      status,
      mood_state: info?.mood_state || "focused",
      ritual_name: cfg.ritual_name,
      ritual_cost: cfg.ritual_cost,
      cooldown_s: cfg.cooldown_s,
      cooldown_remaining_s: 0,
      cooldown_expires_at: null,
      cooldownExpiresAtMs: null,
      last_summoned_at: null,
      already_in_conclave: inConclave,
      available: avail.available,
      unavailable_reason: avail.unavailable_reason,
    };
  });

  return {
    hydrated: false,
    loading: false,
    ritualEssence: essence,
    maxRitualEssence: DEFAULT_MAX_RITUAL_ESSENCE,
    selectedConclaveId: selectedId,
    activeConclaves: conclaves,
    shades,
    activeRitual: null,
    toast: null,
    error: null,
  };
}

export function applySummonableRoster(
  state: SummonRitualUiState,
  payload: SummonableShadesResponse,
  nowMs = Date.now()
): SummonRitualUiState {
  const essence = Number(payload.ritual_essence ?? state.ritualEssence);
  const maxEssence = Number(payload.max_ritual_essence ?? state.maxRitualEssence);
  const shades: SummonableShadeEntry[] = (payload.shades || []).map((entry) => {
    const rem = Math.max(0, Math.ceil(Number(entry.cooldown_remaining_s || 0)));
    const expiresMs = parseExpiresMs(entry.cooldown_expires_at, rem, nowMs);
    const avail = computeAvailability(
      entry.status,
      rem,
      Boolean(entry.already_in_conclave),
      essence,
      entry.ritual_cost
    );
    return {
      ...entry,
      cooldown_remaining_s: rem,
      cooldownExpiresAtMs: expiresMs,
      available: avail.available,
      unavailable_reason: avail.unavailable_reason,
    };
  });

  return {
    ...state,
    hydrated: true,
    loading: false,
    ritualEssence: essence,
    maxRitualEssence: maxEssence,
    selectedConclaveId: payload.active_conclave_id ?? state.selectedConclaveId,
    activeConclaves: payload.active_conclaves || [],
    shades,
    error: null,
  };
}

export function beginSummonRitual(state: SummonRitualUiState, shadeId: string): SummonRitualUiState {
  const shade = state.shades.find((s) => s.id === shadeId);
  if (!shade) return state;
  return {
    ...state,
    error: null,
    activeRitual: {
      shadeId: shade.id,
      shadeName: shade.name,
      ritualName: shade.ritual_name,
      progressPct: 18,
      phase: "channeling",
    },
  };
}

export function advanceRitualProgress(
  state: SummonRitualUiState,
  progressPct: number,
  phase?: RitualPhase
): SummonRitualUiState {
  if (!state.activeRitual) return state;
  const clamped = Math.max(0, Math.min(100, Math.round(progressPct)));
  const nextPhase: RitualPhase =
    phase ?? (clamped >= 100 ? "complete" : clamped >= 75 ? "manifesting" : clamped >= 45 ? "binding" : "channeling");
  return {
    ...state,
    activeRitual: {
      ...state.activeRitual,
      progressPct: clamped,
      phase: nextPhase,
    },
  };
}

export function completeSummonRitual(
  state: SummonRitualUiState,
  result: SummonRitualResponse,
  nowMs = Date.now()
): SummonRitualUiState {
  let next: SummonRitualUiState;
  if (result.roster) {
    next = applySummonableRoster(state, result.roster, nowMs);
  } else {
    const essence = Math.max(0, Number(result.ritual_essence_remaining ?? state.ritualEssence - result.cost_deducted));
    const maxEssence = Number(result.max_ritual_essence ?? state.maxRitualEssence);
    const cdRem = Math.max(0, Math.ceil(Number(result.cooldown_remaining_s ?? result.cooldown_s)));
    const expiresMs = parseExpiresMs(result.cooldown_expires_at, cdRem, nowMs);
    const shades = state.shades.map((s) => {
      const isTarget = s.id === result.shade_id;
      const nextRem = isTarget ? cdRem : s.cooldown_remaining_s;
      const nextExp = isTarget ? expiresMs : s.cooldownExpiresAtMs;
      const nextInConclave = isTarget ? true : s.already_in_conclave;
      const avail = computeAvailability(s.status, nextRem, nextInConclave, essence, s.ritual_cost);
      return {
        ...s,
        cooldown_remaining_s: nextRem,
        cooldown_expires_at: isTarget ? result.cooldown_expires_at : s.cooldown_expires_at,
        cooldownExpiresAtMs: nextExp,
        last_summoned_at: isTarget ? result.summoned_at : s.last_summoned_at,
        already_in_conclave: nextInConclave,
        available: avail.available,
        unavailable_reason: avail.unavailable_reason,
      };
    });
    next = {
      ...state,
      hydrated: true,
      loading: false,
      ritualEssence: essence,
      maxRitualEssence: maxEssence,
      selectedConclaveId: result.conclave_id || state.selectedConclaveId,
      shades,
      error: null,
    };
  }

  return {
    ...next,
    activeRitual: {
      shadeId: result.shade_id,
      shadeName: result.shade_name,
      ritualName: result.ritual_name,
      progressPct: 100,
      phase: "complete",
    },
    toast: {
      id: result.ritual_id,
      shadeId: result.shade_id,
      shadeName: result.shade_name,
      ritualName: result.ritual_name,
      conclaveId: result.conclave_id,
      conclaveTopic: result.conclave_topic,
      costDeducted: result.cost_deducted,
      cooldownS: result.cooldown_s,
    },
    error: null,
  };
}

export function failSummonRitual(state: SummonRitualUiState, message: string): SummonRitualUiState {
  return {
    ...state,
    activeRitual: null,
    error: message || "Summoning ritual failed.",
  };
}

export function tickCooldowns(state: SummonRitualUiState, nowMs = Date.now()): SummonRitualUiState {
  let changed = false;
  const shades = state.shades.map((s) => {
    if (s.cooldown_remaining_s <= 0 && s.cooldownExpiresAtMs === null) return s;
    const rem =
      s.cooldownExpiresAtMs !== null
        ? Math.max(0, Math.ceil((s.cooldownExpiresAtMs - nowMs) / 1000))
        : Math.max(0, s.cooldown_remaining_s - 1);
    if (rem === s.cooldown_remaining_s && (rem > 0 || s.cooldownExpiresAtMs === null)) return s;
    changed = true;
    const avail = computeAvailability(s.status, rem, s.already_in_conclave, state.ritualEssence, s.ritual_cost);
    return {
      ...s,
      cooldown_remaining_s: rem,
      cooldown_expires_at: rem > 0 ? s.cooldown_expires_at : null,
      cooldownExpiresAtMs: rem > 0 ? s.cooldownExpiresAtMs : null,
      available: avail.available,
      unavailable_reason: avail.unavailable_reason,
    };
  });
  return changed ? { ...state, shades } : state;
}

export function hasActiveCooldowns(state: SummonRitualUiState): boolean {
  return state.shades.some((s) => s.cooldown_remaining_s > 0);
}

export function formatCooldownLabel(seconds: number): string {
  const s = Math.max(0, Math.ceil(seconds));
  if (s >= 60) {
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return `${mins}m ${String(rem).padStart(2, "0")}s`;
  }
  return `${s}s`;
}

export async function loadSummonableShades(
  conclaveId?: string | null,
  signal?: AbortSignal
): Promise<SummonableShadesResponse> {
  const qs = conclaveId ? `?conclave_id=${encodeURIComponent(conclaveId)}` : "";
  const res = await fetch(`/api/celestia/throne/summonable-shades${qs}`, { signal });
  if (!res.ok) {
    const txt = await res.text().catch(() => "");
    let msg = txt || res.statusText;
    try {
      const parsed = JSON.parse(txt) as { error?: string };
      if (parsed?.error) msg = parsed.error;
    } catch {
      // keep raw message
    }
    throw new Error(msg);
  }
  return (await res.json()) as SummonableShadesResponse;
}

export async function invokeSummonRitual(
  payload: { shade_id: string; conclave_id?: string | null; reason?: string },
  signal?: AbortSignal
): Promise<SummonRitualResponse> {
  const res = await fetch("/api/celestia/throne/summon-ritual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
  if (!res.ok) {
    const txt = await res.text().catch(() => "");
    let msg = txt || res.statusText;
    try {
      const parsed = JSON.parse(txt) as { error?: string };
      if (parsed?.error) msg = parsed.error;
    } catch {
      // keep raw message
    }
    throw new Error(msg);
  }
  return (await res.json()) as SummonRitualResponse;
}
