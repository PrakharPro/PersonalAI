from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import copy
import io
import keyword
import operator
import re
import threading
import tokenize
from typing import Any, Callable, Final

_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}\b", re.IGNORECASE),
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?i)\b(api[_-]?key|secret|token|password|passwd|private[_-]?key)\b(\s*[:=]\s*)(['"])([^'"]{6,})\3"""
)
_REDACTED: Final[str] = "[REDACTED_SECRET]"
_FORBIDDEN_IMPORTS: Final[frozenset[str]] = frozenset({
    "builtins", "ctypes", "http", "importlib", "io", "multiprocessing", "os", "pathlib",
    "pickle", "shutil", "socket", "subprocess", "sys", "tempfile", "threading", "urllib",
})
_FORBIDDEN_ATTRS: Final[frozenset[str]] = frozenset({
    "__bases__", "__builtins__", "__class__", "__code__", "__globals__", "__import__", "__mro__", "__subclasses__",
})
_FORBIDDEN_CALLS: Final[frozenset[str]] = frozenset({
    "__import__", "breakpoint", "compile", "delattr", "eval", "exec", "getattr",
    "globals", "input", "locals", "open", "setattr", "vars",
})
_SAFE_BUILTINS: Final[dict[str, Any]] = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict, "enumerate": enumerate,
    "filter": filter, "float": float, "frozenset": frozenset, "int": int, "isinstance": isinstance,
    "len": len, "list": list, "map": map, "max": max, "min": min, "pow": pow, "range": range,
    "reversed": reversed, "round": round, "set": set, "slice": slice, "sorted": sorted, "str": str,
    "sum": sum, "tuple": tuple, "zip": zip, "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError, "ZeroDivisionError": ZeroDivisionError,
}
_BIN_OPS: Final[dict[type[ast.operator], Callable[[Any, Any], Any]]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_SKIP_TOKENS: Final[frozenset[int]] = frozenset({
    tokenize.ENCODING, tokenize.ENDMARKER, tokenize.NL, tokenize.NEWLINE,
    tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT,
})
_SHORT_NAMES: Final[tuple[str, ...]] = tuple("abcdefghijkmnpqrstuvwxyz")


def _redact_secrets(text: str) -> tuple[str, int]:
    cleaned, count = str(text or ""), 0
    for pat in _SECRET_PATTERNS:
        cleaned, n = pat.subn(_REDACTED, cleaned)
        count += n
    cleaned, n_kv = _KV_SECRET_RE.subn(rf"\1\2\3{_REDACTED}\3", cleaned)
    return cleaned, count + n_kv


def _count_lexical_tokens(code: str) -> int:
    try:
        return sum(1 for t in tokenize.generate_tokens(io.StringIO(code).readline) if t.type not in _SKIP_TOKENS)
    except (tokenize.TokenError, IndentationError):
        return max(1, len(code) // 4)


def _validate_safe_ast(tree: ast.AST) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_IMPORTS:
                    issues.append(f"forbidden import: {root}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if root in _FORBIDDEN_IMPORTS:
                issues.append(f"forbidden import: {root}")
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            issues.append(f"forbidden attribute: {node.attr}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
            issues.append(f"forbidden call: {node.func.id}")
    return issues


def _strip_docstrings(node: ast.AST) -> None:
    if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body = node.body[1:] or [ast.Pass()]
    for child in ast.iter_child_nodes(node):
        _strip_docstrings(child)


def _fold_expr(node: ast.expr) -> ast.expr:
    for field, val in ast.iter_fields(node):
        if isinstance(val, ast.expr):
            setattr(node, field, _fold_expr(val))
        elif isinstance(val, list):
            setattr(node, field, [_fold_expr(v) if isinstance(v, ast.expr) else v for v in val])
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant):
        v = node.operand.value
        if isinstance(node.op, ast.Not):
            return ast.copy_location(ast.Constant(not bool(v)), node)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if isinstance(node.op, ast.USub):
                return ast.copy_location(ast.Constant(-v), node)
            if isinstance(node.op, ast.UAdd):
                return ast.copy_location(ast.Constant(+v), node)
            if isinstance(node.op, ast.Invert) and isinstance(v, int):
                return ast.copy_location(ast.Constant(~v), node)
    elif isinstance(node, ast.BinOp) and isinstance(node.left, ast.Constant) and isinstance(node.right, ast.Constant):
        lv, rv = node.left.value, node.right.value
        op_fn = _BIN_OPS.get(type(node.op))
        if op_fn is not None and not isinstance(lv, bool) and not isinstance(rv, bool):
            if isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and rv == 0:
                    return node
                if isinstance(node.op, ast.Pow) and abs(rv) > 1000:
                    return node
                try:
                    res = op_fn(lv, rv)
                    if isinstance(res, (int, float)):
                        return ast.copy_location(ast.Constant(res), node)
                except Exception:
                    return node
            elif isinstance(lv, str) and isinstance(rv, str) and isinstance(node.op, ast.Add) and len(lv) + len(rv) <= 1000:
                return ast.copy_location(ast.Constant(lv + rv), node)
    elif isinstance(node, ast.BoolOp) and all(isinstance(v, ast.Constant) for v in node.values):
        vals = [v.value for v in node.values if isinstance(v, ast.Constant)]
        if isinstance(node.op, ast.And):
            res = next((v for v in vals if not v), vals[-1])
            return ast.copy_location(ast.Constant(res), node)
        if isinstance(node.op, ast.Or):
            res = next((v for v in vals if v), vals[-1])
            return ast.copy_location(ast.Constant(res), node)
    return node


def _fold_stmts(stmts: list[ast.stmt], *, allow_empty: bool = False) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    for stmt in stmts:
        for field, val in ast.iter_fields(stmt):
            if isinstance(val, ast.expr):
                setattr(stmt, field, _fold_expr(val))
        if isinstance(stmt, ast.If):
            stmt.body = _fold_stmts(stmt.body)
            if stmt.orelse:
                stmt.orelse = _fold_stmts(stmt.orelse, allow_empty=True)
            if isinstance(stmt.test, ast.Constant):
                items = stmt.body if bool(stmt.test.value) else stmt.orelse
            else:
                items = [stmt]
        else:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.For, ast.While)):
                stmt.body = _fold_stmts(stmt.body)
                if hasattr(stmt, "orelse") and getattr(stmt, "orelse"):
                    stmt.orelse = _fold_stmts(stmt.orelse, allow_empty=True)  # type: ignore[attr-defined]
            items = [stmt]
        for item in items:
            out.append(item)
            if isinstance(item, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                return out
    return out if (out or allow_empty) else [ast.Pass()]


def _compact_local_vars(tree: ast.Module, protected_params: set[str]) -> ast.Module:
    top_names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        if any(
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Global, ast.Nonlocal, ast.Lambda))
            for n in ast.walk(fn) if n is not fn
        ):
            continue
        candidates: list[str] = []
        seen: set[str] = set()
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            if arg.arg not in protected_params and arg.arg not in seen:
                candidates.append(arg.arg)
                seen.add(arg.arg)
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in seen:
                candidates.append(n.id)
                seen.add(n.id)
        reserved = set(_SAFE_BUILTINS) | top_names | protected_params | {
            n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id not in seen
        }
        mapping: dict[str, str] = {}
        gen_idx = 0
        for name in candidates:
            if len(name) <= 1 or name in reserved:
                continue
            while True:
                cand = _SHORT_NAMES[gen_idx] if gen_idx < len(_SHORT_NAMES) else f"v{gen_idx - len(_SHORT_NAMES)}"
                gen_idx += 1
                if cand not in reserved and cand not in mapping.values() and not keyword.iskeyword(cand):
                    break
            mapping[name] = cand
        if mapping:
            for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
                if arg.arg in mapping:
                    arg.arg = mapping[arg.arg]
            for n in ast.walk(fn):
                if isinstance(n, ast.Name) and n.id in mapping:
                    n.id = mapping[n.id]
    return tree


