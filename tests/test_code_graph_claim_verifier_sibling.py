from __future__ import annotations

from pathlib import Path

from core.synapses.code_graph_claim_verifier_sibling import (
    ASTCallEdge,
    extract_ast_call_edges,
    falsify_cited_symbols,
)
from core.tools.code_graph import query_code_graph


def test_falsify_cited_symbols_passes_for_real_ast_symbols(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def helper(x):\n"
        "    return x + 1\n\n"
        "def entry(x):\n"
        "    return helper(x)\n",
        encoding="utf-8",
    )
    graph_data = {
        "seed_files": ["app.py"],
        "matches": [{"rel_path": "app.py", "qualname": "app.entry", "name": "entry"}],
        "callers": [
            {
                "caller_rel": "app.py",
                "callee_rel": "app.py",
                "caller_qual": "app.entry",
                "callee_qual": "app.helper",
                "line": 5,
            }
        ],
    }
    res = falsify_cited_symbols(tmp_path, graph_data, target="entry")
    assert res["ok"] is True
    assert res["all_verified"] is True
    assert res["verified_paths"] == ["app.py"]
    assert res["falsified_paths"] == []
    assert res["falsified_symbols"] == []
    assert res["falsified_edges"] == []
    assert res["ast_call_edges_checked"] >= 1


def test_falsify_cited_symbols_flags_missing_file_and_ghost_symbol(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text("def actual_fn():\n    return 1\n", encoding="utf-8")
    graph_data = {
        "seed_files": ["real.py", "deleted_mod.py"],
        "matches": [
            {"rel_path": "real.py", "qualname": "real.ghost_fn", "name": "ghost_fn"},
            {"rel_path": "real.py", "qualname": "real.actual_fn", "name": "actual_fn"},
        ],
    }
    res = falsify_cited_symbols(tmp_path, graph_data, target="ghost_fn")
    assert res["all_verified"] is False
    assert any(p["path"] == "deleted_mod.py" and p["reason"] == "file_missing" for p in res["falsified_paths"])
    assert any(s["symbol"] == "real.ghost_fn" and s["reason"] == "symbol_not_in_ast" for s in res["falsified_symbols"])
    assert "real.actual_fn" in res["verified_symbols"]


def test_extract_ast_call_edges_and_falsify_stale_edge(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(
        "def a():\n    return b()\n\ndef b():\n    return 42\n",
        encoding="utf-8",
    )
    edges = extract_ast_call_edges(tmp_path, ["mod.py"])
    assert edges
    assert all(isinstance(e, ASTCallEdge) and e.verified_on_disk for e in edges)
    assert any(e.callee_raw == "b" for e in edges)

    stale_data = {
        "seed_files": ["mod.py"],
        "callers": [
            {
                "caller_rel": "mod.py",
                "callee_rel": "mod.py",
                "caller_qual": "mod.a",
                "callee_qual": "mod.nonexistent_callee",
                "line": 99,
            }
        ],
    }
    res = falsify_cited_symbols(tmp_path, stale_data)
    assert res["all_verified"] is False
    assert len(res["falsified_edges"]) == 1
    assert res["falsified_edges"][0]["reason"] == "edge_not_in_ast"


def test_query_code_graph_wires_claim_verification(tmp_path: Path) -> None:
    (tmp_path / "svc.py").write_text(
        "def leaf():\n    return 'ok'\n\ndef caller():\n    return leaf()\n",
        encoding="utf-8",
    )
    ok_res = query_code_graph(tmp_path, mode="who_calls", target="leaf")
    assert "claim_verification" in ok_res
    assert ok_res["claim_verification"]["all_verified"] is True
    assert "svc.py" in ok_res["claim_verification"]["verified_paths"]

    ghost_res = query_code_graph(tmp_path, mode="who_calls", target="does_not_exist_anywhere")
    assert "claim_verification" in ghost_res
    assert ghost_res["claim_verification"]["all_verified"] is False
    assert any(s["symbol"] == "does_not_exist_anywhere" for s in ghost_res["claim_verification"]["falsified_symbols"])
