from __future__ import annotations

import asyncio
import base64
import io
import json
from typing import Any

import pytest
from PIL import Image

from core.bus import EventBus
from core.computer_use import ComputerUseAgent, register_computer_use_tools
from core.research import DeepResearchEngine, register_research_tools
from core.tools.gui_tools import abort_active_gui, reset_gui_abort
from core.tools.mcp_client import MCP_PRESET_CATALOG, MCPClientManager
from core.tools.registry import ToolContext, ToolRegistry
from core.voice import (
    VOICE_PRESETS,
    VoiceEngine,
    get_voice_style,
    match_voice_macro,
    transcribe_local_whisper,
)


def _tiny_jpeg_b64(rgb: tuple[int, int, int]) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=rgb).save(buf, format="JPEG", quality=75)
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# 1. DeepResearchEngine: Sub-Queries, Dedup, Parallel Fetch, HTML+MD Artifact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deep_research_pipeline_dedup_parallel_fetch_and_artifacts() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    bus_progress: list[dict[str, Any]] = []
    bus.subscribe("research.progress", lambda ev: bus_progress.append(dict(ev.payload)))

    seen_queries: list[str] = []
    fetched_urls: list[str] = []
    published_artifacts: list[dict[str, Any]] = []
    cb_progress: list[dict[str, Any]] = []

    async def _fake_search(q: str, limit: int) -> list[dict[str, Any]]:
        seen_queries.append(q)
        return [
            # Duplicate across sub-queries with utm tracking param to test canonical dedup
            {"title": "SQLite Vec Benchmarks", "url": "https://docs.sqlite.org/vec?utm_source=test", "snippet": "SQLite vector benchmark latency 2ms."},
            {"title": "SQLite Vec Benchmarks Dup", "url": "https://www.docs.sqlite.org/vec/", "snippet": "Shorter dup"},
            {"title": "FTS5 Porter Guide", "url": "https://python.org/fts5-guide", "snippet": "Hybrid BM25 and vector RRF retrieval guide."},
            {"title": "Local AI Architecture", "url": "https://engineering.example.com/local-ai", "snippet": "Offline-first AI architecture tradeoffs."},
        ]

    async def _fake_fetch(url: str, max_chars: int) -> dict[str, Any]:
        fetched_urls.append(url)
        await asyncio.sleep(0.01)
        return {
            "ok": True,
            "url": url,
            "text": f"Detailed technical analysis for {url}. SQLite hybrid retrieval achieves sub-10ms latency with strong recall.\n\nSecond paragraph discussing tradeoffs and memory footprint.",
        }

    class _FakeBrain:
        async def call_structured_json(self, messages: list[dict[str, Any]], **_kw: Any) -> dict[str, Any]:
            sys_prompt = messages[0]["content"]
            if "query planner" in sys_prompt.lower():
                return {"data": {"sub_queries": ["sqlite vec vs fts5", "hybrid rrf local search", "sqlite-vec benchmarks 2026"]}}
            return {
                "data": {
                    "executive_summary": "Hybrid FTS5 + sqlite-vec delivers sub-10ms recall [1] [2].",
                    "key_findings": [
                        {"title": "Low Latency", "detail": "Sub-10ms local query execution [1].", "citations": [1]},
                        {"title": "RRF Fusion", "detail": "Combining BM25 with cosine similarity improves precision [2].", "citations": [2]},
                    ],
                    "comparison_table": {
                        "headers": ["Approach", "Latency", "Citation"],
                        "rows": [["FTS5 + sqlite-vec", "<10ms", "[1]"], ["External Vector DB", "40ms+", "[3]"]],
                    },
                    "recommendations": ["Use WAL mode with FTS5 + sqlite-vec [1] [2]."],
                }
            }

    engine = DeepResearchEngine(max_concurrency=4)
    res = await engine.run_research(
        "SQLite hybrid vector search",
        depth="standard",
        max_sources=5,
        brain=_FakeBrain(),
        search_fn=_fake_search,
        fetch_fn=_fake_fetch,
        on_progress=lambda p: cb_progress.append(dict(p)),
        on_artifact=lambda a: published_artifacts.append(dict(a)),
        bus=bus,
    )
    await bus.drain()

    assert res["ok"] is True
    assert len(seen_queries) == 3
    # Canonical URL dedup collapsed the two docs.sqlite.org/vec URLs into 1
    assert res["source_count"] == 3
    assert len(fetched_urls) == 3
    assert "[1]" in res["report_markdown"] and "## Sources" in res["report_markdown"]
    assert "<!DOCTYPE html>" in res["report_html"]
    assert 'href="#source-1"' in res["report_html"]
    assert "Comparison Matrix" in res["report_html"]

    # Artifact published & progress events fired on both callback and EventBus
    assert len(published_artifacts) == 1
    assert published_artifacts[0]["kind"] == "html"
    assert published_artifacts[0]["artifact_id"] == res["artifact_id"]
    stages = [p["stage"] for p in bus_progress]
    assert {"plan", "search", "fetch", "synthesize", "done"}.issubset(set(stages))
    assert len(cb_progress) >= 5
    await bus.shutdown()


