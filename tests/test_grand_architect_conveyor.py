from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from core.bus import Event, EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine, _POLITICAL_SIGNAL_KINDS
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.rsi.conveyor import (
    ArchitectConveyorDaemon,
    ConveyorConfig,
    GrandArchitectProducer,
    is_invisible_bureaucracy_blueprint,
    title_similarity_jaccard,
)
from core.shades import GRAND_ARCHITECT_TOOLS, HeavenlyPrinciples
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.web_server import WorkbenchContext, build_workbench_app


class _FakeOrchestrator:
    def __init__(self, memory: MemoryStore, bus: EventBus) -> None:
        self.memory = memory
        self.bus = bus
        self.busy = False
        self.campaigns: list[dict[str, Any]] = []
        self._next_cid = 100

    def is_busy(self) -> bool:
        return self.busy

    def active_run_ids(self) -> tuple[int, ...]:
        return ()

    async def start_campaign(
        self,
        *,
        goal: str | None = None,
        max_items: int = 3,
        trigger_source: str = "grand_architect_conveyor",
        backlog_items: Any = (),
        precomputed_proposals: Any = (),
        thread_id: str = "default",
    ) -> dict[str, Any]:
        cid = self._next_cid
        self._next_cid += 1
        rec = {
            "campaign_id": cid,
            "goal": goal,
            "max_items": max_items,
            "trigger_source": trigger_source,
            "backlog_ids": [int(b["id"]) for b in backlog_items],
            "precomputed_count": len(precomputed_proposals),
            "precomputed_slugs": [p.slug for p in precomputed_proposals],
            "thread_id": thread_id,
        }
        self.campaigns.append(rec)
        return {"ok": True, "campaign_id": cid, "status": "running", "requested_count": max_items}


def _make_memory(tmp_path: Path) -> MemoryStore:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    return mem


def test_politics_exemption_and_dynamic_architect_crown_transfer(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    # Put Logos in censured + high resentment + over soft cap to verify full exemption
    hp._shades["reason"]["status"] = "censured"
    hp._shades["reason"]["resentment"] = 90
    hp._shades["reason"]["loyalty"] = 5
    hp._shades["reason"]["daily_used_tokens"] = 950_000
    hp._shades["life"]["status"] = "censured"
    hp._shades["life"]["resentment"] = 85

    orch = _FakeOrchestrator(mem, bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        bus=bus,
        memory=mem,
        rsi_orchestrator=orch,
    )
    conveyor = ArchitectConveyorDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=orch,
        heavenly_principles=hp,
        bus=bus,
        celestia_autonomy=auto,
        config=ConveyorConfig(architect_shade_id="reason", boot_resume_delay_s=0.0),
        state_path=tmp_path / "conveyor.json",
    )
    auto.set_architect_conveyor(conveyor)

    # Dispensation clears Logos censure on start
    asyncio.run(conveyor.start())
    try:
        assert hp.get_shade("reason")["status"] == "active"
        sigs = auto.collect_domain_signals("")
        reason_kinds = {s.get("kind") for s in sigs.get("reason", [])}
        assert not (reason_kinds & _POLITICAL_SIGNAL_KINDS)
        # Gremory must not target the politics-exempt Grand Architect for soft caps/oligarch alerts
        econ_summaries = " ".join(str(s.get("summary") or "") for s in sigs.get("economy", []))
        assert "Logos" not in econ_summaries

        # Transfer crown dynamically to Naberius (life) -> clears Naberius censure & exempts life
        conveyor.update_config(architect_shade_id="life")
        assert hp.get_shade("life")["status"] == "active"
        assert conveyor.is_architect_exempt("life") is True
        assert conveyor.is_architect_exempt("reason") is False

        # Verify read-only Grand Architect tool lane blocks mutating/political tools
        reg = ToolRegistry()
        for tname in ("fs_read", "rsi_backlog", "propose_parliament_bill", "fs_write"):
            reg.register(
                ToolSpec(
                    name=tname,
                    description=tname,
                    parameters={"type": "object", "properties": {}},
                    tier=ToolTier.READ_ONLY,
                    handler=lambda _a, _c: ToolResult(ok=True, output="ok", summary="ok"),
                )
            )
        scoped = hp.build_scoped_registry("life", reg, execution_source="grand_architect")
        allowed_names = {sp.name for sp in scoped.list_specs()}
        assert "fs_read" in allowed_names and "rsi_backlog" in allowed_names
        assert "propose_parliament_bill" not in allowed_names
        assert "fs_write" not in allowed_names
        assert "fs_read" in GRAND_ARCHITECT_TOOLS
    finally:
        asyncio.run(conveyor.stop())


