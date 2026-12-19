from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from typing import Any

import main as app_main
from core.bus import Event, EventBus, Priority
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.deployer import RSIDeployer
from core.state import CompanionState
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.rsi_tools import register_rsi_tools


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
    (repo / ".gitignore").write_text("data/\n", encoding="utf-8")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "app.py")
    _git(repo, "commit", "-m", "init main")
    return _git(repo, "rev-parse", "HEAD")


def _prepare_ready_run(
    *,
    repo: Path,
    worktrees_parent: Path,
    mem: MemoryStore,
    slug: str,
    filename: str,
    file_content: str,
    base_sha: str,
) -> int:
    wt_dir = worktrees_parent / ".rsi_worktrees" / slug
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    branch_name = f"rsi/{slug}"
    _git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), base_sha)
    (wt_dir / filename).write_text(file_content, encoding="utf-8")
    _git(wt_dir, "add", filename)
    _git(wt_dir, "commit", "-m", f"rsi: add {filename}")

    run = mem.create_rsi_run(
        slug=slug,
        title=f"Upgrade {slug}",
        trigger_source="user_request",
        proposal={"title": f"Upgrade {slug}"},
        status="ready_to_merge",
        worktree_path=str(wt_dir),
        branch_name=branch_name,
        base_sha=base_sha,
    )
    rid = int(run["id"])
    mem.update_rsi_run(
        rid,
        verification={
            "safety_diff_ok": True,
            "pytest_ok": True,
            "evals_ok": True,
            "resources_ok": True,
            "all_passed": True,
            "summary": "PASS",
        },
    )
    mem.log_activity(
        "rsi_diff_reviewed",
        f"Reviewed diff for RSI #{rid}",
        target_ids=[rid],
        trigger_source="user_chat",
    )
    return rid


