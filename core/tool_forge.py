from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.bus import Event, Priority
from core.cognition import ast_synthesis_compiler
from core.security import user_twin_safety_sibling as safety_sibling
from core.tools import behavioral_compiler, forge_bench
from core.tools.forge_registry_sibling import (
    ensure_forge_registered,
    get_tool_forge as _sibling_get_tool_forge,
    hot_register_forged_tool,
    register_forge_tools as _sibling_register_forge_tools,
)
from core.tools.registry import (
    ToolRegistry,
    ToolTier,
    normalize_openai_schema,
)
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags

logger = logging.getLogger(__name__)

_VALID_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")


def _normalize_tool_slug(raw_name: str) -> str:
    clean = str(raw_name or "").strip().lower()
    if clean.startswith("forged_"):
        clean = clean[len("forged_") :]
    return clean


def _parse_tier(raw: Any) -> ToolTier:
    val = str(raw or "SAFE_WRITE").strip().upper()
    if val == ToolTier.READ_ONLY.value:
        return ToolTier.READ_ONLY
    if val == ToolTier.APPROVAL_REQUIRED.value:
        return ToolTier.APPROVAL_REQUIRED
    if val == ToolTier.BLOCKED.value:
        return ToolTier.BLOCKED
    return ToolTier.SAFE_WRITE


def _validate_tool_source(code: str) -> tuple[bool, str]:
    src = str(code or "")
    if not src.strip():
        return False, "Tool code must not be empty."
    try:
        tree = ast.parse(src, filename="<forged_tool>")
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"
    run_node = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run"
        ),
        None,
    )
    if run_node is None:
        return False, "Forged tool module must define a top-level `def run(args, ctx)` or `async def run(args, ctx)` function."
    body = [
        stmt
        for stmt in run_node.body
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
    ]
    if not body or all(isinstance(stmt, ast.Pass) for stmt in body):
        return False, "Forged tool `run()` must contain real logic, not an empty/pass stub."
    if (
        len(body) == 1
        and isinstance(body[0], ast.Return)
        and (
            body[0].value is None
            or isinstance(body[0].value, ast.Constant)
        )
    ):
        return False, "Forged tool `run()` must perform real computation, not return a static literal."
    return True, ""


def _build_module_source(
    *,
    slug: str,
    registered_name: str,
    description: str,
    parameters: Mapping[str, Any],
    tier: ToolTier,
    user_code: str,
) -> str:
    """Ensure the persisted .py file carries canonical TOOL_SPEC metadata alongside user code."""
    clean_code = user_code.rstrip() + "\n"
    if "TOOL_SPEC" in clean_code:
        return clean_code
    spec_obj = {
        "name": registered_name,
        "slug": slug,
        "description": description,
        "parameters": dict(parameters),
        "tier": tier.value,
    }
    spec_block = f"TOOL_SPEC = {spec_obj!r}\n\n"
    # Place TOOL_SPEC after any `from __future__` imports
    lines = clean_code.splitlines(keepends=True)
    insert_at = 0
    for idx, ln in enumerate(lines):
        if ln.strip().startswith("from __future__ import"):
            insert_at = idx + 1
    return "".join(lines[:insert_at]) + ("\n" if insert_at else "") + spec_block + "".join(lines[insert_at:])


