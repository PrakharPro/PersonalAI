from __future__ import annotations

from pathlib import Path
import time

import pytest
from starlette.testclient import TestClient

from core.belief_graph import BeliefGraph
from core.rsi.athena.darwin_ladder import _l2_mind_explorer_api_routes
from core.tools.code_graph import CodeGraphIndex
from core.web_server import WorkbenchContext, build_workbench_app


def _make_sample_repo(root: Path) -> Path:
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(
        "def core_helper(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (pkg / "beta.py").write_text(
        "from pkg.alpha import core_helper\n\n"
        "def beta_step(x: int) -> int:\n"
        "    return core_helper(x) * 2\n",
        encoding="utf-8",
    )
    (pkg / "gamma.py").write_text(
        "from pkg.beta import beta_step\n\n"
        "def gamma_run(x: int) -> int:\n"
        "    return beta_step(x) - 1\n",
        encoding="utf-8",
    )
    return root


def test_belief_graph_missing_db_returns_empty_without_creating_file(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "belief_graph.sqlite3"
    app = build_workbench_app(
        WorkbenchContext(
            repo_root=tmp_path,
            config={"belief_db_path": str(db_path)},
        )
    )
    client = TestClient(app)
    resp = client.get("/api/mind/belief-graph")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["total_hypotheses"] == 0
    assert body["hypotheses"] == []
    assert body["topics"] == []
    assert not db_path.exists()


def test_belief_graph_queries_ranking_filters_evidence_and_validation(tmp_path: Path) -> None:
    db_path = tmp_path / "belief.sqlite3"
    bg = BeliefGraph(db_path=db_path)
    h1 = bg.add_hypothesis("caching", "Use TTL cache", title="TTL Cache", prior=0.6)
    bg.record_evidence(h1.id, polarity="support", weight=1.5, summary="Benchmarks improved", source="bench")
    h2 = bg.add_hypothesis("caching", "Rebuild index per request", title="Per-request Rebuild", prior=0.4)
    bg.record_evidence(
        h2.id, polarity="refute", weight=1.5, summary="Too slow under load", source="probe", is_falsifier=True
    )
    bg.add_hypothesis("security", "Validate paths strictly", title="Path Guard", prior=0.7)

    app = build_workbench_app(
        WorkbenchContext(
            repo_root=tmp_path,
            config={"belief_db_path": str(db_path)},
        )
    )
    client = TestClient(app)

    # Full query
    resp = client.get("/api/mind/belief-graph", params={"include_evidence": "true", "limit": "500"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["total_hypotheses"] == 3
    assert set(body["topics"]) == {"caching", "security"}
    assert body["disproven_count"] == 1
    assert any(h["id"] == h1.id and len(h["evidence"]) == 1 for h in body["hypotheses"])

    # Topic filter + exclude disproven
    resp_filtered = client.get(
        "/api/mind/belief-graph",
        params={"topic": "caching", "include_disproven": "false"},
    )
    assert resp_filtered.status_code == 200
    filtered = resp_filtered.json()
    assert filtered["topic"] == "caching"
    assert filtered["total_hypotheses"] == 1
    assert filtered["hypotheses"][0]["id"] == h1.id
    assert filtered["disproven_count"] == 0

    # Invalid limit -> 400
    assert client.get("/api/mind/belief-graph", params={"limit": "abc"}).status_code == 400

    # Read-only: POST -> 405
    assert client.post("/api/mind/belief-graph").status_code == 405


def test_code_graph_blast_radius_file_and_symbol_queries(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    cg_db = tmp_path / "cg.sqlite3"
    app = build_workbench_app(
        WorkbenchContext(
            repo_root=repo,
            config={"code_graph_db_path": str(cg_db)},
        )
    )
    client = TestClient(app)

    resp = client.get(
        "/api/mind/code-graph/blast-radius",
        params={"target": "pkg/alpha.py", "max_hops": "3", "limit": "20"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["target"] == "pkg/alpha.py"
    assert "pkg/alpha.py" in body["seed_files"]
    affected_paths = {item["rel_path"] for item in body["affected_files"]}
    assert "pkg/beta.py" in affected_paths
    assert isinstance(body["risk_score"], (int, float))
    assert "db_path" not in body

    # Second identical call hits cache
    resp_cached = client.get(
        "/api/mind/code-graph/blast-radius",
        params={"target": "pkg/alpha.py", "max_hops": "3", "limit": "20"},
    )
    assert resp_cached.status_code == 200
    assert resp_cached.json()["cached"] is True

    # Pure symbol query works
    resp_sym = client.get("/api/mind/code-graph/blast-radius", params={"target": "core_helper"})
    assert resp_sym.status_code == 200
    sym_body = resp_sym.json()
    assert sym_body["ok"] is True
    assert "pkg/alpha.py" in sym_body["seed_files"]


def test_code_graph_populated_index_never_calls_refresh_synchronously_on_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    cg_db = tmp_path / "cg_prepopulated.sqlite3"
    idx = CodeGraphIndex(repo, db_path=cg_db)
    idx.refresh(include_git=False)

    refresh_calls: list[dict[str, object]] = []
    refresh_during_blast: list[bool] = []
    orig_blast = CodeGraphIndex.blast_radius

    def _spy_refresh(self: CodeGraphIndex, *, max_commits: int = 200, include_git: bool = True) -> dict[str, object]:
        refresh_calls.append({"max_commits": max_commits, "include_git": include_git})
        return {"parsed_files": 0, "deleted_files": 0, "git_refreshed": False}

    def _spy_blast(self: CodeGraphIndex, target: str, *, max_hops: int = 3, limit: int = 60) -> dict[str, object]:
        refresh_during_blast.append(len(refresh_calls) > 0)
        return orig_blast(self, target, max_hops=max_hops, limit=limit)

    monkeypatch.setattr(CodeGraphIndex, "refresh", _spy_refresh)
    monkeypatch.setattr(CodeGraphIndex, "blast_radius", _spy_blast)

    app = build_workbench_app(
        WorkbenchContext(
            repo_root=repo,
            config={"code_graph_db_path": str(cg_db)},
        )
    )
    client = TestClient(app)

    # First query for a brand-new target (cache miss) on a populated index
    t0 = time.monotonic()
    resp = client.get("/api/mind/code-graph/blast-radius", params={"target": "pkg/beta.py"})
    elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["cached"] is False
    assert "pkg/beta.py" in body["seed_files"]
    assert refresh_during_blast == [False]
    assert elapsed < 2.0


@pytest.mark.parametrize(
    "bad_target",
    [
        "",
        "   ",
        "../secret.py",
        "pkg/../../etc/passwd",
        "..\\secret.py",
        "%2e%2e/secret.py",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "~/.ssh/id_rsa",
        ".env",
        ".git/config",
        "pkg/alpha.py\x00.txt",
        "foo;bar",
    ],
)
def test_code_graph_blast_radius_rejects_traversal_and_sensitive_targets(
    tmp_path: Path, bad_target: str
) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    app = build_workbench_app(
        WorkbenchContext(
            repo_root=repo,
            config={"code_graph_db_path": str(tmp_path / "cg.sqlite3")},
        )
    )
    client = TestClient(app)

    resp = client.get("/api/mind/code-graph/blast-radius", params={"target": bad_target})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_code_graph_blast_radius_invalid_params_and_method_not_allowed(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    app = build_workbench_app(
        WorkbenchContext(
            repo_root=repo,
            config={"code_graph_db_path": str(tmp_path / "cg.sqlite3")},
        )
    )
    client = TestClient(app)

    assert (
        client.get("/api/mind/code-graph/blast-radius", params={"target": "pkg/alpha.py", "max_hops": "nope"}).status_code
        == 400
    )
    assert (
        client.get("/api/mind/code-graph/blast-radius", params={"target": "pkg/alpha.py", "limit": "nope"}).status_code
        == 400
    )
    assert client.post("/api/mind/code-graph/blast-radius").status_code == 405


def test_darwin_ladder_mind_explorer_api_routes_check() -> None:
    ok, detail = _l2_mind_explorer_api_routes(Path.cwd())
    assert ok is True, detail
