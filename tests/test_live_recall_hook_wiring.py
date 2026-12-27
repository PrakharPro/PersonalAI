from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from core.brain import STATIC_SYSTEM_PROMPT, BrainConfig, BrainContext, HybridBrain
from core.rag import live_recall_hook
from core.recall import TemporalRecallEngine


def _make_brain(*, recall_engine: TemporalRecallEngine | None = None) -> HybridBrain:
    cfg = BrainConfig(
        rag_cache_enabled=True,
        rag_cache_max_entries=32,
        rag_cache_ttl_s=300.0,
        rag_cache_warmup_enabled=False,
    )
    brain = HybridBrain(config=cfg, recall_engine=recall_engine)
    brain._nvidia_api_key = "test-key"
    return brain


def _make_engine() -> TemporalRecallEngine:
    return TemporalRecallEngine(db_path=":memory:")


def test_warm_temporal_cache_miss_then_exact_hit() -> None:
    engine = _make_engine()
    engine.record_snapshot(
        "window",
        "Debugging TemporalRecallEngine cache miss latency during live chat recall",
        app_name="Code.exe",
        window_title="TemporalRecall - Desktop Friend",
    )
    brain = _make_brain(recall_engine=engine)
    orig_retrieve = engine.retrieve_context
    calls = {"count": 0}

    def _counting_retrieve(*args, **kwargs):
        calls["count"] += 1
        return orig_retrieve(*args, **kwargs)

    with patch.object(engine, "retrieve_context", side_effect=_counting_retrieve):
        first = live_recall_hook.warm_temporal_cache(
            brain,
            query="TemporalRecallEngine latency",
            workspace_path="C:/repo",
            limit=3,
        )
        second = live_recall_hook.warm_temporal_cache(
            brain,
            query="TemporalRecallEngine latency",
            workspace_path="C:/repo",
            limit=3,
        )

    assert calls["count"] == 1
    assert first["hit"] is False
    assert first["hit_type"] == "miss"
    assert first["warmed"] == 1
    assert len(first["items"]) == 1
    assert any("TemporalRecallEngine" in line for line in first["lines"])

    assert second["hit"] is True
    assert second["hit_type"] == "exact"
    assert second["warmed"] == 0
    assert second["lines"] == first["lines"]
    assert brain.stats["temporal_recall_cache_hits"] == 1
    assert brain.stats["temporal_recall_cache_misses"] == 1
    assert brain.stats["temporal_recall_cache_warmed"] == 1


def test_warm_temporal_cache_timeline_empty_query() -> None:
    engine = _make_engine()
    engine.record_snapshot(
        "browser",
        "SQLite FTS5 BM25 ranking documentation",
        app_name="Chrome",
        window_title="FTS5 Docs",
        url="https://sqlite.org/fts5.html",
    )
    engine.record_snapshot(
        "terminal",
        "pytest tests/test_recall.py -q passed",
        app_name="WindowsTerminal",
        window_title="PowerShell",
    )
    brain = _make_brain(recall_engine=engine)

    res = live_recall_hook.warm_temporal_cache(
        brain,
        query="",
        workspace_path="C:/repo",
        limit=5,
    )

    assert res["hit"] is False
    assert res["hit_type"] == "timeline"
    assert res["warmed"] >= 2
    assert len(res["items"]) == 2
    assert brain.context_cache.has_exact(
        "__timeline__",
        scope=live_recall_hook.TEMPORAL_CACHE_SCOPE,
        workspace_path="C:/repo",
        top_k=5,
    )


def test_invalidate_on_chat_recall_new_snapshot_watermark_invalidates() -> None:
    engine = _make_engine()
    engine.record_snapshot(
        "note",
        "Initial alembic migration plan for orders table",
        app_name="Notion",
        window_title="Migrations",
    )
    brain = _make_brain(recall_engine=engine)
    ctx = BrainContext(workspace_path="C:/repo")

    first = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx,
        user_text="alembic migration orders",
    )
    assert first["invoked"] is True
    assert first["invalidated"] == 0
    assert first["cache_hit"] is False
    assert len(first["items"]) == 1

    # Same query and unchanged watermark -> cache hit.
    second = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx,
        user_text="alembic migration orders",
    )
    assert second["cache_hit"] is True
    assert second["invalidated"] == 0

    # New snapshot advances watermark -> stale cache invalidated and new item returned.
    engine.record_snapshot(
        "note",
        "Updated alembic migration rollback strategy for orders table",
        app_name="Notion",
        window_title="Migrations v2",
    )
    third = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx,
        user_text="alembic migration orders",
    )
    assert third["invoked"] is True
    assert third["invalidated"] >= 1
    assert third["cache_hit"] is False
    assert any("rollback strategy" in line for line in third["lines"])


