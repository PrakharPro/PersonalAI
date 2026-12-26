from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.lab_bench import (
    LabContainmentError,
    redact_secrets,
    resolve_contained_path,
    run_lab_experiment,
)
from core.tools.python_interpreter import register_python_interpreter_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def test_regex_fuzzing_determinism_and_capture_groups(tmp_path: Path) -> None:
    log_file = tmp_path / "events.log"
    log_file.write_text("user=alice id=101\nuser=bob id=202\nbad line\n", encoding="utf-8")

    r1 = run_lab_experiment(
        "regex",
        workspace_root=tmp_path,
        path="events.log",
        pattern=r"user=(\w+)\s+id=(\d+)",
        samples=["user=carol id=303"],
        fuzz_count=20,
        seed=7,
    )
    r2 = run_lab_experiment(
        "regex",
        workspace_root=tmp_path,
        path="events.log",
        pattern=r"user=(\w+)\s+id=(\d+)",
        samples=["user=carol id=303"],
        fuzz_count=20,
        seed=7,
    )
    assert r1["ok"] is True
    assert {k: v for k, v in r1.items() if k != "duration_ms"} == {
        k: v for k, v in r2.items() if k != "duration_ms"
    }
    assert r1["total_tested"] == 24
    assert r1["matched_count"] >= 3
    assert r1["capture_group_counts"]["1"] == r1["matched_count"]
    assert r1["capture_group_counts"]["2"] == r1["matched_count"]

    r_other = run_lab_experiment(
        "regex",
        workspace_root=tmp_path,
        path="events.log",
        pattern=r"zzz_never_matches_999",
        samples=["user=carol id=303"],
        fuzz_count=5,
        seed=7,
    )
    assert r_other["matched_count"] == 0
    assert r_other["match_rate"] == 0.0


def test_stats_distribution_inline_and_csv(tmp_path: Path) -> None:
    res = run_lab_experiment(
        "stats",
        workspace_root=tmp_path,
        values=[1, 2, 3, 4, 5, 100, "bad", None, float("nan")],
        bins=4,
    )
    assert res["ok"] is True
    assert res["count"] == 6
    assert res["missing_or_invalid"] == 3
    assert res["min"] == 1.0
    assert res["max"] == 100.0
    assert res["outlier_count"] == 1
    assert len(res["histogram"]) == 4
    assert sum(b["count"] for b in res["histogram"]) == 6

    csv_file = tmp_path / "metrics.csv"
    csv_file.write_text("name,latency\na,10\nb,20\nc,30\nd,bad\n", encoding="utf-8")
    csv_res = run_lab_experiment(
        "stats",
        workspace_root=tmp_path,
        path="metrics.csv",
        column="latency",
        bins=3,
    )
    assert csv_res["ok"] is True
    assert csv_res["count"] == 3
    assert csv_res["missing_or_invalid"] == 1
    assert csv_res["mean"] == 20.0
    assert csv_res["median"] == 20.0