def test_architect_producer_watermark_anti_janitor_and_revalidation(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    # Create target source files inside temp repo root so existence check passes
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    for rel in ("core/shades.py", "core/shade_conclave.py", "core/brain.py", "core/steward.py"):
        (tmp_path / rel).write_text("# placeholder\n", encoding="utf-8")

    fake_blueprints = {
        "blueprints": [
            {
                "slug": "celestia-alliance-memory-graph",
                "domain": "celestia",
                "priority": 9,
                "title": "Add Cross-Conclave Alliance Memory Graph in Celestia",
                "problem_statement": "Shades forget prior conclave betrayals across sessions.",
                "user_value": "Richer emergent Celestia politics and coalition continuity.",
                "proposed_architecture": "Persist alliance edges in core/shade_conclave.py and surface in Shade prompts.",
                "files_in_scope": ["core/shade_conclave.py", "tests/test_alliance_memory.py"],
                "acceptance_criteria": ["Alliance edges persist across restarts"],
            },
            {
                "slug": "janitor-isinstance-sweep",
                "domain": "celestia",
                "priority": 8,
                "title": "Harden input validation and add isinstance guards across core/shades.py",
                "problem_statement": "Add missing None guards and input validation checks.",
                "user_value": "Prevents bad input types.",
                "proposed_architecture": "Add isinstance and ValueError checks.",
                "files_in_scope": ["core/shades.py"],
                "acceptance_criteria": ["Rejects invalid types"],
            },
            {
                "slug": "steward-adaptive-focus-shield",
                "domain": "kiri_core",
                "priority": 8,
                "title": "Add Adaptive Deep-Focus Shield for Steward Interruptions",
                "problem_statement": "Steward rings during deep coding bursts.",
                "user_value": "Smarter proactive notifications during user coding focus.",
                "proposed_architecture": "Track active typing cadence in core/steward.py and defer low-priority alerts.",
                "files_in_scope": ["core/steward.py", "tests/test_focus_shield.py"],
                "acceptance_criteria": ["Deferrals work under heavy coding cadence"],
            },
        ]
    }

    producer = GrandArchitectProducer(
        repo_root=tmp_path,
        memory=mem,
        architect_runner=lambda **_kw: fake_blueprints,
    )

    res = asyncio.run(
        producer.stock_blueprints(
            architect_shade_id="reason",
            scope_mode="celestia_first",
            high_watermark=2,
            max_new_per_sweep=4,
        )
    )
    assert res["ok"] is True
    assert res["stocked"] == 2  # janitor-isinstance-sweep rejected by anti-janitor gate!
    assert any("janitor_rejected" in r for r in res["rejected"])

    # At watermark (2/2): subsequent sweep skips cleanly with zero work
    res2 = asyncio.run(
        producer.stock_blueprints(
            architect_shade_id="reason",
            scope_mode="celestia_first",
            high_watermark=2,
        )
    )
    assert res2["skipped"] is True and res2["reason"] == "pile_at_watermark"

    # Revalidation prunes blueprints whose target source file was deleted
    (tmp_path / "core/steward.py").unlink()
    reval = producer.revalidate_pile_against_head()
    assert reval["pruned"] == 1
    assert len(mem.list_rsi_backlog(status="open")) == 1


def test_perpetual_wave_drain_hot_swap_recovery_and_circuit_breakers(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    orch = _FakeOrchestrator(mem, bus)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    for rel in ("core/shades.py", "core/ouroboros.py", "core/foresight.py"):
        (tmp_path / rel).write_text("# placeholder\n", encoding="utf-8")

    # Seed 4 blueprints: #1, #2, #3 are file-disjoint; #4 overlaps #1 on core/shades.py
    def _seed_bp(title: str, slug: str, files: list[str], prio: int) -> dict[str, Any]:
        return mem.upsert_rsi_backlog_item(
            fingerprint=f"fp_{slug}",
            title=title,
            problem_statement=f"Upgrade {title}",
            source="grand_architect",
            priority=prio,
            suggested_files=files,
            evidence={
                "domain": "celestia",
                "strikes": 0,
                "blueprint": {
                    "slug": slug,
                    "title": title,
                    "problem_statement": f"Upgrade {title}",
                    "user_value": "Real Celestia capability upgrade",
                    "proposed_architecture": f"Implement {slug} cleanly with deterministic tests.",
                    "files_in_scope": files,
                    "acceptance_criteria": ["Unit tests pass"],
                },
            },
        )

    b1 = _seed_bp("Upgrade A", "upgrade-a", ["core/shades.py", "tests/test_a.py"], 10)
    b2 = _seed_bp("Upgrade B", "upgrade-b", ["core/ouroboros.py", "tests/test_b.py"], 9)
    b3 = _seed_bp("Upgrade C", "upgrade-c", ["core/foresight.py", "tests/test_c.py"], 8)
    b4 = _seed_bp("Upgrade D (overlaps A)", "upgrade-d", ["core/shades.py", "tests/test_d.py"], 7)

    # Simulate an orphaned in_progress item left behind by a hot-swap restart
    mem.update_rsi_backlog_item(b4["id"], status="in_progress")

    conveyor = ArchitectConveyorDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=orch,
        bus=bus,
        config=ConveyorConfig(
            enabled=True,
            auto_refill=False,
            auto_drain=True,
            max_parallel_per_wave=3,
            max_item_strikes=2,
            max_consecutive_failed_waves=3,
            post_wave_settle_s=0.01,
            boot_resume_delay_s=999.0,
        ),
        state_path=tmp_path / "conveyor.json",
    )

    async def _run_scenario() -> None:
        await conveyor.start()
        try:
            # Hot-swap recovery restored orphaned b4 back to open
            assert mem.get_rsi_backlog_item(b4["id"])["status"] == "open"

            # Wave 1 pops the 3 disjoint blueprints (#1, #2, #3) with precomputed proposals (skipping scout!)
            w1 = await conveyor.drain_next_wave()
            assert w1["ok"] is True
            assert w1["used_precomputed_blueprints"] is True
            assert set(w1["backlog_ids"]) == {b1["id"], b2["id"], b3["id"]}
            assert orch.campaigns[0]["precomputed_count"] == 3

            # Simulate Wave 1 finishing: b1 & b2 merged, b3 failed (Strike 1 -> returns to open!)
            cid1 = w1["campaign_id"]
            await conveyor._on_run_finished(Event(topic="rsi.run.finished", payload={"run_id": 1, "status": "merged", "backlog_id": b1["id"]}, source="test"))
            await conveyor._on_run_finished(Event(topic="rsi.run.finished", payload={"run_id": 2, "status": "merged", "backlog_id": b2["id"]}, source="test"))
            await conveyor._on_run_finished(Event(topic="rsi.run.finished", payload={"run_id": 3, "status": "failed", "backlog_id": b3["id"], "error": "pytest assertion failed"}, source="test"))
            await conveyor._on_campaign_finished(Event(topic="rsi.campaign.finished", payload={"campaign_id": cid1, "total_runs": 3, "merged_runs": 2, "failed_runs": 1}, source="test"))

            assert mem.get_rsi_backlog_item(b1["id"])["status"] == "resolved"
            assert mem.get_rsi_backlog_item(b2["id"])["status"] == "resolved"
            b3_after = mem.get_rsi_backlog_item(b3["id"])
            assert b3_after["status"] == "open"
            assert b3_after["evidence"]["strikes"] == 1

            # Wait briefly for post-wave auto-continuation -> Wave 2 automatically drains b3 & b4!
            await asyncio.sleep(0.08)
            assert len(orch.campaigns) == 2
            assert set(orch.campaigns[1]["backlog_ids"]) == {b3["id"], b4["id"]}

            # Strike 2 on b3 -> quarantined to status='blocked'
            await conveyor._on_run_finished(Event(topic="rsi.run.finished", payload={"run_id": 4, "status": "failed", "backlog_id": b3["id"], "error": "still failing"}, source="test"))
            assert mem.get_rsi_backlog_item(b3["id"])["status"] == "blocked"
            assert conveyor.items_quarantined_total == 1

            # 3 consecutive failed waves trip circuit breaker
            for idx in range(3):
                await conveyor._on_campaign_finished(Event(topic="rsi.campaign.finished", payload={"campaign_id": 900 + idx, "total_runs": 1, "merged_runs": 0, "failed_runs": 1}, source="test"))
            assert conveyor.circuit_breaker_tripped is True
            assert conveyor.is_auto_drain_active() is False

            # Reset breaker resumes loop
            conveyor.update_config(reset_circuit_breaker=True)
            assert conveyor.circuit_breaker_tripped is False
            assert conveyor.is_auto_drain_active() is True
        finally:
            await conveyor.stop()

    asyncio.run(_run_scenario())


def test_conveyor_web_api_endpoints(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    orch = _FakeOrchestrator(mem, bus)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    for rel in ("core/shades.py", "core/ouroboros.py", "core/foresight.py"):
        (tmp_path / rel).write_text("# placeholder\n", encoding="utf-8")

    class _DummyState:
        active_workspace_path = str(tmp_path)
        privacy_mode = False
        battery_low = False
        architect_conveyor: Any = None

    st = _DummyState()
    conveyor = ArchitectConveyorDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=orch,
        bus=bus,
        state=st,
        config=ConveyorConfig(architect_shade_id="reason", scope_mode="celestia_first", high_watermark=8),
        state_path=tmp_path / "conveyor.json",
    )
    st.architect_conveyor = conveyor

    item = mem.upsert_rsi_backlog_item(
        fingerprint="fp_api_1",
        title="Celestia UI Test Upgrade",
        problem_statement="Add badge",
        source="grand_architect",
        priority=8,
        suggested_files=["core/shades.py"],
        evidence={"domain": "celestia", "strikes": 2},
    )
    mem.update_rsi_backlog_item(item["id"], status="blocked")

    app = build_workbench_app(WorkbenchContext(memory=mem, bus=bus, state=st, rsi_orchestrator=orch))
    client = TestClient(app)

    r_ov = client.get("/api/ouroboros/overview")
    assert r_ov.status_code == 200
    conv_ov = r_ov.json()["darwinian"]["conveyor"]
    assert conv_ov["architect_shade_id"] == "reason"
    assert conv_ov["blocked_count"] == 1

    r_cfg = client.patch("/api/rsi/conveyor/config", json={"architect_shade_id": "life", "scope_mode": "celestia_only", "high_watermark": 6})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["conveyor"]["architect_shade_id"] == "life"
    assert r_cfg.json()["conveyor"]["scope_mode"] == "celestia_only"
    assert r_cfg.json()["conveyor"]["high_watermark"] == 6

    r_retry = client.post(f"/api/rsi/conveyor/items/{item['id']}", json={"action": "retry"})
    assert r_retry.status_code == 200
    assert r_retry.json()["conveyor"]["open_count"] == 1
    assert r_retry.json()["conveyor"]["blocked_count"] == 0


def test_legacy_rsi_backlog_migrates_blocked_constraint(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy_mem.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE rsi_backlog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'code_audit',
            priority INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
            status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'resolved', 'dismissed')),
            title TEXT NOT NULL,
            problem_statement TEXT NOT NULL DEFAULT '',
            suggested_files_json TEXT NOT NULL DEFAULT '[]',
            evidence_json TEXT NOT NULL DEFAULT '{}',
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            linked_run_id INTEGER NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO rsi_backlog (created_at, updated_at, fingerprint, title) VALUES ('2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'fp_old', 'Legacy Item')"
    )
    conn.commit()
    conn.close()

    mem = MemoryStore(db_path)
    mem.initialize()
    items = mem.list_rsi_backlog(status="open")
    assert len(items) == 1 and items[0]["title"] == "Legacy Item"
    upd = mem.update_rsi_backlog_item(items[0]["id"], status="blocked")
    assert upd is not None and upd["status"] == "blocked"


