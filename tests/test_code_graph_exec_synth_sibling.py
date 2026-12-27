from __future__ import annotations

import ast
from pathlib import Path

from core.tools.code_graph import query_code_graph
from core.tools.code_graph_exec_synth_sibling import synthesize_executable_from_graph


def _build_repo(tmp_path: Path) -> Path:
    (tmp_path / "core_math.py").write_text(
        "def scale_value(x):\n"
        "    return x * 3\n",
        encoding="utf-8",
    )
    (tmp_path / "pipeline.py").write_text(
        "from core_math import scale_value\n\n"
        "def run_pipeline(v):\n"
        "    return scale_value(v) + 2\n",
        encoding="utf-8",
    )
    (tmp_path / "driver.py").write_text(
        "from pipeline import run_pipeline\n\n"
        "def main(n):\n"
        "    return run_pipeline(n)\n",
        encoding="utf-8",
    )
    return tmp_path


def test_query_code_graph_synthesizes_real_executables(tmp_path: Path) -> None:
    repo = _build_repo(tmp_path)
    res = query_code_graph(repo, mode="who_calls", target="scale_value", db_path=tmp_path / "graph.sqlite3")
    assert res["ok"] is True
    synth = res["synthesized_executables"]
    assert synth["ok"] is True
    assert synth["verified_count"] >= 1
    assert synth["best_variant"] == "call_path_impact_probe"

    probe = synth["variants"][0]
    assert probe["ok"] is True
    assert probe["non_echo_verified"] is True
    tree = ast.parse(probe["source"])
    ns: dict = {}
    exec(compile(tree, "<probe>", "exec"), ns)
    out_callers = ns["run"]({"symbol": "scale_value", "direction": "callers", "max_depth": 3}, None)
    out_empty = ns["run"]({"symbol": "nonexistent_fn", "direction": "callers", "max_depth": 1}, None)
    assert out_callers["ok"] is True
    assert out_callers != out_empty
    assert any("run_pipeline" in item for item in out_callers["reachable"])
    assert "pipeline.py" in out_callers["impacted_files"]


def test_synthesize_hotspot_blast_scorer_distinct_inputs() -> None:
    graph_data = {
        "matches": [{"qualname": "mod_a.fn", "rel_path": "mod_a.py"}],
        "callers": [{"caller_qual": "mod_b.run", "caller_rel": "mod_b.py", "callee_qual": "mod_a.fn", "callee_rel": "mod_a.py"}],
    }
    synth = synthesize_executable_from_graph(graph_data, target="mod_a.fn", mode="blast_radius")
    assert synth["ok"] is True
    scorer = next(v for v in synth["variants"] if v["name"] == "hotspot_blast_scorer")
    assert scorer["ok"] is True
    ns: dict = {}
    exec(compile(ast.parse(scorer["source"]), "<scorer>", "exec"), ns)
    low = ns["run"]({"changed_files": ["mod_a.py"], "weight_caller": 1.0, "weight_dep": 1.0}, None)
    high = ns["run"]({"changed_files": ["mod_a.py"], "weight_caller": 5.0, "weight_dep": 3.0}, None)
    assert high["risk_score"] > low["risk_score"]
