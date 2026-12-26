import type { MeetingRecord, ShadeInfo } from "../../../types";

export interface ShadeConclaveTag {
  id: string;
  topic: string;
  status: string;
}

export interface ShadeAttributeEntry {
  key: string;
  label: string;
  value: string;
  category: "identity" | "psyche" | "authority" | "conclave";
}

export interface ShadeBrowserRow {
  id: string;
  alias: string;
  name: string;
  title: string;
  role: string;
  status: string;
  tier: string;
  moodState: string;
  motto: string;
  cognitiveBias: string;
  merit: number;
  pride: number;
  resentment: number;
  loyalty: number;
  errorStreak: number;
  authorities: string[];
  conclaveIds: string[];
  conclaves: ShadeConclaveTag[];
  attributes: ShadeAttributeEntry[];
  searchHaystack: string;
}

export interface ShadeBrowserFilterState {
  query: string;
  roles: string[];
  statuses: string[];
  conclaves: string[];
}

export interface ShadeFacetOption {
  value: string;
  label: string;
  count: number;
}

export interface ShadeBrowserFacets {
  roles: ShadeFacetOption[];
  statuses: ShadeFacetOption[];
  conclaves: ShadeFacetOption[];
}

const CANONICAL_ORDER = ["reason", "space", "time", "life", "death", "economy"];
const CANONICAL_ROLES: Record<string, string> = {
  reason: "Reason",
  space: "Space",
  time: "Time",
  life: "Life",
  death: "Death",
  economy: "Economy",
};
const ALIAS_TO_ID: Record<string, string> = {
  logos: "reason",
  asmoday: "space",
  istaroth: "time",
  naberius: "life",
  ronova: "death",
  gremory: "economy",
};

const normKey = (raw?: string | null): string => {
  const s = String(raw || "").trim().replace(/^@/, "").toLowerCase();
  return ALIAS_TO_ID[s] || s;
};

const titleCase = (raw: string): string =>
  raw.trim()
    ? raw.trim().replace(/[_-]+/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase())
    : "Unknown";

export function createEmptyBrowserFilters(): ShadeBrowserFilterState {
  return { query: "", roles: [], statuses: [], conclaves: [] };
}

export function deriveShadeRole(shade: Pick<ShadeInfo, "id" | "title">): string {
  const canon = normKey(shade.id);
  if (CANONICAL_ROLES[canon]) return CANONICAL_ROLES[canon];
  const title = String(shade.title || "").trim();
  const ofMatch = title.match(/^Shade of\s+(.+)$/i);
  if (ofMatch?.[1]) return titleCase(ofMatch[1]);
  const primary = title.split("·")[0]?.trim();
  return primary || titleCase(shade.id);
}

function collectConclavesByShade(
  meetings: readonly MeetingRecord[] | null | undefined
): Map<string, ShadeConclaveTag[]> {
  const map = new Map<string, ShadeConclaveTag[]>();
  const seenPerShade = new Map<string, Set<string>>();
  for (const m of meetings || []) {
    const cid = String(m.id || "").trim();
    if (!cid) continue;
    const tag: ShadeConclaveTag = {
      id: cid,
      topic: String(m.topic || "Conclave Session").trim(),
      status: String(m.status || "completed").trim(),
    };
    const participants = new Set<string>([
      ...(m.caller_id ? [normKey(m.caller_id)] : []),
      ...(m.invitee_ids || []).map(normKey),
      ...(m.attendees || []).map(normKey),
      ...Object.keys(m.rsvps || {}).map(normKey),
      ...(m.transcript || []).map((t) => normKey(t.speaker_id)),
    ]);
    for (const key of participants) {
      if (!key) continue;
      const seen = seenPerShade.get(key) ?? new Set<string>();
      seenPerShade.set(key, seen);
      if (seen.has(cid)) continue;
      seen.add(cid);
      const list = map.get(key) ?? [];
      list.push(tag);
      map.set(key, list);
    }
  }
  return map;
}

