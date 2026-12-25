from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import EventBus
from core.snapshots import CheckpointManager
from core.steward import StewardEngine, discover_imported_source_files
from core.tools.registry import ToolContext, ToolRegistry
from core.vision import (
    CapturedImage,
    capture_error_screen_context,
    extract_error_context_from_text,
)


def _init_committed_repo(
    repo_dir: Path,
    *,
    calc_src: str = "def add(a: int, b: int) -> int:\n    return a - b\n",
    test_src: str = "from pkg.calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
) -> None:
    (repo_dir / "pkg").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "pkg" / "calc.py").write_text(calc_src, encoding="utf-8")
    (repo_dir / "tests" / "test_calc.py").write_text(test_src, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "committed baseline"], cwd=str(repo_dir), check=True, capture_output=True)


def test_extract_error_context_from_text_tracebacks_pytest_and_boundaries(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    (ws / "pkg").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    calc_file = ws / "pkg" / "calc.py"
    test_file = ws / "tests" / "test_calc.py"
    calc_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    test_file.write_text("from pkg.calc import add\n", encoding="utf-8")

    outside_file = tmp_path / "secret.py"
    outside_file.write_text("x = 1\n", encoding="utf-8")

    # 1) Python traceback with absolute workspace path, site-packages, and outside traversal
    tb_text = (
        "Traceback (most recent call last):\n"
        f'  File "{outside_file}", line 1, in <module>\n'
        '  File "../escape.py", line 2, in bad\n'
        '  File "/usr/lib/python3.13/site-packages/pytest/_runner.py", line 99, in run\n'
        f'  File "{test_file}", line 5, in test_add\n'
        '  File "pkg\\calc.py", line 2, in add\n'
        "TypeError: unsupported operand type(s) for object at 0x00007FF12345\n"
    )
    ctx1 = extract_error_context_from_text(tb_text, workspace_root=ws)
    assert ctx1["has_error"] is True
    assert ctx1["error_type"] == "TypeError"
    assert ctx1["files"] == ["tests/test_calc.py", "pkg/calc.py"]
    assert all(f not in ctx1["files"] for f in ("secret.py", "../escape.py"))
    assert len(ctx1["locations"]) == 2
    assert ctx1["locations"][1] == {"file": "pkg/calc.py", "line": 2, "function": "add", "exists": True}
    assert ctx1["fingerprint"]

    # Fingerprint stays stable across hex memory addresses & durations
    tb_text_2 = tb_text.replace("0x00007FF12345", "0xDEADBEEF9999") + "\n1 failed in 0.42s\n"
    ctx2 = extract_error_context_from_text(tb_text_2, workspace_root=ws)
    assert ctx2["fingerprint"] == ctx1["fingerprint"]

    # 2) Pytest FAILED / E lines -> AssertionError + failed node extraction
    pytest_out = (
        "=== FAILURES ===\n"
        "E       assert -1 == 5\n"
        "E        +  where -1 = add(2, 3)\n"
        "FAILED tests/test_calc.py::test_add - AssertionError: assert -1 == 5\n"
    )
    ctx_pt = extract_error_context_from_text(pytest_out, workspace_root=ws)
    assert ctx_pt["has_error"] is True
    assert ctx_pt["error_type"] == "AssertionError"
    assert ctx_pt["failed_tests"] == ["tests/test_calc.py::test_add"]
    assert "tests/test_calc.py" in ctx_pt["files"]
    assert ctx_pt["fingerprint"]

    # 3) SyntaxError with py_compile parenthetical path
    syn_out = f"Sorry: SyntaxError: invalid syntax ({calc_file}, line 1)"
    ctx_syn = extract_error_context_from_text(syn_out, workspace_root=ws)
    assert ctx_syn["has_error"] is True
    assert ctx_syn["error_type"] == "SyntaxError"
    assert ctx_syn["files"] == ["pkg/calc.py"]
    assert ctx_syn["locations"][0]["line"] == 1

    # 4) Benign IDE / passing output returns has_error=False
    assert extract_error_context_from_text("main.py - Visual Studio Code", workspace_root=ws)["has_error"] is False
    assert extract_error_context_from_text("12 passed in 0.41s", workspace_root=ws)["has_error"] is False
    assert extract_error_context_from_text("", workspace_root=ws)["has_error"] is False


@pytest.mark.asyncio
async def test_capture_error_screen_context_ram_only_and_privacy_short_circuit(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "calc.py").write_text("x = 1\n", encoding="utf-8")

    ocr_called = [0]

    def _fake_capture() -> CapturedImage:
        return CapturedImage(
            b64_jpeg="ZmFrZS1yYW0tb25seS1mcmFtZQ==",
            width=1280,
            height=720,
            target_title="Windows Terminal - pytest",
            process="WindowsTerminal.exe",
        )

    def _fake_ocr(_b64: str) -> dict[str, Any]:
        ocr_called[0] += 1
        return {
            "ok": True,
            "text": "FAILED tests/test_calc.py::test_add\n  File \"pkg/calc.py\", line 1, in <module>\nAssertionError: boom",
        }

    # Privacy blackout short-circuits BEFORE OCR runs
    blocked_res = await capture_error_screen_context(
        workspace_root=ws,
        capture_fn=_fake_capture,
        ocr_fn=_fake_ocr,
        privacy_check_fn=lambda _t, _p: (True, "privacy_mode"),
    )
    assert blocked_res["ok"] is False
    assert blocked_res["privacy_blocked"] is True
    assert blocked_res["reason"] == "privacy_blackout:privacy_mode"
    assert ocr_called[0] == 0

    # Clean capture runs local OCR strictly in RAM and extracts error context
    ok_res = await capture_error_screen_context(
        workspace_root=ws,
        capture_fn=_fake_capture,
        ocr_fn=_fake_ocr,
        privacy_check_fn=lambda _t, _p: (False, ""),
    )
    assert ok_res["ok"] is True
    assert ok_res["ocr_ok"] is True
    assert ocr_called[0] == 1
    assert ok_res["error_context"]["has_error"] is True
    assert ok_res["error_context"]["files"] == ["tests/test_calc.py", "pkg/calc.py"]
    assert ok_res["error_context"]["failed_tests"] == ["tests/test_calc.py::test_add"]
    assert ok_res["error_context"]["error_type"] == "AssertionError"
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.jpeg")) == []
    assert list(tmp_path.rglob("*.png")) == []


@pytest.mark.asyncio
async def test_debug_spiral_clean_repo_speculative_solve_verify_approve_and_undo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key1 = "nvapi-CrownKeySpec1111111111111"
    key2 = "nvapi-StewardKeySpec22222222222"
    monkeypatch.setenv("NVIDIA_API_KEY", key1)
    monkeypatch.setenv("NVIDIA_API_KEY_2", key2)

    repo = tmp_path / "clean_repo"
    buggy_src = "def add(a: int, b: int) -> int:\n    return a - b\n"
    _init_committed_repo(repo, calc_src=buggy_src)

    # Confirm AST import resolver maps tests/test_calc.py -> pkg/calc.py even though git tree is clean
    assert discover_imported_source_files(repo, ["tests/test_calc.py"]) == ["pkg/calc.py"]

    auth_headers: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        auth_headers.append(str(req.headers.get("authorization") or ""))
        payload = {
            "candidates": [
                {
                    "rationale": "Wrong multiply guess",
                    "file": "pkg/calc.py",
                    "search": "return a - b",
                    "replace": "return a * b",
                },
                {
                    "rationale": "Fix subtraction typo to addition",
                    "file": "pkg/calc.py",
                    "search": "return a - b",
                    "replace": "return a + b",
                },
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 70},
            },
        )

    def _fake_capture() -> CapturedImage:
        return CapturedImage(
            b64_jpeg="ZmFrZS1zY3JlZW4=",
            width=1280,
            height=720,
            target_title="Code.exe - clean_repo",
            process="Code.exe",
        )

    def _fake_ocr(_b64: str) -> dict[str, Any]:
        return {
            "ok": True,
            "text": (
                "=== FAILURES ===\n"
                "E   assert -1 == 5\n"
                "FAILED tests/test_calc.py::test_add - AssertionError: assert -1 == 5\n"
            ),
        }

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    verified_events: list[dict[str, Any]] = []
    bus.subscribe("steward.speculative_fix.verified", lambda ev: verified_events.append(dict(ev.payload)))

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    cp_mgr = CheckpointManager(store_dir=tmp_path / "checkpoints")
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        bus=bus,
        state=SimpleNamespace(active_workspace_path=str(repo), fullscreen_active=False, privacy_mode=False),
        brain=brain,
        checkpoint_manager=cp_mgr,
        screen_capturer=_fake_capture,
        screen_ocr_fn=_fake_ocr,
        speculative_solver_cooldown_s=180.0,
    )
    try:
        res = await steward.on_debug_spiral_event({"alternations": 15})
        await bus.drain()

        assert res["ok"] is True
        assert res["verified"] is True
        assert res["suppressed"] is False
        assert res["shadow_cleaned"] is True
        assert not (repo / ".kiri_shadow").exists()
        assert auth_headers == [f"Bearer {key2}"]

        # Live repo untouched before approval
        assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == buggy_src

        prop = res["proposal"]
        assert prop is not None
        assert prop["kind"] == "apply_shadow_patch"
        assert "-    return a - b" in prop["payload"]["unified_diff"]
        assert "+    return a + b" in prop["payload"]["unified_diff"]
        assert prop["payload"]["tests_passed"] == ["tests/test_calc.py"]

        stats = steward.get_status()["stats"]
        assert stats["speculative_solves_attempted"] == 1
        assert stats["speculative_solves_verified"] == 1
        assert stats["speculative_solves_suppressed"] == 0
        assert len(verified_events) == 1
        assert verified_events[0]["target_file"] == "pkg/calc.py"

        # Approve -> applies verified patch; Undo -> restores byte-exact original
        app_res = await steward.approve_proposal(prop["id"])
        assert app_res["ok"] is True
        assert "return a + b" in (repo / "pkg" / "calc.py").read_text(encoding="utf-8")

        act_id = app_res["result"]["ledger_entry"]["id"]
        undo_res = await steward.undo_action(act_id)
        assert undo_res["ok"] is True
        assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == buggy_src
    finally:
        await brain.close()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_struggle_signal_syntax_error_and_unverified_suppression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-CrownKeyStruggle11111111")
    monkeypatch.setenv("NVIDIA_API_KEY_2", "nvapi-StewardKeyStruggle2222222")

    # Part A: Failing candidates NEVER stage a proposal or nudge
    repo_fail = tmp_path / "repo_fail"
    _init_committed_repo(repo_fail)

    def _bad_handler(_req: httpx.Request) -> httpx.Response:
        bad_payload = {
            "candidates": [
                {
                    "rationale": "Breaks syntax",
                    "file": "pkg/calc.py",
                    "search": "return a - b",
                    "replace": "return a + (",
                },
                {
                    "rationale": "Still wrong math",
                    "file": "pkg/calc.py",
                    "search": "return a - b",
                    "replace": "return a // b",
                },
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(bad_payload)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            },
        )

    brain_fail = HybridBrain({}, transport=httpx.MockTransport(_bad_handler))
    st_fail = StewardEngine(
        state_path=tmp_path / "steward_fail.json",
        quarantine_dir=tmp_path / "q_fail",
        brain=brain_fail,
        state=SimpleNamespace(active_workspace_path=str(repo_fail), fullscreen_active=False, privacy_mode=False),
    )
    try:
        res_fail = await st_fail.on_struggle_signal(
            {
                "traceback": (
                    "Traceback (most recent call last):\n"
                    f'  File "{repo_fail / "tests" / "test_calc.py"}", line 5, in test_add\n'
                    "AssertionError: assert -1 == 5\n"
                )
            }
        )
        assert res_fail["ok"] is True
        assert res_fail["verified"] is False
        assert res_fail["suppressed"] is True
        assert res_fail["proposal"] is None
        assert st_fail.get_status()["pending_proposals"] == []
        stats = st_fail.get_status()["stats"]
        assert stats["speculative_solves_attempted"] == 1
        assert stats["speculative_solves_verified"] == 0
        assert stats["speculative_solves_suppressed"] == 1
        assert not (repo_fail / ".kiri_shadow").exists()
    finally:
        await brain_fail.close()

    # Part B: Valid fix for SyntaxError on struggle_signal stages apply_shadow_patch (never shadow_fix)
    repo_syn = tmp_path / "repo_syn"
    _init_committed_repo(repo_syn, calc_src="def add(a: int, b: int) -> int\n    return a + b\n")

    def _fix_handler(_req: httpx.Request) -> httpx.Response:
        ok_payload = {
            "candidates": [
                {
                    "rationale": "Restore missing colon in add signature",
                    "file": "pkg/calc.py",
                    "search": "def add(a: int, b: int) -> int",
                    "replace": "def add(a: int, b: int) -> int:",
                }
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ok_payload)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            },
        )

    brain_syn = HybridBrain({}, transport=httpx.MockTransport(_fix_handler))
    st_syn = StewardEngine(
        state_path=tmp_path / "steward_syn.json",
        quarantine_dir=tmp_path / "q_syn",
        brain=brain_syn,
        state=SimpleNamespace(active_workspace_path=str(repo_syn), fullscreen_active=False, privacy_mode=False),
    )
    try:
        res_syn = await st_syn.on_struggle_signal(
            {"error_text": f"SyntaxError: expected ':' ({repo_syn / 'pkg' / 'calc.py'}, line 1)"}
        )
        assert res_syn["ok"] is True
        assert res_syn["verified"] is True
        assert res_syn["proposal"]["kind"] == "apply_shadow_patch"
        assert not (repo_syn / ".kiri_shadow").exists()
    finally:
        await brain_syn.close()


