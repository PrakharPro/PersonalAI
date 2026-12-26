from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.bus import Event, EventBus
from core.foresight import ForesightEngine
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder
from core.synapses.foresight_indexer_synapse import (
    ForesightIndexerSynapse,
    extract_candidate_file_paths,
    foresight_indexer_synapse,
)


def _seed_workspace(root: Path) -> dict[str, Path]:
    (root / "core").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)

    alpha = root / "core" / "alpha_engine.py"
    alpha.write_text(
        "class AlphaEngine:\n"
        "    \"\"\"Predictive resonance stabilizer for tests.\"\"\"\n\n"
        "    def compute_resonance_score(self, factor: float) -> float:\n"
        "        return round(factor * 3.14159, 4)\n",
        encoding="utf-8",
    )

    beta = root / "core" / "beta_router.py"
    beta.write_text(
        "def route_quantum_signal(payload: str) -> str:\n"
        "    return f'routed:{payload}'\n",
        encoding="utf-8",
    )

    guide = root / "docs" / "architecture.md"
    guide.write_text(
        "# Architecture Notes\n\n"
        "The AlphaEngine cooperates with beta_router for low-latency dispatch.\n",
        encoding="utf-8",
    )

    env_file = root / ".env"
    env_file.write_text("SECRET_KEY=do_not_index\n", encoding="utf-8")

    ignored = root / "node_modules" / "pkg" / "index.js"
    ignored.write_text("export function ignored() { return 1; }\n", encoding="utf-8")

    return {"alpha": alpha, "beta": beta, "guide": guide, "env": env_file, "ignored": ignored}


def _extra_alpha_candidate() -> list[dict[str, Any]]:
    return [
        {
            "slug": "alpha-resonance-upgrade",
            "domain": "celestia",
            "priority": 10,
            "title": "Upgrade AlphaEngine resonance stabilizer",
            "problem_statement": "Latency spike in core/alpha_engine.py.",
            "user_value": "Faster anticipatory scoring.",
            "proposed_architecture": "Refine AlphaEngine in core/alpha_engine.py and document in docs/architecture.md.",
            "files_in_scope": ["core/alpha_engine.py", "docs/architecture.md"],
            "acceptance_criteria": ["Resonance score stays bounded"],
        }
    ]


def _horizon_context() -> dict[str, Any]:
    return {
        "scope_mode": "celestia_first",
        "recent_merged_runs": [],
        "existing_pile": [],
        "blackboard_open_items": [
            {
                "id": "bb_alpha_01",
                "kind": "directive",
                "priority": "high",
                "title": "Harden AlphaEngine resonance calculation",
                "body": "Review core/alpha_engine.py and docs/architecture.md for edge cases.",
                "status": "open",
            }
        ],
    }


