from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from core.bus import EventBus
from core.memory import MemoryStore
from core.rsi.analyzer import RSIProposal
from core.rsi.capability_scorecard import compute_capability_scorecard, evaluate_proposal_impact
from core.rsi.verifier import inspect_worktree_safety_diff
from core.steward import StewardEngine
from core.tools.registry import ToolContext, ToolRegistry
from core.user_twin import UserTwinEngine, register_user_twin_tools


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def test_anti_janitor_capability_gate_rejects_boilerplate_and_accepts_real_upgrades() -> None:
    # 1. Generic input-validation / dead-import sweep with no backlog_id or telemetry error -> REJECTED!
    janitor_prop = RSIProposal(
        slug="harden-input-validation",
        title="Harden input validation and add isinstance/None guards across core modules",
        problem_statement="Several public functions lack isinstance type safety checks and have unused imports.",
        user_value="Cleaner type checks.",
        proposed_architecture="Add isinstance guards and remove dead imports.",
        files_in_scope=("core/example.py",),
        acceptance_criteria=("Pass pytest",),
    )
    res_jan = evaluate_proposal_impact(janitor_prop, has_telemetry_evidence=False)
    assert res_jan["accepted"] is False
    assert res_jan["category"] == "boilerplate_janitor"

    # 2. Same proposal backed by explicit backlog_id -> ACCEPTED!
    backlog_prop = RSIProposal(
        slug="backlog-hardening",
        title="Harden input validation in core/example.py",
        problem_statement="Queued from backlog.",
        user_value="Closes backlog item.",
        proposed_architecture="Fix.",
        files_in_scope=("core/example.py",),
        acceptance_criteria=("Pass pytest",),
        backlog_id=12,
    )
    assert evaluate_proposal_impact(backlog_prop)["accepted"] is True

    # 3. Genuine capability / speed / workflow / security upgrade -> ACCEPTED!
    cap_prop = RSIProposal(
        slug="speculative-key2-error-solver",
        title="Add speculative Key-2 background error diagnosis for terminal tracebacks",
        problem_statement="User toggles between IDE and docs when pytest fails; Key-2 compute sits idle.",
        user_value="Delivers verified fix in background before user asks.",
        proposed_architecture="Hook debug_spiral + Steward shadow worktree.",
        files_in_scope=("core/steward.py",),
        acceptance_criteria=("Pass pytest",),
    )
    res_cap = evaluate_proposal_impact(cap_prop)
    assert res_cap["accepted"] is True
    assert res_cap["category"] == "capability_or_real_defect"


