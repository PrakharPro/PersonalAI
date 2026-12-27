from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.synapses.code_intel_ast_call_graph_sibling import (
    extract_executable_edges,
    summarize_ast_edges,
)
from core.tools.code_graph import query_code_graph


def test_extract_executable_edges_scope_import_await_dynamic() -> None:
    src = (
        "from pkg.mod import helper_fn as hfn\n\n"
        "async def fetch_async(x):\n"
        "    return x + 1\n\n"
        "class Worker:\n"
        "    def helper(self, v):\n"
        "        return v * 2\n\n"
        "    async def run(self, items, fn_map):\n"
        "        a = self.helper(3)\n"
        "        b = hfn(a, mode='fast')\n"
        "        c = await fetch_async(b)\n"
        "        return fn_map[0](c)\n"
    )
    tree = ast.parse(src)
    edges = extract_executable_edges(tree, module="app.worker", rel_path="app/worker.py")
    assert edges

    by_raw = {e["callee_raw"]: e for e in edges}
    assert by_raw["Worker.helper"]["callee_qual"] == "app.worker.Worker.helper"
    assert by_raw["Worker.helper"]["resolved"] is True
    assert by_raw["Worker.helper"]["executable"] is True

    assert by_raw["hfn"]["callee_qual"] == "pkg.mod.helper_fn"
    assert by_raw["hfn"]["arg_count"] == 2
    assert by_raw["hfn"]["kwarg_names"] == ["mode"]

    assert by_raw["fetch_async"]["is_await"] is True
    assert by_raw["fetch_async"]["callee_qual"] == "app.worker.fetch_async"

    assert by_raw["<dynamic>"]["is_dynamic"] is True
    assert by_raw["<dynamic>"]["executable"] is False

    summary = summarize_ast_edges(edges)
    assert summary["total_edges"] == len(edges)
    assert summary["await_edges"] == 1
    assert summary["dynamic_edges"] == 1
    assert summary["resolved_edges"] >= 3


def test_extract_executable_edges_blocks_env_path(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=123456\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        extract_executable_edges(env_file)
    demo = tmp_path / "demo.py"
    demo.write_text("def a():\n    return b()\ndef b():\n    return 1\n", encoding="utf-8")
    edges = extract_executable_edges(demo, module="demo", rel_path="demo.py")
    assert len(edges) == 1
    assert edges[0]["callee_qual"] == "demo.b"


def test_query_code_graph_wires_ast_sibling_hook(tmp_path: Path) -> None:
    (tmp_path / "alpha.py").write_text(
        "from beta import compute\n\ndef entry(x):\n    return compute(x)\n",
        encoding="utf-8",
    )
    (tmp_path / "beta.py").write_text(
        "def compute(x):\n    return helper(x)\n\ndef helper(y):\n    return y + 1\n",
        encoding="utf-8",
    )
    res_callees = query_code_graph(tmp_path, mode="callees", target="entry")
    assert res_callees["ok"] is True
    assert "executable_edges" in res_callees
    assert "executable_edge_summary" in res_callees
    assert res_callees["executable_edge_summary"]["executable_edges"] >= 1
    assert any(e["callee_qual"] == "beta.compute" for e in res_callees["executable_edges"])

    res_callers = query_code_graph(tmp_path, mode="who_calls", target="compute")
    assert res_callers["ok"] is True
    assert any(e["caller_qual"].endswith("entry") for e in res_callers["executable_edges"])


def test_sibling_module_line_count_under_cap() -> None:
    sibling = Path("core/synapses/code_intel_ast_call_graph_sibling.py")
    lines = sibling.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 360
