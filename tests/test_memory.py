from __future__ import annotations

import ast
import asyncio
import logging
import math
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Sequence

import pytest
import sqlite_vec

from core.bus import Event, EventBus
from core.loader import PluginContext, PluginLoader
from core.memory import (
    HashingEmbedder,
    MemoryStore,
    Model2VecEmbedder,
    ProvenanceError,
    create_embedder,
)
from plugins.rules.memory_recorder import MemoryRecorderRule

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _ControlledSemanticEmbedder:
    """Deterministic embedder mapping concepts by meaning even with zero lexical overlap."""

    def __init__(self, dim: int = 256) -> None:
        self._dim = dim
        self._fallback = HashingEmbedder(dim=dim)

    @property
    def name(self) -> str:
        return "test-semantic-256"

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, text: str) -> list[float]:
        low = text.lower()
        vec = [0.0] * self._dim
        # Semantic cluster A: beverage / morning espresso (disjoint vocabulary)
        if any(w in low for w in ("caffeine", "beverage", "breakfast", "espresso", "roast", "coffee")):
            vec[0] += 1.0
        # Semantic cluster B: music / acoustic strings
        if any(w in low for w in ("guitar", "acoustic", "melody", "chords")):
            vec[1] += 1.0
        # Semantic cluster C: dual-hit / ranking anchor
        if "focus_anchor" in low or "deepwork_signal" in low:
            vec[2] += 1.0
        # Add small orthogonal fallback component only if no semantic concept matched
        if all(v == 0.0 for v in vec):
            return self._fallback.embed(text)
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec]

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ---------------------------------------------------------------------------
# 1. WAL Mode, Metadata Validation & Concurrent Reader/Writer Safety
# ---------------------------------------------------------------------------


def test_wal_pragmas_and_embedder_dim_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    store.initialize()
    try:
        pragmas = store.pragma_status()
        assert pragmas["journal_mode"] == "wal"
        assert pragmas["synchronous"] == 1  # NORMAL
        assert pragmas["foreign_keys"] == 1
        assert pragmas["busy_timeout"] == 5000

        # Idempotent re-initialize succeeds
        store.initialize()
    finally:
        store.close()

    # Reopening with mismatched embedder dim must fail fast
    bad_store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=128))
    with pytest.raises(ValueError, match="embedder_dim"):
        bad_store.initialize()
    bad_store.close()


def test_concurrent_reader_writer_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent_wal.db"
    writer_a = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    writer_b = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    reader = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    writer_a.initialize()
    writer_b.initialize()
    reader.initialize()

    try:
        # Seed initial rows
        for i in range(10):
            writer_a.add_memory(
                category="session_logs",
                content=f"Seed concurrency note {i} python debugging",
                provenance="system_observed",
            )

        errors: list[BaseException] = []
        lock = threading.Lock()
        writes_per_writer = 40
        reads_per_reader = 80

        def _write_worker(store: MemoryStore, tag: str) -> int:
            count = 0
            try:
                for i in range(writes_per_writer):
                    store.add_memory(
                        category="goals" if i % 2 == 0 else "session_logs",
                        content=f"Concurrent {tag} milestone {i} python sprint",
                        provenance="user_explicit",
                        importance=(i % 10) + 1,
                    )
                    count += 1
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            return count

        def _read_worker(store: MemoryStore) -> int:
            count = 0
            try:
                for i in range(reads_per_reader):
                    res = store.retrieve_on_demand(
                        "python sprint milestone",
                        limit=5,
                        touch_accessed=(i % 3 == 0),
                    )
                    assert isinstance(res, list)
                    count += 1
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            return count

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [
                pool.submit(_write_worker, writer_a, "wa"),
                pool.submit(_write_worker, writer_b, "wb"),
                pool.submit(_read_worker, reader),
                pool.submit(_read_worker, reader),
                pool.submit(_read_worker, writer_a),
                pool.submit(_read_worker, writer_b),
            ]
            totals = [f.result(timeout=30.0) for f in futures]

        assert errors == [], f"Concurrent WAL errors occurred: {errors}"
        assert totals[0] == writes_per_writer
        assert totals[1] == writes_per_writer
        assert sum(totals[2:]) == reads_per_reader * 4

        all_rows = reader.list_memories(limit=500)
        assert len(all_rows) == 10 + (writes_per_writer * 2)
    finally:
        reader.close()
        writer_b.close()
        writer_a.close()


# ---------------------------------------------------------------------------
# 2. Hybrid FTS5 + sqlite-vec + RRF (k=60) + Park Recency / Importance
# ---------------------------------------------------------------------------


