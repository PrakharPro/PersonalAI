from __future__ import annotations

from pathlib import Path
import subprocess
from types import SimpleNamespace

from starlette.testclient import TestClient

from core.tools.workspace import hidden_window_creationflags
from core.web_server import WorkbenchContext, build_workbench_app


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        **hidden_window_creationflags(),
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "remote", "add", "origin", str(origin))

    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return repo, origin


def test_git_push_commits_safe_files_excludes_sensitive_and_pushes(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path)

    # 1. Create one already-committed local commit ahead of origin/main
    (repo / "committed.txt").write_text("already committed\n", encoding="utf-8")
    _git(repo, "add", "committed.txt")
    _git(repo, "commit", "-m", "feat: local committed change")

    # 2. Modify tracked file + add safe untracked file + add sensitive/runtime files
    (repo / "README.md").write_text("updated\n", encoding="utf-8")
    (repo / "safe_new.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=sk-secret1234567890\n", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "runtime.db").write_text("sqlite-bytes", encoding="utf-8")

    app = build_workbench_app(WorkbenchContext(repo_root=repo))
    client = TestClient(app)

    st_res = client.get("/api/git/status")
    assert st_res.status_code == 200
    st = st_res.json()
    assert st["ok"] is True
    assert st["branch"] == "main"
    assert st["on_target_branch"] is True
    assert st["has_origin"] is True
    assert st["ahead_count"] == 1
    assert st["dirty_count"] == 2
    assert sorted(st["dirty_files"]) == ["README.md", "safe_new.py"]
    assert sorted(st["skipped_sensitive"]) == [".env", "data/runtime.db"]
    assert st["can_push"] is True

    push_res = client.post("/api/git/push", json={})
    assert push_res.status_code == 200
    body = push_res.json()
    assert body["ok"] is True
    assert body["committed"] is True
    assert body["pushed"] is True
    assert body["already_up_to_date"] is False
    assert body["ahead_before"] == 1
    assert sorted(body["staged_files"]) == ["README.md", "safe_new.py"]
    assert sorted(body["skipped_sensitive"]) == [".env", "data/runtime.db"]

    # Verify bare origin/main matches local HEAD and excludes .env and data/runtime.db
    local_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    origin_head = _git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    assert local_head == origin_head

    tree_files = _git(origin, "ls-tree", "-r", "--name-only", "refs/heads/main").stdout.splitlines()
    assert "README.md" in tree_files
    assert "committed.txt" in tree_files
    assert "safe_new.py" in tree_files
    assert ".env" not in tree_files
    assert "data/runtime.db" not in tree_files

    # Second push should report already up to date (sensitive files remain untouched & excluded)
    push2 = client.post("/api/git/push", json={})
    assert push2.status_code == 200
    body2 = push2.json()
    assert body2["ok"] is True
    assert body2["committed"] is False
    assert body2["pushed"] is False
    assert body2["already_up_to_date"] is True


def test_git_push_clean_tree_with_committed_changes_ahead(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path)

    (repo / "feature.py").write_text("print('hi')\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "feat: add feature")

    app = build_workbench_app(WorkbenchContext(repo_root=repo))
    client = TestClient(app)

    res = client.post("/api/git/push", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["committed"] is False
    assert body["pushed"] is True
    assert body["ahead_before"] == 1

    local_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    origin_head = _git(origin, "rev-parse", "refs/heads/main").stdout.strip()
    assert local_head == origin_head


def test_git_push_refuses_non_main_branch_and_active_merge(tmp_path: Path) -> None:
    repo, origin = _init_repo_with_origin(tmp_path)
    origin_head_before = _git(origin, "rev-parse", "refs/heads/main").stdout.strip()

    # Non-main branch -> 409
    _git(repo, "checkout", "-b", "rsi/feature-x")
    (repo / "branch_file.py").write_text("y = 2\n", encoding="utf-8")

    app = build_workbench_app(WorkbenchContext(repo_root=repo))
    client = TestClient(app)

    res = client.post("/api/git/push", json={})
    assert res.status_code == 409
    assert res.json()["ok"] is False
    assert _git(origin, "rev-parse", "refs/heads/main").stdout.strip() == origin_head_before

    # Switch back to main, simulate active merge queue -> 409
    _git(repo, "checkout", "main")
    fake_orch = SimpleNamespace(merge_queue=SimpleNamespace(_merging_run_id=42))
    app_busy = build_workbench_app(WorkbenchContext(repo_root=repo, rsi_orchestrator=fake_orch))
    client_busy = TestClient(app_busy)

    res_busy = client_busy.post("/api/git/push", json={})
    assert res_busy.status_code == 409
    assert "merging run #42" in res_busy.json()["error"]
