from __future__ import annotations

import asyncio
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import Event, EventBus
from core.celestia_arena import SimulationArena
from core.celestia_jobs import CelestiaJobRegistry
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, build_workbench_app


class _FakeStreamingBrain:
    """Minimal brain double that exercises stream_mode + on_text_delta streaming."""

    def __init__(self, delay_s: float = 0.0, reply_prefix: str = "Logos response") -> None:
        self.delay_s = delay_s
        self.reply_prefix = reply_prefix
        self.calls: list[dict[str, Any]] = []

    def _ordered_cloud_providers(self) -> list[str]:
        return ["fake_cloud"]

    async def respond_with_tools(
        self,
        prompt: str,
        context: Any = None,
        *,
        on_text_delta: Any = None,
        on_reasoning_delta: Any = None,
        allow_tools: bool = True,
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "prompt": prompt,
                "stream_mode": getattr(context, "stream_mode", False),
                "allow_tools": allow_tools,
            }
        )
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if callable(on_reasoning_delta):
            on_reasoning_delta("analyzing invariants...")
        chunks = [f"{self.reply_prefix}: ", "verified ", "ok."]
        full = ""
        for ch in chunks:
            full += ch
            if callable(on_text_delta):
                on_text_delta(ch)
        return SimpleNamespace(
            text=full,
            bubble=full,
            provider="fake_cloud",
            model="fake-stream-v1",
            tool_calls=[],
            tool_traces=[],
            pending_approval=None,
            cancelled=False,
            prompt_tokens=80,
            completion_tokens=20,
            usage={},
        )

    async def respond(self, prompt: str, context: Any = None, **kwargs: Any) -> Any:
        return await self.respond_with_tools(prompt, context=context, **kwargs)


class _FakeReasoner:
    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self._runs: list[dict[str, Any]] = []

    async def reason(
        self,
        problem: str,
        *,
        branches: int = 3,
        depth: int = 2,
        verify_code: bool = True,
        on_artifact: Any = None,
        run_id: str | None = None,
        cancel_event: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        run = {
            "run_id": run_id or f"tot_{len(self._runs) + 1}",
            "problem": problem,
            "winner_id": "b1",
            "confidence": 92,
            "synthesis_md": f"Synthesis for {problem}",
            "nodes": [{"id": "b1", "title": "Primary", "score": 92, "depth": 1}],
            "edges": [],
            "duration_ms": 12,
        }
        self._runs.insert(0, run)
        return run

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._runs[:limit]


class _FakeArena:
    def __init__(self) -> None:
        self._runs: list[dict[str, Any]] = []

    async def stress_test(
        self,
        target: str,
        *,
        kind: str = "architecture",
        test_code: str = "",
        on_artifact: Any = None,
        run_id: str | None = None,
        cancel_event: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        run = {
            "run_id": run_id or f"arena_{len(self._runs) + 1}",
            "target": target,
            "kind": kind,
            "verdict": "HARDENED",
            "confidence": 89,
            "blue_defense": "Blue guarantees invariants.",
            "red_attack": "Red probed race windows.",
            "blue_summary": "Blue guarantees invariants.",
            "red_summary": "Red probed race windows.",
            "vulnerabilities": [],
            "hardening_patches": [],
            "summary_md": "Verdict: **HARDENED**",
        }
        self._runs.insert(0, run)
        return run

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._runs[:limit]


class _FakeOuroboros:
    def __init__(self) -> None:
        self.cycles = 0

    async def run_cycle(self, *, trigger: str = "manual", workspace_path: str = "", **_: Any) -> dict[str, Any]:
        self.cycles += 1
        return {"ok": True, "cycle_id": f"cyc_{self.cycles}", "trigger": trigger}

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "total_cycles": self.cycles}


def _make_wctx(
    tmp_path: Path,
    *,
    brain: Any = None,
    reasoner: Any = None,
    arena: Any = None,
    ouroboros: Any = None,
) -> tuple[WorkbenchContext, MemoryStore, EventBus]:
    bus = EventBus()
    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt)
    state = SimpleNamespace(
        trust_mode="full_auto",
        active_thread_id="default",
        mood="chill",
        personality="normal",
        outfit="casual",
        dnd_mode=False,
        compact_overlay_mode=False,
        privacy_mode=False,
        snark_locked=False,
        token_optimizer=opt,
        heavenly_principles=hp,
        shade_conclave=conclave,
    )
    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        brain=brain,
        celestia_reasoner=reasoner or _FakeReasoner(),
        simulation_arena=arena or _FakeArena(),
        ouroboros_engine=ouroboros or _FakeOuroboros(),
        token_optimizer=opt,
        heavenly_principles=hp,
        shade_conclave=conclave,
        repo_root=tmp_path,
    )
    return wctx, mem, bus


