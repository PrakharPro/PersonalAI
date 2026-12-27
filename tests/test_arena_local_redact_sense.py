from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import sys

import pytest

from core.celestia_arena import SimulationArena
from core.security import arena_local_redact_sense as redact_sense

# Synthesize realistic secrets dynamically so the test file itself stays clean.
_OPENAI_KEY = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWx1234"
_ANTHROPIC_KEY = "sk-" + "ant-" + "api03-ZyXwVuTsRqPoNmLkJiHgFe9876"
_GOOGLE_KEY = "AIza" + "SyDaBcDeFgHiJkLmNoPqRsTuVwXyZ123456"
_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_GH_TOKEN = "ghp_" + "1234567890abcdef1234567890abcdef1234"
_SLACK_TOKEN = "xoxb-" + "123456789012-123456789012-AbCdEfGhIjKl"
_STRIPE_KEY = "sk_" + "live_" + "51AbCdEfGhIjKlMnOpQrSt"
_HF_TOKEN = "hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz"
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


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_strip_secrets_redacts_api_keys() -> None:
    stats: dict[str, int] = {}
    sample = (
        f"openai={_OPENAI_KEY}\n"
        f"anthropic={_ANTHROPIC_KEY}\n"
        f"google={_GOOGLE_KEY}\n"
        f"aws={_AWS_KEY}\n"
        f"github={_GH_TOKEN}\n"
        f"slack={_SLACK_TOKEN}\n"
        f"stripe={_STRIPE_KEY}\n"
        f"hf={_HF_TOKEN}\n"
        'api_key: "custom-inline-key-999"\n'
    )
    out = redact_sense.strip_secrets(sample, stats=stats)
    for secret in (
        _OPENAI_KEY,
        _ANTHROPIC_KEY,
        _GOOGLE_KEY,
        _AWS_KEY,
        _GH_TOKEN,
        _SLACK_TOKEN,
        _STRIPE_KEY,
        _HF_TOKEN,
        "custom-inline-key-999",
    ):
        assert secret not in out
    assert redact_sense.REDACTED_API_KEY in out
    assert stats.get("api_key", 0) >= 9


def test_strip_secrets_redacts_bearer_and_jwt() -> None:
    stats: dict[str, int] = {}
    text = f"Authorization: Bearer {_BEARER_TOKEN}\njwt_seen={_JWT_TOKEN}\n"
    out = redact_sense.strip_secrets(text, stats=stats)
    assert _BEARER_TOKEN not in out
    assert _JWT_TOKEN not in out
    assert redact_sense.REDACTED_BEARER in out
    assert redact_sense.REDACTED_JWT in out
    assert stats.get("bearer_token") == 1
    assert stats.get("jwt") == 1


def test_strip_secrets_redacts_env_assignments_and_preserves_structure() -> None:
    env_text = (
        f"OPENAI_API_KEY={_OPENAI_KEY}  # primary\n"
        f'export DB_PASSWORD="{_PASSWORD}" # prod\n'
        "DATABASE_URL=postgres://admin:my_db_pass@db.internal:5432/app\n"
        "REF_TOKEN=${MY_ENV_VAR}\n"
    )
    out = redact_sense.strip_secrets(env_text)
    assert _OPENAI_KEY not in out
    assert _PASSWORD not in out
    assert "my_db_pass" not in out
    assert f"OPENAI_API_KEY={redact_sense.REDACTED_ENV}" in out
    assert f'export DB_PASSWORD="{redact_sense.REDACTED_ENV}" # prod' in out
    assert f"DATABASE_URL={redact_sense.REDACTED_ENV}" in out
    assert "# primary" in out
    assert "REF_TOKEN=${MY_ENV_VAR}" in out


def test_strip_secrets_redacts_passwords_urls_cli_and_pem() -> None:
    text = (
        f"password='{_PASSWORD}'\n"
        f"Connect: postgresql://svc:{_PASSWORD}@localhost:5432/app\n"
        f"cli --password {_PASSWORD} --api-key my-cli-key-123\n"
        f"{_PEM_BLOCK}\n"
    )
    out = redact_sense.strip_secrets(text)
    assert _PASSWORD not in out
    assert "my-cli-key-123" not in out
    assert "MIIEowIBAAKCAQEA" not in out
    assert redact_sense.REDACTED_PASSWORD in out
    assert redact_sense.REDACTED_API_KEY in out
    assert redact_sense.REDACTED_PRIVATE_KEY in out


def test_strip_secrets_idempotent_and_preserves_benign_code() -> None:
    snippet = (
        "def handle(x): return x['evil_exploit_token']\n"
        "api_key = os.environ.get('OPENAI_API_KEY')\n"
        "password = None\n"
        f"leaked = '{_OPENAI_KEY}'\n"
    )
    once = redact_sense.strip_secrets(snippet)
    twice = redact_sense.strip_secrets(once)
    assert once == twice
    assert "x['evil_exploit_token']" in once
    assert "os.environ.get('OPENAI_API_KEY')" in once
    assert "password = None" in once
    assert _OPENAI_KEY not in once