def test_anti_bureaucracy_and_jaccard_near_duplicate_filters(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "components" / "celestia" / "modules").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "shades.py").write_text("# shades\n", encoding="utf-8")
    (tmp_path / "core" / "web_server.py").write_text("# web\n", encoding="utf-8")
    (tmp_path / "web" / "src" / "components" / "celestia" / "modules" / "ThroneWorkspace.tsx").write_text(
        "export const X = 1;\n", encoding="utf-8"
    )

    # Verify Jaccard catches paraphrased duplicates (#13 vs #16)
    sim = title_similarity_jaccard(
        "Celestia Token Soft-Cap Guardian with Predictive Throttle",
        "Celestia Shade Token Budget Guardian with Predictive Throttle",
    )
    assert sim >= 0.45

    # Seed an existing open blueprint to test near-duplicate blocking
    mem.upsert_rsi_backlog_item(
        fingerprint="fp_existing_ui",
        title="Interactive Faction Rivalry Graph in Celestia Throne Room",
        problem_statement="Show live Shade alliances visually",
        source="grand_architect",
        priority=9,
        suggested_files=["web/src/components/celestia/modules/ThroneWorkspace.tsx"],
    )

    fake_batch = {
        "blueprints": [
            {
                "slug": "conclave-quorum-ledger",
                "domain": "celestia",
                "priority": 10,
                "title": "Celestia Shade Conclave Quorum Ledger & Handoff Courtesy",
                "problem_statement": "Enforce quorum checks",
                "user_value": "Internal governance tracking",
                "proposed_architecture": "Add quorum ledger class to core/shades.py",
                "files_in_scope": ["core/shades.py", "tests/test_q.py"],
            },
            {
                "slug": "throne-faction-rivalry-graph-v2",
                "domain": "celestia",
                "priority": 9,
                "title": "Interactive Celestia Throne Room Faction Rivalry Network Graph",
                "problem_statement": "Visualize alliances",
                "user_value": "Clickable rivalry map",
                "proposed_architecture": "Render SVG graph in ThroneWorkspace.tsx",
                "files_in_scope": ["web/src/components/celestia/modules/ThroneWorkspace.tsx", "tests/test_ui.py"],
            },
            {
                "slug": "live-throne-decree-timeline-ui",
                "domain": "celestia",
                "priority": 9,
                "title": "Live Throne Decree & Counterplay Timeline Visualizer",
                "problem_statement": "Users cannot see how Throne decrees shift Shade loyalty visually.",
                "user_value": "Interactive timeline in ThroneWorkspace showing decree impact & loyalty deltas.",
                "proposed_architecture": "Add compact timeline component in ThroneWorkspace.tsx + /api/celestia/decrees/timeline.",
                "files_in_scope": [
                    "web/src/components/celestia/modules/ThroneWorkspace.tsx",
                    "core/web_server.py",
                    "tests/test_decree_timeline.py",
                ],
            },
        ]
    }
    producer = GrandArchitectProducer(
        repo_root=tmp_path,
        memory=mem,
        architect_runner=lambda **_kw: fake_batch,
    )
    res = asyncio.run(producer.stock_blueprints(architect_shade_id="reason", high_watermark=8))
    assert res["ok"] is True
    assert res["stocked"] == 1
    assert any("bureaucracy_rejected:conclave-quorum-ledger" in r for r in res["rejected"])
    assert any("near_duplicate:throne-faction-rivalry-graph-v2" in r for r in res["rejected"])
    assert res["items"][0]["title"] == "Live Throne Decree & Counterplay Timeline Visualizer"


