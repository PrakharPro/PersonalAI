from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from core.brain import HybridBrain
from core.token_optimizer import CORE_ENGINEERING_PACK, DOMAIN_PACKS, TokenOptimizer
from core.token_optimizer_sibling import (
    TokenPathCache,
    compact_stale_tool_messages,
    compact_tool_output_for_history,
    compute_turn_savings,
    ensure_tool_in_scoped_list,
    fold_tool_output,
    merge_expanded_tool_schemas,
    resolve_turn_token_plan,
)


def _fake_tool(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object"}}}


def test_token_path_cache_hit_miss_eviction_and_clear() -> None:
    cache = TokenPathCache(max_entries=2)
    k1 = cache.make_key("classify", "hello", False, ("a", "b"))
    k2 = cache.make_key("classify", "world", False, ("a", "b"))
    k3 = cache.make_key("classify", "third", True, ())

    assert k1 == cache.make_key("classify", "hello", False, ("a", "b"))
    assert cache.get(k1) == (False, None)

    cache.set(k1, {"tier": "nano"})
    cache.set(k2, {"tier": "fast"})
    assert cache.get(k1) == (True, {"tier": "nano"})

    # k2 is least recently used after touching k1, so k2 must be evicted when inserting k3
    cache.set(k3, {"tier": "agent"})
    assert cache.get(k2) == (False, None)
    assert cache.get(k1) == (True, {"tier": "nano"})
    assert cache.get(k3) == (True, {"tier": "agent"})

    st = cache.stats()
    assert st["entries"] == 2
    assert st["hits"] == 3
    assert st["misses"] == 2
    assert st["evictions"] == 1
    assert st["hit_rate"] == 0.6

    cleared = cache.clear()
    assert cleared == 2
    assert cache.stats()["entries"] == 0


def test_fold_tool_output_diagnostics_thresholds_and_cache() -> None:
    cache = TokenPathCache(max_entries=8)
    lines = [f"line {i}: ordinary output padding" for i in range(120)]
    lines[60] = "ValueError: something broke inside parser"
    raw = "\n".join(lines)

    folded1, saved1 = fold_tool_output(raw, tool_name="shell_exec", max_chars=1200, cache=cache)
    assert "TokenOptimizer folded" in folded1
    assert "ValueError: something broke inside parser" in folded1
    assert saved1 > 0

    folded2, saved2 = fold_tool_output(raw, tool_name="shell_exec", max_chars=1200, cache=cache)
    assert (folded2, saved2) == (folded1, saved1)
    assert cache.stats()["hits"] == 1

    # Tool-specific thresholds preserve larger outputs for fs_read and self_inspect
    code_9k = "x" * 9000
    assert fold_tool_output(code_9k, tool_name="fs_read", max_chars=4000) == (code_9k, 0)
    code_7k = "y" * 7000
    assert fold_tool_output(code_7k, tool_name="self_inspect", max_chars=4000) == (code_7k, 0)


def test_merge_expanded_tool_schemas_sorted_and_filtered() -> None:
    all_tools = [_fake_tool("z_tool"), _fake_tool("web_search"), _fake_tool("fs_read"), _fake_tool("browser_act")]
    merged, unlocked = merge_expanded_tool_schemas(
        all_tools,
        pack="web_gui",
        existing_tools=[_fake_tool("fs_read")],
        core_pack=CORE_ENGINEERING_PACK,
        domain_packs=DOMAIN_PACKS,
    )
    assert [t["function"]["name"] for t in merged] == ["browser_act", "fs_read", "web_search"]
    assert unlocked == ["browser_act", "web_search"]

    merged_all, unlocked_all = merge_expanded_tool_schemas(
        all_tools,
        pack="all",
        existing_tools=merged,
        core_pack=CORE_ENGINEERING_PACK,
        domain_packs=DOMAIN_PACKS,
    )
    assert [t["function"]["name"] for t in merged_all] == ["browser_act", "fs_read", "web_search", "z_tool"]
    assert unlocked_all == ["z_tool"]


def test_compute_turn_savings_across_tiers() -> None:
    nano = compute_turn_savings(
        provider="openai",
        chosen_tier="nano",
        chosen_model="gpt-4o-mini",
        baseline_model="gpt-4o",
        tools_total=20,
        tools_sent=0,
        chars_compressed=800,
    )
    assert nano["tier"] == "nano"
    assert nano["complexity"] == "trivial"
    assert nano["tools_pruned"] == 20
    assert nano["schema_tok_saved"] == 20 * 140
    assert nano["comp_tok_saved"] == 200
    assert nano["routing_tok_saved"] == 350

    deep = compute_turn_savings(
        provider="openai",
        chosen_tier="deep",
        chosen_model="gpt-4o",
        baseline_model="gpt-4o",
        tools_total=10,
        tools_sent=10,
    )
    assert deep["complexity"] == "hard"
    assert deep["routing_tok_saved"] == 0


def test_compact_history_and_stale_tool_messages(tmp_path: Path) -> None:
    short = "ok"
    assert compact_tool_output_for_history(short, max_chars=200) == short
    big = "A" * 500 + "MIDDLE" + "Z" * 500
    comp = compact_tool_output_for_history(big, max_chars=300)
    assert "compacted" in comp
    assert comp.startswith("A")
    assert comp.endswith("Z")

    msgs = [
        {"role": "user", "content": "start"},
        {"role": "tool", "tool_call_id": "t1", "content": "X" * 6000},
        {"role": "tool", "tool_call_id": "t2", "content": "Y" * 6000},
        {"role": "tool", "tool_call_id": "t3", "content": "Z" * 6000},
    ]
    count = compact_stale_tool_messages(
        msgs,
        thread_id="epic11",
        keep_recent_tool_msgs=2,
        max_total_tool_chars=10_000,
        spillover_dir=tmp_path / "spill",
    )
    assert count == 1
    assert "compacted mid-turn" in msgs[1]["content"]
    assert (tmp_path / "spill" / "epic11_t1.txt").is_file()

    # HybridBrain staticmethod delegates cleanly
    msgs2 = [
        {"role": "user", "content": "start"},
        {"role": "tool", "tool_call_id": "b1", "content": "W" * 6000},
        {"role": "tool", "tool_call_id": "b2", "content": "Q" * 6000},
    ]
    assert (
        HybridBrain._compact_stale_tool_messages(
            msgs2,
            thread_id="b",
            keep_recent_tool_msgs=1,
            max_total_tool_chars=5000,
            spillover_dir=tmp_path / "spill2",
        )
        == 1
    )


def test_ensure_tool_in_scoped_list() -> None:
    spec = SimpleNamespace(to_openai_tool=lambda: _fake_tool("alpha"))
    base = [_fake_tool("beta")]
    updated = ensure_tool_in_scoped_list(base, "alpha", spec)
    assert updated is not None
    assert [t["function"]["name"] for t in updated] == ["alpha", "beta"]
    # Duplicate is a no-op
    assert ensure_tool_in_scoped_list(updated, "alpha", spec) is updated
    assert ensure_tool_in_scoped_list(None, "alpha", spec) is None


def test_resolve_turn_token_plan_worker_and_non_worker(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    default_tools = [_fake_tool("fs_read")]

    plan_trivial = resolve_turn_token_plan(
        opt,
        user_text="hi",
        ctx=SimpleNamespace(attachments=()),
        registry=None,
        scope="chat",
        allow_tools=False,
        is_worker=False,
        is_shade_scoped=False,
        model_tier=None,
        image_b64=None,
        user_supplied_refs=(),
        governor=None,
        default_tools=default_tools,
    )
    assert plan_trivial["eff_model_tier"] == "nano"
    assert plan_trivial["opt_routing_meta"] is not None

    plan_fence = resolve_turn_token_plan(
        opt,
        user_text="optimize:\n```python\ndef add_one(x: int) -> int:\n    return x + 1\n```",
        ctx=SimpleNamespace(attachments=()),
        registry=None,
        scope="chat",
        allow_tools=False,
        is_worker=False,
        is_shade_scoped=False,
        model_tier=None,
        image_b64=None,
        user_supplied_refs=(),
        governor=None,
        default_tools=default_tools,
    )
    assert plan_fence["opt_routing_meta"]["synthesis"] is not None

    calls: list[bool] = []

    class _FakeOpt:
        def select_scoped_tools(self, user_text, registry, *, scope, needs_tools):
            calls.append(needs_tools)
            return [_fake_tool("fs_read"), _fake_tool("fs_write")], {}

    plan_worker = resolve_turn_token_plan(
        _FakeOpt(),
        user_text="edit file",
        ctx=SimpleNamespace(attachments=()),
        registry=object(),
        scope="worker",
        allow_tools=True,
        is_worker=True,
        is_shade_scoped=False,
        model_tier="agent",
        image_b64=None,
        user_supplied_refs=(),
        governor=None,
        default_tools=default_tools,
    )
    assert calls == [True]
    assert plan_worker["opt_tools_sent"] == 2
    assert plan_worker["opt_routing_meta"] is None


def test_token_optimizer_cache_isolation_and_invalidation(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    r1 = opt.classify_complexity("search memory recall and rag")
    r1["matched_packs"].append("mutated_by_caller")

    r2 = opt.classify_complexity("search memory recall and rag")
    assert "mutated_by_caller" not in r2["matched_packs"]
    assert opt.get_stats()["cache"]["hits"] >= 1

    opt.configure(tool_output_compression=False)
    assert opt.get_stats()["cache"]["entries"] == 0
