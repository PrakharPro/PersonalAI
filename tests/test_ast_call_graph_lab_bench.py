from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.tools.ast_call_graph_lab_bench import (
    introspect_venv_signatures,
    run_code_graph_experiment,
)
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.lab_bench import LabContainmentError
from core.tools.registry import ToolContext, ToolRegistry


def _build_sample_repo(root: Path) -> None:
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "beta.py").write_text(
        "def compute(x: int) -> int:\n"
        '    """Double an integer value."""\n'
        "    return x * 2\n",
        encoding="utf-8",
    )
    (pkg / "alpha.py").write_text(
        "from pkg.beta import compute\n\n"
        "def orchestrate(n: int) -> int:\n"
        "    return compute(n + 1)\n",
        encoding="utf-8",
    )


def _build_sample_venv(root: Path) -> Path:
    venv = root / ".venv"
    sp = venv / "Lib" / "site-packages"
    pkg = sp / "demo_pkg"
    dist = sp / "demo_pkg-1.0.0.dist-info"
    pkg.mkdir(parents=True, exist_ok=True)
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        "Name: demo_pkg\n"
        "Version: 1.0.0\n"
        "Summary: Demo package with API_KEY=mysecretvalue999 in summary\n",
        encoding="utf-8",
    )
    (dist / "top_level.txt").write_text("demo_pkg\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        '"""Demo module docstring with Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456."""\n\n'
        "def fetch_item(item_id: str, timeout: float = 5.0) -> dict:\n"
        '    """Fetch item. Uses sk-testsecret1234567890abcd for testing."""\n'
        "    return {'id': item_id}\n\n"
        "class Client:\n"
        '    """HTTP client wrapper."""\n'
        "    def __init__(self, base_url: str) -> None:\n"
        '        """Initialize client with API_KEY=mysecretvalue999."""\n'
        "        self.base_url = base_url\n\n"
        "    def ping(self) -> bool:\n"
        '        """Check health using -----BEGIN RSA PRIVATE KEY-----ABC-----END RSA PRIVATE KEY-----."""\n'
        "        return True\n",
        encoding="utf-8",
    )
    return venv


def test_executable_edges_forwarded_to_lab_bench(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    who = run_code_graph_experiment(
        tmp_path, mode="who_calls", target="compute", lab_mode="profile", db_path=db,
    )
    assert who["ok"] is True
    assert who["executable_edge_count"] >= 1
    edge = who["executable_edges"][0]
    assert edge["executable"] is True
    assert edge["resolved"] is True
    assert edge["caller_rel"] == "pkg/alpha.py"
    assert edge["callee_rel"] == "pkg/beta.py"
    assert edge["line"] >= 1
    assert "compute(" in edge["call_site"]

    # Directly verify extracted edges were forwarded into lab_bench.run_lab_experiment("profile")
    lab = who["lab_experiment"]
    assert lab["ok"] is True
    assert lab["mode"] == "profile"
    assert lab["row_count"] == len(who["executable_edges"])
    assert lab["columns"]["caller_rel"]["top_values"][0]["value"] == "pkg/alpha.py"
    assert lab["columns"]["callee_rel"]["top_values"][0]["value"] == "pkg/beta.py"
    # No .venv present and no venv_package/venv_path given -> conditionally skipped
    assert who["venv_introspection"]["skipped"] is True

    callees = run_code_graph_experiment(
        tmp_path, mode="callees", target="orchestrate", lab_mode="property", db_path=db,
    )
    assert callees["ok"] is True
    assert callees["executable_edge_count"] >= 1
    assert callees["lab_experiment"]["all_passed"] is True


def test_sandboxed_lab_bench_modes_and_determinism(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    stats = run_code_graph_experiment(
        tmp_path, mode="who_calls", target="compute", lab_mode="stats",
        lab_params={"bins": 4}, db_path=db,
    )
    assert stats["lab_experiment"]["ok"] is True
    assert stats["lab_experiment"]["count"] == len(stats["executable_edges"])

    rx_a = run_code_graph_experiment(
        tmp_path, mode="who_calls", target="compute", lab_mode="regex",
        lab_params={"pattern": r"->", "fuzz_count": 10, "seed": 42}, db_path=db,
    )
    rx_b = run_code_graph_experiment(
        tmp_path, mode="who_calls", target="compute", lab_mode="regex",
        lab_params={"pattern": r"->", "fuzz_count": 10, "seed": 42}, db_path=db,
    )
    assert rx_a["lab_experiment"]["ok"] is True
    assert rx_a["lab_experiment"]["match_rate"] == rx_b["lab_experiment"]["match_rate"]
    assert rx_a["lab_experiment"]["total_tested"] == rx_b["lab_experiment"]["total_tested"]

    (tmp_path / ".env").write_text("SECRET=topsecret123\n", encoding="utf-8")
    with pytest.raises(LabContainmentError):
        run_code_graph_experiment(
            tmp_path, mode="who_calls", target="compute", lab_mode="profile",
            lab_params={"path": ".env"}, db_path=db,
        )
    with pytest.raises(LabContainmentError):
        run_code_graph_experiment(
            tmp_path, mode="who_calls", target="compute", lab_mode="profile",
            lab_params={"path": "../outside.txt"}, db_path=db,
        )


def test_venv_signature_introspection_redacts_secrets_and_returns_docstrings(tmp_path: Path) -> None:
    venv = _build_sample_venv(tmp_path)
    res = introspect_venv_signatures(package="demo_pkg", venv_path=venv)
    assert res["ok"] is True
    assert res["found"] is True
    sigs = {s["qualname"]: s for s in res["signatures"]}
    assert "fetch_item" in sigs
    assert "Client.__init__" in sigs
    assert "Client.ping" in sigs
    assert "item_id: str" in sigs["fetch_item"]["signature"]
    assert "Fetch item." in sigs["fetch_item"]["doc"]
    assert "[REDACTED]" in sigs["fetch_item"]["doc"]

    serialized = json.dumps(res)
    for leaked in ("sk-testsecret1234567890abcd", "mysecretvalue999", "eyJhbGciOiJIUzI1NiJ9.abcdef123456", "BEGIN RSA PRIVATE KEY"):
        assert leaked not in serialized


def test_input_validation(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    assert run_code_graph_experiment(tmp_path, mode="bogus")["ok"] is False
    assert run_code_graph_experiment(tmp_path, mode="who_calls", target="")["ok"] is False
    assert run_code_graph_experiment(tmp_path, mode="who_calls", target="compute", lab_mode="invalid")["ok"] is False


def test_register_code_intel_tools_surfaces_edges_lab_and_venv(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    _build_sample_venv(tmp_path)
    (tmp_path / ".env").write_text("TOKEN=shouldnotleak999\n", encoding="utf-8")

    registry = ToolRegistry()
    register_code_intel_tools(registry)
    register_code_intel_tools(registry)  # idempotent

    spec = registry.get("code_graph_lab_bench")
    assert spec is not None
    ctx = ToolContext(state=None, thread_id="t1")

    res = asyncio.run(
        spec.handler(
            {
                "mode": "who_calls",
                "target": "compute",
                "path": str(tmp_path),
                "lab_mode": "profile",
                "venv_package": "demo_pkg",
            },
            ctx,
        )
    )
    assert res.ok is True
    payload = json.loads(res.output)
    assert payload["target_root"] == str(tmp_path)
    assert payload["executable_edge_count"] >= 1
    assert payload["lab_experiment"]["ok"] is True
    assert payload["lab_experiment"]["columns"]["caller_rel"]["top_values"][0]["value"] == "pkg/alpha.py"
    assert payload["venv_introspection"]["ok"] is True
    assert len(payload["venv_introspection"]["signatures"]) >= 3
    assert "graph" not in payload  # surfaced payload, not raw dict echo
    assert "sk-testsecret1234567890abcd" not in res.output
    assert "[REDACTED]" in res.output
    assert "lab=profile:ok" in res.summary
    assert "sig(s)" in res.summary

    blocked = asyncio.run(
        spec.handler(
            {
                "mode": "who_calls",
                "target": "compute",
                "path": str(tmp_path),
                "lab_mode": "profile",
                "lab_params": {"path": ".env"},
            },
            ctx,
        )
    )
    assert blocked.ok is False
    assert blocked.denied is True
