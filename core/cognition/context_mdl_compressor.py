"""Lossless Minimum Description Length (MDL) context compressor.

Compresses verbose agent context via code-fence-aware duplicate/boilerplate
folding, whitespace compaction, and entropy-guided filler trimming while
guaranteeing 100% preservation of paths, symbols, numbers, and negations.
"""

from __future__ import annotations

from collections import Counter
import math
import re
from typing import Any, Final

_CODE_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"(```[\s\S]*?```)", re.MULTILINE)
_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://[^\s)\]>\"']+")
_WIN_PATH_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]:\\[^\s,;)\]>\"']+")
_POSIX_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|(?<=[\s(\[{'\"`=,]))(?:\./|\.\./|/)?(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8}(?=$|[\s)\]}'\"`,:;])"
)
_SNAKE_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9]*_[a-zA-Z0-9_]+\b")
_CAMEL_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b")
_BACKTICK_RE: Final[re.Pattern[str]] = re.compile(r"`([^`\n]{1,80})`")
_ALLCAPS_RE: Final[re.Pattern[str]] = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_NUMBER_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_])(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)*%?)")
_NEGATION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:do\s+not|does\s+not|did\s+not|must\s+not|should\s+not|shall\s+not|"
    r"cannot|can't|don't|doesn't|didn't|won't|wouldn't|shouldn't|couldn't|"
    r"never|not\s+allowed|forbidden|prohibited|without)\b",
    re.IGNORECASE,
)
_PRIORITY_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:CRITICAL|ERROR|WARNING|FAIL|FAILED|TODO|FIXME|NOTE|ASSERT|EXCEPTION|TRACEBACK)\b",
    re.IGNORECASE,
)
_TIMESTAMP_RE: Final[re.Pattern[str]] = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b|\b\d{2}:\d{2}:\d{2}\b"
)
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_LEAD_WS_RE: Final[re.Pattern[str]] = re.compile(r"^([ \t]*)(.*)$")
_MULTI_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"[ \t]{2,}")

_FILLER_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bplease note that\s+", re.IGNORECASE),
    re.compile(r"\bit is worth noting that\s+", re.IGNORECASE),
    re.compile(r"\bas a reminder,\s*", re.IGNORECASE),
    re.compile(r"\bin order to\s+", re.IGNORECASE),
    re.compile(r"\bat this point in time,?\s*", re.IGNORECASE),
    re.compile(r"\bas expected today\.?", re.IGNORECASE),
    re.compile(r"\beverything is running smoothly and normally\.?", re.IGNORECASE),
    re.compile(r"\bfor your information,?\s*", re.IGNORECASE),
    re.compile(r"\bbasically,?\s*", re.IGNORECASE),
    re.compile(r"\bsimply put,?\s*", re.IGNORECASE),
)
_INVARIANT_KEYS: Final[tuple[str, ...]] = ("paths", "symbols", "numbers", "negations")


