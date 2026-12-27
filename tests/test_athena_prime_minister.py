from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from typing import Any

from starlette.testclient import TestClient

from core.bus import EventBus
from core.memory import MemoryStore
from core.rsi.agy_session import AgyTurnResult
from core.rsi.analyzer import RSIProposal
from core.rsi.athena import (
    AthenaChancelleryConfig,
    AthenaChancelleryDaemon,
    AthenaPRReviewer,
    PRReviewConfig,
    UpgradeCabinetSummitRunner,
    classify_engineering_track,
    compute_track_quotas,
    inspect_diff_engineering_gates,
    scan_codebase_health,
)
from core.rsi.orchestrator import RSIOrchestrator
from core.rsi.verifier import RSIVerifier, VerificationReport
from core.web_server import WorkbenchContext, build_workbench_app


def _make_memory(tmp_path: Path) -> MemoryStore:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    return mem


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@local")


def test_codebase_health_map_monoliths_islands_collisions_and_track_quotas(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)

    # 2,050-line monolith with one wired function and one zero-caller island function
    filler = "\n".join(f"X_{i} = {i}" for i in range(2040))
    (tmp_path / "core" / "giant_mod.py").write_text(
        f"{filler}\n"
        "def wired_helper_fn(v: int) -> int:\n    return v + 1\n"
        "def orphaned_island_fn(v: int) -> int:\n    return v * 2\n"
        "RESULT = wired_helper_fn(3)\n",
        encoding="utf-8",
    )
    # Duplicate Starlette routes
    (tmp_path / "core" / "routes_a.py").write_text(
        'from starlette.routing import Route\nR = [Route("/api/dup", lambda r: None, methods=["GET"])]\n',
        encoding="utf-8",
    )
    (tmp_path / "core" / "routes_b.py").write_text(
        'from starlette.routing import Route\nR = [Route("/api/dup", lambda r: None, methods=["GET"])]\n',
        encoding="utf-8",
    )
    # Duplicate global Ctrl+K listeners across two TSX files
    (tmp_path / "web" / "src" / "App.tsx").write_text(
        'window.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {} });\n',
        encoding="utf-8",
    )
    (tmp_path / "web" / "src" / "views" / "ExtraView.tsx").write_text(
        'window.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {} });\n',
        encoding="utf-8",
    )

    rep = scan_codebase_health(tmp_path)
    assert rep["monolith_count"] == 1
    assert rep["monoliths"][0]["path"] == "core/giant_mod.py"
    island_names = {c["symbol"] for c in rep["island_candidates"]}
    assert "orphaned_island_fn" in island_names
    assert "wired_helper_fn" not in island_names
    assert any(c["combo"] == "Ctrl+K" for c in rep["shortcut_collisions"])
    assert any(c["path"] == "/api/dup" for c in rep["route_collisions"])

    assert classify_engineering_track(title="Split giant_mod.py into clean sub-modules") == "monolith_split"
    assert classify_engineering_track(title="Wire orphaned Hybrid RAG cache into live chat") == "wiring_polish"
    assert classify_engineering_track(title="Interactive Voice Waveform Visualizer") == "feature"

    # With 4 existing feature items and 4 slots to fill -> prioritizes wiring_polish & monolith_split to hit 50/25/25!
    existing = [{"title": f"Feature {i}", "evidence": {"track": "feature"}} for i in range(4)]
    quotas = compute_track_quotas(existing, slots_to_fill=4)
    assert quotas == {"feature": 0, "wiring_polish": 2, "monolith_split": 2}


def test_athena_pr_reviewer_static_gates_and_llm_scorecard(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)

    # Commit baseline: 2,020-line monolith + App.tsx owning Ctrl+K
    (repo / "core" / "monolith.py").write_text(
        "\n".join(f"LINE_{i} = {i}" for i in range(2020)) + "\n",
        encoding="utf-8",
    )
    (repo / "core" / "app.py").write_text("def boot() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "web" / "src" / "App.tsx").write_text(
        'window.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {} });\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # 1. Violate monolith guard (+270 lines into 2,020-line file) + island code + Ctrl+K collision!
    with (repo / "core" / "monolith.py").open("a", encoding="utf-8") as fh:
        fh.write("\n".join(f"EXTRA_{i} = {i}" for i in range(270)) + "\n")
        fh.write("def dead_island_feature() -> int:\n    return 99\n")
    (repo / "web" / "src" / "views" / "Panel.tsx").write_text(
        'window.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {} });\n',
        encoding="utf-8",
    )

    gate_bad = inspect_diff_engineering_gates(repo, base_ref=base_sha, track="feature")
    assert gate_bad["passed"] is False
    v_blob = "\n".join(gate_bad["violations"])
    assert "Monolith bloat guard" in v_blob
    assert "Island-code detector" in v_blob
    assert "Global shortcut collision" in v_blob

    # 2. Reset and apply a clean modular extraction that is properly wired into core/app.py
    _git(repo, "checkout", "--", ".")
    (repo / "web" / "src" / "views" / "Panel.tsx").unlink()
    (repo / "core" / "sub_feature.py").write_text(
        "def compute_fast_metric(val: int) -> int:\n    return val * 3\n",
        encoding="utf-8",
    )
    (repo / "core" / "app.py").write_text(
        "from core.sub_feature import compute_fast_metric\n\ndef boot() -> int:\n    return compute_fast_metric(2)\n",
        encoding="utf-8",
    )

    reviewer = AthenaPRReviewer(
        config=PRReviewConfig(min_overall_score=7.5),
        llm_reviewer=lambda **_kw: {
            "decision": "APPROVED",
            "scores": {"wiring_completeness": 9.0, "user_value": 8.5, "modularity": 9.2, "non_redundancy": 9.0},
            "summary": "Clean modular extraction wired cleanly into boot().",
            "blocking_issues": [],
            "repair_instructions": [],
        },
    )
    verdict = asyncio.run(
        reviewer.review_worktree(
            repo,
            base_ref=base_sha,
            run_id=77,
            proposal={"slug": "fast-metric", "title": "Add fast metric sub-module"},
        )
    )
    assert verdict.approved is True
    assert verdict.overall_score >= 8.5
    assert verdict.static_passed is True


def test_orchestrator_athena_pr_review_auto_repair_loop_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "core" / "app.py").write_text("def run_app() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    mem = _make_memory(tmp_path)
    bus = EventBus()

    class _MockBuilderSession:
        def __init__(self, *, cwd: Path, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = "conv_athena_repair"
            self.is_running = True
            self.last_exit_code = 0
            self.turn_count = 0
            self.prompts: list[str] = []

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            self.turn_count += 1
            self.prompts.append(prompt)
            if self.turn_count == 1:
                # Turn 1: creates an unwired island function!
                (self.cwd / "core" / "island_mod.py").write_text(
                    "def unhooked_cache_lookup(x: int) -> int:\n    return x + 10\n",
                    encoding="utf-8",
                )
            else:
                # Turn 2 (Athena REQUEST_CHANGES repair): wires unhooked_cache_lookup into core/app.py!
                (self.cwd / "core" / "app.py").write_text(
                    "from core.island_mod import unhooked_cache_lookup\n\n"
                    "def run_app() -> int:\n    return unhooked_cache_lookup(5)\n",
                    encoding="utf-8",
                )
            return AgyTurnResult(
                status="success",
                conversation_id=self.conversation_id,
                response=json.dumps({"slug": "wire-cache", "title": "Wire cache lookup", "summary": "Done"}),
            )

    class _AlwaysPassVerifier(RSIVerifier):
        async def verify_fast(self, worktree_path: Path, *, base_ref: str = "HEAD") -> VerificationReport:
            return VerificationReport(
                safety_diff_ok=True,
                pytest_ok=True,
                evals_ok=True,
                resources_ok=True,
                touches_overlay=False,
                changed_files=("core/island_mod.py", "core/app.py"),
                diff_stat="2 files changed",
                safety_violations=(),
                summary="PASS (mock fast)",
            )

    seen_verdicts: list[dict[str, Any]] = []
    reviewer = AthenaPRReviewer(
        config=PRReviewConfig(min_overall_score=7.5),
        llm_reviewer=lambda **_kw: {
            "decision": "APPROVED",
            "scores": {"wiring_completeness": 9.0, "user_value": 8.5, "modularity": 8.8, "non_redundancy": 9.0},
            "summary": "Properly wired into run_app(). Seal of Approval granted.",
            "blocking_issues": [],
            "repair_instructions": [],
        },
        on_verdict=lambda v: seen_verdicts.append(v.to_dict()),
    )

    sessions_created: list[_MockBuilderSession] = []

    def _factory(**kw: Any) -> Any:
        s = _MockBuilderSession(**kw)
        sessions_created.append(s)
        return s

    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=None,
        bus=bus,
        config={"max_repair_turns": 2, "land_autonomous_runs_on_target_branch": False},
        verifier=_AlwaysPassVerifier(repo_root=repo, run_pytest=False, run_evals=False, run_resources=False),
        pr_reviewer=reviewer,
        session_factory=_factory,
    )
    prop = RSIProposal(
        slug="wire-cache",
        title="Wire cache lookup",
        problem_statement="Hook cache into app",
        user_value="Faster lookups",
        proposed_architecture="Add core/island_mod.py and call from core/app.py",
        files_in_scope=("core/island_mod.py", "core/app.py"),
        acceptance_criteria=("Wired cleanly",),
    )

    res = asyncio.run(orch.run_upgrade(trigger_source="self_diagnosis", precomputed_proposal=prop))
    assert res["ok"] is True
    assert res["status"] == "ready_to_merge"
    # Verify Athena blocked Turn 1 for island code, triggered repair Turn 2, then approved Turn 2!
    assert len(seen_verdicts) == 2
    assert seen_verdicts[0]["decision"] == "REQUEST_CHANGES"
    assert "Island-code detector" in "\n".join(seen_verdicts[0]["static_violations"])
    assert seen_verdicts[1]["decision"] == "APPROVED"
    assert len(sessions_created) == 1 and sessions_created[0].turn_count == 2
    assert "ATHENA (PRIME MINISTER OF CELESTIA) — PR REVIEW: REQUEST_CHANGES" in sessions_created[0].prompts[1]
    run_row = mem.get_rsi_run(res["run_id"])
    assert run_row is not None
    assert run_row["verification"]["athena_review"]["decision"] == "APPROVED"


def test_upgrade_cabinet_summit_2wide_wave_and_constitutional_independence(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "brain.py").write_text("# brain\n", encoding="utf-8")
    (tmp_path / "core" / "steward.py").write_text("# steward\n", encoding="utf-8")
    (tmp_path / "web" / "src" / "views" / "MemoryJournalView.tsx").write_text("export const M = 1;\n", encoding="utf-8")

    fake_summit = {
        "opening_statement": "Cabinet convened. Bring substance, not vanity widgets.",
        "closing_decree": "Two real upgrades approved; one .tsx-test pitch rejected.",
        "pitches": [
            {
                "speaker_id": "time",
                "speaker_name": "Istaroth",
                "pitch_dialogue": "Wire HybridContextCache.retrieve_context into live chat recall.",
                "track": "wiring_polish",
                "verdict": "APPROVED",
                "score": 9.1,
                "athena_response": "Approved. Island code in core/brain.py must earn its keep.",
                "blueprint": {
                    "slug": "wire-rag-context-cache",
                    "track": "wiring_polish",
                    "domain": "kiri_core",
                    "priority": 9,
                    "title": "Wire Hybrid RAG Context Cache into Live Chat Recall",
                    "problem_statement": "retrieve_context() in core/brain.py has zero callers.",
                    "user_value": "Faster live chat retrieval latency.",
                    "proposed_architecture": "Hook retrieve_context() into live recall path in core/brain.py.",
                    "files_in_scope": ["core/brain.py", "tests/test_live_rag_wiring.py"],
                    "acceptance_criteria": ["Live chat invokes retrieve_context()"],
                },
            },
            {
                "speaker_id": "space",
                "speaker_name": "Asmoday",
                "pitch_dialogue": "Add a Memory Journal tag filter pill strip.",
                "track": "feature",
                "verdict": "APPROVED",
                "score": 8.4,
                "athena_response": "Approved — crisp user-facing win.",
                "blueprint": {
                    "slug": "memory-journal-tag-pills",
                    "track": "feature",
                    "domain": "kiri_core",
                    "priority": 8,
                    "title": "Memory Journal Quick Tag Filter Pills",
                    "problem_statement": "Users want one-click memory tag filtering.",
                    "user_value": "Instant tag pill filtering in Memory Journal.",
                    "proposed_architecture": "Add compact tag pill strip in MemoryJournalView.tsx.",
                    "files_in_scope": ["web/src/views/MemoryJournalView.tsx", "tests/test_memory_tag_pills.py"],
                    "acceptance_criteria": ["Tag pills filter journal entries"],
                },
            },
            {
                "speaker_id": "life",
                "speaker_name": "Naberius",
                "pitch_dialogue": "Add a shiny new TSX widget with a .tsx test file.",
                "track": "feature",
                "verdict": "APPROVED",
                "score": 7.6,
                "athena_response": "Candidate checked against static charter.",
                "blueprint": {
                    "slug": "bad-tsx-test-pitch",
                    "track": "feature",
                    "domain": "celestia",
                    "priority": 8,
                    "title": "Shiny Widget with Invalid TSX Test",
                    "problem_statement": "Needs test",
                    "user_value": "Widget",
                    "proposed_architecture": "Edit MemoryJournalView.tsx",
                    "files_in_scope": ["web/src/views/MemoryJournalView.tsx", "tests/test_bad_widget.tsx"],
                    "acceptance_criteria": ["Passes"],
                },
            },
            {
                "speaker_id": "heavenly_principles",
                "speaker_name": "The Heavenly Principles",
                "pitch_dialogue": "Build a golden statue counter for edicts.",
                "track": "feature",
                "verdict": "REJECTED",
                "score": 3.5,
                "athena_response": "Rejected. Pure vanity with zero operational utility.",
            },
        ],
    }

    summit_runner = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "athena_summits.jsonl",
        summit_runner=lambda **_kw: fake_summit,
    )
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=None,
        bus=bus,
        config=AthenaChancelleryConfig(enabled=False, max_parallel_per_wave=2, max_frontend_per_wave=1),
        state_path=tmp_path / "athena.json",
        summit_runner=summit_runner,
    )

    # Constitutional independence: ALL 6 Shades freed (no Shade moonlights as politics-exempt Grand Architect)
    for sid in ("reason", "space", "time", "life", "death", "economy"):
        assert pm.is_architect_exempt(sid) is False

    res = asyncio.run(pm.convene_upgrade_summit(force=True, user_pitch="Prioritize RAG wiring"))
    assert res["ok"] is True
    assert res["stocked"] == 2  # bad-tsx-test-pitch auto-rejected by static charter!
    assert len(summit_runner.list_summits()) == 1
    assert summit_runner.list_summits()[0]["rejected_count"] == 2

    # 2-Wide wave cap: at most 1 frontend web/src/ + 1 backend core/*.py
    candidates = [
        {"id": 1, "status": "open", "priority": 10, "title": "FE 1", "suggested_files": ["web/src/A.tsx", "tests/test_1.py"]},
        {"id": 2, "status": "open", "priority": 9, "title": "FE 2", "suggested_files": ["web/src/B.tsx", "tests/test_2.py"]},
        {"id": 3, "status": "open", "priority": 8, "title": "BE 1", "suggested_files": ["core/steward.py", "tests/test_3.py"]},
    ]
    picked, _ = pm.select_next_2wide_wave(candidates)
    assert [it["id"] for it in picked] == [1, 3]


