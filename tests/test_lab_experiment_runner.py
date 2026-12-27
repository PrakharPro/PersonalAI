from __future__ import annotations

from pathlib import Path
import pytest

from core.tools.experiment_runner import run_contained_experiment
from core.tools.lab_bench import LabContainmentError, run_lab_experiment


def test_run_contained_script_distinct_args_and_ast_summary(tmp_path: Path) -> None:
    script = tmp_path / "calc.py"
    script.write_text(
        "import json\n"
        "import sys\n"
        "def compute(n):\n"
        "    return n * n\n"
        "val = int(sys.argv[1])\n"
        "print(json.dumps({'input': val, 'square': compute(val)}))\n",
        encoding="utf-8",
    )
    r1 = run_contained_experiment(tmp_path, script_path="calc.py", script_args=["3"])
    r2 = run_contained_experiment(tmp_path, script_path="calc.py", script_args=["7"])
    assert r1["ok"] is True and r1["exit_code"] == 0
    assert r1["parsed_json"] == {"input": 3, "square": 9}
    assert r2["parsed_json"] == {"input": 7, "square": 49}
    assert "compute" in r1["ast_summary"]["functions"]
    assert "json" in r1["ast_summary"]["imports"]
    assert r1["ast_summary"]["valid_syntax"] is True


def test_run_contained_inline_code_and_syntax_error(tmp_path: Path) -> None:
    ok_res = run_contained_experiment(tmp_path, code="import json\nprint(json.dumps({'x': 42}))\n")
    assert ok_res["ok"] is True
    assert ok_res["parsed_json"] == {"x": 42}

    bad_res = run_contained_experiment(tmp_path, code="def broken(:\n    pass\n")
    assert bad_res["ok"] is False
    assert bad_res["ast_summary"]["valid_syntax"] is False
    assert "SyntaxError" in bad_res["error"]


def test_run_contained_redacts_secrets_and_blocks_escape(tmp_path: Path) -> None:
    leak_script = tmp_path / "leak.py"
    leak_script.write_text(
        "print('API_KEY=supersecretvalue12345')\n"
        "print('sk-abcdefghijklmnopqrstuvwxyz1234')\n",
        encoding="utf-8",
    )
    res = run_contained_experiment(tmp_path, script_path="leak.py")
    assert res["ok"] is True
    assert "supersecretvalue12345" not in res["stdout"]
    assert "sk-abcdefghijklmnopqrstuvwxyz1234" not in res["stdout"]
    assert "[REDACTED]" in res["stdout"]

    with pytest.raises(LabContainmentError):
        run_contained_experiment(tmp_path, script_path="../outside.py")

    (tmp_path / ".env").write_text("SECRET=abc123\n", encoding="utf-8")
    with pytest.raises(LabContainmentError):
        run_contained_experiment(tmp_path, script_path=".env")


def test_run_contained_timeout(tmp_path: Path) -> None:
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(2.0)\n", encoding="utf-8")
    res = run_contained_experiment(tmp_path, script_path="slow.py", timeout_s=0.15)
    assert res["ok"] is False
    assert res["timed_out"] is True


def test_run_contained_with_venv_introspection(tmp_path: Path) -> None:
    sp = tmp_path / ".venv" / "Lib" / "site-packages"
    sp.mkdir(parents=True)
    dist = sp / "demopkg-1.0.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: demopkg\nVersion: 1.0.0\n", encoding="utf-8")
    (dist / "top_level.txt").write_text("demopkg\n", encoding="utf-8")
    pkg = sp / "demopkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    exp = tmp_path / "exp.py"
    exp.write_text("import json\nprint(json.dumps({'ran': True}))\n", encoding="utf-8")
    res = run_lab_experiment(
        "contained_experiment",
        workspace_root=tmp_path,
        path="exp.py",
        venv_package="demopkg",
        venv_path=tmp_path / ".venv",
    )
    assert res["ok"] is True
    assert res["mode"] == "contained_experiment"
    assert res["parsed_json"] == {"ran": True}
    assert res["venv_introspection"]["ok"] is True
    assert any(s["name"] == "greet" for s in res["venv_introspection"]["signatures"])
