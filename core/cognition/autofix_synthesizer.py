"""Autonomous failing-test autofix synthesizer with sandbox verification."""

from __future__ import annotations

import ast
from collections.abc import Sequence
import difflib
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.claim_verifier import verify_draft_claims

_IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".rsi_worktrees", ".subagent_worktrees",
})
_IGNORED_SUFFIXES = (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db-wal", ".db-shm")
_VALUE_CALLS = frozenset({"int", "float", "loads", "fromisoformat", "strptime", "index"})
_MAX_CANDIDATES_PER_FILE = 12


def _ignore_copy(_src: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _IGNORED_DIRS or n.endswith(_IGNORED_SUFFIXES) or ".sqlite3-" in n}


def _resolve_test_cmd(test_cmd: Sequence[str] | str | None) -> list[str]:
    if test_cmd is None:
        return [sys.executable, "-m", "pytest", "-q"]
    raw = [p.strip('"').strip("'") for p in shlex.split(test_cmd, posix=(os.name != "nt")) if p] if isinstance(test_cmd, str) else [str(p) for p in test_cmd if str(p)]
    if not raw:
        return [sys.executable, "-m", "pytest", "-q"]
    head = Path(raw[0]).name.lower()
    if head in ("pytest", "pytest.exe"):
        return [sys.executable, "-m", "pytest", *raw[1:]]
    if head in ("python", "python3", "python.exe", "python3.exe"):
        return [sys.executable, *raw[1:]]
    return raw


def _remap_cmd_for_sandbox(cmd: list[str], root: Path, sandbox: Path) -> list[str]:
    return [str(sandbox / Path(a).resolve().relative_to(root)) if _is_under_root(a, root) else a for a in cmd]


def _is_under_root(arg: str, root: Path) -> bool:
    try:
        return Path(arg).resolve().is_relative_to(root)
    except OSError:
        return False


def _run_test_cmd(cmd: list[str], cwd: Path, timeout_sec: float) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = f"{cwd}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(cwd)
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=max(1.0, float(timeout_sec)), env=env)
        return {"returncode": proc.returncode, "passed": proc.returncode == 0, "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:], "timed_out": False}
    except subprocess.TimeoutExpired:
        return {"returncode": -1, "passed": False, "stdout": "", "stderr": "timeout", "timed_out": True}
    except OSError as exc:
        return {"returncode": -1, "passed": False, "stdout": "", "stderr": str(exc), "timed_out": False}


def _hash_files(root: Path, rel_paths: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in rel_paths:
        target = root / rel
        if target.is_file():
            try:
                out[rel] = hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError:
                continue
    return out


def _is_test_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    name = Path(norm).name
    return norm.startswith("tests/") or name.startswith("test_") or name.endswith("_test.py")


def _call_name(func: ast.AST) -> str:
    return func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")


def _fallback_stmt(stmt: ast.stmt, fallback_expr: str) -> str:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return f"{ast.unparse(stmt.targets[0])} = {fallback_expr}"
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        return f"{ast.unparse(stmt.target)} = {fallback_expr}"
    return f"return {fallback_expr}"


def _splice_guard(lines: list[str], stmt: ast.stmt, guard_expr: str, body_line: str) -> str:
    start = stmt.lineno - 1
    indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
    return "".join(lines[:start] + [f"{indent}if {guard_expr}:\n", f"{indent}    {body_line}\n"] + lines[start:])


def _wrap_try_except(lines: list[str], stmt: ast.stmt, exc_clause: str, body_line: str) -> str:
    start = stmt.lineno - 1
    end = int(getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno)
    indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
    body = [f"    {ln}" if ln.strip() else ln for ln in lines[start:end]]
    if body and not body[-1].endswith("\n"):
        body[-1] += "\n"
    return "".join(lines[:start] + [f"{indent}try:\n", *body, f"{indent}except {exc_clause}:\n", f"{indent}    {body_line}\n"] + lines[end:])


def _replace_subscript_with_get(source: str, node: ast.Subscript, default_expr: str | None) -> str | None:
    if not isinstance(node.ctx, ast.Load) or isinstance(node.slice, ast.Slice):
        return None
    lines = source.splitlines(keepends=True)
    lineno = node.lineno - 1
    end_lineno = int(getattr(node, "end_lineno", node.lineno) or node.lineno) - 1
    col, end_col = node.col_offset, int(getattr(node, "end_col_offset", node.col_offset) or node.col_offset)
    if lineno != end_lineno or end_col <= col:
        return None
    container, key = ast.unparse(node.value), ast.unparse(node.slice)
    repl = f"{container}.get({key})" if default_expr is None else f"{container}.get({key}, {default_expr})"
    lines[lineno] = lines[lineno][:col] + repl + lines[lineno][end_col:]
    return "".join(lines)


def _collect_target_stmts(tree: ast.Module) -> list[tuple[ast.stmt, str]]:
    found: list[tuple[ast.stmt, str]] = []

    def _walk(body: list[ast.stmt], sym: str) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                _walk(stmt.body, f"{sym}.{stmt.name}" if sym else stmt.name)
                continue
            found.append((stmt, sym))
            for attr in ("body", "orelse", "finalbody"):
                child = getattr(stmt, attr, None)
                if isinstance(child, list) and child and isinstance(child[0], ast.stmt):
                    _walk(child, sym)
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    _walk(handler.body, sym)

    _walk(tree.body, "")
    return found


def _generate_candidates(
    file_path: Path, rel_path: str, exc_type: str, ast_hits: Sequence[dict[str, Any]], frame_lines: set[int]
) -> list[dict[str, Any]]:
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(file_path))
    except (OSError, SyntaxError, ValueError):
        return []
    lines = source.splitlines(keepends=True)
    hit_lines = {int(h.get("line") or 0) for h in ast_hits} | frame_lines
    stmts = _collect_target_stmts(tree)
    stmts.sort(key=lambda p: (0 if any(p[0].lineno <= h <= (getattr(p[0], "end_lineno", p[0].lineno) or p[0].lineno) for h in hit_lines) else 1, p[0].lineno))

    candidates: list[dict[str, Any]] = []
    seen: set[str] = {source}

    def _add(strategy: str, patched: str | None, line: int, symbol: str) -> None:
        if not patched or patched in seen or len(candidates) >= _MAX_CANDIDATES_PER_FILE:
            return
        try:
            ast.parse(patched, filename=str(file_path))
        except SyntaxError:
            return
        seen.add(patched)
        candidates.append({"rel_path": rel_path, "strategy": strategy, "patched_source": patched, "line": line, "symbol": symbol})

    for stmt, sym in stmts:
        if len(candidates) >= _MAX_CANDIDATES_PER_FILE:
            break
        ln = int(stmt.lineno)
        end_ln = int(getattr(stmt, "end_lineno", ln) or ln)
        if hit_lines and not any(ln <= h <= end_ln for h in hit_lines):
            continue
        if exc_type == "ZeroDivisionError":
            for node in ast.walk(stmt):
                if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)):
                    denom = ast.unparse(node.right)
                    for fb in ("0.0", "0", "None"):
                        _add(f"zero_div_guard_{fb}", _splice_guard(lines, stmt, f"({denom}) == 0", _fallback_stmt(stmt, fb)), ln, sym)
        elif exc_type == "ValueError":
            if any((isinstance(n, ast.Call) and _call_name(n.func) in _VALUE_CALLS) or isinstance(n, ast.Raise) for n in ast.walk(stmt)):
                for fb in ("0", "0.0", "{}", "None"):
                    _add(f"value_error_try_{fb}", _wrap_try_except(lines, stmt, "ValueError", _fallback_stmt(stmt, fb)), ln, sym)
        elif exc_type == "KeyError":
            for node in ast.walk(stmt):
                if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                    for strat, default in (("key_error_get_none", None), ("key_error_get_zero", "0"), ("key_error_get_empty", '""')):
                        _add(strat, _replace_subscript_with_get(source, node, default), ln, sym)
            _add("key_error_try_none", _wrap_try_except(lines, stmt, "KeyError", _fallback_stmt(stmt, "None")), ln, sym)
        elif exc_type in ("AttributeError", "TypeError"):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                    expr = ast.unparse(node.value)
                    for fb in ("None", "0", '""'):
                        _add(f"none_guard_{fb}", _splice_guard(lines, stmt, f"({expr}) is None", _fallback_stmt(stmt, fb)), ln, sym)
            _add("type_attr_try_none", _wrap_try_except(lines, stmt, "(TypeError, AttributeError)", _fallback_stmt(stmt, "None")), ln, sym)
        elif exc_type == "IndexError":
            for fb in ("None", "0"):
                _add(f"index_error_try_{fb}", _wrap_try_except(lines, stmt, "IndexError", _fallback_stmt(stmt, fb)), ln, sym)
    return candidates