def _run_isolated_verification(module_path: Path, test_code: str = "", timeout_s: float = 20.0) -> tuple[bool, str, str]:
    """Import and self-test a forged module in a clean subprocess before hot-loading."""
    harness = r"""
import asyncio, importlib.util, inspect, json, sys, traceback
from pathlib import Path

mod_path = Path(sys.argv[1])
test_path = Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else None

try:
    spec = importlib.util.spec_from_file_location("_kiri_forged_verify", str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not create module spec for {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    run_fn = getattr(mod, "run", None)
    if not callable(run_fn):
        raise AssertionError("Module does not export a callable `run(args, ctx)` function.")
    sig = inspect.signature(run_fn)
    params = list(sig.parameters.values())
    if len(params) < 1:
        raise AssertionError("`run` must accept at least `(args, ctx)` parameters.")

    if test_path and test_path.is_file():
        test_src = test_path.read_text(encoding="utf-8")
        if test_src.strip():
            ns = {"mod": mod, "run": run_fn, "asyncio": asyncio, "json": json}
            exec(compile(test_src, "<forged_test>", "exec"), ns)
    print("FORGE_VERIFY_OK")
except Exception:
    traceback.print_exc()
    sys.exit(1)
"""
    test_file: Path | None = None
    try:
        if test_code.strip():
            tf = tempfile.NamedTemporaryFile(mode="w", suffix=".py", encoding="utf-8", delete=False)
            tf.write(test_code)
            tf.close()
            test_file = Path(tf.name)
        cmd = [sys.executable, "-c", harness, str(module_path), str(test_file) if test_file else ""]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=build_subprocess_env(),
            **hidden_window_creationflags(),
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        ok = proc.returncode == 0 and "FORGE_VERIFY_OK" in stdout
        return ok, stdout, stderr
    except subprocess.TimeoutExpired:
        return False, "", f"Verification timed out after {timeout_s:.1f}s."
    except Exception as exc:
        return False, "", f"Verification harness error: {exc}"
    finally:
        if test_file is not None:
            try:
                test_file.unlink(missing_ok=True)
            except OSError:
                pass


