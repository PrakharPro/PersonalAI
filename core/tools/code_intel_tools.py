from __future__ import annotations

import ast
import asyncio
import fnmatch
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
from typing import Any, Final

from core.cognition import autofix_synthesizer
from core.tools import ast_call_graph_lab_bench
from core.tools.code_graph import query_code_graph
from core.tools.dev_tools import _resolve_workspace_and_manager
from core.tools.lab_bench import LabContainmentError
from core.tools.python_interpreter import register_lab_bench_tool
from core.tools import venv_introspector
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    WorkspaceAmbiguityError,
    WorkspaceSecurityError,
    build_subprocess_env,
    hidden_window_creationflags,
    resolve_console_python,
)

_IGNORED_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".rsi_worktrees",
        ".subagent_worktrees",
    }
)

_TS_JS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:(class|interface|type|enum|function)\s+([A-Za-z_$][A-Za-z0-9_$]*)|"
    r"(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)\s*=>|function\b))",
)
_RUST_SYMBOL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait|impl|mod)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_GO_SYMBOL_RE = re.compile(
    r"^\s*(?:func\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)|type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface))"
)
_GD_SYMBOL_RE = re.compile(r"^\s*(?:static\s+)?(func|class|signal)\s+([A-Za-z_][A-Za-z0-9_]*)")
_CS_JAVA_SYMBOL_RE = re.compile(
    r"^\s*(?:public|private|protected|internal|static|abstract|sealed|final|async|\s)+"
    r"(?:(class|interface|enum|record|struct)\s+([A-Za-z_][A-Za-z0-9_]*))"
)
_SUPPORTED_SYMBOL_EXTS: Final[frozenset[str]] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".gd", ".cs", ".java"}
)


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


async def _resolve_search_root(args: dict[str, Any], ctx: ToolContext) -> tuple[Path, str]:
    raw_path = args.get("path")
    ws_arg = args.get("workspace")
    if isinstance(raw_path, str) and raw_path.strip():
        cand = Path(os.path.expandvars(os.path.expanduser(raw_path.strip())))
        if cand.is_absolute():
            resolved = cand.resolve(strict=False)
            if not resolved.exists():
                raise FileNotFoundError(f"Path not found: {resolved}")
            return resolved, str(resolved)
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, _root, target = mgr.resolve_safe_path(eff_ws, raw_path.strip(), state=ctx.state, must_exist=True)
        return target, alias
    mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
    alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
    return root, alias


