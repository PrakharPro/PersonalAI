from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from core.rsi.config import is_forbidden_secret_path
from core.rsi.orchestrator import RSIOrchestrator
from core.tools.registry import ToolSpec, ToolTier

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def test_secret_path_filter_allows_token_source_modules_and_blocks_real_secrets() -> None:
    # Harmless source/test/doc files containing 'token', 'secret', or 'oauth' must NEVER be scrubbed!
    allowed = (
        "core/token_optimizer.py",
        "tests/test_v11_shades_and_tokens.py",
        "core/token_counter.py",
        "tests/test_secret_hygiene.py",
        "web/src/utils/tokenBudget.ts",
        "docs/oauth_flow.md",
        ".env.example",
        ".env.sample",
        ".env.template",
    )
    for rel in allowed:
        assert is_forbidden_secret_path(rel) is False, f"False positive on source file: {rel}"

    # Every tracked file in this repository must pass is_forbidden_secret_path() == False
    tracked = _git(PROJECT_ROOT, "ls-files").stdout.splitlines()
    false_positives = [f for f in tracked if is_forbidden_secret_path(f)]
    assert false_positives == []

    # Real secret files, key files, secret dirs, .git, and path escapes must STAY blocked!
    blocked = (
        ".env",
        ".env.local",
        ".env.production",
        "config/.env",
        "oauth_token.json",
        "data/client_secret.json",
        "credentials.yaml",
        "api_token.txt",
        "private_key",
        "secrets.py",
        "core/credentials.py",
        "secrets/helper.py",
        ".ssh/id_rsa",
        "certs/server.pem",
        "certs/app.key",
        "vault.kdbx",
        ".git/config",
        "../outside.py",
        "C:/Windows/win.ini",
    )
    for rel in blocked:
        assert is_forbidden_secret_path(rel) is True, f"Missed real secret path: {rel}"


def test_prepare_worktree_preserves_token_modules_and_scrubs_real_secrets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "core").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "core" / "token_optimizer.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_v11_shades_and_tokens.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (repo / "oauth_token.json").write_text('{"access_token": "secret"}\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    orch = RSIOrchestrator(repo_root=repo, memory=None, brain=None)
    wt_path, _branch, _sha = orch._create_worktree_sync(run_id=1, slug="keep-token-files")
    try:
        # Source code modules containing 'token' MUST survive worktree creation intact!
        assert (wt_path / "core" / "token_optimizer.py").is_file()
        assert (wt_path / "tests" / "test_v11_shades_and_tokens.py").is_file()
        # Real secret JSON file MUST still be scrubbed from the worktree!
        assert not (wt_path / "oauth_token.json").exists()
    finally:
        from core.rsi.deployer import remove_worktree_and_branch

        remove_worktree_and_branch(repo, worktree_path=wt_path, branch_name=_branch, delete_branch=True)


def test_toolspec_post_init_validation() -> None:
    async def _noop(_args, _ctx):
        return None

    spec = ToolSpec(
        name="demo_tool",
        description="Demo",
        parameters={"type": "object", "properties": {}},
        tier=ToolTier.READ_ONLY,
        handler=_noop,
        max_output_chars=1024,
    )
    assert spec.name == "demo_tool"

    with pytest.raises(ValueError, match="name"):
        ToolSpec(name="   ", description="d", parameters={}, tier=ToolTier.READ_ONLY, handler=_noop)
    with pytest.raises(ValueError, match="parameters"):
        ToolSpec(name="x", description="d", parameters=[], tier=ToolTier.READ_ONLY, handler=_noop)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tier"):
        ToolSpec(name="x", description="d", parameters={}, tier="READ_ONLY", handler=_noop)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_output_chars"):
        ToolSpec(name="x", description="d", parameters={}, tier=ToolTier.READ_ONLY, handler=_noop, max_output_chars=-1)
    with pytest.raises(ValueError, match="max_output_chars"):
        ToolSpec(name="x", description="d", parameters={}, tier=ToolTier.READ_ONLY, handler=_noop, max_output_chars=True)


@pytest.mark.asyncio
async def test_rsi_inspect_exposes_live_steps_and_fresh_activity_age(tmp_path: Path) -> None:
    import json
    from core.memory import MemoryStore
    from core.tools.registry import ToolContext, ToolRegistry
    from core.tools.rsi_tools import register_rsi_tools

    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    try:
        run = mem.create_rsi_run(
            slug="live-progress-test",
            title="Live AGY build test",
            trigger_source="user_request",
            proposal={"goal": "Test live steps"},
            status="building",
            now="2026-12-25T10:00:00Z",
        )
        rid = int(run["id"])

        class _FakeOrch:
            def active_run_ids(self) -> tuple[int, ...]:
                return (rid,)

            def get_active_run_info(self, run_id: int) -> dict[str, object] | None:
                if int(run_id) != rid:
                    return None
                return {
                    "run_id": rid,
                    "stage": "building",
                    "step_count": 14,
                    "last_step_age_seconds": 3.2,
                    "latest_step": "tool:edit_file (DONE)",
                    "steps": [
                        {"step_type": "tool", "tool_name": "read_file", "state": "DONE", "summary": "tool:read_file (DONE)", "elapsed_ms": 1200},
                        {"step_type": "tool", "tool_name": "edit_file", "state": "DONE", "summary": "tool:edit_file (DONE)", "elapsed_ms": 8400},
                    ],
                }

        reg = ToolRegistry()
        register_rsi_tools(reg)
        ctx = ToolContext(memory=mem, rsi_orchestrator=_FakeOrch())

        insp = await reg.execute("rsi_inspect", {"action": "inspect", "run_id": rid}, ctx)
        assert insp.ok is True
        body = json.loads(insp.output)
        assert body["run"]["live_step_count"] == 14
        assert body["run"]["last_step_age_seconds"] == 3.2
        assert body["run"]["latest_step"] == "tool:edit_file (DONE)"
        assert len(body["run"]["recent_live_steps"]) == 2
        assert body["run"]["seconds_since_update"] <= 4

        lst = await reg.execute("rsi_inspect", {"action": "list"}, ctx)
        assert lst.ok is True
        lbody = json.loads(lst.output)
        assert lbody["runs"][0]["live_step_count"] == 14
        assert lbody["runs"][0]["latest_step"] == "tool:edit_file (DONE)"
        assert lbody["runs"][0]["seconds_since_update"] <= 4
    finally:
        mem.close()
