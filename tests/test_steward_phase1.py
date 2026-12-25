from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from core.brain import BrainContext, HybridBrain
from core.bus import EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.learning import ExperienceEngine
from core.ouroboros import OuroborosEngine
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.skills import SkillManager
from core.snapshots import CheckpointManager
from core.steward import (
    STEWARD_DEEP_MODEL,
    STEWARD_LIGHTNING_MODEL,
    StewardEngine,
    check_privacy_blackout,
    register_steward_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.web_server import WorkbenchContext, build_workbench_app


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


@pytest.mark.asyncio
async def test_bicameral_nvidia_key2_isolation_and_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key1 = "nvapi-CrownKeyOneStewardTest1111111"
    key2 = "nvapi-StewardKeyTwoSecret22222222"
    monkeypatch.setenv("NVIDIA_API_KEY", key1)
    monkeypatch.setenv("NVIDIA_API_KEY_2", key2)

    seen_calls: list[tuple[str, str]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        auth = str(req.headers.get("authorization") or "")
        body = json.loads(req.content.decode("utf-8"))
        seen_calls.append((auth, str(body.get("model") or "")))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "Subconscious report OK"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 16},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    try:
        # While foreground is active, steward lane MUST strictly restrict to Key #2 (zero Key #1 spillover!)
        brain._foreground_inflight = 1
        assert brain.is_foreground_busy is True
        ordered_busy = brain._order_nvidia_keys_for_lane([key1, key2], "steward")
        assert ordered_busy == [key2]
        assert brain.stats["steward_foreground_yields"] == 1

        # When foreground is idle, steward prefers Key #2 first and may fall back to Key #1
        brain._foreground_inflight = 0
        assert brain.is_foreground_busy is False
        ordered_idle = brain._order_nvidia_keys_for_lane([key1, key2], "steward")
        assert ordered_idle == [key2, key1]

        steward = StewardEngine(
            state_path=tmp_path / "steward.json",
            quarantine_dir=tmp_path / "quarantine",
            brain=brain,
        )
        fast_res = await steward._call_subconscious_llm("Quick triage", deep=False)
        assert fast_res["ok"] is True
        assert seen_calls[-1] == (f"Bearer {key2}", STEWARD_LIGHTNING_MODEL)

        deep_res = await steward._call_subconscious_llm("Deep analysis", deep=True)
        assert deep_res["ok"] is True
        assert seen_calls[-1] == (f"Bearer {key2}", STEWARD_DEEP_MODEL)
        assert brain.stats["steward_calls"] == 2
    finally:
        await brain.close()


def test_privacy_blackout_gate_blocks_sensitive_contexts() -> None:
    assert check_privacy_blackout(window_title="Editing .env - Code")[0] is True
    assert check_privacy_blackout(process_name="Bitwarden.exe")[0] is True
    assert check_privacy_blackout(window_title="1Password Vault")[0] is True
    assert check_privacy_blackout(window_title="New Tab - InPrivate")[0] is True
    assert check_privacy_blackout(window_title="Chrome Incognito")[0] is True
    assert check_privacy_blackout(active_url="https://mybank.example.com/login")[0] is True
    assert check_privacy_blackout(fullscreen_active=True)[0] is True
    assert check_privacy_blackout(privacy_mode=True)[0] is True
    assert check_privacy_blackout(window_title="brain.py - Personal AI", process_name="Code.exe")[0] is False


def test_interruption_economics_and_threshold_persistence(tmp_path: Path) -> None:
    st_path = tmp_path / "steward_econ.json"
    st = StewardEngine(state_path=st_path, quarantine_dir=tmp_path / "q")

    # High flow depth suppresses low-value interruption
    low = st.evaluate_interruption("shadow_fix", verified_value=0.60, flow_depth=0.9)
    assert low["notify"] is False

    # Stage a proposal, dismiss it -> threshold ratchets UP by +0.10
    p1, created = st._stage_proposal(
        kind="quarantine_clutter",
        dedupe_key="d1",
        title="Clean clutter",
        summary="2 old files",
    )
    assert created is True
    d_res = st.dismiss_proposal(p1["id"])
    assert d_res["ok"] is True
    assert d_res["threshold"] == pytest.approx(0.65)

    # Reload from disk -> threshold persists
    st2 = StewardEngine(state_path=st_path, quarantine_dir=tmp_path / "q")
    assert st2.get_status()["thresholds"]["quarantine_clutter"] == pytest.approx(0.65)

    # Accepting lowers threshold by -0.05
    p2, _ = st2._stage_proposal(
        kind="quarantine_clutter",
        dedupe_key="d2",
        title="Clean clutter 2",
        summary="1 old file",
    )
    fb = st2.record_proposal_feedback(p2["id"], accepted=True)
    assert fb["threshold"] == pytest.approx(0.60)


@pytest.mark.asyncio
async def test_dirty_repo_insurance_creates_checkpoint_and_deduplicates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "app.py").write_text("x = 42  # dirty\n", encoding="utf-8")

    cp_mgr = CheckpointManager(store_dir=tmp_path / "checkpoints")
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "q",
        checkpoint_manager=cp_mgr,
    )

    head_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()
    r1 = await steward.run_dirty_repo_insurance(repo, idle_s=1200.0)
    assert r1["ok"] is True
    assert r1["checkpoint_id"]
    head_after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()
    assert head_before == head_after

    # Repeat sweep with identical dirty state deduplicates cleanly
    r2 = await steward.run_dirty_repo_insurance(repo, idle_s=1200.0)
    assert r2["skipped"] is True
    assert r2["reason"] == "unchanged_dirty_fingerprint"


