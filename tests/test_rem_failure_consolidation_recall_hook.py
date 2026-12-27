from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.cognition.rem_failure_consolidation_synapse import (
    build_avoidance_rem_marker,
    persist_avoidance_to_episodic,
)
from core.memory import HashingEmbedder, MemoryStore
from core.recall import TemporalRecallEngine


def _make_memory(tmp_path: Path, name: str, now_wall: float) -> MemoryStore:
    mem = MemoryStore(
        db_path=tmp_path / name,
        embedder=HashingEmbedder(dim=64),
        clock=lambda: now_wall,
    )
    mem.initialize()
    return mem


def test_repeated_tool_errors_persist_as_episodic_open_loops_with_rem_marker(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_repeat.db", now_wall)
    try:
        autopsy = FailureAutopsyEngine()
        err = {"tool": "read_config", "error": "KeyError: 'api_timeout_ms'"}
        autopsy.record_failure(err)
        rule = autopsy.record_failure(err)
        assert rule.occurrences == 2

        marker = build_avoidance_rem_marker(rule, now=now_dt)
        assert marker["consolidated"] is True
        assert marker["salience"] > 0.0
        assert marker["cluster_size"] == 2
        assert marker["causal_slots"] == 3
        assert len(marker["episode_key"]) == 12

        report = persist_avoidance_to_episodic(
            query="read_config api_timeout_ms",
            autopsy_engine=autopsy,
            memory_store=mem,
            now=now_dt,
        )
        assert report["persisted_count"] == 1
        assert report["checked_rules"] == 1
        assert len(report["surfaced_rules"]) == 1
        surfaced = report["surfaced_rules"][0]
        assert surfaced["kind"] == "avoidance_rule"
        assert surfaced["rem_consolidated"] is True
        assert surfaced["rule_id"] == rule.rule_id

        loops = mem.list_open_loops(statuses=("open", "surfaced"), limit=10)
        assert len(loops) == 1
        lp = loops[0]
        assert lp["source_type"] == "diary"
        assert lp["source_trust"] == "system_observed"
        assert lp["topic"].startswith("Avoid read_config/KeyError:")
        assert f"[rem:{marker['episode_key']}" in lp["context_summary"]
    finally:
        mem.close()


def test_user_correction_persists_immediately_as_user_explicit(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_user_corr.db", now_wall)
    try:
        autopsy = FailureAutopsyEngine()
        rule = autopsy.record_user_correction(
            "Always pass encoding='utf-8' when opening yaml files",
            tool_name="read_yaml",
        )
        assert rule.occurrences == 1
        assert rule.source_kind == "user_correction"

        report = persist_avoidance_to_episodic(
            query="read_yaml utf-8",
            autopsy_engine=autopsy,
            memory_store=mem,
            now=now_dt,
        )
        assert report["persisted_count"] == 1
        loops = mem.list_open_loops(statuses=("open", "surfaced"), limit=10)
        assert len(loops) == 1
        assert loops[0]["source_type"] == "user_chat"
        assert loops[0]["source_trust"] == "user_explicit"
    finally:
        mem.close()


def test_single_unverified_overbroad_and_pruned_rules_are_skipped(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_filter.db", now_wall)
    try:
        autopsy = FailureAutopsyEngine()
        single = autopsy.record_failure({"tool": "fetch_url", "error": "TimeoutError: slow_endpoint"})
        assert single.occurrences == 1
        assert single.verified is False

        overbroad = autopsy.record_failure({"tool": "shell_exec", "error": "ValueError: bad_flag"})
        overbroad.occurrences = 3
        overbroad.overbroad = True

        pruned = autopsy.record_failure({"tool": "write_file", "error": "PermissionError: locked_dir"})
        pruned.occurrences = 4
        pruned.status = "pruned"

        report = persist_avoidance_to_episodic(
            query="fetch_url shell_exec write_file",
            autopsy_engine=autopsy,
            memory_store=mem,
            now=now_dt,
        )
        assert report["persisted_count"] == 0
        assert report["surfaced_rules"] == []
        assert mem.list_open_loops(statuses=("open", "surfaced"), limit=10) == []
    finally:
        mem.close()


def test_repeated_recall_queries_deduplicate_open_loops(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_dedup.db", now_wall)
    recall = TemporalRecallEngine(
        tmp_path / "recall_dedup.db",
        memory_store=mem,
    )
    try:
        autopsy = FailureAutopsyEngine()
        err = {"tool": "parse_payload", "error": "JSONDecodeError: trailing_comma"}
        autopsy.record_failure(err)
        autopsy.record_failure(err)
        recall._autopsy_engine = autopsy
        recall.record_snapshot("terminal", "parse_payload failed with trailing_comma")

        res1 = recall.retrieve_context("parse_payload trailing_comma", now=now_dt)
        res2 = recall.retrieve_context("parse_payload trailing_comma", now=now_dt)
        assert any(item.get("kind") == "avoidance_rule" for item in res1)
        assert any(item.get("kind") == "avoidance_rule" for item in res2)

        loops = mem.list_open_loops(statuses=("open", "surfaced"), limit=10)
        assert len(loops) == 1
    finally:
        recall.close()
        mem.close()


def test_recall_surfaces_persisted_avoidance_rules_across_sessions(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_cross_session.db", now_wall)
    autopsy_session_1 = FailureAutopsyEngine()
    recall_session_1 = TemporalRecallEngine(
        tmp_path / "recall_s1.db",
        memory_store=mem,
        autopsy_engine=autopsy_session_1,
    )
    autopsy_session_2 = FailureAutopsyEngine()
    recall_session_2 = TemporalRecallEngine(
        tmp_path / "recall_s2.db",
        memory_store=mem,
        autopsy_engine=autopsy_session_2,
    )
    try:
        err = {"tool": "open_db", "error": "FileNotFoundError: settings_prod.db"}
        autopsy_session_1.record_failure(err)
        autopsy_session_1.record_failure(err)
        recall_session_1.record_snapshot("terminal", "open_db missing settings_prod.db")

        s1_hits = recall_session_1.retrieve_context("settings_prod.db open_db", now=now_dt)
        assert any(h.get("kind") == "avoidance_rule" and not h.get("persisted_from_episodic") for h in s1_hits)

        # Fresh session with empty FailureAutopsyEngine still surfaces rule from episodic memory
        assert len(autopsy_session_2._rules) == 0
        recall_session_2.record_snapshot("terminal", "trying open_db settings_prod.db again")
        s2_hits = recall_session_2.search("settings_prod.db open_db")
        persisted_hits = [
            h for h in s2_hits if h.get("kind") == "avoidance_rule" and h.get("persisted_from_episodic")
        ]
        assert len(persisted_hits) == 1
        assert persisted_hits[0]["tool_name"] == "open_db"
        assert persisted_hits[0]["error_type"] == "FileNotFoundError"
        assert persisted_hits[0]["rem_consolidated"] is True
    finally:
        recall_session_1.close()
        recall_session_2.close()
        mem.close()


def test_reentrancy_safe_when_autopsy_queries_recall_engine(tmp_path: Path) -> None:
    now_wall = 1_797_300_000.0
    mem = _make_memory(tmp_path, "rem_fail_reentrant.db", now_wall)
    recall = TemporalRecallEngine(tmp_path / "recall_reentrant.db", memory_store=mem)
    try:
        autopsy = FailureAutopsyEngine(recall_engine=recall)
        recall._autopsy_engine = autopsy
        recall.record_snapshot("terminal", "AttributeError on widget_cache missing refresh")

        err = {"tool": "sync_ui", "error": "AttributeError: widget_cache"}
        autopsy.record_failure(err)
        rule = autopsy.record_failure(err)
        assert rule.occurrences == 2
        assert rule.recall_trace.get("matched_count", 0) >= 1

        hits = recall.search("widget_cache AttributeError")
        assert any(h.get("kind") == "avoidance_rule" for h in hits)
        loops = mem.list_open_loops(statuses=("open", "surfaced"), limit=10)
        assert len(loops) == 1
    finally:
        recall.close()
        mem.close()


def test_recall_hook_merge_failure_logs_warning_and_preserves_surfaced_avoidance(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_merge_err.db", now_wall)
    autopsy = FailureAutopsyEngine()
    recall = TemporalRecallEngine(
        tmp_path / "recall_merge_err.db",
        memory_store=mem,
        autopsy_engine=autopsy,
    )
    try:
        err = {"tool": "load_schema", "error": "ValueError: invalid_schema_version"}
        autopsy.record_failure(err)
        autopsy.record_failure(err)
        recall.record_snapshot("terminal", "load_schema ValueError invalid_schema_version")

        def _boom(*_args, **_kwargs):
            raise RuntimeError("merge boom")

        monkeypatch.setattr(
            "core.recall.rem_failure_consolidation_synapse.merge_surfaced_avoidance",
            _boom,
        )
        with caplog.at_level("WARNING", logger="kiri.recall"):
            hits = recall.retrieve_context("load_schema invalid_schema_version", now=now_dt)

        assert any("merge boom" in rec.message for rec in caplog.records if rec.levelname == "WARNING")
        assert recall._last_avoidance_report["ok"] is False
        assert "merge boom" in recall._last_avoidance_report["error"]
        assert any(item.get("kind") == "avoidance_rule" for item in hits)
        fb = hits[0]["rem_avoidance_fallback"]
        assert "merge boom" in fb["error"]
        assert len(fb["persisted_loops"]) == 1
        assert len(fb["markers"]) == 1
    finally:
        recall.close()
        mem.close()


def test_recall_hook_persist_failure_logs_warning_and_attaches_fallback_metadata(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    now_wall = 1_797_300_000.0
    now_dt = datetime.fromtimestamp(now_wall, tz=timezone.utc)
    mem = _make_memory(tmp_path, "rem_fail_persist_err.db", now_wall)
    autopsy = FailureAutopsyEngine()
    recall = TemporalRecallEngine(
        tmp_path / "recall_persist_err.db",
        memory_store=mem,
        autopsy_engine=autopsy,
    )
    try:
        err = {"tool": "sync_index", "error": "TimeoutError: index_lock_timeout"}
        autopsy.record_failure(err)
        autopsy.record_failure(err)
        recall.record_snapshot("terminal", "sync_index TimeoutError index_lock_timeout")

        # Prime _last_avoidance_report with valid persisted_loops and markers
        ok_hits = recall.retrieve_context("sync_index index_lock_timeout", now=now_dt)
        assert any(item.get("kind") == "avoidance_rule" for item in ok_hits)
        assert len(recall._last_avoidance_report["persisted_loops"]) == 1
        assert len(recall._last_avoidance_report["markers"]) == 1

        def _boom(*_args, **_kwargs):
            raise RuntimeError("persist boom")

        monkeypatch.setattr(
            "core.recall.rem_failure_consolidation_synapse.persist_avoidance_to_episodic",
            _boom,
        )
        with caplog.at_level("WARNING", logger="kiri.recall"):
            fb_hits = recall.retrieve_context("sync_index index_lock_timeout", now=now_dt)

        assert any("persist boom" in rec.message for rec in caplog.records if rec.levelname == "WARNING")
        assert recall._last_avoidance_report["ok"] is False
        assert "persist boom" in recall._last_avoidance_report["error"]
        assert len(fb_hits) >= 1
        fb = fb_hits[0]["rem_avoidance_fallback"]
        assert "persist boom" in fb["error"]
        assert len(fb["persisted_loops"]) == 1
        assert len(fb["markers"]) == 1
    finally:
        recall.close()
        mem.close()
