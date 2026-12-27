from __future__ import annotations

import ast
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from core.tools.code_graph import CodeGraphIndex, _IGNORED_DIRS, _resolve_import_base, module_name


@dataclass(frozen=True, slots=True)
class SignatureSpec:
    name: str
    posonly: tuple[str, ...]
    args: tuple[str, ...]
    kwonly: tuple[str, ...]
    num_required_pos: int
    required_kwonly: frozenset[str]
    has_vararg: bool
    has_kwarg: bool

    @property
    def all_pos(self) -> tuple[str, ...]:
        return self.posonly + self.args

    @property
    def max_pos(self) -> int | None:
        return None if self.has_vararg else len(self.all_pos)

    @property
    def allowed_kwargs(self) -> frozenset[str]:
        return frozenset(self.args) | frozenset(self.kwonly)

    def key(self) -> tuple[Any, ...]:
        return (
            self.posonly, self.args, self.kwonly, self.num_required_pos,
            tuple(sorted(self.required_kwonly)), self.has_vararg, self.has_kwarg,
        )


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    return {
        d.id if isinstance(d, ast.Name) else d.attr
        for d in node.decorator_list
        if isinstance(d, (ast.Name, ast.Attribute))
    }


def _build_signature(
    name: str,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    strip_first_arg: bool = False,
) -> SignatureSpec:
    fa = node.args
    posonly = [a.arg for a in fa.posonlyargs]
    args = [a.arg for a in fa.args]
    num_required = max(0, len(posonly) + len(args) - len(fa.defaults))
    if strip_first_arg and (posonly or args):
        if posonly:
            posonly = posonly[1:]
        else:
            args = args[1:]
        num_required = max(0, num_required - 1)
    kwonly = tuple(a.arg for a in fa.kwonlyargs)
    required_kwonly = frozenset(a.arg for a, d in zip(fa.kwonlyargs, fa.kw_defaults) if d is None)
    return SignatureSpec(
        name=name, posonly=tuple(posonly), args=tuple(args), kwonly=kwonly,
        num_required_pos=num_required, required_kwonly=required_kwonly,
        has_vararg=fa.vararg is not None, has_kwarg=fa.kwarg is not None,
    )


def _extract_signatures(tree: ast.AST) -> dict[str, SignatureSpec]:
    sigs: dict[str, SignatureSpec] = {}
    if not isinstance(tree, ast.Module):
        return sigs
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sigs[node.name] = _build_signature(node.name, node)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                is_static = "staticmethod" in _decorator_names(item)
                qual = f"{node.name}.{item.name}"
                sigs[qual] = _build_signature(qual, item, strip_first_arg=not is_static)
                if item.name == "__init__":
                    sigs[node.name] = _build_signature(node.name, item, strip_first_arg=True)
    return sigs


def _dotted_call_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _parse_import_bindings(
    tree: ast.AST, rel_path: str, mod: str,
) -> tuple[dict[str, tuple[str, str]], set[str]]:
    bindings: dict[str, tuple[str, str]] = {}
    local_defs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    bindings[a.asname] = (a.name, "")
                else:
                    top = a.name.split(".", 1)[0]
                    bindings[top] = (top, "")
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_base(rel_path, mod, node)
            for a in node.names:
                if a.name != "*":
                    bindings[a.asname or a.name] = (base, a.name)
    if isinstance(tree, ast.Module):
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                local_defs.add(stmt.name)
    return bindings, local_defs


def _imports_target_module(target_mod: str, bindings: dict[str, tuple[str, str]]) -> bool:
    if not target_mod:
        return False
    target_parent, _, target_leaf = target_mod.rpartition(".")
    for t_mod, t_name in bindings.values():
        full = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
        if t_mod == target_mod or full == target_mod:
            return True
        if full and target_mod.startswith(f"{full}."):
            return True
        if target_parent and t_mod == target_parent and t_name == target_leaf:
            return True
    return False


def _resolve_call_symbol(
    call: ast.Call,
    target_mod: str,
    bindings: dict[str, tuple[str, str]],
    local_defs: set[str],
    is_target_file: bool,
    known_symbols: set[str],
) -> str | None:
    raw = _dotted_call_name(call.func)
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) == 1:
        name = parts[0]
        if is_target_file and name in known_symbols:
            return name
        if name in bindings and name not in local_defs:
            t_mod, t_name = bindings[name]
            if t_mod == target_mod and t_name in known_symbols:
                return t_name
        return None
    if is_target_file and raw in known_symbols:
        return raw
    head, tail = parts[0], parts[1:]
    if head in bindings and head not in local_defs:
        t_mod, t_name = bindings[head]
        base = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
        full = f"{base}.{'.'.join(tail)}"
        prefix = f"{target_mod}."
        if target_mod and full.startswith(prefix):
            sym = full[len(prefix) :]
            if sym in known_symbols:
                return sym
    return None


