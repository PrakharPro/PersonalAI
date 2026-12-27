from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from core.belief_graph import BeliefGraph
from core.cognition.epistemic_calibrator import EpistemicCalibrator
from core.rsi.athena.darwin_singularity import (
    _l4_full_loop_workbench_intelligence_cockpit,
    run_darwin_singularity,
)
from core.web_server import WorkbenchContext, build_workbench_app


def _make_sample_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "core_api.py").write_text(
        "def compute_quote(amount: float, currency: str) -> float:\n"
        "    return amount * (1.0 if currency == 'USD' else 1.1)\n",
        encoding="utf-8",
    )
    (root / "worker_a.py").write_text(
        "from core_api import compute_quote\nVAL = compute_quote(10.0, 'USD')\n",
        encoding="utf-8",
    )
    (root / "worker_b.py").write_text(
        "from core_api import compute_quote\nVAL = compute_quote(20.0, currency='EUR')\n",
        encoding="utf-8",
    )
    (root / "isolated_c.py").write_text(
        "def unrelated(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    return root


def test_epistemic_calibration_empty_context_returns_empty_without_creating_db(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "belief_graph.sqlite3"
    app = build_workbench_app(
        WorkbenchContext(repo_root=tmp_path, config={"belief_db_path": str(db_path)})
    )
    client = TestClient(app)
    resp = client.get("/api/mind/epistemic-calibration")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "empty"
    assert body["total_samples"] == 0
    assert body["domains"] == {}
    assert body["blind_spots"] == []
    assert not db_path.exists()


def test_epistemic_calibration_uses_attached_calibrator_and_validates_raw_confidence(tmp_path: Path) -> None:
    cal = EpistemicCalibrator()
    for i in range(10):
        cal.record_outcome("concurrency_race", 0.92, 1 if i < 2 else 0)
        cal.record_outcome("syntax_format", 0.90, 1 if i < 9 else 0)

    wctx = WorkbenchContext(repo_root=tmp_path, state=SimpleNamespace(epistemic_calibrator=cal))
    client = TestClient(build_workbench_app(wctx))

    resp = client.get(
        "/api/mind/epistemic-calibration",
        params={"domain": "concurrency_race", "raw_confidence": "0.92"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "calibrator"
    assert body["total_samples"] == 20
    assert "concurrency_race" in body["blind_spots"]
    assert body["domain"] == "concurrency_race"
    assert body["domain_stats"]["brier_score"] > 0.50
    assert body["calibrated_confidence"] < 0.45

    assert client.get("/api/mind/epistemic-calibration", params={"raw_confidence": "1.5"}).status_code == 400
    assert client.get("/api/mind/epistemic-calibration", params={"raw_confidence": "nan"}).status_code == 400
    assert client.get("/api/mind/epistemic-calibration", params={"raw_confidence": "abc"}).status_code == 400


def test_epistemic_calibration_hydrates_from_belief_graph_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "belief.sqlite3"
    bg = BeliefGraph(db_path=db_path)
    h_ok = bg.add_hypothesis("caching", "TTL helps", prior=0.8)
    bg.record_evidence(h_ok.id, polarity="support", weight=3.0, summary="Confirmed", source="bench")
    h_bad = bg.add_hypothesis("caching", "No cache is faster", prior=0.9)
    bg.record_evidence(h_bad.id, polarity="refute", weight=2.0, summary="False", source="bench", is_falsifier=True)

    app = build_workbench_app(
        WorkbenchContext(repo_root=tmp_path, config={"belief_db_path": str(db_path)})
    )
    client = TestClient(app)
    resp = client.get("/api/mind/epistemic-calibration", params={"domain": "caching"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["source"] == "belief_graph"
    assert body["total_samples"] >= 1
    assert "caching" in body["domains"]


def test_counterfactual_impact_detects_breaking_safe_and_syntax_error(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=repo)))

    breaking_src = "def compute_quote(amount: float) -> float:\n    return amount * 1.0\n"
    r_brk = client.post(
        "/api/mind/counterfactual-impact",
        json={"target_file": "core_api.py", "proposed_source": breaking_src, "max_hops": 2},
    )
    assert r_brk.status_code == 200
    brk = r_brk.json()
    assert brk["ok"] is True
    assert brk["target_file"] == "core_api.py"
    assert brk["risk_score"] >= 0.5
    assert "compute_quote" in brk["changed_signatures"]
    broken_files = {c["file"] for c in brk["broken_callsites"]}
    assert {"worker_a.py", "worker_b.py"}.issubset(broken_files)
    assert "isolated_c.py" not in broken_files

    safe_src = "def compute_quote(amount: float, currency: str = 'USD') -> float:\n    return amount\n"
    r_safe = client.post(
        "/api/mind/counterfactual-impact",
        json={"target_file": "core_api.py", "proposed_source": safe_src},
    )
    assert r_safe.status_code == 200
    safe = r_safe.json()
    assert safe["ok"] is True
    assert safe["broken_callsites"] == []
    assert safe["risk_score"] < 0.35

    r_syn = client.post(
        "/api/mind/counterfactual-impact",
        json={"target_file": "core_api.py", "proposed_source": "def broken(:\n"},
    )
    assert r_syn.status_code == 200
    syn = r_syn.json()
    assert syn["risk_score"] == 1.0
    assert syn["broken_callsites"][0]["reason"] == "syntax_error"


@pytest.mark.parametrize(
    "payload",
    [
        {"target_file": "../secret.py", "proposed_source": "x = 1\n"},
        {"target_file": ".env", "proposed_source": "x = 1\n"},
        {"target_file": ".git/config", "proposed_source": "x = 1\n"},
        {"target_file": "/etc/passwd", "proposed_source": "x = 1\n"},
        {"target_file": "README.md", "proposed_source": "hello"},
        {"target_file": "core_api.py", "proposed_source": 123},
        {"target_file": "core_api.py"},
        {"target_file": "core_api.py", "proposed_source": "x = 1\n", "max_hops": "bad"},
        ["not-an-object"],
    ],
)
def test_counterfactual_impact_rejects_invalid_requests(tmp_path: Path, payload: object) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=repo)))
    resp = client.post("/api/mind/counterfactual-impact", json=payload)
    assert resp.status_code == 400


def test_counterfactual_impact_rejects_invalid_json(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    client = TestClient(build_workbench_app(WorkbenchContext(repo_root=repo)))
    resp = client.post(
        "/api/mind/counterfactual-impact",
        content=b"{invalid json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400


def test_darwin_singularity_l4_cockpit_passes() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ok, detail = _l4_full_loop_workbench_intelligence_cockpit(repo_root)
    assert ok is True, detail

    report = run_darwin_singularity(repo_root)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l4_full_loop_workbench_intelligence_cockpit"]["passed"] is True
