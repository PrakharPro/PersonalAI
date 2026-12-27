"""Tests for GET /api/mind/pareto-frontier and MindExplorerPanel Pareto cockpit (Epic 12.2)."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from core.cognition.pareto_evolver import run_pareto_evolution
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve
from core.web_server import WorkbenchContext, build_workbench_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_pareto_frontier_route_empty_workspace(tmp_path: Path) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    resp = client.get("/api/mind/pareto-frontier")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "empty"
    assert body["frontier"] == []
    assert body["frontier_size"] == 0
    assert body["total_runs"] == 0


def test_pareto_frontier_route_probe_mode(tmp_path: Path) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    resp = client.get("/api/mind/pareto-frontier", params={"probe": "true", "generations": "3", "seed": "7"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "pareto_probe"
    assert body["frontier_size"] >= 1
    assert body["hypervolume_proxy"] > 0
    assert body["algorithmic_speedup"] >= 3.0
    assert all(float(c["correctness"]) >= 1.0 for c in body["frontier"])


def test_pareto_frontier_route_sqlite_history(tmp_path: Path) -> None:
    db_path = tmp_path / "pareto_history.sqlite3"
    cands = [
        {"id": "fast", "correctness": 1.0, "latency_ms": 4.0, "memory_kb": 40.0, "token_cost": 15.0},
        {"id": "lean", "correctness": 1.0, "latency_ms": 14.0, "memory_kb": 12.0, "token_cost": 8.0},
    ]
    run_pareto_evolution(cands, generations=2, history_db_path=db_path, seed=11)

    client = TestClient(
        build_workbench_app(WorkbenchContext(repo_root=tmp_path, config={"pareto_db_path": str(db_path)}))
    )
    resp = client.get("/api/mind/pareto-frontier")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "sqlite_history"
    assert body["total_runs"] == 1
    assert body["frontier_size"] >= 1


@pytest.mark.parametrize(
    "params",
    [
        {"limit": "abc"},
        {"generations": "abc"},
        {"seed": "xyz"},
        {"min_correctness": "1.5"},
        {"min_correctness": "nan"},
    ],
)
def test_pareto_frontier_route_rejects_invalid_params(tmp_path: Path, params: dict[str, str]) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    assert client.get("/api/mind/pareto-frontier", params=params).status_code == 400


def test_darwin_l6_pareto_cockpit_api_and_ui_passes() -> None:
    report = run_darwin_l6_alpha_evolve(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l6_pareto_cockpit_api_and_ui"]["passed"] is True, by_id["l6_pareto_cockpit_api_and_ui"]
    panel = (PROJECT_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx").read_text(
        encoding="utf-8"
    )
    assert "/api/mind/pareto-frontier" in panel
