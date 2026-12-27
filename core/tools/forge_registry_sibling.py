"""ToolForge registry-integration and forged-tool registration sibling module.

Extracted from ``core/tool_forge.py`` to keep hot-registration, singleton
management, and ``forge_tool`` / ``forge_manage`` ToolRegistry wiring in a
focused module inside the canonical ``core/tools/`` package.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import importlib.util
import json
from pathlib import Path
import time
import traceback
from typing import Any

from core.cognition import ast_synthesis_compiler
from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
    normalize_openai_schema,
)


def _parse_tier(raw: Any) -> ToolTier:
    val = str(raw or "SAFE_WRITE").strip().upper()
    if val == ToolTier.READ_ONLY.value:
        return ToolTier.READ_ONLY
    if val == ToolTier.APPROVAL_REQUIRED.value:
        return ToolTier.APPROVAL_REQUIRED
    if val == ToolTier.BLOCKED.value:
        return ToolTier.BLOCKED
    return ToolTier.SAFE_WRITE


def hot_register_forged_tool(
    registry: ToolRegistry,
    slug: str,
    meta: Mapping[str, Any],
    mod_path: Path,
    *,
    on_invocation: Callable[[str, bool, float], None] | None = None,
) -> bool:
    """Dynamically load a forged Python module from ``mod_path`` and register it into ``registry``."""
    if not mod_path.is_file():
        return False

    mod_name = f"_kiri_forged_{slug}_{int(time.time() * 1000)}"
    spec = importlib.util.spec_from_file_location(mod_name, str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load spec for forged tool {slug}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    run_fn = getattr(mod, "run", None)
    if not callable(run_fn):
        raise RuntimeError(f"Forged tool {slug} has no callable run()")

    reg_name = str(meta.get("name") or f"forged_{slug}")
    tier = _parse_tier(meta.get("tier"))
    schema = normalize_openai_schema(
        meta.get("parameters")
        if isinstance(meta.get("parameters"), Mapping)
        else {"type": "object", "properties": {}}
    )
    is_async = asyncio.iscoroutinefunction(run_fn)

    async def _wrapped_handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        t0 = time.monotonic()
        ok = True
        try:
            raw_out = (
                await run_fn(args, ctx)
                if is_async
                else await asyncio.to_thread(run_fn, args, ctx)
            )
            if isinstance(raw_out, ToolResult):
                ok = raw_out.ok
                result_obj = raw_out
            elif isinstance(raw_out, (dict, list)):
                if isinstance(raw_out, dict) and raw_out.get("ok") is False:
                    ok = False
                result_obj = ToolResult(
                    ok=ok,
                    output=json.dumps(raw_out, ensure_ascii=False),
                    summary=f"{reg_name} {'ok' if ok else 'err'}",
                )
            else:
                result_obj = ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "result": str(raw_out)}, ensure_ascii=False),
                    summary=f"{reg_name} ok",
                )
        except Exception as exc:
            ok = False
            tb = traceback.format_exc()
            result_obj = ToolResult(
                ok=False,
                output=json.dumps(
                    {"ok": False, "error": str(exc), "traceback": tb[-1500:]},
                    ensure_ascii=False,
                ),
                summary=f"{reg_name} failed: {exc}",
            )

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if on_invocation is not None:
            on_invocation(slug, ok, elapsed_ms)
        return result_obj

    registry.register(
        ToolSpec(
            name=reg_name,
            description=str(meta.get("description") or f"Forged tool {reg_name}"),
            parameters=schema,
            tier=tier,
            handler=_wrapped_handler,
            mutating=(tier != ToolTier.READ_ONLY),
            worker_allowed=(tier in (ToolTier.READ_ONLY, ToolTier.SAFE_WRITE)),
            source=f"forged:{slug}",
        )
    )
    return True


_GLOBAL_TOOL_FORGE: Any | None = None


def get_tool_forge(forge_factory: Callable[[], Any] | None = None) -> Any:
    """Return the process-wide ``ToolForge`` singleton, creating it on first use."""
    global _GLOBAL_TOOL_FORGE
    if _GLOBAL_TOOL_FORGE is None:
        if forge_factory is not None:
            _GLOBAL_TOOL_FORGE = forge_factory()
        else:
            from core.tool_forge import ToolForge

            _GLOBAL_TOOL_FORGE = ToolForge()
    return _GLOBAL_TOOL_FORGE


def ensure_forge_registered(
    forge: Any,
    registry: ToolRegistry | None = None,
    *,
    forge_factory: Callable[[], Any] | None = None,
) -> Any:
    """Idempotently ensure ``forge_tool`` is registered on ``registry`` and bind ``forge``."""
    target = registry or forge.registry
    if target is not None:
        if target.get("forge_tool") is None:
            register_forge_tools(target, forge, forge_factory=forge_factory)
        else:
            forge.bind_registry(target)
    return forge


def register_forge_tools(
    registry: ToolRegistry,
    forge: Any | None = None,
    *,
    forge_factory: Callable[[], Any] | None = None,
) -> Any:
    """Register ``forge_tool`` and ``forge_manage`` into ``ToolRegistry`` and bind the forge."""
    eng = forge or get_tool_forge(forge_factory)
    eng.bind_registry(registry)

    async def _handle_forge_tool(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and eng._bus is None:
            eng.bind_bus(ctx.bus)
        code = str(args.get("code") or "")
        skill_spec = args.get("skill_spec") if isinstance(args.get("skill_spec"), Mapping) else None
        params = args.get("parameters") if isinstance(args.get("parameters"), Mapping) else None
        raw_cases = args.get("test_cases") if isinstance(args.get("test_cases"), list) else None
        ws_root = Path(ctx.active_workspace_path) if getattr(ctx, "active_workspace_path", None) else None
        compiled = await asyncio.to_thread(
            ast_synthesis_compiler.synthesize_and_verify_variants,
            str(args.get("name") or ""),
            str(args.get("description") or ""),
            code=code,
            skill_spec=skill_spec,
            parameters=params,
            test_cases=raw_cases,
            workspace_root=ws_root,
        )
        if not compiled.get("ok"):
            stage = str(compiled.get("stage") or "forge_bench")
            reason = str(compiled.get("reason") or "Behavioral verification failed.")
            err_payload = {
                "ok": False,
                "stage": stage,
                "error": reason,
                "compiler_mode": str(compiled.get("compiler_mode") or "raw_python"),
                "stdout": str(compiled.get("stdout") or ""),
                "stderr": str(compiled.get("stderr") or ""),
                "results": list(compiled.get("results") or ()),
                "forge_bench": compiled.get("forge_bench"),
            }
            return ToolResult(
                ok=False,
                output=json.dumps(err_payload, ensure_ascii=False),
                summary=f"forge_tool {args.get('name')} ({stage}): {reason}",
            )
        res = await asyncio.to_thread(
            eng.forge_tool,
            str(args.get("name") or ""),
            str(args.get("description") or ""),
            compiled.get("parameters") or params,
            str(compiled.get("source") or code),
            skill_spec=skill_spec,
            workspace_root=ws_root,
            test_code=str(args.get("test_code") or ""),
            test_cases=raw_cases,
            verify_behavior=False,
            tier=str(args.get("tier") or "SAFE_WRITE"),
            overwrite=bool(args.get("overwrite", True)),
        )
        if res.get("ok"):
            res = {
                **res,
                "compiler_mode": str(compiled.get("compiler_mode") or "raw_python"),
                "forge_bench": compiled.get("forge_bench"),
                "ast_synthesis": {
                    "best_variant": compiled.get("best_variant"),
                    "verified_count": int(compiled.get("verified_count") or 0),
                    "call_graph_context": compiled.get("call_graph_context"),
                },
            }
        return ToolResult(
            ok=bool(res.get("ok")),
            output=json.dumps(res, ensure_ascii=False),
            summary=f"forge_tool {args.get('name')} ({'ok' if res.get('ok') else res.get('stage', 'err')})",
        )

    async def _handle_forge_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and eng._bus is None:
            eng.bind_bus(ctx.bus)
        action = str(args.get("action") or "list").strip().lower()
        name = str(args.get("name") or "").strip()
        if action == "list":
            items = eng.list_tools()
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "count": len(items), "tools": items}, ensure_ascii=False),
                summary=f"{len(items)} forged tool(s)",
            )
        if action == "inspect":
            item = eng.get_tool(name)
            if item is None:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"Tool not found: {name!r}"}),
                    summary="not found",
                )
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "tool": item}, ensure_ascii=False),
                summary=f"inspected {name}",
            )
        if action == "test":
            res = await asyncio.to_thread(eng.test_tool, name, test_code=args.get("test_code"))
            return ToolResult(
                ok=bool(res.get("ok")),
                output=json.dumps(res, ensure_ascii=False),
                summary=f"test {name} {'ok' if res.get('ok') else 'fail'}",
            )
        if action == "toggle":
            res = eng.toggle_tool(name, bool(args.get("enabled", True)))
            return ToolResult(
                ok=bool(res.get("ok")),
                output=json.dumps(res, ensure_ascii=False),
                summary=f"toggle {name}",
            )
        if action == "delete":
            deleted = eng.delete_tool(name)
            return ToolResult(
                ok=deleted,
                output=json.dumps({"ok": deleted, "deleted": name}),
                summary=f"delete {name}",
            )
        if action == "register_skill":
            params = args.get("parameters") if isinstance(args.get("parameters"), Mapping) else None
            raw_cases = args.get("test_cases") if isinstance(args.get("test_cases"), list) else None
            ws_root = Path(ctx.active_workspace_path) if getattr(ctx, "active_workspace_path", None) else None
            res = await asyncio.to_thread(
                eng.register_skill,
                name,
                str(args.get("description") or f"Skill {name}"),
                str(args.get("code") or ""),
                parameters=params,
                test_cases=raw_cases,
                workspace_root=ws_root,
                test_code=str(args.get("test_code") or ""),
            )
            return ToolResult(
                ok=bool(res.get("ok")),
                output=json.dumps(res, ensure_ascii=False),
                summary=f"register_skill {name} {'ok' if res.get('ok') else res.get('stage', 'fail')}",
            )
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Unknown forge_manage action: {action!r}"}),
            summary="invalid action",
        )

    def _manage_tier(args: dict[str, Any]) -> ToolTier:
        act = str(args.get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "inspect", "test") else ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="forge_tool",
            description=(
                "Invent, self-test in an isolated subprocess, persist, and hot-load a permanent new Python tool "
                "live into Kiri's ToolRegistry with zero restart. Module code must define `def run(args, ctx)` or `async def run(args, ctx)`. "
                "Omitting both `code` and `skill_spec` auto-synthesizes and verifies executable Python variants via the AST call-graph compiler."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Snake_case tool slug (e.g. 'csv_pivot'). Registered as forged_<name>."},
                    "description": {"type": "string"},
                    "parameters": {"type": ["object", "null"], "description": "JSON Schema object for tool parameters."},
                    "code": {"type": ["string", "null"], "description": "Python module source defining run(args, ctx)."},
                    "skill_spec": {"type": ["object", "null"], "description": "Optional declarative skill spec compiled into real executable Python."},
                    "test_code": {"type": ["string", "null"], "description": "Optional Python verification snippet run with `mod` and `run` in scope."},
                    "test_cases": {"type": ["array", "null"], "description": "Optional list of behavioral test cases (at least 2 differing inputs)."},
                    "tier": {"type": ["string", "null"], "enum": ["READ_ONLY", "SAFE_WRITE", "APPROVAL_REQUIRED", None]},
                    "overwrite": {"type": ["boolean", "null"]},
                },
                "required": ["name", "description"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_forge_tool,
            mutating=True,
            worker_allowed=False,
            source="forge",
        )
    )
    registry.register(
        ToolSpec(
            name="forge_manage",
            description="Manage forged runtime tools: list, inspect (with source code), test, toggle enabled/disabled, delete, or register_skill.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "inspect", "test", "toggle", "delete", "register_skill"]},
                    "name": {"type": ["string", "null"]},
                    "description": {"type": ["string", "null"]},
                    "code": {"type": ["string", "null"]},
                    "parameters": {"type": ["object", "null"]},
                    "test_cases": {"type": ["array", "null"]},
                    "enabled": {"type": ["boolean", "null"]},
                    "test_code": {"type": ["string", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_manage_tier,
            handler=_handle_forge_manage,
            mutating=True,
            worker_allowed=False,
            source="forge",
        )
    )
    return eng
