from __future__ import annotations

from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from core.telemetry_router import build_telemetry_handlers
from core.web_server import WorkbenchContext, build_workbench_app


class _FakeTelemetry:
    def __init__(self) -> None:
        self.last_hours: float | None = None
        self.last_recommend: tuple[str, list[str] | None] | None = None

    def get_analytics(self, *, hours: float = 168.0) -> dict[str, Any]:
        self.last_hours = hours
        return {
            "total_turns": 7,
            "total_cost_usd": 0.12,
            "hours": hours,
        }

    def recommend_route(
        self, text: str, *, available_providers: list[str] | None = None
    ) -> dict[str, Any]:
        self.last_recommend = (text, available_providers)
        return {
            "recommended_provider": "deepseek",
            "text": text,
            "available_providers": available_providers,
        }


class _FakeTokenOptimizer:
    def __init__(self) -> None:
        self.stats: dict[str, Any] = {
            "enabled": True,
            "prefer_cheapest_for_easy": True,
            "dynamic_schema_pruning": True,
            "tool_output_compression": True,
        }
        self.last_configure_kwargs: dict[str, Any] | None = None

    def get_stats(self) -> dict[str, Any]:
        return dict(self.stats)

    def configure(
        self,
        *,
        enabled: bool | None = None,
        prefer_cheapest_for_easy: bool | None = None,
        dynamic_schema_pruning: bool | None = None,
        tool_output_compression: bool | None = None,
    ) -> dict[str, Any]:
        self.last_configure_kwargs = {
            "enabled": enabled,
            "prefer_cheapest_for_easy": prefer_cheapest_for_easy,
            "dynamic_schema_pruning": dynamic_schema_pruning,
            "tool_output_compression": tool_output_compression,
        }
        if enabled is not None:
            self.stats["enabled"] = bool(enabled)
        if prefer_cheapest_for_easy is not None:
            self.stats["prefer_cheapest_for_easy"] = bool(prefer_cheapest_for_easy)
        if dynamic_schema_pruning is not None:
            self.stats["dynamic_schema_pruning"] = bool(dynamic_schema_pruning)
        if tool_output_compression is not None:
            self.stats["tool_output_compression"] = bool(tool_output_compression)
        return dict(self.stats)


def test_standalone_telemetry_routes_with_engines() -> None:
    tel = _FakeTelemetry()
    opt = _FakeTokenOptimizer()
    handlers = build_telemetry_handlers(
        object(),
        resolve_telemetry_engine=lambda _wctx: tel,
        get_token_optimizer=lambda _wctx: opt,
    )
    app = Starlette(
        routes=[
            Route("/api/telemetry/analytics", handlers["analytics"], methods=["GET"]),
            Route("/api/telemetry/recommend", handlers["recommend"], methods=["POST"]),
            Route("/api/telemetry/token-savings", handlers["token_savings"], methods=["GET", "PATCH"]),
        ]
    )
    client = TestClient(app)

    # Analytics forwards valid hours and defaults NaN to 168.0
    r_ok = client.get("/api/telemetry/analytics?hours=24")
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["available"] is True
    assert r_ok.json()["analytics"]["total_turns"] == 7
    assert tel.last_hours == 24.0

    r_nan = client.get("/api/telemetry/analytics?hours=nan")
    assert r_nan.status_code == 200
    assert tel.last_hours == 168.0

    # Recommend accepts text and prompt fallback + available_providers
    r_rec = client.post(
        "/api/telemetry/recommend",
        json={"text": "Debug async lock", "available_providers": ["deepseek", "gemini"]},
    )
    assert r_rec.status_code == 200
    assert r_rec.json()["recommendation"]["recommended_provider"] == "deepseek"
    assert tel.last_recommend == ("Debug async lock", ["deepseek", "gemini"])

    r_prompt = client.post("/api/telemetry/recommend", json={"prompt": "Write unit tests"})
    assert r_prompt.status_code == 200
    assert tel.last_recommend == ("Write unit tests", None)

    # Token savings GET and selective PATCH
    r_get = client.get("/api/telemetry/token-savings")
    assert r_get.status_code == 200
    assert r_get.json()["stats"]["prefer_cheapest_for_easy"] is True

    r_patch = client.patch(
        "/api/telemetry/token-savings",
        json={"prefer_cheapest_for_easy": False},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["stats"]["prefer_cheapest_for_easy"] is False
    assert r_patch.json()["stats"]["enabled"] is True
    assert opt.last_configure_kwargs == {
        "enabled": None,
        "prefer_cheapest_for_easy": False,
        "dynamic_schema_pruning": None,
        "tool_output_compression": None,
    }


def test_standalone_telemetry_routes_unavailable_fallbacks() -> None:
    handlers = build_telemetry_handlers(
        object(),
        resolve_telemetry_engine=lambda _wctx: None,
        get_token_optimizer=lambda _wctx: None,
    )
    app = Starlette(
        routes=[
            Route("/api/telemetry/analytics", handlers["analytics"], methods=["GET"]),
            Route("/api/telemetry/recommend", handlers["recommend"], methods=["POST"]),
            Route("/api/telemetry/token-savings", handlers["token_savings"], methods=["GET", "PATCH"]),
        ]
    )
    client = TestClient(app)

    r_an = client.get("/api/telemetry/analytics")
    assert r_an.status_code == 200
    payload = r_an.json()
    assert payload["ok"] is True
    assert payload["available"] is False
    assert payload["analytics"]["total_turns"] == 0
    assert payload["analytics"]["success_rate"] == 1.0
    assert payload["analytics"]["by_provider"] == []

    r_rec = client.post("/api/telemetry/recommend", json={"text": "hello"})
    assert r_rec.status_code == 503

    r_ts_get = client.get("/api/telemetry/token-savings")
    assert r_ts_get.status_code == 503

    r_ts_patch = client.patch("/api/telemetry/token-savings", json={"enabled": False})
    assert r_ts_patch.status_code == 503


def test_workbench_mounts_telemetry_router_without_duplicates(tmp_path: Path) -> None:
    wctx = WorkbenchContext(
        repo_root=tmp_path,
        telemetry_engine=_FakeTelemetry(),
        token_optimizer=_FakeTokenOptimizer(),
    )
    app = build_workbench_app(wctx)

    tel_routes = [
        r for r in app.routes if isinstance(r, Route) and r.path.startswith("/api/telemetry/")
    ]
    paths = [r.path for r in tel_routes]
    assert len(paths) == len(set(paths)), f"Duplicate telemetry routes found: {paths}"
    assert set(paths) == {
        "/api/telemetry/analytics",
        "/api/telemetry/recommend",
        "/api/telemetry/token-savings",
    }

    for r in tel_routes:
        assert r.endpoint.__module__ == "core.telemetry_router", (
            f"Route {r.path} not served from core.telemetry_router: {r.endpoint.__module__}"
        )

    by_path = {r.path: r for r in tel_routes}
    assert by_path["/api/telemetry/token-savings"].methods is not None
    assert {"GET", "PATCH"}.issubset(by_path["/api/telemetry/token-savings"].methods)
