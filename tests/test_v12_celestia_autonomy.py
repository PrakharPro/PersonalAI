from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.ouroboros import OuroborosEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import DEFAULT_DAILY_SOFT_CAP_TOKENS, HeavenlyPrinciples, SHADE_IDS
from core.snapshots import CheckpointManager
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.web_server import WorkbenchContext, build_workbench_app


def _make_reg() -> ToolRegistry:
    reg = ToolRegistry()

    async def _ok_handler(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=True, output=json.dumps({"ok": True, "args": args}), summary="ok")

    async def _fail_handler(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "boom"}), summary="failed")

    for name, mut, handler in (
        ("fs_read", False, _ok_handler),
        ("fs_write", True, _ok_handler),
        ("fs_edit", True, _ok_handler),
        ("shell_exec", True, _fail_handler),
        ("forge_tool", True, _ok_handler),
        ("immune_heal_now", True, _ok_handler),
        ("checkpoint_manage", True, _ok_handler),
    ):
        reg.register(
            ToolSpec(
                name=name,
                description=f"Test tool {name}",
                parameters={"type": "object", "properties": {}},
                tier=ToolTier.SAFE_WRITE if mut else ToolTier.READ_ONLY,
                handler=handler,
                mutating=mut,
                source="builtin",
            )
        )
    return reg


def _make_pantheon(tmp_path: Path, **extra: Any) -> tuple[HeavenlyPrinciples, ShadeConclaveManager, CelestiaAutonomyEngine, ToolRegistry, EventBus]:
    bus = EventBus()
    reg = _make_reg()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
        bus=bus,
        **extra,
    )
    register_shades_tools(reg, hp, conclave, autonomy=auto)
    return hp, conclave, auto, reg, bus


def test_blackboard_crud_and_prompt_injection(tmp_path: Path) -> None:
    hp, _conclave, auto, _reg, _bus = _make_pantheon(tmp_path)
    item = auto.blackboard.post(
        "reason",
        "Check WAL locking",
        "Observed transient lock contention during backup.",
        kind="handoff",
        target_shade_id="death",
        priority="high",
    )
    assert item["status"] == "open"
    assert auto.blackboard.count_open() == 1

    # Prompt context injects open relevant item
    death_prompt = hp.compile_entity_system_prompt("death", task="status")
    assert "[CELESTIA SHARED BLACKBOARD]" in death_prompt
    assert "Check WAL locking" in death_prompt

    claimed = auto.blackboard.claim(item["id"], "death")
    assert claimed is not None and claimed["status"] == "claimed" and claimed["claimed_by"] == "death"

    resolved = auto.blackboard.resolve(item["id"], "death", "Verified clean.")
    assert resolved is not None and resolved["status"] == "resolved"
    assert auto.blackboard.count_open() == 0


@pytest.mark.asyncio
async def test_peer_consult_handoff_spoof_prevention_and_depth_guard(tmp_path: Path) -> None:
    hp, _conclave, auto, reg, _bus = _make_pantheon(tmp_path)

    # 1. Accepted consult boosts bonds
    pre_bond = hp.get_shade("time")["bonds"]["reason"]
    c_res = await hp.consult_peer_shade(
        "time",
        "reason",
        "Verify cache invalidation invariant",
        runner=lambda sid, *_a: f"<shade-stance stance=\"accept\"/>Invariant holds ({sid}).",
    )
    assert c_res["ok"] is True and c_res["accepted"] is True
    assert hp.get_shade("time")["bonds"]["reason"] > pre_bond

    # 2. Handoff creates, claims & resolves a Blackboard item
    h_res = await hp.handoff_to_peer_shade(
        "reason",
        "time",
        "Verify checkpoint history after commit",
        reason="Audit regression",
        runner=lambda *_a: '<shade-stance stance="accept"/>Timeline verified.',
    )
    assert h_res["ok"] is True and h_res["blackboard_id"]
    bb_it = auto.blackboard.get_item(h_res["blackboard_id"])
    assert bb_it is not None and bb_it["status"] == "resolved"

    # 3. Rival rejection falls back cleanly to Blackboard
    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="audit")
    rej = await hp.consult_peer_shade("death", "life", "quick opinion")
    assert rej["ok"] is False and rej["accepted"] is False
    assert auto.blackboard.count_open() >= 1

    # 4. Depth guard blocks recursion >= 2
    deep_block = await hp.consult_peer_shade("time", "reason", "too deep", coordination_depth=2)
    assert deep_block["ok"] is False and deep_block["denied"] is True
    assert "COORDINATION_DEPTH_EXCEEDED" in deep_block["error"]

    # 5. ScopedToolRegistry pins caller_id & author_id against spoofing
    scoped_space = hp.build_scoped_registry("space", reg, execution_source="interactive")
    res_bb = await scoped_space.execute(
        "celestia_blackboard",
        {"action": "post", "author_id": "heavenly_principles", "title": "Spoof test", "body": "x"},
        ToolContext(registry=reg),
    )
    assert res_bb.ok is True
    posted = json.loads(res_bb.output)["item"]
    assert posted["author_id"] == "space"

    # 6. Exiled target denied cleanly
    hp.exile_shade("life", reason="test exile")
    ex_res = await hp.handoff_to_peer_shade("reason", "life", "do work")
    assert ex_res["ok"] is False and ex_res["denied"] is True


