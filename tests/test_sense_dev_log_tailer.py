from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from core.steward import StewardEngine
from plugins.senses.dev_log_tailer import (
    DevLogTracebackTailerSense,
    discover_log_files,
    extract_tracebacks,
    is_blocked_secret_path,
    redact_secrets,
)

PY_TB_1 = (
    "INFO server starting\n"
    "Traceback (most recent call last):\n"
    '  File "app/main.py", line 42, in handle_request\n'
    '  File "app/db.py", line 18, in query\n'
    "RuntimeError: connection dropped for 0x7f3a12bc\n"
)

PY_TB_2 = (
    "Traceback (most recent call last):\n"
    '  File "app/worker.py", line 91, in run_job\n'
    "ValueError: invalid payload id\n"
)

NODE_TB = (
    "Uncaught TypeError: Cannot read properties of undefined (reading 'token')\n"
    "    at processAuth (/srv/web/auth.ts:14:9)\n"
    "    at async Server.<anonymous> (/srv/web/server.ts:88:5)\n"
)


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit_nowait(self, event: Any) -> None:
        self.events.append(event)


def test_incremental_tailing_and_rotation(tmp_path: Path) -> None:
    log_file = tmp_path / "dev.log"
    log_file.write_bytes(PY_TB_1.encode("utf-8"))

    tailer = DevLogTracebackTailerSense(log_paths=[log_file], dedupe_window_s=60.0)
    r1 = tailer.scan_once()
    assert r1["ok"] is True
    assert r1["bytes_read"] == len(PY_TB_1.encode("utf-8"))
    assert len(r1["crashes"]) == 1
    assert r1["crashes"][0]["runtime"] == "python"
    assert r1["crashes"][0]["exception_type"] == "RuntimeError"
    assert r1["crashes"][0]["top_frame"] == "app/db.py:18 in query"

    # Unchanged file must not be re-read
    r2 = tailer.scan_once()
    assert r2["bytes_read"] == 0
    assert r2["crashes"] == []

    # Appending only reads newly added bytes
    with log_file.open("ab") as fh:
        fh.write(PY_TB_2.encode("utf-8"))
    r3 = tailer.scan_once()
    assert r3["bytes_read"] == len(PY_TB_2.encode("utf-8"))
    assert len(r3["crashes"]) == 1
    assert r3["crashes"][0]["exception_type"] == "ValueError"

    # Truncation/rotation resets offset and parses new crash
    log_file.write_bytes(NODE_TB.encode("utf-8"))
    r4 = tailer.scan_once()
    assert r4["bytes_read"] == len(NODE_TB.encode("utf-8"))
    assert len(r4["crashes"]) == 1
    assert r4["crashes"][0]["runtime"] == "node"
    assert r4["crashes"][0]["exception_type"] == "TypeError"
    assert "auth.ts:14:9" in r4["crashes"][0]["top_frame"]


def test_split_python_traceback_stitching(tmp_path: Path) -> None:
    log_file = tmp_path / "split.log"
    part1 = (
        "Traceback (most recent call last):\n"
        '  File "app/sync.py", line 11, in pull\n'
    )
    part2 = "KeyError: 'cursor'\n"
    log_file.write_text(part1, encoding="utf-8")

    tailer = DevLogTracebackTailerSense(log_paths=[log_file])
    r1 = tailer.scan_once()
    assert r1["crashes"] == []

    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(part2)
    r2 = tailer.scan_once()
    assert len(r2["crashes"]) == 1
    assert r2["crashes"][0]["exception_type"] == "KeyError"
    assert r2["crashes"][0]["top_frame"] == "app/sync.py:11 in pull"


