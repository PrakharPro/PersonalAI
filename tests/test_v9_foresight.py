from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess

from core.bus import Event, EventBus
from core.foresight import ForesightEngine, register_foresight_tools
from core.indexer import KnowledgeIndexer
from core.learning import ExperienceEngine
from core.memory import HashingEmbedder
from core.recall import TemporalRecallEngine
from core.tools.registry import ToolContext, ToolRegistry


class _StubMissionEngine:
    def __init__(self, findings: list[dict]) -> None:
        self._findings = findings

    def list_findings(self, mission_id=None, limit: int = 40) -> list[dict]:
        return list(self._findings)[:limit]


def _init_dirty_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    # Create 3 dirty changes (modified + 2 untracked)
    (repo_dir / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo_dir / "service.py").write_text("def run(): return True\n", encoding="utf-8")
    (repo_dir / "test_service.py").write_text("def test_run(): assert True\n", encoding="utf-8")


async def test_multi_signal_predictions_and_bus_event(tmp_path: Path) -> None:
    repo = tmp_path / "dirty_repo"
    _init_dirty_git_repo(repo)

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[Event] = []
    bus.subscribe("foresight.*", lambda ev: events.append(ev))

    recall = TemporalRecallEngine(tmp_path / "recall.db")
    exp = ExperienceEngine(tmp_path / "exp.db")
    idx = KnowledgeIndexer(tmp_path / "rag.db", embedder=HashingEmbedder(dim=64))
    missions = _StubMissionEngine(
        [
            {
                "id": 1,
                "mission_id": 1,
                "urgency": "actionable",
                "title": "Critical dependency CVE detected",
                "summary": "Upgrade urllib3 to >= 2.2.2 immediately",
                "acknowledged": False,
            }
        ]
    )
    foresight = ForesightEngine(tmp_path / "foresight.db", bus=bus)

    try:
        # Seed ExperienceEngine fix matching a terminal error captured in TemporalRecallEngine
        exp.record_error_fix(
            "ModuleNotFoundError: No module named 'pydantic_settings'",
            "Install via .venv/Scripts/pip install pydantic-settings",
            tool_name="run_shell",
            workspace_scope=str(repo),
        )
        recall.record_snapshot(
            "terminal",
            "Traceback (most recent call last):\nModuleNotFoundError: No module named 'pydantic_settings'",
            app_name="PowerShell",
            window_title="pwsh",
        )
        recall.record_snapshot(
            "browser",
            "FastAPI Lifespan Events guide",
            app_name="Edge",
            window_title="Lifespan Events - FastAPI",
            url="https://fastapi.tiangolo.com/advanced/events/",
        )

        res = foresight.predict(
            repo,
            recall_engine=recall,
            experience_engine=exp,
            mission_engine=missions,
            indexer=idx,
            limit=10,
        )
        await bus.drain()

        preds = res["predictions"]
        kinds = [p["action_kind"] for p in preds]

        # All 4 live signal families + fallback synthesized cleanly
        assert "apply_learned_fix" in kinds
        assert "resolve_mission_finding" in kinds
        assert "git_test_review" in kinds
        assert "git_checkpoint" in kinds
        assert "index_workspace_rag" in kinds
        assert "integrate_browser_doc" in kinds

        # Highest base signal (apply_learned_fix) should rank at the top initially
        assert preds[0]["action_kind"] == "apply_learned_fix"
        assert "pydantic-settings" in preds[0]["prompt_payload"]
        assert 0.0 < preds[0]["confidence"] <= 1.0

        # EventBus received foresight.predictions.updated
        assert any(ev.topic == "foresight.predictions.updated" for ev in events)
    finally:
        foresight.close()
        recall.close()
        exp.close()
        idx.close()
        await bus.shutdown()


def test_weight_adaptation_persists_across_reload(tmp_path: Path) -> None:
    db_path = tmp_path / "weights.db"
    idx = KnowledgeIndexer(tmp_path / "rag2.db", embedder=HashingEmbedder(dim=64))
    ws = tmp_path / "plain_ws"
    ws.mkdir()

    eng1 = ForesightEngine(db_path)
    try:
        # Initial prediction: index_workspace_rag (0.67) > celestia_architecture_check (0.48)
        r1 = eng1.predict(ws, indexer=idx, limit=6)
        assert r1["predictions"][0]["action_kind"] == "index_workspace_rag"

        # Dismiss index_workspace_rag repeatedly & accept celestia_architecture_check repeatedly
        for _ in range(4):
            eng1.record_feedback(r1["predictions"][0]["id"], "index_workspace_rag", accepted=False)
            eng1.record_feedback("pred_arch", "celestia_architecture_check", accepted=True)

        weights = {w["action_kind"]: w for w in eng1.get_weights()}
        assert weights["index_workspace_rag"]["weight"] < 0.45
        assert weights["index_workspace_rag"]["dismissed"] == 4
        assert weights["celestia_architecture_check"]["weight"] > 1.5
        assert weights["celestia_architecture_check"]["accepted"] == 4
    finally:
        eng1.close()

    # Reload from SQLite and verify ranking flipped persistently!
    eng2 = ForesightEngine(db_path)
    try:
        r2 = eng2.predict(ws, indexer=idx, limit=6)
        assert r2["predictions"][0]["action_kind"] == "celestia_architecture_check"
        assert r2["predictions"][0]["weight"] > 1.5
    finally:
        eng2.close()
        idx.close()


async def test_foresight_tools_predict_and_feedback(tmp_path: Path) -> None:
    eng = ForesightEngine(tmp_path / "tools_fs.db")
    reg = ToolRegistry()
    register_foresight_tools(reg, eng)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    try:
        r_pred = await reg.execute("foresight_predict", {"limit": 5}, ctx)
        assert r_pred.ok is True
        d_pred = json.loads(r_pred.output)
        assert d_pred["ok"] is True
        assert len(d_pred["predictions"]) >= 1
        first = d_pred["predictions"][0]

        r_fb = await reg.execute(
            "foresight_feedback",
            {
                "prediction_id": first["id"],
                "action_kind": first["action_kind"],
                "accepted": True,
            },
            ctx,
        )
        assert r_fb.ok is True
        d_fb = json.loads(r_fb.output)
        assert d_fb["weight"] > 1.0
        assert d_fb["accepted"] == 1

        r_bad = await reg.execute("foresight_feedback", {"action_kind": ""}, ctx)
        assert r_bad.ok is False
    finally:
        eng.close()
