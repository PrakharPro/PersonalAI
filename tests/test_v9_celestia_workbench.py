from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.web_server import WorkbenchContext, WorkbenchServer, build_workbench_app
from plugins.reactions.avatar_ws import AvatarWsReaction

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST_DIR = REPO_ROOT / "web" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeCelestiaReasoner:
    def __init__(self) -> None:
        self._runs: list[dict[str, Any]] = [
            {
                "run_id": "tot_1",
                "problem": "Design zero-downtime SQLite WAL migration",
                "winner_id": "b_hardened",
                "confidence": 94,
                "synthesis_md": "Use staged shadow tables with atomic swap and WAL checkpoint verification.",
                "nodes": [
                    {"id": "root", "title": "Problem Framing", "score": 82, "depth": 0, "pruned": False, "proposal": "Analyze invariants."},
                    {"id": "b_first", "title": "First-Principles", "strategy": "systems", "score": 86, "depth": 1, "parent_id": "root", "pruned": False, "proposal": "Dual-write shadow schema."},
                    {"id": "b_hardened", "title": "Edge-Case Hardened", "strategy": "hardened", "score": 95, "depth": 1, "parent_id": "root", "pruned": False, "proposal": "Atomic swap + checksum verify.", "verification_ok": True, "verification_output": "Assertion passed"},
                    {"id": "b_minimal", "title": "In-Place Alter", "strategy": "minimal", "score": 54, "depth": 1, "parent_id": "root", "pruned": True, "proposal": "Direct ALTER TABLE."},
                ],
                "edges": [{"from": "root", "to": "b_hardened"}],
                "html_report": "<!doctype html><html><body><h1>Celestia Reasoning Tree</h1></body></html>",
            }
        ]

    async def reason(self, problem: str, *, branches: int = 3, depth: int = 2, verify_code: bool = True, on_artifact: Any = None, **_: Any) -> dict[str, Any]:
        run = {
            **self._runs[0],
            "run_id": f"tot_{len(self._runs) + 1}",
            "problem": problem,
        }
        self._runs.insert(0, run)
        if callable(on_artifact):
            await on_artifact({"kind": "html", "title": f"Celestia Tree: {problem[:32]}", "language": "html", "content": run["html_report"]})
        return run

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._runs[:limit]


class _FakeSimulationArena:
    def __init__(self) -> None:
        self._runs: list[dict[str, Any]] = [
            {
                "run_id": "arena_1",
                "target": "Token Bucket Rate Limiter",
                "kind": "architecture",
                "confidence": 91,
                "verdict": "HARDENED",
                "blue_summary": "Enforces bounded burst capacity and O(1) refill.",
                "red_summary": "Probed clock skew and concurrent async refills.",
                "vulnerabilities": ["Monotonic clock required instead of wall clock"],
                "hardening_patches": ["Use time.monotonic() and asyncio.Lock around refill"],
                "summary_md": "Verdict: **HARDENED** (91%)",
                "html_report": "<!doctype html><html><body><h1>Arena Proof</h1></body></html>",
            }
        ]

    async def stress_test(self, target: str, *, kind: str = "architecture", test_code: str = "", on_artifact: Any = None, **_: Any) -> dict[str, Any]:
        run = {**self._runs[0], "run_id": f"arena_{len(self._runs) + 1}", "target": target, "kind": kind}
        self._runs.insert(0, run)
        if callable(on_artifact):
            await on_artifact({"kind": "html", "title": f"Arena Proof: {target[:32]}", "language": "html", "content": run["html_report"]})
        return run

    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._runs[:limit]


