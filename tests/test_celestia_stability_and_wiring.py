from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from core.bus import Event, EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.memory import MemoryStore
from core.ouroboros import OuroborosEngine
from core.providers import stream_openai_compat
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.state import CompanionState
from core.tools.registry import ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app


class _KeepAliveOnlyStream(httpx.AsyncByteStream):
    """Simulates a stalled OpenAI-compatible SSE stream emitting only keep-alive comments."""

    async def __aiter__(self):
        while True:
            yield b": keep-alive\n\n"
            await asyncio.sleep(0.03)


class _HangingBrain:
    """Fake cloud-enabled brain whose streaming and non-streaming calls hang forever."""

    class config:
        primary_provider = "nvidia"
        nvidia_model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
        nvidia_fast_model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
        nvidia_nano_model = "nvidia/nemotron-3.5-super-vl-120b-a12b"

    def _ordered_cloud_providers(self) -> list[str]:
        return ["nvidia"]

    def _resolve_provider_api_key(self, provider: str) -> str:
        return "nvapi-fake-test-key"

    async def respond_with_tools(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(60.0)

    async def respond(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(60.0)


@pytest.mark.asyncio
async def test_stream_openai_compat_raises_read_timeout_on_keepalive_only_stall() -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_KeepAliveOnlyStream(),
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            async for _ev in stream_openai_compat(
                client,
                base_url="https://integrate.api.nvidia.com/v1/chat/completions",
                headers={"Authorization": "Bearer test"},
                payload={"model": "test", "messages": [{"role": "user", "content": "hi"}]},
                timeout_s=0.15,
                provider="nvidia",
                stream=True,
                max_retries=0,
            ):
                pass


@pytest.mark.asyncio
async def test_conclave_turn_timeout_falls_back_cleanly(tmp_path: Path) -> None:
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    conclave._turn_timeout_s = 0.12
    conclave._accord_timeout_s = 0.12

    mtg = await conclave.call_meeting(
        "reason",
        ["time"],
        "Verify invariants under stalled provider",
        supervised=True,
        max_rounds=1,
        brain=_HangingBrain(),
    )
    assert mtg["status"] == "completed"
    assert len(mtg["transcript"]) == 2
    assert (tmp_path / "conclaves.jsonl").is_file()
    await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_autonomy_conclave_and_shade_pulse_enforce_timeout_ceilings(tmp_path: Path) -> None:
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=ToolRegistry(),
        bus=bus,
        shade_pulse_timeout_s=0.1,
        conclave_tick_timeout_s=0.1,
    )

    async def _hang_meeting(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(30.0)
        return {}

    async def _hang_shade(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(30.0)
        return {}

    conclave.call_meeting = _hang_meeting  # type: ignore[method-assign]
    hp.invoke_shade = _hang_shade  # type: ignore[method-assign]

    cc_res = await auto.run_autonomous_conclave_tick(force=True, caller_id="reason", invitee_ids=["time"])
    assert cc_res["ok"] is False
    assert cc_res["timed_out"] is True
    assert cc_res["status"] == "timed_out"

    pl_res = await auto.run_shade_autonomy_tick(force=True, shade_id="reason")
    assert pl_res["ok"] is False
    assert pl_res["timed_out"] is True
    assert auto._running_pulse is False
    await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_autonomy_wakes_on_immune_fault_cluster_and_healed(tmp_path: Path) -> None:
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=ToolRegistry(), bus=bus)
    auto.attach_bus(bus)

    await bus.publish(
        Event(topic="immune.fault_cluster", payload={"signature": "sqlite_busy_cluster"}, source="immune")
    )
    await bus.drain(timeout=1.0)
    assert auto._urgent_oversight is True
    assert auto._urgent_conclave_event is not None
    assert auto._urgent_conclave_event[0] == "immune_incident"
    assert "sqlite_busy_cluster" in auto._urgent_conclave_event[1]

    auto._urgent_oversight = False
    auto._last_event_wake_mono = 0.0
    await bus.publish(Event(topic="immune.healed", payload={"healed_count": 1}, source="immune"))
    await bus.drain(timeout=1.0)
    assert auto._urgent_oversight is True
    await bus.shutdown(timeout=1.0)


def test_ws_events_subscribes_parliament_and_economy_topics(tmp_path: Path) -> None:
    bus = EventBus()
    mem = MemoryStore(db_path=tmp_path / "ws_topics.db")
    mem.initialize()
    try:
        wctx = WorkbenchContext(
            bus=bus,
            state=CompanionState(),
            memory=mem,
            repo_root=tmp_path,
            web_dist_dir=tmp_path / "dist",
        )
        client = TestClient(build_workbench_app(wctx))
        with client.websocket_connect("/ws/events") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert "celestia.parliament.*" in hello["topics"]
            assert "celestia.economy.*" in hello["topics"]
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_ouroboros_phase2_records_champion_fitness_score(tmp_path: Path) -> None:
    class _StubEvolver:
        def evolve_domain(self, domain: str, **_kwargs: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "domain": domain,
                "promoted": True,
                "champion": {"id": "g_1", "generation": 1, "fitness_score": 89.5},
            }

    engine = OuroborosEngine(
        cycles_path=tmp_path / "ouroboros.json",
        prompt_evolver=_StubEvolver(),
    )
    res = await engine.run_cycle(trigger="test")
    details = res["phases"]["evolve"]["details"]
    assert details
    assert details[0]["fitness"] == 89.5