@pytest.mark.asyncio
async def test_downloads_index_quarantine_and_byte_exact_undo(tmp_path: Path) -> None:
    dl = tmp_path / "Downloads"
    dl.mkdir()
    now = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(hours=72)).timestamp()
    fresh_ts = (now - timedelta(minutes=20)).timestamp()

    doc = dl / "architecture_notes.md"
    doc.write_text("# Design Notes\nImportant spec.\n", encoding="utf-8")
    os.utime(doc, (fresh_ts, fresh_ts))

    stale_tmp = dl / "broken_download.crdownload"
    stale_tmp.write_bytes(b"partial-bytes-123")
    os.utime(stale_tmp, (old_ts, old_ts))

    orig_pdf = dl / "paper.pdf"
    dup_pdf = dl / "paper (1).pdf"
    orig_bytes = b"%PDF-1.4 exact-duplicate-payload"
    orig_pdf.write_bytes(orig_bytes)
    dup_pdf.write_bytes(orig_bytes)
    os.utime(orig_pdf, (old_ts, old_ts))
    os.utime(dup_pdf, (old_ts, old_ts))

    fresh_tmp = dl / "active_download.tmp"
    fresh_tmp.write_bytes(b"still-downloading")
    os.utime(fresh_tmp, (fresh_ts, fresh_ts))

    # .git dir inside Downloads must never be touched or traversed
    git_dir = dl / ".git"
    git_dir.mkdir()
    (git_dir / "keep.tmp").write_bytes(b"never-touch")

    indexed_files: list[str] = []

    class _FakeIndexer:
        def index_file(self, path: str) -> None:
            indexed_files.append(path)

    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        downloads_dir=dl,
        indexer=_FakeIndexer(),
        now_dt_provider=lambda: now,
    )

    res = await steward.scan_downloads_and_temp(dl)
    assert res["ok"] is True
    assert any("architecture_notes.md" in p for p in indexed_files)
    assert res["clutter_count"] == 2
    clutter_names = {c["name"] for c in res["clutter"]}
    assert clutter_names == {"broken_download.crdownload", "paper (1).pdf"}
    assert fresh_tmp.exists()
    assert (git_dir / "keep.tmp").exists()

    # Approve Ring-1 proposal -> moves files to quarantine with manifest.json
    prop_id = res["proposal"]["id"]
    app_res = await steward.approve_proposal(prop_id)
    assert app_res["ok"] is True
    assert not stale_tmp.exists()
    assert not dup_pdf.exists()
    assert orig_pdf.exists()

    action_id = app_res["result"]["ledger_entry"]["id"]
    undo_res = await steward.undo_action(action_id)
    assert undo_res["ok"] is True
    assert stale_tmp.read_bytes() == b"partial-bytes-123"
    assert dup_pdf.read_bytes() == orig_bytes


