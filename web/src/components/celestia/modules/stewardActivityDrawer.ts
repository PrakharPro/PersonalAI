import type { CelestiaTone } from "../CelestiaPrimitives";

export type StewardActivityStatus = "executed" | "undone" | "pending" | "failed" | "retriggered";

export type StewardActivityFilter = "all" | "undoable" | "executed" | "undone" | "pending";

export interface StewardActivityItem {
  id: string;
  action_id: string;
  kind: string;
  title: string;
  summary: string;
  status: StewardActivityStatus;
  ts: string;
  undoable: boolean;
  undone: boolean;
  retriggerable: boolean;
  target?: string;
  proposal_id?: string;
  undo_dialog?: string;
}

export interface StewardDrawerToast {
  id: number;
  tone: "ok" | "err";
  message: string;
}

export interface StewardActivityDrawerState {
  open: boolean;
  loading: boolean;
  filter: StewardActivityFilter;
  items: StewardActivityItem[];
  busyId: string | null;
  toast: StewardDrawerToast | null;
}

export type StewardActivityDrawerAction =
  | { type: "TOGGLE_OPEN" }
  | { type: "SET_OPEN"; open: boolean }
  | { type: "SET_FILTER"; filter: StewardActivityFilter }
  | { type: "LOAD_START" }
  | { type: "LOAD_SUCCESS"; items: StewardActivityItem[] }
  | { type: "LOAD_ERROR"; message: string }
  | { type: "ACTION_START"; actionId: string }
  | { type: "UNDO_SUCCESS"; actionId: string; message: string }
  | { type: "RETRIGGER_SUCCESS"; actionId: string; message: string }
  | { type: "ACTION_ERROR"; message: string }
  | { type: "DISMISS_TOAST" };

export const initialStewardActivityDrawerState: StewardActivityDrawerState = {
  open: false,
  loading: false,
  filter: "all",
  items: [],
  busyId: null,
  toast: null,
};

export function stewardActivityStatusMeta(status: StewardActivityStatus): {
  label: string;
  tone: CelestiaTone;
} {
  switch (status) {
    case "executed":
      return { label: "EXECUTED", tone: "ok" };
    case "undone":
      return { label: "UNDONE", tone: "neutral" };
    case "pending":
      return { label: "PENDING", tone: "gold" };
    case "failed":
      return { label: "FAILED", tone: "err" };
    case "retriggered":
      return { label: "RETRIGGERED", tone: "cyan" };
    default:
      return { label: "UNKNOWN", tone: "neutral" };
  }
}

function coerceStatus(raw: Record<string, unknown>, fallback: StewardActivityStatus): StewardActivityStatus {
  if (raw.undone === true) return "undone";
  const s = String(raw.status || "").trim().toLowerCase();
  if (s === "undone" || s === "reversed") return "undone";
  if (s === "pending") return "pending";
  if (s === "failed" || s === "error") return "failed";
  if (s === "retriggered") return "retriggered";
  if (s === "executed" || s === "completed" || s === "ok") return "executed";
  return fallback;
}

function mapEntry(entry: Record<string, unknown>, fallbackStatus: StewardActivityStatus): StewardActivityItem | null {
  const actionId = String(entry.action_id || entry.id || "").trim();
  if (!actionId) return null;
  const meta =
    entry.metadata && typeof entry.metadata === "object" ? (entry.metadata as Record<string, unknown>) : {};
  const undone = Boolean(entry.undone);
  const status = coerceStatus(entry, fallbackStatus);
  const undoable = Boolean(entry.undoable) && !undone && status !== "pending";
  const kind = String(entry.kind || entry.category || "sweep").trim() || "sweep";
  const title = String(entry.title || entry.summary || kind).trim();
  const summary = String(entry.summary || entry.reason || entry.title || "").trim();
  const ts = String(entry.ts || entry.timestamp || entry.created_at || "").trim();
  const target = String(entry.target || meta.target_path || "").trim() || undefined;
  const proposalId = String(entry.proposal_id || meta.proposal_id || "").trim() || undefined;
  const undoDialog = String(entry.undo_dialog || "").trim() || undefined;
  return {
    id: actionId,
    action_id: actionId,
    kind,
    title,
    summary,
    status,
    ts,
    undoable,
    undone,
    retriggerable: status === "pending" || status === "undone" || status === "failed" || status === "executed",
    target,
    proposal_id: proposalId,
    undo_dialog: undoDialog,
  };
}

