"""Bridge between SimulationArena breaches and FailureAutopsy avoidance rules.

Every arena breach (exception, failed proof probe, or VULNERABLE verdict)
extracts a FailureSignature via `core.cognition.failure_autopsy`, stores an
AvoidanceRule atomically (with secret redaction), and blocks matching exploits
on subsequent arena replays.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.cognition import failure_autopsy
from core.cognition.failure_autopsy import (
    AvoidanceRule,
    FailureAutopsyEngine,
    FailureSignature,
    format_avoidance_rules_block,
)
from core.security import arena_secret_redactor

logger = logging.getLogger("desktop_friend.autopsy_arena")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_AUTOPSY_RULES_PATH = PROJECT_ROOT / "data" / "arena_avoidance_rules.json"
_WS_RE = re.compile(r"\s+")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _compute_target_fingerprint(target: str, *, kind: str = "code", test_code: str = "") -> str:
    norm = lambda s: _WS_RE.sub(" ", str(s or "").strip()).lower()
    src = f"{norm(kind or 'code')}|{norm(target)}|{norm(test_code)}"
    return hashlib.sha256(src.encode("utf-8", errors="replace")).hexdigest()[:16]


def _build_breach_error_record(
    *,
    target: str,
    kind: str,
    test_code: str,
    error: BaseException | Mapping[str, Any] | str | None,
    vulnerabilities: Sequence[str],
    probe_output: str,
) -> dict[str, Any]:
    eff_kind = str(kind or "code").strip().lower() or "code"
    parts: list[str] = []
    if isinstance(error, BaseException):
        detail = str(error).strip()
        parts.append(f"{type(error).__name__}: {detail}" if detail else type(error).__name__)
    elif isinstance(error, Mapping):
        msg = str(error.get("error") or error.get("message") or error.get("stderr") or "").strip()
        if msg:
            parts.append(msg)
    elif error is not None and str(error).strip():
        parts.append(str(error).strip())

    if str(probe_output or "").strip():
        parts.append(str(probe_output).strip()[:300])
    first_vuln = next((str(v).strip() for v in vulnerabilities if str(v).strip()), "")
    if first_vuln:
        parts.append(first_vuln[:260])

    combined = " | ".join(parts).strip()
    if not combined:
        excerpt = _WS_RE.sub(" ", f"{target} {test_code}".strip())[:220]
        combined = f"ArenaBreachError: {excerpt or 'unspecified arena breach'}"
    return {"tool": f"celestia_arena:{eff_kind}", "error": combined}


def _emit_event(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="autopsy_arena", priority=priority)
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


def _rule_from_dict(raw: Mapping[str, Any]) -> AvoidanceRule | None:
    rule_id = str(raw.get("rule_id") or "").strip()
    sig_id = str(raw.get("signature_id") or "").strip()
    if not rule_id or not sig_id:
        return None
    now = time.time()
    return AvoidanceRule(
        rule_id=rule_id,
        signature_id=sig_id,
        tool_name=str(raw.get("tool_name") or "celestia_arena:code"),
        error_type=str(raw.get("error_type") or "ToolError"),
        trigger_pattern=str(raw.get("trigger_pattern") or ""),
        avoidance_directive=str(raw.get("avoidance_directive") or ""),
        check_assertion=str(raw.get("check_assertion") or ""),
        occurrences=max(1, int(raw.get("occurrences", 1) or 1)),
        times_injected=max(0, int(raw.get("times_injected", 0) or 0)),
        prevented_errors=max(0, int(raw.get("prevented_errors", 0) or 0)),
        token_cost=max(0, int(raw.get("token_cost", 0) or 0)),
        status=str(raw.get("status") or "active"),
        created_at=float(raw.get("created_at", now) or now),
        last_seen_at=float(raw.get("last_seen_at", now) or now),
    )


@dataclass(frozen=True)
class BreachAutopsyResult:
    """Result of recording an arena breach and generating an avoidance rule."""

    signature: FailureSignature
    rule: AvoidanceRule
    run_id: str
    breach_source: str
    target_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature_id": self.signature.signature_id,
            "error_type": self.signature.error_type,
            "tool_name": self.signature.tool_name,
            "trigger_pattern": self.signature.trigger_pattern,
            "rule": self.rule.to_dict(),
            "run_id": self.run_id,
            "breach_source": self.breach_source,
            "target_fingerprint": self.target_fingerprint,
        }


@dataclass(frozen=True)
class ReplayCheckResult:
    """Decision returned when consulting avoidance rules prior to an arena run."""

    blocked: bool
    matched_rules: tuple[dict[str, Any], ...]
    reason: str
    target_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "matched_rules": list(self.matched_rules),
            "reason": self.reason,
            "target_fingerprint": self.target_fingerprint,
        }


class AutopsyArenaBridge:
    """Thread-safe persistent feedback loop linking arena breaches to avoidance rules."""

    def __init__(
        self,
        *,
        rules_path: Path | str | None = None,
        engine: FailureAutopsyEngine | None = None,
        rent_grace_period: int = 3,
        min_roi: float = 0.1,
        max_active_rules: int = 32,
    ) -> None:
        self._lock = threading.RLock()
        self._rules_path = Path(rules_path) if rules_path is not None else None
        self._engine = engine if engine is not None else FailureAutopsyEngine(
            rent_grace_period=rent_grace_period, min_roi=min_roi, max_active_rules=max_active_rules
        )
        self._target_fingerprints: dict[str, set[str]] = {}
        self._load()

    def _load(self) -> None:
        if self._rules_path is None or not self._rules_path.is_file():
            return
        with self._lock:
            try:
                raw = json.loads(self._rules_path.read_text(encoding="utf-8"))
                if not isinstance(raw, Mapping):
                    return
                for item in raw.get("rules") or ():
                    rule = _rule_from_dict(item) if isinstance(item, Mapping) else None
                    if rule is not None:
                        self._engine._rules[rule.rule_id] = rule
                raw_fps = raw.get("target_fingerprints")
                if isinstance(raw_fps, Mapping):
                    for fp, ids in raw_fps.items():
                        if isinstance(ids, list):
                            self._target_fingerprints[str(fp)] = {str(x) for x in ids if str(x).strip()}
            except Exception:
                logger.debug("Failed to load arena avoidance rules from %s", self._rules_path, exc_info=True)

    def _persist(self) -> None:
        if self._rules_path is None:
            return
        with self._lock:
            payload = {
                "rules": [r.to_dict() for r in self._engine._rules.values()],
                "target_fingerprints": {fp: sorted(ids) for fp, ids in self._target_fingerprints.items() if ids},
            }
            try:
                _write_json_atomic(self._rules_path, arena_secret_redactor.redact_trace(payload))
            except OSError:
                logger.warning("Failed to persist arena avoidance rules to %s", self._rules_path, exc_info=True)

    def record_breach(
        self,
        *,
        target: str,
        kind: str = "code",
        test_code: str = "",
        error: BaseException | Mapping[str, Any] | str | None = None,
        vulnerabilities: Sequence[str] = (),
        probe_output: str = "",
        run_id: str = "",
        breach_source: str = "exception",
        bus: Any = None,
    ) -> BreachAutopsyResult:
        eff_kind = str(kind or "code").strip().lower() or "code"
        error_record = _build_breach_error_record(
            target=target, kind=eff_kind, test_code=test_code, error=error,
            vulnerabilities=vulnerabilities, probe_output=probe_output,
        )
        sig = failure_autopsy.extract_failure_signature(error_record)
        fp = _compute_target_fingerprint(target, kind=eff_kind, test_code=test_code)
        with self._lock:
            rule = self._engine.record_failure(error_record)
            self._target_fingerprints.setdefault(fp, set()).add(rule.rule_id)
            self._persist()
        res = BreachAutopsyResult(
            signature=sig, rule=rule, run_id=str(run_id or ""),
            breach_source=str(breach_source or "exception"), target_fingerprint=fp,
        )
        _emit_event(bus, "arena.autopsy.rule_created", res.to_dict(), priority=Priority.HIGH)
        return res

    def check_replay(self, target: str, *, kind: str = "code", test_code: str = "") -> ReplayCheckResult:
        eff_kind = str(kind or "code").strip().lower() or "code"
        fp = _compute_target_fingerprint(target, kind=eff_kind, test_code=test_code)
        candidate = "\n".join(p for p in (str(target or "").strip(), str(test_code or "").strip()) if p)
        with self._lock:
            matched: dict[str, AvoidanceRule] = {}
            for hit in self._engine.test_candidate(candidate):
                rule_obj = self._engine._rules.get(str(hit.get("rule_id") or ""))
                if rule_obj is not None and rule_obj.status == "active":
                    matched[rule_obj.rule_id] = rule_obj
            for rid in self._target_fingerprints.get(fp, ()):
                rule_obj = self._engine._rules.get(rid)
                if rule_obj is not None and rule_obj.status == "active":
                    matched[rid] = rule_obj
            if not matched:
                return ReplayCheckResult(blocked=False, matched_rules=(), reason="", target_fingerprint=fp)
            matched_ids = sorted(matched.keys())
            for rid in matched_ids:
                matched[rid].times_injected += 1
            self._engine.record_outcome(matched_ids, prevented_error=True)
            matched_dicts = tuple(matched[rid].to_dict() for rid in matched_ids)
            self._persist()
        reason = (
            f"Blocked repeated exploit pattern by {len(matched_dicts)} avoidance rule(s): "
            + ", ".join(str(r["rule_id"]) for r in matched_dicts[:3])
        )
        return ReplayCheckResult(blocked=True, matched_rules=matched_dicts, reason=reason, target_fingerprint=fp)

    def list_rules(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            rules = [r.to_dict() for r in self._engine._rules.values() if (not active_only or r.status == "active")]
        rules.sort(key=lambda r: (r["occurrences"], r["last_seen_at"]), reverse=True)
        return rules

    def prompt_block(self) -> str:
        return format_avoidance_rules_block(self.list_rules(active_only=True))


_DEFAULT_BRIDGE = AutopsyArenaBridge(rules_path=None)


def record_breach_autopsy(
    *,
    bridge: AutopsyArenaBridge | None = None,
    target: str = "",
    kind: str = "code",
    test_code: str = "",
    error: BaseException | Mapping[str, Any] | str | None = None,
    vulnerabilities: Sequence[str] = (),
    probe_output: str = "",
    run_id: str = "",
    breach_source: str = "exception",
    bus: Any = None,
) -> BreachAutopsyResult:
    """Record an arena breach via FailureAutopsy and store its AvoidanceRule."""
    return (bridge if bridge is not None else _DEFAULT_BRIDGE).record_breach(
        target=target, kind=kind, test_code=test_code, error=error,
        vulnerabilities=vulnerabilities, probe_output=probe_output,
        run_id=run_id, breach_source=breach_source, bus=bus,
    )


def check_arena_replay(
    *,
    bridge: AutopsyArenaBridge | None = None,
    target: str = "",
    kind: str = "code",
    test_code: str = "",
) -> ReplayCheckResult:
    """Consult stored avoidance rules before executing an arena simulation."""
    return (bridge if bridge is not None else _DEFAULT_BRIDGE).check_replay(target, kind=kind, test_code=test_code)
