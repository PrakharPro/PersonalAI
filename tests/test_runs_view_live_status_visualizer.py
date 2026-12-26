from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
LIVE_STATUS_TS = REPO_ROOT / "web" / "src" / "views" / "runsLiveStatus.ts"
LIVE_PANEL_TSX = REPO_ROOT / "web" / "src" / "views" / "KiriRunsViewLivePanel.tsx"
RUNS_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "RunsView.tsx"
API_TS = REPO_ROOT / "web" / "src" / "api.ts"


def _run_node(script_body: str) -> Any:
    module_url = LIVE_STATUS_TS.as_uri()
    js = (
        f"import {{ AUTO_REFRESH_INTERVAL_MS, normalizeRunStatus, getLiveStatusBadgeSpec, "
        f'summarizeLiveStatuses, createAutoRefreshController }} from "{module_url}";\n'
        f"{script_body}\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, (
        f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_status_normalization_and_badge_specs_via_node() -> None:
    res = _run_node(
        """
import assert from "node:assert/strict";

assert.equal(AUTO_REFRESH_INTERVAL_MS, 10000);

const cases = [
  ["queued", "queued", "Queued", false, true],
  ["pending", "queued", "Queued", false, true],
  ["requeued", "queued", "Queued", false, true],
  ["waiting", "queued", "Queued", false, true],
  ["scheduled", "queued", "Queued", false, true],
  ["running", "running", "Running", true, false],
  ["diagnosing", "running", "Running", true, false],
  ["planning", "running", "Running", true, false],
  ["starting", "running", "Running", true, false],
  ["in-progress", "running", "Running", true, false],
  ["building", "running", "Running", true, false],
  ["verifying", "running", "Running", true, false],
  ["merging", "running", "Running", true, false],
  ["completed", "completed", "Completed", false, false],
  ["done", "completed", "Completed", false, false],
  ["success", "completed", "Completed", false, false],
  ["merged", "completed", "Completed", false, false],
  ["ready_to_merge", "completed", "Completed", false, false],
  ["failed", "failed", "Failed", false, false],
  ["error", "failed", "Failed", false, false],
  ["timed_out", "failed", "Failed", false, false],
  ["cancelled", "failed", "Failed", false, false],
  ["killed", "failed", "Failed", false, false],
  ["rejected", "failed", "Failed", false, false],
  ["rolled_back", "failed", "Failed", false, false],
];

for (const [raw, expectedNorm, expectedLabel, expectedSpinner, expectedPulse] of cases) {
  assert.equal(normalizeRunStatus(raw), expectedNorm, `normalize(${raw})`);
  const spec = getLiveStatusBadgeSpec(raw);
  assert.equal(spec.normalized, expectedNorm, `badge.normalized(${raw})`);
  assert.equal(spec.label, expectedLabel, `badge.label(${raw})`);
  assert.equal(spec.showSpinner, expectedSpinner, `badge.showSpinner(${raw})`);
  assert.equal(spec.pulseDot, expectedPulse, `badge.pulseDot(${raw})`);
  assert.equal(spec.rawStatus, raw);
}

// Fallbacks for unknown statuses
assert.equal(normalizeRunStatus("mystery_state", { isError: true }), "failed");
assert.equal(normalizeRunStatus("mystery_state", { active: true }), "running");
assert.equal(normalizeRunStatus("mystery_state", { active: false, isError: false }), "completed");
assert.equal(getLiveStatusBadgeSpec(null).rawStatus, "unknown");
assert.equal(getLiveStatusBadgeSpec("running").showSpinner, true);
assert.equal(getLiveStatusBadgeSpec("queued").showSpinner, false);
assert.equal(getLiveStatusBadgeSpec("completed").showSpinner, false);
assert.equal(getLiveStatusBadgeSpec("failed").showSpinner, false);

console.log(JSON.stringify({ ok: true, checked: cases.length }));
"""
    )
    assert res["ok"] is True
    assert res["checked"] >= 20


def test_mocked_fetch_status_transitions_via_node() -> None:
    res = _run_node(
        """
import assert from "node:assert/strict";

const snapshots = [
  {
    ok: true,
    subagents: [{ id: "sub-1", status: "queued" }],
    project_runs: [{ run_id: 1, status: "queued" }],
    shell_jobs: [],
    worker_jobs: [],
    rsi_runs: [],
  },
  {
    ok: true,
    subagents: [{ id: "sub-1", status: "running" }],
    project_runs: [{ run_id: 1, status: "planning" }],
    shell_jobs: [],
    worker_jobs: [],
    rsi_runs: [],
  },
  {
    ok: true,
    subagents: [{ id: "sub-1", status: "completed" }],
    project_runs: [{ run_id: 1, status: "failed" }],
    shell_jobs: [],
    worker_jobs: [],
    rsi_runs: [],
  },
];

let fetchCalls = 0;
const requestedUrls = [];
const mockFetch = async (url) => {
  requestedUrls.push(String(url));
  const payload = snapshots[Math.min(fetchCalls, snapshots.length - 1)];
  fetchCalls += 1;
  return { ok: true, json: async () => payload };
};

const flatten = (payload) => [
  ...payload.subagents,
  ...payload.project_runs,
  ...payload.shell_jobs,
  ...payload.worker_jobs,
  ...payload.rsi_runs,
];

const history = [];
const pollOnce = async () => {
  const resp = await mockFetch("/api/runs");
  const data = await resp.json();
  const runs = flatten(data);
  history.push({
    counts: summarizeLiveStatuses(runs),
    badges: runs.map((r) => getLiveStatusBadgeSpec(r.status)),
  });
};

await pollOnce();
await pollOnce();
await pollOnce();

assert.equal(fetchCalls, 3);
assert.deepEqual(requestedUrls, ["/api/runs", "/api/runs", "/api/runs"]);

// Step 1: both queued, no spinners
assert.deepEqual(history[0].counts, { total: 2, queued: 2, running: 0, completed: 0, failed: 0 });
assert.equal(history[0].badges[0].normalized, "queued");
assert.equal(history[0].badges[0].showSpinner, false);
assert.equal(history[0].badges[1].normalized, "queued");

// Step 2: both running, spinners active
assert.deepEqual(history[1].counts, { total: 2, queued: 0, running: 2, completed: 0, failed: 0 });
assert.equal(history[1].badges[0].normalized, "running");
assert.equal(history[1].badges[0].showSpinner, true);
assert.equal(history[1].badges[1].normalized, "running");
assert.equal(history[1].badges[1].showSpinner, true);

// Step 3: subagent completed, project failed, no spinners
assert.deepEqual(history[2].counts, { total: 2, queued: 0, running: 0, completed: 1, failed: 1 });
assert.equal(history[2].badges[0].normalized, "completed");
assert.equal(history[2].badges[0].showSpinner, false);
assert.equal(history[2].badges[1].normalized, "failed");
assert.equal(history[2].badges[1].showSpinner, false);

console.log(JSON.stringify({ ok: true, fetchCalls }));
"""
    )
    assert res["ok"] is True
    assert res["fetchCalls"] == 3


def test_auto_refresh_controller_interval_guards_and_cleanup_via_node() -> None:
    res = _run_node(
        """
import assert from "node:assert/strict";

const timers = [];
let clearedIds = [];
let nextId = 1;

const fakeSetInterval = (fn, ms) => {
  const id = nextId++;
  timers.push({ id, fn, ms });
  return id;
};
const fakeClearInterval = (id) => {
  clearedIds.push(id);
};

let hidden = false;
let fetchCount = 0;
let resolvePending = null;
const fetchCalls = [];

const mockFetch = (url) => {
  fetchCount += 1;
  fetchCalls.push(url);
  if (resolvePending) {
    return new Promise((resolve) => {
      const done = resolvePending;
      resolvePending = () => {
        done();
        resolve({ ok: true });
      };
    });
  }
  return Promise.resolve({ ok: true });
};

const controller = createAutoRefreshController({
  isDocumentHidden: () => hidden,
  setIntervalFn: fakeSetInterval,
  clearIntervalFn: fakeClearInterval,
  onRefresh: async () => {
    await mockFetch("/api/runs");
  },
});

assert.equal(controller.getIntervalMs(), 10000);
assert.equal(controller.isEnabled(), true);
assert.equal(timers.length, 1);
assert.equal(timers[0].ms, 10000);

const tick = async () => {
  timers[0].fn();
  await new Promise((r) => setTimeout(r, 0));
};

// First tick triggers /api/runs fetch
await tick();
assert.equal(fetchCount, 1);

// Re-entrancy guard skips overlapping tick while request is in flight
const slowFetch = () => {
  fetchCount += 1;
  fetchCalls.push("/api/runs");
  return new Promise((resolve) => {
    resolvePending = () => resolve({ ok: true });
  });
};
const slowController = createAutoRefreshController({
  intervalMs: 10000,
  setIntervalFn: fakeSetInterval,
  clearIntervalFn: fakeClearInterval,
  onRefresh: async () => {
    await slowFetch();
  },
});
timers[1].fn();
await new Promise((r) => setTimeout(r, 0));
const countDuringFlight = fetchCount;
assert.equal(countDuringFlight, 2);
timers[1].fn();
await new Promise((r) => setTimeout(r, 0));
assert.equal(fetchCount, countDuringFlight, "overlapping tick must be skipped");
resolvePending();
await new Promise((r) => setTimeout(r, 0));
resolvePending = null;
slowController.stop();

// Hidden document skips tick, resumes when visible
hidden = true;
await tick();
assert.equal(fetchCount, countDuringFlight);
hidden = false;
await tick();
assert.equal(fetchCount, countDuringFlight + 1);

// Pause stops automatic ticks; triggerNow still works; resume re-enables
controller.pause();
assert.equal(controller.isEnabled(), false);
await tick();
assert.equal(fetchCount, countDuringFlight + 1);
const manualRan = await controller.triggerNow();
assert.equal(manualRan, true);
assert.equal(fetchCount, countDuringFlight + 2);
controller.resume();
assert.equal(controller.isEnabled(), true);
await tick();
assert.equal(fetchCount, countDuringFlight + 3);

// Stop clears interval and prevents future ticks
controller.stop();
assert.equal(controller.isEnabled(), false);
assert.ok(clearedIds.includes(timers[0].id));
assert.ok(clearedIds.includes(timers[1].id));
const afterStop = fetchCount;
await tick();
assert.equal(fetchCount, afterStop);
assert.ok(fetchCalls.every((u) => u === "/api/runs"));

console.log(JSON.stringify({ ok: true, fetchCount }));
"""
    )
    assert res["ok"] is True
    assert res["fetchCount"] >= 5


def test_runs_view_and_live_panel_wiring() -> None:
    runs_view = RUNS_VIEW_TSX.read_text(encoding="utf-8")
    live_panel = LIVE_PANEL_TSX.read_text(encoding="utf-8")
    api_ts = API_TS.read_text(encoding="utf-8")

    # RunsView imports and mounts live panel & badge visibly
    assert 'from "./KiriRunsViewLivePanel"' in runs_view
    assert 'from "./runsLiveStatus"' in runs_view
    assert "<KiriRunsViewLivePanel" in runs_view
    assert "<RunStatusBadge" in runs_view
    assert "AUTO_REFRESH_INTERVAL_MS" in runs_view
    assert "createAutoRefreshController" in runs_view
    assert "summarizeLiveStatuses" in runs_view
    assert "normalizeRunStatus" in runs_view
    assert "display: none" not in runs_view.lower()
    assert "display:'none'" not in runs_view.lower()

    # Live panel renders animated spinner for running and distinct badges for all 4 states
    assert "animate-spin" in live_panel
    assert 'data-live-status={spec.normalized}' in live_panel
    assert 'data-testid="run-status-spinner"' in live_panel
    assert 'data-testid="runs-auto-refresh-toggle"' in live_panel
    for status in ("queued", "running", "completed", "failed"):
        assert f'{status}:' in live_panel

    # Existing /api/runs endpoint is reused (no new backend route required)
    assert 'getRuns: () => req<RunsResponse>("/api/runs")' in api_ts
