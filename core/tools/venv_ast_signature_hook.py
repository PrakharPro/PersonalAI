from __future__ import annotations

import ast
from pathlib import Path
import re
from typing import Any, Final

from core.tools import venv_introspector

_SECRET_SUBS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY)[A-Z0-9_]*)\s*([=:])\s*(['\"]?)([^\s'\",;}{]{6,})\3"), r"\1\2\3[REDACTED]\3"),
)
_SENSITIVE_PARAM_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:api_key|secret|token|password|passwd|private_key|auth_token|access_key|credential)"
)


def redact_signature_payload(value: Any) -> Any:
    """Recursively redact secret patterns in strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        for pat, repl in _SECRET_SUBS:
            value = pat.sub(repl, value)
        return value
    if isinstance(value, dict):
        return {k: redact_signature_payload(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [redact_signature_payload(v) for v in value]
        return tuple(items) if isinstance(value, tuple) else items
    return value


def _contains_secret_pattern(text: str) -> bool:
    return any(pat.search(text) is not None for pat, _ in _SECRET_SUBS)


def _validate_venv_path(venv_path: str | Path | None) -> str | Path | None:
    if venv_path is None:
        return None
    raw = str(venv_path).strip()
    if not raw:
        return None
    if "\x00" in raw:
        raise ValueError("venv_path must not contain null bytes.")
    name = Path(raw).name
    if name == ".env" or name.startswith(".env."):
        raise PermissionError(f"Access to .env file is blocked: {name}")
    return raw


def _safe_unparse(node: ast.AST | None, default: str = "") -> str:
    if node is None:
        return default
    try:
        return ast.unparse(node)
    except Exception:
        return default


def _trunc_doc(text: str | None, max_chars: int) -> str:
    cleaned = redact_signature_payload((text or "").strip())
    return cleaned if len(cleaned) <= max_chars else cleaned[: max(20, max_chars - 3)].rstrip() + "..."


def _sanitize_default(param_name: str, default_node: ast.AST | None) -> tuple[str | None, bool]:
    if default_node is None:
        return None, False
    raw = _safe_unparse(default_node)
    if _SENSITIVE_PARAM_RE.search(param_name) or _contains_secret_pattern(raw):
        return "'[REDACTED]'", True
    return redact_signature_payload(raw), False


def _extract_parameters(args: ast.arguments) -> tuple[list[dict[str, Any]], int]:
    params: list[dict[str, Any]] = []
    redacted_count = 0

    pos_all = list(args.posonlyargs) + list(args.args)
    defaults: list[ast.AST | None] = [None] * (len(pos_all) - len(args.defaults)) + list(args.defaults)
    posonly_len = len(args.posonlyargs)
    for idx, (arg, default_node) in enumerate(zip(pos_all, defaults)):
        default_str, was_redacted = _sanitize_default(arg.arg, default_node)
        redacted_count += int(was_redacted)
        params.append({"name": arg.arg, "kind": "posonly" if idx < posonly_len else "positional", "annotation": redact_signature_payload(_safe_unparse(arg.annotation)), "default": default_str})

    if args.vararg is not None:
        params.append({"name": args.vararg.arg, "kind": "vararg", "annotation": redact_signature_payload(_safe_unparse(args.vararg.annotation)), "default": None})

    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
        default_str, was_redacted = _sanitize_default(arg.arg, default_node)
        redacted_count += int(was_redacted)
        params.append({"name": arg.arg, "kind": "kwonly", "annotation": redact_signature_payload(_safe_unparse(arg.annotation)), "default": default_str})

    if args.kwarg is not None:
        params.append({"name": args.kwarg.arg, "kind": "varkw", "annotation": redact_signature_payload(_safe_unparse(args.kwarg.annotation)), "default": None})
    return params, redacted_count


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef, params: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    seen_posonly = False
    added_slash = False
    added_star = False
    for p in params:
        kind = p["kind"]
        if kind == "posonly":
            seen_posonly = True
        elif seen_posonly and not added_slash:
            parts.append("/")
            added_slash = True
        if kind == "kwonly" and not added_star:
            parts.append("*")
            added_star = True
        if kind == "vararg":
            added_star = True
            piece = f"*{p['name']}"
        elif kind == "varkw":
            piece = f"**{p['name']}"
        else:
            piece = p["name"]
        if p["annotation"]:
            piece += f": {p['annotation']}"
        if p["default"] is not None:
            piece += f" = {p['default']}"
        parts.append(piece)
    if seen_posonly and not added_slash:
        parts.append("/")
    ret = redact_signature_payload(_safe_unparse(node.returns))
    return f"({', '.join(parts)})" + (f" -> {ret}" if ret else "")


def _count_redacted_module_assignments(tree: ast.Module) -> int:
    count = 0
    for node in tree.body:
        target_names: list[str] = []
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_names = [node.target.id]
            value_node = node.value
        if value_node is None:
            continue
        raw_val = _safe_unparse(value_node)
        if any(_SENSITIVE_PARAM_RE.search(n) for n in target_names) or _contains_secret_pattern(raw_val):
            count += 1
    return count


def _build_callable_entry(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    qualname: str,
    kind: str,
    source_file: str,
    max_doc_chars: int,
) -> tuple[dict[str, Any], int]:
    params, redacted_count = _extract_parameters(node.args)
    entry = {
        "name": node.name,
        "qualname": qualname,
        "kind": kind,
        "is_async": isinstance(node, ast.AsyncFunctionDef),
        "signature": _format_signature(node, params),
        "parameters": params,
        "return_annotation": redact_signature_payload(_safe_unparse(node.returns)),
        "decorators": [redact_signature_payload(d) for dec in node.decorator_list if (d := _safe_unparse(dec))],
        "doc": _trunc_doc(ast.get_docstring(node), max_doc_chars),
        "lineno": int(node.lineno),
        "end_lineno": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
        "source_file": source_file,
    }
    return entry, redacted_count


def _scan_source_file(
    source_path: Path,
    *,
    module_name: str,
    symbol: str,
    include_private: bool,
    max_doc_chars: int,
) -> tuple[list[dict[str, Any]], int]:
    tree = ast.parse(source_path.read_text(encoding="utf-8", errors="replace"), filename=str(source_path))
    redacted_count = _count_redacted_module_assignments(tree)
    sym_low = str(symbol or "").strip().lower()
    cls_part, _, meth_part = sym_low.partition(".") if "." in sym_low else ("", "", "")
    entries: list[dict[str, Any]] = []
    src_str = str(source_path)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not include_private and node.name.startswith("_") and not sym_low:
                continue
            if sym_low and (cls_part or sym_low not in node.name.lower()):
                continue
            qual = f"{module_name}.{node.name}" if module_name else node.name
            kind = "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function"
            entry, r_cnt = _build_callable_entry(node, qualname=qual, kind=kind, source_file=src_str, max_doc_chars=max_doc_chars)
            entries.append(entry)
            redacted_count += r_cnt
        elif isinstance(node, ast.ClassDef):
            if not include_private and node.name.startswith("_") and not sym_low:
                continue
            cls_qual = f"{module_name}.{node.name}" if module_name else node.name
            matched_methods: list[dict[str, Any]] = []
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not (include_private or not item.name.startswith("_") or item.name in ("__init__", "__call__") or sym_low):
                    continue
                if cls_part and meth_part:
                    if node.name.lower() != cls_part or meth_part not in item.name.lower():
                        continue
                elif sym_low and sym_low not in node.name.lower() and sym_low not in item.name.lower():
                    continue
                m_qual = f"{cls_qual}.{item.name}"
                m_kind = "async_method" if isinstance(item, ast.AsyncFunctionDef) else "method"
                entry, r_cnt = _build_callable_entry(item, qualname=m_qual, kind=m_kind, source_file=src_str, max_doc_chars=max_doc_chars)
                matched_methods.append(entry)
                redacted_count += r_cnt
            if sym_low and ((cls_part and not matched_methods) or (not cls_part and sym_low not in node.name.lower() and not matched_methods)):
                continue
            if not sym_low or (not cls_part and sym_low in node.name.lower()):
                entries.append({
                    "name": node.name,
                    "qualname": cls_qual,
                    "kind": "class",
                    "is_async": False,
                    "signature": f"class {node.name}({', '.join(_safe_unparse(b) for b in node.bases)})" if node.bases else f"class {node.name}",
                    "bases": [redact_signature_payload(b) for base in node.bases if (b := _safe_unparse(base))],
                    "doc": _trunc_doc(ast.get_docstring(node), max_doc_chars),
                    "lineno": int(node.lineno),
                    "end_lineno": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                    "source_file": src_str,
                })
            entries.extend(matched_methods)
    return entries, redacted_count


def _collect_source_files(source_path: Path, package: str, *, include_submodules: bool, max_files: int) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = [(source_path, package)]
    if not include_submodules or source_path.name not in ("__init__.py", "__init__.pyi"):
        return files
    limit_files = max(1, min(50, int(max_files)))
    pkg_dir = source_path.parent
    try:
        candidates = sorted(p for p in pkg_dir.iterdir() if p.is_file() and p.suffix in (".py", ".pyi") and p != source_path)
    except OSError:
        return files
    for cand in candidates:
        if len(files) >= limit_files:
            break
        files.append((cand, f"{package}.{cand.stem}"))
    return files


def extract_venv_api_signatures(
    *,
    package: str = "",
    symbol: str = "",
    venv_path: str | Path | None = None,
    include_private: bool = False,
    include_submodules: bool = False,
    limit: int = 80,
    max_files: int = 12,
    max_doc_chars: int = 400,
) -> dict[str, Any]:
    """Read-only AST signature extractor for installed .venv packages with strict secret redaction."""
    try:
        validated_venv = _validate_venv_path(venv_path)
    except (PermissionError, ValueError) as exc:
        return {"ok": False, "found": False, "mode": "error", "signatures": [], "signature_count": 0, "error": str(exc)}

    site_packages = venv_introspector.find_site_packages(validated_venv)
    if site_packages is None:
        return {
            "ok": False, "found": False, "mode": "error", "signatures": [], "signature_count": 0,
            "error": f"Could not locate site-packages from {validated_venv or 'cwd/sys.prefix'}.",
        }

    eff_limit = max(1, min(300, int(limit or 80)))
    pkg = str(package or "").strip()
    if not pkg:
        pkgs = venv_introspector.list_installed_packages(site_packages, limit=eff_limit)
        return redact_signature_payload({
            "ok": True, "found": True, "mode": "list", "site_packages": str(site_packages),
            "count": len(pkgs), "packages": pkgs, "signatures": [], "signature_count": 0,
            "redacted_credential_count": 0,
        })

    source_path, ext_only, dist_meta = venv_introspector.resolve_package_source(site_packages, pkg)
    if source_path is None:
        return redact_signature_payload({
            "ok": bool(ext_only or dist_meta is not None),
            "found": bool(ext_only or dist_meta is not None),
            "mode": "inspect",
            "package": pkg,
            "site_packages": str(site_packages),
            "source_files": [],
            "extension_only": bool(ext_only),
            "metadata": dist_meta,
            "signatures": [],
            "signature_count": 0,
            "truncated": False,
            "redacted_credential_count": 0,
            **({} if (ext_only or dist_meta is not None) else {"error": f"Package or module {pkg!r} not found in {site_packages}."}),
        })

    targets = _collect_source_files(source_path, pkg, include_submodules=include_submodules, max_files=max_files)
    all_sigs: list[dict[str, Any]] = []
    scanned_files: list[str] = []
    total_redacted = 0
    for fpath, mod_name in targets:
        try:
            sigs, r_cnt = _scan_source_file(
                fpath, module_name=mod_name, symbol=symbol,
                include_private=include_private, max_doc_chars=max(80, min(2000, int(max_doc_chars or 400))),
            )
            scanned_files.append(str(fpath))
            all_sigs.extend(sigs)
            total_redacted += r_cnt
        except (OSError, SyntaxError):
            continue

    return redact_signature_payload({
        "ok": True, "found": True, "mode": "inspect", "package": pkg,
        "site_packages": str(site_packages), "source_files": scanned_files,
        "extension_only": False, "metadata": dist_meta,
        "signature_count": len(all_sigs), "signatures": all_sigs[:eff_limit],
        "truncated": len(all_sigs) > eff_limit, "redacted_credential_count": total_redacted,
    })
