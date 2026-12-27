from __future__ import annotations

import asyncio
import json
from pathlib import Path
import pytest

from core.celestia_arena import SimulationArena
from core.cognition import arena_claim_avoidance_synapse as synapse_mod


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_repeated_claim_violations_promote_and_persist(tmp_path: Path) -> None:
    rules_path = tmp_path / "claim_rules.json"
    bus = _RecordingBus()
    syn = synapse_mod.ArenaClaimAvoidanceSynapse(rules_path=rules_path, min_occurrences=2)
    falsified = [
        {
            "kind": "missing_symbol",
            "path": "core/celestia_arena.py",
            "symbol": "hallucinated_helper_xyz",
            "raw": "core/celestia_arena.py::hallucinated_helper_xyz",
            "reason": "symbol not defined in AST",
        }
    ]

    first = syn.record_violation(
        target="Use `core/celestia_arena.py::hallucinated_helper_xyz`",
        kind="claim",
        run_id="run_1",
        falsified_claims=falsified,
        bus=bus,
    )
    assert first.promoted is False
    assert first.registered_rules == ()
    assert first.total_active_rules == 0
    assert any(topic == "arena.claim.violation_observed" for topic, _ in bus.events)

    second = syn.record_violation(
        target="Retry `core/celestia_arena.py::hallucinated_helper_xyz`",
        kind="claim",
        run_id="run_2",
        falsified_claims=falsified,
        bus=bus,
    )
    assert second.promoted is True
    assert len(second.registered_rules) == 1
    assert second.registered_rules[0]["error_type"] == "AttributeError"
    assert second.registered_rules[0]["occurrences"] >= 2
    assert any(topic == "arena.claim.avoidance_rule_created" for topic, _ in bus.events)

    reloaded = synapse_mod.ArenaClaimAvoidanceSynapse(rules_path=rules_path, min_occurrences=2)
    rules = reloaded.list_rules()
    assert len(rules) == 1
    assert rules[0]["rule_id"] == second.registered_rules[0]["rule_id"]
    assert "hallucinated_helper_xyz" in reloaded.prompt_block()


def test_critical_path_escape_promotes_immediately(tmp_path: Path) -> None:
    syn = synapse_mod.ArenaClaimAvoidanceSynapse(rules_path=tmp_path / "escape_rules.json", min_occurrences=3)
    res = syn.record_violation(
        target="Read `../../etc/passwd`",
        kind="claim",
        run_id="esc_1",
        falsified_claims=[
            {
                "kind": "path_escape",
                "path": "../../etc/passwd",
                "raw": "../../etc/passwd",
                "reason": "citation escapes repo_root",
            }
        ],
    )
    assert res.promoted is True
    assert len(res.registered_rules) == 1
    assert res.registered_rules[0]["error_type"] == "PermissionError"


def test_guard_brain_response_blocks_and_allows_clean(tmp_path: Path) -> None:
    syn = synapse_mod.ArenaClaimAvoidanceSynapse(rules_path=tmp_path / "guard_rules.json", min_occurrences=2)
    claim = [{"kind": "missing_symbol", "symbol": "phantom_api_call", "reason": "missing symbol"}]
    syn.record_violation(kind="claim", run_id="g1", falsified_claims=claim)
    syn.record_violation(kind="claim", run_id="g2", falsified_claims=claim)

    blocked = synapse_mod.guard_brain_response("Call phantom_api_call() to finalize.", synapse=syn)
    assert blocked.blocked is True
    assert len(blocked.matched_rules) == 1
    assert blocked.matched_rules[0]["prevented_errors"] >= 1
    assert "[Avoidance Guard]:" in blocked.sanitized_response
    assert "phantom_api_call" in blocked.prompt_block

    clean = synapse_mod.guard_brain_response("Use SimulationArena.stress_test() instead.", synapse=syn)
    assert clean.blocked is False
    assert clean.matched_rules == ()
    assert clean.sanitized_response == "Use SimulationArena.stress_test() instead."


def test_no_secrets_leak_into_avoidance_rule_metadata(tmp_path: Path) -> None:
    rules_path = tmp_path / "secret_rules.json"
    openai_secret = "sk-proj-1234567890abcdefghijklmnop"
    gh_secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    syn = synapse_mod.ArenaClaimAvoidanceSynapse(rules_path=rules_path, min_occurrences=1)

    res = syn.record_violation(
        target=f"Check token {openai_secret} in `core/celestia_arena.py::missing_sym`",
        kind="claim",
        run_id="sec_1",
        vulnerabilities=[f"Leaked key {gh_secret}"],
        probe_output=f"Authorization: Bearer {openai_secret}",
        falsified_claims=[
            {
                "kind": "missing_symbol",
                "symbol": openai_secret,
                "reason": f"failed using {gh_secret}",
            }
        ],
    )
    assert res.promoted is True
    assert res.redacted is True

    serialized = json.dumps(res.to_dict())
    on_disk = rules_path.read_text(encoding="utf-8")
    prompt_blk = syn.prompt_block()
    for blob in (serialized, on_disk, prompt_blk):
        assert openai_secret not in blob
        assert gh_secret not in blob


def test_simulation_arena_wires_claim_avoidance_synapse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    real_record = synapse_mod.record_arena_violation

    def _spy_record(**kwargs):
        res = real_record(**kwargs)
        calls.append({"run_id": res.run_id, "promoted": res.promoted})
        return res

    monkeypatch.setattr(synapse_mod, "record_arena_violation", _spy_record)

    bus = _RecordingBus()
    arena = SimulationArena(arena_path=tmp_path / "celestia_arena.json", bus=bus)

    async def _runner(role: str, prompt: str) -> str:
        if role == "judge":
            return json.dumps({
                "verdict": "CONDITIONAL",
                "confidence": 60,
                "vulnerabilities": ["Unverified symbol `core/celestia_arena.py::nonexistent_hallucinated_fn`"],
                "hardening_patches": [],
                "summary_md": "Verify `core/celestia_arena.py::nonexistent_hallucinated_fn`.",
            })
        return f"{role} references `core/celestia_arena.py::nonexistent_hallucinated_fn`"

    first = asyncio.run(
        arena.stress_test(
            "Verify `core/celestia_arena.py::nonexistent_hallucinated_fn`",
            kind="code",
            agent_runner=_runner,
        )
    )
    assert "claim_avoidance" in first
    assert first["claim_avoidance"]["promoted"] is False
    assert len(calls) == 1

    # Second run with distinct target text bypasses autopsy replay block or use a fresh arena sharing claim_avoidance_path
    claim_path = tmp_path / "arena_claim_avoidance_rules.json"
    arena2 = SimulationArena(
        arena_path=tmp_path / "celestia_arena_2.json",
        claim_avoidance_path=claim_path,
        bus=bus,
    )
    second = asyncio.run(
        arena2.stress_test(
            "Check `core/celestia_arena.py::nonexistent_hallucinated_fn` again",
            kind="code",
            agent_runner=_runner,
        )
    )
    assert "claim_avoidance" in second
    assert second["claim_avoidance"]["promoted"] is True
    assert len(calls) == 2
    assert len(arena2.list_claim_avoidance_rules()) >= 1
