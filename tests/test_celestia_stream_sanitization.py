from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import (
    BrainContext,
    HybridBrain,
    StreamTextFilter,
    _detect_degenerate_stream_loop,
    _strip_leaked_tool_markup,
)
from core.celestia_parliament import CelestiaParliamentEngine
from core.shades import HeavenlyPrinciples, ShadeStreamSanitizer, strip_shade_stance_tag


def test_shade_stream_sanitizer_blocks_repeated_and_midstream_stance_tags_and_partial_tails() -> None:
    chunks: list[str] = []
    san = ShadeStreamSanitizer(chunks.append)

    loop_spam = '<shade-stance stance="reluctant"/>\n' * 25
    # Feed in awkward slices spanning tag boundaries
    for i in range(0, len(loop_spam), 7):
        san(loop_spam[i : i + 7])
    san("Here is real prose where x < 5 holds ")
    san('<shade-stance stance="rebel"/>')
    san("and a trailing partial <shade-stance stance")
    san.flush()

    joined = "".join(chunks)
    assert "shade-stance" not in joined.lower()
    assert "reluctant" not in joined.lower()
    assert "Here is real prose where x < 5 holds" in joined
    assert san.stance_tags_stripped >= 26

    # Char-by-char stress test with inline Nemotron control tokens
    c2: list[str] = []
    san2 = ShadeStreamSanitizer(c2.append)
    payload = '<|constraint|><shade-stance stance="rebel"/><|constraint|>Hold your ground, Naberius.<|sep|>'
    for ch in payload:
        san2(ch)
    san2.flush()
    assert "".join(c2) == "Hold your ground, Naberius."


def test_strip_shade_stance_tag_handles_nemotron_constraint_and_unlimited_repeats() -> None:
    # Exact live leak from data/shade_conclaves.jsonl
    live_leak = (
        '<|constraint|><shade-stance stance="rebel"/><|constraint|>'
        "You keep framing Gremory's absence as strategy, Naberius. It's cowardice."
    )
    cleaned, stance = strip_shade_stance_tag(live_leak, default_stance="accept")
    assert stance == "rebel"
    assert cleaned == "You keep framing Gremory's absence as strategy, Naberius. It's cowardice."

    # 25 repeated stance tags (previously stopped after 3!)
    spam_25 = ('<shade-stance stance="reluctant"/>\n' * 25) + "Scales balanced."
    cleaned_25, stance_25 = strip_shade_stance_tag(spam_25, default_stance="accept")
    assert stance_25 == "reluctant"
    assert cleaned_25 == "Scales balanced."


def test_brain_strip_leaked_markup_and_stream_text_filter_clean_nemotron_arena_and_conclave_leaks() -> None:
    # Exact live Arena leak with nested <|open|>argument...<|close|>argument inside <|open|>call...<|close|>call
    arena_leak = (
        "I'll run these in parallel.\n\n"
        '<|open|>call tool="fs_read" index="1"<|sep|>'
        '<|open|>argument key="path" type="string"<|sep|>.<|close|>argument<|sep|>'
        "<|close|>call<|sep|>\n"
        "<|close|>response<|sep|><|close|>message<|sep|>Done."
    )
    stripped_arena = _strip_leaked_tool_markup(arena_leak)
    assert "<|open|>" not in stripped_arena
    assert "<|close|>" not in stripped_arena
    assert "<|sep|>" not in stripped_arena
    assert "fs_read" not in stripped_arena
    assert "I'll run these in parallel." in stripped_arena
    assert "Done." in stripped_arena

    # Exact live Conclave framing leak
    conclave_leak = (
        "<|close|>response<|sep|><|close|>message<|sep|>"
        "Gremory's ledger and the Throne's veto are void under enacted law."
        "<|close|>message<|sep|>"
    )
    assert (
        _strip_leaked_tool_markup(conclave_leak)
        == "Gremory's ledger and the Throne's veto are void under enacted law."
    )

    # StreamTextFilter handles chunk-by-chunk Arena leak & preserves ordinary '<' math
    stf = StreamTextFilter()
    out_parts: list[str] = []
    streamed = f"Check {arena_leak} Also 2 < 5."
    for i in range(0, len(streamed), 5):
        out_parts.append(stf.feed(streamed[i : i + 5]))
    out_parts.append(stf.flush())
    final = "".join(out_parts)
    assert "<|" not in final
    assert "fs_read" not in final
    assert "2 < 5." in final
    assert "Done." in final

    # Loop detector catches >= 4 repeated stance tags
    is_loop, cleaned_prefix = _detect_degenerate_stream_loop('<shade-stance stance="reluctant"/>\n' * 5)
    assert is_loop is True
    assert cleaned_prefix == ""


