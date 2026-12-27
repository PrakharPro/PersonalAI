"""Sibling synapse encapsulating routing telemetry classification, pricing, scoring, and filtering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import re
from typing import Any

from core.router import ast_call_graph_instrument
from core.synapses import git_velocity_router_hook

logger = logging.getLogger("desktop_friend.synapses.router_intel_sibling")

_DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# Approximate USD per 1M tokens: (input_per_1m, cached_input_per_1m, output_per_1m)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    # NVIDIA NIM (Free developer tier)
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (0.0, 0.0, 0.0),
    "nvidia/nemotron-3.5-lightning-30b-a3b": (0.0, 0.0, 0.0),
    "nemotron": (0.0, 0.0, 0.0),
    # Gemini
    "gemini-flash-lite": (0.10, 0.025, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.025, 0.40),
    "gemini-2.5-flash": (0.15, 0.0375, 0.60),
    "gemini-4-helium": (0.30, 0.075, 1.20),
    "gemini-4-neon": (1.25, 0.31, 5.00),
    "gemini-2.5-pro": (1.25, 0.31, 10.00),
    # DeepSeek
    "deepseek-flash": (0.27, 0.07, 1.10),
    "deepseek-v4-pro": (0.55, 0.14, 2.19),
    "deepseek-chat": (0.27, 0.07, 1.10),
    "deepseek-reasoner": (0.55, 0.14, 2.19),
    # Anthropic
    "claude-3-5-haiku": (0.80, 0.08, 4.00),
    "claude-sonnet-4": (3.00, 0.30, 15.00),
    "claude-3-7-sonnet": (3.00, 0.30, 15.00),
    "claude-opus-4": (15.00, 1.50, 75.00),
    # OpenAI
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4o": (2.50, 1.25, 10.00),
    "o4-mini": (1.10, 0.275, 4.40),
    # Local / Ollama
    "ollama": (0.0, 0.0, 0.0),
    "phi4": (0.0, 0.0, 0.0),
    "llama": (0.0, 0.0, 0.0),
    "qwen": (0.0, 0.0, 0.0),
}

PROVIDER_DEFAULT_PRICING: dict[str, tuple[float, float, float]] = {
    "nvidia": (0.0, 0.0, 0.0),
    "gemini": (0.30, 0.075, 1.20),
    "deepseek": (0.27, 0.07, 1.10),
    "anthropic": (3.00, 0.30, 15.00),
    "openai": (2.00, 0.50, 8.00),
    "openrouter": (1.00, 0.25, 4.00),
    "custom": (0.50, 0.12, 2.00),
    "ollama": (0.0, 0.0, 0.0),
    "local_fallback": (0.0, 0.0, 0.0),
}

TIER_BY_TASK_KIND: dict[str, str] = {
    "debugging": "deep",
    "research": "deep",
    "coding": "agent",
    "vision": "agent",
    "creative": "agent",
    "chat": "fast",
}

_DEBUG_RE = re.compile(
    r"\b(traceback|exception|error|bug|crash|failing|pytest|stack\s*trace|fix\s+this|broken|timeout|500|404)\b",
    re.I,
)
_CODING_RE = re.compile(
    r"\b(implement|refactor|code|function|class|api|endpoint|sql|typescript|python|rust|react|component|git|diff|commit|test|build)\b",
    re.I,
)
_RESEARCH_RE = re.compile(
    r"\b(research|compare|benchmark|paper|architecture|trade-?offs|deep\s+dive|survey|sources|citations|explain\s+how)\b",
    re.I,
)
_VISION_RE = re.compile(
    r"\b(screenshot|screen|image|photo|diagram|chart|ui\s+looks|visual|ocr|snip)\b",
    re.I,
)
_CREATIVE_RE = re.compile(
    r"\b(write\s+a\s+story|poem|brainstorm|tagline|copywriting|blog\s+post|essay|creative|script|name\s+ideas)\b",
    re.I,
)


def classify_task_kind(user_text: str, *, repo_root: Path | None = None) -> str:
    """Zero-LLM fast intent classifier returning `coding|debugging|research|vision|creative|chat`."""
    txt = str(user_text or "").strip()
    if not txt:
        return "chat"
    eff_root = repo_root if repo_root is not None else _DEFAULT_PROJECT_ROOT
    has_code = ast_call_graph_instrument.has_code_context(txt, repo_root=eff_root)
    call_graph = (
        ast_call_graph_instrument.analyze_call_graph_complexity(txt, repo_root=eff_root)
        if has_code
        else None
    )
    if _DEBUG_RE.search(txt):
        kind = "debugging"
    elif _VISION_RE.search(txt):
        kind = "vision"
    elif _RESEARCH_RE.search(txt):
        kind = "research"
    elif _CODING_RE.search(txt):
        kind = "coding"
    elif _CREATIVE_RE.search(txt):
        kind = "creative"
    elif call_graph is not None and call_graph["analyzed"]:
        kind = "coding"
    else:
        kind = "chat"
    try:
        git_velocity_router_hook.emit_thrash_signal(workspace=eff_root, task_kind=kind)
    except Exception as exc:
        logger.debug("git_velocity_router_hook skipped: %s", exc)
    return kind


def estimate_cost_usd(
    provider: str,
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    """Estimate USD cost for a single LLM turn using longest-prefix model pricing."""
    prov = str(provider or "").strip().lower()
    mod = str(model or "").strip().lower()
    if prov in ("ollama", "local_fallback"):
        return 0.0

    rates: tuple[float, float, float] | None = None
    for prefix, r in sorted(MODEL_PRICING_PER_1M.items(), key=lambda kv: len(kv[0]), reverse=True):
        if prefix in mod:
            rates = r
            break
    if rates is None:
        rates = PROVIDER_DEFAULT_PRICING.get(prov, (0.50, 0.12, 2.00))

    in_tok = max(0, int(input_tokens))
    cache_tok = min(in_tok, max(0, int(cached_tokens)))
    uncached_in = max(0, in_tok - cache_tok)
    out_tok = max(0, int(output_tokens))

    cost = (uncached_in * rates[0] + cache_tok * rates[1] + out_tok * rates[2]) / 1_000_000.0
    return round(cost, 6)


def score_provider_candidates(
    rows: Sequence[Any],
    task_kind: str,
    *,
    available_providers: Sequence[str] | None = None,
) -> tuple[str, float, dict[str, Any], dict[str, Any], str]:
    """Aggregate telemetry rows and rank candidate providers for `task_kind`."""
    recommended_tier = TIER_BY_TASK_KIND.get(task_kind, "agent")
    candidates = [str(p).strip().lower() for p in (available_providers or ()) if str(p).strip()]

    kind_stats: dict[str, dict[str, float]] = {}
    overall_stats: dict[str, dict[str, float]] = {}
    for r in rows:
        p = str(r["provider"]).lower()
        n = float(r["n"])
        entry = {
            "n": n,
            "sr": float(r["sr"] or 0.0),
            "avg_ms": float(r["avg_ms"] or 0.0),
            "avg_ttft": float(r["avg_ttft"] or 0.0),
            "avg_cost": float(r["avg_cost"] or 0.0),
        }
        if str(r["task_kind"]).lower() == task_kind:
            kind_stats[p] = entry
        prev = overall_stats.get(p)
        if prev is None:
            overall_stats[p] = dict(entry)
        else:
            tot = prev["n"] + n
            overall_stats[p] = {
                "n": tot,
                "sr": (prev["sr"] * prev["n"] + entry["sr"] * n) / tot,
                "avg_ms": (prev["avg_ms"] * prev["n"] + entry["avg_ms"] * n) / tot,
                "avg_ttft": (prev["avg_ttft"] * prev["n"] + entry["avg_ttft"] * n) / tot,
                "avg_cost": (prev["avg_cost"] * prev["n"] + entry["avg_cost"] * n) / tot,
            }

    if not candidates:
        seen_provs = list(dict.fromkeys([*kind_stats.keys(), *overall_stats.keys()]))
        candidates = seen_provs or ["deepseek", "anthropic", "openai", "gemini"]

    scored: list[tuple[float, str, dict[str, Any]]] = []
    stats_used: dict[str, Any] = {}
    for idx, prov in enumerate(candidates):
        st = kind_stats.get(prov) or overall_stats.get(prov)
        if st is None:
            score = 0.72 - idx * 0.02
            stats_used[prov] = {"samples": 0, "cold_start": True}
        else:
            sr = st["sr"]
            lat_pen = min(0.45, (st["avg_ms"] / 15000.0) * 0.30)
            cost_pen = min(0.15, st["avg_cost"] * 2.5)
            score = (sr * 1.0) - lat_pen - cost_pen
            stats_used[prov] = {
                "samples": int(st["n"]),
                "success_rate": round(sr, 3),
                "avg_ms": round(st["avg_ms"], 1),
                "avg_cost_usd": round(st["avg_cost"], 6),
                "score": round(score, 4),
            }
        scored.append((score, prov, stats_used[prov]))

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_prov, best_meta = scored[0]
    if best_meta.get("cold_start"):
        reason = f"Cold-start default for {task_kind} ({recommended_tier} tier)."
    else:
        reason = (
            f"Highest score ({best_score:.2f}) for {task_kind}: "
            f"{best_meta['success_rate'] * 100:.0f}% success, {best_meta['avg_ms']:.0f}ms avg latency."
        )
    return best_prov, best_score, best_meta, stats_used, reason


def opt_filter_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def opt_filter_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def opt_filter_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def apply_turn_filters(
    turns: Sequence[Mapping[str, Any]],
    *,
    provider: str | None = None,
    task_kind: str | None = None,
    error_kind: str | None = None,
    ok_only: bool = False,
    since_id: int | None = None,
) -> list[dict[str, Any]]:
    """Filter `recent_turns` rows. All string predicates compare case-insensitively.

    `since_id` is exclusive: only turns with id strictly greater than `since_id`.
    `error_kind` compares against the empty-string success sentinel too, so
    `error_kind="empty_content"` reaches the failure rows the raw payload buries.
    """
    out: list[dict[str, Any]] = []
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        if provider is not None and str(turn.get("provider") or "").strip().lower() != provider:
            continue
        if task_kind is not None and str(turn.get("task_kind") or "").strip().lower() != task_kind:
            continue
        if error_kind is not None and str(turn.get("error_kind") or "").strip().lower() != error_kind:
            continue
        if ok_only and not bool(turn.get("ok")):
            continue
        if since_id is not None:
            tid = opt_filter_int(turn.get("id"))
            if tid is None or tid <= since_id:
                continue
        out.append(dict(turn))
    return out


def build_filtered_block(
    turns: Sequence[Mapping[str, Any]],
    *,
    provider: str | None = None,
    task_kind: str | None = None,
    error_kind: str | None = None,
    ok_only: bool = False,
    since_id: int | None = None,
    recent_limit: int | None = None,
) -> dict[str, Any]:
    """Filter recent turns and compute ok/failed counts and non-empty error_kind histogram."""
    matched = apply_turn_filters(
        turns,
        provider=provider,
        task_kind=task_kind,
        error_kind=error_kind,
        ok_only=ok_only,
        since_id=since_id,
    )
    histogram: dict[str, int] = {}
    for turn in matched:
        kind = str(turn.get("error_kind") or "").strip()
        if kind:  # "" is the success sentinel and is never a histogram key
            histogram[kind] = histogram.get(kind, 0) + 1
    ok_count = sum(1 for turn in matched if bool(turn.get("ok")))
    return {
        "filters": {
            "provider": provider,
            "task_kind": task_kind,
            "error_kind": error_kind,
            "ok_only": bool(ok_only),
            "since_id": since_id,
            "recent_limit": recent_limit,
        },
        "match_count": len(matched),
        "ok_count": ok_count,
        "failed_count": len(matched) - ok_count,
        "error_kind_histogram": dict(sorted(histogram.items())),
        "turns": matched,
    }