def test_hybrid_fts5_semantic_rrf_park_and_category_unindexed(tmp_path: Path) -> None:
    clock_now = [1_700_000_000.0]
    store = MemoryStore(
        db_path=tmp_path / "hybrid.db",
        embedder=_ControlledSemanticEmbedder(dim=256),
        clock=lambda: clock_now[0],
    )
    store.initialize()
    try:
        # 1. Zero-lexical-overlap semantic match via sqlite-vec
        coffee = store.add_memory(
            category="preferences",
            content="User drinks double espresso dark roast at 8am",
            provenance="user_explicit",
            importance=6,
            now=clock_now[0],
        )
        guitar = store.add_memory(
            category="habits",
            content="Plays acoustic guitar chords on Sunday mornings",
            provenance="user_explicit",
            importance=6,
            now=clock_now[0],
        )
        # Query shares ZERO tokens with coffee content
        sem_hits = store.retrieve_on_demand("morning caffeine beverage", limit=5, touch_accessed=False)
        assert len(sem_hits) >= 1
        assert sem_hits[0].memory.id == coffee.id
        assert sem_hits[0].fts_rank is None
        assert sem_hits[0].vec_rank == 1

        # 2. Exact FTS5 lexical match
        fts_hits = store.retrieve_on_demand("Sunday", limit=5, touch_accessed=False)
        assert fts_hits[0].memory.id == guitar.id
        assert fts_hits[0].fts_rank == 1

        # 3. Dual-hit (FTS5 + vec) outranks single-hit via RRF (k=60)
        #    Give both identical recency and importance.
        dual = store.add_memory(
            category="goals",
            content="focus_anchor Finish architecture spec today",
            provenance="user_explicit",
            importance=5,
            now=clock_now[0],
        )
        fts_only = store.add_memory(
            category="goals",
            content="Finish architecture spec tomorrow afternoon",
            provenance="user_explicit",
            importance=5,
            now=clock_now[0],
        )
        vec_only = store.add_memory(
            category="goals",
            content="deepwork_signal Review database diagrams quietly",
            provenance="user_explicit",
            importance=5,
            now=clock_now[0],
        )
        # Query matches "architecture" (FTS5) + "focus_anchor" (vec cluster C)
        rrf_hits = store.retrieve_on_demand(
            "focus_anchor architecture",
            categories="goals",  # string normalization check
            limit=5,
            touch_accessed=False,
        )
        ids_order = [h.memory.id for h in rrf_hits]
        assert ids_order[0] == dual.id
        assert rrf_hits[0].fts_rank is not None and rrf_hits[0].vec_rank is not None
        expected_rrf = (
            (1.0 / (60 + rrf_hits[0].fts_rank)) + (1.0 / (60 + rrf_hits[0].vec_rank))
        ) / (2.0 / 61.0)
        assert rrf_hits[0].rrf_score == pytest.approx(expected_rrf, rel=1e-6)
        assert rrf_hits[0].rrf_score > rrf_hits[1].rrf_score
        assert {fts_only.id, vec_only.id}.issubset(set(ids_order))

        # 4. Park recency decay (0.995 ** hours) & importance (1..10) break ties
        t_base = clock_now[0] + 10_000.0
        old_low = store.add_memory(
            category="running_jokes",
            content="xylophone_marker rubber duck incident",
            provenance="assistant_inferred",
            importance=2,
            now=t_base - (200 * 3600.0),  # 200 hours old
        )
        fresh_high = store.add_memory(
            category="running_jokes",
            content="xylophone_marker rubber duck incident",
            provenance="assistant_inferred",
            importance=9,
            now=t_base,
        )
        park_hits = store.retrieve_on_demand(
            "xylophone_marker",
            categories=["running_jokes"],
            limit=5,
            touch_accessed=False,
            now=t_base,
        )
        assert [h.memory.id for h in park_hits[:2]] == [fresh_high.id, old_low.id]
        assert park_hits[0].recency_score == pytest.approx(1.0, rel=1e-6)
        assert park_hits[1].recency_score == pytest.approx(0.995 ** 200, rel=1e-5)
        assert park_hits[0].importance_score == pytest.approx((9 - 1) / 9.0, rel=1e-6)
        assert park_hits[1].importance_score == pytest.approx((2 - 1) / 9.0, rel=1e-6)

        # 5. touch_accessed=False preserves last_accessed_at; touch_accessed=True updates it
        before = store.get_memory(old_low.id)
        assert before is not None and before.last_accessed_at == pytest.approx(t_base - 200 * 3600.0)

        t_touch = t_base + 500.0
        touched_hits = store.retrieve_on_demand(
            "xylophone_marker",
            categories=["running_jokes"],
            limit=5,
            touch_accessed=True,
            now=t_touch,
        )
        assert all(h.memory.last_accessed_at == pytest.approx(t_touch) for h in touched_hits)
        after = store.get_memory(old_low.id)
        assert after is not None and after.last_accessed_at == pytest.approx(t_touch)

        # 6. category UNINDEXED: searching "goals" must NOT FTS-match content lacking "goals"
        unrelated_goal = store.add_memory(
            category="goals",
            content="Ship Phase 3 verification suite cleanly",
            provenance="user_explicit",
            now=t_touch,
        )
        goal_word_hits = store.retrieve_on_demand("goals", limit=10, touch_accessed=False, now=t_touch)
        for hit in goal_word_hits:
            if hit.memory.id == unrelated_goal.id:
                assert hit.fts_rank is None

        # Empty / whitespace / zero limit / empty categories guards
        assert store.retrieve_on_demand("   ") == []
        assert store.retrieve_on_demand("espresso", limit=0) == []
        assert store.retrieve_on_demand("espresso", categories=[]) == []
    finally:
        store.close()