@pytest.mark.asyncio
async def test_job_registry_lifecycle_and_cancel_terminal_lock() -> None:
    bus = EventBus()
    seen: list[tuple[str, dict[str, Any]]] = []
    bus.subscribe("celestia.job.*", lambda ev: seen.append((ev.topic, dict(ev.payload))))

    reg = CelestiaJobRegistry(bus=bus)
    job = reg.create_job(kind="chamber", label="Chamber · Logos", entity_id="reason", run_id="run_lock_1")
    assert job.phase == "connecting"

    reg.update_phase(job.run_id, "thinking", status_detail="Analyzing...")
    reg.append_delta(job.run_id, text_delta="Hello ")
    reg.append_delta(job.run_id, text_delta="world", thinking_delta="step 1")
    reg.record_tool(job.run_id, "read_file", status="ok")

    snap = job.to_snapshot()
    assert snap["stream_text"] == "Hello world"
    assert snap["stream_thinking"] == "step 1"
    assert len(snap["traces"]) == 1

    # Cancel immediately locks terminal state and signals cancel_event
    cancel_res = reg.cancel(job.run_id)
    assert cancel_res["ok"] is True
    assert cancel_res["cancelled"] is True
    assert job.cancel_event.is_set()
    assert job.phase == "cancelled"

    # Late worker thread attempting to finish or fail MUST NOT resurrect the cancelled job
    assert reg.finish(job.run_id, {"reply": "too late"}) is False
    assert reg.fail(job.run_id, "late error") is False
    assert job.phase == "cancelled"
    assert job.result is None

    await asyncio.sleep(0.02)
    topics = [t for t, _ in seen]
    assert "celestia.job.started" in topics
    assert "celestia.job.cancelled" in topics
    assert "celestia.job.finished" not in topics


@pytest.mark.asyncio
async def test_job_registry_runaway_ceiling_times_out() -> None:
    bus = EventBus()
    failed_events: list[dict[str, Any]] = []
    bus.subscribe("celestia.job.failed", lambda ev: failed_events.append(dict(ev.payload)))

    reg = CelestiaJobRegistry(bus=bus)
    job = reg.create_job(kind="tot", label="Runaway ToT", run_id="run_timeout_1")

    async def _hang(_job: Any) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {"ok": True}

    task = reg.spawn(job, _hang, ceiling_s=0.06)
    await task
    await asyncio.sleep(0.02)

    assert job.phase == "timed_out"
    assert job.cancel_event.is_set()
    assert job.error and ("ceiling" in job.error.lower() or "timed out" in job.error.lower())
    assert len(failed_events) == 1
    assert failed_events[0]["phase"] == "timed_out"