def _unique_ordered(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = item.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def extract_critical_invariants(text: str) -> dict[str, tuple[str, ...]]:
    """Extract lossless invariant tokens (paths, symbols, numbers, negations)."""
    raw = str(text or "")
    if not raw:
        return {k: () for k in _INVARIANT_KEYS}
    return {
        "paths": _unique_ordered(_URL_RE.findall(raw) + _WIN_PATH_RE.findall(raw) + _POSIX_PATH_RE.findall(raw)),
        "symbols": _unique_ordered(
            _SNAKE_SYMBOL_RE.findall(raw)
            + _CAMEL_SYMBOL_RE.findall(raw)
            + _BACKTICK_RE.findall(raw)
            + _ALLCAPS_RE.findall(raw)
        ),
        "numbers": _unique_ordered(_NUMBER_RE.findall(raw)),
        "negations": _unique_ordered([m.group(0) for m in _NEGATION_RE.finditer(raw)]),
    }


def _flatten_invariants(invariants: dict[str, tuple[str, ...]]) -> list[str]:
    return [tok for key in _INVARIANT_KEYS for tok in invariants.get(key, ())]


def verify_lossless_invariants(original: str, compressed: str) -> dict[str, Any]:
    """Verify every extracted critical invariant from `original` appears in `compressed`."""
    inv = extract_critical_invariants(original)
    comp = str(compressed or "")
    missing: dict[str, list[str]] = {}
    total = 0
    retained = 0
    for key in _INVARIANT_KEYS:
        tokens = inv[key]
        total += len(tokens)
        miss_k = [tok for tok in tokens if tok not in comp]
        retained += len(tokens) - len(miss_k)
        if miss_k:
            missing[key] = miss_k
    return {"lossless": not missing, "missing": missing, "total_invariants": total, "retained_invariants": retained}


def _line_entropy(line: str) -> float:
    tokens = re.findall(r"\w+", line.lower())
    if not tokens:
        return 0.0
    counts = Counter(tokens)
    total = len(tokens)
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


def _boilerplate_skeleton(line: str) -> str:
    s = _TIMESTAMP_RE.sub("<TS>", line.strip().lower())
    s = _UUID_RE.sub("<UUID>", s)
    return _MULTI_SPACE_RE.sub(" ", s)


def _fold_prose_segment(segment: str) -> tuple[str, int]:
    """Fold consecutive/non-consecutive duplicates and near-duplicate boilerplate lines."""
    lines = segment.splitlines()
    if not lines:
        return segment, 0
    kept: list[str] = []
    exact_idx: dict[str, int] = {}
    exact_counts: dict[int, int] = {}
    skel_idx: dict[str, int] = {}
    skel_similar: dict[int, int] = {}
    seen_invariants: set[str] = set()
    duplicates_folded = 0

    for raw_line in lines:
        line = raw_line.rstrip()
        if not line.strip():
            kept.append("")
            continue
        line_inv = set(_flatten_invariants(extract_critical_invariants(line)))
        if line in exact_idx:
            pos = exact_idx[line]
            exact_counts[pos] = exact_counts.get(pos, 1) + 1
            duplicates_folded += 1
            continue
        skel = _boilerplate_skeleton(line)
        if (
            len(skel) >= 24
            and skel in skel_idx
            and not (line_inv - seen_invariants)
            and not _PRIORITY_MARKER_RE.search(line)
        ):
            pos = skel_idx[skel]
            skel_similar[pos] = skel_similar.get(pos, 0) + 1
            duplicates_folded += 1
            continue
        pos = len(kept)
        kept.append(line)
        exact_idx[line] = pos
        exact_counts[pos] = 1
        if len(skel) >= 24:
            skel_idx[skel] = pos
        seen_invariants.update(line_inv)

    for pos, count in exact_counts.items():
        if count > 1:
            kept[pos] = f"{kept[pos]} [x{count}]"
    for pos, sim in skel_similar.items():
        if sim > 0:
            kept[pos] = f"{kept[pos]} [+{sim} similar]"
    return "\n".join(kept), duplicates_folded


def _compact_prose_whitespace(segment: str) -> str:
    """Collapse excessive blank lines and redundant internal spaces in prose."""
    out: list[str] = []
    blank_run = 0
    for raw_line in segment.splitlines():
        if not raw_line.strip():
            blank_run += 1
            if blank_run <= 1:
                out.append("")
            continue
        blank_run = 0
        m = _LEAD_WS_RE.match(raw_line)
        indent = m.group(1) if m else ""
        body = _MULTI_SPACE_RE.sub(" ", (m.group(2) if m else raw_line).rstrip())
        out.append(f"{indent}{body}")
    return "\n".join(out)


def _needs_more_compression(candidate: str, original_len: int, target_ratio: float, max_chars: int | None) -> bool:
    if original_len <= 0:
        return False
    return (1.0 - (len(candidate) / original_len)) < target_ratio or (max_chars is not None and len(candidate) > max_chars)


def _trim_filler_and_low_entropy(
    segments: list[tuple[bool, str]],
    original_len: int,
    target_ratio: float,
    max_chars: int | None,
) -> tuple[list[tuple[bool, str]], int]:
    """Strip conversational filler phrases and zero-invariant boilerplate lines if over budget."""
    updated: list[tuple[bool, str]] = []
    for is_code, seg in segments:
        if is_code:
            updated.append((True, seg))
            continue
        lines_out: list[str] = []
        for line in seg.splitlines():
            if not line.strip():
                lines_out.append("")
                continue
            line_inv = _flatten_invariants(extract_critical_invariants(line))
            cand = line
            for pat in _FILLER_PATTERNS:
                trial = _MULTI_SPACE_RE.sub(" ", pat.sub("", cand)).strip()
                if trial and trial != cand and all(tok in trial for tok in line_inv):
                    cand = trial
            lines_out.append(cand)
        updated.append((False, "\n".join(lines_out)))

    joined = "".join(s for _, s in updated)
    if not _needs_more_compression(joined, original_len, target_ratio, max_chars):
        return updated, 0

    candidates: list[tuple[float, int, int]] = []
    for seg_i, (is_code, seg) in enumerate(updated):
        if is_code:
            continue
        for line_i, line in enumerate(seg.splitlines()):
            stripped = line.strip()
            if not stripped or _flatten_invariants(extract_critical_invariants(stripped)) or _PRIORITY_MARKER_RE.search(stripped):
                continue
            candidates.append((_line_entropy(stripped), seg_i, line_i))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    pruned_coords: set[tuple[int, int]] = set()
    seg_lines = [s.splitlines() if not is_c else [] for is_c, s in updated]
    cur_len = len(joined)
    target_len = int(original_len * (1.0 - max(0.0, target_ratio)))
    budget = min(target_len, max_chars) if max_chars is not None else target_len
    for _, seg_i, line_i in candidates:
        if cur_len <= budget:
            break
        pruned_coords.add((seg_i, line_i))
        cur_len -= len(seg_lines[seg_i][line_i]) + 1

    if not pruned_coords:
        return updated, 0
    final_segments: list[tuple[bool, str]] = []
    for seg_i, (is_code, seg) in enumerate(updated):
        if is_code:
            final_segments.append((True, seg))
        else:
            kept_lines = [ln for li, ln in enumerate(seg_lines[seg_i]) if (seg_i, li) not in pruned_coords]
            final_segments.append((False, _compact_prose_whitespace("\n".join(kept_lines))))
    return final_segments, len(pruned_coords)


def _repair_missing_invariants(original: str, candidate: str, fallback: str) -> str:
    """Restore minimal original lines for any missing invariants to guarantee lossless output."""
    check = verify_lossless_invariants(original, candidate)
    if check["lossless"]:
        return candidate
    needed = _flatten_invariants({k: tuple(v) for k, v in check["missing"].items()})
    restored: list[str] = []
    seen_lines: set[str] = set()
    orig_lines = original.splitlines()
    for tok in needed:
        if tok in candidate or any(tok in ln for ln in restored):
            continue
        for raw_ln in orig_lines:
            clean = raw_ln.strip()
            if tok in clean and clean not in seen_lines:
                restored.append(clean)
                seen_lines.add(clean)
                break
    if restored:
        repaired = f"{candidate.rstrip()}\n" + "\n".join(restored) if candidate.strip() else "\n".join(restored)
        if verify_lossless_invariants(original, repaired)["lossless"]:
            return repaired
    return fallback if verify_lossless_invariants(original, fallback)["lossless"] else original


def compress_context_with_metrics(
    text: str,
    *,
    target_ratio: float = 0.35,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Compress context losslessly and return the output alongside MDL metrics."""
    original = str(text or "")
    if not original.strip():
        return {
            "compressed": "", "original_chars": len(original), "compressed_chars": 0,
            "chars_saved": len(original), "reduction_ratio": 0.0, "reduction_pct": 0.0,
            "lossless": True, "duplicates_folded": 0, "filler_lines_pruned": 0,
            "invariants_preserved": 0, "missing_invariants": {},
        }
    segments: list[tuple[bool, str]] = []
    duplicates_folded = 0
    for idx, part in enumerate(_CODE_FENCE_RE.split(original)):
        if not part:
            continue
        if idx % 2 == 1:
            segments.append((True, part))
        else:
            folded, dup_count = _fold_prose_segment(part)
            duplicates_folded += dup_count
            segments.append((False, _compact_prose_whitespace(folded)))

    stage2_text = "".join(s for _, s in segments).strip()
    candidate = stage2_text
    filler_pruned = 0
    if _needs_more_compression(candidate, len(original), target_ratio, max_chars):
        trimmed_segs, filler_pruned = _trim_filler_and_low_entropy(segments, len(original), target_ratio, max_chars)
        candidate = "".join(s for _, s in trimmed_segs).strip()

    candidate = _repair_missing_invariants(original, candidate, stage2_text)
    verification = verify_lossless_invariants(original, candidate)
    orig_len, comp_len = len(original), len(candidate)
    ratio = round(1.0 - (comp_len / max(1, orig_len)), 6) if orig_len > 0 else 0.0
    return {
        "compressed": candidate, "original_chars": orig_len, "compressed_chars": comp_len,
        "chars_saved": max(0, orig_len - comp_len), "reduction_ratio": ratio,
        "reduction_pct": round(ratio * 100.0, 2), "lossless": bool(verification["lossless"]),
        "duplicates_folded": duplicates_folded, "filler_lines_pruned": filler_pruned,
        "invariants_preserved": int(verification["retained_invariants"]),
        "missing_invariants": verification["missing"],
    }


def compress_context_lossless(text: str, *, target_ratio: float = 0.35, max_chars: int | None = None) -> str:
    """Compress agent context while preserving all paths, symbols, numbers, and negations."""
    return str(compress_context_with_metrics(text, target_ratio=target_ratio, max_chars=max_chars)["compressed"])