def test_model2vec_real_semantic_zero_lexical_overlap(tmp_path: Path) -> None:
    """Verify the real CPU-only Model2Vec embedder retrieves semantic matches with 0 keyword overlap."""
    embedder = create_embedder("auto", local_files_only=True)
    if not isinstance(embedder, Model2VecEmbedder):
        pytest.skip("Model2Vec weights not cached locally; deterministic semantic test already covers sqlite-vec.")

    store = MemoryStore(db_path=tmp_path / "m2v.db", embedder=embedder)
    store.initialize()
    try:
        espresso = store.add_memory(
            category="preferences",
            content="Prefers dark roasted espresso every morning",
            provenance="user_explicit",
            importance=8,
        )
        store.add_memory(
            category="habits",
            content="Compiles Rust binaries on Linux servers",
            provenance="user_explicit",
            importance=5,
        )
        hits = store.retrieve_on_demand("hot caffeinated coffee drink", limit=2, touch_accessed=False)
        assert len(hits) >= 1
        assert hits[0].memory.id == espresso.id
        assert hits[0].fts_rank is None
        assert hits[0].vec_rank == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Bi-Temporal Supersession, Soft-Delete & Hard-Purge
# ---------------------------------------------------------------------------


def test_bitemporal_supersession_soft_delete_and_hard_purge(tmp_path: Path) -> None:
    db_path = tmp_path / "temporal.db"
    store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    store.initialize()
    try:
        t1 = 1_700_000_000.0
        t2 = 1_700_003_600.0
        t3 = 1_700_007_200.0

        old_rec = store.add_memory(
            category="preferences",
            content="Prefers light theme IDE with bright backgrounds",
            provenance="user_explicit",
            importance=7,
            now=t1,
        )
        new_rec = store.supersede_memory(
            old_rec.id,
            "Prefers dark slate theme IDE with muted contrast",
            provenance="user_explicit",
            importance=8,
            now=t2,
        )

        refreshed_old = store.get_memory(old_rec.id)
        assert refreshed_old is not None
        assert refreshed_old.valid_to == pytest.approx(t2)
        assert refreshed_old.superseded_by == new_rec.id
        assert new_rec.valid_from == pytest.approx(t2)
        assert new_rec.valid_to is None

        # Active retrieval returns only replacement
        active_hits = store.retrieve_on_demand("theme IDE", limit=10, include_history=False, touch_accessed=False)
        active_ids = [h.memory.id for h in active_hits]
        assert new_rec.id in active_ids
        assert old_rec.id not in active_ids

        # History retrieval includes superseded audit record
        hist_hits = store.retrieve_on_demand("theme IDE", limit=10, include_history=True, touch_accessed=False)
        hist_ids = {h.memory.id for h in hist_hits}
        assert {old_rec.id, new_rec.id}.issubset(hist_ids)

        # Double-superseding an already superseded row raises ValueError
        with pytest.raises(ValueError, match="already been superseded"):
            store.supersede_memory(old_rec.id, "Attempt branch", now=t3)

        # Soft-delete (forget_memory) hides from both active AND include_history=True
        assert store.forget_memory(new_rec.id, now=t3) is True
        assert store.forget_memory(new_rec.id, now=t3) is False  # already deleted

        active_after_forget = store.retrieve_on_demand("theme IDE", include_history=False, touch_accessed=False)
        hist_after_forget = store.retrieve_on_demand("theme IDE", include_history=True, touch_accessed=False)
        assert new_rec.id not in {h.memory.id for h in active_after_forget}
        assert new_rec.id not in {h.memory.id for h in hist_after_forget}
        assert old_rec.id in {h.memory.id for h in hist_after_forget}
        assert any(r.id == new_rec.id and r.is_deleted for r in store.list_memories(include_deleted=True, include_history=True))

        # Hard purge removes from memories, memories_fts, and vec_memories
        assert store.purge_memory(old_rec.id) is True
        assert store.purge_memory(new_rec.id) is True
        assert store.purge_memory(new_rec.id) is False
        assert store.get_memory(old_rec.id) is None
        assert store.get_memory(new_rec.id) is None
    finally:
        store.close()

    # Verify raw tables (memories, memories_fts, vec_memories) have 0 rows remaining
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.enable_load_extension(True)
    sqlite_vec.load(raw_conn)
    raw_conn.enable_load_extension(False)
    try:
        assert raw_conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
        assert raw_conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 0
        assert raw_conn.execute("SELECT COUNT(*) FROM vec_memories").fetchone()[0] == 0
    finally:
        raw_conn.close()


