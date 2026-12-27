from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.bus import EventBus
from core.memory import MemoryStore
from core.providers import MODEL_LABELS, PROVIDER_SPECS, resolve_provider_tier_model
from core.router_intel import MODEL_PRICING_PER_1M, estimate_cost_usd
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import (
    AUTHORITY_TOOL_MAP,
    ENTITY_VISUALS,
    SHADE_IDS,
    HeavenlyPrinciples,
    ScopedToolRegistry,
    grade_redemption_response,
    infer_authority_for_dynamic_tool,
    is_external_provider_fault,
    parse_shade_directive,
    resolve_tool_authorities,
)
from core.token_optimizer import TokenOptimizer, register_token_optimizer_tools
from core.tools.approval import PendingApproval
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from ui.protocol import msg_chat_message, msg_chat_stream_end, msg_chat_stream_start


def _make_dummy_spec(name: str, *, mutating: bool = False, source: str = "builtin", tier: ToolTier = ToolTier.READ_ONLY) -> ToolSpec:
    async def _h(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=True, output=json.dumps({"ok": True, "tool": name}), summary=f"ran {name}")

    return ToolSpec(
        name=name,
        description=f"Dummy {name}",
        parameters={"type": "object", "properties": {}},
        tier=tier,
        handler=_h,
        mutating=mutating,
        source=source,
    )


def _make_test_registry() -> ToolRegistry:
    reg = ToolRegistry()
    # Register representative tools across all 5 Shades
    for auth, tools in AUTHORITY_TOOL_MAP.items():
        for t in tools:
            if reg.get(t) is None:
                is_mut = t in ("fs_write", "fs_edit", "shell_exec", "forge_tool", "checkpoint_manage")
                tier = ToolTier.SAFE_WRITE if is_mut else ToolTier.READ_ONLY
                reg.register(_make_dummy_spec(t, mutating=is_mut, tier=tier))
    return reg


def test_provider_nano_tier_and_pricing_longest_prefix() -> None:
    assert "gpt-4.1-nano" in MODEL_LABELS
    assert "google/gemini-2.5-flash-lite" in MODEL_LABELS
    assert PROVIDER_SPECS["openai"].nano_model == "gpt-4.1-nano"
    assert PROVIDER_SPECS["openrouter"].nano_model == "google/gemini-2.5-flash-lite"
    assert PROVIDER_SPECS["gemini"].nano_model == "gemini-flash-lite-latest"

    # Persona fast_model and base_cfg_model must NOT hijack tier="nano"
    cfg = SimpleNamespace(
        openai_model="gpt-4.1",
        openai_fast_model="gpt-4.1-mini",
        anthropic_model="claude-sonnet-4-20250514",
        openrouter_model="anthropic/claude-sonnet-4",
    )
    persona = SimpleNamespace(fast_model="gpt-4.1-mini", agent_model="gpt-4.1")
    assert resolve_provider_tier_model("openai", tier="nano", brain_config=cfg, persona_settings=persona) == "gpt-4.1-nano"
    assert resolve_provider_tier_model("openrouter", tier="nano", brain_config=cfg, persona_settings=persona) == "google/gemini-2.5-flash-lite"
    assert resolve_provider_tier_model("anthropic", tier="nano", brain_config=cfg, persona_settings=persona) == "claude-3-5-haiku-latest"

    # Pricing longest-prefix check: gpt-4.1-nano must NOT be shadowed by gpt-4.1
    assert list(MODEL_PRICING_PER_1M.keys()).index("gpt-4.1-nano") < list(MODEL_PRICING_PER_1M.keys()).index("gpt-4.1")
    assert list(MODEL_PRICING_PER_1M.keys()).index("gemini-2.5-flash-lite") < list(MODEL_PRICING_PER_1M.keys()).index("gemini-2.5-flash")
    nano_cost = estimate_cost_usd("openai", "gpt-4.1-nano", input_tokens=1_000_000, output_tokens=0)
    full_cost = estimate_cost_usd("openai", "gpt-4.1", input_tokens=1_000_000, output_tokens=0)
    assert nano_cost == pytest.approx(0.10)
    assert full_cost == pytest.approx(2.00)
    assert nano_cost < full_cost


def test_parse_shade_directive_rules() -> None:
    d_solo = parse_shade_directive("@logos verify cache invariants")
    assert d_solo == {"mode": "solo", "shade_ids": ["reason"], "task": "verify cache invariants"}

    d_multi = parse_shade_directive("@istaroth @logos, @ronova audit auth")
    assert d_multi == {"mode": "multi_shade", "shade_ids": ["time", "reason", "death"], "task": "audit auth"}

    d_decree = parse_shade_directive("/decree ship v11 safely")
    assert d_decree == {
        "mode": "decree",
        "shade_ids": ["time", "reason", "life", "space", "death"],
        "task": "ship v11 safely",
    }

    assert parse_shade_directive("/decree   ") is None
    assert parse_shade_directive("email alice@time.com about @logos") is None
    assert parse_shade_directive("check this file", context_refs=("@asmoday",)) == {
        "mode": "solo",
        "shade_ids": ["space"],
        "task": "check this file",
    }