def test_self_cleaning_pile_prunes_resolved_duplicates_and_excess_blocked(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    (tmp_path / "web" / "src" / "components" / "celestia" / "modules").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "components" / "celestia" / "modules" / "ConclavesWorkspace.tsx").write_text(
        "export const C = 1;\n", encoding="utf-8"
    )
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "shades.py").write_text("# shades\n", encoding="utf-8")

    # Seed resolved backlog #17
    r17 = mem.upsert_rsi_backlog_item(
        fingerprint="fp_res_17",
        title="Conclave Drama Timeline & Intervention Effects",
        problem_statement="Timeline",
        source="grand_architect",
        priority=8,
        suggested_files=["web/src/components/celestia/modules/ConclavesWorkspace.tsx", "tests/test_conclave_drama_timeline.py"],
    )
    mem.update_rsi_backlog_item(r17["id"], status="resolved")

    # Seed duplicate open #24 sharing same title stem & test file
    d24 = mem.upsert_rsi_backlog_item(
        fingerprint="fp_dup_24",
        title="Conclave Drama Timeline & Intervention Effects Visualizer",
        problem_statement="Visualizer",
        source="grand_architect",
        priority=9,
        suggested_files=["web/src/components/celestia/modules/ConclavesWorkspace.tsx", "tests/test_conclave_drama_timeline.py"],
    )

    # Seed 5 blocked items to verify oldest 2 auto-sweep down to 3
    for i in range(5):
        b = mem.upsert_rsi_backlog_item(
            fingerprint=f"fp_blk_{i}",
            title=f"Blocked Spec {i}",
            problem_statement="Err",
            source="grand_architect",
            priority=7,
            suggested_files=["core/shades.py"],
        )
        mem.update_rsi_backlog_item(b["id"], status="blocked")

    producer = GrandArchitectProducer(repo_root=tmp_path, memory=mem)
    reval = producer.revalidate_pile_against_head()
    assert reval["pruned"] >= 3  # d24 + 2 oldest blocked items
    assert mem.get_rsi_backlog_item(d24["id"])["status"] == "dismissed"
    assert len(mem.list_rsi_backlog(status="blocked")) == 3

    fresh = producer._discover_fresh_repo_targets("core/shades.py")
    assert "web/src/components/celestia/modules/ConclavesWorkspace.tsx" in fresh["celestia_ui_fresh"]



