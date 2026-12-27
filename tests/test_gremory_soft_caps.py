from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from core.brain import BrainConfig, HybridBrain, STATIC_SYSTEM_PROMPT
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.governor import ComputeGovernor
from core.router_intel import RoutingTelemetryEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import (
    DEFAULT_DAILY_SOFT_CAP_TOKENS,
    DEFAULT_PER_RUN_SOFT_CAP_TOKENS,
    HeavenlyPrinciples,
    SHADE_IDS,
    grade_redemption_response,
    parse_shade_directive,
)
from core.token_optimizer import TokenOptimizer
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def test_gremory_sixth_shade_and_universal_soft_cap_awareness(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    assert "economy" in SHADE_IDS
    gremory = hp.get_shade("gremory")
    assert gremory["id"] == "economy"
    assert gremory["name"] == "Gremory"
    assert gremory["title"] == "Shade of Economy"
    assert gremory["medallion_url"] == "/entities/gremory.png"

    # Directives recognize @gremory and @economy
    d1 = parse_shade_directive("@gremory audit sibling token spend")
    assert d1 == {"mode": "solo", "shade_ids": ["economy"], "task": "audit sibling token spend"}

    # Every entity in Celestia + Kiri Core knows Gremory, soft caps, essential safeguard, and bypass rule
    assert "Gremory" in STATIC_SYSTEM_PROMPT
    assert "request_token_bypass" in STATIC_SYSTEM_PROMPT

    hp_prompt = hp.compile_entity_system_prompt("heavenly_principles")
    assert "Gremory" in hp_prompt
    assert f"{DEFAULT_PER_RUN_SOFT_CAP_TOKENS:,}" in hp_prompt
    assert f"{DEFAULT_DAILY_SOFT_CAP_TOKENS:,}" in hp_prompt

    for sid in SHADE_IDS:
        sp = hp.compile_entity_system_prompt(sid, task="Inspect files")
        assert "Gremory" in sp
        assert "120,000" in sp
        assert f"{DEFAULT_DAILY_SOFT_CAP_TOKENS:,}" in sp
        if sid != "economy":
            assert "request_token_bypass" in sp

    ok_trial, _ = grade_redemption_response(
        "economy",
        "Grant a bounded soft cap dispensation to protect the essential regression repair, "
        "and advise the wasteful sibling to use direct fs_read slices instead of spawning 4 subagents.",
    )
    assert ok_trial is True


@pytest.mark.asyncio
async def test_soft_cap_advisories_essential_protection_and_gremory_bypass_judgment(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path)
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, autonomy=auto)

    # Every Shade has universal access to economy_ledger & request_token_bypass
    for sid in SHADE_IDS:
        sreg = hp.build_scoped_registry(sid, reg)
        assert sreg.get("economy_ledger") is not None
        assert sreg.get("request_token_bypass") is not None

    # 1. Spending >120K in a single run triggers Gremory's advisory (without blocking!)
    rec = hp.record_shade_token_usage(
        "life",
        input_tokens=135_000,
        cached_tokens=100_000,
        output_tokens=5_000,
        execution_source="private_accord",
        task="Forensic check",
    )
    assert rec["advisory"] is not None
    assert rec["advisory"]["severity"] == "soft_cap_exceeded"
    assert hp.get_shade("life")["soft_cap"]["advisories_count"] >= 1

    # 2. Push Naberius ('life') over the daily soft cap
    hp.record_shade_token_usage(
        "life",
        input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS,
        cached_tokens=400_000,
        output_tokens=10_000,
        execution_source="private_accord",
        task="Heavy run",
    )
    assert hp.get_shade("life")["soft_cap"]["over_daily_soft_cap"] is True

    # 3. Non-essential vague idle background run over soft cap is deferred cleanly by Gremory
    vague_bypass = await hp.request_token_bypass("life", reason="just chat", execution_source="autonomous_pulse")
    assert vague_bypass["approved"] is False
    assert vague_bypass["decision"] == "deny"

    deferred_run = await hp.invoke_shade(
        "life",
        "no reason",
        execution_source="autonomous_pulse",
        requester="life",
        runner=lambda *_a: "should not run",
    )
    assert deferred_run.get("deferred_soft_cap") is True
    assert "Gremory" in deferred_run["reply"]

    # 4. Essential workload (e.g. regression repair or user interactive turn) is NEVER stopped even over 600K!
    essential_run = await hp.invoke_shade(
        "life",
        "Fix critical SyntaxError regression in skill loader",
        execution_source="remediation",
        requester="heavenly_principles",
        runner=lambda *_a: "<shade-stance stance=\"obey\"/>Repaired SyntaxError cleanly.",
    )
    assert essential_run["ok"] is True
    assert essential_run.get("deferred_soft_cap") is not True
    assert "Repaired SyntaxError" in essential_run["reply"]

    # 5. Shade explicitly calls request_token_bypass tool with concrete justification -> Gremory approves dispensation!
    life_scoped = hp.build_scoped_registry("life", reg)
    bypass_tool_res = await life_scoped.execute(
        "request_token_bypass",
        {"reason": "Need +150K tokens to verify multi-file AST diff across forged tools", "requested_extra_tokens": 150_000},
        ToolContext(registry=reg),
    )
    assert bypass_tool_res.ok is True
    life_sc = hp.get_shade("life")["soft_cap"]
    assert life_sc["active_dispensation"] is not None
    assert life_sc["effective_daily_cap_tokens"] == DEFAULT_DAILY_SOFT_CAP_TOKENS + 150_000


