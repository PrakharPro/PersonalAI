from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.governor import ComputeGovernor
from core.ledger_audit import audit_ledger, resolve_card
from core.providers import (
    ALL_CLOUD_PROVIDERS,
    PROVIDER_SPECS,
    list_provider_catalog,
    resolve_provider_tier_model,
)
from core.router_intel import RoutingTelemetryEngine, estimate_cost_usd
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def test_nvidia_provider_catalog_tiers_pricing_and_glass_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ALL_CLOUD_PROVIDERS[0] == "nvidia"
    spec = PROVIDER_SPECS["nvidia"]
    assert spec.default_base_url == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert spec.default_api_key_env == "NVIDIA_API_KEY"
    assert spec.agent_model == "nvidia/nemotron-3.5-super-vl-120b-a12b"

    cfg = BrainConfig.from_mapping({})
    assert cfg.primary_provider == "nvidia"
    assert cfg.backup_provider == "deepseek"
    assert cfg.critical_provider == "deepseek"

    for tier in ("nano", "fast", "agent", "deep"):
        assert (
            resolve_provider_tier_model("nvidia", tier=tier, brain_config=cfg)
            == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        )

    # Cross-provider persona overrides must never poison nvidia or vice versa
    stale_ds_persona = SimpleNamespace(fast_model="deepseek-flash", agent_model="deepseek-flash")
    assert (
        resolve_provider_tier_model("nvidia", tier="agent", brain_config=cfg, persona_settings=stale_ds_persona)
        == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    )
    stale_nv_persona = SimpleNamespace(
        fast_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        agent_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
    )
    assert (
        resolve_provider_tier_model("deepseek", tier="agent", brain_config=cfg, persona_settings=stale_nv_persona)
        == "deepseek-flash"
    )

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-catalog-key-1234567890")
    catalog = list_provider_catalog(cfg)
    nv_entry = next(item for item in catalog if item["id"] == "nvidia")
    assert nv_entry["configured"] is True
    assert nv_entry["label"] == "NVIDIA NIM (Free)"
    assert any("NVIDIA Free" in opt["label"] for opt in nv_entry["model_options"])

    # $0.00 cost card + Ronova Glass Ledger I1..I7 clean verdict (no unknown_model_label!)
    assert (
        estimate_cost_usd(
            "nvidia",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            input_tokens=150_000,
            cached_tokens=50_000,
            output_tokens=12_000,
        )
        == 0.0
    )
    rates, source = resolve_card("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b")
    assert rates == (0.0, 0.0, 0.0)
    assert source == "model_card"

    tel = RoutingTelemetryEngine(db_path=tmp_path / "nv_telemetry.db")
    try:
        tel.record_turn(
            "nvidia",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            task_kind="chat",
            input_tokens=42_000,
            cached_tokens=10_000,
            output_tokens=1_200,
            ok=True,
        )
        analytics = tel.get_analytics(hours=24.0)
        audit = audit_ledger(analytics)
        assert audit["ok"] is True, f"Glass Ledger failed on NVIDIA turn: {audit}"
        assert audit["verdict"] == "clean"
    finally:
        tel.close()

    # ComputeGovernor picks $0 nvidia as #1 cheapest cloud provider
    gov = ComputeGovernor(state_path=tmp_path / "gov_nv.json")
    gov_res = gov.select_execution_tier(
        "background",
        available_providers=("deepseek", "nvidia", "gemini"),
        daily_spend_usd=4.5,
    )
    assert gov_res["provider"] == "nvidia"


