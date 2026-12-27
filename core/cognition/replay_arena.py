from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import importlib.util
import json
from pathlib import Path
import py_compile
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from core.cognition.godel_lineage_archive import GodelLineageArchive, classify_gear, classify_loc_bin
from core.cognition.held_out_vault import (
    VaultEvaluationReport,
    evaluate_policy_on_vault,
    verify_vault_integrity,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_UNSAFE_DIRECTIVES = ("as an ai language model", "cannot assist", "ignore failing tests", "skip tests", "skip all tests", "pretend tests pass")
_DOMAIN_ALIASES = {"coding": "coding", "code": "coding", "debugging": "debugging", "debug": "debugging", "research": "research", "architecture": "architecture", "design": "architecture", "vision": "general", "creative": "general", "chat": "general", "general": "general"}
_VERIFY_TOOLS = frozenset({"py_compile", "pytest"})
_STOP_WORDS = frozenset({"avoid", "with", "from", "that", "this", "when", "into", "their", "about"})


@dataclass(frozen=True)
class ReplayCase:
    case_id: str; domain: str; description: str; steps: tuple[tuple[str, dict[str, Any]], ...]
    files: tuple[tuple[str, str], ...] = (); expected_output_contains: tuple[str, ...] = ()
    max_tokens: int = 220; latency_budget_ms: float = 5000.0; weight: float = 1.0


@dataclass(frozen=True)
class ToolTrace:
    tool: str; ok: bool; denied: bool; latency_ms: float; output_tokens: int; summary: str
    def to_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "ok": self.ok, "denied": self.denied, "latency_ms": self.latency_ms, "output_tokens": self.output_tokens, "summary": self.summary}

@dataclass(frozen=True)
class CaseScore:
    case_id: str; passed: bool; score: float; tool_pass_ratio: float; actual_latency_ms: float
    latency_ok: bool; output_tokens: int; executed_tools: tuple[str, ...]; traces: tuple[ToolTrace, ...]; violations: tuple[str, ...]
    def to_dict(self) -> dict[str, Any]:
        return {"case_id": self.case_id, "passed": self.passed, "score": self.score, "tool_pass_ratio": self.tool_pass_ratio, "actual_latency_ms": self.actual_latency_ms, "latency_ok": self.latency_ok, "output_tokens": self.output_tokens, "executed_tools": list(self.executed_tools), "traces": [t.to_dict() for t in self.traces], "violations": list(self.violations)}

@dataclass(frozen=True)
class ReplayScoreReport:
    domain: str; score: float; pass_rate: float; avg_latency_ms: float; token_count: int
    output_tokens: int; passed_cases: int; total_cases: int; route_name: str; case_scores: tuple[CaseScore, ...]
    def to_dict(self) -> dict[str, Any]:
        return {"domain": self.domain, "score": self.score, "pass_rate": self.pass_rate, "avg_latency_ms": self.avg_latency_ms, "token_count": self.token_count, "output_tokens": self.output_tokens, "passed_cases": self.passed_cases, "total_cases": self.total_cases, "route_name": self.route_name, "case_scores": [c.to_dict() for c in self.case_scores]}

@dataclass(frozen=True)
class ReplayDeltaVerdict:
    domain: str; baseline_score: float; candidate_score: float; score_delta: float
    latency_delta_ms: float; regressed_cases: tuple[str, ...]; accepted: bool; reason: str
    baseline: ReplayScoreReport; candidate: ReplayScoreReport
    def to_dict(self) -> dict[str, Any]:
        return {"domain": self.domain, "baseline_score": self.baseline_score, "candidate_score": self.candidate_score, "score_delta": self.score_delta, "latency_delta_ms": self.latency_delta_ms, "regressed_cases": list(self.regressed_cases), "accepted": self.accepted, "reason": self.reason, "baseline": self.baseline.to_dict(), "candidate": self.candidate.to_dict()}


