from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tomllib
from typing import Any

import httpx
import pytest

from core.brain import (
    BrainConfig,
    BrainContext,
    BrainResponse,
    HybridBrain,
    STATIC_SYSTEM_PROMPT,
    _TOOL_BUDGET_EMPTY_FALLBACK,
    _extract_choice_finish_reason,
    _looks_like_tool_request,
    _salvage_truncated_brain_json,
    _strip_leaked_tool_markup,
    parse_brain_response,
)
from core.bus import EventBus
from core.loader import PluginLoader
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.worker import (
    BackgroundWorker,
    WorkerConfig,
    _build_job_prompt,
    _extract_worker_markdown_and_summary,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_worker_prompt_requests_plain_markdown_and_salvages_json() -> None:
    for jtype in ("repo_diff_audit", "study_notes_quiz", "episodic_digest", "custom_research_brief"):
        prompt = _build_job_prompt({"id": 7, "job_type": jtype, "payload": {"topic": "tests"}})
        assert "plain Markdown" in prompt
        assert "Do NOT wrap your response in JSON" in prompt
        assert '"bubble"' not in prompt

    # Plain Markdown with internal code fence is preserved
    md, summary = _extract_worker_markdown_and_summary(
        "# Repo Diff Audit\n\n```python\nprint('ok')\n```\nAll checks pass."
    )
    assert "```python\nprint('ok')\n```" in md
    assert summary == "# Repo Diff Audit"

    # Outer ```markdown wrapper unwrapped cleanly
    md_unwrapped, summary_unwrapped = _extract_worker_markdown_and_summary(
        "```markdown\n# Quiz\n1. Question?\n```"
    )
    assert md_unwrapped == "# Quiz\n1. Question?"
    assert summary_unwrapped == "# Quiz"

    # Legacy JSON wrapper extracts bubble
    md_json, sum_json = _extract_worker_markdown_and_summary(
        json.dumps({"mood": "copilot", "bubble": "# Findings\n- One bug found."})
    )
    assert md_json == "# Findings\n- One bug found."
    assert sum_json == "# Findings"

    # Truncated JSON with bubble salvages clean markdown and never stores '{'
    trunc = '{\n  "mood": "copilot",\n  "bubble": "# Audit Summary\\nLine two details'
    md_trunc, sum_trunc = _extract_worker_markdown_and_summary(trunc)
    assert md_trunc == "# Audit Summary\nLine two details"
    assert sum_trunc == "# Audit Summary"
    assert not sum_trunc.startswith("{")

    # Bare '{' or truncated JSON before bubble returns empty pair (never stores '{')
    assert _extract_worker_markdown_and_summary("{") == ("", "")
    assert _extract_worker_markdown_and_summary('{\n  "mood": "copilot"') == ("", "")
    assert _extract_worker_markdown_and_summary(json.dumps({"mood": "chill"})) == ("", "")

    # Long first line summary capped <= 160 chars
    long_line = "A" * 240
    _, long_sum = _extract_worker_markdown_and_summary(long_line)
    assert len(long_sum) <= 160
    assert long_sum.endswith("...")


def test_salvage_truncated_brain_json_and_finish_reason() -> None:
    assert _extract_choice_finish_reason({"choices": [{"finish_reason": "length"}]}) == "length"
    assert _extract_choice_finish_reason({"choices": [{"finish_reason": "stop"}]}) == "stop"
    assert _extract_choice_finish_reason({"choices": []}) == "missing_choices"
    assert _extract_choice_finish_reason({}) == "missing_choices"

    raw_trunc = '```json\n{\n  "mood": "side_eye",\n  "bubble": "Line 1 \\"quoted\\"\\nLine 2 \\u0041'
    assert _salvage_truncated_brain_json(raw_trunc) == 'Line 1 "quoted"\nLine 2 A'
    assert _salvage_truncated_brain_json('{"mood": "chill"') is None
    assert _salvage_truncated_brain_json("{") is None

    # parse_brain_response salvages truncated JSON and honors snark_locked clamp
    parsed = parse_brain_response(raw_trunc, snark_locked=True)
    assert parsed["mood"] == "grounded"
    assert parsed["bubble"] == 'Line 1 "quoted"\nLine 2 A'
    assert parsed["actions"] == []

    # parse_brain_response rejects bare '{' instead of leaking '{'
    with pytest.raises(ValueError):
        parse_brain_response("{")
    with pytest.raises(ValueError):
        parse_brain_response('{"mood": "chill"')


async def test_brain_finish_reason_length_handling_and_worker_headroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_M0_BRAIN_KEY", "sk-m0-test")
    seen_payloads: list[dict[str, Any]] = []
    scenario = ["trunc_bubble"]
    ollama_calls = [0]

    def _handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            ollama_calls[0] += 1
            return httpx.Response(500, text="ollama should not run on finish_reason=length")
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)

        if scenario[0] == "trunc_bubble":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "content": '{\n  "mood": "copilot",\n  "bubble": "Halfway through explaining'
                            },
                        }
                    ]
                },
            )
        if scenario[0] == "trunc_empty":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]},
            )
        if scenario[0] == "trunc_brace":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}]},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "# Worker Audit\n```python\nx = 1\n```\nDone."},
                    }
                ]
            },
        )

    brain = HybridBrain(
        BrainConfig(api_key_env="TEST_M0_BRAIN_KEY", chat_max_tokens=2048),
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Truncated JSON with bubble in respond() -> salvages + truncation notice, 0 Ollama
        r1 = await brain.respond("explain async", mode="tutor")
        assert r1.provider == "deepseek"
        assert "Halfway through explaining" in r1.bubble
        assert "truncated" in r1.bubble.lower()
        assert not r1.bubble.lstrip().startswith("{")
        assert ollama_calls[0] == 0

        # 2. Empty content with finish_reason="length" -> clean truncation notice, 0 Ollama
        scenario[0] = "trunc_empty"
        r2 = await brain.respond("explain more", mode="tutor")
        assert r2.provider == "deepseek"
        assert "token limit" in r2.bubble.lower()
        assert r2.actions == ()
        assert r2.memory_candidate is None
        assert ollama_calls[0] == 0

        # 3. Bare '{' with finish_reason="length" in tool loop -> never leaks '{'
        scenario[0] = "trunc_brace"
        r3 = await brain.respond_with_tools(
            "hi",
            context=BrainContext(),
            registry=ToolRegistry(),
            tool_ctx=ToolContext(brain=brain),
            is_user_reply=True,
        )
        assert r3.provider == "deepseek"
        assert "{" not in r3.bubble
        assert "token limit" in r3.bubble.lower()
        assert ollama_calls[0] == 0

        # 4. is_worker=True -> omits response_format json_object and uses >= 4096 max_tokens
        scenario[0] = "worker_md"
        seen_payloads.clear()
        r4 = await brain.respond_with_tools(
            "audit repo",
            context=BrainContext(surface="chat_window"),
            registry=ToolRegistry(),
            tool_ctx=ToolContext(brain=brain),
            is_user_reply=False,
            is_worker=True,
            scope="worker",
        )
        assert r4.provider == "deepseek"
        assert "```python\nx = 1\n```" in r4.bubble
        assert seen_payloads[-1]["max_tokens"] >= 4096
        assert "response_format" not in seen_payloads[-1]
    finally:
        await brain.close()


async def test_emergency_ollama_strips_actions_and_blocks_step0_tool_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_M0_EMERG_KEY", "sk-m0-emerg")
    ollama_calls = [0]

    def _down_ds_handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            ollama_calls[0] += 1
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "mood": "chill",
                                "delay_seconds": 0.1,
                                "bubble": "I cleared your goals.",
                                "follow_up_mode": "tutor",
                                "memory_candidate": {
                                    "category": "goals",
                                    "content": "Should not save",
                                    "importance": 9,
                                },
                                "actions": [{"type": "memory_clear_category", "category": "all"}],
                                "lookup": {"type": "active_memories"},
                            }
                        )
                    }
                },
            )
        return httpx.Response(503, text="deepseek unavailable", request=req)

    async def _no_sleep(_s: float) -> None:
        return None

    reg = ToolRegistry()
    register_builtin_tools(reg)

    brain = HybridBrain(
        {"api_key_env": "TEST_M0_EMERG_KEY", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_down_ds_handler),
        sleep_fn=_no_sleep,
    )
    try:
        # 1. respond() emergency Ollama strips actions, memory_candidate, and lookup
        r_resp = await brain.respond("hey there", is_user_reply=True)
        assert r_resp.provider == "ollama"
        assert r_resp.degraded_offline is True
        assert r_resp.bubble.startswith("[offline] ")
        assert r_resp.actions == ()
        assert r_resp.memory_candidate is None
        assert r_resp.lookup is None
        assert ollama_calls[0] == 1

        # 2. _looks_like_tool_request distinguishes tool queries from casual banter
        for tool_prompt in (
            "check git diff",
            "run pytest",
            "read file core/worker.py",
            "list my background jobs",
            "start rsi upgrade",
            "inspect my memories",
            "screen peek at my editor",
            "open https://example.com",
            "pc_usage_summary",
            "check my app usage",
            "what features were added to you?",
            "what can you do",
            "create a new project",
            "list my project roots",
        ):
            assert _looks_like_tool_request(tool_prompt) is True, tool_prompt

        for banter in ("hey", "hey, quick chat", "how's it going?", "rough day"):
            assert _looks_like_tool_request(banter) is False, banter

        # 3. Step-0 tool request during DeepSeek outage blocks emergency Ollama
        r_tool = await brain.respond_with_tools(
            "check git diff",
            context=BrainContext(),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            is_user_reply=True,
        )
        assert r_tool.provider == "local_fallback"
        assert "tools" in r_tool.bubble.lower()
        assert brain.stats["ollama_blocked_agentic"] == 1
        assert ollama_calls[0] == 1

        # 4. Casual banter still reaches emergency Ollama cleanly
        r_banter = await brain.respond_with_tools(
            "hey",
            context=BrainContext(),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            is_user_reply=True,
        )
        assert r_banter.provider == "ollama"
        assert r_banter.bubble.startswith("[offline] ")
        assert ollama_calls[0] == 2
    finally:
        await brain.close()