def test_invalidate_on_chat_recall_refresh_cue_and_workspace_switch() -> None:
    engine = _make_engine()
    engine.record_snapshot(
        "window",
        "Refreshing recall cache for alpha workspace",
        app_name="Code.exe",
        window_title="alpha",
    )
    brain = _make_brain(recall_engine=engine)

    ctx_a = BrainContext(workspace_path="C:/ws_alpha")
    first = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx_a,
        user_text="alpha workspace recall",
    )
    assert first["invoked"] is True
    assert first["warmed"] == 1

    # Explicit refresh cue invalidates and forces a fresh lookup.
    refreshed = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx_a,
        user_text="please refresh recall cache for alpha workspace",
    )
    assert refreshed["invalidated"] >= 1
    assert refreshed["cache_hit"] is False

    # Workspace switch invalidates previous workspace entries.
    ctx_b = BrainContext(workspace_path="C:/ws_beta")
    switched = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=ctx_b,
        user_text="alpha workspace recall",
    )
    assert switched["invalidated"] >= 1
    assert brain.stats["temporal_recall_invalidations"] >= 2


def test_invalidate_on_chat_recall_respects_privacy_isolated_and_non_reply() -> None:
    engine = _make_engine()
    brain = _make_brain(recall_engine=engine)

    with (
        patch.object(engine, "retrieve_context") as mock_retrieve,
        patch.object(engine, "get_timeline") as mock_timeline,
    ):
        r_priv = live_recall_hook.invalidate_on_chat_recall(
            brain,
            context=BrainContext(privacy_mode=True),
            user_text="check recent windows",
        )
        r_iso = live_recall_hook.invalidate_on_chat_recall(
            brain,
            context=BrainContext(isolate_from_kiri_persona=True),
            user_text="check recent windows",
        )
        r_non_reply = live_recall_hook.invalidate_on_chat_recall(
            brain,
            context=BrainContext(),
            user_text="check recent windows",
            is_user_reply=False,
        )

    assert r_priv["invoked"] is False
    assert r_iso["invoked"] is False
    assert r_non_reply["invoked"] is False
    assert mock_retrieve.call_count == 0
    assert mock_timeline.call_count == 0


def test_invalidate_on_chat_recall_resilient_to_engine_exception() -> None:
    class _BrokenEngine:
        def get_timeline(self, **_kwargs):
            raise RuntimeError("sqlite busy")

        def retrieve_context(self, *_args, **_kwargs):
            raise RuntimeError("fts error")

    brain = _make_brain()
    brain._recall_engine = _BrokenEngine()

    res = live_recall_hook.invalidate_on_chat_recall(
        brain,
        context=BrainContext(workspace_path="C:/repo"),
        user_text="anything",
    )
    assert res["invoked"] is False
    assert res["lines"] == ()


def test_hybrid_brain_respond_wires_temporal_recall_and_caches() -> None:
    engine = _make_engine()
    engine.record_snapshot(
        "clipboard",
        "DEPLOY_TOKEN_ROTATION_SCHEDULE=weekly-tuesday",
        app_name="WindowsTerminal",
        window_title="ops-notes",
    )
    brain = _make_brain(recall_engine=engine)
    captured_messages: list[list[dict]] = []

    async def _fake_call_cloud_full(messages, **_kwargs):
        captured_messages.append(messages)
        return (
            "nvidia",
            "test-model",
            '{"subvocal": "", "mood": "chill", "delay_seconds": 0.0, "bubble": "Got it.", "follow_up_mode": "none"}',
            None,
            None,
            10,
            5,
            0,
        )

    ctx = BrainContext(
        workspace_path="C:/repo",
        retrieved_memories=("Existing user memory",),
    )

    async def _run() -> None:
        with patch.object(brain, "_call_cloud_full", new=AsyncMock(side_effect=_fake_call_cloud_full)):
            with patch.object(brain, "_ordered_cloud_providers", return_value=["nvidia"]):
                with patch(
                    "core.brain.token_cache_hook.get_cached_context",
                    return_value={"hit": False, "skipped": True, "lines": ()},
                ):
                    await brain.respond("remind me about DEPLOY_TOKEN_ROTATION_SCHEDULE", context=ctx)
                    await brain.respond("remind me about DEPLOY_TOKEN_ROTATION_SCHEDULE", context=ctx)

    asyncio.run(_run())

    assert len(captured_messages) == 2
    first_prompt = "\n".join(str(m.get("content", "")) for m in captured_messages[0])
    assert "retrieved_memories:" in first_prompt
    assert "Existing user memory" in first_prompt
    assert "DEPLOY_TOKEN_ROTATION_SCHEDULE=weekly-tuesday" in first_prompt
    assert "[temporal:clipboard]" in first_prompt
    assert brain.stats["temporal_recall_live_calls"] == 2
    assert brain.stats["temporal_recall_cache_hits"] == 1
    assert brain.stats["temporal_recall_cache_misses"] == 1
    assert brain._system_prompt == STATIC_SYSTEM_PROMPT
