"""REM memory consolidation, duplicate clustering, causal compression, and stale-fact superseder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
from typing import Any

_URL_RE = re.compile(r"(?:https?|file)://\S+|www\.\S+", re.IGNORECASE)
_EXT = r"py|ts|tsx|js|jsx|json|ya?ml|toml|md|sql|sh|ps1|css|html|txt|ini|cfg|go|rs|c|cpp|h"
_WIN_PATH_RE = re.compile(rf"(?<![\w/\\])([A-Za-z]:\\(?:[^\s\"'<>|,;:()\[\]]+\\)*[^\s\"'<>|,;:()\[\]]+\.(?:{_EXT}))\b", re.I)
_REL_PATH_RE = re.compile(rf"(?<![\w:/\\.-])((?:\.?\.?[\\/])?(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:{_EXT}))\b", re.I)
_MIGRATION_CUE_RE = re.compile(r"\b(?:from|deleted|removed|replaced|deprecated|was)\s+$", re.I)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_CLAUSE_SPLIT_RE = re.compile(r"(?:[;\n]|(?<=[.!?])\s+)")
_WS_RE = re.compile(r"\s+")

_ASSIGN_CLAIM_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s*(?:=|:=|->|=>)\s*([^\n;,|]{1,80}?)(?=$|\s*(?:[;,|.]|\b(?:and|but|while|after|before)\b))",
    re.I,
)
_COLON_CLAIM_RE = re.compile(r"(?:^|[\n;|]\s*)([A-Za-z][A-Za-z0-9_./-]{1,36})\s*:\s*([^\n;,|]{1,80})", re.I)
_PRED_CLAIM_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s+(?:is now|is set to|is|uses|runs on|listens on|moved to|renamed to|lives in|located at|defaults to|points to)\s+([^\n;,|.]{1,80})",
    re.I,
)
_ERR_CODE_RE = re.compile(r"\b(?:ERR_[A-Z0-9_]+|HTTP\s*[45]\d{2}|[45]\d{2}\s+error)\b", re.I)
_SYMBOL_RE = re.compile(r"\b(?:[a-z]+_[a-z0-9_]{2,}|[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)\b")

_STOPWORDS: frozenset[str] = frozenset(
    "the and for with that this from have what when where which would could should about into your was were been being will just then than them they are not but all can had her his one our out you has its may new now old see two way who did".split()
)
_SKIP_SUBJECTS: frozenset[str] = frozenset(
    "it this that there here error warning note update status todo fix resolution symptom cause root root_cause http https file url app time date step info".split()
)

_SYMPTOM_LABEL_RE = re.compile(r"\bsymptom\s*[:=]\s*([^\n;|.]{3,140})", re.I)
_CAUSE_LABEL_RE = re.compile(r"\b(?:root[_\s]+cause|cause)\s*[:=]\s*([^\n;|.]{3,140})", re.I)
_FIX_LABEL_RE = re.compile(r"\b(?:fix|resolution|remedy)\s*[:=]\s*([^\n;|.]{3,140})", re.I)
_SYMPTOM_CUE_RE = re.compile(r"\b(?:error|timeout|timed out|failed|failure|503|502|500|429|crash|exception|bug)\b", re.I)
_CAUSE_CUE_RE = re.compile(r"\b(?:because|due to|caused by|exhausted|leak|mismatch|missing|stale|overflow|deadlock)\b", re.I)
_FIX_CUE_RE = re.compile(r"\b(?:fixed|resolved|switched to|patched|updated|added|increased|migrated|replaced|configured)\b", re.I)

DEFAULT_REM_HALF_LIFE_HOURS: float = 48.0


def _compute_freshness(ts: datetime, now: datetime, half_life_hours: float) -> float:
    age_hours = max(0.0, (now - ts).total_seconds() / 3600.0)
    return round(0.5 ** (age_hours / max(1.0, float(half_life_hours))), 5)


def build_rem_marker(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Build a normalized REM consolidation marker for a recall or episode record."""
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)

    superseded = bool(record.get("superseded"))
    raw_existing = record.get("rem_marker")
    existing = raw_existing if isinstance(raw_existing, Mapping) else {}

    cluster_size = max(1, int(record.get("cluster_size") or existing.get("cluster_size") or 1))
    supersedes = record.get("supersedes") or ()
    supersedes_count = (
        len(supersedes)
        if isinstance(supersedes, Sequence) and not isinstance(supersedes, (str, bytes))
        else int(existing.get("supersedes_count") or 0)
    )
    unique_signals = record.get("unique_signals") or ()
    signals_count = (
        len(unique_signals)
        if isinstance(unique_signals, Sequence) and not isinstance(unique_signals, (str, bytes))
        else int(existing.get("signals_count") or 0)
    )
    causal = record.get("causal") if isinstance(record.get("causal"), Mapping) else {}
    causal_slots = sum(1 for k in ("symptom", "root_cause", "fix") if str(causal.get(k) or "").strip())

    consolidated_at_raw = str(
        record.get("rem_consolidated_at")
        or existing.get("consolidated_at")
        or record.get("created_at")
        or ""
    ).strip()
    ts = _parse_ts(consolidated_at_raw)
    if ts.timestamp() == 0.0:
        age_hours = float(half_life_hours)
        freshness = 0.5
    else:
        age_hours = max(0.0, (ref_now - ts).total_seconds() / 3600.0)
        freshness = _compute_freshness(ts, ref_now, half_life_hours)

    explicit_consolidated = bool(record.get("rem_consolidated") or existing.get("consolidated"))
    consolidated = (not superseded) and (
        explicit_consolidated
        or cluster_size > 1
        or causal_slots >= 2
        or supersedes_count > 0
        or bool(str(record.get("causal_summary") or "").strip())
    )

    if superseded:
        salience = 0.0
    else:
        cluster_term = min(0.30, 0.10 * (cluster_size - 1))
        causal_term = min(0.36, 0.12 * causal_slots) + (0.08 if causal_slots == 3 else 0.0)
        supersede_term = min(0.18, 0.09 * supersedes_count)
        signal_term = min(0.12, 0.04 * signals_count)
        computed = min(1.0, cluster_term + causal_term + supersede_term + signal_term)
        if explicit_consolidated and computed < 0.35:
            computed = 0.35
        explicit_sal = record.get("rem_salience")
        if explicit_sal is None:
            explicit_sal = existing.get("salience")
        try:
            sal_val = float(explicit_sal) if explicit_sal is not None and not isinstance(explicit_sal, bool) else 0.0
        except (TypeError, ValueError):
            sal_val = 0.0
        sal_val = min(1.0, max(0.0, sal_val))
        salience = round(min(1.0, max(0.0, max(computed, sal_val))), 5)

    stale = bool(superseded or (not consolidated and age_hours >= float(half_life_hours) * 2.0))
    episode_key = hashlib.sha256(
        f"{record.get('id', '')}|{record.get('source_ids', '')}|{record.get('causal_summary', '')}|{str(record.get('content', ''))[:160]}".encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()[:12]

    return {
        "consolidated": consolidated,
        "salience": salience,
        "freshness": 0.0 if superseded else freshness,
        "stale": stale,
        "consolidated_at": consolidated_at_raw,
        "episode_key": episode_key,
        "cluster_size": cluster_size,
        "causal_slots": causal_slots,
        "supersedes_count": supersedes_count,
        "signals_count": signals_count,
    }


def extract_rem_marker(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Extract and normalize a REM consolidation marker from a record."""
    return build_rem_marker(record, now=now, half_life_hours=half_life_hours)


def _parse_ts(raw: Any) -> datetime:
    text = str(raw or "").strip()
    if not text:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except ValueError:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)


def _sig_tokens(text: str) -> set[str]:
    stripped = _URL_RE.sub(" ", str(text or ""))
    return {
        tok
        for m in _TOKEN_RE.finditer(stripped.lower())
        if len(tok := m.group(0).strip("_")) >= 3 and tok not in _STOPWORDS
    }


def _extract_local_paths(text: str) -> list[tuple[str, bool]]:
    """Return `(path_str, has_migration_cue)` extracted from non-URL text."""
    sanitized = _URL_RE.sub(lambda m: " " * len(m.group(0)), str(text or ""))
    found: dict[str, bool] = {}
    for regex in (_WIN_PATH_RE, _REL_PATH_RE):
        for m in regex.finditer(sanitized):
            raw_path = m.group(1).strip().rstrip(".,;:")
            if not raw_path or raw_path.startswith("//"):
                continue
            has_cue = bool(_MIGRATION_CUE_RE.search(sanitized[max(0, m.start() - 28) : m.start()]))
            key = raw_path.replace("\\", "/")
            if key not in found or (has_cue and not found[key]):
                found[key] = has_cue
    return list(found.items())


def _find_stale_paths(text: str, workspace_root: Path | None) -> list[str]:
    if workspace_root is None:
        return []
    paths = _extract_local_paths(text)
    if not paths:
        return []
    statuses = [
        (raw, (Path(raw).exists() if Path(raw).is_absolute() else (workspace_root / raw).exists()), cue)
        for raw, cue in paths
    ]
    any_exists = any(exists for _raw, exists, _cue in statuses)
    return [raw for raw, exists, cue in statuses if not exists and not (any_exists and cue)]


def _extract_claims(text: str) -> dict[str, str]:
    """Extract normalized `{subject_key: norm_value}` claims from record text."""
    sanitized = _URL_RE.sub(" ", str(text or ""))
    claims: dict[str, str] = {}
    for regex in (_ASSIGN_CLAIM_RE, _COLON_CLAIM_RE, _PRED_CLAIM_RE):
        for m in regex.finditer(sanitized):
            subj = m.group(1).strip("._-").lower()
            val = _WS_RE.sub(" ", m.group(2).strip().strip("\"'`.,:;")).lower()
            if subj and val and len(subj) >= 2 and subj not in _SKIP_SUBJECTS and subj not in claims:
                claims[subj] = val
    return claims


def _sort_key(r: Mapping[str, Any]) -> tuple[float, datetime, int]:
    return (float(r.get("score") or 0.0), _parse_ts(r.get("created_at")), int(r.get("id") or 0))


def _apply_contradiction_superseding(items: list[dict[str, Any]]) -> int:
    """Walk non-stale items newest->oldest and mark older conflicting claims superseded."""
    eligible = sorted(
        (i for i in items if not i["superseded"]),
        key=lambda r: (_parse_ts(r.get("created_at")), int(r.get("id") or 0)),
        reverse=True,
    )
    latest_by_subject: dict[str, tuple[str, dict[str, Any]]] = {}
    count = 0
    for item in eligible:
        claims = item["_claims"]
        if not claims:
            continue
        winner: dict[str, Any] | None = None
        conflict_subj = ""
        for subj, val in claims.items():
            prev = latest_by_subject.get(subj)
            if prev is not None and prev[0] != val and prev[1] is not item:
                winner, conflict_subj = prev[1], subj
                break
        if winner is not None:
            item["superseded"] = True
            item["superseded_by"] = winner.get("id")
            item["supersede_reason"] = "newer_conflicting_record"
            item["conflict_subject"] = conflict_subj
            oid = item.get("id")
            if oid is not None and oid not in winner["supersedes"]:
                winner["supersedes"].append(oid)
            count += 1
        else:
            for subj, val in claims.items():
                latest_by_subject.setdefault(subj, (val, item))
    return count


def _extract_causal(texts: Sequence[str]) -> tuple[dict[str, str], str]:
    slots = {"symptom": "", "root_cause": "", "fix": ""}
    label_res = (("symptom", _SYMPTOM_LABEL_RE), ("root_cause", _CAUSE_LABEL_RE), ("fix", _FIX_LABEL_RE))
    cue_res = (("symptom", _SYMPTOM_CUE_RE), ("root_cause", _CAUSE_CUE_RE), ("fix", _FIX_CUE_RE))
    for raw in texts:
        text = str(raw or "").strip()
        if not text:
            continue
        for key, regex in label_res:
            if not slots[key] and (m := regex.search(text)):
                slots[key] = _WS_RE.sub(" ", m.group(1).strip())
        for clause in _CLAUSE_SPLIT_RE.split(text):
            c = _WS_RE.sub(" ", clause.strip(" .;-"))
            if len(c) < 4:
                continue
            for key, regex in cue_res:
                if not slots[key] and regex.search(c):
                    slots[key] = c
    summary = " -> ".join(slots[k] for k in ("symptom", "root_cause", "fix") if slots[k])
    return slots, summary


def _extract_unique_signals(leader_text: str, other_texts: Sequence[str]) -> list[str]:
    leader_low = str(leader_text or "").lower()
    leader_toks = _sig_tokens(leader_text)
    seen: set[str] = set()
    signals: list[str] = []

    def _add(sig: str) -> None:
        cleaned = _WS_RE.sub(" ", sig.strip(" .;,"))
        key = cleaned.lower()
        if len(cleaned) >= 3 and key not in seen and key not in leader_low:
            seen.add(key)
            signals.append(cleaned)

    for text in other_texts:
        for regex in (_ERR_CODE_RE, _SYMBOL_RE):
            for m in regex.finditer(text):
                _add(m.group(0))
        for raw_path, _cue in _extract_local_paths(text):
            _add(raw_path)
        for clause in _CLAUSE_SPLIT_RE.split(text):
            c = clause.strip(" .;-")
            if 6 <= len(c) <= 120:
                toks = _sig_tokens(c)
                if toks and not toks.issubset(leader_toks):
                    _add(c)
    return signals


def _cluster_and_compress(
    active_items: list[dict[str, Any]],
    *,
    similarity_threshold: float,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    ordered = sorted(active_items, key=_sort_key, reverse=True)
    clusters: list[list[dict[str, Any]]] = []
    for item in ordered:
        best_idx, best_sim = -1, -1.0
        item_toks: set[str] = item["_tokens"]
        item_claims = set(item["_claims"].keys())
        item_paths: set[str] = item["_paths"]
        item_kind = str(item.get("kind") or "")
        for idx, cluster in enumerate(clusters):
            leader = cluster[0]
            union = len(item_toks | leader["_tokens"])
            sim = (len(item_toks & leader["_tokens"]) / union) if union else 0.0
            shared = item_kind == str(leader.get("kind") or "") and bool(
                (item_claims & set(leader["_claims"].keys())) or (item_paths & leader["_paths"])
            )
            if (sim >= similarity_threshold or (shared and sim >= 0.35)) and sim > best_sim:
                best_sim, best_idx = sim, idx
        if best_idx >= 0:
            clusters[best_idx].append(item)
        else:
            clusters.append([item])

    results: list[dict[str, Any]] = []
    merged, compressed = 0, 0
    for cluster in clusters:
        leader = cluster[0]
        if len(cluster) > 1:
            merged += 1
            compressed += len(cluster) - 1
        chrono = sorted(cluster, key=lambda r: (_parse_ts(r.get("created_at")), int(r.get("id") or 0)))
        causal, summary = _extract_causal([str(r.get("content") or "") for r in chrono])
        signals = _extract_unique_signals(
            str(leader.get("content") or ""),
            [str(r.get("content") or "") for r in chrono if r is not leader],
        )
        out = {k: v for k, v in leader.items() if not k.startswith("_")}
        out.update(
            cluster_size=len(cluster),
            source_ids=[r.get("id") for r in chrono if r.get("id") is not None],
            causal=causal,
            causal_summary=summary,
            unique_signals=signals,
        )
        if len(cluster) > 1 and "score" in out:
            out["score"] = round(min(1.0, float(out["score"] or 0.0) + min(0.08, 0.02 * (len(cluster) - 1))), 5)
        marker = build_rem_marker(out, now=now)
        out["rem_marker"] = marker
        out["rem_consolidated"] = marker["consolidated"]
        out["rem_salience"] = marker["salience"]
        out["rem_freshness"] = marker["freshness"]
        results.append(out)
    results.sort(key=_sort_key, reverse=True)
    return results, merged, compressed


def consolidate_and_supersede(
    records: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    similarity_threshold: float = 0.55,
    include_superseded: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Cluster duplicate episodes into causal tuples and supersede stale/conflicting facts."""
    root = Path(workspace_root) if workspace_root is not None else None
    if not records:
        return {
            "active": [],
            "superseded": [],
            "records": [],
            "stats": {
                "input_count": 0, "active_count": 0, "superseded_count": 0,
                "stale_path_count": 0, "contradiction_count": 0,
                "clusters_merged": 0, "duplicates_compressed": 0,
            },
        }
    working: list[dict[str, Any]] = []
    stale_count = 0
    for rec in records:
        item = dict(rec)
        content = str(item.get("content") or "")
        stale_paths = _find_stale_paths(content, root)
        item.update(
            superseded=bool(stale_paths),
            superseded_by=None,
            supersede_reason="missing_disk_path" if stale_paths else "",
            stale_paths=stale_paths,
            supersedes=[],
            _tokens=_sig_tokens(content),
            _claims=_extract_claims(content),
            _paths={p for p, _cue in _extract_local_paths(content)},
        )
        if stale_paths:
            stale_count += 1
        working.append(item)
    contradictions = _apply_contradiction_superseding(working)
    active_raw = [i for i in working if not i["superseded"]]
    superseded_out: list[dict[str, Any]] = []
    for i in working:
        if i["superseded"]:
            rec_out = {k: v for k, v in i.items() if not k.startswith("_")}
            marker = build_rem_marker(rec_out, now=now)
            rec_out["rem_marker"] = marker
            rec_out["rem_consolidated"] = False
            rec_out["rem_salience"] = 0.0
            rec_out["rem_freshness"] = 0.0
            superseded_out.append(rec_out)
    active_out, merged, compressed = _cluster_and_compress(
        active_raw, similarity_threshold=similarity_threshold, now=now
    )
    return {
        "active": active_out,
        "superseded": superseded_out,
        "records": [*active_out, *superseded_out] if include_superseded else list(active_out),
        "stats": {
            "input_count": len(records), "active_count": len(active_out),
            "superseded_count": len(superseded_out), "stale_path_count": stale_count,
            "contradiction_count": contradictions, "clusters_merged": merged,
            "duplicates_compressed": compressed,
        },
    }
