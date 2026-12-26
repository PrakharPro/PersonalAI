from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from core.rsi.athena.synaptogenesis import scan_organ_synaptogenesis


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


def evaluate_red_queen_gauntlet(
    repo_root: Path,
    *,
    synaptogenesis_report: Mapping[str, Any] | None = None,
    claimed_text: str = "",
) -> dict[str, Any]:
    """Evaluate progressive Tier 1->3 Red-Queen capability & organ-integration probes."""
    root = Path(repo_root).resolve()
    syn = (
        dict(synaptogenesis_report)
        if synaptogenesis_report is not None
        else scan_organ_synaptogenesis(root, claimed_text=claimed_text)
    )
    density = float(syn.get("synapse_density_pct") or 0.0)
    claimed_low = str(claimed_text or "").lower()

    # Probe 1: Cross-lobe connectivity density (escalates Tier 1: 15% -> Tier 2: 30% -> Tier 3: 50%)
    p1_tier1 = density >= 15.0
    p1_tier2 = density >= 30.0
    p1_tier3 = density >= 50.0

    # Probe 2: Autonomous tool & mini-app genesis wired to proactive triggers
    p2_pass = _file_references_any(
        root,
        ("core/user_twin.py", "core/steward.py", "core/workflows.py"),
        ("tool_forge", "ToolForge", "miniapps", "MiniAppManager"),
    )

    # Probe 3: Sensory-to-prefrontal anticipation loop
    p3_pass = _file_references_any(
        root,
        ("plugins/senses/browser_bridge.py", "plugins/senses/win32_window.py", "plugins/rules/debug_spiral.py"),
        ("foresight", "ForesightEngine", "core.research", "ResearchEngine"),
    )

    # Probe 4: Set-of-Mark visual grounding wired to Steward / Computer Use rescue actions
    p4_pass = _file_references_any(
        root,
        ("core/steward.py", "core/computer_use.py"),
        ("vision_som", "SetOfMark", "som_overlay"),
    )

    # Probe 5: Episodic / temporal recall wired to Voice or Foresight proactive callbacks
    p5_pass = _file_references_any(
        root,
        ("core/episodic.py", "core/recall.py"),
        ("core.voice", "VoiceEngine", "core.foresight", "ForesightEngine"),
    )

    probes: list[dict[str, Any]] = [
        {
            "id": "cross_lobe_connectivity",
            "tier": 1 if not p1_tier1 else (2 if not p1_tier2 else 3),
            "passed": p1_tier1,
            "detail": f"synapse_density={density:.1f}% (T1>=15%, T2>=30%, T3>=50%)",
            "files_in_scope": ["core/foresight.py", "core/indexer.py", "core/synapses/foresight_indexer_synapse.py"],
            "challenge_title": "IQ Gauntlet: Cross-Lobe Foresight-to-RAG Pre-Warming Synapse",
            "challenge_arch": "Create a lean synapse module pre-warming predicted RAG chunks via core/indexer.py from core/foresight.py signals.",
        },
        {
            "id": "autonomous_tool_and_miniapp_genesis",
            "tier": 1,
            "passed": p2_pass,
            "detail": "tool_forge/miniapps wired into user_twin/steward/workflows" if p2_pass else "tool_forge/miniapps still manual-only",
            "files_in_scope": ["core/user_twin.py", "core/tool_forge.py", "core/synapses/user_twin_tool_forge_synapse.py"],
            "challenge_title": "IQ Gauntlet: Autonomous Habit-to-Forged-Tool Genesis Bridge",
            "challenge_arch": "Wire user_twin recurring pattern triggers into tool_forge draft generation via a lean <=280-LOC synapse module + pytest.",
        },
        {
            "id": "sensory_to_prefrontal_anticipation",
            "tier": 1,
            "passed": p3_pass,
            "detail": "sensory modules feed foresight/research" if p3_pass else "browser/window/debug sensors not wired to foresight/research",
            "files_in_scope": ["plugins/senses/browser_bridge.py", "core/research.py", "core/synapses/browser_bridge_research_synapse.py"],
            "challenge_title": "IQ Gauntlet: Browser Tab-Thrashing to Background Research Brief",
            "challenge_arch": "Detect repeated documentation/error tab switches in browser_bridge and emit a lean research brief request via core/research.py.",
        },
        {
            "id": "visual_grounded_rescue_loop",
            "tier": 2,
            "passed": p4_pass,
            "detail": "vision_som connected to steward/computer_use" if p4_pass else "vision_som not yet wired to steward/computer_use rescue actions",
            "files_in_scope": ["core/vision_som.py", "core/steward.py", "core/synapses/vision_som_steward_synapse.py"],
            "challenge_title": "IQ Gauntlet: Visual Set-of-Mark Grounded Steward Rescue Bridge",
            "challenge_arch": "Connect vision_som element anchors into Steward Ring-1 visual rescue proposals via a lean <=280-LOC bridge module.",
        },
        {
            "id": "episodic_recall_and_voice_presence",
            "tier": 2,
            "passed": p5_pass,
            "detail": "episodic/recall connected to voice/foresight" if p5_pass else "episodic open loops not yet wired to voice/foresight callbacks",
            "files_in_scope": ["core/episodic.py", "core/voice.py", "core/synapses/episodic_voice_synapse.py"],
            "challenge_title": "IQ Gauntlet: Episodic Open-Loop Proactive Voice Callback Bridge",
            "challenge_arch": "Wire episodic open-loop resolution/deadline events into concise voice/bubble callbacks via a lean <=240-LOC bridge module.",
        },
    ]

    passed_count = sum(1 for p in probes if p["passed"])
    if passed_count < 3:
        unlocked_tier = 1
    elif passed_count < 5:
        unlocked_tier = 2
    else:
        unlocked_tier = 3

    gauntlet_score = round(min(100.0, (passed_count / len(probes)) * 70.0 + min(30.0, density * 0.6)), 1)

    frontier_challenges: list[dict[str, Any]] = []
    for p in probes:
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
                "files_in_scope": [*p["files_in_scope"], f"tests/test_iq_{p['id']}.py"],
                "entry_point_wiring": f"Invoke the bridge inside {existing_srcs[0]}'s live runtime path.",
            }
        )

    return {
        "gauntlet_score": gauntlet_score,
        "unlocked_tier": unlocked_tier,
        "passed_count": passed_count,
        "total_probes": len(probes),
        "synapse_density_pct": density,
        "active_synapses_count": int(syn.get("active_synapses_count") or 0),
        "total_organs": int(syn.get("total_organs") or 0),
        "probe_results": [
            {"id": p["id"], "tier": p["tier"], "passed": bool(p["passed"]), "detail": p["detail"]}
            for p in probes
        ],
        "frontier_challenges": frontier_challenges[:5],
    }


def append_fitness_snapshot(history_path: Path, snapshot: Mapping[str, Any]) -> None:
    """Append a timestamped evolution fitness record to JSONL."""
    target = Path(history_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": _utc_now_iso(),
        "gauntlet_score": float(snapshot.get("gauntlet_score") or 0.0),
        "synapse_density_pct": float(snapshot.get("synapse_density_pct") or 0.0),
        "unlocked_tier": int(snapshot.get("unlocked_tier") or 1),
        "active_synapses_count": int(snapshot.get("active_synapses_count") or 0),
        "total_organs": int(snapshot.get("total_organs") or 0),
        "merged_run_id": snapshot.get("merged_run_id"),
        "title": str(snapshot.get("title") or "")[:140],
    }
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