@pytest.mark.asyncio
async def test_zero_loss_waste_fixes_compression_governor_and_accord_bb_resolution(tmp_path: Path) -> None:
    # 1. ComputeGovernor bound to RoutingTelemetryEngine reports real 24h spend (not $0.00!)
    tel = RoutingTelemetryEngine(db_path=tmp_path / "tel.db")
    tel.record_turn("deepseek", "deepseek-flash", input_tokens=500_000, cached_tokens=400_000, output_tokens=10_000)
    gov = ComputeGovernor(state_path=tmp_path / "gov.json", telemetry_engine=tel)
    st = gov.get_status()
    assert st["daily_spend_usd"] > 0.0
    tel.close()

    # 2. TokenOptimizer preserves fs_read up to 12,000 chars while folding 30,000-char JSON dumps to ~4,000 chars
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    code_10k = "def foo():\n    return 1\n" * 400  # ~9,600 chars
    out_code, saved_code = opt.compress_tool_output(code_10k, tool_name="fs_read")
    assert saved_code == 0 and out_code == code_10k

    big_bb = '{"item": "' + ("x" * 28_000) + '"}'
    out_bb, saved_bb = opt.compress_tool_output(big_bb, tool_name="celestia_blackboard")
    assert saved_bb > 20_000
    assert len(out_bb) < 5_000

    # 3. Conclave Accord execution automatically resolves referenced Blackboard items so they don't Groundhog-Day loop
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp2.json", token_optimizer=opt)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "mtg2.jsonl", token_optimizer=opt)
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path)
    bb_item = auto.blackboard.post(
        "heavenly_principles",
        "Investigate stale lock",
        "Check lock contention",
        kind="remediation",
        target_shade_id="reason",
        priority="high",
    )
    mtg = await conclave.call_meeting(
        "time",
        ["reason", "life"],
        f"[{bb_item['id']}] Investigate stale lock",
        supervised=False,
        max_rounds=1,
        auto_approve=True,
        tool_ctx=ToolContext(trust_mode="full_auto", state=SimpleNamespace(token_optimizer=opt)),
    )
    assert mtg["accord"]["approved"] is True
    resolved_item = auto.blackboard.get_item(bb_item["id"])
    assert resolved_item is not None
    assert resolved_item["status"] == "resolved"


@pytest.mark.asyncio
async def test_oversight_ignores_already_healed_quarantine_and_coord_writes(tmp_path: Path) -> None:
    """Regression: already-healed forged-tool quarantine incidents must NEVER strip innocent Shades."""
    class _StubImmune:
        def get_status(self):
            return {
                "health_score": 100,
                "error_clusters": [],
                "recent_incidents": [
                    {
                        "id": "inc_old",
                        "kind": "forged_tool_quarantine",
                        "summary": "Quarantined broken forged tool 'forged_checkpoint_hash_cosign' (test failed)",
                        "healed": True,
                        "details": {"tool": "forged_checkpoint_hash_cosign"},
                    }
                ],
            }

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_q.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "mtg_q.jsonl")
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, immune_system=_StubImmune())
    auto.audit_ledger.record_action(
        shade_id="time",
        tool_name="celestia_blackboard",
        authorities=("rag_index",),
        mutating=True,
        ok=True,
        source="private_accord",
    )
    rep = await auto.run_sovereign_oversight_cycle(trigger="test")
    assert rep["findings_count"] == 0
    assert rep["disciplined"] == []
    assert hp.get_shade("time")["status"] == "active"


