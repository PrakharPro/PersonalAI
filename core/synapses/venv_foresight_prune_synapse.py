"""Event-driven synapse pruning Foresight upgrade candidates against installed venv packages."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any

from core.security.arena_secret_redactor import redact_text
from core.tools.venv_introspector import (
    find_site_packages,
    list_installed_packages,
    normalize_dist_name,
    read_dist_metadata,
)

logger = logging.getLogger("kiri.synapses.venv_foresight_prune")

_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)
_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z_][A-Za-z0-9_.]*)\s+import\b|import\s+([A-Za-z_][A-Za-z0-9_.,\s]*))",
    re.MULTILINE,
)
_INSTALL_RE = re.compile(
    r"(?:pip3?\s+install|uv\s+(?:pip\s+install|add)|requires?\s+package|package\s*:)\s+"
    r"(?:-[A-Za-z0-9-]+\s+)*([A-Za-z0-9][A-Za-z0-9_.-]*)",
    re.IGNORECASE,
)
_SDK_CALL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\.(?:client|Client|AsyncClient|Session|connect|Connection|create_engine|FastAPI|Flask|Router)\b"
)
_IDENT_SPLIT_RE = re.compile(r"[,\s]+")
_PKG_TOKEN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)")
_VERSION_SPEC_RE = re.compile(r"[<>=!~;\[\s]")

_STDLIB_NAMES: frozenset[str] = frozenset(
    name.lower() for name in getattr(sys, "stdlib_module_names", frozenset())
) | frozenset({"__future__", "builtins", "typing", "collections", "dataclasses"})

_LOCAL_ROOT_NAMES: frozenset[str] = frozenset({
    "core", "tests", "ui", "web", "plugins", "scripts", "evals", "docs",
    "data", "kiri", "celestia", "athena", "foresight", "council", "src",
    "app", "self", "cls", "os", "sys", "re", "json", "time", "math",
    "path", "typing", "asyncio", "sqlite3", "logging", "pytest",
})

_STRUCTURED_KEYS = ("required_packages", "dependencies", "packages", "target_packages", "imports")
_TEXT_KEYS = ("title", "problem_statement", "proposed_architecture", "rationale", "prompt_payload")


def _redact_str(value: Any, *, max_len: int = 240) -> str:
    txt = str(value or "").strip()
    if not txt:
        return ""
    cleaned = redact_text(_URL_CRED_RE.sub(r"\1[REDACTED_CRED]@", txt))
    return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3].rstrip() + "..."


def _redact_metadata(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _redact_metadata(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_redact_metadata(v) for v in obj]
    return obj


def _local_names_for_repo(repo_root: Path | str | None) -> set[str]:
    names = set(_LOCAL_ROOT_NAMES)
    if not repo_root:
        return names
    try:
        root = Path(repo_root)
        if root.is_dir():
            for entry in root.iterdir():
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    names.add(entry.name.lower())
                elif entry.suffix == ".py":
                    names.add(entry.stem.lower())
    except OSError:
        pass
    return names


def _clean_pkg_token(raw: str) -> str:
    txt = str(raw or "").strip().strip("'\"`(),;:")
    if not txt or txt.startswith((".", "-", "/", "\\")):
        return ""
    head = _VERSION_SPEC_RE.split(txt, maxsplit=1)[0].split(".", 1)[0].strip()
    m = _PKG_TOKEN_RE.match(head)
    token = m.group(1) if m else ""
    return token if len(token) >= 2 else ""


def _is_external_candidate(token: str, local_names: set[str]) -> bool:
    low = token.lower()
    norm = normalize_dist_name(low)
    return bool(low and low not in _STDLIB_NAMES and low not in local_names and norm not in local_names and norm.replace("-", "_") not in _STDLIB_NAMES)


def _load_venv_inventory(
    site_packages: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], int]:
    """Load installed distributions via list_installed_packages and read_dist_metadata."""
    dist_index: dict[str, dict[str, Any]] = {}
    top_level_index: dict[str, dict[str, Any]] = {}
    seen_dirs: set[str] = set()

    def _register(meta: Mapping[str, Any]) -> None:
        raw_name = str(meta.get("name") or "").strip()
        if not raw_name:
            return
        if dist_info := str(meta.get("dist_info") or ""):
            seen_dirs.add(dist_info.lower())
        norm = str(meta.get("normalized_name") or normalize_dist_name(raw_name))
        top_levels = [str(t).strip() for t in (meta.get("top_level") or ()) if str(t).strip()]
        safe_entry: dict[str, Any] = {
            "name": _redact_str(raw_name, max_len=100),
            "normalized_name": norm,
            "version": _redact_str(meta.get("version") or "", max_len=60),
            "summary": _redact_str(meta.get("summary") or "", max_len=160),
            "top_level": [_redact_str(t, max_len=80) for t in top_levels[:12]],
        }
        dist_index.setdefault(norm, safe_entry)
        for tl in top_levels:
            tl_low = tl.lower()
            top_level_index.setdefault(tl_low, safe_entry)
            top_level_index.setdefault(normalize_dist_name(tl_low), safe_entry)

    for entry in list_installed_packages(site_packages, limit=300):
        _register(entry)
    try:
        for d in sorted(site_packages.iterdir()):
            if d.is_dir() and d.name.endswith(".dist-info") and d.name.lower() not in seen_dirs:
                _register(read_dist_metadata(d))
    except OSError:
        pass
    return dist_index, top_level_index, len(dist_index)


def _resolve_package(
    pkg: str,
    dist_index: Mapping[str, dict[str, Any]],
    top_level_index: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    low = pkg.lower()
    norm = normalize_dist_name(low)
    for key in (norm, low, norm.replace("-", "_")):
        if (hit := dist_index.get(key) or top_level_index.get(key)) is not None:
            return hit
    return None


def extract_candidate_packages(
    candidate: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
) -> list[str]:
    """Extract deduplicated external Python package/module references from a candidate."""
    if not isinstance(candidate, Mapping):
        return []
    local_names = _local_names_for_repo(repo_root)
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_tok: str) -> None:
        cleaned = _clean_pkg_token(raw_tok)
        if not cleaned or not _is_external_candidate(cleaned, local_names):
            return
        key = normalize_dist_name(cleaned)
        if key not in seen:
            seen.add(key)
            found.append(cleaned)

    def _collect_structured(mapping: Mapping[str, Any]) -> None:
        for key in _STRUCTURED_KEYS:
            val = mapping.get(key)
            if isinstance(val, str):
                for part in _IDENT_SPLIT_RE.split(val):
                    _add(part)
            elif isinstance(val, (list, tuple, set)):
                for item in val:
                    _add(str(item))

    _collect_structured(candidate)
    if isinstance(candidate.get("evidence"), Mapping):
        _collect_structured(candidate["evidence"])

    chunks = [str(candidate.get(k) or "") for k in _TEXT_KEYS]
    if isinstance(candidate.get("acceptance_criteria"), (list, tuple)):
        chunks.extend(str(c) for c in candidate["acceptance_criteria"] if c)
    text = "\n".join(chunks)

    for m in _IMPORT_RE.finditer(text):
        if m.group(1):
            _add(m.group(1))
        elif m.group(2):
            for item in m.group(2).split(","):
                _add(item.strip().split(" as ", 1)[0].strip())
    for m in _INSTALL_RE.finditer(text):
        _add(m.group(1))
    for m in _SDK_CALL_RE.finditer(text):
        _add(m.group(1))
    return found


class VenvForesightPruneSynapse:
    """Prunes Foresight upgrade candidates whose external package dependencies are absent from the venv."""

    def __init__(self) -> None:
        self.total_runs: int = 0
        self.total_candidates_checked: int = 0
        self.total_pruned: int = 0
        self.total_failures: int = 0
        self.dead_letters: deque[dict[str, Any]] = deque(maxlen=32)
        self.last_report: dict[str, Any] | None = None

    @staticmethod
    def _emit_event(bus: Any, topic: str, payload: dict[str, Any]) -> None:
        if bus is None:
            return
        try:
            from core.bus import Event, Priority
            bus.emit_nowait(Event(topic=topic, payload=payload, source="venv_foresight_prune_synapse", priority=Priority.LOW))
        except Exception as exc:
            logger.warning("VenvForesightPruneSynapse failed to emit %s: %s", topic, exc)

    def _finish(self, report: dict[str, Any], bus: Any, t0: float) -> dict[str, Any]:
        safe = _redact_metadata({**report, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)})
        self.last_report = safe
        self._emit_event(bus, "foresight.venv.pruned", safe)
        return safe

    def prune_candidates_by_venv(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        venv_path: Path | str | None = None,
        repo_root: Path | str | None = None,
        site_packages: Path | str | None = None,
        include_pruned: bool = False,
        bus: Any = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Filter candidates against installed site-packages metadata with secret redaction."""
        t0 = time.perf_counter()
        self.total_runs += 1
        items = [dict(c) if isinstance(c, Mapping) else {} for c in candidates]
        sp = (
            (Path(site_packages) if Path(site_packages).is_dir() else None)
            if (site_packages is not None and str(site_packages).strip())
            else find_site_packages(venv_path or repo_root)
        )
        if sp is None or not sp.is_dir():
            return items, self._finish({
                "status": "skipped_no_venv", "site_packages": "", "installed_count": 0,
                "candidate_count": len(items), "kept_count": len(items), "pruned_count": 0,
                "pruned_slugs": [], "pruned_details": [],
            }, bus, t0)
        try:
            dist_index, top_level_index, installed_count = _load_venv_inventory(sp)
        except Exception as exc:
            err_msg = _redact_str(f"{type(exc).__name__}: {exc}")
            self.total_failures += 1
            self.dead_letters.append({"error": err_msg, "ts": time.time()})
            return items, self._finish({
                "status": "error", "error": err_msg, "site_packages": str(sp), "installed_count": 0,
                "candidate_count": len(items), "kept_count": len(items), "pruned_count": 0,
                "pruned_slugs": [], "pruned_details": [],
            }, bus, t0)

        kept: list[dict[str, Any]] = []
        pruned_slugs: list[str] = []
        pruned_details: list[dict[str, Any]] = []
        for item in items:
            self.total_candidates_checked += 1
            required = extract_candidate_packages(item, repo_root=repo_root)
            if not required:
                item["venv_check"] = {"status": "no_external_deps", "required_packages": [], "matched_packages": [], "missing_packages": []}
                kept.append(item)
                continue
            matched: list[dict[str, Any]] = []
            missing: list[str] = []
            for pkg in required:
                hit = _resolve_package(pkg, dist_index, top_level_index)
                if hit is not None:
                    matched.append({"name": hit["name"], "version": hit["version"], "summary": hit["summary"]})
                else:
                    missing.append(_redact_str(pkg, max_len=80))
            if missing:
                slug = _redact_str(item.get("slug") or "", max_len=120)
                item["venv_check"] = _redact_metadata({"status": "pruned_unreachable", "required_packages": required, "matched_packages": matched, "missing_packages": missing})
                pruned_slugs.append(slug)
                pruned_details.append({"slug": slug, "missing_packages": missing})
                self.total_pruned += 1
                if include_pruned:
                    kept.append(item)
            else:
                item["venv_check"] = _redact_metadata({"status": "reachable", "required_packages": required, "matched_packages": matched, "missing_packages": []})
                kept.append(item)

        report = self._finish({
            "status": "pruned" if pruned_slugs else "ok", "site_packages": str(sp),
            "installed_count": installed_count, "candidate_count": len(items),
            "kept_count": len(kept), "pruned_count": len(pruned_slugs),
            "pruned_slugs": pruned_slugs, "pruned_details": pruned_details,
        }, bus, t0)
        return kept, report


venv_foresight_prune_synapse = VenvForesightPruneSynapse()


def prune_candidates_by_venv(
    candidates: Sequence[Mapping[str, Any]],
    *,
    venv_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    site_packages: Path | str | None = None,
    include_pruned: bool = False,
    bus: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Module-level entry point delegating to `venv_foresight_prune_synapse`."""
    return venv_foresight_prune_synapse.prune_candidates_by_venv(
        candidates, venv_path=venv_path, repo_root=repo_root,
        site_packages=site_packages, include_pruned=include_pruned, bus=bus,
    )