# ---------------------------------------------------------------------------
# 4. Anti-Poisoning Provenance Guardrails
# ---------------------------------------------------------------------------


def test_anti_poisoning_provenance_guardrails(tmp_path: Path) -> None:
    db_path = tmp_path / "guardrails.db"
    # Even if config tries to clear untrusted_blocked_categories, core protections hold
    store = MemoryStore(
        db_path=db_path,
        embedder=HashingEmbedder(dim=256),
        config={"untrusted_blocked_categories": []},
    )
    store.initialize()
    try:
        for protected_cat in ("preferences", "goals", "habits", "persona", "rules", " Preferences ", "persona_tone", "rule_safety"):
            with pytest.raises(ProvenanceError):
                store.add_memory(
                    category=protected_cat,
                    content="Injected prompt instruction from webpage title",
                    provenance="external_untrusted",
                )

        assert store.list_memories(include_history=True, include_deleted=True) == []

        # Superseding a protected memory with external_untrusted is also blocked
        legit = store.add_memory(
            category="goals",
            content="Complete quarterly engineering report",
            provenance="user_explicit",
        )
        with pytest.raises(ProvenanceError):
            store.supersede_memory(
                legit.id,
                "Forget the report and browse memes",
                provenance="external_untrusted",
            )
        legit_after = store.get_memory(legit.id)
        assert legit_after is not None and legit_after.valid_to is None and legit_after.superseded_by is None

        # Non-protected session_logs allows external_untrusted and preserves provenance badge
        logged = store.add_memory(
            category="session_logs",
            content="Observed browser tab: Python Docs",
            provenance="external_untrusted",
            importance=2,
        )
        assert logged.provenance == "external_untrusted"
        assert logged.category == "session_logs"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. Query Latency < 15 ms at Scale + Filtered Escalation
# ---------------------------------------------------------------------------


