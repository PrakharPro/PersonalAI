from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from core.celestia_reasoner import CelestiaReasoner
from core.tools import code_graph_index
from core.tools.registry import ToolContext, ToolRegistry


def _make_sample_workspace(tmp_path: Path) -> Path:
    (tmp_path / "leaf.py").write_text(
        "def compute_leaf(x):\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "mid.py").write_text(
        "from leaf import compute_leaf\n\n"
        "class Processor:\n"
        "    def run_step(self, val):\n"
        "        return self._wrap(val)\n\n"
        "    def _wrap(self, val):\n"
        "        return compute_leaf(val) + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "entry.py").write_text(
        "from mid import Processor\n\n"
        "def top_entry(n):\n"
        "    p = Processor()\n"
        "    return p.run_step(n)\n",
        encoding="utf-8",
    )
    return tmp_path


def test_build_call_graph_and_query_paths(tmp_path: Path) -> None:
    ws = _make_sample_workspace(tmp_path)
    graph = code_graph_index.build_call_graph(ws)
    assert graph["files_indexed"] == 3
    assert "leaf.compute_leaf" in graph["symbols"]
    assert "mid.Processor._wrap" in graph["symbols"]

    res = code_graph_index.query_call_paths(graph, "compute_leaf", direction="both", max_hops=4)
    assert res["matched_symbols"] == ["leaf.compute_leaf"]
    assert "mid.Processor._wrap" in res["direct_callers"]
    hop_nodes = [item["node"] for item in res["caller_paths"]]
    assert "mid.Processor.run_step" in hop_nodes

    down = code_graph_index.query_call_paths(graph, "run_step", direction="callees", max_hops=3)
    down_nodes = [item["node"] for item in down["callee_paths"]]
    assert "mid.Processor._wrap" in down_nodes
    assert "leaf.compute_leaf" in down_nodes


def test_reasoner_registers_and_executes_code_graph_tool(tmp_path: Path) -> None:
    ws = _make_sample_workspace(tmp_path)
    reg = ToolRegistry()
    with patch("core.tools.code_graph_index.build_call_graph", wraps=code_graph_index.build_call_graph) as spy:
        summary = CelestiaReasoner.register_celestia_reasoner_tools(reg, workspace_root=ws)
        assert spy.called
    assert summary["ok"] is True
    assert summary["files_indexed"] == 3

    spec = reg.get("celestia_code_graph")
    assert spec is not None
    ctx = ToolContext(active_workspace_path=str(ws))
    result = asyncio.run(spec.handler({"target": "compute_leaf", "direction": "callers", "max_hops": 3}, ctx))
    assert result.ok is True
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert "mid.Processor._wrap" in payload["direct_callers"]
    assert payload["files_indexed"] == 3
