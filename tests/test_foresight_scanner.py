from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from core.bus import Event, EventBus
from core.celestia_autonomy import CelestiaBlackboard
from core.foresight import ForesightEngine, get_upgrade_candidates
from core.foresight_scanner import (
    HorizonScanner,
    extract_diff_paths,
    run_cli,
    scopes_overlap,
)
from core.memory import MemoryStore
from core.rsi.analyzer import RSIProposal, validate_proposal_safety
from core.rsi.capability_scorecard import evaluate_proposal_impact

REQUIRED_CANDIDATE_KEYS: frozenset[str] = frozenset(
    {
        "slug",
        "domain",
        "priority",
        "title",
        "problem_statement",
        "user_value",
        "proposed_architecture",
        "files_in_scope",
        "acceptance_criteria",
    }
)


def _sample_architect_context() -> dict[str, Any]:
    """Realistic fixture modeled on `GrandArchitectProducer._build_architect_context()`."""
    return {
        "architect_shade": "Logos (reason)",
        "scope_mode": "celestia_first",
        "recent_merged_runs": [
            {
                "id": 101,
                "slug": "shade-voice-coherence",
                "title": "Sharpen Shade Voice Coherence",
                "diff_stat": (
                    " core/shades.py | 48 +++++++++++++++++++---\n"
                    " tests/test_shade_voice.py | 30 ++++++++++++++\n"
                    " 2 files changed, 78 insertions(+), 3 deletions(-)"
                ),
            },
            {
                "id": 102,
                "slug": "token-compressor-v2",
                "title": "Upgrade Token Compressor Caching",
                "diff_stat": (
                    "core/token_optimizer.py | 22 ++++++++-- "
                    "tests/test_token_v2.py | 14 +++++++ "
                    "2 files changed, 36 insertions(+), 2 deletions(-)"
                ),
            },
        ],
        "existing_pile": [
            {
                "id": 12,
                "status": "open",
                "priority": 9,
                "title": "Add Prompt Evolver Champion Rollback Controls",
                "files": ["core/prompt_evolver.py", "tests/test_prompt_rollback.py"],
            },
            {
                "id": 13,
                "status": "in_progress",
                "priority": 8,
                "title": "Harden Mission Finding Persistence",
                "suggested_files": ["core/missions.py"],
                "evidence": {
                    "blueprint": {
                        "slug": "mission-persistence",
                        "files_in_scope": ["core/missions.py", "tests/test_mission_persist.py"],
                    }
                },
            },
        ],
        "blackboard_open_items": [
            "[bb_a1b2c3d4] (warning/high) Recurring parliament bill conflict across active statutes",
            {
                "id": "bb_deadbeef",
                "kind": "directive",
                "priority": "critical",
                "title": "Cluster recurring runtime tool failures in immune system",
                "body": "Multiple tool timeouts occurred during automated sweeps.",
                "status": "open",
                "target_shade_id": "death",
            },
            {
                "id": "bb_resolved1",
                "kind": "finding",
                "priority": "critical",
                "title": "Already resolved governance note",
                "status": "resolved",
            },
        ],
        "capability_scorecard": {
            "capability_score": 58,
            "rag_chunks": 0,
            "rag_files": 0,
            "user_twin_rules": 0,
            "user_twin_survival_rate": 0.72,
            "steward_handled_count": 1,
            "turns_routed": 20,
            "tokens_saved_total": 0,
            "tool_failures_7d": 5,
            "bottlenecks": [
                "User Twin has 0 learned behavioral rules — personalize from recall/chat/steward feedback",
                "Self-RAG knowledge index has 0 chunks",
                "5 runtime tool failure(s) logged in last 7 days",
            ],
        },
        "arena_vulnerable_targets": [
            {
                "target": "core/celestia_arena.py",
                "verdict": "VULNERABLE",
                "vulnerabilities": ["Unranked repeat probe verdicts miss recurring regressions"],
            }
        ],
    }