@pytest.mark.asyncio
async def test_job_registry_bus_mirroring_partial_data() -> None:
    bus = EventBus()
    reg = CelestiaJobRegistry(bus=bus)

    dec_job = reg.create_job(kind="decree", label="Decree", run_id="run_dec_1")
    tot_job = reg.create_job(kind="tot", label="ToT", run_id="run_tot_1")
    arn_job = reg.create_job(kind="arena", label="Arena", run_id="run_arn_1")
    our_job = reg.create_job(kind="ouroboros", label="Ouroboros", run_id="run_our_1")

    bus.emit_nowait(
        Event(
            topic="celestia.shade.decree_stage_started",
            payload={"run_id": "run_dec_1", "decree_id": "dec_99", "stage_index": 0, "shade_id": "reason", "total_stages": 2},
        )
    )
    bus.emit_nowait(
        Event(
            topic="celestia.shade.decree_stage",
            payload={"run_id": "run_dec_1", "decree_id": "dec_99", "stage_index": 0, "shade_id": "reason", "text": "Plan ready"},
        )
    )
    bus.emit_nowait(
        Event(
            topic="celestia.tree.branch_done",
            payload={"run_id": "run_tot_1", "node": {"id": "n1", "title": "Branch A", "score": 91}},
        )
    )
    bus.emit_nowait(
        Event(
            topic="arena.role.done",
            payload={"run_id": "run_arn_1", "role": "blue", "summary": "Defense solid"},
        )
    )
    bus.emit_nowait(
        Event(
            topic="ouroboros.cycle.progress",
            payload={"run_id": "run_our_1", "phase": "synthesize"},
        )
    )
    await asyncio.sleep(0.05)

    assert dec_job.partial_data.get("decree_id") == "dec_99"
    assert len(dec_job.partial_data.get("stages", [])) == 1
    assert len(tot_job.partial_data.get("nodes", [])) == 1
    assert arn_job.partial_data.get("blue_done") is True
    assert our_job.phase == "cycle_phase"


@pytest.mark.asyncio
async def test_conclave_prepare_meeting_zero_404_and_turn_delta_streaming(tmp_path: Path) -> None:
    bus = EventBus()
    events: list[tuple[str, dict[str, Any]]] = []
    bus.subscribe("celestia.meeting.*", lambda ev: events.append((ev.topic, dict(ev.payload))))

    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    mgr = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt)

    handle = mgr.prepare_meeting(
        caller_id="reason",
        invitee_ids=["space"],
        topic="Zero-404 live streaming check",
        supervised=True,
        run_id="run_cnc_1",
    )
    mid = handle.meeting_id

    # Immediately visible in get_meeting and query_meetings BEFORE call_meeting starts
    live_snap = mgr.get_meeting(mid)
    assert live_snap is not None
    assert live_snap["id"] == mid
    assert live_snap["status"] == "inviting"
    listed = mgr.query_meetings(limit=10)
    assert any(m["id"] == mid for m in listed["meetings"])

    # Live intervention queues cleanly instead of failing with 404
    iv_res = await mgr.intervene_in_meeting(mid, action="speak", statement="Prioritize latency")
    assert iv_res["ok"] is True
    assert iv_res.get("live_queued") is True

    # Run conclave with streaming fake brain and verify turn_delta + monotonic turn_seq
    brain = _FakeStreamingBrain(reply_prefix="Conclave turn")
    record = await mgr.call_meeting(
        caller_id="reason",
        invitee_ids=["space"],
        topic="Zero-404 live streaming check",
        supervised=True,
        max_rounds=1,
        brain=brain,
        prepared_handle=handle,
        run_id="run_cnc_1",
    )
    await asyncio.sleep(0.05)
    assert record["id"] == mid
    assert len(record["transcript"]) >= 1
    assert any(c["stream_mode"] is True for c in brain.calls)

    topics = [t for t, _ in events]
    assert "celestia.meeting.invite" in topics
    assert "celestia.meeting.speaker_started" in topics
    assert "celestia.meeting.turn_delta" in topics
    assert "celestia.meeting.turn" in topics

    turn_seqs = [p.get("turn_seq") for t, p in events if t == "celestia.meeting.turn"]
    assert all(isinstance(s, int) and s >= 1 for s in turn_seqs)
    assert turn_seqs == sorted(turn_seqs)


@pytest.mark.asyncio
async def test_simulation_arena_returns_both_field_pairs_and_emits_role_done(tmp_path: Path) -> None:
    bus = EventBus()
    role_events: list[dict[str, Any]] = []
    bus.subscribe("arena.role.done", lambda ev: role_events.append(dict(ev.payload)))

    arena = SimulationArena(brain=None, bus=bus, arena_path=tmp_path / "arena.json")
    res = await arena.stress_test(
        "Rate limiter with token bucket",
        kind="architecture",
        run_id="run_arena_dual",
    )
    await asyncio.sleep(0.05)
    assert res["blue_defense"]
    assert res["red_attack"]
    assert res["blue_summary"] == res["blue_defense"]
    assert res["red_summary"] == res["red_attack"]
    roles_seen = {e.get("role") for e in role_events}
    assert roles_seen == {"blue", "red"}


