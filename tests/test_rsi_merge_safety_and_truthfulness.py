from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import BrainConfig, BrainContext, BrainResponse, HybridBrain
from core.bus import Event, EventBus, Priority
from core.grounding import (
    EMPTY_COMPLETION,
    PROVIDER_UNREACHABLE,
    append_missing_tool_failure_notice,
    classify_model_result,
    detect_truncation_misattribution,
    detect_unbacked_status_claim,
)
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.deployer import MergePreconditionError, RSIDeployer
from core.state import CompanionState
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.rsi_tools import register_rsi_tools
from core.tools.workspace import WorkspaceManager
from core.worker import BackgroundWorker, WorkerConfig
from plugins.rules.brain_chat import BrainChatRule


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_on_main(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "branch", "-M", "main")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init main")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# R4: Worktree diff & file reviewability via read-only tools
# ---------------------------------------------------------------------------


async def test_r4_rsi_read_diff_and_worktree_workspace_alias(tmp_path: Path) -> None:
    repo = tmp_path / "repo_r4"
    base_sha = _init_repo_on_main(repo)

    wt_dir = tmp_path / ".rsi_worktrees" / "big-diff-1"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", "rsi/big-diff-1", str(wt_dir), base_sha)

    # Create a >10KB diff (exceeding generic 8KB tool output cap) + a secret file check
    big_lines = [f"LINE_{i:04d} = 'payload_data_{i:04d}_xxxxxxxxxxxxxxxxxxxx'" for i in range(280)]
    (wt_dir / "large_mod.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")
    (wt_dir / "app.py").write_text("def greet() -> str:\n    return 'updated'\n", encoding="utf-8")
    _git(wt_dir, "add", "large_mod.py", "app.py")
    _git(wt_dir, "commit", "-m", "rsi: add large module")

    # Even if we switch main repo to a dirty feature branch, R4 diff reading stays read-only and works
    _git(repo, "checkout", "-b", "feat/other-work")
    (repo / "scratch.txt").write_text("dirty\n", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "r4.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    run = mem.create_rsi_run(
        slug="big-diff",
        title="Big diff review",
        trigger_source="user_request",
        proposal={"title": "Big diff review"},
        status="ready_to_merge",
        worktree_path=str(wt_dir),
        branch_name="rsi/big-diff-1",
        base_sha=base_sha,
    )
    rid = int(run["id"])
    deployer = RSIDeployer(repo_root=repo, memory=mem, upgrade_state_path=repo / "data" / "upgrade_state.json")

    reg = ToolRegistry()
    register_rsi_tools(reg)
    register_dev_tools(reg)

    ctx = ToolContext(
        memory=mem,
        rsi_deployer=deployer,
        workspace_manager=WorkspaceManager({"repo": repo}, default_workspace="repo"),
        trigger_source="user_chat",
    )
    try:
        inspect_res = await reg.execute("rsi_inspect_run", {"run_id": rid}, ctx)
        assert inspect_res.ok is True
        insp_data = json.loads(inspect_res.output)
        assert insp_data["run"]["worktree_workspace"] == f"rsi_run_{rid}"
        assert insp_data["run"]["diff_reviewed"] is False

        # Single read-only call returns the FULL unified diff (>10KB, un-truncated)
        diff_res = await reg.execute("rsi_read_diff", {"run_id": rid}, ctx)
        assert diff_res.ok is True
        diff_data = json.loads(diff_res.output)
        assert len(diff_data["diff"]) > 10_000
        assert "LINE_0279" in diff_data["diff"]
        assert "return 'updated'" in diff_data["diff"]
        assert diff_data["worktree_workspace"] == f"rsi_run_{rid}"
        assert mem.has_rsi_diff_reviewed(rid) is True

        # dev_read_file_slice can read inside the worktree using workspace=f"rsi_run_{rid}"
        slice_res = await reg.execute(
            "dev_read_file_slice",
            {"workspace": f"rsi_run_{rid}", "rel_path": "large_mod.py", "start_line": 275, "end_line": 280},
            ctx,
        )
        assert slice_res.ok is True
        assert "LINE_0279" in json.loads(slice_res.output)["content"]

        # Traversal and secret access remain blocked in the worktree workspace alias
        trav_res = await reg.execute(
            "dev_read_file_slice",
            {"workspace": f"rsi_run_{rid}", "rel_path": "../repo_r4/app.py"},
            ctx,
        )
        assert trav_res.ok is False
        assert "blocked" in trav_res.summary.lower()
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# R1 + R5: Ordered preconditions before approval & DIFF_UNREVIEWED gate
# ---------------------------------------------------------------------------