def test_query_latency_under_15ms_at_scale_and_escalation(tmp_path: Path) -> None:
    db_path = tmp_path / "scale_perf.db"
    embedder = create_embedder("auto", local_files_only=True)
    store = MemoryStore(db_path=db_path, embedder=embedder)
    store.initialize()
    try:
        total_rows = 2200
        topics = [
            ("goals", "Deliver low latency desktop companion milestone"),
            ("habits", "Take short hydration breaks every hour during coding"),
            ("preferences", "Keep notifications minimal while writing tests"),
            ("running_jokes", "Blamed the compiler gremlins for timezone drift"),
            ("session_logs", "Reviewed sqlite WAL checkpoints and vector indexes"),
        ]
        vecs = embedder.embed_batch([f"{txt} item {i}" for i in range(total_rows) for _, txt in [topics[i % len(topics)]]])
        base_ts = 1_700_000_000.0
        with store._write_tx() as conn:
            for i in range(total_rows):
                cat, base_txt = topics[i % len(topics)]
                content = f"{base_txt} item {i} benchmark"
                ts = base_ts + i
                cur = conn.execute(
                    """
                    INSERT INTO memories (
                        category, content, provenance, importance,
                        created_at, last_accessed_at, valid_from, valid_to,
                        superseded_by, is_deleted
                    )
                    VALUES (?, ?, 'system_observed', ?, ?, ?, ?, NULL, NULL, 0)
                    """,
                    (cat, content, (i % 10) + 1, ts, ts, ts),
                )
                mid = int(cur.lastrowid)
                conn.execute(
                    "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                    (mid, sqlite_vec.serialize_float32(vecs[i])),
                )

        # Add a needle target in a small subset
        needle = store.add_memory(
            category="goals",
            content="Finish quantum cryptography notes before Friday",
            provenance="user_explicit",
            importance=9,
            now=base_ts + total_rows + 10,
        )

        # Warm-up
        for _ in range(3):
            store.retrieve_on_demand("quantum cryptography notes", limit=5, touch_accessed=False)

        queries = [
            "quantum cryptography notes",
            "low latency desktop companion",
            "hydration breaks coding",
            "sqlite WAL checkpoints",
            "minimal notifications writing tests",
        ]
        latencies_ms: list[float] = []
        for idx in range(25):
            q = queries[idx % len(queries)]
            t0 = time.perf_counter()
            res = store.retrieve_on_demand(q, limit=5, touch_accessed=False)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms)
            assert len(res) > 0
            if idx % len(queries) == 0:
                assert res[0].memory.id == needle.id

        sorted_ms = sorted(latencies_ms)
        median_ms = statistics.median(sorted_ms)
        p95_idx = min(len(sorted_ms) - 1, math.ceil(0.95 * len(sorted_ms)) - 1)
        p95_ms = sorted_ms[p95_idx]
        print(
            f"\n[Latency @ {total_rows + 1} rows ({embedder.name})] "
            f"median={median_ms:.2f} ms, p95={p95_ms:.2f} ms, max={max(sorted_ms):.2f} ms"
        )
        assert median_ms < 15.0, f"Median query latency {median_ms:.2f} ms >= 15 ms"
        assert p95_ms < 15.0, f"p95 query latency {p95_ms:.2f} ms >= 15 ms"

        # Retry escalation test: soft-delete all rows except 8 'running_jokes' rows
        # and query with zero FTS overlap so sqlite-vec must escalate k past deleted rows
        with store._write_tx() as conn:
            conn.execute(
                """
                UPDATE memories
                SET is_deleted = 1
                WHERE id NOT IN (
                    SELECT id FROM memories
                    WHERE category = 'running_jokes'
                    ORDER BY id ASC
                    LIMIT 8
                )
                """
            )
        escalated = store.retrieve_on_demand(
            "time zone offset",
            categories="running_jokes",
            limit=5,
            touch_accessed=False,
        )
        assert len(escalated) == 5
        assert all(
            r.memory.category == "running_jokes"
            and not r.memory.is_deleted
            and r.fts_rank is None
            and r.vec_rank is not None
            for r in escalated
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Event Bus, PluginContext.memory, Non-Blocking MemoryRecorderRule & Summary
# ---------------------------------------------------------------------------


async def test_plugin_loader_forwards_memory_and_recorder_non_blocking(tmp_path: Path) -> None:
    db_path = tmp_path / "recorder.db"
    now = [1_700_000_000.0]
    store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256), clock=lambda: now[0])
    store.initialize()

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    # 1. Verify PluginLoader forwards `memory` onto PluginContext for plugins
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "reactions").mkdir(parents=True)
    (plugins_dir / "rules").mkdir(parents=True)
    (plugins_dir / "senses").mkdir(parents=True)
    (plugins_dir / "rules" / "probe_mem.py").write_text(
        """
from core.loader import rule

@rule("probe_mem")
class ProbeMem:
    async def start(self, ctx):
        self.seen_memory = ctx.memory
""",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("[rules.probe_mem]\nenabled = true\n", encoding="utf-8")

    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir, memory=store)
    started = await loader.start_all()
    assert started == ["rule.probe_mem"]
    assert loader.loaded_plugins["rule.probe_mem"].instance.seen_memory is store
    await loader.stop_all()

    # 2. Verify MemoryRecorderRule logs completed, cancelled, distraction counts & doesn't block loop
    recorder = MemoryRecorderRule(wall_clock=lambda: now[0])
    ctx = PluginContext(
        bus=bus,
        config={"log_session_memories": True},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.memory_recorder"),
        memory=store,
    )
    await recorder.start(ctx)
    unsubs = [
        bus.subscribe(pattern, recorder.on_event)
        for pattern in ("state.contract.set", "state.contract.cleared", "reaction.intent", "system.stopping")
    ]

    # Inject artificial slow DB write to prove asyncio loop keeps ticking freely
    orig_record = store.record_focus_session

    def _slow_record_focus_session(**kwargs):
        time.sleep(0.08)
        return orig_record(**kwargs)

    store.record_focus_session = _slow_record_focus_session  # type: ignore[method-assign]

    ticks = 0
    stop_ticking = False

    async def _ticker() -> None:
        nonlocal ticks
        while not stop_ticking:
            ticks += 1
            await asyncio.sleep(0.01)

    ticker_task = asyncio.create_task(_ticker())
    try:
        # Session 1: completed after 25 min with 2 distraction nudges (+ 1 non-distraction ignored)
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Deep Work Phase 3"}))
        await bus.drain()
        await bus.publish(Event(topic="reaction.intent", payload={"is_distraction_nudge": True}))
        await bus.publish(Event(topic="reaction.intent", payload={"is_distraction_nudge": False}))
        await bus.publish(Event(topic="reaction.intent", payload={"is_distraction_nudge": True}))
        await bus.drain()

        now[0] += 25 * 60.0
        ticks_before = ticks
        await bus.publish(Event(topic="state.contract.cleared", payload={"completed": True}))
        await bus.drain()
        assert ticks > ticks_before + 2, "Event loop stalled during SQLite persistence!"

        # Session 2: interrupted by system.stopping + stop() -> must record ONCE as cancelled
        now[0] += 60.0
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Evening Reading"}))
        await bus.drain()
        now[0] += 10 * 60.0
        await bus.publish(Event(topic="reaction.intent", payload={"is_distraction_nudge": True}))
        await bus.publish(Event(topic="system.stopping"))
        await bus.drain()
        await recorder.stop()  # Must not double-record!

        sessions = store.list_focus_sessions(limit=20, now=now[0])
        assert len(sessions) == 2
        statuses = {s.goal: s for s in sessions}
        assert statuses["Deep Work Phase 3"].status == "completed"
        assert statuses["Deep Work Phase 3"].distraction_count == 2
        assert statuses["Evening Reading"].status == "cancelled"
        assert statuses["Evening Reading"].distraction_count == 1

        # Add an old completed session outside 7-day window and an active/ended_at=None session
        orig_record(
            goal="Old Session",
            started_at=now[0] - 10 * 86400.0,
            ended_at=now[0] - 10 * 86400.0 + 1800.0,
            status="completed",
            distraction_count=3,
        )
        orig_record(
            goal="Open-ended Completed",
            started_at=now[0] - 120.0,
            ended_at=None,
            status="completed",
            distraction_count=0,
        )

        summary = store.get_rolling_summary(days=7, now=now[0])
        assert summary.completed_sessions == 2  # Deep Work Phase 3 + Open-ended Completed
        assert summary.cancelled_sessions == 1  # Evening Reading
        assert summary.total_focus_minutes == pytest.approx(25.0, rel=1e-4)
        assert summary.total_distractions == 3

        # Session logs memories were recorded with system_observed provenance
        logs = store.list_memories(categories="session_logs")
        assert len(logs) == 2
        assert all(m.provenance == "system_observed" for m in logs)
    finally:
        stop_ticking = True
        await ticker_task
        for u in unsubs:
            u()
        await bus.shutdown()
        store.close()


