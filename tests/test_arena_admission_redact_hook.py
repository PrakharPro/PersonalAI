"""Deterministic tests for core.security.arena_admission_redact_hook and its arena/immune wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from core.celestia_arena import SimulationArena, register_arena_tools
from core.immune_system import ImmuneSystem
from core.security.arena_admission_redact_hook import (
    REDACTED_API_KEY,
    REDACTED_BEARER,
    REDACTED_ENV,
    REDACTED_JWT,
    REDACTED_PASSWORD,
    REDACTED_PRIVATE_KEY,
    REDACTED_SECRET,
    redact_arena_admission,
    redact_arena_admission_with_report,
)
from core.tools.registry import ToolContext, ToolRegistry

OPENAI_KEY = "sk-proj-TestSecretKey1234567890abcdef"
GEMINI_KEY = "AIzaSyTestSecretKeyValue1234567890ab"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
GH_KEY = "ghp_TestTokenValue1234567890abcdef"
JWT_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
BEARER_TOK = "Bearer super_secret_bearer_token_98765"
DB_PASS = "Tr0ub4dor&3Secret!"
PEM_BLOCK = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7M\n"
    "-----END RSA PRIVATE KEY-----"
)


def test_redact_arena_admission_strips_all_secret_categories() -> None:
    raw = {
        "title": f"Leak with {OPENAI_KEY} and {GEMINI_KEY}",
        "aws": f"key={AWS_KEY} gh={GH_KEY}",
        "auth": f"Authorization: {BEARER_TOK}",
        "jwt": JWT_TOKEN,
        "env": f"OPENAI_API_KEY={OPENAI_KEY}\nDATABASE_URL=postgres://admin:{DB_PASS}@db.local/app",
        "kv_pass": f"password={DB_PASS}",
        "cli": f"curl --password {DB_PASS} --api-key {OPENAI_KEY}",
        "pem": PEM_BLOCK,
        "nested": {"api_key": "inline-secret-value-123", "password": "pw-field-value"},
        "code_snippet": f"def connect():\n    api_key = '{OPENAI_KEY}'\n    password = '{DB_PASS}'\n",
    }
    snapshot = json.dumps(raw)

    cleaned, report = redact_arena_admission_with_report(raw, stage="unit_test")

    # Non-mutating
    assert json.dumps(raw) == snapshot
    assert report.redacted is True
    assert report.stage == "unit_test"
    assert report.total_redactions >= 10

    rendered = json.dumps(cleaned)
    for secret in (OPENAI_KEY, GEMINI_KEY, AWS_KEY, GH_KEY, JWT_TOKEN, "super_secret_bearer_token_98765", DB_PASS, "inline-secret-value-123", "pw-field-value", "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn"):
        assert secret not in rendered

    assert REDACTED_API_KEY in rendered
    assert REDACTED_BEARER in rendered
    assert REDACTED_JWT in rendered
    assert REDACTED_ENV in rendered
    assert REDACTED_PASSWORD in rendered
    assert REDACTED_PRIVATE_KEY in rendered

    # Idempotent
    second, second_report = redact_arena_admission_with_report(cleaned, stage="unit_test")
    assert second == cleaned
    assert second_report.redacted is False


def test_preserves_benign_values_and_supports_include_audit() -> None:
    payload = {
        "safe_env": "os.getenv('API_KEY')",
        "safe_var": "${API_KEY}",
        "empty": None,
        "flag": True,
        "password": "os.environ['DB_PASS']",
    }
    cleaned = redact_arena_admission(payload, stage="benign_check", include_audit=True)
    assert cleaned["safe_env"] == payload["safe_env"]
    assert cleaned["safe_var"] == payload["safe_var"]
    assert cleaned["password"] == payload["password"]
    assert cleaned["redaction_audit"]["redacted"] is False
    assert cleaned["redaction_audit"]["stage"] == "benign_check"
    assert redact_arena_admission({"note": f"token={JWT_TOKEN}"}, stage="immune_autopsy")["note"].count(REDACTED_JWT) == 1
    assert REDACTED_SECRET not in payload["safe_var"]


def test_arena_run_exam_stress_test_and_vault_admit_redact_secrets(tmp_path: Path) -> None:
    arena = SimulationArena(arena_path=tmp_path / "arena.json")
    exam_res = arena.run_exam(
        {
            "exam_id": "exam_secret_1",
            "title": f"Auth check {BEARER_TOK}",
            "code_snippet": f"API_KEY = '{OPENAI_KEY}'\nassert True\n",
            "password": DB_PASS,
        },
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.1,
        has_external_io=False,
        admit=True,
    )
    exam_text = json.dumps(exam_res)
    assert exam_res["admitted"] is True
    assert OPENAI_KEY not in exam_text
    assert DB_PASS not in exam_text
    assert "super_secret_bearer_token_98765" not in exam_text

    async def _runner(role: str, prompt: str) -> str:
        assert OPENAI_KEY not in prompt
        assert JWT_TOKEN not in prompt
        if role == "judge":
            return json.dumps({
                "verdict": "HARDENED",
                "confidence": 88,
                "vulnerabilities": [],
                "hardening_patches": [],
                "summary_md": "Clean",
            })
        return f"{role} ok"

    stress_res = asyncio.run(
        arena.stress_test(
            f"Check core/brain.py with {OPENAI_KEY} and {JWT_TOKEN}",
            kind="code",
            agent_runner=_runner,
        )
    )
    assert OPENAI_KEY not in stress_res["target"]
    assert JWT_TOKEN not in stress_res["target"]

    registry = ToolRegistry()
    register_arena_tools(registry, arena=arena)
    ctx = ToolContext(state=SimpleNamespace(simulation_arena=arena))
    vault_res = asyncio.run(
        registry.execute(
            "nemesis_vault",
            {
                "action": "admit",
                "exam": {
                    "exam_id": "exam_vault_secret",
                    "title": f"Vault {OPENAI_KEY}",
                    "description": f"password={DB_PASS}",
                },
            },
            ctx,
        )
    )
    assert vault_res.ok is True
    assert OPENAI_KEY not in vault_res.output
    assert DB_PASS not in vault_res.output


def test_immune_system_redacts_arena_failure_incidents_and_autopsy_verdicts(tmp_path: Path) -> None:
    ledger = tmp_path / "immune_ledger.json"
    immune = ImmuneSystem(ledger_path=ledger, data_dir=tmp_path)
    captured: list[dict] = []
    immune.attach_quarantine_listener(lambda verdict: captured.append(verdict) or {"ok": True})

    receipt = immune.register_arena_failure_signature(
        signature_id="sig_secret_leak",
        code_path="core/brain.py",
        summary=f"Failed with {OPENAI_KEY} and {BEARER_TOK} and password={DB_PASS}",
        threshold=1,
    )
    assert receipt["isolated"] is True
    assert captured, "quarantine listener should receive redacted verdict"

    verdict_json = json.dumps(captured[0])
    ledger_text = ledger.read_text(encoding="utf-8")
    for text in (verdict_json, ledger_text):
        assert OPENAI_KEY not in text
        assert "super_secret_bearer_token_98765" not in text
        assert DB_PASS not in text

    inc = immune._append_incident(
        "autopsy_note",
        f"Crash with {JWT_TOKEN}",
        details={"env": f"GEMINI_API_KEY={GEMINI_KEY}"},
    )
    assert JWT_TOKEN not in inc["summary"]
    assert GEMINI_KEY not in json.dumps(inc["details"])