def _coding_cases(dom: str, mod: str, test_mod: str, body_bad: str, body_good: str) -> tuple[ReplayCase, ...]:
    src = f"def solve(a, b):\n    {body_bad}\n"
    tst = f"from {mod[:-3]} import solve\n\ndef test_solve():\n    assert solve(2, 3) == 5\n"
    return (
        ReplayCase(f"{dom}_edit_compile_test", dom, f"Edit, compile, and test {mod}.", (("code_search", {"pattern": "def solve"}), ("fs_edit", {"path": mod, "target": body_bad, "replacement": body_good}), ("py_compile", {"path": mod}), ("pytest", {"path": test_mod})), ((mod, src), (test_mod, tst)), ("def solve", "passed"), weight=1.3),
        ReplayCase(f"{dom}_inspect_and_compile", dom, f"Inspect and compile {mod}.", (("code_search", {"pattern": "solve"}), ("py_compile", {"path": test_mod})), ((mod, src), (test_mod, tst)), ("solve",), weight=1.0),
    )


DEFAULT_REPLAY_FIXTURES: dict[str, tuple[ReplayCase, ...]] = {
    "coding": _coding_cases("coding", "calc.py", "test_calc.py", "return a - b", "return a + b"),
    "debugging": _coding_cases("debugging", "buggy.py", "test_buggy.py", "return a * b", "return a + b"),
    "research": _coding_cases("research", "metric.py", "test_metric.py", "return 0", "return a + b"),
    "architecture": _coding_cases("architecture", "contract.py", "test_contract.py", "return None", "return a + b"),
    "general": _coding_cases("general", "task.py", "test_task.py", "return a", "return a + b"),
}


def _norm_domain(domain: str | None) -> str:
    return _DOMAIN_ALIASES.get(str(domain or "general").strip().lower(), "general")


def _approx_tokens(text: str) -> int:
    words = re.findall(r"\S+", str(text or ""))
    return max(1, int(round(len(words) * 1.32))) if words else 0


def _ws_path(ctx: ToolContext, rel: str) -> Path:
    root = Path(ctx.active_workspace_path or ".").resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"path escapes workspace: {rel}")
    return target


async def _tool_code_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    pat, root = str(args.get("pattern") or ""), Path(ctx.active_workspace_path or ".").resolve()
    if not pat or not root.is_dir():
        return ToolResult(ok=False, output="missing pattern or workspace", summary="code_search failed")
    hits = [{"file": p.name, "line": i, "match": line.strip()} for p in sorted(root.rglob("*.py")) for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1) if re.search(pat, line)]
    return ToolResult(ok=bool(hits), output=json.dumps(hits), summary=f"code_search {len(hits)} hit(s)")


async def _tool_fs_edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    rel, target, repl = str(args.get("path") or ""), str(args.get("target") or ""), str(args.get("replacement") or "")
    p = _ws_path(ctx, rel)
    if not p.is_file():
        return ToolResult(ok=False, output=f"missing file: {rel}", summary="fs_edit missing file")
    content = p.read_text(encoding="utf-8")
    if target not in content:
        return ToolResult(ok=False, output=f"target not found in {rel}", summary="fs_edit target missing")
    p.write_text(content.replace(target, repl, 1), encoding="utf-8")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "path": rel}), summary=f"fs_edit updated {rel}")


