from __future__ import annotations

import ast
import asyncio
import difflib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_NORMALIZE_RE = re.compile(r"[-_.]+")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def normalize_dist_name(name: str) -> str:
    return _NORMALIZE_RE.sub("-", str(name or "").strip()).lower()


def _probe_venv_dir(base: Path) -> Path | None:
    if not base.is_dir():
        return None
    try:
        if base.name.lower() == "site-packages" or any(p.name.endswith(".dist-info") for p in base.iterdir()):
            return base
    except OSError:
        return None
    for rel in ("Lib/site-packages", "lib/site-packages"):
        if (cand := base / rel).is_dir():
            return cand
    lib_dir = base / "lib"
    if lib_dir.is_dir():
        for cand in sorted(lib_dir.glob("python*/site-packages"), key=lambda p: p.parent.name, reverse=True):
            if cand.is_dir():
                return cand
    return None


def find_site_packages(venv_or_root: str | Path | None = None) -> Path | None:
    if venv_or_root is not None and str(venv_or_root).strip():
        resolved = Path(os.path.expandvars(os.path.expanduser(str(venv_or_root).strip()))).resolve(strict=False)
        for base in (resolved, resolved / ".venv", resolved / "venv"):
            if (found := _probe_venv_dir(base)) is not None:
                return found
        return None
    cwd = Path.cwd()
    for base in (cwd / ".venv", cwd / "venv", Path(sys.prefix)):
        if (found := _probe_venv_dir(base)) is not None:
            return found
    return None


def _infer_top_level(dist_info_dir: Path) -> list[str]:
    tl_file = dist_info_dir / "top_level.txt"
    if tl_file.is_file():
        try:
            items = [ln.strip() for ln in tl_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip() and not ln.startswith("#")]
            if items:
                return list(dict.fromkeys(items))
        except OSError:
            pass
    rec_file = dist_info_dir / "RECORD"
    if rec_file.is_file():
        inferred: list[str] = []
        try:
            for ln in rec_file.read_text(encoding="utf-8", errors="replace").splitlines()[:400]:
                first = ln.split(",", 1)[0].replace("\\", "/").strip()
                if not first or first.startswith("..") or ".dist-info/" in first or ".data/" in first:
                    continue
                head = first.split("/", 1)[0]
                stem = head[:-4] if head.endswith(".pyi") else (head[:-3] if head.endswith(".py") else head)
                if stem and "." not in stem and stem != "__pycache__" and stem not in inferred:
                    inferred.append(stem)
        except OSError:
            pass
        if inferred:
            return inferred[:12]
    stem = dist_info_dir.name.removesuffix(".dist-info")
    return [stem.split("-", 1)[0]] if stem else []


def read_dist_metadata(dist_info_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"dist_info": dist_info_dir.name, "name": "", "version": "", "summary": ""}
    meta_file = dist_info_dir / "METADATA"
    if meta_file.is_file():
        try:
            text = meta_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        field_map = {"name": "name", "version": "version", "summary": "summary", "requires-python": "requires_python", "home-page": "home_page", "project-url": "project_url"}
        for line in text.splitlines():
            if not line.strip():
                break
            if ":" in line:
                key, val = line.split(":", 1)
                dest = field_map.get(key.strip().lower())
                if dest and val.strip() and not info.get(dest):
                    info[dest] = val.strip()
    if not info["name"]:
        info["name"] = dist_info_dir.name.removesuffix(".dist-info").split("-", 1)[0]
    info["normalized_name"] = normalize_dist_name(info["name"])
    info["top_level"] = _infer_top_level(dist_info_dir)
    return info


def _iter_dist_metadata(site_packages: Path) -> list[dict[str, Any]]:
    try:
        return [read_dist_metadata(d) for d in sorted(site_packages.iterdir()) if d.is_dir() and d.name.endswith(".dist-info")]
    except OSError:
        return []


def list_installed_packages(site_packages: Path, *, query: str = "", limit: int = 80) -> list[dict[str, Any]]:
    q = str(query or "").strip().lower()
    items = _iter_dist_metadata(site_packages)
    if q:
        q_norm = normalize_dist_name(q)
        items = [m for m in items if q in m["name"].lower() or q_norm in m["normalized_name"] or q in m["summary"].lower() or any(q in t.lower() for t in m["top_level"])]
    items.sort(key=lambda m: m["normalized_name"])
    return items[: max(1, min(300, int(limit)))]


def _has_extension_artifact(parent: Path, name: str) -> bool:
    if not parent.is_dir():
        return False
    low_name = name.lower()
    try:
        return any(
            e.is_file() and (e.name.lower() in (f"{low_name}.pyd", f"{low_name}.so") or (e.name.lower().startswith(f"{low_name}.") and e.name.lower().endswith((".pyd", ".so"))))
            for e in parent.iterdir()
        )
    except OSError:
        return False