def _assert_pairwise_disjoint(candidates: list[dict[str, Any]]) -> None:
    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            assert not scopes_overlap(
                candidates[i]["files_in_scope"],
                candidates[j]["files_in_scope"],
            ), f"Overlap between {candidates[i]['slug']} and {candidates[j]['slug']}"


def test_scanner_ingests_context_and_emits_valid_blueprints() -> None:
    ctx = _sample_architect_context()
    scanner = HorizonScanner()
    report = scanner.scan_report(ctx, limit=5)
    candidates = [c.to_dict() for c in report.candidates]

    assert len(candidates) == 5
    assert report.signals_analyzed["recent_merged_runs"] == 2
    assert report.signals_analyzed["existing_pile"] == 2
    assert report.signals_analyzed["blackboard_open_items"] == 3
    assert report.signals_analyzed["scorecard_bottlenecks"] == 3

    for cand in candidates:
        assert REQUIRED_CANDIDATE_KEYS.issubset(cand.keys())
        assert cand["domain"] in ("celestia", "kiri_core")
        assert 1 <= int(cand["priority"]) <= 10
        assert isinstance(cand["files_in_scope"], list) and len(cand["files_in_scope"]) >= 1
        assert isinstance(cand["acceptance_criteria"], list) and len(cand["acceptance_criteria"]) >= 1

        prop = RSIProposal.from_mapping(cand)
        safe_ok, safe_reason = validate_proposal_safety(prop)
        assert safe_ok is True, f"Safety rejected {cand['slug']}: {safe_reason}"
        impact = evaluate_proposal_impact(prop, has_telemetry_evidence=True)
        assert impact["accepted"] is True, f"Impact rejected {cand['slug']}: {impact}"

    _assert_pairwise_disjoint(candidates)

    # Also verify `existing_pile_do_not_duplicate` alias matches GrandArchitectProducer output
    ctx_alias = {
        "recent_merged_runs": ctx["recent_merged_runs"],
        "existing_pile_do_not_duplicate": ctx["existing_pile"],
        "blackboard_open_items": ctx["blackboard_open_items"],
        "capability_scorecard": ctx["capability_scorecard"],
    }
    alias_cands = scanner.scan(ctx_alias, limit=5)
    assert alias_cands
    for cand in alias_cands:
        assert not scopes_overlap(cand["files_in_scope"], ["core/prompt_evolver.py", "core/missions.py"])
        assert not scopes_overlap(cand["files_in_scope"], ["core/shades.py", "core/token_optimizer.py"])