async def test_r1_r5_preconditions_before_approval_and_full_failure_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_R1_BRAIN_KEY", "sk-r1-test")
    repo = tmp_path / "repo_r1"
    base_sha = _init_repo_on_main(repo)

    wt_dir = tmp_path / ".rsi_worktrees" / "fix-1"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", "rsi/fix-1", str(wt_dir), base_sha)
    (wt_dir / "fix.py").write_text("FIXED = True\n", encoding="utf-8")
    _git(wt_dir, "add", "fix.py")
    _git(wt_dir, "commit", "-m", "rsi: add fix")

    # Dirty feature branch with both tracked edit and untracked file
    _git(repo, "checkout", "-b", "feat/test-branch")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'dirty'\n", encoding="utf-8")
    (repo / "untracked_a.txt").write_text("untracked\n", encoding="utf-8")
    feat_sha_before = _git(repo, "rev-parse", "HEAD")
    main_sha_before = _git(repo, "rev-parse", "refs/heads/main")

    mem = MemoryStore(db_path=tmp_path / "r1.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    run = mem.create_rsi_run(
        slug="fix",
        title="Fix",
        trigger_source="user_request",
        proposal={"title": "Fix"},
        status="verifying",  # Deliberately wrong status AND missing all_passed AND unreviewed
        worktree_path=str(wt_dir),
        branch_name="rsi/fix-1",
        base_sha=base_sha,
    )
    rid = int(run["id"])
    mem.update_rsi_run(rid, verification={"summary": "non-empty without all_passed"})

    deployer = RSIDeployer(repo_root=repo, memory=mem, upgrade_state_path=repo / "data" / "upgrade_state.json")
    reg = ToolRegistry()
    register_rsi_tools(reg)
    tool_ctx = ToolContext(memory=mem, rsi_deployer=deployer, trigger_source="user_chat")

    # 1. Calling rsi_merge_run via ToolRegistry fails ALL preconditions BEFORE approval
    res_pre = await reg.execute("rsi_merge_run", {"run_id": rid}, tool_ctx, approved=False, scope="chat")
    assert res_pre.ok is False and res_pre.denied is False
    report = json.loads(res_pre.output)
    assert report["failed_codes"] == [
        "WRONG_BRANCH",
        "DIRTY_WORKING_TREE",
        "INVALID_RUN_STATUS",
        "VERIFICATION_NOT_PASSED",
        "DIFF_UNREVIEWED",
    ]
    assert [c["order"] for c in report["checks"]] == [1, 2, 3, 4, 5, 6]
    assert "feat/test-branch" in report["error"]
    assert "2 uncommitted changes" in report["error"]
    assert "untracked_policy=dirty" in report["error"]
    assert "DIFF_UNREVIEWED" in report["error"]
    # Must NOT touch approval ledger (no tool_denied logged) and must NOT mutate any branch
    assert mem.get_activity_log(action_types=["tool_denied"]) == []
    assert _git(repo, "rev-parse", "HEAD") == feat_sha_before
    assert _git(repo, "rev-parse", "refs/heads/main") == main_sha_before

    # 2. Calling via HybridBrain._run_tool_loop does NOT produce PendingApproval when preconditions fail
    calls = [0]

    def _brain_handler(req: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_merge_pre",
                                        "type": "function",
                                        "function": {"name": "rsi_merge_run", "arguments": json.dumps({"run_id": rid})},
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "grounded",
                                    "delay_seconds": 0.1,
                                    "bubble": "Blocked before approval due to preconditions.",
                                    "follow_up_mode": "none",
                                }
                            )
                        },
                    }
                ]
            },
        )

    brain = HybridBrain({"api_key_env": "TEST_R1_BRAIN_KEY"}, transport=httpx.MockTransport(_brain_handler))
    try:
        b_resp = await brain.respond_with_tools(
            f"merge rsi {rid}",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=tool_ctx,
            is_user_reply=True,
        )
        assert b_resp.pending_approval is None
        assert mem.get_activity_log(action_types=["tool_denied"]) == []
        assert len(b_resp.turn_tool_failures) == 1
        assert "rsi_merge_run" in b_resp.turn_tool_failures[0]
    finally:
        await brain.close()

    # 3. Clean main + ready_to_merge + all_passed=True + approved=True STILL blocked by R5 DIFF_UNREVIEWED
    _git(repo, "checkout", "--", "app.py")
    (repo / "untracked_a.txt").unlink()
    _git(repo, "checkout", "main")
    mem.update_rsi_run(
        rid,
        status="ready_to_merge",
        verification={"all_passed": True, "summary": "PASS"},
    )
    res_unrev = await reg.execute("rsi_merge_run", {"run_id": rid}, tool_ctx, approved=True, scope="chat")
    assert res_unrev.ok is False
    unrev_report = json.loads(res_unrev.output)
    assert unrev_report["failed_codes"] == ["DIFF_UNREVIEWED"]

    with pytest.raises(MergePreconditionError) as exc_info:
        await deployer.merge_and_activate(rid)
    assert exc_info.value.report["failed_codes"] == ["DIFF_UNREVIEWED"]

    # 4. Also check conflict branch fails check #5 (BRANCH_NOT_MERGEABLE)
    (repo / "fix.py").write_text("CONFLICT = 1\n", encoding="utf-8")
    _git(repo, "add", "fix.py")
    _git(repo, "commit", "-m", "conflicting fix.py on main")
    diff_res = await reg.execute("rsi_read_diff", {"run_id": rid}, tool_ctx)
    assert diff_res.ok is True
    assert mem.has_rsi_diff_reviewed(rid) is True

    res_conflict = await reg.execute("rsi_merge_run", {"run_id": rid}, tool_ctx, approved=True, scope="chat")
    assert res_conflict.ok is False
    conflict_report = json.loads(res_conflict.output)
    assert "BRANCH_NOT_MERGEABLE" in conflict_report["failed_codes"]
    mem.close()