async def test_merge_and_activate_idle_emits_restart_promptly(tmp_path: Path) -> None:
    repo = tmp_path / "repo_idle"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "idle.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="idle-upgrade-1",
        filename="mod_idle.py",
        file_content="X = 1\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    restart_events: list[Event] = []
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restart_events.append(ev))

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.05,
        restart_turn_wait_timeout_s=2.0,
    )
    try:
        res = await deployer.merge_and_activate(rid)
        assert res["ok"] is True
        assert res["restart_triggered"] is True
        assert res["restart_deferred_for_chat"] is False
        await asyncio.sleep(0.12)
        await bus.drain()
        assert len(restart_events) == 1
        assert restart_events[0].payload["run_id"] == rid
        assert restart_events[0].payload["merged_run_ids"] == [rid]
        assert not restart_events[0].payload.get("active_chat_timed_out", False)
    finally:
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_rsi_merge_run_defers_restart_until_active_chat_turn_completes(tmp_path: Path) -> None:
    repo = tmp_path / "repo_active"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "active.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="active-turn-1",
        filename="mod_active.py",
        file_content="VALUE = 99\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    observed_topics: list[tuple[str, dict[str, Any]]] = []
    restart_fired = asyncio.Event()

    def _record(ev: Event) -> None:
        observed_topics.append((ev.topic, dict(ev.payload)))
        if ev.topic == "system.upgrade_restart_requested":
            restart_fired.set()

    for topic in ("chat.stream.end", "chat.assistant.reply", "chat.status", "system.upgrade_restart_requested"):
        bus.subscribe(topic, _record)

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.04,
        restart_turn_wait_timeout_s=5.0,
    )
    reg = ToolRegistry()
    register_rsi_tools(reg)

    tool_done = asyncio.Event()
    allow_turn_finish = asyncio.Event()
    tool_output_box: list[dict[str, Any]] = []

    async def _simulated_chat_turn() -> None:
        tid = "thread-wb-1"
        try:
            bus.emit_nowait(
                Event(
                    topic="chat.status",
                    payload={"status": "thinking", "detail": "Running rsi_merge_run...", "thread_id": tid},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            res = await reg.execute(
                "rsi_merge_run",
                {"run_id": rid},
                ToolContext(memory=mem, rsi_deployer=deployer, bus=bus, state=state),
                approved=True,
                scope="chat",
            )
            assert res.ok is True
            tool_output_box.append(json.loads(res.output))
            tool_done.set()

            # Simulate LLM generating final assistant response after tool returns.
            await allow_turn_finish.wait()
            bus.emit_nowait(
                Event(
                    topic="chat.stream.end",
                    payload={"stream_id": "s1", "thread_id": tid, "surface": "chat_window", "text": "Merged cleanly!"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            bus.emit_nowait(
                Event(
                    topic="chat.assistant.reply",
                    payload={"thread_id": tid, "text": "Merged cleanly!", "source": "chat_window"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
        finally:
            state.active_chat_threads.pop(tid, None)
            bus.emit_nowait(
                Event(
                    topic="chat.status",
                    payload={"status": "idle", "detail": "", "thread_id": tid},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )

    turn_task = asyncio.create_task(_simulated_chat_turn())
    state.active_chat_threads["thread-wb-1"] = turn_task

    try:
        await asyncio.wait_for(tool_done.wait(), timeout=3.0)
        assert len(tool_output_box) == 1
        assert tool_output_box[0]["ok"] is True
        assert tool_output_box[0]["restart_triggered"] is True
        assert tool_output_box[0]["restart_deferred_for_chat"] is True
        assert (repo / "mod_active.py").is_file()

        # Wait significantly longer than restart_flush_delay_s: restart MUST still be deferred!
        await asyncio.sleep(0.18)
        assert not restart_fired.is_set()

        # Complete the active chat turn and verify terminal events arrive BEFORE restart.
        allow_turn_finish.set()
        await asyncio.wait_for(turn_task, timeout=3.0)
        await asyncio.wait_for(restart_fired.wait(), timeout=2.0)
        await bus.drain()

        topics_only = [t for t, _ in observed_topics]
        restart_idx = topics_only.index("system.upgrade_restart_requested")
        reply_idx = topics_only.index("chat.assistant.reply")
        idle_indices = [
            i for i, (t, p) in enumerate(observed_topics) if t == "chat.status" and p.get("status") == "idle"
        ]
        assert idle_indices, "Expected terminal chat.status(idle) before restart"
        assert reply_idx < restart_idx
        assert idle_indices[-1] < restart_idx
        restart_payload = observed_topics[restart_idx][1]
        assert restart_payload["run_id"] == rid
        assert not restart_payload.get("active_chat_timed_out", False)
    finally:
        if not turn_task.done():
            turn_task.cancel()
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_merge_defers_for_non_task_active_chat_entry_and_wakes_on_terminal_bus_event(tmp_path: Path) -> None:
    repo = tmp_path / "repo_nontask"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "nontask.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="nontask-1",
        filename="mod_nontask.py",
        file_content="OK = True\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.active_chat_threads["t-meta"] = {"status": "thinking"}

    restart_events: list[Event] = []
    restart_fired = asyncio.Event()

    def _on_restart(ev: Event) -> None:
        restart_events.append(ev)
        restart_fired.set()

    bus.subscribe("system.upgrade_restart_requested", _on_restart)

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.03,
        restart_turn_wait_timeout_s=5.0,
    )
    try:
        res = await deployer.merge_and_activate(rid)
        assert res["restart_deferred_for_chat"] is True

        # Non-terminal status should NOT trigger restart.
        await bus.publish(
            Event(
                topic="chat.status",
                payload={"status": "thinking", "detail": "Still working...", "thread_id": "t-meta"},
                source="brain_chat",
            )
        )
        await asyncio.sleep(0.12)
        assert not restart_fired.is_set()

        # Terminal chat.status(idle) wakes event-driven waiter immediately.
        await bus.publish(
            Event(
                topic="chat.status",
                payload={"status": "idle", "detail": "", "thread_id": "t-meta"},
                source="brain_chat",
            )
        )
        await asyncio.wait_for(restart_fired.wait(), timeout=2.0)
        assert len(restart_events) == 1
        assert not restart_events[0].payload.get("active_chat_timed_out", False)
    finally:
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_merge_timeout_fallback_emits_terminal_chat_events_before_restart(tmp_path: Path) -> None:
    repo = tmp_path / "repo_timeout"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "timeout.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="timeout-1",
        filename="mod_timeout.py",
        file_content="TIMEOUT = True\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    observed: list[tuple[str, dict[str, Any]]] = []
    restart_fired = asyncio.Event()

    def _record(ev: Event) -> None:
        observed.append((ev.topic, dict(ev.payload)))
        if ev.topic == "system.upgrade_restart_requested":
            restart_fired.set()

    for topic in ("chat.stream.end", "chat.status", "system.upgrade_restart_requested"):
        bus.subscribe(topic, _record)

    never_done = asyncio.Event()
    stalled_task = asyncio.create_task(never_done.wait())
    state.active_chat_threads["t-stalled"] = stalled_task

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.03,
        restart_turn_wait_timeout_s=0.08,
    )
    try:
        res = await deployer.merge_and_activate(rid)
        assert res["restart_deferred_for_chat"] is True

        await asyncio.wait_for(restart_fired.wait(), timeout=2.0)
        await bus.drain()

        topics = [t for t, _ in observed]
        restart_idx = topics.index("system.upgrade_restart_requested")
        stream_end_indices = [
            i
            for i, (t, p) in enumerate(observed)
            if t == "chat.stream.end" and p.get("thread_id") == "t-stalled" and p.get("cancelled") is True
        ]
        idle_indices = [
            i
            for i, (t, p) in enumerate(observed)
            if t == "chat.status" and p.get("thread_id") == "t-stalled" and p.get("status") == "idle"
        ]
        assert stream_end_indices and stream_end_indices[0] < restart_idx
        assert idle_indices and idle_indices[0] < restart_idx
        restart_payload = observed[restart_idx][1]
        assert restart_payload["active_chat_timed_out"] is True
        assert restart_payload["terminal_events_emitted"] is True
    finally:
        stalled_task.cancel()
        try:
            await stalled_task
        except asyncio.CancelledError:
            pass
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_request_deferred_restart_respects_active_chat_turn(tmp_path: Path) -> None:
    repo = tmp_path / "repo_batch"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "batch.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="batch-1",
        filename="mod_batch.py",
        file_content="BATCH = 1\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    restart_fired = asyncio.Event()
    restarts: list[Event] = []

    def _on_restart(ev: Event) -> None:
        restarts.append(ev)
        restart_fired.set()

    bus.subscribe("system.upgrade_restart_requested", _on_restart)

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.03,
        restart_turn_wait_timeout_s=5.0,
    )
    release_turn = asyncio.Event()

    async def _chat_turn() -> None:
        await release_turn.wait()
        state.active_chat_threads.pop("t-batch", None)

    turn_task = asyncio.create_task(_chat_turn())
    state.active_chat_threads["t-batch"] = turn_task

    try:
        mres = await deployer.merge_and_activate(rid, defer_restart=True)
        assert mres["restart_triggered"] is False
        assert mres["restart_deferred"] is True

        dres = await deployer.request_deferred_restart()
        assert dres["ok"] is True
        assert dres["restart_triggered"] is True
        assert dres["restart_deferred_for_chat"] is True

        await asyncio.sleep(0.12)
        assert not restart_fired.is_set()

        release_turn.set()
        await asyncio.wait_for(turn_task, timeout=2.0)
        await asyncio.wait_for(restart_fired.wait(), timeout=2.0)
        assert len(restarts) == 1
        assert restarts[0].payload["merged_run_ids"] == [rid]
    finally:
        if not turn_task.done():
            turn_task.cancel()
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_multiple_merges_during_active_chat_turn_deduplicate_to_single_restart(tmp_path: Path) -> None:
    repo = tmp_path / "repo_dedup"
    base_sha = _init_repo_on_main(repo)
    mem = MemoryStore(db_path=tmp_path / "dedup.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    rid1 = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="dedup-1",
        filename="mod_one.py",
        file_content="ONE = 1\n",
        base_sha=base_sha,
    )
    rid2 = _prepare_ready_run(
        repo=repo,
        worktrees_parent=tmp_path,
        mem=mem,
        slug="dedup-2",
        filename="mod_two.py",
        file_content="TWO = 2\n",
        base_sha=base_sha,
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    restarts: list[Event] = []
    restart_fired = asyncio.Event()

    def _on_restart(ev: Event) -> None:
        restarts.append(ev)
        restart_fired.set()

    bus.subscribe("system.upgrade_restart_requested", _on_restart)

    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        state=state,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        supervised_override=True,
        restart_flush_delay_s=0.04,
        restart_turn_wait_timeout_s=5.0,
    )
    release_turn = asyncio.Event()

    async def _chat_turn() -> None:
        await release_turn.wait()
        state.active_chat_threads.pop("t-dedup", None)

    turn_task = asyncio.create_task(_chat_turn())
    state.active_chat_threads["t-dedup"] = turn_task

    try:
        r1 = await deployer.merge_and_activate(rid1)
        r2 = await deployer.merge_and_activate(rid2)
        assert r1["restart_deferred_for_chat"] is True
        assert r2["restart_deferred_for_chat"] is True

        await asyncio.sleep(0.12)
        assert len(restarts) == 0

        release_turn.set()
        await asyncio.wait_for(turn_task, timeout=2.0)
        await asyncio.wait_for(restart_fired.wait(), timeout=2.0)
        await asyncio.sleep(0.1)
        assert len(restarts) == 1
        assert restarts[0].payload["merged_run_ids"] == [rid1, rid2]
    finally:
        if not turn_task.done():
            turn_task.cancel()
        deployer.cancel_pending_restart()
        await bus.shutdown()
        mem.close()


async def test_main_upgrade_restart_handler_defers_stop_until_active_turn_finishes() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    stop_event = asyncio.Event()
    upgrade_restart_requested = [False]
    exit_code_box = [0]
    restart_task_box: list[asyncio.Task[None] | None] = [None]
    terminal_events_emitted_box = [False]

    release_turn = asyncio.Event()

    async def _chat_turn() -> None:
        await release_turn.wait()
        state.active_chat_threads.pop("t-main", None)
        bus.emit_nowait(
            Event(
                topic="chat.status",
                payload={"status": "idle", "detail": "", "thread_id": "t-main"},
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    turn_task = asyncio.create_task(_chat_turn())
    state.active_chat_threads["t-main"] = turn_task

    try:
        ev = Event(
            topic="system.upgrade_restart_requested",
            payload={"reason": "self_restart"},
            source="self_guard",
            priority=Priority.CRITICAL,
        )
        task = app_main._schedule_upgrade_restart_stop(
            ev,
            bus=bus,
            state=state,
            stop_event=stop_event,
            upgrade_restart_requested=upgrade_restart_requested,
            exit_code_box=exit_code_box,
            restart_task_box=restart_task_box,
            terminal_events_emitted_box=terminal_events_emitted_box,
            turn_wait_timeout_s=5.0,
            flush_delay_s=0.02,
        )
        assert task is not None
        assert upgrade_restart_requested[0] is True
        assert exit_code_box[0] == app_main.EXIT_UPGRADE_RESTART
        await asyncio.sleep(0.08)
        assert not stop_event.is_set()

        release_turn.set()
        await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        assert stop_event.is_set()
        assert terminal_events_emitted_box[0] is False
    finally:
        if not turn_task.done():
            turn_task.cancel()
        if restart_task_box[0] is not None and not restart_task_box[0].done():
            restart_task_box[0].cancel()
        await bus.shutdown()


async def test_main_upgrade_restart_handler_timeout_pretimedout_and_interrupt() -> None:
    # 1. Timeout emits terminal events before setting stop_event
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    stop_event = asyncio.Event()
    upgrade_restart_requested = [False]
    exit_code_box = [0]
    restart_task_box: list[asyncio.Task[None] | None] = [None]
    terminal_events_emitted_box = [False]

    observed: list[tuple[str, dict[str, Any]]] = []
    bus.subscribe("chat.stream.end", lambda ev: observed.append((ev.topic, dict(ev.payload))))
    bus.subscribe("chat.status", lambda ev: observed.append((ev.topic, dict(ev.payload))))

    stall = asyncio.Event()
    stalled_task = asyncio.create_task(stall.wait())
    state.active_chat_threads["t-stuck"] = stalled_task

    try:
        app_main._schedule_upgrade_restart_stop(
            Event(topic="system.upgrade_restart_requested", payload={}, source="self_guard"),
            bus=bus,
            state=state,
            stop_event=stop_event,
            upgrade_restart_requested=upgrade_restart_requested,
            exit_code_box=exit_code_box,
            restart_task_box=restart_task_box,
            terminal_events_emitted_box=terminal_events_emitted_box,
            turn_wait_timeout_s=0.06,
            flush_delay_s=0.02,
        )
        await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        await bus.drain()
        assert terminal_events_emitted_box[0] is True
        assert any(t == "chat.stream.end" and p.get("thread_id") == "t-stuck" and p.get("cancelled") is True for t, p in observed)
        assert any(t == "chat.status" and p.get("thread_id") == "t-stuck" and p.get("status") == "idle" for t, p in observed)

        # 2. active_chat_timed_out=True skips redundant wait and sets stop_event immediately
        stop_event2 = asyncio.Event()
        restart_task_box2: list[asyncio.Task[None] | None] = [None]
        terminal_box2 = [False]
        t2 = app_main._schedule_upgrade_restart_stop(
            Event(
                topic="system.upgrade_restart_requested",
                payload={"active_chat_timed_out": True, "terminal_events_emitted": True},
                source="rsi_deployer",
            ),
            bus=bus,
            state=state,
            stop_event=stop_event2,
            upgrade_restart_requested=[False],
            exit_code_box=[0],
            restart_task_box=restart_task_box2,
            terminal_events_emitted_box=terminal_box2,
            turn_wait_timeout_s=10.0,
        )
        assert t2 is None
        assert stop_event2.is_set()
        assert terminal_box2[0] is True

        # 3. External quit/SIGINT interrupts deferred wait immediately
        stop_event3 = asyncio.Event()
        restart_task_box3: list[asyncio.Task[None] | None] = [None]
        t3 = app_main._schedule_upgrade_restart_stop(
            Event(topic="system.upgrade_restart_requested", payload={}, source="self_guard"),
            bus=bus,
            state=state,
            stop_event=stop_event3,
            upgrade_restart_requested=[False],
            exit_code_box=[0],
            restart_task_box=restart_task_box3,
            terminal_events_emitted_box=[False],
            turn_wait_timeout_s=10.0,
        )
        assert t3 is not None
        stop_event3.set()
        await asyncio.wait_for(t3, timeout=1.0)
    finally:
        stalled_task.cancel()
        try:
            await stalled_task
        except asyncio.CancelledError:
            pass
        await bus.shutdown()
