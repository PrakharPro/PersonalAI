from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainConfig,
    BrainContext,
    HybridBrain,
    extract_warmup_intents,
)
from core.bus import EventBus
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.registry import ToolContext, ToolRegistry
from core.user_twin import UserTwinEngine
from core.web_server import WorkbenchContext, WorkbenchServer, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMAND_CENTER_TSX = REPO_ROOT / "web" / "src" / "views" / "CommandCenterView.tsx"
HELPERS_START = "// --- PURE WARMUP STATUS HELPERS START ---"
HELPERS_END = "// --- PURE WARMUP STATUS HELPERS END ---"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_brain(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any | None = None,
    *,
    cfg: BrainConfig | None = None,
    monotonic_clock: Any = time.monotonic,
) -> HybridBrain:
    env_key = "TEST_WARMUP_CACHE_API_KEY"
    monkeypatch.setenv(env_key, "sk-test-warmup-cache-key")
    eff_cfg = cfg or BrainConfig(
        primary_provider="deepseek",
        api_key_env=env_key,
        local_fallback_policy="never",
        deepseek_retry_429_attempts=0,
        rag_cache_enabled=True,
        rag_cache_warmup_enabled=True,
        rag_cache_warmup_max_intents=8,
    )
    eff_handler = handler or (
        lambda _req: httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Warm reply."}}]},
        )
    )
    return HybridBrain(
        eff_cfg,
        transport=httpx.MockTransport(eff_handler),
        monotonic_clock=monotonic_clock,
    )


def _extract_pure_warmup_helpers(path: Path) -> str:
    src = path.read_text(encoding="utf-8")
    start_idx = src.index(HELPERS_START)
    end_idx = src.index(HELPERS_END)
    assert start_idx < end_idx, f"Invalid helper markers in {path.name}"
    return src[start_idx + len(HELPERS_START) : end_idx].strip()


def test_extract_warmup_intents_ranking_dedup_and_caps() -> None:
    twin_status = {
        "rules": [
            {
                "text": "Prefer concise pytest unit tests without boilerplate",
                "domain": "coding",
                "weight": 0.70,
                "confirmations": 1,
                "pinned": False,
            },
            {
                "text": "Always preserve STATIC_SYSTEM_PROMPT prefix cache\n\t",
                "domain": "architecture",
                "weight": 0.90,
                "confirmations": 4,
                "pinned": True,
            },
            "x",  # too short, filtered
            "prefer concise pytest unit tests without boilerplate",  # duplicate
        ]
    }
    episodic = [
        {
            "diary_date": "2026-12-26",
            "entry_text": "Refactored HybridContextCache semantic threshold tuning",
            "highlights": [
                "HybridContextCache semantic threshold tuning",
                "CommandCenterView warmup chip status polling",
            ],
            "unresolved_tension": 0.5,
        },
        {
            "topic": "rag warmup",
            "context_summary": "Verify CommandCenterView shows Memory ready",
            "priority": 8,
            "source_type": "user_chat",
        },
        "  HybridContextCache   semantic threshold tuning  ",  # duplicate after normalization
        "Inspect core/web_server.py route registration",
    ]

    intents = extract_warmup_intents(twin_status, episodic, max_intents=4)
    assert len(intents) == 4
    # Pinned rule ranks first
    assert intents[0].source == "user_twin"
    assert "STATIC_SYSTEM_PROMPT" in intents[0].query
    assert "\n" not in intents[0].query and "\t" not in intents[0].query
    # Deduplicated queries (case/whitespace insensitive)
    normalized = [" ".join(it.query.lower().split()) for it in intents]
    assert len(normalized) == len(set(normalized))

    # Zero cap returns empty list
    assert extract_warmup_intents(twin_status, episodic, max_intents=0) == []


