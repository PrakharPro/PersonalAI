from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from core.synapses.code_intel_synapse import execute_code_graph
from core.tools.lab_bench import LabContainmentError, run_lab_experiment


def _build_sample_repo(root: Path) -> None:
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "leaf.py").write_text(
        "def double_val(x: int) -> int:\n"
        '    """Return twice the integer value."""\n'
        "    return x * 2\n",
        encoding="utf-8",
    )
    (pkg / "mid.py").write_text(
        "from pkg.leaf import double_val\n\n"
        "def transform(n: int) -> int:\n"
        "    return double_val(n + 1)\n",
        encoding="utf-8",
    )
    (pkg / "top.py").write_text(
        "from pkg.mid import transform\n\n"
        "def orchestrate(n: int) -> int:\n"
        "    return transform(n)\n",
        encoding="utf-8",
    )


def _build_sample_venv(root: Path) -> Path:
    venv = root / ".venv"
    sp = venv / "Lib" / "site-packages"
    pkg = sp / "sample_lib"
    dist = sp / "sample_lib-1.0.0.dist-info"
    pkg.mkdir(parents=True, exist_ok=True)
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        "Name: sample_lib\n"
        "Version: 1.0.0\n"
        "Summary: Sample package with API_KEY=supersecretvalue999\n",
        encoding="utf-8",
    )
    (dist / "top_level.txt").write_text("sample_lib\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        '"""Module doc with Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456."""\n\n'
        "def fetch_record(record_id: str, timeout: float = 3.0) -> dict:\n"
        '    """Fetch record. Uses sk-testsecret1234567890abcd in docs."""\n'
        "    return {'id': record_id}\n\n"
        "class Client:\n"
        '    """Client wrapper."""\n'
        "    def __init__(self, endpoint: str) -> None:\n"
        '        """Init with API_KEY=anothersecret12345."""\n'
        "        self.endpoint = endpoint\n\n"
        "    def ping(self) -> bool:\n"
        '        """Check health using -----BEGIN RSA PRIVATE KEY-----XYZ-----END RSA PRIVATE KEY-----."""\n'
        "        return True\n",
        encoding="utf-8",
    )
    return venv


def test_lab_bench_code_graph_modes_and_distinct_outputs(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    who = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="who_calls",
        target="double_val",
        db_path=db,
    )
    assert who["ok"] is True
    assert who["mode"] == "code_graph"
    assert who["graph_mode"] == "who_calls"
    assert who["executable_edge_count"] >= 1
    assert who["resolved_edge_count"] >= 1
    edge = who["executable_edges"][0]
    assert edge["executable"] is True
    assert edge["resolved"] is True
    assert edge["caller_rel"] == "pkg/mid.py"
    assert edge["callee_rel"] == "pkg/leaf.py"
    assert "double_val(" in edge["call_site"]
    assert who["summary"]["unique_callers"] >= 1
    assert who["summary"]["unique_callees"] >= 1
    assert who["summary"]["files_touched"] >= 2
    assert who["venv_introspection"]["skipped"] is True

    callees = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="callees",
        target="orchestrate",
        db_path=db,
    )
    assert callees["ok"] is True
    assert callees["executable_edge_count"] >= 1
    assert callees["executable_edges"][0]["caller_rel"] == "pkg/top.py"
    assert callees["executable_edges"] != who["executable_edges"]

    blast = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="blast_radius",
        target="double_val",
        max_hops=3,
        db_path=db,
    )
    assert blast["ok"] is True
    assert blast["executable_edge_count"] >= 2
    assert blast["summary"]["max_hop_observed"] >= 2

    stats = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="stats",
        db_path=db,
    )
    assert stats["ok"] is True
    assert stats["graph"]["mode"] == "stats"
    assert stats["graph"]["files"] >= 3


def test_code_graph_determinism(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    r1 = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="blast_radius",
        target="double_val",
        db_path=db,
    )
    r2 = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="blast_radius",
        target="double_val",
        db_path=db,
    )
    def _strip_volatile(res: dict) -> dict:
        out = {k: v for k, v in res.items() if k != "duration_ms"}
        out["graph"] = {k: v for k, v in out["graph"].items() if k != "refresh"}
        return out

    assert _strip_volatile(r1) == _strip_volatile(r2)


def test_code_graph_venv_introspection_and_redaction(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    _build_sample_venv(tmp_path)
    db = tmp_path / "graph.sqlite3"

    res = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="who_calls",
        target="double_val",
        venv_package="sample_lib",
        db_path=db,
    )
    assert res["ok"] is True
    venv_info = res["venv_introspection"]
    assert venv_info["ok"] is True
    assert venv_info["found"] is True
    sigs = {s["qualname"]: s for s in venv_info["signatures"]}
    assert "fetch_record" in sigs
    assert "Client.__init__" in sigs
    assert "Client.ping" in sigs
    assert "record_id: str" in sigs["fetch_record"]["signature"]
    assert "[REDACTED]" in sigs["fetch_record"]["doc"]

    serialized = json.dumps(res)
    for secret in (
        "sk-testsecret1234567890abcd",
        "supersecretvalue999",
        "anothersecret12345",
        "eyJhbGciOiJIUzI1NiJ9.abcdef123456",
        "BEGIN RSA PRIVATE KEY",
    ):
        assert secret not in serialized


def test_code_graph_containment_blocks_escape_and_env(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _build_sample_repo(ws)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_venv = tmp_path / "outside_venv"
    outside_venv.mkdir()
    (ws / ".env").write_text("API_KEY=secret1234567\n", encoding="utf-8")

    with pytest.raises(LabContainmentError):
        run_lab_experiment(
            "code_graph",
            workspace_root=ws,
            graph_mode="who_calls",
            target="double_val",
            path="../outside",
        )
    with pytest.raises(LabContainmentError):
        run_lab_experiment(
            "code_graph",
            workspace_root=ws,
            graph_mode="who_calls",
            target="double_val",
            path=".env",
        )
    with pytest.raises(LabContainmentError):
        run_lab_experiment(
            "code_graph",
            workspace_root=ws,
            graph_mode="who_calls",
            target="double_val",
            venv_path="../outside_venv",
        )


def test_code_graph_validation_and_timeout(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    bad_mode = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="bogus",
        target="double_val",
        db_path=db,
    )
    assert bad_mode["ok"] is False
    assert "Invalid graph_mode" in bad_mode["error"]

    missing_target = run_lab_experiment(
        "code_graph",
        workspace_root=tmp_path,
        graph_mode="who_calls",
        target="",
        db_path=db,
    )
    assert missing_target["ok"] is False
    assert "target is required" in missing_target["error"]

    with patch("core.synapses.code_intel_synapse._check_deadline", side_effect=TimeoutError("deadline hit")):
        timed_out = run_lab_experiment(
            "code_graph",
            workspace_root=tmp_path,
            graph_mode="who_calls",
            target="double_val",
            timeout_s=0.05,
            db_path=db,
        )
    assert timed_out["ok"] is False
    assert timed_out["timed_out"] is True


def test_execute_code_graph_file_path_defaults_target(tmp_path: Path) -> None:
    _build_sample_repo(tmp_path)
    db = tmp_path / "graph.sqlite3"

    res = execute_code_graph(
        tmp_path,
        graph_mode="who_calls",
        path="pkg/leaf.py",
        db_path=db,
    )
    assert res["ok"] is True
    assert res["target"] == "pkg/leaf.py"
    assert res["scan_root"] == str(tmp_path.resolve(strict=False))
    assert res["executable_edge_count"] >= 1
