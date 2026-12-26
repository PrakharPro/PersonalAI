from __future__ import annotations

from pathlib import Path

from core.router import ast_call_graph_instrument as instrument
from core.router.ast_call_graph_instrument import analyze_call_graph_complexity, has_code_context
from core.router_intel import RoutingTelemetryEngine, classify_task_kind


def test_plain_prose_skips_ast_parser_and_leaves_route_clean(monkeypatch) -> None:
    text = "Hey, how is your morning going?"
    assert has_code_context(text) is False

    calls: list[str] = []
    real_analyze = instrument.analyze_call_graph_complexity

    def _spy(src: str, *, repo_root: Path | None = None):
        calls.append(src)
        return real_analyze(src, repo_root=repo_root)

    monkeypatch.setattr(instrument, "analyze_call_graph_complexity", _spy)
    assert classify_task_kind(text) == "chat"

    eng = RoutingTelemetryEngine(":memory:")
    try:
        rec = eng.recommend_route(text, available_providers=["deepseek", "gemini"])
        assert rec["task_kind"] == "chat"
        assert rec["compute_gear"] == "reflex"
        assert "call_graph" not in rec
        assert "ast_call_graph_depth" not in rec["compute_escalation"]["components"]
        assert "ast_complexity" not in rec["compute_escalation"]["components"]
        assert calls == []
    finally:
        eng.close()


def test_trivial_python_source_stays_reflex_and_classifies_as_coding() -> None:
    src = "def add(a, b):\n    return a + b\n"
    assert has_code_context(src) is True
    metrics = analyze_call_graph_complexity(src)
    assert metrics["analyzed"] is True
    assert metrics["mode"] == "source"
    assert metrics["function_count"] == 1
    assert metrics["max_call_depth"] == 0
    assert metrics["should_escalate"] is False
    assert metrics["recommended_gear"] == "reflex"
    assert classify_task_kind(src) == "coding"


def test_moderate_call_graph_escalates_to_verify() -> None:
    src = (
        "def leaf(x):\n"
        "    return x + 1\n\n"
        "def mid(x):\n"
        "    return leaf(x) * 2\n\n"
        "def top(x):\n"
        "    return mid(x)\n"
    )
    metrics = analyze_call_graph_complexity(src)
    assert metrics["analyzed"] is True
    assert metrics["max_call_depth"] >= 2
    assert metrics["should_escalate"] is True
    assert metrics["recommended_gear"] == "verify"

    eng = RoutingTelemetryEngine(":memory:")
    try:
        rec = eng.recommend_route(src, available_providers=["deepseek", "gemini"])
        assert rec["task_kind"] == "coding"
        assert rec["compute_gear"] == "verify"
        assert rec["compute_escalation"]["celestia_params"]["use_reasoner"] is True
        assert rec["call_graph"]["max_call_depth"] >= 2
    finally:
        eng.close()


def test_deep_cyclic_call_graph_escalates_to_branch_and_critic() -> None:
    src = (
        "class Pipeline:\n"
        "    def step_e(self, x):\n"
        "        if x > 0:\n"
        "            return self.step_e(x - 1)\n"
        "        return 0\n\n"
        "    def step_d(self, x):\n"
        "        return self.step_e(x) if x else 1\n\n"
        "    def step_c(self, x):\n"
        "        for i in range(x):\n"
        "            x = self.step_d(i)\n"
        "        return x\n\n"
        "    def step_b(self, x):\n"
        "        try:\n"
        "            return self.step_c(x)\n"
        "        except Exception:\n"
        "            return 0\n\n"
        "    def step_a(self, x):\n"
        "        return self.step_b(x)\n"
    )
    metrics = analyze_call_graph_complexity(src)
    assert metrics["analyzed"] is True
    assert metrics["class_count"] == 1
    assert metrics["max_call_depth"] >= 4
    assert metrics["cycle_count"] >= 1
    assert metrics["branch_count"] >= 3
    assert metrics["recommended_gear"] == "branch_and_critic"

    eng = RoutingTelemetryEngine(":memory:")
    try:
        rec = eng.recommend_route(src, available_providers=["deepseek", "gemini"])
        assert rec["compute_gear"] == "branch_and_critic"
        assert rec["recommended_tier"] == "deep"
        assert rec["compute_escalation"]["celestia_params"]["branches"] == 3
        assert rec["compute_escalation"]["components"]["ast_call_graph_depth"] >= 4.0
    finally:
        eng.close()


