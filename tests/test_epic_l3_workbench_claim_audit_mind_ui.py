from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.testclient import TestClient

from core.belief_graph import BeliefGraph
from core.rsi.athena.darwin_crucible import run_darwin_crucible
from core.web_server_mind_routes import build_mind_routes

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CLAIM_BANNER_PATH = PROJECT_ROOT / "web" / "src" / "components" / "chat" / "ClaimAuditBanner.tsx"
MIND_PANEL_PATH = (
    PROJECT_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx"
)
CHAT_STAGE_PATH = PROJECT_ROOT / "web" / "src" / "components" / "ChatStage.tsx"
CELESTIA_VIEW_PATH = PROJECT_ROOT / "web" / "src" / "views" / "CelestiaView.tsx"


def _loc(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def test_darwin_crucible_passes_l3_workbench_claim_audit_and_mind_ui() -> None:
    result = run_darwin_crucible(PROJECT_ROOT)
    by_id = {c["id"]: c for c in result["challenges"]}
    assert "l3_workbench_claim_audit_and_mind_ui" in by_id
    entry = by_id["l3_workbench_claim_audit_and_mind_ui"]
    assert entry["passed"] is True, entry.get("detail")


def test_ui_components_exist_within_loc_caps_and_mounted() -> None:
    assert CLAIM_BANNER_PATH.is_file()
    assert MIND_PANEL_PATH.is_file()
    assert _loc(CLAIM_BANNER_PATH) <= 200
    assert _loc(MIND_PANEL_PATH) <= 280

    claim_src = CLAIM_BANNER_PATH.read_text(encoding="utf-8")
    mind_src = MIND_PANEL_PATH.read_text(encoding="utf-8")
    chat_src = CHAT_STAGE_PATH.read_text(encoding="utf-8")
    celestia_src = CELESTIA_VIEW_PATH.read_text(encoding="utf-8")

    # Strictly event-driven: zero polling loops
    assert "setInterval" not in claim_src
    assert "setInterval" not in mind_src

    assert "ClaimAuditBanner" in chat_src
    assert "MindExplorerPanel" in celestia_src


def test_mind_explorer_consumes_both_mind_api_endpoints() -> None:
    mind_src = MIND_PANEL_PATH.read_text(encoding="utf-8")
    assert "/api/mind/belief-graph" in mind_src
    assert "/api/mind/code-graph/blast-radius" in mind_src
    for key in ("hypotheses", "affected_files", "risk_score"):
        assert key in mind_src


def test_mind_api_routes_roundtrip_matches_panel_contract(tmp_path: Path) -> None:
    (tmp_path / "leaf.py").write_text("def core_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "caller.py").write_text(
        "from leaf import core_fn\ndef run_fn(x: int) -> int:\n    return core_fn(x)\n",
        encoding="utf-8",
    )
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    bg.add_hypothesis(
        "ui_contract",
        "ClaimAuditBanner surfaces verified and falsified claims.",
        hypothesis_id="h_ui_test",
        title="Claim audit UI",
        prior=0.6,
    )
    bg.record_evidence(
        "h_ui_test",
        polarity="support",
        weight=1.0,
        summary="Mounted inside ChatStage footer.",
        source="pytest",
    )

    wctx = SimpleNamespace(
        repo_root=tmp_path,
        belief_graph=bg,
        config={"code_graph_db_path": str(tmp_path / "code_graph.sqlite3")},
    )
    app = Starlette(routes=build_mind_routes(wctx))
    client = TestClient(app)

    bg_resp = client.get("/api/mind/belief-graph", params={"include_evidence": "true"})
    assert bg_resp.status_code == 200
    bg_json = bg_resp.json()
    assert bg_json["ok"] is True
    for key in ("topics", "total_hypotheses", "active_count", "supported_count", "disproven_count", "hypotheses"):
        assert key in bg_json
    assert bg_json["total_hypotheses"] == 1
    assert bg_json["hypotheses"][0]["evidence"]

    br_resp = client.get("/api/mind/code-graph/blast-radius", params={"target": "leaf.py", "max_hops": "2"})
    assert br_resp.status_code == 200
    br_json = br_resp.json()
    assert br_json["ok"] is True
    for key in ("target", "seed_files", "affected_files", "affected_callers", "cochange_partners", "risk_score"):
        assert key in br_json
    assert any(item["rel_path"] == "caller.py" for item in br_json["affected_files"])
