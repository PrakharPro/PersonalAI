from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from core.rsi.athena.codebase_map import detect_echo_only_templates_in_source, detect_hollow_stub_module
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.synaptogenesis import scan_organ_synaptogenesis

_INSTRUMENT_AND_SENSE_PATHS: tuple[str, ...] = (
    "core/tools/code_graph.py",
    "core/belief_graph.py",
    "core/tools/lab_bench.py",
    "core/tools/venv_introspector.py",
    "plugins/senses/semantic_clipboard.py",
    "plugins/senses/git_velocity_sense.py",
    "plugins/senses/dev_log_tailer.py",
    "plugins/senses/win32_uia_tree.py",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _file_references_any(root: Path, rel_paths: Sequence[str], targets: Sequence[str]) -> bool:
    for rel in rel_paths:
        p = root / rel
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for tok in targets:
            if tok in txt:
                return True
    syn_dir = root / "core" / "synapses"
    if syn_dir.is_dir():
        for p in sorted(syn_dir.glob("*.py")):
            if p.name == "__init__.py":
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if any(Path(r).stem in txt for r in rel_paths) and any(tok in txt for tok in targets):
                return True
    return False


def _find_echo_templates_in_synapses(root: Path, name_token: str) -> list[str]:
    syn_dir = root / "core" / "synapses"
    if not syn_dir.is_dir():
        return []
    hits: list[str] = []
    for p in sorted(syn_dir.glob("*.py")):
        if p.name == "__init__.py" or name_token not in p.stem.lower():
            continue
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for label in detect_echo_only_templates_in_source(src):
            hits.append(f"{p.relative_to(root).as_posix()}:{label}")
    return hits


def _count_substantive_instruments(root: Path) -> list[str]:
    present: list[str] = []
    for rel in _INSTRUMENT_AND_SENSE_PATHS:
        p = root / rel
        if not p.is_file():
            continue
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if detect_hollow_stub_module(src) or detect_echo_only_templates_in_source(src):
            continue
        present.append(rel)
    return present


def _has_substantive_module(root: Path, rel: str) -> bool:
    p = root / rel
    if not p.is_file():
        return False
    try:
        src = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return not detect_hollow_stub_module(src) and not detect_echo_only_templates_in_source(src)


def evaluate_red_queen_gauntlet(
    repo_root: Path,
    *,
    synaptogenesis_report: Mapping[str, Any] | None = None,
    claimed_text: str = "",
) -> dict[str, Any]:
    """Evaluate progressive Tier 1->3 Red-Queen cognitive, anti-stub, and instrument-substrate probes."""
    root = Path(repo_root).resolve()
    syn = (
        dict(synaptogenesis_report)
        if synaptogenesis_report is not None
        else scan_organ_synaptogenesis(root, claimed_text=claimed_text)
    )
    density = float(syn.get("synapse_density_pct") or 0.0)
    active_synapses = int(syn.get("active_synapses_count") or 0)
    total_organs = int(syn.get("total_organs") or 0)
    new_organs = int(syn.get("new_organs_count") or 0)
    avg_organ_degree = round((2.0 * active_synapses) / max(1, total_organs), 2)
    claimed_low = str(claimed_text or "").lower()

    core_dir = root / "core"
    is_synthetic = core_dir.is_dir() and len(list(core_dir.glob("*.py"))) < 10

    # Probe 1: O(N) Average Organ Degree (with legacy synapse_density fallback for synthetic tests)
    p1_tier1 = (avg_organ_degree >= 1.0) or (density >= 15.0)
    p1_tier2 = (avg_organ_degree >= 1.5) or (density >= 30.0)
    p1_tier3 = (avg_organ_degree >= 2.2) or (density >= 50.0)

    # Probe 2: Autonomous tool & mini-app genesis (MUST pass anti-echo check on forged tool templates!)
    p2_wired = _file_references_any(
        root,
        ("core/user_twin.py", "core/steward.py", "core/workflows.py"),
        ("tool_forge", "ToolForge", "miniapps", "MiniAppManager"),
    )
    p2_echo_hits = _find_echo_templates_in_synapses(root, "tool_forge")
    p2_pass = p2_wired and not p2_echo_hits
    if p2_echo_hits:
        p2_detail = f"forged habit tool echoes static constants without real execution ({', '.join(p2_echo_hits[:2])})"
        p2_title = "Upgrade Habit-to-Tool-Forge into Real Executable Synthesis"
        p2_arch = (
            "Replace static dict-echo templates in core/synapses/user_twin_tool_forge_synapse.py with executable "
            "Python templates invoking real ctx.registry READ_ONLY tools or AST/file inspection with input-varying tests."
        )
        p2_files = [
            "core/synapses/user_twin_tool_forge_synapse.py",
            "core/tool_forge.py",
            "tests/test_iq_autonomous_tool_and_miniapp_genesis.py",
        ]
    elif p2_wired:
        p2_detail = "tool_forge/miniapps wired with real non-echo execution"
        p2_title = "IQ Gauntlet: Autonomous Habit-to-Forged-Tool Genesis Bridge"
        p2_arch = "Wire user_twin recurring pattern triggers into executable tool_forge synthesis + pytest."
        p2_files = ["core/user_twin.py", "core/tool_forge.py", "core/synapses/user_twin_tool_forge_synapse.py"]
    else:
        p2_detail = "tool_forge/miniapps still manual-only"
        p2_title = "IQ Gauntlet: Autonomous Habit-to-Forged-Tool Genesis Bridge"
        p2_arch = "Wire user_twin recurring pattern triggers into executable tool_forge synthesis via a lean <=280-LOC synapse + pytest."
        p2_files = ["core/user_twin.py", "core/tool_forge.py", "core/synapses/user_twin_tool_forge_synapse.py"]

    # Probe 3: Sensory-to-prefrontal anticipation loop OR >=2 substantive new instruments/senses
    substantive_instruments = _count_substantive_instruments(root)
    p3_wired = _file_references_any(
        root,
        (
            "plugins/senses/browser_bridge.py",
            "plugins/senses/win32_window.py",
            "plugins/rules/debug_spiral.py",
            "plugins/senses/semantic_clipboard.py",
            "plugins/senses/git_velocity_sense.py",
            "plugins/senses/dev_log_tailer.py",
        ),
        ("foresight", "ForesightEngine", "core.research", "ResearchEngine"),
    )
    p3_pass = p3_wired or len(substantive_instruments) >= 2
    p3_detail = (
        f"sensory anticipation active ({len(substantive_instruments)} new instrument(s)/sense(s))"
        if p3_pass
        else f"browser/window/debug sensors not wired to foresight/research ({len(substantive_instruments)}/2 new instruments)"
    )

    # Probe 4: Set-of-Mark or UIA visual grounding wired to Steward / Computer Use rescue actions
    p4_pass = _file_references_any(
        root,
        ("core/steward.py", "core/computer_use.py"),
        ("vision_som", "SetOfMark", "som_overlay", "win32_uia_tree"),
    )

    # Probe 5: Episodic / temporal recall wired to Voice/Foresight OR REM memory consolidation
    has_mem_consol = _has_substantive_module(root, "core/cognition/memory_consolidation.py")
    p5_wired = _file_references_any(
        root,
        ("core/episodic.py", "core/recall.py"),
        ("core.voice", "VoiceEngine", "core.foresight", "ForesightEngine", "memory_consolidation"),
    )
    p5_pass = p5_wired or has_mem_consol

    probes: list[dict[str, Any]] = [
        {
            "id": "cross_lobe_connectivity",
            "tier": 1 if not p1_tier1 else (2 if not p1_tier2 else 3),
            "passed": p1_tier1,
            "detail": (
                f"avg_organ_degree={avg_organ_degree:.2f} (T1>=1.0, T2>=1.5, T3>=2.2), "
                f"synapse_density={density:.1f}%, new_organs={new_organs}"
            ),
            "files_in_scope": ["core/foresight.py", "core/indexer.py", "core/synapses/foresight_indexer_synapse.py"],
            "challenge_title": "IQ Gauntlet: Cross-Lobe Foresight-to-RAG Pre-Warming Synapse",
            "challenge_arch": "Create a lean synapse module pre-warming predicted RAG chunks via core/indexer.py from core/foresight.py signals.",
        },
        {
            "id": "autonomous_tool_and_miniapp_genesis",
            "tier": 1,
            "passed": p2_pass,
            "detail": p2_detail,
            "files_in_scope": p2_files,
            "challenge_title": p2_title,
            "challenge_arch": p2_arch,
        },
        {
            "id": "sensory_to_prefrontal_anticipation",
            "tier": 1,
            "passed": p3_pass,
            "detail": p3_detail,
            "files_in_scope": ["plugins/senses/browser_bridge.py", "core/research.py", "core/synapses/browser_bridge_research_synapse.py"],
            "challenge_title": "IQ Gauntlet: Browser Tab-Thrashing to Background Research Brief",
            "challenge_arch": "Detect repeated documentation/error tab switches in browser_bridge and emit a lean research brief request via core/research.py.",
        },
        {
            "id": "visual_grounded_rescue_loop",
            "tier": 2,
            "passed": p4_pass,
            "detail": "vision_som/win32_uia_tree connected to steward/computer_use" if p4_pass else "vision_som/UIA not yet wired to steward/computer_use rescue actions",
            "files_in_scope": ["core/vision_som.py", "core/steward.py", "core/synapses/vision_som_steward_synapse.py"],
            "challenge_title": "IQ Gauntlet: Visual Set-of-Mark Grounded Steward Rescue Bridge",
            "challenge_arch": "Connect vision_som element anchors into Steward Ring-1 visual rescue proposals via a lean <=280-LOC bridge module.",
        },
        {
            "id": "episodic_recall_and_voice_presence",
            "tier": 2,
            "passed": p5_pass,
            "detail": "episodic/recall connected to voice/foresight/consolidation" if p5_pass else "episodic open loops not yet wired to voice/foresight or memory_consolidation",
            "files_in_scope": ["core/episodic.py", "core/voice.py", "core/synapses/episodic_voice_synapse.py"],
            "challenge_title": "IQ Gauntlet: Episodic Open-Loop Proactive Voice Callback Bridge",
            "challenge_arch": "Wire episodic open-loop resolution/deadline events into concise voice/bubble callbacks via a lean <=240-LOC bridge module.",
        },
    ]

    # Probe 6: Closed-loop cognition & adaptive test-time compute (real repos or when core/cognition exists)
    if not is_synthetic or (root / "core" / "cognition").is_dir():
        has_escalator = _has_substantive_module(root, "core/cognition/compute_escalator.py")
        has_autopsy = _has_substantive_module(root, "core/cognition/failure_autopsy.py")
        has_falsifier = _has_substantive_module(root, "core/cognition/claim_verifier.py")
        cog_count = int(has_escalator) + int(has_autopsy) + int(has_falsifier)
        p6_pass = cog_count >= 2
        probes.append(
            {
                "id": "closed_loop_cognition_and_compute_escalation",
                "tier": 3,
                "passed": p6_pass,
                "detail": f"active_cognition_engines={cog_count}/3 (escalator={has_escalator}, autopsy={has_autopsy}, falsifier={has_falsifier})",
                "files_in_scope": [
                    "core/router_intel.py",
                    "core/celestia_reasoner.py",
                    "core/cognition/compute_escalator.py",
                ],
                "challenge_title": "Entropy-Gated Test-Time Compute Escalator",
                "challenge_arch": "Create core/cognition/compute_escalator.py with uncertainty-gated gear shifts and VoI flip tracking wired into core/router_intel.py.",
            }
        )

    darwin_bench: dict[str, Any] | None = None
    darwin_failing_blueprints: list[dict[str, Any]] = []
    if not is_synthetic:
        try:
            darwin_bench = run_darwin_bench(root)
        except Exception as exc:
            darwin_bench = {
                "darwin_bench_score": 0.0,
                "passed_count": 0,
                "total_challenges": 0,
                "challenges": [],
                "failing_blueprints": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
        d_score = float(darwin_bench.get("darwin_bench_score") or 0.0)
        d_passed = int(darwin_bench.get("passed_count") or 0)
        d_total = int(darwin_bench.get("total_challenges") or 0)
        l2_score = float(darwin_bench.get("level2_score") or 0.0)
        l2_passed = int(darwin_bench.get("level2_passed") or 0)
        l2_total = int(darwin_bench.get("level2_total") or 0)
        l3_score = float(darwin_bench.get("level3_score") or 0.0)
        l3_passed = int(darwin_bench.get("level3_passed") or 0)
        l3_total = int(darwin_bench.get("level3_total") or 0)
        l4_score = float(darwin_bench.get("level4_score") or 0.0)
        l4_passed = int(darwin_bench.get("level4_passed") or 0)
        l4_total = int(darwin_bench.get("level4_total") or 0)
        l5_score = float(darwin_bench.get("level5_score") or 0.0)
        l6_score = float(darwin_bench.get("level6_score") or 0.0)
        l7_score = float(darwin_bench.get("level7_score") or 0.0)
        l8_score = float(darwin_bench.get("level8_score") or 0.0)
        darwin_failing_blueprints = list(darwin_bench.get("failing_blueprints") or ())
        p7_tier = 1 if d_score < 70.0 else (2 if d_score < 85.0 else 3)
        probes.append(
            {
                "id": "darwin_bench_live_fire",
                "tier": p7_tier,
                "passed": d_score >= 85.0,
                "detail": f"darwin_bench={d_passed}/{d_total} ({d_score:.1f}%, T1>=70%, T2>=85%, T3=100%)",
                "files_in_scope": ["core/rsi/athena/darwin_bench.py", "tests/test_darwin_bench_and_reliability.py"],
                "challenge_title": "Darwin-Bench: Repair Failing Live-Fire Cognitive Organ",
                "challenge_arch": "Fix the failing behavioral organ challenge reported by run_darwin_bench().",
            }
        )
        p8_tier = 1 if l2_score < 40.0 else (2 if l2_score < 80.0 else 3)
        probes.append(
            {
                "id": "darwin_ladder_l2_capabilities",
                "tier": p8_tier,
                "passed": l2_score >= 80.0,
                "detail": f"darwin_l2={l2_passed}/{l2_total} ({l2_score:.1f}%, T1>=40%, T2>=60%, T3>=80%)",
                "files_in_scope": ["core/rsi/athena/darwin_ladder.py", "tests/test_prometheus_epics_and_ladder.py"],
                "challenge_title": "Darwin-Bench L2: Conquer Next Live Integration Capability",
                "challenge_arch": "Implement the highest-priority failing Level-2 challenge reported by run_darwin_ladder().",
            }
        )
        p9_tier = 1 if l3_score < 40.0 else (2 if l3_score < 80.0 else 3)
        probes.append(
            {
                "id": "darwin_crucible_l3_adversarial",
                "tier": p9_tier,
                "passed": l3_score >= 80.0,
                "detail": f"darwin_l3={l3_passed}/{l3_total} ({l3_score:.1f}%, T1>=40%, T2>=60%, T3>=80%)",
                "files_in_scope": ["core/rsi/athena/darwin_crucible.py", "tests/test_darwin_crucible_l3.py"],
                "challenge_title": "Darwin-Bench L3: Conquer Adversarial Real-Cognition Crucible",
                "challenge_arch": "Implement the highest-priority failing Level-3 challenge reported by run_darwin_crucible().",
            }
        )
        probes.append(
            {
                "id": "darwin_singularity_l4_apex",
                "tier": 4,
                "passed": l4_score >= 80.0,
                "detail": f"darwin_l4={l4_passed}/{l4_total} ({l4_score:.1f}%, T4>=80%)",
                "files_in_scope": ["core/rsi/athena/darwin_singularity.py", "tests/test_darwin_singularity_l4.py"],
                "challenge_title": "Darwin-Bench L4: Conquer Singularity Apex Crucible",
                "challenge_arch": "Implement the highest-priority failing Level-4 challenge reported by run_darwin_singularity().",
            }
        )

        for lvl_t, pid, sc, p_cnt, t_cnt, mod_f, test_f in (
            (5, "darwin_l5_mcts", l5_score, int(darwin_bench.get("level5_passed") or 0), int(darwin_bench.get("level5_total") or 0), "core/rsi/athena/darwin_l5_mcts.py", "tests/test_darwin_l5_to_l8_endgame.py"),
            (6, "darwin_l6_alpha_evolve", l6_score, int(darwin_bench.get("level6_passed") or 0), int(darwin_bench.get("level6_total") or 0), "core/rsi/athena/darwin_l6_alpha_evolve.py", "tests/test_darwin_l5_to_l8_endgame.py"),
            (7, "darwin_l7_godel_mdl", l7_score, int(darwin_bench.get("level7_passed") or 0), int(darwin_bench.get("level7_total") or 0), "core/rsi/athena/darwin_l7_godel_mdl.py", "tests/test_darwin_l5_to_l8_endgame.py"),
            (8, "darwin_l8_nemesis", l8_score, int(darwin_bench.get("level8_passed") or 0), int(darwin_bench.get("level8_total") or 0), "core/rsi/athena/darwin_l8_nemesis.py", "tests/test_darwin_l5_to_l8_endgame.py"),
        ):
            probes.append({"id": pid, "tier": lvl_t, "passed": sc >= 80.0, "detail": f"darwin_l{lvl_t}={p_cnt}/{t_cnt} ({sc:.1f}%, T{lvl_t}>=80%)", "files_in_scope": [mod_f, test_f], "challenge_title": f"Darwin-Bench L{lvl_t}: Conquer Tier-{lvl_t} Frontier", "challenge_arch": f"Pass all Level-{lvl_t} exams in {mod_f}."})

    _gated_ids = {"darwin_singularity_l4_apex", "darwin_l5_mcts", "darwin_l6_alpha_evolve", "darwin_l7_godel_mdl", "darwin_l8_nemesis"}
    passed_count = sum(1 for p in probes if p["passed"])
    base_probes = [p for p in probes if p["id"] not in _gated_ids]
    p_map = {p["id"]: bool(p["passed"]) for p in probes}
    if passed_count < 3:
        unlocked_tier = 1
    elif not all(p["passed"] for p in base_probes):
        unlocked_tier = 2
    else:
        unlocked_tier = 3
        for t_num, t_id in ((4, "darwin_singularity_l4_apex"), (5, "darwin_l5_mcts"), (6, "darwin_l6_alpha_evolve"), (7, "darwin_l7_godel_mdl"), (8, "darwin_l8_nemesis")):
            if t_id in p_map and p_map[t_id]:
                unlocked_tier = t_num
            else:
                break

    if not is_synthetic and darwin_bench is not None:
        combined_score = float(darwin_bench.get("combined_score") or darwin_bench.get("darwin_bench_score") or 0.0)
        gauntlet_score = round(
            min(
                100.0,
                (passed_count / len(probes)) * 60.0
                + (combined_score * 0.25)
                + min(15.0, avg_organ_degree * 7.5 + min(5.0, new_organs * 0.5)),
            ),
            1,
        )
    else:
        organ_bonus = min(10.0, new_organs * 1.5)
        gauntlet_score = round(
            min(100.0, (passed_count / len(probes)) * 70.0 + min(20.0, density * 0.5) + organ_bonus),
            1,
        )

    frontier_challenges: list[dict[str, Any]] = []
    for bp in darwin_failing_blueprints:
        pid = str(bp.get("probe_id") or "")
        ttl = str(bp.get("title") or "")
        if pid.lower() in claimed_low or ttl.lower() in claimed_low:
            continue
        frontier_challenges.append(bp)
    for p in probes:
        if p["id"] in (
            "darwin_bench_live_fire",
            "darwin_ladder_l2_capabilities",
            "darwin_crucible_l3_adversarial",
            "darwin_singularity_l4_apex",
            "darwin_l5_mcts",
            "darwin_l6_alpha_evolve",
            "darwin_l7_godel_mdl",
            "darwin_l8_nemesis",
        ):
            continue
        if p["passed"] and not (p["id"] == "cross_lobe_connectivity" and not p1_tier3):
            continue
        if p["id"] in claimed_low or str(p["challenge_title"]).lower() in claimed_low:
            continue
        existing_srcs = [f for f in p["files_in_scope"] if (root / f).is_file()]
        if not existing_srcs:
            continue
        frontier_challenges.append(
            {
                "probe_id": p["id"],
                "tier": p["tier"],
                "title": p["challenge_title"],
                "detail": p["detail"],
                "proposed_architecture": p["challenge_arch"],
                "files_in_scope": (
                    p["files_in_scope"]
                    if any(f.startswith("tests/") for f in p["files_in_scope"])
                    else [*p["files_in_scope"], f"tests/test_iq_{p['id']}.py"]
                ),
                "entry_point_wiring": f"Invoke the live runtime hook inside {existing_srcs[0]} with non-echo real computation.",
            }
        )

    return {
        "gauntlet_score": gauntlet_score,
        "unlocked_tier": unlocked_tier,
        "passed_count": passed_count,
        "total_probes": len(probes),
        "avg_organ_degree": avg_organ_degree,
        "synapse_density_pct": density,
        "active_synapses_count": active_synapses,
        "total_organs": total_organs,
        "new_organs_count": new_organs,
        "darwin_bench_score": float(darwin_bench.get("darwin_bench_score") or 0.0) if darwin_bench is not None else None,
        "darwin_passed": int(darwin_bench.get("passed_count") or 0) if darwin_bench is not None else 0,
        "darwin_total": int(darwin_bench.get("total_challenges") or 0) if darwin_bench is not None else 0,
        "darwin_l2_score": float(darwin_bench.get("level2_score") or 0.0) if darwin_bench is not None else None,
        "darwin_l2_passed": int(darwin_bench.get("level2_passed") or 0) if darwin_bench is not None else 0,
        "darwin_l2_total": int(darwin_bench.get("level2_total") or 0) if darwin_bench is not None else 0,
        "darwin_l3_score": float(darwin_bench.get("level3_score") or 0.0) if darwin_bench is not None else None,
        "darwin_l3_passed": int(darwin_bench.get("level3_passed") or 0) if darwin_bench is not None else 0,
        "darwin_l3_total": int(darwin_bench.get("level3_total") or 0) if darwin_bench is not None else 0,
        "darwin_l4_score": float(darwin_bench.get("level4_score") or 0.0) if darwin_bench is not None else None,
        "darwin_l4_passed": int(darwin_bench.get("level4_passed") or 0) if darwin_bench is not None else 0,
        "darwin_l4_total": int(darwin_bench.get("level4_total") or 0) if darwin_bench is not None else 0,
        "active_frontier_level": int(darwin_bench.get("active_frontier_level") or 4) if darwin_bench is not None else 1,
        **{
            f"darwin_l{n}_{suf}": (float(darwin_bench.get(f"level{n}_score") or 0.0) if suf == "score" else int(darwin_bench.get(f"level{n}_{suf}") or 0))
            if darwin_bench is not None else (None if suf == "score" else 0)
            for n in (5, 6, 7, 8) for suf in ("score", "passed", "total")
        },
        "darwin_failing_blueprints": darwin_failing_blueprints,
        "darwin_bench": darwin_bench,
        "probe_results": [
            {"id": p["id"], "tier": p["tier"], "passed": bool(p["passed"]), "detail": p["detail"]}
            for p in probes
        ],
        "frontier_challenges": frontier_challenges[:6],
    }


def append_fitness_snapshot(history_path: Path, snapshot: Mapping[str, Any]) -> None:
    """Append a timestamped evolution fitness record to JSONL."""
    target = Path(history_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": _utc_now_iso(),
        "gauntlet_score": float(snapshot.get("gauntlet_score") or 0.0),
        "avg_organ_degree": float(snapshot.get("avg_organ_degree") or 0.0),
        "synapse_density_pct": float(snapshot.get("synapse_density_pct") or 0.0),
        "darwin_bench_score": snapshot.get("darwin_bench_score"),
        "darwin_passed": int(snapshot.get("darwin_passed") or 0),
        "darwin_total": int(snapshot.get("darwin_total") or 0),
        "darwin_l2_score": snapshot.get("darwin_l2_score"),
        "darwin_l2_passed": int(snapshot.get("darwin_l2_passed") or 0),
        "darwin_l2_total": int(snapshot.get("darwin_l2_total") or 0),
        "darwin_l3_score": snapshot.get("darwin_l3_score"),
        "darwin_l3_passed": int(snapshot.get("darwin_l3_passed") or 0),
        "darwin_l3_total": int(snapshot.get("darwin_l3_total") or 0),
        "darwin_l4_score": snapshot.get("darwin_l4_score"),
        "darwin_l4_passed": int(snapshot.get("darwin_l4_passed") or 0),
        "darwin_l4_total": int(snapshot.get("darwin_l4_total") or 0),
        "active_frontier_level": int(snapshot.get("active_frontier_level") or 1),
        **{f"darwin_l{n}_{suf}": snapshot.get(f"darwin_l{n}_{suf}") if suf == "score" else int(snapshot.get(f"darwin_l{n}_{suf}") or 0) for n in (5, 6, 7, 8) for suf in ("score", "passed", "total")},
        "unlocked_tier": int(snapshot.get("unlocked_tier") or 1),
        "passed_count": int(snapshot.get("passed_count") or 0),
        "total_probes": int(snapshot.get("total_probes") or 0),
        "active_synapses_count": int(snapshot.get("active_synapses_count") or 0),
        "total_organs": int(snapshot.get("total_organs") or 0),
        "merged_run_id": snapshot.get("merged_run_id"),
        "title": str(snapshot.get("title") or "")[:140],
    }
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
