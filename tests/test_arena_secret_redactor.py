from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import sys

from core.celestia_arena import SimulationArena
from core.security import arena_secret_redactor

# Build synthetic secret values dynamically so the test file itself doesn't trigger secret scanners.
_OPENAI_KEY = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWx1234"
_ANTHROPIC_KEY = "sk-" + "ant-" + "api03-ZyXwVuTsRqPoNmLkJiHgFe9876"
_GOOGLE_KEY = "AIza" + "SyDaBcDeFgHiJkLmNoPqRsTuVwXyZ123456"
_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_GH_TOKEN = "ghp_" + "1234567890abcdef1234567890abcdef1234"
_SLACK_TOKEN = "xoxb-" + "123456789012-123456789012-AbCdEfGhIjKl"
_JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkFsaWNlIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_BEARER_TOKEN = "tok_live_9876543210abcdef_secretvalue"
_PEM_BLOCK = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7MhgHcTx6sE2u\n"
    "-----END RSA PRIVATE KEY-----"
)
_PASSWORD = "Sup3rS3cr3t!PassWord42"


def test_api_keys_redacted() -> None:
    text = (
        f"openai={_OPENAI_KEY}\n"
        f"anthropic={_ANTHROPIC_KEY}\n"
        f"google={_GOOGLE_KEY}\n"
        f"aws={_AWS_KEY}\n"
        f"github={_GH_TOKEN}\n"
        f"slack={_SLACK_TOKEN}\n"
        'api_key: "custom-secret-key-999"\n'
    )
    redacted, report = arena_secret_redactor.redact_trace_with_report({"raw": text})
    out = redacted["raw"]
    for secret in (_OPENAI_KEY, _ANTHROPIC_KEY, _GOOGLE_KEY, _AWS_KEY, _GH_TOKEN, _SLACK_TOKEN, "custom-secret-key-999"):
        assert secret not in out
    assert "[REDACTED:API_KEY]" in out
    assert report.categories.get("api_key", 0) >= 7


def test_bearer_and_jwt_tokens_redacted() -> None:
    text = (
        f"Authorization: Bearer {_BEARER_TOKEN}\n"
        f"token_seen={_JWT_TOKEN}\n"
    )
    out = arena_secret_redactor.redact_text(text)
    assert _BEARER_TOKEN not in out
    assert _JWT_TOKEN not in out
    assert "[REDACTED:BEARER_TOKEN]" in out
    assert "[REDACTED:JWT]" in out


def test_env_assignments_redacted_preserving_keys_and_comments() -> None:
    env_text = (
        f"OPENAI_API_KEY={_OPENAI_KEY}  # primary key\n"
        f'export DB_PASSWORD="{_PASSWORD}" # prod db\n'
        "DATABASE_URL=postgres://admin:my_db_pass@db.internal:5432/app\n"
    )
    out = arena_secret_redactor.redact_text(env_text)
    assert _OPENAI_KEY not in out
    assert _PASSWORD not in out
    assert "my_db_pass" not in out
    assert "OPENAI_API_KEY=[REDACTED:ENV_SECRET]" in out
    assert 'export DB_PASSWORD="[REDACTED:ENV_SECRET]" # prod db' in out
    assert "DATABASE_URL=[REDACTED:ENV_SECRET]" in out
    assert "# primary key" in out


def test_ast_password_and_secret_redaction_in_python_and_fenced_blocks() -> None:
    py_code = (
        f'password = "{_PASSWORD}"\n'
        'api_key: str = "inline-python-api-key-val"\n'
        f'client = make_client(secret="{_BEARER_TOKEN}")\n'
        f'cfg = {{"passwd": "{_PASSWORD}", "note": "safe value"}}\n'
    )
    out = arena_secret_redactor.redact_text(py_code)
    assert _PASSWORD not in out
    assert "inline-python-api-key-val" not in out
    assert _BEARER_TOKEN not in out
    assert '"safe value"' in out
    assert "[REDACTED:PASSWORD]" in out
    assert "[REDACTED:API_KEY]" in out
    assert "[REDACTED:SECRET]" in out

    md = f"Review this snippet:\n```python\nuser_password = '{_PASSWORD}'\n```\nDone."
    md_out = arena_secret_redactor.redact_text(md)
    assert _PASSWORD not in md_out
    assert "'[REDACTED:PASSWORD]'" in md_out
    assert "Done." in md_out


