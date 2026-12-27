from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
from typing import Any

from core.tools.evolution.migration_gate import (
    MigrationGate,
    MigrationGateConfig,
)
from core.tools.skill_evolution import (
    SkillEvolutionRegistry,
    ToolMigrationRule,
)


class ToolEvolutionRegistry:
    """Lean sub-module owning gated tool evolution state and audit reporting."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        gate: MigrationGate | None = None,
        rules: Sequence[ToolMigrationRule] = (),
    ) -> None:
        self._state_path: Path | None = Path(state_path) if state_path is not None else None
        self._gate: MigrationGate = gate or MigrationGate(
            MigrationGateConfig.from_env(state_path=self._state_path)
        )
        self._inner: SkillEvolutionRegistry = SkillEvolutionRegistry(
            state_path=self._state_path,
            rules=rules,
        )

    def register_migration(self, rule: ToolMigrationRule) -> None:
        self._inner.register_migration(rule)

    def list_migrations(self) -> list[dict[str, Any]]:
        return self._inner.list_migrations()

    def status(self) -> dict[str, Any]:
        migrations = self._inner.list_migrations()
        versions = self._inner.list_versions()
        history = self._inner.list_history()
        return {
            "enabled": self._gate.is_enabled(),
            "apply_changes": bool(self._gate.config.apply_changes),
            "state_path": str(self._state_path) if self._state_path is not None else "",
            "rule_count": len(migrations),
            "version_count": len(versions),
            "history_count": len(history),
            "migrations": migrations,
            "versions": versions,
            "audit_trail": self._gate.list_audit_entries(),
        }

    def run_gated_migration(
        self,
        *,
        registry: Any = None,
        skill_manager: Any = None,
        gate: MigrationGate | None = None,
        dry_run: bool | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Run caller migration only when permitted by the opt-in gate, with audit trail."""
        active_gate = gate or self._gate
        allowed, eff_dry_run, reason = active_gate.evaluate(explicit_dry_run=dry_run)
        if not allowed:
            entry = active_gate.record_audit(
                decision="skipped_disabled",
                dry_run=True,
                reason=reason,
                report=None,
            )
            return {
                "ok": True,
                "gated": True,
                "executed": False,
                "decision": "skipped_disabled",
                "dry_run": True,
                "reason": reason,
                "report": None,
                "audit": entry.to_dict(),
            }

        report = self._inner.migrate_callers(
            registry=registry,
            skill_manager=skill_manager,
            state_path=self._state_path,
            persist=(persist and not eff_dry_run),
            dry_run=eff_dry_run,
        )
        report_dict = report.to_dict()
        decision = "error" if not report.ok else ("dry_run" if eff_dry_run else "applied")
        entry = active_gate.record_audit(
            decision=decision,
            dry_run=eff_dry_run,
            reason=reason,
            report=report_dict,
        )
        return {
            "ok": bool(report.ok),
            "gated": False,
            "executed": True,
            "decision": decision,
            "dry_run": eff_dry_run,
            "reason": reason,
            "report": report_dict,
            "audit": entry.to_dict(),
        }


_DEFAULT_TOOL_EVOLUTION_REGISTRY: ToolEvolutionRegistry | None = None


def get_tool_evolution_registry(
    state_path: Path | str | None = None,
    *,
    gate: MigrationGate | None = None,
) -> ToolEvolutionRegistry:
    global _DEFAULT_TOOL_EVOLUTION_REGISTRY
    if _DEFAULT_TOOL_EVOLUTION_REGISTRY is None or state_path is not None or gate is not None:
        _DEFAULT_TOOL_EVOLUTION_REGISTRY = ToolEvolutionRegistry(state_path=state_path, gate=gate)
    return _DEFAULT_TOOL_EVOLUTION_REGISTRY


def run_brain_tool_evolution_hook(
    *,
    enabled: bool | None = None,
    apply_changes: bool | None = None,
    registry: Any = None,
    skill_manager: Any = None,
    state_path: Path | str | None = None,
    evolution_registry: ToolEvolutionRegistry | None = None,
) -> dict[str, Any] | None:
    """Opt-in runtime hook invoked from HybridBrain.respond_with_tools."""
    cfg = MigrationGateConfig.from_env(
        enabled_override=enabled,
        apply_override=apply_changes,
        state_path=state_path,
        caller="brain",
    )
    if not cfg.enabled:
        return None
    gate = MigrationGate(cfg)
    evo = (
        evolution_registry
        if evolution_registry is not None
        else get_tool_evolution_registry(state_path=state_path, gate=gate)
    )
    return evo.run_gated_migration(
        registry=registry,
        skill_manager=skill_manager,
        gate=gate,
    )