@pytest.mark.asyncio
async def test_nvidia_thinking_guard_and_celestia_short_json_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-celestia-short-json-123456")
    seen_requests: list[tuple[str, dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_requests.append((str(req.url), body))
        user_blob = json.dumps(body.get("messages") or [])
        if "Parliament Floor Vote" in user_blob:
            reply = json.dumps(
                {
                    "reason": {"vote": "aye", "reason": "Logical equilibrium demands enactment."},
                    "space": {"vote": "aye", "reason": "Spatial boundaries align."},
                    "time": {"vote": "aye", "reason": "History favors this measure."},
                    "life": {"vote": "nay", "reason": "Too restrictive on creation."},
                    "death": {"vote": "aye", "reason": "Strict invariants preserved."},
                    "economy": {"vote": "aye", "reason": "Fiscal scales approve (advisory)."},
                }
            )
        elif "Royal Assent" in user_blob or "awaiting your Royal Stamp" in user_blob or "throne_stamp" in user_blob.lower():
            reply = json.dumps({"decision": "approve", "rationale": "The Throne grants Royal Assent."})
        elif "Gremory" in user_blob or "bypass" in user_blob.lower():
            reply = json.dumps(
                {
                    "decision": "approve",
                    "extra_tokens": 90000,
                    "rationale": "Essential regression audit approved cleanly.",
                }
            )
        elif "Verify NVIDIA Conclave" in user_blob:
            reply = '<shade-stance stance="accept"/>NVIDIA Nemotron conclave turn verified cleanly.'
        else:
            reply = '<shade-stance stance="accept"/>Standing watch on NVIDIA NIM.'
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": reply}}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 64},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_nv.json")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parl_nv.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclave_nv.jsonl")
    try:
        # 1) Parliament floor vote + Throne stamp via brain.respond(..., max_tokens_override=360/180)
        bill_res = await parliament.propose_bill(
            "reason",
            title="NVIDIA Fiscal Continuity Statute",
            clause="Preserve audit invariants across free-tier inference.",
            rationale="Zero-breakage Celestia verification.",
            auto_vote=True,
            auto_throne_review=True,
            brain=brain,
        )
        assert bill_res["ok"] is True
        bill = bill_res["bill"]
        assert bill["status"] == "enacted"
        assert bill["votes"]["economy"]["advisory"] is True
        assert bill["votes"]["economy"]["counted"] is False

        # Verify short max_tokens call reached NVIDIA with enable_thinking=False and max_tokens=360
        parl_req_url, parl_payload = seen_requests[0]
        assert "integrate.api.nvidia.com" in parl_req_url
        assert parl_payload["model"] == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert parl_payload["max_tokens"] == 360
        assert parl_payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert "reasoning_effort" not in parl_payload

        # 2) Deep reasoning turn (effort="high", bounded max_tokens=600) enables thinking AND floors max_tokens >= 4096
        deep_resp = await brain.respond(
            "Perform deep architectural verification.",
            context=BrainContext(surface="chat_window", effort_override="high"),
            mode="tutor",
            max_tokens_override=600,
            include_history=False,
        )
        assert deep_resp.provider == "nvidia"
        _, deep_payload = seen_requests[-1]
        assert deep_payload["chat_template_kwargs"] == {"enable_thinking": True}
        assert deep_payload["max_tokens"] >= 4096

        # 3) Gremory bypass LLM judgment & soft-cap token accounting on $0 NVIDIA
        rec_usage = hp.record_shade_token_usage(
            "life",
            input_tokens=610_000,
            output_tokens=15_000,
            provider="nvidia",
            model="nvidia/nemotron-3.5-super-vl-120b-a12b",
            execution_source="autonomous_pulse",
            task="Prior background work",
        )
        assert rec_usage["est_cost_usd"] == 0.0
        life_sc = hp.get_shade("life")["soft_cap"]
        assert life_sc["over_daily_soft_cap"] is True
        assert life_sc["daily_used_tokens"] == 625_000

        byp = await hp.request_token_bypass(
            "life",
            reason="Investigate critical module import regression in core/providers.py",
            task="Audit core/providers.py regression",
            execution_source="autonomous_pulse",
            is_essential=False,
            brain=brain,
        )
        assert byp["ok"] is True
        assert byp["approved"] is True

        # 4) Conclave turn records NVIDIA provider/model and $0.00 cost while counting tokens
        mtg = await conclave.call_meeting(
            "reason",
            ["time"],
            "Verify NVIDIA Conclave",
            supervised=True,
            max_rounds=1,
            brain=brain,
        )
        assert mtg["token_usage"]["provider"] == "nvidia"
        assert mtg["token_usage"]["model"] == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert mtg["token_usage"]["est_usd"] == 0.0
        assert mtg["token_usage"]["tokens_in"] > 0
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_nvidia_429_fails_over_to_deepseek_and_confirmed_damage_uses_critical_deepseek(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-primary-key-123456")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-backup-critical-key-987654")

    provider_hits: list[str] = []
    fail_nvidia = True

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        body = json.loads(req.content.decode("utf-8"))
        if "integrate.api.nvidia.com" in url:
            provider_hits.append("nvidia")
            if fail_nvidia:
                return httpx.Response(429, json={"error": {"message": "Rate limit 40 RPM exceeded"}})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '<shade-stance stance="accept"/>Routine pulse on NVIDIA.'},
                        }
                    ],
                    "usage": {"prompt_tokens": 400, "completion_tokens": 24},
                },
            )
        provider_hits.append("deepseek")
        msg_blob = json.dumps(body.get("messages") or [])
        if "[SOVEREIGN OVERSIGHT AUDIT]" in msg_blob:
            content = json.dumps(
                {
                    "severity": "confirmed_damage",
                    "discipline_action": "censure",
                    "remediation_shades": ["death"],
                    "remediation_goal": "Inspect and repair syntax break immediately.",
                }
            )
        else:
            content = '<shade-stance stance="obey"/>Critical emergency handled on DeepSeek Flash.'
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 32},
            },
        )

    clock_val = [1000.0]
    brain = HybridBrain(
        {"nvidia_retry_429_attempts": 0, "provider_cooldown_s": 45.0},
        transport=httpx.MockTransport(_handler),
        monotonic_clock=lambda: clock_val[0],
        sleep_fn=lambda _d: _noop_sleep(),
    )

    try:
        # 1) NVIDIA 429 automatically fails over to DeepSeek and cools down NVIDIA
        r1 = await brain.respond("Status check during NVIDIA 429", include_history=False)
        assert r1.provider == "deepseek"
        assert r1.model == "deepseek-flash"
        assert brain.stats["nvidia_failures"] == 1
        assert brain.stats["provider_failovers"] == 1
        assert provider_hits == ["nvidia", "deepseek"]

        # While within 45s cooldown, next call skips NVIDIA directly to healthy DeepSeek
        provider_hits.clear()
        r2 = await brain.respond("Second check during cooldown", include_history=False)
        assert r2.provider == "deepseek"
        assert provider_hits == ["deepseek"]

        # Advance clock past 45s cooldown & restore NVIDIA -> back to $0 NVIDIA by default!
        clock_val[0] += 60.0
        fail_nvidia = False
        provider_hits.clear()
        r3 = await brain.respond("Normal turn after cooldown", include_history=False)
        assert r3.provider == "nvidia"
        assert r3.model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert provider_hits == ["nvidia"]

        # 2) Sovereign Oversight: minor_misuse stays on NVIDIA, confirmed_damage escalates to critical DeepSeek!
        hp = HeavenlyPrinciples(state_path=tmp_path / "hp_crit.json")
        parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parl_crit.json")
        conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conc_crit.jsonl")
        reg = ToolRegistry()

        async def _ok_read(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(ok=True, output="ok", summary="ok")

        reg.register(
            ToolSpec(
                name="fs_read",
                description="Read file",
                parameters={"type": "object", "properties": {}},
                tier=ToolTier.READ_ONLY,
                handler=_ok_read,
            )
        )

        auto = CelestiaAutonomyEngine(
            hp,
            conclave,
            state_dir=tmp_path / "auto_crit",
            brain=brain,
            tool_registry=reg,
        )
        assert parliament is not None

        # Write a broken Python file and record a mutating entry so Sovereign Oversight detects confirmed_damage
        broken_py = tmp_path / "broken_mod.py"
        broken_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
        auto.audit_ledger.record_action(
            shade_id="life",
            tool_name="fs_write",
            authorities=["app_studio"],
            args_preview=str(broken_py),
            ok=True,
            summary="wrote broken_mod.py",
            modified_paths=[str(broken_py)],
            mutating=True,
            source="autonomous_pulse",
        )

        provider_hits.clear()
        ov_res = await auto.run_sovereign_oversight_cycle(
            trigger="test_confirmed_damage",
            brain=brain,
            registry=reg,
            workspace_path=str(tmp_path),
        )
        assert ov_res["ok"] is True
        assert len(ov_res["remediations"]) == 1
        assert ov_res["remediations"][0]["critical_provider_used"] == "deepseek"
        # Both _refine_finding_with_hp and remediation decree routed straight to critical DeepSeek!
        assert provider_hits and all(p == "deepseek" for p in provider_hits)
    finally:
        await brain.close()


async def _noop_sleep() -> None:
    return None
