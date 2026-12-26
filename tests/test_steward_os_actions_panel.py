from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.steward import StewardEngine
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
STRIP_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "OuroborosStewardActionsStrip.tsx"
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
THIS_TEST = Path(__file__).resolve()


def _make_steward(
    tmp_path: Path,
    *,
    opened: list[str] | None = None,
    launched: list[tuple[str, list[str]]] | None = None,
    killed: list[tuple[int, str]] | None = None,
    state: Any = None,
) -> tuple[StewardEngine, Path, Any]:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    rt_state = state or SimpleNamespace(
        active_workspace_path=str(ws),
        privacy_mode=False,
        fullscreen_active=False,
        dnd_mode=False,
        overlay_compact=False,
    )
    opened_log = opened if opened is not None else []
    launched_log = launched if launched is not None else []
    killed_log = killed if killed is not None else []

    def _fake_open(path: Path) -> tuple[bool, str]:
        opened_log.append(str(path))
        return True, f"opened:{path.name}"

    def _fake_launch(app: str, args: Any) -> tuple[bool, int | None, str]:
        arg_list = [str(a) for a in args]
        launched_log.append((app, arg_list))
        return True, 4242, f"launched:{app}:4242"

    def _fake_kill(pid: int, name: str) -> tuple[bool, str]:
        killed_log.append((pid, name))
        return True, f"terminated:{pid}"

    eng = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        state=rt_state,
        process_scanner=lambda: [],
        process_killer=_fake_kill,
        file_opener=_fake_open,
        app_launcher=_fake_launch,
    )
    return eng, ws, rt_state


@pytest.mark.asyncio
async def test_os_actions_execute_and_undo_lifecycle(tmp_path: Path) -> None:
    opened: list[str] = []
    launched: list[tuple[str, list[str]]] = []
    killed: list[tuple[int, str]] = []
    eng, ws, rt_state = _make_steward(tmp_path, opened=opened, launched=launched, killed=killed)

    readme = ws / "README.md"
    readme.write_text("hello steward\n", encoding="utf-8")
    existing_note = ws / "notes.txt"
    existing_note.write_bytes(b"original-bytes\r\n")
    other_ws = tmp_path / "other_ws"
    other_ws.mkdir()

    a_open = eng.stage_os_action(
        kind="open_file", title="Open README", payload={"path": "README.md", "workspace": str(ws)}
    )
    a_launch = eng.stage_os_action(
        kind="launch_app", title="Launch Notepad", payload={"app": "notepad.exe", "args": ["notes.txt"]}
    )
    a_note_new = eng.stage_os_action(
        kind="write_note",
        title="Write new note",
        payload={"path": "sub/todo.md", "content": "- ship panel\n", "workspace": str(ws)},
    )
    a_note_over = eng.stage_os_action(
        kind="write_note",
        title="Update notes.txt",
        payload={"path": "notes.txt", "content": "updated-content", "workspace": str(ws)},
    )
    a_cfg = eng.stage_os_action(
        kind="toggle_setting",
        title="Toggle auto_quarantine_temp",
        payload={"key": "auto_quarantine_temp"},
    )
    a_state = eng.stage_os_action(
        kind="toggle_setting",
        title="Toggle DND",
        payload={"key": "dnd_mode", "target": "runtime_state"},
    )
    a_ws = eng.stage_os_action(
        kind="workspace_sync",
        title="Switch to other_ws",
        payload={"target_workspace": str(other_ws)},
    )

    pending = eng.list_pending_actions()
    assert len(pending) == 7
    assert {p["kind"] for p in pending} == {
        "open_file",
        "launch_app",
        "write_note",
        "toggle_setting",
        "workspace_sync",
    }
    assert all(p["undoable"] is True and p["action_id"] for p in pending)

    # 1) open_file
    r_open = await eng.execute_action(a_open["action_id"])
    assert r_open["ok"] is True
    assert r_open["before_snapshot"]["last_opened_file"] == ""
    assert r_open["after_snapshot"]["last_opened_file"] == str(readme.resolve())
    assert opened == [str(readme.resolve())]
    u_open = await eng.undo_action(a_open["action_id"])  # undo via proposal_id
    assert u_open["ok"] is True
    assert eng._last_opened_file == ""

    # 2) launch_app
    r_launch = await eng.execute_action(a_launch["action_id"])
    assert r_launch["ok"] is True
    assert r_launch["before_snapshot"]["launched"] is False
    assert r_launch["after_snapshot"]["pid"] == 4242
    assert launched == [("notepad.exe", ["notes.txt"])]
    u_launch = await eng.undo_action(r_launch["ledger_action_id"])  # undo via ledger_action_id
    assert u_launch["ok"] is True
    assert killed == [(4242, "notepad.exe")]

    # 3) write_note (new file -> undo deletes it)
    new_path = ws / "sub" / "todo.md"
    r_new = await eng.execute_action(a_note_new["action_id"])
    assert r_new["ok"] is True
    assert r_new["before_snapshot"]["existed"] is False
    assert r_new["after_snapshot"]["existed"] is True
    assert new_path.read_text(encoding="utf-8") == "- ship panel\n"
    u_new = await eng.undo_action(r_new["ledger_action_id"])
    assert u_new["ok"] is True
    assert not new_path.exists()

    # 4) write_note (overwrite -> undo restores exact bytes)
    r_over = await eng.execute_action(a_note_over["action_id"])
    assert r_over["ok"] is True
    assert existing_note.read_text(encoding="utf-8") == "updated-content"
    u_over = await eng.undo_action(a_note_over["action_id"])
    assert u_over["ok"] is True
    assert existing_note.read_bytes() == b"original-bytes\r\n"

    # 5) toggle_setting (steward_config + runtime_state)
    r_cfg = await eng.execute_action(a_cfg["action_id"])
    assert r_cfg["ok"] is True
    assert r_cfg["before_snapshot"]["value"] is False
    assert r_cfg["after_snapshot"]["value"] is True
    assert eng.get_status()["config"]["auto_quarantine_temp"] is True
    u_cfg = await eng.undo_action(r_cfg["ledger_action_id"])
    assert u_cfg["ok"] is True
    assert eng.get_status()["config"]["auto_quarantine_temp"] is False

    r_st = await eng.execute_action(a_state["action_id"])
    assert r_st["ok"] is True
    assert rt_state.dnd_mode is True
    u_st = await eng.undo_action(a_state["action_id"])
    assert u_st["ok"] is True
    assert rt_state.dnd_mode is False

    # 6) workspace_sync
    r_ws = await eng.execute_action(a_ws["action_id"])
    assert r_ws["ok"] is True
    assert rt_state.active_workspace_path == str(other_ws)
    u_ws = await eng.undo_action(r_ws["ledger_action_id"])
    assert u_ws["ok"] is True
    assert rt_state.active_workspace_path == str(ws)

    assert eng.list_pending_actions() == []