def test_secret_redaction_before_emit() -> None:
    secrets = [
        "sk-proj-1234567890abcdefghijklmnop",
        "nvapi-ABCDEF1234567890abcdef",
        "ghp_1234567890abcdef1234567890",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "supersecretpw",
        "my_secret_value_123",
        "PRIVATEKEYMATERIAL",
    ]
    raw = (
        "Traceback (most recent call last):\n"
        '  File "app/auth.py", line 9, in login\n'
        f"RuntimeError: fail key={secrets[0]} nv={secrets[1]} gh={secrets[2]} "
        f"Bearer {secrets[3]} postgres://admin:{secrets[4]}@db:5432/app "
        f"API_KEY={secrets[5]} "
        f"-----BEGIN RSA PRIVATE KEY-----\n{secrets[6]}\n-----END RSA PRIVATE KEY-----\n"
    )
    crashes, _ = extract_tracebacks(raw, source_path="auth.log")
    assert len(crashes) == 1
    assert crashes[0]["redacted"] is True
    serialized = json.dumps(crashes)
    assert "[REDACTED]" in serialized
    for secret in secrets:
        assert secret not in serialized

    redacted, changed = redact_secrets("ok message")
    assert redacted == "ok message"
    assert changed is False


def test_env_and_secret_files_never_read(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_local = tmp_path / ".env.local"
    key_file = tmp_path / "server.key"
    for p in (env_file, env_local, key_file):
        p.write_text(PY_TB_1, encoding="utf-8")
        assert is_blocked_secret_path(p) is True

    assert discover_log_files([tmp_path]) == []

    tailer = DevLogTracebackTailerSense(log_paths=[env_file, env_local, key_file])
    res = tailer.scan_once()
    assert res["skipped_secret_files"] == 3
    assert res["bytes_read"] == 0
    assert res["crashes"] == []


def test_deduplication_and_window_expiry(tmp_path: Path) -> None:
    log_file = tmp_path / "app.log"
    log_file.write_bytes(PY_TB_1.encode("utf-8"))
    now = [100.0]
    tailer = DevLogTracebackTailerSense(
        log_paths=[log_file],
        dedupe_window_s=60.0,
        clock=lambda: now[0],
    )

    r1 = tailer.scan_once()
    assert len(r1["crashes"]) == 1
    assert r1["crashes"][0]["occurrences"] == 1

    # Same exception with a different hex address inside window -> suppressed
    now[0] = 120.0
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(PY_TB_1.replace("0x7f3a12bc", "0xdeadbeef"))
    r2 = tailer.scan_once()
    assert r2["crashes"] == []
    assert r2["suppressed_duplicates"] == 1

    # After window expires -> re-emits with cumulative occurrence count
    now[0] = 200.0
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(PY_TB_1.replace("0x7f3a12bc", "0x11223344"))
    r3 = tailer.scan_once()
    assert len(r3["crashes"]) == 1
    assert r3["crashes"][0]["occurrences"] == 3


def test_steward_engine_dev_log_sweep_integration(tmp_path: Path) -> None:
    log_file = tmp_path / "vite_dev.log"
    secret = "sk-proj-9999999999secretvalue999"
    log_file.write_text(
        f"Traceback (most recent call last):\n"
        f'  File "web/server.py", line 15, in boot\n'
        f"RuntimeError: bad token {secret}\n",
        encoding="utf-8",
    )
    bus = _FakeBus()
    engine = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        bus=bus,
        known_workspaces=[tmp_path],
        dev_log_paths=[log_file],
    )

    res = asyncio.run(engine.run_sweep(kind="dev_logs", workspace_path=str(tmp_path), force=True))
    assert res["ok"] is True
    crashes = res["results"]["dev_logs"]["crashes"]
    assert len(crashes) == 1
    assert secret not in json.dumps(res)
    assert "[REDACTED]" in crashes[0]["message"]

    tb_events = [e for e in bus.events if getattr(e, "topic", "") == "steward.dev_log.traceback"]
    assert len(tb_events) == 1
    assert any(item.get("kind") == "dev_log_traceback" for item in res["status"]["recent_ledger"])
