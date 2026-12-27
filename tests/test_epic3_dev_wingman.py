from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.bus import EventBus
from core.cognition.dev_wingman import (
    DevWingmanDetector,
    build_diagnostic_brief,
    is_blocked_path,
    redact_wingman_text,
)
from core.rsi.athena.darwin_ladder import _l2_dev_wingman_end_to_end, run_darwin_ladder
from core.steward import StewardEngine


def test_build_diagnostic_brief_fuses_all_three_modalities(tmp_path: Path) -> None:
    tb = (
        "Traceback (most recent call last):\n"
        f'  File "{tmp_path / "core" / "brain.py"}", line 42, in respond\n'
        "    raise KeyError('missing_slot')\n"
        "KeyError: 'missing_slot'\n"
    )
    velocity = {
        "thrashing": True,
        "thrash_score": 0.82,
        "revert_indicators": 2,
        "edit_churn": 95,
        "dirty_files": ["core/brain.py", ".env"],
        "hot_files": [{"path": "core/brain.py", "revisits": 4, "churn": 70}],
        "reasons": ["hot_file_revisits:core/brain.py(4)", "revert_loop:2"],
    }
    clip = "sqlite3.OperationalError: no such column: missing_slot"

    brief = build_diagnostic_brief(
        traceback_text=tb,
        git_velocity=velocity,
        clipboard_text=clip,
        repo_root=tmp_path,
    )
    assert brief["signals_present"] == ["traceback", "git_velocity", "clipboard"]
    assert brief["correlated_files"] == ["core/brain.py"]
    assert ".env" not in str(brief)
    assert brief["severity"] == "critical"
    assert 0.8 <= brief["confidence"] <= 0.99
    assert brief["recommended_actions"]
    assert "### DevWingman:" in brief["brief_markdown"]
    assert brief["clipboard_clue"]["category"] == "sql_error"


def test_redacts_secrets_across_all_merged_inputs(tmp_path: Path) -> None:
    secrets = [
        "sk-proj-test1234567890abcdef1234",
        "AIzaSyTestFakeKey1234567890abcdef",
        "ghp_1234567890abcdefghij1234567890",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "supersecretpassword123",
    ]
    tb = (
        f"Traceback: RuntimeError token={secrets[0]} api_key={secrets[1]}\n"
        f"Authorization: Bearer {secrets[4]}"
    )
    clip = (
        f"OPENAI_API_KEY={secrets[2]}\n"
        f"aws_access_key={secrets[3]}\n"
        f"postgres://admin:{secrets[5]}@db.local:5432/app\n"
    )
    brief = build_diagnostic_brief(
        traceback_text=tb,
        changed_files=["core/brain.py", ".env.local", "credentials.json", "id_rsa"],
        clipboard_text=clip,
        repo_root=tmp_path,
    )
    rendered = str(brief)
    assert brief["redacted"] is True
    for s in secrets:
        assert s not in rendered
    for blocked in (".env.local", "credentials.json", "id_rsa"):
        assert blocked not in brief["git_context"]["changed_files"]
        assert is_blocked_path(blocked) is True

    cleaned, changed = redact_wingman_text(f"token={secrets[0]}")
    assert changed is True
    assert secrets[0] not in cleaned


def test_sensitive_window_suppresses_clipboard_and_empty_inputs_return_empty() -> None:
    assert build_diagnostic_brief() == {}
    brief = build_diagnostic_brief(
        clipboard_text="sqlite3.OperationalError: no such table: secrets",
        window_title="1Password Vault",
        app_name="1Password",
    )
    assert brief == {}


def test_detector_cooldown_and_ttl() -> None:
    now = [100.0]
    det = DevWingmanDetector(cooldown_s=60.0, signal_ttl_s=30.0, clock=lambda: now[0])
    det.record_clipboard_signal("sqlite3.OperationalError: no such table: users")
    assert det.latest_clipboard_signal() is not None
    now[0] = 135.0
    assert det.latest_clipboard_signal() is None

    brief = build_diagnostic_brief(traceback_text="Traceback: ValueError bad input")
    assert det.should_emit(brief) == (True, "")
    assert det.should_emit(brief) == (False, "cooldown")
    assert det.should_emit(brief, force=True) == (True, "")
    now[0] = 210.0
    assert det.should_emit(brief) == (True, "")


def test_steward_run_sweep_emits_redacted_dev_wingman_brief(tmp_path: Path) -> None:
    async def _scenario() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        emitted: list[dict[str, Any]] = []
        bus.subscribe("steward.dev_wingman.brief", lambda ev: emitted.append(dict(ev.payload)))
        engine = StewardEngine(
            state_path=tmp_path / "steward_state.json",
            quarantine_dir=tmp_path / "quarantine",
            bus=bus,
            known_workspaces=[tmp_path],
            dev_log_paths=[],
        )
        engine._dev_wingman.record_git_velocity({
            "thrashing": True,
            "thrash_score": 0.78,
            "revert_indicators": 1,
            "dirty_files": ["core/app.py"],
        })
        engine._dev_wingman.record_clipboard_signal(
            "sqlite3.OperationalError: no such column: foo token=sk-proj-secret1234567890abcdef"
        )
        res = await engine.run_sweep(
            kind="dev_wingman",
            workspace_path=str(tmp_path),
            error_text="Traceback: RuntimeError token=sk-proj-secret1234567890abcdef",
        )
        return emitted, res, engine.get_status()

    emitted, res, status = asyncio.run(_scenario())
    assert res["ok"] is True
    wingman = res["results"]["dev_wingman"]
    assert wingman["emitted"] is True
    assert len(emitted) == 1
    assert "sk-proj-secret1234567890abcdef" not in str(emitted[0])
    assert emitted[0]["signals_present"] == ["traceback", "git_velocity", "clipboard"]
    assert status["stats"]["dev_wingman_briefs_emitted"] == 1
    assert any(row.get("kind") == "dev_wingman_brief" for row in status["recent_ledger"])


def test_darwin_ladder_l2_dev_wingman_end_to_end_passes() -> None:
    root = Path(__file__).resolve().parent.parent
    passed, detail = _l2_dev_wingman_end_to_end(root)
    assert passed is True, detail
    ladder = run_darwin_ladder(root)
    entry = next(r for r in ladder["challenges"] if r["id"] == "l2_dev_wingman_end_to_end")
    assert entry["passed"] is True, entry["detail"]
