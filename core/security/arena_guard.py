from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
import json
from typing import Any, Final

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

SOVEREIGN_ALLOWED_TOOLS: Final[frozenset[str]] = frozenset({
    "heavenly_tribunal", "sovereign_audit", "shade_invoke", "sovereign_decree",
    "shade_meeting", "shade_consult", "shade_handoff", "celestia_blackboard",
    "sovereign_audience", "self_inspect", "celestia_reason", "council_deliberate",
    "deep_research", "web_search", "web_fetch", "fs_read", "fs_list", "fs_search",
    "code_search", "code_symbols", "git_inspect", "memory_search", "knowledge_search",
    "foresight_predict", "ouroboros_status", "immune_status", "sentinel_history",
    "governor_status", "routing_analytics", "economy_ledger", "judge_token_bypass",
    "issue_token_advisory", "parliament_ledger", "political_calculus",
    "throne_stamp_bill", "adjudicate_throne_complaint", "throne_counter_maneuver",
})

POLITICAL_ESCALATION_TOOLS: Final[frozenset[str]] = frozenset({
    "political_calculus", "parliament_ledger", "economy_ledger",
    "propose_parliament_bill", "propose_crown_charter", "override_throne_veto",
    "file_throne_complaint", "shade_meeting", "shade_consult", "request_token_bypass",
})

GRAND_ARCHITECT_TOOLS: Final[frozenset[str]] = frozenset({
    "fs_read", "fs_list", "fs_grep", "code_search", "code_outline", "code_refs",
    "self_inspect", "rsi_backlog", "rsi_inspect", "rsi_list_runs",
    "knowledge_query", "user_twin_status", "celestia_blackboard",
})

_PINNED_CALLER_FIELDS: dict[str, tuple[tuple[str, Any], ...]] = {
    "shade_meeting": (("caller_id", None), ("supervised", False)),
    "shade_consult": (("caller_id", None),),
    "shade_handoff": (("caller_id", None),),
    "celestia_blackboard": (("author_id", None),),
    "request_token_bypass": (("requester_shade_id", None),),
    "propose_parliament_bill": (("sponsor_id", None),),
    "propose_crown_charter": (("sponsor_id", None),),
    "vote_parliament_bill": (("voter_shade_id", None),),
    "file_throne_complaint": (("complainant_id", None),),
    "override_throne_veto": (("caller_id", None),),
}


@dataclass(frozen=True)
class ArenaAccessDecision:
    """Result of an arena / shade access-control validation."""

    allowed: bool
    code: str = "OK"
    reason: str = ""
    denied: bool = False
    blocked_exile: bool = False
    revoked_authority: str = ""
    authority_holder: str = ""
    summary: str = ""
    audit_required: bool = True


def _shades_policy() -> Any:
    from core import shades as _shades
    return _shades


def _default_holder_label(holder: str | None) -> str:
    clean = str(holder or "").strip()
    return "The Heavenly Principles" if (not clean or clean == "heavenly_principles") else clean


def _deny(
    code: str,
    reason: str,
    *,
    denied: bool = True,
    blocked_exile: bool = False,
    revoked_authority: str = "",
    authority_holder: str = "",
    summary: str = "",
    audit_required: bool = True,
) -> ArenaAccessDecision:
    return ArenaAccessDecision(
        allowed=False,
        code=code,
        reason=reason,
        denied=denied,
        blocked_exile=blocked_exile,
        revoked_authority=revoked_authority,
        authority_holder=authority_holder,
        summary=summary,
        audit_required=audit_required,
    )


def resolve_execution_lane_limits(
    execution_source: str,
    max_steps: int | None,
    max_calls: int | None,
) -> tuple[int | None, int | None, str | None]:
    """Return (max_steps, max_calls, effort_override) ceilings for a Shade execution lane."""
    src_low = str(execution_source or "interactive").strip().lower()
    if src_low == "grand_architect":
        return (
            min(max_steps, 4) if max_steps is not None else 4,
            min(max_calls, 6) if max_calls is not None else 6,
            "medium",
        )
    if src_low == "political_escalation":
        return (
            min(max_steps, 2) if max_steps is not None else 2,
            min(max_calls, 2) if max_calls is not None else 2,
            "low",
        )
    return (max_steps, max_calls, None)