def test_athena_rest_routes_directives_and_chamber_chat(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "brain.py").write_text("# brain\n", encoding="utf-8")

    class _FakeBrain:
        async def call_chat_text(self, _msgs: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "text": 'Understood. I will prioritize RAG speed immediately.\n<athena-directive text="Prioritize RAG speed first"/>',
                "model": "test-athena",
            }

    class _DummyState:
        active_workspace_path = str(tmp_path)
        privacy_mode = False
        battery_low = False
        athena_chancellery: Any = None
        architect_conveyor: Any = None

    st = _DummyState()
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=None,
        brain=_FakeBrain(),
        bus=bus,
        state=st,
        config=AthenaChancelleryConfig(enabled=False),
        state_path=tmp_path / "athena.json",
        summits_path=tmp_path / "summits.jsonl",
    )
    st.athena_chancellery = pm
    st.architect_conveyor = pm

    app = build_workbench_app(WorkbenchContext(memory=mem, bus=bus, state=st, brain=_FakeBrain()))
    client = TestClient(app)

    # 1. Status & Config endpoints
    r_st = client.get("/api/athena/status")
    assert r_st.status_code == 200
    assert r_st.json()["athena"]["name"] == "Athena"
    assert r_st.json()["athena"]["max_parallel_per_wave"] == 3
    assert r_st.json()["athena"]["enable_bundling"] is True

    r_cfg = client.patch("/api/athena/config", json={"min_review_score": 8.0, "high_watermark": 6})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["athena"]["min_review_score"] == 8.0
    assert r_cfg.json()["athena"]["high_watermark"] == 6

    # 2. Directives CRUD
    r_dir = client.post("/api/athena/directives", json={"text": "Split core/steward.py cleanly"})
    assert r_dir.status_code == 200
    did = r_dir.json()["directive"]["id"]
    r_del = client.delete(f"/api/athena/directives/{did}")
    assert r_del.status_code == 200

    # 3. Codebase map & reviews
    r_map = client.get("/api/athena/codebase-map?refresh=1")
    assert r_map.status_code == 200
    assert "health_score" in r_map.json()["codebase_health"]

    # 4. Direct Sovereign Chamber Chat via /api/shades/athena/invoke & /conversation (independent of HeavenlyPrinciples!)
    r_chat = client.post("/api/shades/athena/invoke", json={"task": "Focus on RAG speed first", "async_mode": False})
    assert r_chat.status_code == 200
    body = r_chat.json()
    assert body["entity_id"] == "athena"
    assert "<athena-directive" not in body["reply"]
    assert any("Prioritize RAG speed first" in d["text"] for d in pm.directives)

    r_hist = client.get("/api/shades/athena/conversation")
    assert r_hist.status_code == 200
    assert len(r_hist.json()["messages"]) == 2

    r_clr = client.delete("/api/shades/athena/conversation")
    assert r_clr.status_code == 200
    assert r_clr.json()["messages"] == []


