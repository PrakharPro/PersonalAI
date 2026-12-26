from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainConfig,
    BrainContext,
    HybridBrain,
    HybridContextCache,
)
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder
from core.tools.registry import ToolContext, ToolRegistry


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _make_brain(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    *,
    cfg: BrainConfig | None = None,
    monotonic_clock: Any = time.monotonic,
) -> HybridBrain:
    env_key = "TEST_HYBRID_CACHE_API_KEY"
    monkeypatch.setenv(env_key, "sk-test-hybrid-cache-key")
    eff_cfg = cfg or BrainConfig(
        primary_provider="deepseek",
        api_key_env=env_key,
        local_fallback_policy="never",
        deepseek_retry_429_attempts=0,
    )
    return HybridBrain(
        eff_cfg,
        transport=httpx.MockTransport(handler),
        monotonic_clock=monotonic_clock,
    )


def test_hybrid_context_cache_exact_match_normalization_and_immutability() -> None:
    clock = _FakeClock(10.0)
    cache = HybridContextCache(max_entries=8, ttl_s=120.0, similarity_threshold=0.85, monotonic_clock=clock)

    chunks = [
        {"file_path": "core/brain.py", "symbol": "HybridBrain", "start_line": 1, "end_line": 20, "meta": {"tags": ["rag"]}}
    ]
    assert cache.put("  How Does HybridBrain Work?  ", chunks, scope="workspace", workspace_path="/repo", top_k=5) is True

    clock.advance(5.0)
    res = cache.lookup("how does hybridbrain work?", scope="workspace", workspace_path="/repo", top_k=5)
    assert res.hit is True
    assert res.hit_type == "exact"
    assert res.similarity == 1.0
    assert res.age_s == pytest.approx(5.0)
    assert res.chunks[0]["symbol"] == "HybridBrain"

    # Mutating returned chunk must not corrupt cached entry
    res.chunks[0]["symbol"] = "CORRUPTED"
    res.chunks[0]["meta"]["tags"].append("mutated")

    res2 = cache.get("HOW   DOES\nHYBRIDBRAIN WORK?", scope="workspace", workspace_path="/repo", top_k=5)
    assert res2 is not None
    assert res2[0]["symbol"] == "HybridBrain"
    assert res2[0]["meta"]["tags"] == ["rag"]

    stats = cache.get_stats()
    assert stats["exact_hits"] == 2
    assert stats["semantic_hits"] == 0
    assert stats["misses"] == 0
    assert stats["hit_rate"] == 1.0
    assert stats["puts"] == 1


def test_hybrid_context_cache_lru_eviction_order() -> None:
    clock = _FakeClock(0.0)
    cache = HybridContextCache(max_entries=3, ttl_s=300.0, similarity_threshold=0.99, monotonic_clock=clock)

    cache.put("query alpha", [{"symbol": "alpha"}], scope="workspace")
    clock.advance(1.0)
    cache.put("query beta", [{"symbol": "beta"}], scope="workspace")
    clock.advance(1.0)
    cache.put("query gamma", [{"symbol": "gamma"}], scope="workspace")
    clock.advance(1.0)

    # Touch alpha so beta becomes least recently used
    hit_alpha = cache.lookup("query alpha", scope="workspace", allow_semantic=False)
    assert hit_alpha.hit is True

    clock.advance(1.0)
    cache.put("query delta", [{"symbol": "delta"}], scope="workspace")

    assert cache.size == 3
    assert cache.lookup("query beta", scope="workspace", allow_semantic=False).hit is False
    assert cache.lookup("query alpha", scope="workspace", allow_semantic=False).hit is True
    assert cache.lookup("query gamma", scope="workspace", allow_semantic=False).hit is True
    assert cache.lookup("query delta", scope="workspace", allow_semantic=False).hit is True

    stats = cache.get_stats()
    assert stats["evictions_lru"] == 1