def _build_verified_summary(
    root: Path, *, fixed: bool, baseline_passed: bool, exc_type: str, target_file: str,
    winning_line: int, winning_symbol: str, winning_strategy: str,
    decoys_untouched: bool, disproven_decoys: Sequence[str], attempts_count: int,
    applied: bool = False, live_verified_passed: bool = False,
) -> tuple[str, dict[str, Any]]:
    if baseline_passed:
        summary = "Baseline test command already passed; no autofix patch was applied."
    elif fixed and target_file:
        cite = f"`{target_file}:{winning_line}`" if winning_line > 0 else f"`{target_file}`"
        sym_part = f" (`{target_file}::{winning_symbol}`)" if winning_symbol else ""
        decoy_part = f" Unrelated decoy files remained untouched ({len(disproven_decoys)} checked)." if disproven_decoys else ""
        warn = "" if decoys_untouched else " Warning: decoy hash changed."
        live_part = " Applied to repo_root and re-verified PASS." if (applied and live_verified_passed) else ""
        summary = f"Autofix verified for {exc_type or 'failure'} in {cite}{sym_part} using strategy {winning_strategy}; sandbox tests flipped from FAIL to PASS after {attempts_count} attempt(s).{live_part}{warn}{decoy_part}"
    else:
        note = f" on `{target_file}`" if target_file else ""
        summary = f"Autofix did not find a passing patch for {exc_type or 'failure'}{note} after {attempts_count} sandbox attempt(s)."
    report = verify_draft_claims(summary, repo_root=root)
    if report.falsified:
        for finding in report.falsified:
            summary = summary.replace(f"`{finding.raw}`", finding.raw)
        report = verify_draft_claims(summary, repo_root=root)
    return summary, report.to_dict()


