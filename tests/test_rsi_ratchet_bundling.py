"""End-to-end tests for Hybrid RSI Bundling, Scaled Athena Gates, and Green-Commit Ratchet Partial Salvage."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Any

from core.bus import Event, EventBus
from core.memory import MemoryStore
from core.rsi.analyzer import RSIProposal
from core.rsi.athena.bundle_coalescer import build_bundled_proposal, coalesce_wave_bundles
from core.rsi.athena.chancellery import AthenaChancelleryConfig, AthenaChancelleryDaemon
from core.rsi.athena.preflight import compile_athena_contract, run_preflight_cli
from core.rsi.athena.pr_reviewer import AthenaPRReviewer, PRReviewConfig, inspect_diff_engineering_gates
from core.rsi.athena.ratchet_salvage import inspect_worktree_ratchet_state, salvage_green_ratchet_prefix
from core.rsi.merge_queue import LocalMergeQueue


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test RSI")
    _git(repo, "config", "user.email", "test@kiri.local")
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "app.py").write_text("def run_app() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _make_memory(tmp_path: Path) -> MemoryStore:
    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    return mem


def _seed_bp_item(
    mem: MemoryStore,
    *,
    slug: str,
    title: str,
    files: list[str],
    prio: int = 9,
    track: str = "cognitive_intelligence",
    epic_id: str = "",
    stage_index: int = 0,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "track": track,
        "blueprint": {
            "slug": slug,
            "title": title,
            "track": track,
            "problem_statement": f"Problem for {title}",
            "user_value": f"Value for {title}",
            "proposed_architecture": f"Implement {slug} across {', '.join(files)}",
            "files_in_scope": files,
            "entry_point_wiring": f"Wire {slug} into {files[0]}",
            "acceptance_criteria": [f"{slug} passes unit tests"],
        },
    }
    if epic_id:
        ev["epic_id"] = epic_id
        ev["stage_index"] = stage_index or 1
        ev["blueprint"]["epic_id"] = epic_id
        ev["blueprint"]["stage_index"] = stage_index or 1
    return mem.upsert_rsi_backlog_item(
        fingerprint=f"fp:{slug}",
        title=title,
        problem_statement=f"Problem for {title}",
        source="athena_chancellery",
        priority=prio,
        suggested_files=files,
        evidence=ev,
    )


def test_hybrid_coalescer_builds_fullstack_epic_capsule_and_same_lobe_sweep_pack(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    for rel in (
        "core/brain.py",
        "web/src/components/ChatStage.tsx",
        "core/recall.py",
        "core/rem_recall_surface.py",
        "core/tools/forge_bench.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# base\n", encoding="utf-8")

    # 1. Stage 1 of Epic 1 (`epic_live_verify_before_speak`) -> auto-expands into 3-step Full-Stack Feature Capsule!
    ep1 = _seed_bp_item(
        mem,
        slug="epic1-brain-verify-before-speak",
        title="Epic 1.1: Live Verify-Before-Speak Guard in HybridBrain",
        files=["core/brain.py", "core/cognition/brain_claim_guard.py", "tests/test_epic1_brain_claim_guard.py"],
        prio=10,
        epic_id="epic_live_verify_before_speak",
        stage_index=1,
    )
    # 2. Two overlapping/same-lobe memory_recall items -> coalesce into a 2x Sweep Pack!
    rec1 = _seed_bp_item(
        mem,
        slug="recall-temporal-decay-tuning",
        title="Tune Temporal Decay Curve in Recall",
        files=["core/recall.py", "tests/test_rec1.py"],
        prio=9,
    )
    rec2 = _seed_bp_item(
        mem,
        slug="rem-recall-dedupe-hook",
        title="Wire REM Dedupe Hook into Recall Surface",
        files=["core/recall.py", "core/rem_recall_surface.py", "tests/test_rec2.py"],
        prio=8,
    )
    # 3. One standalone tools_shades item -> fills 3rd Balanced Express slot cleanly!
    tool1 = _seed_bp_item(
        mem,
        slug="forge-bench-timeout-guard",
        title="Harden ForgeBench Probe Timeout Guard",
        files=["core/tools/forge_bench.py", "tests/test_fb.py"],
        prio=7,
        track="new_instruments",
    )

    open_items = mem.list_rsi_backlog(status="open", limit=20)
    bundles = coalesce_wave_bundles(
        tmp_path,
        open_items,
        max_slots=3,
        max_items_per_bundle=3,
        max_fe=1,
        enable_bundling=True,
        memory=mem,
    )
    assert len(bundles) == 3

    capsule = bundles[0]
    assert capsule["bundle_kind"] == "feature_capsule"
    assert capsule["bundle_size"] == 3
    assert len(capsule["backlog_ids"]) == 3
    assert capsule["backlog_ids"][0] == ep1["id"]
    assert capsule["touches_fe"] is True
    assert "[Capsule 3x]" in capsule["proposal"].title
    assert "rsi-ratchet(1/3)" in capsule["proposal"].problem_statement
    assert "rsi-ratchet(3/3)" in capsule["proposal"].problem_statement

    sweep = bundles[1]
    assert sweep["bundle_kind"] == "sweep_pack"
    assert sweep["bundle_size"] == 2
    assert sweep["backlog_ids"] == [rec1["id"], rec2["id"]]
    assert "[Bundle 2x]" in sweep["proposal"].title

    single = bundles[2]
    assert single["bundle_kind"] == "single"
    assert single["bundle_size"] == 1
    assert single["backlog_ids"] == [tool1["id"]]


def test_scaled_athena_loc_gate_and_preflight_cli_keep_per_file_modularity_strict(tmp_path: Path) -> None:
    repo = tmp_path / "repo_gates"
    base_sha = _init_repo(repo)
    (repo / "core" / "cognition").mkdir(parents=True, exist_ok=True)

    # Create 3 modular files totaling ~780 LOC (> 550 single cap, <= 1,150 3x bundle cap, each <= 360 LOC!)
    for idx in (1, 2, 3):
        lines = [
            f"def organ_step_{idx}(values: list[int]) -> int:",
            "    acc = 0",
            "    for n in values:",
            f"        if n > {idx}:",
            f"            acc += n * {idx}",
            "        else:",
            "            acc -= n",
        ]
        for k in range(248):
            lines.append(f"    acc = (acc + {k + 1}) if acc >= 0 else (acc - {k + 1})")
        lines.append("    return acc\n")
        (repo / "core" / "cognition" / f"mod_{idx}.py").write_text("\n".join(lines), encoding="utf-8")

    (repo / "core" / "app.py").write_text(
        "from core.cognition.mod_1 import organ_step_1\n"
        "from core.cognition.mod_2 import organ_step_2\n"
        "from core.cognition.mod_3 import organ_step_3\n\n"
        "def run_app() -> int:\n"
        "    s1 = organ_step_1([1, 2, 3])\n"
        "    s2 = organ_step_2([s1, 4])\n"
        "    return organ_step_3([s2, 5])\n",
        encoding="utf-8",
    )

    # Single-upgrade cap (bundle_size=1) rejects +780 > +550 LOC
    res_single = inspect_diff_engineering_gates(repo, base_ref=base_sha, track="cognitive_intelligence", bundle_size=1)
    assert res_single["passed"] is False
    assert any("LOC cap" in v for v in res_single["violations"])

    # Bundled 3x cap (+1,150 LOC) PASSES both Python gate and CLI preflight!
    res_bundle = inspect_diff_engineering_gates(repo, base_ref=base_sha, track="cognitive_intelligence", bundle_size=3)
    assert res_bundle["passed"] is True, res_bundle["violations"]
    assert run_preflight_cli(["--worktree", str(repo), "--base", base_sha, "--track", "cognitive_intelligence", "--bundle-size", "3"]) == 0

    # AthenaPRReviewer expands diff budget to 72 KB and injects bundle_contract
    captured_payloads: list[dict[str, Any]] = []

    def _fake_judge(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        captured_payloads.append(payload)
        return {
            "decision": "APPROVED",
            "scores": {"wiring_completeness": 9.0, "user_value": 9.0, "modularity": 9.0, "non_redundancy": 9.0},
            "summary": "Clean 3x modular bundle.",
            "blocking_issues": [],
            "repair_instructions": [],
        }

    p1 = RSIProposal("s1", "Step 1", "P1", "V1", "A1", ("core/cognition/mod_1.py",), ("AC1",), backlog_id=1)
    p2 = RSIProposal("s2", "Step 2", "P2", "V2", "A2", ("core/cognition/mod_2.py",), ("AC2",), backlog_id=2)
    p3 = RSIProposal("s3", "Step 3", "P3", "V3", "A3", ("core/cognition/mod_3.py",), ("AC3",), backlog_id=3)
    bundled_prop = build_bundled_proposal([({"id": 1}, p1), ({"id": 2}, p2), ({"id": 3}, p3)], bundle_kind="sweep_pack")

    contract = compile_athena_contract(repo, bundled_prop)
    assert contract["bundle_size"] == 3
    assert contract["max_net_non_test_loc"] == 1150

    reviewer = AthenaPRReviewer(config=PRReviewConfig(), llm_reviewer=_fake_judge)
    verdict = asyncio.run(reviewer.review_worktree(repo, base_ref=base_sha, proposal=bundled_prop))
    assert verdict.approved is True
    assert captured_payloads[0]["bundle_size"] == 3
    assert captured_payloads[0]["bundle_contract"]["bundle_size"] == 3

    # Strict per-file modularity STILL blocks a single bloated >360 LOC new module even inside bundle_size=3!
    bloated = (
        ["def organ_step_3(values: list[int]) -> int:", "    acc = 0", "    for n in values:", "        if n > 0:", "            acc += n"]
        + [f"    acc = (acc + {i + 1}) if acc >= 0 else (acc - {i + 1})" for i in range(365)]
        + ["    return acc\n"]
    )
    (repo / "core" / "cognition" / "mod_3.py").write_text("\n".join(bloated), encoding="utf-8")
    res_bloated = inspect_diff_engineering_gates(repo, base_ref=base_sha, track="cognitive_intelligence", bundle_size=3)
    assert res_bloated["passed"] is False
    assert any("New-module bloat guard" in v for v in res_bloated["violations"])


def test_green_commit_ratchet_partial_salvage_merges_prefix_and_requeues_tail_zero_strikes(tmp_path: Path) -> None:
    repo = tmp_path / "repo_ratchet"
    base_sha = _init_repo(repo)
    (repo / "core" / "cognition").mkdir(parents=True, exist_ok=True)

    p1 = RSIProposal("step-one", "Step One", "P1", "V1", "A1", ("core/cognition/one.py",), ("AC1",), backlog_id=11)
    p2 = RSIProposal("step-two", "Step Two", "P2", "V2", "A2", ("core/cognition/two.py",), ("AC2",), backlog_id=12)
    p3 = RSIProposal("step-three", "Step Three", "P3", "V3", "A3", ("core/cognition/three.py",), ("AC3",), backlog_id=13)
    bundled = build_bundled_proposal([({"id": 11}, p1), ({"id": 12}, p2), ({"id": 13}, p3)])

    # Ratchet commit 1/3 (valid & wired with real branching logic passing Gates 5 & 7)
    (repo / "core" / "cognition" / "one.py").write_text(
        "def step_one_calc(items: list[int]) -> int:\n"
        "    total = 0\n"
        "    for x in items:\n"
        "        if x > 0:\n"
        "            total += x * 2\n"
        "        else:\n"
        "            total -= x\n"
        "    return total\n",
        encoding="utf-8",
    )
    (repo / "core" / "app.py").write_text(
        "from core.cognition.one import step_one_calc\n\ndef run_app() -> int:\n    return step_one_calc([1, 2, 3])\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "rsi-ratchet(1/3) [backlog:#11]: step-one")

    # Ratchet commit 2/3 (valid & wired with real branching logic passing Gates 5 & 7)
    (repo / "core" / "cognition" / "two.py").write_text(
        "def step_two_calc(score: int, bonus: list[int]) -> int:\n"
        "    acc = score\n"
        "    for b in bonus:\n"
        "        if b >= 2:\n"
        "            acc += b * 3\n"
        "        else:\n"
        "            acc += 1\n"
        "    return acc\n",
        encoding="utf-8",
    )
    (repo / "core" / "app.py").write_text(
        "from core.cognition.one import step_one_calc\n"
        "from core.cognition.two import step_two_calc\n\n"
        "def run_app() -> int:\n"
        "    return step_two_calc(step_one_calc([1, 2, 3]), [2, 4])\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "rsi-ratchet(2/3) [backlog:#12]: step-two")

    # Live checklist inspection shows [✓ 1/3] [✓ 2/3] [⟳ 3/3]
    live_state = inspect_worktree_ratchet_state(repo, base_sha, bundled.bundle)
    assert live_state is not None
    assert [s["status"] for s in live_state["steps"]] == ["done", "done", "in_progress"]

    # Step 3 breaks verification (committed broken file)
    (repo / "core" / "cognition" / "three.py").write_text("BROKEN = True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "rsi-ratchet(3/3) [backlog:#13]: step-three")

    @dataclass
    class _Rep:
        all_passed: bool
        summary: str = "ok"

    async def _verify(wt: Path, _base: str) -> _Rep:
        return _Rep(all_passed=not (wt / "core" / "cognition" / "three.py").exists())

    reviewer = AthenaPRReviewer(config=PRReviewConfig(enable_llm_review=False))

    async def _review(wt: Path, s_prop: RSIProposal, k_sz: int) -> Any:
        return await reviewer.review_worktree(wt, base_ref=base_sha, proposal=s_prop, bundle_size=k_sz)

    salvage = asyncio.run(
        salvage_green_ratchet_prefix(
            repo,
            base_sha=base_sha,
            proposal=bundled,
            verify_fn=_verify,
            review_fn=_review,
        )
    )
    assert salvage["salvaged"] is True
    assert salvage["kept_count"] == 2
    assert salvage["salvaged_backlog_ids"] == [11, 12]
    assert salvage["requeued_backlog_ids"] == [13]
    assert not (repo / "core" / "cognition" / "three.py").exists()
    assert (repo / "core" / "cognition" / "two.py").is_file()
    salvaged_prop: RSIProposal = salvage["proposal"]
    assert "[Salvaged 2/3]" in salvaged_prop.title
    assert [s["status"] for s in salvaged_prop.bundle["steps"]] == ["salvaged", "salvaged", "requeued"]


def test_chancellery_balanced_express_hotswap_credit_and_failed_bundle_auto_unbundle(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    for rel in ("core/recall.py", "core/rem_recall_surface.py", "core/tools/a.py", "core/tools/b.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# stub\n", encoding="utf-8")

    b1 = _seed_bp_item(mem, slug="rec-decay-curve", title="Tune Temporal Decay Curve in Recall", files=["core/recall.py"], prio=10)
    b2 = _seed_bp_item(mem, slug="rem-dedupe-surface", title="Wire REM Dedupe Hook into Surface", files=["core/rem_recall_surface.py"], prio=9)
    b3 = _seed_bp_item(mem, slug="episodic-contradiction-penalty", title="Rank Contradiction Penalty in Episodic Index", files=["core/recall.py"], prio=8)
    t1 = _seed_bp_item(mem, slug="forge-timeout-clamp", title="Clamp ForgeBench Subprocess Timeout", files=["core/tools/a.py"], prio=7, track="new_instruments")
    t2 = _seed_bp_item(mem, slug="venv-package-cache", title="Cache Venv Introspect Package Graph", files=["core/tools/b.py"], prio=7, track="new_instruments")

    class _DummyDeployer:
        async def merge_and_activate(self, run_id: int, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "run_id": run_id}

    mq = LocalMergeQueue(repo_root=tmp_path, memory=mem, verifier=None, deployer=_DummyDeployer(), bus=bus)

    class _Orch:
        def __init__(self) -> None:
            self.config = type("Cfg", (), {"max_concurrent_runs": 5})()
            self.merge_queue = mq
            self.active: dict[int, dict[str, Any]] = {}
            self._rid = 200

        def active_run_ids(self) -> tuple[int, ...]:
            return tuple(self.active.keys())

        def active_run_count(self) -> int:
            return len(self.active)

        def active_run_scopes(self) -> list[dict[str, Any]]:
            return list(self.active.values())

        async def start_background_run(
            self,
            *,
            precomputed_proposal: RSIProposal,
            backlog_id: int,
            backlog_ids: list[int] | tuple[int, ...] = (),
            **_kw: Any,
        ) -> dict[str, Any]:
            self._rid += 1
            rid = self._rid
            self.active[rid] = {
                "run_id": rid,
                "backlog_id": backlog_id,
                "backlog_ids": list(backlog_ids),
                "files_in_scope": list(precomputed_proposal.files_in_scope),
                "title": precomputed_proposal.title,
            }
            return {"ok": True, "run_id": rid}

    orch = _Orch()
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=orch,
        bus=bus,
        config=AthenaChancelleryConfig(enabled=True, auto_drain=True, auto_summit=False, post_run_topup_delay_s=5.0),
        state_path=tmp_path / "athena_bundle.json",
        summits_path=tmp_path / "summits_bundle.jsonl",
    )
    assert pm.config.max_parallel_per_wave == 3
    assert pm.config.enable_bundling is True

    async def _run_flow() -> None:
        w = await pm.drain_next_wave(force=False)
        assert w["ok"] is True
        # 2 bundles launched across 3 slots: [b1+b2+b3] (3x recall pack) and [t1+t2] (2x tools pack)
        assert len(w["launched_run_ids"]) == 2
        assert set(w["backlog_ids"]) == {b1["id"], b2["id"], b3["id"], t1["id"], t2["id"]}
        rid_rec, rid_tools = w["launched_run_ids"]

        # Simulate partial salvage merge on rid_rec: b1 & b2 merged (+2 credit), b3 requeued with 0 strikes!
        orch.active.pop(rid_rec)
        mq._pending_restart = True
        mq._merged_in_batch.append(rid_rec)
        mq._merged_credits_in_batch += 2
        await pm._on_run_finished(
            Event(
                topic="rsi.run.finished",
                payload={
                    "run_id": rid_rec,
                    "status": "merged",
                    "backlog_id": b1["id"],
                    "backlog_ids": [b1["id"], b2["id"]],
                    "requeued_backlog_ids": [b3["id"]],
                    "merge_credit": 2,
                },
            )
        )
        assert pm.upgrades_merged_total == 2
        assert mem.get_rsi_backlog_item(b1["id"])["status"] == "resolved"
        assert mem.get_rsi_backlog_item(b2["id"])["status"] == "resolved"
        b3_row = mem.get_rsi_backlog_item(b3["id"])
        assert b3_row["status"] == "open"
        assert int((b3_row.get("evidence") or {}).get("strikes") or 0) == 0

        # Simulate full failure on rid_tools ([t1+t2]) -> both get unbundle_next=True so retry runs standalone!
        orch.active.pop(rid_tools)
        await pm._on_run_finished(
            Event(
                topic="rsi.run.finished",
                payload={
                    "run_id": rid_tools,
                    "status": "failed",
                    "backlog_id": t1["id"],
                    "backlog_ids": [t1["id"], t2["id"]],
                    "error": "Verification failed",
                },
            )
        )
        t1_row = mem.get_rsi_backlog_item(t1["id"])
        t2_row = mem.get_rsi_backlog_item(t2["id"])
        assert t1_row["evidence"]["unbundle_next"] is True
        assert t2_row["evidence"]["unbundle_next"] is True

        # Once cumulative merged sub-upgrade credit reaches 4 (even from just 2 bundled runs), drainer pauses for hot-swap!
        mq._merged_credits_in_batch = 4
        paused = await pm.drain_next_wave(force=False)
        assert paused["skipped"] is True
        assert paused["reason"] == "draining_for_hotswap"
        assert paused["merged_pending_restart"] == 4

    asyncio.run(_run_flow())


def test_orchestrator_end_to_end_bundle_run_merges_without_post_approval_crash(tmp_path: Path) -> None:
    """Regression test for P0 NameError('replace' is not defined) on passing bundled runs."""
    from core.rsi.agy_session import AgyTurnResult
    from core.rsi.config import RSIConfig
    from core.rsi.orchestrator import RSIOrchestrator
    from core.rsi.verifier import VerificationReport

    repo = tmp_path / "repo_e2e_bundle"
    _init_repo(repo)
    mem = _make_memory(tmp_path)
    bus = EventBus()

    b1 = _seed_bp_item(mem, slug="e2e-step-one", title="E2E Bundle Step One", files=["core/cognition/e2e_one.py"], prio=10)
    b2 = _seed_bp_item(mem, slug="e2e-step-two", title="E2E Bundle Step Two", files=["core/cognition/e2e_two.py"], prio=9)
    p1 = RSIProposal("e2e-step-one", "E2E Bundle Step One", "P1", "V1", "A1", ("core/cognition/e2e_one.py",), ("AC1",), backlog_id=b1["id"])
    p2 = RSIProposal("e2e-step-two", "E2E Bundle Step Two", "P2", "V2", "A2", ("core/cognition/e2e_two.py",), ("AC2",), backlog_id=b2["id"])
    bundled = build_bundled_proposal([(b1, p1), (b2, p2)], bundle_kind="sweep_pack")

    class _FakeBundleSession:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or "conv-e2e-bundle"
            self.is_running = True
            self.last_exit_code = 0

        async def start(self) -> None:
            return None

        async def close(self, force: bool = False) -> None:
            self.is_running = False

        async def send_turn(self, prompt: str, on_step: Any = None) -> AgyTurnResult:
            (self.cwd / "core" / "cognition").mkdir(parents=True, exist_ok=True)
            (self.cwd / "core" / "cognition" / "e2e_one.py").write_text(
                "def calc_alpha(items: list[int]) -> int:\n"
                "    total = 0\n"
                "    for x in items:\n"
                "        if x > 0:\n"
                "            total += x * 2\n"
                "        elif x == 0:\n"
                "            continue\n"
                "        else:\n"
                "            total -= x\n"
                "    return total\n",
                encoding="utf-8",
            )
            (self.cwd / "core" / "app.py").write_text(
                "from core.cognition.e2e_one import calc_alpha\n\ndef run_app() -> int:\n    return calc_alpha([1, 2])\n",
                encoding="utf-8",
            )
            _git(self.cwd, "add", "-A")
            _git(self.cwd, "commit", "-m", f"rsi-ratchet(1/2) [backlog:#{b1['id']}]: e2e-step-one")

            (self.cwd / "core" / "cognition" / "e2e_two.py").write_text(
                "def calc_beta(items: list[int]) -> int:\n"
                "    acc = 1\n"
                "    for x in items:\n"
                "        if x >= 2:\n"
                "            acc += x + 3\n"
                "        elif x < 0:\n"
                "            acc -= 1\n"
                "        else:\n"
                "            acc += 1\n"
                "    return acc\n",
                encoding="utf-8",
            )
            (self.cwd / "core" / "app.py").write_text(
                "from core.cognition.e2e_one import calc_alpha\n"
                "from core.cognition.e2e_two import calc_beta\n\n"
                "def run_app() -> int:\n"
                "    return calc_alpha([1, 2]) + calc_beta([2, 3])\n",
                encoding="utf-8",
            )
            _git(self.cwd, "add", "-A")
            _git(self.cwd, "commit", "-m", f"rsi-ratchet(2/2) [backlog:#{b2['id']}]: e2e-step-two")
            return AgyTurnResult(
                status="success",
                conversation_id=self.conversation_id,
                response='{"no_upgrade_needed": false, "refused_safety": false, "slug": "e2e-bundle", "title": "E2E Bundle", "summary": "Both ratchet steps committed", "changed_files": ["core/app.py", "core/cognition/e2e_one.py", "core/cognition/e2e_two.py"], "tests_ran": ["pytest"]}',
                error=None,
            )

    class _StubVerifier:
        async def verify_fast(self, wt: Path, base_ref: str = "HEAD") -> VerificationReport:
            return VerificationReport(
                safety_diff_ok=True,
                pytest_ok=True,
                evals_ok=True,
                resources_ok=True,
                touches_overlay=False,
                changed_files=("core/app.py", "core/cognition/e2e_one.py", "core/cognition/e2e_two.py"),
                diff_stat="3 files changed",
                safety_violations=(),
                summary="PASS (stage1_fast)",
            )

    captured_mq: dict[str, Any] = {}

    class _StubMergeQueue:
        async def enqueue(self, **kwargs: Any) -> dict[str, Any]:
            captured_mq.update(kwargs)
            return {"ok": True, "merged": True, "status": "merged", "merge_result": {"ok": True}}

        async def maybe_trigger_batched_restart(self) -> bool:
            return False

    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=None,
        bus=bus,
        config=RSIConfig(
            enabled=True,
            target_branch="main",
            land_autonomous_runs_on_target_branch=True,
            worktrees_parent_dir=str(tmp_path / "wts"),
            enable_native_fallback=False,
        ),
        verifier=_StubVerifier(),
        merge_queue=_StubMergeQueue(),
        pr_reviewer=AthenaPRReviewer(config=PRReviewConfig(enable_llm_review=False)),
        session_factory=_FakeBundleSession,
    )

    res = asyncio.run(
        orch.run_upgrade(
            trigger_source="self_diagnosis",
            precomputed_proposal=bundled,
            backlog_id=b1["id"],
            backlog_ids=[b1["id"], b2["id"]],
        )
    )
    assert res["ok"] is True, res
    assert res["status"] == "merged", res
    assert captured_mq["merge_credit"] == 2
    assert list(captured_mq["backlog_ids"]) == [b1["id"], b2["id"]]
    saved_run = mem.get_rsi_run(res["run_id"])
    assert saved_run is not None
    steps = saved_run["proposal"]["bundle"]["steps"]
    assert [s["status"] for s in steps] == ["done", "done"]


def test_self_dogfood_new_bundling_modules_pass_athena_limits() -> None:
    root = Path(__file__).resolve().parent.parent
    for rel in (
        "core/rsi/athena/bundle_coalescer.py",
        "core/rsi/athena/ratchet_salvage.py",
        "web/src/components/RsiBundleRatchetBar.tsx",
    ):
        p = root / rel
        assert p.is_file(), f"Missing {rel}"
        loc = len(p.read_text(encoding="utf-8").splitlines())
        assert loc <= 360, f"{rel} exceeds 360 LOC ({loc})"
