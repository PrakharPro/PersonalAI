from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.testclient import TestClient

from core.steward import StewardEngine
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
DRAWER_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "stewardActivityDrawer.ts"
)
WORKSPACE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "OuroborosWorkspace.tsx"
)


def _make_steward(tmp_path: Path) -> tuple[StewardEngine, Path, Any]:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    rt_state = SimpleNamespace(
        active_workspace_path=str(ws),
        privacy_mode=False,
        fullscreen_active=False,
        dnd_mode=False,
        overlay_compact=False,
    )
    eng = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        state=rt_state,
        process_scanner=lambda: [],
        process_killer=lambda pid, name: (True, f"terminated:{pid}"),
        file_opener=lambda path: (True, f"opened:{path.name}"),
        app_launcher=lambda app, args: (True, 1234, f"launched:{app}"),
    )
    return eng, ws, rt_state


def test_celestia_steward_undo_endpoint_lifecycle(tmp_path: Path) -> None:
    eng, ws, rt_state = _make_steward(tmp_path)
    note_path = ws / "drawer_note.txt"
    note_path.write_text("before", encoding="utf-8")

    staged = eng.stage_os_action(
        kind="write_note",
        title="Update drawer note",
        payload={"path": "drawer_note.txt", "content": "after", "workspace": str(ws)},
    )
    action_id = str(staged["action_id"])

    app = build_workbench_app(
        WorkbenchContext(
            state=rt_state,
            steward_engine=eng,
            ouroboros_engine=SimpleNamespace(get_status=lambda: {"total_cycles": 7}),
        )
    )
    client = TestClient(app)

    exec_resp = client.post("/api/steward/execute_action", json={"action_id": action_id})
    assert exec_resp.status_code == 200
    assert exec_resp.json()["ok"] is True
    assert note_path.read_text(encoding="utf-8") == "after"
    ledger_action_id = str(exec_resp.json().get("ledger_action_id") or action_id)

    undo_resp = client.post(f"/api/celestia/steward/undo/{ledger_action_id}")
    assert undo_resp.status_code == 200
    body = undo_resp.json()
    assert body["ok"] is True
    assert body["activity_id"] == ledger_action_id
    assert body["ouroboros_total_cycles"] == 7
    assert any(a["action_id"] == ledger_action_id and a["undone"] is True for a in body["recent_actions"])
    assert note_path.read_text(encoding="utf-8") == "before"

    # Re-undoing the same activity must fail cleanly with HTTP 400
    reundo_resp = client.post(f"/api/celestia/steward/undo/{ledger_action_id}")
    assert reundo_resp.status_code == 400
    assert reundo_resp.json()["ok"] is False

    # Unknown activity_id must fail cleanly with HTTP 400
    missing_resp = client.post("/api/celestia/steward/undo/does-not-exist-xyz")
    assert missing_resp.status_code == 400
    assert missing_resp.json()["ok"] is False


def test_celestia_steward_undo_endpoint_toggle_setting(tmp_path: Path) -> None:
    eng, _ws, rt_state = _make_steward(tmp_path)
    staged = eng.stage_os_action(
        kind="toggle_setting",
        title="Toggle DND",
        payload={"key": "dnd_mode", "target": "runtime_state"},
    )
    app = build_workbench_app(WorkbenchContext(state=rt_state, steward_engine=eng))
    client = TestClient(app)

    exec_resp = client.post("/api/steward/execute_action", json={"action_id": staged["action_id"]})
    assert exec_resp.status_code == 200
    assert rt_state.dnd_mode is True
    aid = str(exec_resp.json().get("ledger_action_id") or staged["action_id"])

    undo_resp = client.post(f"/api/celestia/steward/undo/{aid}")
    assert undo_resp.status_code == 200
    assert undo_resp.json()["ok"] is True
    assert rt_state.dnd_mode is False


def test_celestia_steward_activities_endpoint(tmp_path: Path) -> None:
    eng, ws, rt_state = _make_steward(tmp_path)
    staged = eng.stage_os_action(
        kind="write_note",
        title="Pending drawer note",
        payload={"path": "pending.txt", "content": "hi", "workspace": str(ws)},
    )
    app = build_workbench_app(WorkbenchContext(state=rt_state, steward_engine=eng))
    client = TestClient(app)

    resp = client.get("/api/celestia/steward/activities")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert any(p.get("id") == staged["action_id"] for p in body["pending_proposals"])
    assert isinstance(body["recent_ledger"], list)
    assert isinstance(body["recent_actions"], list)


def test_celestia_steward_retrigger_endpoint(tmp_path: Path) -> None:
    eng, ws, rt_state = _make_steward(tmp_path)
    note_path = ws / "retrigger_note.txt"
    staged = eng.stage_os_action(
        kind="write_note",
        title="Retrigger pending note",
        payload={"path": "retrigger_note.txt", "content": "executed", "workspace": str(ws)},
    )
    pending_id = str(staged["action_id"])
    app = build_workbench_app(WorkbenchContext(state=rt_state, steward_engine=eng))
    client = TestClient(app)

    pending_resp = client.post(f"/api/celestia/steward/retrigger/{pending_id}", json={"status": "pending"})
    assert pending_resp.status_code == 200
    pbody = pending_resp.json()
    assert pbody["ok"] is True
    assert pbody["activity_id"] == pending_id
    assert pbody["message"]
    assert note_path.read_text(encoding="utf-8") == "executed"

    sweep_resp = client.post("/api/celestia/steward/retrigger/ledger-sweep-1", json={"kind": "system"})
    assert sweep_resp.status_code == 200
    sbody = sweep_resp.json()
    assert sbody["ok"] is True
    assert sbody["activity_id"] == "ledger-sweep-1"
    assert sbody["message"]


def test_steward_activity_drawer_frontend_contract() -> None:
    drawer_src = DRAWER_TS.read_text(encoding="utf-8")
    assert "stewardActivityDrawerReducer" in drawer_src
    assert "stewardActivityStatusMeta" in drawer_src
    assert "filterStewardActivities" in drawer_src
    assert "stewardActivityCounts" in drawer_src
    assert "/api/celestia/steward/activities" in drawer_src
    assert "/api/celestia/steward/undo/" in drawer_src
    assert "/api/celestia/steward/retrigger/" in drawer_src
    assert "setInterval" not in drawer_src

    workspace_src = WORKSPACE_TSX.read_text(encoding="utf-8")
    assert 'from "./stewardActivityDrawer"' in workspace_src
    assert 'data-testid="steward-activity-drawer-toggle"' in workspace_src
    assert 'data-testid="steward-activity-drawer"' in workspace_src
    assert 'data-testid="steward-drawer-undo-btn"' in workspace_src
    assert 'data-testid="steward-drawer-toast"' in workspace_src
    assert "refreshOuroboros(" in workspace_src
    assert "setInterval" not in workspace_src
