"""Tests for live chat recall context cache invalidation wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.rag.live_cache_hook import invalidate_on_chat_recall


def _make_brain() -> HybridBrain:
    cfg = BrainConfig(
        rag_cache_enabled=True,
        rag_cache_max_entries=32,
        rag_cache_ttl_s=300.0,
        rag_cache_warmup_enabled=False,
    )
    return HybridBrain(cfg)


def _seed_entry(
    brain: HybridBrain,
    query: str,
    *,
    scope: str,
    workspace_path: str | None = None,
) -> None:
    brain.context_cache.put(
        query,
        [{"text": f"chunk for {query}", "path": "demo.py"}],
        scope=scope,
        workspace_path=workspace_path,
        top_k=5,
        index_version=1,
    )


def test_memory_recall_invalidates_only_memory_scope_and_records_stat() -> None:
    brain = _make_brain()
    _seed_entry(brain, "old memory note", scope="memory")
    _seed_entry(brain, "workspace helper", scope="workspace")

    ctx = BrainContext(retrieved_memories=("fresh memory fact",))
    removed = invalidate_on_chat_recall(brain, context=ctx, user_text="hey")

    assert removed == 1
    assert brain.stats["rag_cache_live_invalidations"] == 1
    assert not brain.context_cache.lookup("old memory note", scope="memory", index_version=1).hit
    assert brain.context_cache.lookup("workspace helper", scope="workspace", index_version=1).hit


def test_workspace_switch_invalidates_previous_workspace_entries(tmp_path: Path) -> None:
    brain = _make_brain()
    ws_a = str(tmp_path / "ws_a")
    ws_b = str(tmp_path / "ws_b")
    _seed_entry(brain, "query a", scope="workspace", workspace_path=ws_a)
    _seed_entry(brain, "query b", scope="workspace", workspace_path=ws_b)

    assert invalidate_on_chat_recall(brain, context=BrainContext(workspace_path=ws_a)) == 0
    removed = invalidate_on_chat_recall(brain, context=BrainContext(workspace_path=ws_b))

    assert removed == 1
    assert not brain.context_cache.lookup("query a", scope="workspace", workspace_path=ws_a, index_version=1).hit
    assert brain.context_cache.lookup("query b", scope="workspace", workspace_path=ws_b, index_version=1).hit


def test_context_refs_and_refresh_cue_invalidate_matching_entries() -> None:
    brain = _make_brain()
    _seed_entry(brain, "doc entry", scope="docs")
    _seed_entry(brain, "code entry", scope="workspace")

    removed_docs = invalidate_on_chat_recall(
        brain,
        context=BrainContext(context_refs=("@docs", "docs", "README.md")),
        user_text="check the docs",
    )
    assert removed_docs == 1
    assert not brain.context_cache.lookup("doc entry", scope="docs", index_version=1).hit
    assert brain.context_cache.lookup("code entry", scope="workspace", index_version=1).hit

    removed_cue = invalidate_on_chat_recall(
        brain,
        context=BrainContext(),
        user_text="Please refresh the codebase cache",
    )
    assert removed_cue == 1
    assert not brain.context_cache.lookup("code entry", scope="workspace", index_version=1).hit


def test_non_user_reply_skips_and_failing_invalidator_is_safe() -> None:
    brain = _make_brain()
    _seed_entry(brain, "stale mem", scope="memory")

    skipped = invalidate_on_chat_recall(
        brain,
        context=BrainContext(retrieved_memories=("m1",)),
        is_user_reply=False,
    )
    assert skipped == 0
    assert brain.context_cache.lookup("stale mem", scope="memory", index_version=1).hit

    def _boom(**_kwargs: Any) -> int:
        raise RuntimeError("cache failure")

    fake_brain = SimpleNamespace(invalidate_context_cache=_boom, stats={})
    assert invalidate_on_chat_recall(fake_brain, context=BrainContext(retrieved_memories=("m1",))) == 0


@pytest.mark.asyncio
async def test_respond_invokes_invalidate_context_cache_on_live_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brain = _make_brain()
    _seed_entry(brain, "stale memory", scope="memory")
    _seed_entry(brain, "stable workspace", scope="workspace")

    calls: list[dict[str, Any]] = []
    orig_invalidate = brain.invalidate_context_cache

    def _spy_invalidate(
        *,
        scope: str | None = None,
        workspace_path: str | Path | None = None,
        index_version: int | None = None,
    ) -> int:
        calls.append(
            {
                "scope": scope,
                "workspace_path": workspace_path,
                "index_version": index_version,
            }
        )
        return orig_invalidate(
            scope=scope,
            workspace_path=workspace_path,
            index_version=index_version,
        )

    async def _fake_call_cloud_full(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "fake-model",
            '{"mood":"chill","bubble":"hello back","follow_up_mode":"none"}',
            "",
            "",
            10,
            5,
            0,
        )

    monkeypatch.setattr(brain, "invalidate_context_cache", _spy_invalidate)
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda: ["gemini"])
    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)

    resp = await brain.respond(
        "what do you remember?",
        context=BrainContext(retrieved_memories=("fresh recall",)),
    )

    assert resp.bubble == "hello back"
    assert calls == [{"scope": "memory", "workspace_path": None, "index_version": None}]
    assert brain.stats["rag_cache_live_invalidations"] == 1
    assert not brain.context_cache.lookup("stale memory", scope="memory", index_version=1).hit
    assert brain.context_cache.lookup("stable workspace", scope="workspace", index_version=1).hit


def test_hybrid_brain_invalidate_context_cache_returns_int_count(tmp_path: Path) -> None:
    brain = _make_brain()
    ws_a = str(tmp_path / "ws_a")
    ws_b = str(tmp_path / "ws_b")
    _seed_entry(brain, "mem one", scope="memory")
    _seed_entry(brain, "ws a one", scope="workspace", workspace_path=ws_a)
    _seed_entry(brain, "ws b one", scope="workspace", workspace_path=ws_b)

    assert callable(getattr(HybridBrain, "invalidate_context_cache", None))

    removed_mem = brain.invalidate_context_cache("memory")
    assert isinstance(removed_mem, int) and removed_mem == 1

    removed_ws = brain.invalidate_context_cache(workspace_path=ws_a, index_version=1)
    assert isinstance(removed_ws, int) and removed_ws == 1

    assert not brain.context_cache.lookup("mem one", scope="memory", index_version=1).hit
    assert not brain.context_cache.lookup("ws a one", scope="workspace", workspace_path=ws_a, index_version=1).hit
    assert brain.context_cache.lookup("ws b one", scope="workspace", workspace_path=ws_b, index_version=1).hit


class _FakeRagIndexer:
    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self.chunks = list(chunks)
        self.calls: list[tuple[str, str, str | None, int]] = []
        self._vec_cache_version = 1

    def search(
        self,
        query: str,
        *,
        scope: str = "workspace",
        workspace_path: str | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        self.calls.append((query, scope, workspace_path, top_k))
        return [dict(c) for c in self.chunks[:top_k]]


def test_respond_retrieves_live_rag_context_and_hits_cache_on_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    brain = _make_brain()
    indexer = _FakeRagIndexer([{"path": "core/demo.py", "snippet": "def compute(): return 42"}])
    brain._rag_indexer = indexer  # type: ignore[attr-defined]
    captured_contexts: list[tuple[str, ...]] = []

    orig_build_messages = brain.build_messages

    def _spy_build_messages(user_text: str, *, context: Any = None, **kwargs: Any) -> Any:
        if context is not None:
            captured_contexts.append(tuple(context.retrieved_memories))
        return orig_build_messages(user_text, context=context, **kwargs)

    async def _fake_call_cloud_full(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "fake-model",
            '{"mood":"chill","bubble":"got it","follow_up_mode":"none"}',
            "",
            "",
            10,
            5,
            0,
        )

    monkeypatch.setattr(brain, "build_messages", _spy_build_messages)
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda: ["gemini"])
    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)

    # Turn 1: cache miss -> indexer.search called once and chunk merged into context.
    r1 = asyncio.run(brain.respond("how does compute work?", context=BrainContext()))
    assert r1.bubble == "got it"
    assert len(indexer.calls) == 1
    assert brain.stats["rag_cache_live_lookups"] == 1
    assert brain.stats["rag_cache_live_misses"] == 1
    assert any("[rag:workspace] core/demo.py" in line for line in captured_contexts[0])

    # Turn 2: identical query -> cache hit, indexer.search NOT called again.
    r2 = asyncio.run(brain.respond("how does compute work?", context=BrainContext()))
    assert r2.bubble == "got it"
    assert len(indexer.calls) == 1
    assert brain.stats["rag_cache_live_lookups"] == 2
    assert brain.stats["rag_cache_live_hits"] == 1
    assert brain.stats["rag_cache_exact_hits"] == 1

    # Turn 3: refresh cue invalidates cache and forces fresh retrieval.
    r3 = asyncio.run(brain.respond("Please refresh the codebase cache", context=BrainContext()))
    assert r3.bubble == "got it"
    assert len(indexer.calls) == 2


def test_live_rag_retrieval_skips_privacy_isolated_and_non_user_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    brain = _make_brain()
    indexer = _FakeRagIndexer([{"path": "secret.py", "snippet": "internal"}])
    brain._rag_indexer = indexer  # type: ignore[attr-defined]

    async def _fake_call_cloud_full(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "fake-model",
            '{"mood":"chill","bubble":"ok","follow_up_mode":"none"}',
            "",
            "",
            5,
            2,
            0,
        )

    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda: ["gemini"])
    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)

    asyncio.run(brain.respond("hello", context=BrainContext(privacy_mode=True)))
    asyncio.run(brain.respond("hello", context=BrainContext(isolate_from_kiri_persona=True)))
    asyncio.run(brain.respond("hello", context=BrainContext(), is_user_reply=False))

    assert len(indexer.calls) == 0
    assert brain.stats.get("rag_cache_live_lookups", 0) == 0