def test_url_credentials_cli_flags_and_pem_redacted() -> None:
    text = (
        f"Connect via postgresql://svc:{_PASSWORD}@localhost:5432/db\n"
        f"run_cli --password {_PASSWORD} --api-key my-cli-key-123\n"
        f"{_PEM_BLOCK}\n"
    )
    out = arena_secret_redactor.redact_text(text)
    assert _PASSWORD not in out
    assert "my-cli-key-123" not in out
    assert "MIIEowIBAAKCAQEA" not in out
    assert "[REDACTED:PASSWORD]" in out
    assert "[REDACTED:API_KEY]" in out
    assert "[REDACTED:PRIVATE_KEY]" in out


def test_benign_content_preserved_non_mutating_and_idempotent() -> None:
    trace = {
        "ok": True,
        "confidence": 88,
        "snippet": 'api_key = os.environ.get("OPENAI_API_KEY")\npassword = None\n',
        "secret_note": f"leaked {_OPENAI_KEY}",
        "api_key": _ANTHROPIC_KEY,
        "items": ["normal prose", 42, {"flag": False}],
    }
    original_json = json.dumps(trace, sort_keys=True)
    once = arena_secret_redactor.redact_trace(trace)
    twice = arena_secret_redactor.redact_trace(once)

    # Non-mutating
    assert json.dumps(trace, sort_keys=True) == original_json
    # Idempotent
    assert once == twice
    # Benign values intact
    assert once["ok"] is True
    assert once["confidence"] == 88
    assert 'os.environ.get("OPENAI_API_KEY")' in once["snippet"]
    assert "password = None" in once["snippet"]
    assert once["items"] == ["normal prose", 42, {"flag": False}]
    # Secrets removed
    assert once["api_key"] == "[REDACTED:API_KEY]"
    assert _OPENAI_KEY not in once["secret_note"]


def test_simulation_arena_redacts_persisted_trace(tmp_path: Path) -> None:
    arena_file = tmp_path / "celestia_arena.json"
    arena = SimulationArena(arena_path=arena_file)

    async def fake_runner(role: str, prompt: str) -> str:
        if role == "blue":
            return f"Defense uses Authorization: Bearer {_BEARER_TOKEN}"
        if role == "red":
            return f"Found leak:\nOPENAI_API_KEY={_OPENAI_KEY}\nJWT={_JWT_TOKEN}"
        return json.dumps({
            "verdict": "VULNERABLE",
            "confidence": 90,
            "vulnerabilities": [f"Hardcoded password={_PASSWORD}"],
            "hardening_patches": ["Move secrets to environment variables"],
            "summary_md": f"Exposed {_GH_TOKEN}",
        })

    probe_code = f'print("probe saw password={_PASSWORD}")'
    asyncio.run(
        arena.stress_test(
            f'def connect(): password = "{_PASSWORD}"',
            kind="code",
            test_code=probe_code,
            agent_runner=fake_runner,
            run_id="arena_redact_test",
        )
    )

    assert arena_file.is_file()
    persisted_raw = arena_file.read_text(encoding="utf-8")
    for secret in (_BEARER_TOKEN, _OPENAI_KEY, _JWT_TOKEN, _PASSWORD, _GH_TOKEN):
        assert secret not in persisted_raw
    assert "[REDACTED:" in persisted_raw

    reloaded = SimulationArena(arena_path=arena_file)
    rec = reloaded.get_run("arena_redact_test")
    assert rec is not None
    assert rec["verdict"] == "CONDITIONAL"
    assert rec["probe_passed"] is True
    assert "html_report" not in rec


def test_redactor_module_is_stdlib_only() -> None:
    mod_path = Path(__file__).resolve().parent.parent / "core" / "security" / "arena_secret_redactor.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    stdlib = sys.stdlib_module_names
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    non_stdlib = imported_roots - stdlib
    assert not non_stdlib, f"Unexpected non-stdlib imports: {sorted(non_stdlib)}"