def validate_arena_access(
    *,
    action: str,
    target_shade: Mapping[str, Any] | None = None,
    caller_shade: Mapping[str, Any] | None = None,
    caller_id: str | None = None,
    target_id: str | None = None,
    allow_exiled_dialogue: bool = False,
    coordination_depth: int = 0,
    max_coordination_depth: int = 2,
    tool_name: str | None = None,
    execution_source: str = "interactive",
    allowed_tools: Collection[str] | None = None,
    tool_authorities: Sequence[str] = (),
    grand_architect_tools: Collection[str] | None = None,
    political_escalation_tools: Collection[str] | None = None,
    holder_label_fn: Callable[[str | None], str] | None = None,
) -> ArenaAccessDecision:
    """Validate Shade/arena access, coordination depth, exile status, and tool lane scoping."""
    act = str(action or "").strip().lower()
    label_fn = holder_label_fn or _default_holder_label

    if act == "invoke":
        if coordination_depth > max_coordination_depth:
            return _deny(
                "COORDINATION_DEPTH_EXCEEDED",
                f"COORDINATION_DEPTH_EXCEEDED: Maximum coordination depth ({max_coordination_depth}) reached.",
            )
        if target_shade is not None and target_shade.get("status") == "exiled" and not allow_exiled_dialogue:
            name = str(target_shade.get("name") or target_id or "Shade")
            return _deny(
                "EXILED_TARGET_DENIED",
                f"{name} remains cast out in Exile. All authorities are sealed. "
                "Issue a Redemption Trial or Sovereign Pardon before ordering execution.",
                blocked_exile=True,
            )
        return ArenaAccessDecision(allowed=True)

    if act in ("consult", "handoff"):
        if caller_id and target_id and caller_id == target_id:
            msg = "A Shade cannot consult itself." if act == "consult" else "A Shade cannot hand off a task to itself."
            return _deny("SELF_TARGET_DENIED", msg, denied=False)
        if coordination_depth >= max_coordination_depth:
            return _deny(
                "COORDINATION_DEPTH_EXCEEDED",
                f"COORDINATION_DEPTH_EXCEEDED: Maximum peer coordination depth ({max_coordination_depth}) reached.",
            )
        if caller_shade is not None and caller_shade.get("status") == "exiled":
            verb = "consult peers" if act == "consult" else "hand off tasks"
            c_name = str(caller_shade.get("name") or caller_id or "Shade")
            return _deny(
                "EXILED_CALLER_DENIED",
                f"EXILED_CALLER_DENIED: {c_name} is exiled and cannot {verb}.",
                blocked_exile=True,
            )
        if target_shade is not None and target_shade.get("status") == "exiled":
            t_name = str(target_shade.get("name") or target_id or "Shade")
            return _deny("EXILED_TARGET_DENIED", f"EXILED_TARGET_DENIED: {t_name} is exiled.", blocked_exile=True)
        return ArenaAccessDecision(allowed=True)

    if act == "tool_execute":
        clean = str(tool_name or "").strip()
        src_low = str(execution_source or "interactive").strip().lower()
        ga_tools = GRAND_ARCHITECT_TOOLS if grand_architect_tools is None else grand_architect_tools
        pol_tools = POLITICAL_ESCALATION_TOOLS if political_escalation_tools is None else political_escalation_tools
        if src_low == "grand_architect" and clean not in ga_tools:
            return _deny(
                "GRAND_ARCHITECT_SCOPE_DENIED",
                f"GRAND_ARCHITECT_SCOPE_DENIED: Tool '{clean}' is not permitted in the read-only grand_architect lane "
                f"(allowed: {', '.join(sorted(ga_tools))}).",
                summary="grand architect scope denied",
                audit_required=False,
            )
        if src_low == "political_escalation" and clean not in pol_tools:
            return _deny(
                "POLITICAL_LANE_SCOPE_DENIED",
                f"POLITICAL_LANE_SCOPE_DENIED: Tool '{clean}' is not permitted in the lean political_escalation lane "
                f"(allowed: {', '.join(sorted(pol_tools))}).",
                summary="political lane scope denied",
                audit_required=True,
            )
        if allowed_tools is not None and clean not in allowed_tools:
            shade = target_shade or {}
            stripped_map = shade.get("stripped_authorities") or {}
            holder = "heavenly_principles"
            revoked_auth = tool_authorities[0] if tool_authorities else "unknown"
            for auth in tool_authorities:
                if auth in stripped_map:
                    revoked_auth = auth
                    holder = str(stripped_map[auth] or "heavenly_principles")
                    break
            is_exiled = shade.get("status") == "exiled"
            if is_exiled:
                msg = f"AUTHORITY_REVOKED: {shade.get('name', target_id or 'Shade')} is EXILED and barred from executing '{clean}'."
            else:
                msg = f"AUTHORITY_REVOKED: Tool '{clean}' belongs to stripped authority [{revoked_auth}] held by {label_fn(holder)}."
            return _deny(
                "AUTHORITY_REVOKED", msg, blocked_exile=is_exiled,
                revoked_authority=revoked_auth, authority_holder=holder,
                summary=f"authority revoked: {clean}", audit_required=True,
            )
    return ArenaAccessDecision(allowed=True)


