"""Nemesis Arena: Dual-Oracle admission gate, failure-log exam miner, and permanent ratchet vault.

Supports Tier-8 adversarial self-play by rejecting tautological, impossible, slow,
or external-I/O exams, mining secret-redacted runtime failures into deterministic
regression exams, and monotonically advancing a persistent ratchet cursor.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from core.security import arena_local_redact_sense, arena_secret_redactor

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_VAULT_PATH = PROJECT_ROOT / "data" / "nemesis_vault.json"
DEFAULT_MAX_ELAPSED_S = 2.0

_EXTERNAL_IO_MODULES: frozenset[str] = frozenset({
    "urllib", "requests", "http", "socket", "httpx", "aiohttp", "ftplib", "smtplib",
})
_SHORT_PROVIDER_KEY_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)[A-Za-z0-9_-]{8,}\b")
_EXCEPTION_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Interrupt|Exit))\b(?:\s*:\s*([^\r\n]+))?")
_WHITESPACE_RE = re.compile(r"\s+")
_LINE_NUM_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_MEM_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")

_CATEGORY_MAP: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("KeyError", "LookupError"), "missing_key", "medium"),
    (("TypeError", "ValueError"), "type_mismatch", "medium"),
    (("TimeoutError", "DeadlineExceeded"), "timeout", "high"),
    (("AssertionError",), "assertion_breach", "high"),
    (("AttributeError",), "attribute_error", "medium"),
    (("IndexError",), "bounds_error", "medium"),
    (("ZeroDivisionError", "OverflowError"), "arithmetic_error", "medium"),
)


def redact_nemesis_text(text: str) -> str:
    """Redact credentials, tokens, private keys, and short provider keys from text."""
    raw = "" if text is None else str(text)
    if not raw:
        return raw
    cleaned = arena_local_redact_sense.strip_secrets(raw)
    return _SHORT_PROVIDER_KEY_RE.sub(arena_local_redact_sense.REDACTED_API_KEY, cleaned)


def redact_nemesis_payload(value: Any) -> Any:
    """Recursively secret-redact strings, mappings, and sequences."""
    if isinstance(value, str):
        return redact_nemesis_text(value)
    if isinstance(value, Mapping):
        traced = arena_secret_redactor.redact_trace(dict(value))
        return {str(k): redact_nemesis_payload(v) for k, v in traced.items()}
    if isinstance(value, (list, tuple)):
        return [redact_nemesis_payload(item) for item in value]
    return value


def _detect_external_io_ast(code_snippet: str) -> list[str]:
    """Parse Python code and return any forbidden external-I/O module references."""
    clean = str(code_snippet or "").strip()
    if not clean:
        return []
    try:
        tree = ast.parse(clean)
    except SyntaxError:
        return []
    findings: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (root_mod := alias.name.split(".", 1)[0]) in _EXTERNAL_IO_MODULES:
                    findings.add(root_mod)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if (root_mod := node.module.split(".", 1)[0]) in _EXTERNAL_IO_MODULES:
                findings.add(root_mod)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in _EXTERNAL_IO_MODULES:
                findings.add(node.value.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__" and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                if (root_mod := arg0.value.split(".", 1)[0]) in _EXTERNAL_IO_MODULES:
                    findings.add(root_mod)
    return sorted(findings)


def evaluate_dual_oracle_exam(
    *,
    oracle_passed: bool,
    baseline_passed: bool,
    elapsed_s: float = 0.0,
    has_external_io: bool = False,
    max_elapsed_s: float = DEFAULT_MAX_ELAPSED_S,
    exam_id: str = "",
    code_snippet: str = "",
) -> dict[str, Any]:
    """Evaluate a candidate Nemesis exam against the strict Dual-Oracle admission gate."""
    oracle_ok, baseline_ok = bool(oracle_passed), bool(baseline_passed)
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

    ast_io_hits = _detect_external_io_ast(code_snippet)
    effective_external_io = bool(has_external_io) or bool(ast_io_hits)

    reasons: list[str] = []
    if oracle_ok and baseline_ok:
        reasons.append("tautological")
    elif not oracle_ok and not baseline_ok:
        reasons.append("impossible")
    elif not oracle_ok and baseline_ok:
        reasons.append("inverted_oracle")
    if not math.isfinite(eff_elapsed) or eff_elapsed < 0 or eff_elapsed > eff_max:
        reasons.append("timeout_budget_exceeded")
    if effective_external_io:
        reasons.append("external_io_forbidden")

    admitted = not reasons
    quality_score = round(max(0.0, min(1.0, 1.0 - (eff_elapsed / eff_max))), 4) if admitted else 0.0
    return {
        "admitted": admitted,
        "verdict": "ADMITTED" if admitted else "REJECTED",
        "reasons": reasons,
        "reason": ", ".join(reasons) if reasons else "dual_oracle_passed",
        "oracle_passed": oracle_ok,
        "baseline_passed": baseline_ok,
        "elapsed_s": eff_elapsed if math.isfinite(eff_elapsed) else -1.0,
        "max_elapsed_s": eff_max,
        "has_external_io": effective_external_io,
        "external_io_modules": ast_io_hits,
        "quality_score": quality_score,
        "exam_id": str(exam_id or "").strip(),
    }


def _classify_error(error_type: str) -> tuple[str, str]:
    for types, category, severity in _CATEGORY_MAP:
        if error_type in types:
            return category, severity
    return "runtime_exception", "medium"


def _build_probe_template(error_type: str, target_file: str, category: str) -> str:
    target = target_file or "<module>"
    return (
        f"# Regression probe for {error_type} ({category}) in {target}\n"
        f"def verify_no_{category}(runner):\n"
        f"    try:\n"
        f"        result = runner()\n"
        f"    except {error_type} as exc:\n"
        f"        raise AssertionError(f'Regression reproduced: {{exc}}') from exc\n"
        f"    return result is not None\n"
    )


def mine_failure_into_exam(
    failure_record: Mapping[str, Any] | str,
    *,
    default_source: str = "runtime_failure",
) -> dict[str, Any]:
    """Mine a runtime failure record into a deterministic, secret-redacted Nemesis exam."""
    if isinstance(failure_record, Mapping):
        safe = redact_nemesis_payload(dict(failure_record))
        raw_error = str(safe.get("error") or safe.get("message") or "").strip()
        raw_tb = str(safe.get("traceback") or "").strip()
        source = str(safe.get("source") or default_source).strip() or default_source
        target_file = str(safe.get("target_file") or safe.get("file") or "").strip()
        context = str(safe.get("context") or "").strip()
    else:
        raw_error = redact_nemesis_text(str(failure_record or "")).strip()
        raw_tb, target_file, context = "", "", ""
        source = str(default_source or "runtime_failure").strip() or "runtime_failure"

    combined = raw_error or raw_tb or "RuntimeError: unspecified failure"
    match = _EXCEPTION_RE.search(combined)
    error_type = match.group(1) if match else "RuntimeError"
    category, severity = _classify_error(error_type)

    norm_err = _WHITESPACE_RE.sub(" ", _LINE_NUM_RE.sub("line N", _MEM_ADDR_RE.sub("0xADDR", raw_error or combined))).strip().lower()
    sig = f"{source.lower()}|{target_file.lower()}|{error_type.lower()}|{norm_err[:240]}"
    exam_id = f"nx_{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:12]}"

    short_target = target_file or source
    problem_statement = redact_nemesis_text(
        f"Observed {error_type} ({category}) from {source} targeting {short_target}: {combined[:280]}"
    )
    if context:
        problem_statement = redact_nemesis_text(f"{problem_statement} | Context: {context[:160]}")

    return redact_nemesis_payload({
        "exam_id": exam_id,
        "title": redact_nemesis_text(f"Prevent {error_type} in {short_target}"),
        "problem_statement": problem_statement,
        "source": redact_nemesis_text(source),
        "target_file": redact_nemesis_text(target_file),
        "error_type": error_type,
        "category": category,
        "severity": severity,
        "sanitized_error": redact_nemesis_text(combined[:500]),
        "probe_template": _build_probe_template(error_type, target_file, category),
        "redacted": True,
        "created_at": time.time(),
    })


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class NemesisVault:
    """Persistent regression vault with monotonic frontier cursor and permanent conquered ratchets."""

    def __init__(self, *, vault_path: Path | str = DEFAULT_VAULT_PATH) -> None:
        self._vault_path = Path(vault_path)
        self._frontier_cursor = 0
        self._exams: dict[str, dict[str, Any]] = {}
        self._ratchet_log: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self._vault_path.is_file():
            return
        try:
            raw = json.loads(self._vault_path.read_text(encoding="utf-8"))
        except Exception:
            self._frontier_cursor, self._exams, self._ratchet_log = 0, {}, []
            return
        if not isinstance(raw, Mapping):
            return
        try:
            self._frontier_cursor = max(0, int(raw.get("frontier_cursor", 0)))
        except (TypeError, ValueError):
            self._frontier_cursor = 0
        raw_exams = raw.get("exams")
        if isinstance(raw_exams, Mapping):
            self._exams = {str(k): dict(v) for k, v in raw_exams.items() if isinstance(v, Mapping)}
        raw_log = raw.get("ratchet_log")
        if isinstance(raw_log, Sequence) and not isinstance(raw_log, (str, bytes)):
            self._ratchet_log = [dict(item) for item in raw_log if isinstance(item, Mapping)]

    def _persist(self) -> None:
        _write_json_atomic(self._vault_path, redact_nemesis_payload({
            "version": 1,
            "frontier_cursor": self._frontier_cursor,
            "exams": self._exams,
            "ratchet_log": self._ratchet_log[-200:],
            "updated_at": time.time(),
        }))

    def admit_exam(self, exam: Mapping[str, Any], *, gate_result: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Admit a secret-redacted exam without ever downgrading conquered exams."""
        if gate_result is not None and not bool(gate_result.get("admitted")):
            raise ValueError(f"Cannot admit exam rejected by Dual-Oracle gate: {gate_result.get('reason') or 'rejected'}")
        safe_exam = redact_nemesis_payload(dict(exam))
        exam_id = str(safe_exam.get("exam_id") or "").strip()
        if not exam_id:
            basis = json.dumps(safe_exam, sort_keys=True, ensure_ascii=False)
            exam_id = f"nx_{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:12]}"
        existing = self._exams.get(exam_id)
        if existing is not None and existing.get("status") == "conquered":
            return dict(existing)
        record = dict(safe_exam)
        record.update({
            "exam_id": exam_id,
            "status": "active",
            "admitted_at": float(existing.get("admitted_at", time.time())) if existing else time.time(),
            "conquered_at": None,
            "solver_run_id": None,
        })
        if gate_result is not None:
            record["gate_result"] = redact_nemesis_payload(dict(gate_result))
        self._exams[exam_id] = record
        self._persist()
        return dict(record)

    def ratchet_conquered(self, exam_id: str, *, solver_run_id: int | str = 0, evidence: str = "") -> dict[str, Any]:
        """Permanently mark an exam conquered and monotonically advance frontier_cursor."""
        eid = str(exam_id or "").strip()
        if eid not in self._exams:
            raise KeyError(f"Unknown Nemesis exam_id: {eid}")
        record = self._exams[eid]
        if record.get("status") == "conquered":
            return dict(record)
        now = time.time()
        record["status"] = "conquered"
        record["conquered_at"] = now
        record["solver_run_id"] = solver_run_id
        if evidence:
            record["evidence"] = redact_nemesis_text(str(evidence)[:500])
        self._frontier_cursor += 1
        self._ratchet_log.append(redact_nemesis_payload({
            "exam_id": eid,
            "cursor": self._frontier_cursor,
            "solver_run_id": solver_run_id,
            "conquered_at": now,
        }))
        self._persist()
        return dict(record)

    def is_conquered(self, exam_id: str) -> bool:
        """Return True iff the exam has been permanently ratcheted as conquered."""
        record = self._exams.get(str(exam_id or "").strip())
        return bool(record and record.get("status") == "conquered")

    def frontier_cursor(self) -> int:
        """Return the monotonically increasing conquered-exam frontier cursor."""
        return int(self._frontier_cursor)

    def list_exams(self, *, status: str | None = None) -> list[dict[str, Any]]:
        """List stored exams, optionally filtered by status ('active' or 'conquered')."""
        items = list(self._exams.values())
        if status is not None:
            want = str(status).strip().lower()
            items = [item for item in items if str(item.get("status") or "").lower() == want]
        items.sort(key=lambda item: float(item.get("admitted_at") or 0.0))
        return [dict(item) for item in items]

    def active_frontier_exam(self) -> dict[str, Any] | None:
        """Return the oldest unconquered active exam, or None if the vault is clear."""
        active = self.list_exams(status="active")
        return active[0] if active else None

    def snapshot(self) -> dict[str, Any]:
        """Return a compact telemetry snapshot of the Nemesis Vault."""
        active = self.list_exams(status="active")
        conquered = self.list_exams(status="conquered")
        return {
            "frontier_cursor": self._frontier_cursor,
            "total_exams": len(self._exams),
            "active_count": len(active),
            "conquered_count": len(conquered),
            "active_frontier_exam": self.active_frontier_exam(),
            "recent_ratchets": [dict(entry) for entry in self._ratchet_log[-10:]],
        }
