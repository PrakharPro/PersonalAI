from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
import hashlib
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Final

from core.router_intel import estimate_cost_usd

logger = logging.getLogger("desktop_friend.token_optimizer_sibling")

_DIAG_LINE_RE = re.compile(
    r"(?:Traceback|Error:|Exception:|FAILED\s|AssertionError|SyntaxError|TypeError|ValueError|KeyError|AttributeError|ImportError|ModuleNotFoundError|exit\s+code)",
    re.I,
)
_PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_DEFAULT_SPILLOVER_DIR: Final[Path] = Path(__file__).resolve().parent.parent / "data" / "tool_spillover"
_MAX_SPILL_FILES: Final[int] = 60
_SPILL_TTL_SECONDS: Final[float] = 86400.0


class TokenPathCache:
    """Thread-safe bounded LRU cache keyed by blake2b digests for token-path reuse."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @staticmethod
    def make_key(*parts: Any) -> str:
        hasher = hashlib.blake2b(digest_size=16)
        for part in parts:
            if isinstance(part, (list, tuple)):
                hasher.update(b"[")
                for item in part:
                    hasher.update(str(item).encode("utf-8", errors="replace"))
                    hasher.update(b"\x1f")
                hasher.update(b"]")
            else:
                hasher.update(str(part).encode("utf-8", errors="replace"))
            hasher.update(b"\x1e")
        return hasher.hexdigest()

    def get(self, key: str) -> tuple[bool, Any]:
        with self._lock:
            if key not in self._entries:
                self._misses += 1
                return False, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, self._entries[key]

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                self._entries[key] = value
                return
            self._entries[key] = value
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1

    def clear(self) -> int:
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._hits + self._misses
            hit_rate = round(self._hits / total, 4) if total > 0 else 0.0
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "hit_rate": hit_rate,
            }


def fold_tool_output(
    text: str,
    *,
    tool_name: str = "",
    max_chars: int = 4000,
    cache: TokenPathCache | None = None,
) -> tuple[str, int]:
    """Fold oversized tool output while preserving head, tail, and key diagnostic lines."""
    raw = str(text or "")
    eff_max = max(400, int(max_chars))
    t_low = str(tool_name or "").strip().lower()
    if t_low in ("fs_read", "dev_read_file_slice"):
        eff_max = max(eff_max, 12_000)
    elif t_low == "self_inspect":
        eff_max = max(eff_max, 8_000)
    if len(raw) <= eff_max:
        return raw, 0

    cache_key = ""
    if cache is not None:
        cache_key = cache.make_key("fold", t_low, eff_max, raw)
        hit, cached = cache.get(cache_key)
        if hit:
            return cached

    head_budget = int(eff_max * 0.45)
    tail_budget = int(eff_max * 0.45)

    head = raw[:head_budget]
    if "\n" in head:
        nl = head.rfind("\n")
        if nl > head_budget // 2:
            head = head[:nl]

    tail = raw[-tail_budget:] if tail_budget > 0 else ""
    if "\n" in tail:
        nl = tail.find("\n")
        if 0 <= nl < len(tail) // 2:
            tail = tail[nl + 1 :]

    mid_start = len(head)
    mid_end = max(mid_start, len(raw) - len(tail))
    middle = raw[mid_start:mid_end]
    omitted_chars = max(0, len(middle))
    omitted_lines = middle.count("\n")

    diag_lines: list[str] = []
    seen_diag: set[str] = set()
    for ln in middle.splitlines():
        clean_ln = ln.strip()
        if not clean_ln:
            continue
        if _DIAG_LINE_RE.search(clean_ln):
            clipped = clean_ln[:220]
            if clipped not in seen_diag:
                seen_diag.add(clipped)
                diag_lines.append(clipped)
            if len(diag_lines) >= 12:
                break

    diag_block = ("\n" + "\n".join(diag_lines) + "\n") if diag_lines else ""
    banner = (
        f"\n... [TokenOptimizer folded {omitted_chars} chars / {omitted_lines} lines"
        " | key diagnostics preserved above] ...\n"
    )
    folded = f"{head}{diag_block}{banner}{tail}"
    saved_chars = max(0, len(raw) - len(folded))
    result = (folded, saved_chars)
    if cache is not None and cache_key:
        cache.set(cache_key, result)
    return result


def merge_expanded_tool_schemas(
    all_tools: Sequence[dict[str, Any]],
    *,
    pack: str,
    existing_tools: Sequence[dict[str, Any]] | None,
    core_pack: Sequence[str],
    domain_packs: Mapping[str, Sequence[str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Merge existing tool schemas with a newly unlocked pack in sorted cache-stable order."""
    pk = str(pack or "all").strip().lower()
    by_name: dict[str, dict[str, Any]] = {}
    for t in existing_tools or ():
        fn = t.get("function") if isinstance(t, dict) else None
        name = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
        if name:
            by_name[name] = t

    if pk == "all":
        target_names: set[str] | None = None
    elif pk == "core":
        target_names = set(core_pack)
    elif pk in domain_packs:
        target_names = set(domain_packs[pk])
    else:
        target_names = None

    unlocked: list[str] = []
    for t in all_tools:
        fn = t.get("function") if isinstance(t, dict) else None
        name = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
        if not name:
            continue
        if target_names is None or name in target_names:
            if name not in by_name:
                by_name[name] = t
                unlocked.append(name)

    merged = [by_name[k] for k in sorted(by_name.keys())]
    return merged, sorted(unlocked)


