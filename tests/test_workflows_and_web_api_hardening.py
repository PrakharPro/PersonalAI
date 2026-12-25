from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.recall import TemporalRecallEngine
from core.remote_bridge import RemoteBridgeEngine
from core.skills import SkillManager
from core.tools.registry import ToolContext, ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app
from core.workflows import (
    WorkflowDefinition,
    WorkflowEngine,
    _write_json_atomic,
    register_workflow_tools,
)


# ---------------------------------------------------------------------------
# 1. core/workflows.py hardening
# ---------------------------------------------------------------------------


def test_workflows_contains_no_shell_true() -> None:
    src = Path("core/workflows.py").read_text(encoding="utf-8")
    assert "shell=True" not in src


@pytest.mark.asyncio
async def test_workflow_shell_node_executes_chained_command_without_shell_true(
    tmp_path: Path,
) -> None:
    eng = WorkflowEngine(
        workflows_path=tmp_path / "workflows.json",
        runs_path=tmp_path / "workflow_runs.json",
    )
    ok, out = await eng._run_shell_node(
        {"command": "echo ALPHA && echo BETA", "cwd": str(tmp_path)},
        workspace_path=str(tmp_path),
    )
    assert ok is True
    assert "ALPHA" in out
    assert "BETA" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd",
    [
        "format C:",
        "rm -rf /",
        "reg delete HKLM",
    ],
)
async def test_workflow_shell_node_blocks_catastrophic_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cmd: str,
) -> None:
    def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"subprocess.run must not be called for catastrophic command: {cmd!r}")

    monkeypatch.setattr(subprocess, "run", _must_not_run)
    eng = WorkflowEngine(
        workflows_path=tmp_path / "workflows.json",
        runs_path=tmp_path / "workflow_runs.json",
    )
    ok, out = await eng._run_shell_node({"command": cmd}, workspace_path=str(tmp_path))
    assert ok is False
    assert "Blocked catastrophic shell command" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [True, math.nan, math.inf, 0, -5, "bad"])
async def test_workflow_nodes_reject_invalid_timeout_and_nul_cwd(
    tmp_path: Path,
    bad_timeout: Any,
) -> None:
    eng = WorkflowEngine(
        workflows_path=tmp_path / "workflows.json",
        runs_path=tmp_path / "workflow_runs.json",
    )
    ok_sh, msg_sh = await eng._run_shell_node(
        {"command": "echo hi", "timeout_s": bad_timeout},
        workspace_path=str(tmp_path),
    )
    assert ok_sh is False
    assert "timeout_s" in msg_sh

    ok_py, msg_py = await eng._run_python_node(
        {"code": "print('hi')", "timeout_s": bad_timeout},
        workspace_path=str(tmp_path),
    )
    assert ok_py is False
    assert "timeout_s" in msg_py

    # NUL byte in cwd must fall back cleanly instead of raising ValueError
    ok_cwd_sh, out_cwd_sh = await eng._run_shell_node(
        {"command": "echo OK_SHELL", "cwd": "bad\x00path"},
        workspace_path="also\x00bad",
    )
    assert ok_cwd_sh is True
    assert "OK_SHELL" in out_cwd_sh

    ok_cwd_py, out_cwd_py = await eng._run_python_node(
        {"code": "print('OK_PY')", "cwd": "bad\x00path"},
        workspace_path="also\x00bad",
    )
    assert ok_cwd_py is True
    assert "OK_PY" in out_cwd_py