class _FakeForesightEngine:
    def __init__(self) -> None:
        self._weights: list[dict[str, Any]] = [
            {"action_kind": "run_tests", "weight": 1.25, "accepted": 3, "dismissed": 0},
            {"action_kind": "apply_fix", "weight": 1.1, "accepted": 1, "dismissed": 0},
        ]

    def predict(self, workspace_path: str | None = None, *, limit: int = 6, **_: Any) -> dict[str, Any]:
        return {
            "predictions": [
                {
                    "id": "pred_1",
                    "action_kind": "run_tests",
                    "title": "Run targeted pytest & diff review",
                    "rationale": "Detected 3 modified files in active workspace.",
                    "confidence": 0.91,
                    "signals": ["git", "recall"],
                    "prompt_payload": "Run pytest on changed modules and summarize git diff.",
                    "route_hint": "chat",
                },
                {
                    "id": "pred_2",
                    "action_kind": "apply_fix",
                    "title": "Apply learned fix for WinError 32",
                    "rationale": "Matched recent terminal error against ExperienceEngine.",
                    "confidence": 0.84,
                    "signals": ["fix", "terminal"],
                    "prompt_payload": "Close SQLite handles cleanly before temp cleanup.",
                    "route_hint": "chat",
                },
            ][:limit]
        }

    def record_feedback(self, prediction_id: str, action_kind: str, accepted: bool) -> dict[str, Any]:
        for w in self._weights:
            if w["action_kind"] == action_kind:
                if accepted:
                    w["accepted"] += 1
                    w["weight"] = min(1.8, round(w["weight"] + 0.1, 2))
                else:
                    w["dismissed"] += 1
                    w["weight"] = max(0.25, round(w["weight"] - 0.1, 2))
                return w
        entry = {"action_kind": action_kind, "weight": 1.1 if accepted else 0.9, "accepted": int(accepted), "dismissed": int(not accepted)}
        self._weights.append(entry)
        return entry

    def get_weights(self) -> list[dict[str, Any]]:
        return list(self._weights)


class _FakePromptEvolver:
    def __init__(self) -> None:
        self._champs: dict[str, dict[str, Any]] = {
            d: {
                "id": idx + 1,
                "domain": d,
                "generation": 0,
                "prompt_text": f"Gen-0 optimized directive for {d}: verify changes, stay concise.",
                "fitness_score": 76.0 + idx,
                "is_champion": True,
            }
            for idx, d in enumerate(["coding", "debugging", "research", "architecture", "general"])
        }
        self._lineage: dict[str, list[dict[str, Any]]] = {d: [dict(v)] for d, v in self._champs.items()}

    def get_status(self) -> dict[str, Any]:
        return {
            "champions": list(self._champs.values()),
            "lineage_by_domain": self._lineage,
            "recent_runs": [],
            "total_generations": sum(c["generation"] for c in self._champs.values()),
        }

    def evolve_domain(self, domain: str, **_: Any) -> dict[str, Any]:
        cur = self._champs.get(domain, self._champs["coding"])
        nxt = {
            **cur,
            "id": cur["id"] + 100,
            "generation": cur["generation"] + 1,
            "fitness_score": min(99.0, cur["fitness_score"] + 6.5),
            "prompt_text": f"Gen-{cur['generation'] + 1} evolved directive for {domain}: apply learned fixes first.",
        }
        self._champs[domain] = nxt
        self._lineage.setdefault(domain, []).append(dict(nxt))
        return {"domain": domain, "promoted": True, "delta_score": 6.5, "champion": nxt}

    def rollback_domain(self, domain: str, *, target_genome_id: int | None = None) -> dict[str, Any]:
        hist = self._lineage.get(domain, [])
        if len(hist) > 1:
            hist.pop()
            self._champs[domain] = dict(hist[-1])
        return {"domain": domain, "champion": self._champs[domain]}


