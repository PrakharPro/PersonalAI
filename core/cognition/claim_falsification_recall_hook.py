"""Claim falsification and contradiction-detection hook for temporal recall."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from core.cognition import claim_verifier

_FENCED_RE = re.compile(r"```[\s\S]*?```")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_URL_RE = re.compile(r"(?:https?|wss?|file|ftp)://\S+|www\.\S+", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_CODE_EXT_PAT = r"py|ts|tsx|js|jsx|json|toml|ya?ml|md|sql|html|css|txt|cfg|ini|sh|ps1|bat"
_PATH_SYM_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.(?:{_CODE_EXT_PAT})::[A-Za-z_][A-Za-z0-9_.]*(?:\(\))?)",
    re.IGNORECASE,
)
_PATH_LINE_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.(?:{_CODE_EXT_PAT})(?:#L\d+(?:-L?\d+)?|:\d+(?:-\d+)?))",
    re.IGNORECASE,
)
_REL_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_./\\:-])((?:\.?\.?[\\/])?(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:{_CODE_EXT_PAT}))(?![A-Za-z0-9_:])",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(r"(?:[;\n]|(?<!\b[a-z])(?<=[.!?])\s+(?=[A-Za-z0-9_\"']))")
_ASSIGN_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s*(?:=|:=|->|=>)\s*([^\n;,|]{1,80}?)(?=$|\s*(?:[;,|]|\b(?:for|and|but|while|after|before|in|on|at)\b))",
    re.IGNORECASE,
)
_COLON_RE = re.compile(r"(?:^|\s)([A-Za-z][A-Za-z0-9_./-]{1,36})\s*:\s*([^\n;,|]{1,80})", re.IGNORECASE)
_PRED_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s+(?:is\s+now|is\s+set\s+to|is|are|uses|runs\s+on|listens\s+on|defaults\s+to|points\s+to|lives\s+in|moved\s+to|set\s+to|has)\s+((?:(?:not|no|never)\s+)?[^\n;,|]{1,80}?)(?=$|\s*(?:[;,|]|\b(?:for|and|but|while|after|before)\b))",
    re.IGNORECASE,
)
_NEG_PREFIX_RE = re.compile(r"^(?:not|no|never)\s+", re.IGNORECASE)

_NEG_VALUES: frozenset[str] = frozenset(
    {"disabled", "false", "off", "inactive", "denied", "blocked", "none", "absent", "unsupported", "unavailable"}
)
_EXPLICIT_FALSIFIED_STATUSES: frozenset[str] = frozenset({"falsified", "refuted", "disproven", "contradicted"})
_SKIP_SUBJECTS: frozenset[str] = frozenset(
    {
        "it", "this", "that", "there", "here", "he", "she", "they", "we", "you",
        "http", "https", "ftp", "ws", "wss", "file", "url", "note", "error", "err",
        "warn", "warning", "info", "debug", "status", "update", "todo", "fix",
        "summary", "reason", "result", "output", "time", "date", "step", "app",
        "window", "title", "line", "path", "ref", "see", "cause", "symptom",
    }
)


@dataclass(frozen=True, slots=True)
class ClaimFalsificationOutcome:
    """Structured falsification and contradiction evidence attached to a recall entry."""

    status: str  # "verified" | "unverified" | "falsified"
    verified_count: int
    falsified_count: int
    contradiction_count: int
    verified_claims: tuple[dict[str, Any], ...]
    falsified_claims: tuple[dict[str, Any], ...]
    contradictions: tuple[dict[str, Any], ...]
    evidence_summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "verified_count": self.verified_count,
            "falsified_count": self.falsified_count,
            "contradiction_count": self.contradiction_count,
            "verified_claims": [dict(item) for item in self.verified_claims],
            "falsified_claims": [dict(item) for item in self.falsified_claims],
            "contradictions": [dict(item) for item in self.contradictions],
            "evidence_summary": self.evidence_summary,
        }


def _entry_text(entry: Mapping[str, Any]) -> str:
    for key in ("content", "snippet", "summary", "claim"):
        if val := str(entry.get(key) or "").strip():
            return val
    return ""


def _parse_ts(raw: Any) -> datetime:
    text = str(raw or "").strip()
    if not text:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except ValueError:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)


def _numeric_id(entry: Mapping[str, Any]) -> int:
    raw = entry.get("id")
    if isinstance(raw, bool) or raw is None:
        return -1
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


def _augment_inline_citations(text: str) -> str:
    """Append unquoted code path/line/symbol references in backticks for verification."""
    raw = str(text or "")
    if not raw.strip():
        return ""
    masked = _FENCED_RE.sub(" ", raw)
    existing = {m.group(1).strip().replace("\\", "/") for m in _INLINE_TICK_RE.finditer(masked)}
    plain = _URL_RE.sub(" ", _INLINE_TICK_RE.sub(" ", masked))
    discovered: list[str] = []
    seen_disc: set[str] = set()
    for pattern in (_PATH_SYM_RE, _PATH_LINE_RE, _REL_PATH_RE):
        for match in pattern.finditer(plain):
            clean = match.group(1).strip().rstrip(".,;:")
            norm = clean.replace("\\", "/")
            if clean and norm not in existing and norm not in seen_disc:
                seen_disc.add(norm)
                discovered.append(clean)
        plain = pattern.sub(" ", plain)
    return f"{raw}\n{' '.join(f'`{tok}`' for tok in discovered)}" if discovered else raw


def _normalize_claim_value(raw_val: str) -> tuple[str, str]:
    val = _WS_RE.sub(" ", str(raw_val or "").strip()).strip("`'\".,;:()")
    polarity = "positive"
    if _NEG_PREFIX_RE.match(val):
        polarity = "negative"
        val = _NEG_PREFIX_RE.sub("", val, count=1).strip()
    low = val.casefold()
    if low in _NEG_VALUES:
        polarity = "negative"
    return low, polarity


def extract_memory_claims(text: str) -> list[dict[str, str]]:
    """Extract normalized (subject, value, polarity, raw) factual claims from memory text."""
    stripped = _URL_RE.sub(" ", _FENCED_RE.sub(" ", str(text or "")))
    if not stripped.strip():
        return []
    claims: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for clause in _CLAUSE_SPLIT_RE.split(stripped):
        chunk = clause.strip()
        if not chunk:
            continue
        for pattern in (_ASSIGN_RE, _PRED_RE, _COLON_RE):
            for match in pattern.finditer(chunk):
                subj = match.group(1).strip().strip("`'\"").casefold().rstrip(".:")
                if len(subj) < 2 or subj in _SKIP_SUBJECTS or subj.isdigit():
                    continue
                if pattern is _COLON_RE and match.group(2).lstrip().startswith("//"):
                    continue
                norm_val, polarity = _normalize_claim_value(match.group(2))
                key = (subj, norm_val, polarity)
                if not norm_val or len(norm_val) > 80 or key in seen:
                    continue
                seen.add(key)
                claims.append({"subject": subj, "value": norm_val, "polarity": polarity, "raw": match.group(0).strip()})
    return claims


def detect_memory_contradictions(
    entries: Sequence[Mapping[str, Any]],
    *,
    code_falsified_indices: set[int] | None = None,
    now: datetime | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Detect conflicting factual claims across recall entries, favoring newest non-falsified authority."""
    _ = now
    blocked = code_falsified_indices or set()
    by_subject: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for idx, entry in enumerate(entries):
        if isinstance(entry, Mapping):
            for claim in extract_memory_claims(_entry_text(entry)):
                by_subject.setdefault(claim["subject"], []).append((idx, claim))

    contradictions: dict[int, list[dict[str, Any]]] = {}
    for subject, occurrences in by_subject.items():
        if len({idx for idx, _c in occurrences}) < 2:
            continue
        if len({(c["value"], c["polarity"]) for _idx, c in occurrences}) < 2:
            continue
        eligible = [occ for occ in occurrences if occ[0] not in blocked]
        if not eligible:
            continue
        winner_idx, winner_claim = max(
            eligible,
            key=lambda occ: (_parse_ts(entries[occ[0]].get("created_at") or entries[occ[0]].get("ts")), _numeric_id(entries[occ[0]]), occ[0]),
        )
        winner_sig = (winner_claim["value"], winner_claim["polarity"])
        winner_id = entries[winner_idx].get("id")
        for idx, claim in occurrences:
            if idx == winner_idx or (claim["value"], claim["polarity"]) == winner_sig:
                continue
            contradictions.setdefault(idx, []).append({
                "subject": subject,
                "claimed_value": claim["value"],
                "claimed_polarity": claim["polarity"],
                "contradicting_value": winner_claim["value"],
                "contradicting_polarity": winner_claim["polarity"],
                "contradicted_by_id": winner_id,
                "reason": (
                    f"Subject '{subject}' claimed ({claim['polarity']}) '{claim['value']}' "
                    f"contradicts authoritative ({winner_claim['polarity']}) '{winner_claim['value']}'."
                ),
            })
    return contradictions


