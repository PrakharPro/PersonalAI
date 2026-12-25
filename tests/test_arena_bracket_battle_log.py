from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BRACKET_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "arenaDuelBracket.ts"
)
ARENA_WORKSPACE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ArenaWorkspace.tsx"
)


def _run_arena_ts(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure arenaDuelBracket.ts directly via Node 24 native TypeScript stripping."""
    module_url = BRACKET_TS.as_uri()
    js = (
        "import { BRACKET_MATCH_WIDTH, BRACKET_MATCH_HEIGHT, computeContenderRating, "
        "predictMatchupAdvancement, deriveLiveArenaRound, buildArenaDuelBracket, "
        "getContenderAdvancementPath, buildArenaBattleLog, filterBattleLogTurns } "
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


def _make_run(
    run_id: str,
    target: str,
    *,
    kind: str = "architecture",
    verdict: str = "HARDENED",
    confidence: int = 88,
    probe_passed: bool | None = True,
    probe_output: str = "assert ok",
    blue_defense: str = "Enforces atomic invariants. Uses monotonic clock. Bounded lock scope.",
    red_attack: str = "Probes clock skew risk. Tests concurrent race burst. Checks timeout cliff.",
    vulnerabilities: list[str] | None = None,
    hardening_patches: list[str] | None = None,
    summary_md: str = "Verdict calibrated cleanly.",
    duration_ms: int = 4200,
    created_at: float = 1766690000.0,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "target": target,
        "kind": kind,
        "verdict": verdict,
        "confidence": confidence,
        "probe_passed": probe_passed,
        "probe_output": probe_output,
        "blue_defense": blue_defense,
        "red_attack": red_attack,
        "vulnerabilities": vulnerabilities if vulnerabilities is not None else ["Monotonic clock missing"],
        "hardening_patches": hardening_patches if hardening_patches is not None else ["Switch to time.monotonic()"],
        "summary_md": summary_md,
        "duration_ms": duration_ms,
        "created_at": created_at,
    }


def _make_live_run(
    run_id: str = "arn_live_1",
    *,
    phase: str = "arena_round",
    status_detail: str = "Launching parallel Blue vs Red team engagement...",
    partial_data: dict[str, Any] | None = None,
    request_payload: dict[str, Any] | None = None,
    started_at_ms: int = 1766700000000,
) -> dict[str, Any]:
    return {
        "runId": run_id,
        "kind": "arena",
        "phase": phase,
        "label": "Arena · Live Cache Shield",
        "requestPayload": request_payload or {"target": "Live Cache Shield", "kind": "code"},
        "startedAtMs": started_at_ms,
        "lastEventAtMs": started_at_ms + 3000,
        "statusDetail": status_detail,
        "steps": [],
        "liveTraces": [],
        "streamText": "",
        "streamThinking": "",
        "partialData": partial_data or {"target": "Live Cache Shield", "kind": "code"},
        "cancellable": True,
    }


def test_contender_rating_and_iteration_delta() -> None:
    out = _run_arena_ts(
        """
        const hardened = computeContenderRating(input.hardened);
        const conditional = computeContenderRating(input.conditional);
        const vulnerable = computeContenderRating(input.vulnerable);
        const probeFail = computeContenderRating(input.probeFail);
        const unpatched = computeContenderRating(input.unpatched);
        const live = computeContenderRating(input.live, { isLive: true, blueDone: true, redDone: false });
        const retested = computeContenderRating(input.hardened, { previousRating: vulnerable.rating });
        console.log(JSON.stringify({ hardened, conditional, vulnerable, probeFail, unpatched, live, retested }));
        """,
        {
            "hardened": _make_run("r1", "A", verdict="HARDENED", confidence=92, probe_passed=True, vulnerabilities=["v1"], hardening_patches=["p1"]),
            "conditional": _make_run("r2", "A", verdict="CONDITIONAL", confidence=75, probe_passed=None, vulnerabilities=["v1"], hardening_patches=["p1"]),
            "vulnerable": _make_run("r3", "A", verdict="VULNERABLE", confidence=38, probe_passed=False, vulnerabilities=["v1", "v2"], hardening_patches=[]),
            "probeFail": _make_run("r4", "A", verdict="HARDENED", confidence=88, probe_passed=False, vulnerabilities=[], hardening_patches=[]),
            "unpatched": _make_run("r5", "A", verdict="CONDITIONAL", confidence=75, probe_passed=None, vulnerabilities=["v1", "v2", "v3"], hardening_patches=[]),
            "live": {"confidence": 50, "vulnerabilities": [], "hardening_patches": []},
        },
    )
    assert out["hardened"]["rating"] > out["conditional"]["rating"] > out["vulnerable"]["rating"]
    assert out["hardened"]["probeDelta"] == 8
    assert out["probeFail"]["probeDelta"] == -14
    assert out["unpatched"]["rating"] < out["conditional"]["rating"]
    assert out["unpatched"]["unresolvedVulns"] == 3
    assert out["live"]["tier"] == "LIVE"
    assert out["live"]["tone"] == "cyan"
    assert out["live"]["verdictBonus"] == 3
    assert out["retested"]["iterationDelta"] == round(out["hardened"]["rating"] - out["vulnerable"]["rating"], 1)


def test_matchup_prediction_probabilities_factors_and_live_damping() -> None:
    runs = [
        _make_run("hi", "Strong Shield", verdict="HARDENED", confidence=94, probe_passed=True, vulnerabilities=[], hardening_patches=[]),
        _make_run("lo", "Weak Draft", verdict="VULNERABLE", confidence=35, probe_passed=False, vulnerabilities=["v1", "v2"], hardening_patches=[]),
    ]
    out = _run_arena_ts(
        """
        const br = buildArenaDuelBracket({ arenaRuns: input.runs });
        const a = br.contendersById["hi"];
        const b = br.contendersById["lo"];
        const hist = predictMatchupAdvancement(a, b);
        const livePair = predictMatchupAdvancement(a, { ...b, isLive: true, verdict: "LIVE" });
        const byeA = predictMatchupAdvancement(a, null);
        const byeB = predictMatchupAdvancement(null, b);
        const tbd = predictMatchupAdvancement(null, null);
        console.log(JSON.stringify({ hist, livePair, byeA, byeB, tbd }));
        """,
        {"runs": runs},
    )
    hist = out["hist"]
    assert hist["winProbA"] + hist["winProbB"] == 100
    assert hist["winnerId"] == "hi"
    assert hist["winProbA"] > 80
    assert hist["status"] == "resolved" and hist["isProjected"] is False
    assert any("Resilience" in f["label"] for f in hist["factors"])
    assert any("Proof Probe" in f["label"] for f in hist["factors"])

    live_pair = out["livePair"]
    assert live_pair["winProbA"] + live_pair["winProbB"] == 100
    assert live_pair["status"] == "live" and live_pair["isProjected"] is True
    assert abs(live_pair["winProbA"] - 50) < abs(hist["winProbA"] - 50)
    assert any("Live Uncertainty" in f["label"] for f in live_pair["factors"])

    assert out["byeA"]["winProbA"] == 100 and out["byeA"]["winProbB"] == 0 and out["byeA"]["isBye"] is True
    assert out["byeB"]["winProbA"] == 0 and out["byeB"]["winProbB"] == 100 and out["byeB"]["winnerId"] == "lo"
    assert out["tbd"]["status"] == "tbd" and out["tbd"]["winnerId"] is None


def test_bracket_seeding_byes_title_odds_geometry_and_filtering() -> None:
    five_runs = [
        _make_run("a1", "WAL Queue", kind="architecture", verdict="HARDENED", confidence=95, created_at=1766690001.0),
        _make_run("a2", "WAL Queue", kind="architecture", verdict="VULNERABLE", confidence=40, probe_passed=False, created_at=1766689000.0),
        _make_run("c1", "Parser Guard", kind="code", verdict="HARDENED", confidence=84, created_at=1766690002.0),
        _make_run("c2", "Rate Limiter", kind="code", verdict="CONDITIONAL", confidence=72, probe_passed=None, created_at=1766690003.0),
        _make_run("k1", "Latency Claim", kind="claim", verdict="CONDITIONAL", confidence=68, probe_passed=None, created_at=1766690004.0),
    ]
    live_run = _make_live_run("arn_live_9", request_payload={"target": "Socket Mux", "kind": "code"})

    out = _run_arena_ts(
        """
        const b1 = buildArenaDuelBracket({ arenaRuns: input.five, selectedRunId: "a1" });
        const b2 = buildArenaDuelBracket({ arenaRuns: input.five, selectedRunId: "a1" });
        const oneRun = buildArenaDuelBracket({ arenaRuns: [input.five[0]] });
        const threeRun = buildArenaDuelBracket({ arenaRuns: input.five.slice(0, 3) });
        const withLive = buildArenaDuelBracket({ arenaRuns: input.five, activeRun: input.liveRun });
        const codeOnly = buildArenaDuelBracket({ arenaRuns: input.five, activeRun: input.liveRun, kindFilter: "code" });
        const pathA1 = getContenderAdvancementPath(b1, "a1");
        console.log(JSON.stringify({ b1, b2, oneRun, threeRun, withLive, codeOnly, pathA1 }));
        """,
        {"five": five_runs, "liveRun": live_run},
    )
    b1 = out["b1"]
    assert b1 == out["b2"], "Bracket layout and odds must be deterministic"
    assert b1["bracketSize"] == 8
    assert len(b1["rounds"]) == 3
    assert [r["label"] for r in b1["rounds"]] == ["Quarterfinals", "Semifinals", "Grand Final"]

    # Iteration tracking on WAL Queue (a2 earlier vulnerable -> a1 later hardened)
    assert b1["contendersById"]["a1"]["iterationNumber"] == 2
    assert b1["contendersById"]["a1"]["iterationDelta"] > 0

    # #1 and #2 seeds sit in opposite halves of Round 0
    r0 = b1["rounds"][0]["matches"]
    half_top_ids = {m[s]["id"] for m in r0[:2] for s in ("contenderA", "contenderB") if m[s]}
    half_bot_ids = {m[s]["id"] for m in r0[2:] for s in ("contenderA", "contenderB") if m[s]}
    seed1 = b1["contenders"][0]["id"]
    seed2 = b1["contenders"][1]["id"]
    assert (seed1 in half_top_ids and seed2 in half_bot_ids) or (seed1 in half_bot_ids and seed2 in half_top_ids)

    # Title odds sum to ~100%
    odds_sum = sum(c["titleOddsPct"] for c in b1["contenders"])
    assert 99.5 <= odds_sum <= 100.5

    # Non-overlapping match boxes strictly within SVG bounds + orthogonal finite edges
    matches = b1["matches"]
    for i, m in enumerate(matches):
        assert 0 <= m["x"] and m["x"] + m["width"] <= b1["svgWidth"]
        assert 0 <= m["y"] and m["y"] + m["height"] <= b1["svgHeight"]
        for j in range(i + 1, len(matches)):
            o = matches[j]
            overlap = not (
                m["x"] + m["width"] <= o["x"]
                or o["x"] + o["width"] <= m["x"]
                or m["y"] + m["height"] <= o["y"]
                or o["y"] + o["height"] <= m["y"]
            )
            assert not overlap, f"Match boxes overlap: {m['id']} vs {o['id']}"

    for edge in b1["edges"]:
        assert re.match(r"^M [-\d.]+ [-\d.]+ H [-\d.]+ V [-\d.]+ H [-\d.]+$", edge["pathD"])
        for coord in (edge["x1"], edge["y1"], edge["x2"], edge["y2"]):
            assert math.isfinite(coord)

    # Single-run and three-run BYEs
    assert out["oneRun"]["bracketSize"] == 2
    assert out["oneRun"]["matches"][0]["prediction"]["isBye"] is True
    assert out["threeRun"]["bracketSize"] == 4
    assert sum(1 for m in out["threeRun"]["rounds"][0]["matches"] if m["prediction"]["isBye"]) == 1

    # Live contender injection and kind filtering counts
    assert "arn_live_9" in out["withLive"]["contendersById"]
    assert out["withLive"]["contendersById"]["arn_live_9"]["isLive"] is True
    assert out["codeOnly"]["kindCounts"]["all"] == 6
    assert out["codeOnly"]["kindCounts"]["code"] == 3
    assert all(c["kind"] == "code" for c in out["codeOnly"]["contenders"])

    # Highlighted advancement path
    path_a1 = out["pathA1"]
    assert path_a1["runId"] == "a1"
    assert path_a1["projectedChampion"] is True
    assert len(path_a1["matchIds"]) == 3
    assert len(path_a1["edgeIds"]) == 2


def test_derive_live_arena_round_fixes_probe_and_judge_transitions() -> None:
    t0 = 1766700000000
    # Event log is NEWEST-FIRST in celestiaSlice.ts
    events_judge_no_probe = [
        {"id": "e4", "ts": t0 + 4000, "topic": "arena.round.update", "category": "arena", "runId": "arn_j", "summary": "judge", "payload": {"run_id": "arn_j", "round": "judge"}},
        {"id": "e3", "ts": t0 + 3000, "topic": "arena.role.done", "category": "arena", "runId": "arn_j", "summary": "red", "payload": {"run_id": "arn_j", "role": "red", "text": "Attack ready."}},
        {"id": "e2", "ts": t0 + 2000, "topic": "arena.role.done", "category": "arena", "runId": "arn_j", "summary": "blue", "payload": {"run_id": "arn_j", "role": "blue", "text": "Defense ready."}},
        {"id": "e1", "ts": t0 + 1000, "topic": "arena.round.update", "category": "arena", "runId": "arn_j", "summary": "bvr", "payload": {"run_id": "arn_j", "round": "blue_vs_red"}},
    ]
    out = _run_arena_ts(
        """
        const start = deriveLiveArenaRound(input.runStart, []);
        const blueOnly = deriveLiveArenaRound(input.runBlueOnly, []);
        const probeActive = deriveLiveArenaRound(input.runProbe, input.probeEvents);
        const judgeWithProbe = deriveLiveArenaRound(input.runJudgeProbe, input.judgeProbeEvents);
        const judgeNoProbe = deriveLiveArenaRound(input.runJudgeNoProbe, input.judgeNoProbeEvents);
        const errored = deriveLiveArenaRound(input.runErr, []);
        const cancelled = deriveLiveArenaRound(input.runCancel, []);
        const completed = deriveLiveArenaRound(input.runDone, input.judgeProbeEvents);
        console.log(JSON.stringify({ start, blueOnly, probeActive, judgeWithProbe, judgeNoProbe, errored, cancelled, completed }));
        """,
        {
            "runStart": _make_live_run("arn_s", started_at_ms=t0),
            "runBlueOnly": _make_live_run("arn_b", started_at_ms=t0, partial_data={"blue_done": True}),
            "runProbe": _make_live_run("arn_p", started_at_ms=t0, request_payload={"target": "T", "kind": "code", "test_code": "assert True"}),
            "probeEvents": [
                {"id": "p2", "ts": t0 + 2000, "topic": "arena.round.update", "category": "arena", "runId": "arn_p", "summary": "probe", "payload": {"run_id": "arn_p", "round": "probe"}},
            ],
            "runJudgeProbe": _make_live_run("arn_jp", started_at_ms=t0, request_payload={"target": "T", "kind": "code", "test_code": "assert True"}, status_detail="Arena: judge"),
            "judgeProbeEvents": [
                {"id": "jp2", "ts": t0 + 3000, "topic": "arena.round.update", "category": "arena", "runId": "arn_jp", "summary": "judge", "payload": {"round": "judge"}},
                {"id": "jp1", "ts": t0 + 2000, "topic": "arena.round.update", "category": "arena", "runId": "arn_jp", "summary": "probe", "payload": {"round": "probe"}},
            ],
            "runJudgeNoProbe": _make_live_run("arn_j", started_at_ms=t0, status_detail="Arena: engaged"),
            "judgeNoProbeEvents": events_judge_no_probe,
            "runErr": _make_live_run("arn_e", phase="errored", started_at_ms=t0),
            "runCancel": _make_live_run("arn_c", phase="cancelled", started_at_ms=t0),
            "runDone": _make_live_run("arn_jp", phase="completed", started_at_ms=t0, request_payload={"target": "T", "kind": "code", "test_code": "assert True"}),
        },
    )
    def step_map(state: dict[str, Any]) -> dict[str, str]:
        return {s["id"]: s["status"] for s in state["steps"]}

    assert out["start"]["round"] == "blue_vs_red"
    assert step_map(out["start"]) == {"blue": "running", "red": "running", "probe": "pending", "judge": "pending"}
    assert step_map(out["blueOnly"]) == {"blue": "completed", "red": "running", "probe": "pending", "judge": "pending"}
    assert out["probeActive"]["round"] == "probe"
    assert step_map(out["probeActive"]) == {"blue": "completed", "red": "completed", "probe": "running", "judge": "pending"}
    assert out["judgeWithProbe"]["round"] == "judge"
    assert step_map(out["judgeWithProbe"]) == {"blue": "completed", "red": "completed", "probe": "completed", "judge": "running"}
    assert out["judgeNoProbe"]["round"] == "judge"
    assert out["judgeNoProbe"]["roleFinishOrder"] == ["blue", "red"]
    assert step_map(out["judgeNoProbe"]) == {"blue": "completed", "red": "completed", "probe": "skipped", "judge": "running"}
    assert step_map(out["errored"])["blue"] == "failed"
    assert step_map(out["cancelled"])["blue"] == "skipped"
    assert step_map(out["completed"]) == {"blue": "completed", "red": "completed", "probe": "completed", "judge": "completed"}


def test_battle_log_historical_and_live_reconstruction_with_momentum_and_filtering() -> None:
    t0 = 1766700000000
    pass_run = _make_run(
        "h_pass",
        "Token Bucket",
        verdict="HARDENED",
        confidence=91,
        probe_passed=True,
        probe_output="All 4 invariants passed.",
        vulnerabilities=["Wall clock drift"],
        hardening_patches=["Use time.monotonic()"],
        summary_md="Strongly hardened against burst contention.",
    )
    fail_run = _make_run(
        "h_fail",
        "Unsafe Parser",
        verdict="VULNERABLE",
        confidence=32,
        probe_passed=False,
        probe_output="AssertionError: overflow detected",
        vulnerabilities=["Unbounded buffer allocation"],
        hardening_patches=["Cap chunk size to 64KB"],
    )
    live_run = _make_live_run(
        "arn_live_log",
        started_at_ms=t0,
        partial_data={"blue_done": True, "blue_defense": "Atomic lock protects ring buffer.", "round": "blue_vs_red"},
    )
    live_events = [
        {"id": "lv1", "ts": t0 + 1800, "topic": "arena.role.done", "category": "arena", "runId": "arn_live_log", "summary": "blue done", "payload": {"run_id": "arn_live_log", "role": "blue", "text": "Atomic lock protects ring buffer."}},
    ]

    out = _run_arena_ts(
        """
        const passLog = buildArenaBattleLog({ arena: input.passRun });
        const failLog = buildArenaBattleLog({ arena: input.failRun });
        const liveLog = buildArenaBattleLog({ activeRun: input.liveRun, celestiaEventLog: input.liveEvents });
        const filters = {
          all: filterBattleLogTurns(passLog.turns, "all").length,
          blue: filterBattleLogTurns(passLog.turns, "blue").length,
          red: filterBattleLogTurns(passLog.turns, "red").length,
          probe: filterBattleLogTurns(passLog.turns, "probe").length,
          judge: filterBattleLogTurns(passLog.turns, "judge").length,
        };
        console.log(JSON.stringify({ passLog, failLog, liveLog, filters }));
        """,
        {"passRun": pass_run, "failRun": fail_run, "liveRun": live_run, "liveEvents": live_events},
    )

    p_log = out["passLog"]
    assert p_log["isLive"] is False
    assert p_log["turns"][0]["kind"] == "dispatch"
    assert p_log["turns"][-1]["kind"] == "verdict"
    assert p_log["momentumLeader"] == "blue"
    assert p_log["finalMomentum"] > 75

    probe_pass_turn = next(t for t in p_log["turns"] if t["kind"] == "probe")
    assert probe_pass_turn["momentumDelta"] > 0 and probe_pass_turn["tone"] == "ok"
    patch_turn = next(t for t in p_log["turns"] if t["kind"] == "counter_patch")
    assert patch_turn["patchText"] == "Use time.monotonic()"
    assert patch_turn["vulnerabilityText"] == "Wall clock drift"

    assert out["filters"] == p_log["actorCounts"]
    assert p_log["sparklinePolyline"]
    assert all(math.isfinite(pt["x"]) and math.isfinite(pt["y"]) for pt in p_log["sparklinePoints"])

    f_log = out["failLog"]
    probe_fail_turn = next(t for t in f_log["turns"] if t["kind"] == "probe")
    assert probe_fail_turn["momentumDelta"] < 0 and probe_fail_turn["tone"] == "err"
    assert f_log["momentumLeader"] == "red"
    assert f_log["finalMomentum"] < 30

    l_log = out["liveLog"]
    assert l_log["isLive"] is True
    assert any(t["isLive"] and t["actor"] == "red" for t in l_log["turns"])
    assert any(t["actor"] == "blue" and not t["isLive"] for t in l_log["turns"])


def test_purity_arena_workspace_wiring_preserved_contracts_and_zero_polling() -> None:
    bracket_src = BRACKET_TS.read_text(encoding="utf-8")
    ws_src = ARENA_WORKSPACE_TSX.read_text(encoding="utf-8")

    # Pure TS module: only `import type` allowed
    import_lines = [line.strip() for line in bracket_src.splitlines() if line.strip().startswith("import ")]
    assert import_lines, "Expected type-only imports in arenaDuelBracket.ts"
    for line in import_lines:
        assert line.startswith("import type "), f"Non-type import forbidden: {line}"

    for forbidden in ("React", "document.", "window.", "fetch(", "setInterval", "setTimeout", "api."):
        assert forbidden not in bracket_src, f"Forbidden token {forbidden!r} in arenaDuelBracket.ts"

    # Zero polling / direct fetch in ArenaWorkspace.tsx
    assert "setInterval" not in ws_src
    assert not re.search(r"\bfetch\s*\(", ws_src)

    # New reactive wiring + preserved contracts
    for snippet in (
        "deriveLiveArenaRound",
        "buildArenaDuelBracket",
        "getContenderAdvancementPath",
        "buildArenaBattleLog",
        "filterBattleLogTurns",
        "s.celestiaEventLog",
        "useMemo",
        'aria-label="Arena Live Duel Bracket"',
        'aria-label="Arena Tournament Bracket Graph"',
        'aria-label="Arena Turn-by-Turn Battle Log"',
        'aria-label="Arena Momentum Curve"',
        "Inspect Proof Report",
        "Open Proof Report in Canvas",
        "Blue-Team Advocate",
        "Red-Team Stress-Tester",
        "ResizeHandle",
        "Send Patch to Chat",
        "Proof Probe Output",
        "Chief Judge Summary",
        'aria-label="Filter Arena history"',
    ):
        assert snippet in ws_src, f"Missing expected contract/wiring {snippet!r} in ArenaWorkspace.tsx"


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
