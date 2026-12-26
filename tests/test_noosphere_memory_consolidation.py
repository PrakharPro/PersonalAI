from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from core.cognition.memory_consolidation import consolidate_and_supersede
from core.recall import TemporalRecallEngine, register_recall_tools
from core.tools.registry import ToolContext, ToolRegistry


def _iso_offset(*, hours: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    return dt.isoformat(timespec="milliseconds")


def test_empty_input_consolidation() -> None:
    report = consolidate_and_supersede([])
    assert report["active"] == []
    assert report["superseded"] == []
    assert report["records"] == []
    assert report["stats"] == {
        "input_count": 0,
        "active_count": 0,
        "superseded_count": 0,
        "stale_path_count": 0,
        "contradiction_count": 0,
        "clusters_merged": 0,
        "duplicates_compressed": 0,
    }


def test_urls_and_migration_notes_not_flagged_stale(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core/auth_v2.py").write_text("# v2\n", encoding="utf-8")

    records = [
        {
            "id": 1,
            "kind": "browser",
            "content": "Reference docs at https://docs.python.org/3/library/sqlite3.html",
            "created_at": _iso_offset(hours=2),
            "score": 0.9,
        },
        {
            "id": 2,
            "kind": "note",
            "content": "Migrated router from core/auth_legacy.py to core/auth_v2.py cleanly.",
            "created_at": _iso_offset(hours=1),
            "score": 0.85,
        },
        {
            "id": 3,
            "kind": "note",
            "content": "Inspect core/deleted_helper.py for retry logic.",
            "created_at": _iso_offset(hours=1),
            "score": 0.8,
        },
    ]

    report = consolidate_and_supersede(records, workspace_root=tmp_path, include_superseded=True)
    active_ids = {r["id"] for r in report["active"]}
    assert active_ids == {1, 2}
    assert len(report["superseded"]) == 1
    stale_rec = report["superseded"][0]
    assert stale_rec["id"] == 3
    assert stale_rec["supersede_reason"] == "missing_disk_path"
    assert "core/deleted_helper.py" in stale_rec["stale_paths"]
    # Input dicts were not mutated
    assert "superseded" not in records[0]


def test_40_plus_distractor_contradiction_and_causal_recall(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core/auth_v2.py").write_text("# active auth\n", encoding="utf-8")
    (tmp_path / "core/cache_engine.py").write_text("# active cache\n", encoding="utf-8")

    eng = TemporalRecallEngine(tmp_path / "recall.db", workspace_root=tmp_path)
    try:
        # 45 unrelated / partial-overlap distractor snapshots
        for i in range(45):
            eng.record_snapshot(
                "note",
                f"Distractor episode {i}: cache telemetry heartbeat metric_{i} nominal during auth check cycle {i}.",
                app_name="Monitor",
                created_at=_iso_offset(hours=10 + i * 0.05),
                dedup_window_s=0.0,
            )

        # Stale-path records referencing missing files on disk
        stale_auth = eng.record_snapshot(
            "note",
            "auth handler lives in core/auth_legacy.py for token parsing.",
            app_name="Code",
            created_at=_iso_offset(hours=6),
            dedup_window_s=0.0,
        )
        stale_router = eng.record_snapshot(
            "note",
            "cache router wired inside core/old_router.py middleware.",
            app_name="Code",
            created_at=_iso_offset(hours=5),
            dedup_window_s=0.0,
        )

        # Conflicting older vs newer factual claims
        old_auth_claim = eng.record_snapshot(
            "note",
            "auth_backend = legacy_cookie in core/auth_v2.py",
            app_name="Code",
            created_at=_iso_offset(hours=8),
            dedup_window_s=0.0,
        )
        new_auth_claim = eng.record_snapshot(
            "note",
            "auth_backend = jwt_ed25519 in core/auth_v2.py",
            app_name="Code",
            created_at=_iso_offset(hours=1),
            dedup_window_s=0.0,
        )

        old_port_claim = eng.record_snapshot(
            "note",
            "cache_port = 6379 for core/cache_engine.py",
            app_name="Code",
            created_at=_iso_offset(hours=7),
            dedup_window_s=0.0,
        )
        new_port_claim = eng.record_snapshot(
            "note",
            "cache_port = 6380 for core/cache_engine.py",
            app_name="Code",
            created_at=_iso_offset(hours=0.5),
            dedup_window_s=0.0,
        )

        # 4 near-duplicate episode snapshots forming a causal (symptom -> root_cause -> fix) chain + unique code
        ep1 = eng.record_snapshot(
            "terminal",
            "auth cache timeout error 503 during peak login burst; symptom: auth cache timeout 503",
            app_name="Terminal",
            created_at=_iso_offset(hours=3.0),
            dedup_window_s=0.0,
        )
        ep2 = eng.record_snapshot(
            "terminal",
            "auth cache timeout error 503 during peak login burst; root_cause: connection pool exhausted",
            app_name="Terminal",
            created_at=_iso_offset(hours=2.8),
            dedup_window_s=0.0,
        )
        ep3 = eng.record_snapshot(
            "terminal",
            "auth cache timeout error 503 during peak login burst; fix: increased pool limit to 64",
            app_name="Terminal",
            created_at=_iso_offset(hours=2.5),
            dedup_window_s=0.0,
        )
        ep4 = eng.record_snapshot(
            "terminal",
            "auth cache timeout error 503 during peak login burst; emitted ERR_POOL_429 on retry",
            app_name="Terminal",
            created_at=_iso_offset(hours=2.2),
            dedup_window_s=0.0,
        )

        # Query active consolidated recall
        hits = eng.search("auth_backend cache_port auth cache timeout", since_hours=48.0, limit=20)
        hit_ids = {h["id"] for h in hits}
        hit_contents = "\n".join(h["content"] for h in hits)

        # Stale paths and older contradicted facts must not appear in active hits
        assert stale_auth["id"] not in hit_ids
        assert stale_router["id"] not in hit_ids
        assert old_auth_claim["id"] not in hit_ids
        assert old_port_claim["id"] not in hit_ids

        # Newer non-conflicting facts must appear
        assert "jwt_ed25519" in hit_contents
        assert "6380" in hit_contents
        assert new_auth_claim["id"] in hit_ids
        assert new_port_claim["id"] in hit_ids

        # Near-duplicate episodes should be clustered into a single causal entry
        ep_ids = {ep1["id"], ep2["id"], ep3["id"], ep4["id"]}
        ep_hits = [h for h in hits if h["id"] in ep_ids]
        assert len(ep_hits) == 1
        cluster = ep_hits[0]
        assert cluster["cluster_size"] == 4
        assert set(cluster["source_ids"]) == ep_ids
        assert cluster["causal"]["symptom"]
        assert cluster["causal"]["root_cause"]
        assert cluster["causal"]["fix"]
        assert " -> " in cluster["causal_summary"]
        assert any("ERR_POOL_429" in sig for sig in cluster["unique_signals"])

        # Confirm include_superseded surfaces reasons and superseded_by pointers
        full = eng.search(
            "auth_backend cache_port core/auth_legacy.py core/old_router.py",
            since_hours=48.0,
            limit=30,
            include_superseded=True,
        )
        sup_by_id = {r["id"]: r for r in full if r.get("superseded")}
        assert old_auth_claim["id"] in sup_by_id
        assert sup_by_id[old_auth_claim["id"]]["supersede_reason"] == "newer_conflicting_record"
        assert sup_by_id[old_auth_claim["id"]]["superseded_by"] == new_auth_claim["id"]
        assert old_port_claim["id"] in sup_by_id
        assert sup_by_id[old_port_claim["id"]]["supersede_reason"] == "newer_conflicting_record"
        assert sup_by_id[old_port_claim["id"]]["superseded_by"] == new_port_claim["id"]
        assert stale_auth["id"] in sup_by_id
        assert sup_by_id[stale_auth["id"]]["supersede_reason"] == "missing_disk_path"

        # Raw history is NEVER deleted
        raw_timeline = eng.get_timeline(since_hours=48.0, limit=200)
        assert len(raw_timeline) == 45 + 2 + 4 + 4
    finally:
        eng.close()


def test_nonexistent_workspace_root_still_flags_missing_relative_paths(tmp_path: Path) -> None:
    missing_root = tmp_path / "does_not_exist"
    records = [
        {
            "id": 10,
            "kind": "note",
            "content": "Check core/missing_mod.py for handler registration.",
            "created_at": _iso_offset(hours=1),
            "score": 0.9,
        }
    ]
    report = consolidate_and_supersede(records, workspace_root=missing_root, include_superseded=True)
    assert report["active"] == []
    assert len(report["superseded"]) == 1
    assert report["superseded"][0]["supersede_reason"] == "missing_disk_path"
    assert "core/missing_mod.py" in report["superseded"][0]["stale_paths"]


async def test_recall_search_tool_uses_workspace_root_for_superseding(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core/live_service.py").write_text("# live\n", encoding="utf-8")

    # Engine defaults to a different cwd; tool context passes active_workspace_path=tmp_path
    eng = TemporalRecallEngine(tmp_path / "tool_recall.db", workspace_root=tmp_path / "other")
    reg = ToolRegistry()
    register_recall_tools(reg, eng)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    try:
        eng.record_snapshot("note", "service endpoint defined in core/live_service.py", app_name="Code")
        eng.record_snapshot("note", "service endpoint defined in core/gone_service.py", app_name="Code")

        res = await reg.execute("recall_search", {"query": "service endpoint", "limit": 10}, ctx)
        assert res.ok is True
        data = json.loads(res.output)
        assert data["count"] == 1
        assert "core/live_service.py" in data["results"][0]["content"]

        # Explicit workspace_root overrides ctx.active_workspace_path and include_superseded=True surfaces stale rows
        res_inc = await reg.execute(
            "recall_search",
            {
                "query": "service endpoint",
                "limit": 10,
                "workspace_root": str(tmp_path),
                "include_superseded": True,
            },
            ToolContext(active_workspace_path=""),
        )
        assert res_inc.ok is True
        data_inc = json.loads(res_inc.output)
        assert data_inc["count"] == 2
        sup = [r for r in data_inc["results"] if r.get("superseded")]
        assert len(sup) == 1
        assert "core/gone_service.py" in sup[0]["stale_paths"]

        # Schema exposes workspace_root and include_superseded
        spec = reg.get("recall_search")
        assert spec is not None
        props = spec.parameters["properties"]
        assert "workspace_root" in props
        assert "include_superseded" in props
    finally:
        eng.close()
