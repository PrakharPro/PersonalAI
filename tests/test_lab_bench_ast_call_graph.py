from __future__ import annotations

from pathlib import Path

import pytest

from core.tools.lab_bench import LabContainmentError, run_lab_experiment
from core.tools.lab_bench_call_graph_hook import run_ast_experiment


def _build_repo(root: Path) -> None:
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "math_leaf.py").write_text(
        "def scale(x: int) -> int:\n"
        '    """Scale integer by two."""\n'
        "    return x * 2\n",
        encoding="utf-8",
    )
    (pkg / "service.py").write_text(
        "from pkg.math_leaf import scale\n\n"
        "def compute(n: int) -> int:\n"
        "    return scale(n + 1)\n",
        encoding="utf-8",
    )
    (pkg / "entry.py").write_text(
        "from pkg.service import compute\n\n"
        "def main(n: int) -> int:\n"
        "    return compute(n)\n",
        encoding="utf-8",
    )


def _strip_volatile(res: dict) -> dict:
    out = {k: v for k, v in res.items() if k != "duration_ms"}
    if isinstance(out.get("graph"), dict):
        out["graph"] = {k: v for k, v in out["graph"].items() if k != "refresh"}
    return out


def test_lab_bench_code_graph_executes_modes_and_lab_experiment(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    db = tmp_path / "cg.sqlite3"

    who = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="who_calls", target="scale", db_path=db
    )
    assert who["ok"] is True
    assert who["mode"] == "code_graph"
    assert who["executable_edge_count"] == 2
    assert who["resolved_edge_count"] == 2
    edge = who["executable_edges"][0]
    assert edge["executable"] is True
    assert edge["caller_rel"] == "pkg/service.py"
    assert edge["callee_rel"] == "pkg/math_leaf.py"
    assert "scale(" in edge["call_site"]
    assert who["summary"]["caller_file_counts"] == {"pkg/entry.py": 1, "pkg/service.py": 1}
    assert who["lab_experiment"]["ok"] is True
    assert who["lab_experiment"]["mode"] == "profile"
    assert "duration_ms" not in who["lab_experiment"]

    callees = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="callees", target="main", db_path=db
    )
    assert callees["ok"] is True
    assert callees["executable_edges"][0]["caller_rel"] == "pkg/entry.py"
    assert callees["executable_edges"] != who["executable_edges"]

    blast = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="blast_radius", target="scale", max_hops=3, db_path=db
    )
    assert blast["ok"] is True
    assert blast["executable_edge_count"] >= 2
    assert blast["summary"]["max_hop_observed"] >= 2

    stats = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="stats", db_path=db
    )
    assert stats["ok"] is True
    assert stats["graph"]["mode"] == "stats"
    assert stats["graph"]["files"] >= 3


def test_input_varying_repo_mutation_changes_extracted_edges(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    db = tmp_path / "cg.sqlite3"

    before = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="who_calls", target="scale", db_path=db
    )
    assert before["executable_edge_count"] == 2
    assert before["summary"]["caller_file_counts"] == {"pkg/entry.py": 1, "pkg/service.py": 1}

    (tmp_path / "pkg" / "extra_caller.py").write_text(
        "from pkg.math_leaf import scale\n\n"
        "def alt_compute(v: int) -> int:\n"
        "    return scale(v * 3)\n",
        encoding="utf-8",
    )

    after = run_lab_experiment(
        "code_graph", workspace_root=tmp_path, graph_mode="who_calls", target="scale", db_path=db
    )
    assert after["executable_edge_count"] == 3
    assert after["summary"]["caller_file_counts"] == {
        "pkg/entry.py": 1,
        "pkg/extra_caller.py": 1,
        "pkg/service.py": 1,
    }
    assert after["executable_edges"] != before["executable_edges"]


@pytest.mark.parametrize(
    ("lab_mode", "lab_params"),
    [
        ("profile", None),
        ("property", None),
        ("stats", {"bins": 4}),
        ("regex", {"pattern": r"->", "fuzz_count": 6, "seed": 7}),
    ],
)
def test_hook_supports_all_lab_modes(tmp_path: Path, lab_mode: str, lab_params: dict | None) -> None:
    _build_repo(tmp_path)
    db = tmp_path / "cg.sqlite3"

    res = run_ast_experiment(
        tmp_path,
        graph_mode="who_calls",
        target="scale",
        lab_mode=lab_mode,
        lab_params=lab_params,
        db_path=db,
    )
    assert res["ok"] is True
    assert res["lab_experiment"]["ok"] is True
    assert res["lab_experiment"]["mode"] == lab_mode


def test_hook_determinism_containment_and_validation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _build_repo(ws)
    (tmp_path / "outside").mkdir()
    (ws / ".env").write_text("API_KEY=secret12345\n", encoding="utf-8")
    db = ws / "cg.sqlite3"

    r1 = run_lab_experiment(
        "code_graph", workspace_root=ws, graph_mode="blast_radius", target="scale", db_path=db
    )
    r2 = run_lab_experiment(
        "code_graph", workspace_root=ws, graph_mode="blast_radius", target="scale", db_path=db
    )
    assert _strip_volatile(r1) == _strip_volatile(r2)

    with pytest.raises(LabContainmentError):
        run_ast_experiment(ws, graph_mode="who_calls", target="scale", path="../outside")
    with pytest.raises(LabContainmentError):
        run_ast_experiment(ws, graph_mode="who_calls", target="scale", path=".env")
    with pytest.raises(LabContainmentError):
        run_ast_experiment(ws, graph_mode="who_calls", target="scale", venv_path="../outside")

    bad_mode = run_lab_experiment("code_graph", workspace_root=ws, graph_mode="invalid", target="scale", db_path=db)
    assert bad_mode["ok"] is False
    assert "Invalid graph_mode" in bad_mode["error"]

    no_target = run_lab_experiment("code_graph", workspace_root=ws, graph_mode="who_calls", target="", db_path=db)
    assert no_target["ok"] is False
    assert "target is required" in no_target["error"]