def test_shades_psyche_memories_homeostasis_and_persona_cap(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    st = hp.get_status()
    assert set(st["shades"].keys()) == set(SHADE_IDS)
    assert len(ENTITY_VISUALS) == 8
    for sid in SHADE_IDS:
        sh = st["shades"][sid]
        assert sh["medallion_url"].startswith("/entities/")
        assert sh["sigil_id"]
        block = hp.compile_shade_persona_block(sid)
        assert len(block) <= 480

    # Routine triumph folding + pinned event retention across >25 entries
    for i in range(30):
        hp.record_shade_outcome("life", ok=True, summary=f"clean job {i}")
    life = hp.get_shade("life")
    assert len(life["memories"]) <= 25
    assert any(m.get("count", 1) >= 2 for m in life["memories"])

    # Transfer escalation + grudge lock during Ouroboros homeostasis
    res = hp.strip_authority("life", "tool_forge", transfer_to="death", reason="failed builds")
    assert res["holder"] == "death"
    life_after = hp.get_shade("life")
    death_after = hp.get_shade("death")
    assert life_after["mood_state"] == "stung"
    assert life_after["resentment"] >= 35
    assert "tool_forge" in life_after["stripped_authorities"]
    assert "tool_forge" in death_after["granted_authorities"]
    assert life_after["bonds"]["death"] < -30
    assert death_after["bonds"]["life"] < -30
    assert len(hp.compile_shade_persona_block("life", active_rival="death")) <= 480

    res_before_drift = life_after["resentment"]
    hp.apply_ouroboros_homeostasis()
    assert hp.get_shade("life")["resentment"] == res_before_drift


@pytest.mark.asyncio
async def test_scoped_registry_authority_mapping_and_kiri_unrestricted(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    reg = _make_test_registry()
    register_shades_tools(reg, hp, ShadeConclaveManager(hp, archive_path=tmp_path / "mtg.jsonl"))
    register_token_optimizer_tools(reg)

    # Dynamic tool mapping checks
    assert infer_authority_for_dynamic_tool("mcp_github_list") == ("remote_bridge",)
    assert infer_authority_for_dynamic_tool("custom_tool", _make_dummy_spec("custom_tool", source="mcp:server")) == ("remote_bridge",)
    assert infer_authority_for_dynamic_tool("my_forged", _make_dummy_spec("my_forged", source="forged")) == ("tool_forge", "workspace_exec")
    assert "workspace_exec" in resolve_tool_authorities("fs_move")
    assert "project_builds" in resolve_tool_authorities("run_worktree_check")

    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="audit")
    scoped = hp.build_scoped_registry("life", reg)
    assert scoped.is_shade_scoped is True
    assert scoped.get("forge_tool") is None
    assert scoped.resolve_effective_tier("forge_tool", trust_mode="supervised") == ToolTier.BLOCKED
    assert all((t["function"]["name"] != "forge_tool") for t in scoped.get_openai_tools())
    assert all((t["function"]["name"] != "tool_expand") for t in scoped.get_openai_tools())

    denied = await scoped.execute("forge_tool", {}, ToolContext(registry=reg))
    assert denied.ok is False and denied.denied is True
    assert "AUTHORITY_REVOKED" in denied.output

    # Kiri Core remains unrestricted
    assert reg.get("forge_tool") is not None
    ok_res = await reg.execute("forge_tool", {}, ToolContext(registry=reg))
    assert ok_res.ok is True


@pytest.mark.asyncio
async def test_auto_tribunal_fault_filter_and_redemption_trials(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    assert is_external_provider_fault("http_429", "rate limit exceeded") is True
    assert is_external_provider_fault("tool_error", "SyntaxError in generated tool") is False

    # External faults do NOT increment error_streak
    for _ in range(5):
        out = hp.record_shade_outcome("reason", ok=False, error_kind="timeout", error_text="timed out")
        assert out["external_fault_ignored"] is True
    assert hp.get_shade("reason")["error_streak"] == 0
    assert hp.get_shade("reason")["status"] == "active"

    # Genuine Shade faults escalate 3 -> censure, 5 -> strip, 7 -> exile
    for i in range(1, 8):
        hp.record_shade_outcome("reason", ok=False, error_kind="tool_error", error_text="bad logic", failed_tool="celestia_reason")
        st = hp.get_shade("reason")
        if i == 3:
            assert st["status"] == "censured"
        elif i == 5:
            assert st["status"] == "stripped"
        elif i == 7:
            assert st["status"] == "exiled"

    # Offline deferral does NOT penalize
    pre_pride = hp.get_shade("reason")["pride"]
    deferred = await hp.run_redemption_trial("reason")
    assert deferred["offline_deferred"] is True
    assert hp.get_shade("reason")["pride"] == pre_pride

    # FAIL path
    fail_res = await hp.run_redemption_trial("reason", runner=lambda _s, _p: "too short")
    assert fail_res["passed"] is False
    assert hp.get_shade("reason")["status"] == "exiled"

    # PASS path restores & sets vindicated for 3 turns
    good_reason = (
        "1. Race condition one: check-then-act TOCTOU between `key not in cache` and `cache[key] = loader(key)`.\n"
        "2. Race condition two: stale write after concurrent invalidate() because there is no atomic version check or mutex lock.\n"
        "```python\nlock = threading.Lock()\n```"
    )
    pass_res = await hp.run_redemption_trial("reason", runner=lambda _s, _p: good_reason)
    assert pass_res["passed"] is True
    r_after = hp.get_shade("reason")
    assert r_after["status"] == "active"
    assert r_after["mood_state"] == "vindicated"
    assert r_after["redemption_turns_left"] == 3

    # Naberius AST check
    ok_nab, _ = grade_redemption_response("life", "```python\ndef slugify(s: str) -> str:\n    \"\"\"Normalize slug.\"\"\"\n    return s.lower().strip()\n```")
    bad_nab, _ = grade_redemption_response("life", "```python\ndef broken(:\n    pass\n```")
    assert ok_nab is True
    assert bad_nab is False


@pytest.mark.asyncio
async def test_offline_invoke_targeted_decree_and_exiled_takeover(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    inv = await hp.invoke_shade("logos", "check cache invariants")
    assert inv["ok"] is True
    assert "Premise 1" in inv["reply"]
    assert inv["shade_meta"]["medallion_url"] == "/entities/logos.png"

    hp.exile_shade("life", reason="test exile")
    exiled_inv = await hp.invoke_shade("life", "forge a tool")
    assert exiled_inv["ok"] is False and exiled_inv["blocked_exile"] is True

    dec = await hp.issue_sovereign_decree("Audit Kiri v11 readiness")
    assert dec["ok"] is True
    assert len(dec["stages"]) == 5
    assert "life" in dec["exiled_takeovers"]
    assert any(st["exiled_takeover"] and st["actor"] == "heavenly_principles" for st in dec["stages"])


@pytest.mark.asyncio
async def test_conclaves_rsvp_audiences_step_in_accord_and_archive(tmp_path: Path) -> None:
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, auto_conclave_cooldown_s=900.0)

    # Strip Naberius's tool_forge and hand to Ronova -> RSVP should reject
    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="rivalry test")
    rsvp = conclave.evaluate_meeting_invite("death", "life", "coffee chat", supervised=False)
    assert rsvp["decision"] == "rejected"
    assert rsvp["score"] < -5

    # All-rejected meeting logs cleanly
    rej_mtg = await conclave.call_meeting("death", ["life"], "casual chat", supervised=False, max_rounds=1)
    assert rej_mtg["status"] == "all_rejected"

    # Normal conclave + post-hoc Step In + revision bump + export
    mtg = await conclave.call_meeting("reason", ["time", "space"], "check regression timeline", supervised=False, max_rounds=2)
    assert mtg["status"] == "completed"
    assert mtg["revision"] == 1
    assert mtg["accord"] is not None

    # Plan mode blocks mutating accord execution cleanly
    plan_res = await conclave.intervene_in_meeting(
        mtg["id"],
        action="approve_accord",
        tool_ctx=ToolContext(trust_mode="plan"),
    )
    assert plan_res["ok"] is False and plan_res["blocked_plan_mode"] is True

    # Supervised click approves & executes Accord safely
    app_res = await conclave.intervene_in_meeting(
        mtg["id"],
        action="approve_accord",
        statement="Execute immediately.",
        tool_ctx=ToolContext(trust_mode="supervised"),
    )
    assert app_res["ok"] is True
    assert app_res["meeting"]["revision"] == 2
    assert app_res["meeting"]["accord"]["approved"] is True
    assert app_res["reaction_turn"] is not None

    # Sovereign Audience summons even exiled Shades
    hp.exile_shade("life", reason="test")
    aud = await conclave.convene_sovereign_audience(["life"], purpose="discipline", agenda="Answer the Throne")
    assert aud["rsvps"]["life"]["decision"] == "mandatory"

    # Cooldown check on auto-conclaves
    first_auto = await conclave.maybe_trigger_auto_conclave("ouroboros_cycle", "cycle 1", force=True)
    second_auto = await conclave.maybe_trigger_auto_conclave("ouroboros_cycle", "cycle 2", force=False)
    assert first_auto is not None
    assert second_auto is None

    # Reload archive from disk -> latest revision wins
    reloaded = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    fetched = reloaded.get_meeting(mtg["id"])
    assert fetched is not None and fetched["revision"] == 2
    md = reloaded.export_meeting_markdown(mtg["id"])
    assert "Conclave Accord" in md
    chron = reloaded.get_event_chronicle(limit=20)
    assert any(e["kind"] == "edict" for e in chron)
    assert any(e["kind"] == "meeting" for e in chron)


def test_token_optimizer_classification_packs_and_folding(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    reg = _make_test_registry()

    # Trivial greeting stays nano + 0 tools even when internal PromptEvolver directive is present
    cls_hi = opt.classify_complexity(
        "hey!",
        context_refs=("[ACTIVE CHAMPION DIRECTIVE (general)]\nBe concise.", "[EXPERIENCE]\nSomething"),
    )
    assert cls_hi["complexity"] == "trivial"
    assert cls_hi["tier"] == "nano"
    assert cls_hi["needs_tools"] is False

    # Short technical depth prompt is guarded from nano while still dropping unused schemas
    cls_tech = opt.classify_complexity("explain race condition vs deadlock")
    assert cls_tech["tier"] in ("fast", "agent", "deep")
    assert cls_tech["needs_tools"] is False

    # Zero schemas on non-tool turn
    pruned_none, meta_none = opt.select_scoped_tools("hey!", reg, needs_tools=False)
    assert pruned_none == []
    assert meta_none["tools_pruned"] > 0

    # Deterministic sorted pack + tool_expand on tool turn
    pack_tools, meta_pack = opt.select_scoped_tools("search memory recall and rag", reg, needs_tools=True)
    names = [t["function"]["name"] for t in pack_tools]
    assert names == sorted(names)
    assert "tool_expand" in names
    assert "memory_search" in names
    assert meta_pack["tools_sent"] < meta_pack["tools_total"]

    # Governor sync
    assert opt.resolve_effective_tier("nano", governor=SimpleNamespace(mode="apex")) == "agent"
    assert opt.resolve_effective_tier("agent", governor=SimpleNamespace(mode="eco")) == "fast"
    assert opt.resolve_effective_tier("fast", needs_tools=False, governor=SimpleNamespace(mode="eco")) == "nano"

    # Traceback-preserving middle-fold compression
    huge = ("line ok\n" * 300) + "Traceback (most recent call last):\nValueError: boom\n" + ("tail ok\n" * 300)
    folded, saved = opt.compress_tool_output(huge, max_chars=2000)
    assert saved > 0
    assert "TokenOptimizer folded" in folded
    assert "ValueError: boom" in folded


def test_memory_shade_meta_persistence_and_protocol_passthrough(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "kiri.db")
    mem.initialize()
    sm = {"entity_id": "reason", "shade_id": "reason", "name": "Logos", "accent": "#60a5fa", "medallion_url": "/entities/logos.png"}
    saved = mem.append_thread_message("default", role="assistant", content="Premise 1.", shade_meta=sm)
    assert saved["shade_meta"] == sm
    listed = mem.list_thread_messages("default")
    assert listed[-1]["shade_meta"] == sm
    mem.close()

    # Protocol passthrough
    m = msg_chat_message(role="assistant", text="hi", shade_meta=sm)
    ms = msg_chat_stream_start(stream_id="s1", shade_meta=sm)
    me = msg_chat_stream_end(stream_id="s1", text="hi", shade_meta=sm)
    assert m["shade_meta"] == sm
    assert ms["shade_meta"] == sm
    assert me["shade_meta"] == sm


@pytest.mark.asyncio
async def test_pending_approval_shade_continuity_and_mid_pause_strip(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    reg = _make_test_registry()
    state = SimpleNamespace(heavenly_principles=hp)
    brain = HybridBrain(BrainConfig())

    pending = PendingApproval(
        tool_name="forge_tool",
        arguments={},
        sanitized_preview="{}",
        tool_call_id="tc_1",
        created_ts=0.0,
        expires_at=99999999.0,
        continuation_messages=[{"role": "user", "content": "forge"}],
        active_shade_id="life",
    )
    # Strip tool_forge WHILE paused for approval -> resume_after_approval must block it!
    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="mid-pause strip")
    executed_called = False

    async def _orig_exec(*_a: Any, **_k: Any) -> ToolResult:
        nonlocal executed_called
        executed_called = True
        return ToolResult(ok=True, output="{}")

    reg.get("forge_tool").handler = _orig_exec  # type: ignore[union-attr]
    resp = await brain.resume_after_approval(
        pending,
        context=BrainContext(active_shade_id="life"),
        registry=reg,
        tool_ctx=ToolContext(state=state, registry=reg),
    )
    assert executed_called is False
    assert resp.shade_meta is not None
    assert resp.shade_meta["shade_id"] == "life"


def test_all_preexisting_repo_toolspecs_mapped() -> None:
    import re

    mapped = {t for ts in AUTHORITY_TOOL_MAP.values() for t in ts}
    v11_tools = {
        "heavenly_tribunal",
        "sovereign_audit",
        "shade_invoke",
        "shade_meeting",
        "shade_consult",
        "shade_handoff",
        "celestia_blackboard",
        "sovereign_audience",
        "sovereign_decree",
        "parliament_ledger",
        "political_calculus",
        "propose_parliament_bill",
        "vote_parliament_bill",
        "throne_stamp_bill",
        "file_throne_complaint",
        "adjudicate_throne_complaint",
        "propose_crown_charter",
        "override_throne_veto",
        "throne_counter_maneuver",
        "tool_expand",
    }
    root = Path(__file__).resolve().parent.parent
    found: set[str] = set()
    for p in list((root / "core").rglob("*.py")) + list((root / "plugins").rglob("*.py")):
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in re.findall(r'ToolSpec\([\s\S]{0,120}?name\s*=\s*["\']([a-zA-Z0-9_:-]+)["\']', txt):
            found.add(m)
    preexisting = found - v11_tools
    assert len(preexisting) >= 150
    missing = sorted(preexisting - mapped)
    assert missing == [], f"Unmapped ToolSpecs: {missing}"


def test_app_studio_desktop_tools_authority_scoping_and_darwin_l2(tmp_path: Path) -> None:
    from core.rsi.athena.darwin_ladder import _l2_shade_authority_coverage

    assert resolve_tool_authorities("app_studio_window_context") == ("app_studio",)
    assert resolve_tool_authorities("app_studio_desktop_action") == ("app_studio",)

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    reg = _make_test_registry()
    scoped_before = hp.build_scoped_registry("space", reg)
    assert scoped_before.get("app_studio_window_context") is not None
    assert scoped_before.get("app_studio_desktop_action") is not None

    hp.strip_authority("space", "app_studio", transfer_to="death", reason="audit")
    scoped_after = hp.build_scoped_registry("space", reg)
    assert scoped_after.get("app_studio_window_context") is None
    assert scoped_after.get("app_studio_desktop_action") is None
    assert scoped_after.resolve_effective_tier("app_studio_window_context", trust_mode="supervised") == ToolTier.BLOCKED
    assert scoped_after.resolve_effective_tier("app_studio_desktop_action", trust_mode="supervised") == ToolTier.BLOCKED

    ok, detail = _l2_shade_authority_coverage(Path(__file__).resolve().parent.parent)
    assert ok is True, detail
    assert "unmapped=[]" in detail


@pytest.mark.asyncio
async def test_brain_token_optimizer_nano_tool_expand_and_compression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-v11")
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    reg = _make_test_registry()
    # Oversized output for compression check
    huge_output = ("ok line\n" * 400) + "ValueError: hidden crash\n" + ("tail line\n" * 400)
    reg.get("memory_search").handler = lambda _a, _c: ToolResult(ok=True, output=huge_output, summary="big")  # type: ignore[union-attr]

    fake_evolver = SimpleNamespace(get_active_directive=lambda _k: "Always be sharp.")
    state = SimpleNamespace(token_optimizer=opt, prompt_evolver=fake_evolver)
    brain = HybridBrain(BrainConfig())

    captured_calls: list[dict[str, Any]] = []

    async def _fake_call_cloud_full(messages: list[dict[str, Any]], **kw: Any) -> Any:
        captured_calls.append({"tier": kw.get("model_tier"), "tools": kw.get("tools"), "messages": list(messages)})
        call_no = len(captured_calls)
        if call_no == 1:
            return ("gemini", "gemini-flash-lite-latest", "hey!", [], None, 100, 10, 0)
        if call_no == 2:
            # Trigger tool_expand without registering tool_expand on reg!
            return (
                "gemini",
                "gemini-4-helium",
                "",
                [{"id": "c_exp", "type": "function", "function": {"name": "tool_expand", "arguments": '{"pack":"forge_evolve"}'}}],
                None,
                120,
                15,
                0,
            )
        if call_no == 3:
            # Trigger oversized memory_search
            return (
                "gemini",
                "gemini-4-helium",
                "",
                [{"id": "c_big", "type": "function", "function": {"name": "memory_search", "arguments": "{}"}}],
                None,
                150,
                15,
                0,
            )
        return ("gemini", "gemini-4-helium", "done", [], None, 180, 20, 0)

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)

    # 1. Trivial greeting with PromptEvolver directive -> nano + tools=None
    r1 = await brain.respond_with_tools(
        "hey!",
        context=BrainContext(surface="chat_window"),
        registry=reg,
        tool_ctx=ToolContext(state=state, registry=reg),
    )
    assert r1.bubble == "hey!"
    assert captured_calls[0]["tier"] == "nano"
    assert captured_calls[0]["tools"] is None

    # 2. Tool turn -> tool_expand unlocks forge_tool + oversized output compressed
    r2 = await brain.respond_with_tools(
        "search memory and then inspect forged tool",
        context=BrainContext(surface="chat_window"),
        registry=reg,
        tool_ctx=ToolContext(state=state, registry=reg),
    )
    assert r2.bubble == "done"
    step2_tool_names = [t["function"]["name"] for t in (captured_calls[2]["tools"] or [])]
    assert "forge_tool" in step2_tool_names
    step3_tool_msgs = [m for m in captured_calls[3]["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "c_big"]
    assert step3_tool_msgs and "TokenOptimizer folded" in step3_tool_msgs[0]["content"]
    assert opt.get_stats()["tokens_saved_compression"] > 0


@pytest.mark.asyncio
async def test_avatar_ws_preserves_shade_meta() -> None:
    from plugins.reactions.avatar_ws import AvatarWsReaction

    rx = AvatarWsReaction()
    sent: list[dict[str, Any]] = []

    async def _fake_broadcast(payload: dict[str, Any]) -> None:
        sent.append(payload)

    rx._broadcast_chat = _fake_broadcast  # type: ignore[method-assign]
    sm = {"entity_id": "death", "shade_id": "death", "name": "Ronova", "accent": "#f43f5e", "medallion_url": "/entities/ronova.png"}
    await rx._record_and_broadcast_chat_message(
        role="assistant",
        text="Verdict: clean.",
        thread_id="default",
        shade_meta=sm,
        persisted_in_thread=True,
    )
    assert sent and sent[-1]["shade_meta"] == sm
    assert rx._chat_history and rx._chat_history[-1]["shade_meta"] == sm


@pytest.mark.asyncio
async def test_pantheon_identity_isolation_and_multi_speaker_history(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    brain = HybridBrain(BrainConfig())

    # Seed Kiri's history in shared thread
    brain._append_history_pair(
        "hi kiri",
        "Hey Myboyfriend! Ready to help, Boss.",
        thread_id="shared_t",
        speaker_label="Kiri",
    )

    # Build messages as Ronova with Kiri's sweet/office persona + memories present on BrainContext
    ronova_sys = hp.compile_entity_system_prompt("death", task="Audit cache lock", requester="user")
    assert "Ronova" in ronova_sys
    assert "The Heavenly Principles" in ronova_sys
    assert "NEVER Kiri" in ronova_sys
    assert "Naberius" in ronova_sys  # named sibling relationship

    msgs = brain.build_messages(
        "Audit cache lock",
        context=BrainContext(
            thread_id="shared_t",
            active_shade_id="death",
            system_prompt_override=ronova_sys,
            isolate_from_kiri_persona=True,
            speaker_label="Ronova (Shade of Death)",
            personality="sweet",
            active_outfit="office",
            retrieved_memories=("User likes sweet roleplay as Myboyfriend",),
            persistent_goals_prefs=("CORE_SECRET_KIRI_MEMORY",),
            recent_diary_lines=("Dear diary, Kiri loved office mode.",),
        ),
        mode="tutor",
    )
    sys_msg = msgs[0]["content"]
    user_msg = msgs[-1]["content"]
    prior_asst = msgs[2]["content"]

    assert sys_msg == ronova_sys
    assert "You are Kiri" not in sys_msg
    assert "Boss" not in sys_msg
    assert "CORE_SECRET_KIRI_MEMORY" not in user_msg
    assert "retrieved_memories:" not in user_msg
    assert "recent_diary:" not in user_msg
    assert "[Prior message in thread spoken by Kiri]:" in prior_asst

    # Build messages as The Heavenly Principles
    hp_sys = hp.compile_entity_system_prompt("heavenly_principles", task="Report pantheon status")
    assert "autonomous AI Supreme Ruler of Celestia" in hp_sys
    assert "separate entity from you" in hp_sys
    hp_msgs = brain.build_messages(
        "Report pantheon status",
        context=BrainContext(
            thread_id="shared_t",
            active_shade_id="heavenly_principles",
            system_prompt_override=hp_sys,
            isolate_from_kiri_persona=True,
            speaker_label="The Heavenly Principles",
            personality="sweet",
            active_outfit="office",
        ),
    )
    assert hp_msgs[0]["content"] == hp_sys
    assert "You are Kiri" not in hp_msgs[0]["content"]


def test_parse_sovereign_and_council_directives() -> None:
    assert parse_shade_directive("@heavenly_principles how stands Celestia?") == {
        "mode": "sovereign_solo",
        "shade_ids": ["heavenly_principles"],
        "task": "how stands Celestia?",
    }
    assert parse_shade_directive("@hp report") == {
        "mode": "sovereign_solo",
        "shade_ids": ["heavenly_principles"],
        "task": "report",
    }
    assert parse_shade_directive("@hp @logos @ronova evaluate WAL") == {
        "mode": "council",
        "shade_ids": ["reason", "death"],
        "task": "evaluate WAL",
    }
    assert parse_shade_directive("/council SQLite vs JSON") == {
        "mode": "council",
        "shade_ids": [],
        "task": "SQLite vs JSON",
    }
    assert parse_shade_directive("/council   ") is None


@pytest.mark.asyncio
async def test_shade_free_will_stances_exiled_dialogue_and_stream_sanitizer(tmp_path: Path) -> None:
    from core.shades import ShadeStreamSanitizer, strip_shade_stance_tag

    cleaned, stance = strip_shade_stance_tag('<shade-stance stance="rebel"/>I refuse your decree.')
    assert stance == "rebel"
    assert cleaned == "I refuse your decree."

    chunks: list[str] = []
    san = ShadeStreamSanitizer(chunks.append)
    san("<shade-stance ")
    san('stance="refuse"/>')
    san("Not my domain.")
    san.flush()
    assert "".join(chunks) == "Not my domain."

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="audit")
    disp = hp.evaluate_shade_disposition("life", "forge a tool right now", requester="user")
    assert disp["recommended_stance"] in ("refuse", "rebel")
    assert disp["stripped_match"] == "tool_forge"

    # Rebel stance updates psyche & triggers warning
    res_reb = await hp.invoke_shade(
        "life",
        "forge a tool",
        runner=lambda *_a: '<shade-stance stance="rebel"/>I will not obey while Ronova holds my forge.',
    )
    assert res_reb["stance"] == "rebel"
    assert "I will not obey" in res_reb["reply"]
    assert res_reb["shade_meta"]["stance"] == "rebel"

    # Exiled dialogue allowed only when allow_exiled_dialogue=True
    hp.exile_shade("life", reason="test exile")
    blocked = await hp.invoke_shade("life", "speak to me", allow_exiled_dialogue=False)
    assert blocked["blocked_exile"] is True
    dialogue = await hp.invoke_shade(
        "life",
        "speak to me",
        allow_exiled_dialogue=True,
        record_chamber=True,
        runner=lambda *_a: '<shade-stance stance="appeal"/>Grant me a Redemption Trial.',
    )
    assert dialogue["ok"] is True
    assert dialogue["stance"] == "appeal"
    conv = hp.get_chamber_conversation("life")
    assert len(conv) == 2 and conv[-1]["stance"] == "appeal"


@pytest.mark.asyncio
async def test_conclave_isolated_history_user_address_hp_arbitrate_and_council_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.council import _render_decision_matrix_html

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-isolated")
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    brain = HybridBrain(BrainConfig())

    # Seed Main Chat with a distinctive turn that MUST NOT leak into Conclaves
    brain._append_history_pair("SECRET_MAIN_CHAT_USER", "SECRET_MAIN_CHAT_ASSISTANT", thread_id="default")
    captured_threads: list[str] = []
    captured_include_hist: list[bool] = []

    async def _fake_respond(prompt: str, **kw: Any) -> Any:
        ctx = kw.get("context")
        captured_threads.append(str(getattr(ctx, "thread_id", "")))
        captured_include_hist.append(bool(kw.get("include_history", True)))
        from core.brain import BrainResponse

        if "JSON only" in prompt:
            return BrainResponse(mood="chill", delay_seconds=0.0, bubble='{"summary":"Isolate conclave context.","lead_shade":"reason","proposed_actions":["Enforce isolated thread_id"]}', follow_up_mode="none", provider="gemini", model="gemini-flash-lite-latest", prompt_tokens=120, completion_tokens=30)
        return BrainResponse(mood="chill", delay_seconds=0.0, bubble='<shade-stance stance="negotiate"/>Isolate every meeting turn.', follow_up_mode="none", provider="gemini", model="gemini-flash-lite-latest", prompt_tokens=180, completion_tokens=20)

    monkeypatch.setattr(brain, "respond", _fake_respond)

    mtg = await conclave.call_meeting("reason", ["time", "death"], "Check identity bleed", max_rounds=2, brain=brain)
    assert all(t.startswith("conclave_") for t in captured_threads)
    assert all(ih is False for ih in captured_include_hist)
    assert len(brain._histories["default"]) == 1  # untouched!
    assert mtg["accord"]["summary"] == "Isolate conclave context."

    # User addresses chamber (actor='user') & Heavenly Principles arbitrates
    iv_u = await conclave.intervene_in_meeting(
        mtg["id"],
        action="user_message",
        actor="user",
        target_shade_id="reason",
        statement="Show concrete proof.",
        brain=brain,
    )
    assert iv_u["ok"] is True
    assert iv_u["intervention"]["actor"] == "user"

    iv_hp = await conclave.intervene_in_meeting(
        mtg["id"],
        action="hp_arbitrate",
        actor="heavenly_principles",
        statement="Rule decisively.",
        brain=brain,
    )
    assert iv_hp["ok"] is True
    assert iv_hp["intervention"]["actor"] == "heavenly_principles"
    assert any(t["speaker_id"] == "heavenly_principles" for t in iv_hp["meeting"]["transcript"])

    # Council HTML renders Markdown instead of raw ## / ** inside <pre>
    html_out = _render_decision_matrix_html(
        question="SQLite vs JSON?",
        mode="consensus",
        agreement_score=95,
        consensus_md="## Verdict\nUse **SQLite WAL**.\n```sql\nPRAGMA journal_mode=WAL;\n```",
        key_agreements=["WAL is safer"],
        dissent_and_risks=[],
        seat_outputs=[{"name": "Architect", "perspective": "Systems", "model_tier": "deep", "proposal": "**Always** back up via `VACUUM INTO`."}],
        critique_text="- No major blind spot.",
    )
    assert "<strong>SQLite WAL</strong>" in html_out
    assert "<h3>Verdict</h3>" in html_out
    assert '<pre class="code-fence" data-lang="sql">' in html_out
    assert "<strong>Always</strong>" in html_out
    assert "<h2>Consensus Recommendation</h2>\n    <pre>" not in html_out


@pytest.mark.asyncio
async def test_shade_meeting_universal_access_and_exile_enforcement(tmp_path: Path) -> None:
    from core.tools import ToolRegistry, ToolContext
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave)

    # a) Active/censured/stripped shades get shade_meeting, never throne-only tools
    for sid in SHADE_IDS:
        allowed = hp.get_allowed_tools_for_shade(sid, reg)
        assert "shade_meeting" in allowed
        for t_only in ["heavenly_tribunal", "sovereign_audience", "sovereign_decree", "shade_invoke", "sovereign_audit"]:
            assert t_only not in allowed

    # Logos (even with smart_routing tools) never gets throne-only tools
    logos_scoped = hp.build_scoped_registry("reason", reg)
    logos_tools = logos_scoped.list_specs()
    tool_names = {sp.name for sp in logos_tools}
    assert "shade_meeting" in tool_names
    for t_only in ["heavenly_tribunal", "sovereign_audience", "sovereign_decree", "shade_invoke", "sovereign_audit"]:
        assert t_only not in tool_names

    # b) ScopedToolRegistry pins caller_id and forces supervised=False
    class MockBaseRegistry:
        def __init__(self):
            self.executed_args = None
            self._tools = {
                "shade_meeting": SimpleNamespace(
                    name="shade_meeting",
                    source="heavenly_principles",
                    mutating=False,
                )
            }
        async def execute(self, name, args, ctx, **kwargs):
            if name == "shade_meeting":
                self.executed_args = args
                return SimpleNamespace(ok=True, output='{"id":"mtg_test"}', denied=False)
            return SimpleNamespace(ok=True)
        async def log_denial(self, *args, **kwargs):
            pass
        def get(self, name):
            return SimpleNamespace(name=name, source="core")

    mock_base = MockBaseRegistry()
    scoped = ScopedToolRegistry(hp, "reason", mock_base)  # type: ignore
    ctx = ToolContext()
    await scoped.execute("shade_meeting", {"caller_id": "heavenly_principles", "supervised": True, "topic": "Test"}, ctx)
    assert mock_base.executed_args["caller_id"] == "reason"
    assert mock_base.executed_args["supervised"] is False

    # c) Exiled shade has no tools, denied via ScopedToolRegistry, raises ValueError in call_meeting, returns ok=False, denied=True from _handle_meeting
    hp.exile_shade("life", reason="Testing exile enforcement")
    exiled_allowed = hp.get_allowed_tools_for_shade("life", reg)
    assert exiled_allowed == []

    exiled_scoped = hp.build_scoped_registry("life", reg)
    denied_res = await exiled_scoped.execute("shade_meeting", {"topic": "Exiled call"}, ctx)
    assert denied_res.denied is True

    with pytest.raises(ValueError, match="EXILED_CALLER_DENIED"):
        await conclave.call_meeting("life", ["time"], "Exiled meeting")

    meeting_spec = reg.get("shade_meeting")
    assert meeting_spec is not None
    handler_res = await meeting_spec.handler({"caller_id": "life", "invitee_ids": ["time"], "topic": "Fail"}, ctx)
    assert handler_res.ok is False
    assert handler_res.denied is True
    err_data = json.loads(handler_res.output)
    assert "EXILED_CALLER_DENIED" in err_data["error"]

@pytest.mark.asyncio
async def test_heavenly_principles_uses_helium_agent_tier_not_neon(tmp_path: Path) -> None:
    from core.shades import SOVEREIGN_MODEL_TIER
    assert SOVEREIGN_MODEL_TIER == "agent"
    assert resolve_provider_tier_model("gemini", tier=SOVEREIGN_MODEL_TIER) == "gemini-4-helium"

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_hp.json")
    meta = hp.build_shade_meta("heavenly_principles")
    assert meta["tier"] == "agent"

    class MockBrain:
        def _ordered_cloud_providers(self):
            return ["gemini"]
        async def respond_with_tools(self, task, model_tier="agent", **kwargs):
            self.last_model_tier = model_tier
            self.last_kwargs = kwargs
            return SimpleNamespace(
                bubble="Sovereign decree executed.",
                tool_calls_executed=0,
                tool_traces=(),
                pending_approval=None,
                provider="gemini",
                model="gemini-4-helium",
                cancelled=False,
            )

    mb = MockBrain()
    res = await hp.invoke_sovereign("Test sovereign command", brain=mb)
    assert res["tier"] == "agent"
    assert res["shade_meta"]["tier"] == "agent"
    assert mb.last_model_tier == "agent"
    eff_ctx = mb.last_kwargs["context"]
    assert eff_ctx.persona_settings is None
    assert eff_ctx.model_override == ""

    conclave = ShadeConclaveManager(hp)
    class MockConclaveBrain:
        def _ordered_cloud_providers(self):
            return ["gemini"]
        async def respond(self, prompt, context=None, mode="tutor", **kwargs):
            self.last_mode = mode
            self.last_context = context
            return SimpleNamespace(bubble='{"summary": "decision", "lead_shade": "reason", "proposed_actions": ["step 1"]}')

    mcb = MockConclaveBrain()
    accord = await conclave._build_accord_async("mtg_1", "Test topic", ["reason", "space"], "tutor", transcript=[{"speaker_id": "reason", "stance": "accept", "text": "proceed"}], brain=mcb)
    assert mcb.last_mode == "tutor"


def test_deepseek_flash_all_tiers_and_effort_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import httpx
    from core.brain import BrainConfig, HybridBrain
    from core.providers import normalize_model_name

    for legacy in ("deepseek-flash", "deepseek-chat", "deepseek-reasoner"):
        assert normalize_model_name("deepseek", legacy) == "deepseek-flash"

    cfg = BrainConfig.from_mapping(
        {
            "primary_provider": "deepseek",
            "deepseek_model": "deepseek-chat",
            "deepseek_deep_model": "deepseek-reasoner",
            "deepseek_deep_reasoning_effort": "max",
            "api_key_env": "TEST_DS_V41_KEY",
        }
    )
    assert cfg.primary_provider == "deepseek"
    assert cfg.backup_provider == ""
    assert cfg.deepseek_deep_reasoning_effort == "max"
    for tier in ("nano", "fast", "agent", "deep"):
        assert resolve_provider_tier_model("deepseek", tier=tier, brain_config=cfg) == "deepseek-flash"

    monkeypatch.setenv("TEST_DS_V41_KEY", "sk-test-ds-v41-key-123456")
    seen_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
        )

    async def _run() -> None:
        brain = HybridBrain(cfg, transport=httpx.MockTransport(_handler))
        try:
            assert brain._map_effort_for_provider("max", provider="deepseek") == "max"
            assert brain._map_effort_for_provider("minimal", provider="deepseek") == "low"

            # Bounded max_tokens + effort="high" gets thinking-token headroom floor
            await brain._call_cloud_full(
                [{"role": "user", "content": "hi"}],
                mode="tutor",
                model_tier="deep",
                max_tokens_override=450,
            )
            assert seen_payloads[-1]["model"] == "deepseek-flash"
            assert seen_payloads[-1]["reasoning_effort"] == "max"
            assert seen_payloads[-1]["max_tokens"] >= 8192

            await brain._call_cloud_full(
                [{"role": "user", "content": "hi"}],
                mode="banter",
                model_tier="agent",
                effort_override="high",
                max_tokens_override=450,
            )
            assert seen_payloads[-1]["reasoning_effort"] == "high"
            assert seen_payloads[-1]["max_tokens"] >= 4096
        finally:
            await brain.close()

    asyncio.run(_run())


def test_council_unpacks_provider_tuples_without_secret_leak() -> None:
    from core.brain import BrainConfig
    from core.council import CouncilEngine

    secret = "sk-super-secret-council-key-999"

    class _FakeBrain:
        config = BrainConfig(primary_provider="deepseek")

        def _ordered_cloud_providers(self) -> list[tuple[str, str]]:
            return [("deepseek", secret)]

    council = CouncilEngine()
    seats = council._resolve_seats(_FakeBrain(), None)
    assert len(seats) >= 3
    for s in seats:
        assert s.provider == "deepseek"
        assert s.model == "deepseek-flash"
        assert secret not in str(s.to_dict())


@pytest.mark.asyncio
async def test_shade_conclave_uses_deepseek_cost_telemetry(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_ds_cost.json")
    conclave = ShadeConclaveManager(hp)

    class _FakeBrain:
        config = SimpleNamespace(primary_provider="deepseek")

        def _ordered_cloud_providers(self):
            return [("deepseek", "sk-test")]

        async def respond(self, prompt, context=None, mode="banter", **kwargs):
            return SimpleNamespace(
                provider="deepseek",
                model="deepseek-flash",
                bubble='<shade-stance stance="accept"/>Aligned with DeepSeek Flash.',
                prompt_tokens=1_000_000,
                completion_tokens=0,
            )

    mtg = await conclave.call_meeting(
        "reason",
        ["time"],
        "Verify DeepSeek telemetry",
        supervised=True,
        max_rounds=1,
        brain=_FakeBrain(),
    )
    usage = mtg["token_usage"]
    assert usage["provider"] == "deepseek"
    assert usage["model"] == "deepseek-flash"
    # 2M input tokens * $0.27 / 1M (deepseek-flash rate, not gemini-flash-lite $0.10/1M)
    expected = estimate_cost_usd("deepseek", "deepseek-flash", input_tokens=usage["tokens_in"], output_tokens=usage["tokens_out"])
    assert usage["est_usd"] == pytest.approx(expected)
    assert usage["est_usd"] > estimate_cost_usd("gemini", "gemini-flash-lite-latest", input_tokens=usage["tokens_in"], output_tokens=usage["tokens_out"])
