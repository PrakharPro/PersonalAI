from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPLORER_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "ouroborosCycleExplorer.ts"
OUROBOROS_WORKSPACE_TSX = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "OuroborosWorkspace.tsx"
)


def _run_explorer(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure ouroborosCycleExplorer.ts directly via Node 24 native TypeScript stripping."""
    module_url = EXPLORER_TS.as_uri()
    js = (
        f'import {{ CYCLE_PHASE_IDS, CYCLE_NODE_WIDTH, CYCLE_NODE_HEIGHT, '
        f'classifyCycleStatus, buildOuroborosCycleExplorer, getCycleLinksForNode, formatCycleDuration }} '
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
    assert proc.returncode == 0, f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _sample_shades() -> dict[str, Any]:
    return {
        "ok": True,
        "auto_tribunal": True,
        "edicts": [],
        "shades": {
            "time": {"id": "time", "name": "Istaroth", "title": "Shade of Time", "status": "active"},
            "life": {"id": "life", "name": "Naberius", "title": "Shade of Life", "status": "active"},
            "death": {"id": "death", "name": "Ronova", "title": "Shade of Death", "status": "censured"},
            "reason": {"id": "reason", "name": "Logos", "title": "Shade of Reason", "status": "active"},
            "space": {"id": "space", "name": "Asmoday", "title": "Shade of Space", "status": "active"},
        },
    }


def _make_cycle(
    cycle_id: str,
    *,
    started_at: float,
    duration_ms: int = 2000,
    trigger: str = "manual",
    ok: bool = True,
    sentinel_score: float | None = 90.0,
    regression_detected: bool = False,
    rolled_back_domains: list[str] | None = None,
    domains_evolved: list[str] | None = None,
    skills_synthesized: list[str] | None = None,
    issues_healed: int = 0,
    backlog_enqueued: int = 0,
    phase_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    doms = domains_evolved or []
    skills = skills_synthesized or []
    rb = rolled_back_domains or []
    phases: dict[str, dict[str, Any]] = {
        "digest": {"status": "completed", "facts_linked": 3, "indexed_files": 12, "twin_rules_upserted": 1, "duration_ms": 400},
        "evolve": {
            "status": "completed",
            "domains_evolved": doms,
            "details": [{"domain": d, "promoted": True, "fitness": 0.88} for d in doms],
            "duration_ms": 500,
        },
        "synthesize": {
            "status": "completed",
            "skills_synthesized": skills,
            "shortcuts_registered": len(skills),
            "shortcut_ids": list(range(1, len(skills) + 1)),
            "skipped_ephemeral": 1,
            "skipped_trivial": 2,
            "clusters_evaluated": 3,
            "skills_rejected_validation": [],
            "duration_ms": 450,
        },
        "heal_and_verify": {
            "status": "completed",
            "issues_healed": issues_healed,
            "heal_actions": [f"healed_action_{i}" for i in range(issues_healed)],
            "sentinel_score": sentinel_score,
            "regression_detected": regression_detected,
            "rolled_back_domains": rb,
            "duration_ms": 400,
        },
        "darwinian_backlog_sync": {
            "status": "completed",
            "backlog_enqueued": backlog_enqueued,
            "duration_ms": 250,
        },
    }
    if phase_overrides:
        for k, v in phase_overrides.items():
            phases[k] = v
    return {
        "ok": ok,
        "cycle_id": cycle_id,
        "trigger": trigger,
        "workspace_path": "/repo/core",
        "phases": phases,
        "facts_linked": 3,
        "domains_evolved": doms,
        "skills_synthesized": skills,
        "shortcuts_registered": len(skills),
        "issues_healed": issues_healed,
        "rolled_back_domains": rb,
        "regression_detected": regression_detected,
        "sentinel_score": sentinel_score,
        "started_at": started_at,
        "finished_at": started_at + duration_ms / 1000.0,
        "duration_ms": duration_ms,
    }


def test_cycle_status_classification_bugfix() -> None:
    out = _run_explorer(
        """
        const cases = {
          regWithOkTrue: classifyCycleStatus({ rawOk: true, regressionDetected: true, phaseStatuses: ["completed","completed","completed","completed","completed"], sentinelScore: 62 }),
          rollbackWithOkTrue: classifyCycleStatus({ rawOk: true, rolledBackDomains: ["coding"], phaseStatuses: ["completed","completed","completed","completed","completed"], sentinelScore: 88 }),
          allFailedNoStatus: classifyCycleStatus({ rawOk: false, phaseStatuses: ["failed","failed","failed"] }),
          majorityFailed: classifyCycleStatus({ rawOk: false, phaseStatuses: ["completed","failed","failed","failed","completed"] }),
          partialDegraded: classifyCycleStatus({ rawOk: false, phaseStatuses: ["completed","completed","failed","completed","completed"] }),
          lowSentinelDegraded: classifyCycleStatus({ rawOk: true, phaseStatuses: ["completed","completed","completed","completed","completed"], sentinelScore: 64 }),
          legacyCompleted: classifyCycleStatus({ rawStatus: "completed" }),
          healthyFull: classifyCycleStatus({ rawOk: true, phaseStatuses: ["completed","completed","completed","completed","completed"], sentinelScore: 95 }),
          liveRunning: classifyCycleStatus({ isRunning: true, phaseStatuses: ["completed","running","pending"] }),
        };
        const liveModel = buildOuroborosCycleExplorer({
          overview: {
            ouroboros: { recent_cycles: [input.regCycle] },
            immune: {}, governor: {}, sentinel: {},
          },
          celestiaRunOrder: ["our_live_1"],
          celestiaRuns: {
            our_live_1: {
              runId: "our_live_1",
              kind: "ouroboros",
              phase: "cycle_phase",
              label: "Live cycle",
              requestPayload: { trigger: "manual" },
              startedAtMs: 1766700000000,
              lastEventAtMs: 1766700005000,
              statusDetail: "Running evolve",
              steps: [], liveTraces: [], streamText: "", streamThinking: "",
              partialData: { cycle_id: "ouro_live9999", phase: "evolve", status: "running", trigger: "scheduled" },
              cancellable: true,
            },
          },
        });
        console.log(JSON.stringify({ cases, liveNodes: liveModel.allNodes.map((n) => ({ id: n.cycleId, status: n.status, ok: n.ok, activePhaseId: n.activePhaseId })) }));
        """,
        {
            "regCycle": _make_cycle(
                "ouro_reg0001",
                started_at=1766699000.0,
                ok=True,
                regression_detected=True,
                rolled_back_domains=["coding"],
                sentinel_score=74.0,
            ),
        },
    )
    cases = out["cases"]
    # Never mislabel regression / rolled-back / failed / degraded cycles as healthy ok
    assert cases["regWithOkTrue"]["status"] == "regression" and cases["regWithOkTrue"]["ok"] is False
    assert cases["rollbackWithOkTrue"]["status"] == "regression" and cases["rollbackWithOkTrue"]["ok"] is False
    assert cases["allFailedNoStatus"]["status"] == "failed" and cases["allFailedNoStatus"]["ok"] is False
    assert cases["majorityFailed"]["status"] == "failed" and cases["majorityFailed"]["ok"] is False
    assert cases["partialDegraded"]["status"] == "degraded" and cases["partialDegraded"]["ok"] is False
    assert cases["lowSentinelDegraded"]["status"] == "degraded" and cases["lowSentinelDegraded"]["ok"] is False
    assert cases["legacyCompleted"]["status"] == "healthy" and cases["legacyCompleted"]["ok"] is True
    assert cases["healthyFull"]["status"] == "healthy" and cases["healthyFull"]["ok"] is True
    assert cases["liveRunning"]["status"] == "running" and cases["liveRunning"]["tone"] == "gold"

    live_nodes = out["liveNodes"]
    assert len(live_nodes) == 2
    assert live_nodes[0] == {"id": "ouro_reg0001", "status": "regression", "ok": False, "activePhaseId": None}
    assert live_nodes[1] == {"id": "ouro_live9999", "status": "running", "ok": True, "activePhaseId": "evolve"}


def test_five_phase_event_extraction_and_metrics() -> None:
    cycle = _make_cycle(
        "ouro_meta0001",
        started_at=1766690000.0,
        duration_ms=3200,
        ok=False,
        domains_evolved=["coding", "debugging"],
        skills_synthesized=["sop-pytest-audit"],
        issues_healed=2,
        rolled_back_domains=["debugging"],
        regression_detected=True,
        sentinel_score=78.5,
        backlog_enqueued=3,
        phase_overrides={
            "synthesize": {
                "status": "completed",
                "skills_synthesized": ["sop-pytest-audit"],
                "shortcuts_registered": 1,
                "shortcut_ids": [42],
                "skipped_ephemeral": 2,
                "skipped_trivial": 5,
                "clusters_evaluated": 4,
                "skills_rejected_validation": [
                    {"slug": "sop-bad", "title": "Bad SOP", "errors": ["missing tool"]}
                ],
                "duration_ms": 610,
            },
            "darwinian_backlog_sync": {
                "status": "failed",
                "backlog_enqueued": 3,
                "error": "sqlite busy",
                "duration_ms": 190,
            },
        },
    )
    out = _run_explorer(
        """
        const m = buildOuroborosCycleExplorer(input);
        console.log(JSON.stringify({ ids: CYCLE_PHASE_IDS, node: m.allNodes[0], dur: formatCycleDuration(3200) }));
        """,
        {"overview": {"ouroboros": {"recent_cycles": [cycle]}, "immune": {}, "governor": {}, "sentinel": {}}},
    )
    assert out["ids"] == ["digest", "evolve", "synthesize", "heal_and_verify", "darwinian_backlog_sync"]
    assert out["dur"] == "3.2s"
    node = out["node"]
    assert [p["id"] for p in node["phases"]] == out["ids"]
    by_p = {p["id"]: p for p in node["phases"]}
    assert by_p["digest"]["metrics"]["factsLinked"] == 3
    assert by_p["digest"]["metrics"]["indexedFiles"] == 12
    assert by_p["digest"]["metrics"]["twinRulesUpserted"] == 1
    assert by_p["evolve"]["metrics"]["domainsEvolved"] == ["coding", "debugging"]
    assert by_p["evolve"]["metrics"]["evolveDetails"][0] == {"domain": "coding", "promoted": True, "fitness": 0.88}
    assert by_p["synthesize"]["metrics"]["skillsSynthesized"] == ["sop-pytest-audit"]
    assert by_p["synthesize"]["metrics"]["shortcutIds"] == [42]
    assert by_p["synthesize"]["metrics"]["skillsRejectedValidation"][0]["slug"] == "sop-bad"
    assert by_p["heal_and_verify"]["metrics"]["issuesHealed"] == 2
    assert by_p["heal_and_verify"]["metrics"]["rolledBackDomains"] == ["debugging"]
    assert by_p["heal_and_verify"]["tone"] == "err"
    assert by_p["darwinian_backlog_sync"]["status"] == "failed"
    assert by_p["darwinian_backlog_sync"]["error"] == "sqlite busy"
    assert node["errorCount"] == 1
    assert node["errors"] == ["RSI: sqlite busy"]


def test_shade_participation_and_auto_conclave_matching() -> None:
    c1 = _make_cycle("ouro_aaaa1111", started_at=1766690000.0, duration_ms=5000, issues_healed=1, backlog_enqueued=1)
    c2 = _make_cycle("ouro_bbbb2222", started_at=1766691000.0, duration_ms=5000, skills_synthesized=["sop-x"])
    meetings = [
        {
            "id": "mtg_exact",
            "ts_start": "2025-12-25T19:13:22Z",
            "ts_end": "2025-12-25T19:14:00Z",
            "mode": "unsupervised_conclave",
            "trigger": "auto:ouroboros_cycle",
            "caller_id": "istaroth",
            "invitee_ids": ["reason", "ronova"],
            "attendees": ["time", "reason", "death"],
            "topic": "[ouroboros_cycle] Cycle ouro_aaaa1111: healed=1, score=90",
            "status": "completed",
        },
        {
            "id": "mtg_prox",
            "ts_start": "2025-12-25T19:30:10Z",
            "ts_end": "2025-12-25T19:30:40Z",
            "mode": "unsupervised_conclave",
            "trigger": "auto:ouroboros_cycle",
            "caller_id": "time",
            "invitee_ids": ["space"],
            "attendees": ["time", "space"],
            "topic": "[ouroboros_cycle] Follow-up review after skill synthesis",
            "status": "completed",
        },
    ]
    out = _run_explorer(
        """
        const m = buildOuroborosCycleExplorer(input);
        console.log(JSON.stringify({
          architectShadeId: m.architectShadeId,
          nodes: m.allNodes.map((n) => ({
            cycleId: n.cycleId,
            participants: n.participants,
            linkedConclaves: n.linkedConclaves,
          })),
        }));
        """,
        {
            "overview": {
                "ouroboros": {"recent_cycles": [c2, c1]},
                "immune": {},
                "governor": {},
                "sentinel": {},
                "darwinian": {"conveyor": {"architect_shade_id": "space"}},
            },
            "meetingsCache": meetings,
            "shadesStatus": _sample_shades(),
        },
    )
    assert out["architectShadeId"] == "space"
    by_id = {n["cycleId"]: n for n in out["nodes"]}

    c1_data = by_id["ouro_aaaa1111"]
    assert [m["meetingId"] for m in c1_data["linkedConclaves"]] == ["mtg_exact"]
    assert c1_data["linkedConclaves"][0]["matchReason"] == "cycle_id"
    c1_parts = {p["shadeId"]: p for p in c1_data["participants"]}
    assert {"time", "life", "death", "space", "reason"}.issubset(c1_parts.keys())
    assert c1_parts["time"]["name"] == "Istaroth"
    assert c1_parts["death"]["status"] == "censured"
    assert c1_parts["space"]["roles"][0] == "RSI Backlog Sync"
    assert c1_parts["time"]["fromConclave"] is True
    assert c1_parts["reason"]["fromConclave"] is True

    c2_data = by_id["ouro_bbbb2222"]
    assert [m["meetingId"] for m in c2_data["linkedConclaves"]] == ["mtg_prox"]
    assert c2_data["linkedConclaves"][0]["matchReason"] == "timestamp_proximity"


def test_causal_link_inference_all_five_kinds() -> None:
    # Chronological oldest -> newest:
    # c1: evolves "coding" + synthesizes skill + enqueues backlog (sentinel 90)
    # c2: regression rolls back "coding" (sentinel 75)
    # c3: heals 2 issues & recovers to healthy (sentinel 94) + synthesizes skill
    c1 = _make_cycle(
        "ouro_0001",
        started_at=1766690000.0,
        duration_ms=2000,
        domains_evolved=["coding"],
        skills_synthesized=["sop-build"],
        backlog_enqueued=2,
        sentinel_score=90.0,
    )
    c2 = _make_cycle(
        "ouro_0002",
        started_at=1766691000.0,
        duration_ms=2800,
        regression_detected=True,
        rolled_back_domains=["coding"],
        sentinel_score=75.0,
    )
    c3 = _make_cycle(
        "ouro_0003",
        started_at=1766692000.0,
        duration_ms=2100,
        issues_healed=2,
        skills_synthesized=["sop-verify"],
        sentinel_score=94.0,
    )
    out = _run_explorer(
        """
        const m = buildOuroborosCycleExplorer(input);
        const nav = getCycleLinksForNode(m.allLinks, "ouro_0002");
        console.log(JSON.stringify({ allLinks: m.allLinks, nav, sentinelDeltas: m.allNodes.map((n) => n.sentinelDelta) }));
        """,
        {
            "overview": {
                # Intentionally newest-first like core/ouroboros.py
                "ouroboros": {"recent_cycles": [c3, c2, c1]},
                "immune": {},
                "governor": {},
                "sentinel": {},
                "darwinian": {
                    "recent_rsi_runs": [
                        {
                            "id": 77,
                            "title": "Harden Arena target",
                            "slug": "harden-target",
                            "status": "merged",
                            "ts": "2025-12-25T19:20:00Z",
                        }
                    ]
                },
            }
        },
    )
    links = out["allLinks"]
    kinds = {l["kind"] for l in links}
    assert kinds == {"sequence", "regression_rollback", "heal_recovery", "skill_evolution", "backlog_to_rsi"}

    assert out["sentinelDeltas"] == [None, -15, 19]
    seq_12 = next(l for l in links if l["kind"] == "sequence" and l["fromCycleId"] == "ouro_0001")
    assert seq_12["sentinelDelta"] == -15
    assert seq_12["durationDeltaMs"] == 800

    rb = next(l for l in links if l["kind"] == "regression_rollback")
    assert rb["fromCycleId"] == "ouro_0001" and rb["toCycleId"] == "ouro_0002"
    assert rb["domains"] == ["coding"]

    heal = next(l for l in links if l["kind"] == "heal_recovery")
    assert heal["fromCycleId"] == "ouro_0002" and heal["toCycleId"] == "ouro_0003"
    assert heal["sentinelDelta"] == 19

    evo = next(l for l in links if l["kind"] == "skill_evolution")
    assert evo["fromCycleId"] == "ouro_0001" and evo["toCycleId"] == "ouro_0003"

    rsi = next(l for l in links if l["kind"] == "backlog_to_rsi")
    assert rsi["fromCycleId"] == "ouro_0001" and rsi["rsiRunIds"] == [77]

    nav = out["nav"]
    assert any(l["kind"] == "regression_rollback" for l in nav["incoming"])
    assert any(l["kind"] == "heal_recovery" for l in nav["outgoing"])


def test_svg_layout_determinism_non_overlap_and_filtering() -> None:
    cycles = [
        _make_cycle("ouro_c1", started_at=1766690000.0, trigger="scheduled", domains_evolved=["coding"], sentinel_score=85.0),
        _make_cycle("ouro_c2", started_at=1766691000.0, trigger="manual", regression_detected=True, rolled_back_domains=["coding"], sentinel_score=70.0),
        _make_cycle("ouro_c3", started_at=1766692000.0, trigger="manual", issues_healed=1, skills_synthesized=["sop-a"], sentinel_score=92.0),
        _make_cycle("ouro_c4", started_at=1766693000.0, trigger="idle", backlog_enqueued=1, sentinel_score=95.0),
    ]
    out = _run_explorer(
        """
        const m1 = buildOuroborosCycleExplorer(input);
        const m2 = buildOuroborosCycleExplorer(input);
        const issuesOnly = buildOuroborosCycleExplorer({ ...input, filter: "issues" });
        const manualOnly = buildOuroborosCycleExplorer({ ...input, triggerFilter: "manual" });
        console.log(JSON.stringify({ m1, m2, issuesOnly, manualOnly }));
        """,
        {
            "overview": {
                "ouroboros": {"recent_cycles": list(reversed(cycles)), "last_cycle": cycles[-1]},
                "immune": {},
                "governor": {},
                "sentinel": {},
                "darwinian": {"recent_rsi_runs": [{"id": 12, "title": "Fix", "status": "merged", "ts": "2025-12-25T20:10:00Z"}]},
            }
        },
    )
    m1 = out["m1"]
    assert m1 == out["m2"], "Layout and causal inference must be deterministic"
    # Deduplicated: 4 unique nodes, ordered oldest -> newest
    assert [n["cycleId"] for n in m1["nodes"]] == ["ouro_c1", "ouro_c2", "ouro_c3", "ouro_c4"]

    # Non-overlapping nodes inside SVG bounds
    nodes = m1["nodes"]
    for i, n in enumerate(nodes):
        assert 0 <= n["x"] and n["x"] + n["width"] <= m1["svgWidth"]
        assert 0 <= n["y"] and n["y"] + n["height"] <= m1["svgHeight"]
        if i > 0:
            assert nodes[i - 1]["x"] + nodes[i - 1]["width"] < n["x"]

    # All SVG link coordinates finite and paths non-empty
    for link in m1["links"]:
        assert link["pathD"]
        assert math.isfinite(link["labelX"]) and math.isfinite(link["labelY"])
        assert 0 <= link["labelX"] <= m1["svgWidth"]
        assert 0 <= link["labelY"] <= m1["svgHeight"]

    # Category & trigger filters
    assert [n["cycleId"] for n in out["issuesOnly"]["nodes"]] == ["ouro_c2"]
    assert [n["cycleId"] for n in out["manualOnly"]["nodes"]] == ["ouro_c2", "ouro_c3"]


def test_ouroboros_explorer_purity_tsx_wiring_and_zero_polling() -> None:
    explorer_src = EXPLORER_TS.read_text(encoding="utf-8")
    workspace_src = OUROBOROS_WORKSPACE_TSX.read_text(encoding="utf-8")

    # Only `import type` allowed in pure explorer module
    import_lines = [line.strip() for line in explorer_src.splitlines() if line.strip().startswith("import ")]
    assert import_lines, "Expected type-only imports in ouroborosCycleExplorer.ts"
    for line in import_lines:
        assert line.startswith("import type "), f"Non-type import forbidden: {line}"

    for forbidden in ("React", "document.", "window.", "fetch(", "setInterval", "setTimeout", "api."):
        assert forbidden not in explorer_src, f"Forbidden token {forbidden!r} in ouroborosCycleExplorer.ts"

    # Zero polling loops / direct fetch in OuroborosWorkspace.tsx
    assert "setInterval" not in workspace_src
    assert not re.search(r"\bfetch\s*\(", workspace_src)

    # Required interactive Cycle Node Explorer wiring
    for snippet in (
        "buildOuroborosCycleExplorer",
        "getCycleLinksForNode",
        "useMemo",
        "s.meetingsCache",
        "s.shadesStatus",
        "s.openCelestiaTab",
        "s.selectShade",
        'aria-label="Ouroboros Cycle Node Explorer"',
        'aria-label="Ouroboros Cycle Causal Lineage Graph"',
        'aria-label="Cycle Node Inspector"',
        "<svg",
        "selectShade(",
        'openCelestiaTab("conclaves",',
    ):
        assert snippet in workspace_src, f"Missing expected wiring {snippet!r} in OuroborosWorkspace.tsx"


def test_web_typecheck_passes() -> None:
    npm_cmd = ["cmd.exe", "/c", "npm", "run", "typecheck"] if sys.platform == "win32" else ["npm", "run", "typecheck"]
    proc = subprocess.run(
        npm_cmd,
        cwd=str(REPO_ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"npm run typecheck failed:\n{proc.stdout}\n{proc.stderr}"