def _auto_probe_cases(fn_node: ast.FunctionDef) -> list[dict[str, Any]]:
    if not fn_node.args.args:
        return [{"args": ()}]
    probes = {"int": (1, 4, -3), "float": (1.5, 4.0, -2.5), "str": ("alpha", "beta_123", ""), "list": ([1, 2, 3], [10, -2, 5], []), "bool": (True, False, True)}
    per_arg = [probes.get(a.annotation.id if isinstance(a.annotation, ast.Name) else "", (2, 7, 15)) for a in fn_node.args.args]
    return [{"args": tuple(col[i] for col in per_arg)} for i in range(3)]


def _compile_and_load(code: str, entry_func: str) -> Callable[..., Any]:
    ns: dict[str, Any] = {"__builtins__": _SAFE_BUILTINS}
    exec(compile(code, "<synthesis>", "exec"), ns, ns)
    fn = ns.get(entry_func)
    if not callable(fn):
        raise ValueError(f"entry_func '{entry_func}' is not callable")
    return fn


def _run_cases(fn: Callable[..., Any], cases: Sequence[Mapping[str, Any]], timeout_s: float) -> list[tuple[bool, Any]]:
    results: list[tuple[bool, Any]] = []
    for case in cases:
        box: dict[str, Any] = {}
        args, kwargs = case.get("args") or (), case.get("kwargs") or {}
        def _exec_one() -> None:
            try:
                box["ok"], box["val"] = True, fn(*args, **kwargs)
            except Exception as exc:
                box["ok"], box["val"] = False, exc
        t = threading.Thread(target=_exec_one, daemon=True)
        t.start()
        t.join(timeout=max(0.05, float(timeout_s)))
        results.append((False, TimeoutError("execution timed out")) if t.is_alive() else (bool(box.get("ok")), box.get("val")))
    return results


