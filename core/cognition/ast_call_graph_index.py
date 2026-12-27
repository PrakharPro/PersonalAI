from __future__ import annotations

import ast
from collections import defaultdict, deque
from collections.abc import Sequence
from pathlib import Path
import re
from typing import Any, Final

from core.tools.code_intel_tools import _extract_python_symbols

_PY_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"```(?:python|py)\s*\n([\s\S]*?)```", re.I)
_IGNORED_DIRS: Final[frozenset[str]] = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".rsi_worktrees", ".subagent_worktrees",
})


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return ".".join(reversed([*parts, cur.id])) if isinstance(cur, ast.Name) else ""


def _collect_imports(tree: ast.AST) -> dict[str, str]:
    imports: dict[str, str] = {}
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                key = alias.asname or alias.name.split(".", 1)[0]
                imports[key] = alias.name if alias.asname else alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom):
            prefix = f"{'.' * node.level}{node.module or ''}" if node.level else (node.module or "")
            for alias in node.names:
                if alias.name != "*":
                    imports[alias.asname or alias.name] = f"{prefix}.{alias.name}" if prefix else alias.name
    return imports


def _is_env_file(path: Path) -> bool:
    name = path.name.lower()
    return name == ".env" or name.startswith(".env.")


def extract_ast_call_edges(
    source_text: str = "", *, file_path: Path | None = None, rel_path: str = "", max_edges: int = 40
) -> dict[str, Any]:
    """Extract call-graph edges, symbols, and imports from Python source or a file on disk using stdlib AST."""
    defined_symbols: set[str] = set()
    eff_rel = rel_path.replace("\\", "/") if rel_path else ""
    code = ""
    if file_path is not None:
        fpath = Path(file_path)
        if _is_env_file(fpath):
            return {"edges": [], "defined_symbols": [], "imports": {}, "syntax_error": f"Blocked access to env file: {fpath.name}"}
        if fpath.is_file():
            eff_rel = eff_rel or fpath.name
            try:
                code = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return {"edges": [], "defined_symbols": [], "imports": {}, "syntax_error": f"OSError: {exc}"}
            for sym in _extract_python_symbols(fpath, eff_rel):
                for key in ("name", "qualname"):
                    if val := str(sym.get(key) or "").strip():
                        defined_symbols.add(val)
    elif source_text:
        fenced = _PY_FENCE_RE.findall(source_text)
        code = "\n\n".join(m.strip() for m in fenced if m.strip()) if fenced else str(source_text).strip()
    if not code:
        return {"edges": [], "defined_symbols": sorted(defined_symbols), "imports": {}, "syntax_error": ""}
    try:
        tree = ast.parse(code, filename=eff_rel or "<snippet>")
    except SyntaxError as exc:
        return {"edges": [], "defined_symbols": sorted(defined_symbols), "imports": {}, "syntax_error": f"{exc.msg} (line {exc.lineno})"}

    imports = _collect_imports(tree)
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    cap = max(1, int(max_edges))

    def _collect(stmts: list[ast.stmt], caller: str, cls_name: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Call) or not (raw := _dotted_name(node.func)):
                    continue
                if cls_name and raw.startswith(("self.", "cls.")):
                    raw = f"{cls_name}.{raw.split('.', 1)[1]}"
                ln = int(getattr(node, "lineno", 1) or 1)
                if (caller, raw, ln) in seen:
                    continue
                seen.add((caller, raw, ln))
                grounded = bool(
                    defined_symbols
                    and (caller in defined_symbols or raw in defined_symbols or raw.rsplit(".", 1)[-1] in defined_symbols)
                )
                edges.append({"caller": caller, "callee": raw, "source_file": eff_rel, "line_no": ln, "grounded": grounded})
                if len(edges) >= cap:
                    return

    def _walk(stmts: list[ast.stmt], owner: str = "", cls_name: str = "") -> None:
        for node in stmts:
            if len(edges) >= cap:
                return
            if isinstance(node, ast.ClassDef):
                cname = f"{cls_name}.{node.name}" if cls_name else node.name
                defined_symbols.add(cname)
                _walk(node.body, cname, cname)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{owner}.{node.name}" if owner else node.name
                defined_symbols.update((qname, node.name))
                _collect(node.body, qname, cls_name)
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _walk([sub], qname, cls_name)
        if not owner and len(edges) < cap:
            _collect(stmts, "<module>", "")

    _walk(tree.body)
    return {"edges": edges, "defined_symbols": sorted(defined_symbols), "imports": imports, "syntax_error": ""}


