"""Venv AST signature introspector and drift detector (canonical core/tools/ placement per Gate 7; wired by core/token_optimizer.py)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Final

from core.tools import venv_ast_signature_hook, venv_introspector

_URL_CRED_RE: Final[re.Pattern[str]] = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)


def _redact_deep(value: Any) -> Any:
    redacted = venv_ast_signature_hook.redact_signature_payload(value)
    if isinstance(redacted, str):
        return _URL_CRED_RE.sub(r"\1[REDACTED_CRED]@", redacted)
    if isinstance(redacted, dict):
        return {k: _redact_deep(v) for k, v in redacted.items()}
    if isinstance(redacted, list):
        return [_redact_deep(v) for v in redacted]
    if isinstance(redacted, tuple):
        return tuple(_redact_deep(v) for v in redacted)
    return redacted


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


def _flatten_sigs(sigs_by_pkg: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    flat: dict[str, str] = {}
    for pkg in sorted(sigs_by_pkg):
        pkg_map = sigs_by_pkg.get(pkg) or {}
        if not isinstance(pkg_map, Mapping):
            continue
        for qual, sig in sorted(pkg_map.items()):
            flat[str(qual)] = str(sig)
    return flat


def _compute_fingerprint(sigs_by_pkg: Mapping[str, Mapping[str, str]]) -> str:
    canonical = json.dumps(
        {pkg: dict(sorted(sigs.items())) for pkg, sigs in sorted(sigs_by_pkg.items())},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_baseline_map(baseline: Mapping[str, Any] | None) -> dict[str, dict[str, str]]:
    if not isinstance(baseline, Mapping):
        return {}
    raw = baseline.get("signatures_by_package") if "signatures_by_package" in baseline else baseline
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, str]] = {}
    for pkg, val in raw.items():
        if isinstance(val, Mapping):
            out[str(pkg)] = {str(k): str(v) for k, v in val.items()}
    return out


def _compute_drift(
    current: Mapping[str, Mapping[str, str]],
    baseline: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    if not baseline:
        return {
            "added_symbols": [],
            "removed_symbols": [],
            "changed_signatures": [],
            "drift_detected": False,
        }
    cur_flat = _flatten_sigs(current)
    base_flat = _flatten_sigs(baseline)
    added = sorted(set(cur_flat) - set(base_flat))
    removed = sorted(set(base_flat) - set(cur_flat))
    changed = [
        {"symbol": sym, "before": base_flat[sym], "after": cur_flat[sym]}
        for sym in sorted(set(cur_flat) & set(base_flat))
        if base_flat[sym] != cur_flat[sym]
    ]
    return {
        "added_symbols": added,
        "removed_symbols": removed,
        "changed_signatures": changed,
        "drift_detected": bool(added or removed or changed),
    }


def scan_venv_signatures(
    packages: Sequence[str] = (),
    *,
    venv_path: str | Path | None = None,
    baseline: Mapping[str, Any] | None = None,
    symbol: str = "",
    limit: int = 60,
    include_private: bool = False,
) -> dict[str, Any]:
    """Scan installed .venv package AST signatures, detect drift vs baseline, and redact credentials."""
    try:
        validated = _validate_venv_path(venv_path)
    except (PermissionError, ValueError) as exc:
        return {
            "ok": False,
            "error": str(exc),
            "site_packages": "",
            "scanned_packages": [],
            "signature_count": 0,
            "fingerprint": "",
            "signatures_by_package": {},
            "drift_detected": False,
            "drift": {"added_symbols": [], "removed_symbols": [], "changed_signatures": [], "drift_detected": False},
            "cache_invalidation_recommended": False,
            "redacted_credential_count": 0,
        }

    site_packages = venv_introspector.find_site_packages(validated)
    if site_packages is None:
        return {
            "ok": False,
            "error": f"Could not locate site-packages from {validated or 'cwd/sys.prefix'}.",
            "site_packages": "",
            "scanned_packages": [],
            "signature_count": 0,
            "fingerprint": "",
            "signatures_by_package": {},
            "drift_detected": False,
            "drift": {"added_symbols": [], "removed_symbols": [], "changed_signatures": [], "drift_detected": False},
            "cache_invalidation_recommended": False,
            "redacted_credential_count": 0,
        }

    eff_limit = max(1, min(200, int(limit or 60)))
    target_pkgs = [str(p).strip() for p in packages if str(p).strip()]
    if not target_pkgs:
        installed = venv_introspector.list_installed_packages(site_packages, limit=min(eff_limit, 12))
        target_pkgs = [
            str((item.get("top_level") or [item.get("name")])[0]).strip()
            for item in installed
            if (item.get("top_level") or item.get("name"))
        ]
        target_pkgs = [p for p in dict.fromkeys(target_pkgs) if p][: min(eff_limit, 12)]

    sigs_by_pkg: dict[str, dict[str, str]] = {}
    scanned_packages: list[str] = []
    total_redacted = 0

    for pkg in target_pkgs:
        res = venv_ast_signature_hook.extract_venv_api_signatures(
            package=pkg,
            symbol=symbol,
            venv_path=site_packages,
            include_private=include_private,
            limit=eff_limit,
        )
        total_redacted += int(res.get("redacted_credential_count") or 0)
        if not res.get("ok"):
            continue
        pkg_sigs: dict[str, str] = {}
        for entry in res.get("signatures") or ():
            if not isinstance(entry, Mapping):
                continue
            qual = str(entry.get("qualname") or entry.get("name") or "").strip()
            sig = str(entry.get("signature") or "").strip()
            if qual:
                pkg_sigs[qual] = sig
        sigs_by_pkg[pkg] = pkg_sigs
        scanned_packages.append(pkg)

    base_map = _extract_baseline_map(baseline)
    drift = _compute_drift(sigs_by_pkg, base_map)
    fingerprint = _compute_fingerprint(sigs_by_pkg)
    sig_count = sum(len(v) for v in sigs_by_pkg.values())

    payload: dict[str, Any] = {
        "ok": True,
        "site_packages": str(site_packages),
        "scanned_packages": scanned_packages,
        "signature_count": sig_count,
        "fingerprint": fingerprint,
        "signatures_by_package": sigs_by_pkg,
        "drift_detected": bool(drift["drift_detected"]),
        "drift": drift,
        "cache_invalidation_recommended": bool(drift["drift_detected"]),
        "redacted_credential_count": total_redacted,
    }
    return _redact_deep(payload)