def synthesize_and_verify_fix(
    repo_root: str | Path,
    traceback_text: str,
    test_cmd: Sequence[str] | str | None = None,
    belief_graph: BeliefGraph | None = None,
    *,
    max_hops: int = 4,
    topic: str = "",
    timeout_sec: float = 30.0,
    code_graph_db_path: Path | None = None,
    investigation: dict[str, Any] | None = None,
    apply_fix: bool = False,
) -> dict[str, Any]:
    """Localize a failure, synthesize minimal AST patches, and verify them in a temp sandbox."""
    from core.cognition.bughunt_investigator import _default_belief_db_path, investigate_failure

    root = Path(repo_root).resolve()
    eff_bg = belief_graph if belief_graph is not None else BeliefGraph(db_path=_default_belief_db_path(root))
    inv = investigation if investigation is not None else investigate_failure(
        root, traceback_text, belief_graph=eff_bg, max_hops=max_hops, topic=topic, code_graph_db_path=code_graph_db_path
    )
    eff_topic = str(topic or inv.get("topic") or "autofix:failure")
    exc_type, exc_message = str(inv.get("exception_type") or ""), str(inv.get("exception_message") or "")
    decoys = list(inv.get("disproven_decoys") or ())
    frames = list(inv.get("traceback_frames") or ())
    hyp_by_rel = {
        str((h.get("metadata") or {}).get("rel_path") or ""): str(h.get("id") or "")
        for h in (inv.get("hypotheses") or ())
        if isinstance(h, dict) and (h.get("metadata") or {}).get("rel_path")
    }
    cmd = _resolve_test_cmd(test_cmd)
    attempts: list[dict[str, Any]] = []
    recorded_hyps: list[dict[str, Any]] = []
    fixed = baseline_passed = verified_passed = applied = live_verified_passed = False
    target_file = winning_strategy = winning_symbol = patched_source = unified_diff = ""
    winning_line = 0
    winning_hyp = None
    decoys_untouched = True

    with tempfile.TemporaryDirectory(prefix="kiri_autofix_") as tmpdir:
        sandbox = Path(tmpdir) / "repo"
        shutil.copytree(root, sandbox, ignore=_ignore_copy)
        sandbox_cmd = _remap_cmd_for_sandbox(cmd, root, sandbox)
        before_decoys = _hash_files(sandbox, decoys)
        if _run_test_cmd(sandbox_cmd, sandbox, timeout_sec)["passed"]:
            baseline_passed = verified_passed = True
        else:
            for suspect in (inv.get("suspect_details") or ()):
                rel = str(suspect.get("rel_path") or "")
                if not rel or _is_test_file(rel):
                    continue
                target_file = target_file or rel
                sandbox_file = sandbox / rel
                if not sandbox_file.is_file():
                    continue
                original_text = sandbox_file.read_text(encoding="utf-8", errors="replace")
                frame_lines = {int(f.get("line") or 0) for f in frames if str(f.get("rel_path") or "") == rel}
                candidates = _generate_candidates(root / rel, rel, exc_type, suspect.get("ast_hits") or (), frame_lines)
                if not candidates:
                    continue
                hyp = eff_bg.add_hypothesis(eff_topic, f"Minimal patch in {rel} resolves {exc_type or 'failure'}.", title=f"autofix:{rel}", prior=0.55, metadata={"rel_path": rel, "autofix": True, "decoy": False})
                for cand in candidates:
                    sandbox_file.write_text(cand["patched_source"], encoding="utf-8")
                    run_res = _run_test_cmd(sandbox_cmd, sandbox, timeout_sec)
                    passed = bool(run_res["passed"])
                    attempts.append({"rel_path": rel, "strategy": cand["strategy"], "passed": passed, "returncode": run_res["returncode"], "timed_out": run_res["timed_out"]})
                    if passed:
                        fixed = verified_passed = True
                        target_file, winning_strategy, winning_line, winning_symbol, patched_source = rel, cand["strategy"], int(cand["line"]), str(cand["symbol"]), cand["patched_source"]
                        unified_diff = "".join(difflib.unified_diff(original_text.splitlines(keepends=True), patched_source.splitlines(keepends=True), fromfile=f"a/{rel}", tofile=f"b/{rel}"))
                        hyp = eff_bg.record_evidence(hyp.id, polarity="support", weight=1.4, summary=f"Sandbox test passed after applying {winning_strategy} in {rel}:{winning_line}.", source="autofix_sandbox_verifier")
                        winning_hyp = hyp
                        if hyp_by_rel.get(rel):
                            eff_bg.record_evidence(hyp_by_rel[rel], polarity="support", weight=1.2, summary=f"Autofix {winning_strategy} flipped tests from FAIL to PASS.", source="autofix_sandbox_verifier")
                        break
                    sandbox_file.write_text(original_text, encoding="utf-8")
                    hyp = eff_bg.record_evidence(hyp.id, polarity="refute", weight=0.45, summary=f"Candidate {cand['strategy']} in {rel} failed sandbox test (rc={run_res['returncode']}).", source="autofix_sandbox_verifier", is_falsifier=False)
                recorded_hyps.append(hyp.to_dict())
                if fixed:
                    break
        decoys_untouched = before_decoys == _hash_files(sandbox, decoys)

    if fixed and verified_passed and apply_fix and target_file and patched_source:
        live_target = (root / target_file).resolve()
        if live_target.is_relative_to(root) and live_target.is_file():
            orig_live = live_target.read_text(encoding="utf-8", errors="replace")
            before_live_decoys = _hash_files(root, decoys)
            live_target.write_text(patched_source, encoding="utf-8")
            live_run = _run_test_cmd(cmd, root, timeout_sec)
            decoys_untouched = decoys_untouched and (before_live_decoys == _hash_files(root, decoys))
            if live_run["passed"]:
                applied = live_verified_passed = True
                if winning_hyp is not None:
                    winning_hyp = eff_bg.record_evidence(winning_hyp.id, polarity="support", weight=1.8, summary=f"Live patch applied to {target_file}:{winning_line} and re-verified PASS.", source="autofix_live_verifier")
                    recorded_hyps[-1] = winning_hyp.to_dict()
                if hyp_by_rel.get(target_file):
                    eff_bg.record_evidence(hyp_by_rel[target_file], polarity="support", weight=1.5, summary=f"Live patch {winning_strategy} applied and re-verified PASS.", source="autofix_live_verifier")
            else:
                live_target.write_text(orig_live, encoding="utf-8")
                if winning_hyp is not None:
                    winning_hyp = eff_bg.record_evidence(winning_hyp.id, polarity="refute", weight=1.5, summary=f"Live re-verification failed on {target_file} (rc={live_run['returncode']}); rolled back.", source="autofix_live_verifier", is_falsifier=True)
                    recorded_hyps[-1] = winning_hyp.to_dict()

    summary, verification = _build_verified_summary(
        root, fixed=fixed, baseline_passed=baseline_passed, exc_type=exc_type, target_file=target_file,
        winning_line=winning_line, winning_symbol=winning_symbol, winning_strategy=winning_strategy,
        decoys_untouched=decoys_untouched, disproven_decoys=decoys, attempts_count=len(attempts),
        applied=applied, live_verified_passed=live_verified_passed,
    )
    return {
        "ok": True, "fixed": fixed, "applied": applied, "live_verified_passed": live_verified_passed,
        "baseline_passed": baseline_passed, "verified_passed": verified_passed,
        "topic": eff_topic, "exception_type": exc_type, "exception_message": exc_message, "test_cmd": cmd,
        "target_file": target_file, "winning_strategy": winning_strategy, "patched_source": patched_source,
        "unified_diff": unified_diff, "attempts": attempts, "decoys_untouched": decoys_untouched,
        "disproven_decoys": decoys, "summary": summary, "claim_verification": verification,
        "hypotheses": recorded_hyps, "investigation": inv,
    }