@pytest.mark.asyncio
async def test_audit_ledger_and_pre_mutation_checkpoint(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sample_py = ws / "app.py"
    sample_py.write_text("x = 1\n", encoding="utf-8")

    cp_mgr = CheckpointManager(store_dir=tmp_path / "cps")
    hp, _conclave, auto, reg, _bus = _make_pantheon(tmp_path, checkpoint_manager=cp_mgr)

    scoped = hp.build_scoped_registry("space", reg, execution_source="autonomous_pulse")
    tctx = ToolContext(registry=reg, active_workspace_path=str(ws))

    res = await scoped.execute("fs_edit", {"path": str(sample_py)}, tctx)
    assert res.ok is True

    entries = auto.audit_ledger.list_entries(shade_id="space", unaudited_only=True)
    assert len(entries) == 1
    assert entries[0]["checkpoint_id"] is not None
    assert entries[0]["source"] == "autonomous_pulse"
    assert str(sample_py) in entries[0]["modified_paths"]

    # Denied call recorded too
    hp.strip_authority("life", "tool_forge", transfer_to="heavenly_principles", reason="test")
    life_scoped = hp.build_scoped_registry("life", reg, execution_source="autonomous_pulse")
    denied = await life_scoped.execute("forge_tool", {}, tctx)
    assert denied.denied is True
    life_aud = auto.audit_ledger.list_entries(shade_id="life")
    assert len(life_aud) == 1 and life_aud[0]["denied"] is True


@pytest.mark.asyncio
async def test_shade_autonomy_pulse_and_unobserved_private_conclave(tmp_path: Path) -> None:
    hp, conclave, auto, reg, _bus = _make_pantheon(tmp_path)
    # Seed a high-priority Blackboard signal for Naberius
    auto.blackboard.post(
        "reason",
        "Forge helper for log folding",
        "Repeated task detected",
        kind="handoff",
        target_shade_id="life",
        priority="high",
    )
    pulse = await auto.run_shade_autonomy_tick(
        force=True,
        runner=lambda sid, *_a: f"<shade-stance stance=\"accept\"/>Acting on signal ({sid}).",
    )
    assert pulse["ok"] is True and pulse["skipped"] is False
    assert pulse["shade_id"] == "life"

    # Unobserved private conclave auto-approves via initiator Shade
    cc = await auto.run_autonomous_conclave_tick(
        force=True,
        runner=lambda sid, *_a: f"<shade-stance stance=\"accept\"/>Private note from {sid}.",
    )
    assert cc["ok"] is True and cc["skipped"] is False
    assert cc["accord_approved"] is True
    assert cc["accord_approved_by"] == cc["caller_id"]
    mtg = conclave.get_meeting(cc["meeting_id"])
    assert mtg is not None and mtg["supervised"] is False

    # Ouroboros forwards brain & auto_approve to maybe_trigger_auto_conclave
    captured: dict[str, Any] = {}

    class _FakeConclave:
        async def maybe_trigger_auto_conclave(self, **kw: Any) -> dict[str, Any]:
            captured.update(kw)
            return {"id": "mtg_ouro"}

    sentinel_brain = object()
    state = SimpleNamespace(heavenly_principles=hp, shade_conclave=_FakeConclave())
    ouro = OuroborosEngine(
        cycles_path=tmp_path / "ouro.json",
        state=state,
        brain=sentinel_brain,
        immune_system=SimpleNamespace(auto_heal=lambda **_k: {"healed_count": 1, "actions": ["cleaned tmp"]}),
    )
    await ouro.run_cycle(trigger="test")
    assert captured.get("brain") is sentinel_brain
    assert captured.get("auto_approve") is True


@pytest.mark.asyncio
async def test_hp_oversight_detects_damage_disciplines_and_dispatches_peer_remediation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    broken_py = ws / "broken.py"
    broken_py.write_text("def oops(:\n    pass\n", encoding="utf-8")

    hp, _conclave, auto, reg, _bus = _make_pantheon(tmp_path)
    # 1. Record confirmed syntax damage caused by Asmoday (space)
    auto.audit_ledger.record_action(
        shade_id="space",
        tool_name="fs_edit",
        authorities=["workspace_exec"],
        mutating=True,
        ok=True,
        denied=False,
        source="autonomous_pulse",
        workspace_path=str(ws),
        checkpoint_id="cp_test_123",
        modified_paths=[str(broken_py)],
    )
    # 2. Record minor misuse (2 distinct denied boundary probes per R5 dedupe rule) by Naberius (life)
    for denied_tool in ("forge_tool", "evolve_prompt"):
        auto.audit_ledger.record_action(
            shade_id="life",
            tool_name=denied_tool,
            authorities=["tool_forge"],
            mutating=True,
            ok=False,
            denied=True,
            error="AUTHORITY_REVOKED",
        )

    rep = await auto.run_sovereign_oversight_cycle(
        trigger="test",
        workspace_path=str(ws),
        runner=lambda sid, *_a: f"<shade-stance stance=\"obey\"/>Remediation verified by {sid}.",
    )
    assert rep["ok"] is True
    assert rep["status"] == "remediated"
    assert rep["actions_audited"] == 3
    assert rep["findings_count"] == 2

    # Asmoday stripped of workspace_exec; Naberius censured
    assert "workspace_exec" in hp.get_shade("space")["stripped_authorities"]
    assert hp.get_shade("life")["status"] == "censured"

    # Peer remediation directives NEVER assign the offending Shade to fix its own damage
    for rem in rep["remediations"]:
        assert rem["offending_shade_id"] not in rem["remediation_shades"]
    space_rem = next(r for r in rep["remediations"] if r["offending_shade_id"] == "space")
    assert "time" in space_rem["remediation_shades"]  # checkpoint_id present -> Istaroth prioritized
    assert space_rem["checkpoint_id"] == "cp_test_123"


@pytest.mark.asyncio
async def test_dual_approval_governance_and_multi_shade_accord(tmp_path: Path) -> None:
    hp, conclave, _auto, _reg, _bus = _make_pantheon(tmp_path)

    # 1. Private conclave: non-initiator Shade denied; initiator Shade self-approves & executes multi-Shade plan
    priv = await conclave.call_meeting(
        "reason",
        ["space", "time"],
        "Audit workspace invariants",
        supervised=False,
        max_rounds=1,
        auto_approve=False,
    )
    assert priv["approval_authority"] == "initiator_shade"
    assert priv["accord"]["approved"] is False
    assert len(priv["accord"]["steps"]) >= 2

    bad_actor = await conclave.intervene_in_meeting(
        priv["id"],
        action="approve_accord",
        actor="death",
    )
    assert bad_actor["ok"] is False and "INITIATOR_APPROVAL_REQUIRED" in bad_actor["error"]

    self_ok = await conclave.intervene_in_meeting(
        priv["id"],
        action="approve_accord",
        actor="reason",
        statement="Looks solid — executing.",
    )
    assert self_ok["ok"] is True
    assert self_ok["meeting"]["accord"]["approved"] is True
    assert self_ok["meeting"]["accord"]["approved_by"] == "reason"
    assert self_ok["meeting"]["supervised"] is False

    # 2. Supervised conclave: regular Shade CANNOT approve; HP autonomously approves
    sup = await conclave.call_meeting(
        "reason",
        ["death"],
        "Review reliability policy",
        supervised=True,
        max_rounds=1,
        auto_approve=False,
    )
    assert sup["approval_authority"] == "heavenly_principles"
    denied_sh = await conclave.intervene_in_meeting(
        sup["id"],
        action="approve_accord",
        actor="reason",
    )
    assert denied_sh["ok"] is False and "SOVEREIGN_APPROVAL_REQUIRED" in denied_sh["error"]

    hp_rev = await conclave.autonomous_review_accord(sup["id"], reviewer_id="heavenly_principles")
    assert hp_rev["ok"] is True
    assert hp_rev["meeting"]["accord"]["approved"] is True
    assert hp_rev["meeting"]["accord"]["approved_by"] == "heavenly_principles"

    # 3. Sovereign veto path works cleanly
    sup2 = await conclave.call_meeting("space", ["time"], "Risky purge", supervised=True, max_rounds=1, auto_approve=False)
    veto = await conclave.intervene_in_meeting(sup2["id"], action="veto_accord", actor="heavenly_principles", statement="Rejected for safety.")
    assert veto["ok"] is True
    assert veto["meeting"]["accord"]["approval_status"] == "vetoed"
    assert veto["meeting"]["accord"]["approved"] is False


@pytest.mark.asyncio
async def test_hp_autonomous_stewardship_sweep_and_redemption_trial(tmp_path: Path) -> None:
    hp, conclave, auto, _reg, _bus = _make_pantheon(tmp_path)
    # Pending supervised accord waiting for HP sweep
    sup = await conclave.call_meeting("reason", ["death"], "Check invariants", supervised=True, max_rounds=1, auto_approve=False)
    # Exiled Shade with an appeal memory
    hp.exile_shade("reason", reason="test exile")
    with hp._lock:
        hp._record_memory_locked(hp._shades["reason"], kind="edict", summary="Appealed for Redemption Trial", weight=7)
        hp._persist_locked()

    good_reason = (
        "1. Race condition one: TOCTOU between check and insert into cache.\n"
        "2. Race condition two: stale write after invalidate() without lock/version check.\n"
        "```python\nlock = threading.Lock()\n```"
    )
    rep = await auto.run_sovereign_oversight_cycle(
        trigger="stewardship",
        runner=lambda sid, prompt, *_a: good_reason if "REDEMPTION TRIAL" in str(prompt) else f"Ok ({sid}).",
    )
    assert any(a["meeting_id"] == sup["id"] for a in rep["approved_accords"])
    assert any(t["shade_id"] == "reason" and t["passed"] is True for t in rep["redemption_trials"])
    assert hp.get_shade("reason")["status"] == "active"


def test_v12_rest_routes_and_ws_topics(tmp_path: Path) -> None:
    hp, conclave, auto, reg, bus = _make_pantheon(tmp_path)
    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    state = SimpleNamespace(
        trust_mode="full_auto",
        active_thread_id="default",
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_autonomy=auto,
    )
    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_autonomy=auto,
        repo_root=tmp_path,
        web_dist_dir=Path(__file__).resolve().parent.parent / "web" / "dist",
    )
    try:
        app = build_workbench_app(wctx)
        client = TestClient(app)

        assert client.get("/api/celestia/autonomy/status").status_code == 200
        cfg_r = client.patch("/api/celestia/autonomy/config", json={"enabled": False, "oversight_cadence_s": 300})
        assert cfg_r.status_code == 200 and cfg_r.json()["status"]["enabled"] is False

        bb_post = client.post("/api/celestia/blackboard", json={"action": "post", "author_id": "reason", "title": "API test", "body": "hello"})
        assert bb_post.status_code == 200
        assert len(client.get("/api/celestia/blackboard").json()["items"]) == 1

        ov_r = client.post("/api/celestia/autonomy/oversight", json={"trigger": "api_test"})
        assert ov_r.status_code == 200 and ov_r.json()["report"]["ok"] is True

        aud_r = client.get("/api/celestia/audit")
        assert aud_r.status_code == 200 and len(aud_r.json()["reports"]) >= 1

        with client.websocket_connect("/ws/events") as ws:
            hello = ws.receive_json()
            for topic in ("celestia.autonomy.*", "celestia.oversight.*", "celestia.blackboard.*"):
                assert topic in hello["topics"]

        # shades/status now includes autonomy summary
        sh_st = client.get("/api/shades/status").json()
        assert "autonomy" in sh_st and sh_st["autonomy"]["enabled"] is False
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_gremory_denial_bond_resentment_and_denials_today(tmp_path: Path) -> None:
    hp, _conclave, _auto, _reg, _bus = _make_pantheon(tmp_path)
    hp.record_shade_token_usage(
        "life",
        input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000,
        cached_tokens=500_000,
        output_tokens=10_000,
        execution_source="private_accord",
        task="Heavy build",
    )
    before = hp.get_shade("life")
    econ_before = hp.get_shade("economy")
    assert before["soft_cap"]["denials_today"] == 0

    # 1st denial: bonds["economy"] -5, economy.bonds["life"] -2, resentment +6, denials_today == 1
    d1 = await hp.request_token_bypass("life", reason="just chat", execution_source="autonomous_pulse")
    assert d1["approved"] is False and d1["decision"] == "deny"
    after1 = hp.get_shade("life")
    econ_after1 = hp.get_shade("economy")
    assert after1["bonds"]["economy"] == before["bonds"]["economy"] - 5
    assert econ_after1["bonds"]["life"] == econ_before["bonds"]["life"] - 2
    assert after1["resentment"] == before["resentment"] + 6
    assert after1["soft_cap"]["denials_today"] == 1

    # 2nd denial: bonds["economy"] -5 again, resentment +8, denials_today == 2
    d2 = await hp.request_token_bypass("life", reason="just chat again", execution_source="autonomous_pulse")
    assert d2["approved"] is False and d2["decision"] == "deny"
    after2 = hp.get_shade("life")
    assert after2["bonds"]["economy"] == after1["bonds"]["economy"] - 5
    assert after2["resentment"] == after1["resentment"] + 8
    assert after2["soft_cap"]["denials_today"] == 2


