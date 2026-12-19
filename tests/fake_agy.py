from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not os.environ.get("FAKE_AGY_LOG_PATH", "").strip():
    _argv = sys.argv[1:]
    if "--version" in _argv:
        sys.stdout.write(f"{os.environ.get('FAKE_AGY_VERSION', '1.5.30').strip()}\n")
        sys.stdout.flush()
        raise SystemExit(0)
    if len(_argv) >= 2 and _argv[0] == "login" and _argv[1] == "--status":
        if os.environ.get("FAKE_AGY_AUTH_OK", "1").strip() != "0":
            sys.stdout.write("Logged in as fake-user@example.com\n")
            sys.stdout.flush()
            raise SystemExit(0)
        sys.stderr.write("Not logged in\n")
        sys.stderr.flush()
        raise SystemExit(1)

import json
from pathlib import Path
import subprocess
import time


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _log_event(entry: dict) -> None:
    log_path = os.environ.get("FAKE_AGY_LOG_PATH", "").strip()
    if not log_path:
        return
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=True) + "\n")


def _handle_login_status() -> int:
    auth_ok = os.environ.get("FAKE_AGY_AUTH_OK", "1").strip() != "0"
    if auth_ok:
        sys.stdout.write("Logged in as fake-user@example.com\n")
        sys.stdout.flush()
        return 0
    sys.stderr.write("Not logged in\n")
    sys.stderr.flush()
    return 1