def test_hybrid_context_cache_semantic_similarity_recall_and_threshold() -> None:
    clock = _FakeClock(0.0)
    cache = HybridContextCache(max_entries=16, ttl_s=300.0, similarity_threshold=0.85, monotonic_clock=clock)

    # Explicit unnormalized vectors verify cosine similarity math and best-match selection
    assert HybridContextCache.cosine_similarity([2.0, 0.0], [5.0, 0.0]) == pytest.approx(1.0)
    assert HybridContextCache.cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert HybridContextCache.cosine_similarity([], []) == 0.0
    assert HybridContextCache.cosine_similarity([1.0, float("nan")], [1.0, 0.0]) == 0.0

    cache.put("vec topic a", [{"symbol": "A"}], scope="docs", embedding=[3.0, 0.0, 0.0])
    cache.put("vec topic b", [{"symbol": "B"}], scope="docs", embedding=[2.0, 0.5, 0.0])

    # Near vector closer to B than A
    res_b = cache.lookup("vec query near b", scope="docs", embedding=[0.95, 0.28, 0.0])
    assert res_b.hit is True
    assert res_b.hit_type == "semantic"
    assert res_b.chunks[0]["symbol"] == "B"
    assert res_b.matched_query == "vec topic b"
    assert res_b.similarity >= 0.85

    # Orthogonal vector misses
    res_miss = cache.lookup("vec unrelated", scope="docs", embedding=[0.0, 0.0, 1.0])
    assert res_miss.hit is False
    assert res_miss.hit_type == "miss"

    # Built-in fallback hash embedder near-match vs unrelated/different-file separation
    cache_hash = HybridContextCache(max_entries=16, ttl_s=300.0, similarity_threshold=0.85, monotonic_clock=clock)
    cache_hash.put(
        "how does HybridBrain handle tool approvals",
        [{"file_path": "core/brain.py", "symbol": "_run_tool_loop"}],
        scope="workspace",
    )
    near_hit = cache_hash.lookup("how does HybridBrain handle tool approval", scope="workspace")
    assert near_hit.hit is True
    assert near_hit.hit_type == "semantic"
    assert near_hit.similarity >= 0.85
    assert near_hit.chunks[0]["symbol"] == "_run_tool_loop"

    unrelated_miss = cache_hash.lookup("configure ollama timeout settings", scope="workspace")
    assert unrelated_miss.hit is False

    # Different file name should stay below threshold
    cache_hash.put("Read core/brain.py", [{"file_path": "core/brain.py"}], scope="workspace")
    diff_file_miss = cache_hash.lookup("Read core/memory.py", scope="workspace")
    assert diff_file_miss.hit is False

    # Embedder-space mismatch guard: HashingEmbedder entry must not match a different embedder signature
    class _OtherEmbedder:
        name = "other_space"

        def embed(self, _text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

    h_emb = HashingEmbedder(dim=256)
    cache_sig = HybridContextCache(max_entries=8, ttl_s=300.0, similarity_threshold=0.5, monotonic_clock=clock)
    cache_sig.put("alpha query", [{"symbol": "alpha"}], scope="workspace", embedder=h_emb)
    mismatch = cache_sig.lookup("alpha query variation", scope="workspace", embedder=_OtherEmbedder())
    assert mismatch.hit is False


def test_hybrid_context_cache_partition_isolation_and_top_k_slicing(tmp_path: Path) -> None:
    ws_a = tmp_path / "repo_a"
    ws_b = tmp_path / "repo_b"
    ws_a.mkdir()
    ws_b.mkdir()
    cache = HybridContextCache(max_entries=16, ttl_s=300.0, similarity_threshold=0.85)
    chunks = [{"file_path": f"f{i}.py", "symbol": f"fn_{i}"} for i in range(4)]

    cache.put("shared query", chunks, scope="workspace", workspace_path=ws_a, top_k=5, index_version=1)

    # Scope isolation
    assert cache.lookup("shared query", scope="docs", workspace_path=ws_a, top_k=5, index_version=1).hit is False
    # Workspace isolation
    assert cache.lookup("shared query", scope="workspace", workspace_path=ws_b, top_k=5, index_version=1).hit is False
    # Index version isolation
    assert cache.lookup("shared query", scope="workspace", workspace_path=ws_a, top_k=5, index_version=2).hit is False

    # Smaller top_k is served by slicing cached result; larger top_k misses
    sub_res = cache.lookup("shared query", scope="workspace", workspace_path=ws_a, top_k=2, index_version=1)
    assert sub_res.hit is True
    assert len(sub_res.chunks) == 2
    assert cache.lookup("shared query", scope="workspace", workspace_path=ws_a, top_k=8, index_version=1).hit is False

    # Single-hit corpus stored with top_k=5 satisfies lookup top_k=5
    cache.put("single hit query", [{"symbol": "only_one"}], scope="workspace", workspace_path=ws_a, top_k=5, index_version=1)
    single_res = cache.lookup("single hit query", scope="workspace", workspace_path=ws_a, top_k=5, index_version=1)
    assert single_res.hit is True
    assert len(single_res.chunks) == 1

    # Filtered invalidation only drops matching partition
    dropped = cache.invalidate(scope="workspace", workspace_path=ws_a, index_version=1)
    assert dropped == 2
    assert cache.size == 0


def test_hybrid_context_cache_ttl_eviction_deterministic() -> None:
    clock = _FakeClock(50.0)
    cache = HybridContextCache(max_entries=16, ttl_s=10.0, similarity_threshold=0.85, monotonic_clock=clock)

    cache.put("how does HybridBrain handle tool approvals", [{"symbol": "approval"}], scope="workspace")
    cache.put("second entry", [{"symbol": "second"}], scope="workspace", ttl_s=25.0)
    # Zero TTL entry must never be cached
    assert cache.put("ephemeral zero ttl", [{"symbol": "zero"}], scope="workspace", ttl_s=0.0) is False

    clock.advance(9.9)
    assert cache.lookup("how does HybridBrain handle tool approvals", scope="workspace").hit is True
    assert cache.lookup("how does HybridBrain handle tool approval", scope="workspace").hit is True

    # Exact expiry boundary evicts first entry while longer-TTL entry survives
    clock.advance(0.1)
    assert cache.lookup("how does HybridBrain handle tool approvals", scope="workspace").hit is False
    assert cache.lookup("how does HybridBrain handle tool approval", scope="workspace").hit is False
    assert cache.lookup("second entry", scope="workspace").hit is True
    assert cache.get_stats()["evictions_ttl"] == 1

    clock.advance(15.0)
    assert cache.evict_expired() == 1
    assert cache.size == 0
    assert cache.get_stats()["evictions_ttl"] == 2


@pytest.mark.asyncio
async def test_brain_retrieve_context_and_respond_with_tools_latency_and_semantic_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock(1000.0)
    seen_payloads: list[dict[str, Any]] = []
    rag_traces: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Done."}}]},
        )

    class _SlowIndexer:
        def __init__(self) -> None:
            self.calls = 0
            self._vec_cache_version = 1
            self.embedder = HashingEmbedder(dim=256)

        def search(
            self,
            query: str,
            *,
            scope: str = "all",
            workspace_path: str | None = None,
            top_k: int = 5,
        ) -> list[dict[str, Any]]:
            del query, scope, workspace_path, top_k
            self.calls += 1
            time.sleep(0.06)
            return [
                {
                    "file_path": str(tmp_path / "approvals.py"),
                    "symbol": "handle_tool_approval",
                    "start_line": 10,
                    "end_line": 25,
                    "content": "def handle_tool_approval():\n    return 'approved'",
                    "score": 0.92,
                }
            ]

    cfg = BrainConfig(
        primary_provider="deepseek",
        api_key_env="TEST_HYBRID_CACHE_API_KEY",
        local_fallback_policy="never",
        deepseek_retry_429_attempts=0,
        rag_cache_enabled=True,
        rag_cache_ttl_s=60.0,
        rag_cache_similarity_threshold=0.85,
    )
    brain = _make_brain(monkeypatch, _handler, cfg=cfg, monotonic_clock=clock)
    idxr = _SlowIndexer()
    reg = ToolRegistry()
    tctx = ToolContext(brain=brain, registry=reg, state=SimpleNamespace(indexer=idxr))
    try:
        # Turn 1: Cold miss calls slow indexer
        t0 = time.perf_counter()
        await brain.respond_with_tools(
            "how does HybridBrain handle tool approvals",
            context=BrainContext(surface="chat_window", workspace_path=str(tmp_path), context_refs=("@codebase",)),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=rag_traces.append,
        )
        cold_dt = time.perf_counter() - t0
        assert idxr.calls == 1
        assert cold_dt >= 0.05
        assert brain.stats["rag_cache_misses"] == 1
        c1 = [e for e in rag_traces if e["stage"] == "chunks_fetched"][-1]
        assert c1["cache_hit"] is False
        assert c1["cache_mode"] == "miss"

        # Turn 2: Exact repeated query hits cache with measurable latency reduction
        t1 = time.perf_counter()
        await brain.respond_with_tools(
            "  How Does HybridBrain   Handle Tool Approvals  ",
            context=BrainContext(surface="chat_window", workspace_path=str(tmp_path), context_refs=("@codebase",)),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=rag_traces.append,
        )
        warm_dt = time.perf_counter() - t1
        assert idxr.calls == 1
        assert warm_dt < cold_dt * 0.5
        assert brain.stats["rag_cache_exact_hits"] == 1
        c2 = [e for e in rag_traces if e["stage"] == "chunks_fetched"][-1]
        assert c2["cache_hit"] is True
        assert c2["cache_mode"] == "exact"
        assert "handle_tool_approval" in seen_payloads[-1]["messages"][-1]["content"]

        # Turn 3: Semantic near-match hits cache without invoking indexer.search
        await brain.respond_with_tools(
            "how does HybridBrain handle tool approval",
            context=BrainContext(surface="chat_window", workspace_path=str(tmp_path), context_refs=("@codebase",)),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=rag_traces.append,
        )
        assert idxr.calls == 1
        assert brain.stats["rag_cache_semantic_hits"] == 1
        c3 = [e for e in rag_traces if e["stage"] == "chunks_fetched"][-1]
        assert c3["cache_hit"] is True
        assert c3["cache_mode"] == "semantic"
        assert "handle_tool_approval" in seen_payloads[-1]["messages"][-1]["content"]

        # Turn 4: Advance clock past TTL -> entry expires and indexer.search runs again
        clock.advance(60.0)
        await brain.respond_with_tools(
            "how does HybridBrain handle tool approvals",
            context=BrainContext(surface="chat_window", workspace_path=str(tmp_path), context_refs=("@codebase",)),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=rag_traces.append,
        )
        assert idxr.calls == 2
        assert brain.stats["rag_cache_misses"] == 2
        c4 = [e for e in rag_traces if e["stage"] == "chunks_fetched"][-1]
        assert c4["cache_hit"] is False
        assert c4["cache_mode"] == "miss"
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_brain_hybrid_cache_real_knowledge_indexer_invalidation_and_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed = BrainConfig.from_mapping(
        {
            "rag_cache_enabled": True,
            "rag_cache_max_entries": 64,
            "rag_cache_ttl_s": 90.0,
            "rag_cache_similarity_threshold": 0.88,
        }
    )
    assert parsed.rag_cache_enabled is True
    assert parsed.rag_cache_max_entries == 64
    assert parsed.rag_cache_ttl_s == pytest.approx(90.0)
    assert parsed.rag_cache_similarity_threshold == pytest.approx(0.88)

    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "service.py"
    doc.write_text("def handle_tool_approval():\n    return 'v1_alpha'\n", encoding="utf-8")

    idx = KnowledgeIndexer(tmp_path / "idx.db", embedder=HashingEmbedder(dim=256))
    idx.initialize()
    idx.index_file(doc, kind="workspace", root_path=ws)

    brain = _make_brain(monkeypatch, lambda _req: httpx.Response(200, json={}))
    try:
        hits1, r1 = await brain.retrieve_context(
            "how does handle_tool_approval return status",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r1.hit is False
        assert hits1 and "v1_alpha" in hits1[0]["content"]

        # Exact cache hit
        hits2, r2 = await brain.retrieve_context(
            "how does handle_tool_approval return status",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r2.hit is True and r2.hit_type == "exact"
        assert "v1_alpha" in hits2[0]["content"]

        # Semantic cache hit
        hits3, r3 = await brain.retrieve_context(
            "how does handle_tool_approval return statuses",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r3.hit is True and r3.hit_type == "semantic"
        assert "v1_alpha" in hits3[0]["content"]

        # Re-index modified file -> _vec_cache_version increments -> stale cache bypassed
        doc.write_text("def handle_tool_approval():\n    return 'v2_beta'\n", encoding="utf-8")
        new_ns = doc.stat().st_mtime_ns + 1_000_000_000
        os.utime(doc, ns=(new_ns, new_ns))
        idx.index_file(doc, kind="workspace", root_path=ws)

        hits4, r4 = await brain.retrieve_context(
            "how does handle_tool_approval return status",
            indexer=idx,
            scope="workspace",
            workspace_path=str(ws),
            top_k=5,
        )
        assert r4.hit is False
        assert hits4 and "v2_beta" in hits4[0]["content"]

        # Explicit invalidation clears cached entries
        assert brain.invalidate_context_cache(workspace_path=str(ws)) >= 1
        assert brain.context_cache.size == 0

        # Disabled cache bypasses lookups and stores
        disabled_cfg = BrainConfig(
            primary_provider="deepseek",
            api_key_env="TEST_HYBRID_CACHE_API_KEY",
            rag_cache_enabled=False,
        )
        brain_off = _make_brain(monkeypatch, lambda _req: httpx.Response(200, json={}), cfg=disabled_cfg)
        try:
            _, ro1 = await brain_off.retrieve_context("handle_tool_approval", indexer=idx, scope="workspace", workspace_path=str(ws))
            _, ro2 = await brain_off.retrieve_context("handle_tool_approval", indexer=idx, scope="workspace", workspace_path=str(ws))
            assert ro1.hit is False and ro2.hit is False
            assert brain_off.context_cache.size == 0
        finally:
            await brain_off.close()

        # STATIC_SYSTEM_PROMPT prefix cache singleton preserved
        orig_digest = hashlib.sha256(STATIC_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        m1 = brain.build_messages("ping", context=BrainContext())
        assert m1[0]["content"] is STATIC_SYSTEM_PROMPT
        assert hashlib.sha256(m1[0]["content"].encode("utf-8")).hexdigest() == orig_digest
    finally:
        await brain.close()
        idx.close()
