from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.celestia_arena import SimulationArena
from core.immune_system import ImmuneSystem
from core.security import arena_failure_isolation_hook


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_repeated_vulnerable_probe_failures_isolate_code_path_and_short_circuit(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bus = _RecordingBus()
    immune = ImmuneSystem(ledger_path=data_dir / "immune_ledger.json", data_dir=data_dir, bus=bus)
    arena = SimulationArena(
        arena_path=data_dir / "celestia_arena.json",
        bus=bus,
        immune_system=immune,
    )

    # Clear autopsy rule checks between runs with distinct targets sharing the same risky file path
    # so we test ImmuneSystem path-based isolation directly.
    async def _vuln_runner(role: str, prompt: str) -> str:
        if role == "judge":
            return json.dumps({
                "verdict": "VULNERABLE",
                "confidence": 25,
                "vulnerabilities": ["Unsafe eval injection in handler"],
                "hardening_patches": ["Remove eval()"],
                "summary_md": "Critical eval vulnerability detected.",
            })
        return f"{role} output"

    r1 = asyncio.run(
        arena.run(
            "Review core/unsafe_eval.py request path alpha_one",
            kind="code",
            test_code="assert False, 'exploit alpha_one'",
            agent_runner=_vuln_runner,
        )
    )
    assert r1["verdict"] == "VULNERABLE"
    assert r1["immune_isolation"]["immune_connected"] is True
    assert r1["immune_isolation"]["signature"]["code_path"] == "core/unsafe_eval.py"
    assert r1["immune_isolation"]["signature"]["severity"] == "critical"
    assert r1["immune_isolation"]["failure_count"] == 1
    assert r1["immune_isolation"]["threshold"] == 2
    assert r1["immune_isolation"]["isolated"] is False
    assert immune.list_isolated_paths() == []

    r2 = asyncio.run(
        arena.run(
            "Review core/unsafe_eval.py request path beta_two",
            kind="code",
            test_code="assert False, 'exploit beta_two'",
            agent_runner=_vuln_runner,
        )
    )
    assert r2["verdict"] == "VULNERABLE"
    assert r2["immune_isolation"]["failure_count"] == 2
    assert r2["immune_isolation"]["isolated"] is True
    assert r2["immune_isolation"]["newly_isolated"] is True
    assert any(topic == "immune.arena.isolated" for topic, _ in bus.events)

    isolated = immune.list_isolated_paths()
    assert len(isolated) == 1
    assert isolated[0]["code_path"] == "core/unsafe_eval.py"
    assert isolated[0]["active"] is True

    # Subsequent call targeting a brand-new input on the same path should be short-circuited
    # by ImmuneSystem isolation before running Blue/Red roles.
    runner_called = False

    async def _should_not_run(role: str, prompt: str) -> str:
        nonlocal runner_called
        runner_called = True
        return "unexpected"

    r3 = asyncio.run(
        arena.run(
            "Review core/unsafe_eval.py fresh endpoint gamma_three",
            kind="code",
            agent_runner=_should_not_run,
        )
    )
    assert r3["blocked"] is True
    assert r3["isolated"] is True
    assert r3["verdict"] == "ISOLATED"
    assert runner_called is False
    assert any(topic == "arena.isolation.blocked" for topic, _ in bus.events)


def test_exception_failures_in_run_invoke_hook_and_isolate_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bus = _RecordingBus()
    immune = ImmuneSystem(ledger_path=data_dir / "immune_ledger.json", data_dir=data_dir, bus=bus)
    arena = SimulationArena(
        arena_path=data_dir / "celestia_arena.json",
        bus=bus,
        immune_system=immune,
    )

    hook_calls: list[dict] = []
    real_register = arena_failure_isolation_hook.register_arena_failure

    def _spy_register(**kwargs):
        res = real_register(**kwargs)
        hook_calls.append(res.to_dict())
        return res

    monkeypatch.setattr(arena_failure_isolation_hook, "register_arena_failure", _spy_register)

    async def _boom(role: str, prompt: str) -> str:
        raise RuntimeError("unsafe_sql_crash in query executor")

    # Severity classified critical due to "sql"/"unsafe", so threshold=2 isolates after 2 exceptions.
    for idx in (1, 2):
        with pytest.raises(RuntimeError, match="unsafe_sql_crash"):
            asyncio.run(
                arena.run(
                    f"core/db_query.py execute variant_{idx}",
                    kind="code",
                    agent_runner=_boom,
                )
            )

    assert len(hook_calls) == 2
    assert hook_calls[0]["isolated"] is False
    assert hook_calls[1]["isolated"] is True
    assert hook_calls[1]["newly_isolated"] is True
    assert immune.is_path_isolated("core/db_query.py") is not None

    blocked = asyncio.run(
        arena.run(
            "core/db_query.py completely_new_variant",
            kind="code",
            agent_runner=_boom,
        )
    )
    assert blocked["isolated"] is True
    assert blocked["blocked"] is True
    assert blocked["verdict"] == "ISOLATED"


def test_isolation_persistence_status_release_and_secret_redaction(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ledger_path = data_dir / "immune_ledger.json"
    bus = _RecordingBus()
    immune1 = ImmuneSystem(ledger_path=ledger_path, data_dir=data_dir, bus=bus)

    secret_token = "sk-proj-1234567890abcdefghijklmnop"
    for idx in (1, 2):
        arena_failure_isolation_hook.register_arena_failure(
            immune_system=immune1,
            target=f"core/secret_handler.py token={secret_token} attempt={idx}",
            kind="code",
            run_id=f"run_{idx}",
            breach_source="probe_failed",
            probe_output=f"AssertionError leaked {secret_token}",
            bus=bus,
        )

    raw_ledger = ledger_path.read_text(encoding="utf-8")
    assert secret_token not in raw_ledger

    # Reload from ledger JSON and verify isolation persisted cleanly.
    immune2 = ImmuneSystem(ledger_path=ledger_path, data_dir=data_dir, bus=bus)
    st = immune2.get_status()
    assert st["arena_failure_signatures_count"] == 1
    assert len(st["isolated_paths"]) == 1
    assert st["isolated_paths"][0]["code_path"] == "core/secret_handler.py"

    health = immune2.check_health()
    assert len(health["isolated_paths"]) == 1
    assert health["arena_failure_signatures_count"] == 1

    # Release isolation and verify the path is no longer isolated.
    assert immune2.release_isolated_path("core/secret_handler.py", bus=bus) is True
    assert immune2.is_path_isolated("core/secret_handler.py") is None
    assert immune2.list_isolated_paths(active_only=True) == []
    assert any(topic == "immune.arena.isolation_released" for topic, _ in bus.events)
    assert immune2.release_isolated_path("core/secret_handler.py", bus=bus) is False


def test_cancelled_run_does_not_record_arena_failure_or_isolate(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    immune = ImmuneSystem(ledger_path=data_dir / "immune_ledger.json", data_dir=data_dir)
    arena = SimulationArena(
        arena_path=data_dir / "celestia_arena.json",
        immune_system=immune,
    )

    async def _cancel(role: str, prompt: str) -> str:
        raise asyncio.CancelledError("user cancelled")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            arena.run(
                "core/cancelled_module.py",
                kind="code",
                agent_runner=_cancel,
            )
        )

    assert immune.get_status()["arena_failure_signatures_count"] == 0
    assert immune.list_isolated_paths() == []
