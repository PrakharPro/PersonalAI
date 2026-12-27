"""Hook bridging Celestia SimulationArena failure signatures into ImmuneSystem isolation rules."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
import re
from typing import Any

from core.bus import Event, Priority
from core.security import arena_local_redact_sense, arena_secret_redactor
from core.security.arena_autopsy_bridge import ArenaAutopsyBridge, ArenaAutopsyFeedback

logger = logging.getLogger("desktop_friend.arena_failure_isolation_hook")
_DEFAULT_AUTOPSY_BRIDGE = ArenaAutopsyBridge()

_WS_RE = re.compile(r"\s+")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_LINE_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\])((?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|sql|sh))(?::\d+)?",
    re.IGNORECASE,
)
_BARE_PY_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*\.py)\b")
_SYMBOL_RE = re.compile(r"\b(?:def|async\s+def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_MOD_PATH_RE = re.compile(r"\b((?:core|plugins|ui|web|tests)(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\b")
_EXC_CLASS_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning|Fault|Breach))\b")
_CRITICAL_KWS = (
    "sql", "injection", "pickle", "eval", "exec", "subprocess", "command",
    "rce", "traversal", "shell", "unsafe", "overflow", "deadlock", "deserializ", "ssrf", "xss",
)


def _normalize_summary(raw: str) -> str:
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip()]
    picked = lines[-1] if lines else str(raw or "").strip()
    return _WS_RE.sub(" ", _LINE_RE.sub("line N", _HEX_RE.sub("0xADDR", picked)))[:220]


def _normalize_code_path(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/").lstrip("./")
    if ":" in cleaned:
        left, right = cleaned.split(":", 1)
        if right.isdigit():
            cleaned = left
    return cleaned[:180]


def extract_code_path(target: str, *, traceback_text: str = "", error_text: str = "") -> str:
    """Extract a canonical file path, module path, or symbol identifier from arena inputs."""
    sources = (str(target or ""), str(traceback_text or ""), str(error_text or ""))
    for pattern, norm in ((_FILE_PATH_RE, True), (_MOD_PATH_RE, False), (_BARE_PY_RE, False)):
        for src in sources:
            m = pattern.search(src)
            if m:
                return _normalize_code_path(m.group(1)) if norm else m.group(1).strip()[:180]
    for src in sources:
        m = _SYMBOL_RE.search(src)
        if m:
            return f"symbol:{m.group(1).strip()}"[:180]
    return ""


def _classify_severity(breach_source: str, summary: str, error_text: str, vulnerabilities: Sequence[str]) -> str:
    src = str(breach_source or "").strip().lower()
    if src == "probe_failed":
        return "critical"
    haystack = " ".join([summary, error_text, *(str(v or "") for v in vulnerabilities)]).lower()
    if any(kw in haystack for kw in _CRITICAL_KWS):
        return "critical"
    return "high" if src in ("exception", "verdict_vulnerable") else "medium"


def _emit_event(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="arena_failure_isolation_hook", priority=priority)
    if hasattr(bus, "emit_nowait"):
        try:
            bus.emit_nowait(ev)
            return
        except Exception:
            pass
    if hasattr(bus, "publish"):
        try:
            asyncio.get_running_loop().create_task(bus.publish(ev))
        except Exception:
            pass


@dataclass(frozen=True)
class ArenaFailureSignature:
    signature_id: str
    code_path: str
    kind: str
    severity: str
    breach_source: str
    summary: str
    threshold: int
    target_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature_id": self.signature_id, "code_path": self.code_path, "kind": self.kind,
            "severity": self.severity, "breach_source": self.breach_source, "summary": self.summary,
            "threshold": self.threshold, "target_excerpt": self.target_excerpt,
        }


@dataclass(frozen=True)
class ArenaIsolationReceipt:
    signature: ArenaFailureSignature
    immune_connected: bool
    isolation_key: str
    failure_count: int
    threshold: int
    isolated: bool
    newly_isolated: bool
    rule: dict[str, Any] | None
    autopsy_feedback: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature": self.signature.to_dict(), "immune_connected": self.immune_connected,
            "isolation_key": self.isolation_key, "failure_count": self.failure_count,
            "threshold": self.threshold, "isolated": self.isolated, "newly_isolated": self.newly_isolated,
            "rule": dict(self.rule) if isinstance(self.rule, Mapping) else None,
            "autopsy_feedback": dict(self.autopsy_feedback) if isinstance(self.autopsy_feedback, Mapping) else None,
        }


@dataclass(frozen=True)
class ArenaIsolationCheck:
    isolated: bool
    isolation_key: str
    code_path: str
    reason: str
    rule: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "isolated": self.isolated, "isolation_key": self.isolation_key, "code_path": self.code_path,
            "reason": self.reason, "rule": dict(self.rule) if isinstance(self.rule, Mapping) else None,
        }


def build_arena_failure_signature(
    *,
    target: str,
    kind: str = "code",
    breach_source: str = "verdict_vulnerable",
    verdict: str = "",
    probe_output: str = "",
    vulnerabilities: Sequence[str] = (),
    error: BaseException | str | None = None,
    traceback_text: str = "",
    threshold: int | None = None,
) -> ArenaFailureSignature:
    """Build a deterministic, secret-redacted failure signature from an arena breach."""
    eff_kind = str(kind or "code").strip().lower() or "code"
    eff_source = str(breach_source or "verdict_vulnerable").strip().lower() or "verdict_vulnerable"
    redact = lambda val: arena_secret_redactor.redact_text(arena_local_redact_sense.strip_secrets(val))
    safe_target, safe_tb, safe_probe = redact(str(target or "")), redact(str(traceback_text or "")), redact(str(probe_output or ""))
    safe_vulns = [redact(str(v or "")).strip() for v in vulnerabilities if str(v or "").strip()]
    if isinstance(error, BaseException):
        msg = redact(str(error)).strip()
        safe_error = f"{type(error).__name__}: {msg}" if msg else type(error).__name__
    else:
        safe_error = redact(str(error or "")).strip()
    code_path = extract_code_path(safe_target, traceback_text=safe_tb, error_text=safe_error)
    raw_summary = safe_error or safe_probe or (safe_vulns[0] if safe_vulns else "") or (
        f"Arena verdict {str(verdict).strip().upper()}" if verdict else safe_target[:180]
    )
    norm_summary = _normalize_summary(raw_summary) or f"arena_{eff_source}"
    severity = _classify_severity(eff_source, norm_summary, safe_error, safe_vulns)
    eff_threshold = max(1, int(threshold)) if threshold is not None else (2 if severity == "critical" else 3)
    exc_match = _EXC_CLASS_RE.search(safe_error) or _EXC_CLASS_RE.search(norm_summary)
    error_class = exc_match.group(1) if exc_match else eff_source
    sig_basis = f"{eff_kind}|{code_path.lower()}|{error_class.lower()}" if code_path else f"{eff_kind}|no_path|{norm_summary.lower()}"
    return ArenaFailureSignature(
        signature_id=hashlib.sha256(sig_basis.encode("utf-8", errors="replace")).hexdigest()[:16],
        code_path=code_path, kind=eff_kind, severity=severity, breach_source=eff_source,
        summary=norm_summary, threshold=eff_threshold, target_excerpt=_WS_RE.sub(" ", safe_target).strip()[:160],
    )


def register_arena_failure(
    *,
    immune_system: Any,
    target: str,
    kind: str = "code",
    run_id: str = "",
    breach_source: str = "verdict_vulnerable",
    verdict: str = "",
    probe_output: str = "",
    vulnerabilities: Sequence[str] = (),
    error: BaseException | str | None = None,
    traceback_text: str = "",
    bus: Any = None,
    threshold: int | None = None,
    autopsy_engine: Any = None,
    autopsy_bridge: ArenaAutopsyBridge | None = None,
) -> ArenaIsolationReceipt:
    """Register an arena failure signature with ``ImmuneSystem`` to drive automatic isolation."""
    sig = build_arena_failure_signature(
        target=target, kind=kind, breach_source=breach_source, verdict=verdict,
        probe_output=probe_output, vulnerabilities=vulnerabilities, error=error,
        traceback_text=traceback_text, threshold=threshold,
    )
    fallback_key = sig.code_path or f"sig:{sig.signature_id}"
    receipt: ArenaIsolationReceipt | None = None
    if immune_system is not None and hasattr(immune_system, "register_arena_failure_signature"):
        try:
            res = immune_system.register_arena_failure_signature(
                signature_id=sig.signature_id, code_path=sig.code_path, kind=sig.kind,
                summary=sig.summary, severity=sig.severity, breach_source=sig.breach_source,
                run_id=str(run_id or ""), threshold=sig.threshold, bus=bus,
            )
            if isinstance(res, Mapping):
                rule = res.get("rule")
                receipt = ArenaIsolationReceipt(
                    signature=sig, immune_connected=True,
                    isolation_key=str(res.get("isolation_key") or fallback_key),
                    failure_count=int(res.get("count", 1) or 1),
                    threshold=int(res.get("threshold", sig.threshold) or sig.threshold),
                    isolated=bool(res.get("isolated", False)),
                    newly_isolated=bool(res.get("newly_isolated", False)),
                    rule=dict(rule) if isinstance(rule, Mapping) else None,
                )
        except Exception:
            logger.debug("ImmuneSystem.register_arena_failure_signature failed", exc_info=True)
    if receipt is None:
        receipt = ArenaIsolationReceipt(sig, False, fallback_key, 0, sig.threshold, False, False, None)
        _emit_event(bus, "arena.failure.signature", receipt.to_dict())
    if receipt.isolated:
        bridge = autopsy_bridge if autopsy_bridge is not None else _DEFAULT_AUTOPSY_BRIDGE
        try:
            feedback: ArenaAutopsyFeedback = bridge.redact_and_record_isolation(
                signature=sig,
                target=target,
                error=error,
                probe_output=probe_output,
                traceback_text=traceback_text,
                vulnerabilities=vulnerabilities,
                isolation_key=receipt.isolation_key,
                run_id=str(run_id or ""),
                isolated=True,
                newly_isolated=receipt.newly_isolated,
                autopsy_engine=autopsy_engine,
            )
            fb_dict = feedback.to_dict()
            receipt = ArenaIsolationReceipt(
                signature=receipt.signature, immune_connected=receipt.immune_connected,
                isolation_key=receipt.isolation_key, failure_count=receipt.failure_count,
                threshold=receipt.threshold, isolated=receipt.isolated,
                newly_isolated=receipt.newly_isolated, rule=receipt.rule,
                autopsy_feedback=fb_dict,
            )
            _emit_event(bus, "arena.isolation.autopsy_recorded", fb_dict)
        except Exception:
            logger.debug("ArenaAutopsyBridge.redact_and_record_isolation failed", exc_info=True)
    return receipt


def check_arena_isolation(
    immune_system: Any,
    *,
    target: str,
    kind: str = "code",
    traceback_text: str = "",
) -> ArenaIsolationCheck:
    """Check whether ``target`` matches an active ImmuneSystem isolation rule."""
    safe_target = arena_local_redact_sense.strip_secrets(str(target or ""))
    code_path = extract_code_path(safe_target, traceback_text=arena_local_redact_sense.strip_secrets(str(traceback_text or "")))
    if immune_system is None or not hasattr(immune_system, "is_path_isolated"):
        return ArenaIsolationCheck(False, "", code_path, "", None)
    rule: Mapping[str, Any] | None = None
    try:
        for cand_key in (code_path, safe_target):
            if cand_key:
                cand = immune_system.is_path_isolated(cand_key)
                if isinstance(cand, Mapping):
                    rule = cand
                    break
    except Exception:
        logger.debug("ImmuneSystem.is_path_isolated failed", exc_info=True)
    if not rule:
        return ArenaIsolationCheck(False, "", code_path, "", None)
    iso_key = str(rule.get("isolation_key") or code_path or "")
    reason = str(rule.get("reason") or f"Isolated by ImmuneSystem after repeated arena failures: {iso_key}")
    return ArenaIsolationCheck(True, iso_key, str(rule.get("code_path") or code_path), reason, dict(rule))