def _check_call_against_sig(
    call: ast.Call, sig: SignatureSpec | None, symbol: str,
) -> tuple[str, str] | None:
    if sig is None:
        return ("removed_symbol", f"Symbol '{symbol}' was removed")
    has_star = any(isinstance(arg, ast.Starred) for arg in call.args)
    pos_count = sum(1 for arg in call.args if not isinstance(arg, ast.Starred))
    has_double_star = any(kw.arg is None for kw in call.keywords)
    kw_set = {kw.arg for kw in call.keywords if kw.arg is not None}

    if sig.max_pos is not None and pos_count > sig.max_pos:
        return ("too_many_positional_args", f"'{symbol}' accepts at most {sig.max_pos} positional arg(s), got {pos_count}")
    if not sig.has_kwarg:
        unexpected = sorted(kw_set - sig.allowed_kwargs)
        if unexpected:
            return ("unexpected_keyword_arg", f"'{symbol}' got unexpected keyword argument(s): {', '.join(unexpected)}")
    duplicates = sorted(kw_set & set(sig.all_pos[: min(pos_count, len(sig.all_pos))]))
    if duplicates:
        return ("duplicate_arg", f"'{symbol}' got multiple values for argument(s): {', '.join(duplicates)}")
    if not has_star and not has_double_star:
        missing_pos = [
            sig.all_pos[i] for i in range(pos_count, sig.num_required_pos)
            if i < len(sig.posonly) or sig.all_pos[i] not in kw_set
        ]
        if missing_pos:
            return ("missing_required_arg", f"'{symbol}' missing required positional argument(s): {', '.join(missing_pos)}")
    if not has_double_star:
        missing_kw = sorted(sig.required_kwonly - kw_set)
        if missing_kw:
            return ("missing_required_kwarg", f"'{symbol}' missing required keyword-only argument(s): {', '.join(missing_kw)}")
    return None


def _discover_candidate_files(root: Path, target_rel: str, *, max_hops: int) -> list[str]:
    candidates: set[str] = {target_rel}
    try:
        idx = CodeGraphIndex(root)
        idx.refresh(include_git=False)
        for item in idx.blast_radius(target_rel, max_hops=max_hops).get("affected_files") or []:
            if rel := str(item.get("rel_path") or "").replace("\\", "/"):
                candidates.add(rel)
    except Exception:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                candidates.add((Path(dirpath) / fname).relative_to(root).as_posix())
    return sorted(candidates)


def _normalize_target(root: Path, target_file: Path | str) -> tuple[Path, str]:
    raw = Path(target_file)
    target_path = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    try:
        return target_path, target_path.relative_to(root).as_posix()
    except ValueError:
        return target_path, str(target_file).replace("\\", "/").lstrip("./")


def simulate_edit_impact(
    repo_root: Path | str,
    target_file: Path | str,
    proposed_source: str,
    *,
    max_hops: int = 1,
) -> dict[str, Any]:
    """Simulate AST signature changes in ``target_file`` and check callers across ``repo_root``."""
    root = Path(repo_root).resolve()
    target_path, target_rel = _normalize_target(root, target_file)
    target_mod = module_name(target_rel)

    try:
        after_tree = ast.parse(proposed_source, filename=target_rel)
    except SyntaxError as exc:
        line = int(exc.lineno or 1)
        return {
            "impacted_files": [target_rel],
            "broken_callsites": [{"file": target_rel, "line": line, "symbol": "<module>", "reason": "syntax_error", "detail": f"{exc.msg} (line {line})"}],
            "risk_score": 1.0,
            "summary": f"SyntaxError in {target_rel}: {exc.msg}",
            "changed_signatures": [],
        }

    before_source = target_path.read_text(encoding="utf-8", errors="replace") if target_path.is_file() else ""
    try:
        before_tree = ast.parse(before_source, filename=target_rel) if before_source else ast.Module(body=[], type_ignores=[])
    except SyntaxError:
        before_tree = ast.Module(body=[], type_ignores=[])

    before_sigs, after_sigs = _extract_signatures(before_tree), _extract_signatures(after_tree)
    changed = (set(before_sigs) - set(after_sigs)) | {
        n for n in (set(before_sigs) & set(after_sigs)) if before_sigs[n].key() != after_sigs[n].key()
    }
    if not changed:
        return {"impacted_files": [], "broken_callsites": [], "risk_score": 0.0, "summary": f"No signature changes detected in {target_rel}.", "changed_signatures": []}

    known_symbols = set(before_sigs) | set(after_sigs)
    impacted_files: set[str] = set()
    broken_callsites: list[dict[str, Any]] = []
    for rel in _discover_candidate_files(root, target_rel, max_hops=max_hops):
        is_target = rel == target_rel
        if is_target:
            tree = after_tree
        else:
            fpath = root / rel
            if not fpath.is_file():
                continue
            try:
                tree = ast.parse(fpath.read_text(encoding="utf-8", errors="replace"), filename=rel)
            except (OSError, SyntaxError):
                continue
        bindings, local_defs = _parse_import_bindings(tree, rel, module_name(rel))
        if not is_target and not _imports_target_module(target_mod, bindings):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            sym = _resolve_call_symbol(node, target_mod, bindings, local_defs, is_target, known_symbols)
            if sym is None or sym not in changed:
                continue
            if not is_target:
                impacted_files.add(rel)
            issue = _check_call_against_sig(node, after_sigs.get(sym), sym)
            if issue is not None:
                reason, detail = issue
                impacted_files.add(rel)
                broken_callsites.append({"file": rel, "line": int(getattr(node, "lineno", 1) or 1), "symbol": sym, "reason": reason, "detail": detail})

    broken_callsites.sort(key=lambda item: (item["file"], item["line"], item["symbol"]))
    risk_score = (
        min(1.0, round(0.45 + 0.12 * len(broken_callsites) + 0.06 * len(impacted_files), 3))
        if broken_callsites
        else min(0.30, round(0.05 * len(changed) + 0.03 * len(impacted_files), 3))
    )
    summary = (
        f"Simulated {len(changed)} signature change(s) in {target_rel}: "
        f"{len(broken_callsites)} broken callsite(s) across {len(impacted_files)} impacted file(s) "
        f"(risk_score={risk_score})."
    )
    return {
        "impacted_files": sorted(impacted_files),
        "broken_callsites": broken_callsites,
        "risk_score": risk_score,
        "summary": summary,
        "changed_signatures": sorted(changed),
    }