def _resolve_module_source(site_packages: Path, package: str, dist_meta: dict[str, Any] | None) -> tuple[Path | None, bool]:
    raw = str(package or "").strip()
    if not raw or "\\" in raw or "/" in raw or ".." in raw:
        return None, False
    parts = raw.split(".")
    if any(not p or not _IDENT_RE.match(p) for p in parts):
        return None, False
    candidates: list[list[str]] = [parts]
    if (underscored := [p.replace("-", "_") for p in parts]) != parts:
        candidates.append(underscored)
    if len(parts) == 1 and dist_meta:
        candidates.extend([t] for raw_t in dist_meta.get("top_level") or () if (t := str(raw_t).strip()) and _IDENT_RE.match(t) and [t] not in candidates)
    found_ext = False
    for cand in candidates:
        rel_dir = site_packages.joinpath(*cand)
        for init_name in ("__init__.py", "__init__.pyi"):
            if (cand_init := rel_dir / init_name).is_file():
                return cand_init, False
        parent = site_packages.joinpath(*cand[:-1]) if len(cand) > 1 else site_packages
        for suffix in (".py", ".pyi"):
            if (cand_file := parent / f"{cand[-1]}{suffix}").is_file():
                return cand_file, False
        found_ext = found_ext or _has_extension_artifact(parent, cand[-1]) or _has_extension_artifact(rel_dir, "__init__")
    return None, found_ext


def _safe_unparse(node: ast.AST | None, default: str = "") -> str:
    if node is None:
        return default
    try:
        return ast.unparse(node)
    except Exception:
        return default


def _trunc_doc(text: str | None, max_chars: int) -> str:
    cleaned = (text or "").strip()
    return cleaned if len(cleaned) <= max_chars else cleaned[: max(20, max_chars - 3)].rstrip() + "..."


def _extract_func(node: ast.FunctionDef | ast.AsyncFunctionDef, max_doc_chars: int) -> dict[str, Any]:
    ret = f" -> {_safe_unparse(node.returns)}" if node.returns is not None else ""
    return {
        "name": node.name,
        "kind": "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function",
        "signature": f"({_safe_unparse(node.args, '...')}){ret}",
        "decorators": [d for dec in node.decorator_list if (d := _safe_unparse(dec))],
        "doc": _trunc_doc(ast.get_docstring(node), max_doc_chars),
        "lineno": node.lineno,
    }


def extract_ast_api(source_path: Path, *, symbol: str = "", include_private: bool = False, max_symbols: int = 80, max_doc_chars: int = 400) -> dict[str, Any]:
    tree = ast.parse(source_path.read_text(encoding="utf-8", errors="replace"), filename=str(source_path))
    sym_low = str(symbol or "").strip().lower()
    cls_part, _, meth_part = sym_low.partition(".") if "." in sym_low else ("", "", "")
    symbols: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (not include_private and node.name.startswith("_") and not sym_low) or (sym_low and (cls_part or sym_low not in node.name.lower())):
                continue
            symbols.append(_extract_func(node, max_doc_chars))
        elif isinstance(node, ast.ClassDef):
            if not include_private and node.name.startswith("_") and not sym_low:
                continue
            methods = [
                _extract_func(item, max_doc_chars)
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (include_private or not item.name.startswith("_") or item.name in ("__init__", "__call__") or sym_low)
                and (
                    (node.name.lower() == cls_part and meth_part in item.name.lower())
                    if (cls_part and meth_part)
                    else (not sym_low or sym_low in node.name.lower() or sym_low in item.name.lower())
                )
            ]
            if sym_low and ((cls_part and not methods) or (not cls_part and sym_low not in node.name.lower() and not methods)):
                continue
            symbols.append({"name": node.name, "kind": "class", "bases": [b for base in node.bases if (b := _safe_unparse(base))], "doc": _trunc_doc(ast.get_docstring(node), max_doc_chars), "lineno": node.lineno, "methods": methods})
    limit = max(1, min(300, int(max_symbols)))
    return {"module_doc": _trunc_doc(ast.get_docstring(tree), max_doc_chars), "symbols": symbols[:limit], "truncated": len(symbols) > limit}


def resolve_package_source(site_packages: Path, package: str) -> tuple[Path | None, bool, dict[str, Any] | None]:
    """Resolve a distribution or dotted module name to its source file and dist-info metadata."""
    pkg = str(package or "").strip()
    dists = _iter_dist_metadata(site_packages)
    top_seg = pkg.split(".", 1)[0]
    norms = (normalize_dist_name(pkg), normalize_dist_name(top_seg))
    dist_meta = next((m for m in dists if m["normalized_name"] in norms), None) or next(
        (m for m in dists if any(t.lower() == top_seg.lower() for t in m["top_level"])),
        None,
    )
    source_path, ext_only = _resolve_module_source(site_packages, pkg, dist_meta)
    return source_path, ext_only, dist_meta


