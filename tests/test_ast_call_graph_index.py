from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.cognition import ast_call_graph_index
from core.cognition.ast_call_graph_index import (
    ASTCallGraphIndex,
    build_ast_call_graph_index,
    extract_ast_call_edges,
)
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_extract_ast_call_edges_inline_fenced_nested_and_syntax_error() -> None:
    md_snippet = (
        "Explanation:\n"
        "```python\n"
        "import os\n"
        "from pathlib import Path as P\n\n"
        "class Pipeline:\n"
        "    def run(self, x):\n"
        "        def inner():\n"
        "            return helper_leaf()\n"
        "        self.prepare(x)\n"
        "        return inner()\n"
        "```\n"
    )
    res = extract_ast_call_edges(source_text=md_snippet, max_edges=10)
    assert res["syntax_error"] == ""
    assert res["imports"]["os"] == "os"
    assert res["imports"]["P"] == "pathlib.Path"
    pairs = {(e["caller"], e["callee"]) for e in res["edges"]}
    assert ("Pipeline.run", "Pipeline.prepare") in pairs
    assert ("Pipeline.run", "inner") in pairs
    assert ("Pipeline.run.inner", "helper_leaf") in pairs

    capped = extract_ast_call_edges(source_text=md_snippet, max_edges=2)
    assert len(capped["edges"]) == 2

    bad = extract_ast_call_edges(source_text="def broken(:\n    pass\n")
    assert bad["edges"] == []
    assert bad["imports"] == {}
    assert bad["syntax_error"] != ""


def test_extract_ast_call_edges_file_grounding_and_env_guard(tmp_path: Path) -> None:
    sample = tmp_path / "sample_mod.py"
    sample.write_text(
        "from math import sqrt\n\n"
        "def leaf(v):\n"
        "    return sqrt(v)\n\n"
        "def entry(v):\n"
        "    return leaf(v) + 1\n",
        encoding="utf-8",
    )
    res = extract_ast_call_edges(file_path=sample, rel_path="sample_mod.py", max_edges=40)
    assert res["syntax_error"] == ""
    assert "leaf" in res["defined_symbols"]
    assert "entry" in res["defined_symbols"]
    assert res["imports"]["sqrt"] == "math.sqrt"
    assert any(e["caller"] == "entry" and e["callee"] == "leaf" and e["grounded"] is True for e in res["edges"])

    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    blocked = extract_ast_call_edges(file_path=env_file)
    assert blocked["edges"] == []
    assert "Blocked access" in blocked["syntax_error"]

    evolver_path = PROJECT_ROOT / "core" / "prompt_evolver.py"
    real_res = extract_ast_call_edges(file_path=evolver_path, rel_path="core/prompt_evolver.py", max_edges=40)
    assert real_res["syntax_error"] == ""
    assert "_deterministic_fitness" in real_res["defined_symbols"]
    assert any(e["grounded"] is True for e in real_res["edges"])


def test_ast_call_graph_index_queries_and_paths(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text(
        "def step_a():\n"
        "    return step_b()\n\n"
        "def step_b():\n"
        "    return step_c()\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "def step_c():\n"
        "    return leaf_fn()\n\n"
        "class Engine:\n"
        "    def execute(self):\n"
        "        return self.dispatch()\n\n"
        "    def dispatch(self):\n"
        "        return step_a()\n",
        encoding="utf-8",
    )
    ignored = tmp_path / "__pycache__"
    ignored.mkdir()
    (ignored / "skip.py").write_text("def ignored_fn():\n    pass\n", encoding="utf-8")

    idx = ASTCallGraphIndex()
    summary = idx.index_directory(tmp_path, max_files=20, max_edges_per_file=50)
    assert summary["indexed_files"] == 2
    assert summary["total_edges"] >= 5
    assert summary["syntax_errors"] == {}

    assert any(e["callee"] == "step_b" for e in idx.callees_of("step_a"))
    assert any(e["caller"] == "step_a" for e in idx.callers_of("step_b"))
    assert any(e["caller"] == "Engine.execute" for e in idx.callers_of("dispatch"))

    paths = idx.bfs_call_paths("step_a", "leaf_fn", max_depth=4, max_paths=5)
    assert ["step_a", "step_b", "step_c", "leaf_fn"] in paths

    hood = idx.neighborhood("step_b", depth=1)
    assert "step_a" in hood["callers"]
    assert "step_c" in hood["callees"]
    assert "a.py" in hood["files"]

    built = build_ast_call_graph_index([tmp_path / "a.py", tmp_path / "b.py"], workspace_root=tmp_path)
    assert built.summary()["indexed_files"] == 2


def test_belief_ledger_synapse_wires_ast_call_graph_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    real_extract = ast_call_graph_index.extract_ast_call_edges

    def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"args": args, "kwargs": kwargs})
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ast_call_graph_index, "extract_ast_call_edges", _spy)

    mod_file = tmp_path / "worker.py"
    mod_file.write_text(
        "def run_job():\n"
        "    return compute_score()\n\n"
        "def compute_score():\n"
        "    return normalize_val()\n",
        encoding="utf-8",
    )

    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    syn = BeliefLedgerSynapse(belief_graph=bg)
    hyp = bg.add_hypothesis("ast index wiring", "Verify worker.py call path", prior=0.5)

    res = syn.register_hypothesis_edge(
        topic="ast index wiring",
        hypothesis_id=hyp.id,
        caller="run_job",
        callee="compute_score",
        source_file=str(mod_file),
        code_snippet="def snippet_entry():\n    return run_job()\n",
        workspace_root=tmp_path,
        record_evidence=True,
    )
    assert res["ok"] is True
    assert res["edges_recorded"] >= 2
    assert len(calls) == 2

    idx = build_ast_call_graph_index([mod_file], workspace_root=tmp_path)
    hood = idx.neighborhood("compute_score", depth=1)
    assert "run_job" in hood["callers"]
    assert "normalize_val" in hood["callees"]