class _BaseShadeRegistry:
    """Shared duck-typed ToolRegistry delegation for scoped Shade/Sovereign views."""

    is_shade_scoped: bool = True
    _base: ToolRegistry

    def _allowed_set(self) -> set[str]:
        raise NotImplementedError

    def _is_allowed(self, name: str) -> bool:
        return str(name or "").strip() in self._allowed_set()

    @property
    def _tools(self) -> dict[str, ToolSpec]:
        allowed = self._allowed_set()
        base_tools = getattr(self._base, "_tools", {}) or {}
        return {name: spec for name, spec in base_tools.items() if name in allowed}

    def get(self, name: str) -> ToolSpec | None:
        clean = str(name or "").strip()
        return self._base.get(clean) if self._is_allowed(clean) else None

    def list_specs(self, *, include_blocked: bool = False) -> list[ToolSpec]:
        allowed = self._allowed_set()
        return [sp for sp in self._base.list_specs(include_blocked=include_blocked) if sp.name in allowed]

    def resolve_tier(self, name: str, args: Mapping[str, Any] | None = None) -> ToolTier:
        return self._base.resolve_tier(name, args) if self._is_allowed(name) else ToolTier.BLOCKED

    def is_worker_eligible(self, spec: ToolSpec, *, trust_mode: str = "full_auto") -> bool:
        return self._base.is_worker_eligible(spec, trust_mode=trust_mode) if self._is_allowed(spec.name) else False

    def resolve_effective_tier(
        self, name: str, args: Mapping[str, Any] | None = None, *, trust_mode: str = "full_auto",
    ) -> ToolTier:
        return self._base.resolve_effective_tier(name, args, trust_mode=trust_mode) if self._is_allowed(name) else ToolTier.BLOCKED

    async def check_preconditions(self, name: str, args: Mapping[str, Any] | None, ctx: ToolContext) -> ToolResult | None:
        return await self._base.check_preconditions(name, args, ctx) if self._is_allowed(name) else None

    async def log_denial(self, name: str, tier: ToolTier, reason: str, ctx: ToolContext) -> None:
        await self._base.log_denial(name, tier, reason, ctx)


