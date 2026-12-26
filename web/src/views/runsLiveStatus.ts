export type LiveRunStatus = "queued" | "running" | "completed" | "failed";

export const AUTO_REFRESH_INTERVAL_MS = 10_000;

export interface LiveStatusBadgeSpec {
  normalized: LiveRunStatus;
  label: string;
  showSpinner: boolean;
  pulseDot: boolean;
  rawStatus: string;
}

export interface LiveStatusCounts {
  total: number;
  queued: number;
  running: number;
  completed: number;
  failed: number;
}

const QUEUED_STATUSES = new Set([
  "queued",
  "pending",
  "requeued",
  "waiting",
  "scheduled",
]);

const RUNNING_STATUSES = new Set([
  "running",
  "diagnosing",
  "planning",
  "starting",
  "in_progress",
  "building",
  "verifying",
  "merging",
  "executing",
  "active",
]);

const FAILED_STATUSES = new Set([
  "failed",
  "error",
  "timed_out",
  "timeout",
  "cancelled",
  "canceled",
  "killed",
  "rejected",
  "rolled_back",
  "aborted",
]);

const COMPLETED_STATUSES = new Set([
  "completed",
  "done",
  "success",
  "succeeded",
  "merged",
  "ready_to_merge",
  "finished",
  "ok",
]);

const STATUS_LABELS: Record<LiveRunStatus, string> = {
  queued: "Queued",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
};

export function normalizeRunStatus(
  rawStatus: string | null | undefined,
  opts?: { active?: boolean; isError?: boolean },
): LiveRunStatus {
  const token = String(rawStatus ?? "")
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_");

  if (FAILED_STATUSES.has(token)) return "failed";
  if (QUEUED_STATUSES.has(token)) return "queued";
  if (RUNNING_STATUSES.has(token)) return "running";
  if (COMPLETED_STATUSES.has(token)) return "completed";
  if (opts?.isError) return "failed";
  if (opts?.active) return "running";
  return "completed";
}

export function getLiveStatusBadgeSpec(
  rawStatus: string | null | undefined,
  opts?: { active?: boolean; isError?: boolean },
): LiveStatusBadgeSpec {
  const raw = String(rawStatus ?? "").trim() || "unknown";
  const normalized = normalizeRunStatus(rawStatus, opts);
  return {
    normalized,
    label: STATUS_LABELS[normalized],
    showSpinner: normalized === "running",
    pulseDot: normalized === "queued",
    rawStatus: raw,
  };
}

export function summarizeLiveStatuses(
  runs: ReadonlyArray<{ status: string; active?: boolean; isError?: boolean }>,
): LiveStatusCounts {
  const counts: LiveStatusCounts = {
    total: 0,
    queued: 0,
    running: 0,
    completed: 0,
    failed: 0,
  };
  for (const run of runs) {
    counts.total += 1;
    const st = normalizeRunStatus(run.status, {
      active: run.active,
      isError: run.isError,
    });
    counts[st] += 1;
  }
  return counts;
}

export interface AutoRefreshControllerOptions {
  intervalMs?: number;
  onRefresh: () => Promise<void> | void;
  isDocumentHidden?: () => boolean;
  setIntervalFn?: typeof setInterval;
  clearIntervalFn?: typeof clearInterval;
}

export interface AutoRefreshController {
  pause: () => void;
  resume: () => void;
  triggerNow: () => Promise<boolean>;
  stop: () => void;
  isEnabled: () => boolean;
  getIntervalMs: () => number;
}

export function createAutoRefreshController(
  opts: AutoRefreshControllerOptions,
): AutoRefreshController {
  const intervalMs = opts.intervalMs ?? AUTO_REFRESH_INTERVAL_MS;
  const setIntervalImpl = opts.setIntervalFn ?? setInterval;
  const clearIntervalImpl = opts.clearIntervalFn ?? clearInterval;

  let enabled = true;
  let stopped = false;
  let inFlight = false;
  let timerId: ReturnType<typeof setInterval> | null = null;

  const runTick = async (ignoreEnabled: boolean): Promise<boolean> => {
    if (stopped || inFlight) return false;
    if (!ignoreEnabled && !enabled) return false;
    if (opts.isDocumentHidden?.()) return false;
    inFlight = true;
    try {
      await opts.onRefresh();
      return true;
    } finally {
      inFlight = false;
    }
  };

  timerId = setIntervalImpl(() => {
    void runTick(false);
  }, intervalMs);

  return {
    pause: () => {
      enabled = false;
    },
    resume: () => {
      if (!stopped) enabled = true;
    },
    triggerNow: () => runTick(true),
    stop: () => {
      stopped = true;
      enabled = false;
      if (timerId !== null) {
        clearIntervalImpl(timerId);
        timerId = null;
      }
    },
    isEnabled: () => enabled && !stopped,
    getIntervalMs: () => intervalMs,
  };
}
