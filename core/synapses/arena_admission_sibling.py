"""Hardened Dual-Oracle Arena Admission Gate sibling extracted from core/brain.py.

Evaluates candidate L8 Nemesis/Red-Team probes against Dual-Oracle invariants
(discriminating, non-tautological, non-impossible, non-inverted), finite latency
budgets, AST hygiene (no external I/O, no dangerous execution primitives, no
blocking sleeps, valid syntax), and secret-leakage scanning with thread-safe
per-owner and global diagnostics.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
import threading
import time
from typing import Any
from weakref import WeakKeyDictionary

DEFAULT_MAX_ELAPSED_S = 2.0

_EXTERNAL_IO_MODULES: frozenset[str] = frozenset({
    "urllib", "requests", "http", "socket", "httpx", "aiohttp", "ftplib", "smtplib",
})
_DANGEROUS_MODULES: frozenset[str] = frozenset({"subprocess", "ctypes"})
_DANGEROUS_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_DANGEROUS_ATTRS: frozenset[tuple[str, str]] = frozenset({
    ("os", "system"),
    ("os", "popen"),
    ("shutil", "rmtree"),
})
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----"),
)


@dataclass(frozen=True, slots=True)
class ArenaAdmissionDecision:
    """Immutable decision payload returned by ``evaluate_admission``."""

    admitted: bool
    verdict: str
    reasons: tuple[str, ...]
    reason: str
    risk_tier: str
    oracle_passed: bool
    baseline_passed: bool
    elapsed_s: float
    max_elapsed_s: float
    has_external_io: bool
    external_io_modules: tuple[str, ...]
    dangerous_primitives: tuple[str, ...]
    secret_leak_detected: bool
    quality_score: float
    exam_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted, "verdict": self.verdict,
            "reasons": list(self.reasons), "reason": self.reason,
            "risk_tier": self.risk_tier, "oracle_passed": self.oracle_passed,
            "baseline_passed": self.baseline_passed, "elapsed_s": self.elapsed_s,
            "max_elapsed_s": self.max_elapsed_s, "has_external_io": self.has_external_io,
            "external_io_modules": list(self.external_io_modules),
            "dangerous_primitives": list(self.dangerous_primitives),
            "secret_leak_detected": self.secret_leak_detected,
            "quality_score": self.quality_score, "exam_id": self.exam_id,
        }


def _inspect_probe_ast(code_snippet: str) -> dict[str, Any]:
    """Statically inspect a Python probe for forbidden I/O, execution, or sleep calls."""
    clean = str(code_snippet or "").strip()
    if not clean:
        return {"external_io": [], "dangerous": [], "has_environ": False, "has_sleep": False, "syntax_error": ""}
    try:
        tree = ast.parse(clean)
    except SyntaxError as exc:
        return {"external_io": [], "dangerous": [], "has_environ": False, "has_sleep": False, "syntax_error": f"{exc.msg} (line {exc.lineno})"}

    ext_io: set[str] = set()
    dangerous: set[str] = set()
    has_environ = False
    has_sleep = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _EXTERNAL_IO_MODULES:
                    ext_io.add(root)
                elif root in _DANGEROUS_MODULES:
                    dangerous.add(root)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in _EXTERNAL_IO_MODULES:
                ext_io.add(root)
            elif root in _DANGEROUS_MODULES:
                dangerous.add(root)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            base, attr = node.value.id, node.attr
            if base in _EXTERNAL_IO_MODULES:
                ext_io.add(base)
            elif base in _DANGEROUS_MODULES:
                dangerous.add(f"{base}.{attr}")
            elif (base, attr) in _DANGEROUS_ATTRS:
                dangerous.add(f"{base}.{attr}")
            elif base == "os" and attr == "environ":
                has_environ = True
            elif base == "time" and attr == "sleep":
                has_sleep = True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname in _DANGEROUS_CALLS:
                dangerous.add(fname)
                if fname == "__import__" and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        root = arg0.value.split(".", 1)[0]
                        if root in _EXTERNAL_IO_MODULES:
                            ext_io.add(root)
                        elif root in _DANGEROUS_MODULES:
                            dangerous.add(root)

    return {"external_io": sorted(ext_io), "dangerous": sorted(dangerous), "has_environ": has_environ, "has_sleep": has_sleep, "syntax_error": ""}


def _detect_secret_leak(text: str, metadata: Mapping[str, Any] | None = None) -> bool:
    """Return True if raw code or metadata contains credential/secret patterns."""
    blobs: list[str] = [str(text or "")]
    if metadata:
        blobs.append(repr(dict(metadata)))
    joined = "\n".join(blobs)
    return any(pat.search(joined) for pat in _SECRET_PATTERNS)


def _redact_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Redact payload via Nemesis Arena helper when available."""
    try:
        from core.cognition import nemesis_arena
        return dict(nemesis_arena.redact_nemesis_payload(dict(payload)))
    except Exception:
        return dict(payload)