@pytest.mark.asyncio
async def test_speculative_solver_guards_cooldown_dedupe_and_tool_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-CrownKeyGuards1111111111")
    monkeypatch.delenv("NVIDIA_API_KEY_2", raising=False)

    repo = tmp_path / "repo_guards"
    _init_committed_repo(repo)
    tb = (
        "Traceback (most recent call last):\n"
        f'  File "{repo / "tests" / "test_calc.py"}", line 5, in test_add\n'
        "AssertionError: assert -1 == 5\n"
    )

    llm_calls = [0]

    def _ok_handler(_req: httpx.Request) -> httpx.Response:
        llm_calls[0] += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "candidates": [
                                        {
                                            "rationale": "Fix add()",
                                            "file": "pkg/calc.py",
                                            "search": "return a - b",
                                            "replace": "return a + b",
                                        }
                                    ]
                                }
                            )
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            },
        )

    clock_now = [500.0]
    facts: dict[str, Any] = {"vitals.on_ac": True, "vitals.cpu_percent": 15.0}
    state = SimpleNamespace(
        active_workspace_path=str(repo),
        fullscreen_active=False,
        privacy_mode=False,
        get_fact=lambda k: facts.get(k),
    )
    brain = HybridBrain({}, transport=httpx.MockTransport(_ok_handler))
    st = StewardEngine(
        state_path=tmp_path / "steward_guards.json",
        quarantine_dir=tmp_path / "q_guards",
        brain=brain,
        state=state,
        clock=lambda: clock_now[0],
        speculative_solver_cooldown_s=180.0,
    )
    try:
        # 1) Privacy blackout blocks execution
        state.privacy_mode = True
        r_priv = await st.solve_error_speculatively(tb)
        assert r_priv["skipped"] is True
        assert "privacy_blackout" in r_priv["reason"]
        state.privacy_mode = False

        # 2) AC/CPU/fullscreen guard blocks execution
        facts["vitals.on_ac"] = False
        r_bat = await st.solve_error_speculatively(tb)
        assert r_bat["skipped"] is True
        assert r_bat["reason"] == "shadow_furnace_blocked"
        facts["vitals.on_ac"] = True

        # 3) Foreground-busy single-key yields before creating shadow worktree
        brain._foreground_inflight = 1
        r_fg = await st.solve_error_speculatively(tb)
        assert r_fg["skipped"] is True
        assert r_fg["reason"] == "foreground_busy_single_key"
        brain._foreground_inflight = 0

        # 4) First clean call succeeds and verifies patch
        r1 = await st.solve_error_speculatively(tb)
        assert r1["verified"] is True
        assert llm_calls[0] == 1

        # 5) Within cooldown -> skipped
        clock_now[0] += 60.0
        r_cd = await st.solve_error_speculatively(tb)
        assert r_cd["skipped"] is True
        assert r_cd["reason"] == "speculative_cooldown"

        # 6) After cooldown, identical error fingerprint -> deduplicated
        clock_now[0] += 200.0
        r_dup = await st.solve_error_speculatively(tb)
        assert r_dup["skipped"] is True
        assert r_dup["reason"] == "duplicate_error_fingerprint"
        assert llm_calls[0] == 1

        # 7) force=True via steward_run_sweep(kind="speculative_solve") bypasses cooldown + dedupe
        from core.steward import register_steward_tools

        reg = ToolRegistry()
        register_steward_tools(reg, st)
        t_res = await reg.execute(
            "steward_run_sweep",
            {"kind": "speculative_solve", "workspace_path": str(repo), "error_text": tb, "force": True},
            ToolContext(registry=reg, active_workspace_path=str(repo)),
        )
        assert t_res.ok is True
        payload = json.loads(t_res.output)
        assert payload["results"]["speculative_solve"]["verified"] is True
        assert llm_calls[0] == 2
    finally:
        await brain.close()


def test_no_shell_true_in_vision_or_steward() -> None:
    root = Path(__file__).resolve().parent.parent
    for rel in ("core/vision.py", "core/steward.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "shell=True" not in src