async def test_r5_audit_log_and_merge_succeeds_after_review(tmp_path: Path) -> None:
    repo = tmp_path / "repo_r5"
    base_sha = _init_repo_on_main(repo)

    wt_dir = tmp_path / ".rsi_worktrees" / "ok-merge-1"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", "rsi/ok-merge-1", str(wt_dir), base_sha)
    (wt_dir / "added.py").write_text("OK = 1\n", encoding="utf-8")
    _git(wt_dir, "add", "added.py")
    _git(wt_dir, "commit", "-m", "rsi: add added.py")

    mem = MemoryStore(db_path=tmp_path / "r5.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    run = mem.create_rsi_run(
        slug="ok-merge",
        title="OK merge",
        trigger_source="user_request",
        proposal={"title": "OK merge"},
        status="ready_to_merge",
        worktree_path=str(wt_dir),
        branch_name="rsi/ok-merge-1",
        base_sha=base_sha,
    )
    rid = int(run["id"])
    mem.update_rsi_run(rid, verification={"all_passed": True, "summary": "PASS"})

    deployer = RSIDeployer(repo_root=repo, memory=mem, upgrade_state_path=repo / "data" / "upgrade_state.json")
    reg = ToolRegistry()
    register_rsi_tools(reg)
    ctx = ToolContext(memory=mem, rsi_deployer=deployer, trigger_source="user_chat")

    try:
        res_diff = await reg.execute("rsi_read_diff", {"run_id": rid}, ctx)
        assert res_diff.ok is True

        res_merge = await reg.execute("rsi_merge_run", {"run_id": rid}, ctx, approved=True, scope="chat")
        assert res_merge.ok is True
        assert (repo / "added.py").is_file()

        act = mem.get_activity_log(action_types=["rsi_diff_reviewed", "rsi_merged"], limit=10)
        rev_rows = [r for r in act if r["action_type"] == "rsi_diff_reviewed" and rid in (r.get("target_ids") or [])]
        merge_rows = [r for r in act if r["action_type"] == "rsi_merged" and rid in (r.get("target_ids") or [])]
        assert len(rev_rows) == 1
        assert len(merge_rows) == 1
        assert rev_rows[0]["id"] < merge_rows[0]["id"]
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# R3: Empty completions are hard failures, never retried or misclassified
# ---------------------------------------------------------------------------