class ToolForge:
    """Runtime self-extending tool forge: invent, verify, persist, and hot-load Python tools with zero restart."""

    def __init__(
        self,
        registry: ToolRegistry | None = None,
        *,
        forged_dir: Path | str | None = None,
        seed_dir: Path | str | None = None,
        bus: Any = None,
    ) -> None:
        self._registry: ToolRegistry | None = registry
        if forged_dir is None:
            self._forged_dir = Path("data/forged_tools")
            self._seed_dir: Path | None = Path(seed_dir) if seed_dir is not None else Path("skills/forged_tools")
        else:
            self._forged_dir = Path(forged_dir)
            self._seed_dir = Path(seed_dir) if seed_dir is not None else None
        self._registry_file = self._forged_dir / "_registry.json"
        self._bus = bus
        self._lock = threading.RLock()
        self._meta: dict[str, dict[str, Any]] = {}
        self._load_metadata_unlocked()

    @property
    def forged_dir(self) -> Path:
        return self._forged_dir

    @property
    def seed_dir(self) -> Path | None:
        return self._seed_dir

    def _module_path_for(self, slug: str, meta: Mapping[str, Any] | None = None) -> Path:
        runtime_path = self._forged_dir / f"{slug}.py"
        if runtime_path.is_file():
            return runtime_path
        src_dir = str((meta or {}).get("_source_dir") or "").strip()
        if src_dir:
            cand = Path(src_dir) / f"{slug}.py"
            if cand.is_file():
                return cand
        if self._seed_dir is not None:
            seed_path = self._seed_dir / f"{slug}.py"
            if seed_path.is_file():
                return seed_path
        return runtime_path

    @property
    def registry(self) -> ToolRegistry | None:
        return self._registry

    def bind_registry(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def ensure_registered(self, registry: ToolRegistry | None = None) -> ToolForge:
        """Ensure forge_tool is registered via ToolRegistry.get(name) -> ToolSpec | None and register_forge_tools()."""
        return ensure_forge_registered(self, registry, forge_factory=ToolForge)

    def register_forge_tools(self, registry: ToolRegistry, *, registration_rule: str = "") -> ToolForge:
        """Validate safety rules via UserTwin safety sibling before registering forge tools."""
        rule_text = registration_rule or "Verify forged tools in isolated subprocess before registration"
        check = safety_sibling.validate_rule(rule_text, context="register_forge_tools")
        if check["blocked"]:
            raise ValueError(check["reason"])
        eng = _sibling_register_forge_tools(registry, self, forge_factory=ToolForge)
        from core.synapses.win32_window_tool_forge_synapse import get_win32_window_tool_forge_synapse

        get_win32_window_tool_forge_synapse().register_bridge_tools(registry, eng, bus=self._bus)
        return eng

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus

    def _load_metadata_unlocked(self) -> None:
        merged: dict[str, dict[str, Any]] = {}
        if self._seed_dir is not None and self._seed_dir.resolve() != self._forged_dir.resolve():
            seed_reg = self._seed_dir / "_registry.json"
            if seed_reg.is_file():
                try:
                    raw_seed = json.loads(seed_reg.read_text(encoding="utf-8"))
                    seed_map = raw_seed.get("tools", raw_seed) if isinstance(raw_seed, dict) else {}
                    if isinstance(seed_map, dict):
                        for k, v in seed_map.items():
                            if isinstance(v, dict):
                                rec = dict(v)
                                rec["_source_dir"] = str(self._seed_dir)
                                rec["read_only_seed"] = True
                                merged[str(k)] = rec
                except Exception as exc:
                    logger.warning("Failed reading seed forged tools registry %s: %s", seed_reg, exc)
        if self._registry_file.is_file():
            try:
                raw = json.loads(self._registry_file.read_text(encoding="utf-8"))
                tools_map = raw.get("tools", raw) if isinstance(raw, dict) else {}
                if isinstance(tools_map, dict):
                    for k, v in tools_map.items():
                        if isinstance(v, dict):
                            rec = dict(v)
                            rec.pop("_source_dir", None)
                            rec["read_only_seed"] = False
                            merged[str(k)] = rec
            except Exception as exc:
                logger.warning("Failed reading forged tools registry %s: %s", self._registry_file, exc)
        self._meta = merged

    def _save_metadata_unlocked(self) -> None:
        self._forged_dir.mkdir(parents=True, exist_ok=True)
        runtime_tools: dict[str, dict[str, Any]] = {}
        for slug, rec in self._meta.items():
            if rec.get("read_only_seed"):
                continue
            clean_rec = {k: v for k, v in rec.items() if k not in ("_source_dir", "read_only_seed")}
            runtime_tools[slug] = clean_rec
        payload = {"version": 1, "updated_at": time.time(), "tools": runtime_tools}
        tmp = self._registry_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._registry_file)

    def _emit_updated(self, action: str, tool_meta: dict[str, Any]) -> None:
        if self._bus is None or not hasattr(self._bus, "emit_nowait"):
            return
        try:
            self._bus.emit_nowait(
                Event(
                    topic="forge.tool.updated",
                    payload={
                        "action": action,
                        "name": tool_meta.get("name"),
                        "slug": tool_meta.get("slug"),
                        "enabled": tool_meta.get("enabled", True),
                        "call_count": tool_meta.get("call_count", 0),
                        "error_count": tool_meta.get("error_count", 0),
                    },
                    source="tool_forge",
                    priority=Priority.NORMAL,
                )
            )
        except Exception:
            pass

    def _resolve_slug_unlocked(self, name: str) -> str | None:
        raw = str(name or "").strip().lower()
        if raw in self._meta:
            return raw
        norm = _normalize_tool_slug(raw)
        if norm in self._meta:
            return norm
        for slug, item in self._meta.items():
            if str(item.get("name", "")).lower() == raw:
                return slug
        return None

    def _record_invocation(self, slug: str, ok: bool, elapsed_ms: float) -> None:
        with self._lock:
            rec = self._meta.get(slug)
            if rec is not None:
                prev_calls = int(rec.get("call_count") or 0)
                prev_avg = float(rec.get("avg_ms") or 0.0)
                new_calls = prev_calls + 1
                rec["call_count"] = new_calls
                if not ok:
                    rec["error_count"] = int(rec.get("error_count") or 0) + 1
                rec["avg_ms"] = round(((prev_avg * prev_calls) + elapsed_ms) / new_calls, 2)
                rec["last_called_at"] = time.time()
                try:
                    self._save_metadata_unlocked()
                except Exception:
                    pass

    def _hot_register_unlocked(self, slug: str, meta: dict[str, Any]) -> bool:
        if self._registry is None:
            return False
        mod_path = self._module_path_for(slug, meta)
        return hot_register_forged_tool(
            self._registry,
            slug,
            meta,
            mod_path,
            on_invocation=self._record_invocation,
        )

    def register_skill(
        self,
        name: str,
        description: str,
        code: str,
        *,
        parameters: Mapping[str, Any] | None = None,
        test_cases: Sequence[Mapping[str, Any]] | None = None,
        workspace_root: Path | None = None,
        test_code: str = "",
        tier: str = "SAFE_WRITE",
        overwrite: bool = True,
        require_non_echo: bool = True,
    ) -> dict[str, Any]:
        """Verify a skill with varying inputs via behavioral_compiler before finalizing registration."""
        safety_check = safety_sibling.validate_rule(description, context="register_skill", code=code)
        if safety_check["blocked"]:
            return {"ok": False, "stage": "safety_veto", "error": safety_check["reason"], "safety_check": safety_check}
        verification = behavioral_compiler.verify_skill_execution(
            code,
            parameters=parameters,
            test_cases=test_cases,
            workspace_root=workspace_root,
            require_non_echo=require_non_echo,
        )
        if not verification.get("ok"):
            return {
                "ok": False,
                "stage": str(verification.get("stage") or "behavioral_verification"),
                "error": str(verification.get("reason") or "Behavioral skill verification failed."),
                "behavioral_verification": verification,
            }
        res = self.forge_tool(
            name,
            description,
            parameters,
            code,
            workspace_root=workspace_root,
            test_code=test_code,
            test_cases=test_cases,
            verify_behavior=False,
            tier=tier,
            overwrite=overwrite,
        )
        res["behavioral_verification"] = verification
        return res

    def forge_tool(
        self,
        name: str,
        description: str,
        parameters: Mapping[str, Any] | None,
        code: str = "",
        *,
        skill_spec: Mapping[str, Any] | None = None,
        workspace_root: Path | None = None,
        test_code: str = "",
        test_cases: Sequence[Mapping[str, Any]] | None = None,
        verify_behavior: bool = True,
        tier: str = "SAFE_WRITE",
        overwrite: bool = True,
    ) -> dict[str, Any]:
        slug = _normalize_tool_slug(name)
        if not _VALID_NAME_RE.match(slug):
            return {
                "ok": False,
                "stage": "validate",
                "error": f"Invalid tool name {name!r}; must match ^[a-z][a-z0-9_]{{1,48}}$.",
            }
        compiler_mode = "raw_python"
        raw_code = str(code or "")
        raw_params: Mapping[str, Any] | None = parameters if isinstance(parameters, Mapping) else None
        reg_name = str(name).strip().lower()
        if not reg_name.startswith("forged_"):
            reg_name = f"forged_{slug}"
        eff_tier = _parse_tier(tier)
        eff_desc = str(description or f"Forged tool {reg_name}").strip()
        safety_check = safety_sibling.validate_rule(eff_desc, context="forge_tool", code=raw_code)
        if safety_check["blocked"]:
            return {"ok": False, "stage": "safety_veto", "error": safety_check["reason"], "safety_check": safety_check}

        bench: dict[str, Any] | None = None
        ast_synth_meta: dict[str, Any] | None = None
        if verify_behavior or not raw_code.strip():
            compiled = ast_synthesis_compiler.synthesize_and_verify_variants(
                reg_name,
                eff_desc,
                code=raw_code,
                skill_spec=skill_spec,
                parameters=raw_params,
                test_cases=test_cases,
                workspace_root=workspace_root,
                verify_behavior=verify_behavior,
            )
            bench = compiled.get("forge_bench")
            if not compiled.get("ok"):
                return {
                    "ok": False,
                    "stage": str(compiled.get("stage") or "forge_bench"),
                    "error": str(compiled.get("reason") or "Behavioral verification failed."),
                    "stdout": str(compiled.get("stdout") or ""),
                    "stderr": str(compiled.get("stderr") or ""),
                    "results": list(compiled.get("results") or ()),
                    "forge_bench": bench,
                    "compiler_mode": str(compiled.get("compiler_mode") or compiler_mode),
                    "variants": list(compiled.get("variants") or ()),
                }
            raw_code = str(compiled.get("source") or raw_code)
            if compiled.get("parameters"):
                raw_params = compiled.get("parameters")
            compiler_mode = str(compiled.get("compiler_mode") or compiler_mode)
            if verify_behavior:
                ast_synth_meta = {
                    "best_variant": compiled.get("best_variant"),
                    "verified_count": int(compiled.get("verified_count") or 0),
                    "call_graph_context": compiled.get("call_graph_context"),
                }
        ok_ast, ast_err = _validate_tool_source(raw_code)
        if not ok_ast:
            return {"ok": False, "stage": "syntax", "error": ast_err}

        eff_params = normalize_openai_schema(raw_params if isinstance(raw_params, Mapping) else {"type": "object", "properties": {}})

        with self._lock:
            if not overwrite and slug in self._meta:
                return {"ok": False, "stage": "exists", "error": f"Forged tool '{slug}' already exists (set overwrite=true)."}

            self._forged_dir.mkdir(parents=True, exist_ok=True)
            mod_path = self._forged_dir / f"{slug}.py"
            prev_bytes = mod_path.read_bytes() if mod_path.is_file() else None
            full_source = _build_module_source(
                slug=slug,
                registered_name=reg_name,
                description=eff_desc,
                parameters=eff_params,
                tier=eff_tier,
                user_code=raw_code,
            )
            mod_path.write_text(full_source, encoding="utf-8")

            ok_test, stdout, stderr = _run_isolated_verification(mod_path, test_code=test_code)
            if not ok_test:
                # Rollback disk file so broken code is never persisted or registered
                if prev_bytes is not None:
                    mod_path.write_bytes(prev_bytes)
                else:
                    try:
                        mod_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return {
                    "ok": False,
                    "stage": "test",
                    "error": f"Self-test failed for forged tool '{slug}'.",
                    "stdout": stdout[-2000:],
                    "traceback": stderr[-3000:],
                }

            now = time.time()
            existing = self._meta.get(slug, {})
            meta: dict[str, Any] = {
                "slug": slug,
                "name": reg_name,
                "description": eff_desc,
                "parameters": eff_params,
                "tier": eff_tier.value,
                "enabled": True,
                "created_at": existing.get("created_at", now),
                "updated_at": now,
                "call_count": int(existing.get("call_count", 0)),
                "error_count": int(existing.get("error_count", 0)),
                "avg_ms": float(existing.get("avg_ms", 0.0)),
                "test_code": str(test_code or ""),
                "file_path": str(mod_path),
            }
            try:
                self._hot_register_unlocked(slug, meta)
            except Exception as exc:
                if prev_bytes is not None:
                    mod_path.write_bytes(prev_bytes)
                else:
                    mod_path.unlink(missing_ok=True)
                return {"ok": False, "stage": "load", "error": f"Hot-load failed: {exc}"}

            self._meta[slug] = meta
            self._save_metadata_unlocked()
            self._emit_updated("forged", meta)
            out: dict[str, Any] = {
                "ok": True,
                "tool": dict(meta),
                "test_output": stdout,
                "compiler_mode": compiler_mode,
            }
            if bench is not None:
                out["forge_bench"] = bench
            if ast_synth_meta is not None:
                out["ast_synthesis"] = ast_synth_meta
            return out

    def load_all(self) -> dict[str, Any]:
        """Auto-load all enabled persisted forged tools into ToolRegistry on boot."""
        loaded: list[str] = []
        failed: dict[str, str] = {}
        with self._lock:
            self._load_metadata_unlocked()
            for slug, meta in list(self._meta.items()):
                if not bool(meta.get("enabled", True)):
                    continue
                try:
                    if self._hot_register_unlocked(slug, meta):
                        loaded.append(str(meta.get("name") or slug))
                except Exception as exc:
                    failed[slug] = str(exc)
                    logger.warning("Failed auto-loading forged tool %s: %s", slug, exc)
        return {"ok": True, "loaded": loaded, "failed": failed, "count": len(loaded)}

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            self._load_metadata_unlocked()
            out = [dict(v) for v in self._meta.values()]
            out.sort(key=lambda item: float(item.get("created_at", 0.0)), reverse=True)
            return out

    def get_tool(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            self._load_metadata_unlocked()
            slug = self._resolve_slug_unlocked(name)
            if slug is None:
                return None
            meta = dict(self._meta[slug])
            mod_path = self._module_path_for(slug, meta)
            meta["code"] = mod_path.read_text(encoding="utf-8") if mod_path.is_file() else ""
            return meta

    def test_tool(self, name: str, *, test_code: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._load_metadata_unlocked()
            slug = self._resolve_slug_unlocked(name)
            if slug is None:
                return {"ok": False, "error": f"Forged tool not found: {name!r}"}
            mod_path = self._module_path_for(slug, self._meta[slug])
            if not mod_path.is_file():
                return {"ok": False, "error": f"Source file missing: {mod_path}"}
            eff_test = str(self._meta[slug].get("test_code") or "") if test_code is None else str(test_code)
        ok, stdout, stderr = _run_isolated_verification(mod_path, test_code=eff_test)
        return {"ok": ok, "slug": slug, "stdout": stdout[-2000:], "traceback": stderr[-3000:]}

    def toggle_tool(self, name: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._load_metadata_unlocked()
            slug = self._resolve_slug_unlocked(name)
            if slug is None:
                return {"ok": False, "error": f"Forged tool not found: {name!r}"}
            meta = self._meta[slug]
            reg_name = str(meta.get("name") or f"forged_{slug}")
            want = bool(enabled)
            meta["enabled"] = want
            meta["updated_at"] = time.time()
            if self._registry is not None:
                if want:
                    self._hot_register_unlocked(slug, meta)
                else:
                    self._registry.unregister(reg_name)
            self._save_metadata_unlocked()
            self._emit_updated("toggled", meta)
            return {"ok": True, "tool": dict(meta)}

    def delete_tool(self, name: str) -> bool:
        with self._lock:
            self._load_metadata_unlocked()
            slug = self._resolve_slug_unlocked(name)
            if slug is None:
                return False
            meta = self._meta.pop(slug)
            reg_name = str(meta.get("name") or f"forged_{slug}")
            if self._registry is not None:
                self._registry.unregister(reg_name)
            mod_path = self._forged_dir / f"{slug}.py"
            try:
                mod_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._save_metadata_unlocked()
            self._emit_updated("deleted", meta)
            return True


def get_tool_forge() -> ToolForge:
    return _sibling_get_tool_forge(ToolForge)


def register_forge_tools(
    registry: ToolRegistry,
    forge: ToolForge | None = None,
    *,
    registration_rule: str = "",
) -> ToolForge:
    """Register `forge_tool` and `forge_manage` into ToolRegistry and bind the forge."""
    eng = forge or get_tool_forge()
    return eng.register_forge_tools(registry, registration_rule=registration_rule)
