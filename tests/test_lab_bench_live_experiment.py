from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.tools.lab_bench import LabContainmentError, run_lab_experiment


def test_run_lab_experiment_executes_contained_script_with_varying_inputs(tmp_path: Path) -> None:
    script = tmp_path / "calc.py"
    script.write_text(
        "import json, sys\n"
        "n = int(sys.argv[1])\n"
        "print(json.dumps({'input': n, 'square': n * n, 'triple': n * 3}))\n",
        encoding="utf-8",
    )

    res_a = run_lab_experiment("script", workspace_root=tmp_path, path="calc.py", script_args=["7"])
    res_b = run_lab_experiment("script", workspace_root=tmp_path, path="calc.py", script_args=["13"])

    assert res_a["ok"] is True
    assert res_a["exit_code"] == 0
    assert res_a["timed_out"] is False
    assert res_a["parsed_json"] == {"input": 7, "square": 49, "triple": 21}

    assert res_b["ok"] is True
    assert res_b["exit_code"] == 0
    assert res_b["parsed_json"] == {"input": 13, "square": 169, "triple": 39}
    assert res_a["parsed_json"] != res_b["parsed_json"]


def test_run_lab_experiment_redacts_secrets_in_stdout_and_stderr(tmp_path: Path) -> None:
    script = tmp_path / "leak.py"
    script.write_text(
        "import sys\n"
        "print('key=sk-1234567890abcdefghijklmnop')\n"
        "print('Authorization: Bearer supersecret_token_value_12345')\n"
        "sys.stderr.write('OPENAI_API_KEY=secret_value_999\\n')\n"
        "sys.stderr.write('gkey=AIzaSyDummyKeyValue1234567890123\\n')\n",
        encoding="utf-8",
    )

    res = run_lab_experiment("script", workspace_root=tmp_path, path="leak.py")
    assert res["ok"] is True
    blob = json.dumps(res)
    for raw_secret in (
        "sk-1234567890abcdefghijklmnop",
        "supersecret_token_value_12345",
        "secret_value_999",
        "AIzaSyDummyKeyValue1234567890123",
    ):
        assert raw_secret not in blob
    assert "[REDACTED]" in res["stdout"]
    assert "[REDACTED]" in res["stderr"]


def test_run_lab_experiment_blocks_traversal_and_env(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=abc123456\n", encoding="utf-8")

    with pytest.raises(LabContainmentError):
        run_lab_experiment("script", workspace_root=tmp_path, path="../escape.py")

    with pytest.raises(LabContainmentError):
        run_lab_experiment("script", workspace_root=tmp_path, path=".env")


def test_run_lab_experiment_handles_timeout_and_nonzero_exit(tmp_path: Path) -> None:
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(2.0)\n", encoding="utf-8")
    t_res = run_lab_experiment("script", workspace_root=tmp_path, path="slow.py", timeout_s=0.25)
    assert t_res["ok"] is False
    assert t_res["timed_out"] is True
    assert t_res["exit_code"] == -1

    fail = tmp_path / "fail.py"
    fail.write_text("import sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n", encoding="utf-8")
    f_res = run_lab_experiment("script", workspace_root=tmp_path, path="fail.py")
    assert f_res["ok"] is False
    assert f_res["timed_out"] is False
    assert f_res["exit_code"] == 2
    assert "boom" in f_res["stderr"]