def run_evolution_cli(argv: Sequence[str] | None = None) -> int:
    """CLI surface for inspecting tool evolution status and running gated migrations."""
    parser = argparse.ArgumentParser(
        prog="python -m core.tools.evolution.registry",
        description="Inspect tool evolution registry status or run opt-in gated migrations.",
    )
    parser.add_argument("--status", action="store_true", help="Show registry and gate status.")
    parser.add_argument("--dry-run", action="store_true", help="Run gated migration in dry-run mode.")
    parser.add_argument("--apply", action="store_true", help="Apply pending migrations with explicit consent.")
    parser.add_argument("--state-path", default=None, help="Path to evolution state JSON file.")
    parser.add_argument("--audit-log", default=None, help="Path to JSONL audit log file.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.dry_run and args.apply:
        print("Error: --dry-run and --apply are mutually exclusive.", file=sys.stderr)
        return 2

    run_migration = bool(args.dry_run or args.apply)
    enabled_override: bool | None = True if run_migration else None
    apply_override: bool | None = True if args.apply else (False if args.dry_run else None)
    cfg = MigrationGateConfig.from_env(
        enabled_override=enabled_override,
        apply_override=apply_override,
        state_path=args.state_path,
        audit_log_path=args.audit_log,
        caller="cli",
    )
    gate = MigrationGate(cfg)
    evo = ToolEvolutionRegistry(state_path=args.state_path, gate=gate)

    if run_migration:
        payload = evo.run_gated_migration(gate=gate, dry_run=bool(args.dry_run))
        if args.status:
            payload["status"] = evo.status()
        ok = bool(payload.get("ok", False))
    else:
        payload = evo.status()
        ok = True

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif run_migration:
        report = payload.get("report") or {}
        print(
            f"Tool evolution {payload.get('decision')}: "
            f"scanned={int(report.get('scanned_skills') or 0)} "
            f"migrated={len(report.get('migrated_skills') or ())} "
            f"pending={len(report.get('pending_migrations') or ())}"
        )
        if args.status:
            st = payload.get("status") or {}
            print(
                f"Tool evolution status: enabled={st.get('enabled')} "
                f"rules={st.get('rule_count')} versions={st.get('version_count')}"
            )
    else:
        print(
            f"Tool evolution status: enabled={payload.get('enabled')} "
            f"apply_changes={payload.get('apply_changes')} "
            f"rules={payload.get('rule_count')} versions={payload.get('version_count')} "
            f"history={payload.get('history_count')}"
        )
    return 0 if ok else 1


def register_tool_evolution_tools(registry: Any) -> None:
    """Register the live user-facing tool_evolution_migrate tool on a ToolRegistry."""
    from core.tools.registry import ToolContext, ToolResult, ToolSpec, ToolTier

    async def _handle_tool_evolution_migrate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        state_path = str(args.get("state_path") or "").strip() or None
        if action == "status":
            st = get_tool_evolution_registry(state_path=state_path).status()
            return ToolResult(ok=True, output=json.dumps({"ok": True, "status": st}, ensure_ascii=False, indent=2), summary="Tool evolution status")
        if action in ("dry_run", "apply"):
            res = run_brain_tool_evolution_hook(
                enabled=True,
                apply_changes=(action == "apply"),
                registry=registry,
                skill_manager=getattr(ctx, "skill_manager", None),
                state_path=state_path,
            ) or {"ok": False, "decision": "skipped_disabled"}
            return ToolResult(ok=bool(res.get("ok", False)), output=json.dumps(res, ensure_ascii=False, indent=2), summary=f"Tool evolution {res.get('decision')}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid action: {action!r}"}), summary="Invalid tool_evolution_migrate action")

    registry.register(
        ToolSpec(
            name="tool_evolution_migrate",
            description="Inspect tool evolution migration status or run an opt-in gated migration (dry_run or apply) with audit trail.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "dry_run", "apply"]},
                    "state_path": {"type": ["string", "null"], "description": "Optional path to evolution state JSON."},
                },
                "required": [],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_tool_evolution_migrate,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    from core.tools.evolution.executable_compiler import register_executable_compiler_tool

    register_executable_compiler_tool(registry)


if __name__ == "__main__":
    raise SystemExit(run_evolution_cli())
