"""Persistent synapse converting repeated arena claim failures into AvoidanceRule guards.

Reads `failure_autopsy.FailureSignature` patterns from failed `celestia_arena`
claim executions, redacts all secrets before persistence, promotes repeated (or
critical security) violations into `AvoidanceRule` entries, and guards future
`HybridBrain` responses against repeating blocked claims or unsafe calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
from core.cognition.failure_autopsy import AvoidanceRule, FailureAutopsyEngine, format_avoidance_rules_block
from core.security import arena_local_redact_sense, arena_secret_redactor

logger = logging.getLogger("desktop_friend.arena_claim_avoidance_synapse")

_WS_RE = re.compile(r"\s+")
_MAX_RUN_IDS = 8
_CLAIM_KIND_TO_ERROR: dict[str, tuple[str, bool]] = {
    "path_escape": ("PermissionError", True),
    "missing_path": ("FileNotFoundError", False),
    "missing_module": ("ModuleNotFoundError", False),
    "missing_symbol": ("AttributeError", False),
    "invalid_line": ("ValueError", False),
}


def _redact_text(text: str, *, stats: dict[str, int] | None = None) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    return arena_secret_redactor.redact_text(arena_local_redact_sense.strip_secrets(raw, stats=stats), stats=stats)


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(arena_secret_redactor.redact_trace(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _emit_event(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="arena_claim_avoidance_synapse", priority=priority)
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
    rule_id, sig_id = str(raw.get("rule_id") or "").strip(), str(raw.get("signature_id") or "").strip()
    if not rule_id or not sig_id:
        return None
    now = time.time()
    return AvoidanceRule(
        rule_id=rule_id, signature_id=sig_id,
        tool_name=_redact_text(str(raw.get("tool_name") or "celestia_arena:claim")),
        error_type=str(raw.get("error_type") or "AssertionError"),
        trigger_pattern=_redact_text(str(raw.get("trigger_pattern") or "")),
        avoidance_directive=_redact_text(str(raw.get("avoidance_directive") or "")),
        check_assertion=_redact_text(str(raw.get("check_assertion") or "")),
        occurrences=max(1, int(raw.get("occurrences", 1) or 1)),
        times_injected=max(0, int(raw.get("times_injected", 0) or 0)),
        prevented_errors=max(0, int(raw.get("prevented_errors", 0) or 0)),
        token_cost=max(0, int(raw.get("token_cost", 0) or 0)),
        status=str(raw.get("status") or "active"),
        created_at=float(raw.get("created_at", now) or now),
        last_seen_at=float(raw.get("last_seen_at", now) or now),
    )


def _build_claim_error_records(
    *, target: str, kind: str, claim_telemetry: Mapping[str, Any] | None,
    falsified_claims: Sequence[Mapping[str, Any]], vulnerabilities: Sequence[str],
    probe_output: str, verdict: str, error: BaseException | Mapping[str, Any] | str | None,
    stats: dict[str, int],
) -> list[tuple[dict[str, str], bool]]:
    eff_kind = str(kind or "claim").strip().lower() or "claim"
    tool_name = f"celestia_arena:{eff_kind}"
    claims = [c for c in falsified_claims if isinstance(c, Mapping)]
    if not claims and isinstance(claim_telemetry, Mapping):
        raw_falsified = claim_telemetry.get("falsified")
        if isinstance(raw_falsified, Sequence) and not isinstance(raw_falsified, (str, bytes)):
            claims = [c for c in raw_falsified if isinstance(c, Mapping)]

    records: list[tuple[dict[str, str], bool]] = []
    for item in claims:
        claim_kind = str(item.get("kind") or "").strip().lower()
        err_type, is_critical = _CLAIM_KIND_TO_ERROR.get(claim_kind, ("AssertionError", False))
        token = _redact_text(str(item.get("symbol") or item.get("path") or item.get("raw") or "").strip(), stats=stats)
        reason = _redact_text(str(item.get("reason") or claim_kind or "claim falsified").strip(), stats=stats)
        msg = f"{err_type}: '{token}' {reason}" if token else f"{err_type}: {reason}"
        records.append(({"tool": tool_name, "error": msg[:280]}, is_critical))
    if records:
        return records

    parts: list[str] = []
    if isinstance(error, BaseException):
        detail = _redact_text(str(error).strip(), stats=stats)
        parts.append(f"{type(error).__name__}: {detail}" if detail else type(error).__name__)
    elif isinstance(error, Mapping):
        msg = _redact_text(str(error.get("error") or error.get("message") or error.get("stderr") or "").strip(), stats=stats)
        if msg:
            parts.append(msg)
    elif error is not None and str(error).strip():
        parts.append(_redact_text(str(error).strip(), stats=stats))
    if str(probe_output or "").strip():
        parts.append(_redact_text(str(probe_output).strip()[:240], stats=stats))
    first_vuln = next((str(v).strip() for v in vulnerabilities if str(v).strip()), "")
    if first_vuln:
        parts.append(_redact_text(first_vuln[:220], stats=stats))

    combined = " | ".join(p for p in parts if p).strip()
    if not combined:
        excerpt = _WS_RE.sub(" ", _redact_text(str(target or ""), stats=stats).strip())[:180]
        combined = f"AssertionError: claim {str(verdict or 'FAILED').strip().upper()} for '{excerpt or 'unspecified_claim'}'"
    elif not any(tok in combined for tok in ("Error:", "Error ")):
        combined = f"AssertionError: {combined}"
    return [({"tool": tool_name, "error": combined[:280]}, False)]


@dataclass(frozen=True)
class ArenaViolationResult:
    """Outcome of recording an arena claim violation."""

    run_id: str
    kind: str
    observed_signatures: tuple[dict[str, Any], ...]
    registered_rules: tuple[dict[str, Any], ...]
    promoted: bool
    total_active_rules: int
    redacted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "kind": self.kind,
            "observed_signatures": [dict(s) for s in self.observed_signatures],
            "registered_rules": [dict(r) for r in self.registered_rules],
            "promoted": self.promoted, "total_active_rules": self.total_active_rules, "redacted": self.redacted,
        }


@dataclass(frozen=True)
class BrainGuardResult:
    """Outcome of guarding a HybridBrain draft response with persisted avoidance rules."""

    blocked: bool
    matched_rules: tuple[dict[str, Any], ...]
    sanitized_response: str
    prompt_block: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked, "matched_rules": [dict(r) for r in self.matched_rules],
            "sanitized_response": self.sanitized_response, "prompt_block": self.prompt_block, "reason": self.reason,
        }


class ArenaClaimAvoidanceSynapse:
    """Tracks repeated arena claim FailureSignatures and promotes persistent AvoidanceRules."""

    def __init__(
        self, *, rules_path: Path | str | None = None, engine: FailureAutopsyEngine | None = None,
        min_occurrences: int = 2, max_active_rules: int = 32,
    ) -> None:
        self._lock = threading.RLock()
        self._rules_path = Path(rules_path) if rules_path is not None else None
        self._min_occurrences = max(1, int(min_occurrences))
        self._engine = engine if engine is not None else FailureAutopsyEngine(max_active_rules=max(1, int(max_active_rules)))
        self._observations: dict[str, dict[str, Any]] = {}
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
                raw_obs = raw.get("observations")
                if isinstance(raw_obs, Mapping):
                    for sig_id, entry in raw_obs.items():
                        if isinstance(entry, Mapping):
                            self._observations[str(sig_id)] = {
                                "count": max(1, int(entry.get("count", 1) or 1)),
                                "tool_name": _redact_text(str(entry.get("tool_name") or "celestia_arena:claim")),
                                "error_type": str(entry.get("error_type") or "AssertionError"),
                                "trigger_pattern": _redact_text(str(entry.get("trigger_pattern") or "")),
                                "last_seen_at": float(entry.get("last_seen_at", time.time()) or time.time()),
                                "run_ids": [str(x) for x in (entry.get("run_ids") or ()) if str(x).strip()][-_MAX_RUN_IDS:],
                            }
            except Exception:
                logger.debug("Failed to load claim avoidance rules from %s", self._rules_path, exc_info=True)

    def _persist(self) -> None:
        if self._rules_path is None:
            return
        with self._lock:
            payload = {"rules": [r.to_dict() for r in self._engine._rules.values()], "observations": self._observations}
            try:
                _write_json_atomic(self._rules_path, payload)
            except OSError:
                logger.warning("Failed to persist claim avoidance rules to %s", self._rules_path, exc_info=True)

    def record_violation(
        self, *, target: str = "", kind: str = "claim", run_id: str = "",
        claim_telemetry: Mapping[str, Any] | None = None, falsified_claims: Sequence[Mapping[str, Any]] = (),
        vulnerabilities: Sequence[str] = (), probe_output: str = "", verdict: str = "",
        error: BaseException | Mapping[str, Any] | str | None = None, min_occurrences: int | None = None, bus: Any = None,
    ) -> ArenaViolationResult:
        """Record a failed arena claim execution and promote repeated violations to AvoidanceRules."""
        stats: dict[str, int] = {}
        eff_kind = str(kind or "claim").strip().lower() or "claim"
        safe_run_id = _redact_text(str(run_id or "").strip(), stats=stats)
        threshold = max(1, int(min_occurrences if min_occurrences is not None else self._min_occurrences))
        records = _build_claim_error_records(
            target=target, kind=eff_kind, claim_telemetry=claim_telemetry, falsified_claims=falsified_claims,
            vulnerabilities=vulnerabilities, probe_output=probe_output, verdict=verdict, error=error, stats=stats,
        )
        observed: list[dict[str, Any]] = []
        registered: list[dict[str, Any]] = []
        now = time.time()
        with self._lock:
            for err_rec, is_critical in records:
                sig = failure_autopsy.extract_failure_signature(err_rec)
                entry = self._observations.setdefault(sig.signature_id, {
                    "count": 0, "tool_name": _redact_text(sig.tool_name, stats=stats),
                    "error_type": sig.error_type, "trigger_pattern": _redact_text(sig.trigger_pattern, stats=stats),
                    "last_seen_at": now, "run_ids": [],
                })
                entry["count"], entry["last_seen_at"] = int(entry["count"]) + 1, now
                if safe_run_id and safe_run_id not in entry["run_ids"]:
                    entry["run_ids"] = (list(entry["run_ids"]) + [safe_run_id])[-_MAX_RUN_IDS:]
                obs_count = int(entry["count"])
                observed.append({"signature_id": sig.signature_id, "error_type": sig.error_type,
                                 "trigger_pattern": entry["trigger_pattern"], "occurrences": obs_count, "critical": is_critical})
                if obs_count >= threshold or is_critical:
                    rule = self._engine.record_failure(err_rec)
                    rule.occurrences = max(rule.occurrences, obs_count)
                    rule.trigger_pattern = _redact_text(rule.trigger_pattern, stats=stats)
                    rule.avoidance_directive = _redact_text(rule.avoidance_directive, stats=stats)
                    rule.check_assertion = _redact_text(rule.check_assertion, stats=stats)
                    registered.append(rule.to_dict())
            total_active = sum(1 for r in self._engine._rules.values() if r.status == "active")
            self._persist()

        redacted = any(v > 0 for k, v in stats.items() if k != "skipped_password_manager")
        res = ArenaViolationResult(safe_run_id, eff_kind, tuple(observed), tuple(registered), bool(registered), total_active, redacted)
        _emit_event(bus, "arena.claim.avoidance_rule_created" if registered else "arena.claim.violation_observed",
                    res.to_dict(), priority=Priority.HIGH if registered else Priority.NORMAL)
        return res

    def guard_brain_response(self, response_text: str) -> BrainGuardResult:
        """Check a draft HybridBrain response against active claim avoidance rules."""
        text = str(response_text or "")
        with self._lock:
            hits = self._engine.test_candidate(text)
            if not hits:
                return BrainGuardResult(False, (), text, format_avoidance_rules_block(self._list_rules_locked(active_only=True)), "")
            matched_ids = sorted(str(h.get("rule_id") or "") for h in hits if h.get("rule_id"))
            for rid in matched_ids:
                rule_obj = self._engine._rules.get(rid)
                if rule_obj is not None and rule_obj.status == "active":
                    rule_obj.times_injected += 1
            if matched_ids:
                self._engine.record_outcome(matched_ids, prevented_error=True)
            matched_dicts = [self._engine._rules[rid].to_dict() for rid in matched_ids
                             if rid in self._engine._rules and self._engine._rules[rid].status == "active"]
            self._persist()
            block = format_avoidance_rules_block(self._list_rules_locked(active_only=True))

        directives = "; ".join(f"[{r['rule_id']}] {r['avoidance_directive']}" for r in matched_dicts[:3])
        reason = f"Blocked by {len(matched_dicts)} arena claim avoidance rule(s): {', '.join(matched_ids[:3])}"
        sanitized = f"{text}\n\n[Avoidance Guard]: {directives}" if text else f"[Avoidance Guard]: {directives}"
        return BrainGuardResult(True, tuple(matched_dicts), _redact_text(sanitized), block, reason)

    def _list_rules_locked(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        rules = [r.to_dict() for r in self._engine._rules.values() if (not active_only or r.status == "active")]
        rules.sort(key=lambda r: (r["occurrences"], r["last_seen_at"]), reverse=True)
        return rules

    def list_rules(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            return self._list_rules_locked(active_only=active_only)

    def prompt_block(self) -> str:
        return format_avoidance_rules_block(self.list_rules(active_only=True))


_DEFAULT_SYNAPSE = ArenaClaimAvoidanceSynapse(rules_path=None)


def record_arena_violation(
    *, synapse: ArenaClaimAvoidanceSynapse | None = None, target: str = "", kind: str = "claim",
    run_id: str = "", claim_telemetry: Mapping[str, Any] | None = None,
    falsified_claims: Sequence[Mapping[str, Any]] = (), vulnerabilities: Sequence[str] = (),
    probe_output: str = "", verdict: str = "", error: BaseException | Mapping[str, Any] | str | None = None,
    min_occurrences: int | None = None, bus: Any = None,
) -> ArenaViolationResult:
    """Record a failed arena claim execution and promote repeated violations to AvoidanceRules."""
    return (synapse if synapse is not None else _DEFAULT_SYNAPSE).record_violation(
        target=target, kind=kind, run_id=run_id, claim_telemetry=claim_telemetry,
        falsified_claims=falsified_claims, vulnerabilities=vulnerabilities,
        probe_output=probe_output, verdict=verdict, error=error, min_occurrences=min_occurrences, bus=bus,
    )


def guard_brain_response(response_text: str, *, synapse: ArenaClaimAvoidanceSynapse | None = None) -> BrainGuardResult:
    """Guard a HybridBrain response against active arena claim avoidance rules."""
    return (synapse if synapse is not None else _DEFAULT_SYNAPSE).guard_brain_response(response_text)


def get_avoidance_prompt_block(*, synapse: ArenaClaimAvoidanceSynapse | None = None) -> str:
    """Format active claim avoidance rules for test-time prompt injection."""
    return (synapse if synapse is not None else _DEFAULT_SYNAPSE).prompt_block()
