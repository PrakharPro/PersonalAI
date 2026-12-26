from __future__ import annotations

from pathlib import Path

import pytest

from core.belief_graph import BeliefGraph
from core.instruments.claim_verifier_instrument import (
    ClaimVerifierInstrument,
    verify_before_speak,
)
from core.tools.lab_bench import LabContainmentError, run_lab_experiment


def _make_sample_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pkg").mkdir()
    (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "pkg" / "service.py").write_text(
        "class Engine:\n"
        "    def run_task(self, x: int) -> int:\n"
        "        return compute_value(x)\n\n"
        "def compute_value(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    graph_db = tmp_path / "code_graph.sqlite3"
    belief_db = tmp_path / "belief.sqlite3"
    return ws, graph_db, belief_db


def test_verified_ast_symbols_pass(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    bg = BeliefGraph(db_path=belief_db)
    hyp = bg.add_hypothesis("service_api", "pkg.service.compute_value is safe and supported")
    bg.record_evidence(hyp.id, polarity="support", weight=1.5, summary="Verified by unit tests.")

    code = (
        "from pkg.service import compute_value, Engine\n"
        "def caller():\n"
        "    return compute_value(42)\n"
    )
    res = verify_before_speak(
        ws,
        code=code,
        claims=["pkg.service.Engine.run_task"],
        topic="service_api",
        db_path=graph_db,
        belief_graph=bg,
    )
    assert res["verified"] is True
    assert res["verdict"] == "verified"
    assert res["ast_consulted"] is True
    assert res["belief_ledger_consulted"] is True
    assert "pkg.service.compute_value" in res["verified_symbols"]
    assert "pkg.service.Engine.run_task" in res["verified_symbols"]
    assert "pkg.service.compute_value" in res["graph_hits"]
    assert "pkg.service.Engine.run_task" in res["graph_hits"]
    assert res["graph_hits"]["pkg.service.compute_value"]["matches"]
    assert res["unverified_symbols"] == []
    assert res["contradicted_claims"] == []
    assert res["belief_summary"]["supported_matches"] >= 1
    assert res["ast_index_stats"]["files"] >= 1


def test_hallucinated_api_symbols_blocked(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    code = (
        "from pkg.service import nonexistent_magic_fn\n"
        "def caller():\n"
        "    return nonexistent_magic_fn(1)\n"
    )
    res = verify_before_speak(
        ws,
        code=code,
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    assert res["verified"] is False
    assert res["verdict"] == "blocked_unverified"
    assert res["ast_consulted"] is True
    assert res["belief_ledger_consulted"] is True
    assert "pkg.service.nonexistent_magic_fn" in res["unverified_symbols"]
    assert "pkg.service.nonexistent_magic_fn" not in res["graph_hits"]


def test_qualified_lookup_strict_for_wrong_module(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    res = verify_before_speak(
        ws,
        claims=["wrong_mod.compute_value"],
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    assert res["verified"] is False
    assert res["verdict"] == "blocked_unverified"
    assert "wrong_mod.compute_value" in res["unverified_symbols"]


def test_disproven_belief_blocks_even_existing_ast_symbol(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    bg = BeliefGraph(db_path=belief_db)
    hyp = bg.add_hypothesis("service_api", "compute_value handles negative numbers cleanly")
    bg.record_evidence(
        hyp.id,
        polarity="refute",
        weight=2.0,
        is_falsifier=True,
        summary="Fails on negative inputs in production.",
    )

    res = verify_before_speak(
        ws,
        code="from pkg.service import compute_value\ncompute_value(1)\n",
        topic="service_api",
        db_path=graph_db,
        belief_graph=bg,
    )
    assert res["verified"] is False
    assert res["verdict"] == "blocked_contradicted"
    assert res["belief_ledger_consulted"] is True
    assert len(res["contradicted_claims"]) == 1
    assert res["contradicted_claims"][0]["hypothesis_id"] == hyp.id
    assert "Fails on negative inputs" in res["reason"]


def test_syntax_error_blocked(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    instrument = ClaimVerifierInstrument(ws, db_path=graph_db, belief_db_path=belief_db)
    res = instrument.verify_before_speak(code="def broken(:\n    pass\n")
    assert res.verified is False
    assert res.verdict == "blocked_syntax"
    assert res.ast_consulted is True
    assert res.belief_ledger_consulted is True
    assert res.syntax_error


def test_lab_bench_preflight_allows_verified_code_gen_and_blocks_unverified(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    bg = BeliefGraph(db_path=belief_db)

    sample_code = "from pkg.service import compute_value\ncompute_value(3)\n"
    ok_res = run_lab_experiment(
        "code_gen",
        workspace_root=ws,
        generated_code=sample_code,
        db_path=graph_db,
        belief_graph=bg,
    )
    assert ok_res["ok"] is True
    assert ok_res["mode"] == "code_gen"
    assert ok_res["generated_code"] == sample_code
    assert ok_res["claim_verification"]["verified"] is True
    assert "pkg.service.compute_value" in ok_res["claim_verification"]["graph_hits"]

    with pytest.raises(LabContainmentError, match="blocked_unverified"):
        run_lab_experiment(
            "code_gen",
            workspace_root=ws,
            generated_code="from pkg.service import hallucinated_api\nhallucinated_api()\n",
            db_path=graph_db,
            belief_graph=bg,
        )

    hyp = bg.add_hypothesis("service_api", "compute_value is deprecated and broken")
    bg.record_evidence(
        hyp.id,
        polarity="refute",
        weight=2.0,
        is_falsifier=True,
        summary="Removed due to regression.",
    )
    with pytest.raises(LabContainmentError, match="blocked_contradicted"):
        run_lab_experiment(
            "code_gen",
            workspace_root=ws,
            generated_code="from pkg.service import compute_value\ncompute_value(5)\n",
            claim_topic="service_api",
            db_path=graph_db,
            belief_graph=bg,
        )


def test_lab_bench_gates_other_modes_when_code_gen_flag_set(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    res = run_lab_experiment(
        "code_graph",
        workspace_root=ws,
        graph_mode="who_calls",
        target="compute_value",
        code_gen=True,
        generated_code="from pkg.service import compute_value\ncompute_value(7)\n",
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    assert res["ok"] is True
    assert res["claim_verification"]["verified"] is True

    with pytest.raises(LabContainmentError, match="blocked_unverified"):
        run_lab_experiment(
            "code_graph",
            workspace_root=ws,
            graph_mode="who_calls",
            target="compute_value",
            code_gen=True,
            claims=["pkg.service.missing_symbol"],
            db_path=graph_db,
            belief_db_path=belief_db,
        )


def test_lab_bench_preflight_runs_before_mode_dispatch(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    with pytest.raises(LabContainmentError, match="blocked_unverified"):
        run_lab_experiment(
            "regex",
            workspace_root=ws,
            pattern=None,
            claims=["pkg.service.missing_api"],
            db_path=graph_db,
            belief_db_path=belief_db,
        )


def test_determinism_and_distinct_outputs(tmp_path: Path) -> None:
    ws, graph_db, belief_db = _make_sample_workspace(tmp_path)
    r1 = verify_before_speak(
        ws,
        code="from pkg.service import compute_value\ncompute_value(1)\n",
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    r2 = verify_before_speak(
        ws,
        code="from pkg.service import compute_value\ncompute_value(1)\n",
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    r_bad = verify_before_speak(
        ws,
        code="from pkg.service import fake_fn\nfake_fn()\n",
        db_path=graph_db,
        belief_db_path=belief_db,
    )
    assert r1 == r2
    assert r1["verdict"] != r_bad["verdict"]
    assert r1["verified_symbols"] != r_bad["verified_symbols"]