async def _run_rg_search(
    root: Path,
    *,
    pattern: str,
    file_glob: str | None,
    fixed_strings: bool,
    case_sensitive: bool,
    context_lines: int,
    output_mode: str,
    max_hits: int,
) -> list[dict[str, Any]] | None:
    rg_bin = shutil.which("rg")
    if not rg_bin:
        return None
    cmd = [rg_bin, "--json", "--no-heading", "--hidden"]
    for d in sorted(_IGNORED_DIRS):
        cmd.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
    if fixed_strings:
        cmd.append("-F")
    if not case_sensitive:
        cmd.append("-i")
    if context_lines > 0 and output_mode == "content":
        cmd.extend(["-C", str(context_lines)])
    if file_glob:
        cmd.extend(["--glob", file_glob])
    cmd.extend(["-e", pattern, str(root)])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(root if root.is_dir() else root.parent),
        env=build_subprocess_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_window_creationflags(),
    )
    try:
        out_b, _err_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return None
    if proc.returncode not in (0, 1):
        return None

    hits: list[dict[str, Any]] = []
    file_counts: dict[str, int] = {}
    base_dir = root if root.is_dir() else root.parent

    # Track buffered before-context and active hit needing after-context when context_lines > 0
    before_ctx: dict[str, list[tuple[int, str]]] = {}
    pending_after: tuple[dict[str, Any], str, int] | None = None

    for raw_ln in (out_b or b"").decode("utf-8", errors="replace").splitlines():
        if not raw_ln.strip():
            continue
        try:
            ev = json.loads(raw_ln)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev_type not in ("match", "context"):
            if ev_type == "end":
                before_ctx.clear()
                pending_after = None
            continue
        data = ev.get("data") or {}
        path_text = str((data.get("path") or {}).get("text") or "").strip()
        if not path_text:
            continue
        fpath = Path(path_text)
        if not fpath.is_absolute():
            fpath = (base_dir / fpath).resolve(strict=False)
        try:
            rel = fpath.relative_to(base_dir).as_posix()
        except ValueError:
            rel = fpath.as_posix()

        line_no = int(data.get("line_number") or 0)
        line_text = str((data.get("lines") or {}).get("text") or "").rstrip("\r\n")

        if ev_type == "context":
            if context_lines > 0 and output_mode == "content":
                if pending_after is not None and pending_after[1] == rel and line_no <= pending_after[2]:
                    pending_after[0].setdefault("context", []).append(f"{line_no}: {line_text[:240]}")
                buf = before_ctx.setdefault(rel, [])
                buf.append((line_no, line_text))
                if len(buf) > context_lines:
                    del buf[:-context_lines]
            continue

        file_counts[rel] = file_counts.get(rel, 0) + 1
        if output_mode == "content":
            if len(hits) >= max_hits:
                continue
            hit_obj: dict[str, Any] = {"rel_path": rel, "line": line_no, "text": line_text[:300]}
            if context_lines > 0:
                ctx_list = [
                    f"{c_ln}: {c_txt[:240]}"
                    for c_ln, c_txt in before_ctx.get(rel, [])
                    if line_no - context_lines <= c_ln < line_no
                ]
                ctx_list.append(f"{line_no}: {line_text[:240]}")
                hit_obj["context"] = ctx_list
                pending_after = (hit_obj, rel, line_no + context_lines)
                before_ctx[rel] = [(line_no, line_text)]
            hits.append(hit_obj)

    if output_mode == "files_with_matches":
        return [{"rel_path": rel} for rel in list(file_counts.keys())[:max_hits]]
    if output_mode == "count":
        return [{"rel_path": rel, "count": cnt} for rel, cnt in list(file_counts.items())[:max_hits]]
    return hits


def _python_regex_search(
    root: Path,
    *,
    pattern: str,
    file_glob: str | None,
    fixed_strings: bool,
    case_sensitive: bool,
    context_lines: int,
    output_mode: str,
    max_hits: int,
) -> list[dict[str, Any]]:
    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(re.escape(pattern) if fixed_strings else pattern, flags=flags)
    files: list[Path] = []
    base_dir = root if root.is_dir() else root.parent
    if root.is_file():
        files = [root]
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(base_dir).as_posix()
                if file_glob and not (
                    fnmatch.fnmatchcase(fname.lower(), file_glob.lower())
                    or fnmatch.fnmatchcase(rel.lower(), file_glob.lower())
                ):
                    continue
                files.append(fpath)

    hits: list[dict[str, Any]] = []
    for fpath in files:
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if len(raw) > 2_000_000 or b"\x00" in raw[:4096]:
            continue
        lines = raw.decode("utf-8", errors="replace").splitlines()
        rel = fpath.relative_to(base_dir).as_posix()
        match_indices = [idx for idx, ln in enumerate(lines) if regex.search(ln)]
        if not match_indices:
            continue
        if output_mode == "files_with_matches":
            hits.append({"rel_path": rel})
            if len(hits) >= max_hits:
                break
            continue
        if output_mode == "count":
            hits.append({"rel_path": rel, "count": len(match_indices)})
            if len(hits) >= max_hits:
                break
            continue
        for idx in match_indices:
            entry: dict[str, Any] = {
                "rel_path": rel,
                "line": idx + 1,
                "text": lines[idx][:300],
            }
            if context_lines > 0:
                lo = max(0, idx - context_lines)
                hi = min(len(lines), idx + context_lines + 1)
                entry["context"] = [
                    f"{ln_no}: {lines[ln_no - 1][:240]}" for ln_no in range(lo + 1, hi + 1)
                ]
            hits.append(entry)
            if len(hits) >= max_hits:
                return hits
    return hits