def compute_turn_savings(
    *,
    provider: str,
    chosen_tier: str,
    chosen_model: str,
    baseline_model: str,
    tools_total: int,
    tools_sent: int,
    chars_compressed: int = 0,
    est_tokens_per_schema: int = 140,
    chars_per_token: int = 4,
) -> dict[str, Any]:
    """Compute conservative token and USD savings estimates for a routed turn."""
    tier = str(chosen_tier or "agent").strip().lower()
    if tier not in ("nano", "fast", "agent", "deep"):
        tier = "agent"
    t_total = max(0, int(tools_total))
    t_sent = max(0, int(tools_sent))
    t_pruned = max(0, t_total - t_sent)
    schema_tok_saved = t_pruned * est_tokens_per_schema
    comp_tok_saved = max(0, int(chars_compressed)) // max(1, int(chars_per_token))

    est_in_tok = max(400, 1200 + t_total * est_tokens_per_schema)
    est_out_tok = 350
    baseline_cost = estimate_cost_usd(
        provider, baseline_model, input_tokens=est_in_tok, output_tokens=est_out_tok
    )
    chosen_in_tok = max(250, 1200 + t_sent * est_tokens_per_schema - comp_tok_saved)
    chosen_cost = estimate_cost_usd(
        provider, chosen_model, input_tokens=chosen_in_tok, output_tokens=est_out_tok
    )
    usd_saved = max(0.0, baseline_cost - chosen_cost)

    routing_tok_saved = 0
    if tier in ("nano", "fast") and baseline_model and chosen_model and baseline_model != chosen_model:
        routing_tok_saved = max(0, est_out_tok) if tier == "nano" else max(0, est_out_tok // 2)

    complexity = (
        "trivial" if tier == "nano" else ("easy" if tier == "fast" else ("hard" if tier == "deep" else "standard"))
    )
    return {
        "tier": tier,
        "complexity": complexity,
        "tools_total": t_total,
        "tools_sent": t_sent,
        "tools_pruned": t_pruned,
        "schema_tok_saved": schema_tok_saved,
        "comp_tok_saved": comp_tok_saved,
        "routing_tok_saved": routing_tok_saved,
        "usd_saved": usd_saved,
    }


def compact_tool_output_for_history(content: str, *, max_chars: int = 2400) -> str:
    """Compact tool output to a head+tail preview suitable for trajectory history."""
    raw = str(content or "")
    if len(raw) <= max_chars:
        return raw
    head = raw[: int(max_chars * 0.65)].rstrip()
    tail = raw[-int(max_chars * 0.25) :].lstrip()
    return f"{head}\n... [compacted {len(raw) - len(head) - len(tail)} chars for history] ...\n{tail}"


def compact_stale_tool_messages(
    messages: list[dict[str, Any]],
    *,
    thread_id: str = "default",
    keep_recent_tool_msgs: int = 5,
    max_total_tool_chars: int = 48_000,
    spillover_dir: Path | None = None,
) -> int:
    """Compact older oversized tool messages mid-turn and persist full outputs to spillover files."""
    tool_indices = [
        i for i, m in enumerate(messages) if i > 0 and str(m.get("role", "")).strip().lower() == "tool"
    ]
    if len(tool_indices) <= keep_recent_tool_msgs:
        return 0
    if sum(len(str(messages[i].get("content") or "")) for i in tool_indices) <= max_total_tool_chars:
        return 0
    eff_dir = spillover_dir or _DEFAULT_SPILLOVER_DIR
    safe_tid = _SAFE_NAME_RE.sub("_", str(thread_id or "default"))[:32] or "default"
    compacted = 0
    for idx in tool_indices[: max(0, len(tool_indices) - keep_recent_tool_msgs)]:
        raw_content = str(messages[idx].get("content") or "")
        if len(raw_content) <= 4000:
            continue
        tc_id = _SAFE_NAME_RE.sub("_", str(messages[idx].get("tool_call_id") or f"m{idx}"))[:40]
        try:
            eff_dir.mkdir(parents=True, exist_ok=True)
            spill_path = eff_dir / f"{safe_tid}_{tc_id}.txt"
            spill_path.write_text(raw_content, encoding="utf-8")
            spill_note = f" [Full output ({len(raw_content)} chars) saved to {spill_path}]"
        except OSError:
            spill_note = f" [Compacted from {len(raw_content)} chars]"
        messages[idx] = {
            **messages[idx],
            "content": (
                f"{raw_content[:1200].rstrip()}\n... [compacted mid-turn] ...\n"
                f"{raw_content[-600:].lstrip()}\n{spill_note}"
            ),
        }
        compacted += 1
    if compacted > 0:
        try:
            now_ts = time.time()
            spill_files = sorted(
                (p for p in eff_dir.glob("*.txt") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for pos, sp in enumerate(spill_files):
                try:
                    if pos >= _MAX_SPILL_FILES or (now_ts - sp.stat().st_mtime) > _SPILL_TTL_SECONDS:
                        sp.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass
    return compacted


def ensure_tool_in_scoped_list(
    eff_tools: list[dict[str, Any]] | None,
    tool_name: str,
    spec: Any,
) -> list[dict[str, Any]] | None:
    """Insert an invoked tool's schema into the scoped list in sorted order if missing."""
    if eff_tools is None or spec is None:
        return eff_tools
    if any((t.get("function") or {}).get("name") == tool_name for t in eff_tools if isinstance(t, dict)):
        return eff_tools
    return sorted(
        [*eff_tools, spec.to_openai_tool()],
        key=lambda t: str((t.get("function") or {}).get("name") or ""),
    )


def resolve_turn_token_plan(
    tok_opt: Any,
    *,
    user_text: str,
    ctx: Any,
    registry: Any,
    scope: str,
    allow_tools: bool,
    is_worker: bool,
    is_shade_scoped: bool,
    model_tier: str | None,
    image_b64: str | None,
    user_supplied_refs: Sequence[str],
    governor: Any,
    default_tools: list[dict[str, Any]] | None,
    source_code: str | None = None,
    entry_func: str | None = None,
    test_cases: Sequence[dict[str, Any]] | None = None,
    recent_messages: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve effective model tier, scoped tool list, and optimization metadata for a turn."""
    from core.cognition.zero_stall_guard import (
        extract_recent_context_for_routing,
        is_conversational_continuation,
        is_standalone_greeting,
        is_workspace_inspection_or_action,
    )

    eff_model_tier = str(model_tier or "agent").strip().lower() if model_tier else "agent"
    openai_tools = default_tools
    opt_tools_sent = len(default_tools) if isinstance(default_tools, list) else 0
    opt_routing_meta: dict[str, Any] | None = None

    if not is_worker:
        try:
            attachments = getattr(ctx, "attachments", ()) or ()
            has_img_att = any(
                isinstance(a, Mapping)
                and (
                    str(a.get("kind") or "").lower() == "image"
                    or str(a.get("mime") or "").lower().startswith("image/")
                )
                for a in attachments
            )
            synth_source = source_code or getattr(ctx, "synthesis_source_code", None) or getattr(ctx, "source_code", None)
            synth_entry = entry_func or getattr(ctx, "synthesis_entry_func", None) or getattr(ctx, "entry_func", None)
            synth_cases = test_cases if test_cases is not None else (getattr(ctx, "synthesis_test_cases", None) or getattr(ctx, "test_cases", None))
            if not synth_source and "```" in user_text:
                py_fence = _PY_FENCE_RE.search(user_text)
                if py_fence:
                    synth_source = py_fence.group(1)
            opt_routing_meta = tok_opt.optimize(
                user_text,
                has_attachments=bool(image_b64) or has_img_att or bool(attachments),
                context_refs=user_supplied_refs,
                governor=governor,
                source_code=synth_source,
                entry_func=synth_entry,
                test_cases=synth_cases,
            )
            last_asst, had_prior_tools, recent_pack_text = extract_recent_context_for_routing(recent_messages or ())
            ws_path = str(getattr(ctx, "workspace_path", "") or "").strip()
            surface = str(getattr(ctx, "surface", "") or "").strip().lower()
            is_cont = is_conversational_continuation(user_text, last_asst, had_prior_tools)
            is_ws_act = is_workspace_inspection_or_action(user_text, ws_path)
            ws_chat_needs_tools = (
                surface == "chat_window"
                and bool(ws_path)
                and not (is_standalone_greeting(user_text) and "?" not in last_asst)
            )
            force_tools = bool(allow_tools and (is_cont or is_ws_act or ws_chat_needs_tools))
            if force_tools:
                opt_routing_meta = {**opt_routing_meta, "needs_tools": True}
                if str(opt_routing_meta.get("effective_tier") or "nano") in ("nano", "fast"):
                    opt_routing_meta["effective_tier"] = "agent"
            if not model_tier:
                eff_model_tier = str(opt_routing_meta.get("effective_tier") or "agent")
            if allow_tools and registry is not None and not is_shade_scoped:
                pack_query = (
                    f"{user_text}\n{recent_pack_text}"
                    if (recent_pack_text and len(str(user_text or "").split()) <= 10)
                    else user_text
                )
                scoped_tools, _scope_meta = tok_opt.select_scoped_tools(
                    pack_query,
                    registry,
                    scope=scope,
                    needs_tools=bool(opt_routing_meta.get("needs_tools", True)),
                )
                openai_tools = scoped_tools
                opt_tools_sent = len(scoped_tools)
        except Exception:
            logger.debug("TokenOptimizer classification skipped", exc_info=True)
    elif allow_tools and registry is not None and not is_shade_scoped:
        try:
            scoped_tools, _scope_meta = tok_opt.select_scoped_tools(
                user_text,
                registry,
                scope=scope,
                needs_tools=True,
            )
            openai_tools = scoped_tools
            opt_tools_sent = len(scoped_tools)
        except Exception:
            logger.debug("TokenOptimizer worker scoping skipped", exc_info=True)

    return {
        "eff_model_tier": eff_model_tier,
        "openai_tools": openai_tools,
        "opt_tools_sent": opt_tools_sent,
        "opt_routing_meta": opt_routing_meta,
    }