@pytest.mark.asyncio
async def test_gremory_wakes_for_overcap_siblings_ignores_blackboard_false_essential_and_dedupes_conclaves(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path)

    # 1. False-essential regression: routine playbook_ready pulse with an old 'critical' Blackboard footnote
    #    must NOT be misclassified as essential_workload!
    routine_pulse_prompt = (
        "[AUTONOMOUS SHADE INITIATIVE | trigger=event_or_scheduled]\n"
        "Inspect these live signals in your domain:\n"
        "- [playbook_ready] Proven playbook ready for skill synthesis\n\n"
        "Open Blackboard context:\n"
        "- [bb_old12345] (remediation/critical) Old resolved-context note\n\n"
        "Act autonomously within your active unstripped authorities if warranted."
    )
    assert hp.is_essential_workload(routine_pulse_prompt, execution_source="autonomous_pulse", requester="life") is False

    # Push Naberius to ~160% of daily soft cap — record_shade_token_usage sets advisories_count >= 1
    hp.record_shade_token_usage("life", input_tokens=int(DEFAULT_DAILY_SOFT_CAP_TOKENS * 1.6), cached_tokens=700_000, output_tokens=10_000, execution_source="autonomous_pulse")
    assert hp.get_shade("life")["soft_cap"]["over_daily_soft_cap"] is True
    assert hp.get_shade("life")["soft_cap"]["advisories_count"] >= 1

    # Routine non-essential pulse at 160% cap is deferred (NOT rubber-stamped as essential!)
    res_deferred = await hp.invoke_shade(
        "life",
        routine_pulse_prompt,
        execution_source="autonomous_pulse",
        requester="life",
        runner=lambda *_a: "should not run",
    )
    assert res_deferred.get("deferred_soft_cap") is True

    # 2. Gremory's economy signal fires EVEN THOUGH advisories_count >= 1, with high score (>= 70)
    signals = auto.collect_domain_signals()
    econ_sigs = signals.get("economy") or []
    assert len(econ_sigs) >= 1
    assert econ_sigs[0]["kind"] == "soft_cap_exceeded"
    assert econ_sigs[0]["score"] >= 70

    # 3. Routine 4 unaudited actions from a normal pulse do NOT trigger Ronova's unaudited_actions signal
    for i in range(4):
        auto.audit_ledger.record_action(shade_id="life", tool_name="fs_read", ok=True, summary=f"read {i}")
    signals_after_4 = auto.collect_domain_signals()
    assert not any(s.get("kind") == "unaudited_actions" for s in (signals_after_4.get("death") or []))

    # 4. Conclave planner skips a topic already convened in the last 2 meetings (no identical repeat spam)
    caller1, invs1, _kind1, topic1 = auto._derive_organic_conclave_plan(signals_after_4)
    assert caller1 == "economy"
    await conclave.call_meeting(caller1, invs1, topic1, supervised=False, max_rounds=1)
    _caller2, _invs2, _kind2, topic2 = auto._derive_organic_conclave_plan(signals_after_4)
    assert auto._normalize_conclave_topic(topic2) != auto._normalize_conclave_topic(topic1)