def _matches_symbol(candidate: str, query: str, *, include_suffix_match: bool) -> bool:
    if not candidate or not query:
        return False
    if candidate == query:
        return True
    return include_suffix_match and candidate.endswith(f".{query}")


class ASTCallGraphIndex:
    """In-memory structural AST call-graph index for caller/callee and bounded path queries."""

    def __init__(self) -> None:
        self._edges: list[dict[str, Any]] = []
        self._by_caller: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._by_callee: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._defined_symbols: dict[str, set[str]] = defaultdict(set)
        self._syntax_errors: dict[str, str] = {}
        self._indexed_files: set[str] = set()

    def _ingest(self, rel_key: str, result: dict[str, Any]) -> dict[str, Any]:
        self._indexed_files.add(rel_key)
        if result["syntax_error"]:
            self._syntax_errors[rel_key] = result["syntax_error"]
        else:
            self._syntax_errors.pop(rel_key, None)
        if result["defined_symbols"]:
            self._defined_symbols[rel_key].update(result["defined_symbols"])
        for edge in result["edges"]:
            self._edges.append(edge)
            self._by_caller[edge["caller"]].append(edge)
            self._by_callee[edge["callee"]].append(edge)
        return result

    def index_file(self, file_path: Path | str, *, rel_path: str = "", max_edges: int = 200) -> dict[str, Any]:
        fpath = Path(file_path)
        eff_rel = (rel_path or fpath.name).replace("\\", "/")
        result = extract_ast_call_edges(file_path=fpath, rel_path=eff_rel, max_edges=max_edges)
        return self._ingest(eff_rel, result)

    def index_source(self, source_text: str, *, rel_path: str = "<snippet>", max_edges: int = 200) -> dict[str, Any]:
        eff_rel = rel_path.replace("\\", "/")
        result = extract_ast_call_edges(source_text=source_text, rel_path=eff_rel, max_edges=max_edges)
        return self._ingest(eff_rel, result)

    def index_directory(
        self,
        root_dir: Path | str,
        *,
        max_files: int = 200,
        max_edges_per_file: int = 200,
    ) -> dict[str, Any]:
        root = Path(root_dir).resolve()
        if not root.is_dir():
            return self.summary()
        candidates: list[tuple[str, Path]] = []
        for path in root.rglob("*.py"):
            if not path.is_file():
                continue
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                continue
            if any(part in _IGNORED_DIRS for part in rel_parts):
                continue
            candidates.append(("/".join(rel_parts), path))
        candidates.sort(key=lambda item: item[0])
        for rel, path in candidates[: max(1, int(max_files))]:
            self.index_file(path, rel_path=rel, max_edges=max_edges_per_file)
        return self.summary()

    def callees_of(self, symbol: str, *, include_suffix_match: bool = True) -> list[dict[str, Any]]:
        query = str(symbol or "").strip()
        if not query:
            return []
        if not include_suffix_match:
            return list(self._by_caller.get(query, ()))
        return [
            edge
            for caller, items in self._by_caller.items()
            if _matches_symbol(caller, query, include_suffix_match=True)
            for edge in items
        ]

    def callers_of(self, symbol: str, *, include_suffix_match: bool = True) -> list[dict[str, Any]]:
        query = str(symbol or "").strip()
        if not query:
            return []
        if not include_suffix_match:
            return list(self._by_callee.get(query, ()))
        return [
            edge
            for callee, items in self._by_callee.items()
            if _matches_symbol(callee, query, include_suffix_match=True)
            for edge in items
        ]

    def bfs_call_paths(
        self,
        source: str,
        target: str,
        *,
        max_depth: int = 4,
        max_paths: int = 10,
    ) -> list[list[str]]:
        src_q = str(source or "").strip()
        tgt_q = str(target or "").strip()
        if not src_q or not tgt_q or max_depth < 1 or max_paths < 1:
            return []
        starts = sorted(k for k in self._by_caller if _matches_symbol(k, src_q, include_suffix_match=True))
        queue: deque[list[str]] = deque([s] for s in starts)
        paths: list[list[str]] = []
        while queue and len(paths) < max_paths:
            path = queue.popleft()
            if len(path) - 1 >= max_depth:
                continue
            current = path[-1]
            for edge in self._by_caller.get(current, ()):
                nxt = edge["callee"]
                if nxt in path:
                    continue
                next_path = [*path, nxt]
                if _matches_symbol(nxt, tgt_q, include_suffix_match=True):
                    paths.append(next_path)
                    if len(paths) >= max_paths:
                        break
                elif len(next_path) - 1 < max_depth:
                    queue.append(next_path)
        return paths

    def neighborhood(self, symbol: str, *, depth: int = 1) -> dict[str, Any]:
        query = str(symbol or "").strip()
        eff_depth = max(0, int(depth))
        callers: set[str] = set()
        callees: set[str] = set()
        files: set[str] = set()
        collected: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str, int]] = set()

        def _add_edge(edge: dict[str, Any]) -> None:
            key = (edge["caller"], edge["callee"], edge["source_file"], edge["line_no"])
            if key not in seen_edges:
                seen_edges.add(key)
                collected.append(edge)
                if edge["source_file"]:
                    files.add(edge["source_file"])

        if query and eff_depth >= 1:
            up_q: deque[tuple[str, int]] = deque([(query, 0)])
            up_seen: set[str] = {query}
            while up_q:
                node, dist = up_q.popleft()
                if dist >= eff_depth:
                    continue
                for edge in self.callers_of(node, include_suffix_match=True):
                    _add_edge(edge)
                    c = edge["caller"]
                    callers.add(c)
                    if c not in up_seen:
                        up_seen.add(c)
                        up_q.append((c, dist + 1))

            down_q: deque[tuple[str, int]] = deque([(query, 0)])
            down_seen: set[str] = {query}
            while down_q:
                node, dist = down_q.popleft()
                if dist >= eff_depth:
                    continue
                for edge in self.callees_of(node, include_suffix_match=True):
                    _add_edge(edge)
                    e = edge["callee"]
                    callees.add(e)
                    if e not in down_seen:
                        down_seen.add(e)
                        down_q.append((e, dist + 1))

        paths: list[list[str]] = []
        if query and eff_depth >= 2 and callers and callees:
            for src in sorted(callers)[:3]:
                for tgt in sorted(callees)[:3]:
                    if src != tgt:
                        paths.extend(self.bfs_call_paths(src, tgt, max_depth=eff_depth, max_paths=2))
        return {
            "symbol": query, "depth": eff_depth, "callers": sorted(callers),
            "callees": sorted(callees), "edges": collected, "files": sorted(files), "paths": paths[:10],
        }

    def summary(self) -> dict[str, Any]:
        return {
            "indexed_files": len(self._indexed_files),
            "total_edges": len(self._edges),
            "grounded_edges": sum(1 for e in self._edges if e["grounded"]),
            "unique_callers": len(self._by_caller),
            "unique_callees": len(self._by_callee),
            "syntax_errors": dict(self._syntax_errors),
        }


def build_ast_call_graph_index(
    paths: Sequence[Path | str],
    *,
    workspace_root: Path | None = None,
    max_edges_per_file: int = 200,
) -> ASTCallGraphIndex:
    """Build an ASTCallGraphIndex from one or more Python file or directory paths."""
    idx = ASTCallGraphIndex()
    root = Path(workspace_root).resolve() if workspace_root is not None else None
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute() and root is not None:
            path = (root / path).resolve(strict=False)
        if path.is_dir():
            idx.index_directory(path, max_edges_per_file=max_edges_per_file)
        elif path.is_file():
            rel = path.name
            if root is not None:
                try:
                    rel = path.resolve().relative_to(root).as_posix()
                except ValueError:
                    rel = path.as_posix()
            idx.index_file(path, rel_path=rel, max_edges=max_edges_per_file)
    return idx