def test_extract_candidate_file_paths_filters_and_deduplicates(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    files = _seed_workspace(ws)
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")

    candidates = [
        {
            "files_in_scope": [
                "core/alpha_engine.py",
                ".env",
                "../outside.py",
                "node_modules/pkg/index.js",
                "core/does_not_exist.py",
            ],
            "files": ["core/alpha_engine.py"],
            "suggested_files": ["docs/architecture.md"],
            "rationale": "Check core/beta_router.py and core/alpha_engine.py before editing.",
        }
    ]

    extracted = extract_candidate_file_paths(candidates, workspace_root=ws, max_files=10)
    assert extracted == [
        files["alpha"].resolve(),
        files["guide"].resolve(),
        files["beta"].resolve(),
    ]

    capped = extract_candidate_file_paths(candidates, workspace_root=ws, max_files=2)
    assert capped == [files["alpha"].resolve(), files["guide"].resolve()]


def test_get_upgrade_candidates_prewarms_indexer_and_emits_events(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)

    indexer = KnowledgeIndexer(tmp_path / "index.db", embedder=HashingEmbedder(dim=64))
    bus = EventBus()
    received: list[Event] = []
    bus.subscribe("synapse.foresight_indexer.prewarmed", lambda ev: received.append(ev))
    bus.subscribe("foresight.horizon.scanned", lambda ev: received.append(ev))
    engine = ForesightEngine(tmp_path / "foresight.db", bus=bus)

    async def _run() -> list[dict[str, Any]]:
        cands = engine.get_upgrade_candidates(
            _horizon_context(),
            extra_candidates=_extra_alpha_candidate(),
            indexer=indexer,
            repo_root=ws,
            bus=bus,
            limit=3,
        )
        await bus.drain()
        return cands

    try:
        assert indexer.get_status()["total_chunks"] == 0
        assert not indexer._vec_cache

        candidates = asyncio.run(_run())
        assert candidates

        report = engine._last_prewarm
        assert report is not None
        assert report["status"] == "prewarmed"
        assert report["files_indexed"] >= 1
        assert report["chunks_ready"] >= 1
        assert report["vector_cache_warmed"] is True

        status = indexer.get_status()
        assert status["total_chunks"] >= 1
        assert len(indexer._vec_cache) >= 1

        hits = indexer.search("compute_resonance_score AlphaEngine", workspace_path=ws, top_k=5)
        assert hits
        assert any("alpha_engine.py" in str(h["file_path"]) for h in hits)

        topics = [ev.topic for ev in received]
        assert "synapse.foresight_indexer.prewarmed" in topics
        assert "foresight.horizon.scanned" in topics
        horizon_ev = next(ev for ev in received if ev.topic == "foresight.horizon.scanned")
        assert horizon_ev.payload["prewarm"]["status"] == "prewarmed"
    finally:
        engine.close()
        indexer.close()


def test_prewarm_is_idempotent_and_refreshes_modified_file(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    files = _seed_workspace(ws)
    indexer = KnowledgeIndexer(tmp_path / "index.db", embedder=HashingEmbedder(dim=64))
    synapse = ForesightIndexerSynapse()
    cands = [{"files_in_scope": ["core/alpha_engine.py"]}]

    try:
        first = synapse.prewarm_candidates(cands, indexer=indexer, workspace_root=ws)
        assert first["status"] == "prewarmed"
        assert first["files_indexed"] == 1
        assert first["chunks_ready"] >= 1

        second = synapse.prewarm_candidates(cands, indexer=indexer, workspace_root=ws)
        assert second["status"] == "prewarmed"
        assert second["files_indexed"] == 0
        assert second["files_skipped"] == 1
        assert second["chunks_ready"] == first["chunks_ready"]

        files["alpha"].write_text(
            "class AlphaEngine:\n"
            "    def compute_resonance_score(self, factor: float) -> float:\n"
            "        return factor * 9.9999\n\n"
            "    def hyperflux_sentinel_token(self) -> str:\n"
            "        return 'fresh_warm_chunk'\n",
            encoding="utf-8",
        )
        # Ensure mtime_ns changes reliably across fast filesystems
        st = files["alpha"].stat()
        import os

        os.utime(files["alpha"], ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

        third = synapse.prewarm_candidates(cands, indexer=indexer, workspace_root=ws)
        assert third["status"] == "prewarmed"
        assert third["files_indexed"] == 1

        hits = indexer.search("hyperflux_sentinel_token", workspace_path=ws, top_k=3)
        assert hits
        assert any("hyperflux_sentinel_token" in str(h["content"]) for h in hits)
    finally:
        indexer.close()


class _MockRecallEngine:
    def get_timeline(self, *, since_hours: float = 8.0, limit: int = 18) -> list[dict[str, Any]]:
        return [
            {
                "kind": "terminal",
                "window_title": "pytest core/beta_router.py",
                "content": "ValueError: route_quantum_signal failed in core/beta_router.py",
            },
            {
                "kind": "browser",
                "window_title": "Docs for core/beta_router.py",
                "url": "https://example.local/docs",
                "content": "See core/beta_router.py for routing contract.",
            },
        ]


def test_foresight_predict_prewarms_referenced_workspace_file(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)

    indexer = KnowledgeIndexer(tmp_path / "index.db", embedder=HashingEmbedder(dim=64))
    engine = ForesightEngine(tmp_path / "foresight.db")

    try:
        payload = engine.predict(ws, recall_engine=_MockRecallEngine(), indexer=indexer, limit=5)
        assert "prewarm" in payload
        assert payload["prewarm"]["status"] == "prewarmed"
        assert payload["prewarm"]["chunks_ready"] >= 1

        hits = indexer.search("route_quantum_signal", workspace_path=ws, top_k=3)
        assert hits
        assert any("beta_router.py" in str(h["file_path"]) for h in hits)
    finally:
        engine.close()
        indexer.close()


def test_graceful_degradation_and_chunk_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)
    cands = [{"files_in_scope": ["core/alpha_engine.py", "docs/architecture.md"]}]

    skipped = foresight_indexer_synapse(cands, indexer=None, workspace_root=ws)
    assert skipped["status"] == "skipped_no_indexer"
    assert skipped["chunks_ready"] == 0
    assert len(skipped["target_files"]) == 2

    fallback = foresight_indexer_synapse(cands, indexer=None, workspace_root=ws, chunk_fallback=True)
    assert fallback["status"] == "chunked_only"
    assert fallback["chunks_ready"] >= 2
    assert len(fallback["warmed_files"]) == 2

    class _BrokenIndexer:
        def prewarm_files(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("boom")

    engine = ForesightEngine(tmp_path / "foresight.db")
    try:
        res = engine.get_upgrade_candidates(
            _horizon_context(),
            extra_candidates=_extra_alpha_candidate(),
            indexer=_BrokenIndexer(),
            repo_root=ws,
            limit=2,
        )
        assert res
        last = engine.get_last_prewarm()
        assert last is not None
        assert last["status"] == "failed"
        assert last["attempts"] == 2
        assert "RuntimeError: boom" in last["error"]
    finally:
        engine.close()


def test_synapse_bounded_retry_recovers_on_second_attempt(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)
    cands = [{"files_in_scope": ["core/alpha_engine.py"]}]

    class _FlakyIndexer:
        def __init__(self) -> None:
            self.calls = 0

        def prewarm_files(self, files: list[Path], **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient sqlite busy")
            return {
                "files_indexed": len(files),
                "files_skipped": 0,
                "chunks_ready": 3,
                "warmed_files": [str(f) for f in files],
                "vector_cache_warmed": True,
            }

    synapse = ForesightIndexerSynapse()
    flaky = _FlakyIndexer()
    report = synapse.prewarm_candidates(
        cands,
        indexer=flaky,
        workspace_root=ws,
        max_attempts=2,
        retry_backoff_s=0.0,
    )
    assert flaky.calls == 2
    assert report["status"] == "prewarmed"
    assert report["attempts"] == 2
    assert report["chunks_ready"] == 3
    assert synapse.total_failures == 0
    assert len(synapse.dead_letters) == 0


def test_synapse_dead_letter_warning_and_failed_event(tmp_path: Path, caplog: Any) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)
    cands = [{"files_in_scope": ["core/alpha_engine.py"]}]
    bus = EventBus()
    received: list[Event] = []
    bus.subscribe("synapse.foresight_indexer.failed", lambda ev: received.append(ev))

    class _AlwaysBrokenIndexer:
        def __init__(self) -> None:
            self.calls = 0

        def prewarm_files(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            raise RuntimeError("disk offline")

    synapse = ForesightIndexerSynapse()
    broken = _AlwaysBrokenIndexer()

    async def _run() -> dict[str, Any]:
        rep = synapse.prewarm_candidates(
            cands,
            indexer=broken,
            workspace_root=ws,
            max_attempts=2,
            retry_backoff_s=0.0,
            bus=bus,
        )
        await bus.drain()
        return rep

    with caplog.at_level("WARNING", logger="kiri.synapses.foresight_indexer"):
        report = asyncio.run(_run())

    assert broken.calls == 2
    assert report["status"] == "failed"
    assert report["attempts"] == 2
    assert report["error"] == "RuntimeError: disk offline"
    assert report["dead_letter_count"] == 1
    assert synapse.total_failures == 1
    assert len(synapse.dead_letters) == 1
    assert any("prewarm failed after 2 attempt(s)" in rec.message for rec in caplog.records)
    assert any(ev.topic == "synapse.foresight_indexer.failed" for ev in received)


def test_predict_event_and_getter_expose_prewarm_payload(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_workspace(ws)
    indexer = KnowledgeIndexer(tmp_path / "index.db", embedder=HashingEmbedder(dim=64))
    bus = EventBus()
    received: list[Event] = []
    bus.subscribe("foresight.predictions.updated", lambda ev: received.append(ev))
    engine = ForesightEngine(tmp_path / "foresight.db", bus=bus)

    async def _run() -> dict[str, Any]:
        payload = engine.predict(ws, recall_engine=_MockRecallEngine(), indexer=indexer, bus=bus, limit=5)
        await bus.drain()
        return payload

    try:
        payload = asyncio.run(_run())
        assert payload["prewarm"]["status"] == "prewarmed"
        assert engine.get_last_prewarm() == payload["prewarm"]
        assert received
        assert received[0].payload["prewarm"]["status"] == "prewarmed"
    finally:
        engine.close()
        indexer.close()