async def _handle_code_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "pattern must not be empty."}), summary="empty pattern", is_dev_tool=True)
    file_glob = str(args.get("file_glob") or "").strip() or None
    fixed_strings = bool(args.get("fixed_strings", False))
    case_sensitive = bool(args.get("case_sensitive", False))
    context_lines = _clamp_int(args.get("context_lines"), default=0, minimum=0, maximum=15)
    output_mode = str(args.get("output_mode") or "content").strip().lower()
    if output_mode not in ("content", "files_with_matches", "count"):
        output_mode = "content"
    max_hits = _clamp_int(args.get("max_hits"), default=80, minimum=1, maximum=300)

    try:
        root, label = await _resolve_search_root(args, ctx)
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError, ValueError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"search blocked: {exc}", is_dev_tool=True)

    engine = "rg"
    hits = await _run_rg_search(
        root,
        pattern=pattern,
        file_glob=file_glob,
        fixed_strings=fixed_strings,
        case_sensitive=case_sensitive,
        context_lines=context_lines,
        output_mode=output_mode,
        max_hits=max_hits,
    )
    if hits is None:
        engine = "python"
        try:
            hits = await asyncio.to_thread(
                _python_regex_search,
                root,
                pattern=pattern,
                file_glob=file_glob,
                fixed_strings=fixed_strings,
                case_sensitive=case_sensitive,
                context_lines=context_lines,
                output_mode=output_mode,
                max_hits=max_hits,
            )
        except re.error as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid regex: {exc}"}), summary="invalid regex", is_dev_tool=True)

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "engine": engine,
                "target": label,
                "output_mode": output_mode,
                "count": len(hits),
                "hits": hits,
            },
            ensure_ascii=False,
        ),
        summary=f"code_search ({engine}): {len(hits)} hit(s)",
        is_dev_tool=True,
    )


