TOOL_SPEC = {'name': 'forged_api_kwarg_audit', 'slug': 'api_kwarg_audit', 'description': 'Audit Python attribute call sites against a static class/method signature index (and optional live inspect.signature) to catch keyword/positional drift like "got an unexpected keyword argument \'limit\'" before runtime.', 'parameters': {'type': 'object', 'properties': {'paths': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Files or directories to scan.'}, 'sources': {'type': 'object', 'additionalProperties': {'type': 'string'}, 'description': 'Inline {filename: source} pairs for patch previews or self-tests.', 'properties': {}, 'required': []}, 'live': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Dotted callables to introspect live via importlib/inspect, e.g. core.engines.ExperienceEngine.get_graph_snapshot.'}}, 'additionalProperties': False, 'required': ['live', 'paths', 'sources']}, 'tier': 'READ_ONLY'}

"""API kwarg-drift auditor: static call-site vs signature index, plus optional live introspection."""
import ast
import importlib
import inspect
import tempfile
from pathlib import Path


def _fn_sig(node):
    a = node.args
    params = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
    params = [p for p in params if p not in ("self", "cls")]
    return {"params": params, "has_var_kw": a.kwarg is not None, "has_var_pos": a.vararg is not None}


def _index_files(files):
    by_cm, by_m = {}, {}
    for f in files:
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sig = _fn_sig(node)
                by_cm[(None, node.name)] = sig
                by_m.setdefault(node.name, []).append((None, sig))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        sig = _fn_sig(item)
                        by_cm[(node.name, item.name)] = sig
                        by_m.setdefault(item.name, []).append((node.name, sig))
    return by_cm, by_m


def _base_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _base_name(node.func)
    return None


def _violation(sig, kw_names, pos_count, has_star):
    bad = [k for k in kw_names if k not in sig["params"] and not sig["has_var_kw"]]
    pos_over = None
    if not has_star and not sig["has_var_pos"] and pos_count > len(sig["params"]):
        pos_over = pos_count - len(sig["params"])
    if bad or pos_over:
        return {"bad_kwargs": bad, "positional_overflow": pos_over}
    return None


def _live_sig(dotted):
    parts = dotted.split(".")
    for i in range(len(parts) - 1, 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except Exception:
            continue
        ok = True
        for attr in parts[i:]:
            try:
                obj = getattr(obj, attr)
            except AttributeError:
                ok = False
                break
        if not ok:
            continue
        try:
            sig = inspect.signature(obj)
        except (TypeError, ValueError) as e:
            return {"dotted": dotted, "error": "no introspectable signature: %s" % e}
        params = [p for p in sig.parameters if p not in ("self", "cls")]
        return {
            "dotted": dotted,
            "signature": str(sig),
            "params": params,
            "has_var_kw": any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()),
        }
    return {"dotted": dotted, "error": "could not import/resolve"}


def run(args, ctx):
    args = args or {}
    paths = args.get("paths") or []
    sources = args.get("sources") or {}
    live = args.get("live") or []
    tmpdir = None
    files = []
    try:
        for p in paths:
            pp = Path(p)
            if pp.is_dir():
                files.extend(sorted(pp.rglob("*.py")))
            elif pp.suffix == ".py" and pp.exists():
                files.append(pp)
        if sources:
            tmpdir = tempfile.TemporaryDirectory()
            for name, code in sources.items():
                fp = Path(tmpdir.name) / Path(name).name
                fp.write_text(code, encoding="utf-8")
                files.append(fp)
        by_cm, by_m = _index_files(files)
        mismatches = []
        checked = 0
        unresolved = 0
        for f in files:
            try:
                tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                method = node.func.attr
                base = _base_name(node.func.value)
                kw_names = [k.arg for k in node.keywords if k.arg is not None]
                pos_count = len([a for a in node.args if not isinstance(a, ast.Starred)])
                has_star = any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)
                if base is not None and (base, method) in by_cm:
                    cands, confidence = [by_cm[(base, method)]], "exact"
                else:
                    opts = by_m.get(method, [])
                    if len(opts) == 1:
                        cands, confidence = [opts[0][1]], "inferred"
                    elif len(opts) > 1:
                        cands, confidence = [s for _, s in opts], "ambiguous"
                    else:
                        cands, confidence = [], None
                if not cands:
                    unresolved += 1
                    continue
                checked += 1
                violations = [_violation(s, kw_names, pos_count, has_star) for s in cands]
                if all(v is not None for v in violations):
                    definite_bad = [k for k in kw_names if all(k not in s["params"] and not s["has_var_kw"] for s in cands)]
                    overflow = next((v["positional_overflow"] for v in violations if v["positional_overflow"]), None)
                    mismatches.append({
                        "path": str(f),
                        "line": node.lineno,
                        "call": "%s.%s" % (base, method) if base else method,
                        "method": method,
                        "confidence": confidence,
                        "bad_kwargs": definite_bad,
                        "positional_overflow": overflow,
                        "accepted_params": cands[0]["params"],
                        "has_var_kw": cands[0]["has_var_kw"],
                    })
        live_results = [_live_sig(d) for d in live] if live else []
        return {
            "ok": True,
            "files_scanned": len(files),
            "definitions_indexed": len(by_cm),
            "calls_checked": checked,
            "calls_unresolved": unresolved,
            "mismatches": mismatches,
            "live": live_results,
            "limitations": [
                "Static matching is by class name or unique method name across scanned files; dynamic dispatch, re-exports and partial application are not resolved.",
                "Calls containing *args/**kwargs spreads validate only explicitly named kwargs and skip positional counting.",
            ],
        }
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()