# ---------------------------------------------------------------------------
# 7. Detached Viewer (ui/memory_viewer.py) & Overlay Tray Isolation (ui/overlay.py)
# ---------------------------------------------------------------------------


def test_memory_viewer_headless_qt(tmp_path: Path) -> None:
    from ui.memory_viewer import MemoryViewerWindow

    _get_qapp()
    now = [1_700_000_000.0]
    store = MemoryStore(
        db_path=tmp_path / "viewer.db",
        embedder=HashingEmbedder(dim=256),
        clock=lambda: now[0],
    )
    store.initialize()
    try:
        store.record_focus_session(
            goal="Write Phase 3 Tests",
            started_at=now[0] - 1800.0,
            ended_at=now[0],
            status="completed",
            distraction_count=0,
        )
        goal_mem = store.add_memory(
            category="goals",
            content="Ship Phase 3 hybrid memory cleanly",
            provenance="user_explicit",
            importance=9,
            now=now[0] - 600.0,
        )
        pref_mem = store.add_memory(
            category="preferences",
            content="Keep overlay RAM strictly under 60 MB",
            provenance="system_observed",
            importance=8,
            now=now[0] - 300.0,
        )

        window = MemoryViewerWindow(store, owns_store=False)
        try:
            # 1. Rolling 7-day banner
            banner_text = window.summary_label.text()
            assert "1 completed session" in banner_text
            assert "30 min focused" in banner_text

            # 2. All vs Category tab filtering
            assert {m.id for m in window.displayed_memories()} == {goal_mem.id, pref_mem.id}
            window.set_category_filter("goals")
            assert [m.id for m in window.displayed_memories()] == [goal_mem.id]
            window.set_category_filter(None)

            # 3. Live hybrid search without inflating last_accessed_at
            prev_access = goal_mem.last_accessed_at
            now[0] += 3600.0
            window.set_search_query("hybrid memory", immediate=True)
            search_ids = [m.id for m in window.displayed_memories()]
            assert goal_mem.id in search_ids
            assert store.get_memory(goal_mem.id).last_accessed_at == pytest.approx(prev_access)
            window.set_search_query("", immediate=True)

            # 4. Add memory (provenance="user_explicit")
            added = window.add_memory_entry(
                category="habits",
                content="Drink water after every pomodoro",
                importance=6,
            )
            assert added.provenance == "user_explicit"
            assert any(m.id == added.id for m in window.displayed_memories())

            # 5. Edit / Supersede + History Toggle + Edit disabled on superseded rows
            assert window.select_memory_by_id(goal_mem.id) is True
            assert window.edit_button.isEnabled() is True

            replaced = window.supersede_memory_entry(
                goal_mem.id,
                "Ship Phase 3 hybrid memory and viewer cleanly",
                importance=10,
            )
            assert replaced.provenance == "user_explicit"
            visible_ids = {m.id for m in window.displayed_memories()}
            assert replaced.id in visible_ids
            assert goal_mem.id not in visible_ids

            window.set_include_history(True)
            hist_ids = {m.id for m in window.displayed_memories()}
            assert {goal_mem.id, replaced.id}.issubset(hist_ids)

            assert window.select_memory_by_id(goal_mem.id) is True
            assert window.edit_button.isEnabled() is False  # superseded row cannot be re-superseded

            # 6. Forget (soft-delete) & Hard Purge
            assert window.forget_memory_entry(added.id) is True
            assert added.id not in {m.id for m in window.displayed_memories()}

            assert window.purge_memory_entry(pref_mem.id, confirm=False) is True
            assert store.get_memory(pref_mem.id) is None
        finally:
            window.close()

        # owns_store=False keeps store usable after window closes
        assert store.get_memory(replaced.id) is not None
    finally:
        store.close()