@pytest.mark.asyncio
async def test_register_research_tools_executes_deep_research(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = DeepResearchEngine()

    async def _stub_run(query: str, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "query": query,
            "depth": "deep",
            "sub_queries": [query],
            "source_count": 2,
            "sources": [],
            "report_markdown": f"# {query}",
            "report_html": "<html></html>",
            "artifact_id": "research_demo",
            "elapsed_ms": 12,
        }

    monkeypatch.setattr(engine, "run_research", _stub_run)
    reg = ToolRegistry()
    register_research_tools(reg, engine)
    assert reg.get("deep_research") is not None

    r = await reg.execute("deep_research", {"query": "Rust async runtimes", "depth": "deep", "max_sources": 6}, ToolContext())
    assert r.ok
    data = json.loads(r.output)
    assert data["artifact_id"] == "research_demo"
    assert "report_html" not in data  # kept concise since HTML is published as artifact
    assert data["html_artifact_published"] is True


# ---------------------------------------------------------------------------
# 2. ComputerUseAgent: Observe-Plan-Act-Verify, Recovery Hint, Abort, Replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_computer_use_loop_recovery_hint_and_replay_filmstrip() -> None:
    reset_gui_abort()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    step_events: list[dict[str, Any]] = []
    bus.subscribe("computer_use.step", lambda ev: step_events.append(dict(ev.payload)))
    artifacts: list[dict[str, Any]] = []

    frame_same = _tiny_jpeg_b64((20, 20, 20))
    frame_changed = _tiny_jpeg_b64((20, 180, 90))
    obs_state = {"changed": False}
    seen_hints: list[str | None] = []

    async def _fake_observe(step: int, hwnd: int | None) -> dict[str, Any]:
        changed = obs_state["changed"]
        return {
            "step": step,
            "hwnd": hwnd or 1234,
            "title": "Settings - Saved" if changed else "Settings",
            "image_b64": frame_changed if changed else frame_same,
            "elements": [{"som_id": 1, "name": "Save", "center": [100, 100]}],
            "ocr_text": "Saved!" if changed else "Click Save",
            "state_hash": "hash_after" if changed else "hash_initial",
        }

    async def _fake_act(plan: dict[str, Any], obs: dict[str, Any]) -> dict[str, Any]:
        # First two clicks produce NO state change; hotkey recovery triggers change!
        if plan.get("action") == "hotkey":
            obs_state["changed"] = True
        return {"ok": True}

    class _FakePlanner:
        def __init__(self) -> None:
            self.calls = 0

        async def plan_step(self, payload: dict[str, Any], _obs: dict[str, Any]) -> dict[str, Any]:
            self.calls += 1
            seen_hints.append(payload.get("recovery_hint"))
            if self.calls <= 2:
                return {"thought": "Clicking Save button", "action": "click", "target": "Save", "done": False}
            if self.calls == 3:
                return {"thought": "Switching to Ctrl+S shortcut after recovery hint", "action": "hotkey", "keys": ["ctrl", "s"], "done": False}
            return {"thought": "Verified Saved banner", "action": "done", "done": True, "summary": "Saved settings cleanly."}

    agent = ComputerUseAgent(post_act_delay_s=0.0)
    res = await agent.run_task(
        "Save Settings",
        max_steps=6,
        brain=_FakePlanner(),
        observe_fn=_fake_observe,
        act_fn=_fake_act,
        bus=bus,
        on_artifact=lambda a: artifacts.append(dict(a)),
    )
    await bus.drain()

    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["step_count"] == 4
    # Steps 1 & 2 had no delta -> step 3 received non-empty recovery hint!
    assert seen_hints[0] is None
    assert seen_hints[1] is None
    assert seen_hints[2] and "Switch strategy" in seen_hints[2]
    assert res["steps"][0]["verified_delta"] is False
    assert res["steps"][1]["verified_delta"] is False
    assert res["steps"][2]["verified_delta"] is True

    # Replay filmstrip HTML artifact published + step events emitted
    assert len(artifacts) == 1
    assert artifacts[0]["kind"] == "html"
    assert "Kiri Computer-Use Replay" in res["replay_html"]
    assert "data:image/jpeg;base64," in res["replay_html"]
    assert len(step_events) == 4
    await bus.shutdown()


@pytest.mark.asyncio
async def test_computer_use_respects_kill_switch_immediately() -> None:
    abort_active_gui()
    try:
        agent = ComputerUseAgent(post_act_delay_s=0.0)
        called = False

        async def _should_not_run(*_a: Any, **_kw: Any) -> dict[str, Any]:
            nonlocal called
            called = True
            return {}

        res = await agent.run_task("Open Notepad", max_steps=5, observe_fn=_should_not_run)
        assert res["ok"] is False
        assert res["status"] == "aborted"
        assert res["step_count"] == 0
        assert called is False

        reg = ToolRegistry()
        register_computer_use_tools(reg, agent)
        assert reg.get("desktop_agent_run") is not None
    finally:
        reset_gui_abort()


# ---------------------------------------------------------------------------
# 3. MCP 12-Server Categorized App Store Catalog
# ---------------------------------------------------------------------------


def test_mcp_app_store_12_presets_and_categories(tmp_path: Any) -> None:
    assert len(MCP_PRESET_CATALOG) == 12
    ids = {p["id"] for p in MCP_PRESET_CATALOG}
    expected_ids = {
        "github", "playwright", "filesystem", "brave_search", "fetch", "memory",
        "postgres", "sqlite", "linear", "notion", "slack", "docker",
    }
    assert ids == expected_ids

    valid_categories = {"Dev", "Browser", "Data", "Productivity"}
    for item in MCP_PRESET_CATALOG:
        assert item["category"] in valid_categories
        assert isinstance(item["name"], str) and item["name"]
        assert isinstance(item["description"], str) and item["description"]
        assert isinstance(item["command"], str) and item["command"]
        assert isinstance(item["args"], list)
        assert isinstance(item["env_keys"], list)
        assert isinstance(item["popular"], bool)

    # Install works with both canonical id and hyphen alias ("brave-search")
    mgr = MCPClientManager([], servers_json_path=tmp_path / "mcp_servers.json")
    installed = mgr.install_preset("brave-search")
    assert installed["name"] == "brave_search"
    assert mgr.remove_server("brave_search") is True


# ---------------------------------------------------------------------------
# 4. Voice v6: Curated Presets, Graceful Local Whisper Fallback & Voice Macros
# ---------------------------------------------------------------------------


def test_voice_v6_presets_local_whisper_fallback_and_macros(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(VOICE_PRESETS.keys()) == {"aria", "jenny", "guy", "sonia", "ryan", "steffan"}
    for key, preset in VOICE_PRESETS.items():
        assert preset["voice"].endswith("Neural")
        assert isinstance(preset["rate"], int)
        assert isinstance(preset["pitch"], int)
        assert preset["label"]
        assert preset["style"]
        resolved = get_voice_style(key)
        assert resolved["edge_voice"] == preset["voice"]

    # Voice macros match crisp hands-free commands + wake-word variants
    assert match_voice_macro("snip screen")["macro"] == "snip_screen"  # type: ignore[index]
    assert match_voice_macro("Hey Kiri, open workbench.")["macro"] == "open_workbench"  # type: ignore[index]
    assert match_voice_macro("new chat")["macro"] == "new_chat"  # type: ignore[index]
    assert match_voice_macro("Kiri stop talking")["macro"] == "stop_speaking"  # type: ignore[index]
    assert match_voice_macro("cancel")["macro"] == "cancel_turn"  # type: ignore[index]
    # Normal conversational sentences do NOT false-trigger macros
    assert match_voice_macro("Can you explain how to open workbench in VS Code?") is None
    assert match_voice_macro("please cancel my calendar invite tomorrow") is None

    # Local faster-whisper returns None gracefully when package is missing or wav is empty
    assert transcribe_local_whisper(b"") is None
    import builtins

    real_import = builtins.__import__

    def _no_whisper(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "faster_whisper":
            raise ImportError("faster_whisper not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_whisper)
    assert transcribe_local_whisper(b"RIFF....WAVE") is None

    ve = VoiceEngine()
    ve.set_stt_config(stt_backend="local", whisper_model_size="small")
    assert ve._stt_backend == "local"
    assert ve._whisper_model_size == "small"