def introspect_venv(*, package: str = "", symbol: str = "", mode: str = "auto", venv_path: str | Path | None = None, include_private: bool = False, limit: int = 80, max_doc_chars: int = 400) -> dict[str, Any]:
    site_packages = find_site_packages(venv_path)
    if site_packages is None:
        return {"ok": False, "found": False, "error": f"Could not locate site-packages from {venv_path or 'cwd/sys.prefix'}."}
    pkg, eff_mode = str(package or "").strip(), str(mode or "auto").strip().lower()
    if eff_mode == "list" or (eff_mode == "auto" and not pkg):
        pkgs = list_installed_packages(site_packages, query=pkg, limit=limit)
        return {"ok": True, "mode": "list", "site_packages": str(site_packages), "count": len(pkgs), "packages": pkgs}
    source_path, ext_only, dist_meta = resolve_package_source(site_packages, pkg)
    if source_path is None:
        dists = _iter_dist_metadata(site_packages)
        if ext_only or dist_meta is not None:
            return {"ok": True, "mode": "inspect", "found": True, "package": pkg, "site_packages": str(site_packages), "extension_only": True, "metadata": dist_meta, "symbols": []}
        pool = list(dict.fromkeys([m["name"] for m in dists] + [t for m in dists for t in m["top_level"]]))
        return {"ok": False, "found": False, "package": pkg, "site_packages": str(site_packages), "error": f"Package or module {pkg!r} not found in {site_packages}.", "suggestions": difflib.get_close_matches(pkg, pool, n=5, cutoff=0.45)}
    try:
        api = extract_ast_api(source_path, symbol=symbol, include_private=include_private, max_symbols=limit, max_doc_chars=max_doc_chars)
    except (OSError, SyntaxError) as exc:
        return {"ok": False, "found": True, "package": pkg, "source_file": str(source_path), "error": f"AST parse failed: {exc}"}
    return {"ok": True, "mode": "inspect", "found": True, "package": pkg, "site_packages": str(site_packages), "source_file": str(source_path), "extension_only": False, "metadata": dist_meta, **api}


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(minimum, min(maximum, int(val)))
    except (TypeError, ValueError):
        return default


async def _handle_venv_introspect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_venv = args.get("venv_path")
    venv_path: str | Path | None = raw_venv.strip() if isinstance(raw_venv, str) and raw_venv.strip() else None
    if venv_path is None and ctx.workspace_manager is not None:
        try:
            _, venv_path = ctx.workspace_manager.resolve_workspace(args.get("workspace"), state=ctx.state)
        except Exception:
            venv_path = None
    data = await asyncio.to_thread(
        introspect_venv,
        package=str(args.get("package") or ""),
        symbol=str(args.get("symbol") or ""),
        mode=str(args.get("mode") or "auto"),
        venv_path=venv_path,
        include_private=bool(args.get("include_private")),
        limit=_clamp_int(args.get("limit"), default=80, minimum=1, maximum=300),
        max_doc_chars=_clamp_int(args.get("max_doc_chars"), default=400, minimum=80, maximum=2000),
    )
    ok = bool(data.get("ok"))
    label = str(args.get("package") or data.get("mode") or "venv")
    extra = f" ({len(data.get('symbols', []))} symbol(s))" if data.get("mode") == "inspect" and ok else ""
    return ToolResult(ok=ok, output=json.dumps(data, ensure_ascii=False), summary=f"venv_introspect ({data.get('mode', 'inspect')}): {label}{extra}", is_dev_tool=True)


def register_venv_introspect_tool(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="venv_introspect",
            description="Read-only AST & dist-info METADATA introspector for installed .venv Python packages. Lists installed packages or extracts exact function/class signatures and docstrings without importing or executing package code.",
            parameters={
                "type": "object",
                "properties": {
                    "package": {"type": ["string", "null"], "description": "Distribution name or dotted module (e.g. 'requests', 'httpx.Client'). Omit to list installed packages."},
                    "symbol": {"type": ["string", "null"], "description": "Optional symbol or 'Class.method' filter."},
                    "mode": {"type": ["string", "null"], "enum": ["auto", "list", "inspect", None], "description": "Operation mode (default 'auto')."},
                    "venv_path": {"type": ["string", "null"], "description": "Optional .venv path, project root, or site-packages directory."},
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias when resolving project .venv."},
                    "include_private": {"type": ["boolean", "null"], "description": "Include _-prefixed symbols (default false)."},
                    "limit": {"type": ["integer", "null"], "description": "Max packages or symbols to return (1..300, default 80)."},
                    "max_doc_chars": {"type": ["integer", "null"], "description": "Max characters per docstring (80..2000, default 400)."},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_venv_introspect,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="venv_introspector",
        )
    )