def _extract_python_symbols(file_path: Path, rel_path: str) -> list[dict[str, Any]]:
    try:
        src = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(file_path))
    except (OSError, SyntaxError):
        return []
    symbols: list[dict[str, Any]] = []

    def _visit(node: ast.AST, parent: str = "") -> None:
        if isinstance(node, ast.ClassDef):
            name = f"{parent}.{node.name}" if parent else node.name
            bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
            symbols.append(
                {
                    "kind": "class",
                    "name": node.name,
                    "qualname": name,
                    "rel_path": rel_path,
                    "abs_path": str(file_path),
                    "line": int(node.lineno),
                    "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                    "signature": f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
                }
            )
            for child in node.body:
                _visit(child, parent=name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "method" if parent else "function"
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            args_list = [a.arg for a in node.args.args]
            sig = f"{prefix} {node.name}({', '.join(args_list[:8])})"
            symbols.append(
                {
                    "kind": kind,
                    "name": node.name,
                    "qualname": f"{parent}.{node.name}" if parent else node.name,
                    "rel_path": rel_path,
                    "abs_path": str(file_path),
                    "line": int(node.lineno),
                    "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                    "signature": sig,
                }
            )

    for top in tree.body:
        _visit(top)
    return symbols


def _find_brace_end_line(lines: list[str], start_idx: int) -> int:
    depth = 0
    saw_brace = False
    for i in range(start_idx, min(len(lines), start_idx + 400)):
        ln = lines[i]
        opens = ln.count("{")
        closes = ln.count("}")
        if opens > 0:
            saw_brace = True
        depth += opens - closes
        if saw_brace and depth <= 0:
            return i + 1
    return min(len(lines), start_idx + 40)


def _extract_generic_symbols(file_path: Path, rel_path: str) -> list[dict[str, Any]]:
    ext = file_path.suffix.lower()
    if ext == ".py":
        return _extract_python_symbols(file_path, rel_path)
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    symbols: list[dict[str, Any]] = []
    for idx, line in enumerate(lines, start=1):
        kind = ""
        name = ""
        if ext in (".ts", ".tsx", ".js", ".jsx"):
            m = _TS_JS_SYMBOL_RE.match(line)
            if m:
                kind = m.group(1) or "function"
                name = m.group(2) or m.group(3) or ""
        elif ext == ".rs":
            m = _RUST_SYMBOL_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
        elif ext == ".go":
            m = _GO_SYMBOL_RE.match(line)
            if m:
                name = m.group(1) or m.group(2) or ""
                kind = "func" if m.group(1) else "type"
        elif ext == ".gd":
            m = _GD_SYMBOL_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
        elif ext in (".cs", ".java"):
            m = _CS_JAVA_SYMBOL_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
        if name:
            end_ln = _find_brace_end_line(lines, idx - 1) if ext != ".gd" else min(len(lines), idx + 40)
            symbols.append(
                {
                    "kind": kind,
                    "name": name,
                    "qualname": name,
                    "rel_path": rel_path,
                    "abs_path": str(file_path),
                    "line": idx,
                    "end_line": end_ln,
                    "signature": line.strip()[:120],
                }
            )
    return symbols


async def _handle_code_symbols(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mode = str(args.get("mode") or "outline").strip().lower()
    if mode not in ("outline", "definition", "references", "read_symbol"):
        mode = "outline"
    symbol_query = str(args.get("symbol") or "").strip()
    max_results = _clamp_int(args.get("max_results"), default=120, minimum=1, maximum=500)

    try:
        root, label = await _resolve_search_root(args, ctx)
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError, ValueError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"symbols blocked: {exc}", is_dev_tool=True)

    if mode in ("definition", "references", "read_symbol") and not symbol_query:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"symbol is required for mode={mode!r}."}), summary="missing symbol", is_dev_tool=True)

    def _scan_symbols() -> list[dict[str, Any]]:
        base_dir = root if root.is_dir() else root.parent
        candidates: list[Path] = []
        if root.is_file():
            candidates = [root]
        else:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    if fpath.suffix.lower() not in _SUPPORTED_SYMBOL_EXTS:
                        continue
                    candidates.append(fpath)

        if mode == "references":
            ref_re = re.compile(rf"\b{re.escape(symbol_query)}\b")
            refs: list[dict[str, Any]] = []
            for fpath in candidates:
                rel = fpath.relative_to(base_dir).as_posix()
                try:
                    lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for idx, line in enumerate(lines, start=1):
                    if ref_re.search(line):
                        refs.append({"rel_path": rel, "line": idx, "text": line.strip()[:240]})
                        if len(refs) >= max_results:
                            return refs
            return refs

        out: list[dict[str, Any]] = []
        sym_low = symbol_query.lower()
        cap = min(max_results, 10) if mode == "read_symbol" else max_results
        for fpath in candidates:
            rel = fpath.relative_to(base_dir).as_posix()
            for item in _extract_generic_symbols(fpath, rel):
                abs_p = item.pop("abs_path", str(fpath))
                if mode in ("definition", "read_symbol"):
                    if item["name"].lower() != sym_low and item["qualname"].lower() != sym_low:
                        continue
                    if mode == "read_symbol":
                        try:
                            src_lines = Path(abs_p).read_text(encoding="utf-8", errors="replace").splitlines()
                            s_ln = max(1, int(item["line"]))
                            e_ln = min(len(src_lines), max(s_ln, int(item["end_line"])))
                            body = "\n".join(
                                f"{ln_no:5d} | {src_lines[ln_no - 1]}"
                                for ln_no in range(s_ln, min(e_ln, s_ln + 250) + 1)
                            )
                            item["body"] = body
                            item["body_truncated"] = (e_ln - s_ln) > 250
                        except OSError:
                            item["body"] = ""
                out.append(item)
                if len(out) >= cap:
                    return out
        return out

    items = await asyncio.to_thread(_scan_symbols)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "mode": mode, "target": label, "count": len(items), "symbols": items}, ensure_ascii=False),
        summary=f"code_symbols ({mode}): {len(items)} item(s)",
        is_dev_tool=True,
    )


