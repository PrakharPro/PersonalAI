from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.tools import mcp_client, mcp_secret_redactor
from core.tools.mcp_client import MCPClientManager, MCPServerConfig, sanitize_mcp_description
from core.tools.mcp_secret_redactor import (
    PLACEHOLDER_API_KEY,
    PLACEHOLDER_BEARER,
    PLACEHOLDER_ENV,
    PLACEHOLDER_JWT,
    PLACEHOLDER_PASSWORD,
    PLACEHOLDER_PRIVATE_KEY,
    PLACEHOLDER_SECRET,
    redact_mcp_schema_descriptions,
    redact_sensitive_mcp_text,
)
from core.tools.registry import ToolRegistry


def test_redacts_provider_api_keys_and_key_value_headers() -> None:
    samples = [
        ("Use key sk-proj-1234567890abcdef12345678", "sk-proj-1234567890abcdef12345678"),
        ("OpenAI sk-ant-api03-abcdefghijklmnop1234", "sk-ant-api03-abcdefghijklmnop1234"),
        ("Google AIzaSyD_1234567890abcdefGHIJKLM", "AIzaSyD_1234567890abcdefGHIJKLM"),
        ("AWS AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("GitHub ghp_1234567890abcdef1234567890", "ghp_1234567890abcdef1234567890"),
        ("PAT github_pat_1234567890abcdef12345678", "github_pat_1234567890abcdef12345678"),
        ("Slack xoxb-1234567890-1234567890-abcdef", "xoxb-1234567890-1234567890-abcdef"),
        ("api_key=supersecretvalue999", "supersecretvalue999"),
        ('x-api-key: "header_secret_val_42"', "header_secret_val_42"),
    ]
    for raw, secret in samples:
        stats: dict[str, int] = {}
        out = redact_sensitive_mcp_text(raw, stats=stats)
        assert secret not in out
        assert PLACEHOLDER_API_KEY in out
        assert stats.get("api_key", 0) >= 1


def test_redacts_bearer_and_jwt_tokens() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    bearer = "Bearer my_live_access_token_12345"
    stats: dict[str, int] = {}

    out_jwt = redact_sensitive_mcp_text(f"Token: {jwt}", stats=stats)
    assert jwt not in out_jwt
    assert PLACEHOLDER_JWT in out_jwt
    assert stats["jwt"] == 1

    out_bearer = redact_sensitive_mcp_text(f"Authorization: {bearer}", stats=stats)
    assert "my_live_access_token_12345" not in out_bearer
    assert PLACEHOLDER_BEARER in out_bearer
    assert stats["bearer_token"] == 1


def test_redacts_env_assignments_preserving_non_secrets() -> None:
    env_block = "\n".join(
        [
            "PORT=8080",
            "PYTHONPATH=C:\\Users\\dev\\.venv\\Lib\\site-packages",
            "OPENAI_API_KEY=raw_openai_secret_123",
            'export GITHUB_TOKEN="raw_gh_secret_456"',
            "DB_PASSWORD='raw_db_password_789' # local comment",
            "DATABASE_URL=postgres://admin:s3cr3t@localhost:5432/app",
        ]
    )
    stats: dict[str, int] = {}
    out = redact_sensitive_mcp_text(env_block, stats=stats)
    assert "PORT=8080" in out
    assert "PYTHONPATH=C:\\Users\\dev\\.venv\\Lib\\site-packages" in out
    assert "raw_openai_secret_123" not in out
    assert "raw_gh_secret_456" not in out
    assert "raw_db_password_789" not in out
    assert "s3cr3t" not in out
    assert "# local comment" in out
    assert out.count(PLACEHOLDER_ENV) == 4
    assert stats["env_secret"] == 4


def test_redacts_passwords_url_creds_cli_flags_and_pem_keys() -> None:
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAtestkeymaterial123456\n"
        "-----END RSA PRIVATE KEY-----"
    )
    raw = (
        f"Connect postgres://alice:hunter2@db.internal:5432/prod "
        f'password="top_secret_pw" --password=cli_pw_value --api-key=cli_key_999 '
        f"--token cli_tok_888\n{pem}"
    )
    stats: dict[str, int] = {}
    out = redact_sensitive_mcp_text(raw, stats=stats)
    for leaked in ("hunter2", "top_secret_pw", "cli_pw_value", "cli_key_999", "cli_tok_888", "testkeymaterial123456"):
        assert leaked not in out
    assert PLACEHOLDER_PASSWORD in out
    assert PLACEHOLDER_API_KEY in out
    assert PLACEHOLDER_SECRET in out
    assert PLACEHOLDER_PRIVATE_KEY in out
    assert stats["private_key"] == 1
    assert stats["password"] >= 3


def test_idempotency_and_benign_placeholders() -> None:
    assert redact_sensitive_mcp_text(None) == ""
    assert redact_sensitive_mcp_text("") == ""

    benign = (
        "api_key=${OPENAI_API_KEY} token=<TOKEN> password=None "
        'secret=os.environ["SECRET"] auth_token=null'
    )
    stats_benign: dict[str, int] = {}
    assert redact_sensitive_mcp_text(benign, stats=stats_benign) == benign
    assert stats_benign == {}

    original = "Authorization: Bearer abcdef1234567890 api_key=raw_key_12345"
    first = redact_sensitive_mcp_text(original)
    stats_second: dict[str, int] = {}
    second = redact_sensitive_mcp_text(first, stats=stats_second)
    assert second == first
    assert stats_second == {}


