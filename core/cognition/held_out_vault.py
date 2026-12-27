"""SHA-256 tamper-sealed held-out SWE evaluation vault.

Provides canonical JSON sealing, constant-time integrity verification, and
held-out policy evaluation for callable policies (input -> output) and SWE
prompt policies executed via ``core.cognition.replay_arena``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import time
from typing import Any

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class VaultTamperError(ValueError):
    """Raised when a held-out vault fails SHA-256 or structural integrity checks."""


@dataclass(frozen=True)
class VaultCaseResult:
    case_id: str
    passed: bool
    score: float
    expected: Any
    actual: Any
    latency_ms: float
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "passed": self.passed,
            "score": self.score,
            "expected": self.expected,
            "actual": self.actual,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class VaultEvaluationReport:
    vault_path: str
    seal: str
    integrity_ok: bool
    passed: bool
    score: float
    pass_rate: float
    passed_cases: int
    total_cases: int
    avg_latency_ms: float
    reason: str
    results: tuple[VaultCaseResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_path": self.vault_path,
            "seal": self.seal,
            "integrity_ok": self.integrity_ok,
            "passed": self.passed,
            "score": self.score,
            "pass_rate": self.pass_rate,
            "passed_cases": self.passed_cases,
            "total_cases": self.total_cases,
            "avg_latency_ms": self.avg_latency_ms,
            "reason": self.reason,
            "results": [r.to_dict() for r in self.results],
        }


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _extract_cases(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        raw_cases = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("cases"), list):
        raw_cases = parsed["cases"]
    else:
        raise ValueError("vault payload must be a JSON list or an object with a 'cases' list")
    if not raw_cases or not all(isinstance(item, dict) for item in raw_cases):
        raise ValueError("vault cases must be a non-empty list of JSON objects")
    return [dict(item) for item in raw_cases]


def create_sealed_vault(
    vault_path: str | Path,
    cases: Sequence[Mapping[str, Any]],
    *,
    sidecar_seal: bool = False,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Write canonical JSON cases to ``vault_path`` and return its SHA-256 hex seal."""
    if not cases or isinstance(cases, (str, bytes)):
        raise ValueError("cases must be a non-empty sequence of mappings")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(cases):
        if not isinstance(item, Mapping):
            raise ValueError(f"case at index {idx} must be a mapping")
        normalized.append(dict(item))
    payload: Any = (
        normalized
        if metadata is None
        else {"schema_version": 1, "metadata": dict(metadata), "cases": normalized}
    )
    raw = _canonical_bytes(payload)
    target = Path(vault_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    seal = _sha256_hex(raw)
    if sidecar_seal:
        target.with_suffix(target.suffix + ".sha256").write_text(seal + "\n", encoding="utf-8")
    return seal


def verify_vault_integrity(vault_path: str | Path, expected_seal: str) -> bool:
    """Return ``True`` only if ``vault_path`` matches ``expected_seal`` and has valid case JSON."""
    norm_seal = str(expected_seal or "").strip().lower()
    if not _SHA256_HEX_RE.match(norm_seal):
        return False
    try:
        raw = Path(vault_path).read_bytes()
    except OSError:
        return False
    if not hmac.compare_digest(_sha256_hex(raw), norm_seal):
        return False
    try:
        _extract_cases(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    return True


def _load_verified_cases(vault_path: str | Path, expected_seal: str) -> list[dict[str, Any]]:
    if not verify_vault_integrity(vault_path, expected_seal):
        raise VaultTamperError(f"held-out vault integrity check failed: {vault_path}")
    return _extract_cases(json.loads(Path(vault_path).read_bytes().decode("utf-8")))


def _to_replay_case(case: Mapping[str, Any], idx: int, default_domain: str) -> Any:
    from core.cognition.replay_arena import ReplayCase

    case_id = str(case.get("case_id") or case.get("id") or f"vault_case_{idx}")
    steps = tuple((str(s[0]), dict(s[1]) if len(s) > 1 and isinstance(s[1], Mapping) else {}) for s in (case.get("steps") or ()))
    files = tuple((str(f[0]), str(f[1])) for f in (case.get("files") or ()))
    return ReplayCase(
        case_id=case_id,
        domain=str(case.get("domain") or default_domain),
        description=str(case.get("description") or f"Held-out SWE case {case_id}"),
        steps=steps,
        files=files,
        expected_output_contains=tuple(str(x) for x in (case.get("expected_output_contains") or ())),
        max_tokens=int(case.get("max_tokens") or 220),
        latency_budget_ms=float(case.get("latency_budget_ms") or 5000.0),
        weight=float(case.get("weight") or 1.0),
    )


def _evaluate_callable_cases(
    cases: Sequence[Mapping[str, Any]],
    policy: Callable[[Any], Any],
) -> tuple[VaultCaseResult, ...]:
    results: list[VaultCaseResult] = []
    for idx, case in enumerate(cases):
        case_id = str(case.get("case_id") or case.get("id") or f"vault_case_{idx}")
        expected = case.get("expected")
        contains = tuple(str(x) for x in (case.get("expected_contains") or ()))
        arg = case["input"] if "input" in case else case
        t0 = time.perf_counter()
        actual: Any = None
        err = ""
        try:
            actual = policy(arg)
            passed = (actual == expected) if "expected" in case else True
            if passed and contains:
                passed = all(token in str(actual) for token in contains)
        except Exception as exc:
            passed = False
            err = f"{type(exc).__name__}: {exc}"
        results.append(
            VaultCaseResult(
                case_id=case_id,
                passed=passed,
                score=100.0 if passed else 0.0,
                expected=expected,
                actual=actual,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                error=err,
            )
        )
    return tuple(results)


def _evaluate_swe_prompt_cases(
    cases: Sequence[Mapping[str, Any]],
    prompt_text: str,
    *,
    domain: str,
    route_config: Mapping[str, Any] | None,
) -> tuple[VaultCaseResult, ...]:
    from core.cognition.replay_arena import score_candidate

    replay_cases = tuple(_to_replay_case(c, idx, domain) for idx, c in enumerate(cases))
    report = score_candidate(prompt_text, domain=domain, route_config=route_config, cases=replay_cases)
    return tuple(
        VaultCaseResult(
            case_id=cs.case_id,
            passed=cs.passed,
            score=cs.score,
            expected="all_tools_ok",
            actual=f"{sum(1 for t in cs.traces if t.ok)}/{len(cs.traces)}_tools_ok",
            latency_ms=cs.actual_latency_ms,
            error="; ".join(cs.violations),
        )
        for cs in report.case_scores
    )


def evaluate_policy_on_vault(
    vault_path: str | Path,
    expected_seal: str,
    policy: Callable[[Any], Any] | str,
    *,
    domain: str = "coding",
    route_config: Mapping[str, Any] | None = None,
    min_pass_rate: float = 1.0,
    raise_on_tamper: bool = False,
) -> VaultEvaluationReport:
    """Verify the vault's SHA-256 seal and evaluate a callable or SWE prompt policy."""
    vpath = str(vault_path)
    norm_seal = str(expected_seal or "").strip().lower()
    if not verify_vault_integrity(vault_path, norm_seal):
        if raise_on_tamper:
            raise VaultTamperError(f"held-out vault integrity check failed: {vpath}")
        return VaultEvaluationReport(
            vault_path=vpath,
            seal=norm_seal,
            integrity_ok=False,
            passed=False,
            score=0.0,
            pass_rate=0.0,
            passed_cases=0,
            total_cases=0,
            avg_latency_ms=0.0,
            reason="vault_tampered",
            results=(),
        )
    cases = _load_verified_cases(vault_path, norm_seal)
    if callable(policy):
        results = _evaluate_callable_cases(cases, policy)
    elif isinstance(policy, str):
        results = _evaluate_swe_prompt_cases(cases, policy, domain=domain, route_config=route_config)
    else:
        raise TypeError("policy must be a callable or a prompt string")
    total = len(results)
    passed_n = sum(1 for r in results if r.passed)
    pass_rate = round(passed_n / float(total or 1), 3)
    mean_score = round(sum(r.score for r in results) / float(total or 1), 2)
    avg_latency = round(sum(r.latency_ms for r in results) / float(total or 1), 3)
    ok = total > 0 and pass_rate >= min_pass_rate
    return VaultEvaluationReport(
        vault_path=vpath,
        seal=norm_seal,
        integrity_ok=True,
        passed=ok,
        score=mean_score,
        pass_rate=pass_rate,
        passed_cases=passed_n,
        total_cases=total,
        avg_latency_ms=avg_latency,
        reason="passed" if ok else "below_min_pass_rate",
        results=results,
    )