@pytest.mark.asyncio
async def test_system_pressure_orphan_allowlist_and_foreground_hog_safety(tmp_path: Path) -> None:
    killed: list[tuple[int, str]] = []
    fake_procs = [
        {
            "pid": 9001,
            "ppid": 8888,  # dead parent
            "name": "python.exe",
            "rss_mb": 420.0,
            "cmdline": "python.exe -m pytest tests/slow.py",
            "has_window": False,
            "age_s": 3600.0,
        },
        {
            "pid": 9002,
            "ppid": 1000,
            "name": "chrome.exe",
            "rss_mb": 3200.0,
            "cmdline": "chrome.exe",
            "has_window": True,
            "age_s": 7200.0,
        },
        {
            "pid": 1000,
            "ppid": 4,
            "name": "explorer.exe",
            "rss_mb": 4096.0,
            "cmdline": "explorer.exe",
            "has_window": True,
            "age_s": 99999.0,
        },
    ]

    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "q",
        auto_reap_orphans=True,
        process_scanner=lambda: fake_procs,
        process_killer=lambda pid, name: (killed.append((pid, name)) or (True, f"killed:{pid}")),
    )

    res = await steward.inspect_system_pressure({"ram_percent": 92.0})
    assert res["ok"] is True
    # Only the dead-parent headless pytest orphan was auto-reaped!
    assert killed == [(9001, "python.exe")]
    # Protected explorer.exe never proposed; chrome.exe foreground hog ALWAYS staged for Ring-1 approval
    assert len(res["hogs"]) == 1
    assert res["hogs"][0]["name"] == "chrome.exe"
    assert len(res["proposals"]) == 1
    prop_id = res["proposals"][0]["id"]

    # Manual Ring-1 approval terminates chrome.exe with PID+name verification
    ap = await steward.approve_proposal(prop_id)
    assert ap["ok"] is True
    assert killed == [(9001, "python.exe"), (9002, "chrome.exe")]


@pytest.mark.asyncio
async def test_ghost_shift_shadow_worktree_cleanup_and_handover(tmp_path: Path) -> None:
    repo = tmp_path / "ghost_repo"
    _init_git_repo(repo)
    (repo / "app.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    handovers: list[dict[str, Any]] = []
    bus.subscribe("steward.handover.ready", lambda ev: handovers.append(dict(ev.payload)))

    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "q",
        bus=bus,
        handover_min_idle_s=1800.0,
    )
    try:
        gs = await steward.run_ghost_shift(repo, trigger="idle")
        assert gs["ok"] is True
        assert gs["compile_checked"] == 1
        assert len(gs["compile_failures"]) == 1
        assert gs["shadow_cleaned"] is True
        assert not (repo / ".kiri_shadow").exists()

        res_ho = await steward.on_user_resumed(3600.0)
        await bus.drain()
        assert res_ho["ok"] is True
        assert len(handovers) == 1
        assert handovers[0]["handover"]["acked"] is False
    finally:
        await bus.shutdown()


