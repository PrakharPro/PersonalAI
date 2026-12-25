from __future__ import annotations

import ast
import asyncio
import json
import math
import os
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core import computer_use, vision
from core.computer_use import ComputerUseAgent, register_computer_use_tools
from core.governor import ComputeGovernor, register_governor_tools
from core.sentinel import CapabilitySentinel, register_sentinel_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app


# ---------------------------------------------------------------------------
# 1. core/governor.py hardening
# ---------------------------------------------------------------------------


def test_governor_constructor_and_input_validation(tmp_path: Path) -> None:
    for bad_path in (None, "", "   ", True, 123, "bad\x00state.json"):
        with pytest.raises(ValueError):
            ComputeGovernor(state_path=bad_path)  # type: ignore[arg-type]

    for bad_entries in (0, -5, True, "16", None, 16.5):
        with pytest.raises(ValueError):
            ComputeGovernor(state_path=tmp_path / "gov.json", max_cache_entries=bad_entries)  # type: ignore[arg-type]

    gov = ComputeGovernor(state_path=tmp_path / "gov.json")

    for bad_prov in (None, "", "   ", 123):
        assert gov.record_rate_limit(bad_prov)["ok"] is False  # type: ignore[arg-type]

    for bad_retry in (math.nan, math.inf, 0.0, -5.0, True, "60", None):
        res = gov.record_rate_limit("gemini", retry_after_s=bad_retry)  # type: ignore[arg-type]
        assert res["ok"] is False

    # cache_set must reject invalid ttl_s and est_cost_saved_usd so _est_usd_saved is never poisoned with NaN
    for bad_ttl in (math.nan, math.inf, 0.0, -1.0, True, "10", None):
        with pytest.raises(ValueError):
            gov.cache_set("k", "v", ttl_s=bad_ttl)  # type: ignore[arg-type]

    for bad_saved in (math.nan, math.inf, -0.01, True, "0.5", None):
        with pytest.raises(ValueError):
            gov.cache_set("k", "v", ttl_s=10.0, est_cost_saved_usd=bad_saved)  # type: ignore[arg-type]

    gov.cache_set("valid", {"ok": True}, ttl_s=60.0, est_cost_saved_usd=0.02)
    assert gov.cache_get("valid") == {"ok": True}
    assert math.isfinite(gov.get_status()["cache"]["est_usd_saved"])
    assert gov.get_status()["cache"]["est_usd_saved"] >= 0.02

    # configure rejects non-str / blank / unknown mode and invalid daily_budget_usd
    for bad_mode in ("", "   ", "bogus", 123, True):
        assert gov.configure(mode=bad_mode)["ok"] is False  # type: ignore[arg-type]

    for bad_budget in (math.nan, math.inf, -1.0, True, "5"):
        assert gov.configure(daily_budget_usd=bad_budget)["ok"] is False  # type: ignore[arg-type]

    # select_execution_tier rejects invalid daily_spend_usd and string available_providers
    for bad_spend in (math.nan, math.inf, -1.0, True, "1.0"):
        with pytest.raises(ValueError):
            gov.select_execution_tier("interactive", daily_spend_usd=bad_spend)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        gov.select_execution_tier("interactive", available_providers="ollama")  # type: ignore[arg-type]


