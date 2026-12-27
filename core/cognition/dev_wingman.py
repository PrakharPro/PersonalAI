from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
from pathlib import Path
import re
import time
from typing import Any, Final

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.security.arena_secret_redactor import redact_text
from core.tools.code_graph import query_code_graph
from plugins.senses.dev_log_tailer import (
    extract_tracebacks,
    is_blocked_secret_path as is_blocked_log_path,
    redact_secrets,
)
from plugins.senses.git_velocity_sense import (
    assess_workspace_velocity,
    is_blocked_secret_path as is_blocked_git_path,
)
from plugins.senses.semantic_clipboard import (
    classify_clipboard_snippet,
    is_sensitive_window,
    redact_clipboard_secrets,
)

MAX_COOLDOWN_ENTRIES: Final[int] = 256
_INLINE_EXC_RE: Final[re.Pattern[str]] = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Fault|Warning))\b(?::\s*(.*))?")
_FRAME_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r'(?:File\s+"([^"]+)"|([A-Za-z]:[\\/][^\s:(),"\']+|(?:\.{0,2}/)?[\w.-]+(?:/[\w.-]+)+\.(?:py|ts|tsx|js|jsx|rs|go|java|sql|json|yaml|yml)))'
)
_EXTRA_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-|or-v1-)?[A-Za-z0-9_-]{10,}|nvapi-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{16,}|gsk_[A-Za-z0-9]{16,})\b"
)


def is_blocked_path(path: Path | str) -> bool:
    """Return True when a path refers to .env* or credential/key material."""
    raw = str(path or "").strip()
    return bool(raw) and (is_blocked_log_path(raw) or is_blocked_git_path(raw))


def redact_wingman_text(text: str) -> tuple[str, bool]:
    """Apply layered secret redaction across clipboard, log, and arena redactors."""
    raw = str(text or "")
    if not raw:
        return "", False
    cleaned, kinds = redact_clipboard_secrets(raw)
    cleaned, log_changed = redact_secrets(cleaned)
    arena_cleaned = redact_text(cleaned)
    cleaned, extra_n = _EXTRA_SECRET_RE.subn("[REDACTED_API_KEY]", arena_cleaned)
    return cleaned, (bool(kinds) or log_changed or (arena_cleaned != cleaned) or (cleaned != raw) or bool(extra_n))


def _redact_payload(obj: Any) -> tuple[Any, bool]:
    if isinstance(obj, str):
        return redact_wingman_text(obj)
    if isinstance(obj, Mapping):
        pairs = [(k, *_redact_payload(v)) for k, v in obj.items()]
        return {k: rv for k, rv, _ in pairs}, any(c for _, _, c in pairs)
    if isinstance(obj, (list, tuple)):
        res = [_redact_payload(item) for item in obj]
        vals = [rv for rv, _ in res]
        return (tuple(vals) if isinstance(obj, tuple) else vals), any(c for _, c in res)
    return obj, False


def _normalize_rel_path(raw: str, repo_root: Path | None = None) -> str:
    val = str(raw or "").strip().strip('"').strip("'").replace("\\", "/")
    if not val or is_blocked_path(val):
        return ""
    if repo_root is not None:
        try:
            p = Path(val)
            if p.is_absolute():
                val = p.resolve(strict=False).relative_to(repo_root.resolve(strict=False)).as_posix()
        except (OSError, ValueError):
            pass
    return val.lstrip("./")