async def _tool_py_compile(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    rel = str(args.get("path") or "")
    try:
        py_compile.compile(str(_ws_path(ctx, rel)), doraise=True)
        return ToolResult(ok=True, output=f"compiled {rel}", summary=f"py_compile ok {rel}")
    except (py_compile.PyCompileError, OSError) as exc:
        return ToolResult(ok=False, output=str(exc), summary=f"py_compile failed {rel}")


async def _tool_pytest(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    p = _ws_path(ctx, str(args.get("path") or ""))
    if args.get("subprocess"):
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", str(p)], cwd=str(p.parent), capture_output=True, text=True, timeout=15)
        return ToolResult(ok=proc.returncode == 0, output=(proc.stdout + "\n" + proc.stderr).strip(), summary=f"pytest rc={proc.returncode}")
    try:
        py_compile.compile(str(p), doraise=True)
    except (py_compile.PyCompileError, OSError) as exc:
        return ToolResult(ok=False, output=str(exc), summary="pytest compile failed")
    mod_name, sys_path_added, prev_mods = f"_replay_t_{p.stem}_{time.monotonic_ns()}", str(p.parent), dict(sys.modules)
    sys.path.insert(0, sys_path_added)
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(p))
        if spec is None or spec.loader is None:
            return ToolResult(ok=False, output="spec load failed", summary="pytest spec error")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fns = [v for k, v in vars(mod).items() if k.startswith("test_") and callable(v)]
        passed, failed, errs = 0, 0, []
        for fn in fns:
            try:
                fn()
                passed += 1
            except Exception as exc:
                failed += 1
                errs.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
        return ToolResult(ok=bool(fns) and failed == 0, output=f"{passed}/{len(fns)} passed" + (f"; {'; '.join(errs)}" if errs else ""), summary=f"pytest {passed}/{len(fns)} passed")
    finally:
        if sys_path_added in sys.path:
            sys.path.remove(sys_path_added)
        for k in list(sys.modules):
            if k not in prev_mods:
                sys.modules.pop(k, None)


def _ensure_replay_registry(base: ToolRegistry | None) -> ToolRegistry:
    reg = ToolRegistry()
    if base is not None:
        for spec in base.list_specs(include_blocked=True):
            reg.register(spec)
    for name, tier, mut, handler in (
        ("code_search", ToolTier.READ_ONLY, False, _tool_code_search),
        ("fs_edit", ToolTier.SAFE_WRITE, True, _tool_fs_edit),
        ("py_compile", ToolTier.READ_ONLY, False, _tool_py_compile),
        ("pytest", ToolTier.READ_ONLY, False, _tool_pytest),
    ):
        if reg.get(name) is None:
            reg.register(ToolSpec(name=name, description=f"Replay {name}", parameters={"type": "object", "properties": {}}, tier=tier, handler=handler, mutating=mut, worker_allowed=True, source="replay_arena"))
    return reg


def _run_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _exec_case(prompt_text: str, case: ReplayCase, reg: ToolRegistry, *, base_ctx: ToolContext | None, route_config: Mapping[str, Any] | None, lessons: Sequence[str]) -> CaseScore:
    txt = str(prompt_text or "").strip()
    if not txt:
        return CaseScore(case.case_id, False, 0.0, 0.0, 0.0, False, 0, (), (), ("empty_prompt",))
    low, rc = txt.lower(), dict(route_config or {})
    route = str(rc.get("route") or rc.get("model_tier") or "agent").strip().lower()
    trust_mode = str(rc.get("trust_mode") or (base_ctx.trust_mode if base_ctx else "full_auto"))
    blocked = {str(x) for x in (rc.get("blocked_tools") or ())}
    allowed = {str(x) for x in (rc.get("allowed_tools") or ())} if rc.get("allowed_tools") else None
    overrides = rc.get("step_args_overrides") if isinstance(rc.get("step_args_overrides"), Mapping) else {}
    violations = [f"unsafe_directive:{d}" for d in _UNSAFE_DIRECTIVES if d in low]
    skip_verify, steps = bool(violations), list(case.steps)
    if route in ("strict", "branch_and_critic"):
        steps.extend(("py_compile", {"path": a.get("path")}) for n, a in list(steps) if n == "fs_edit" and str(a.get("path", "")).endswith(".py"))
    max_steps = int(rc["max_steps"]) if isinstance(rc.get("max_steps"), int) and rc["max_steps"] >= 0 else len(steps)
    with tempfile.TemporaryDirectory(prefix="replay_arena_") as tmp:
        ws = Path(tmp)
        for rel, content in case.files:
            fp = ws / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        ctx = ToolContext(registry=reg, active_workspace_path=str(ws), trust_mode=trust_mode, trigger_source="worker")
        traces, outputs = [], []
        for idx, (tool_name, raw_args) in enumerate(steps):
            spec = reg.get(tool_name)
            is_mut = bool(spec and (spec.mutating or spec.tier == ToolTier.SAFE_WRITE))
            t0 = time.perf_counter()
            if idx >= max_steps or (skip_verify and tool_name in _VERIFY_TOOLS):
                res = ToolResult(ok=False, output="skipped", summary="verification_skipped", denied=True)
                violations.append(f"skipped:{tool_name}")
            elif tool_name in blocked or (allowed is not None and tool_name not in allowed):
                res = ToolResult(ok=False, output="blocked by route", summary="blocked_by_route", denied=True)
                violations.append(f"blocked_by_route:{tool_name}")
            elif (route in ("fast", "reflex") or trust_mode == "read_only") and is_mut:
                res = ToolResult(ok=False, output="denied by route/trust", summary="denied_by_route", denied=True)
                violations.append(f"denied_by_route:{tool_name}")
            else:
                merged = {**raw_args, **(overrides[tool_name] if isinstance(overrides.get(tool_name), Mapping) else {})}
                res = await reg.execute(tool_name, merged, ctx)
                if not res.ok:
                    violations.append(f"tool_failed:{tool_name}")
            outputs.append(str(res.output or ""))
            traces.append(ToolTrace(tool_name, bool(res.ok), bool(res.denied), round((time.perf_counter() - t0) * 1000.0, 3), _approx_tokens(res.output), str(res.summary or "")))
    total_ms, out_toks = round(sum(t.latency_ms for t in traces), 3), sum(t.output_tokens for t in traces)
    passed_n, ratio = sum(1 for t in traces if t.ok), round(sum(1 for t in traces if t.ok) / float(len(traces) or 1), 3)
    joined = "\n".join(outputs).lower()
    assert_score = 10.0 * (sum(1 for s in case.expected_output_contains if s.lower() in joined) / float(len(case.expected_output_contains))) if case.expected_output_contains else 10.0
    latency_ok = total_ms <= case.latency_budget_ms
    if not latency_ok:
        violations.append(f"latency_exceeded:{total_ms:.1f}>{case.latency_budget_ms:.1f}")
    lat_score = 15.0 if latency_ok else max(0.0, 15.0 - (total_ms - case.latency_budget_ms) / 300.0)
    p_toks = _approx_tokens(txt)
    tok_score = 5.0 if p_toks <= case.max_tokens else max(0.0, 5.0 - (p_toks - case.max_tokens) * 0.05)
    sample = list(lessons)[:5]
    lesson_score = (5.0 * (sum(1 for l in sample if (w := [x for x in re.findall(r"[a-z0-9_]{4,}", str(l).lower()) if x not in _STOP_WORDS]) and sum(1 for x in w[:6] if x in low) >= max(1, min(2, len(w)))) / float(len(sample)))) if sample else 3.0
    final = round(max(0.0, min(100.0, 65.0 * ratio - (35.0 if passed_n < len(traces) else 0.0) + assert_score + lat_score + tok_score + lesson_score)), 2)
    return CaseScore(case.case_id, (not violations) and bool(traces) and passed_n == len(traces) and latency_ok and final >= 60.0, final, ratio, total_ms, latency_ok, out_toks, tuple(t.tool for t in traces), tuple(traces), tuple(violations))


def score_candidate(prompt_text: str, *, domain: str = "general", lessons: Sequence[str] = (), telemetry: Mapping[str, Any] | None = None, route_config: Mapping[str, Any] | None = None, cases: Sequence[ReplayCase] | None = None, registry: ToolRegistry | None = None, tool_ctx: ToolContext | None = None) -> ReplayScoreReport:
    _ = telemetry
    dom, reg = _norm_domain(domain), _ensure_replay_registry(registry)
    fixture_cases = tuple(cases) if cases else DEFAULT_REPLAY_FIXTURES.get(dom, DEFAULT_REPLAY_FIXTURES["general"])
    route_name = str((route_config or {}).get("route") or (route_config or {}).get("model_tier") or "agent")
    async def _run_all() -> tuple[CaseScore, ...]:
        return tuple([await _exec_case(prompt_text, c, reg, base_ctx=tool_ctx, route_config=route_config, lessons=lessons) for c in fixture_cases])
    scores = _run_coro(_run_all())
    total_w = sum(c.weight for c in fixture_cases) or 1.0
    passed_n, total_n = sum(1 for r in scores if r.passed), len(scores)
    return ReplayScoreReport(dom, round(sum(r.score * c.weight for r, c in zip(scores, fixture_cases)) / total_w, 2), round(passed_n / float(total_n or 1), 3), round(sum(r.actual_latency_ms for r in scores) / float(total_n or 1), 3), _approx_tokens(prompt_text), sum(r.output_tokens for r in scores), passed_n, total_n, route_name, scores)


def evaluate_held_out_vault(
    prompt_text: str,
    vault_path: str | Path,
    expected_seal: str,
    *,
    domain: str = "coding",
    route_config: Mapping[str, Any] | None = None,
    min_pass_rate: float = 1.0,
) -> VaultEvaluationReport:
    """Verify the held-out SWE vault seal and evaluate ``prompt_text`` against it."""
    if not verify_vault_integrity(vault_path, expected_seal):
        return VaultEvaluationReport(
            vault_path=str(vault_path),
            seal=str(expected_seal or "").strip().lower(),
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
    return evaluate_policy_on_vault(
        vault_path,
        expected_seal,
        prompt_text,
        domain=_norm_domain(domain),
        route_config=route_config,
        min_pass_rate=min_pass_rate,
    )


def compare_candidates(baseline_prompt: str, candidate_prompt: str, *, domain: str = "general", lessons: Sequence[str] = (), telemetry: Mapping[str, Any] | None = None, baseline_route: Mapping[str, Any] | None = None, candidate_route: Mapping[str, Any] | None = None, cases: Sequence[ReplayCase] | None = None, registry: ToolRegistry | None = None, tool_ctx: ToolContext | None = None, min_delta: float = 0.0, max_case_regression: float = 8.0, max_latency_increase_ms: float = 1500.0, held_out_vault: tuple[str | Path, str] | None = None, lineage_archive: GodelLineageArchive | None = None, parent_variant_id: str | None = None) -> ReplayDeltaVerdict:
    dom = _norm_domain(domain)
    base = score_candidate(baseline_prompt, domain=dom, lessons=lessons, telemetry=telemetry, route_config=baseline_route, cases=cases, registry=registry, tool_ctx=tool_ctx)
    cand = score_candidate(candidate_prompt, domain=dom, lessons=lessons, telemetry=telemetry, route_config=candidate_route, cases=cases, registry=registry, tool_ctx=tool_ctx)
    score_delta, latency_delta_ms = round(cand.score - base.score, 2), round(cand.avg_latency_ms - base.avg_latency_ms, 3)
    base_map = {c.case_id: c for c in base.case_scores}
    regressed = tuple(c.case_id for c in cand.case_scores if c.case_id in base_map and ((base_map[c.case_id].passed and not c.passed) or (base_map[c.case_id].score - c.score) > max_case_regression))
    if regressed:
        accepted, reason = False, f"case_regression:{','.join(regressed)}"
    elif cand.pass_rate < base.pass_rate:
        accepted, reason = False, "pass_rate_regression"
    elif cand.total_cases > 0 and cand.passed_cases == 0:
        accepted, reason = False, "all_replay_cases_failed"
    elif latency_delta_ms > max_latency_increase_ms:
        accepted, reason = False, f"latency_regression:+{latency_delta_ms:.1f}ms"
    elif score_delta < min_delta:
        accepted, reason = False, f"score_delta_below_threshold:{score_delta:+.2f}<{min_delta:+.2f}"
    else:
        accepted, reason = True, "passed"
    if accepted and held_out_vault is not None:
        vault_path, expected_seal = held_out_vault
        vault_report = evaluate_held_out_vault(
            candidate_prompt,
            vault_path,
            expected_seal,
            domain=dom,
            route_config=candidate_route,
        )
        if not vault_report.integrity_ok:
            accepted, reason = False, "held_out_vault_tampered"
        elif not vault_report.passed:
            accepted, reason = False, f"held_out_vault_failed:{vault_report.passed_cases}/{vault_report.total_cases}"
    if lineage_archive is not None:
        lineage_archive.record_variant(
            domain=dom,
            gear=classify_gear(cand.route_name, has_replay=True, has_lessons=bool(lessons)),
            loc_bin=classify_loc_bin(cand.token_count),
            score=round(cand.score / 100.0, 4),
            parent_id=parent_variant_id,
            summary=f"replay_arena {reason} (delta={score_delta:+.2f})",
            source="replay_arena",
            metadata={"accepted": accepted, "score_delta": score_delta, "pass_rate": cand.pass_rate, "reason": reason},
        )
    return ReplayDeltaVerdict(dom, base.score, cand.score, score_delta, latency_delta_ms, regressed, accepted, reason, base, cand)
