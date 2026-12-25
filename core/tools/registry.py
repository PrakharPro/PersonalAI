from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final, Literal

from core.tools.policy import normalize_trust_mode, resolve_policy_tier

logger = logging.getLogger(__name__)

MAX_TOOL_OUTPUT_CHARS: Final[int] = 32_000
_UNSUPPORTED_SCHEMA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "$schema",
        "$id",
        "title",
        "examples",
    }
)
_SCHEMA_MAP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    }
)
_SCHEMA_DATA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "default",
        "enum",
        "const",
    }
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_VALID_ACTIVITY_SOURCES: Final[frozenset[str]] = frozenset(
    {
        "user_chat",
        "study_copilot",
        "proactive_rule",
        "system",
        "worker",
        "rsi",
        "automation",
        "scheduler",
        "subagent",
    }
)


class ToolTier(str, Enum):
    """Execution risk tier enforced by ToolRegistry and HybridBrain."""

    READ_ONLY = "READ_ONLY"
    SAFE_WRITE = "SAFE_WRITE"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    BLOCKED = "BLOCKED"


def truncate_tool_output(text: str, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Truncate large tool outputs while preserving head and tail lines."""
    raw = str(text or "")
    limit = max(200, int(max_chars))
    if len(raw) <= limit:
        return raw

    marker_budget = 64
    usable = max(100, limit - marker_budget)
    head_budget = int(usable * 0.6)
    tail_budget = usable - head_budget

    head = raw[:head_budget]
    if "\n" in head:
        last_nl = head.rfind("\n")
        if last_nl > head_budget // 2:
            head = head[:last_nl]

    tail = raw[-tail_budget:] if tail_budget > 0 else ""
    if "\n" in tail:
        first_nl = tail.find("\n")
        if 0 <= first_nl < len(tail) // 2:
            tail = tail[first_nl + 1 :]

    omitted = max(0, len(raw) - len(head) - len(tail))
    marker = f"\n... [truncated {omitted} chars] ...\n"
    combined = f"{head}{marker}{tail}"
    if len(combined) > limit:
        overflow = len(combined) - limit
        trim_head = max(0, len(head) - overflow)
        combined = f"{head[:trim_head]}{marker}{tail}"
    return combined[:limit]


def _is_optional_property_schema(prop_schema: Any) -> bool:
    """Return True if a JSON Schema property allows null or defines a default value."""
    if not isinstance(prop_schema, Mapping):
        return False
    if "default" in prop_schema:
        return True
    ptype = prop_schema.get("type")
    if ptype == "null" or (isinstance(ptype, list) and "null" in ptype):
        return True
    for union_key in ("anyOf", "oneOf"):
        variants = prop_schema.get(union_key)
        if isinstance(variants, list) and any(
            isinstance(v, Mapping) and v.get("type") == "null" for v in variants
        ):
            return True
    return False


def _find_unsupported_schema_keys(node: Any) -> list[str]:
    """Recursively find unsupported JSON Schema keywords in a tool parameter schema.

    User-defined property/definition names under mapping keywords like ``properties``
    (e.g. a tool parameter named ``"title"``) and literal data values under
    ``default``/``enum``/``const`` are not misclassified as schema keywords.
    """
    found: list[str] = []
    if isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_find_unsupported_schema_keys(item))
        return found
    if not isinstance(node, Mapping):
        return found

    for k, v in node.items():
        key = str(k)
        if key in _UNSUPPORTED_SCHEMA_KEYS:
            found.append(key)
            continue
        if key in _SCHEMA_DATA_KEYS:
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(v, Mapping):
            for prop_schema in v.values():
                found.extend(_find_unsupported_schema_keys(prop_schema))
        elif key == "items":
            found.extend(_find_unsupported_schema_keys(v))
        elif key in ("anyOf", "oneOf", "allOf", "prefixItems") and isinstance(v, (list, tuple)):
            for item in v:
                found.extend(_find_unsupported_schema_keys(item))
        else:
            found.extend(_find_unsupported_schema_keys(v))
    return found


def _normalize_schema_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize_schema_node(item) for item in node]
    if not isinstance(node, Mapping):
        return node

    explicit_required = node.get("required") if "required" in node else None
    explicit_addl = node.get("additionalProperties") if "additionalProperties" in node else None

    out: dict[str, Any] = {}
    for k, v in node.items():
        key = str(k)
        if key in _UNSUPPORTED_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(v, Mapping):
            out["properties"] = {
                str(pk): _normalize_schema_node(pv)
                for pk, pv in v.items()
            }
        elif key == "items":
            out["items"] = _normalize_schema_node(v)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[key] = [_normalize_schema_node(item) for item in v]
        else:
            out[key] = _normalize_schema_node(v)

    node_type = out.get("type")
    is_object = (
        node_type == "object"
        or (isinstance(node_type, list) and "object" in node_type)
        or "properties" in out
    )
    if is_object:
        props = out.get("properties")
        if not isinstance(props, dict):
            props = {}
            out["properties"] = props
        out.setdefault("type", "object")
        if isinstance(explicit_required, (list, tuple, set)):
            seen_req: set[str] = set()
            req_list: list[str] = []
            for item in explicit_required:
                rk = str(item)
                if rk in props and rk not in seen_req:
                    seen_req.add(rk)
                    req_list.append(rk)
            out["required"] = req_list
        else:
            out["required"] = [
                pk
                for pk in sorted(props.keys())
                if not _is_optional_property_schema(props[pk])
            ]
        if isinstance(explicit_addl, Mapping):
            out["additionalProperties"] = _normalize_schema_node(explicit_addl)
        elif isinstance(explicit_addl, bool):
            out["additionalProperties"] = explicit_addl
        else:
            out["additionalProperties"] = False
    return out


def normalize_openai_schema(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """Produce a clean, provider-portable OpenAI function-calling JSON Schema object.

    Preserves explicit `required` arrays and omits nullable/defaulted optional properties
    from `required` so LLMs never have to emit forced `null` arguments.
    """
    base: Mapping[str, Any] = schema if isinstance(schema, Mapping) else {"type": "object", "properties": {}}
    normalized = _normalize_schema_node(base)
    if not isinstance(normalized, dict):
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    if "type" not in normalized:
        normalized["type"] = "object"
    if "properties" not in normalized or not isinstance(normalized["properties"], dict):
        normalized["properties"] = {}
    if "required" not in normalized or not isinstance(normalized["required"], list):
        props = normalized["properties"]
        normalized["required"] = [
            pk for pk in sorted(props.keys()) if not _is_optional_property_schema(props[pk])
        ]
    if "additionalProperties" not in normalized:
        normalized["additionalProperties"] = False
    return normalized


@dataclass(slots=True)
class ToolResult:
    """Result returned by executing a registered tool."""

    ok: bool
    output: str
    summary: str = ""
    tier: ToolTier = ToolTier.READ_ONLY
    denied: bool = False
    image_b64: str | None = None
    is_dev_tool: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolContext:
    """Runtime dependencies exposed to tool handlers."""

    bus: Any = None
    state: Any = None
    memory: Any = None
    brain: Any = None
    config: dict[str, Any] = field(default_factory=dict)
    global_config: dict[str, Any] = field(default_factory=dict)
    workspace_manager: Any = None
    worker: Any = None
    mcp_manager: Any = None
    registry: Any = None
    rsi_orchestrator: Any = None
    rsi_deployer: Any = None
    project_orchestrator: Any = None
    trigger_source: str = "user_chat"
    allow_screen_peek: bool = True
    peek_denylist: tuple[str, ...] = ()
    on_memory_mutated: Callable[[], None] | None = None
    loaded_plugins: dict[str, Any] | None = None
    load_errors: tuple[str, ...] = ()
    session_tainted: bool = False
    on_tool_event: Callable[[dict[str, Any]], None] | None = None
    browser_bridge: Any = None
    scheduler: Any = None
    voice_engine: Any = None
    trust_mode: str = "full_auto"
    subagent_manager: Any = None
    automation_engine: Any = None
    skill_manager: Any = None
    active_workspace_path: str = ""
    thread_id: str = "default"
    on_artifact: Callable[[dict[str, Any]], None] | None = None


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult] | ToolResult]
PreconditionChecker = Callable[
    [dict[str, Any], ToolContext],
    Awaitable[ToolResult | None] | ToolResult | None,
]


@dataclass(slots=True)
class ToolSpec:
    """Typed registration metadata for a built-in, dev, worker, or MCP tool."""

    name: str
    description: str
    parameters: dict[str, Any]
    tier: ToolTier
    handler: ToolHandler
    mutating: bool = False
    worker_allowed: bool = False
    is_dev_tool: bool = False
    source: str = "builtin"
    tier_resolver: Callable[[dict[str, Any]], ToolTier] | None = None
    untrusted_output: bool = False
    precondition_checker: PreconditionChecker | None = None
    max_output_chars: int | None = None
    hidden_from_llm: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ToolSpec.name must be a non-empty string.")
        if not isinstance(self.description, str):
            raise ValueError("ToolSpec.description must be a string.")
        if not isinstance(self.parameters, dict):
            raise ValueError("ToolSpec.parameters must be a dict.")
        if not isinstance(self.tier, ToolTier):
            raise ValueError("ToolSpec.tier must be a ToolTier.")
        if self.max_output_chars is not None and (
            isinstance(self.max_output_chars, bool)
            or not isinstance(self.max_output_chars, int)
            or self.max_output_chars < 0
        ):
            raise ValueError("ToolSpec.max_output_chars must be a non-negative int or None.")

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": normalize_openai_schema(self.parameters),
            },
        }


def _safe_summary(text: Any, *, max_len: int = 180) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


class ToolRegistry:
    """Central tool registry with clean OpenAI schemas & activity logging."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        clean_name = str(spec.name).strip()
        if not clean_name:
            raise ValueError("Tool name must not be empty.")
        if not isinstance(spec.parameters, dict):
            raise ValueError("ToolSpec.parameters must be a dict.")
        unsupported = sorted(set(_find_unsupported_schema_keys(spec.parameters)))
        if unsupported:
            raise ValueError(
                f"Tool '{clean_name}' parameters contain unsupported schema keys: {', '.join(unsupported)}"
            )
        spec.name = clean_name
        spec.parameters = normalize_openai_schema(spec.parameters)
        self._tools[clean_name] = spec

    def unregister(self, name: str) -> bool:
        return self._tools.pop(str(name).strip(), None) is not None

    def unregister_by_prefix(self, prefix: str) -> int:
        targets = [k for k in self._tools if k.startswith(prefix)]
        for k in targets:
            del self._tools[k]
        return len(targets)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(str(name).strip())

    def list_specs(self, *, include_blocked: bool = False) -> list[ToolSpec]:
        specs = [
            spec
            for spec in self._tools.values()
            if include_blocked or spec.tier != ToolTier.BLOCKED
        ]
        specs.sort(key=lambda s: s.name)
        return specs

    def resolve_tier(self, name: str, args: Mapping[str, Any] | None = None) -> ToolTier:
        spec = self.get(name)
        if spec is None or spec.tier == ToolTier.BLOCKED:
            return ToolTier.BLOCKED
        if spec.tier_resolver is not None:
            try:
                resolved = spec.tier_resolver(dict(args or {}))
                if isinstance(resolved, ToolTier):
                    return resolved
            except Exception:
                logger.warning("tier_resolver failed for tool %s; defaulting to %s", name, spec.tier, exc_info=True)
                return ToolTier.APPROVAL_REQUIRED
        return spec.tier

    def is_worker_eligible(self, spec: ToolSpec, *, trust_mode: str = "full_auto") -> bool:
        if spec.tier in (ToolTier.BLOCKED, ToolTier.APPROVAL_REQUIRED):
            return False
        if spec.name == "self_restart":
            return False
        mode = normalize_trust_mode(trust_mode)
        if mode == "full_auto":
            return spec.tier in (ToolTier.READ_ONLY, ToolTier.SAFE_WRITE)
        return (
            spec.tier == ToolTier.READ_ONLY
            and not spec.mutating
            and spec.worker_allowed
        )

    def resolve_effective_tier(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        trust_mode: str = "full_auto",
    ) -> ToolTier:
        spec = self.get(name)
        if spec is None or spec.tier == ToolTier.BLOCKED:
            return ToolTier.BLOCKED
        arg_dict = dict(args or {})
        base_tier = self.resolve_tier(name, arg_dict)
        eff_tier, _reason = resolve_policy_tier(
            spec,
            arg_dict,
            base_tier=base_tier,
            trust_mode=normalize_trust_mode(trust_mode),
        )
        return eff_tier

    def get_openai_tools(
        self,
        *,
        scope: Literal["chat", "worker", "agent"] = "chat",
        trust_mode: str = "full_auto",
    ) -> list[dict[str, Any]]:
        selected: list[ToolSpec] = []
        for spec in self._tools.values():
            if spec.tier == ToolTier.BLOCKED or spec.hidden_from_llm:
                continue
            if scope == "worker" and not self.is_worker_eligible(spec, trust_mode=trust_mode):
                continue
            selected.append(spec)
        selected.sort(key=lambda s: s.name)
        return [spec.to_openai_tool() for spec in selected]

    async def log_denial(
        self,
        name: str,
        tier: ToolTier,
        reason: str,
        ctx: ToolContext,
    ) -> None:
        if ctx.memory is None or not hasattr(ctx.memory, "log_activity"):
            return
        src = ctx.trigger_source if ctx.trigger_source in _VALID_ACTIVITY_SOURCES else "user_chat"
        summary = _safe_summary(f"{name} ({tier.value}) denied: {reason}", max_len=240)
        try:
            await asyncio.to_thread(
                ctx.memory.log_activity,
                "tool_denied",
                summary,
                trigger_source=src,
            )
        except Exception:
            logger.debug("Failed logging tool_denied for %s", name, exc_info=True)

    async def check_preconditions(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
    ) -> ToolResult | None:
        """Run tool precondition checks without consuming user approval or touching approval ledgers."""
        spec = self.get(name)
        if spec is None or spec.precondition_checker is None:
            return None
        arg_dict = dict(args or {})
        eff_tier = self.resolve_effective_tier(
            name,
            arg_dict,
            trust_mode=getattr(ctx, "trust_mode", "full_auto"),
        )
        out_limit = (
            spec.max_output_chars
            if (spec.max_output_chars is not None and spec.max_output_chars > 0)
            else MAX_TOOL_OUTPUT_CHARS
        )
        try:
            raw_res = spec.precondition_checker(arg_dict, ctx)
            res = await raw_res if inspect.isawaitable(raw_res) else raw_res
        except Exception as exc:
            logger.warning("Precondition checker for '%s' raised unhandled error", name, exc_info=True)
            res = ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
                summary=f"precondition check error: {type(exc).__name__}",
                tier=eff_tier,
                denied=False,
                is_dev_tool=spec.is_dev_tool,
            )
        if res is None:
            return None
        res.tier = eff_tier
        res.is_dev_tool = bool(res.is_dev_tool or spec.is_dev_tool)
        res.denied = False
        res.output = truncate_tool_output(res.output, out_limit)
        if ctx.memory is not None and hasattr(ctx.memory, "log_activity"):
            src = ctx.trigger_source if ctx.trigger_source in _VALID_ACTIVITY_SOURCES else "user_chat"
            safe_desc = _safe_summary(res.summary or "precondition failed", max_len=140)
            log_summary = _safe_summary(f"{name} [{eff_tier.value}] err: {safe_desc}", max_len=240)
            try:
                await asyncio.to_thread(
                    ctx.memory.log_activity,
                    "tool_call",
                    log_summary,
                    trigger_source=src,
                )
            except Exception:
                logger.debug("Failed logging precondition failure for %s", name, exc_info=True)
        return res

    async def execute(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
        *,
        approved: bool = False,
        scope: Literal["chat", "worker", "agent"] = "chat",
    ) -> ToolResult:
        spec = self.get(name)
        if spec is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Unknown tool: {name}"}),
                summary=f"Unknown tool {name}",
                tier=ToolTier.BLOCKED,
            )

        arg_dict = dict(args or {})
        trust_mode = getattr(ctx, "trust_mode", "full_auto")
        eff_tier = self.resolve_effective_tier(
            name,
            arg_dict,
            trust_mode=trust_mode,
        )

        if eff_tier == ToolTier.BLOCKED:
            await self.log_denial(name, eff_tier, "blocked_tier", ctx)
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Tool '{name}' is blocked."}),
                summary=f"{name} blocked",
                tier=ToolTier.BLOCKED,
                denied=True,
                is_dev_tool=spec.is_dev_tool,
            )

        if scope == "worker" and not self.is_worker_eligible(spec, trust_mode=trust_mode):
            await self.log_denial(name, eff_tier, "worker_scope_restricted", ctx)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {"ok": False, "error": f"Tool '{name}' is not permitted in background worker scope."}
                ),
                summary=f"{name} blocked in worker scope",
                tier=eff_tier,
                denied=True,
                is_dev_tool=spec.is_dev_tool,
            )

        if scope == "agent" and eff_tier == ToolTier.APPROVAL_REQUIRED and not approved:
            await self.log_denial(name, eff_tier, "catastrophic_blocked_in_background", ctx)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Tool '{name}' triggered the catastrophic fuse and cannot run unattended in background scope.",
                        "reason": "catastrophic_blocked_in_background",
                    }
                ),
                summary=f"{name} blocked (catastrophic_blocked_in_background)",
                tier=eff_tier,
                denied=True,
                is_dev_tool=spec.is_dev_tool,
                metadata={"reason": "catastrophic_blocked_in_background"},
            )

        pre_fail = await self.check_preconditions(name, arg_dict, ctx)
        if pre_fail is not None:
            return pre_fail

        if eff_tier == ToolTier.APPROVAL_REQUIRED and not approved:
            await self.log_denial(name, eff_tier, "missing_approval", ctx)
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Tool '{name}' requires explicit user approval."}),
                summary=f"{name} missing approval",
                tier=eff_tier,
                denied=True,
                is_dev_tool=spec.is_dev_tool,
            )

        try:
            raw_res = spec.handler(arg_dict, ctx)
            result = await raw_res if inspect.isawaitable(raw_res) else raw_res
        except Exception as exc:
            logger.warning("Tool '%s' raised unhandled error", name, exc_info=True)
            result = ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
                summary=f"{type(exc).__name__}: {exc}",
                tier=eff_tier,
                is_dev_tool=spec.is_dev_tool,
            )

        result.tier = eff_tier
        result.is_dev_tool = bool(result.is_dev_tool or spec.is_dev_tool)
        out_limit = (
            spec.max_output_chars
            if (spec.max_output_chars is not None and spec.max_output_chars > 0)
            else MAX_TOOL_OUTPUT_CHARS
        )
        result.output = truncate_tool_output(result.output, out_limit)

        if ctx.memory is not None and hasattr(ctx.memory, "log_activity"):
            src = ctx.trigger_source if ctx.trigger_source in _VALID_ACTIVITY_SOURCES else "user_chat"
            status_word = "denied" if result.denied else ("ok" if result.ok else "err")
            safe_desc = _safe_summary(result.summary or status_word, max_len=140)
            log_summary = _safe_summary(f"{name} [{eff_tier.value}] {status_word}: {safe_desc}", max_len=240)
            action_type = "tool_denied" if result.denied else "tool_call"
            try:
                await asyncio.to_thread(
                    ctx.memory.log_activity,
                    action_type,
                    log_summary,
                    trigger_source=src,
                )
            except Exception:
                logger.debug("Failed logging %s for %s", action_type, name, exc_info=True)

        return result
