from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOOL_EVOLUTION_FLAG_ENV = "KIRI_TOOL_EVOLUTION_ENABLED"
TOOL_EVOLUTION_APPLY_ENV = "KIRI_TOOL_EVOLUTION_APPLY"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_bool_env(environ: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in _TRUTHY


@dataclass
class MigrationGateConfig:
    """Opt-in gate configuration for tool evolution migrations."""

    enabled: bool = False
    apply_changes: bool = False
    state_path: Path | None = None
    audit_log_path: Path | None = None
    caller: str = "brain"

    @classmethod
    def from_env(
        cls,
        *,
        enabled_override: bool | None = None,
        apply_override: bool | None = None,
        state_path: Path | str | None = None,
        audit_log_path: Path | str | None = None,
        caller: str = "brain",
        environ: Mapping[str, str] | None = None,
    ) -> MigrationGateConfig:
        env = os.environ if environ is None else environ
        enabled = (
            bool(enabled_override)
            if enabled_override is not None
            else _parse_bool_env(env, TOOL_EVOLUTION_FLAG_ENV, default=False)
        )
        apply_changes = (
            bool(apply_override)
            if apply_override is not None
            else _parse_bool_env(env, TOOL_EVOLUTION_APPLY_ENV, default=False)
        )
        return cls(
            enabled=enabled,
            apply_changes=apply_changes,
            state_path=Path(state_path) if state_path is not None else None,
            audit_log_path=Path(audit_log_path) if audit_log_path is not None else None,
            caller=str(caller or "brain").strip() or "brain",
        )


@dataclass
class MigrationAuditEntry:
    """Structured audit record emitted for every gated migration check."""

    timestamp: str
    caller: str
    decision: str
    dry_run: bool
    reason: str
    scanned_skills: int = 0
    migrated_skills: tuple[str, ...] = ()
    pending_count: int = 0
    applied_rules: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    state_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "caller": self.caller,
            "decision": self.decision,
            "dry_run": bool(self.dry_run),
            "reason": self.reason,
            "scanned_skills": int(self.scanned_skills),
            "migrated_skills": list(self.migrated_skills),
            "pending_count": int(self.pending_count),
            "applied_rules": list(self.applied_rules),
            "errors": list(self.errors),
            "state_path": self.state_path,
        }


class MigrationGate:
    """Evaluates opt-in consent and records structured audit entries."""

    def __init__(self, config: MigrationGateConfig | None = None) -> None:
        self.config: MigrationGateConfig = config or MigrationGateConfig()
        self._audit_trail: list[MigrationAuditEntry] = []

    def is_enabled(self) -> bool:
        return bool(self.config.enabled)

    def evaluate(self, *, explicit_dry_run: bool | None = None) -> tuple[bool, bool, str]:
        """Return (allowed, effective_dry_run, reason) for the current gate config."""
        if not self.config.enabled:
            return (
                False,
                True,
                f"Disabled by opt-in gate ({TOOL_EVOLUTION_FLAG_ENV}=0)",
            )
        if explicit_dry_run is True or (explicit_dry_run is None and not self.config.apply_changes):
            return (
                True,
                True,
                f"Opt-in enabled in dry-run mode (set {TOOL_EVOLUTION_APPLY_ENV}=1 or pass --apply to persist)",
            )
        return (True, False, "Opt-in enabled with explicit apply consent")

    def record_audit(
        self,
        *,
        decision: str,
        dry_run: bool,
        reason: str,
        report: Mapping[str, Any] | None = None,
    ) -> MigrationAuditEntry:
        """Append an audit entry, optionally persist JSONL, and emit a full log line."""
        rep = report if isinstance(report, Mapping) else {}
        migrated = tuple(str(s) for s in (rep.get("migrated_skills") or ()) if str(s).strip())
        pending = list(rep.get("pending_migrations") or ())
        rules = tuple(str(r) for r in (rep.get("applied_rules") or ()) if str(r).strip())
        errors = tuple(str(e) for e in (rep.get("errors") or ()) if str(e).strip())
        entry = MigrationAuditEntry(
            timestamp=_utc_now_iso(),
            caller=self.config.caller,
            decision=str(decision),
            dry_run=bool(dry_run),
            reason=str(reason),
            scanned_skills=int(rep.get("scanned_skills") or 0),
            migrated_skills=migrated,
            pending_count=len(pending),
            applied_rules=rules,
            errors=errors,
            state_path=str(self.config.state_path) if self.config.state_path is not None else "",
        )
        self._audit_trail.append(entry)
        if self.config.audit_log_path is not None:
            self.config.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config.audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        log_fn = logger.warning if entry.decision == "error" else logger.info
        log_fn(
            "Tool evolution audit | caller=%s decision=%s dry_run=%s scanned=%d migrated=%d pending=%d rules=%s reason=%s",
            entry.caller,
            entry.decision,
            entry.dry_run,
            entry.scanned_skills,
            len(entry.migrated_skills),
            entry.pending_count,
            ",".join(entry.applied_rules) if entry.applied_rules else "none",
            entry.reason,
        )
        return entry

    def list_audit_entries(self) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in self._audit_trail]
