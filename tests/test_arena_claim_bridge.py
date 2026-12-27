from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from core.celestia_arena import SimulationArena, register_arena_tools
from core.immune_system import ImmuneSystem
from core.security import arena_claim_bridge
from core.tools.registry import ToolContext, ToolRegistry

# Build realistic fake secrets dynamically so the test file stays clean.
_OPENAI_KEY = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWx1234"
_GOOGLE_KEY = "AIza" + "SyDaBcDeFgHiJkLmNoPqRsTuVwXyZ123456"
_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_GH_TOKEN = "ghp_" + "1234567890abcdef1234567890abcdef1234"
_BEARER_TOKEN = "tok_live_9876543210abcdef_secretvalue"
_JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkFsaWNlIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_INLINE_KEY = "custom-inline-secret-key-9876"


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "auth.py").write_text(
        "def verify_token(tok: str) -> bool:\n"
        "    return bool(tok)\n"
        "\n"
        "class AuthGuard:\n"
        "    def check(self) -> bool:\n"
        "        return True\n",
        encoding="utf-8",
    )
    return repo


def test_backtick_citation_detection() -> None:
    assert arena_claim_bridge.has_backtick_citations("Check `pkg/auth.py` line 1.")
    assert not arena_claim_bridge.has_backtick_citations("Plain prose with no citations.")
    assert not arena_claim_bridge.has_backtick_citations("```python\nx = `ignored`\n```")
    assert arena_claim_bridge.is_coding_claim_candidate("Uses `pkg/auth.py`.", kind="code")
    assert arena_claim_bridge.is_coding_claim_candidate("Uses `pkg/auth.py`.", kind="claim")
    assert not arena_claim_bridge.is_coding_claim_candidate("No ticks here.", kind="code")
    assert not arena_claim_bridge.is_coding_claim_candidate("Uses `pkg/auth.py`.", kind="unknown_kind")