@pytest.mark.asyncio
async def test_anti_zombie_skill_and_external_anchor_priority(tmp_path: Path) -> None:
    # 1) Ouroboros skips ephemeral UUID / accord playbooks while synthesizing real SOPs
    exp = ExperienceEngine(db_path=tmp_path / "exp.db")
    skills = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    try:
        for _ in range(2):
            exp.record_playbook(
                "Execute Accord mtg-09fc90b7 step review",
                "mtg-09fc90b7, execute accord",
                ["Review accord"],
                summary="One-off internal accord",
            )
            exp.record_playbook(
                "Release Smoke Verification",
                "release smoke",
                ["Run pytest", "Check git status"],
                summary="Reusable release smoke SOP",
            )
        ouro = OuroborosEngine(cycles_path=tmp_path / "ouro.json", experience_engine=exp, skill_manager=skills)
        cyc = await ouro.run_cycle(trigger="manual")
        assert cyc["phases"]["synthesize"]["skipped_ephemeral"] >= 1
        assert cyc["skills_synthesized"] == ["sop-release-smoke-verification"]
    finally:
        exp.close()

    # 2) CelestiaAutonomyEngine prioritizes external user/system anchors over political-only signals
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conc.jsonl")
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path / "auto")
    assert auto.get_status()["external_anchor_priority"] is True

    fake_signals = {sid: [] for sid in ("reason", "space", "time", "life", "death", "economy")}
    fake_signals["reason"] = [{"kind": "veto_override_opportunity", "summary": "Internal drama", "score": 95, "political_only": True}]
    fake_signals["space"] = [{"kind": "dirty_repo", "summary": "Real user repo issue", "score": 30, "political_only": False}]
    auto.collect_domain_signals = lambda _ws="": fake_signals  # type: ignore[method-assign]

    tick = await auto.run_shade_autonomy_tick(force=True, trigger="test_anchor")
    assert tick["ok"] is True
    assert tick["shade_id"] == "space"


@pytest.mark.asyncio
async def test_steward_tools_and_web_api_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "api_repo"
    _init_git_repo(repo)
    dl = tmp_path / "dl"
    dl.mkdir()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=72)).timestamp()
    stale = dl / "leftover.tmp"
    stale.write_bytes(b"temp-data")
    os.utime(stale, (old_ts, old_ts))

    steward = StewardEngine(
        state_path=tmp_path / "steward_api.json",
        quarantine_dir=tmp_path / "q_api",
        downloads_dir=dl,
        state=SimpleNamespace(active_workspace_path=str(repo), privacy_mode=False),
        process_scanner=lambda: [],
    )

    # Tool registry verification
    reg = ToolRegistry()
    register_steward_tools(reg, steward)
    assert reg.resolve_tier("steward_status", {}) == ToolTier.READ_ONLY
    assert reg.resolve_tier("steward_run_sweep", {}) == ToolTier.SAFE_WRITE
    assert reg.resolve_tier("steward_act", {}) == ToolTier.SAFE_WRITE

    tctx = ToolContext(registry=reg, active_workspace_path=str(repo))
    st_out = await reg.execute("steward_status", {}, tctx)
    assert st_out.ok
    assert json.loads(st_out.output)["status"]["key_lane"] == "steward"

    # Web API verification with isolated WorkbenchContext
    wctx = WorkbenchContext(
        repo_root=repo,
        steward_engine=steward,
        state=SimpleNamespace(active_workspace_path=str(repo)),
    )
    app = build_workbench_app(wctx)
    with TestClient(app) as client:
        r_st = client.get("/api/steward/status")
        assert r_st.status_code == 200
        assert r_st.json()["status"]["enabled"] is True

        r_cfg = client.patch("/api/steward/config", json={"auto_quarantine_temp": False, "max_rpm": 8})
        assert r_cfg.status_code == 200
        assert r_cfg.json()["status"]["config"]["max_rpm"] == 8

        r_sw = client.post("/api/steward/sweep", json={"kind": "downloads", "force": True})
        assert r_sw.status_code == 200
        props = r_sw.json()["status"]["pending_proposals"]
        assert len(props) == 1
        pid = props[0]["id"]

        r_ap = client.post(f"/api/steward/proposals/{pid}/approve")
        assert r_ap.status_code == 200
        assert not stale.exists()
        aid = r_ap.json()["result"]["ledger_entry"]["id"]

        r_un = client.post(f"/api/steward/actions/{aid}/undo")
        assert r_un.status_code == 200
        assert stale.read_bytes() == b"temp-data"

        r_ho = client.post("/api/steward/handover/ack")
        assert r_ho.status_code == 200
        assert r_ho.json()["ok"] is True

        # Dismiss missing returns 400
        r_bad = client.post("/api/steward/proposals/does_not_exist/dismiss")
        assert r_bad.status_code == 400

    # Ensure no stray file was created in real repo data/
    assert not (Path(__file__).resolve().parent.parent / "data" / "steward_state.json").exists()