def test_governor_save_state_cleans_up_tmp_on_replace_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = tmp_path / "gov_atomic.json"
    gov = ComputeGovernor(state_path=state_path)

    def _boom(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        gov.configure(mode="eco")

    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_governor_guards_corrupt_cooldown_and_telemetry(tmp_path: Path) -> None:
    state_path = tmp_path / "gov_corrupt.json"
    state_path.write_text(
        json.dumps(
            {
                "mode": "balanced",
                "daily_budget_usd": "nan",
                "provider_limits": {
                    "gemini": {"cooldown_until": "not-a-number", "hits": 1},
                    "openai": {"cooldown_until": True, "hits": 2},
                },
            }
        ),
        encoding="utf-8",
    )
    gov = ComputeGovernor(state_path=state_path)
    assert gov.daily_budget_usd == 5.0
    assert gov.is_provider_available("gemini") is True
    assert gov.is_provider_available("openai") is True

    class _BadTelemetry:
        def get_analytics(self, *, hours: float = 24.0) -> dict[str, Any]:
            _ = hours
            return {"total_cost_usd": float("nan")}

    st = gov.get_status(telemetry_engine=_BadTelemetry())
    assert st["daily_spend_usd"] == 0.0


async def test_governor_tools_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        register_governor_tools(None)  # type: ignore[arg-type]

    gov = ComputeGovernor(state_path=tmp_path / "gov_tools.json")
    reg = ToolRegistry()
    register_governor_tools(reg, gov)
    ctx = ToolContext(registry=reg)

    for bad_budget in ("bad", "nan", "inf", -1, True):
        res = await reg.execute("governor_configure", {"daily_budget_usd": bad_budget}, ctx)
        assert not res.ok
        assert json.loads(res.output)["ok"] is False

    res_mode = await reg.execute("governor_configure", {"mode": 123}, ctx)
    assert not res_mode.ok
    assert json.loads(res_mode.output)["ok"] is False


# ---------------------------------------------------------------------------
# 2. core/sentinel.py hardening
# ---------------------------------------------------------------------------


def test_sentinel_validation_and_atomic_save_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_path in (None, "", "   ", True, 123, "bad\x00history.json"):
        with pytest.raises(ValueError):
            CapabilitySentinel(history_path=bad_path)  # type: ignore[arg-type]

    sen = CapabilitySentinel(history_path=tmp_path / "sentinel.json")
    for bad_limit in (0, -1, True, "5", None, 2.5):
        with pytest.raises(ValueError):
            sen.get_history(limit=bad_limit)  # type: ignore[arg-type]

    def _boom(_src: Any, _dst: Any) -> None:
        raise OSError("simulated sentinel replace error")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated sentinel replace error"):
        sen._save_history_unlocked()

    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


async def test_sentinel_probe_none_guards_and_gather_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sen = CapabilitySentinel(history_path=tmp_path / "sentinel_probes.json")

    class _NoneEvolver:
        def get_status(self) -> Any:
            return None

    res_none = await sen._probe_prompt_evolver(_NoneEvolver())
    assert res_none["ok"] is False

    class _MissingDomainEvolver:
        def get_status(self) -> dict[str, Any]:
            return {"champions": [{"fitness_score": 1.0}, {"domain": "coding", "fitness_score": "nan"}]}

    res_dom = await sen._probe_prompt_evolver(_MissingDomainEvolver())
    assert res_dom["ok"] is False
    assert res_dom["score"] == 0.0

    class _BadToolRegistry:
        def get_openai_tools(self, *, scope: str = "chat") -> list[dict[str, Any]]:
            _ = scope
            return [{"function": {}}, {"function": {"name": "fs_read"}}]

    res_reg = await sen._probe_tool_registry(_BadToolRegistry())
    assert res_reg["ok"] is False

    class _NullImmune:
        def check_health(self) -> dict[str, Any]:
            return {"health_score": None}

    class _NanImmune:
        def check_health(self) -> dict[str, Any]:
            return {"health_score": float("nan")}

    assert (await sen._probe_immune_health(_NullImmune()))["ok"] is True
    assert (await sen._probe_immune_health(_NanImmune()))["ok"] is False

    async def _explode_probe(_imm: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected probe crash")

    monkeypatch.setattr(sen, "_probe_immune_health", _explode_probe)
    suite = await sen.run_suite()
    assert suite["total"] == 6
    assert suite["passed"] == 5
    assert suite["failed"] == 1
    assert suite["ok"] is False
    imm_probe = next(p for p in suite["probes"] if p["name"] == "immune_health")
    assert imm_probe["ok"] is False
    assert "unexpected probe crash" in imm_probe["detail"]


async def test_sentinel_tools_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        register_sentinel_tools(None)  # type: ignore[arg-type]

    sen = CapabilitySentinel(history_path=tmp_path / "sentinel_tools.json")
    reg = ToolRegistry()
    register_sentinel_tools(reg, sen)
    ctx = ToolContext(registry=reg)

    for bad_lim in ("abc", True, 0, -3, 1.5):
        res = await reg.execute("sentinel_history", {"limit": bad_lim}, ctx)
        assert not res.ok
        assert json.loads(res.output)["ok"] is False


# ---------------------------------------------------------------------------
# 3. core/computer_use.py hardening
# ---------------------------------------------------------------------------


def test_computer_use_agent_init_validation() -> None:
    for bad_delay in (math.nan, math.inf, -0.1, True, "0.2", None):
        with pytest.raises(ValueError):
            ComputerUseAgent(post_act_delay_s=bad_delay)  # type: ignore[arg-type]


async def test_computer_use_default_observe_and_act_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import vision_som
    from core.tools import gui_tools, web_tools

    class _FakeCap:
        hwnd = 42
        process = "test.exe"
        target_title = "Test"
        width = 100
        height = 80
        b64_jpeg = ""
        raw_bytes = b""

    monkeypatch.setattr(vision, "capture_screen_on_demand", lambda **_kw: _FakeCap())

    async def _uia_boom(**_kw: Any) -> list[Any]:
        raise RuntimeError("UIA unavailable")

    monkeypatch.setattr(vision_som, "enumerate_uia_elements", _uia_boom)
    obs = await computer_use._default_observe(1, 42)
    assert obs["elements"] == []
    assert obs["hwnd"] == 42

    # None capture must raise RuntimeError
    monkeypatch.setattr(vision, "capture_screen_on_demand", lambda **_kw: None)
    with pytest.raises(RuntimeError, match="no frame"):
        await computer_use._default_observe(1, 42)

    # _default_act guards non-mapping plan, bad wait seconds, and handler exceptions
    ctx = ToolContext()
    assert (await computer_use._default_act("not-a-dict", {}, ctx))["ok"] is False  # type: ignore[arg-type]

    for bad_sec in ("bad", math.nan, True):
        res_wait = await computer_use._default_act({"action": "wait", "seconds": bad_sec}, {}, ctx)
        assert res_wait["ok"] is True

    async def _gui_boom(_args: dict[str, Any], _ctx: ToolContext) -> Any:
        raise RuntimeError("gui exploded")

    monkeypatch.setattr(gui_tools, "_handle_gui_act", _gui_boom)
    res_gui = await computer_use._default_act({"action": "click", "x": 10, "y": 10}, {}, ctx)
    assert res_gui["ok"] is False
    assert "gui exploded" in res_gui["error"]

    async def _rpc_boom(_ctx: ToolContext, _act: str, _args: dict[str, Any]) -> Any:
        raise RuntimeError("rpc exploded")

    monkeypatch.setattr(web_tools, "_call_browser_rpc", _rpc_boom)
    res_rpc = await computer_use._default_act({"action": "browser_click"}, {}, ctx)
    assert res_rpc["ok"] is False
    assert "rpc exploded" in res_rpc["error"]


async def test_computer_use_run_task_and_tools_error_handling() -> None:
    agent = ComputerUseAgent(post_act_delay_s=0.0)

    for bad_steps in (0, -1, True, "3", None):
        res = await agent.run_task("click ok", max_steps=bad_steps)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["status"] == "error"

    for bad_hwnd in (0, -5, True, "12"):
        res = await agent.run_task("click ok", target_hwnd=bad_hwnd)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["status"] == "error"

    class _CrashingBrain:
        async def plan_step(self, _payload: dict[str, Any], _obs: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("planner crashed")

    async def _good_obs(_step: int, _hwnd: int | None) -> dict[str, Any]:
        return {"elements": [], "ocr_text": "", "image_b64": ""}

    res_plan_err = await agent.run_task(
        "test crash",
        max_steps=2,
        brain=_CrashingBrain(),
        observe_fn=_good_obs,
    )
    assert res_plan_err["ok"] is False
    assert res_plan_err["status"] == "error"
    assert "planner crashed" in res_plan_err["summary"]
    assert "<!DOCTYPE html>" in res_plan_err["replay_html"]

    class _NoneBrain:
        def plan_step(self, _payload: dict[str, Any], _obs: dict[str, Any]) -> Any:
            return None

    res_none_plan = await agent._plan_next_step("g", 1, {}, [], "", _NoneBrain())
    assert res_none_plan["done"] is True

    async def _bad_obs(_step: int, _hwnd: int | None) -> Any:
        raise RuntimeError("screen capture lost")

    res_obs_err = await agent.run_task("test obs crash", max_steps=2, observe_fn=_bad_obs)
    assert res_obs_err["ok"] is False
    assert res_obs_err["status"] == "error"
    assert "screen capture lost" in res_obs_err["summary"]

    with pytest.raises(ValueError):
        register_computer_use_tools(None)  # type: ignore[arg-type]

    reg = ToolRegistry()
    register_computer_use_tools(reg, agent)
    ctx = ToolContext(registry=reg)
    assert not (await reg.execute("desktop_agent_run", {"goal": "x", "target_hwnd": True}, ctx)).ok
    assert not (await reg.execute("desktop_agent_run", {"goal": "x", "max_steps": True}, ctx)).ok
    assert not (await reg.execute("desktop_agent_run", {"goal": "x", "max_steps": 0}, ctx)).ok


# ---------------------------------------------------------------------------
# 4. core/vision.py hardening
# ---------------------------------------------------------------------------


async def test_vision_gather_degradation_and_ocr_error_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import vision_som

    class _FakeCap:
        hwnd = 7
        process = "p"
        target_title = "T"
        origin_x = 0
        origin_y = 0
        scale_x = 1.0
        scale_y = 1.0
        width = 32
        height = 24
        b64_jpeg = ""
        raw_bytes = b"img"

    seen_hwnds: list[int | None] = []

    def _fake_capture(*, target_hwnd: int | None = None, **_kw: Any) -> _FakeCap:
        seen_hwnds.append(target_hwnd)
        return _FakeCap()

    async def _uia_fail(**_kw: Any) -> list[Any]:
        raise RuntimeError("UIA down")

    monkeypatch.setattr(vision, "capture_screen_on_demand", _fake_capture)
    monkeypatch.setattr(vision, "get_foreground_hwnd", lambda: 0)
    monkeypatch.setattr(vision_som, "enumerate_uia_elements", _uia_fail)
    monkeypatch.setattr(vision_som, "render_som_overlay", lambda *_a, **_kw: "ok_b64")

    # bool target_hwnd=True must NOT be treated as hwnd=1
    cap, elements, annotated = await vision.capture_annotated_som(target_hwnd=True)  # type: ignore[arg-type]
    assert cap is not None
    assert elements == []
    assert annotated == "ok_b64"
    assert seen_hwnds[-1] is None

    # None capture must raise RuntimeError
    monkeypatch.setattr(vision, "capture_screen_on_demand", lambda **_kw: None)
    with pytest.raises(RuntimeError, match="no frame"):
        await vision.capture_annotated_som()

    # OCR handles capture returning None and daemon raising RuntimeError
    if os.name == "nt":
        ocr_none = await vision.extract_screen_ocr(None)
        assert ocr_none["ok"] is False
        assert "failed" in ocr_none["error"].lower()

        async def _daemon_boom(_req: dict[str, Any], timeout_s: float = 8.0) -> dict[str, Any]:
            _ = timeout_s
            raise RuntimeError("daemon crashed")

        monkeypatch.setattr(vision_som, "request_warm_vision_daemon", _daemon_boom)
        ocr_err = await vision.extract_screen_ocr(b"jpeg-bytes")
        assert ocr_err["ok"] is False
        assert "daemon crashed" in ocr_err["error"]


# ---------------------------------------------------------------------------
# 5. core/web_server.py hardening
# ---------------------------------------------------------------------------


def test_web_server_governor_sovereign_baseline_and_mcp_bg_tasks(tmp_path: Path) -> None:
    class _FakeGovernor:
        def configure(self, **kw: Any) -> dict[str, Any]:
            mode = kw.get("mode")
            if mode is not None and mode not in ("apex", "balanced", "eco", "survival_offline"):
                return {"ok": False, "error": f"Invalid mode {mode!r}"}
            return {"ok": True, "mode": mode or "balanced"}

    class _FakeParliament:
        def configure_sovereign_baseline(
            self,
            *,
            per_run_soft_cap_tokens: int | None = None,
            daily_soft_cap_tokens: int | None = None,
        ) -> dict[str, Any]:
            return {
                "ok": True,
                "per_run_soft_cap_tokens": per_run_soft_cap_tokens,
                "daily_soft_cap_tokens": daily_soft_cap_tokens,
            }

        def evaluate_sovereign_threat(self) -> dict[str, Any]:
            return {"level": "low"}

    class _FakeMCPManager:
        def install_preset(self, preset_id: str, **_kw: Any) -> dict[str, Any]:
            return {"name": preset_id, "enabled": True}

        def add_server(self, name: str, **kw: Any) -> dict[str, Any]:
            return {"name": name, **kw}

        async def refresh_tools(self, _tools: Any) -> None:
            await asyncio.sleep(0)
            raise RuntimeError("simulated refresh failure")

    class _FakeTools:
        pass

    wctx = WorkbenchContext(
        compute_governor=_FakeGovernor(),
        celestia_parliament=_FakeParliament(),
        mcp_manager=_FakeMCPManager(),
        tools=_FakeTools(),
        config={"uploads_dir": str(tmp_path / "uploads")},
    )
    client = TestClient(build_workbench_app(wctx))

    # Governor config validation
    assert client.patch("/api/governor/config", json={"mode": "bogus"}).status_code == 400
    assert client.patch("/api/governor/config", json={"mode": "   "}).status_code == 400
    assert client.patch("/api/governor/config", json={"mode": 123}).status_code == 400
    assert client.patch("/api/governor/config", json={"mode": "eco"}).status_code == 200

    # Sovereign baseline strict int validation
    for bad_payload in (
        {"per_run_soft_cap_tokens": "abc"},
        {"per_run_soft_cap_tokens": True},
        {"daily_soft_cap_tokens": -10},
    ):
        resp = client.patch("/api/shades/parliament/sovereign-baseline", json=bad_payload)
        assert resp.status_code == 400, f"{bad_payload} -> {resp.status_code}"

    ok_resp = client.patch(
        "/api/shades/parliament/sovereign-baseline",
        json={"per_run_soft_cap_tokens": 1000, "daily_soft_cap_tokens": 5000},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["per_run_soft_cap_tokens"] == 1000

    # Tracked MCP refresh background tasks must swallow/log exceptions cleanly
    r_inst = client.post("/api/mcp/install", json={"preset_id": "demo_preset"})
    assert r_inst.status_code == 200
    r_add = client.post("/api/mcp/servers", json={"name": "demo_srv", "command": "npx"})
    assert r_add.status_code == 200


# ---------------------------------------------------------------------------
# 6. Dead unused import regression check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel_path", "forbidden_name"),
    [
        ("core/governor.py", "asyncio"),
        ("core/prompt_evolver.py", "Awaitable"),
        ("core/shades.py", "Iterable"),
        ("core/self_model.py", "ToolTier"),
        ("core/user_twin.py", "asyncio"),
        ("core/remote_bridge.py", "time"),
        ("core/projects/agy_policy.py", "os"),
        ("scripts/process_sprites.py", "math"),
    ],
)
def test_removed_unused_imports_stay_absent(rel_path: str, forbidden_name: str) -> None:
    tree = ast.parse(Path(rel_path).read_text(encoding="utf-8"), filename=rel_path)
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported.add(alias.asname or alias.name)
    assert forbidden_name not in imported


# ---------------------------------------------------------------------------
# 7. core/projects/orchestrator.py Windows extended-length path helper
# ---------------------------------------------------------------------------


def test_strip_win_extended_prefix() -> None:
    from core.projects.orchestrator import _strip_win_extended_prefix

    assert str(_strip_win_extended_prefix(Path(r"\\?\C:\foo\bar"))) == r"C:\foo\bar"
    assert str(_strip_win_extended_prefix(Path(r"\\?\UNC\server\share\dir"))) == r"\\server\share\dir"
    normal = Path(r"C:\normal\path")
    assert _strip_win_extended_prefix(normal) == normal
