from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.bus import Event, EventBus
from core.episodic import create_open_loop
from core.indexer import KnowledgeIndexer
from core.learning import ExperienceEngine
from core.memory import MemoryStore
from core.ouroboros import _is_ephemeral_internal_playbook
from core.prompt_evolver import PromptEvolverEngine
from core.recall import TemporalRecallEngine
from core.rsi.athena.codebase_map import detect_echo_only_templates_in_source
from core.skills import SkillManager
from core.snapshots import CheckpointManager
from core.synapses.user_twin_tool_forge_synapse import UserTwinToolForgeSynapse
from core.tool_forge import ToolForge
from core.tools.registry import ToolContext, ToolRegistry
from core.user_twin import UserTwinEngine


def test_tool_forge_runtime_isolation_and_seed_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    seed_dir = tmp_path / "skills" / "forged_tools"
    seed_dir.mkdir(parents=True)
    seed_code = (
        "def run(args, ctx):\n"
        "    val = str((args or {}).get('x') or '')\n"
        "    return {'ok': True, 'upper': val.upper()}\n"
    )
    (seed_dir / "seed_upper.py").write_text(seed_code, encoding="utf-8")
    seed_reg_path = seed_dir / "_registry.json"
    seed_reg_path.write_text(
        json.dumps(
            {
                "version": 1,
                "tools": {
                    "seed_upper": {
                        "slug": "seed_upper",
                        "name": "forged_seed_upper",
                        "description": "Seed uppercase helper",
                        "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
                        "tier": "READ_ONLY",
                        "enabled": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    orig_seed_text = seed_reg_path.read_text(encoding="utf-8")

    reg = ToolRegistry()
    forge = ToolForge(reg)
    assert forge.forged_dir == Path("data/forged_tools")
    loaded = forge.load_all()
    assert "forged_seed_upper" in loaded["loaded"]

    # Forging a new runtime tool writes ONLY to data/forged_tools/, never skills/forged_tools/
    res = forge.forge_tool(
        name="word_count",
        description="Count words in text",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
        code="def run(args, ctx):\n    return {'ok': True, 'count': len(str((args or {}).get('text') or '').split())}\n",
        tier="READ_ONLY",
    )
    assert res["ok"] is True
    assert (Path("data/forged_tools/word_count.py")).is_file()
    assert not (seed_dir / "word_count.py").exists()
    assert seed_reg_path.read_text(encoding="utf-8") == orig_seed_text

    # Hollow pass stub rejected
    bad = forge.forge_tool(
        name="hollow_noop",
        description="Noop",
        parameters={"type": "object", "properties": {}},
        code="def run(args, ctx):\n    pass\n",
    )
    assert bad["ok"] is False
    assert bad["stage"] == "syntax"


def test_habit_synapse_non_echo_real_execution(tmp_path: Path) -> None:
    syn_src = Path("core/synapses/user_twin_tool_forge_synapse.py").read_text(encoding="utf-8")
    assert detect_echo_only_templates_in_source(syn_src) == []

    ws = tmp_path / "ws"
    (ws / "tests").mkdir(parents=True)
    target = ws / "widget.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    (ws / "tests" / "test_widget.py").write_text("def test_f(): pass\n", encoding="utf-8")

    reg = ToolRegistry()
    forge = ToolForge(reg, forged_dir=tmp_path / "forged")
    syn = UserTwinToolForgeSynapse()

    out = syn.maybe_forge_from_rule(
        {"text": "Always run targeted pytest before committing", "domain": "coding", "confirmations": 2},
        tool_forge=forge,
        registry=reg,
    )
    assert out["forged"] is True
    spec = reg.get(out["name"])
    assert spec is not None
    r_exists = asyncio.run(spec.handler({"target": "widget.py"}, ToolContext(active_workspace_path=str(ws), registry=reg)))
    r_missing = asyncio.run(spec.handler({"target": "missing.py"}, ToolContext(active_workspace_path=str(ws), registry=reg)))
    p_exists = json.loads(r_exists.output)
    p_missing = json.loads(r_missing.output)
    assert p_exists["target_exists"] is True
    assert p_exists["passed"] is True
    assert p_missing["target_exists"] is False
    assert p_missing["passed"] is False

    # Workflow sequence checks live registry availability
    for _ in range(2):
        seq_out = syn.observe_tool_sequence(
            [{"name": "forge_tool"}, {"name": "fs_read"}],  # blocked
            tool_forge=forge,
            registry=reg,
        )
        assert seq_out["ok"] is False
    syn.observe_tool_sequence([{"name": "fs_read"}, {"name": "code_search"}], tool_forge=forge, registry=reg)
    w_out = syn.observe_tool_sequence([{"name": "fs_read"}, {"name": "code_search"}], tool_forge=forge, registry=reg)
    assert w_out["forged"] is True
    w_spec = reg.get(w_out["name"])
    assert w_spec is not None
    wr = asyncio.run(w_spec.handler({"target": "widget.py"}, ToolContext(active_workspace_path=str(ws), registry=reg)))
    wp = json.loads(wr.output)
    assert wp["target_exists"] is True
    assert wp["ready"] is False
    assert set(wp["missing_steps"]) == {"fs_read", "code_search"}


def test_experience_engine_brain_trace_fixes_and_theater_quarantine(tmp_path: Path) -> None:
    eng = ExperienceEngine(tmp_path / "exp.db")
    try:
        # 1) Real brain.py trace schema (status="err", output_preview JSON, args_preview) MUST record learned_fixes
        brain_traces = [
            {
                "tool_name": "fs_read",
                "status": "err",
                "args_preview": '{"path": "missing.py"}',
                "summary": "File not found",
                "output_preview": json.dumps({"ok": False, "error": "FileNotFoundError: missing.py"}),
                "duration_ms": 20,
            },
            {
                "tool_name": "fs_read",
                "status": "ok",
                "args_preview": '{"path": "core/app.py"}',
                "summary": "ok",
                "output_preview": "def main(): pass",
                "duration_ms": 15,
            },
        ]
        res = eng.distill_turn_experience(
            "Inspect core/app.py and ignore cmp_93440de1 and mtg_829f8b6a",
            brain_traces,
            "<shade-stance stance=\"reluctant\"/> Fixed path for core/app.py and bill_23373523.",
            workspace_scope=str(tmp_path),
        )
        assert len(res["fixes"]) == 1
        assert "FileNotFoundError: missing.py" in res["fixes"][0]["error_signature"]
        names = {n["name"].lower() for n in res["entities"]}
        assert "cmp_93440de1" not in names
        assert "mtg_829f8b6a" not in names
        assert "bill_23373523" not in names
        # <shade-stance> stripped from playbook summary
        assert res["playbooks"] == [] or "<shade-" not in res["playbooks"][0]["summary"]

        # 2) Celestia theater turn MUST be completely quarantined
        theater_res = eng.distill_turn_experience(
            "[POLITICAL ESCALATION LANE | Step 2] Execute Accord mtg_4687f4fa",
            [
                {"tool_name": "propose_parliament_bill", "status": "ok", "args_preview": "{}", "duration_ms": 50},
                {"tool_name": "file_throne_complaint", "status": "ok", "args_preview": "{}", "duration_ms": 50},
            ],
            "<shade-stance stance=\"rebel\"/> Filed cmp_12345678.",
            workspace_scope=str(tmp_path),
        )
        assert theater_res.get("skipped") == "epistemic_quarantine"
        assert theater_res["playbooks"] == []
        assert theater_res["entities"] == []
    finally:
        eng.close()


def test_user_twin_platitude_rejection_and_stem_jaccard_dedup(tmp_path: Path) -> None:
    twin = UserTwinEngine(state_path=tmp_path / "twin.json")

    # Generic epistemic platitudes rejected
    assert twin.upsert_rule("Verify every claim before you speak.", domain="general")["skipped"] is True
    assert twin.upsert_rule("Validate every assertion before transmission.", domain="general")["skipped"] is True
    assert twin.upsert_rule("Maintain strict factual verification in all responses.", domain="general")["skipped"] is True
    assert twin.get_status()["rules"] == []

    # Concrete engineering & workflow preferences accepted and deduplicated via canonical stems
    r1 = twin.upsert_rule("Always run targeted pytest before committing code.", domain="coding")
    assert r1["ok"] is True
    r2 = twin.upsert_rule("Confirm targeted pytest tests before committing code.", domain="coding")
    assert r2["ok"] is True
    assert len(twin.get_status()["rules"]) == 1
    assert twin.get_status()["rules"][0]["confirmations"] == 2

    r3 = twin.upsert_rule("User communicates tersely and directly; keep replies crisp, action-first, and free of filler.", domain="general")
    r4 = twin.upsert_rule("User values proactive 'automation suggestion' assistance and approves it consistently.", domain="steward")
    assert r3["ok"] is True and r4["ok"] is True
    assert len(twin.get_status()["rules"]) == 3


@pytest.mark.asyncio
async def test_prompt_evolver_empirical_signal_gate(tmp_path: Path) -> None:
    ev = PromptEvolverEngine(tmp_path / "evo.db")
    ev.initialize()
    try:
        # Zero real trials + no lessons + require_empirical_signal=True -> skips mutation
        sk = await ev.evolve_domain("coding", require_empirical_signal=True, min_real_trials=3)
        assert sk["ok"] is True
        assert sk["skipped"] is True
        assert sk["reason"] == "awaiting_real_trials"
        assert ev.get_champion("coding")["generation"] == 0

        # Once real_trials >= 3 -> evolves normally
        for _ in range(3):
            ev.record_turn_outcome("coding", clean_win=True)
        ran = await ev.evolve_domain("coding", require_empirical_signal=True, min_real_trials=3)
        assert ran.get("skipped") is not True
        assert ran["challengers_evaluated"] >= 2
    finally:
        ev.close()


def test_ouroboros_and_skills_block_underscore_ids_and_theater(tmp_path: Path) -> None:
    assert _is_ephemeral_internal_playbook("Execute Accord mtg_85c77c7b step review", "")
    assert _is_ephemeral_internal_playbook("Handle cmp_93440de1 bill_23373523", "")
    assert _is_ephemeral_internal_playbook("Background agent task #9 Automation: Watch athena", "")
    assert _is_ephemeral_internal_playbook("POLITICAL ESCALATION LANE Step 2", "")
    assert not _is_ephemeral_internal_playbook("Release Smoke Verification", "release smoke pytest")

    sm = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty")
    blocked = sm.crystallize_from_pattern(
        name="SOP Execute Accord mtg_85c77c7b",
        description="Shade meeting flow",
        steps=["shade_meeting()", "file_throne_complaint()"],
    )
    assert blocked["ok"] is False
    assert "epistemic_quarantine" in blocked["error"]
    assert sm.list_skills() == []


def test_open_loop_jaccard_dedup(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    try:
        lp1 = create_open_loop(
            mem,
            topic="Edict legitimacy review",
            context_summary="Five edicts edict_0001-0005 were issued against all five shades in a single second with no standing charge in the ledger.",
            source_type="curiosity",
            source_trust="assistant_inferred",
            priority=7,
        )
        lp2 = create_open_loop(
            mem,
            topic="Observation: edict ledger legitimacy gap",
            context_summary="Five edicts edict_0001-0005 issued against all five shades in a single second with no standing charge in the ledger.",
            source_type="curiosity",
            source_trust="assistant_inferred",
            priority=7,
        )
        assert lp2["id"] == lp1["id"]
        assert len(mem.list_open_loops(statuses=("open", "surfaced"), limit=20)) == 1
    finally:
        mem.close()


def test_indexer_skips_lockfiles_and_nested_roots(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    sub = ws / "core"
    sub.mkdir(parents=True)
    (ws / "sibling.py").write_text("def keep_me() -> int:\n    return 42\n", encoding="utf-8")
    (sub / "mod.py").write_text("def compute(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    (ws / "package-lock.json").write_text('{"name":"lock","lockfileVersion":3}\n', encoding="utf-8")
    (ws / "~$template.docx").write_bytes(b"lock")

    idx = KnowledgeIndexer(tmp_path / "idx.db")
    idx.initialize()
    try:
        parent_res = idx.add_folder(ws, label="repo", kind="workspace")
        assert parent_res["index_stats"]["files_indexed"] == 2
        nested_res = idx.add_folder(sub, label="core", kind="workspace")
        assert nested_res.get("covered_by_parent") is True
        assert len(idx.list_folders()) == 1

        # Direct index_root() & index_file() on covered subpath MUST NOT add a nested folder or drop sibling.py
        (sub / "mod.py").write_text("def compute(x: int) -> int:\n    return x * 3\n", encoding="utf-8")
        sub_stats = idx.index_root(sub, kind="workspace")
        assert sub_stats["files_removed"] == 0
        assert len(idx.list_folders()) == 1
        (sub / "extra.py").write_text("def extra() -> str:\n    return 'ok'\n", encoding="utf-8")
        idx.index_file(sub / "extra.py", kind="workspace", root_path=sub)
        assert len(idx.list_folders()) == 1
        assert idx.get_status()["total_files"] == 3
    finally:
        idx.close()


def test_main_py_isolates_tool_forge_runtime_dir() -> None:
    main_src = Path("main.py").read_text(encoding="utf-8")
    assert 'forged_dir=PROJECT_ROOT / "data" / "forged_tools"' in main_src
    assert 'seed_dir=PROJECT_ROOT / "skills" / "forged_tools"' in main_src
    assert 'forged_dir=PROJECT_ROOT / "skills" / "forged_tools"' not in main_src


@pytest.mark.asyncio
async def test_checkpoint_auto_prune_and_recall_flicker_suppression(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    mgr = CheckpointManager(store_dir=tmp_path / "cps")
    (ws / "a.txt").write_text("v0", encoding="utf-8")
    manual = mgr.create_checkpoint(ws, label="manual keep", source="manual")
    assert manual["ok"] is True
    for i in range(18):
        (ws / "a.txt").write_text(f"v{i + 1}", encoding="utf-8")
        mgr.create_checkpoint(ws, label=f"auto {i}", source="celestia_auto")
    listed = mgr.list_checkpoints(ws, limit=50)
    assert len(listed) == 16  # 1 manual + 15 newest auto
    assert any(c["id"] == manual["checkpoint"]["id"] for c in listed)

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db", bus=bus)
    try:
        # Low-signal OS shell flicker dropped by bus listener
        bus.emit_nowait(Event(topic="sense.window.changed", payload={"app_name": "explorer.exe", "window_title": "Program Manager"}))
        bus.emit_nowait(Event(topic="sense.window.changed", payload={"app_name": "pythonw.exe", "window_title": "pythonw"}))
        await bus.drain()
        assert recall.get_timeline(limit=10) == []
        # Direct A <-> B <-> A toggle deduplicates within recent window
        r_a1 = recall.record_snapshot("window", "Code.exe — brain.py", app_name="Code.exe", window_title="brain.py", dedup_window_s=300.0)
        r_b1 = recall.record_snapshot("window", "chrome.exe — Docs", app_name="chrome.exe", window_title="Docs", dedup_window_s=300.0)
        r_a2 = recall.record_snapshot("window", "Code.exe — brain.py", app_name="Code.exe", window_title="brain.py", dedup_window_s=300.0)
        assert r_a1["deduped"] is False
        assert r_b1["deduped"] is False
        assert r_a2["deduped"] is True
    finally:
        recall.close()
        await bus.shutdown()