def _fail(error: str, secrets_redacted: int) -> dict[str, Any]:
    safe_err, _ = _redact_secrets(error)
    return {"ok": False, "error": safe_err, "variants": [], "best_variant": None, "verified_count": 0, "tokens_saved": 0, "chars_saved": 0, "reduction_pct": 0.0, "secrets_redacted": secrets_redacted}


def synthesize_and_verify_variants(
    source_code: str,
    *,
    entry_func: str | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    max_variants: int = 3,
    timeout_s: float = 1.0,
    run_lab_bench: bool = True,
    workspace_root: Any = None,
) -> dict[str, Any]:
    """Synthesize AST-optimized Python variants, redact secrets, and verify input-varying equivalence."""
    cleaned_src, secrets_redacted = _redact_secrets(source_code)
    if not cleaned_src.strip():
        return _fail("empty source_code", secrets_redacted)
    try:
        base_tree = ast.parse(cleaned_src)
    except SyntaxError as exc:
        return _fail(f"syntax error: {exc.msg} (line {exc.lineno})", secrets_redacted)
    safety_issues = _validate_safe_ast(base_tree)
    if safety_issues:
        return _fail(f"unsafe AST rejected: {'; '.join(safety_issues[:4])}", secrets_redacted)

    fn_nodes = [n for n in base_tree.body if isinstance(n, ast.FunctionDef)]
    target_fn = next((n for n in fn_nodes if n.name == entry_func), None) if entry_func else (fn_nodes[0] if fn_nodes else None)
    if target_fn is None:
        return _fail(f"entry function not found: {entry_func or '<none>'}", secrets_redacted)
    target_name = target_fn.name
    protected = {str(k) for c in (test_cases or ()) for k in (c.get("kwargs") or {}).keys()}

    t1 = copy.deepcopy(base_tree)
    _strip_docstrings(t1)
    ast.fix_missing_locations(t1)
    c1 = ast.unparse(t1)

    t2 = copy.deepcopy(t1)
    t2.body = _fold_stmts(t2.body)
    ast.fix_missing_locations(t2)
    c2 = ast.unparse(t2)

    t3 = _compact_local_vars(copy.deepcopy(t2), protected)
    ast.fix_missing_locations(t3)
    c3 = ast.unparse(t3)

    candidates: list[tuple[str, str]] = []
    seen_code: set[str] = set()
    for v_name, code in (("doc_and_comment_strip", c1), ("const_fold_and_dce", c2), ("compact_identifiers", c3)):
        safe_code, extra = _redact_secrets(code)
        secrets_redacted += extra
        if safe_code not in seen_code:
            seen_code.add(safe_code)
            candidates.append((v_name, safe_code))
        if len(candidates) >= max(1, int(max_variants)):
            break

    try:
        base_fn = _compile_and_load(cleaned_src, target_name)
    except Exception as exc:
        return _fail(f"baseline load failed: {exc}", secrets_redacted)

    cases: list[Mapping[str, Any]] = list(test_cases) if test_cases else _auto_probe_cases(target_fn)
    base_results = _run_cases(base_fn, cases, timeout_s)
    if not test_cases and not any(ok for ok, _ in base_results) and target_fn.args.args:
        str_cases = [{"args": tuple(f"item_{i}" for _ in target_fn.args.args)} for i in range(3)]
        str_results = _run_cases(base_fn, str_cases, timeout_s)
        if any(ok for ok, _ in str_results):
            cases, base_results = str_cases, str_results

    baseline_tokens, baseline_chars = _count_lexical_tokens(cleaned_src), len(cleaned_src)
    variants: list[dict[str, Any]] = []
    for v_name, v_code in candidates:
        passed, outputs_repr, error = 0, set(), ""
        try:
            v_results = _run_cases(_compile_and_load(v_code, target_name), cases, timeout_s)
            for case, (b_ok, b_val), (v_ok, v_val) in zip(cases, base_results, v_results):
                match = (v_ok and v_val == case["expected"]) if "expected" in case else (
                    (v_val == b_val) if (b_ok and v_ok) else (not b_ok and not v_ok and type(b_val) is type(v_val))
                )
                if match:
                    passed += 1
                    outputs_repr.add(repr(v_val) if v_ok else f"ERR:{type(v_val).__name__}")
        except Exception as exc:
            error, _ = _redact_secrets(str(exc))
        total, distinct = len(cases), len(outputs_repr)
        variants.append({
            "name": v_name, "code": v_code, "tokens": _count_lexical_tokens(v_code), "chars": len(v_code),
            "verified": total > 0 and passed == total, "cases_passed": passed, "cases_total": total,
            "distinct_outputs": distinct, "input_varying": total >= 2 and distinct >= 2, "error": error,
        })

    verified_list = [v for v in variants if v["verified"]]
    best = min(verified_list, key=lambda v: (v["tokens"], v["chars"])) if verified_list else None
    tokens_saved = max(0, baseline_tokens - best["tokens"]) if best else 0
    chars_saved = max(0, baseline_chars - best["chars"]) if best else 0
    result = {
        "ok": True, "entry_func": target_name, "baseline_tokens": baseline_tokens,
        "baseline_chars": baseline_chars, "best_variant": best, "variants": variants,
        "verified_count": len(verified_list), "tokens_saved": tokens_saved, "chars_saved": chars_saved,
        "reduction_pct": round((tokens_saved / baseline_tokens) * 100.0, 2) if (baseline_tokens and best) else 0.0,
        "secrets_redacted": secrets_redacted,
    }
    if run_lab_bench:
        from core.synapses import synthesis_lab_bench_verify_synapse

        lab_report = synthesis_lab_bench_verify_synapse.run_verified_variant(
            result,
            entry_func=target_name,
            baseline_code=cleaned_src,
            test_cases=cases,
            workspace_root=workspace_root,
            timeout_s=timeout_s,
        )
        result["lab_bench_verification"] = lab_report
        result["falsification_results"] = lab_report["falsification_results"]
        result["verified_before_speak"] = bool(lab_report["verified"])
    return result