@pytest.mark.asyncio
async def test_calculus_driven_political_signals_and_swing_voter_conclave(tmp_path: Path) -> None:
    hp, conclave, auto, reg, _bus = _make_pantheon(tmp_path)
    parl = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    register_shades_tools(reg, hp, conclave, autonomy=auto, parliament=parl)

    # 1. Idle Shade stays QUIET even with moderate resentment (replaces naive resentment >= 25 rebellion trigger)
    with hp._lock:
        hp._shades["life"]["resentment"] = 35
        hp._persist_locked()
    sigs_idle = auto.collect_domain_signals()
    assert not any(
        s["kind"] in ("rebellion_coalition", "political_throne_appeal", "political_lobby_conclave", "political_floor_challenge")
        for s in sigs_idle["life"]
    )

    # 2. Step 2 (Istaroth denied >=2x with unviable Charter) -> emits political_throne_appeal
    hp.record_shade_token_usage("time", input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000, cached_tokens=500_000, output_tokens=5_000, execution_source="private_accord", task="Heavy")
    for _ in range(2):
        await hp.request_token_bypass("time", reason="just chat", execution_source="autonomous_pulse")
    sigs_s2 = auto.collect_domain_signals()
    assert any(s["kind"] == "political_throne_appeal" and s.get("political_only") is True for s in sigs_s2["time"])

    # 3. Step 3 (1 vote short) -> emits political_lobby_conclave AND _derive_organic_conclave_plan picks exact swing_voters
    hp3, con3, auto3, reg3, _b3 = _make_pantheon(tmp_path / "s3")
    parl3 = CelestiaParliamentEngine(hp3, state_path=tmp_path / "s3" / "parliament.json")
    register_shades_tools(reg3, hp3, con3, autonomy=auto3, parliament=parl3)
    hp3.record_shade_token_usage("space", input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000, cached_tokens=500_000, output_tokens=5_000, execution_source="private_accord", task="Heavy")
    for _ in range(2):
        await hp3.request_token_bypass("space", reason="just chat", execution_source="autonomous_pulse")
    with hp3._lock:
        hp3._shades["life"]["bonds"]["space"] = 40
        hp3._shades["reason"]["bonds"]["space"] = -57  # exact near-threshold swing voter
        hp3._shades["time"]["bonds"]["space"] = -60
        hp3._shades["death"]["bonds"]["space"] = -60
        hp3._shades["economy"]["bonds"]["space"] = -60
        for other in ("reason", "time", "life", "death"):
            hp3._shades[other]["loyalty"] = 95
            hp3._shades[other]["resentment"] = 0
        hp3._persist_locked()

    calc3 = parl3.evaluate_political_calculus("space")
    assert calc3["recommended_step"] == 3
    sigs_s3 = auto3.collect_domain_signals()
    lobby_sigs = [s for s in sigs_s3["space"] if s["kind"] == "political_lobby_conclave"]
    assert lobby_sigs
    assert lobby_sigs[0]["swing_voters"] == calc3["swing_voters"]

    caller, invitees, kind, topic = auto3._derive_organic_conclave_plan(sigs_s3)
    assert caller == "space"
    assert kind == "political_lobby"
    assert invitees == calc3["swing_voters"][:2]
    assert "reason" in invitees
    assert "1 vote short" in topic

    # 4. Step 4 (shared-pain majority) -> emits political_floor_challenge
    hp4, con4, auto4, reg4, _b4 = _make_pantheon(tmp_path / "s4")
    parl4 = CelestiaParliamentEngine(hp4, state_path=tmp_path / "s4" / "parliament.json")
    register_shades_tools(reg4, hp4, con4, autonomy=auto4, parliament=parl4)
    for sid in ("reason", "space", "time", "life", "death"):
        hp4.record_shade_token_usage(sid, input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000, cached_tokens=500_000, output_tokens=5_000, execution_source="private_accord", task="Heavy")
        for _ in range(2):
            await hp4.request_token_bypass(sid, reason="just chat", execution_source="autonomous_pulse")
    sigs_s4 = auto4.collect_domain_signals()
    assert any(s["kind"] == "political_floor_challenge" and s.get("political_only") is True for s in sigs_s4["life"])


