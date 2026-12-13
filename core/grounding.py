from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
import re
from typing import Any, Final

EMPTY_COMPLETION: Final[str] = "empty_completion"
PROVIDER_UNREACHABLE: Final[str] = "provider_unreachable"

STATUS_BACKING_READ_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "rsi_list_runs",
        "rsi_inspect_run",
        "rsi_read_diff",
        "project_list_roots",
        "project_list_runs",
        "project_inspect_run",
        "pc_usage_summary",
        "dev_git_status_diff",
        "dev_git_log",
        "dev_read_file_slice",
        "dev_search_code",
        "self_inspect",
        "activity_log_read",
        "recent_events_read",
    }
)

_RSI_STATUS_BACKING_TOOLS: Final[frozenset[str]] = frozenset(
    {"rsi_list_runs", "rsi_inspect_run", "rsi_read_diff"}
)
_GIT_BRANCH_BACKING_TOOLS: Final[frozenset[str]] = frozenset(
    {"dev_git_status_diff", "dev_git_log", "rsi_read_diff", "rsi_inspect_run"}
)
_DIFF_STAT_BACKING_TOOLS: Final[frozenset[str]] = frozenset(
    {"rsi_read_diff", "rsi_inspect_run", "dev_git_status_diff"}
)
_TOOL_BUDGET_BACKING_TOOLS: Final[frozenset[str]] = frozenset(
    {"self_inspect", "activity_log_read", "recent_events_read"}
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_RSI_STATUS_CLAIM_RE = re.compile(
    r"\b(?:rsi\s*#?\d+|run\s*#?\d+)\b.{0,48}\b(?:ready_to_merge|merged|planning|building|verifying|failed|rejected|stalled)\b"
    r"|\b(?:ready_to_merge|all_passed\s*:\s*true)\b",
    flags=re.IGNORECASE,
)
_GIT_BRANCH_CLAIM_RE = re.compile(
    r"\b(?:on\s+(?:the\s+)?branch|active\s+branch\s+is|checked\s+out\s+(?:to\s+)?branch|current\s+branch\s+is)\b"
    r"|\b(?:branch\s+['\"`]?[a-z0-9._/-]+['\"`]?)\b",
    flags=re.IGNORECASE,
)
_DIFF_STAT_CLAIM_RE = re.compile(
    r"(?:\+\d+\s*/\s*[−-]\d+|\b\d+\s+files?\s+changed\b|\b\d+\s+insertions?\b|\b\d+\s+deletions?\b)",
    flags=re.IGNORECASE,
)
_TOOL_BUDGET_CLAIM_RE = re.compile(
    r"\b(?:tool\s+budget|remaining\s+(?:budget|calls|runs|tokens)|daily\s+(?:cap|limit|budget)\s+(?:is|at|remaining))\b",
    flags=re.IGNORECASE,
)
_TRUNCATION_MISATTRIB_RE = re.compile(
    r"\b(?:rate[\s-]*limit(?:ed|s)?|budget\s+spent|quota\s+exhausted|out\s+of\s+quota)\b",
    flags=re.IGNORECASE,
)
_FAILURE_REFLECTED_RE = re.compile(
    r"\b(?:failed|failure|denied|error|blocked|precondition|diff_unreviewed|unreviewed|rejected|refused)\b",
    flags=re.IGNORECASE,
)


def _clean_single_line(text: Any, *, max_len: int = 160) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def classify_model_result(
    raw_text: str | None,
    finish_reason: str | None = None,
    usage: Mapping[str, Any] | None = None,
    transport_error: BaseException | str | bool | None = None,
) -> str | None:
    """Classify a model completion into None (usable), EMPTY_COMPLETION, or PROVIDER_UNREACHABLE.

    Ordered rules:
    1. Truthy `transport_error` (non-blank str, exception, or truthy object) -> PROVIDER_UNREACHABLE.
    2. Blank/None `raw_text` with no transport error -> EMPTY_COMPLETION.
    3. Non-empty usable `raw_text` -> None (`usage` never flips usable text into an error).
    """
    has_transport_error = (
        bool(transport_error.strip())
        if isinstance(transport_error, str)
        else bool(transport_error)
    )
    if has_transport_error:
        return PROVIDER_UNREACHABLE

    text = "" if raw_text is None else str(raw_text).strip()
    if not text:
        return EMPTY_COMPLETION

    _ = finish_reason
    if isinstance(usage, Mapping):
        _ = usage.get("completion_tokens")
    return None


def format_empty_completion_diagnostic(
    *,
    provider: str,
    model: str,
    finish_reason: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_hit_tokens: int = 0,
    detail: str = "",
) -> str:
    """Format a structured single-line diagnostic for an EMPTY_COMPLETION failure."""
    prov = _clean_single_line(provider or "unknown", max_len=48) or "unknown"
    mod = _clean_single_line(model or "unknown", max_len=64) or "unknown"
    reason = _clean_single_line(finish_reason or "unknown", max_len=40) or "unknown"
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    h_tok = max(0, int(cache_hit_tokens or 0))
    parts = [
        f"provider={prov}",
        f"model={mod}",
        f"finish_reason={reason}",
        f"prompt_tokens={p_tok}",
        f"completion_tokens={c_tok}",
        f"cache_hit_tokens={h_tok}",
        "not network",
    ]
    clean_detail = _clean_single_line(detail, max_len=120)
    if clean_detail:
        parts.append(clean_detail)
    return f"EMPTY_COMPLETION ({EMPTY_COMPLETION}: {', '.join(parts)})"


def detect_unbacked_status_claim(
    bubble: str,
    *,
    turn_read_tools: Collection[str],
) -> list[str]:
    """Return unbacked status/branch/diff-stat/budget claim categories lacking a backing read tool in this turn."""
    text = str(bubble or "").strip()
    if not text:
        return []
    reads = {str(name).strip().lower() for name in turn_read_tools if str(name).strip()}
    missing: list[str] = []

    if _RSI_STATUS_CLAIM_RE.search(text) and not (reads & _RSI_STATUS_BACKING_TOOLS):
        missing.append("rsi_run_status")
    if _GIT_BRANCH_CLAIM_RE.search(text) and not (reads & _GIT_BRANCH_BACKING_TOOLS):
        missing.append("git_branch")
    if _DIFF_STAT_CLAIM_RE.search(text) and not (reads & _DIFF_STAT_BACKING_TOOLS):
        missing.append("diff_stat")
    if _TOOL_BUDGET_CLAIM_RE.search(text) and not (reads & _TOOL_BUDGET_BACKING_TOOLS):
        missing.append("tool_budget")
    return missing


def detect_truncation_misattribution(
    bubble: str,
    *,
    finish_reason: str,
    had_rate_limit: bool = False,
    had_budget_exhaustion: bool = False,
) -> bool:
    """Return True if output truncated at length misattributes truncation to rate-limit or budget exhaustion."""
    if str(finish_reason or "").strip().lower() != "length":
        return False
    if had_rate_limit or had_budget_exhaustion:
        return False
    text = str(bubble or "").strip()
    if not text:
        return False
    return bool(_TRUNCATION_MISATTRIB_RE.search(text))


def append_missing_tool_failure_notice(
    bubble: str,
    tool_failures: Sequence[str],
) -> str:
    """Ensure turn-level tool failures/denials are reflected in the assistant's visible reply."""
    cleaned_failures = [
        _clean_single_line(item, max_len=160)
        for item in tool_failures
        if _clean_single_line(item, max_len=160)
    ]
    if not cleaned_failures:
        return str(bubble or "")

    text = str(bubble or "").strip()
    if not text:
        return f"Tool failure in this turn: {'; '.join(cleaned_failures)}"

    low = text.lower()
    has_failure_word = bool(_FAILURE_REFLECTED_RE.search(text))
    mentions_any_tool = any(
        item.split("(", 1)[0].strip().lower() in low
        for item in cleaned_failures
        if item.split("(", 1)[0].strip()
    )
    if has_failure_word and mentions_any_tool:
        return text
    if has_failure_word and len(cleaned_failures) == 1:
        # Check if an explicit reason token from the failure summary already appears in text
        reason_part = cleaned_failures[0].split("(", 1)[1].rstrip(")") if "(" in cleaned_failures[0] else ""
        reason_tokens = [tok.strip(" ,:;").lower() for tok in reason_part.split() if len(tok.strip(" ,:;")) >= 5]
        if any(tok in low for tok in reason_tokens):
            return text
    return f"{text}\n\nTool failure in this turn: {'; '.join(cleaned_failures)}"
