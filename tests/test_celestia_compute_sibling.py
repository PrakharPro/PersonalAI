from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from core import celestia_reasoner
from core.belief_graph import BeliefGraph
from core.cognition import celestia_compute_sibling as sibling
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse
from core.cognition.compute_escalator import ComputeEscalator
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.recall import TemporalRecallEngine
from core.synapses.celestia_reasoner_cognition_synapse import CelestiaReasonerCognitionSynapse
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def _write_sample_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "worker.py").write_text(
        "class JobRunner:\n"
        "    def run_once(self) -> int:\n"
        "        return 1\n\n"
        "def healthy_fn() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


HIGH_ENTROPY_PROBLEM = (
    "Architect a distributed concurrency migration with rollback invariants, "
    "deadlock and race condition elimination, cache invalidation guarantees, "
    "idempotency constraints, and zero regression."
)


def test_resolve_compute_plan_defaults_clamping_and_overrides() -> None:
    assert sibling.resolve_compute_plan(compute_gear="reflex") == {
        **sibling.resolve_compute_plan(compute_gear="reflex"),
        "gear": "reflex",
        "branches": 2,
        "depth": 1,
        "verify_code": False,
    }
    verify_plan = sibling.resolve_compute_plan(compute_gear="verify")
    assert (verify_plan["gear"], verify_plan["branches"], verify_plan["depth"], verify_plan["verify_code"]) == (
        "verify",
        2,
        1,
        True,
    )
    bc_plan = sibling.resolve_compute_plan(compute_gear="branch_and_critic")
    assert (bc_plan["gear"], bc_plan["branches"], bc_plan["depth"], bc_plan["verify_code"]) == (
        "branch_and_critic",
        3,
        2,
        True,
    )

    # Implicit fallback gear based on depth
    assert sibling.resolve_compute_plan(depth=1)["gear"] == "verify"
    assert sibling.resolve_compute_plan()["gear"] == "branch_and_critic"

    # Route recommendation params and clamping
    rec = {
        "compute_escalation": {
            "gear": "branch_and_critic",
            "celestia_params": {"branches": 99, "depth": 0, "verify_code": False},
        }
    }
    clamped = sibling.resolve_compute_plan(route_recommendation=rec)
    assert clamped["gear"] == "branch_and_critic"
    assert clamped["branches"] == 4
    assert clamped["depth"] == 1
    assert clamped["verify_code"] is False

    # Explicit args override route recommendation
    overridden = sibling.resolve_compute_plan(
        compute_gear="verify",
        route_recommendation=rec,
        branches=1,
        depth=10,
        verify_code=True,
    )
    assert overridden["gear"] == "verify"
    assert overridden["branches"] == 2
    assert overridden["depth"] == 3
    assert overridden["verify_code"] is True


def test_resolve_compute_plan_applies_avoidance_rules_from_tool_errors(tmp_path: Path) -> None:
    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db")
    autopsy = FailureAutopsyEngine(recall_engine=recall)
    plan = sibling.resolve_compute_plan(
        compute_gear="reflex",
        tool_errors=[{"tool": "python_verify", "error": "ImportError: cannot import name 'missing_sym'"}],
        autopsy_engine=autopsy,
        mark_rules_injected=True,
        problem="Fix missing import in worker",
    )
    assert plan["verify_code"] is True or plan["avoidance_rules"]
    assert "avoidance_prompt_block" in plan


def test_register_hypothesis_belief_edges_default_and_explicit(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "belief.sqlite3")
    ledger = BeliefLedgerSynapse(belief_graph=bg)

    default_edges = sibling.register_hypothesis_belief_edges(
        belief_ledger=ledger,
        eff_topic="default-topic",
        gear="verify",
        workspace_root=repo,
        hypotheses=None,
    )
    assert len(default_edges) >= 1
    assert any(e.get("hypothesis_id") == "plan:verify" for e in default_edges)

    explicit_edges = sibling.register_hypothesis_belief_edges(
        belief_ledger=ledger,
        eff_topic="explicit-topic",
        gear="branch_and_critic",
        workspace_root=repo,
        hypotheses=[
            {
                "topic": "explicit-topic",
                "hypothesis_id": "h1",
                "caller": "JobRunner.run_once",
                "callee": "healthy_fn",
                "source_file": "pkg/worker.py",
                "line_no": 2,
                "statement": "JobRunner calls healthy_fn",
            }
        ],
    )
    assert len(explicit_edges) >= 1
    persisted = ledger.list_hypothesis_edges(topic="explicit-topic")
    assert len(persisted) >= 1


def test_resolve_reasoner_compute_plan_drains_errors_and_gates_claims(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db")
    autopsy = FailureAutopsyEngine(recall_engine=recall)
    bg = BeliefGraph(db_path=tmp_path / "belief.sqlite3")
    ledger = BeliefLedgerSynapse(belief_graph=bg)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=repo)
    captured = [{"tool": "python_verify", "error": "AssertionError: boom"}]

    # Falsified citation caps branch_and_critic -> verify and drains captured_tool_errors
    plan_bad = sibling.resolve_reasoner_compute_plan(
        autopsy_engine=autopsy,
        belief_ledger=ledger,
        cognition_synapse=syn,
        default_repo_root=repo,
        captured_tool_errors=captured,
        default_escalator=esc,
        problem=HIGH_ENTROPY_PROBLEM,
        draft_text="Modify `pkg/ghost.py::does_not_exist` and check `pkg/worker.py::healthy_fn`.",
        workspace_path=repo,
        task_kind="debugging",
        error_streak=1,
        failure_rate=0.6,
        failure_samples=4,
    )
    assert captured == []
    assert plan_bad["gear"] == "verify"
    assert plan_bad["claim_verification_passed"] is False
    assert plan_bad["claim_gate"]["escalation_capped"] is True
    assert "[unverified ref: pkg/ghost.py::does_not_exist]" in plan_bad["adjusted_draft"]

    # Verified citations preserve branch_and_critic
    plan_good = sibling.resolve_reasoner_compute_plan(
        autopsy_engine=autopsy,
        belief_ledger=ledger,
        cognition_synapse=syn,
        default_repo_root=repo,
        captured_tool_errors=captured,
        default_escalator=esc,
        problem=HIGH_ENTROPY_PROBLEM,
        draft_text="Update `pkg/worker.py::JobRunner.run_once` and `pkg/worker.py::healthy_fn`.",
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.6,
        failure_samples=4,
    )
    assert plan_good["gear"] == "branch_and_critic"
    assert plan_good["claim_verification_passed"] is True
    assert plan_good["claim_gate"]["escalation_capped"] is False


def test_register_celestia_reasoner_tools_resolution_and_route_forwarding(tmp_path: Path) -> None:
    async def _run() -> None:
        class _FakeReasoner:
            def __init__(self, *, brain: Any = None, bus: Any = None) -> None:
                self.brain = brain
                self.bus = bus
                self.calls: list[dict[str, Any]] = []

            async def reason(self, problem: str, **kwargs: Any) -> dict[str, Any]:
                self.calls.append({"problem": problem, **kwargs})
                return {
                    "ok": True,
                    "winner_id": "d1_b1",
                    "confidence": 88,
                    "html_report": "<html>secret</html>",
                }

        reg_explicit = ToolRegistry()
        explicit = _FakeReasoner()
        sibling.register_celestia_reasoner_tools(reg_explicit, explicit)
        spec = reg_explicit.get("celestia_reason")
        assert spec is not None
        assert spec.tier == ToolTier.READ_ONLY

        # Empty problem rejected
        ctx_empty = ToolContext(thread_id="t1")
        empty_res = await spec.handler({"problem": "   "}, ctx_empty)
        assert empty_res.ok is False

        # Route recommendation forwarded and html_report stripped
        fake_esc = ComputeEscalator()
        route_rec = {"compute_escalation": {"gear": "verify"}}
        tel = SimpleNamespace(
            recommend_route=lambda _p: route_rec,
            _escalator=fake_esc,
        )
        ctx = ToolContext(thread_id="t2", state=SimpleNamespace(telemetry_engine=tel))
        ok_res = await spec.handler({"problem": "Test problem", "branches": 3, "depth": 2, "verify_code": True}, ctx)
        assert ok_res.ok is True
        payload = json.loads(ok_res.output)
        assert payload["html_published"] is True
        assert "html_report" not in payload
        assert explicit.calls[0]["route_recommendation"] == route_rec
        assert explicit.calls[0]["escalator"] is fake_esc

        # State-attached reasoner resolution
        state_reasoner = _FakeReasoner()
        reg_state = ToolRegistry()
        sibling.register_celestia_reasoner_tools(
            reg_state,
            None,
            reasoner_factory=_FakeReasoner,
            reasoner_type=_FakeReasoner,
        )
        state_ctx = ToolContext(thread_id="t3", state=SimpleNamespace(celestia_reasoner=state_reasoner))
        state_res = await reg_state.get("celestia_reason").handler({"problem": "State problem"}, state_ctx)
        assert state_res.ok is True
        assert len(state_reasoner.calls) == 1

        # Fallback factory resolution
        created: list[_FakeReasoner] = []

        def _factory(*, brain: Any = None, bus: Any = None) -> _FakeReasoner:
            inst = _FakeReasoner(brain=brain, bus=bus)
            created.append(inst)
            return inst

        reg_factory = ToolRegistry()
        sibling.register_celestia_reasoner_tools(
            reg_factory,
            None,
            reasoner_factory=_factory,
            reasoner_type=_FakeReasoner,
        )
        fb_res = await reg_factory.get("celestia_reason").handler({"problem": "Fallback problem"}, ToolContext(thread_id="t4"))
        assert fb_res.ok is True
        assert len(created) == 1
        assert created[0].calls[0]["problem"] == "Fallback problem"

    asyncio.run(_run())


def test_celestia_reasoner_reexports_and_delegates(tmp_path: Path) -> None:
    assert celestia_reasoner.resolve_compute_plan is sibling.resolve_compute_plan
    reasoner = celestia_reasoner.CelestiaReasoner(trees_path=tmp_path / "trees.json")
    plan = reasoner.resolve_compute_plan(problem="hi", draft_text="ok", workspace_path=tmp_path, task_kind="chat")
    assert plan["gear"] == "reflex"
    assert "ast_belief_edges" in plan
    assert "claim_gate" in plan
    assert "workspace_sense" in plan


def _write_complex_py(path: Path, *, num_defs: int = 16, num_ifs: int = 26) -> None:
    lines: list[str] = []
    for i in range(num_defs):
        lines.append(f"def fn_{i}(x: int) -> int:")
        if i == 0:
            for j in range(num_ifs):
                lines.append(f"    if x == {j}:")
                lines.append(f"        return {j}")
        lines.append("    return x")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_redact_secrets_and_sense_problem_compute_budget(tmp_path: Path) -> None:
    raw = (
        "Fix race deadlock in pkg/complex_mod.py and pkg/worker.py and pkg/missing_mod.py "
        "with key sk-1234567890abcdef and Bearer tok_abcdefghijklmno and api_key=supersecret123 "
        "plus ../outside.py"
    )
    san, count = sibling.redact_secrets(raw)
    assert count == 3
    assert "sk-1234567890abcdef" not in san
    assert "tok_abcdefghijklmno" not in san
    assert "supersecret123" not in san
    assert "[REDACTED_SECRET]" in san

    _write_sample_repo(tmp_path)
    _write_complex_py(tmp_path / "pkg" / "complex_mod.py")
    outside = tmp_path.parent / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")

    sense = sibling.sense_problem_compute_budget(raw, tmp_path)
    assert sense["redacted_secret_count"] == 3
    assert "sk-1234567890abcdef" not in sense["sanitized_problem"]
    assert "secrets_redacted" in sense["complexity_signals"]
    assert "large_target_file" in sense["complexity_signals"]
    assert "high_branching_ast" in sense["complexity_signals"]
    assert "multi_file_change" in sense["complexity_signals"]
    assert "missing_target_ref" in sense["complexity_signals"]
    assert "concurrency_or_state_risk" in sense["complexity_signals"]
    assert sense["recommended_gear"] == "branch_and_critic"
    assert sense["risk_score"] >= 0.55
    grounded_paths = [g["path"] for g in sense["grounded_files"]]
    assert "pkg/complex_mod.py" in grounded_paths
    assert "pkg/worker.py" in grounded_paths
    assert "../outside.py" not in grounded_paths
    assert "../outside.py" not in sense["missing_files"]
    assert "pkg/missing_mod.py" in sense["missing_files"]
    complex_entry = next(g for g in sense["grounded_files"] if g["path"] == "pkg/complex_mod.py")
    assert complex_entry["ast_defs"] >= 16
    assert complex_entry["ast_branches"] >= 26


def test_resolve_reasoner_compute_plan_upgrades_from_workspace_sense(tmp_path: Path) -> None:
    _write_complex_py(tmp_path / "pkg" / "heavy.py")
    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db")
    autopsy = FailureAutopsyEngine(recall_engine=recall)
    bg = BeliefGraph(db_path=tmp_path / "belief.sqlite3")
    ledger = BeliefLedgerSynapse(belief_graph=bg)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=tmp_path)

    # Short problem mentioning heavy.py triggers workspace_sense upgrade from reflex -> branch_and_critic
    plan = sibling.resolve_reasoner_compute_plan(
        autopsy_engine=autopsy,
        belief_ledger=ledger,
        cognition_synapse=syn,
        default_repo_root=tmp_path,
        default_escalator=esc,
        problem="Refactor pkg/heavy.py",
        workspace_path=tmp_path,
        task_kind="chat",
    )
    assert plan["workspace_sense"]["recommended_gear"] == "branch_and_critic"
    assert plan["gear"] == "branch_and_critic"

    # Explicit compute_gear is respected
    explicit = sibling.resolve_reasoner_compute_plan(
        autopsy_engine=autopsy,
        belief_ledger=ledger,
        cognition_synapse=syn,
        default_repo_root=tmp_path,
        default_escalator=esc,
        problem="Refactor pkg/heavy.py",
        compute_gear="reflex",
        workspace_path=tmp_path,
        task_kind="chat",
    )
    assert explicit["gear"] == "reflex"