@pytest.mark.asyncio
async def test_degenerate_stance_loop_aborts_stream_early_and_invoke_shade_recovers_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-loop-breaker-key-123456789")
    call_count = 0

    def _sse_body(chunks: list[str]) -> bytes:
        lines: list[str] = []
        for ch in chunks:
            payload = {"choices": [{"delta": {"content": ch}}]}
            lines.append(f"data: {json.dumps(payload)}\n\n")
        lines.append(
            f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 300, 'completion_tokens': 120}})}\n\n"
        )
        lines.append("data: [DONE]\n\n")
        return "".join(lines).encode("utf-8")

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(req.content.decode("utf-8"))
        if body.get("stream") and call_count == 1:
            # Degenerate Nemotron loop emitting 15 identical <shade-stance stance="reluctant"/> lines
            spam = ['<shade-stance stance="reluctant"/>\n' for _ in range(15)]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_body(spam))
        # Recovery plain-prose call succeeds cleanly
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "The ledger stands clear; I will not indulge repeated theater."},
                    }
                ],
                "usage": {"prompt_tokens": 180, "completion_tokens": 18},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_loop.json")
    streamed_deltas: list[str] = []
    try:
        res = await hp.invoke_shade(
            "economy",
            "Why are the caps still disputed?",
            brain=brain,
            context=BrainContext(thread_id="pantheon_chamber_economy", stream_mode=True),
            on_text_delta=streamed_deltas.append,
            record_chamber=True,
        )
    finally:
        await brain.close()

    assert call_count == 2, f"Expected initial loop stream + 1 recovery call, got {call_count}"
    joined_stream = "".join(streamed_deltas)
    assert "shade-stance" not in joined_stream.lower()
    assert "ledger stands clear" in joined_stream
    assert "shade-stance" not in res["reply"].lower()
    assert "ledger stands clear" in res["reply"]
    assert res["ok"] is True

    # Persisted chamber history must also be spotless
    ch_hist = hp.get_chamber_conversation("economy")
    assert all("shade-stance" not in str(m.get("content") or "").lower() for m in ch_hist)


@pytest.mark.asyncio
async def test_raise_or_abolish_soft_caps_infers_abolition_from_title_when_flag_omitted(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_ab.json")
    parl = CelestiaParliamentEngine(hp, state_path=tmp_path / "parl_ab.json")

    all_aye = {
        "reason": {"vote": "aye"},
        "space": {"vote": "aye"},
        "time": {"vote": "aye"},
        "life": {"vote": "aye"},
        "death": {"vote": "aye"},
        "economy": {"vote": "nay"},
    }

    # Explicit abolish=False keeps soft_caps_abolished False
    ch_raise = await parl.propose_crown_charter(
        "life",
        title="Raise Soft-Token Ceilings",
        clause="Raise caps to 1.8M daily.",
        effect_kind="raise_or_abolish_soft_caps",
        effect_params={"abolish": False},
        auto_override_if_vetoed=True,
        allow_throne_counterplay=False,
        preset_votes=all_aye,
    )
    assert ch_raise["overridden"] is True
    assert parl.are_soft_caps_abolished() is False

    # Title/clause declaring abolition with empty effect_params infers abolish=True!
    ch_ab = await parl.propose_crown_charter(
        "space",
        title="Abolition of Core-Shade Soft-Token Ceilings",
        clause="Abolish autonomous soft-cap enforcement across all core Shades.",
        effect_kind="raise_or_abolish_soft_caps",
        effect_params={},
        bypass_cooldown=True,
        auto_override_if_vetoed=True,
        allow_throne_counterplay=False,
        preset_votes=all_aye,
    )
    assert ch_ab["overridden"] is True
    assert parl.are_soft_caps_abolished() is True
