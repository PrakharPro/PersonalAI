from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from core.tools.code_graph import CodeGraphIndex
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.workspace import WorkspaceManager


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _write_and_bump(path: Path, text: str) -> None:
    prev_ns = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    now_ns = time.time_ns()
    target_ns = max(now_ns, prev_ns + 10_000_000)
    os.utime(path, ns=(target_ns, target_ns))


def test_multihop_call_graph_and_incremental_refresh(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    db = tmp_path / "graph.sqlite3"
    _write_and_bump(pkg / "__init__.py", "")
    _write_and_bump(
        pkg / "leaf.py",
        "def compute_leaf(x: int) -> int:\n    return x + 1\n",
    )
    _write_and_bump(
        pkg / "mid.py",
        "from .leaf import compute_leaf as leaf_fn\n\n"
        "class Worker:\n"
        "    def run(self, x: int) -> int:\n"
        "        return self.helper(x)\n\n"
        "    def helper(self, x: int) -> int:\n"
        "        return leaf_fn(x)\n",
    )
    _write_and_bump(
        pkg / "entry.py",
        "from pkg.mid import Worker\n\n"
        "def dispatch(x: int) -> int:\n"
        "    w = Worker()\n"
        "    return w.run(x)\n",
    )
    _write_and_bump(
        pkg / "orphan.py",
        "def unused_helper() -> int:\n    return 42\n",
    )

    idx = CodeGraphIndex(tmp_path, db_path=db)
    r1 = idx.refresh()
    assert r1["parsed_files"] == 5
    assert r1["deleted_files"] == 0

    # Second refresh without edits must skip re-parsing.
    r2 = idx.refresh()
    assert r2["parsed_files"] == 0
    assert r2["deleted_files"] == 0

    # Multi-hop who_calls on compute_leaf: hop 1 is Worker.helper, hop 2 is Worker.run.
    callers = idx.who_calls("compute_leaf", max_hops=3)
    hops_by_caller = {c["caller_qual"]: c["hop"] for c in callers["callers"]}
    assert hops_by_caller.get("pkg.mid.Worker.helper") == 1
    assert hops_by_caller.get("pkg.mid.Worker.run") == 2

    # Forward callees from Worker.run -> Worker.helper -> compute_leaf.
    callees = idx.callees("pkg.mid.Worker.run", max_hops=3)
    callee_quals = {c["callee_qual"] for c in callees["callees"]}
    assert "pkg.mid.Worker.helper" in callee_quals
    assert "pkg.leaf.compute_leaf" in callee_quals

    # Modify 1 file and delete 1 file -> incremental refresh touches only those.
    _write_and_bump(
        pkg / "leaf.py",
        "def compute_leaf(x: int) -> int:\n    return x + 2\n",
    )
    (pkg / "orphan.py").unlink()
    r3 = idx.refresh()
    assert r3["parsed_files"] == 1
    assert r3["deleted_files"] == 1
    assert idx.who_calls("unused_helper")["matches"] == []


def test_git_cochange_blast_radius_and_hotspots(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    core_py = repo / "app" / "core.py"
    api_py = repo / "app" / "api.py"
    misc_py = repo / "app" / "misc.py"
    init_py = repo / "app" / "__init__.py"
    _write_and_bump(init_py, "")
    _write_and_bump(core_py, "def engine() -> int:\n    return 1\n")
    _write_and_bump(api_py, "from app.core import engine\n\ndef handle() -> int:\n    return engine()\n")
    _write_and_bump(misc_py, "def ping() -> str:\n    return 'ok'\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    # Co-change core.py and api.py twice more.
    for i in (2, 3):
        _write_and_bump(core_py, f"def engine() -> int:\n    return {i}\n")
        _write_and_bump(api_py, f"from app.core import engine\n\ndef handle() -> int:\n    return engine() + {i}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", f"update {i}")

    db = tmp_path / "git_graph.sqlite3"
    idx = CodeGraphIndex(repo, db_path=db)
    r1 = idx.refresh(max_commits=50)
    assert r1["git_refreshed"] is True

    # Cached git HEAD skips re-running git log.
    r2 = idx.refresh(max_commits=50)
    assert r2["git_refreshed"] is False

    cc = idx.cochange("app/core.py")
    assert cc["commits"] == 3
    partners = {p["rel_path"]: p for p in cc["partners"]}
    assert "app/api.py" in partners
    assert partners["app/api.py"]["count"] == 3
    assert partners["app/api.py"]["coupling"] == pytest.approx(1.0)

    blast = idx.blast_radius("engine", max_hops=3)
    affected = {a["rel_path"]: set(a["reasons"]) for a in blast["affected_files"]}
    assert "app/api.py" in affected
    assert {"caller", "importer", "cochange"}.issubset(affected["app/api.py"])
    assert blast["risk_score"] > 0

    hs = idx.hotspots(limit=5)["hotspots"]
    assert hs[0]["rel_path"] in ("app/core.py", "app/api.py")
    assert hs[0]["commits"] == 3
    assert hs[0]["score"] > next(h["score"] for h in hs if h["rel_path"] == "app/misc.py")


async def test_code_graph_registered_readonly_tool(tmp_path: Path) -> None:
    _write_and_bump(tmp_path / "mod_a.py", "def alpha() -> int:\n    return 1\n")
    _write_and_bump(tmp_path / "mod_b.py", "from mod_a import alpha\n\ndef beta() -> int:\n    return alpha()\n")

    reg = ToolRegistry()
    register_code_intel_tools(reg)
    spec = reg.get("code_graph")
    assert spec is not None
    assert spec.tier == ToolTier.READ_ONLY
    assert spec.mutating is False
    assert spec.is_dev_tool is True

    ctx = ToolContext()
    missing = await reg.execute("code_graph", {"mode": "who_calls", "path": str(tmp_path)}, ctx)
    assert missing.ok is False

    res_calls = await reg.execute("code_graph", {"mode": "who_calls", "target": "alpha", "path": str(tmp_path)}, ctx)
    assert res_calls.ok is True
    payload = json.loads(res_calls.output)
    assert payload["ok"] is True
    assert any(c["caller_qual"] == "mod_b.beta" for c in payload["callers"])

    res_blast = await reg.execute("code_graph", {"mode": "blast_radius", "target": "alpha", "path": str(tmp_path)}, ctx)
    assert res_blast.ok is True
    assert any(f["rel_path"] == "mod_b.py" for f in json.loads(res_blast.output)["affected_files"])

    res_stats = await reg.execute("code_graph", {"mode": "stats", "path": str(tmp_path)}, ctx)
    assert res_stats.ok is True
    assert json.loads(res_stats.output)["files"] == 2


async def test_code_graph_explicit_path_and_workspace_targeting(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_and_bump(repo_a / "svc_a.py", "def fn_a() -> int:\n    return 1\n")
    _write_and_bump(repo_a / "caller_a.py", "from svc_a import fn_a\n\ndef call_a() -> int:\n    return fn_a()\n")
    _write_and_bump(repo_b / "svc_b.py", "def fn_b() -> int:\n    return 2\n")
    _write_and_bump(repo_b / "caller_b.py", "from svc_b import fn_b\n\ndef call_b() -> int:\n    return fn_b()\n")

    reg = ToolRegistry()
    register_code_intel_tools(reg)
    ctx = ToolContext(
        workspace_manager=WorkspaceManager({"repo_b": repo_b}, default_workspace="repo_b", project_root=repo_b)
    )

    res_path = await reg.execute("code_graph", {"mode": "who_calls", "target": "fn_a", "path": str(repo_a)}, ctx)
    assert res_path.ok is True
    payload_a = json.loads(res_path.output)
    assert payload_a["scan_root"] == str(repo_a.resolve())
    assert any(c["caller_qual"] == "caller_a.call_a" for c in payload_a["callers"])

    res_ws = await reg.execute("code_graph", {"mode": "who_calls", "target": "fn_b", "workspace": "repo_b"}, ctx)
    assert res_ws.ok is True
    payload_b = json.loads(res_ws.output)
    assert payload_b["scan_root"] == str(repo_b.resolve())
    assert payload_b["target_root"] == "repo_b"
    assert any(c["caller_qual"] == "caller_b.call_b" for c in payload_b["callers"])
