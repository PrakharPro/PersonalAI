from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.memory import MemoryStore
from core.ouroboros import OuroborosEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples, SHADE_IDS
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