def test_web_server_async_202_jobs_cancel_and_ws_events(tmp_path: Path) -> None:
    brain = _FakeStreamingBrain(reply_prefix="Streamed Shade")
    wctx, mem, _bus = _make_wctx(
        tmp_path,
        brain=brain,
        reasoner=_FakeReasoner(delay_s=0.05),
    )
    try:
        app = build_workbench_app(wctx)
        with TestClient(app) as client:
            # 1. Async Shade invoke returns 202 and completes into /api/celestia/jobs
            r = client.post(
                "/api/shades/logos/invoke",
                json={"task": "Check streaming", "async_mode": True, "run_id": "run_sh_1"},
            )
            assert r.status_code == 202
            body = r.json()
            assert body["ok"] is True
            assert body["accepted"] is True
            assert body["run_id"] == "run_sh_1"

            # Wait briefly for background job completion
            done_snap = None
            for _ in range(40):
                jr = client.get("/api/celestia/jobs")
                assert jr.status_code == 200
                jobs = jr.json()["jobs"]
                match = next((j for j in jobs if j["run_id"] == "run_sh_1"), None)
                if match and match["phase"] == "completed":
                    done_snap = match
                    break
                time.sleep(0.05)
            assert done_snap is not None
            assert "Streamed Shade" in str(done_snap.get("stream_text") or (done_snap.get("result") or {}).get("reply", ""))

            # 2. Async Decree returns 202 with decree_id + pipeline
            dr = client.post(
                "/api/shades/decree",
                json={"goal": "Verify async decree", "shade_ids": ["reason"], "async_mode": True, "run_id": "run_dec_ws"},
            )
            assert dr.status_code == 202
            dbody = dr.json()
            assert dbody["accepted"] is True
            assert dbody["decree_id"]
            assert dbody["pipeline"] == ["reason"]

            # 3. Async Conclave returns 202 with immediate non-404 meeting_id
            cr = client.post(
                "/api/shades/meetings/call",
                json={
                    "caller_id": "reason",
                    "invitee_ids": ["space"],
                    "topic": "Async conclave smoke",
                    "max_rounds": 1,
                    "async_mode": True,
                    "run_id": "run_cnc_ws",
                },
            )
            assert cr.status_code == 202
            mid = cr.json()["meeting_id"]
            assert mid
            gm = client.get(f"/api/shades/meetings/{mid}")
            assert gm.status_code == 200
            assert gm.json()["meeting"]["id"] == mid

            # 4. Async ToT + Arena + Ouroboros return 202; Sync default still returns 200
            tr = client.post(
                "/api/celestia/reason",
                json={"problem": "Async ToT", "async_mode": True, "run_id": "run_tot_202"},
            )
            assert tr.status_code == 202
            assert tr.json()["run_id"] == "run_tot_202"

            tr_sync = client.post("/api/celestia/reason", json={"problem": "Sync ToT"})
            assert tr_sync.status_code == 200
            assert tr_sync.json()["result"]["problem"] == "Sync ToT"

            ar = client.post(
                "/api/celestia/arena/run",
                json={"target": "Async Arena", "async_mode": True, "run_id": "run_arn_202"},
            )
            assert ar.status_code == 202

            our = client.post(
                "/api/ouroboros/cycle",
                json={"trigger": "manual", "async_mode": True, "run_id": "run_our_202"},
            )
            assert our.status_code == 202

            # 5. Cancel endpoint works on active job
            slow = client.post(
                "/api/celestia/reason",
                json={"problem": "Cancel me", "async_mode": True, "run_id": "run_cancel_me"},
            )
            assert slow.status_code == 202
            can = client.post("/api/celestia/jobs/run_cancel_me/cancel")
            assert can.status_code == 200
            assert can.json()["ok"] is True

            # 6. /ws/events hello handshake + ping/pong keepalive
            with client.websocket_connect("/ws/events") as ws:
                hello = ws.receive_json()
                assert hello["type"] == "hello"
                assert "celestia.job.*" in hello["topics"]
                assert "celestia.stream.*" in hello["topics"]
                ws.send_text("ping")
                pong = ws.receive_json()
                assert pong["type"] == "pong"
    finally:
        mem.close()
