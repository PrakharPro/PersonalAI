from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
from typing import Any

import pytest

from core.bus import EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.projects.config import ProjectsConfig
from core.projects.jail import ProjectJail
from core.projects.orchestrator import AgyPreflight, ProjectOrchestrator
from core.projects.verifier import ProjectVerifier
from core.rsi.agy_session import AgyTurnResult


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


async def test_project_verifier_auto_detects_python_project(tmp_path: Path) -> None:
    proj = tmp_path / "py_proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (proj / "tests" / "test_app.py").write_text(
        "from app import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    verifier = ProjectVerifier(max_parallel=2)
    report = await verifier.verify(proj, changed_files=("app.py",))
    assert report.passed is True
    check_names = [c["name"] for c in report.checks]
    assert "python_syntax" in check_names
    assert "pytest" in check_names


async def test_projects_four_way_parallel_worktrees_alongside_active_rsi(
    tmp_path: Path,
) -> None:
    root_dir = tmp_path / "projects_root"
    proj_dir = root_dir / "demo-app"
    proj_dir.mkdir(parents=True)
    _git(proj_dir, "init", "-b", "main")
    _git(proj_dir, "config", "user.email", "proj@example.com")
    _git(proj_dir, "config", "user.name", "Proj Test")
    (proj_dir / "tests").mkdir()
    (proj_dir / "main.py").write_text("X = 1\n", encoding="utf-8")
    (proj_dir / "tests" / "test_main.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(proj_dir, "add", "-A")
    _git(proj_dir, "commit", "-m", "init demo-app")

    mem = MemoryStore(db_path=tmp_path / "proj.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    cfg = ProjectsConfig(
        enabled=True,
        roots={"dev": root_dir.resolve()},
        default_root="dev",
        max_concurrent_runs=5,
        max_project_runs_per_day=-1,
        exclusive_with_rsi=False,
        enable_native_fallback=True,
        auto_verify=True,
        max_worktrees_per_project=5,
    )
    jail = ProjectJail(cfg, project_root=tmp_path / "kiri_root")

    class _BusyRSIStub:
        def is_busy(self) -> bool:
            return True

    active_runs = [0]
    peak_runs = [0]

    class _ParallelProjSession:
        def __init__(self, cwd: Path, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = f"proj_{self.cwd.name}"
            self.last_exit_code = 0

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            return None

        async def __aenter__(self) -> "_ParallelProjSession":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            active_runs[0] += 1
            peak_runs[0] = max(peak_runs[0], active_runs[0])
            try:
                await asyncio.sleep(0.08)
                tag = self.cwd.name.replace("-", "_")
                (self.cwd / f"feature_{tag}.py").write_text(f"FEATURE = '{tag}'\n", encoding="utf-8")
            finally:
                active_runs[0] -= 1
            return AgyTurnResult(status="success", response=f"Completed {prompt[:30]}", conversation_id=self.conversation_id)

    orch = ProjectOrchestrator(
        config=cfg,
        jail=jail,
        memory=mem,
        bus=bus,
        rsi_orchestrator=_BusyRSIStub(),
        data_dir=tmp_path / "data",
        session_factory=lambda cwd, **kw: _ParallelProjSession(cwd, **kw),
    )

    async def _ok_preflight(*_a: Any, **_kw: Any) -> AgyPreflight:
        return AgyPreflight(
            ok=True,
            binary_prefix=("agy",),
            version=(1, 6, 0),
            version_str="1.6.0",
            auth_ok=True,
            error_code=None,
            detail="ok",
        )

    orch.preflight = _ok_preflight  # type: ignore[method-assign]
    try:
        adopted = await orch.create_project(root_alias="dev", name="demo-app", description="Demo", if_exists="adopt")
        assert adopted["ok"] is True
        pid = int(adopted["project_id"])

        batch = await orch.start_batch(
            project_id=pid,
            tasks=[
                "Add feature 1",
                "Add feature 2",
                "Add feature 3",
                "Add feature 4",
            ],
            mode="accept-edits",
            auto_merge=True,
        )
        assert batch["ok"] is True
        assert batch["queued_count"] == 4
        run_ids = [int(r["run_id"]) for r in batch["runs"]]

        # Wait for all 4 parallel worktree runs to complete
        tasks = [orch._tasks[rid] for rid in run_ids if rid in orch._tasks]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=30.0)

        assert peak_runs[0] >= 2, f"Expected parallel project worktrees (peak >= 2), got {peak_runs[0]}"
        for rid in run_ids:
            row = mem.get_project_run(rid)
            assert row is not None
            assert row["status"] == "succeeded", f"Run #{rid} failed: {row}"
            assert row["merged_sha"]

        # Verify all 4 feature files landed on demo-app main branch
        feature_files = list(proj_dir.glob("feature_*.py"))
        assert len(feature_files) == 4
    finally:
        await orch.stop()
        mem.close()