def test_profile_csv_json_and_jsonl(tmp_path: Path) -> None:
    csv_file = tmp_path / "users.csv"
    csv_file.write_text("name,age\nalice,30\nbob,\ncarol,40\n", encoding="utf-8")
    prof_csv = run_lab_experiment("profile", workspace_root=tmp_path, path="users.csv")
    assert prof_csv["ok"] is True
    assert prof_csv["format"] == "csv"
    assert prof_csv["row_count"] == 3
    assert prof_csv["column_count"] == 2
    assert prof_csv["columns"]["age"]["null_count"] == 1
    assert prof_csv["columns"]["age"]["null_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert prof_csv["columns"]["age"]["numeric_summary"]["mean"] == 35.0

    json_file = tmp_path / "records.json"
    json_file.write_text(json.dumps([{"id": 1, "tag": "a"}, {"id": 2, "tag": "a"}]), encoding="utf-8")
    prof_json = run_lab_experiment("profile", workspace_root=tmp_path, path="records.json")
    assert prof_json["ok"] is True
    assert prof_json["format"] == "json"
    assert prof_json["columns"]["tag"]["unique_count"] == 1

    jsonl_file = tmp_path / "stream.jsonl"
    jsonl_file.write_text('{"k": 1}\n{"k": 2}\n', encoding="utf-8")
    prof_jsonl = run_lab_experiment("profile", workspace_root=tmp_path, path="stream.jsonl")
    assert prof_jsonl["ok"] is True
    assert prof_jsonl["format"] == "jsonl"
    assert prof_jsonl["row_count"] == 2


def test_property_checks_pass_and_counterexamples(tmp_path: Path) -> None:
    rows = [
        {"id": 1, "score": 10, "code": "AB-1", "tier": "pro", "ts": 1},
        {"id": 2, "score": 150, "code": "BAD", "tier": "free", "ts": 2},
        {"id": 2, "score": 50, "code": "CD-2", "tier": "vip", "ts": 1},
        {"id": 3, "score": None, "code": "EF-3", "tier": "pro", "ts": 3},
    ]
    res = run_lab_experiment(
        "property",
        workspace_root=tmp_path,
        data=rows,
        checks=[
            {"name": "score_non_null", "op": "non_null", "field": "score"},
            {"name": "id_int", "op": "type_is", "field": "id", "type": "int"},
            {"name": "score_range", "op": "range", "field": "score", "min": 0, "max": 100},
            {"name": "code_fmt", "op": "regex_match", "field": "code", "pattern": r"^[A-Z]{2}-\d+$"},
            {"name": "tier_valid", "op": "in_set", "field": "tier", "values": ["free", "pro"]},
            {"name": "id_unique", "op": "unique", "field": "id"},
            {"name": "ts_inc", "op": "monotonic_inc", "field": "ts"},
        ],
    )
    assert res["ok"] is True
    assert res["all_passed"] is False
    by_name = {c["name"]: c for c in res["checks"]}
    assert by_name["id_int"]["passed"] is True
    assert by_name["score_non_null"]["failure_count"] == 1
    assert by_name["score_range"]["failure_count"] == 2
    assert by_name["code_fmt"]["counterexamples"][0]["row"] == 1
    assert by_name["tier_valid"]["failure_count"] == 1
    assert by_name["id_unique"]["failure_count"] == 1
    assert by_name["ts_inc"]["failure_count"] == 1


def test_containment_blocks_traversal_outside_and_env_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=supersecret123", encoding="utf-8")
    (ws / ".env.local").write_text("TOKEN=supersecret456", encoding="utf-8")

    with pytest.raises(LabContainmentError):
        resolve_contained_path(ws, "../secret.txt")
    with pytest.raises(LabContainmentError):
        resolve_contained_path(ws, str(outside))
    with pytest.raises(LabContainmentError):
        resolve_contained_path(ws, ".env")
    with pytest.raises(LabContainmentError):
        resolve_contained_path(ws, ".env.local")


def test_secret_redaction_covers_known_patterns(tmp_path: Path) -> None:
    secrets = [
        "sk-1234567890abcdef1234",
        "AIzaSyA12345678901234567890",
        "ghp_1234567890abcdef123456",
        "AKIAIOSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
    ]
    sample_file = tmp_path / "leak.log"
    sample_file.write_text(
        "\n".join(
            [
                *secrets,
                "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
                "MY_API_KEY=verysecretvalue99",
            ]
        ),
        encoding="utf-8",
    )
    res = run_lab_experiment("regex", workspace_root=tmp_path, path="leak.log", pattern=r".+")
    serialized = json.dumps(res)
    for sec in secrets:
        assert sec not in serialized
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in serialized
    assert "verysecretvalue99" not in serialized
    assert "[REDACTED]" in serialized
    assert redact_secrets({"k": ["sk-abcdefghijklmnop123"]}) == {"k": ["[REDACTED]"]}


def test_timeout_bound_clamped_and_triggers_cleanly(tmp_path: Path) -> None:
    from core.tools.lab_bench import _LabTimeoutError

    clamped = run_lab_experiment("stats", workspace_root=tmp_path, values=[1, 2, 3], timeout_s=999.0)
    assert clamped["ok"] is True
    assert clamped["timeout_s"] == 4.9

    with patch("core.tools.lab_bench._check_deadline", side_effect=_LabTimeoutError("deadline")):
        timed_out = run_lab_experiment("stats", workspace_root=tmp_path, values=[1, 2, 3], timeout_s=0.05)
    assert timed_out["ok"] is False
    assert timed_out["timed_out"] is True


def test_lab_bench_tool_registration_and_execution(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_python_interpreter_tools(reg)
    spec = reg.get("lab_bench")
    assert spec is not None
    assert spec.tier == ToolTier.READ_ONLY
    assert spec.mutating is False
    assert spec.is_dev_tool is True

    ctx = ToolContext(active_workspace_path=str(tmp_path))
    data_file = tmp_path / "nums.csv"
    data_file.write_text("v\n10\n20\n30\n", encoding="utf-8")

    ok_res = asyncio.run(
        reg.execute(
            "lab_bench",
            {"mode": "stats", "path": "nums.csv", "column": "v", "cwd": str(tmp_path)},
            ctx,
        )
    )
    assert ok_res.ok is True
    payload = json.loads(ok_res.output)
    assert payload["mean"] == 20.0

    blocked = asyncio.run(
        reg.execute(
            "lab_bench",
            {"mode": "profile", "path": "../escape.csv", "cwd": str(tmp_path)},
            ctx,
        )
    )
    assert blocked.ok is False
    assert blocked.denied is True
    assert json.loads(blocked.output)["blocked"] is True


def test_code_intel_tools_registers_lab_bench(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_code_intel_tools(reg)
    spec = reg.get("lab_bench")
    assert spec is not None
    assert spec.tier == ToolTier.READ_ONLY
    assert spec.mutating is False

    # Idempotent when python_interpreter registration is also invoked
    register_python_interpreter_tools(reg)
    assert reg.get("lab_bench") is not None

    csv_file = tmp_path / "users.csv"
    csv_file.write_text("name,score\na,1\nb,2\n", encoding="utf-8")
    ctx = ToolContext(active_workspace_path=str(tmp_path))
    res = asyncio.run(reg.execute("lab_bench", {"mode": "profile", "path": "users.csv", "cwd": str(tmp_path)}, ctx))
    assert res.ok is True
    assert json.loads(res.output)["row_count"] == 2


def test_python_exec_delegates_lab_experiment(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_python_interpreter_tools(reg)
    ctx = ToolContext(active_workspace_path=str(tmp_path))
    nums = tmp_path / "nums.csv"
    nums.write_text("v\n10\n20\n30\n", encoding="utf-8")

    ok_res = asyncio.run(
        reg.execute(
            "python_exec",
            {
                "code": "",
                "cwd": str(tmp_path),
                "lab_experiment": {"mode": "stats", "path": "nums.csv", "column": "v"},
            },
            ctx,
        )
    )
    assert ok_res.ok is True
    payload = json.loads(ok_res.output)
    assert payload["mode"] == "stats"
    assert payload["mean"] == 20.0

    blocked = asyncio.run(
        reg.execute(
            "python_exec",
            {
                "code": "",
                "cwd": str(tmp_path),
                "lab_experiment": {"mode": "profile", "path": "../escape.csv"},
            },
            ctx,
        )
    )
    assert blocked.ok is False
    assert blocked.denied is True
    assert json.loads(blocked.output)["blocked"] is True