@pytest.mark.parametrize(
    ("app_name", "window_title", "process_name"),
    [
        ("1Password", "", ""),
        ("", "Bitwarden Web Vault", ""),
        ("", "", "keepass.exe"),
        ("KeePassXC", "", ""),
        ("LastPass", "", ""),
        ("Dashlane", "", ""),
        ("ProtonPass", "", ""),
        ("Keychain Access", "", ""),
    ],
)
def test_password_managers_skipped_completely(app_name: str, window_title: str, process_name: str) -> None:
    assert redact_sense.is_password_manager_source(app_name=app_name, window_title=window_title, process_name=process_name)
    stats: dict[str, int] = {}
    out = redact_sense.strip_secrets(
        f"plain vault note password={_PASSWORD}",
        source_app=app_name,
        window_title=window_title,
        process_name=process_name,
        stats=stats,
    )
    assert out == ""
    assert stats.get("skipped_password_manager") == 1


def test_dev_apps_not_treated_as_password_managers() -> None:
    assert not redact_sense.is_password_manager_source(app_name="Visual Studio Code", process_name="code.exe")
    assert not redact_sense.is_password_manager_source(app_name="Windows Terminal", process_name="windowsterminal.exe")


def test_build_redacted_diagnostic_brief_merges_and_skips_pm_clipboard() -> None:
    brief = redact_sense.build_redacted_diagnostic_brief(
        target=f"def auth(): return '{_OPENAI_KEY}'",
        traceback_text=f"ValueError: Authorization: Bearer {_BEARER_TOKEN}",
        git_context=f"+DB_PASSWORD={_PASSWORD}",
        clipboard_text=f"secret vault entry {_JWT_TOKEN}",
        clipboard_app="1Password",
    )
    assert brief.skipped_sources == ("clipboard",)
    assert "clipboard" not in brief.sections
    assert "[TARGET]" in brief.brief_text
    assert "[TRACEBACK]" in brief.brief_text
    assert "[GIT CONTEXT]" in brief.brief_text
    assert "[CLIPBOARD]" not in brief.brief_text
    for secret in (_OPENAI_KEY, _BEARER_TOKEN, _PASSWORD, _JWT_TOKEN):
        assert secret not in brief.brief_text
    assert brief.total_redactions >= 3


def test_arena_stress_test_redacts_all_diagnostic_channels(tmp_path: Path) -> None:
    arena_file = tmp_path / "celestia_arena.json"
    bus = _RecordingBus()
    arena = SimulationArena(arena_path=arena_file, bus=bus)
    seen_prompts: dict[str, str] = {}

    async def fake_runner(role: str, prompt: str) -> str:
        seen_prompts[role] = prompt
        if role == "judge":
            return json.dumps({
                "verdict": "CONDITIONAL",
                "confidence": 75,
                "vulnerabilities": ["Secret handling needed"],
                "hardening_patches": ["Use env vars"],
                "summary_md": "Reviewed safely.",
            })
        return f"{role} ok"

    probe_code = f'print("probe password={_PASSWORD}")'
    result = asyncio.run(
        arena.stress_test(
            f"api_key = '{_OPENAI_KEY}'",
            kind="code",
            test_code=probe_code,
            traceback_text=f"Bearer {_BEARER_TOKEN}",
            git_context=f"+OPENAI_API_KEY={_ANTHROPIC_KEY}",
            clipboard_text=f"vault_secret={_JWT_TOKEN}",
            clipboard_app="Bitwarden",
            agent_runner=fake_runner,
            run_id="arena_local_sense_test",
        )
    )

    secrets = (_OPENAI_KEY, _BEARER_TOKEN, _ANTHROPIC_KEY, _JWT_TOKEN, _PASSWORD)
    for role in ("blue", "red", "judge"):
        assert role in seen_prompts
        for secret in secrets:
            assert secret not in seen_prompts[role]
        assert "[CLIPBOARD]" not in seen_prompts[role]

    assert result["redaction_summary"]["skipped_sources"] == ["clipboard"]
    assert result["redaction_summary"]["total_redactions"] >= 3
    for secret in secrets:
        assert secret not in result["html_report"]
        assert secret not in result["target"]
        assert secret not in result["probe_output"]

    persisted_raw = arena_file.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in persisted_raw
    for _topic, payload in bus.events:
        blob = json.dumps(payload)
        for secret in secrets:
            assert secret not in blob


def test_arena_local_redact_sense_is_stdlib_only() -> None:
    mod_path = Path(__file__).resolve().parent.parent / "core" / "security" / "arena_local_redact_sense.py"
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