def _check_explicit_falsification(entry: Mapping[str, Any]) -> tuple[bool, str]:
    if bool(entry.get("falsified")):
        return True, str(entry.get("falsification_reason") or "").strip() or "explicit_falsified_flag"
    status = str(entry.get("status") or "").strip().lower()
    if status in _EXPLICIT_FALSIFIED_STATUSES:
        return True, f"status:{status}"
    meta = entry.get("metadata")
    if isinstance(meta, Mapping):
        if bool(meta.get("falsified")):
            return True, str(meta.get("falsification_reason") or "").strip() or "metadata_falsified_flag"
        meta_status = str(meta.get("status") or "").strip().lower()
        if meta_status in _EXPLICIT_FALSIFIED_STATUSES:
            return True, f"metadata_status:{meta_status}"
    return False, ""


def verify_single_memory_entry(
    entry: Mapping[str, Any], *, workspace_root: Path | str | None = None
) -> dict[str, Any]:
    """Verify one memory entry's code citations and explicit falsification markers."""
    root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()
    augmented = _augment_inline_citations(_entry_text(entry))
    report = claim_verifier.verify_draft_claims(augmented, repo_root=root) if augmented else None
    explicit_falsified, explicit_reason = _check_explicit_falsification(entry)
    return {
        "verified": [f.to_dict() for f in report.verified] if report is not None else [],
        "falsified": [f.to_dict() for f in report.falsified] if report is not None else [],
        "explicit_falsified": explicit_falsified,
        "explicit_reason": explicit_reason,
    }