@pytest.mark.asyncio
async def test_os_actions_safety_guards_and_error_paths(tmp_path: Path) -> None:
    eng, ws, _ = _make_steward(tmp_path)

    # Privacy blackout on .env path
    p_env = eng.stage_os_action(kind="open_file", title="Open env", payload={"path": ".env", "workspace": str(ws)})
    r_env = await eng.execute_action(p_env["action_id"])
    assert r_env["ok"] is False

    # Path traversal outside workspace rejected
    p_esc = eng.stage_os_action(
        kind="write_note",
        title="Escape ws",
        payload={"path": "../escape.txt", "content": "bad", "workspace": str(ws)},
    )
    assert (await eng.execute_action(p_esc["action_id"]))["ok"] is False

    # Immutable Root-of-Trust files rejected
    for immutable in ("launcher.py", "core/tools/catastrophic_fuse.py"):
        p_imm = eng.stage_os_action(
            kind="write_note",
            title=f"Touch {immutable}",
            payload={"path": immutable, "content": "bad", "workspace": str(ws)},
        )
        assert (await eng.execute_action(p_imm["action_id"]))["ok"] is False

    # Blocked/unallowlisted apps rejected
    for bad_app in ("powershell.exe", "cmd.exe", "shutdown.exe", "unknown_bin.exe"):
        p_app = eng.stage_os_action(kind="launch_app", title=bad_app, payload={"app": bad_app})
        assert (await eng.execute_action(p_app["action_id"]))["ok"] is False

    # Unknown setting key rejected
    p_set = eng.stage_os_action(kind="toggle_setting", title="Bad key", payload={"key": "secret_key"})
    assert (await eng.execute_action(p_set["action_id"]))["ok"] is False

    # Missing IDs return ok=False
    assert (await eng.execute_action("missing_id"))["ok"] is False
    assert (await eng.undo_action("missing_id"))["ok"] is False

    # Double-undo rejected
    p_ok = eng.stage_os_action(kind="toggle_setting", title="Toggle temp", payload={"key": "auto_quarantine_temp"})
    r_ok = await eng.execute_action(p_ok["action_id"])
    assert r_ok["ok"] is True
    assert (await eng.undo_action(r_ok["ledger_action_id"]))["ok"] is True
    assert (await eng.undo_action(r_ok["ledger_action_id"]))["ok"] is False