@pytest.mark.asyncio
async def test_prefetch_warmup_populates_semantic_cache_and_hit_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock(500.0)
    brain = _make_brain(monkeypatch, monotonic_clock=clock)
    bus = EventBus()
    bus_events: list[str] = []
    bus.subscribe("brain.warmup.*", lambda ev: bus_events.append(ev.topic))

    try:
        initial = brain.get_warmup_status()
        assert initial["ready"] is False
        assert initial["status"] == "idle"
        assert initial["cached_count"] == 0

        rules = [
            {"text": "how does HybridBrain handle tool approvals", "pinned": True, "weight": 1.0},
            {"text": "configure semantic RAG cache TTL eviction", "weight": 0.8},
        ]
        episodic = [
            {"summary": "CommandCenterView displays live Self-RAG citations", "importance": 7},
        ]
        status = await brain.prefetch_warmup(rules, episodic, bus=bus)

        assert status["ok"] is True
        assert status["ready"] is True
        assert status["warming"] is False
        assert status["status"] == "ready"
        assert status["cached_count"] == 3
        assert status["populated_count"] == 3
        assert status["total_intents"] == 3
        assert status["processed_intents"] == 3
        assert status["failed_count"] == 0
        # Warmup must NOT pollute cache hit/miss counters
        assert status["hits"] == 0
        assert status["misses"] == 0
        assert status["hit_rate"] == 0.0

        # Exact hit
        r_exact = brain.context_cache.lookup(
            "  HOW DOES HYBRIDBRAIN HANDLE TOOL APPROVALS  ",
            scope="workspace",
        )
        assert r_exact.hit is True and r_exact.hit_type == "exact"

        # Semantic near-match hit
        r_sem = brain.context_cache.lookup(
            "how does HybridBrain handle tool approval",
            scope="workspace",
        )
        assert r_sem.hit is True and r_sem.hit_type == "semantic"

        # Unrelated miss
        r_miss = brain.context_cache.lookup(
            "unrelated quantum thermodynamics derivation",
            scope="workspace",
        )
        assert r_miss.hit is False and r_miss.hit_type == "miss"

        after = brain.get_warmup_status()
        assert after["exact_hits"] == 1
        assert after["semantic_hits"] == 1
        assert after["misses"] == 1
        assert after["hits"] == 2
        assert after["hit_rate"] == pytest.approx(round(2 / 3, 4))
    finally:
        await brain.close()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_prefetch_warmup_with_knowledge_indexer_avoids_cold_start_and_preserves_static_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "approvals.py").write_text(
        "def handle_tool_approval(tool_name: str) -> str:\n    return f'approved:{tool_name}'\n",
        encoding="utf-8",
    )

    embedder = HashingEmbedder(dim=256)
    idx = KnowledgeIndexer(tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")

    search_calls = 0
    orig_search = idx.search

    def _counting_search(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal search_calls
        search_calls += 1
        return orig_search(*args, **kwargs)

    monkeypatch.setattr(idx, "search", _counting_search)

    seen_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Answered."}}]},
        )

    brain = _make_brain(monkeypatch, handler=_handler)
    reg = ToolRegistry()
    tctx = ToolContext(brain=brain, registry=reg, state=SimpleNamespace(indexer=idx))
    try:
        warmup = await brain.prefetch_warmup(
            [{"text": "how does HybridBrain handle tool approvals", "pinned": True}],
            [],
            indexer=idx,
            workspace_path=str(ws),
        )
        assert warmup["ready"] is True
        assert warmup["cached_count"] == 1
        assert search_calls == 1

        # Exact retrieve_context hits prefetched cache with zero new indexer.search calls
        hits_exact, r_exact = await brain.retrieve_context(
            "how does HybridBrain handle tool approvals",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r_exact.hit is True and r_exact.hit_type == "exact"
        assert hits_exact and "handle_tool_approval" in hits_exact[0]["content"]
        assert search_calls == 1

        # Semantic near-match retrieve_context also hits cache
        hits_sem, r_sem = await brain.retrieve_context(
            "how does HybridBrain handle tool approval",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r_sem.hit is True and r_sem.hit_type == "semantic"
        assert hits_sem and "handle_tool_approval" in hits_sem[0]["content"]
        assert search_calls == 1

        # First-turn respond_with_tools with @codebase serves from warmed cache
        await brain.respond_with_tools(
            "how does HybridBrain handle tool approvals",
            context=BrainContext(
                surface="chat_window",
                workspace_path=str(ws),
                context_refs=("@codebase",),
            ),
            registry=reg,
            tool_ctx=tctx,
        )
        assert search_calls == 1
        assert brain.stats["rag_cache_exact_hits"] == 2
        assert brain.stats["rag_cache_semantic_hits"] == 1
        assert brain.stats["rag_cache_misses"] == 0
        assert brain.get_warmup_status()["hit_rate"] == 1.0
        assert "handle_tool_approval" in seen_payloads[-1]["messages"][-1]["content"]

        # STATIC_SYSTEM_PROMPT prefix cache singleton preserved byte-identically
        expected_sha = hashlib.sha256(STATIC_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        msgs = brain.build_messages("hello", context=BrainContext())
        assert msgs[0]["content"] is STATIC_SYSTEM_PROMPT
        assert hashlib.sha256(msgs[0]["content"].encode("utf-8")).hexdigest() == expected_sha
    finally:
        await brain.close()
        idx.close()


@pytest.mark.asyncio
async def test_prefetch_warmup_disabled_empty_partial_failure_and_skip_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Disabled via rag_cache_warmup_enabled=False
    cfg_no_warmup = BrainConfig(
        primary_provider="deepseek",
        api_key_env="TEST_WARMUP_CACHE_API_KEY",
        rag_cache_enabled=True,
        rag_cache_warmup_enabled=False,
    )
    brain_off = _make_brain(monkeypatch, cfg=cfg_no_warmup)
    try:
        st = await brain_off.prefetch_warmup(["alpha intent"], [])
        assert st["status"] == "disabled"
        assert st["ready"] is False
        assert st["enabled"] is False
        assert st["cached_count"] == 0
    finally:
        await brain_off.close()

    # Disabled via rag_cache_enabled=False
    cfg_no_cache = BrainConfig(
        primary_provider="deepseek",
        api_key_env="TEST_WARMUP_CACHE_API_KEY",
        rag_cache_enabled=False,
        rag_cache_warmup_enabled=True,
    )
    brain_no_cache = _make_brain(monkeypatch, cfg=cfg_no_cache)
    try:
        st2 = await brain_no_cache.prefetch_warmup(["alpha intent"], [])
        assert st2["status"] == "disabled"
        assert st2["ready"] is False
        assert st2["cached_count"] == 0
    finally:
        await brain_no_cache.close()

    # Empty inputs transition cleanly to ready
    brain = _make_brain(monkeypatch)
    try:
        st_empty = await brain.prefetch_warmup([], [])
        assert st_empty["status"] == "ready"
        assert st_empty["ready"] is True
        assert st_empty["cached_count"] == 0

        # Partial failure does not abort remaining intents
        class _FlakyIndexer:
            _vec_cache_version = 1
            embedder = HashingEmbedder(dim=256)

            def search(self, query: str, **_kwargs: Any) -> list[dict[str, Any]]:
                if "broken" in query.lower():
                    raise RuntimeError("boom secret sk-shouldNotLeak12345")
                return [{"file_path": "ok.py", "content": f"ok:{query}", "start_line": 1, "end_line": 2}]

        st_partial = await brain.prefetch_warmup(
            ["broken query crashes", "healthy query succeeds"],
            [],
            indexer=_FlakyIndexer(),
        )
        assert st_partial["ready"] is True
        assert st_partial["failed_count"] == 1
        assert st_partial["populated_count"] == 1
        assert st_partial["cached_count"] == 1
        assert "sk-shouldNotLeak12345" not in st_partial["last_error"]

        # Second non-forced warmup skips already-cached healthy intent without increasing misses
        st_skip = await brain.prefetch_warmup(
            ["healthy query succeeds"],
            [],
            indexer=_FlakyIndexer(),
            force=False,
        )
        assert st_skip["ready"] is True
        assert st_skip["skipped_count"] == 1
        assert st_skip["populated_count"] == 0
        assert st_skip["misses"] == 0
    finally:
        await brain.close()


def test_web_server_brain_warmup_status_and_trigger_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brain = _make_brain(monkeypatch)
    twin = UserTwinEngine(state_path=tmp_path / "twin.json", state=CompanionState())
    twin.upsert_rule("Keep HybridContextCache warmup deterministic", domain="coding", pinned=True)

    embedder = HashingEmbedder(dim=256)
    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=embedder)
    mem.initialize()
    mem.upsert_episodic_diary(
        diary_date="2026-12-26",
        entry_text="Warmed semantic RAG cache on startup",
        highlights=["CommandCenterView warmup chip status"],
    )

    try:
        app = build_workbench_app(
            WorkbenchContext(
                bus=EventBus(),
                state=CompanionState(),
                memory=mem,
                brain=brain,
                user_twin=twin,
                repo_root=tmp_path,
            )
        )
        client = TestClient(app)

        # Both /brain/warmup-status and /api/brain/warmup-status start unready with 0 cached
        for path in ("/brain/warmup-status", "/api/brain/warmup-status"):
            r0 = client.get(path)
            assert r0.status_code == 200
            d0 = r0.json()
            assert d0["ok"] is True
            assert d0["ready"] is False
            assert d0["cached_count"] == 0

        # Trigger synchronous warmup via REST
        r_trig = client.post("/api/brain/warmup?wait=1", json={"force": False})
        assert r_trig.status_code == 200
        dt = r_trig.json()
        assert dt["ok"] is True
        assert dt["ready"] is True
        assert dt["status"] == "ready"
        assert dt["cached_count"] >= 2

        # Both endpoints now report ready and matching cached_count
        for path in ("/brain/warmup-status", "/api/brain/warmup-status"):
            r1 = client.get(path)
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["ready"] is True
            assert d1["cached_count"] == dt["cached_count"]

        # Graceful fallback when brain is missing
        app_no_brain = build_workbench_app(WorkbenchContext(bus=EventBus(), state=CompanionState(), repo_root=tmp_path))
        c_nb = TestClient(app_no_brain)
        r_nb = c_nb.get("/brain/warmup-status")
        assert r_nb.status_code == 200
        assert r_nb.json()["ready"] is False
        assert r_nb.json()["cached_count"] == 0
        assert c_nb.post("/api/brain/warmup").status_code == 503
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_workbench_server_startup_triggers_one_shot_warmup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "feature.py").write_text(
        "def semantic_warmup_startup_probe():\n    return 'prefetched'\n",
        encoding="utf-8",
    )

    embedder = HashingEmbedder(dim=256)
    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=embedder)
    mem.initialize()
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")

    twin = UserTwinEngine(state_path=tmp_path / "twin.json", state=CompanionState())
    twin.upsert_rule("semantic_warmup_startup_probe", domain="coding", pinned=True)

    brain = _make_brain(monkeypatch)
    state = CompanionState()
    state.active_workspace_path = str(ws)  # type: ignore[attr-defined]
    port = _find_free_port()
    server = WorkbenchServer(
        WorkbenchContext(
            bus=EventBus(),
            state=state,
            memory=mem,
            brain=brain,
            indexer=idx,
            user_twin=twin,
            repo_root=ws,
        ),
        host="127.0.0.1",
        port=port,
    )
    try:
        await server.start()
        ready_data: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            for _ in range(40):
                resp = await client.get(f"http://127.0.0.1:{port}/brain/warmup-status")
                assert resp.status_code == 200
                ready_data = resp.json()
                if ready_data.get("ready"):
                    break
                await asyncio.sleep(0.05)

        assert ready_data.get("ready") is True
        assert ready_data.get("status") == "ready"
        assert ready_data.get("cached_count", 0) >= 1
    finally:
        await server.stop()
        assert server._warmup_task is None
        await brain.close()
        idx.close()
        mem.close()


def test_command_center_warmup_status_chip_helpers_and_ui(tmp_path: Path) -> None:
    helper_mod = tmp_path / "warmup_helpers.ts"
    helper_mod.write_text(_extract_pure_warmup_helpers(COMMAND_CENTER_TSX), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  WARMUP_MAX_POLL_ATTEMPTS,
  normalizeBrainWarmupStatus,
  getWarmupChipPresentation,
}} from {json.dumps(helper_mod.as_uri())};