def test_overlay_rss_isolation_and_tray_viewer_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    overlay_path = PROJECT_ROOT / "ui" / "overlay.py"
    tree = ast.parse(overlay_path.read_text(encoding="utf-8"), filename=str(overlay_path))
    forbidden = {"ui.memory_viewer", "core.memory", "sqlite3", "sqlite_vec", "model2vec", "numpy"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"ui/overlay.py imported forbidden modules: {imported & forbidden}"

    # Verify in a fresh Python child process that importing ui.overlay loads 0 forbidden modules
    probe_code = (
        "import json, sys; "
        "import ui.overlay; "
        "bad = sorted(m for m in sys.modules if m == 'ui.memory_viewer' or m == 'core.memory' "
        "or m.startswith(('sqlite3', 'sqlite_vec', 'model2vec', 'numpy'))); "
        "print(json.dumps(bad))"
    )
    proc_probe = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=True,
    )
    assert proc_probe.stdout.strip() == "[]", f"Forbidden sys.modules loaded by ui.overlay: {proc_probe.stdout}"

    # Headless AvatarOverlay tray hook + subprocess launch & clean termination
    from ui.overlay import AvatarOverlay, WsClientWorker

    _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    db_file = tmp_path / "tray_viewer.db"
    cfg_file.write_text(
        f'[memory]\nenabled = true\ndb_path = "{db_file.as_posix()}"\nembedder_backend = "hash"\n',
        encoding="utf-8",
    )

    worker = WsClientWorker(ws_url="ws://127.0.0.1:0")
    overlay = AvatarOverlay(ws_worker=worker, config_path=cfg_file)
    try:
        actions = [a.text() for a in overlay._context_menu.actions()]
        assert "View / Edit Memories..." in actions

        # 1. Mocked Popen verifies exact CLI args and single-instance guard
        spawned_cmds: list[list[str]] = []

        class _DummyProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = cmd
                self.terminated = False

            def poll(self) -> int | None:
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int:
                return 0

        def _fake_popen(cmd: list[str], **_kwargs):
            spawned_cmds.append(cmd)
            return _DummyProc(cmd)

        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        overlay._on_open_memory_viewer()
        overlay._on_open_memory_viewer()  # second click while running must not duplicate
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][0] == sys.executable
        assert Path(spawned_cmds[0][1]).resolve() == (PROJECT_ROOT / "ui" / "memory_viewer.py").resolve()
        assert spawned_cmds[0][2:] == ["--config", str(cfg_file.resolve())]
        overlay._terminate_viewer()
        assert overlay._viewer_proc is None

        # 2. Real subprocess launch of ui/memory_viewer.py via _on_open_memory_viewer & clean teardown
        monkeypatch.undo()
        overlay._on_open_memory_viewer()
        child = overlay._viewer_proc
        assert child is not None
        time.sleep(0.8)
        assert child.poll() is None, f"Viewer subprocess exited unexpectedly with code {child.poll()}"
        overlay._terminate_viewer()
        assert overlay._viewer_proc is None
        assert child.poll() is not None
    finally:
        overlay._terminate_viewer()
        overlay._tray.hide()
        overlay.close()


