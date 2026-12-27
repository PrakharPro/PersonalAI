"""Secret-redacted causal playbook distiller with ROI-monitored replay eviction.

Clusters recurring failure-to-fix recovery traces into normalized, secret-free
procedural playbooks while ignoring one-off singleton noise and deactivating
playbooks that accumulate negative replay ROI.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
import hashlib
import re
import threading
from typing import Any

from core.security.arena_secret_redactor import PLACEHOLDER_API_KEY, redact_text

_SHORT_SK_KEY_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{8,}\b")
_REDACTED_PAREN_RE = re.compile(r"\s*\([^()]*\[REDACTED:[^\]]+\][^()]*\)")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_LINE_NUM_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_MULTI_DIGIT_RE = re.compile(r"\b\d{2,}\b")
_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{2,}")
_TRAILING_NOISE_RE = re.compile(
    r"(?:\s+(?:on\s+(?:write|read|commit|insert|update|retry)|retry|attempt\s+\w+))+$",
    re.IGNORECASE,
)

_STOP_TOKENS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "redacted",
        "secret", "token", "bearer", "authorization", "api_key", "retry",
        "write", "read", "failed", "error", "line", "addr", "attempt",
    }
)


def _scrub_text(text: str, stats: dict[str, int] | None = None) -> str:
    """Redact secrets using the shared arena redactor plus short provider-key guard."""
    raw = str(text or "")
    if not raw:
        return ""
    scrubbed = redact_text(raw, stats=stats)

    def _sub_short_key(_: re.Match[str]) -> str:
        if stats is not None:
            stats["api_key"] = stats.get("api_key", 0) + 1
        return PLACEHOLDER_API_KEY

    return _SHORT_SK_KEY_RE.sub(_sub_short_key, scrubbed)


def normalize_failure_signature(raw_error: str, *, stats: dict[str, int] | None = None) -> str:
    """Redact secrets and normalize volatile tokens from an error message."""
    scrubbed = _scrub_text(raw_error, stats=stats).strip()
    if not scrubbed:
        return ""
    lines = [ln.strip() for ln in scrubbed.splitlines() if ln.strip()]
    picked = lines[-1] if lines else scrubbed
    if len(picked) < 12 and len(lines) >= 2:
        picked = f"{lines[-2]} | {picked}"
    picked = _REDACTED_PAREN_RE.sub("", picked)
    picked = _HEX_ADDR_RE.sub("0xADDR", picked)
    picked = _LINE_NUM_RE.sub("line N", picked)
    picked = _MULTI_DIGIT_RE.sub("N", picked)
    picked = _WS_RE.sub(" ", picked).strip()
    if len(picked) > 240:
        picked = picked[:237].rstrip() + "..."
    return picked


def _signature_parts(normalized_sig: str) -> tuple[str, frozenset[str]]:
    """Split a normalized signature into (error_type, core_tokens)."""
    if ":" in normalized_sig:
        head, tail = normalized_sig.split(":", 1)
        error_type = head.strip().lower()
        body = tail
    else:
        error_type = ""
        body = normalized_sig
    tokens = {
        tok
        for tok in _TOKEN_RE.findall(body.lower())
        if tok not in _STOP_TOKENS and not tok.startswith("redacted")
    }
    return error_type, frozenset(tokens)


def _extract_fix_steps(trace: Mapping[str, Any], stats: dict[str, int]) -> list[str]:
    """Extract and redact non-empty fix steps from a recovery trace."""
    raw = trace.get("fix_steps")
    if raw is None:
        raw = trace.get("steps")
    if raw is None:
        raw = trace.get("winning_fix")
    if isinstance(raw, str):
        items: Sequence[Any] = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = raw
    else:
        return []
    steps: list[str] = []
    for item in items:
        cleaned = _WS_RE.sub(" ", _scrub_text(str(item or ""), stats=stats)).strip()
        if cleaned:
            steps.append(cleaned)
    return steps


def _trace_succeeded(trace: Mapping[str, Any]) -> bool:
    if "succeeded" in trace:
        return bool(trace["succeeded"])
    if "ok" in trace:
        return bool(trace["ok"])
    if "success" in trace:
        return bool(trace["success"])
    return True


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _canonical_signature(signatures: list[str]) -> str:
    """Choose a compact, secret-free canonical error signature for a cluster."""
    cleaned: list[str] = []
    for sig in signatures:
        base = _TRAILING_NOISE_RE.sub("", sig).strip(" ,;:-")
        if base:
            cleaned.append(base)
    pool = cleaned or signatures
    return min(pool, key=lambda s: (len(s), s))


def _matches_cluster(
    norm_sig: str,
    err_type: str,
    tokens: frozenset[str],
    steps_key: tuple[str, ...],
    cluster: dict[str, Any],
) -> bool:
    if norm_sig == cluster["anchor_sig"]:
        return True
    c_type = cluster["error_type"]
    c_tokens: frozenset[str] = cluster["core_tokens"]
    if err_type and err_type == c_type:
        if (tokens and (tokens & c_tokens)) or (not tokens and not c_tokens):
            return True
    if _jaccard(tokens, c_tokens) >= 0.50 and steps_key == cluster["anchor_steps"]:
        return True
    return False


def _copy_playbook(pb: dict[str, Any]) -> dict[str, Any]:
    out = dict(pb)
    out["steps"] = list(pb["steps"])
    out["fix_steps"] = list(pb["fix_steps"])
    return out


class PlaybookDistiller:
    """Clusters recurring recovery traces into secret-scrubbed, ROI-monitored playbooks."""

    def __init__(
        self,
        *,
        min_occurrences: int = 2,
        max_consecutive_failures: int = 3,
        min_replays_for_eviction: int = 2,
        eviction_roi_threshold: float = 0.0,
    ) -> None:
        self.min_occurrences = max(1, int(min_occurrences))
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.min_replays_for_eviction = max(1, int(min_replays_for_eviction))
        self.eviction_roi_threshold = float(eviction_roi_threshold)
        self._lock = threading.RLock()
        self._playbooks: dict[str, dict[str, Any]] = {}

    def distill(
        self,
        traces: Sequence[Mapping[str, Any]],
        *,
        min_occurrences: int | None = None,
    ) -> list[dict[str, Any]]:
        """Cluster verified traces into playbooks, dropping noise and redacting secrets."""
        eff_min = self.min_occurrences if min_occurrences is None else max(1, int(min_occurrences))
        clusters: list[dict[str, Any]] = []

        for trace in traces or ():
            if not isinstance(trace, Mapping) or not _trace_succeeded(trace):
                continue
            raw_error = str(
                trace.get("error") or trace.get("error_signature") or trace.get("failure") or ""
            ).strip()
            if not raw_error:
                continue
            stats: dict[str, int] = {}
            norm_sig = normalize_failure_signature(raw_error, stats=stats)
            steps = _extract_fix_steps(trace, stats)
            if not norm_sig or not steps:
                continue
            err_type, tokens = _signature_parts(norm_sig)
            steps_key = tuple(steps)
            redactions = sum(stats.values())

            target: dict[str, Any] | None = None
            for cluster in clusters:
                if _matches_cluster(norm_sig, err_type, tokens, steps_key, cluster):
                    target = cluster
                    break
            if target is None:
                clusters.append(
                    {
                        "anchor_sig": norm_sig,
                        "error_type": err_type,
                        "core_tokens": tokens,
                        "anchor_steps": steps_key,
                        "signatures": [norm_sig],
                        "steps_counter": Counter([steps_key]),
                        "count": 1,
                        "redactions": redactions,
                    }
                )
            else:
                target["signatures"].append(norm_sig)
                target["core_tokens"] = target["core_tokens"] | tokens
                target["steps_counter"][steps_key] += 1
                target["count"] += 1
                target["redactions"] += redactions

        produced: list[dict[str, Any]] = []
        with self._lock:
            for cluster in clusters:
                if cluster["count"] < eff_min:
                    continue
                canon_sig = _canonical_signature(cluster["signatures"])
                consensus_steps = list(cluster["steps_counter"].most_common(1)[0][0])
                cluster_key = f"{canon_sig.lower()}|{'|'.join(consensus_steps).lower()}"
                pb_id = f"pb_{hashlib.sha1(cluster_key.encode('utf-8')).hexdigest()[:12]}"
                err_type, tokens = _signature_parts(canon_sig)
                trigger_terms = [t for t in (err_type, *sorted(tokens)) if t]
                trigger_pattern = " ".join(trigger_terms[:10]) or canon_sig[:120]
                title = f"Recover: {canon_sig}"[:140]

                existing = self._playbooks.get(pb_id)
                if existing is not None:
                    existing["occurrences"] += int(cluster["count"])
                    existing["redactions_applied"] += int(cluster["redactions"])
                    if existing["active"]:
                        produced.append(_copy_playbook(existing))
                    continue

                record: dict[str, Any] = {
                    "id": pb_id,
                    "playbook_id": pb_id,
                    "title": title,
                    "error_signature": canon_sig,
                    "trigger_pattern": trigger_pattern,
                    "steps": consensus_steps,
                    "fix_steps": list(consensus_steps),
                    "occurrences": int(cluster["count"]),
                    "replay_successes": 0,
                    "replay_failures": 0,
                    "consecutive_failures": 0,
                    "roi_score": 0.0,
                    "active": True,
                    "evicted_reason": "",
                    "redactions_applied": int(cluster["redactions"]),
                }
                self._playbooks[pb_id] = record
                produced.append(_copy_playbook(record))

        return produced

    def record_replay_outcome(self, playbook_id: str, *, succeeded: bool) -> dict[str, Any] | None:
        """Record a replay result and evict playbooks with sustained negative ROI."""
        key = str(playbook_id or "").strip()
        if not key:
            return None
        with self._lock:
            pb = self._playbooks.get(key)
            if pb is None:
                return None
            if succeeded:
                pb["replay_successes"] += 1
                pb["consecutive_failures"] = 0
            else:
                pb["replay_failures"] += 1
                pb["consecutive_failures"] += 1
            total = pb["replay_successes"] + pb["replay_failures"]
            pb["roi_score"] = round((pb["replay_successes"] - pb["replay_failures"]) / total, 4) if total else 0.0
            if pb["active"] and (
                pb["consecutive_failures"] >= self.max_consecutive_failures
                or (total >= self.min_replays_for_eviction and pb["roi_score"] < self.eviction_roi_threshold)
            ):
                pb["active"] = False
                pb["evicted_reason"] = "negative_roi"
            return _copy_playbook(pb)

    def active_playbooks(self) -> list[dict[str, Any]]:
        """Return active playbooks ordered by ROI score and occurrence count."""
        with self._lock:
            items = [pb for pb in self._playbooks.values() if pb["active"]]
            items.sort(key=lambda pb: (pb["roi_score"], pb["occurrences"]), reverse=True)
            return [_copy_playbook(pb) for pb in items]


def distill_verified_playbooks(
    traces: Sequence[Mapping[str, Any]],
    min_occurrences: int = 2,
) -> list[dict[str, Any]]:
    """Stateless helper to distill recurring secret-free playbooks from recovery traces."""
    return PlaybookDistiller(min_occurrences=min_occurrences).distill(
        traces, min_occurrences=min_occurrences
    )