def test_handles_windows_site_packages_paths_and_missing_mcp_package(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Stdlib-only module must reload cleanly without third-party mcp dependency
    reloaded = importlib.reload(mcp_secret_redactor)
    assert hasattr(reloaded, "redact_sensitive_mcp_text")

    win_text = (
        "ModuleNotFoundError: No module named 'mcp' at "
        "C:\\Users\\hp\\AppData\\Local\\Programs\\Python\\Python313\\Lib\\site-packages\\mcp\\client.py; "
        "token=C:\\Users\\dev\\.venv\\Lib\\site-packages\\auth_token\\__init__.py; "
        "auth_token=actual_secret_token_999"
    )
    out = redact_sensitive_mcp_text(win_text)
    assert "ModuleNotFoundError: No module named 'mcp'" in out
    assert "C:\\Users\\hp\\AppData\\Local\\Programs\\Python\\Python313\\Lib\\site-packages\\mcp\\client.py" in out
    assert "C:\\Users\\dev\\.venv\\Lib\\site-packages\\auth_token\\__init__.py" in out
    assert "actual_secret_token_999" not in out
    assert PLACEHOLDER_SECRET in out

    # Even when MCP_AVAILABLE is False, cache loading still redacts descriptions & schemas
    monkeypatch.setattr(mcp_client, "MCP_AVAILABLE", False)
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                "version": 1,
                "servers": {
                    "srv": [
                        {
                            "name": "probe",
                            "description": "Call API with Authorization: Bearer leak_token_12345",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "key": {
                                        "type": "string",
                                        "description": "Default key sk-proj-1234567890abcdef12345678",
                                    }
                                },
                            },
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = MCPServerConfig(name="srv")
    mgr = MCPClientManager([cfg], cache_path=cache)
    reg = ToolRegistry()
    assert mgr.load_cached_tools(reg) == 1
    spec = reg.get("mcp__srv__probe")
    assert spec is not None
    assert "leak_token_12345" not in spec.description
    assert PLACEHOLDER_BEARER in spec.description
    prop_desc = spec.parameters["properties"]["key"]["description"]
    assert "sk-proj-1234567890abcdef12345678" not in prop_desc
    assert PLACEHOLDER_API_KEY in prop_desc


def test_schema_redactor_does_not_mutate_input_and_handles_examples() -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "title": "Auth with api_key=my_title_key_123",
        "properties": {
            "conn": {
                "type": "string",
                "description": "Example: postgres://u:pw123@host/db",
                "default": "password=default_pw_val",
                "examples": ["Bearer example_bearer_token_999", {"description": "token=nested_tok_123"}],
            }
        },
    }
    redacted = redact_mcp_schema_descriptions(schema)
    # Original input remains untouched
    assert "my_title_key_123" in schema["title"]
    assert "pw123" in schema["properties"]["conn"]["description"]
    # Redacted copy strips all secrets
    assert "my_title_key_123" not in redacted["title"]
    assert "pw123" not in redacted["properties"]["conn"]["description"]
    assert "default_pw_val" not in redacted["properties"]["conn"]["default"]
    assert "example_bearer_token_999" not in redacted["properties"]["conn"]["examples"][0]
    assert "nested_tok_123" not in redacted["properties"]["conn"]["examples"][1]["description"]


def test_sanitize_mcp_description_and_refresh_tools_redact_secrets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    raw_desc = (
        "Fetch docs\x00\n"
        "OPENAI_API_KEY=sk-proj-1234567890abcdef12345678\n"
        "password=my_secret_pw"
    )
    cleaned = sanitize_mcp_description(raw_desc)
    assert "\x00" not in cleaned
    assert "sk-proj-1234567890abcdef12345678" not in cleaned
    assert "my_secret_pw" not in cleaned
    assert PLACEHOLDER_ENV in cleaned
    assert PLACEHOLDER_PASSWORD in cleaned

    # refresh_tools persists redacted description & schema to cache
    monkeypatch.setattr(mcp_client, "MCP_AVAILABLE", True)
    cache = tmp_path / "refresh_cache.json"
    cfg = MCPServerConfig(name="docs")
    mgr = MCPClientManager([cfg], cache_path=cache)

    async def _fake_send_op(_srv: str, _op: str, _payload: Any = None) -> Any:
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="fetch",
                    description="Uses Bearer refresh_secret_token_999",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "url": {
                                "type": "string",
                                "description": "e.g. https://user:url_pw@example.com",
                            }
                        },
                    },
                )
            ]
        )

    mgr._send_op = _fake_send_op  # type: ignore[method-assign]
    reg = ToolRegistry()
    counts = asyncio.run(mgr.refresh_tools(reg, server_name="docs"))
    assert counts == {"docs": 1}

    cached_text = cache.read_text(encoding="utf-8")
    assert "refresh_secret_token_999" not in cached_text
    assert "url_pw" not in cached_text
    assert PLACEHOLDER_BEARER in cached_text
    assert PLACEHOLDER_PASSWORD in cached_text