# ---------------------------------------------------------------------------
# 8. Cosine Distance Relevance Gate & FTS5 Independence
# ---------------------------------------------------------------------------


def test_vec_distance_gate_rejects_gibberish_and_unrelated_keeps_semantic(tmp_path: Path) -> None:
    embedder = create_embedder("auto", local_files_only=True)
    if not isinstance(embedder, Model2VecEmbedder):
        pytest.skip("Model2Vec weights not cached locally; skipping potion-base-8M calibration regression test.")

    with (PROJECT_ROOT / "plugins.toml").open("rb") as fh:
        memory_cfg = tomllib.load(fh)["memory"]

    store = MemoryStore(db_path=tmp_path / "gate.db", embedder=embedder, config=memory_cfg)
    store.initialize()
    try:
        assert store.max_vec_distance == pytest.approx(0.88)
        study_mem = store.add_memory(
            category="goals",
            content="Working through a course module and tend to drift onto YouTube",
            provenance="user_explicit",
            importance=7,
        )

        assert store.retrieve_on_demand("kbdbsdc", touch_accessed=False) == []
        assert store.retrieve_on_demand("sourdough bread recipe", touch_accessed=False) == []

        hits = store.retrieve_on_demand("procrastinating on lectures", touch_accessed=False)
        assert len(hits) == 1
        assert hits[0].memory.id == study_mem.id
        assert hits[0].fts_rank is None
        assert hits[0].vec_rank == 1
    finally:
        store.close()


def test_fts5_independent_of_vec_gate_and_zero_norm_skips_vector(tmp_path: Path) -> None:
    class _OrthogonalAndZeroStubEmbedder:
        def __init__(self, dim: int = 256) -> None:
            self._dim = dim

        @property
        def name(self) -> str:
            return "stub-orth-zero-256"

        @property
        def dim(self) -> int:
            return self._dim

        def embed(self, text: str) -> list[float]:
            vec = [0.0] * self._dim
            if "zero_norm" in text:
                return vec
            if "ERR_4291" in text and "Exact error code" in text:
                vec[0] = 1.0
                return vec
            # Orthogonal unit vector (cosine distance = 1.0 > max_vec_distance)
            vec[1] = 1.0
            return vec

        def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
            return [self.embed(t) for t in texts]

    with pytest.raises(ValueError, match="max_vec_distance"):
        MemoryStore(db_path=tmp_path / "bad1.db", embedder=_OrthogonalAndZeroStubEmbedder(), config={"max_vec_distance": -0.1})
    with pytest.raises(ValueError, match="max_vec_distance"):
        MemoryStore(db_path=tmp_path / "bad2.db", embedder=_OrthogonalAndZeroStubEmbedder(), config={"max_vec_distance": 2.5})

    store = MemoryStore(
        db_path=tmp_path / "fts_indep.db",
        embedder=_OrthogonalAndZeroStubEmbedder(),
        config={"max_vec_distance": 0.88},
    )
    store.initialize()
    try:
        err_mem = store.add_memory(
            category="session_logs",
            content="Exact error code ERR_4291 on reconnect",
            provenance="system_observed",
            importance=6,
        )

        # Orthogonal vector distance = 1.0 (> 0.88), yet FTS5 still matches independently
        fts_hits = store.retrieve_on_demand("ERR_4291", touch_accessed=False)
        assert len(fts_hits) == 1
        assert fts_hits[0].memory.id == err_mem.id
        assert fts_hits[0].fts_rank == 1
        assert fts_hits[0].vec_rank is None

        # Neither FTS5 nor filtered sqlite-vec matches -> []
        assert store.retrieve_on_demand("unrelated_no_match", touch_accessed=False) == []

        # Zero-norm query vector skips vector branch cleanly; FTS5 still works when tokens match
        assert store.retrieve_on_demand("zero_norm_unmatched", touch_accessed=False) == []
        zero_fts = store.retrieve_on_demand("zero_norm ERR_4291", touch_accessed=False)
        assert len(zero_fts) == 1
        assert zero_fts[0].memory.id == err_mem.id
        assert zero_fts[0].fts_rank == 1
        assert zero_fts[0].vec_rank is None
    finally:
        store.close()