def _make_v9_app(tmp_path: Path) -> tuple[Any, MemoryStore]:
    ws_dir = tmp_path / "v9_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "kiri_v9.db", embedder=HashingEmbedder())
    mem.initialize()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)
    wctx = WorkbenchContext(
        bus=EventBus(),
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        celestia_reasoner=_FakeCelestiaReasoner(),
        simulation_arena=_FakeSimulationArena(),
        foresight_engine=_FakeForesightEngine(),
        prompt_evolver=_FakePromptEvolver(),
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    return build_workbench_app(wctx), mem


def test_v9_celestia_rest_endpoints(tmp_path: Path) -> None:
    app, mem = _make_v9_app(tmp_path)
    try:
        client = TestClient(app)

        # Tree-of-Thought Reasoner
        r = client.post("/api/celestia/reason", json={"problem": "Optimize async event bus", "branches": 3})
        assert r.status_code == 200
        assert r.json()["result"]["confidence"] == 94
        assert r.json()["artifact"]["kind"] == "html"
        hist = client.get("/api/celestia/history")
        assert hist.status_code == 200 and len(hist.json()["runs"]) >= 2

        # Red/Blue Arena
        ar = client.post("/api/celestia/arena/run", json={"target": "JWT refresh flow", "kind": "architecture"})
        assert ar.status_code == 200 and ar.json()["result"]["verdict"] == "HARDENED"
        ah = client.get("/api/celestia/arena/history")
        assert ah.status_code == 200 and len(ah.json()["runs"]) >= 2

        # Neural Foresight
        fs = client.get("/api/celestia/foresight")
        assert fs.status_code == 200 and len(fs.json()["predictions"]) == 2
        fb = client.post(
            "/api/celestia/foresight/feedback",
            json={"prediction_id": "pred_1", "action_kind": "run_tests", "accepted": True},
        )
        assert fb.status_code == 200 and fb.json()["ok"] is True

        # Prompt Evolver
        es = client.get("/api/celestia/evolver/status")
        assert es.status_code == 200 and len(es.json()["champions"]) == 5
        ev = client.post("/api/celestia/evolver/evolve", json={"domain": "coding"})
        assert ev.status_code == 200 and ev.json()["evolution"]["promoted"] is True
        rb = client.post("/api/celestia/evolver/rollback", json={"domain": "coding"})
        assert rb.status_code == 200 and rb.json()["rollback"]["champion"]["generation"] == 0
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v9_playwright_celestia_smoke(tmp_path: Path) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")

    from playwright.async_api import async_playwright

    ws_dir = tmp_path / "ws_v9_ui"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "v9_smoke.db", embedder=HashingEmbedder())
    mem.initialize()
    bus = EventBus()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)

    ws_port = _free_port()
    http_port = _free_port()
    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": ws_port},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.v9.ws"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        celestia_reasoner=_FakeCelestiaReasoner(),
        simulation_arena=_FakeSimulationArena(),
        foresight_engine=_FakeForesightEngine(),
        prompt_evolver=_FakePromptEvolver(),
        ws_url=f"ws://127.0.0.1:{ws_port}",
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    server = WorkbenchServer(wctx, host="127.0.0.1", port=http_port)
    await server.start()

    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="msedge", headless=True)
            context = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await context.new_page()

            page.on(
                "console",
                lambda msg: console_errors.append(f"[{msg.type}] {msg.text}") if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "response",
                lambda resp: server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None,
            )

            await page.goto(server.url, wait_until="networkidle")
            await page.wait_for_selector('[aria-label="Chat message input"]', timeout=8000)

            # 1. Composer Celestia pill toggle
            cel_pill = page.get_by_role("button", name="Celestia", exact=True).last
            await cel_pill.click()
            assert await cel_pill.get_attribute("aria-pressed") == "true"
            await cel_pill.click()

            # 2. Command Center -> Celestia Neural Foresight Strip
            await page.keyboard.press("Control+0")
            await page.wait_for_selector('[aria-label="Celestia Neural Foresight Strip"]', timeout=5000)
            await page.wait_for_selector("text=Run targeted pytest & diff review", timeout=5000)

            # 3. Celestia Cockpit (Ctrl+5) — all subtabs
            await page.keyboard.press("Control+5")
            await page.wait_for_selector("text=Celestia Neural Cockpit", timeout=5000)
            await page.get_by_role("button", name="Tree of Thought").click()
            await page.wait_for_selector('svg[aria-label="Celestia Branching Reasoning Tree"]', timeout=5000)

            await page.get_by_role("button", name="Neural Foresight").click()
            await page.wait_for_selector("text=Anticipated Next Actions", timeout=5000)

            await page.get_by_role("button", name="Evolution Lab").click()
            await page.wait_for_selector('svg[aria-label="Prompt Fitness Progression Curve"]', timeout=5000)

            await page.get_by_role("button", name="Red/Blue Arena").click()
            await page.wait_for_selector("text=Blue-Team Advocate", timeout=5000)
            await page.wait_for_selector("text=Red-Team Stress-Tester", timeout=5000)

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