def test_scanner_rejects_overlap_with_existing_pile_and_recent_merged_diffs() -> None:
    diff_text = (
        "diff --git a/core/celestia_reasoner.py b/core/celestia_reasoner.py\n"
        "--- a/core/celestia_reasoner.py\n"
        "+++ b/core/celestia_reasoner.py\n"
        "core/{old_council.py => council.py} | 10 +++--\n"
        "Untracked new files (1): core/ledger_audit.py\n"
    )
    parsed = extract_diff_paths(diff_text)
    assert "core/celestia_reasoner.py" in parsed
    assert "core/old_council.py" in parsed
    assert "core/council.py" in parsed
    assert "core/ledger_audit.py" in parsed

    recent_merged = [
        {
            "id": 200,
            "slug": "merged-shades-and-council",
            "title": "Merged Shades and Council",
            "diff_stat": diff_text,
            "changed_files": ["core/shades.py"],
        }
    ]
    existing_pile = [
        {
            "id": 50,
            "title": "Pending Governor Work",
            "files": ["core\\governor.py"],
        },
        {
            "id": 51,
            "title": "Celestia UI Bundle",
            "suggested_files": ["web/src/components/celestia/"],
        },
        {
            "id": 52,
            "title": "Blueprint Nested Scope",
            "evidence": {
                "blueprint": {
                    "slug": "blueprint-sentinel",
                    "files_in_scope": ["core/sentinel.py", "tests/test_sentinel_bp.py"],
                }
            },
        },
    ]

    extra = [
        {
            "slug": "overlaps-pile-backslash",
            "title": "Add Governor Runway Dashboard Feature",
            "problem_statement": "Need governor runway metrics.",
            "files_in_scope": ["core/governor.py", "tests/test_gov_x.py"],
        },
        {
            "slug": "overlaps-pile-dir-prefix",
            "title": "Add Celestia Cockpit Panel Capability",
            "problem_statement": "Missing cockpit panel metric view.",
            "files_in_scope": ["web/src/components/celestia/Panel.tsx"],
        },
        {
            "slug": "overlaps-pile-nested-bp",
            "title": "Add Sentinel Capability Health Probe",
            "problem_statement": "Need drift benchmark.",
            "files_in_scope": ["core/sentinel.py"],
        },
        {
            "slug": "overlaps-merged-diff",
            "title": "Add Reasoner Caching Capability",
            "problem_statement": "Need caching for reasoning.",
            "files_in_scope": ["core/celestia_reasoner.py"],
        },
        {
            "slug": "overlaps-merged-rename",
            "title": "Add Council Dissent Capability",
            "problem_statement": "Track council dissent.",
            "files_in_scope": ["core/council.py"],
        },
        {
            "slug": "overlaps-merged-untracked",
            "title": "Add Ledger Audit Feature",
            "problem_statement": "Need ledger anomaly summary.",
            "files_in_scope": ["core/ledger_audit.py"],
        },
        {
            "slug": "duplicates-pile-title",
            "title": "Pending Governor Work",
            "problem_statement": "Exact duplicate title.",
            "files_in_scope": ["core/planner.py", "tests/test_dup_title.py"],
        },
        {
            "slug": "touches-root-of-trust",
            "title": "Modify Launcher Feature",
            "problem_statement": "Attempt touching immutable Root-of-Trust.",
            "files_in_scope": ["launcher.py"],
        },
        {
            "slug": "touches-fuse",
            "title": "Modify Fuse Feature",
            "problem_statement": "Attempt touching catastrophic_fuse.py.",
            "files_in_scope": ["core/tools/catastrophic_fuse.py"],
        },
        {
            "slug": "touches-env",
            "title": "Read Secrets Feature",
            "problem_statement": "Attempt touching .env.",
            "files_in_scope": [".env"],
        },
        {
            "slug": "touches-overlay",
            "title": "Overlay Tweak Feature",
            "problem_statement": "Attempt touching ui/overlay.py.",
            "files_in_scope": ["ui/overlay.py"],
        },
        {
            "slug": "janitor-sweep",
            "title": "Harden input validation and add isinstance guards",
            "problem_statement": "Add missing None guards and unused import cleanup.",
            "user_value": "Cleaner types.",
            "proposed_architecture": "Add isinstance checks.",
            "files_in_scope": ["core/recall.py"],
        },
        {
            "slug": "clean-unique-capability",
            "title": "Add Recall Context Window Capability",
            "problem_statement": "Improves retrieval speed and token efficiency.",
            "user_value": "Faster recall with lower latency.",
            "proposed_architecture": "Add compact context window selector in core/recall.py.",
            "files_in_scope": ["core/recall.py", "tests/test_clean_recall_cap.py"],
            "priority": 10,
        },
    ]

    scanner = HorizonScanner()
    accepted, rejected = scanner.filter_candidates(
        extra,
        recent_merged_runs=recent_merged,
        existing_pile=existing_pile,
        limit=5,
    )
    accepted_slugs = [a["slug"] for a in accepted]
    assert accepted_slugs == ["clean-unique-capability"]

    rej_reasons = {r["slug"]: r["reason"] for r in rejected}
    assert rej_reasons["overlaps-pile-backslash"] == "overlaps_existing_pile"
    assert rej_reasons["overlaps-pile-dir-prefix"] == "overlaps_existing_pile"
    assert rej_reasons["overlaps-pile-nested-bp"] == "overlaps_existing_pile"
    assert rej_reasons["overlaps-merged-diff"] == "overlaps_recent_merged_run"
    assert rej_reasons["overlaps-merged-rename"] == "overlaps_recent_merged_run"
    assert rej_reasons["overlaps-merged-untracked"] == "overlaps_recent_merged_run"
    assert rej_reasons["duplicates-pile-title"] == "duplicates_existing_pile"
    assert rej_reasons["touches-root-of-trust"].startswith("unsafe_path:")
    assert rej_reasons["touches-fuse"].startswith("unsafe_path:")
    assert rej_reasons["touches-env"].startswith("unsafe_path:")
    assert rej_reasons["touches-overlay"].startswith("unsafe_path:")
    assert rej_reasons["janitor-sweep"].startswith("janitor_rejected:")


