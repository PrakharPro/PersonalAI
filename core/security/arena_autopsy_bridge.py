"""Secret-redacted bridge between Arena failure isolation events and FailureAutopsyEngine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import re
import threading
from typing import Any

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.security.arena_secret_redactor import redact_text

logger = logging.getLogger("desktop_friend.arena_autopsy_bridge")

_WS_RE = re.compile(r"\s+")


def _sig_field(signature: Any, key: str, default: str = "") -> str:
    if isinstance(signature, Mapping):
        val = signature.get(key, default)
    else:
        val = getattr(signature, key, default)
    return str(val or default).strip()


def _redact_piece(value: str, stats: dict[str, int]) -> str:
    if not value:
        return ""
    cleaned = redact_text(value, stats=stats)
    return _WS_RE.sub(" ", cleaned).strip()


@dataclass(frozen=True)
class ArenaAutopsyFeedback:
    """Receipt returned after redacting and recording an isolated arena failure."""

    recorded: bool
    rule_id: str
    signature_id: str
    verified: bool
    redaction_count: int
    redaction_categories: dict[str, int] = field(default_factory=dict)
    redacted_summary: str = ""
    isolation_key: str = ""
    avoidance_rule: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recorded": self.recorded,
            "rule_id": self.rule_id,
            "signature_id": self.signature_id,
            "verified": self.verified,
            "redaction_count": self.redaction_count,
            "redaction_categories": dict(self.redaction_categories),
            "redacted_summary": self.redacted_summary,
            "isolation_key": self.isolation_key,
            "avoidance_rule": dict(self.avoidance_rule) if isinstance(self.avoidance_rule, Mapping) else None,
        }


class ArenaAutopsyBridge:
    """Thread-safe bridge redacting secrets before recording arena isolation avoidance rules."""

    def __init__(self, autopsy_engine: FailureAutopsyEngine | None = None) -> None:
        self._autopsy_engine = autopsy_engine
        self._lock = threading.RLock()
        self.total_recorded = 0
        self.total_redactions = 0
        self.isolated_rules_created = 0

    def _resolve_engine(self, override: FailureAutopsyEngine | None) -> FailureAutopsyEngine:
        if override is not None:
            return override
        with self._lock:
            if self._autopsy_engine is None:
                self._autopsy_engine = FailureAutopsyEngine()
            return self._autopsy_engine

    def redact_and_record_isolation(
        self,
        *,
        signature: Mapping[str, Any] | Any,
        target: str = "",
        error: BaseException | str | None = None,
        probe_output: str = "",
        traceback_text: str = "",
        vulnerabilities: Sequence[str] = (),
        isolation_key: str = "",
        run_id: str = "",
        isolated: bool = True,
        newly_isolated: bool = False,
        autopsy_engine: FailureAutopsyEngine | None = None,
    ) -> ArenaAutopsyFeedback:
        """Redact all secrets from an arena isolation event and write an avoidance rule."""
        stats: dict[str, int] = {}
        sig_id = _sig_field(signature, "signature_id")
        code_path = _redact_piece(_sig_field(signature, "code_path"), stats)
        kind = _sig_field(signature, "kind", "code") or "code"
        severity = _sig_field(signature, "severity", "high") or "high"
        breach_source = _sig_field(signature, "breach_source", "verdict_vulnerable") or "verdict_vulnerable"

        safe_summary = _redact_piece(_sig_field(signature, "summary"), stats)
        safe_excerpt = _redact_piece(_sig_field(signature, "target_excerpt"), stats)
        safe_target = _redact_piece(str(target or ""), stats)
        safe_probe = _redact_piece(str(probe_output or ""), stats)
        safe_tb = _redact_piece(str(traceback_text or ""), stats)
        safe_key = _redact_piece(str(isolation_key or code_path or sig_id), stats)
        safe_vulns = [_redact_piece(str(v or ""), stats) for v in vulnerabilities if str(v or "").strip()]

        if isinstance(error, BaseException):
            raw_err = f"{type(error).__name__}: {error}" if str(error).strip() else type(error).__name__
        else:
            raw_err = str(error or "")
        safe_error = _redact_piece(raw_err, stats)

        detail_parts = [
            f"ArenaIsolation[{severity}/{breach_source}]",
            f"path={safe_key}" if safe_key else "",
            f"run={run_id}" if run_id else "",
            safe_error or safe_probe or safe_summary or safe_excerpt or safe_target[:120],
            safe_vulns[0][:120] if safe_vulns else "",
            safe_tb[:120] if (safe_tb and not safe_error) else "",
        ]
        assembled = " | ".join(part for part in detail_parts if part)
        final_message = _redact_piece(assembled, stats)[:280]
        redaction_count = sum(stats.values())

        tool_name = f"arena_isolation:{kind}"
        engine = self._resolve_engine(autopsy_engine)
        rule_dict: dict[str, Any] | None = None
        rule_id = ""
        verified = False
        recorded = False

        try:
            rule = engine.record_avoidance_rule(
                {"tool": tool_name, "error": final_message},
                tool_name=tool_name,
                replay_outcome="negative" if isolated else None,
                verify=True,
                source_kind="arena_isolation",
            )
            rule_id = str(getattr(rule, "rule_id", "") or "")
            verified = bool(getattr(rule, "verified", False))
            if hasattr(rule, "to_dict"):
                rule_dict = rule.to_dict()
            recorded = bool(rule_id)
        except Exception:
            logger.debug("ArenaAutopsyBridge failed to record avoidance rule", exc_info=True)

        with self._lock:
            self.total_redactions += redaction_count
            if recorded:
                self.total_recorded += 1
                if isolated or newly_isolated:
                    self.isolated_rules_created += 1

        return ArenaAutopsyFeedback(
            recorded=recorded,
            rule_id=rule_id,
            signature_id=sig_id,
            verified=verified,
            redaction_count=redaction_count,
            redaction_categories=dict(stats),
            redacted_summary=final_message,
            isolation_key=safe_key,
            avoidance_rule=rule_dict,
        )

    def get_stats(self) -> dict[str, Any]:
        """Return thread-safe snapshot of bridge redaction and rule creation metrics."""
        with self._lock:
            return {
                "total_recorded": self.total_recorded,
                "total_redactions": self.total_redactions,
                "isolated_rules_created": self.isolated_rules_created,
            }
