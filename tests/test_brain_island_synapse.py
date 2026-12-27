"""Tests for BrainIslandSynapse extraction from core/brain.py (backlog #237)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from core.brain import HybridBrain, StreamTextFilter
from core.synapses import brain_island_synapse

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_stream_filter_raw_buffer_delegates_and_options() -> None:
    brain_island_synapse._reset_island_diagnostics()
    flt = StreamTextFilter()
    flt._buf = "<think>internal reasoning</think>hello world"

    assert flt.raw_buffer == "<think>internal reasoning</think>hello world"
    assert brain_island_synapse.get_raw_buffer(flt, strip_ignored=True) == "hello world"
    assert brain_island_synapse.get_raw_buffer(flt, strip_ignored=True, max_chars=5) == "world"

    diag = brain_island_synapse._get_island_diagnostics(flt)
    assert diag["raw_buffer_reads"] == 3
    assert diag["last_buffer_len"] == 5


def test_brain_schedule_warmup_delegates_and_reuses_inflight() -> None:
    brain_island_synapse._reset_island_diagnostics()
    brain = HybridBrain.__new__(HybridBrain)
    brain._warmup_task = None
    calls: list[dict[str, object]] = []

    async def _exercise() -> None:
        gate = asyncio.Event()

        async def _fake_prefetch(**kwargs: object) -> dict[str, object]:
            calls.append(dict(kwargs))
            await gate.wait()
            return {"ok": True}

        brain.prefetch_warmup = _fake_prefetch  # type: ignore[method-assign]

        t1 = brain.schedule_warmup(reason="boot")
        assert t1 is not None
        assert brain._warmup_task is t1

        t2 = brain.schedule_warmup(reason="dup")
        assert t2 is t1

        t3 = brain.schedule_warmup(reason="forced", force=True)
        assert t3 is not None
        assert t3 is not t1
        assert brain._warmup_task is t3

        gate.set()
        await asyncio.gather(t1, t3)
        await asyncio.sleep(0)
        assert brain._warmup_task is None

    asyncio.run(_exercise())
    assert len(calls) == 2

    diag = brain_island_synapse._get_island_diagnostics(brain)
    assert diag["warmup_scheduled"] == 2
    assert diag["warmup_reused"] == 1
    assert diag["warmup_forced"] == 1


def test_brain_attach_pantheon_sources_derives_and_overrides() -> None:
    brain_island_synapse._reset_island_diagnostics()
    brain = HybridBrain.__new__(HybridBrain)
    brain._pantheon_hp = None
    brain._pantheon_conclave = None
    brain._pantheon_parliament = None
    brain._pantheon_autonomy = None

    hp_conclave = object()
    hp_parliament = object()
    hp_autonomy = object()
    hp = SimpleNamespace(
        _conclave=hp_conclave,
        _parliament=hp_parliament,
        _autonomy_engine=hp_autonomy,
    )

    brain.attach_pantheon_sources(hp=hp)
    assert brain._pantheon_hp is hp
    assert brain._pantheon_conclave is hp_conclave
    assert brain._pantheon_parliament is hp_parliament
    assert brain._pantheon_autonomy is hp_autonomy

    override_conclave = object()
    brain.attach_pantheon_sources(conclave=override_conclave)
    assert brain._pantheon_conclave is override_conclave
    assert brain._pantheon_parliament is hp_parliament
    assert brain._pantheon_autonomy is hp_autonomy

    diag = brain_island_synapse._get_island_diagnostics(brain)
    assert diag["pantheon_attachments"] == 2
    assert all(diag["bound_sources"].values())


def test_brain_island_synapse_structural_budgets() -> None:
    sibling_path = REPO_ROOT / "core" / "synapses" / "brain_island_synapse.py"
    sibling_lines = sibling_path.read_text(encoding="utf-8").splitlines()
    assert len(sibling_lines) <= 360

    brain_src = (REPO_ROOT / "core" / "brain.py").read_text(encoding="utf-8")
    assert "brain_island_synapse.get_raw_buffer(self)" in brain_src
    assert "brain_island_synapse.schedule_warmup(self, *args, **kwargs)" in brain_src
    assert "brain_island_synapse.attach_pantheon_sources(" in brain_src