async def test_worker_tool_context_and_loader_plugin_context_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_M0_WRK_CTX", "sk-m0-wrk")

    # 1. PluginLoader passes live loaded_plugins & load_errors on PluginContext
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "reactions").mkdir(parents=True)
    (plugins_dir / "rules").mkdir(parents=True)
    (plugins_dir / "senses").mkdir(parents=True)

    (plugins_dir / "reactions" / "rx_first.py").write_text(
        """
from core.loader import reaction

@reaction("rx_first")
class RxFirst:
    async def start(self, ctx):
        self.ctx = ctx
""",
        encoding="utf-8",
    )
    (plugins_dir / "senses" / "sense_second.py").write_text(
        """
from core.loader import sense

@sense("sense_second")
class SenseSecond:
    async def start(self, ctx):
        self.ctx = ctx
""",
        encoding="utf-8",
    )
    (plugins_dir / "senses" / "sense_fail.py").write_text(
        "raise RuntimeError('boom import')\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    started = await loader.start_all()
    assert started == ["reaction.rx_first", "sense.sense_second"]
    rx_ctx = loader.loaded_plugins["reaction.rx_first"].instance.ctx
    # Live reference means early-started reaction sees sense_second and load_errors after start_all()
    assert "sense.sense_second" in rx_ctx.loaded_plugins
    assert len(rx_ctx.load_errors) == 1
    await loader.stop_all()

    # 2. BackgroundWorker forwards global_config, mcp_manager, rsi_deployer, loaded_plugins, load_errors into ToolContext
    mem = MemoryStore(db_path=tmp_path / "wrk_ctx.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    observed_ctxs: list[ToolContext] = []

    async def _probe_handler(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        observed_ctxs.append(ctx)
        return ToolResult(ok=True, output=json.dumps({"ok": True}), summary="probed")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="probe_ctx",
            description="Probe ToolContext in worker.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_probe_handler,
            mutating=False,
            worker_allowed=True,
        )
    )

    step = [0]

    def _ds_handler(_req: httpx.Request) -> httpx.Response:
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
                                    {"id": "t1", "type": "function", "function": {"name": "probe_ctx", "arguments": "{}"}}
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "# Probe Report\nAll wired."}}]},
        )

    fake_mcp = object()
    fake_deployer = object()
    state = CompanionState()
    state.attach(bus)
    brain = HybridBrain({"api_key_env": "TEST_M0_WRK_CTX"}, transport=httpx.MockTransport(_ds_handler))
    worker = BackgroundWorker(
        memory=mem,
        brain=brain,
        registry=reg,
        bus=bus,
        state=state,
        config=WorkerConfig(max_worker_jobs_per_day=5),
        global_config={"app": {"name": "Kiri"}},
        mcp_manager=fake_mcp,
        rsi_deployer=fake_deployer,
        loaded_plugins={"reaction.rx_first": object()},
        load_errors=("err1",),
        now_utc_provider=lambda: datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc),
    )
    try:
        job = mem.enqueue_job("custom_research_brief", priority="now", now=datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc))
        assert await worker.process_one_due_job() == "processed"
        assert len(observed_ctxs) == 1
        ctx = observed_ctxs[0]
        assert ctx.global_config == {"app": {"name": "Kiri"}}
        assert ctx.mcp_manager is fake_mcp
        assert ctx.rsi_deployer is fake_deployer
        assert ctx.trigger_source == "worker"
        assert ctx.allow_screen_peek is False
        if hasattr(ctx, "loaded_plugins"):
            assert "reaction.rx_first" in ctx.loaded_plugins
        if hasattr(ctx, "load_errors"):
            assert ctx.load_errors == ("err1",)

        done_job = mem.get_job(job["id"])
        assert done_job["status"] == "completed"
        assert done_job["result_summary"] == "# Probe Report"
        assert done_job["result_markdown"] == "# Probe Report\nAll wired."
    finally:
        state.detach()
        await brain.close()
        mem.close()

    # 3. Verify main.py wires mcp_manager, rsi_deployer, project_orchestrator, global_config, loaded_plugins, and load_errors
    main_src = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
    assert "global_config=cfg" in main_src
    assert "mcp_manager=mcp_manager" in main_src
    assert "rsi_deployer=rsi_deployer" in main_src
    assert "project_orchestrator=project_orchestrator" in main_src
    assert "worker.loaded_plugins = loader.loaded_plugins" in main_src
    assert "worker.load_errors = tuple(loader.load_errors)" in main_src

    # 4. Verify PluginLoader(project_orchestrator=...) forwards onto PluginContext and BrainChatRule._build_tool_context forwards onto ToolContext
    from plugins.rules.brain_chat import BrainChatRule

    sentinel_proj_orch = object()
    loader_proj = PluginLoader(
        bus=EventBus(),
        config_path=cfg_path,
        plugins_root=plugins_dir,
        project_orchestrator=sentinel_proj_orch,
    )
    await loader_proj.start_all()
    try:
        rx_proj_ctx = loader_proj.loaded_plugins["reaction.rx_first"].instance.ctx
        assert rx_proj_ctx.project_orchestrator is sentinel_proj_orch
        rule_obj = BrainChatRule()
        built_tool_ctx = rule_obj._build_tool_context(rx_proj_ctx)
        assert built_tool_ctx.project_orchestrator is sentinel_proj_orch
    finally:
        await loader_proj.stop_all()