// Initial null state shows warming and polls
const pNull = getWarmupChipPresentation(null, 0);
assert.equal(pNull.label, "Warming memory...");
assert.equal(pNull.shouldPoll, true);
assert.equal(pNull.tone, "warming");

// Explicit warming state polls while below attempt ceiling
const warming = normalizeBrainWarmupStatus({{
  status: "warming",
  ready: false,
  warming: true,
  enabled: true,
  cached_count: 1,
  total_intents: 4,
  processed_intents: 2,
}});
const pWarm = getWarmupChipPresentation(warming, 3);
assert.equal(pWarm.label, "Warming memory...");
assert.equal(pWarm.shouldPoll, true);
assert.match(pWarm.title, /2\\/4/);

// Polling stops at ceiling (zero runaway polling)
const pMax = getWarmupChipPresentation(warming, WARMUP_MAX_POLL_ATTEMPTS);
assert.equal(pMax.shouldPoll, false);

// Ready state transitions chip and stops polling
const ready = normalizeBrainWarmupStatus({{
  status: "ready",
  ready: true,
  warming: false,
  enabled: true,
  cached_count: 5,
  hit_rate: 0.75,
  exact_hits: 2,
  semantic_hits: 1,
  misses: 1,
  duration_ms: 42,
}});
const pReady = getWarmupChipPresentation(ready, 0);
assert.equal(pReady.label, "Memory ready");
assert.equal(pReady.shouldPoll, false);
assert.equal(pReady.tone, "ready");
assert.match(pReady.title, /5 cached/);
assert.match(pReady.title, /75% hit rate/);

// Disabled and error states stop polling
const disabled = normalizeBrainWarmupStatus({{ status: "disabled", enabled: false, ready: false }});
assert.equal(getWarmupChipPresentation(disabled, 0).shouldPoll, false);

const errored = normalizeBrainWarmupStatus({{ status: "error", enabled: true, ready: false, last_error: "timeout" }});
const pErr = getWarmupChipPresentation(errored, 0);
assert.equal(pErr.shouldPoll, false);
assert.equal(pErr.tone, "error");
assert.match(pErr.title, /timeout/);

console.log(JSON.stringify({{ ok: true }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert json.loads(proc.stdout)["ok"] is True

    cc_src = COMMAND_CENTER_TSX.read_text(encoding="utf-8")
    for snippet in (
        'data-testid="brain-warmup-status-chip"',
        "/api/brain/warmup-status",
        "/api/brain/warmup",
        "Memory ready",
        "Warming memory...",
    ):
        assert snippet in cc_src, f"Missing {snippet!r} in CommandCenterView.tsx"
