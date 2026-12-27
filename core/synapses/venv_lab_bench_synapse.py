"""Synapse wiring venv AST introspection into sandboxed lab bench experiments."""

from __future__ import annotations

from collections.abc import Mapping
import difflib
from pathlib import Path
import re
import time
from typing import Any, Final

from core.security.arena_secret_redactor import redact_text
from core.tools import venv_introspector

_URL_CRED_RE: Final[re.Pattern[str]] = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)


def _redact_value(value: Any) -> Any:
    """Recursively redact secret patterns in strings, mappings, lists, and tuples."""
    if isinstance(value, str):
        return redact_text(_URL_CRED_RE.sub(r"\1[REDACTED_CRED]@", value))
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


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


def _summarize_ast_api(
    api: Mapping[str, Any],
    *,
    package: str,
    source_file: str,
) -> dict[str, Any]:
    raw_symbols = api.get("symbols") or []
    counts = {"function": 0, "async_function": 0, "class": 0, "method": 0}
    signatures: list[dict[str, Any]] = []
    signature_index: dict[str, str] = {}

    for sym in raw_symbols:
        if not isinstance(sym, Mapping):
            continue
        name = str(sym.get("name") or "")
        kind = str(sym.get("kind") or "")
        qualname = f"{package}.{name}" if package else name
        if kind == "class":
            counts["class"] += 1
            bases = [str(b) for b in (sym.get("bases") or ()) if str(b)]
            cls_sig = f"class {name}({', '.join(bases)})" if bases else f"class {name}"
            signatures.append({
                "name": name,
                "qualname": qualname,
                "kind": "class",
                "signature": cls_sig,
                "lineno": int(sym.get("lineno") or 0),
                "doc": str(sym.get("doc") or ""),
                "source_file": source_file,
            })
            signature_index[qualname] = cls_sig
            for meth in sym.get("methods") or ():
                if not isinstance(meth, Mapping):
                    continue
                m_name = str(meth.get("name") or "")
                m_qual = f"{qualname}.{m_name}"
                m_sig = str(meth.get("signature") or "()")
                m_kind = str(meth.get("kind") or "method")
                counts["method"] += 1
                signatures.append({
                    "name": m_name,
                    "qualname": m_qual,
                    "kind": "async_method" if m_kind == "async_function" else "method",
                    "signature": m_sig,
                    "lineno": int(meth.get("lineno") or 0),
                    "doc": str(meth.get("doc") or ""),
                    "source_file": source_file,
                })
                signature_index[m_qual] = m_sig
        else:
            if kind == "async_function":
                counts["async_function"] += 1
            else:
                counts["function"] += 1
            f_sig = str(sym.get("signature") or "()")
            signatures.append({
                "name": name,
                "qualname": qualname,
                "kind": kind or "function",
                "signature": f_sig,
                "lineno": int(sym.get("lineno") or 0),
                "doc": str(sym.get("doc") or ""),
                "source_file": source_file,
            })
            signature_index[qualname] = f_sig

    return {
        "module_doc": str(api.get("module_doc") or ""),
        "symbols": list(raw_symbols),
        "signatures": signatures,
        "signature_index": signature_index,
        "signature_count": len(signatures),
        "counts": counts,
        "truncated": bool(api.get("truncated")),
    }


def _collect_package_suggestions(site_packages: Path, package: str) -> list[str]:
    try:
        dists = venv_introspector.list_installed_packages(site_packages, limit=300)
    except OSError:
        return []
    pool: list[str] = []
    for meta in dists:
        name = str(meta.get("name") or "")
        if name and name not in pool:
            pool.append(name)
        for tl in meta.get("top_level") or ():
            tl_s = str(tl)
            if tl_s and tl_s not in pool:
                pool.append(tl_s)
    return difflib.get_close_matches(package, pool, n=5, cutoff=0.45)