def test_annotate_verified_and_falsified_claims(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    bus = _RecordingBus()

    brief = arena_claim_bridge.annotate_arena_claims(
        target="Audit `pkg/auth.py::verify_token` and `pkg/auth.py#L1-L2`.",
        blue_defense="Calls `pkg/auth.py::AuthGuard.check`.",
        red_attack="Missing `pkg/nope.py`, symbol `pkg/auth.py::ghost_fn`, line `pkg/auth.py#L999`, and `/etc/passwd`.",
        kind="code",
        run_id="run_test_1",
        repo_root=repo,
        bus=bus,
    )

    assert brief.triggered is True
    assert brief.passed is False
    assert brief.verified_count >= 3
    assert brief.falsified_count >= 4
    assert brief.severity == "critical"
    assert "CRITICAL" in brief.operator_brief
    assert any("repo_root" in rec for rec in brief.recommendations)
    assert any("AST symbols" in rec for rec in brief.recommendations)
    assert any("line ranges" in rec for rec in brief.recommendations)

    topics = [t for t, _ in bus.events]
    assert "arena.claim.telemetry" in topics
    assert "arena.claim.falsified" in topics


def test_annotate_redacts_api_keys_and_bearer_tokens_everywhere(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    bus = _RecordingBus()

    brief = arena_claim_bridge.annotate_arena_claims(
        target=f"Check `pkg/auth.py` with openai={_OPENAI_KEY} google={_GOOGLE_KEY} aws={_AWS_KEY}",
        blue_defense=f"Header Authorization: Bearer {_BEARER_TOKEN} and gh={_GH_TOKEN}",
        red_attack=f"Falsified `pkg/{_OPENAI_KEY}.py` jwt={_JWT_TOKEN} api_key='{_INLINE_KEY}'",
        summary_md=f"Summary leaked Bearer {_BEARER_TOKEN} and {_OPENAI_KEY}",
        vulnerabilities=[f"Key leak {_OPENAI_KEY} and `pkg/auth.py::missing_sym`"],
        hardening_patches=[f"Remove api_key=\"{_INLINE_KEY}\""],
        kind="claim",
        run_id="run_redact",
        repo_root=repo,
        bus=bus,
    )

    assert brief.redaction_count >= 6
    assert brief.redaction_categories.get("api_key", 0) >= 1
    assert brief.redaction_categories.get("bearer_token", 0) >= 1
    serialized = json.dumps(brief.to_dict()) + json.dumps([p for _, p in bus.events])
    for secret in (_OPENAI_KEY, _GOOGLE_KEY, _AWS_KEY, _GH_TOKEN, _BEARER_TOKEN, _JWT_TOKEN, _INLINE_KEY):
        assert secret not in serialized
    assert "[REDACTED:API_KEY]" in serialized


def test_immune_system_fusion_and_escalation(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    ledger = tmp_path / "immune_ledger.json"
    immune = ImmuneSystem(ledger_path=ledger, data_dir=tmp_path)

    # Seed an incident matching the falsified path so correlation is exercised.
    immune._append_incident("tool_error", "auth.py check failed during audit", healed=False)

    briefs = []
    for i in range(3):
        b = arena_claim_bridge.annotate_arena_claims(
            target=f"Uses `pkg/auth.py::nonexistent_sym` with Bearer {_BEARER_TOKEN}",
            kind="code",
            run_id=f"esc_{i}",
            repo_root=repo,
            immune_system=immune,
        )
        briefs.append(b)

    assert briefs[-1].immune_health_score is not None
    assert briefs[-1].immune_escalated is True
    assert briefs[-1].severity == "high"
    assert len(briefs[-1].immune_correlated_clusters) >= 1
    assert any("escalated ImmuneSystem" in r for r in briefs[-1].recommendations)

    ledger_text = ledger.read_text(encoding="utf-8")
    assert _BEARER_TOKEN not in ledger_text
    assert "arena_claim_falsified" in ledger_text


def test_simulation_arena_wiring_for_coding_claims_with_backticks(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    arena_file = tmp_path / "celestia_arena.json"
    ledger = tmp_path / "immune_ledger.json"
    bus = _RecordingBus()
    immune = ImmuneSystem(ledger_path=ledger, data_dir=tmp_path)
    arena = SimulationArena(arena_path=arena_file, bus=bus, immune_system=immune, repo_root=repo)

    async def fake_runner(role: str, prompt: str) -> str:
        assert _OPENAI_KEY not in prompt
        assert _BEARER_TOKEN not in prompt
        if role == "blue":
            return f"Validated `pkg/auth.py::verify_token` using Bearer {_BEARER_TOKEN}."
        if role == "red":
            return f"Claims nonexistent `pkg/auth.py::ghost_symbol` with key {_OPENAI_KEY}."
        return json.dumps({
            "verdict": "HARDENED",
            "confidence": 92,
            "vulnerabilities": [f"Leaked {_OPENAI_KEY}"],
            "hardening_patches": [f"Rotate Bearer {_BEARER_TOKEN}"],
            "summary_md": f"Reviewed `pkg/auth.py` with {_OPENAI_KEY}.",
        })

    result = asyncio.run(
        arena.run_simulation(
            f"Verify `pkg/auth.py` auth flow with key={_OPENAI_KEY} and Bearer {_BEARER_TOKEN}",
            kind="code",
            agent_runner=fake_runner,
        )
    )

    assert "claim_telemetry" in result
    telemetry = result["claim_telemetry"]
    assert telemetry["triggered"] is True
    assert telemetry["passed"] is False
    assert result["verdict"] == "CONDITIONAL"
    assert result["confidence"] <= 65

    blob = json.dumps(result) + arena_file.read_text(encoding="utf-8") + json.dumps([p for _, p in bus.events])
    for secret in (_OPENAI_KEY, _BEARER_TOKEN):
        assert secret not in blob

    topics = [t for t, _ in bus.events]
    assert "arena.claim.telemetry" in topics
    assert "arena.claim.falsified" in topics


def test_simulation_arena_skips_claim_bridge_without_backticks(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    arena = SimulationArena(arena_path=tmp_path / "celestia_arena.json", repo_root=repo)

    async def fake_runner(role: str, prompt: str) -> str:
        if role == "judge":
            return json.dumps({
                "verdict": "HARDENED",
                "confidence": 90,
                "vulnerabilities": [],
                "hardening_patches": [],
                "summary_md": "Solid design with clear invariants.",
            })
        return f"[{role}] Plain narrative without inline citations."

    result = asyncio.run(
        arena.run_simulation(
            "Simple bounded retry loop with exponential backoff.",
            kind="code",
            agent_runner=fake_runner,
        )
    )

    assert "claim_telemetry" not in result
    assert result["verdict"] == "HARDENED"
    assert result["confidence"] == 90


def test_arena_tool_flow_surfaces_redacted_operator_brief_end_to_end(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    arena_file = tmp_path / "celestia_arena.json"
    ledger = tmp_path / "immune_ledger.json"
    bus = _RecordingBus()
    immune = ImmuneSystem(ledger_path=ledger, data_dir=tmp_path)
    arena = SimulationArena(arena_path=arena_file, bus=bus, repo_root=repo)
    registry = ToolRegistry()
    register_arena_tools(registry, arena=arena)

    class _FakeBrain:
        async def respond(self, prompt: str, context=None, mode=None, is_user_reply: bool = False):
            assert _OPENAI_KEY not in prompt
            assert _BEARER_TOKEN not in prompt
            if "CHIEF JUDGE" in prompt:
                bubble = json.dumps({
                    "verdict": "HARDENED",
                    "confidence": 94,
                    "vulnerabilities": [f"Potential leak {_OPENAI_KEY}"],
                    "hardening_patches": [f"Rotate Bearer {_BEARER_TOKEN}"],
                    "summary_md": f"Evaluated `pkg/auth.py::hallucinated_api` with Bearer {_BEARER_TOKEN}.",
                })
            else:
                bubble = f"References `pkg/missing_file.py` and `pkg/auth.py::hallucinated_api` using key={_OPENAI_KEY}."
            return SimpleNamespace(bubble=bubble, raw_text=bubble)

    state = SimpleNamespace(immune_system=immune)
    ctx = ToolContext(brain=_FakeBrain(), bus=bus, state=state)
    tool_res = asyncio.run(
        registry.execute(
            "arena_stress_test",
            {
                "target": f"Audit `pkg/auth.py` with key={_OPENAI_KEY} and Bearer {_BEARER_TOKEN}",
                "kind": "code",
            },
            ctx,
        )
    )

    assert tool_res.ok is True
    assert "falsified" in tool_res.summary.lower()
    payload = json.loads(tool_res.output)
    assert payload["operator_brief"]
    assert payload["recommendations"]
    assert payload["falsified_claims_count"] >= 1
    assert payload["claim_severity"] in ("warning", "high", "critical")
    assert payload["claim_telemetry"]["triggered"] is True
    assert payload["claim_telemetry"]["passed"] is False
    assert payload["verdict"] == "CONDITIONAL"

    combined = (
        tool_res.output
        + tool_res.summary
        + arena_file.read_text(encoding="utf-8")
        + (ledger.read_text(encoding="utf-8") if ledger.is_file() else "")
    )
    for secret in (_OPENAI_KEY, _BEARER_TOKEN):
        assert secret not in combined