def _parse_tracebacks(traceback_text: str, crashes: Sequence[Mapping[str, Any]] | None) -> tuple[list[dict[str, Any]], bool]:
    out: list[dict[str, Any]] = []
    any_redacted = False
    for item in crashes or ():
        if not isinstance(item, Mapping):
            continue
        cleaned, c_red = _redact_payload(dict(item))
        frames = [str(f)[:240] for f in (cleaned.get("frames") or ())[:12]]
        red = bool(item.get("redacted") or c_red)
        any_redacted = any_redacted or red
        out.append({
            "fingerprint": str(cleaned.get("fingerprint") or ""), "runtime": str(cleaned.get("runtime") or "python"),
            "exception_type": str(cleaned.get("exception_type") or "Error"), "message": str(cleaned.get("message") or "")[:300],
            "top_frame": str(cleaned.get("top_frame") or "")[:240] or (frames[-1] if frames else ""),
            "frames": frames, "log_path": "" if is_blocked_path(str(cleaned.get("log_path") or "")) else str(cleaned.get("log_path") or ""),
            "occurrences": int(cleaned.get("occurrences") or 1), "snippet": str(cleaned.get("snippet") or "")[:1200], "redacted": red,
        })
    raw_tb = str(traceback_text or "").strip()
    if raw_tb:
        parsed, _ = extract_tracebacks(raw_tb)
        if parsed:
            for item in parsed:
                c_item, c_red = _redact_payload(item)
                c_item["redacted"] = bool(item.get("redacted") or c_red)
                if is_blocked_path(str(c_item.get("log_path") or "")):
                    c_item["log_path"] = ""
                any_redacted = any_redacted or c_item["redacted"]
                out.append(c_item)
        else:
            clean_tb, c_tb = redact_wingman_text(raw_tb[:1200])
            any_redacted = any_redacted or c_tb
            m = _INLINE_EXC_RE.search(clean_tb)
            exc_type = m.group(1) if m else "RuntimeError"
            msg = (m.group(2) if m and m.group(2) else clean_tb).strip()[:300]
            fp = hashlib.sha256(f"inline|{exc_type}|{msg}".encode("utf-8", errors="replace")).hexdigest()[:16]
            out.append({"fingerprint": fp, "runtime": "inline", "exception_type": exc_type, "message": msg,
                        "top_frame": "", "frames": [], "log_path": "", "occurrences": 1, "snippet": clean_tb, "redacted": c_tb})
    return out, any_redacted


def _extract_referenced_files(crashes: Sequence[Mapping[str, Any]], clip_sig: Mapping[str, Any] | None, repo_root: Path | None) -> list[str]:
    texts = [str(v) for c in crashes for v in (c.get("top_frame") or "", *(c.get("frames") or ()), c.get("snippet") or "")]
    if clip_sig:
        texts.extend([str(clip_sig.get("snippet") or ""), str(clip_sig.get("summary") or "")])
    return list(dict.fromkeys(
        cand for text in texts for m in _FRAME_PATH_RE.finditer(text)
        if (cand := _normalize_rel_path(m.group(1) or m.group(2) or "", repo_root))
    ))


def _normalize_git_context(
    changed_files: Sequence[str] | None, git_velocity: Mapping[str, Any] | None, repo_root: Path | None, *, assess_git: bool,
) -> dict[str, Any]:
    vel: dict[str, Any] = dict(git_velocity) if isinstance(git_velocity, Mapping) else {}
    if not vel and assess_git and repo_root is not None and repo_root.is_dir():
        vel = assess_workspace_velocity(repo_root)
    safe_changed = list(dict.fromkeys(n for raw in (*(changed_files or ()), *(vel.get("dirty_files") or ())) if (n := _normalize_rel_path(str(raw), repo_root))))
    hot_files = [
        {"path": n, "revisits": int(item.get("revisits") or 0), "churn": int(item.get("churn") or 0)}
        for item in (vel.get("hot_files") or ())
        if isinstance(item, Mapping) and (n := _normalize_rel_path(str(item.get("path") or ""), repo_root))
    ]
    return {
        "changed_files": safe_changed, "hot_files": hot_files, "thrashing": bool(vel.get("thrashing")),
        "thrash_score": round(float(vel.get("thrash_score") or 0.0), 3),
        "revert_indicators": int(vel.get("revert_indicators") or 0), "edit_churn": int(vel.get("edit_churn") or 0),
        "reasons": [str(r) for r in (vel.get("reasons") or ()) if str(r).strip()],
    }


def _normalize_clipboard(
    clipboard_text: str, clipboard_signal: Mapping[str, Any] | None, *, window_title: str, app_name: str,
) -> tuple[dict[str, Any] | None, bool]:
    if is_sensitive_window(window_title, app_name)[0]:
        return None, False
    if isinstance(clipboard_signal, Mapping) and not clipboard_signal.get("skipped"):
        cleaned, c_red = _redact_payload(dict(clipboard_signal))
        return cleaned, bool(clipboard_signal.get("redacted") or c_red)
    raw = str(clipboard_text or "").strip()
    if not raw:
        return None, False
    sig = classify_clipboard_snippet(raw, window_title=window_title, app_name=app_name)
    if sig.get("skipped"):
        return None, False
    cleaned, c_red = _redact_payload(sig)
    return cleaned, bool(sig.get("redacted") or c_red)