def verify_memory_claim_before_recall(
    entries: Sequence[Mapping[str, Any]],
    *,
    query: str = "",
    workspace_root: Path | str | None = None,
    include_falsified: bool = False,
    now: datetime | None = None,
    report_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Verify code citations and cross-entry contradictions before returning recalled memories."""
    root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()
    items: list[dict[str, Any]] = [dict(raw) for raw in entries if isinstance(raw, Mapping)]
    checks: list[dict[str, Any]] = []
    code_falsified_indices: set[int] = set()
    for idx, item in enumerate(items):
        res = verify_single_memory_entry(item, workspace_root=root)
        checks.append(res)
        if res["falsified"] or res["explicit_falsified"]:
            code_falsified_indices.add(idx)

    contradictions_map = detect_memory_contradictions(items, code_falsified_indices=code_falsified_indices, now=now)
    verified_entries = unverified_entries = falsified_entries = total_contradictions = 0
    dropped_ids: list[Any] = []
    out: list[dict[str, Any]] = []

    for idx, item in enumerate(items):
        res = checks[idx]
        falsified_claims = list(res["falsified"])
        if res["explicit_falsified"]:
            falsified_claims.append({
                "kind": "explicit_falsification", "raw": "", "status": "falsified",
                "path": "", "symbol": "", "line_start": None, "line_end": None,
                "reason": res["explicit_reason"],
            })
        verified_claims = list(res["verified"])
        entry_contradictions = list(contradictions_map.get(idx, ()))
        total_contradictions += len(entry_contradictions)
        is_falsified = bool(falsified_claims or entry_contradictions)
        if is_falsified:
            status, falsified_entries = "falsified", falsified_entries + 1
            summary = f"Falsified ({len(falsified_claims)} claim(s), {len(entry_contradictions)} contradiction(s); {len(verified_claims)} verified)."
        elif verified_claims:
            status, verified_entries = "verified", verified_entries + 1
            summary = f"Verified {len(verified_claims)} citation(s); 0 falsified, 0 contradictions."
        else:
            status, unverified_entries = "unverified", unverified_entries + 1
            summary = "No checkable code citations or contradictions detected."

        item["claim_falsification"] = ClaimFalsificationOutcome(
            status=status, verified_count=len(verified_claims), falsified_count=len(falsified_claims),
            contradiction_count=len(entry_contradictions), verified_claims=tuple(verified_claims),
            falsified_claims=tuple(falsified_claims), contradictions=tuple(entry_contradictions),
            evidence_summary=summary,
        ).to_dict()
        item["falsified"] = is_falsified
        if is_falsified and not include_falsified:
            if item.get("id") is not None:
                dropped_ids.append(item["id"])
            continue
        out.append(item)

    if isinstance(report_out, dict):
        report_out.update({
            "query": str(query or ""), "repo_root": str(root), "checked_count": len(items),
            "verified_count": verified_entries, "unverified_count": unverified_entries,
            "falsified_count": falsified_entries, "contradiction_count": total_contradictions,
            "returned_count": len(out), "dropped_ids": dropped_ids,
        })
    return out
