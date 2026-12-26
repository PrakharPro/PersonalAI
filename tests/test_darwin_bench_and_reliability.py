from __future__ import annotations

from pathlib import Path
import subprocess
import sys

from core.rsi.athena.codebase_map import (
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
)
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.iq_gauntlet import evaluate_red_queen_gauntlet
from core.rsi.athena.pr_reviewer import inspect_diff_engineering_gates
from core.rsi.deployer import sweep_orphaned_worktrees
import launcher

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def test_launcher_writes_crash_log_on_unexpected_nonzero_exit(tmp_path: Path) -> None:
    repo = tmp_path / "crash_log_repo"
    (repo / "data").mkdir(parents=True)
    (repo / "plugins.toml").write_text("[app]\nauto_launch_overlay = false\n", encoding="utf-8")
    (repo / "main.py").write_text(
        "import sys\nsys.stderr.write('BOOM: simulated fatal traceback\\n')\nsys.stderr.flush()\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    sup = launcher.UpgradeSupervisor(
        repo_root=repo,
        config_path=repo / "plugins.toml",
        python_executable=sys.executable,
        main_script=repo / "main.py",
        no_overlay=True,
        mirror_stderr=False,
    )
    rc = sup.run()
    assert rc == 1
    assert sup.crash_log_path.is_file()
    log_txt = sup.crash_log_path.read_text(encoding="utf-8")
    assert "rc=1" in log_txt
    assert "unexpected_backend_exit" in log_txt
    assert "BOOM: simulated fatal traceback" in log_txt


def test_launcher_recovers_staged_hotswap_when_teardown_exits_nonzero(tmp_path: Path) -> None:
    repo = tmp_path / "hotswap_recover_repo"
    (repo / "data").mkdir(parents=True)
    (repo / "plugins.toml").write_text("[app]\nauto_launch_overlay = false\n", encoding="utf-8")
    # First run stages an unverified upgrade and exits rc=1 (simulating teardown exception clobbering 42).
    # Second run sees upgrade_state.json, marks it verified, and exits rc=0.
    (repo / "main.py").write_text(
        "import json, pathlib, sys\n"
        "marker = pathlib.Path('data/boot_count.txt')\n"
        "n = int(marker.read_text()) if marker.is_file() else 0\n"
        "marker.write_text(str(n + 1))\n"
        "state_p = pathlib.Path('data/upgrade_state.json')\n"
        "if n == 0:\n"
        "    state_p.write_text(json.dumps({'verified': False, 'pre_upgrade_sha': 'abc1234', 'run_id': 999}))\n"
        "    sys.stderr.write('teardown clobbered exit 42\\n')\n"
        "    raise SystemExit(1)\n"
        "st = json.loads(state_p.read_text())\n"
        "assert st['verified'] is False\n"
        "state_p.write_text(json.dumps({**st, 'verified': True}))\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    sup = launcher.UpgradeSupervisor(
        repo_root=repo,
        config_path=repo / "plugins.toml",
        python_executable=sys.executable,
        main_script=repo / "main.py",
        no_overlay=True,
        mirror_stderr=False,
    )
    rc = sup.run()
    assert rc == 0
    assert sup.restart_count == 1
    assert int((repo / "data" / "boot_count.txt").read_text(encoding="utf-8")) == 2
    log_txt = sup.crash_log_path.read_text(encoding="utf-8")
    assert "teardown_exception_during_staged_hotswap" in log_txt
    assert "teardown clobbered exit 42" in log_txt


def test_gate6_blocks_module_package_collisions_and_dunder_path_hacks(tmp_path: Path) -> None:
    repo = tmp_path / "gate6_repo"
    (repo / "core" / "cognition").mkdir(parents=True)
    (repo / "core" / "foo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "core" / "pkg").mkdir(parents=True)
    (repo / "core" / "pkg" / "sub.py").write_text("SUB = 2\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Case A: core/foo/bar.py collides with core/foo.py
    (repo / "core" / "foo").mkdir()
    (repo / "core" / "foo" / "bar.py").write_text("def compute(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    res_a = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert not res_a["passed"]
    assert any("Module-vs-package collision" in v and "core/foo.py" in v for v in res_a["violations"])
    (repo / "core" / "foo" / "bar.py").unlink()
    (repo / "core" / "foo").rmdir()

    # Case B: core/pkg.py collides with core/pkg/sub.py
    (repo / "core" / "pkg.py").write_text("def pkg_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    res_b = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert not res_b["passed"]
    assert any("Module-vs-package collision" in v and "core/pkg/" in v for v in res_b["violations"])
    (repo / "core" / "pkg.py").unlink()

    # Case C: __path__ assignment hack inside non-__init__.py module
    (repo / "core" / "foo.py").write_text("__path__ = ['core/foo']\nVALUE = 1\n", encoding="utf-8")
    res_c = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert not res_c["passed"]
    assert any("__path__" in v for v in res_c["violations"])
    (repo / "core" / "foo.py").write_text("VALUE = 1\n", encoding="utf-8")

    # Clean non-colliding sibling passes Gate 6
    (repo / "core" / "cognition" / "clean_helper.py").write_text(
        "def clean_compute(x: int) -> int:\n    return x + 3\n",
        encoding="utf-8",
    )
    res_ok = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert res_ok["collision_violations"] == []


def test_sweep_orphaned_worktrees_preserves_active_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt_root = tmp_path / ".rsi_worktrees"
    repo.mkdir()
    wt_root.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    active_wt = wt_root / "active-run-1"
    dead_wt = wt_root / "dead-run-2"
    active_wt.mkdir()
    dead_wt.mkdir()
    (active_wt / "marker.txt").write_text("keep", encoding="utf-8")
    (dead_wt / "marker.txt").write_text("remove", encoding="utf-8")

    res = sweep_orphaned_worktrees(repo, active_worktree_paths=[active_wt])
    assert res["ok"] is True
    assert active_wt.is_dir()
    assert not dead_wt.exists()
    assert str(dead_wt) in res["removed"]
    assert str(active_wt) in res["skipped_active"]


def test_darwin_bench_live_fire_and_red_queen_on_project_root() -> None:
    db_path = PROJECT_ROOT / "core" / "rsi" / "athena" / "darwin_bench.py"
    src = db_path.read_text(encoding="utf-8")
    loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
    assert loc <= 340, f"darwin_bench.py exceeded 340 LOC cap: {loc}"
    assert detect_hollow_stub_module(src) == []
    assert detect_echo_only_templates_in_source(src) == []

    bench = run_darwin_bench(PROJECT_ROOT)
    assert bench["total_challenges"] == 7
    assert bench["passed_count"] == 7, f"Failed Darwin-Bench challenges: {bench['challenges']}"
    assert bench["darwin_bench_score"] == 100.0
    assert bench["elapsed_ms"] < 5000.0

    gauntlet = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    assert gauntlet["avg_organ_degree"] >= 1.0
    assert gauntlet["darwin_bench_score"] == 100.0
    assert gauntlet["darwin_passed"] == 7
    assert gauntlet["darwin_total"] == 7
    by_id = {p["id"]: p for p in gauntlet["probe_results"]}
    assert by_id["cross_lobe_connectivity"]["passed"] is True
    assert by_id["darwin_bench_live_fire"]["passed"] is True