def test_write_json_atomic_cleans_up_tmp_on_replace_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "state.json"

    def _boom(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        _write_json_atomic(target, {"ok": True})

    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    assert not target.exists()


def test_workflow_definition_tags_and_timestamps_validation() -> None:
    wf_str_tag = WorkflowDefinition.from_dict(
        {
            "id": "wf_tags",
            "name": "Tag Check",
            "tags": "git",
            "created_at": math.nan,
            "updated_at": "not-a-timestamp",
            "nodes": [],
        }
    )
    assert wf_str_tag.tags == ["git"]
    assert math.isfinite(wf_str_tag.created_at)
    assert math.isfinite(wf_str_tag.updated_at)

    wf_bool_ts = WorkflowDefinition.from_dict(
        {
            "id": "wf_bool",
            "name": "Bool TS",
            "tags": ["a", " ", 42],
            "created_at": True,
            "updated_at": math.inf,
            "nodes": [],
        }
    )
    assert wf_bool_ts.tags == ["a", "42"]
    assert math.isfinite(wf_bool_ts.created_at) and wf_bool_ts.created_at > 1.0
    assert math.isfinite(wf_bool_ts.updated_at)


def test_workflow_load_skips_corrupt_entry_and_preserves_valid(tmp_path: Path) -> None:
    wf_path = tmp_path / "workflows.json"
    wf_path.write_text(
        json.dumps(
            [
                {
                    "id": "wf_bad",
                    "name": "Corrupt",
                    "nodes": [{"id": "n1", "kind": "invalid_kind"}],
                },
                {
                    "id": "wf_good",
                    "name": "Valid Workflow",
                    "nodes": [{"id": "n1", "kind": "notify", "config": {"message": "ok"}}],
                },
            ]
        ),
        encoding="utf-8",
    )
    eng = WorkflowEngine(workflows_path=wf_path, runs_path=tmp_path / "runs.json")
    assert eng.get_workflow("wf_good") is not None
    assert eng.get_workflow("wf_bad") is None


@pytest.mark.asyncio
async def test_workflow_list_runs_and_tool_validation(tmp_path: Path) -> None:
    eng = WorkflowEngine(
        workflows_path=tmp_path / "workflows.json",
        runs_path=tmp_path / "workflow_runs.json",
    )
    for bad_limit in (True, False, 0, -1, "bad", None, 1.5):
        with pytest.raises(ValueError):
            eng.list_runs(limit=bad_limit)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        register_workflow_tools(None, eng)  # type: ignore[arg-type]

    reg = ToolRegistry()
    register_workflow_tools(reg, eng)
    ctx = ToolContext()
    for bad_limit in (True, 0, -3, "bad", 2.5):
        res = await reg.execute("workflow_manage", {"action": "runs", "limit": bad_limit}, ctx)
        assert not res.ok
        payload = json.loads(res.output)
        assert payload["ok"] is False
        assert "limit" in payload["error"].lower()


# ---------------------------------------------------------------------------
# 2. core/web_server.py REST API hardening
# ---------------------------------------------------------------------------


class _FakeMemory:
    def list_thread_messages(self, _tid: str, limit: int = 1000) -> list[dict[str, Any]]:
        _ = limit
        return [{"id": 1, "role": "user", "content": "hi"}]

    def add_memory(self, content: str, category: str = "facts", **_kw: Any) -> dict[str, Any]:
        return {"id": 1, "content": content, "category": category}

    def update_memory(self, mid: int, **kw: Any) -> dict[str, Any]:
        return {"id": mid, **kw}


class _FakeIndexer:
    def search(self, _query: str, **_kw: Any) -> list[dict[str, Any]]:
        return []


class _FakeCheckpoints:
    def list_checkpoints(self, _ws: str | None = None, *, limit: int = 30) -> list[dict[str, Any]]:
        return [{"limit_seen": limit}]


class _FakeTelemetry:
    def get_analytics(self, *, hours: float = 168.0) -> dict[str, Any]:
        return {"hours_seen": hours}


class _FakeCelestiaReasoner:
    def list_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return [{"limit_seen": limit}]


class _FakeSentinel:
    def get_history(self, *, limit: int = 25) -> dict[str, Any]:
        return {"runs": [], "limit_seen": limit}


class _FakeOuroboros:
    def configure(self, **kw: Any) -> dict[str, Any]:
        return {"ok": True, **kw}


class _FakeGovernor:
    def configure(self, **kw: Any) -> dict[str, Any]:
        return {"ok": True, **kw}


class _FakeSteward:
    def configure(self, **kw: Any) -> dict[str, Any]:
        return {"config": kw}


class _FakeHeavenlyPrinciples:
    def configure_soft_caps(
        self,
        *,
        per_run_soft_cap_tokens: int | None = None,
        daily_soft_cap_tokens: int | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "per_run_soft_cap_tokens": per_run_soft_cap_tokens,
            "daily_soft_cap_tokens": daily_soft_cap_tokens,
        }

    async def request_token_bypass(self, shade_id: str, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "shade_id": shade_id, **kw}


class _FakeShadeConclave:
    def query_meetings(self, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "meetings": [], "kw": kw}

    def get_event_chronicle(self, **kw: Any) -> list[dict[str, Any]]:
        return [{"kw": kw}]


class _FakeCelestiaAutonomy:
    def configure(self, **kw: Any) -> dict[str, Any]:
        return {"ok": True, **kw}


def _make_hardening_client(tmp_path: Path) -> TestClient:
    wctx = WorkbenchContext(
        memory=_FakeMemory(),
        skill_manager=SkillManager(root_dir=tmp_path / "skills"),
        remote_bridge=RemoteBridgeEngine(config_path=tmp_path / "remote.json"),
        recall_engine=TemporalRecallEngine(tmp_path / "recall.db"),
        indexer=_FakeIndexer(),
        checkpoint_manager=_FakeCheckpoints(),
        telemetry_engine=_FakeTelemetry(),
        celestia_reasoner=_FakeCelestiaReasoner(),
        capability_sentinel=_FakeSentinel(),
        ouroboros_engine=_FakeOuroboros(),
        compute_governor=_FakeGovernor(),
        steward_engine=_FakeSteward(),
        heavenly_principles=_FakeHeavenlyPrinciples(),
        shade_conclave=_FakeShadeConclave(),
        celestia_autonomy=_FakeCelestiaAutonomy(),
        config={"uploads_dir": str(tmp_path / "uploads")},
    )
    return TestClient(build_workbench_app(wctx))


def test_web_api_skills_remote_and_recall_error_statuses(tmp_path: Path) -> None:
    recall_eng = TemporalRecallEngine(tmp_path / "recall.db")
    wctx = WorkbenchContext(
        skill_manager=SkillManager(root_dir=tmp_path / "skills"),
        remote_bridge=RemoteBridgeEngine(config_path=tmp_path / "remote.json"),
        recall_engine=recall_eng,
        config={"uploads_dir": str(tmp_path / "uploads")},
    )
    client = TestClient(build_workbench_app(wctx))
    try:
        # POST /api/skills with blank name or non-list triggers -> 400
        r_blank = client.post("/api/skills", json={"name": "   "})
        assert r_blank.status_code == 400
        r_trig = client.post("/api/skills", json={"name": "Valid", "triggers": "not-a-list"})
        assert r_trig.status_code == 400

        # PATCH /api/skills/nonexistent-slug -> 404 (not 500 KeyError)
        r_missing = client.patch("/api/skills/nonexistent-slug", json={"description": "nope"})
        assert r_missing.status_code == 404

        # PATCH /api/skills/{slug} with invalid triggers -> 400
        created = client.post("/api/skills", json={"name": "RealSkill", "description": "ok", "instructions": "do it"})
        assert created.status_code == 200
        slug = created.json()["skill"]["slug"]
        r_bad_patch = client.patch(f"/api/skills/{slug}", json={"triggers": "bad"})
        assert r_bad_patch.status_code == 400

        # POST /api/remote/config invalid webhook / non-bool enabled -> 400
        r_wh = client.post("/api/remote/config", json={"discord_webhook_url": "file:///etc/passwd"})
        assert r_wh.status_code == 400
        r_en = client.post("/api/remote/config", json={"enabled": "false"})
        assert r_en.status_code == 400
    finally:
        recall_eng.close()


def test_web_api_get_query_params_never_500_on_malformed_values(tmp_path: Path) -> None:
    client = _make_hardening_client(tmp_path)
    cases = [
        ("/api/recall/timeline", {"limit": "abc", "since_hours": "nan"}),
        ("/api/recall/search", {"q": "test", "limit": "-5", "since_hours": "inf"}),
        ("/api/recall/clipboard", {"limit": "abc"}),
        ("/api/recall/summary", {"hours": "inf"}),
        ("/api/checkpoints", {"limit": "abc"}),
        ("/api/telemetry/analytics", {"hours": "nan"}),
        ("/api/celestia/history", {"limit": "bad"}),
        ("/api/sentinel/history", {"limit": "bad"}),
        ("/api/celestia/jobs", {"limit": "bad"}),
        ("/api/shades/meetings", {"limit": "bad", "offset": "-9"}),
        ("/api/shades/chronicle", {"limit": "bad"}),
    ]
    for path, params in cases:
        resp = client.get(path, params=params)
        assert resp.status_code == 200, f"{path} {params} returned {resp.status_code}: {resp.text}"
        assert resp.json()["ok"] is True


def test_web_api_post_patch_numeric_and_type_validation(tmp_path: Path) -> None:
    client = _make_hardening_client(tmp_path)

    # /api/threads/{tid}/truncate: "abc" and True -> 400, None -> 200 (default 0)
    assert client.post("/api/threads/thr_1/truncate", json={"keep_count": "abc"}).status_code == 400
    assert client.post("/api/threads/thr_1/truncate", json={"keep_count": True}).status_code == 400
    assert client.post("/api/threads/thr_1/truncate", json={"keep_count": None}).status_code == 200

    # /api/memory & /api/memory/{id}
    assert client.post("/api/memory", json={"content": "hello", "importance": "high"}).status_code == 400
    assert client.patch("/api/memory/1", json={"importance": "bad"}).status_code == 400

    # /api/terminal/exec
    for bad_timeout in ("nan", "bad", True):
        resp = client.post("/api/terminal/exec", json={"command": "echo hi", "timeout": bad_timeout})
        assert resp.status_code == 400, f"timeout={bad_timeout!r} -> {resp.status_code}"

    # /api/knowledge/search
    assert client.post("/api/knowledge/search", json={"query": "foo", "top_k": "bad"}).status_code == 400

    # /api/ouroboros/config
    assert client.patch("/api/ouroboros/config", json={"cadence_s": "inf"}).status_code == 400
    assert client.patch("/api/ouroboros/config", json={"cadence_s": "abc"}).status_code == 400

    # /api/governor/config
    assert client.patch("/api/governor/config", json={"daily_budget_usd": "nan"}).status_code == 400
    assert client.patch("/api/governor/config", json={"daily_budget_usd": "bad"}).status_code == 400

    # /api/steward/config
    assert client.patch("/api/steward/config", json={"max_rpm": "bad"}).status_code == 400
    assert client.patch("/api/steward/config", json={"cadence_s": "inf"}).status_code == 400

    # /api/shades/economy & /api/shades/economy/bypass
    assert client.patch("/api/shades/economy", json={"per_run_soft_cap_tokens": "bad"}).status_code == 400
    assert (
        client.post(
            "/api/shades/economy/bypass",
            json={"shade_id": "time", "reason": "need more", "requested_extra_tokens": "bad"},
        ).status_code
        == 400
    )

    # /api/shades/meetings/call
    assert client.post("/api/shades/meetings/call", json={"max_rounds": "bad"}).status_code == 400
    assert client.post("/api/shades/meetings/call", json={"invitee_ids": "space"}).status_code == 400

    # /api/celestia/autonomy/config
    assert client.patch("/api/celestia/autonomy/config", json={"oversight_cadence_s": "nan"}).status_code == 400
