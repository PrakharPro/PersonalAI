from __future__ import annotations

import asyncio
import json
from pathlib import Path
import pytest

from core.celestia_arena import SimulationArena
from core.cognition import failure_autopsy


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_exception_breach_triggers_autopsy_and_blocks_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    real_extract = failure_autopsy.extract_failure_signature

    def _spy_extract(error):
        sig = real_extract(error)
        calls.append({"error": error, "sig_id": sig.signature_id})
        return sig

    monkeypatch.setattr(failure_autopsy, "extract_failure_signature", _spy_extract)

    bus = _RecordingBus()
    arena = SimulationArena(arena_path=tmp_path / "celestia_arena.json", bus=bus)

    async def _exploding_runner(role: str, prompt: str) -> str:
        raise KeyError("evil_exploit_token")

    with pytest.raises(KeyError, match="evil_exploit_token"):
        asyncio.run(
            arena.run_simulation(
                "def handle(x): return x['evil_exploit_token']",
                kind="code",
                agent_runner=_exploding_runner,
            )
        )

    assert len(calls) >= 1
    rules = arena.list_avoidance_rules()
    assert len(rules) == 1
    assert rules[0]["error_type"] == "KeyError"
    assert any(topic == "arena.autopsy.rule_created" for topic, _ in bus.events)

    runner_invoked = False

    async def _should_not_run(role: str, prompt: str) -> str:
        nonlocal runner_invoked
        runner_invoked = True
        return "unexpected"

    replay = asyncio.run(
        arena.run_simulation(
            "def handle(x): return x['evil_exploit_token']",
            kind="code",
            agent_runner=_should_not_run,
        )
    )
    assert replay["blocked"] is True
    assert replay["verdict"] == "BLOCKED"
    assert runner_invoked is False
    assert replay["blocked_by_rules"][0]["rule_id"] == rules[0]["rule_id"]
    assert replay["blocked_by_rules"][0]["prevented_errors"] >= 1
    assert any(topic == "arena.breach.blocked" for topic, _ in bus.events)


def test_vulnerable_probe_spawns_rule_and_blocks_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sig_calls = 0
    real_extract = failure_autopsy.extract_failure_signature

    def _spy_extract(error):
        nonlocal sig_calls
        sig_calls += 1
        return real_extract(error)

    monkeypatch.setattr(failure_autopsy, "extract_failure_signature", _spy_extract)

    arena = SimulationArena(arena_path=tmp_path / "celestia_arena.json")

    async def _judge_runner(role: str, prompt: str) -> str:
        if role == "judge":
            return json.dumps({
                "verdict": "VULNERABLE",
                "confidence": 30,
                "vulnerabilities": ["Injection via 'sql_drop_payload' parameter"],
                "hardening_patches": ["Use parameterized SQL"],
                "summary_md": "Vulnerable to SQL injection.",
            })
        return f"{role} report"

    first = asyncio.run(
        arena.run_simulation(
            "query = f\"SELECT * FROM users WHERE name = 'sql_drop_payload'\"",
            kind="code",
            agent_runner=_judge_runner,
        )
    )
    assert first["blocked"] is False
    assert first["verdict"] == "VULNERABLE"
    assert "autopsy_rule" in first
    assert sig_calls >= 1

    # Variant containing the extracted trigger pattern should also be blocked.
    variant = asyncio.run(
        arena.run_simulation(
            "another_endpoint(user_input='sql_drop_payload')",
            kind="code",
            agent_runner=_judge_runner,
        )
    )
    assert variant["blocked"] is True
    assert variant["verdict"] == "BLOCKED"
    assert variant["blocked_by_rules"][0]["rule_id"] == first["autopsy_rule"]["rule_id"]


def test_rules_persist_across_arena_reload_and_allow_benign_target(tmp_path: Path) -> None:
    arena_path = tmp_path / "celestia_arena.json"
    arena1 = SimulationArena(arena_path=arena_path)

    async def _fail_once(role: str, prompt: str) -> str:
        raise ValueError("unsafe_deserialization_gadget")

    with pytest.raises(ValueError, match="unsafe_deserialization_gadget"):
        asyncio.run(
            arena1.run_simulation(
                "pickle.loads(unsafe_deserialization_gadget)",
                kind="code",
                agent_runner=_fail_once,
            )
        )

    arena2 = SimulationArena(arena_path=arena_path)
    assert len(arena2.list_avoidance_rules()) == 1

    blocked = asyncio.run(
        arena2.run_simulation(
            "pickle.loads(unsafe_deserialization_gadget)",
            kind="code",
            agent_runner=_fail_once,
        )
    )
    assert blocked["blocked"] is True
    assert blocked["verdict"] == "BLOCKED"

    async def _hardened_runner(role: str, prompt: str) -> str:
        if role == "judge":
            return json.dumps({
                "verdict": "HARDENED",
                "confidence": 92,
                "vulnerabilities": [],
                "hardening_patches": [],
                "summary_md": "All checks pass.",
            })
        return f"{role} ok"

    benign = asyncio.run(
        arena2.run_simulation(
            "def add(a: int, b: int) -> int: return a + b",
            kind="code",
            agent_runner=_hardened_runner,
        )
    )
    assert benign["blocked"] is False
    assert benign["verdict"] == "HARDENED"


def test_cancelled_simulation_does_not_record_avoidance_rule(tmp_path: Path) -> None:
    arena = SimulationArena(arena_path=tmp_path / "celestia_arena.json")

    async def _cancelling_runner(role: str, prompt: str) -> str:
        raise asyncio.CancelledError("user cancelled")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            arena.run_simulation(
                "def noop(): pass",
                kind="code",
                agent_runner=_cancelling_runner,
            )
        )

    assert arena.list_avoidance_rules() == []