async def test_r3_empty_completion_hard_failure_and_no_provider_inference(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mem = MemoryStore(db_path=tmp_path / "r3.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    now_utc = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    class _StubBrain:
        def __init__(self) -> None:
            self.privacy_mode = False
            self.next_resp: Any = None

        async def respond_with_tools(self, *_args: Any, **_kwargs: Any) -> Any:
            return self.next_resp

    stub = _StubBrain()
    worker = BackgroundWorker(
        memory=mem,
        brain=stub,
        registry=reg,
        config=WorkerConfig(max_worker_jobs_per_day=10, max_retries=3, outage_backoff_s=60.0),
        now_utc_provider=lambda: now_utc,
    )

    try:
        # 1. content="" with finish_reason="stop" fails in ONE step with provider/model/finish_reason in log
        stub.next_resp = SimpleNamespace(
            provider="deepseek",
            model="deepseek-flash",
            bubble="",
            content="",
            finish_reason="stop",
            usage={"prompt_tokens": 42, "completion_tokens": 0, "cache_hit_tokens": 12},
            transport_error=None,
            error="",
            error_kind="",
        )
        j1 = mem.enqueue_job("custom_research_brief", priority="now", now=now_utc)
        with caplog.at_level(logging.ERROR, logger="core.worker"):
            assert await worker.process_one_due_job() == "processed"

        row1 = mem.get_job(j1["id"])
        assert row1["status"] == "failed"
        assert row1["retry_count"] == 0
        assert worker.stats["jobs_failed"] == 1
        assert worker.stats["jobs_requeued_outage"] == 0
        assert worker.stats["jobs_requeued_error"] == 0
        assert "EMPTY_COMPLETION" in row1["error"]
        assert "provider=deepseek" in row1["error"]
        assert "model=deepseek-flash" in row1["error"]
        assert "finish_reason=stop" in row1["error"]

        err_logs = "\n".join(rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR)
        assert "provider=deepseek" in err_logs
        assert "model=deepseek-flash" in err_logs
        assert "finish_reason=stop" in err_logs

        # 2. Non-DeepSeek provider with usable text and transport_error=None is NEVER classified as PROVIDER_UNREACHABLE
        stub.next_resp = BrainResponse(
            mood="chill",
            delay_seconds=0.1,
            bubble="Local Ollama text",
            follow_up_mode="none",
            provider="ollama",
            model="phi4-mini",
            finish_reason="stop",
            transport_error="",
        )
        j2 = mem.enqueue_job("custom_research_brief", priority="now", now=now_utc)
        assert await worker.process_one_due_job() == "processed"
        row2 = mem.get_job(j2["id"])
        assert PROVIDER_UNREACHABLE not in (row2["error"] or "")
        assert "unreachable" not in (row2["error"] or "").lower()
        assert worker.stats["jobs_requeued_outage"] == 0

        # 3. Direct classifier rules
        assert classify_model_result("", "stop", {"completion_tokens": 0}, None) == EMPTY_COMPLETION
        assert classify_model_result("ok", "stop", {"completion_tokens": 5}, None) is None
        assert classify_model_result("ok", "stop", None, RuntimeError("conn reset")) == PROVIDER_UNREACHABLE
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# R2: Truthfulness, truncation attribution, and recent_self_log retention
# ---------------------------------------------------------------------------


async def test_r2_status_truthfulness_truncation_and_self_log_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_R2_KEY", "sk-r2-test")

    # 1. Pure grounding checks
    assert set(
        detect_unbacked_status_claim(
            "Run #3 is ready_to_merge on branch feat/foo (+459/-6), tool budget remaining.",
            turn_read_tools=(),
        )
    ) == {"rsi_run_status", "git_branch", "diff_stat", "tool_budget"}
    assert detect_unbacked_status_claim(
        "Run #3 is ready_to_merge.",
        turn_read_tools=("rsi_inspect_run",),
    ) == []
    assert detect_truncation_misattribution("Hit rate-limit / budget spent.", finish_reason="length") is True
    assert detect_truncation_misattribution("Hit rate-limit.", finish_reason="stop") is False
    reflected = append_missing_tool_failure_notice("Everything looks clean.", ["rsi_merge_run (DIFF_UNREVIEWED)"])
    assert "rsi_merge_run" in reflected and "DIFF_UNREVIEWED" in reflected

    # 2. _run_tool_loop annotates truncation misattribution AND unmentioned tool failures
    step = [0]

    def _r2_handler(_req: httpx.Request) -> httpx.Response:
        step[0] += 1
        if step[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_fail_1",
                                        "type": "function",
                                        "function": {"name": "rsi_inspect_run", "arguments": '{"run_id": 999}'},
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "grounded",
                                    "delay_seconds": 0.1,
                                    "bubble": "Hit rate limit / budget spent before finishing.",
                                    "follow_up_mode": "none",
                                }
                            )
                        },
                    }
                ]
            },
        )

    mem = MemoryStore(db_path=tmp_path / "r2.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_rsi_tools(reg)
    brain = HybridBrain({"api_key_env": "TEST_R2_KEY"}, transport=httpx.MockTransport(_r2_handler))
    try:
        resp = await brain.respond_with_tools(
            "inspect run 999",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(memory=mem, trigger_source="user_chat"),
            is_user_reply=True,
        )
        assert "output token limit" in resp.bubble.lower()
        assert "rsi_inspect_run" in resp.bubble
    finally:
        await brain.close()

    # 3. recent_self_log preserves tool_denied & tool_call err even after 6 newer ok calls
    mem.log_activity("tool_denied", "rsi_merge_run (APPROVAL_REQUIRED) denied: missing_approval", trigger_source="user_chat")
    mem.log_activity("tool_call", "rsi_merge_run [APPROVAL_REQUIRED] err: DIFF_UNREVIEWED", trigger_source="user_chat")
    for idx in range(6):
        mem.log_activity("tool_call", f"rsi_list_runs [READ_ONLY] ok: pass {idx}", trigger_source="user_chat")

    captured_dyn: list[str] = []

    def _capture_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_dyn.append(str(body["messages"][-1]["content"]))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "chill",
                                    "delay_seconds": 0.1,
                                    "bubble": "Checked self log.",
                                    "follow_up_mode": "none",
                                }
                            )
                        },
                    }
                ]
            },
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))
    b2 = HybridBrain({"api_key_env": "TEST_R2_KEY"}, transport=httpx.MockTransport(_capture_handler))
    rule = BrainChatRule()
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.r2_self_log"),
            state=state,
            memory=mem,
            brain=b2,
            tools=reg,
        )
    )
    unsub = bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH)
    try:
        # 0-token `rsi status` reflects recent tool_denied / tool_call err
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "rsi status", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert "DIFF_UNREVIEWED" in replies[-1].payload["text"]
        assert "tool_denied" in replies[-1].payload["text"]

        # Normal LLM turn receives tool_denied and tool_call err in [RECENT SELF LOG]
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "what failed earlier?", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        if rule._active_task is not None:
            await asyncio.wait_for(rule._active_task, timeout=3.0)
        await bus.drain()
        assert "[RECENT SELF LOG]" in captured_dyn[-1]
        assert "tool_denied" in captured_dyn[-1]
        assert "DIFF_UNREVIEWED" in captured_dyn[-1]
    finally:
        unsub()
        await rule.stop()
        state.detach()
        await b2.close()
        await bus.shutdown()
        mem.close()
