from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.celestia_autonomy import AutonomyLoop, CelestiaAutonomyEngine, CelestiaBlackboard
from core.celestia_reflexes import ReflexAuditLog, ReflexEngine, TokenBudgetManager
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer


class _FakeArena:
    def __init__(
        self,
        *,
        runs: list[dict[str, Any]] | None = None,
        bus: EventBus | None = None,
        result_verdict: str = "HARDENED",
    ) -> None:
        self._runs = list(runs or [])
        self._bus = bus
        self._result_verdict = result_verdict
        self.stress_test_calls: list[dict[str, Any]] = []

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(reversed(self._runs[-limit:]))

    async def stress_test(self, target: str, *, kind: str = "code", run_id: str | None = None) -> dict[str, Any]:
        call = {"target": target, "kind": kind, "run_id": run_id}
        self.stress_test_calls.append(call)
        res = {
            "ok": True,
            "run_id": run_id or "fake_reprobe",
            "target": target,
            "kind": kind,
            "verdict": self._result_verdict,
            "probe_passed": self._result_verdict == "HARDENED",
        }
        self._runs.append(res)
        if self._bus is not None:
            await self._bus.publish(Event(topic="arena.finished", payload=dict(res), source="fake_arena"))
        return res


class _FakeSteward:
    def __init__(self) -> None:
        self.ledger: list[dict[str, Any]] = []

    def _record_ledger(
        self,
        *,
        ring: int,
        kind: str,
        title: str,
        summary: str,
        undoable: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rec = {
            "ring": ring,
            "kind": kind,
            "title": title,
            "summary": summary,
            "undoable": undoable,
            "metadata": dict(metadata or {}),
        }
        self.ledger.append(rec)
        return rec


@pytest.mark.asyncio
async def test_token_throttle_reflex_on_advisory_and_no_feedback_loop(tmp_path: Path) -> None:
    bus = EventBus()
    advisory_events: list[dict[str, Any]] = []
    throttle_events: list[dict[str, Any]] = []
    bus.subscribe("celestia.economy.advisory", lambda ev: advisory_events.append(dict(ev.payload)))
    bus.subscribe("celestia.reflex.token_throttled", lambda ev: throttle_events.append(dict(ev.payload)))

    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    opt.configure(prefer_cheapest_for_easy=False, dynamic_schema_pruning=False, tool_output_compression=False)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    mgr = TokenBudgetManager(hp=hp, token_optimizer=opt, bus=bus)
    engine = ReflexEngine(
        hp=hp,
        token_budget_manager=mgr,
        token_optimizer=opt,
        bus=bus,
        audit_path=tmp_path / "reflex_audit.jsonl",
    )
    await engine.start(run_initial_sync=False)
    try:
        # 1. Early approaching_soft_cap advisory must NOT throttle
        await bus.publish(
            Event(
                topic="celestia.economy.advisory",
                payload={
                    "target_shade_id": "reason",
                    "severity": "approaching_soft_cap",
                    "run_tokens": 50_000,
                    "daily_tokens": 490_000,
                    "per_run_soft_cap": 120_000,
                    "daily_soft_cap": 600_000,
                },
                source="shades",
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert mgr.throttled is False
        assert engine.audit_log.count(reflex_name="token_throttle") == 0

        # 2. Real HeavenlyPrinciples soft-cap breach triggers throttle + TokenOptimizer thrift levers
        hp.record_shade_token_usage(
            "life",
            input_tokens=140_000,
            cached_tokens=100_000,
            output_tokens=5_000,
            execution_source="private_accord",
            task="Heavy sweep",
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)

        assert mgr.throttled is True
        assert mgr.is_throttled("life") is True
        assert mgr.throttle_count == 1
        assert opt.prefer_cheapest_for_easy is True
        assert opt.dynamic_schema_pruning is True
        assert opt.tool_output_compression is True
        assert len(throttle_events) == 1
        assert throttle_events[0]["shade_id"] == "life"
        # Ensure throttle NEVER re-emits celestia.economy.advisory (no feedback loop)
        assert len(advisory_events) == 2  # initial approaching + real exceeded advisory only

        entries = engine.audit_log.list_entries(reflex_name="token_throttle", outcome="triggered")
        assert len(entries) == 1
        assert "life" in entries[0]["summary"]
    finally:
        await engine.stop()
        await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_token_throttle_reflex_via_state_sync_report_breach(tmp_path: Path) -> None:
    mgr = TokenBudgetManager()
    mgr.report_soft_cap_breach("space", daily_tokens=650_000, daily_cap=600_000, reason="Daily cap exceeded")
    assert mgr.has_soft_cap_breach() is True
    assert mgr.throttled is False

    engine = ReflexEngine(token_budget_manager=mgr, audit_path=tmp_path / "audit.jsonl")
    results = await engine.evaluate_state()
    assert len(results) == 1
    assert results[0]["reflex_name"] == "token_throttle"
    assert mgr.throttled is True
    assert mgr.is_throttled("space") is True

    status = mgr.get_status()
    assert status["throttled"] is True
    assert status["throttle_count"] == 1
    mgr.release_throttle("space")
    assert mgr.throttled is False


@pytest.mark.asyncio
async def test_blackboard_triage_reflex_assigns_available_domain_investigator(tmp_path: Path) -> None:
    bus = EventBus()
    assigned_events: list[dict[str, Any]] = []
    bus.subscribe("celestia.reflex.blackboard_assigned", lambda ev: assigned_events.append(dict(ev.payload)))

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    # Exile death so triage skips unavailable shades
    hp.exile_shade("death", reason="test unavailability")
    bb = CelestiaBlackboard(tmp_path / "bb.json", event_bus=bus)
    engine = ReflexEngine(hp=hp, blackboard=bb, bus=bus, audit_path=tmp_path / "audit.jsonl")
    await engine.start(run_initial_sync=False)
    try:
        # Low/normal finding must be ignored
        low_item = bb.post("reason", "Minor note", "Nothing urgent", kind="finding", priority="normal")
        # Economy soft-cap advisory finding must be ignored
        adv_item = bb.post(
            "economy",
            "Token Soft-Cap Advisory -> Reason (620,000 tok)",
            "Already tracked",
            kind="finding",
            priority="high",
        )
        # Non-finding high item must be ignored
        dir_item = bb.post("reason", "Directive note", "Do X", kind="directive", priority="high")
        # High git/workspace finding should auto-assign to 'space' (domain match)
        high_space = bb.post(
            "reason",
            "Dirty git worktree diff permission error",
            "Observed file path patch failure in repo workspace.",
            kind="finding",
            priority="high",
        )
        # Critical token/budget finding with target_shade_id='death' (exiled) should fall back to 'economy'
        crit_econ = bb.post(
            "reason",
            "Runaway token spend exceeding daily budget cap",
            "Cost and quota alert",
            kind="finding",
            target_shade_id="death",
            priority="critical",
        )

        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)

        assert bb.get_item(low_item["id"])["status"] == "open"
        assert bb.get_item(adv_item["id"])["status"] == "open"
        assert bb.get_item(dir_item["id"])["status"] == "open"

        space_after = bb.get_item(high_space["id"])
        assert space_after["status"] == "claimed"
        assert space_after["claimed_by"] == "space"
        assert space_after["target_shade_id"] == "space"

        econ_after = bb.get_item(crit_econ["id"])
        assert econ_after["status"] == "claimed"
        assert econ_after["claimed_by"] == "economy"
        assert econ_after["claimed_by"] != "death"

        assert len(assigned_events) == 2
        assert engine.audit_log.count(reflex_name="blackboard_triage", outcome="triggered") == 2

        # Re-emitting the already-claimed item must NOT re-trigger
        await bus.publish(Event(topic="celestia.blackboard.updated", payload={"action": "update", "item": space_after}))
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert engine.audit_log.count(reflex_name="blackboard_triage", outcome="triggered") == 2
    finally:
        await engine.stop()
        await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_arena_reprobe_reflex_schedules_executes_and_bounds_attempts(tmp_path: Path) -> None:
    bus = EventBus()
    sched_events: list[dict[str, Any]] = []
    done_events: list[dict[str, Any]] = []
    bus.subscribe("celestia.reflex.arena_reprobe_scheduled", lambda ev: sched_events.append(dict(ev.payload)))
    bus.subscribe("celestia.reflex.arena_reprobe_completed", lambda ev: done_events.append(dict(ev.payload)))

    arena = _FakeArena(bus=bus, result_verdict="VULNERABLE")
    engine = ReflexEngine(
        simulation_arena=arena,
        bus=bus,
        audit_path=tmp_path / "audit.jsonl",
        reprobe_delay_s=0.01,
        max_reprobe_attempts=2,
        arena_reprobe_cooldown_s=60.0,
    )
    await engine.start(run_initial_sync=False)
    try:
        # HARDENED run must be ignored
        await bus.publish(
            Event(
                topic="arena.finished",
                payload={"run_id": "ar_safe", "target": "core/bus.py", "verdict": "HARDENED", "probe_passed": True},
                source="arena",
            )
        )
        # VULNERABLE run on "arena.finished" schedules & executes a re-probe
        await bus.publish(
            Event(
                topic="arena.finished",
                payload={"run_id": "ar_vuln_1", "target": "core/steward.py", "verdict": "VULNERABLE", "probe_passed": False},
                source="arena",
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        await asyncio.sleep(0.08)
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)

        assert len(arena.stress_test_calls) == 1
        assert arena.stress_test_calls[0]["target"] == "core/steward.py"
        assert len(sched_events) == 1
        assert len(done_events) == 1
        assert done_events[0]["status"] == "completed"

        # Second distinct run on "celestia.arena.finished" allowed (attempt 2/2)
        await bus.publish(
            Event(
                topic="celestia.arena.finished",
                payload={"run_id": "ar_vuln_2", "target": "core/steward.py", "verdict": "VULNERABLE", "probe_passed": False},
                source="arena",
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        await asyncio.sleep(0.08)
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert len(arena.stress_test_calls) == 2

        # Third distinct run exceeds max_reprobe_attempts=2 -> blocked
        await bus.publish(
            Event(
                topic="arena.finished",
                payload={"run_id": "ar_vuln_3", "target": "core/steward.py", "verdict": "VULNERABLE", "probe_passed": False},
                source="arena",
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        await asyncio.sleep(0.08)
        assert len(arena.stress_test_calls) == 2
        assert len(engine.get_scheduled_reprobes(status="completed")) == 2
    finally:
        await engine.stop()
        await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_registry_enable_disable_and_custom_reflex(tmp_path: Path) -> None:
    bus = EventBus()
    mgr = TokenBudgetManager()
    engine = ReflexEngine(token_budget_manager=mgr, bus=bus, audit_path=tmp_path / "audit.jsonl")

    assert engine.is_reflex_enabled("token_throttle") is True
    assert engine.disable_reflex("token_throttle") is True
    assert engine.is_reflex_enabled("token_throttle") is False
    assert engine.disable_reflex("does_not_exist") is False
    assert engine.enable_reflex("does_not_exist") is False

    await engine.start(run_initial_sync=False)
    try:
        # While disabled, soft-cap event must NOT trigger or write audit record
        await bus.publish(
            Event(
                topic="celestia.token.soft_cap_breach",
                payload={"shade_id": "reason", "severity": "soft_cap_exceeded", "daily_tokens": 700_000},
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert mgr.throttled is False
        assert engine.audit_log.count(reflex_name="token_throttle") == 0

        # Re-enable -> now triggers normally
        assert engine.enable_reflex("token_throttle") is True
        await bus.publish(
            Event(
                topic="celestia.token.soft_cap_breach",
                payload={"shade_id": "reason", "severity": "soft_cap_exceeded", "daily_tokens": 700_000},
            )
        )
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert mgr.throttled is True
        assert engine.audit_log.count(reflex_name="token_throttle", outcome="triggered") == 1

        # Custom reflex registration & unregistration
        seen: list[str] = []

        async def _custom(ev: Event) -> dict[str, Any]:
            seen.append(str(ev.payload.get("msg")))
            return {"triggered": True, "summary": "Custom fired", "details": {"msg": ev.payload.get("msg")}}

        engine.register_reflex("custom_ping", _custom, topics=("custom.ping",), description="test reflex")
        await bus.publish(Event(topic="custom.ping", payload={"msg": "hello"}))
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
        assert seen == ["hello"]
        assert engine.get_reflex("custom_ping")["trigger_count"] == 1

        assert engine.unregister_reflex("custom_ping") is True
        assert engine.get_reflex("custom_ping") is None
        assert engine.unregister_reflex("custom_ping") is False
    finally:
        await engine.stop()
        await bus.shutdown(timeout=1.0)


@pytest.mark.asyncio
async def test_audit_log_persistence_error_isolation_and_steward_ledger(tmp_path: Path) -> None:
    audit_path = tmp_path / "celestia_reflex_audit.jsonl"
    steward = _FakeSteward()
    bus = EventBus()
    engine = ReflexEngine(steward_engine=steward, bus=bus, audit_path=audit_path)

    def _ok_reflex(_ev: Event) -> dict[str, Any]:
        return {"triggered": True, "summary": "Handled cleanly", "details": {"k": "v"}}

    def _boom_reflex(_ev: Event) -> dict[str, Any]:
        raise RuntimeError("boom!")

    engine.register_reflex("ok_reflex", _ok_reflex, topics=("test.mixed",))
    engine.register_reflex("boom_reflex", _boom_reflex, topics=("test.mixed",))

    await engine.start(run_initial_sync=False)
    try:
        await bus.publish(Event(topic="test.mixed", payload={}))
        await bus.drain(timeout=1.0)
        await engine.wait_idle(timeout=1.0)
    finally:
        await engine.stop()
        await bus.shutdown(timeout=1.0)

    assert engine.get_reflex("ok_reflex")["trigger_count"] == 1
    assert engine.get_reflex("boom_reflex")["error_count"] == 1
    assert len(steward.ledger) == 1
    assert steward.ledger[0]["kind"] == "celestia_reflex:ok_reflex"

    # Persistence & reload verification
    assert audit_path.is_file()
    raw_lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_lines) == 2
    assert all(isinstance(json.loads(ln), dict) for ln in raw_lines)

    reloaded = ReflexAuditLog(audit_path=audit_path)
    assert reloaded.count() == 2
    assert len(reloaded.list_entries(reflex_name="ok_reflex", outcome="triggered")) == 1
    assert len(reloaded.list_entries(reflex_name="boom_reflex", outcome="error")) == 1


@pytest.mark.asyncio
async def test_autonomy_loop_runs_reflexes_non_blocking_background_task(tmp_path: Path) -> None:
    assert AutonomyLoop is CelestiaAutonomyEngine

    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    arena = _FakeArena(bus=bus, result_verdict="HARDENED")
    steward = _FakeSteward()

    loop_engine = AutonomyLoop(
        hp,
        conclave,
        state_dir=tmp_path,
        bus=bus,
        simulation_arena=arena,
        steward_engine=steward,
        oversight_cadence_s=600.0,
        shade_pulse_cadence_s=600.0,
        conclave_cadence_s=600.0,
    )
    loop_engine.reflex_engine._reprobe_delay_s = 0.01

    slow_started = asyncio.Event()
    slow_release = asyncio.Event()
    slow_finished = asyncio.Event()

    async def _slow_reflex(_ev: Event) -> dict[str, Any]:
        slow_started.set()
        await slow_release.wait()
        slow_finished.set()
        return {"triggered": True, "summary": "Slow reflex finished"}

    loop_engine.reflex_engine.register_reflex("slow_bg", _slow_reflex, topics=("test.slow",))

    await loop_engine.start()
    try:
        st = loop_engine.get_status()
        assert st["daemon_active"] is True
        assert st["reflex_daemon_active"] is True
        assert loop_engine._task is not None
        assert loop_engine._reflex_task is not None
        assert loop_engine._task is not loop_engine._reflex_task

        # Trigger a slow reflex and verify main Celestia loop remains completely responsive
        await bus.publish(Event(topic="test.slow", payload={}))
        await asyncio.wait_for(slow_started.wait(), timeout=1.0)
        assert not slow_finished.is_set()
        live_status = loop_engine.get_status()
        assert live_status["reflex_daemon_active"] is True
        assert live_status["daemon_active"] is True

        # Release slow reflex and fire all 3 built-in reflexes through the AutonomyLoop
        slow_release.set()
        await asyncio.wait_for(slow_finished.wait(), timeout=1.0)

        await bus.publish(
            Event(
                topic="celestia.token.soft_cap_breach",
                payload={"shade_id": "time", "severity": "soft_cap_exceeded", "daily_tokens": 650_000},
            )
        )
        bb_item = loop_engine.blackboard.post(
            "reason",
            "Critical crash in worker",
            "Unhandled exception observed",
            kind="finding",
            priority="critical",
        )
        await bus.publish(
            Event(
                topic="celestia.arena.finished",
                payload={"run_id": "ar_auto_1", "target": "core/brain.py", "verdict": "VULNERABLE", "probe_passed": False},
            )
        )

        await bus.drain(timeout=1.0)
        await loop_engine.reflex_engine.wait_idle(timeout=2.0)
        await asyncio.sleep(0.08)
        await bus.drain(timeout=1.0)
        await loop_engine.reflex_engine.wait_idle(timeout=2.0)

        assert loop_engine.token_budget_manager.throttled is True
        assert loop_engine.blackboard.get_item(bb_item["id"])["status"] == "claimed"
        assert len(arena.stress_test_calls) == 1
        assert len(steward.ledger) >= 3
    finally:
        slow_release.set()
        await loop_engine.stop()
        await bus.shutdown(timeout=1.0)

    assert loop_engine.reflex_engine.is_running is False
    assert loop_engine._reflex_task is None
    assert loop_engine._task is None