function normalizeStewardActivities(raw: unknown): StewardActivityItem[] {
  if (!raw || typeof raw !== "object") return [];
  const root = raw as Record<string, unknown>;
  const nested =
    root.status && typeof root.status === "object" ? (root.status as Record<string, unknown>) : root;

  const pendingSrc = Array.isArray(nested.pending_proposals)
    ? nested.pending_proposals
    : Array.isArray(root.pending_actions)
    ? root.pending_actions
    : [];
  const ledgerSrc = Array.isArray(nested.recent_ledger)
    ? nested.recent_ledger
    : Array.isArray(root.recent_actions)
    ? root.recent_actions
    : Array.isArray(root.recent_ledger)
    ? root.recent_ledger
    : [];

  const seen = new Set<string>();
  const out: StewardActivityItem[] = [];

  for (const row of pendingSrc) {
    if (!row || typeof row !== "object") continue;
    const item = mapEntry(row as Record<string, unknown>, "pending");
    if (item && !seen.has(item.action_id)) {
      seen.add(item.action_id);
      out.push(item);
    }
  }

  for (const row of ledgerSrc) {
    if (!row || typeof row !== "object") continue;
    const item = mapEntry(row as Record<string, unknown>, "executed");
    if (item && !seen.has(item.action_id)) {
      seen.add(item.action_id);
      out.push(item);
    }
  }

  out.sort((a, b) => {
    if (a.ts && b.ts) return b.ts.localeCompare(a.ts);
    return 0;
  });
  return out;
}

export function filterStewardActivities(
  items: readonly StewardActivityItem[],
  filter: StewardActivityFilter
): StewardActivityItem[] {
  if (filter === "all") return [...items];
  if (filter === "undoable") return items.filter((item) => item.undoable && !item.undone);
  return items.filter((item) => item.status === filter);
}

export function stewardActivityCounts(
  items: readonly StewardActivityItem[]
): Record<StewardActivityFilter, number> {
  const counts: Record<StewardActivityFilter, number> = {
    all: items.length,
    undoable: 0,
    executed: 0,
    undone: 0,
    pending: 0,
  };
  for (const item of items) {
    if (item.undoable && !item.undone) counts.undoable += 1;
    if (item.status === "executed") counts.executed += 1;
    else if (item.status === "undone") counts.undone += 1;
    else if (item.status === "pending") counts.pending += 1;
  }
  return counts;
}

export function stewardActivityDrawerReducer(
  state: StewardActivityDrawerState,
  action: StewardActivityDrawerAction
): StewardActivityDrawerState {
  switch (action.type) {
    case "TOGGLE_OPEN":
      return { ...state, open: !state.open };
    case "SET_OPEN":
      return { ...state, open: action.open };
    case "SET_FILTER":
      return { ...state, filter: action.filter };
    case "LOAD_START":
      return { ...state, loading: true };
    case "LOAD_SUCCESS":
      return { ...state, loading: false, items: action.items };
    case "LOAD_ERROR":
      return {
        ...state,
        loading: false,
        toast: { id: Date.now(), tone: "err", message: action.message },
      };
    case "ACTION_START":
      return { ...state, busyId: action.actionId };
    case "UNDO_SUCCESS":
      return {
        ...state,
        busyId: null,
        items: state.items.map((item) =>
          item.action_id === action.actionId
            ? { ...item, undone: true, undoable: false, status: "undone", undo_dialog: action.message }
            : item
        ),
        toast: { id: Date.now(), tone: "ok", message: action.message },
      };
    case "RETRIGGER_SUCCESS":
      return {
        ...state,
        busyId: null,
        items: state.items.map((item) =>
          item.action_id === action.actionId ? { ...item, status: "retriggered" } : item
        ),
        toast: { id: Date.now(), tone: "ok", message: action.message },
      };
    case "ACTION_ERROR":
      return {
        ...state,
        busyId: null,
        toast: { id: Date.now(), tone: "err", message: action.message },
      };
    case "DISMISS_TOAST":
      return { ...state, toast: null };
    default:
      return state;
  }
}

export async function fetchStewardActivities(signal?: AbortSignal): Promise<StewardActivityItem[]> {
  const res = await fetch("/api/celestia/steward/activities", { signal });
  if (!res.ok) {
    throw new Error(`Failed to load steward activity (HTTP ${res.status})`);
  }
  const body = (await res.json()) as unknown;
  return normalizeStewardActivities(body);
}

export async function undoStewardActivity(
  activityId: string
): Promise<{ ok: boolean; message: string; error?: string }> {
  const res = await fetch(`/api/celestia/steward/undo/${encodeURIComponent(activityId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
  });
  const body = (await res.json().catch(() => ({}))) as {
    ok?: boolean;
    error?: string;
    undo_dialog?: string;
  };
  if (!res.ok || !body.ok) {
    const errMsg = body.error || `Failed to undo ${activityId}`;
    return { ok: false, message: errMsg, error: errMsg };
  }
  return { ok: true, message: body.undo_dialog || `Reversed steward action ${activityId}` };
}

export async function retriggerStewardActivity(
  item: StewardActivityItem
): Promise<{ ok: boolean; message: string; error?: string }> {
  const isPending = item.status === "pending";
  const res = await fetch(`/api/celestia/steward/retrigger/${encodeURIComponent(item.action_id)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind: item.kind || "all", status: item.status }),
  });
  const body = (await res.json().catch(() => ({}))) as {
    ok?: boolean;
    error?: string;
    message?: string;
  };
  if (!res.ok || !body.ok) {
    const errMsg = body.error || `Failed to re-trigger ${item.title}`;
    return { ok: false, message: errMsg, error: errMsg };
  }
  return {
    ok: true,
    message:
      body.message ||
      (isPending ? `Executed: ${item.title}` : `Re-triggered steward sweep (${item.kind || "all"})`),
  };
}