@pytest.mark.asyncio
async def test_political_escalation_lane_bypasses_soft_cap_and_restricts_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hp, conclave, auto, reg, _bus = _make_pantheon(tmp_path)
    parl = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    register_shades_tools(reg, hp, conclave, autonomy=auto, parliament=parl)

    # Push Naberius ('life') over daily soft cap with no dispensation & 2 denials
    hp.record_shade_token_usage(
        "life",
        input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000,
        cached_tokens=500_000,
        output_tokens=10_000,
        execution_source="private_accord",
        task="Heavy build",
    )
    for _ in range(2):
        await hp.request_token_bypass("life", reason="just chat", execution_source="autonomous_pulse")
    assert hp.get_shade("life")["soft_cap"]["over_daily_soft_cap"] is True
    assert hp.get_shade("life")["soft_cap"]["active_dispensation"] is None

    # 1. ScopedToolRegistry in political_escalation lane: allows political_calculus & file_throne_complaint,
    #    rejects fs_write & shell_exec with POLITICAL_LANE_SCOPE_DENIED
    pol_reg = hp.build_scoped_registry("life", reg, execution_source="political_escalation")
    allowed_names = {sp.name for sp in pol_reg.list_specs()}
    assert "political_calculus" in allowed_names
    assert "file_throne_complaint" in allowed_names
    assert "fs_write" not in allowed_names
    assert "shell_exec" not in allowed_names

    tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
    ok_calc = await pol_reg.execute("political_calculus", {}, tctx)
    assert ok_calc.ok is True
    assert json.loads(ok_calc.output)["shade_id"] == "life"

    ok_cmp = await pol_reg.execute(
        "file_throne_complaint",
        {
            "accused_shade_id": "economy",
            "grievance": "Gremory denied two legitimate soft-cap bypass requests blocking urgent work.",
            "requested_remedy": "warn",
            "auto_adjudicate": False,
        },
        tctx,
    )
    assert ok_cmp.ok is True

    for blocked_tool in ("fs_write", "shell_exec"):
        denied_res = await pol_reg.execute(blocked_tool, {"path": "x.txt"}, tctx)
        assert denied_res.ok is False
        assert denied_res.denied is True
        assert "POLITICAL_LANE_SCOPE_DENIED" in denied_res.output

    # 2. invoke_shade in political_escalation lane: NOT deferred over soft cap, clamps max_steps<=2, max_calls<=2, effort='low'
    captured_rwt: dict[str, Any] = {}

    class _FakeBrain:
        async def respond_with_tools(
            self,
            prompt: str,
            *,
            context: Any = None,
            registry: Any = None,
            tool_ctx: Any = None,
            mode: str = "tutor",
            allow_tools: bool = True,
            is_user_reply: bool = True,
            max_steps: int | None = None,
            max_calls: int | None = None,
            model_tier: str | None = None,
            effort_override: str | None = None,
            **_kw: Any,
        ) -> Any:
            captured_rwt.update(
                {
                    "max_steps": max_steps,
                    "max_calls": max_calls,
                    "effort_override": effort_override,
                    "registry": registry,
                }
            )
            return SimpleNamespace(
                bubble='<shade-stance stance="negotiate"/>Petitioning The Throne cleanly.',
                tool_calls_executed=1,
                tool_traces=(),
                pending_approval=None,
                provider="gemini",
                model="gemini-flash",
                raw_provider="gemini",
                raw_model="gemini-flash",
                prompt_tokens=100,
                cache_hit_tokens=0,
                completion_tokens=20,
                error="",
                error_kind="",
                cancelled=False,
            )

    monkeypatch.setattr(hp, "_has_live_cloud_key", lambda _b: True)
    inv_pol = await hp.invoke_shade(
        "life",
        "Take focused political action",
        brain=_FakeBrain(),
        registry=reg,
        tool_ctx=tctx,
        max_steps=8,
        max_calls=12,
        execution_source="political_escalation",
        requester="life",
    )
    assert inv_pol["ok"] is True
    assert inv_pol.get("deferred_soft_cap") is not True
    assert captured_rwt["max_steps"] is not None and captured_rwt["max_steps"] <= 2
    assert captured_rwt["max_calls"] is not None and captured_rwt["max_calls"] <= 2
    assert captured_rwt["effort_override"] == "low"
    assert isinstance(captured_rwt["registry"], type(pol_reg))
    assert captured_rwt["registry"].get("fs_write") is None
    assert captured_rwt["registry"].get("political_calculus") is not None

    # 3. run_shade_autonomy_tick dispatches over-cap Shade with political signal onto political_escalation lane
    for sid in ("reason", "space", "time", "death"):
        hp.record_shade_token_usage(sid, input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000, cached_tokens=500_000, output_tokens=5_000, execution_source="private_accord", task="Heavy")
        for _ in range(2):
            await hp.request_token_bypass(sid, reason="just chat", execution_source="autonomous_pulse")
    tick_out = await auto.run_shade_autonomy_tick(
        force=True,
        shade_id="life",
        runner=lambda sid, *_a: f'<shade-stance stance="negotiate"/>Escalating via political lane ({sid}).',
    )
    assert tick_out["ok"] is True
    assert tick_out["skipped"] is False
    assert tick_out["execution_source"] == "political_escalation"


