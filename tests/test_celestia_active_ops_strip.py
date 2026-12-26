from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TELEMETRY_TS = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "activeOpsTelemetry.ts"
)
STRIP_TSX = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaActiveOpsStrip.tsx"
)
DRAWER_TSX = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaTelemetryDrawer.tsx"
)
LAYOUT_STORE_TS = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "celestiaLayoutStore.ts"
)
SHORTCUTS_TS = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "useCelestiaShortcuts.ts"
)
CELESTIA_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "CelestiaView.tsx"


def _run_telemetry_ts(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure activeOpsTelemetry.ts directly via Node 24 native TypeScript stripping."""
    module_url = TELEMETRY_TS.as_uri()
    js = (
        "import { formatTelemetryDuration, formatTelemetryAge, classifyRunCategory, "
        "buildActiveOpsItems, buildOpTelemetryCard } "
        f'from "{module_url}";\n'
        f"const input = {json.dumps(payload or {})};\n"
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


def _sample_runs() -> tuple[list[str], dict[str, dict[str, Any]]]:
    base_ms = 1_766_700_000_000
    runs: dict[str, dict[str, Any]] = {
        "run_done": {
            "runId": "run_done",
            "kind": "chamber",
            "phase": "completed",
            "label": "Completed logos chat",
            "requestPayload": {},
            "startedAtMs": base_ms - 50_000,
            "lastEventAtMs": base_ms - 45_000,
            "finishedAtMs": base_ms - 45_000,
            "statusDetail": "Done",
            "steps": [],
            "liveTraces": [],
            "streamText": "Finished cleanly.",
            "streamThinking": "",
            "cancellable": False,
        },
        "run_cancelled": {
            "runId": "run_cancelled",
            "kind": "arena",
            "phase": "cancelled",
            "label": "Cancelled arena",
            "requestPayload": {},
            "startedAtMs": base_ms - 30_000,
            "lastEventAtMs": base_ms - 25_000,
            "finishedAtMs": base_ms - 25_000,
            "statusDetail": "Cancelled",
            "steps": [],
            "liveTraces": [],
            "streamText": "",
            "streamThinking": "",
            "cancellable": False,
        },
        "run_err": {
            "runId": "run_err",
            "kind": "decree",
            "phase": "errored",
            "label": "Failed decree",
            "entityId": "reason",
            "requestPayload": {"shade_ids": ["reason", "space"]},
            "startedAtMs": base_ms - 20_000,
            "lastEventAtMs": base_ms - 18_000,
            "finishedAtMs": base_ms - 18_000,
            "statusDetail": "Provider 503",
            "error": "Upstream timeout during synthesis",
            "steps": [
                {"id": "s1", "label": "reason", "status": "completed"},
                {"id": "s2", "label": "space", "status": "failed"},
            ],
            "liveTraces": [
                {
                    "trace_id": "t1",
                    "tool_name": "repo_read",
                    "status": "ok",
                    "args_preview": "core/brain.py",
                    "summary": "Read brain.py",
                    "output_preview": "",
                    "duration_ms": 140,
                }
            ],
            "streamText": "",
            "streamThinking": "Checking fallback route.",
            "cancellable": False,
        },
        "run_conclave": {
            "runId": "run_conclave",
            "kind": "conclave",
            "phase": "meeting_round",
            "label": "Conclave · Memory budget",
            "entityId": "reason",
            "meetingId": "mtg_42",
            "requestPayload": {"invitee_ids": ["time", "space"], "max_rounds": 3},
            "startedAtMs": base_ms - 8_000,
            "lastEventAtMs": base_ms - 1_200,
            "statusDetail": "Round 2 active",
            "steps": [],
            "liveTraces": [],
            "streamText": "",
            "streamThinking": "",
            "cancellable": True,
        },
        "run_arena": {
            "runId": "run_arena",
            "kind": "arena",
            "phase": "arena_round",
            "label": "Arena · Token bucket",
            "entityId": "death",
            "requestPayload": {"kind": "architecture", "target": "Token bucket"},
            "startedAtMs": base_ms - 25_000,
            "lastEventAtMs": base_ms - 15_000,
            "statusDetail": "Red probing race conditions",
            "steps": [],
            "liveTraces": [],
            "streamText": "",
            "streamThinking": "",
            "partialData": {"kind": "architecture", "blue_done": True, "red_done": False},
            "cancellable": True,
        },
        "run_ouroboros": {
            "runId": "run_ouroboros",
            "kind": "ouroboros",
            "phase": "cycle_phase",
            "label": "Ouroboros · Cycle #19",
            "requestPayload": {"trigger": "scheduled"},
            "startedAtMs": base_ms - 120_000,
            "lastEventAtMs": base_ms - 95_000,
            "statusDetail": "Running sentinel verify",
            "steps": [],
            "liveTraces": [],
            "streamText": "",
            "streamThinking": "",
            "partialData": {"phase": "heal_and_verify", "trigger": "scheduled", "sentinel_score": 88},
            "cancellable": True,
        },
        "run_tot": {
            "runId": "run_tot",
            "kind": "tot",
            "phase": "tree_phase",
            "label": "ToT · Cache design",
            "entityId": "reason",
            "requestPayload": {"branches": 3},
            "startedAtMs": base_ms - 5_000,
            "lastEventAtMs": base_ms - 500,
            "statusDetail": "Evaluating branch 2/3",
            "steps": [
                {"id": "b1", "label": "Branch 1", "status": "completed"},
                {"id": "b2", "label": "Branch 2", "status": "running"},
                {"id": "b3", "label": "Branch 3", "status": "pending"},
            ],
            "liveTraces": [
                {
                    "trace_id": "t_tot_1",
                    "tool_name": "verify_code",
                    "status": "err",
                    "args_preview": "assert ok",
                    "summary": "Assertion mismatch",
                    "output_preview": "",
                    "duration_ms": 320,
                }
            ],
            "streamText": "Branch 1 passed baseline invariant checks.",
            "streamThinking": "",
            "cancellable": True,
        },
    }
    order = [
        "run_done",
        "run_cancelled",
        "run_err",
        "run_conclave",
        "run_arena",
        "run_ouroboros",
        "run_tot",
    ]
    return order, runs


def _sample_shades() -> dict[str, Any]:
    return {
        "ok": True,
        "sovereign": "heavenly_principles",
        "medallion_url": "",
        "auto_tribunal": True,
        "shades": {},
        "edicts": [],
        "parliament": {
            "ok": True,
            "majority_rule": ">=50%",
            "majority_threshold_pct": 50,
            "requires_throne_stamp": True,
            "active_laws_count": 1,
            "pending_throne_bills_count": 1,
            "voting_bills_count": 1,
            "open_complaints_count": 0,
            "active_effects": [],
            "active_laws": [],
            "repealed_laws": [],
            "complaints": [],
            "crown": {
                "crown_authority": 78,
                "sovereign_status": "constitutional",
                "sovereign_label": "Constitutional Throne",
            },
            "bills": [
                {
                    "id": "BILL-1",
                    "ts_created": "2026-12-25T23:00:00Z",
                    "ts_updated": "2026-12-25T23:10:00Z",
                    "sponsor_id": "life",
                    "sponsor_name": "Naberius",
                    "title": "Token Fairness Act",
                    "clause": "Cap runaway retries across all Shades.",
                    "rationale": "Preserve quota for critical oversight.",
                    "effect_kind": "soft_cap_adjustment",
                    "eligible_shades": ["reason", "time", "space", "life", "death"],
                    "votes": {
                        "reason": {"vote": "aye", "reason": "Logical"},
                        "time": {"vote": "aye", "reason": "Sustainable"},
                        "death": {"vote": "nay", "reason": "Too strict"},
                    },
                    "tally": {
                        "eligible_voters": 5,
                        "required_ayes": 3,
                        "aye_count": 2,
                        "nay_count": 1,
                        "aye_pct": 40,
                        "passed_parliament": False,
                    },
                    "status": "voting",
                },
                {
                    "id": "BILL-2",
                    "ts_created": "2026-12-25T22:00:00Z",
                    "ts_updated": "2026-12-25T22:30:00Z",
                    "sponsor_id": "reason",
                    "sponsor_name": "Logos",
                    "title": "Handoff Notice Mandate",
                    "clause": "Require structured handoff summary.",
                    "rationale": "Reduce lost context.",
                    "effect_kind": "handoff_courtesy",
                    "eligible_shades": ["reason", "time", "space"],
                    "votes": {
                        "reason": {"vote": "aye"},
                        "time": {"vote": "aye"},
                        "space": {"vote": "nay"},
                    },
                    "tally": {
                        "eligible_voters": 3,
                        "required_ayes": 2,
                        "aye_count": 2,
                        "nay_count": 1,
                        "aye_pct": 67,
                        "passed_parliament": True,
                    },
                    "status": "awaiting_throne_stamp",
                },
                {
                    "id": "BILL-ENACTED",
                    "ts_created": "2026-12-24T12:00:00Z",
                    "ts_updated": "2026-12-24T12:30:00Z",
                    "sponsor_id": "time",
                    "sponsor_name": "Istaroth",
                    "title": "Old Enacted Statute",
                    "clause": "Already passed.",
                    "rationale": "",
                    "effect_kind": "general_statute",
                    "eligible_shades": [],
                    "votes": {},
                    "tally": {
                        "eligible_voters": 5,
                        "required_ayes": 3,
                        "aye_count": 5,
                        "nay_count": 0,
                        "aye_pct": 100,
                        "passed_parliament": True,
                    },
                    "status": "enacted",
                },
            ],
        },
    }


def test_active_ops_aggregation_and_status_badges() -> None:
    order, runs = _sample_runs()
    out = _run_telemetry_ts(
        """
        const items = buildActiveOpsItems({
          celestiaRuns: input.runs,
          celestiaRunOrder: input.order,
          shadesStatus: input.shades,
          nowMs: input.nowMs,
        });
        console.log(JSON.stringify({
          items: items.map((i) => ({
            id: i.id,
            source: i.source,
            category: i.category,
            categoryLabel: i.categoryLabel,
            statusLabel: i.statusLabel,
            statusTone: i.statusTone,
            isActive: i.isActive,
            isError: i.isError,
            isWarning: i.isWarning,
            waitTier: i.waitTier,
            progressPct: i.progressPct,
            detail: i.detail,
          })),
          durShort: formatTelemetryDuration(12_340),
          durLong: formatTelemetryDuration(125_000),
          ageLive: formatTelemetryAge(400),
          ageSec: formatTelemetryAge(4_500),
          ageMin: formatTelemetryAge(125_000),
          catCheck: classifyRunCategory("immune"),
        }));
        """,
        {
            "order": order,
            "runs": runs,
            "shades": _sample_shades(),
            "nowMs": 1_766_700_000_000,
        },
    )
    items = out["items"]
    ids = [i["id"] for i in items]
    # Ordering: active runs first, then active parliament bills, then errored runs
    assert ids == [
        "run_conclave",
        "run_arena",
        "run_ouroboros",
        "run_tot",
        "parliament:BILL-1",
        "parliament:BILL-2",
        "run_err",
    ]
    by_id = {i["id"]: i for i in items}
    assert by_id["run_conclave"]["statusLabel"] == "DELIBERATING"
    assert by_id["run_arena"]["statusLabel"] == "EXTENDED WAIT"
    assert by_id["run_arena"]["isWarning"] is True
    assert by_id["run_arena"]["statusTone"] == "warn"
    assert by_id["run_ouroboros"]["statusLabel"] == "UNRESPONSIVE"
    assert by_id["run_ouroboros"]["statusTone"] == "err"
    assert by_id["run_tot"]["progressPct"] == 33
    assert by_id["parliament:BILL-1"]["statusLabel"] == "VOTING"
    assert by_id["parliament:BILL-1"]["progressPct"] == 60
    assert by_id["parliament:BILL-1"]["detail"] == "2 Aye · 1 Nay (3/5)"
    assert by_id["parliament:BILL-2"]["statusLabel"] == "AWAITING STAMP"
    assert by_id["parliament:BILL-2"]["statusTone"] == "warn"
    assert by_id["run_err"]["isError"] is True
    assert by_id["run_err"]["statusLabel"] == "ERROR"

    assert out["durShort"] == "00:12.3"
    assert out["durLong"] == "02:05"
    assert out["ageLive"] == "live"
    assert out["ageSec"] == "4.5s ago"
    assert out["ageMin"] == "2m 05s ago"
    assert out["catCheck"] == {"category": "ouroboros", "label": "OUROBOROS", "tab": "ouroboros"}


def test_op_telemetry_cards_for_conclave_parliament_arena_ouroboros() -> None:
    _order, runs = _sample_runs()
    base_ms = 1_766_700_000_000
    events = [
        {
            "id": "ev_1",
            "ts": base_ms - 500,
            "topic": "celestia.meeting.turn_delta",
            "category": "meeting",
            "summary": "Logos proposed bounded cache",
            "payload": {"meeting_id": "mtg_42"},
        },
        {
            "id": "ev_2",
            "ts": base_ms - 400,
            "topic": "celestia.parliament.vote_cast",
            "category": "shade",
            "summary": "Logos voted aye on BILL-1",
            "payload": {"bill_id": "BILL-1"},
        },
        {
            "id": "ev_3",
            "ts": base_ms - 300,
            "topic": "arena.role.done",
            "category": "arena",
            "runId": "run_arena",
            "summary": "Blue defense completed",
        },
        {
            "id": "ev_4",
            "ts": base_ms - 200,
            "topic": "ouroboros.phase",
            "category": "ouroboros",
            "runId": "run_ouroboros",
            "summary": "Sentinel sweep started",
        },
        {
            "id": "ev_unrelated",
            "ts": base_ms - 100,
            "topic": "celestia.job.done",
            "category": "job",
            "runId": "someone_else",
            "summary": "Unrelated job",
        },
    ]
    out = _run_telemetry_ts(
        """
        const ctx = {
          celestiaRuns: input.runs,
          shadesStatus: input.shades,
          liveConclaves: {
            mtg_42: {
              meetingId: "mtg_42",
              runId: "run_conclave",
              mode: "supervised_conclave",
              topic: "Memory budget",
              callerId: "reason",
              inviteeIds: ["time", "space"],
              supervised: true,
              rsvps: {},
              turns: [{ round: 1, ts: "", speaker_id: "reason", mood_state: "calm", tier: "high", text: "Turn one" }],
              interventions: [],
              activeSpeakerId: "time",
              activeRound: 2,
              maxRounds: 3,
              activeTurnSeq: 2,
              activeTurnDelta: "Istaroth favors rolling window eviction.",
              status: "streaming",
            },
          },
          arenaRuns: [
            {
              run_id: "run_arena",
              target: "Token bucket",
              kind: "architecture",
              verdict: "HARDENED",
              confidence: 92,
              blue_defense: "Atomic lock",
              red_attack: "Clock skew probe",
              vulnerabilities: ["Wall clock drift"],
              hardening_patches: ["Use monotonic clock"],
              probe_passed: true,
            },
          ],
          ouroborosOverview: {
            ouroboros: { cumulative: { domains_evolved: 4, issues_healed: 7 } },
            immune: { status: "healthy" },
            governor: { mode: "balanced" },
            sentinel: { latest: { score: 91 } },
          },
          celestiaEventLog: input.events,
          nowMs: input.nowMs,
        };
        console.log(JSON.stringify({
          conclave: buildOpTelemetryCard({ ...ctx, opId: "run_conclave" }),
          parliament: buildOpTelemetryCard({ ...ctx, opId: "parliament:BILL-1" }),
          arena: buildOpTelemetryCard({ ...ctx, opId: "run_arena" }),
          ouroboros: buildOpTelemetryCard({ ...ctx, opId: "run_ouroboros" }),
          missing: buildOpTelemetryCard({ ...ctx, opId: "does_not_exist" }),
          missingBill: buildOpTelemetryCard({ ...ctx, opId: "parliament:NOPE" }),
        }));
        """,
        {"runs": runs, "shades": _sample_shades(), "events": events, "nowMs": base_ms},
    )

    assert out["missing"] is None
    assert out["missingBill"] is None

    conclave = out["conclave"]
    assert conclave["endpointHint"] == "/api/shades/meetings"
    cm = {m["id"]: m["value"] for m in conclave["metrics"]}
    assert cm["round"] == "2/3"
    assert cm["turns"] == "1"
    assert cm["speaker"] == "time"
    assert "rolling window eviction" in conclave["streamPreview"]
    assert [e["id"] for e in conclave["recentEvents"]] == ["ev_1"]

    parl = out["parliament"]
    assert parl["endpointHint"] == "/api/shades/parliament"
    assert parl["progressPct"] == 60
    pm = {m["id"]: m["value"] for m in parl["metrics"]}
    assert pm["tally"] == "2 Aye / 1 Nay"
    assert pm["quorum"] == "3/5"
    assert pm["crown_authority"] == "78%"
    assert {s["label"]: s["status"] for s in parl["steps"]} == {
        "reason": "completed",
        "time": "completed",
        "space": "pending",
        "life": "pending",
        "death": "failed",
    }
    assert "Cap runaway retries" in parl["streamPreview"]
    assert [e["id"] for e in parl["recentEvents"]] == ["ev_2"]

    arena = out["arena"]
    assert arena["endpointHint"] == "/api/celestia/arena/history"
    am = {m["id"]: m["value"] for m in arena["metrics"]}
    assert am["verdict"] == "HARDENED"
    assert am["teams"] == "B:OK R:OK"
    assert am["findings"] == "1V / 1P"
    assert [e["id"] for e in arena["recentEvents"]] == ["ev_3"]

    ouro = out["ouroboros"]
    assert ouro["endpointHint"] == "/api/ouroboros/overview"
    om = {m["id"]: m["value"] for m in ouro["metrics"]}
    assert om["phase"] == "HEAL_AND_VERIFY"
    assert om["sentinel"] == "88%"
    assert om["evolved"] == "4"
    assert [e["id"] for e in ouro["recentEvents"]] == ["ev_4"]


def test_general_run_telemetry_traces_steps_and_errors() -> None:
    _order, runs = _sample_runs()
    out = _run_telemetry_ts(
        """
        console.log(JSON.stringify({
          tot: buildOpTelemetryCard({
            opId: "run_tot",
            celestiaRuns: input.runs,
            activeTree: { run_id: "run_tot", problem: "Cache design", confidence: 94, nodes: [{ id: "n1" }, { id: "n2" }, { id: "n3" }] },
            nowMs: input.nowMs,
          }),
          err: buildOpTelemetryCard({
            opId: "run_err",
            celestiaRuns: input.runs,
            nowMs: input.nowMs,
          }),
        }));
        """,
        {"runs": runs, "nowMs": 1_766_700_000_000},
    )
    tot = out["tot"]
    assert tot["progressPct"] == 33
    assert tot["endpointHint"] == "/api/celestia/jobs"
    assert tot["recentTraces"][0]["toolName"] == "verify_code"
    assert tot["recentTraces"][0]["status"] == "err"
    tm = {m["id"]: m["value"] for m in tot["metrics"]}
    assert tm["tot_branches"] == "3"
    assert "Branch 1 passed" in tot["streamPreview"]

    err = out["err"]
    assert err["isError"] is True
    assert err["error"] == "Upstream timeout during synthesis"
    assert err["progressPct"] == 50
    em = {m["id"]: m["value"] for m in err["metrics"]}
    assert em["pipeline"] == "2 Shades"


def test_purity_zero_polling_and_component_wiring() -> None:
    telemetry_src = TELEMETRY_TS.read_text(encoding="utf-8")
    strip_src = STRIP_TSX.read_text(encoding="utf-8")
    drawer_src = DRAWER_TSX.read_text(encoding="utf-8")
    store_src = LAYOUT_STORE_TS.read_text(encoding="utf-8")
    shortcuts_src = SHORTCUTS_TS.read_text(encoding="utf-8")
    view_src = CELESTIA_VIEW_TSX.read_text(encoding="utf-8")

    # Pure TS module: only `import type` allowed
    import_lines = [ln.strip() for ln in telemetry_src.splitlines() if ln.strip().startswith("import ")]
    assert import_lines, "Expected type-only imports in activeOpsTelemetry.ts"
    for line in import_lines:
        assert line.startswith("import type "), f"Non-type import forbidden: {line}"

    for forbidden in ("React", "document.", "window.", "fetch(", "setInterval", "setTimeout", "api."):
        assert forbidden not in telemetry_src, f"Forbidden token {forbidden!r} in activeOpsTelemetry.ts"

    # Zero polling / direct fetch in strip & drawer (strict 0.00% idle CPU target)
    for name, src in (("CelestiaActiveOpsStrip.tsx", strip_src), ("CelestiaTelemetryDrawer.tsx", drawer_src)):
        assert "setInterval" not in src, f"Forbidden setInterval in {name}"
        assert not re.search(r"\bfetch\s*\(", src), f"Forbidden fetch() in {name}"

    # Persistent bottom strip + status badges + click opens drawer
    for snippet in (
        'data-celestia-region="active-ops-strip"',
        'aria-label="Celestia Active Operations Strip"',
        "buildActiveOpsItems",
        "StatusChip",
        "openTelemetryForOp",
        "IDLE · 0 ACTIVE",
        "e.stopPropagation()",
    ):
        assert snippet in strip_src, f"Missing {snippet!r} in CelestiaActiveOpsStrip.tsx"
    assert "if (visibleRuns.length === 0) return null" not in strip_src

    # Slide-out telemetry drawer + op cards + ESC + backdrop click dismissal
    for snippet in (
        'data-celestia-region="telemetry-drawer-backdrop"',
        'data-celestia-region="telemetry-drawer"',
        'data-celestia-region="op-telemetry-card"',
        "buildOpTelemetryCard",
        'e.key !== "Escape"',
        "setBottomDrawerOpen(false)",
        "clearSelectedTelemetryOp",
        "useWorkbenchStore.getState()",
    ):
        assert snippet in drawer_src, f"Missing {snippet!r} in CelestiaTelemetryDrawer.tsx"

    assert "openTelemetryForOp" in store_src
    assert "selectedTelemetryOpId" in store_src
    assert "bottomDrawerOpen: layout.bottomDrawerOpen" in shortcuts_src
    assert 'case "close_bottom_drawer":' in shortcuts_src
    assert "layout.setBottomDrawerOpen(false)" in shortcuts_src

    # View places drawer + persistent strip at the bottom inside a relative container
    assert "celestia-deck relative" in view_src
    drawer_pos = view_src.index("<CelestiaTelemetryDrawer")
    strip_pos = view_src.index("<CelestiaActiveOpsStrip")
    stage_pos = view_src.index('data-celestia-region="main-stage"')
    assert stage_pos < drawer_pos < strip_pos


def test_web_typecheck_passes() -> None:
    npm_cmd = (
        ["cmd.exe", "/c", "npm", "run", "typecheck"]
        if sys.platform == "win32"
        else ["npm", "run", "typecheck"]
    )
    proc = subprocess.run(
        npm_cmd,
        cwd=str(REPO_ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"npm run typecheck failed:\n{proc.stdout}\n{proc.stderr}"