def test_celestia_compute_plan_tool_and_plan_only_mode(tmp_path: Path) -> None:
    _write_complex_py(tmp_path / "pkg" / "heavy.py")

    async def _run() -> None:
        reasoner = celestia_reasoner.CelestiaReasoner(trees_path=tmp_path / "trees.json")
        reg = ToolRegistry()
        sibling.register_celestia_reasoner_tools(reg, reasoner)

        plan_spec = reg.get("celestia_compute_plan")
        assert plan_spec is not None
        assert plan_spec.tier == ToolTier.READ_ONLY

        ctx = ToolContext(thread_id="t_plan", active_workspace_path=str(tmp_path))
        empty = await plan_spec.handler({"problem": ""}, ctx)
        assert empty.ok is False

        ok = await plan_spec.handler({"problem": "Update pkg/heavy.py with sk-1234567890abcdef"}, ctx)
        assert ok.ok is True
        payload = json.loads(ok.output)
        assert payload["ok"] is True
        assert payload["gear"] == "branch_and_critic"
        assert payload["workspace_sense"]["redacted_secret_count"] == 1
        assert "sk-1234567890abcdef" not in ok.output

        # plan_only=True on celestia_reason does not invoke reason()
        called = [False]

        async def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
            called[0] = True
            raise AssertionError("reason() must not be called when plan_only=True")

        reasoner.reason = _boom  # type: ignore[method-assign]
        reason_spec = reg.get("celestia_reason")
        assert reason_spec is not None
        po = await reason_spec.handler({"problem": "Update pkg/heavy.py", "plan_only": True}, ctx)
        assert po.ok is True
        assert called[0] is False
        po_payload = json.loads(po.output)
        assert po_payload["workspace_sense"]["recommended_gear"] == "branch_and_critic"

    asyncio.run(_run())
