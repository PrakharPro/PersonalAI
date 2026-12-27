"""REM memory consolidation, duplicate clustering, causal compression, and stale-fact superseder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from core.cognition import rem_consolidation_sibling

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

DEFAULT_REM_HALF_LIFE_HOURS: float = rem_consolidation_sibling.DEFAULT_REM_HALF_LIFE_HOURS


def build_rem_marker(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Build a normalized REM consolidation marker for a recall or episode record."""
    return rem_consolidation_sibling.build_rem_marker(record, now=now, half_life_hours=half_life_hours)


def extract_rem_marker(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Extract and normalize a REM consolidation marker from a record."""
    return rem_consolidation_sibling.extract_rem_marker(record, now=now, half_life_hours=half_life_hours)


def record_evidence(
    *,
    topic: str,
    statement: str = "",
    hypothesis_id: str = "",
    polarity: str = "support",
    summary: str = "",
    weight: float = 0.5,
    source: str = "rem_consolidation",
    is_falsifier: bool = False,
    belief_graph: Any = None,
    db_path: Path | str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist support/refute evidence to BeliefGraph via the REM consolidation sibling."""
    return rem_consolidation_sibling.record_evidence(
        topic=topic,
        statement=statement,
        hypothesis_id=hypothesis_id,
        polarity=polarity,
        summary=summary,
        weight=weight,
        source=source,
        is_falsifier=is_falsifier,
        belief_graph=belief_graph,
        db_path=db_path,
        metadata=metadata,
    )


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


def consolidate_failure_autopsy_to_rem(
    *,
    autopsy_rules: Sequence[Mapping[str, Any] | Any] | None = None,
    autopsy_engine: Any = None,
    memory_store: Any = None,
    query: str = "",
    recall_results: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = 2,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
    max_persisted: int = 5,
    max_surfaced: int = 3,
) -> dict[str, Any]:
    """Consolidate eligible FailureAutopsyEngine avoidance rules into REM episodic open-loops."""
    from core.cognition import rem_failure_consolidation_synapse

    result = rem_failure_consolidation_synapse.persist_avoidance_to_episodic(
        query=query,
        recall_results=recall_results,
        rules=autopsy_rules,
        autopsy_engine=autopsy_engine,
        memory_store=memory_store,
        min_occurrences=min_occurrences,
        now=now,
        max_persisted=max_persisted,
        max_surfaced=max_surfaced,
    )
    if not result.get("markers") and autopsy_rules:
        eff_min_occ = max(1, int(min_occurrences))
        built: list[dict[str, Any]] = []
        for rule in autopsy_rules:
            occ = max(1, int((rule.get("occurrences") if isinstance(rule, Mapping) else getattr(rule, "occurrences", 1)) or 1))
            verified = bool(rule.get("verified") if isinstance(rule, Mapping) else getattr(rule, "verified", False))
            if occ >= eff_min_occ or verified:
                built.append(
                    rem_failure_consolidation_synapse.build_avoidance_rem_marker(
                        rule, now=now, half_life_hours=half_life_hours,
                    )
                )
        result["markers"] = built
    return result


def consolidate_and_supersede(
    records: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    similarity_threshold: float = 0.55,
    include_superseded: bool = False,
    now: datetime | None = None,
    belief_graph: Any = None,
    belief_db_path: Path | str | None = None,
    belief_topic: str = "",
    autopsy_rules: Sequence[Mapping[str, Any] | Any] | None = None,
    autopsy_engine: Any = None,
    memory_store: Any = None,
    autopsy_query: str = "",
    autopsy_min_occurrences: int = 2,
) -> dict[str, Any]:
    """Cluster duplicate episodes into causal tuples and supersede stale/conflicting facts."""
    res = rem_consolidation_sibling.consolidate_and_supersede(
        records,
        workspace_root=workspace_root,
        similarity_threshold=similarity_threshold,
        include_superseded=include_superseded,
        now=now,
        belief_graph=belief_graph,
        belief_db_path=belief_db_path,
        belief_topic=belief_topic,
    )
    if autopsy_rules is not None or autopsy_engine is not None:
        rem_failure = consolidate_failure_autopsy_to_rem(
            autopsy_rules=autopsy_rules,
            autopsy_engine=autopsy_engine,
            memory_store=memory_store,
            query=autopsy_query,
            recall_results=res.get("active"),
            min_occurrences=autopsy_min_occurrences,
            now=now,
        )
        res["failure_autopsy_rem"] = rem_failure
        res["avoidance_rem_markers"] = list(rem_failure.get("markers") or ())
        res["avoidance_surfaced"] = list(rem_failure.get("surfaced_rules") or ())
        stats = dict(res.get("stats") or {})
        stats["avoidance_markers_count"] = len(res["avoidance_rem_markers"])
        stats["avoidance_persisted_count"] = int(rem_failure.get("persisted_count") or 0)
        res["stats"] = stats
    return res


def supersede_stale_claims(
    records: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    similarity_threshold: float = 0.55,
    now: datetime | None = None,
    belief_graph: Any = None,
    belief_db_path: Path | str | None = None,
    belief_topic: str = "",
    autopsy_rules: Sequence[Mapping[str, Any] | Any] | None = None,
    autopsy_engine: Any = None,
    memory_store: Any = None,
    autopsy_query: str = "",
    autopsy_min_occurrences: int = 2,
) -> dict[str, Any]:
    """Run REM stale-claim and contradiction superseding, returning active/superseded sets."""
    res = consolidate_and_supersede(
        records,
        workspace_root=workspace_root,
        similarity_threshold=similarity_threshold,
        include_superseded=True,
        now=now,
        belief_graph=belief_graph,
        belief_db_path=belief_db_path,
        belief_topic=belief_topic,
        autopsy_rules=autopsy_rules,
        autopsy_engine=autopsy_engine,
        memory_store=memory_store,
        autopsy_query=autopsy_query,
        autopsy_min_occurrences=autopsy_min_occurrences,
    )
    superseded = list(res.get("superseded") or ())
    return {
        **res,
        "superseded_ids": [r.get("id") for r in superseded if r.get("id") is not None],
        "superseded_count": len(superseded),
    }