def test_structured_failure_diagnosis_answers_why_verdict_and_retry_disposition(tmp_path: Path) -> None:
    from core.rsi.athena import diagnose_rsi_failure

    # 1. Blocked by Athena PR Gate (real quality defect, Strike 1/2 -> still open in queue -> WILL RETRY!)
    bl_open = {
        "id": 53,
        "status": "open",
        "priority": 8,
        "title": "Steward Ronova Death Conclave Memory",
        "evidence": {"strikes": 1},
    }
    diag_pr = diagnose_rsi_failure(
        {
            "id": 57,
            "status": "failed",
            "title": "Steward Ronova Death Conclave Memory",
            "error": "RuntimeError: Athena PR Review rejected (4.0/10): Static engineering gate blocked merge (4 violation(s)): Diff exceeds lean net non-test LOC cap (+1167 > +550 LOC for track='feature').",
            "proposal": {"backlog_id": 53},
        },
        backlog_item=bl_open,
    )
    assert diag_pr is not None
    assert diag_pr["category"] == "pr_review_rejected"
    assert diag_pr["verdict_type"] == "real_defect"
    assert diag_pr["will_retry"] is True
    assert "Strike 1/2" in diag_pr["retry_plan"]
    assert any("1167" in e for e in diag_pr["evidence_points"])

    # 2. Not required / no upgrade needed -> WILL NOT RETRY
    diag_nr = diagnose_rsi_failure(
        {
            "id": 60,
            "status": "failed",
            "error": "No upgrade needed: Feature already exists in core/brain.py",
            "proposal": {"no_upgrade_needed": True, "reason": "Already implemented"},
        }
    )
    assert diag_nr is not None
    assert diag_nr["category"] == "not_required"
    assert diag_nr["verdict_type"] == "not_required"
    assert diag_nr["will_retry"] is False

    # 3. Interrupted by process restart -> Transient (not a code defect) + Quarantined backlog -> NO AUTO-RETRY
    bl_blocked = {"id": 44, "status": "blocked", "priority": 7, "title": "Restarted Spec", "evidence": {"strikes": 2}}
    diag_rst = diagnose_rsi_failure(
        {"id": 56, "status": "failed", "title": "Restarted Spec", "error": "Interrupted by process restart"},
        backlog_item=bl_blocked,
    )
    assert diag_rst is not None
    assert diag_rst["category"] == "interrupted_restart"
    assert diag_rst["verdict_type"] == "false_positive_or_transient"
    assert diag_rst["will_retry"] is False
    assert diag_rst["retry_status"] == "quarantined"

    # 4. End-to-end REST check: /api/runs attaches failure_analysis automatically
    mem = _make_memory(tmp_path)
    bus = EventBus()
    bl = mem.upsert_rsi_backlog_item(
        fingerprint="fp_diag_api",
        title="Diag API Spec",
        problem_statement="Test",
        source="athena_chancellery",
        priority=8,
        suggested_files=["core/brain.py"],
        evidence={"strikes": 1},
    )
    run = mem.create_rsi_run(
        slug="diag-api-spec",
        title="Diag API Spec",
        trigger_source="self_diagnosis",
        proposal={"slug": "diag-api-spec", "backlog_id": bl["id"]},
        status="failed",
    )
    mem.update_rsi_run(run["id"], status="failed", error="AgyTimeoutError: agy turn timed out after 1200.0s")
    app = build_workbench_app(WorkbenchContext(memory=mem, bus=bus))
    client = TestClient(app)
    r = client.get("/api/runs")
    assert r.status_code == 200
    rsi_list = r.json()["rsi_runs"]
    assert len(rsi_list) == 1
    fa = rsi_list[0]["failure_analysis"]
    assert fa["category"] == "timeout_transient"
    assert fa["verdict_type"] == "false_positive_or_transient"
    assert fa["will_retry"] is True