def test_scanner_produces_disjoint_file_scopes_and_stacks_on_merged_runs() -> None:
    scanner = HorizonScanner()
    ctx = {
        "recent_merged_runs": [
            {
                "id": 77,
                "slug": "shade-core-v2",
                "title": "Upgrade Shade Core State",
                "diff_stat": "core/shades.py | 40 ++++++++++++++++++++",
            }
        ],
        "existing_pile": [],
        "blackboard_open_items": [],
        "capability_scorecard": {},
    }

    report = scanner.scan_report(ctx, scope_mode="celestia_only", limit=6)
    cands = [c.to_dict() for c in report.candidates]
    assert len(cands) == 6
    _assert_pairwise_disjoint(cands)

    # All emitted candidates strictly in celestia domain, and core/shades.py is excluded
    for c in cands:
        assert c["domain"] == "celestia"
        assert not scopes_overlap(c["files_in_scope"], ["core/shades.py"])

    # Downstream modules of core/shades.py (shade_conclave / celestia_parliament) must stack on it
    stacked = [
        c
        for c in cands
        if any(s.startswith("stack:shade-core-v2") for s in c["source_signals"])
    ]
    assert len(stacked) >= 1
    assert any("shade-core-v2" in c["problem_statement"] for c in stacked)


def test_scanner_maps_blackboard_and_scorecard_bottlenecks() -> None:
    scanner = HorizonScanner()
    ctx = {
        "recent_merged_runs": [],
        "existing_pile": [],
        "blackboard_open_items": [
            "[bb_1] (directive/critical) Parliament bill conflict detected in governance votes",
        ],
        "capability_scorecard": {
            "capability_score": 52,
            "rag_chunks": 0,
            "user_twin_rules": 0,
            "user_twin_survival_rate": 0.65,
            "steward_handled_count": 0,
            "tool_failures_7d": 6,
            "bottlenecks": [
                "User Twin has 0 learned behavioral rules",
                "Self-RAG knowledge index has 0 chunks",
                "6 runtime tool failure(s) logged in last 7 days",
            ],
        },
    }

    cands = scanner.scan(ctx, scope_mode="balanced", limit=5)
    assert len(cands) == 5
    _assert_pairwise_disjoint(cands)

    touched_files = {f for c in cands for f in c["files_in_scope"]}
    assert "core/immune_system.py" in touched_files
    assert "core/user_twin.py" in touched_files
    assert "core/indexer.py" in touched_files
    assert "core/celestia_parliament.py" in touched_files


