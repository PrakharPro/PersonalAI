from __future__ import annotations

import threading
from pathlib import Path

import pytest

from core.affect import (
    CompanionMood,
    InteroceptiveObservation,
    KiriAffectEngine,
    compute_ostracism,
)
from core.episodic import EpisodicConfig, EpisodicEngine, is_novel_memory_candidate
from core.memory import (
    MEMORY_CATEGORIES,
    HashingEmbedder,
    MemoryStore,
    extract_retrieval_query,
)
from core.state import CompanionState


def test_extract_retrieval_query_strips_code_tracebacks_and_stopwords() -> None:
    noisy = (
        "Hey can you please remember what we decided about sqlite-vec and node.js for C++ builds?\n"
        "```python\n"
        "def ignored_secret_helper_xyz():\n"
        "    return 12345678\n"
        "```\n"
        "Traceback (most recent call last):\n"
        '  File "C:/foo/bar.py", line 999\n'
        "    at runTask (app.js:12:4)\n"
    )
    clean_q, tokens = extract_retrieval_query(noisy)
    assert "sqlite-vec" in tokens
    assert "node.js" in tokens
    assert "C++" in tokens
    assert "ignored_secret_helper_xyz" not in clean_q
    assert "12345678" not in tokens
    assert "please" not in tokens and "remember" not in tokens


def test_porter_fts5_sqlite_vec_rrf_pin_scope_and_zero_affect_hijack(tmp_path: Path) -> None:
    t0 = 1_797_000_000.0
    mem = MemoryStore(
        db_path=tmp_path / "v5_hybrid.db",
        embedder=HashingEmbedder(dim=128),
        clock=lambda: t0,
    )
    mem.initialize()
    try:
        # Expanded categories accepted
        for cat in ("facts", "preferences", "goals", "projects", "entities", "decisions", "workflows", "habits", "running_jokes", "session_logs"):
            assert cat in MEMORY_CATEGORIES

        m_fact = mem.add_memory(
            "facts",
            "Project compiles Rust crates with cargo-nextest runner",
            importance=8,
            pinned=True,
            scope="global",
            entity_tags=["rust", "cargo-nextest"],
            now=t0 - 86400.0 * 30,  # 30 days old — durable, must NOT decay!
        )
        m_ws = mem.add_memory(
            "decisions",
            "Use sqlite-vec cosine KNN alongside Porter FTS5",
            importance=7,
            scope="workspace:C:/Projects/Kiri",
            entity_tags=["sqlite-vec", "fts5"],
            now=t0 - 3600.0,
        )
        m_log = mem.add_memory(
            "session_logs",
            "Debugged cargo-nextest runner output yesterday",
            importance=5,
            now=t0 - 200 * 3600.0,  # ephemeral session_logs DOES decay
        )

        # 1. Porter stemming: "compiling" matches "compiles"; tech token "cargo-nextest" preserved
        hits = mem.retrieve_on_demand(
            "compiling cargo-nextest",
            touch_accessed=False,
            now=t0,
            affect_query=(1.0, 1.0, 1.0, 1.0),
            vagal_mood_repair=True,
        )
        assert hits
        assert hits[0].memory.id == m_fact.id
        # Zero affective slot hijacking & durable category never decays
        assert all(h.intrusive is False and h.affective_resonance == 0.0 for h in hits)
        assert hits[0].recency_score == pytest.approx(1.0)
        log_hit = next((h for h in hits if h.memory.id == m_log.id), None)
        assert log_hit is not None and log_hit.recency_score < 0.5

        # 2. update_memory atomically syncs both FTS5 and vec_memories
        updated = mem.update_memory(
            m_ws.id,
            content="Use sqlite-vec cosine KNN with Porter stemmer and WAL readers",
            importance=9,
            entity_tags=["sqlite-vec", "wal"],
        )
        assert updated is not None and "WAL readers" in updated.content
        hits_after = mem.retrieve_on_demand("WAL readers", workspace_path="C:/Projects/Kiri", touch_accessed=False)
        assert hits_after and hits_after[0].memory.id == m_ws.id

        # 3. pin_memory + synthesize_profile_block(workspace_path=...)
        assert mem.pin_memory(m_ws.id, True) is True
        prof = mem.synthesize_profile_block(workspace_path="C:/Projects/Kiri", max_items=10)
        assert "[USER & WORKSPACE PROFILE]" in prof
        assert "cargo-nextest" in prof
        assert "WAL readers" in prof
        assert "session_logs" not in prof

        # 4. find_similar_memories + fast novelty check
        near = mem.find_similar_memories("Use sqlite-vec cosine KNN with Porter stemmer and WAL readers", max_distance=0.25)
        assert near and near[0][0].id == m_ws.id
        assert is_novel_memory_candidate(mem, "Use sqlite-vec cosine KNN with Porter stemmer and WAL readers") is False
        assert is_novel_memory_candidate(mem, "Planning a summer hiking trip in Kyoto") is True
    finally:
        mem.close()