class VenvLabBenchSynapse:
    """Bridges venv_introspector AST extraction into sandboxed lab_bench experiments."""

    def __init__(self) -> None:
        self.total_runs: int = 0
        self.total_packages_inspected: int = 0
        self.total_symbols_extracted: int = 0
        self.last_report: dict[str, Any] | None = None

    def _finish(self, payload: dict[str, Any], t0: float) -> dict[str, Any]:
        safe = _redact_value({
            **payload,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        })
        self.last_report = safe
        return safe

    def introspect_venv_for_experiment(
        self,
        *,
        package: str = "",
        symbol: str = "",
        venv_path: str | Path | None = None,
        workspace_root: Path | None = None,
        include_private: bool = False,
        limit: int = 80,
        max_doc_chars: int = 400,
    ) -> dict[str, Any]:
        """Extract secret-redacted venv AST signatures and metadata for a lab bench experiment."""
        t0 = time.perf_counter()
        self.total_runs += 1
        try:
            validated = _validate_venv_path(venv_path)
        except (PermissionError, ValueError) as exc:
            return self._finish({
                "ok": False,
                "found": False,
                "mode": "error",
                "error": str(exc),
                "symbols": [],
                "signatures": [],
                "signature_count": 0,
            }, t0)

        target_root = validated if validated is not None else workspace_root
        site_packages = venv_introspector.find_site_packages(target_root)
        if site_packages is None:
            return self._finish({
                "ok": False,
                "found": False,
                "mode": "error",
                "error": f"Could not locate site-packages from {target_root or 'cwd/sys.prefix'}.",
                "symbols": [],
                "signatures": [],
                "signature_count": 0,
            }, t0)

        eff_limit = max(1, min(300, int(limit or 80)))
        eff_doc = max(80, min(2000, int(max_doc_chars or 400)))
        pkg = str(package or "").strip()

        if not pkg:
            pkgs = venv_introspector.list_installed_packages(site_packages, limit=eff_limit)
            return self._finish({
                "ok": True,
                "found": True,
                "mode": "list",
                "site_packages": str(site_packages),
                "count": len(pkgs),
                "packages": pkgs,
                "symbols": [],
                "signatures": [],
                "signature_count": 0,
            }, t0)

        source_path, ext_only, dist_meta = venv_introspector.resolve_package_source(site_packages, pkg)
        if source_path is None:
            if ext_only or dist_meta is not None:
                self.total_packages_inspected += 1
                return self._finish({
                    "ok": True,
                    "found": True,
                    "mode": "inspect",
                    "package": pkg,
                    "site_packages": str(site_packages),
                    "extension_only": True,
                    "metadata": dist_meta,
                    "symbols": [],
                    "signatures": [],
                    "signature_count": 0,
                    "signature_index": {},
                }, t0)
            suggestions = _collect_package_suggestions(site_packages, pkg)
            return self._finish({
                "ok": False,
                "found": False,
                "mode": "inspect",
                "package": pkg,
                "site_packages": str(site_packages),
                "error": f"Package or module {pkg!r} not found in {site_packages}.",
                "suggestions": suggestions,
                "symbols": [],
                "signatures": [],
                "signature_count": 0,
            }, t0)

        try:
            api = venv_introspector.extract_ast_api(
                source_path,
                symbol=symbol,
                include_private=include_private,
                max_symbols=eff_limit,
                max_doc_chars=eff_doc,
            )
        except (OSError, SyntaxError) as exc:
            return self._finish({
                "ok": False,
                "found": True,
                "mode": "inspect",
                "package": pkg,
                "source_file": str(source_path),
                "error": f"AST parse failed: {exc}",
                "symbols": [],
                "signatures": [],
                "signature_count": 0,
            }, t0)

        summary = _summarize_ast_api(api, package=pkg, source_file=str(source_path))
        self.total_packages_inspected += 1
        self.total_symbols_extracted += int(summary["signature_count"])
        return self._finish({
            "ok": True,
            "found": True,
            "mode": "inspect",
            "package": pkg,
            "symbol_filter": str(symbol or "").strip(),
            "site_packages": str(site_packages),
            "source_file": str(source_path),
            "extension_only": False,
            "metadata": dist_meta,
            **summary,
        }, t0)


venv_lab_bench_synapse = VenvLabBenchSynapse()


def introspect_venv_for_experiment(
    *,
    package: str = "",
    symbol: str = "",
    venv_path: str | Path | None = None,
    workspace_root: Path | None = None,
    include_private: bool = False,
    limit: int = 80,
    max_doc_chars: int = 400,
) -> dict[str, Any]:
    """Module-level entry point delegating to `venv_lab_bench_synapse`."""
    return venv_lab_bench_synapse.introspect_venv_for_experiment(
        package=package,
        symbol=symbol,
        venv_path=venv_path,
        workspace_root=workspace_root,
        include_private=include_private,
        limit=limit,
        max_doc_chars=max_doc_chars,
    )