async def test_foresight_get_upgrade_candidates_hook_and_live_sources(tmp_path: Path) -> None:
    ctx = _sample_architect_context()

    # 1. Module-level helper without opening SQLite
    mod_cands = get_upgrade_candidates(ctx, limit=4)
    assert len(mod_cands) == 4
    _assert_pairwise_disjoint(mod_cands)

    # 2. ForesightEngine method emits EventBus event
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[Event] = []
    bus.subscribe("foresight.horizon.*", lambda ev: events.append(ev))
    engine = ForesightEngine(tmp_path / "foresight.db", bus=bus)
    try:
        eng_cands = engine.get_upgrade_candidates(ctx, limit=4)
        await bus.drain()
        assert len(eng_cands) == 4
        _assert_pairwise_disjoint(eng_cands)
        assert any(ev.topic == "foresight.horizon.scanned" for ev in events)
        assert events[-1].payload["count"] == 4
    finally:
        engine.close()
        await bus.shutdown()

    # 3. Live source collection using temp MemoryStore + CelestiaBlackboard
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        run_row = mem.create_rsi_run(
            slug="live-merged-shades",
            title="Live Merged Shades Upgrade",
            trigger_source="self_diagnosis",
            proposal={"slug": "live-merged-shades", "files_in_scope": ["core/shades.py"]},
            status="merged",
        )
        mem.update_rsi_run(run_row["id"], diff_stat="core/shades.py | 12 ++++++")
        mem.upsert_rsi_backlog_item(
            fingerprint="fp_live_pilot",
            title="Existing Arena Item",
            problem_statement="Already queued.",
            source="grand_architect",
            priority=9,
            suggested_files=["core/celestia_arena.py"],
        )
        bb = CelestiaBlackboard(tmp_path / "celestia_blackboard.json")
        bb.post(
            "reason",
            "Track parliament statutory conflicts",
            "Need pre-vote conflict detection.",
            kind="directive",
            priority="high",
            target_shade_id="reason",
        )

        scanner = HorizonScanner()
        live_cands = scanner.scan_from_sources(
            memory=mem,
            blackboard=bb,
            data_dir=tmp_path,
            limit=4,
        )
        assert len(live_cands) == 4
        _assert_pairwise_disjoint(live_cands)
        for c in live_cands:
            assert not scopes_overlap(c["files_in_scope"], ["core/shades.py", "core/celestia_arena.py"])
    finally:
        mem.close()

    # 4. Read-only data_dir scan must NEVER create memory.db when missing
    empty_dir = tmp_path / "empty_data"
    empty_dir.mkdir()
    ro_cands = HorizonScanner().scan_from_sources(data_dir=empty_dir, limit=3)
    assert len(ro_cands) == 3
    assert not (empty_dir / "memory.db").exists()


def test_cli_celestia_foresight_scan_outputs_json_list(tmp_path: Path) -> None:
    ctx = _sample_architect_context()
    ctx_file = tmp_path / "context.json"
    ctx_file.write_text(json.dumps(ctx), encoding="utf-8")

    # In-process CLI invocations (all supported argv prefixes)
    for argv in (
        ["celestia", "foresight", "--scan", "--context", str(ctx_file), "--limit", "4"],
        ["foresight", "--scan", "--context", str(ctx_file), "--limit", "4"],
    ):
        out = io.StringIO()
        err = io.StringIO()
        rc = run_cli(argv, stdout=out, stderr=err)
        assert rc == 0, f"CLI failed for {argv}: {err.getvalue()}"
        payload = json.loads(out.getvalue())
        assert isinstance(payload, list)
        assert len(payload) == 4
        _assert_pairwise_disjoint(payload)
        for cand in payload:
            assert REQUIRED_CANDIDATE_KEYS.issubset(cand.keys())
            assert not scopes_overlap(cand["files_in_scope"], ["core/shades.py", "core/token_optimizer.py"])
            assert not scopes_overlap(cand["files_in_scope"], ["core/prompt_evolver.py", "core/missions.py"])

    # Missing --scan returns non-zero usage exit code
    err_buf = io.StringIO()
    assert run_cli(["celestia", "foresight"], stdout=io.StringIO(), stderr=err_buf) == 2

    # Subprocess execution via both modules
    repo_root = Path(__file__).resolve().parent.parent
    for mod in ("core.foresight_scanner", "core.foresight"):
        proc = subprocess.run(
            [sys.executable, "-m", mod, "foresight", "--scan", "--context", str(ctx_file), "--limit", "3"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"{mod} failed: {proc.stderr}"
        data = json.loads(proc.stdout)
        assert isinstance(data, list) and len(data) == 3
        _assert_pairwise_disjoint(data)