def _compute_blast_radius(
    root: Path | None, target_files: Sequence[str], *, max_hops: int = 3, limit: int = 20,
) -> dict[str, Any]:
    if root is None or not root.is_dir() or not target_files:
        return {}
    candidates = [t for t in dict.fromkeys(target_files) if t and not is_blocked_path(t) and (root / t).is_file()][:3]
    if not candidates:
        return {}
    seeds: set[str] = set()
    affected_map: dict[str, set[str]] = {}
    callers: list[dict[str, Any]] = []
    caller_seen: set[str] = set()
    cochange: list[dict[str, Any]] = []
    cochange_seen: set[str] = set()
    risk = 0.0
    any_ok = False
    for target in candidates:
        try:
            res = query_code_graph(root, mode="blast_radius", target=target, max_hops=max_hops, limit=limit, max_commits=50)
        except Exception:
            continue
        any_ok = True
        risk = max(risk, float(res.get("risk_score") or 0.0))
        seeds.update(s for s in (res.get("seed_files") or ()) if isinstance(s, str) and not is_blocked_path(s))
        for item in res.get("affected_files") or ():
            if isinstance(item, Mapping) and (rp := str(item.get("rel_path") or "")) and not is_blocked_path(rp):
                affected_map.setdefault(rp, set()).update(str(r) for r in (item.get("reasons") or ()) if r)
        for item in res.get("affected_callers") or ():
            if not isinstance(item, Mapping):
                continue
            rp = str(item.get("caller_rel") or item.get("rel_path") or "")
            if rp and is_blocked_path(rp):
                continue
            key = f"{rp}:{item.get('qualname') or item.get('caller_qual') or ''}:{item.get('line') or ''}"
            if key not in caller_seen and len(callers) < limit:
                caller_seen.add(key)
                callers.append(dict(item))
        for item in res.get("cochange_partners") or ():
            if not isinstance(item, Mapping):
                continue
            rp, seed = str(item.get("rel_path") or ""), str(item.get("seed") or "")
            if (rp and is_blocked_path(rp)) or (seed and is_blocked_path(seed)):
                continue
            key = f"{seed}:{rp}"
            if key not in cochange_seen and len(cochange) < limit:
                cochange_seen.add(key)
                cochange.append(dict(item))
    if not any_ok:
        return {}
    return {
        "targets": candidates,
        "seed_files": sorted(seeds),
        "affected_files": [{"rel_path": f, "reasons": sorted(rs)} for f, rs in sorted(affected_map.items())[:limit]],
        "affected_callers": callers,
        "cochange_partners": cochange,
        "risk_score": round(risk, 1),
    }


def _extract_avoidance_rules(crashes: Sequence[Mapping[str, Any]], *, max_rules: int = 3) -> list[dict[str, Any]]:
    if not crashes:
        return []
    tool_errors = [
        {
            "tool": str(c.get("top_frame") or c.get("runtime") or "dev_wingman"),
            "error": f"{c.get('exception_type') or 'Error'}: {c.get('message') or ''}".strip(),
        }
        for c in crashes[:4]
    ]
    try:
        res = FailureAutopsyEngine(max_active_rules=max_rules).record_and_prune(tool_errors=tool_errors, max_rules=max_rules)
    except Exception:
        return []
    return [
        {k: r.get(k) for k in ("rule_id", "tool_name", "error_type", "avoidance_directive", "check_assertion", "occurrences")}
        for r in (res.get("active_rules") or ())
        if isinstance(r, Mapping)
    ]