async def _handle_code_diagnostics(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    raw_paths = args.get("paths")
    run_tests = bool(args.get("run_tests", False))
    raw_test_targets = args.get("test_targets")
    timeout_s = max(5.0, min(300.0, float(args.get("timeout_s") or 60.0)))

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"diagnostics blocked: {exc}", is_dev_tool=True)

    target_files: list[Path] = []
    if isinstance(raw_paths, list) and raw_paths:
        for rp in raw_paths[:60]:
            try:
                _, _, resolved = mgr.resolve_safe_path(eff_ws, str(rp), state=ctx.state, must_exist=True)
                if resolved.is_file():
                    target_files.append(resolved)
            except Exception:
                continue
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
            for fname in sorted(filenames):
                if fname.endswith(".py"):
                    target_files.append(Path(dirpath) / fname)
                if len(target_files) >= 150:
                    break
            if len(target_files) >= 150:
                break

    def _syntax_check() -> list[dict[str, Any]]:
        diags: list[dict[str, Any]] = []
        for fpath in target_files:
            if fpath.suffix.lower() != ".py":
                continue
            try:
                rel = fpath.relative_to(root).as_posix()
            except ValueError:
                rel = str(fpath)
            try:
                py_compile.compile(str(fpath), doraise=True)
            except py_compile.PyCompileError as exc:
                lineno = getattr(exc.exc_value, "lineno", 1) or 1
                diags.append({"file": rel, "line": int(lineno), "severity": "error", "source": "py_compile", "message": str(exc.msg)})
        return diags

    diagnostics = await asyncio.to_thread(_syntax_check)

    ruff_bin = shutil.which("ruff")

    def _safe_rel(p: Path) -> str:
        try:
            return str(p.relative_to(root))
        except ValueError:
            return str(p)

    py_targets = [_safe_rel(p) for p in target_files if p.suffix.lower() == ".py"]
    if ruff_bin and py_targets:
        proc = await asyncio.create_subprocess_exec(
            ruff_bin,
            "check",
            "--output-format=json",
            *py_targets[:40],
            cwd=str(root),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=min(30.0, timeout_s))
            parsed = json.loads((out_b or b"[]").decode("utf-8", errors="replace") or "[]")
            if isinstance(parsed, list):
                for item in parsed[:50]:
                    if not isinstance(item, dict):
                        continue
                    loc = item.get("location") or {}
                    diagnostics.append(
                        {
                            "file": str(item.get("filename") or ""),
                            "line": int(loc.get("row") or 1),
                            "severity": "warning",
                            "source": f"ruff:{item.get('code', '')}",
                            "message": str(item.get("message") or ""),
                        }
                    )
        except Exception:
            pass

    test_summary: dict[str, Any] | None = None
    if run_tests:
        py_exe = str(root / ".venv" / "Scripts" / "python.exe")
        if not Path(py_exe).is_file():
            py_exe = str(root / ".venv" / "bin" / "python")
        if not Path(py_exe).is_file():
            py_exe = resolve_console_python()
        t_args = [str(t).strip() for t in (raw_test_targets or []) if str(t).strip()] if isinstance(raw_test_targets, list) else []
        cmd = [py_exe, "-m", "pytest", "-q", "--tb=short", *t_args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(root),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **hidden_window_creationflags(),
        )
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            out_s = (out_b or b"").decode("utf-8", errors="replace")
            rc = int(proc.returncode if proc.returncode is not None else -1)
            test_summary = {"ok": rc == 0, "exit_code": rc, "output_tail": out_s[-6000:]}
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            test_summary = {"ok": False, "exit_code": -1, "output_tail": f"pytest timed out after {timeout_s:.0f}s"}

    has_errors = any(d.get("severity") == "error" for d in diagnostics) or (
        test_summary is not None and not test_summary.get("ok")
    )
    return ToolResult(
        ok=not has_errors,
        output=json.dumps(
            {
                "ok": not has_errors,
                "workspace": alias,
                "checked_files": len(target_files),
                "diagnostic_count": len(diagnostics),
                "diagnostics": diagnostics[:80],
                "test_summary": test_summary,
            },
            ensure_ascii=False,
        ),
        summary=f"diagnostics ({alias}): {len(diagnostics)} issue(s)" + (f", tests={'PASS' if test_summary['ok'] else 'FAIL'}" if test_summary else ""),
        is_dev_tool=True,
    )