def test_capability_scorecard_surfaces_real_bottlenecks(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    try:
        mem.upsert_rsi_backlog_item(
            fingerprint="fp_cap_1",
            title="Upgrade speculative background solver",
            problem_statement="Idle Key-2 compute.",
            source="capability_roadmap",
            priority=9,
        )
        twin = UserTwinEngine(state_path=tmp_path / "twin.json")
        indexer = SimpleNamespace(get_status=lambda: {"total_chunks": 0, "total_files": 0})
        sc = compute_capability_scorecard(
            memory=mem,
            indexer=indexer,
            user_twin=twin,
            data_dir=tmp_path,
            tool_failures_7d=4,
        )
        assert sc["user_twin_rules"] == 0
        assert sc["open_p8_backlog_count"] == 1
        assert sc["tool_failures_7d"] == 4
        assert any("User Twin" in b for b in sc["bottlenecks"])
        assert any("Self-RAG" in b for b in sc["bottlenecks"])
        assert any("P8+" in b for b in sc["bottlenecks"])
    finally:
        mem.close()


def test_verifier_blocks_committing_runtime_data_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "wt"
    (repo / "data").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    (repo / "data" / "shade_conclaves.jsonl").write_text('{"id":"m1"}\n', encoding="utf-8")
    safety_ok, _ov, _files, violations, _stat = inspect_worktree_safety_diff(repo)
    assert safety_ok is False
    assert any("runtime state/log artifact" in v for v in violations)


@pytest.mark.asyncio
async def test_steward_auto_workspace_dev_port_medic_and_undoable_downloads_triage(tmp_path: Path) -> None:
    repo_a = tmp_path / "Personal AI"
    repo_b = tmp_path / "Jingle"
    repo_a.mkdir()
    repo_b.mkdir()
    dl_dir = tmp_path / "Downloads"
    dl_dir.mkdir()

    # Seed 3 old Downloads clutter files across categories (>24h old)
    old_epoch = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
    f_pdf = dl_dir / "paper.pdf"
    f_exe = dl_dir / "installer.exe"
    f_zip = dl_dir / "bundle.zip"
    for f in (f_pdf, f_exe, f_zip):
        f.write_bytes(b"sample content")
        import os

        os.utime(f, (old_epoch, old_epoch))

    bus = EventBus()
    state = SimpleNamespace(active_workspace_path="", fullscreen_active=False, privacy_mode=False)
    twin = UserTwinEngine(state_path=tmp_path / "twin.json", bus=bus, state=state)

    fake_procs = [
        {"pid": 9991, "ppid": 8888, "name": "node.exe", "rss_mb": 140.0, "cmdline": "node vite", "has_window": False, "age_s": 1200.0}
    ]
    fake_ports = [{"port": 5173, "pid": 9991, "name": "node.exe"}]

    now_mono = [100.0]
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        downloads_dir=dl_dir,
        bus=bus,
        state=state,
        user_twin=twin,
        known_workspaces=[repo_a, repo_b],
        clock=lambda: now_mono[0],
        process_scanner=lambda: fake_procs,
        port_scanner=lambda: fake_ports,
        process_killer=lambda pid, name: (True, f"killed:{pid}:{name}"),
    )

    # 1. Auto-Workspace Sync on window focus!
    w1 = steward.on_window_changed({"process": "Code.exe", "title": "main.py - Personal AI - Visual Studio Code"})
    assert w1["workspace_sync"]["synced"] is True
    assert Path(state.active_workspace_path).resolve() == repo_a.resolve()

    w2 = steward.on_window_changed({"process": "godot.exe", "title": "MainScene.tscn - Jingle - Godot Engine"})
    assert w2["workspace_sync"]["synced"] is True
    assert Path(state.active_workspace_path).resolve() == repo_b.resolve()
    assert steward.get_status()["stats"]["workspace_auto_syncs"] == 2

    # 2. Dev Port-Collision Medic flags zombie headless listener on :5173!
    pres = await steward.inspect_system_pressure()
    assert len(pres["port_issues"]) == 1
    assert pres["port_issues"][0]["port"] == 5173
    assert any("5173" in p["title"] for p in pres["proposals"])

    # 3. Downloads Auto-Triage stages Ring-1 proposal, approves -> organizes files, then 1-click Undo restores ALL 3!
    tr_res = await steward.triage_downloads_by_category(dl_dir, min_age_hours=24.0, min_files=3)
    assert tr_res["ok"] is True
    prop = tr_res["proposal"]
    assert prop["kind"] == "triage_downloads"

    app_res = await steward.approve_proposal(prop["id"])
    assert app_res["ok"] is True
    assert (dl_dir / "Organized" / "Documents" / "paper.pdf").is_file()
    assert (dl_dir / "Organized" / "Installers" / "installer.exe").is_file()
    assert (dl_dir / "Organized" / "Archives" / "bundle.zip").is_file()
    assert not f_pdf.exists()

    action_id = app_res["result"]["ledger_entry"]["id"]
    undo_res = await steward.undo_action(action_id)
    assert undo_res["ok"] is True
    assert f_pdf.is_file() and f_exe.is_file() and f_zip.is_file()


@pytest.mark.asyncio
async def test_user_twin_behavioral_distillation_and_steward_feedback(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    try:
        for msg in (
            "plan it first",
            "status update",
            "handle my system without me explicitly telling",
            "make a plan before editing",
        ):
            mem.add_chat_message(role="user", content=msg, thread_id="default")

        recall = SimpleNamespace(
            summarize_activity=lambda hours=168.0: {
                "top_apps": [{"app": "Code.exe"}, {"app": "WindowsTerminal.exe"}],
                "top_domains": [{"domain": "github.com"}],
            }
        )
        twin = UserTwinEngine(state_path=tmp_path / "twin.json")

        # 1. Repeated Steward dismissals teach UserTwin to suppress noisy nudges
        twin.observe_steward_feedback("quarantine_clutter", accepted=False)
        fb2 = twin.observe_steward_feedback("quarantine_clutter", accepted=False)
        assert fb2["rule"] is not None
        assert "quarantine clutter" in fb2["rule"]["text"].lower()

        # 2. Multi-source behavioral distillation extracts concrete rules from recall + chat history
        res = await twin.distill_behavioral_profile(recall_engine=recall, memory_store=mem, use_llm=False)
        assert res["ok"] is True
        assert res["rules_upserted"] >= 3
        rules_blob = "\n".join(r["text"].lower() for r in twin.get_status()["rules"])
        assert "code.exe" in rules_blob
        assert "tersely" in rules_blob or "crisp" in rules_blob
        assert "plan" in rules_blob
        assert "proactive" in rules_blob or "autonomous" in rules_blob

        # 3. Verify user_twin_manage(action="distill") tool works end-to-end
        reg = ToolRegistry()
        register_user_twin_tools(reg, twin)
        t_res = await reg.execute("user_twin_manage", {"action": "distill"}, ToolContext(memory=mem))
        assert t_res.ok is True
    finally:
        mem.close()