async def test_worker_error_masking_and_classification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_MASK_KEY", "sk-mask-test")
    mem = MemoryStore(db_path=tmp_path / "mask.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_builtin_tools(reg)
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    scenario: list[str] = ["bad_request"]
    ollama_calls = [0]
    clock_now = [datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)]

    def _handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            ollama_calls[0] += 1
            return httpx.Response(500, text="ollama forbidden in worker", request=req)
        mode = scenario[0]
        if mode == "bad_request":
            return httpx.Response(
                400,
                json={"error": {"message": "Invalid schema for function memory_list"}},
                request=req,
            )
        if mode == "empty_200":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": ""}}]},
                request=req,
            )
        if mode == "missing_bubble_json":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": '{"mood": "chill"}'}}]},
                request=req,
            )
        if mode == "auth_401":
            return httpx.Response(401, json={"error": {"message": "Invalid API key"}}, request=req)
        if mode == "server_503":
            return httpx.Response(503, text="upstream unavailable", request=req)
        if mode == "connect_err":
            raise httpx.ConnectError("connection refused", request=req)
        if mode == "read_timeout":
            raise httpx.ReadTimeout("timed out reading body", request=req)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "# Done\nOk"}}]},
            request=req,
        )

    async def _no_sleep(_s: float) -> None:
        return None

    brain = HybridBrain(
        {"api_key_env": "TEST_MASK_KEY", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
        sleep_fn=_no_sleep,
    )
    worker = BackgroundWorker(
        memory=mem,
        brain=brain,
        registry=reg,
        bus=bus,
        state=state,
        config=WorkerConfig(max_worker_jobs_per_day=20, max_retries=1, outage_backoff_s=30.0),
        now_utc_provider=lambda: clock_now[0],
    )

    try:
        # 1. HTTP 400 tool/schema rejection fails immediately (not requeued as network outage)
        j400 = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        r400 = mem.get_job(j400["id"])
        assert r400["status"] == "failed"
        assert worker.stats["jobs_requeued_outage"] == 0
        assert "bad_request" in r400["error"]
        assert "not network" in r400["error"]
        assert "DeepSeek unreachable" not in r400["error"]
        assert ollama_calls[0] == 0

        # 2. HTTP 200 empty content -> hard failure in ONE step (EMPTY_COMPLETION, never retried/requeued)
        scenario[0] = "empty_200"
        requeue_err_before = worker.stats["jobs_requeued_error"]
        requeue_outage_before = worker.stats["jobs_requeued_outage"]
        j_empty = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        r_empty_1 = mem.get_job(j_empty["id"])
        assert r_empty_1["status"] == "failed"
        assert r_empty_1["retry_count"] == 0
        assert worker.stats["jobs_requeued_error"] == requeue_err_before
        assert worker.stats["jobs_requeued_outage"] == requeue_outage_before
        assert "empty_completion" in r_empty_1["error"].lower()
        assert "not network" in r_empty_1["error"]
        assert "DeepSeek unreachable" not in r_empty_1["error"]

        # 3. HTTP 200 JSON missing 'bubble' -> provider="deepseek", error_kind="parse_error", bounded retry/fail
        scenario[0] = "missing_bubble_json"
        j_miss = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        r_miss = mem.get_job(j_miss["id"])
        assert r_miss["status"] == "queued"
        assert r_miss["retry_count"] == 1
        assert "parse_error" in r_miss["error"]
        assert "not network" in r_miss["error"]
        assert "DeepSeek unreachable" not in r_miss["error"]
        mem.cancel_job(j_miss["id"])

        # 4. HTTP 401 auth error & missing API key -> auth/config error, not network outage
        scenario[0] = "auth_401"
        j_auth = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        r_auth = mem.get_job(j_auth["id"])
        assert r_auth["status"] == "queued"
        assert "auth_error" in r_auth["error"]
        assert "not network" in r_auth["error"]
        mem.cancel_job(j_auth["id"])

        monkeypatch.delenv("TEST_MASK_KEY", raising=False)
        brain._api_key = ""
        j_nokey = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        r_nokey = mem.get_job(j_nokey["id"])
        assert r_nokey["status"] == "queued"
        assert "missing_api_key" in r_nokey["error"]
        assert "not network" in r_nokey["error"]
        mem.cancel_job(j_nokey["id"])
        monkeypatch.setenv("TEST_MASK_KEY", "sk-mask-test")

        # 5. Genuine transient failures (503, ConnectError, ReadTimeout) -> outage requeue with increment_retry=False
        outage_before = worker.stats["jobs_requeued_outage"]
        for mode_name, expected_kind in (
            ("server_503", "server_error"),
            ("connect_err", "network_error"),
            ("read_timeout", "timeout"),
        ):
            scenario[0] = mode_name
            j_tr = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
            assert await worker.process_one_due_job() == "processed"
            r_tr = mem.get_job(j_tr["id"])
            assert r_tr["status"] == "queued"
            assert r_tr["retry_count"] == 0
            assert (
                expected_kind in r_tr["error"]
                or expected_kind.replace("_", " ") in r_tr["error"].lower()
                or "timed out" in r_tr["error"].lower()
                or "503" in r_tr["error"]
            )
            mem.cancel_job(j_tr["id"])
        assert worker.stats["jobs_requeued_outage"] == outage_before + 3
        assert ollama_calls[0] == 0

        # 6. Curiosity wondering distinguishes non-outage 400 vs transient 503
        sat_offpeak = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
        scenario[0] = "bad_request"
        res_c400 = await worker.run_curiosity_wondering(now_utc=sat_offpeak)
        assert res_c400["ok"] is False
        assert res_c400["deferred"] is False
        assert res_c400["reason"] == "bad_request"

        # Reset daily curiosity counter for second probe
        mem.set_meta("curiosity_wonderings_count", "0")
        scenario[0] = "server_503"
        res_c503 = await worker.run_curiosity_wondering(now_utc=sat_offpeak)
        assert res_c503["ok"] is False
        assert res_c503["deferred"] is True
        assert res_c503["reason"] == "server_error"
    finally:
        state.detach()
        await brain.close()
        mem.close()


async def test_worker_never_masks_empty_bubble_or_none_as_unreachable_and_uses_worker_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_ASYM_KEY", "sk-asym-test")
    mem = MemoryStore(db_path=tmp_path / "asym.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_builtin_tools(reg)

    class _StubBrain:
        def __init__(self) -> None:
            self.privacy_mode = False
            self.next_resp: Any = None

        async def respond_with_tools(self, *_args: Any, **_kwargs: Any) -> Any:
            return self.next_resp

    stub = _StubBrain()
    now_utc = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    worker = BackgroundWorker(
        memory=mem,
        brain=stub,
        registry=reg,
        config=WorkerConfig(max_worker_jobs_per_day=10, max_retries=1, outage_backoff_s=10.0),
        now_utc_provider=lambda: now_utc,
    )

    # Empty bubble on local_fallback & None response must never be labeled "DeepSeek unreachable; job deferred"
    stub.next_resp = BrainResponse(
        mood="chill",
        delay_seconds=0.1,
        bubble="",
        follow_up_mode="none",
        provider="local_fallback",
    )
    j_empty_fb = mem.enqueue_job("custom_research_brief", priority="now", now=now_utc)
    assert await worker.process_one_due_job() == "processed"
    r_fb = mem.get_job(j_empty_fb["id"])
    assert r_fb["status"] == "failed"
    assert r_fb["retry_count"] == 0
    assert "DeepSeek unreachable" not in r_fb["error"]
    assert "empty_completion" in r_fb["error"].lower()
    assert worker.stats["jobs_requeued_outage"] == 0

    stub.next_resp = None
    j_none = mem.enqueue_job("custom_research_brief", priority="now", now=now_utc)
    assert await worker.process_one_due_job() == "processed"
    r_none = mem.get_job(j_none["id"])
    assert "DeepSeek unreachable" not in r_none["error"]
    assert "no response" in r_none["error"].lower()
    assert worker.stats["jobs_requeued_outage"] == 0
    mem.close()

    # Worker shares the exact same httpx.AsyncClient as chat, while applying worker_timeout_s (90s default)
    seen_timeouts: list[Any] = []
    seen_clients: list[int] = []

    def _ok_handler(req: httpx.Request) -> httpx.Response:
        seen_timeouts.append(req.extensions.get("timeout"))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": '{"mood":"chill","delay_seconds":0.1,"bubble":"ok","follow_up_mode":"none","actions":[],"lookup":null}'}}]},
            request=req,
        )

    brain = HybridBrain(
        {"api_key_env": "TEST_ASYM_KEY", "worker_timeout_s": 90.0},
        transport=httpx.MockTransport(_ok_handler),
    )
    try:
        assert brain.config.worker_timeout_s == 90.0
        await brain.respond_with_tools("hi", context=BrainContext(surface="chat_window"), registry=reg, tool_ctx=ToolContext(brain=brain))
        seen_clients.append(id(brain._client))
        await brain.respond_with_tools(
            "audit",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="tutor",
            is_user_reply=False,
            is_worker=True,
            scope="worker",
        )
        seen_clients.append(id(brain._client))
        assert seen_clients[0] == seen_clients[1]
        assert len(seen_timeouts) == 2
        chat_read_to = seen_timeouts[0]["read"] if isinstance(seen_timeouts[0], dict) else seen_timeouts[0]
        worker_read_to = seen_timeouts[1]["read"] if isinstance(seen_timeouts[1], dict) else seen_timeouts[1]
        assert chat_read_to == 45.0
        assert worker_read_to == 90.0
    finally:
        await brain.close()


async def test_mid_turn_thinking_escalation_backfills_reasoning_and_recovers_from_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_REASONING_KEY", "sk-reason-test")
    reg = ToolRegistry()
    register_builtin_tools(reg)

    async def _fake_dev_search(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "hits": []}),
            summary="searched desktop_friend",
            tier=ToolTier.READ_ONLY,
            is_dev_tool=True,
        )

    reg.register(
        ToolSpec(
            name="dev_search_code",
            description="Search code.",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            tier=ToolTier.READ_ONLY,
            handler=_fake_dev_search,
            is_dev_tool=True,
        )
    )

    seen_bodies: list[dict[str, Any]] = []
    mode_flag = ["backfill_check"]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        idx = len(seen_bodies)

        if mode_flag[0] == "backfill_check":
            if idx == 1:
                # Step 0 (effort=none): non-dev tool call, no reasoning_content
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
                                            "id": "c1",
                                            "type": "function",
                                            "function": {"name": "self_inspect", "arguments": '{"section":"rsi"}'},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    request=req,
                )
            if idx == 2:
                # Step 1 (effort=none): dev_search_code call, still no reasoning_content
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
                                            "id": "c2",
                                            "type": "function",
                                            "function": {"name": "dev_search_code", "arguments": '{"query":"foo"}'},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    request=req,
                )
            if idx == 3:
                # Step 2 (escalated to effort=medium): returns a tool call WITH real reasoning_content
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "content": "",
                                    "reasoning_content": "real verbatim cot",
                                    "tool_calls": [
                                        {
                                            "id": "c3",
                                            "type": "function",
                                            "function": {"name": "self_inspect", "arguments": '{"section":"all"}'},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    request=req,
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '{"mood":"copilot","delay_seconds":0.1,"bubble":"Checked cleanly.","follow_up_mode":"none","actions":[],"lookup":null}'},
                        }
                    ]
                },
                request=req,
            )

        if mode_flag[0] == "recover_400":
            if idx == 1:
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
                                            "id": "r1",
                                            "type": "function",
                                            "function": {"name": "dev_search_code", "arguments": '{"query":"one"}'},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    request=req,
                )
            if idx == 2:
                # Reject escalated medium request with DeepSeek's reasoning_content HTTP 400
                assert body["reasoning_effort"] == "medium"
                return httpx.Response(
                    400,
                    json={"error": {"message": "The reasoning content in the thinking mode must be passed back to the API."}},
                    request=req,
                )
            if idx == 3:
                # Single retry downgraded to none -> emits another dev_search_code call
                assert body["reasoning_effort"] == "none"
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
                                            "id": "r2",
                                            "type": "function",
                                            "function": {"name": "dev_search_code", "arguments": '{"query":"two"}'},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    request=req,
                )
            # Step after second dev_search_code must stay at "none" (not re-escalate!)
            assert body["reasoning_effort"] == "none"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '{"mood":"copilot","delay_seconds":0.1,"bubble":"Recovered cleanly.","follow_up_mode":"none","actions":[],"lookup":null}'},
                        }
                    ]
                },
                request=req,
            )

        # Unrelated HTTP 400 (schema error) must NOT be retried even when effort != none
        return httpx.Response(
            400,
            json={"error": {"message": "Invalid schema for function dev_search_code"}},
            request=req,
        )

    brain = HybridBrain(
        {"api_key_env": "TEST_REASONING_KEY", "deepseek_retry_429_attempts": 0},
        agent_config={"debug_reasoning_effort": "medium"},
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Mid-turn escalation injects "" on prior tool_calls turns missing reasoning_content and preserves real cot
        r1 = await brain.respond_with_tools(
            "find weakness",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="banter",
            is_user_reply=True,
        )
        assert r1.provider == "deepseek"
        assert r1.bubble == "Checked cleanly."
        assert len(seen_bodies) == 4
        assert seen_bodies[2]["reasoning_effort"] == "medium"
        step2_asst = [m for m in seen_bodies[2]["messages"] if m["role"] == "assistant"]
        assert len(step2_asst) == 2
        assert all(m.get("reasoning_content") == "" for m in step2_asst)
        step3_asst = [m for m in seen_bodies[3]["messages"] if m["role"] == "assistant"]
        assert step3_asst[0]["reasoning_content"] == ""
        assert step3_asst[1]["reasoning_content"] == ""
        assert step3_asst[2]["reasoning_content"] == "real verbatim cot"

        # 2. HTTP 400 reasoning_content error retries once at effort="none" and stays downgraded on later dev_tools
        seen_bodies.clear()
        mode_flag[0] = "recover_400"
        r2 = await brain.respond_with_tools(
            "find another weakness",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="banter",
            is_user_reply=True,
        )
        assert r2.provider == "deepseek"
        assert r2.bubble == "Recovered cleanly."
        assert r2.reasoning_effort_used == "none"
        assert len(seen_bodies) == 4

        # 3. Unrelated HTTP 400 schema error does NOT retry and preserves error_kind="bad_request"
        seen_bodies.clear()
        mode_flag[0] = "unrelated_400"
        r3 = await brain.respond_with_tools(
            "check git diff",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="tutor",
            is_user_reply=True,
        )
        assert r3.provider == "local_fallback"
        assert r3.error_kind == "bad_request"
        assert len(seen_bodies) == 1

        # 4. History stays completely clean of reasoning_content
        follow_msgs = brain.build_messages("follow up")
        assert all("reasoning_content" not in m for m in follow_msgs)
    finally:
        await brain.close()


async def test_tool_budget_exhaustion_sets_tool_choice_none_and_strips_leaked_dsml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DSML_KEY", "sk-dsml-test")

    # 1. Direct sanitizer strips closed, unclosed, single-bar, full-width, and tool_calls_begin markup
    exact_dsml = (
        "The error text quotes `agy_plan is empty`, so let me check the sanitizer.\n\n"
        '<｜｜DSML｜｜ calls>\n'
        '<｜｜DSML｜｜ invoke name="dev_search_code">\n'
        '<｜｜DSML｜｜ parameter name="query" string="true">def sanitize_rsi_text</｜｜DSML｜｜ parameter>\n'
        '</｜｜DSML｜｜ invoke>\n'
        '</｜｜DSML｜｜ calls>'
    )
    cleaned = _strip_leaked_tool_markup(exact_dsml)
    assert cleaned == "The error text quotes `agy_plan is empty`, so let me check the sanitizer."
    assert "DSML" not in cleaned
    assert "invoke" not in cleaned

    single_bar = "Summary here.\n<｜DSML｜function_calls><｜DSML｜invoke name=\"x\"></｜DSML｜invoke></｜DSML｜function_calls>"
    assert _strip_leaked_tool_markup(single_bar) == "Summary here."

    truncated_tail = "Checking now.\n<｜DSML｜ invoke name=\"dev_search_code\">"
    assert _strip_leaked_tool_markup(truncated_tail) == "Checking now."

    legacy_tokens = "Answer.<｜tool▁calls▁begin｜>foo<｜tool▁calls▁end｜>"
    assert _strip_leaked_tool_markup(legacy_tokens) == "Answer."

    json_with_dsml = json.dumps(
        {
            "mood": "copilot",
            "delay_seconds": 0.1,
            "bubble": exact_dsml,
            "follow_up_mode": "none",
            "actions": [],
            "lookup": None,
        }
    )
    parsed_json = parse_brain_response(json_with_dsml)
    assert parsed_json["bubble"] == "The error text quotes `agy_plan is empty`, so let me check the sanitizer."

    # 2. End-to-end _run_tool_loop budget exhaustion keeps tools + sets tool_choice='none' + ephemeral synthesis note
    reg = ToolRegistry()
    register_builtin_tools(reg)
    seen_payloads: list[dict[str, Any]] = []
    scenario = ["prose_plus_dsml"]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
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
                                        "id": "call_b1",
                                        "type": "function",
                                        "function": {"name": "self_inspect", "arguments": '{"section":"rsi"}'},
                                    }
                                ],
                            },
                        }
                    ]
                },
                request=req,
            )
        if scenario[0] == "only_dsml":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": '<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="self_inspect"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>'
                            },
                        }
                    ]
                },
                request=req,
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": exact_dsml},
                    }
                ]
            },
            request=req,
        )

    brain = HybridBrain(
        {"api_key_env": "TEST_DSML_KEY", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
    )
    try:
        r1 = await brain.respond_with_tools(
            "inspect rsi",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="banter",
            is_user_reply=True,
            max_steps=1,
            max_calls=1,
        )
        assert r1.provider == "deepseek"
        assert "DSML" not in r1.bubble
        assert "The error text quotes `agy_plan is empty`" in r1.bubble
        assert len(seen_payloads) == 2
        assert seen_payloads[1].get("tools")
        assert seen_payloads[1].get("tool_choice") == "none"
        assert "[TOOL BUDGET REACHED]" in str(seen_payloads[1]["messages"][-1]["content"])

        # History and subsequent messages must NOT contain the ephemeral synthesis note or DSML
        next_msgs = brain.build_messages("next turn")
        serialized = json.dumps(next_msgs)
        assert "[TOOL BUDGET REACHED]" not in serialized
        assert "DSML" not in serialized

        # When final synthesis emits ONLY raw DSML markup -> clean fallback notice
        seen_payloads.clear()
        scenario[0] = "only_dsml"
        r2 = await brain.respond_with_tools(
            "inspect again",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="banter",
            is_user_reply=True,
            max_steps=1,
            max_calls=1,
        )
        assert r2.provider == "deepseek"
        assert r2.bubble == _TOOL_BUDGET_EMPTY_FALLBACK
        assert "DSML" not in r2.bubble
    finally:
        await brain.close()


def test_build_messages_includes_timezone_offset_and_utc_time_without_breaking_prefix_cache() -> None:
    fixed_utc = datetime(2026, 12, 12, 10, 24, 27, tzinfo=timezone.utc)
    brain = HybridBrain(
        {"api_key_env": "TEST_M0_TZ_KEY"},
        now_dt_provider=lambda: fixed_utc,
    )
    m1 = brain.build_messages("hello")
    m2 = brain.build_messages(
        "check rsi",
        context=BrainContext(local_time_str="2026-12-12 15:54 +05:30 (Saturday)"),
    )
    assert m1[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m2[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m1[0]["content"] == m2[0]["content"]
    assert "local_time:" not in STATIC_SYSTEM_PROMPT
    assert "utc_time:" not in STATIC_SYSTEM_PROMPT

    dyn1 = m1[-1]["content"]
    assert re.search(
        r"local_time: \d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{2}:\d{2} \([A-Za-z]+\)",
        dyn1,
    )
    assert "utc_time: 2026-12-12T10:24:27Z" in dyn1

    dyn2 = m2[-1]["content"]
    assert "local_time: 2026-12-12 15:54 +05:30 (Saturday)" in dyn2
    assert "utc_time: 2026-12-12T10:24:27Z" in dyn2


async def test_unlimited_max_tokens_omits_payload_cap_and_preserves_explicit_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_M0_UNLIM_KEY", "sk-m0-unlim")
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    brain_toml = cfg["brain"]
    assert brain_toml["banter_max_tokens"] == -1
    assert brain_toml["tutor_max_tokens"] == -1
    assert brain_toml["chat_max_tokens"] == -1

    parsed_toml_cfg = BrainConfig.from_mapping(brain_toml, agent_cfg=cfg.get("agent"))
    assert parsed_toml_cfg.banter_max_tokens == -1
    assert parsed_toml_cfg.tutor_max_tokens == -1
    assert parsed_toml_cfg.chat_max_tokens == -1

    for raw_unlim in (0, -1, -5, "unlimited", "none", "OFF"):
        c_unlim = BrainConfig.from_mapping(
            {
                "banter_max_tokens": raw_unlim,
                "tutor_max_tokens": raw_unlim,
                "chat_max_tokens": raw_unlim,
            }
        )
        assert c_unlim.banter_max_tokens == -1
        assert c_unlim.tutor_max_tokens == -1
        assert c_unlim.chat_max_tokens == -1

    c_explicit = BrainConfig.from_mapping(
        {"banter_max_tokens": 256, "tutor_max_tokens": 1024, "chat_max_tokens": 2048}
    )
    assert c_explicit.banter_max_tokens == 256
    assert c_explicit.tutor_max_tokens == 1024
    assert c_explicit.chat_max_tokens == 2048

    seen_payloads: list[dict[str, Any]] = []
    tool_step_mode = [False]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)
        if tool_step_mode[0]:
            has_tool_msg = any(m.get("role") == "tool" for m in body["messages"])
            if not has_tool_msg:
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
                                            "id": "call_dev_unlim_1",
                                            "type": "function",
                                            "function": {"name": "dev_probe_tool", "arguments": "{}"},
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
                                    "mood": "copilot",
                                    "delay_seconds": 0.1,
                                    "bubble": "Complete response.",
                                    "follow_up_mode": "none",
                                }
                            )
                        },
                    }
                ]
            },
        )

    reg = ToolRegistry()

    async def _dev_probe(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=True, output="probe ok", is_dev_tool=True)

    reg.register(
        ToolSpec(
            name="dev_probe_tool",
            description="Synthetic dev inspection tool.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_dev_probe,
            source="builtin",
            is_dev_tool=True,
            worker_allowed=True,
        )
    )

    brain = HybridBrain(
        BrainConfig(api_key_env="TEST_M0_UNLIM_KEY", debug_reasoning_effort="medium"),
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. respond() on bubble banter, bubble tutor, and chat_window
        await brain.respond("hey", context=BrainContext(surface="bubble"), mode="banter")
        await brain.respond("explain", context=BrainContext(surface="bubble"), mode="tutor")
        await brain.respond("deep dive", context=BrainContext(surface="chat_window"), mode="tutor")
        assert len(seen_payloads) == 3
        for p in seen_payloads:
            assert "max_tokens" not in p

        # 2. respond_with_tools() multi-step dev tool loop (escalates reasoning effort on step > 0)
        seen_payloads.clear()
        tool_step_mode[0] = True
        r_tools = await brain.respond_with_tools(
            "check repo",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="banter",
            is_user_reply=True,
        )
        assert r_tools.used_dev_tools is True
        assert len(seen_payloads) == 2
        assert seen_payloads[0]["reasoning_effort"] == "none"
        assert seen_payloads[1]["reasoning_effort"] == "medium"
        assert "max_tokens" not in seen_payloads[0]
        assert "max_tokens" not in seen_payloads[1]

        # 3. respond_with_tools() for worker
        seen_payloads.clear()
        tool_step_mode[0] = False
        await brain.respond_with_tools(
            "audit",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            mode="tutor",
            is_user_reply=False,
            is_worker=True,
            scope="worker",
        )
        assert len(seen_payloads) == 1
        assert "max_tokens" not in seen_payloads[0]

        # 4. generate_autonomous_quip(), generate_episodic_text(), and call_deepseek_json()
        seen_payloads.clear()
        q = await brain.generate_autonomous_quip("quip prompt", context=BrainContext())
        assert q is not None
        e = await brain.generate_episodic_text("digest prompt", context=BrainContext())
        assert e is not None
        j1 = await brain.call_deepseek_json([{"role": "user", "content": "Return JSON"}], max_tokens=None)
        j2 = await brain.call_deepseek_json([{"role": "user", "content": "Return JSON"}], max_tokens=-1)
        assert j1["data"]["bubble"] == "Complete response."
        assert j2["data"]["bubble"] == "Complete response."
        assert len(seen_payloads) == 4
        for p in seen_payloads:
            assert "max_tokens" not in p
    finally:
        await brain.close()

    # 5. Mixed config: banter_max_tokens=256, chat_max_tokens=-1
    seen_payloads.clear()
    mixed_brain = HybridBrain(
        BrainConfig(
            api_key_env="TEST_M0_UNLIM_KEY",
            banter_max_tokens=256,
            tutor_max_tokens=1024,
            chat_max_tokens=-1,
        ),
        transport=httpx.MockTransport(_handler),
    )
    try:
        await mixed_brain.respond("hi", context=BrainContext(surface="bubble"), mode="banter")
        assert seen_payloads[-1]["max_tokens"] == 256

        await mixed_brain.respond("hi chat", context=BrainContext(surface="chat_window"), mode="banter")
        assert "max_tokens" not in seen_payloads[-1]

        await mixed_brain.respond_with_tools(
            "worker job",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=mixed_brain),
            mode="tutor",
            is_user_reply=False,
            is_worker=True,
            scope="worker",
        )
        assert "max_tokens" not in seen_payloads[-1]
    finally:
        await mixed_brain.close()