@pytest.mark.asyncio
async def test_gremory_strict_mode_blocks_keyword_loopholes_vague_reasons_and_repeat_dispensations(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_strict.json")

    # 1. Routine private_accord mentioning "rollback path" or "last genuine regression" is NOT essential!
    assert (
        hp.is_essential_workload(
            "Execute Accord [mtg_1af27e88]: register checkpoint binding plus a rollback receipt template",
            execution_source="private_accord",
            requester="time",
        )
        is False
    )
    assert (
        hp.is_essential_workload(
            "Execute Accord [mtg_9e8c5d1c]: retrieve the last genuine regression from the ledger",
            execution_source="private_accord",
            requester="time",
        )
        is False
    )
    # Genuine user/remediation turns remain protected
    assert hp.is_essential_workload("Any user request", execution_source="interactive", requester="user") is True
    assert hp.is_essential_workload("Fix damage from bad edit", execution_source="remediation", requester="heavenly_principles") is True

    # Push Istaroth just over daily soft cap
    hp.record_shade_token_usage("time", input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 20_000, cached_tokens=400_000, output_tokens=10_000, execution_source="private_accord")

    # 2. Vague quota increase reason -> STRICT DENIAL
    vague = await hp.request_token_bypass(
        "time",
        reason="I need more tokens please to continue doing stuff",
        execution_source="private_accord",
    )
    assert vague["approved"] is False
    assert vague["decision"] == "deny"

    # 3. Concrete reason #1 -> lean_only / approved (dispensation 1/2)
    c1 = await hp.request_token_bypass(
        "time",
        reason="Verify core/shades.py diff for mtg_1122aabb; estimate +60k tokens",
        execution_source="private_accord",
    )
    assert c1["approved"] is True

    # 4. Repeat same-day identical boilerplate reason -> downgraded/enforced under law_c4c576
    dup = await hp.request_token_bypass(
        "time",
        reason="Verify core/shades.py diff for mtg_1122aabb; estimate +60k tokens",
        execution_source="private_accord",
    )
    assert dup["decision"] in ("trim_lean", "deny")

    # 5. Once >= 2 approved dispensations today -> STRICT DENIAL for further non-essential quota increases
    c3 = await hp.request_token_bypass(
        "time",
        reason="Audit core/web_server.py routes for bb_9988ccdd; estimate +80k tokens",
        execution_source="private_accord",
    )
    assert c3["approved"] is False
    assert c3["decision"] == "deny"

    # 6. Push Naberius to >= 150% -> non-essential private_accord is STRICTLY DENIED even with 0 prior dispensations
    hp.record_shade_token_usage("life", input_tokens=int(DEFAULT_DAILY_SOFT_CAP_TOKENS * 1.6), cached_tokens=700_000, output_tokens=10_000, execution_source="private_accord")
    over150 = await hp.request_token_bypass(
        "life",
        reason="Synthesize skill from playbook in skills/foo.py for mtg_12345678",
        execution_source="private_accord",
    )
    assert over150["approved"] is False
    assert over150["decision"] == "deny"


def test_fifty_million_daily_soft_cap_defaults_clamps_and_legacy_migration(tmp_path: Path) -> None:
    import json
    from core.celestia_parliament import CelestiaParliamentEngine, DEFAULT_SOVEREIGN_DAILY_CAP
    from core.celestia_reflexes import TokenBudgetManager as ReflexTokenBudgetManager
    from core.token_budget import DEFAULT_DAILY_SOFT_CAP_TOKENS as TB_DEFAULT_DAILY_SOFT_CAP

    assert DEFAULT_DAILY_SOFT_CAP_TOKENS == 50_000_000
    assert TB_DEFAULT_DAILY_SOFT_CAP == 50_000_000
    assert DEFAULT_SOVEREIGN_DAILY_CAP == 50_000_000
    assert ReflexTokenBudgetManager().get_status()["daily_soft_cap_tokens"] == 50_000_000

    # Fresh HeavenlyPrinciples assigns 50M daily soft cap to every Shade
    fresh_hp = HeavenlyPrinciples(state_path=tmp_path / "hp_fresh.json")
    for sid in SHADE_IDS:
        assert fresh_hp.get_shade(sid)["soft_cap"]["effective_daily_cap_tokens"] == 50_000_000

    # Legacy persisted state (600K, no migration flag) auto-migrates to 50M while preserving usage
    hp_path = tmp_path / "hp_legacy.json"
    hp_path.write_text(
        json.dumps(
            {
                "token_economy": {
                    "date": fresh_hp._utc_day_str(),
                    "per_run_soft_cap_tokens": 120_000,
                    "daily_soft_cap_tokens": 600_000,
                    "by_shade": {
                        "life": {
                            "daily_input_tokens": 2_000_000,
                            "daily_output_tokens": 46_591,
                            "daily_total_tokens": 2_046_591,
                            "runs_today": 10,
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    migrated_hp = HeavenlyPrinciples(state_path=hp_path)
    assert migrated_hp.get_economy_status()["daily_soft_cap_tokens"] == 50_000_000
    life_sc = migrated_hp.get_shade("life")["soft_cap"]
    assert life_sc["daily_used_tokens"] == 2_046_591
    assert life_sc["over_daily_soft_cap"] is False
    assert json.loads(hp_path.read_text(encoding="utf-8"))["token_economy"]["daily_soft_cap_migrated_50m"] is True

    # Legacy parliament state auto-migrates to 50M and supports values > 3M without clamping
    parl_path = tmp_path / "parl_legacy.json"
    parl_path.write_text(json.dumps({"sovereign_baseline_daily_cap": 600_000}), encoding="utf-8")
    parl = CelestiaParliamentEngine(migrated_hp, state_path=parl_path)
    assert parl.evaluate_sovereign_threat()["cap_drift"]["baseline_daily_cap"] == 50_000_000
    assert json.loads(parl_path.read_text(encoding="utf-8"))["sovereign_baseline_migrated_50m"] is True

    assert parl.configure_sovereign_baseline(daily_soft_cap_tokens=50_000_000)["daily_soft_cap_tokens"] == 50_000_000
    assert parl.configure_sovereign_baseline(daily_soft_cap_tokens=100_000_000)["daily_soft_cap_tokens"] == 100_000_000

    # Explicit post-migration soft cap persists faithfully across reloads
    migrated_hp.configure_soft_caps(daily_soft_cap_tokens=25_000_000)
    reloaded_hp = HeavenlyPrinciples(state_path=hp_path)
    assert reloaded_hp.get_economy_status()["daily_soft_cap_tokens"] == 25_000_000