async def _handle_code_graph(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mode = str(args.get("mode") or "stats").strip().lower()
    valid_modes = ("who_calls", "callees", "blast_radius", "cochange", "hotspots", "stats")
    if mode not in valid_modes:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid mode: {mode!r}."}), summary="invalid code_graph mode", is_dev_tool=True)
    target = str(args.get("target") or "").strip()
    if mode in ("who_calls", "callees", "blast_radius", "cochange") and not target:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"target is required for mode={mode!r}."}), summary="missing target", is_dev_tool=True)
    max_hops = _clamp_int(args.get("max_hops"), default=3, minimum=1, maximum=6)
    limit = _clamp_int(args.get("limit"), default=40, minimum=1, maximum=200)
    max_commits = _clamp_int(args.get("max_commits"), default=200, minimum=10, maximum=1000)

    raw_path = args.get("path")
    workspace = args.get("workspace")
    try:
        if isinstance(raw_path, str) and raw_path.strip():
            cand = Path(os.path.expandvars(os.path.expanduser(raw_path.strip())))
            if cand.is_absolute():
                resolved = cand.resolve(strict=False)
                if not resolved.exists():
                    raise FileNotFoundError(f"Path not found: {resolved}")
                scan_root = resolved.parent if resolved.is_file() else resolved
                label = str(scan_root)
            else:
                mgr, eff_ws = await _resolve_workspace_and_manager(workspace, ctx)
                alias, _root, resolved = mgr.resolve_safe_path(eff_ws, raw_path.strip(), state=ctx.state, must_exist=True)
                scan_root = resolved.parent if resolved.is_file() else resolved
                label = f"{alias}:{raw_path.strip()}"
        elif isinstance(workspace, str) and workspace.strip():
            mgr, eff_ws = await _resolve_workspace_and_manager(workspace, ctx)
            alias, ws_root = mgr.resolve_workspace(eff_ws, state=ctx.state)
            scan_root, label = ws_root, alias
        else:
            root, label = await _resolve_search_root(args, ctx)
            scan_root = root.parent if root.is_file() else root
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError, ValueError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"code_graph blocked: {exc}", is_dev_tool=True)

    data = await asyncio.to_thread(
        query_code_graph,
        scan_root,
        mode=mode,
        target=target,
        max_hops=max_hops,
        limit=limit,
        max_commits=max_commits,
    )
    data["scan_root"] = str(scan_root)
    data["target_root"] = label
    return ToolResult(
        ok=True,
        output=json.dumps(data, ensure_ascii=False),
        summary=f"code_graph ({mode}): {target or label}",
        is_dev_tool=True,
    )