export function buildShadeBrowserRows(
  shades: Record<string, ShadeInfo> | null | undefined,
  meetings: readonly MeetingRecord[] | null | undefined
): ShadeBrowserRow[] {
  if (!shades) return [];
  const conclaveMap = collectConclavesByShade(meetings);
  const rows: ShadeBrowserRow[] = [];

  for (const [key, shade] of Object.entries(shades)) {
    if (!shade) continue;
    const id = String(shade.id || key).trim();
    const alias = String(shade.alias || id).trim();
    const role = deriveShadeRole({ id, title: shade.title });
    const status = String(shade.status || "active").trim().toLowerCase();
    const tier = String(shade.current_tier || shade.default_tier || "standard").trim();
    const moodState = String(shade.mood_state || "neutral").trim();
    const cognitiveBias = String(shade.cognitive_bias || "").trim();
    const motto = String(shade.motto || "").trim();
    const authorities = Array.from(
      new Set((shade.effective_authorities ?? shade.authorities ?? []).filter(Boolean))
    );
    const seenConclave = new Set<string>();
    const conclaves: ShadeConclaveTag[] = [];
    for (const c of [...(conclaveMap.get(normKey(id)) || []), ...(conclaveMap.get(normKey(alias)) || [])]) {
      if (!seenConclave.has(c.id)) {
        seenConclave.add(c.id);
        conclaves.push(c);
      }
    }

    const attributes: ShadeAttributeEntry[] = [
      { key: "alias", label: "Alias", value: alias, category: "identity" },
      { key: "role", label: "Role", value: role, category: "identity" },
      { key: "tier", label: "Tier", value: tier, category: "identity" },
      { key: "status", label: "Status", value: status, category: "identity" },
      { key: "mood", label: "Mood", value: moodState, category: "identity" },
      ...(cognitiveBias ? [{ key: "bias", label: "Cognitive Bias", value: cognitiveBias, category: "identity" as const }] : []),
      { key: "merit", label: "Merit", value: String(shade.merit_score ?? 0), category: "psyche" },
      { key: "loyalty", label: "Loyalty", value: String(shade.loyalty ?? 0), category: "psyche" },
      { key: "pride", label: "Pride", value: String(shade.pride ?? 0), category: "psyche" },
      { key: "resentment", label: "Resentment", value: String(shade.resentment ?? 0), category: "psyche" },
      { key: "error_streak", label: "Error Streak", value: String(shade.error_streak ?? 0), category: "psyche" },
      ...(authorities.length ? [{ key: "authorities", label: "Authorities", value: authorities.join(", "), category: "authority" as const }] : []),
      ...(conclaves.length ? [{ key: "conclaves", label: "Conclaves", value: conclaves.map((c) => c.topic).join(", "), category: "conclave" as const }] : []),
    ];

    const searchHaystack = [
      id, alias, shade.name, shade.title, role, status, tier, moodState, cognitiveBias, motto,
      ...authorities,
      ...conclaves.map((c) => `${c.id} ${c.topic}`),
      ...attributes.map((a) => `${a.label} ${a.value}`),
    ].join(" ").toLowerCase();

    rows.push({
      id, alias, name: String(shade.name || titleCase(id)), title: String(shade.title || ""),
      role, status, tier, moodState, motto, cognitiveBias,
      merit: Number(shade.merit_score ?? 0),
      pride: Number(shade.pride ?? 0),
      resentment: Number(shade.resentment ?? 0),
      loyalty: Number(shade.loyalty ?? 0),
      errorStreak: Number(shade.error_streak ?? 0),
      authorities,
      conclaveIds: conclaves.map((c) => c.id),
      conclaves,
      attributes,
      searchHaystack,
    });
  }

  return rows.sort((a, b) => {
    const ai = CANONICAL_ORDER.indexOf(normKey(a.id));
    const bi = CANONICAL_ORDER.indexOf(normKey(b.id));
    if (ai !== -1 && bi !== -1) return ai - bi;
    if (ai !== -1) return -1;
    if (bi !== -1) return 1;
    return a.name.localeCompare(b.name);
  });
}

export function extractShadeBrowserFacets(rows: readonly ShadeBrowserRow[]): ShadeBrowserFacets {
  const roleCounts = new Map<string, number>();
  const statusCounts = new Map<string, number>();
  const conclaveCounts = new Map<string, { label: string; count: number }>();
  for (const row of rows) {
    roleCounts.set(row.role, (roleCounts.get(row.role) || 0) + 1);
    statusCounts.set(row.status, (statusCounts.get(row.status) || 0) + 1);
    for (const c of row.conclaves) {
      const ex = conclaveCounts.get(c.id);
      if (ex) ex.count += 1;
      else conclaveCounts.set(c.id, { label: c.topic, count: 1 });
    }
  }
  return {
    roles: [...roleCounts.entries()].map(([value, count]) => ({ value, label: value, count })).sort((a, b) => a.label.localeCompare(b.label)),
    statuses: [...statusCounts.entries()].map(([value, count]) => ({ value, label: titleCase(value), count })).sort((a, b) => a.label.localeCompare(b.label)),
    conclaves: [...conclaveCounts.entries()].map(([value, info]) => ({ value, label: info.label, count: info.count })).sort((a, b) => b.count - a.count || a.label.localeCompare(b.label)),
  };
}

export function toggleFilterChip(current: readonly string[], value: string): string[] {
  return current.includes(value) ? current.filter((item) => item !== value) : [...current, value];
}

export function hasActiveBrowserFilters(filters: ShadeBrowserFilterState): boolean {
  return Boolean(filters.query.trim() || filters.roles.length || filters.statuses.length || filters.conclaves.length);
}

export function filterShadeBrowserRows(
  rows: readonly ShadeBrowserRow[],
  filters: ShadeBrowserFilterState
): ShadeBrowserRow[] {
  const tokens = filters.query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return rows.filter(
    (row) =>
      (!tokens.length || tokens.every((tok) => row.searchHaystack.includes(tok))) &&
      (!filters.roles.length || filters.roles.includes(row.role)) &&
      (!filters.statuses.length || filters.statuses.includes(row.status)) &&
      (!filters.conclaves.length || row.conclaveIds.some((cid) => filters.conclaves.includes(cid)))
  );
}

export function resolveSelectedShadeRow(
  filteredRows: readonly ShadeBrowserRow[],
  selectedShadeId: string | null | undefined
): ShadeBrowserRow | null {
  if (!filteredRows.length) return null;
  return (selectedShadeId && filteredRows.find((r) => r.id === selectedShadeId)) || filteredRows[0];
}