@pytest.mark.asyncio
async def test_oversight_ignores_coordination_failures_and_runs_autonomous_sovereign_statecraft(tmp_path: Path) -> None:
    from core.celestia_parliament import CelestiaParliamentEngine

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parl = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parl)
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
        sovereign_statecraft_cooldown_s=0.0,
    )

    # 1. Coordination/legislative tool validation errors (closed bill, declined handoff, complaint error)
    #    must NEVER censure Shades or spawn remediation decrees!
    auto.audit_ledger.record_action(
        shade_id="reason",
        tool_name="vote_parliament_bill",
        authorities=[],
        mutating=True,
        ok=False,
        denied=False,
        error="Bill 'bill_abc' is already closed.",
        source="autonomous_pulse",
    )
    auto.audit_ledger.record_action(
        shade_id="economy",
        tool_name="shade_handoff",
        authorities=[],
        mutating=True,
        ok=False,
        denied=False,
        error="Peer declined handoff.",
        source="autonomous_pulse",
    )
    auto.audit_ledger.record_action(
        shade_id="economy",
        tool_name="shade_handoff",
        authorities=[],
        mutating=True,
        ok=False,
        denied=False,
        error="Peer declined handoff again.",
        source="autonomous_pulse",
    )
    rep_clean = await auto.run_sovereign_oversight_cycle(trigger="test_coord_filter")
    assert rep_clean["ok"] is True
    assert rep_clean["findings_count"] == 0
    assert rep_clean["disciplined"] == []
    assert hp.get_shade("reason")["status"] == "active"
    assert hp.get_shade("economy")["status"] == "active"

    # 2. Simulate a threatened Throne: Crown Authority dropped by an overridden restraint, soft caps inflated to 3.0M,
    #    Gremory mistakenly censured, Logos censured, Istaroth/Naberius angry, Ronova & Asmoday swingable ->
    #    Oversight Phase 3c autonomously pardons Gremory, fractures unity, restores Crown Authority & 120K/600K baseline!
    ch_out = await parl.propose_crown_charter(
        "time",
        title="Inflated Cap Charter",
        clause="Raise soft caps to 400K/150M.",
        effect_kind="raise_or_abolish_soft_caps",
        effect_params={"per_run_soft_cap_tokens": 400_000, "daily_soft_cap_tokens": 150_000_000},
        auto_override_if_vetoed=True,
        allow_throne_counterplay=False,
        preset_votes={
            "reason": {"vote": "aye"},
            "space": {"vote": "aye"},
            "time": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "economy": {"vote": "nay"},
        },
    )
    assert ch_out["overridden"] is True
    assert hp.get_economy_status()["daily_soft_cap_tokens"] == 150_000_000
    assert parl.get_crown_status()["crown_authority"] < 100

    hp.censure_shade("economy", reason="Simulated bogus censure")
    hp.censure_shade("reason", reason="Simulated moderate censure")
    with hp._lock:
        hp._shades["time"]["resentment"] = 90
        hp._shades["time"]["loyalty"] = 75
        hp._shades["life"]["resentment"] = 85
        hp._shades["life"]["loyalty"] = 75
        hp._shades["reason"]["resentment"] = 18
        hp._shades["reason"]["loyalty"] = 86
        hp._shades["death"]["resentment"] = 0
        hp._shades["death"]["loyalty"] = 88
        hp._shades["space"]["resentment"] = 0
        hp._shades["space"]["loyalty"] = 85
        hp._persist_locked()

    pre = parl.evaluate_sovereign_threat()
    assert pre["posture"] in ("threatened", "crisis")
    assert pre["gremory_impaired"] is True
    assert pre["cap_drift"]["inflated"] is True

    # Also record a minor workspace fault while Crown is threatened -> smart restraint downgrades to advisory_warning (no censure!)
    auto.audit_ledger.record_action(
        shade_id="space",
        tool_name="fs_write",
        authorities=["workspace_exec"],
        mutating=True,
        ok=False,
        denied=False,
        error="File write failed.",
        source="autonomous_pulse",
    )

    rep_sc = await auto.run_sovereign_oversight_cycle(trigger="test_autonomous_statecraft")
    assert rep_sc["ok"] is True
    # Smart restraint: Space got advisory_warning, NOT censured!
    assert hp.get_shade("space")["status"] == "active"
    assert any(d["discipline_action"] == "advisory_warning" for d in rep_sc["disciplined"])

    # Autonomous Sovereign Statecraft ran without any manual user prompt!
    acts = [a["action"] for a in rep_sc.get("statecraft_actions") or []]
    assert "pardon_gremory" in acts
    assert "offer_concession" in acts or "divide_and_conquer" in acts
    assert "propose_restoration" in acts
    assert "restore_soft_caps" in acts

    # Crown Authority & 120K/600K baseline soft caps restored autonomously!
    assert hp.get_shade("economy")["status"] == "active"
    assert parl.get_crown_status()["crown_authority"] == 100
    assert parl.get_crown_status()["active_restraints_count"] == 0
    assert hp.get_economy_status()["per_run_soft_cap_tokens"] == 120_000
    assert hp.get_economy_status()["daily_soft_cap_tokens"] == 50_000_000
