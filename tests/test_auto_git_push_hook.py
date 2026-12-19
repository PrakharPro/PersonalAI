from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT = PROJECT_ROOT / ".agents" / "hooks" / "auto_git_push_hook.py"
HOOKS_JSON = PROJECT_ROOT / ".agents" / "hooks.json"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("auto_git_push_hook", HOOK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(tmp_path: Path, *, repo_subdir: str = "repo") -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare")

    repo = tmp_path / repo_subdir
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo, bare


def _base_payload(repo: Path, art_dir: Path, event: str, conv_id: str = "conv-1", **extra) -> dict:
    payload = {
        "conversationId": conv_id,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(art_dir),
        "hookEventName": event,
        "cwd": str(repo),
    }
    payload.update(extra)
    return payload


def test_stop_blocks_when_file_edited_and_uncommitted(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    assert hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0)) == {}
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    assert (
        hook.handle_hook_event(
            _base_payload(repo, art, "PostToolUse", toolCall={"name": "edit_file", "args": {}})
        )
        == {}
    )
    res = hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    )
    assert res["decision"] == "continue"
    assert "app.py" in res["reason"]


def test_stop_blocks_when_committed_but_unpushed(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: v2")

    res = hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    )
    assert res["decision"] == "continue"
    assert "1 unpushed commit" in res["reason"]


def test_stop_allows_after_commit_and_push(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    hook.handle_hook_event(
        _base_payload(repo, art, "PostToolUse", toolCall={"name": "edit_file", "args": {}})
    )
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: v2")
    _git(repo, "push", "origin", "main")

    res = hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    )
    assert res == {"decision": "allow"}


def test_stop_allows_read_only_turn_with_preexisting_dirty_files(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    # Dirty file already existed before this turn started
    (repo / "app.py").write_text("print('dirty from other chat')\n", encoding="utf-8")
    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))

    res = hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    )
    assert res == {"decision": "allow"}


def test_stop_allows_on_continuation_active_or_non_normal_termination(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    hook.handle_hook_event(
        _base_payload(repo, art, "PostToolUse", toolCall={"name": "edit_file", "args": {}})
    )

    # continuationActive=True prevents infinite loops
    assert hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=True,
        )
    ) == {"decision": "allow"}

    # Non-NO_TOOL_CALL reasons and non-idle states allow stop
    for reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
        assert hook.handle_hook_event(
            _base_payload(
                repo,
                art,
                "Stop",
                terminationReason=reason,
                fullyIdle=True,
                continuationActive=False,
            )
        ) == {"decision": "allow"}

    assert hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=False,
            continuationActive=False,
        )
    ) == {"decision": "allow"}


def test_untracked_data_files_are_ignored(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))
    (repo / "data").mkdir()
    (repo / "data" / "rsi_backlog.md").write_text("# backlog\n", encoding="utf-8")

    res = hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    )
    assert res == {"decision": "allow"}


def test_rsi_branch_and_rsi_worktrees_are_bypassed(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo, _ = _init_repo_with_origin(tmp_path)
    art = tmp_path / "art"

    _git(repo, "checkout", "-b", "rsi/demo-11")
    hook.handle_hook_event(_base_payload(repo, art, "PreInvocation", invocationNum=0))
    (repo / "app.py").write_text("print('rsi edit')\n", encoding="utf-8")
    hook.handle_hook_event(
        _base_payload(repo, art, "PostToolUse", toolCall={"name": "edit_file", "args": {}})
    )
    assert hook.handle_hook_event(
        _base_payload(
            repo,
            art,
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    ) == {"decision": "allow"}

    # Even on branch `main`, a path inside `.rsi_worktrees` is bypassed
    wt_repo, _ = _init_repo_with_origin(tmp_path / "wt", repo_subdir=".rsi_worktrees/run-11")
    hook.handle_hook_event(_base_payload(wt_repo, art, "PreInvocation", conv_id="conv-wt", invocationNum=0))
    (wt_repo / "app.py").write_text("print('wt edit')\n", encoding="utf-8")
    hook.handle_hook_event(
        _base_payload(wt_repo, art, "PostToolUse", conv_id="conv-wt", toolCall={"name": "edit_file", "args": {}})
    )
    assert hook.handle_hook_event(
        _base_payload(
            wt_repo,
            art,
            "Stop",
            conv_id="conv-wt",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
        )
    ) == {"decision": "allow"}


def test_hooks_json_schema_and_cmd_invocation(tmp_path: Path) -> None:
    raw = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    assert "auto-git-push" in raw
    cfg = raw["auto-git-push"]
    assert isinstance(cfg["PreInvocation"], list) and len(cfg["PreInvocation"]) == 1
    assert isinstance(cfg["PostToolUse"], list) and "matcher" in cfg["PostToolUse"][0]
    assert isinstance(cfg["Stop"], list) and len(cfg["Stop"]) == 1

    stop_cmd = cfg["Stop"][0]["command"]
    sample_stdin = json.dumps(
        {
            "conversationId": "smoke-test",
            "workspacePaths": [str(PROJECT_ROOT)],
            "artifactDirectoryPath": str(tmp_path / "art"),
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": True,
            "cwd": str(PROJECT_ROOT),
        }
    )
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", stop_cmd],
            cwd=str(PROJECT_ROOT / ".agents"),
            input=sample_stdin,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout.strip())
        assert parsed == {"decision": "allow"}
