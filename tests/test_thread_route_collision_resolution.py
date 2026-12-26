"""Deterministic tests verifying duplicate thread route collisions are resolved."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.routing import Route
from starlette.testclient import TestClient

from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_codebase_map() -> Any:
    spec = importlib.util.spec_from_file_location(
        "codebase_map_test",
        REPO_ROOT / "core" / "rsi" / "athena" / "codebase_map.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(self, event: Any) -> None:
        self.events.append(event)


class _FakeBrain:
    def __init__(self) -> None:
        self.cleared: list[str] = []

    def clear_history(self, thread_id: str = "default") -> None:
        self.cleared.append(thread_id)


class _FakeMemory:
    def __init__(self) -> None:
        self._next_msg_id = 1
        self._next_tid = 1
        self.threads: dict[str, dict[str, Any]] = {
            "default": {
                "id": "default",
                "title": "Main",
                "workspace_path": "",
                "trust_mode": "full_auto",
                "pinned": False,
                "updated_at": "2026-01-01T00:00:00Z",
            }
        }
        self.messages: dict[str, list[dict[str, Any]]] = {"default": []}
        self.artifacts: dict[str, list[dict[str, Any]]] = {"default": [{"id": "art-1", "title": "Spec"}]}

    def list_threads(self, limit: int = 200) -> list[dict[str, Any]]:
        return list(self.threads.values())[:limit]

    def create_thread(
        self,
        *,
        title: str = "New Chat",
        workspace_path: str = "",
        trust_mode: str = "full_auto",
        pinned: bool = False,
    ) -> dict[str, Any]:
        tid = f"thr_{self._next_tid}"
        self._next_tid += 1
        rec = {
            "id": tid,
            "title": title,
            "workspace_path": workspace_path,
            "trust_mode": trust_mode,
            "pinned": pinned,
            "updated_at": "2026-01-01T00:00:01Z",
        }
        self.threads[tid] = rec
        self.messages[tid] = []
        self.artifacts[tid] = []
        return dict(rec)

    def update_thread(
        self,
        tid: str,
        *,
        title: str | None = None,
        workspace_path: str | None = None,
        trust_mode: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any] | None:
        rec = self.threads.get(tid)
        if rec is None:
            return None
        if title is not None:
            rec["title"] = title
        if workspace_path is not None:
            rec["workspace_path"] = workspace_path
        if trust_mode is not None:
            rec["trust_mode"] = trust_mode
        if pinned is not None:
            rec["pinned"] = pinned
        return dict(rec)

    def delete_thread(self, tid: str) -> bool:
        if tid not in self.threads:
            return False
        del self.threads[tid]
        self.messages.pop(tid, None)
        return True

    def list_thread_messages(self, tid: str, limit: int = 300) -> list[dict[str, Any]]:
        return list(self.messages.get(tid, []))[:limit]

    def list_thread_artifacts(self, tid: str, limit: int = 100) -> list[dict[str, Any]]:
        return list(self.artifacts.get(tid, []))[:limit]

    def append_thread_message(self, tid: str, **kwargs: Any) -> dict[str, Any]:
        msg = {"id": self._next_msg_id, **kwargs}
        self._next_msg_id += 1
        self.messages.setdefault(tid, []).append(msg)
        return dict(msg)

    def clear_thread_messages(self, tid: str) -> int:
        count = len(self.messages.get(tid, []))
        self.messages[tid] = []
        return count


def _build_test_app() -> tuple[Any, _FakeMemory, Any, _FakeBrain, _FakeBus]:
    mem = _FakeMemory()
    state = SimpleNamespace(active_thread_id="default", active_workspace_path="", trust_mode="full_auto")
    brain = _FakeBrain()
    bus = _FakeBus()
    app = build_workbench_app(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            brain=brain,
        )
    )
    return app, mem, state, brain, bus


def test_zero_static_route_collisions_across_codebase() -> None:
    cm = _load_codebase_map()
    health = cm.scan_codebase_health(REPO_ROOT)
    assert health["route_collisions"] == []

    router_src = (REPO_ROOT / "core" / "threads_router.py").read_text(encoding="utf-8")
    assert "Route(" not in router_src


def test_runtime_thread_routes_deduplicated_and_owned_by_threads_router() -> None:
    app, *_ = _build_test_app()
    thread_routes = [r for r in app.routes if isinstance(r, Route) and r.path.startswith("/api/threads")]
    assert len(thread_routes) == 9

    by_path: dict[str, list[Route]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for r in thread_routes:
        by_path.setdefault(r.path, []).append(r)
        assert r.endpoint.__module__ == "core.threads_router"
        for method in (r.methods or set()):
            if method == "HEAD":
                continue
            pair = (method, r.path)
            assert pair not in seen_pairs, f"Duplicate route pair {pair}"
            seen_pairs.add(pair)

    assert len(by_path["/api/threads"]) == 1
    assert {"GET", "POST"}.issubset(by_path["/api/threads"][0].methods or set())
    assert len(by_path["/api/threads/{thread_id}"]) == 1
    assert {"PATCH", "DELETE"}.issubset(by_path["/api/threads/{thread_id}"][0].methods or set())


def test_thread_endpoints_end_to_end() -> None:
    app, mem, state, brain, bus = _build_test_app()
    client = TestClient(app)

    # Disallowed methods return 405 (note: Starlette's SPA catch-all GET route matches unmatched GET paths)
    assert client.delete("/api/threads").status_code == 405
    assert client.post("/api/threads/default").status_code == 405

    # Invalid thread_id returns 400
    assert client.get("/api/threads/bad!id/messages").status_code == 400

    # List & create
    assert client.get("/api/threads").json()["ok"] is True
    created = client.post("/api/threads", json={"title": "Refactor Plan", "workspace_path": "C:/repo"})
    assert created.status_code == 200
    tid = created.json()["thread"]["id"]
    assert state.active_thread_id == tid

    # Update publishes thread.updated event
    patched = client.patch(f"/api/threads/{tid}", json={"title": "Refactor Plan v2", "pinned": True})
    assert patched.status_code == 200
    assert patched.json()["thread"]["title"] == "Refactor Plan v2"
    assert any(e.topic == "thread.updated" for e in bus.events)

    # Messages, artifacts & search
    mem.append_thread_message(tid, role="user", content="needle alpha message")
    mem.append_thread_message(tid, role="assistant", content="response one")
    mem.append_thread_message(tid, role="user", content="third message")
    assert len(client.get(f"/api/threads/{tid}/messages").json()["messages"]) == 3
    assert client.get("/api/threads/default/artifacts").json()["artifacts"][0]["id"] == "art-1"
    search = client.get("/api/threads/search", params={"q": "needle alpha"}).json()
    assert search["ok"] is True
    assert search["results"][0]["thread_id"] == tid

    # Activate
    assert client.post("/api/threads/default/activate").json()["thread_id"] == "default"
    assert state.active_thread_id == "default"

    # Branch
    branched = client.post(f"/api/threads/{tid}/branch", json={"up_to_count": 2, "title": "Fork"})
    assert branched.status_code == 200
    branch_tid = branched.json()["thread"]["id"]
    assert len(branched.json()["messages"]) == 2
    assert state.active_thread_id == branch_tid

    # Truncate validation & happy path
    assert client.post(f"/api/threads/{branch_tid}/truncate", json={"keep_count": "abc"}).status_code == 400
    trunc = client.post(f"/api/threads/{branch_tid}/truncate", json={"keep_count": 1})
    assert trunc.status_code == 200
    assert trunc.json()["kept"] == 1
    assert branch_tid in brain.cleared

    # Clear publishes chat.clear
    cleared = client.post(f"/api/threads/{branch_tid}/clear")
    assert cleared.status_code == 200
    assert cleared.json()["deleted"] == 1
    assert any(e.topic == "chat.clear" for e in bus.events)

    # Delete resets active_thread_id to default
    deleted = client.delete(f"/api/threads/{branch_tid}")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True
    assert state.active_thread_id == "default"