def build_diagnostic_brief(
    *, traceback_text: str = "", crashes: Sequence[Mapping[str, Any]] | None = None,
    changed_files: Sequence[str] | None = None, git_velocity: Mapping[str, Any] | None = None,
    clipboard_text: str = "", clipboard_signal: Mapping[str, Any] | None = None,
    window_title: str = "", app_name: str = "", repo_root: Path | str | None = None, assess_git: bool = False,
) -> dict[str, Any]:
    """Fuse tracebacks, git velocity, and clipboard clues into a secret-redacted diagnostic brief."""
    root = Path(repo_root).resolve(strict=False) if repo_root is not None else None
    parsed_crashes, tb_red = _parse_tracebacks(traceback_text, crashes)
    clip_sig, clip_red = _normalize_clipboard(clipboard_text, clipboard_signal, window_title=window_title, app_name=app_name)
    git_ctx = _normalize_git_context(changed_files, git_velocity, root, assess_git=assess_git)
    signals_present = [
        name for name, active in (
            ("traceback", bool(parsed_crashes)),
            ("git_velocity", bool(git_ctx["changed_files"] or git_ctx["hot_files"] or git_ctx["thrashing"] or git_ctx["edit_churn"] > 0)),
            ("clipboard", clip_sig is not None),
        ) if active
    ]
    if not signals_present:
        return {}

    ref_files = _extract_referenced_files(parsed_crashes, clip_sig, root)
    git_paths = list(dict.fromkeys([*git_ctx["changed_files"], *(h["path"] for h in git_ctx["hot_files"])]))
    git_bases = {Path(p).name.lower(): p for p in git_paths}
    correlated = list(dict.fromkeys(
        rf if rf in git_paths else git_bases[Path(rf).name.lower()]
        for rf in ref_files if rf in git_paths or Path(rf).name.lower() in git_bases
    ))
    primary = parsed_crashes[0] if parsed_crashes else None
    exc_type = str(primary.get("exception_type") or "") if primary else ""
    top_frame = str(primary.get("top_frame") or "") if primary else ""
    if git_ctx["thrashing"] and parsed_crashes and (correlated or git_ctx["revert_indicators"] >= 2):
        severity = "critical"
    elif parsed_crashes and (correlated or git_ctx["thrashing"] or clip_sig is not None):
        severity = "high"
    else:
        severity = "medium" if (parsed_crashes or git_ctx["thrashing"]) else "low"

    confidence = min(0.99, round(0.25 * len(signals_present) + (0.20 if correlated else 0.0) + min(0.20, git_ctx["thrash_score"] * 0.25), 3))
    actions: list[str] = []
    if primary:
        actions.append(f"Inspect {exc_type or 'error'}{f' at {top_frame}' if top_frame else ''} and reproduce with a targeted test.")
    if correlated:
        actions.append(f"Check recent edits in correlated file(s): {', '.join(correlated[:4])}.")
    if git_ctx["revert_indicators"] >= 1 or git_ctx["thrashing"]:
        actions.append("Pause edit churn and diff against the last known-good commit before retrying.")
    if clip_sig:
        cat = str(clip_sig.get("category") or "")
        actions.append(
            "Verify schema migrations, column names, and query parameters for the SQL error." if cat == "sql_error"
            else (f"Cross-check the copied reference URL: {clip_sig.get('summary', '')}" if cat == "doc_url"
                  else "Compare the copied clue against the active traceback to confirm root cause.")
        )
    blast_targets = correlated or ref_files or git_ctx["changed_files"]
    blast_radius = _compute_blast_radius(root, blast_targets)
    avoidance_rules = _extract_avoidance_rules(parsed_crashes)
    affected_paths = [
        str(a.get("rel_path") or "")
        for a in (blast_radius.get("affected_files") or ())
        if isinstance(a, Mapping) and a.get("rel_path")
    ]
    if affected_paths:
        actions.append(f"Verify upstream blast radius ({len(affected_paths)} file(s)): {', '.join(affected_paths[:4])}.")
    if not actions:
        actions.append("Review changed files and recent runtime output for regression clues.")

    fp_raw = "|".join([exc_type, top_frame, ",".join(correlated[:4]), str((clip_sig or {}).get("fingerprint") or "")])
    fingerprint = hashlib.sha256(fp_raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    sig_label = ", ".join(signals_present)
    title = f"DevWingman: {exc_type} ({sig_label})" if exc_type else f"DevWingman: {severity.title()} diagnostic ({sig_label})"
    summary = " | ".join([
        *([f"{exc_type}: {str(primary.get('message') or '')[:140]}"] if primary else []),
        *([f"git thrash score={git_ctx['thrash_score']}"] if git_ctx["thrashing"] else ([f"{len(git_ctx['changed_files'])} changed file(s)"] if git_ctx["changed_files"] else [])),
        *([f"clipboard={clip_sig.get('category', 'clue')}"] if clip_sig else []),
    ])[:280]
    md_lines = [
        f"### {title}", f"**Severity:** `{severity}` | **Confidence:** `{confidence}`",
        *([f"**Correlated files:** {', '.join(f'`{f}`' for f in correlated[:5])}"] if correlated else []),
        *([f"**Blast radius ({len(affected_paths)} upstream file(s)):** {', '.join(f'`{f}`' for f in affected_paths[:5])}"] if affected_paths else []),
        *([f"**Summary:** {summary}"] if summary else []), "**Recommended actions:**", *(f"- {a}" for a in actions),
    ]
    brief: dict[str, Any] = {
        "fingerprint": fingerprint, "title": title, "summary": summary, "severity": severity, "confidence": confidence,
        "signals_present": signals_present, "correlated_files": correlated, "blast_radius": blast_radius,
        "avoidance_rules": avoidance_rules, "crashes": parsed_crashes, "git_context": git_ctx, "clipboard_clue": clip_sig,
        "recommended_actions": actions, "brief_markdown": "\n".join(md_lines), "redacted": bool(tb_red or clip_red),
    }
    redacted_brief, final_red = _redact_payload(brief)
    redacted_brief["redacted"] = bool(brief["redacted"] or final_red)
    return redacted_brief


class DevWingmanDetector:
    """Stateful event-fed correlator enforcing signal TTLs and per-fingerprint cooldowns."""

    def __init__(self, *, cooldown_s: float = 180.0, signal_ttl_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._signal_ttl_s = max(1.0, float(signal_ttl_s))
        self._clock = clock
        self._last_emitted: dict[str, float] = {}
        self._last_clipboard: tuple[float, dict[str, Any]] | None = None
        self._last_velocity: tuple[float, dict[str, Any]] | None = None

    def record_clipboard_signal(self, signal: Mapping[str, Any] | str, *, window_title: str = "", app_name: str = "") -> None:
        if is_sensitive_window(window_title, app_name)[0]:
            return
        parsed = classify_clipboard_snippet(signal, window_title=window_title, app_name=app_name) if isinstance(signal, str) else dict(signal)
        if not parsed or parsed.get("skipped"):
            return
        cleaned, c_red = _redact_payload(parsed)
        cleaned["redacted"] = bool(parsed.get("redacted") or c_red)
        self._last_clipboard = (float(self._clock()), cleaned)

    def record_git_velocity(self, velocity: Mapping[str, Any]) -> None:
        if isinstance(velocity, Mapping):
            self._last_velocity = (float(self._clock()), _redact_payload(dict(velocity))[0])

    def latest_clipboard_signal(self) -> dict[str, Any] | None:
        if self._last_clipboard is None or (float(self._clock()) - self._last_clipboard[0]) > self._signal_ttl_s:
            self._last_clipboard = None
            return None
        return dict(self._last_clipboard[1])

    def latest_git_velocity(self) -> dict[str, Any] | None:
        if self._last_velocity is None or (float(self._clock()) - self._last_velocity[0]) > self._signal_ttl_s:
            self._last_velocity = None
            return None
        return dict(self._last_velocity[1])

    def should_emit(self, brief: Mapping[str, Any], *, force: bool = False) -> tuple[bool, str]:
        if not brief:
            return False, "empty"
        fp, now = str(brief.get("fingerprint") or ""), float(self._clock())
        if not force and fp and self._cooldown_s > 0.0 and (prev := self._last_emitted.get(fp)) is not None and (now - prev) < self._cooldown_s:
            return False, "cooldown"
        if fp:
            if len(self._last_emitted) >= MAX_COOLDOWN_ENTRIES:
                self._last_emitted.pop(min(self._last_emitted, key=self._last_emitted.get), None)  # type: ignore[arg-type]
            self._last_emitted[fp] = now
        return True, ""