class ScopedToolRegistry(_BaseShadeRegistry):
    """Duck-typed ToolRegistry enforcing live Shade authority scoping, checkpoints, audit logging & hard execution denial."""

    def __init__(
        self,
        hp: Any,
        shade_id: str,
        base_registry: ToolRegistry,
        *,
        execution_source: str = "interactive",
        meeting_id: str | None = None,
    ) -> None:
        self._hp = hp
        self.shade_id = hp.resolve_shade_alias(shade_id) or str(shade_id)
        self._base = base_registry
        self._execution_source = str(execution_source or "interactive").strip()
        self._meeting_id = str(meeting_id).strip() if meeting_id else None

    def _allowed_set(self) -> set[str]:
        src_low = self._execution_source.lower()
        if src_low == "grand_architect":
            base_tools = getattr(self._base, "_tools", {}) or {}
            return {name for name in GRAND_ARCHITECT_TOOLS if name in base_tools}
        allowed = set(self._hp.get_allowed_tools_for_shade(self.shade_id, self._base))
        return (allowed & POLITICAL_ESCALATION_TOOLS) if src_low == "political_escalation" else allowed

    def get_openai_tools(self, *, scope: str = "chat", trust_mode: str = "full_auto") -> list[dict[str, Any]]:
        if self._hp.get_shade(self.shade_id).get("status") == "exiled":
            return []
        allowed = self._allowed_set()
        selected = [
            t for t in self._base.get_openai_tools(scope=scope, trust_mode=trust_mode)  # type: ignore[arg-type]
            if isinstance(t, dict)
            and (tname := str((t.get("function") or {}).get("name") or "").strip())
            and tname != "tool_expand" and tname in allowed
        ]
        selected.sort(key=lambda t: str((t.get("function") or {}).get("name") or ""))
        return selected

    @staticmethod
    def _extract_modified_paths(args: Mapping[str, Any]) -> list[str]:
        paths = [
            str(args[k]).strip() for k in ("path", "file_path", "target_path", "dest", "destination")
            if isinstance(args.get(k), str) and str(args[k]).strip()
        ]
        files = args.get("files")
        if isinstance(files, (list, tuple)):
            for f in files[:10]:
                if isinstance(f, str) and f.strip():
                    paths.append(f.strip())
                elif isinstance(f, Mapping) and isinstance(f.get("path"), str):
                    paths.append(str(f["path"]).strip())
        return paths[:12]

    async def execute(
        self, name: str, args: Mapping[str, Any] | None, ctx: ToolContext,
        *, approved: bool = False, scope: str = "chat",
    ) -> ToolResult:
        policy = _shades_policy()
        clean = str(name or "").strip()
        eff_args = dict(args or {})
        spec = self._base.get(clean)
        auths = policy.resolve_tool_authorities(clean, spec)
        ws_path = str(getattr(ctx, "active_workspace_path", "") or "").strip()
        mod_paths = self._extract_modified_paths(eff_args)
        allowed = self._allowed_set()
        shade = self._hp.get_shade(self.shade_id) if clean not in allowed else None
        decision = validate_arena_access(
            action="tool_execute", target_shade=shade, target_id=self.shade_id,
            tool_name=clean, execution_source=self._execution_source, allowed_tools=allowed,
            tool_authorities=auths, holder_label_fn=policy._holder_label,
        )
        if not decision.allowed:
            await self._base.log_denial(clean, ToolTier.BLOCKED, decision.reason, ctx)
            if decision.audit_required:
                self._hp.record_tool_audit(
                    shade_id=self.shade_id, tool_name=clean, authorities=auths,
                    mutating=bool(getattr(spec, "mutating", False)), ok=False, denied=True,
                    error=decision.reason, args_preview=json.dumps(eff_args, ensure_ascii=False, default=str)[:240],
                    summary=decision.summary, source=self._execution_source, workspace_path=ws_path,
                    meeting_id=self._meeting_id, modified_paths=mod_paths,
                )
            out = json.dumps({
                "ok": False, "error": decision.reason,
                "authority": decision.revoked_authority, "holder": decision.authority_holder,
            }) if decision.revoked_authority else decision.reason
            return ToolResult(ok=False, denied=True, tier=ToolTier.BLOCKED, output=out, summary=decision.summary)

        for field, val in _PINNED_CALLER_FIELDS.get(clean, ()):
            eff_args[field] = self.shade_id if val is None else val
        if clean == "political_calculus" and not eff_args.get("shade_id"):
            eff_args["shade_id"] = self.shade_id

        is_mutating = bool(getattr(spec, "mutating", False))
        cp_id: str | None = None
        if is_mutating and self._execution_source in ("autonomous_pulse", "private_accord", "peer_handoff", "remediation"):
            cp_id = self._hp.ensure_pre_mutation_checkpoint(
                self.shade_id, clean, workspace_path=ws_path, source=self._execution_source,
            )

        res = await self._base.execute(clean, eff_args, ctx, approved=approved, scope=scope)  # type: ignore[arg-type]
        err_msg = "" if getattr(res, "ok", True) else str(getattr(res, "output", "") or getattr(res, "summary", "") or "")[:240]
        self._hp.record_tool_audit(
            shade_id=self.shade_id, tool_name=clean, authorities=auths, mutating=is_mutating,
            ok=bool(getattr(res, "ok", True)), denied=bool(getattr(res, "denied", False)),
            error=err_msg, args_preview=json.dumps(eff_args, ensure_ascii=False, default=str)[:240],
            summary=str(getattr(res, "summary", "") or "")[:240], source=self._execution_source,
            workspace_path=ws_path, checkpoint_id=cp_id, meeting_id=self._meeting_id,
            modified_paths=mod_paths if is_mutating else (),
        )
        return res


class SovereignToolRegistry(_BaseShadeRegistry):
    """Duck-typed ToolRegistry scoping The Heavenly Principles to governance & read/analysis tools."""

    def __init__(self, base_registry: ToolRegistry) -> None:
        self._base = base_registry

    def _allowed_set(self) -> set[str]:
        base_tools = getattr(self._base, "_tools", {}) or {}
        return {name for name in base_tools if name in SOVEREIGN_ALLOWED_TOOLS}

    def get_openai_tools(self, *, scope: str = "chat", trust_mode: str = "full_auto") -> list[dict[str, Any]]:
        selected = [
            t for t in self._base.get_openai_tools(scope=scope, trust_mode=trust_mode)  # type: ignore[arg-type]
            if isinstance(t, dict)
            and (tname := str((t.get("function") or {}).get("name") or "").strip())
            and tname in SOVEREIGN_ALLOWED_TOOLS
        ]
        selected.sort(key=lambda t: str((t.get("function") or {}).get("name") or ""))
        return selected

    async def execute(
        self, name: str, args: Mapping[str, Any] | None, ctx: ToolContext,
        *, approved: bool = False, scope: str = "chat",
    ) -> ToolResult:
        clean = str(name or "").strip()
        if clean not in SOVEREIGN_ALLOWED_TOOLS:
            msg = f"SOVEREIGN_SCOPE: The Heavenly Principles delegates '{clean}' to its Shades rather than executing it directly."
            await self._base.log_denial(clean, ToolTier.BLOCKED, msg, ctx)
            return ToolResult(
                ok=False, denied=True, tier=ToolTier.BLOCKED,
                output=json.dumps({"ok": False, "error": msg}),
                summary=f"delegated to shades: {clean}",
            )
        return await self._base.execute(clean, args, ctx, approved=approved, scope=scope)  # type: ignore[arg-type]