def test_web_server_steward_action_routes_and_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eng, ws, _ = _make_steward(tmp_path)
    a1 = eng.stage_os_action(
        kind="write_note",
        title="Draft brief",
        payload={"path": "brief.md", "content": "draft 1", "workspace": str(ws)},
    )
    a2 = eng.stage_os_action(
        kind="toggle_setting",
        title="Toggle auto_triage_downloads",
        payload={"key": "auto_triage_downloads"},
    )

    wctx = WorkbenchContext(repo_root=ws, steward_engine=eng)
    app = build_workbench_app(wctx)
    with TestClient(app) as client:
        # Canonical /api/steward/* routes
        r_get = client.get("/api/steward/pending_actions")
        assert r_get.status_code == 200
        body = r_get.json()
        assert body["ok"] is True
        assert body["count"] == 2
        assert {x["action_id"] for x in body["pending_actions"]} == {a1["action_id"], a2["action_id"]}

        r_exec = client.post("/api/steward/execute_action", json={"action_id": a1["action_id"]})
        assert r_exec.status_code == 200
        ex = r_exec.json()
        assert ex["ok"] is True
        assert ex["before_snapshot"]["existed"] is False
        assert ex["after_snapshot"]["existed"] is True
        assert (ws / "brief.md").read_text(encoding="utf-8") == "draft 1"

        r_after = client.get("/api/steward/pending_actions").json()
        assert r_after["count"] == 1
        assert any(r["action_id"] == ex["ledger_action_id"] for r in r_after["recent_actions"])

        r_undo = client.post("/api/steward/undo_action", json={"action_id": ex["ledger_action_id"]})
        assert r_undo.status_code == 200
        assert r_undo.json()["ok"] is True
        assert not (ws / "brief.md").exists()

        # Alias /steward/* routes
        r_alias_get = client.get("/steward/pending_actions")
        assert r_alias_get.status_code == 200
        assert r_alias_get.json()["count"] == 1

        r_alias_exec = client.post("/steward/execute_action", json={"action_id": a2["action_id"]})
        assert r_alias_exec.status_code == 200
        assert eng.get_status()["config"]["auto_triage_downloads"] is True

        r_alias_undo = client.post("/steward/undo_action", json={"action_id": a2["action_id"]})
        assert r_alias_undo.status_code == 200
        assert eng.get_status()["config"]["auto_triage_downloads"] is False

        # Missing action_id -> 400
        assert client.post("/api/steward/execute_action", json={}).status_code == 400
        assert client.post("/api/steward/undo_action", json={}).status_code == 400

    # Missing StewardEngine -> 503 (disable lazy construction for test)
    import core.web_server as web_server_mod

    monkeypatch.setattr(web_server_mod, "_get_steward_engine", lambda _ctx: None)
    app_none = build_workbench_app(WorkbenchContext(repo_root=ws, steward_engine=None))
    with TestClient(app_none) as client_none:
        assert client_none.get("/api/steward/pending_actions").status_code == 503
        assert client_none.post("/api/steward/execute_action", json={"action_id": "x"}).status_code == 503
        assert client_none.post("/api/steward/undo_action", json={"action_id": "x"}).status_code == 503


def test_strip_render_contract_zero_polling_and_workspace_mount() -> None:
    strip_src = STRIP_TSX.read_text(encoding="utf-8")
    ws_src = WORKSPACE_TSX.read_text(encoding="utf-8")
    test_src = THIS_TEST.read_text(encoding="utf-8")

    assert len(strip_src.splitlines()) <= 400
    assert len(test_src.splitlines()) <= 400

    assert "setInterval" not in strip_src
    assert "setInterval" not in ws_src
    assert not re.search(r"\bfetch\s*\(", ws_src)

    for token in (
        'data-testid="ouroboros-steward-actions-strip"',
        'data-testid="steward-action-chip"',
        'data-testid="steward-execute-btn"',
        'data-testid="steward-undo-btn"',
        'data-testid="steward-action-toast"',
        'role="status"',
        "/api/steward/pending_actions",
        "/api/steward/execute_action",
        "/api/steward/undo_action",
        "open_file",
        "launch_app",
        "write_note",
        "toggle_setting",
        "stewardActionMeta",
    ):
        assert token in strip_src, f"Missing {token!r} in OuroborosStewardActionsStrip.tsx"

    assert 'import { OuroborosStewardActionsStrip } from "./OuroborosStewardActionsStrip"' in ws_src
    assert "<OuroborosStewardActionsStrip" in ws_src
