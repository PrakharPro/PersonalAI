"""Regression tests: stopping the RSI merge queue must pause verified runs, never fail/delete them."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.rsi.merge_queue import LocalMergeQueue


def _mk_queue(tmp_path: Path, updates: list[tuple[int, dict[str, Any]]]) -> LocalMergeQueue:
    class _StubMemory:
        def update_rsi_run(self, run_id: int, **kwargs: Any) -> dict[str, Any]:
            updates.append((int(run_id), kwargs))
            return {"id": run_id}

    class _StubOrchestrator:
        def active_run_count(self) -> int:
            return 0

        def active_campaign_count(self) -> int:
            return 0

    return LocalMergeQueue(
        repo_root=tmp_path,
        memory=_StubMemory(),
        verifier=object(),
        deployer=object(),
        orchestrator=_StubOrchestrator(),
        bus=None,
        target_branch="main",
    )


async def test_merge_queue_stop_preserves_inflight_and_queued_runs(tmp_path: Path) -> None:
    updates: list[tuple[int, dict[str, Any]]] = []
    mq = _mk_queue(tmp_path, updates)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_process(entry: Any) -> dict[str, Any]:
        if entry.run_id == 1:
            started.set()
            await release.wait()
        return {"ok": True, "run_id": entry.run_id, "status": "merged", "merged": True}

    mq._process_entry = _blocking_process  # type: ignore[method-assign]

    t1 = asyncio.create_task(
        mq.enqueue(
            run_id=1,
            wt_path=tmp_path / "wt1",
            branch_name="b1",
            base_sha="abc",
            title="t1",
            slug="s1",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    t2 = asyncio.create_task(
        mq.enqueue(
            run_id=2,
            wt_path=tmp_path / "wt2",
            branch_name="b2",
            base_sha="abc",
            title="t2",
            slug="s2",
        )
    )
    for _ in range(100):
        if mq.pending_count() == 2:
            break
        await asyncio.sleep(0.01)
    assert mq.pending_count() == 2

    await asyncio.wait_for(mq.stop(), timeout=5.0)

    r1 = await asyncio.wait_for(t1, timeout=5.0)
    r2 = await asyncio.wait_for(t2, timeout=5.0)
    for res in (r1, r2):
        assert res["ok"] is True, res
        assert res["status"] == "ready_to_merge", res
        assert res["merged"] is False, res
        assert res.get("paused") is True, res

    for rid in (1, 2):
        statuses = [kw.get("status") for r, kw in updates if r == rid and "status" in kw]
        assert statuses, f"no status updates recorded for run {rid}"
        assert statuses[-1] == "ready_to_merge", statuses
        assert all(s not in ("failed", "cancelled") for s in statuses), statuses
    assert mq.pending_count() == 0