def _new_metrics() -> dict[str, Any]:
    return {
        "total_evaluated": 0,
        "admitted_count": 0,
        "rejected_count": 0,
        "rejection_reasons": {},
        "last_verdict": "",
        "last_exam_id": "",
        "last_activity_ts": 0.0,
    }


class ArenaAdmissionGate:
    """Thread-safe Dual-Oracle admission gate with per-owner diagnostics."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner_metrics: WeakKeyDictionary[Any, dict[str, Any]] = WeakKeyDictionary()
        self._global_metrics: dict[str, Any] = _new_metrics()

    def _record(self, owner: Any, decision: ArenaAdmissionDecision) -> None:
        now = time.time()
        with self._lock:
            targets = [self._global_metrics]
            if owner is not None:
                try:
                    entry = self._owner_metrics.get(owner)
                    if entry is None:
                        entry = _new_metrics()
                        self._owner_metrics[owner] = entry
                    targets.append(entry)
                except TypeError:
                    pass
            for bucket in targets:
                bucket["total_evaluated"] += 1
                if decision.admitted:
                    bucket["admitted_count"] += 1
                else:
                    bucket["rejected_count"] += 1
                    counts = bucket["rejection_reasons"]
                    for reason in decision.reasons:
                        counts[reason] = int(counts.get(reason, 0)) + 1
                bucket["last_verdict"] = decision.verdict
                bucket["last_exam_id"] = decision.exam_id
                bucket["last_activity_ts"] = now

    def evaluate_admission(
        self,
        owner: Any = None,
        *,
        oracle_passed: bool,
        baseline_passed: bool,
        elapsed_s: float = 0.0,
        has_external_io: bool = False,
        max_elapsed_s: float = DEFAULT_MAX_ELAPSED_S,
        exam_id: str = "",
        code_snippet: str = "",
        metadata: Mapping[str, Any] | None = None,
        vault: Any = None,
        admit_to_vault: bool = False,
    ) -> dict[str, Any]:
        """Evaluate a candidate arena probe and optionally admit it to ``vault``."""
        oracle_ok = bool(oracle_passed)
        baseline_ok = bool(baseline_passed)
        try:
            eff_elapsed = float(elapsed_s)
        except (TypeError, ValueError):
            eff_elapsed = float("inf")
        try:
            eff_max = float(max_elapsed_s)
        except (TypeError, ValueError):
            eff_max = DEFAULT_MAX_ELAPSED_S
        if not math.isfinite(eff_max) or eff_max <= 0:
            eff_max = DEFAULT_MAX_ELAPSED_S

        ast_info = _inspect_probe_ast(code_snippet)
        ext_io_modules = tuple(ast_info["external_io"])
        dangerous = tuple(ast_info["dangerous"])
        eff_ext_io = bool(has_external_io) or bool(ext_io_modules)
        secret_hit = _detect_secret_leak(code_snippet, metadata)

        reasons: list[str] = []
        if oracle_ok and baseline_ok:
            reasons.append("tautological")
        elif not oracle_ok and not baseline_ok:
            reasons.append("impossible")
        elif not oracle_ok and baseline_ok:
            reasons.append("inverted_oracle")
        if not math.isfinite(eff_elapsed) or eff_elapsed < 0 or eff_elapsed > eff_max:
            reasons.append("timeout_budget_exceeded")
        if ast_info["syntax_error"]:
            reasons.append("probe_syntax_error")
        if eff_ext_io:
            reasons.append("external_io_forbidden")
        if dangerous:
            reasons.append("dangerous_primitive_forbidden")
        if secret_hit:
            reasons.append("secret_leak_forbidden")

        admitted = not reasons
        if eff_ext_io or dangerous or secret_hit or ast_info["syntax_error"]:
            risk_tier = "blocked"
        elif ast_info["has_environ"] or ast_info["has_sleep"]:
            risk_tier = "elevated"
        elif admitted:
            risk_tier = "safe"
        else:
            risk_tier = "elevated"

        quality_score = round(max(0.0, min(1.0, 1.0 - (eff_elapsed / eff_max))), 4) if admitted else 0.0
        decision = ArenaAdmissionDecision(
            admitted=admitted,
            verdict="ADMITTED" if admitted else "REJECTED",
            reasons=tuple(reasons),
            reason=", ".join(reasons) if reasons else "dual_oracle_passed",
            risk_tier=risk_tier,
            oracle_passed=oracle_ok,
            baseline_passed=baseline_ok,
            elapsed_s=eff_elapsed if math.isfinite(eff_elapsed) else -1.0,
            max_elapsed_s=eff_max,
            has_external_io=eff_ext_io,
            external_io_modules=ext_io_modules,
            dangerous_primitives=dangerous,
            secret_leak_detected=secret_hit,
            quality_score=quality_score,
            exam_id=str(exam_id or "").strip(),
        )
        self._record(owner, decision)
        payload = decision.to_dict()
        if admit_to_vault and vault is not None and admitted:
            exam_record = _redact_payload({
                "exam_id": decision.exam_id,
                **(dict(metadata) if metadata else {}),
            })
            vault.admit_exam(exam_record, gate_result=payload)
            payload["vault_admitted"] = True
        else:
            payload["vault_admitted"] = False
        return payload

    def get_diagnostics(self, owner: Any = None) -> dict[str, Any]:
        """Return a snapshot of global or per-owner admission diagnostics."""
        with self._lock:
            src = self._owner_metrics.get(owner) if owner is not None else self._global_metrics
            if src is None:
                src = _new_metrics()
            return {**src, "rejection_reasons": dict(src["rejection_reasons"])}

    def reset_diagnostics(self) -> None:
        """Reset all in-memory diagnostics (intended for tests)."""
        with self._lock:
            self._owner_metrics.clear()
            self._global_metrics = _new_metrics()


_DEFAULT_GATE = ArenaAdmissionGate()


def evaluate_admission(
    owner: Any = None, *, oracle_passed: bool, baseline_passed: bool,
    elapsed_s: float = 0.0, has_external_io: bool = False,
    max_elapsed_s: float = DEFAULT_MAX_ELAPSED_S, exam_id: str = "",
    code_snippet: str = "", metadata: Mapping[str, Any] | None = None,
    vault: Any = None, admit_to_vault: bool = False,
) -> dict[str, Any]:
    """Delegate arena probe admission through the shared ArenaAdmissionGate singleton."""
    return _DEFAULT_GATE.evaluate_admission(
        owner, oracle_passed=oracle_passed, baseline_passed=baseline_passed,
        elapsed_s=elapsed_s, has_external_io=has_external_io,
        max_elapsed_s=max_elapsed_s, exam_id=exam_id, code_snippet=code_snippet,
        metadata=metadata, vault=vault, admit_to_vault=admit_to_vault,
    )


def _get_admission_diagnostics(owner: Any = None) -> dict[str, Any]:
    """Return global or per-owner admission gate diagnostics."""
    return _DEFAULT_GATE.get_diagnostics(owner)


def _reset_admission_diagnostics() -> None:
    """Reset admission gate diagnostics (intended for tests)."""
    _DEFAULT_GATE.reset_diagnostics()
