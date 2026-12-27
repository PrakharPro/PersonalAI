from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from core.rsi.athena.darwin_l5_mcts import _l5_mind_mcts_telemetry_cockpit
from core.web_server import WorkbenchContext, build_workbench_app


def test_mcts_search_route_returns_telemetry_snapshot(tmp_path: Path) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    resp = client.get("/api/mind/mcts-search")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "mcts_telemetry"
    assert isinstance(body["total_runs"], int)
    assert isinstance(body["gear_counts"], dict)
    assert {"reflex", "parallel_live", "uct_background"}.issubset(body["gear_counts"].keys())
    assert isinstance(body["recent_runs"], list)
    assert isinstance(body["average_elapsed_ms"], (int, float))


def test_mcts_search_route_probe_all_three_gears(tmp_path: Path) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))

    r_easy = client.get(
        "/api/mind/mcts-search",
        params={"probe": "true", "mode": "live", "calibrated_confidence": "0.9"},
    )
    assert r_easy.status_code == 200
    easy = r_easy.json()
    assert easy["source"] == "mcts_probe"
    assert easy["probe_result"]["gear"] == "reflex"
    assert easy["probe_result"]["branches_evaluated"] == 0

    r_hard = client.get(
        "/api/mind/mcts-search",
        params={
            "probe": "true",
            "mode": "live",
            "calibrated_confidence": "0.35",
            "candidates": "bad,partial,good,dead",
            "target": "good",
        },
    )
    assert r_hard.status_code == 200
    hard = r_hard.json()["probe_result"]
    assert hard["gear"] == "parallel_live"
    assert hard["best"] == "good"
    assert 3 <= hard["branches_evaluated"] <= 4

    r_deep = client.get(
        "/api/mind/mcts-search",
        params={
            "probe": "true",
            "mode": "background",
            "calibrated_confidence": "0.3",
            "max_nodes": "10",
        },
    )
    assert r_deep.status_code == 200
    deep = r_deep.json()["probe_result"]
    assert deep["gear"] == "uct_background"
    assert 8 <= deep["nodes_expanded"] <= 12


@pytest.mark.parametrize(
    "params",
    [
        {"calibrated_confidence": "1.5"},
        {"calibrated_confidence": "nan"},
        {"limit": "abc"},
        {"mode": "turbo"},
        {"gear": "invalid"},
        {"max_nodes": "xyz"},
    ],
)
def test_mcts_search_route_rejects_invalid_params(tmp_path: Path, params: dict[str, str]) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    assert client.get("/api/mind/mcts-search", params=params).status_code == 400


def test_mcts_search_route_gear_filter_and_limit(tmp_path: Path) -> None:
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=tmp_path)))
    client.get(
        "/api/mind/mcts-search",
        params={"probe": "true", "mode": "background", "calibrated_confidence": "0.3", "max_nodes": "10"},
    )
    resp = client.get("/api/mind/mcts-search", params={"gear": "uct_background", "limit": "5"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["gear_filter"] == "uct_background"
    assert len(body["recent_runs"]) <= 5
    assert all(r["gear"] == "uct_background" for r in body["recent_runs"])


def test_darwin_l5_mind_mcts_telemetry_cockpit_passes() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    ok, detail = _l5_mind_mcts_telemetry_cockpit(repo_root)
    assert ok is True, detail
    panel = (repo_root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx").read_text(
        encoding="utf-8"
    )
    assert "/api/mind/mcts-search" in panel
