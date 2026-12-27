from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.rag import token_cache_hook
from core.rag.token_cache_hook import LiveChatContextCache
from core.token_optimizer import TokenOptimizer


class _SpyIndexer:
    def __init__(self, chunks: list[dict[str, str]]) -> None:
        self._chunks = chunks
        self.calls = 0

    def search(
        self,
        query: str,
        *,
        scope: str = "workspace",
        workspace_path: str | None = None,
        top_k: int = 4,
    ) -> list[dict[str, str]]:
        _ = (query, scope, workspace_path, top_k)
        self.calls += 1
        return list(self._chunks)


def _make_brain(tmp_path, indexer: _SpyIndexer) -> HybridBrain:
    cfg = BrainConfig(rag_cache_enabled=True)
    brain = HybridBrain(cfg)
    brain._ordered_cloud_providers = lambda: ["gemini"]  # type: ignore[method-assign]
    brain._rag_indexer = indexer
    brain._token_optimizer = TokenOptimizer(state_path=tmp_path / "tok_opt.json")
    return brain


def _json_reply(bubble: str, memory_candidate: dict | None = None) -> str:
    payload = {
        "subvocal": "",
        "mood": "chill",
        "delay_seconds": 0.0,
        "bubble": bubble,
        "follow_up_mode": "none",
        "memory_candidate": memory_candidate,
    }
    return json.dumps(payload)


def test_live_chat_context_cache_lru_ttl_and_invalidation() -> None:
    cache = LiveChatContextCache(max_entries=2, default_ttl_seconds=60.0)
    k1 = cache.make_key("first query", workspace_path="/repo", thread_id="t1", mode="banter")
    k2 = cache.make_key("second query", workspace_path="/repo", thread_id="t1", mode="banter")
    k3 = cache.make_key("third query", workspace_path="/repo", thread_id="t1", mode="banter")

    cache.put(k1, ("[rag:workspace] a.py — alpha",), workspace_path="/repo", thread_id="t1", now=100.0)
    cache.put(k2, ("[rag:workspace] b.py — beta",), workspace_path="/repo", thread_id="t1", now=101.0)
    assert cache.get(k1, now=102.0) is not None  # promotes k1, k2 becomes LRU

    cache.put(k3, ("[rag:workspace] c.py — gamma",), workspace_path="/repo", thread_id="t1", now=103.0)
    assert cache.get(k2, now=104.0) is None
    assert cache.get(k1, now=105.0) is not None

    # TTL expiration
    assert cache.get(k1, now=200.0) is None

    # Invalidation bumps memory_epoch and removes entries
    cache.put(k3, ("[rag:workspace] c.py — gamma",), workspace_path="/repo", thread_id="t1", now=200.0)
    removed = cache.invalidate(workspace_path="/repo", reason="memory_write")
    assert removed == 1
    assert cache.get(k3, now=201.0) is None
    stats = cache.stats()
    assert stats["invalidations"] >= 1
    assert stats["hits"] >= 2
    assert stats["est_tokens_saved"] > 0


def test_token_optimizer_exposes_context_cache(tmp_path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "tok.json")
    key = opt.context_cache.make_key("hello world")
    opt.context_cache.put(key, ("[rag:workspace] main.py — entry point",))
    stats = opt.get_stats()
    assert "context_cache" in stats
    assert stats["context_cache"]["entries"] == 1
    assert opt.invalidate_context_cache(reason="test") == 1
    assert opt.get_stats()["context_cache"]["entries"] == 0


def test_brain_respond_hits_token_cache_and_invalidates_on_memory_write(tmp_path) -> None:
    indexer = _SpyIndexer([{"path": "core/example.py", "snippet": "def compute(): return 42"}])
    brain = _make_brain(tmp_path, indexer)
    ctx = BrainContext(workspace_path=str(tmp_path), thread_id="t_cache", context_refs=("@codebase",))

    mock_call = AsyncMock(
        side_effect=[
            ("gemini", "gemini-2.0-flash", _json_reply("first reply"), 0, 0, 10, 5, 0),
            ("gemini", "gemini-2.0-flash", _json_reply("second reply"), 0, 0, 10, 5, 0),
            (
                "gemini",
                "gemini-2.0-flash",
                _json_reply(
                    "stored memory reply",
                    memory_candidate={"category": "facts", "content": "User prefers concise replies."},
                ),
                0,
                0,
                10,
                5,
                0,
            ),
            ("gemini", "gemini-2.0-flash", _json_reply("post invalidation reply"), 0, 0, 10, 5, 0),
        ]
    )
    brain._call_cloud_full = mock_call  # type: ignore[method-assign]

    async def _run() -> None:
        r1 = await brain.respond("where is compute defined?", context=ctx)
        assert r1.bubble == "first reply"
        calls_after_first = indexer.calls
        assert calls_after_first == 1
        assert brain.stats.get("token_context_cache_misses", 0) == 1

        # Second identical call hits token_cache_hook and skips indexer.search
        r2 = await brain.respond("where is compute defined?", context=ctx)
        assert r2.bubble == "second reply"
        assert indexer.calls == calls_after_first
        assert brain.stats.get("token_context_cache_hits", 0) == 1
        assert brain.stats.get("token_context_cache_tokens_saved", 0) > 0

        # Returning a memory_candidate invalidates the cached context
        r3 = await brain.respond("where is compute defined?", context=ctx)
        assert r3.bubble == "stored memory reply"
        assert brain.stats.get("token_context_cache_invalidations", 0) >= 1

        # Next identical call misses and recomputes from indexer
        r4 = await brain.respond("where is compute defined?", context=ctx)
        assert r4.bubble == "post invalidation reply"
        assert indexer.calls > calls_after_first

    asyncio.run(_run())


def test_privacy_mode_bypasses_token_context_cache() -> None:
    brain = SimpleNamespace(stats={})
    res = token_cache_hook.get_cached_context(
        brain,
        user_text="secret prompt",
        privacy_mode=True,
        is_user_reply=True,
    )
    assert res["hit"] is False
    assert res["skipped"] is True
    assert brain.stats == {}