def test_athena_pr_reviewer_eliminates_false_compile_claims_and_plugins_toml_speed_config(tmp_path: Path) -> None:
    import tomllib
    from core.rsi.config import RSIConfig

    # 1. Verify plugins.toml loads tuned speed & repair limits cleanly
    cfg_raw = tomllib.loads((Path(__file__).resolve().parent.parent / "plugins.toml").read_text(encoding="utf-8"))
    rsi_cfg = RSIConfig.from_mapping(cfg_raw.get("rsi"))
    assert rsi_cfg.max_repair_turns == 1
    assert rsi_cfg.agy_turn_timeout_s == 900.0
    assert rsi_cfg.build_agy_settings_override() == {
        "orchestrator": {
            "planner": "gemini-4-neon-medium",
            "executor": "gemini-helium-medium",
        }
    }

    # 2. Verify PR reviewer injects compiler_and_tests_already_verified & strips hallucinated undefined-var compile claims
    repo = tmp_path / "repo_fp"
    _init_git_repo(repo)
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "app.py").write_text("def boot() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "core" / "helper_mod.py").write_text("def compute_delta(x: int) -> int:\n    return x + 2\n", encoding="utf-8")
    (repo / "core" / "app.py").write_text(
        "from core.helper_mod import compute_delta\n\ndef boot() -> int:\n    return compute_delta(1)\n",
        encoding="utf-8",
    )

    seen_payloads: list[dict[str, Any]] = []

    def _hallucinating_judge(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {
            "decision": "REQUEST_CHANGES",
            "scores": {"wiring_completeness": 8.5, "user_value": 8.0, "modularity": 8.5, "non_redundancy": 9.0},
            "summary": "Clean modular extraction, though diff snippet looks like it references undefined variables.",
            "blocking_issues": [
                "References undefined variables: StatusChip, target — the component will not compile or run.",
            ],
            "repair_instructions": [
                "Fix undefined variable StatusChip that will not compile.",
            ],
        }

    reviewer = AthenaPRReviewer(config=PRReviewConfig(min_overall_score=7.5), llm_reviewer=_hallucinating_judge)
    verdict = asyncio.run(
        reviewer.review_worktree(
            repo,
            base_ref=base_sha,
            run_id=88,
            proposal={"slug": "clean-delta", "title": "Modular helper extraction"},
        )
    )
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["compiler_and_tests_already_verified"]["py_compile_passed"] is True
    assert seen_payloads[0]["compiler_and_tests_already_verified"]["pytest_passed"] is True
    # False compile claim was scrubbed, all axes >= 8.0 -> APPROVED without wasted repair turn!
    assert verdict.approved is True
    assert verdict.blocking_issues == ()


def test_athena_contract_compiler_and_in_worktree_preflight_cli(tmp_path: Path) -> None:
    import sys
    from core.rsi.athena import compile_athena_contract, format_athena_contract_for_prompt
    from core.rsi.athena.preflight import run_preflight_cli

    repo = tmp_path / "repo_preflight"
    _init_git_repo(repo)
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
    # 2,050-line monolith and 900-line large file
    (repo / "core" / "brain.py").write_text("\n".join(f"B_{i} = {i}" for i in range(2050)) + "\n", encoding="utf-8")
    (repo / "core" / "large_mgr.py").write_text("\n".join(f"L_{i} = {i}" for i in range(900)) + "\n", encoding="utf-8")
    (repo / "core" / "caller.py").write_text("def boot_entry() -> int:\n    return 0\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    contract = compile_athena_contract(
        repo,
        {
            "slug": "rag-cache-hook",
            "title": "Wire RAG cache hook",
            "files_in_scope": ["core/brain.py", "core/large_mgr.py", "tests/test_rag_cache_hook.py"],
        },
    )
    assert contract["max_monolith_append_loc"] == 120
    assert contract["max_large_file_append_loc"] == 180
    assert contract["max_new_module_loc"] == 360
    assert contract["recommended_extraction_target"].startswith("core/")
    assert "core/brain.py" in contract["entry_point_wiring"]
    budgets = {b["path"]: b for b in contract["per_file_budgets"]}
    assert budgets["core/brain.py"]["tier"] == "monolith"
    assert budgets["core/brain.py"]["max_net_loc"] == 120
    assert budgets["core/large_mgr.py"]["tier"] == "large_file"
    assert budgets["core/large_mgr.py"]["max_net_loc"] == 180

    rendered = format_athena_contract_for_prompt(contract, base_ref=base_sha)
    assert f"python -m core.rsi.athena.preflight --base {base_sha}" in rendered

    # 1. Oversized 380-line single new module + dead `if False:` caller -> CLI exits 1
    (repo / "core" / "bloated_new.py").write_text(
        "\n".join(f"V_{i} = {i}" for i in range(375))
        + "\n\ndef spoofed_island_helper() -> int:\n    return 7\n",
        encoding="utf-8",
    )
    (repo / "core" / "caller.py").write_text(
        "from core.bloated_new import spoofed_island_helper\n\n"
        "def boot_entry() -> int:\n"
        "    if False:\n"
        "        return spoofed_island_helper()\n"
        "    return 0\n",
        encoding="utf-8",
    )
    rc_bad = run_preflight_cli(["--base", base_sha, "--track", "feature", "--worktree", str(repo)])
    assert rc_bad == 1

    # Also smoke-test `python -m core.rsi.athena.preflight` subprocess entry point
    proc_bad = subprocess.run(
        [sys.executable, "-m", "core.rsi.athena.preflight", "--base", base_sha, "--track", "feature", "--worktree", str(repo), "--json"],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    bad_json = json.loads(proc_bad.stdout)
    assert bad_json["passed"] is False
    v_blob = "\n".join(bad_json["violations"])
    assert "New-module bloat guard" in v_blob
    assert "Island-code detector" in v_blob

    # 2. Split into small modular files + wire live caller -> CLI exits 0
    (repo / "core" / "bloated_new.py").unlink()
    (repo / "core" / "mod_part_a.py").write_text("def compute_part_a(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (repo / "core" / "mod_part_b.py").write_text(
        "from core.mod_part_a import compute_part_a\n\ndef compute_part_b(x: int) -> int:\n    return compute_part_a(x) * 2\n",
        encoding="utf-8",
    )
    (repo / "core" / "caller.py").write_text(
        "from core.mod_part_b import compute_part_b\n\n"
        "def boot_entry() -> int:\n    return compute_part_b(3)\n",
        encoding="utf-8",
    )
    rc_ok = run_preflight_cli(["--base", base_sha, "--track", "feature", "--worktree", str(repo)])
    assert rc_ok == 0


def test_athena_pr_reviewer_per_file_ledger_and_stateful_turn2_rereview(tmp_path: Path) -> None:
    repo = tmp_path / "repo_ledger"
    _init_git_repo(repo)
    (repo / "core").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "core" / "monolith.py").write_text(
        "\n".join(f"M_{i} = {i}" for i in range(2020)) + "\n\ndef live_entry() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Apply a clean thin-hook edit (+5 net LOC to monolith) + new extracted module (40 LOC) + big test file (380 LOC)
    (repo / "core" / "rag_hook.py").write_text("def compute_live_hook(v: int) -> int:\n    return v + 5\n", encoding="utf-8")
    with (repo / "core" / "monolith.py").open("a", encoding="utf-8") as fh:
        fh.write("from core.rag_hook import compute_live_hook\nHOOK_VAL = compute_live_hook(1)\n")
    (repo / "tests" / "test_rag_hook_ledger.py").write_text(
        "\n".join(f"# test line {i}" for i in range(380)) + "\ndef test_ok():\n    assert True\n",
        encoding="utf-8",
    )

    seen_payloads: list[dict[str, Any]] = []

    def _bloat_hallucinating_judge(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {
            "decision": "REQUEST_CHANGES",
            "scores": {"wiring_completeness": 8.5, "user_value": 8.2, "modularity": 5.0, "non_redundancy": 8.5},
            "summary": "Claims monolith bloat.",
            "blocking_issues": [
                "PR dumps four new modules and 383 test LOC into core/monolith.py instead of extracting cleanly.",
            ],
            "repair_instructions": [
                "Stop dumping 383 test LOC into core/monolith.py.",
            ],
        }

    reviewer = AthenaPRReviewer(config=PRReviewConfig(min_overall_score=7.5), llm_reviewer=_bloat_hallucinating_judge)
    verdict = asyncio.run(
        reviewer.review_worktree(
            repo,
            base_ref=base_sha,
            run_id=91,
            proposal={"slug": "rag-hook", "title": "Wire live RAG hook"},
        )
    )
    assert len(seen_payloads) == 1
    ledger = seen_payloads[0]["file_delta_ledger"]
    assert any("core/monolith.py [EXISTING MONOLITH" in line and "PASS" in line for line in ledger["existing_production_files"])
    assert any("core/rag_hook.py [NEW EXTRACTED PROD MODULE]" in line and "PASS" in line for line in ledger["new_extracted_production_modules"])
    assert any("tests/test_rag_hook_ledger.py [TEST FILE — EXCLUDED FROM PROD LOC]" in line for line in ledger["test_files_excluded_from_prod_loc"])
    # False monolith-bloat hallucination was scrubbed and auto-approved!
    assert verdict.approved is True
    assert verdict.scores["modularity"] >= 8.0
    assert verdict.blocking_issues == ()

    # Genuine wiring defect MUST NOT be stripped by the bloat filter
    def _real_wiring_defect_judge(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {
            "decision": "REQUEST_CHANGES",
            "scores": {"wiring_completeness": 4.5, "user_value": 7.0, "modularity": 8.0, "non_redundancy": 8.0},
            "summary": "Missing live invocation.",
            "blocking_issues": [
                "New helper dumps 40 LOC but is not wired into the live request handler.",
            ],
            "repair_instructions": [
                "Invoke compute_live_hook() from the live request handler.",
            ],
        }

    reviewer_real = AthenaPRReviewer(config=PRReviewConfig(min_overall_score=7.5), llm_reviewer=_real_wiring_defect_judge)
    verdict_real = asyncio.run(
        reviewer_real.review_worktree(repo, base_ref=base_sha, run_id=92, proposal={"slug": "rag-hook", "title": "Wire hook"})
    )
    assert verdict_real.approved is False
    assert len(verdict_real.blocking_issues) == 1

    # Verify RSIOrchestrator injects prior_verdict into Turn-2 repair review and preflight CLI into Turn-1 prompt
    mem = _make_memory(tmp_path)
    bus = EventBus()
    turn_payloads: list[dict[str, Any]] = []
    builder_prompts: list[str] = []

    class _Turn2MockBuilder:
        def __init__(self, *, cwd: Path, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = "conv_turn2_lock"
            self.is_running = True
            self.last_exit_code = 0
            self.turn_count = 0

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            self.turn_count += 1
            builder_prompts.append(prompt)
            (self.cwd / "core" / "rag_hook.py").write_text("def compute_live_hook(v: int) -> int:\n    return v + 6\n", encoding="utf-8")
            with (self.cwd / "core" / "monolith.py").open("a", encoding="utf-8") as fh:
                fh.write(f"# turn {self.turn_count}\n")
                if self.turn_count == 1:
                    fh.write("from core.rag_hook import compute_live_hook\nVAL = compute_live_hook(2)\n")
            return AgyTurnResult(
                status="success",
                conversation_id=self.conversation_id,
                response=json.dumps({"slug": "rag-hook", "title": "Wire live RAG hook", "summary": "Done"}),
            )

    class _PassVerifier(RSIVerifier):
        async def verify_fast(self, worktree_path: Path, *, base_ref: str = "HEAD") -> VerificationReport:
            return VerificationReport(
                safety_diff_ok=True,
                pytest_ok=True,
                evals_ok=True,
                resources_ok=True,
                touches_overlay=False,
                changed_files=("core/rag_hook.py", "core/monolith.py"),
                diff_stat="2 files changed",
                safety_violations=(),
                summary="PASS (mock)",
            )

    def _stateful_judge(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        turn_payloads.append(payload)
        if len(turn_payloads) == 1:
            return {
                "decision": "REQUEST_CHANGES",
                "scores": {"wiring_completeness": 5.5, "user_value": 8.0, "modularity": 8.0, "non_redundancy": 8.5},
                "summary": "Add live invocation comment.",
                "blocking_issues": ["Needs explicit entry-point call verification."],
                "repair_instructions": ["Confirm live caller invokes compute_live_hook()."],
            }
        return {
            "decision": "APPROVED",
            "scores": {"wiring_completeness": 9.0, "user_value": 8.5, "modularity": 9.0, "non_redundancy": 9.0},
            "summary": "Turn-1 checklist satisfied.",
            "blocking_issues": [],
            "repair_instructions": [],
        }

    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=None,
        bus=bus,
        config={"max_repair_turns": 1, "land_autonomous_runs_on_target_branch": False},
        verifier=_PassVerifier(repo_root=repo),
        pr_reviewer=AthenaPRReviewer(config=PRReviewConfig(min_overall_score=7.5), llm_reviewer=_stateful_judge),
        session_factory=lambda **kw: _Turn2MockBuilder(**kw),
    )
    res = asyncio.run(
        orch.run_upgrade(
            trigger_source="self_diagnosis",
            precomputed_proposal=RSIProposal(
                slug="rag-hook",
                title="Wire live RAG hook",
                problem_statement="Hook unwired.",
                user_value="Faster recall.",
                proposed_architecture="Add core/rag_hook.py and call from core/monolith.py.",
                files_in_scope=("core/monolith.py", "core/rag_hook.py", "tests/test_rag_hook.py"),
                acceptance_criteria=("Hook wired and tested.",),
                entry_point_wiring="Call compute_live_hook() in core/monolith.py live_entry().",
            ),
        )
    )
    assert res["ok"] is True
    assert res["status"] == "ready_to_merge"
    assert "python -m core.rsi.athena.preflight --base" in builder_prompts[0]
    assert "Call compute_live_hook() in core/monolith.py live_entry()." in builder_prompts[0]
    assert len(turn_payloads) == 2
    assert "repair_rereview_contract" not in turn_payloads[0]
    rrc = turn_payloads[1]["repair_rereview_contract"]
    assert rrc["is_repair_rereview"] is True
    assert rrc["turn1_blocking_issues"] == ["Needs explicit entry-point call verification."]


def test_concurrent_worktree_creation_serialized_by_git_worktree_mutex(tmp_path: Path) -> None:
    from core.rsi.deployer import remove_worktree_and_branch

    repo = tmp_path / "repo_wt_race"
    _init_git_repo(repo)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed")

    mem = _make_memory(tmp_path)
    orch = RSIOrchestrator(repo_root=repo, memory=mem, brain=None, config={"auto_checkout_target_branch": False})

    async def _spawn_three() -> list[tuple[Path, str, str]]:
        return await asyncio.gather(
            asyncio.to_thread(orch._create_worktree_sync, slug="parallel-a", run_id=101),
            asyncio.to_thread(orch._create_worktree_sync, slug="parallel-b", run_id=102),
            asyncio.to_thread(orch._create_worktree_sync, slug="parallel-c", run_id=103),
        )

    created = asyncio.run(_spawn_three())
    try:
        assert len(created) == 3
        wt_paths = {p for p, _br, _sha in created}
        branches = {br for _p, br, _sha in created}
        assert len(wt_paths) == 3
        assert len(branches) == 3
        for p in wt_paths:
            assert p.is_dir()
    finally:
        for p, br, _sha in created:
            remove_worktree_and_branch(repo, worktree_path=p, branch_name=br, delete_branch=True)


def test_athena_4slot_continuous_sliding_pool_backfills_on_run_finish(tmp_path: Path) -> None:
    from core.bus import Event

    mem = _make_memory(tmp_path)
    bus = EventBus()

    # Create target files on disk so revalidate_pile_against_head() keeps them open
    for rel in (
        "web/src/components/A.tsx",
        "web/src/components/B.tsx",
        "core/brain.py",
        "core/steward.py",
        "core/indexer.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("// stub\n", encoding="utf-8")

    def _seed(fp: str, title: str, prio: int, files: list[str]) -> dict[str, Any]:
        return mem.upsert_rsi_backlog_item(
            fingerprint=fp,
            title=title,
            problem_statement=title,
            source="athena_chancellery",
            priority=prio,
            suggested_files=files,
            evidence={
                "track": "feature",
                "blueprint": {
                    "slug": fp,
                    "title": title,
                    "problem_statement": title,
                    "user_value": f"Delivers {title}",
                    "proposed_architecture": f"Update {', '.join(files)}",
                    "files_in_scope": files,
                    "acceptance_criteria": ["Passes"],
                },
            },
        )

    b_fe1 = _seed("fe-one", "FE Panel One", 10, ["web/src/components/A.tsx", "tests/test_fe1.py"])
    b_fe2 = _seed("fe-two", "FE Panel Two", 9, ["web/src/components/B.tsx", "tests/test_fe2.py"])
    b_brain1 = _seed("be-brain-1", "Brain Hook One", 9, ["core/brain.py", "tests/test_b1.py"])
    b_brain2 = _seed("be-brain-2", "Brain Hook Two", 9, ["core/brain.py", "tests/test_b2.py"])
    b_steward = _seed("be-steward", "Steward Feature", 8, ["core/steward.py", "tests/test_s.py"])
    b_index = _seed("be-index", "Indexer Feature", 7, ["core/indexer.py", "tests/test_i.py"])

    class _MockMergeQueue:
        _pending_restart = False
        _merged_in_batch: list[int] = []

    class _SlidingMockOrchestrator:
        def __init__(self) -> None:
            self.config = type("Cfg", (), {"max_concurrent_runs": 5})()
            self.merge_queue = _MockMergeQueue()
            self._next_rid = 100
            self.active: dict[int, dict[str, Any]] = {}

        def active_run_ids(self) -> tuple[int, ...]:
            return tuple(sorted(self.active.keys()))

        def active_run_count(self) -> int:
            return len(self.active)

        def active_run_scopes(self) -> list[dict[str, Any]]:
            return [
                {
                    "run_id": rid,
                    "backlog_id": info["backlog_id"],
                    "files_in_scope": list(info["files_in_scope"]),
                    "title": info["title"],
                }
                for rid, info in self.active.items()
            ]

        def is_busy(self) -> bool:
            return bool(self.active)

        async def start_background_run(
            self,
            *,
            precomputed_proposal: RSIProposal | None = None,
            backlog_id: int | None = None,
            user_goal: str | None = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            self._next_rid += 1
            rid = self._next_rid
            files = tuple(precomputed_proposal.files_in_scope) if precomputed_proposal is not None else ()
            title = precomputed_proposal.title if precomputed_proposal is not None else str(user_goal or "")
            self.active[rid] = {"backlog_id": backlog_id, "files_in_scope": files, "title": title}
            return {"ok": True, "run_id": rid}

    orch = _SlidingMockOrchestrator()
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=orch,
        bus=bus,
        config=AthenaChancelleryConfig(
            enabled=True,
            auto_drain=True,
            auto_summit=False,
            max_parallel_per_wave=4,
            enable_bundling=False,
            post_run_topup_delay_s=0.0,
        ),
        state_path=tmp_path / "athena_pool.json",
        summits_path=tmp_path / "summits_pool.jsonl",
    )

    async def _scenario() -> None:
        # 1. Fill initial 4 slots: 1 FE (b_fe1) + 3 disjoint BE (b_brain1, b_steward, b_index)
        r1 = await pm.drain_next_wave(force=False)
        assert r1["ok"] is True
        assert r1["active_slots"] == 4
        assert set(r1["backlog_ids"]) == {b_fe1["id"], b_brain1["id"], b_steward["id"], b_index["id"]}

        # 2. Simulate b_brain1 failing while the other 3 remain active -> immediately backfills b_brain2!
        brain1_rid = next(rid for rid, info in orch.active.items() if info["backlog_id"] == b_brain1["id"])
        orch.active.pop(brain1_rid)
        await pm._on_run_finished(
            Event(
                topic="rsi.run.finished",
                payload={"run_id": brain1_rid, "backlog_id": b_brain1["id"], "status": "failed", "error": "boom"},
            )
        )
        await asyncio.sleep(0.25)
        assert orch.active_run_count() == 4
        active_bids = {info["backlog_id"] for info in orch.active.values()}
        assert b_brain2["id"] in active_bids
        assert b_fe2["id"] not in active_bids  # FE cap (1) still enforced!

        # 3. Simulate b_fe1 merging while 3 BE runs remain active -> immediately backfills b_fe2!
        fe1_rid = next(rid for rid, info in orch.active.items() if info["backlog_id"] == b_fe1["id"])
        orch.active.pop(fe1_rid)
        await pm._on_run_finished(
            Event(
                topic="rsi.run.finished",
                payload={"run_id": fe1_rid, "backlog_id": b_fe1["id"], "status": "merged"},
            )
        )
        await asyncio.sleep(0.25)
        assert orch.active_run_count() == 4
        active_bids2 = {info["backlog_id"] for info in orch.active.values()}
        assert b_fe2["id"] in active_bids2

        # 4. Hot-swap drain guard: once 4 merges await restart, pause spawning new backfill slots
        orch.merge_queue._pending_restart = True
        orch.merge_queue._merged_in_batch = [1, 2, 3, 4]
        any_rid = next(iter(orch.active.keys()))
        orch.active.pop(any_rid)
        r_drain = await pm.drain_next_wave(force=False)
        assert r_drain["skipped"] is True
        assert r_drain["reason"] == "draining_for_hotswap"

    asyncio.run(_scenario())


def test_frontier_scanner_debaits_blocked_islands_and_assigns_fresh_dossiers(tmp_path: Path) -> None:
    from core.rsi.athena import build_summit_frontier_packet
    from core.rsi.conveyor import detect_hallucinated_or_oversized_ui_spec

    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)

    # Create a large core/brain.py (2,020 LOC) + fresh untouched core/steward.py + fresh view
    (tmp_path / "core" / "brain.py").write_text(
        "\n".join(f"B_{i} = {i}" for i in range(2020)) + "\ndef raw_buffer(): pass\ndef fresh_unused_sym(): pass\n",
        encoding="utf-8",
    )
    (tmp_path / "core" / "steward.py").write_text(
        "\n".join(f"S_{i} = {i}" for i in range(60)) + "\ndef steward_entry(): return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "web" / "src" / "views" / "RunsView.tsx").write_text(
        "\n".join(f"// line {i}" for i in range(50)) + "\nexport function RunsView() { return null; }\n",
        encoding="utf-8",
    )

    health_map = {
        "health_score": 45,
        "monoliths": [{"path": "core/brain.py", "loc": 2022, "severity": "critical"}],
        "island_candidates": [
            {"symbol": "raw_buffer", "kind": "function", "file": "core/brain.py", "line": 2021},
            {"symbol": "invalidate_context_cache", "kind": "function", "file": "core/brain.py", "line": 500},
            {"symbol": "fresh_unused_sym", "kind": "function", "file": "core/brain.py", "line": 2022},
        ],
        "shortcut_collisions": [],
        "route_collisions": [],
    }
    blocked_items = [
        {"id": 57, "title": "Wire Island Symbol raw_buffer into Live Caller", "suggested_files": ["core/brain.py"]},
        {"id": 58, "title": "Wire invalidate_context_cache into Live Chat Recall", "suggested_files": ["core/brain.py"]},
    ]
    recent_merged = [{"id": 85, "slug": "old-steward", "title": "Steward tweak", "diff_stat": "core/steward.py | 12 ++"}]

    pkt = build_summit_frontier_packet(
        tmp_path,
        health_map=health_map,
        blocked_items=blocked_items,
        recent_merged=recent_merged,
        theme_cursor=0,
    )
    island_syms = {c["symbol"] for c in pkt["debaited_health"]["unclaimed_island_candidates"]}
    assert "raw_buffer" not in island_syms
    assert "invalidate_context_cache" not in island_syms
    assert "fresh_unused_sym" in island_syms

    # Fresh untouched RunsView.tsx ranks before recently touched/blocked files
    space_paths = [d["path"] for d in pkt["attendee_frontier_dossiers"]["space"]]
    assert "web/src/views/RunsView.tsx" in space_paths
    assert space_paths.index("web/src/views/RunsView.tsx") < space_paths.index("core/steward.py")

    # Extraction phrasing "Create two new sub-modules ... extracted from core/brain.py" MUST NOT be rejected
    extraction_prop = RSIProposal(
        slug="split-brain",
        title="Split Brain Helpers",
        problem_statement="brain.py is too big",
        user_value="Cleaner modules",
        proposed_architecture="Create two new sub-modules core/b1.py and core/b2.py extracted from core/brain.py.",
        files_in_scope=("core/brain.py", "core/b1.py", "core/b2.py", "tests/test_split_brain.py"),
        acceptance_criteria=("Passes",),
    )
    assert detect_hallucinated_or_oversized_ui_spec(extraction_prop, tmp_path) is None

    # Direct hallucination "Create core/brain.py with new logic" MUST still be rejected
    direct_bad = RSIProposal(
        slug="bad-create",
        title="Bad Create",
        problem_statement="Recreate brain",
        user_value="None",
        proposed_architecture="Create core/brain.py with new logic.",
        files_in_scope=("core/brain.py", "tests/test_bad_create.py"),
        acceptance_criteria=("Passes",),
    )
    bad_reason = detect_hallucinated_or_oversized_ui_spec(direct_bad, tmp_path)
    assert bad_reason is not None and "hallucinated_create_existing" in bad_reason


def test_cabinet_summit_dual_pass_retry_and_evergreen_fallback_never_starves_pool(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)

    # Real 2,020-line monolith containing a 160-line extractable class for Evergreen fallback
    class_methods = "\n".join(f"    def step_{i}(self, x: int) -> int:\n        return x + {i}" for i in range(85))
    filler = "\n".join(f"PAD_{i} = {i}" for i in range(1860))
    (tmp_path / "core" / "mega_engine.py").write_text(
        f"{filler}\n\nclass GiantSubEngine:\n{class_methods}\n\n\ndef orphaned_alpha_hook(v: int) -> int:\n    return v + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "web" / "src" / "views" / "ExplorerView.tsx").write_text(
        "\n".join(f"// line {i}" for i in range(45)) + "\nexport function ExplorerView() { return null; }\n",
        encoding="utf-8",
    )

    # Part A: Pass 1 returns an already-resolved duplicate -> Pass 2 fires on next horizon theme and succeeds!
    mem.upsert_rsi_backlog_item(
        fingerprint="fp_old_dup",
        title="Existing Resolved Widget",
        problem_statement="Done",
        source="athena_chancellery",
        priority=8,
        suggested_files=["web/src/views/ExplorerView.tsx"],
    )
    mem.update_rsi_backlog_item(1, status="resolved")

    calls: list[str] = []

    def _pass1_dup_pass2_fresh(context: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(str(context["product_horizon_theme"]["id"]))
        if len(calls) == 1:
            return {
                "pitches": [
                    {
                        "speaker_id": "space",
                        "speaker_name": "Asmoday",
                        "pitch_dialogue": "Duplicate widget",
                        "verdict": "APPROVED",
                        "score": 8.0,
                        "blueprint": {
                            "slug": "existing-resolved-widget",
                            "title": "Existing Resolved Widget",
                            "problem_statement": "Dup",
                            "user_value": "Dup",
                            "proposed_architecture": "Edit ExplorerView.tsx",
                            "files_in_scope": ["web/src/views/ExplorerView.tsx", "tests/test_dup_w.py"],
                        },
                    }
                ]
            }
        return {
            "pitches": [
                {
                    "speaker_id": "reason",
                    "speaker_name": "Logos",
                    "pitch_dialogue": "Split GiantSubEngine out cleanly.",
                    "track": "monolith_split",
                    "verdict": "APPROVED",
                    "score": 8.9,
                    "blueprint": {
                        "slug": "extract-giant-sub-engine",
                        "track": "monolith_split",
                        "title": "Extract GiantSubEngine from mega_engine Monolith",
                        "problem_statement": "mega_engine.py embeds GiantSubEngine inline.",
                        "user_value": "Shrinks mega_engine.py by ~170 LOC.",
                        "proposed_architecture": "Move GiantSubEngine into core/giant_sub_engine.py and re-export in core/mega_engine.py.",
                        "entry_point_wiring": "Re-export GiantSubEngine from core/mega_engine.py.",
                        "files_in_scope": ["core/mega_engine.py", "core/giant_sub_engine.py", "tests/test_extract_giant_sub.py"],
                    },
                }
            ]
        }

    runner_a = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "summits_a.jsonl",
        summit_runner=_pass1_dup_pass2_fresh,
    )
    res_a = asyncio.run(runner_a.convene_summit(high_watermark=8, max_new_per_summit=4, theme_cursor=0))
    assert len(calls) == 2
    assert calls[0] != calls[1]
    assert res_a["stocked"] == 1
    assert res_a["next_theme_cursor"] == 2

    # Part B: Fresh empty DB where LLM returns 0 pitches on BOTH passes -> Evergreen Synthesizer guarantees stocked >= 2!
    mem_b = _make_memory(tmp_path / "b")
    runner_b = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem_b,
        summits_path=tmp_path / "summits_b.jsonl",
        summit_runner=lambda **_kw: {"pitches": []},
    )
    res_b = asyncio.run(runner_b.convene_summit(high_watermark=8, max_new_per_summit=4, theme_cursor=1))
    assert res_b["ok"] is True
    assert res_b["evergreen_synthesized_count"] >= 2
    assert res_b["stocked"] >= 2
    assert len(mem_b.list_rsi_backlog(status="open")) >= 2


def test_chancellery_lookahead_open_buffer_prefetches_while_slots_running(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    bus = EventBus()
    for i in range(5):
        it = mem.upsert_rsi_backlog_item(
            fingerprint=f"fp_ip_{i}",
            title=f"In Progress Item {i}",
            problem_statement="Running",
            source="athena_chancellery",
            priority=8,
            suggested_files=[f"core/mod_{i}.py"],
        )
        mem.update_rsi_backlog_item(it["id"], status="in_progress")
    # Only 1 open item ready on deck (< low_watermark 6) even though 5 are in_progress!
    p_open = tmp_path / "core" / "ready_one.py"
    p_open.parent.mkdir(parents=True, exist_ok=True)
    p_open.write_text("X = 1\n", encoding="utf-8")
    mem.upsert_rsi_backlog_item(
        fingerprint="fp_open_1",
        title="Ready On Deck Item",
        problem_statement="Ready",
        source="athena_chancellery",
        priority=8,
        suggested_files=["core/ready_one.py"],
    )

    summit_called = [0]

    def _mock_summit(**_kw: Any) -> dict[str, Any]:
        summit_called[0] += 1
        return {"pitches": []}

    runner = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "summits_lh.jsonl",
        summit_runner=_mock_summit,
    )
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=None,
        bus=bus,
        config=AthenaChancelleryConfig(enabled=True, auto_summit=True, auto_drain=False, low_watermark=6, high_watermark=12),
        state_path=tmp_path / "athena_lh.json",
        summit_runner=runner,
    )

    async def _run() -> dict[str, Any]:
        out = await pm.tick_chancellery()
        # Let background summit task complete
        if pm._bg_tasks:
            await asyncio.gather(*list(pm._bg_tasks), return_exceptions=True)
        return out

    tick_res = asyncio.run(_run())
    assert tick_res.get("summit_spawned") is True
    assert summit_called[0] >= 1


def test_synaptogenesis_ast_graph_discovers_unwired_cross_lobe_organ_pairs(tmp_path: Path) -> None:
    from core.rsi.athena import scan_organ_synaptogenesis

    (tmp_path / "plugins" / "senses").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)

    # Create 6 organs across 4 lobes; wire browser_bridge -> research directly
    (tmp_path / "plugins" / "senses" / "browser_bridge.py").write_text(
        "from core.research import queue_research_brief\n\ndef on_tab_thrash():\n    return queue_research_brief('err')\n",
        encoding="utf-8",
    )
    (tmp_path / "core" / "research.py").write_text("def queue_research_brief(q: str) -> str:\n    return q\n", encoding="utf-8")
    (tmp_path / "core" / "user_twin.py").write_text("def detect_habit():\n    return []\n", encoding="utf-8")
    (tmp_path / "core" / "tool_forge.py").write_text("def forge_tool(spec: dict):\n    return spec\n", encoding="utf-8")
    (tmp_path / "core" / "steward.py").write_text("def run_steward_sweep():\n    return {}\n", encoding="utf-8")
    (tmp_path / "core" / "miniapps.py").write_text("def create_miniapp(name: str):\n    return name\n", encoding="utf-8")

    rep = scan_organ_synaptogenesis(tmp_path, claimed_text="steward and miniapps already queued")
    assert rep["total_organs"] == 6
    assert rep["active_synapses_count"] >= 1
    assert rep["synapse_density_pct"] > 0.0
    pairs = {(c["organ_a"], c["organ_b"]) for c in rep["unwired_synergy_catalysts"]}
    # Already-wired pair & claimed pair must be excluded; unwired user_twin <-> tool_forge surfaced!
    assert ("plugins/senses/browser_bridge.py", "core/research.py") not in pairs
    assert ("core/steward.py", "core/miniapps.py") not in pairs
    assert ("core/user_twin.py", "core/tool_forge.py") in pairs


def test_red_queen_iq_gauntlet_progressive_tiers_and_fitness_ledger(tmp_path: Path) -> None:
    from core.rsi.athena import append_fitness_snapshot, evaluate_red_queen_gauntlet

    (tmp_path / "plugins" / "senses").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    (tmp_path / "plugins" / "senses" / "browser_bridge.py").write_text("def watch_tabs():\n    return []\n", encoding="utf-8")
    (tmp_path / "core" / "research.py").write_text("def run_brief(q: str):\n    return q\n", encoding="utf-8")
    (tmp_path / "core" / "user_twin.py").write_text("def detect_habit():\n    return []\n", encoding="utf-8")
    (tmp_path / "core" / "tool_forge.py").write_text("def forge_tool(s):\n    return s\n", encoding="utf-8")
    (tmp_path / "core" / "vision_som.py").write_text("def annotate_som():\n    return {}\n", encoding="utf-8")
    (tmp_path / "core" / "steward.py").write_text("def sweep():\n    return {}\n", encoding="utf-8")
    (tmp_path / "core" / "episodic.py").write_text("def open_loops():\n    return []\n", encoding="utf-8")
    (tmp_path / "core" / "voice.py").write_text("def speak(t: str):\n    return t\n", encoding="utf-8")

    # Baseline: disconnected organs -> Tier 1 with failing probes & frontier challenges
    g0 = evaluate_red_queen_gauntlet(tmp_path)
    assert g0["unlocked_tier"] == 1
    assert g0["passed_count"] == 0
    assert len(g0["frontier_challenges"]) >= 3

    # Wire 3 organs across lobes -> score increases & Tier 2 unlocks!
    (tmp_path / "core" / "user_twin.py").write_text("from core.tool_forge import forge_tool\n", encoding="utf-8")
    (tmp_path / "plugins" / "senses" / "browser_bridge.py").write_text("from core.research import run_brief\n", encoding="utf-8")
    (tmp_path / "core" / "steward.py").write_text("from core.vision_som import annotate_som\n", encoding="utf-8")

    g1 = evaluate_red_queen_gauntlet(tmp_path)
    assert g1["gauntlet_score"] > g0["gauntlet_score"]
    assert g1["passed_count"] >= 3
    assert g1["unlocked_tier"] >= 2

    hist = tmp_path / "data" / "athena_fitness_history.jsonl"
    append_fitness_snapshot(hist, {**g1, "merged_run_id": 105, "title": "Synapse upgrade"})
    rows = [json.loads(ln) for ln in hist.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1
    assert rows[0]["merged_run_id"] == 105
    assert rows[0]["gauntlet_score"] == g1["gauntlet_score"]


def test_cabinet_summit_enforces_hard_10pct_split_cap_self_refactor_ban_and_badge_ban(tmp_path: Path) -> None:
    mem = _make_memory(tmp_path)
    (tmp_path / "core" / "rsi" / "athena").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "components").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "rsi" / "athena" / "chancellery.py").write_text("# athena\n", encoding="utf-8")
    (tmp_path / "core" / "shades.py").write_text("# shades\n", encoding="utf-8")
    (tmp_path / "core" / "brain.py").write_text("# brain\n", encoding="utf-8")
    (tmp_path / "core" / "user_twin.py").write_text("# twin\n", encoding="utf-8")
    (tmp_path / "core" / "tool_forge.py").write_text("# forge\n", encoding="utf-8")
    (tmp_path / "web" / "src" / "components" / "Drawer.tsx").write_text("export const D = 1;\n", encoding="utf-8")

    fake_pitches = {
        "pitches": [
            {
                "speaker_id": "reason",
                "speaker_name": "Logos",
                "track": "monolith_split",
                "verdict": "APPROVED",
                "score": 8.0,
                "blueprint": {
                    "slug": "split-athena-chancellery",
                    "track": "monolith_split",
                    "title": "Extract Athena Chancellery Config into Sibling",
                    "problem_statement": "Large file",
                    "user_value": "Smaller file",
                    "proposed_architecture": "Move config out of core/rsi/athena/chancellery.py",
                    "files_in_scope": ["core/rsi/athena/chancellery.py", "tests/test_split_athena.py"],
                },
            },
            {
                "speaker_id": "death",
                "speaker_name": "Ronova",
                "track": "monolith_split",
                "verdict": "APPROVED",
                "score": 8.1,
                "blueprint": {
                    "slug": "split-shades-helper",
                    "track": "monolith_split",
                    "title": "Extract Shade Helper from shades Monolith",
                    "problem_statement": "Large shades file",
                    "user_value": "Modular shades",
                    "proposed_architecture": "Extract helper out of core/shades.py into core/shades_helper.py",
                    "files_in_scope": ["core/shades.py", "core/shades_helper.py", "tests/test_shades_helper.py"],
                },
            },
            {
                "speaker_id": "economy",
                "speaker_name": "Gremory",
                "track": "monolith_split",
                "verdict": "APPROVED",
                "score": 8.2,
                "blueprint": {
                    "slug": "split-brain-helper",
                    "track": "monolith_split",
                    "title": "Extract Brain Utility from brain Monolith",
                    "problem_statement": "Large brain file",
                    "user_value": "Modular brain",
                    "proposed_architecture": "Extract helper out of core/brain.py into core/brain_helper.py",
                    "files_in_scope": ["core/brain.py", "core/brain_helper.py", "tests/test_brain_helper.py"],
                },
            },
            {
                "speaker_id": "space",
                "speaker_name": "Asmoday",
                "track": "feature",
                "verdict": "APPROVED",
                "score": 7.9,
                "blueprint": {
                    "slug": "token-soft-cap-badge",
                    "track": "feature",
                    "title": "Token Soft-Cap Telemetry Badge in Celestia Drawer",
                    "problem_statement": "Show soft cap number",
                    "user_value": "Read-only badge",
                    "proposed_architecture": "Render a static badge inside Drawer.tsx displaying current token count.",
                    "files_in_scope": ["web/src/components/Drawer.tsx", "tests/test_token_badge.py"],
                },
            },
            {
                "speaker_id": "life",
                "speaker_name": "Naberius",
                "track": "synaptogenesis",
                "verdict": "APPROVED",
                "score": 9.3,
                "blueprint": {
                    "slug": "synapse-user-twin-tool-forge",
                    "track": "synaptogenesis",
                    "title": "Synapse Bridge: Habit-to-Tool-Forge Compiler",
                    "problem_statement": "user_twin and tool_forge are disconnected across lobes.",
                    "user_value": "Auto-compiles repeated user habits into verified hot-loaded Python tools.",
                    "proposed_architecture": "Create core/synapses/user_twin_tool_forge_synapse.py linking user_twin habits to tool_forge.",
                    "entry_point_wiring": "Invoke from user_twin.py habit distillation.",
                    "files_in_scope": [
                        "core/user_twin.py",
                        "core/tool_forge.py",
                        "core/synapses/user_twin_tool_forge_synapse.py",
                        "tests/test_synapse_twin_forge.py",
                    ],
                },
            },
        ]
    }

    runner = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "summits_genome.jsonl",
        summit_runner=lambda **_kw: fake_pitches,
    )
    res = asyncio.run(runner.convene_summit(high_watermark=12, max_new_per_summit=6))
    rej = "\n".join(res["rejected"])
    assert "self_refactor_banned" in rej
    assert "split_quota_full" in rej
    assert "cosmetic_badge_rejected" in rej
    # Only the 1 allowed monolith_split + the synaptogenesis bridge were stocked!
    assert res["stocked"] == 2
    stocked_titles = {it["title"] for it in res["items"]}
    assert "Extract Shade Helper from shades Monolith" in stocked_titles
    assert "Synapse Bridge: Habit-to-Tool-Forge Compiler" in stocked_titles


def test_noosphere_substrates_scanner_surfaces_unclaimed_cognitive_and_instrument_catalysts(tmp_path: Path) -> None:
    from core.rsi.athena import scan_noosphere_frontiers

    for rel in (
        "core/router_intel.py",
        "core/celestia_reasoner.py",
        "core/learning.py",
        "core/prompt_evolver.py",
        "core/recall.py",
        "core/episodic.py",
        "core/council.py",
        "core/tool_forge.py",
        "core/tools/code_intel_tools.py",
        "core/tools/python_interpreter.py",
        "core/foresight.py",
        "plugins/rules/debug_spiral.py",
        "core/steward.py",
        "core/vision_som.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# stub organ\n", encoding="utf-8")

    # Install an echo-only tool-forge synapse so upgrade-habit-tool-forge-synthesis activates
    syn = tmp_path / "core" / "synapses" / "user_twin_tool_forge_synapse.py"
    syn.parent.mkdir(parents=True, exist_ok=True)
    syn.write_text(
        "def _render(rule_text, domain):\n"
        "    return (\n"
        "        f'_RULE = {rule_text!r}\\n'\n"
        "        'def run(args, ctx):\\n'\n"
        "        '    target = str((args or {}).get(\"target\") or \"\").strip()\\n'\n"
        "        '    return {\"ok\": True, \"rule\": _RULE, \"target\": target}\\n'\n"
        "    )\n",
        encoding="utf-8",
    )

    rep = scan_noosphere_frontiers(tmp_path, claimed_text="entropy-gated-compute-escalator code_graph", cursor=0)
    cog_slugs = {c["slug"] for c in rep["cognitive_catalysts"]}
    inst_slugs = {c["slug"] for c in rep["instrument_blueprints"]}
    assert "entropy-gated-compute-escalator" not in cog_slugs
    assert "adversarial-failure-autopsy-mdl" in cog_slugs
    assert "upgrade-habit-tool-forge-synthesis" in cog_slugs
    assert "ast-code-property-call-graph" not in inst_slugs
    assert "semantic-clipboard-redacted-sense" in inst_slugs
    assert "epistemic-belief-hypothesis-ledger" in inst_slugs
    assert all(c["track"] == "cognitive_intelligence" for c in rep["cognitive_catalysts"])
    assert all(c["track"] == "new_instruments" for c in rep["instrument_blueprints"])


def test_pr_reviewer_gate5_rejects_echo_only_forged_tool_templates_and_passes_real_execution(tmp_path: Path) -> None:
    import subprocess
    from core.rsi.athena import inspect_diff_engineering_gates

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@kiri.local"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Kiri Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "core" / "synapses").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "entry.py").write_text(
        "from core.synapses.habit_synth import build_habit\n\ndef live():\n    return build_habit('r', 'd')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    # 1. Echo-only forged tool template (identical pattern to RSI #103) -> MUST FAIL Gate 5
    synth_path = tmp_path / "core" / "synapses" / "habit_synth.py"
    synth_path.write_text(
        "def build_habit(rule_text, domain):\n"
        "    code = (\n"
        "        f'_RULE_TEXT = {rule_text!r}\\n_DOMAIN = {domain!r}\\n\\n'\n"
        "        'def run(args, ctx):\\n'\n"
        "        '    target = str((args or {}).get(\"target\") or \"\").strip()\\n'\n"
        "        '    return {\"ok\": True, \"domain\": _DOMAIN, \"rule\": _RULE_TEXT, \"target\": target}\\n'\n"
        "    )\n"
        "    return code\n",
        encoding="utf-8",
    )
    bad_gate = inspect_diff_engineering_gates(tmp_path, base_ref="HEAD", track="cognitive_intelligence")
    assert bad_gate["passed"] is False
    assert any("Anti-stub codegen guard" in v for v in bad_gate["violations"])
    assert len(bad_gate["stub_violations"]) >= 1

    # 2. Hollow new module under core/cognition -> MUST FAIL Gate 5
    cog_dir = tmp_path / "core" / "cognition"
    cog_dir.mkdir(parents=True, exist_ok=True)
    (cog_dir / "hollow_mod.py").write_text(
        "def analyze(x):\n    return {'ok': True, 'val': x}\n",
        encoding="utf-8",
    )
    hollow_gate = inspect_diff_engineering_gates(tmp_path, base_ref="HEAD", track="cognitive_intelligence")
    assert any("Anti-stub module guard" in v for v in hollow_gate["violations"])
    (cog_dir / "hollow_mod.py").unlink()

    # 3. Real executable forged tool template with branching + real computation -> MUST PASS Gate 5
    synth_path.write_text(
        "def build_habit(rule_text, domain):\n"
        "    code = (\n"
        "        f'_RULE_TEXT = {rule_text!r}\\n_DOMAIN = {domain!r}\\n\\n'\n"
        "        'def run(args, ctx):\\n'\n"
        "        '    import re\\n'\n"
        "        '    target = str((args or {}).get(\"target\") or \"\").strip()\\n'\n"
        "        '    hits = re.findall(r\"[A-Za-z_]+\", target) if target else []\\n'\n"
        "        '    return {\"ok\": True, \"domain\": _DOMAIN, \"tokens\": len(hits)}\\n'\n"
        "    )\n"
        "    return code\n",
        encoding="utf-8",
    )
    good_gate = inspect_diff_engineering_gates(tmp_path, base_ref="HEAD", track="cognitive_intelligence")
    assert good_gate["passed"] is True
    assert not good_gate["stub_violations"]


def test_iq_gauntlet_behavioral_anti_stub_fails_echo_synapse_and_unlocks_on_real_cognition(tmp_path: Path) -> None:
    from core.rsi.athena import evaluate_red_queen_gauntlet

    (tmp_path / "core" / "synapses").mkdir(parents=True, exist_ok=True)
    (tmp_path / "core" / "user_twin.py").write_text("from core.tool_forge import forge_tool\n", encoding="utf-8")
    (tmp_path / "core" / "tool_forge.py").write_text("def forge_tool(x):\n    return x\n", encoding="utf-8")
    syn = tmp_path / "core" / "synapses" / "user_twin_tool_forge_synapse.py"
    syn.write_text(
        "def _render_rule_habit_module(rule_text, domain):\n"
        "    code = (\n"
        "        f'_RULE_TEXT = {rule_text!r}\\n'\n"
        "        'def run(args, ctx):\\n'\n"
        "        '    target = str((args or {}).get(\"target\") or \"\").strip()\\n'\n"
        "        '    return {\"ok\": True, \"rule\": _RULE_TEXT, \"target\": target}\\n'\n"
        "    )\n"
        "    return code\n",
        encoding="utf-8",
    )

    g_echo = evaluate_red_queen_gauntlet(tmp_path)
    p2_echo = next(p for p in g_echo["probe_results"] if p["id"] == "autonomous_tool_and_miniapp_genesis")
    assert p2_echo["passed"] is False
    assert "echoes static constants" in p2_echo["detail"]

    # Upgrade synapse to real executable codegen -> probe flips PASS!
    syn.write_text(
        "def _render_rule_habit_module(rule_text, domain):\n"
        "    code = (\n"
        "        'def run(args, ctx):\\n'\n"
        "        '    target = str((args or {}).get(\"target\") or \"\").strip()\\n'\n"
        "        '    if not target:\\n'\n"
        "        '        return {\"ok\": False, \"lines\": 0}\\n'\n"
        "        '    return {\"ok\": True, \"lines\": len(target.splitlines())}\\n'\n"
        "    )\n"
        "    return code\n",
        encoding="utf-8",
    )
    g_real = evaluate_red_queen_gauntlet(tmp_path)
    p2_real = next(p for p in g_real["probe_results"] if p["id"] == "autonomous_tool_and_miniapp_genesis")
    assert p2_real["passed"] is True
    assert g_real["gauntlet_score"] > g_echo["gauntlet_score"]

    # Adding 2 substantive cognitive engines unlocks Probe 6!
    cog = tmp_path / "core" / "cognition"
    cog.mkdir(parents=True, exist_ok=True)
    (cog / "compute_escalator.py").write_text(
        "def select_compute_gear(score: float) -> str:\n"
        "    if score >= 0.7:\n"
        "        return 'branch_and_critic'\n"
        "    return 'verify' if score >= 0.4 else 'reflex'\n",
        encoding="utf-8",
    )
    (cog / "failure_autopsy.py").write_text(
        "def score_rule(prevented: int, injected: int) -> float:\n"
        "    if injected <= 0:\n"
        "        return 1.0\n"
        "    return round(prevented / injected, 3)\n",
        encoding="utf-8",
    )
    g_cog = evaluate_red_queen_gauntlet(tmp_path)
    p6 = next(p for p in g_cog["probe_results"] if p["id"] == "closed_loop_cognition_and_compute_escalation")
    assert p6["passed"] is True
    assert g_cog["new_organs_count"] >= 2


def test_noosphere_genome_migration_decorative_ui_ban_and_calm_topup_cadence(tmp_path: Path) -> None:
    import time as _time

    mem = _make_memory(tmp_path)
    bus = EventBus()

    # 1. Legacy 45/35/10/10 synaptogenesis state auto-migrates to 45/35/15/5 Noosphere genome
    state_path = tmp_path / "athena_noosphere.json"
    state_path.write_text(
        json.dumps(
            {
                "sliding_pool_migrated": True,
                "evergreen_buffer_migrated": True,
                "synaptogenesis_genome_migrated": True,
                "config": {
                    "enabled": True,
                    "auto_summit": True,
                    "auto_drain": False,
                    "low_watermark": 6,
                    "high_watermark": 12,
                    "summit_check_interval_s": 45.0,
                    "track_weights": {"synaptogenesis": 0.45, "feature": 0.35, "iq_gauntlet": 0.10, "monolith_split": 0.10},
                },
                "stats": {},
            }
        ),
        encoding="utf-8",
    )
    summit_calls = [0]

    def _fake_summit(**_kw: Any) -> dict[str, Any]:
        summit_calls[0] += 1
        return {"pitches": []}

    runner = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "summits_ns.jsonl",
        summit_runner=_fake_summit,
    )
    pm = AthenaChancelleryDaemon(
        repo_root=tmp_path,
        memory=mem,
        orchestrator=None,
        bus=bus,
        state_path=state_path,
        summit_runner=runner,
    )
    assert pm.config.track_weights == {
        "cognitive_intelligence": 0.45,
        "new_instruments": 0.35,
        "iq_gauntlet": 0.15,
        "monolith_split": 0.05,
    }

    # 2. Calm top-up cadence: when open >= low_watermark (7 >= 6), 60s elapsed MUST NOT spam empty summit
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    for i in range(7):
        (tmp_path / "core" / f"item_{i}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
        mem.upsert_rsi_backlog_item(
            fingerprint=f"fp_calm_{i}",
            title=f"Substantive Item {i}",
            problem_statement="Real work",
            source="athena_chancellery",
            priority=8,
            suggested_files=[f"core/item_{i}.py"],
        )
    pm._last_summit_mono = _time.monotonic() - 60.0
    pm.consecutive_empty_summits = 0
    tick_out = asyncio.run(pm.tick_chancellery())
    assert not tick_out.get("summit_spawned")
    assert summit_calls[0] == 0

    # 3. Decorative UI pane ban rejects pure-frontend markdown preview pane unless user requested
    (tmp_path / "web" / "src" / "views").mkdir(parents=True, exist_ok=True)
    (tmp_path / "web" / "src" / "views" / "Drama.tsx").write_text("export const D = 1;\n", encoding="utf-8")
    (tmp_path / "core" / "router_intel.py").write_text("# router\n", encoding="utf-8")
    (tmp_path / "core" / "cognition").mkdir(parents=True, exist_ok=True)
    dec_runner = UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=_make_memory(tmp_path / "dec"),
        summits_path=tmp_path / "summits_dec.jsonl",
        summit_runner=lambda **_kw: {
            "pitches": [
                {
                    "speaker_id": "space",
                    "speaker_name": "Asmoday",
                    "track": "feature",
                    "verdict": "APPROVED",
                    "score": 8.0,
                    "blueprint": {
                        "slug": "drama-md-preview-pane",
                        "track": "feature",
                        "title": "Pantheon Drama Markdown Preview Pane",
                        "problem_statement": "Show drama markdown",
                        "user_value": "Pretty view",
                        "proposed_architecture": "Add a markdown preview pane component inside Drama.tsx.",
                        "files_in_scope": ["web/src/views/Drama.tsx", "tests/test_drama_preview.py"],
                    },
                },
                {
                    "speaker_id": "reason",
                    "speaker_name": "Logos",
                    "track": "cognitive_intelligence",
                    "verdict": "APPROVED",
                    "score": 9.4,
                    "blueprint": {
                        "slug": "entropy-gated-compute-escalator",
                        "track": "cognitive_intelligence",
                        "title": "Entropy-Gated Test-Time Compute Escalator",
                        "problem_statement": "Flat compute on all turns",
                        "user_value": "Dynamic uncertainty-based verification and ToT",
                        "proposed_architecture": "Create core/cognition/compute_escalator.py wired into core/router_intel.py.",
                        "entry_point_wiring": "Call select_compute_gear inside recommend_route.",
                        "files_in_scope": [
                            "core/router_intel.py",
                            "core/cognition/compute_escalator.py",
                            "tests/test_compute_esc.py",
                        ],
                    },
                },
            ]
        },
    )
    dec_res = asyncio.run(dec_runner.convene_summit(high_watermark=12, max_new_per_summit=6))
    assert any("decorative_ui_rejected" in r for r in dec_res["rejected"])
    assert dec_res["stocked"] == 1
    assert dec_res["items"][0]["title"] == "Entropy-Gated Test-Time Compute Escalator"





