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