def register_code_intel_tools(registry: ToolRegistry) -> None:
    """Register ripgrep code search, AST symbol navigation/body extraction, and diagnostics tools."""
    registry.register(
        ToolSpec(
            name="code_search",
            description=(
                "Fast ripgrep-accelerated regex or literal code search across any workspace or directory. "
                "Supports file_glob, context_lines (before/after context), case sensitivity, and output_mode ('content', 'files_with_matches', 'count')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex or literal search pattern."},
                    "path": {"type": ["string", "null"], "description": "Optional directory or file path."},
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
                    "file_glob": {"type": ["string", "null"], "description": "Optional glob filter (e.g. '*.py', '*.tsx')."},
                    "fixed_strings": {"type": ["boolean", "null"], "description": "Treat pattern as literal string instead of regex."},
                    "case_sensitive": {"type": ["boolean", "null"], "description": "Case-sensitive search (default false)."},
                    "context_lines": {"type": ["integer", "null"], "description": "Context lines around matches (0..15)."},
                    "output_mode": {"type": ["string", "null"], "enum": ["content", "files_with_matches", "count", None]},
                    "max_hits": {"type": ["integer", "null"], "description": "Max hits to return (1..300, default 80)."},
                },
                "required": ["pattern"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_search,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="code_intel",
        )
    )
    registry.register(
        ToolSpec(
            name="code_symbols",
            description=(
                "AST/structural symbol navigator for Python, TypeScript/JS, Rust, Go, C#/Java, and GDScript. "
                "Modes: 'outline' (file/dir symbol map), 'definition' (find symbol definition), 'read_symbol' (fetch full AST function/class body), 'references' (find usages)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": ["string", "null"], "enum": ["outline", "definition", "read_symbol", "references", None]},
                    "path": {"type": ["string", "null"], "description": "Optional file or directory path."},
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
                    "symbol": {"type": ["string", "null"], "description": "Symbol name (required for definition/read_symbol/references)."},
                    "max_results": {"type": ["integer", "null"], "description": "Max items (1..500, default 120)."},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_symbols,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="code_intel",
        )
    )
    registry.register(
        ToolSpec(
            name="code_diagnostics",
            description=(
                "Run fast static diagnostics (Python py_compile + ruff if installed) and optional targeted pytest checks "
                "with full user environment, returning structured file:line diagnostics."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional relative file paths to check.",
                    },
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
                    "run_tests": {"type": ["boolean", "null"], "description": "Also execute targeted pytest."},
                    "test_targets": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional pytest file/node targets when run_tests=true.",
                    },
                    "timeout_s": {"type": ["number", "null"], "description": "Timeout in seconds (default 60)."},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_diagnostics,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="code_intel",
        )
    )
    registry.register(
        ToolSpec(
            name="code_graph",
            description=(
                "Persistent SQLite Python AST call graph and git co-change hotspot index with incremental mtime refresh. "
                "Modes: 'who_calls', 'callees', 'blast_radius', 'cochange', 'hotspots', 'stats'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["who_calls", "callees", "blast_radius", "cochange", "hotspots", "stats"],
                        "description": "Graph query mode.",
                    },
                    "target": {
                        "type": ["string", "null"],
                        "description": "Symbol name or qualname (who_calls/callees), relative file path (cochange), or either (blast_radius).",
                    },
                    "path": {"type": ["string", "null"], "description": "Optional repository root directory."},
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
                    "max_hops": {"type": ["integer", "null"], "description": "Max traversal hops (1..6, default 3)."},
                    "limit": {"type": ["integer", "null"], "description": "Max rows/results (1..200, default 40)."},
                    "max_commits": {"type": ["integer", "null"], "description": "Recent git commits to index (10..1000, default 200)."},
                },
                "required": ["mode"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_graph,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="code_intel",
        )
    )
    register_lab_bench_tool(registry)
    venv_introspector.register_venv_introspect_tool(registry)

    async def _handle_code_graph_lab_bench(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            root, label = await _resolve_search_root(args, ctx)
            res = await asyncio.to_thread(
                ast_call_graph_lab_bench.run_code_graph_experiment,
                root.parent if root.is_file() else root,
                mode=str(args.get("mode") or "who_calls"), target=str(args.get("target") or ""),
                lab_mode=str(args.get("lab_mode") or "profile"),
                lab_params=args.get("lab_params") if isinstance(args.get("lab_params"), dict) else None,
                venv_package=str(args.get("venv_package") or ""), venv_symbol=str(args.get("venv_symbol") or ""),
                venv_path=args.get("venv_path"),
                max_hops=_clamp_int(args.get("max_hops"), default=3, minimum=1, maximum=6),
                limit=_clamp_int(args.get("limit"), default=40, minimum=1, maximum=200),
                max_commits=_clamp_int(args.get("max_commits"), default=200, minimum=10, maximum=1000),
                timeout_s=float(args.get("timeout_s") if args.get("timeout_s") is not None else 3.0),
            )
        except LabContainmentError as exc:
            return ToolResult(ok=False, denied=True, output=json.dumps({"ok": False, "blocked": True, "error": str(exc)}), summary=f"code_graph_lab_bench blocked: {exc}"[:120], is_dev_tool=True)
        except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError, ValueError) as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"code_graph_lab_bench error: {exc}"[:120], is_dev_tool=True)
        lab_out, venv_out = res.get("lab_experiment") or {}, res.get("venv_introspection") or {}
        payload = {"ok": bool(res.get("ok")), "target_root": label, "graph_mode": res.get("graph_mode", args.get("mode")), "target": res.get("target", args.get("target")), "executable_edge_count": res.get("executable_edge_count", 0), "executable_edges": res.get("executable_edges", []), "lab_experiment": lab_out, "venv_introspection": venv_out, **({"error": res["error"]} if "error" in res else {})}
        return ToolResult(ok=payload["ok"], output=json.dumps(payload, ensure_ascii=False), summary=f"code_graph_lab_bench ({payload['graph_mode']}): {payload['executable_edge_count']} edge(s), lab={lab_out.get('mode', '?')}:{'ok' if lab_out.get('ok') else 'err'}, venv={len(venv_out.get('signatures') or ())} sig(s)", is_dev_tool=True)

    if registry.get("code_graph_lab_bench") is None:
        registry.register(ToolSpec(name="code_graph_lab_bench", description="Query the AST call graph for executable edges, run a sandboxed lab_bench micro-experiment on them, and introspect .venv AST signatures with secret redaction.", parameters=ast_call_graph_lab_bench.CODE_GRAPH_LAB_TOOL_PARAMETERS, tier=ToolTier.READ_ONLY, handler=_handle_code_graph_lab_bench, mutating=False, worker_allowed=True, is_dev_tool=True, source="code_intel"))

    async def _handle_autofix_failing_test(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tb = str(args.get("traceback_text") or "").strip()
        if not tb:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "traceback_text is required."}), summary="autofix_failing_test: missing traceback_text", is_dev_tool=True)
        try:
            root, label = await _resolve_search_root(args, ctx)
            res = await asyncio.to_thread(
                autofix_synthesizer.synthesize_and_verify_fix,
                root.parent if root.is_file() else root,
                tb,
                test_cmd=args.get("test_cmd"),
                max_hops=_clamp_int(args.get("max_hops"), default=4, minimum=1, maximum=6),
                apply_fix=bool(args.get("apply_fix", True)),
            )
        except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError, ValueError) as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"autofix_failing_test error: {exc}"[:120], is_dev_tool=True)
        payload = {k: res.get(k) for k in ("ok", "fixed", "applied", "live_verified_passed", "target_file", "winning_strategy", "unified_diff", "decoys_untouched", "summary", "claim_verification")}
        payload["target_root"] = label
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary=f"autofix_failing_test: applied={bool(res.get('applied'))}, fixed={bool(res.get('fixed'))}, target={res.get('target_file') or '?'}", is_dev_tool=True)

    if registry.get("autofix_failing_test") is None:
        registry.register(ToolSpec(
            name="autofix_failing_test",
            description="Localize a failing Python traceback, synthesize a minimal AST fix in a sandbox, optionally apply it to the live repository, and re-verify tests.",
            parameters={
                "type": "object",
                "properties": {
                    "traceback_text": {"type": "string", "description": "Python traceback text from the failing test."},
                    "test_cmd": {"type": ["string", "null"], "description": "Optional pytest/python command to run."},
                    "path": {"type": ["string", "null"], "description": "Optional repository root directory."},
                    "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
                    "max_hops": {"type": ["integer", "null"], "description": "Max call-graph hops (1..6, default 4)."},
                    "apply_fix": {"type": ["boolean", "null"], "description": "Apply and re-verify patch on repo_root (default true)."},
                },
                "required": ["traceback_text"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_autofix_failing_test,
            mutating=True,
            worker_allowed=True,
            is_dev_tool=True,
            source="code_intel",
        ))