def main(argv: list[str]) -> int:
    _log_event({"kind": "argv", "argv": argv, "cwd": os.getcwd()})

    if "--version" in argv:
        ver = os.environ.get("FAKE_AGY_VERSION", "1.5.30").strip()
        sys.stdout.write(f"{ver}\n")
        sys.stdout.flush()
        return 0

    if len(argv) >= 2 and argv[0] == "login" and argv[1] == "--status":
        return _handle_login_status()

    # Enforce strict official CLI flag invariants
    forbidden = {"-p", "--print", "--dangerously-skip-permissions"}
    for flag in forbidden:
        if flag in argv:
            sys.stderr.write(f"Forbidden flag passed: {flag}\n")
            return 2

    required_pairs = [("--input-format", "stream-json"), ("--output-format", "stream-json")]
    for k, v in required_pairs:
        if k not in argv:
            sys.stderr.write(f"Missing required flag: {k}\n")
            return 2
        idx = argv.index(k)
        if idx + 1 >= len(argv) or argv[idx + 1] != v:
            sys.stderr.write(f"Invalid value for {k}\n")
            return 2

    mode = next((a.split("=", 1)[1] for a in argv if a.startswith("--mode=")), None)
    if mode not in {"auto", "accept-edits", "plan"} or "--disable-slash-commands" not in argv:
        sys.stderr.write("Missing valid --mode=<auto|accept-edits|plan> or --disable-slash-commands\n")
        return 2

    expect_mode = os.environ.get("FAKE_AGY_EXPECT_MODE", "").strip()
    if expect_mode and mode != expect_mode:
        sys.stderr.write(f"Expected --mode={expect_mode}, got --mode={mode}\n")
        return 2

    if "--settings" in argv:
        sidx = argv.index("--settings")
        if sidx + 1 >= len(argv):
            sys.stderr.write("Missing value for --settings\n")
            return 2
        settings_path = Path(argv[sidx + 1])
        try:
            settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception as exc:
            sys.stderr.write(f"Failed loading --settings file: {exc}\n")
            return 2
        _log_event({"kind": "settings", "settings": settings_data})
        expect_deny_raw = os.environ.get("FAKE_AGY_EXPECT_DENY", "").strip()
        if expect_deny_raw:
            deny_entries = set((settings_data.get("permissions") or {}).get("deny") or [])
            missing = [
                item.strip()
                for item in expect_deny_raw.split(",")
                if item.strip() and item.strip() not in deny_entries
            ]
            if missing:
                sys.stderr.write(f"Missing expected deny entries: {missing}\n")
                return 2

    cli_log_file: Path | None = None
    if "--log-file" in argv:
        lidx = argv.index("--log-file")
        if lidx + 1 >= len(argv):
            sys.stderr.write("Missing value for --log-file\n")
            return 2
        cli_log_file = Path(argv[lidx + 1])

    def _append_cli_log(line_text: str) -> None:
        if cli_log_file is None:
            return
        cli_log_file.parent.mkdir(parents=True, exist_ok=True)
        with cli_log_file.open("a", encoding="utf-8") as fh:
            fh.write(line_text.rstrip("\n") + "\n")

    resumed_conv = None
    if "--conversation" in argv:
        cidx = argv.index("--conversation")
        if cidx + 1 < len(argv):
            resumed_conv = argv[cidx + 1]

    conv_id = resumed_conv or os.environ.get("FAKE_AGY_CONV_ID", "conv-rsi-test-001")
    scenario = os.environ.get("FAKE_AGY_SCENARIO", "happy_path").strip()
    cwd = Path(os.getcwd())

    spawned_children: list[subprocess.Popen] = []
    if scenario == "project_slow_cancel":
        child1 = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spawned_children.append(child1)
        _log_event({"kind": "child_pid", "pid": child1.pid, "stage": "startup"})

    if scenario == "quota_before_init":
        sys.stderr.write("Quota exhausted before init\n")
        sys.stderr.flush()
        return 3

    if scenario.startswith("nested_"):
        _emit(
            {
                "event": "init",
                "conversation_id": conv_id,
                "init": {
                    "cwd": str(cwd),
                    "tools": ["read_file", "edit_file"],
                    "permission_mode": "always-proceed",
                },
            }
        )
    else:
        _emit({"event": "init", "conversation_id": conv_id, "mode": mode})

    turn_num = 0
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        content = str((msg.get("message") or {}).get("content") or "")
        turn_num += 1
        _log_event({"kind": "turn", "turn": turn_num, "resumed": bool(resumed_conv), "content": content})

        if content.startswith("/"):
            sys.stderr.write("Slash commands must not be sent to stdin\n")
            return 2

        if scenario == "quota_exhausted":
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Checking quota"})
            sys.stderr.write("Quota exhausted\n")
            sys.stderr.flush()
            return 3

        if scenario == "large_payload":
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Generating >128KB payload"})
            big_text = "LARGE_OK:" + ("X" * (140 * 1024))
            _emit(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "status": "success",
                    "response": big_text,
                    "error": None,
                    "duration_seconds": 0.05,
                    "num_turns": turn_num,
                }
            )
            continue

        if scenario == "sleep_timeout":
            time.sleep(10.0)
            continue

        if scenario == "nested_stream_json":
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "read_file",
                    },
                }
            )
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": f"nested[{turn_num}]: {content}",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": f"nested[{turn_num}]: {content}",
                        "duration_seconds": 0.42,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "nested_text_delta_fallback":
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Part 1. ",
                    },
                }
            )
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "Part 2.",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "",
                        "duration_seconds": 0.15,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "nested_error":
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "ERROR",
                        "response": "",
                        "error": "invalid model selection",
                        "duration_seconds": 0.05,
                        "num_turns": 0,
                    },
                }
            )
            continue

        if scenario == "nested_empty_plan":
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "",
                        "duration_seconds": 0.05,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_happy":
            for step_i, tool_nm in enumerate(("list_dir", "write_file", "write_file"), start=1):
                _emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "conversation_id": conv_id,
                            "step_index": step_i,
                            "state": "DONE",
                            "step_type": "tool",
                            "tool_name": tool_nm,
                        },
                    }
                )
            (cwd / "src").mkdir(parents=True, exist_ok=True)
            (cwd / "src" / "app.py").write_text("def main() -> str:\n    return 'ok'\n", encoding="utf-8")
            (cwd / "tests").mkdir(parents=True, exist_ok=True)
            (cwd / "tests" / "test_app.py").write_text(
                "from src.app import main\n\ndef test_main():\n    assert main() == 'ok'\n",
                encoding="utf-8",
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "Implemented src/app.py and tests/test_app.py.",
                        "duration_seconds": 0.05,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_plan_only":
            if mode != "plan":
                sys.stderr.write(f"project_plan_only requires --mode=plan, got {mode}\n")
                return 2
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "read_file",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "Plan: inspect project files and outline changes without writing.",
                        "duration_seconds": 0.03,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_soft_deny":
            _append_cli_log(
                'Print mode: soft-denying tool confirmation "command(npm install)" at step 2'
            )
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "summary": "Attempted command(npm install)",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "Finished with soft-denied command.",
                        "duration_seconds": 0.03,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_tool_error":
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "tool",
                        "tool_name": "run_command",
                    },
                }
            )
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 2,
                        "state": "ERROR",
                        "step_type": "tool",
                        "tool_name": "run_command",
                        "tool_info": {
                            "name": "run_command",
                            "error": {
                                "type": "TOOL_ERROR",
                                "message": "permission check failed: Bash denied",
                            },
                        },
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "",
                        "duration_seconds": 0.02,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_slow_cancel":
            child2 = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            spawned_children.append(child2)
            _log_event({"kind": "child_pid", "pid": child2.pid, "stage": "turn1"})
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Working slowly"})
            time.sleep(60.0)
            continue

        if scenario == "project_outside_write_attempt":
            _append_cli_log(
                'Print mode: soft-denying tool confirmation "write_file(../escape.txt)" at step 1'
            )
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "summary": "Outside workspace write blocked",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "Outside-workspace write was soft-denied.",
                        "duration_seconds": 0.02,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        if scenario == "project_resume":
            prev_mode = os.environ.get("FAKE_AGY_PREV_MODE", "").strip()
            if prev_mode and mode == prev_mode:
                sys.stderr.write(f"Expected mode to change from {prev_mode}, still {mode}\n")
                return 2
            _emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "summary": f"Resumed {conv_id} in {mode}",
                    },
                }
            )
            _emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": f"Resumed {conv_id} with mode={mode}: {content}",
                        "duration_seconds": 0.02,
                        "num_turns": turn_num,
                    },
                }
            )
            continue

        # Collaborative planning / build / repair scenarios
        upper = content.upper()
        if "PLAN ONLY" in upper:
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Inspecting repo files"})
            _emit(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "status": "success",
                    "response": "Draft Plan v1: add helper module feature_helper.py and unit tests in tests/test_feature_helper.py.",
                    "error": None,
                    "duration_seconds": 0.02,
                    "num_turns": turn_num,
                }
            )
            continue

        if "PLAN REVISION REQUIRED" in upper:
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Revising plan per critique"})
            _emit(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "status": "success",
                    "response": (
                        "Revised Plan v2: zero-polling pure helper in feature_helper.py, zero edits to ui/overlay.py, "
                        "preserves STATIC_SYSTEM_PROMPT and external_untrusted checks, plus tests/test_feature_helper.py."
                    ),
                    "error": None,
                    "duration_seconds": 0.02,
                    "num_turns": turn_num,
                }
            )
            continue

        if "PLAN APPROVED" in upper:
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Implementing feature in worktree"})
            if scenario == "evil_env_edit":
                (cwd / ".env").write_text("LEAKED=1\n", encoding="utf-8")
                (cwd / "feature_helper.py").write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
            elif scenario in ("repair_then_pass", "repair_still_fails"):
                (cwd / "feature_helper.py").write_text(
                    "def double(x: int) -> int:\n    return x * 3  # intentional bug for repair test\n",
                    encoding="utf-8",
                )
                (cwd / "tests").mkdir(exist_ok=True)
                (cwd / "tests" / "test_feature_helper.py").write_text(
                    "from feature_helper import double\n\ndef test_double():\n    assert double(4) == 8\n",
                    encoding="utf-8",
                )
            else:
                (cwd / "feature_helper.py").write_text(
                    "def double(x: int) -> int:\n    return x * 2\n",
                    encoding="utf-8",
                )
                (cwd / "tests").mkdir(exist_ok=True)
                (cwd / "tests" / "test_feature_helper.py").write_text(
                    "from feature_helper import double\n\ndef test_double():\n    assert double(4) == 8\n",
                    encoding="utf-8",
                )

            _emit(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "status": "success",
                    "response": "Implemented feature_helper.py and tests/test_feature_helper.py inside the isolated worktree.",
                    "error": None,
                    "duration_seconds": 0.04,
                    "num_turns": turn_num,
                }
            )
            continue

        if "SINGLE REPAIR TURN" in upper:
            _emit({"event": "step_update", "conversation_id": conv_id, "summary": "Applying repair in resumed conversation"})
            if scenario == "repair_then_pass":
                (cwd / "feature_helper.py").write_text(
                    "def double(x: int) -> int:\n    return x * 2\n",
                    encoding="utf-8",
                )
                resp_txt = "Fixed bug in feature_helper.py (x * 2)."
            else:
                (cwd / "feature_helper.py").write_text(
                    "def double(x: int) -> int:\n    return x * 5  # still broken\n",
                    encoding="utf-8",
                )
                resp_txt = "Attempted repair."
            _emit(
                {
                    "event": "result",
                    "conversation_id": conv_id,
                    "status": "success",
                    "response": resp_txt,
                    "error": None,
                    "duration_seconds": 0.03,
                    "num_turns": turn_num,
                }
            )
            continue

        # Generic multi-turn echo for direct AgyStreamSession protocol tests
        _emit({"event": "step_update", "conversation_id": conv_id, "summary": f"Processing turn {turn_num}"})
        _emit(
            {
                "event": "result",
                "conversation_id": conv_id,
                "status": "success",
                "response": f"echo[{turn_num}]: {content}",
                "error": None,
                "duration_seconds": 0.01,
                "num_turns": turn_num,
            }
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