def test_unified_threads_fts_branch_truncate_and_search_all_memory(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "v5_threads.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        mem.add_memory("projects", "Kiri workbench uses Vite and Shiki", importance=8)
        m1 = mem.add_chat_message(role="user", content="Let us inspect Shiki code highlighting")
        m2_id = mem.record_chat_turn("assistant", "Shiki lazy-loads languages cleanly.")
        assert m1["id"] > 0 and m2_id > 0

        # Unified storage: legacy wrappers read/write thread_messages on thread_id="default"
        assert len(mem.list_chat_messages()) == 2
        assert len(mem.get_recent_chat_messages()) == 2
        assert len(mem.get_recent_chat_turns()) == 2
        assert len(mem.list_trusted_user_chat_turns()) == 1

        # Thread summary compaction metadata
        thr = mem.update_thread_summary("default", "Discussed Shiki highlighting.", summarized_up_to_id=m2_id)
        assert thr is not None
        assert thr["summary_md"] == "Discussed Shiki highlighting."
        assert thr["summarized_up_to_id"] == m2_id

        # Branch & truncate
        forked = mem.branch_thread("default", up_to_message_id=m2_id, title="Shiki Fork")
        assert len(mem.list_thread_messages(forked["id"])) == 2
        removed = mem.truncate_thread(forked["id"], keep_count=1)
        assert removed == 1
        assert len(mem.list_thread_messages(forked["id"])) == 1

        # Episodic diary FTS5 + search_all_memory across memories, threads, and diary
        mem.upsert_episodic_diary(
            diary_date="2026-12-19",
            entry_text="Paired on Shiki syntax highlighting and Canvas live preview.",
            highlights=["Shiki lazy highlight"],
        )
        t_hits = mem.search_threads("Shiki")
        assert t_hits and any(h["thread_id"] == "default" for h in t_hits)

        unified = mem.search_all_memory("Shiki")
        assert unified["memories"]
        assert unified["threads"]
        assert unified["diary"]
    finally:
        mem.close()


def test_concurrent_wal_readers_open_loop_cap25_and_companion_mood_invariants(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "v5_wal.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        for i in range(28):
            mem.create_open_loop(
                topic=f"Loop #{i}",
                context_summary=f"Context for loop #{i}",
                source_type="user_chat",
                source_trust="user_explicit",
                priority=1 if i < 3 else 7,
            )
        assert len(mem.list_open_loops(limit=30)) == 25

        # Concurrent writer + 4 thread-local read-only WAL readers
        errors: list[Exception] = []

        def _writer() -> None:
            try:
                for i in range(15):
                    mem.add_memory("facts", f"Concurrent fact #{i} about WAL readers", importance=6)
            except Exception as exc:
                errors.append(exc)

        def _reader() -> None:
            try:
                for _ in range(25):
                    mem.retrieve_on_demand("WAL readers", touch_accessed=False)
                    mem.list_active_memories(limit=20)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer)] + [threading.Thread(target=_reader) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert not errors, errors
        assert len(mem.list_active_memories(limit=50)) == 15
    finally:
        mem.close()

    # CompanionMood invariants: zero delay, zero token cap, zero effort downgrade, zero ostracism
    mood = CompanionMood()
    assert mood is not None and isinstance(mood, KiriAffectEngine)
    mood.observe(InteroceptiveObservation(user_text="broken stuck wrong", err=1.0, struggle=1.0))
    snap = mood.snapshot()
    assert mood.hesitation_floor_s() == 0.0
    assert mood.brevity_cap_tokens is None
    assert mood.effort_delta == 0
    assert snap.tau_hesitate == 0.0
    assert snap.brevity_cap_tokens is None
    assert snap.effort_delta == 0
    assert compute_ostracism(unanswered_s=3600.0, z_pres=1.0, ignored_strikes=9) == 0.0
    assert int(mood.breath_period_ms) == mood.breath_period_ms()
    assert int(mood.blink_interval_ms) == mood.blink_interval_ms()
    assert not hasattr(EpisodicEngine, "maybe_run_zeigarnik_rumination")
    assert not hasattr(EpisodicEngine, "maybe_generate_daily_digest")