def test_fenced_code_block_triggers_ast_analysis_and_escalation() -> None:
    prompt = (
        "Please review this:\n"
        "```python\n"
        "def d(x): return d(x - 1) if x > 0 else 1\n"
        "def c(x): return d(x)\n"
        "def b(x): return c(x)\n"
        "def a(x): return b(x)\n"
        "def root(x): return a(x)\n"
        "```\n"
    )
    metrics = analyze_call_graph_complexity(prompt)
    assert metrics["analyzed"] is True
    assert metrics["mode"] == "fenced"
    assert metrics["max_call_depth"] >= 4
    assert metrics["cycle_count"] >= 1
    assert metrics["recommended_gear"] == "branch_and_critic"
    assert classify_task_kind(prompt) == "coding"


def test_single_file_ref_discovers_imported_workspace_modules(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "low.py").write_text(
        "def d():\n"
        "    return 1\n\n"
        "def c():\n"
        "    return d()\n\n"
        "def b():\n"
        "    return c()\n",
        encoding="utf-8",
    )
    (pkg / "high.py").write_text(
        "from pkg.low import b\n\n"
        "def a():\n"
        "    return b()\n",
        encoding="utf-8",
    )

    # Naming only pkg/high.py resolves pkg/low.py automatically via 1-hop import discovery.
    metrics = analyze_call_graph_complexity("Trace pkg/high.py", repo_root=tmp_path)
    assert metrics["analyzed"] is True
    assert metrics["mode"] == "files"
    assert metrics["file_count"] == 2
    assert metrics["max_call_depth"] >= 3
    assert metrics["recommended_gear"] == "branch_and_critic"

    # Dotted module reference also resolves workspace files.
    dotted_metrics = analyze_call_graph_complexity("Inspect pkg.high", repo_root=tmp_path)
    assert dotted_metrics["analyzed"] is True
    assert dotted_metrics["file_count"] == 2
    assert dotted_metrics["max_call_depth"] >= 3


def test_real_workspace_file_routing_uses_live_code_graph() -> None:
    eng = RoutingTelemetryEngine(":memory:")
    try:
        rec = eng.recommend_route(
            "Refactor core/router_intel.py", available_providers=["deepseek", "gemini"]
        )
        assert rec["call_graph"]["analyzed"] is True
        assert rec["call_graph"]["mode"] == "files"
        assert rec["call_graph"]["file_count"] >= 2
        assert rec["call_graph"]["max_call_depth"] >= 1
        assert rec["compute_gear"] in ("verify", "branch_and_critic")

        rec_dotted = eng.recommend_route(
            "Inspect core.router_intel", available_providers=["deepseek", "gemini"]
        )
        assert rec_dotted["call_graph"]["analyzed"] is True
        assert rec_dotted["call_graph"]["file_count"] >= 2
    finally:
        eng.close()


def test_invalid_syntax_and_path_traversal_fail_safely(tmp_path: Path) -> None:
    outside = tmp_path.parent / "secret_outside.py"
    bad_syntax = "def broken(:\n    return 1\n"
    m_bad = analyze_call_graph_complexity(bad_syntax, repo_root=tmp_path)
    assert m_bad["analyzed"] is False

    m_escape = analyze_call_graph_complexity(f"Check ../{outside.name}", repo_root=tmp_path)
    assert m_escape["analyzed"] is False
    assert m_escape["file_count"] == 0
