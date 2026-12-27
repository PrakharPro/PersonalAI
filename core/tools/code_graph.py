from __future__ import annotations

import ast
from collections import Counter, deque
from collections.abc import Sequence
import contextlib
import hashlib
from itertools import combinations
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import Any, Final

from core.synapses import code_graph_claim_verifier_sibling, code_intel_ast_call_graph_sibling
from core.tools import code_graph_exec_synth_sibling
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags

_IGNORED_DIRS: Final[frozenset[str]] = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".rsi_worktrees", ".subagent_worktrees",
})
_SCHEMA_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (rel_path TEXT PRIMARY KEY, module TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS defs (rel_path TEXT NOT NULL, module TEXT NOT NULL, name TEXT NOT NULL, qualname TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER NOT NULL, end_line INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS imports (rel_path TEXT NOT NULL, alias TEXT NOT NULL, target_module TEXT NOT NULL, target_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (caller_rel TEXT NOT NULL, caller_qual TEXT NOT NULL, callee_raw TEXT NOT NULL, callee_rel TEXT, callee_qual TEXT, line INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cochange (file_a TEXT NOT NULL, file_b TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (file_a, file_b));
CREATE TABLE IF NOT EXISTS file_churn (rel_path TEXT PRIMARY KEY, commits INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_defs_name ON defs(name); CREATE INDEX IF NOT EXISTS idx_defs_qual ON defs(qualname);
CREATE INDEX IF NOT EXISTS idx_defs_rel ON defs(rel_path); CREATE INDEX IF NOT EXISTS idx_imports_rel ON imports(rel_path);
CREATE INDEX IF NOT EXISTS idx_calls_caller ON calls(caller_qual); CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_qual);
CREATE INDEX IF NOT EXISTS idx_calls_callee_rel ON calls(callee_rel); CREATE INDEX IF NOT EXISTS idx_calls_caller_rel ON calls(caller_rel);
"""


def _default_db_path(root: Path) -> Path:
    return Path(tempfile.gettempdir()) / "kiri_code_graph" / f"{hashlib.sha1(str(root.resolve()).encode('utf-8')).hexdigest()[:16]}.sqlite3"


def module_name(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if norm == "__init__.py": return ""
    if norm.endswith("/__init__.py"): return norm[:-12].replace("/", ".")
    return (norm[:-3] if norm.endswith(".py") else norm).replace("/", ".")


_module_name = module_name


def _dotted_name(expr: ast.AST) -> str:
    parts, cur = [], expr
    while isinstance(cur, ast.Attribute): parts.append(cur.attr); cur = cur.value
    return ".".join(reversed([*parts, cur.id])) if isinstance(cur, ast.Name) else ""


def _resolve_import_base(rel_path: str, module: str, node: ast.ImportFrom) -> str:
    if node.level == 0: return node.module or ""
    pkg = module.split(".") if rel_path.endswith("__init__.py") and module else module.split(".")[:-1]
    trim = max(0, node.level - 1)
    pkg = (pkg[:-trim] if trim <= len(pkg) else []) if trim else pkg
    prefix = ".".join(p for p in pkg if p)
    return f"{prefix}.{node.module}" if (prefix and node.module) else (node.module or prefix)


def _extract_file_ast(
    path: Path, rel_path: str, module: str
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return [], [], []
    defs: list[tuple[Any, ...]] = []
    imports: list[tuple[Any, ...]] = []
    calls: list[tuple[Any, ...]] = []

    def _collect_calls(stmts: list[ast.stmt], caller_qual: str, cls_name: str = "") -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)): continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call) and (raw := _dotted_name(node.func)):
                    if cls_name and raw.startswith(("self.", "cls.")): raw = f"{cls_name}.{raw.split('.', 1)[1]}"
                    calls.append((rel_path, caller_qual, raw, None, None, int(getattr(node, "lineno", 1) or 1)))

    def _visit_fn(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str, kind: str, cls_name: str) -> None:
        qname = f"{owner}.{node.name}" if owner else node.name
        defs.append((rel_path, module, node.name, qname, kind, int(node.lineno), int(getattr(node, "end_lineno", node.lineno) or node.lineno)))
        _collect_calls(node.body, qname, cls_name)
        for sub in node.body:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)): _visit_fn(sub, qname, "nested", cls_name)

    def _visit_body(stmts: list[ast.stmt], cls_name: str = "") -> None:
        owner = f"{module}.{cls_name}" if (cls_name and module) else (cls_name or module)
        for node in stmts:
            if isinstance(node, ast.Import):
                for a in node.names:
                    imports.append((rel_path, a.asname or a.name.split(".")[0], a.name if a.asname else a.name.split(".")[0], ""))
            elif isinstance(node, ast.ImportFrom):
                base = _resolve_import_base(rel_path, module, node)
                imports.extend((rel_path, a.asname or a.name, base, a.name) for a in node.names if a.name != "*")
            elif isinstance(node, ast.ClassDef):
                qname = f"{owner}.{node.name}" if owner else node.name
                defs.append((rel_path, module, node.name, qname, "class", int(node.lineno), int(getattr(node, "end_lineno", node.lineno) or node.lineno)))
                _visit_body(node.body, f"{cls_name}.{node.name}" if cls_name else node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_fn(node, owner, "method" if cls_name else "function", cls_name)
        if not cls_name: _collect_calls(stmts, f"{module}.<module>" if module else "<module>")

    _visit_body(tree.body)
    return defs, imports, calls


def _run_git(root: Path, args: list[str], timeout_s: float = 15.0) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(root), env=build_subprocess_env(), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout_s, **hidden_window_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


class CodeGraphIndex:
    """SQLite-backed Python AST call graph and git co-change hotspot index."""

    def __init__(self, root: Path, db_path: Path | None = None) -> None:
        self.root = Path(root).resolve()
        self.db_path = Path(db_path).resolve() if db_path is not None else _default_db_path(self.root)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _resolve_calls(self, conn: sqlite3.Connection) -> None:
        by_qual: dict[str, str] = {}
        by_rel: dict[tuple[str, str], str] = {}
        by_name: dict[str, list[tuple[str, str]]] = {}
        for rel, mod, name, qn in conn.execute("SELECT rel_path, module, name, qualname FROM defs"):
            by_qual[qn] = rel
            short = qn[len(mod) + 1 :] if mod and qn.startswith(mod + ".") else qn
            by_rel[(rel, short)] = qn
            by_rel.setdefault((rel, name), qn)
            by_name.setdefault(name, []).append((rel, qn))
        unique_name = {n: vals[0] for n, vals in by_name.items() if len(vals) == 1}
        imp_map: dict[str, dict[str, tuple[str, str]]] = {}
        for rel, alias, t_mod, t_name in conn.execute("SELECT rel_path, alias, target_module, target_name FROM imports"):
            imp_map.setdefault(rel, {})[alias] = (t_mod, t_name)
        updates: list[tuple[str | None, str | None, int]] = []
        for rowid, c_rel, raw in conn.execute("SELECT rowid, caller_rel, callee_raw FROM calls"):
            f_rel: str | None = None
            f_qual: str | None = None
            if (c_rel, raw) in by_rel:
                f_rel, f_qual = c_rel, by_rel[(c_rel, raw)]
            else:
                head, _, tail = raw.partition(".")
                if head in (f_imps := imp_map.get(c_rel, {})):
                    t_mod, t_name = f_imps[head]
                    base = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
                    cand = f"{base}.{tail}" if (tail and base) else (base or tail)
                    if cand in by_qual:
                        f_qual, f_rel = cand, by_qual[cand]
                if f_qual is None and raw in by_qual:
                    f_qual, f_rel = raw, by_qual[raw]
                if f_qual is None and not tail and raw in unique_name:
                    f_rel, f_qual = unique_name[raw]
            updates.append((f_rel, f_qual, rowid))
        conn.executemany("UPDATE calls SET callee_rel = ?, callee_qual = ? WHERE rowid = ?", updates)

    def _refresh_git(self, conn: sqlite3.Connection, *, max_commits: int) -> bool:
        head_out = _run_git(self.root, ["rev-parse", "HEAD"], timeout_s=10.0)
        if not head_out:
            return False
        head = head_out.strip()
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("git_head") == head and meta.get("git_max_commits") == str(max_commits):
            return False
        log_out = _run_git(self.root, ["log", f"-n{max_commits}", "--name-only", "--pretty=format:__COMMIT__"])
        if log_out is None:
            return False
        churn: Counter[str] = Counter()
        pairs: Counter[tuple[str, str]] = Counter()
        for block in log_out.split("__COMMIT__"):
            files = sorted({ln.strip().replace("\\", "/") for ln in block.splitlines() if ln.strip()})
            if not files or len(files) > 50:
                continue
            for f in files:
                churn[f] += 1
            for a, b in combinations(files, 2):
                pairs[(a, b)] += 1
        conn.execute("DELETE FROM file_churn")
        conn.execute("DELETE FROM cochange")
        conn.executemany("INSERT INTO file_churn VALUES (?, ?)", churn.items())
        conn.executemany("INSERT INTO cochange VALUES (?, ?, ?)", ((a, b, c) for (a, b), c in pairs.items()))
        conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [("git_head", head), ("git_max_commits", str(max_commits))])
        return True

    def refresh(self, *, max_commits: int = 200, include_git: bool = True) -> dict[str, Any]:
        """Incrementally refresh changed Python files and git co-change stats."""
        disk: dict[str, tuple[Path, int, int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                fpath = Path(dirpath) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                disk[fpath.relative_to(self.root).as_posix()] = (fpath, int(st.st_mtime_ns), int(st.st_size))

        parsed = deleted = 0
        with contextlib.closing(self._connect()) as conn:
            existing = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_path, mtime_ns, size FROM files")}
            removed = set(existing) - set(disk)
            changed = [rel for rel, (_, m, s) in disk.items() if existing.get(rel) != (m, s)]
            for rel in removed | set(changed):
                for tbl, col in (("files", "rel_path"), ("defs", "rel_path"), ("imports", "rel_path"), ("calls", "caller_rel")):
                    conn.execute(f"DELETE FROM {tbl} WHERE {col} = ?", (rel,))
            deleted = len(removed)
            for rel in changed:
                fpath, mtime_ns, size = disk[rel]
                mod = _module_name(rel)
                defs, imports, calls = _extract_file_ast(fpath, rel, mod)
                conn.execute("INSERT INTO files VALUES (?, ?, ?, ?)", (rel, mod, mtime_ns, size))
                conn.executemany("INSERT INTO defs VALUES (?, ?, ?, ?, ?, ?, ?)", defs)
                conn.executemany("INSERT INTO imports VALUES (?, ?, ?, ?)", imports)
                conn.executemany("INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?)", calls)
                parsed += 1
            if parsed or deleted:
                self._resolve_calls(conn)
            git_refreshed = self._refresh_git(conn, max_commits=max(1, int(max_commits))) if include_git else False
            conn.commit()
        return {"parsed_files": parsed, "deleted_files": deleted, "git_refreshed": git_refreshed}

    def _match_symbols(self, conn: sqlite3.Connection, target: str) -> list[dict[str, Any]]:
        norm = target.strip().replace("\\", "/")
        sql = "SELECT rel_path, module, name, qualname, kind, line, end_line FROM defs WHERE qualname = ? OR rel_path = ? OR name = ? OR qualname LIKE ? LIMIT 40"
        return [dict(r) for r in conn.execute(sql, (norm, norm, norm, f"%.{norm}"))]

    def _traverse(self, conn: sqlite3.Connection, target: str, *, reverse: bool, max_hops: int, limit: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        matches = self._match_symbols(conn, target)
        seeds = {m["qualname"] for m in matches} or ({target.strip()} if target.strip() else set())
        visited, q = set(seeds), deque((s, 0) for s in sorted(seeds))
        edges: list[dict[str, Any]] = []
        files: set[str] = set()
        col = "callee_qual" if reverse else "caller_qual"
        sql = f"SELECT caller_qual, caller_rel, callee_qual, callee_rel, line FROM calls WHERE {col} = ?"
        while q and len(edges) < limit:
            node, hop = q.popleft()
            if hop >= max_hops:
                continue
            for r in conn.execute(sql, (node,)):
                nxt = r["caller_qual"] if reverse else r["callee_qual"]
                nxt_rel = r["caller_rel"] if reverse else (r["callee_rel"] or "")
                edges.append({**dict(r), "hop": hop + 1})
                if nxt_rel:
                    files.add(nxt_rel)
                if nxt and nxt not in visited:
                    visited.add(nxt)
                    q.append((nxt, hop + 1))
                if len(edges) >= limit:
                    break
        return matches, edges, sorted(files)

    def who_calls(self, target: str, *, max_hops: int = 3, limit: int = 40) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            matches, callers, files = self._traverse(conn, target, reverse=True, max_hops=max_hops, limit=limit)
        return {"target": target, "matches": matches, "callers": callers, "caller_files": files}

    def callees(self, target: str, *, max_hops: int = 3, limit: int = 40) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            matches, items, files = self._traverse(conn, target, reverse=False, max_hops=max_hops, limit=limit)
        return {"target": target, "matches": matches, "callees": items, "callee_files": files}

    def _cochange_conn(self, conn: sqlite3.Connection, target: str, *, limit: int) -> dict[str, Any]:
        norm = target.strip().replace("\\", "/")
        row = conn.execute("SELECT commits FROM file_churn WHERE rel_path = ?", (norm,)).fetchone()
        commits = int(row[0]) if row else 0
        sql = "SELECT CASE WHEN file_a = ? THEN file_b ELSE file_a END AS partner, count FROM cochange WHERE file_a = ? OR file_b = ? ORDER BY count DESC LIMIT ?"
        partners = [{"rel_path": r[0], "count": int(r[1]), "coupling": round(int(r[1]) / commits, 3) if commits else 0.0} for r in conn.execute(sql, (norm, norm, norm, limit))]
        return {"target": norm, "commits": commits, "partners": partners}

    def cochange(self, target: str, *, limit: int = 20) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            return self._cochange_conn(conn, target, limit=limit)

    def blast_radius(self, target: str, *, max_hops: int = 3, limit: int = 60) -> dict[str, Any]:
        norm = target.strip().replace("\\", "/")
        with contextlib.closing(self._connect()) as conn:
            matches, callers, caller_files = self._traverse(conn, target, reverse=True, max_hops=max_hops, limit=limit)
            has_file = conn.execute("SELECT 1 FROM files WHERE rel_path = ? UNION SELECT 1 FROM file_churn WHERE rel_path = ?", (norm, norm)).fetchone()
            seed_files = sorted({m["rel_path"] for m in matches} | ({norm} if has_file else set()))
            reasons: dict[str, set[str]] = {}
            cochange_all: list[dict[str, Any]] = []
            for sf in seed_files:
                if mod := _module_name(sf):
                    for (imp_rel,) in conn.execute("SELECT DISTINCT rel_path FROM imports WHERE target_module = ? OR target_module LIKE ?", (mod, f"{mod}.%")):
                        if imp_rel not in seed_files:
                            reasons.setdefault(imp_rel, set()).add("importer")
                for p in self._cochange_conn(conn, sf, limit=20)["partners"]:
                    cochange_all.append({"seed": sf, **p})
                    if p["rel_path"] not in seed_files:
                        reasons.setdefault(p["rel_path"], set()).add("cochange")
            for cf in caller_files:
                if cf not in seed_files:
                    reasons.setdefault(cf, set()).add("caller")
        affected = [{"rel_path": f, "reasons": sorted(rs)} for f, rs in sorted(reasons.items())[:limit]]
        risk = round(min(100.0, len(affected) * 4.5 + len(callers) * 1.5 + len(cochange_all) * 2.0), 1)
        return {"target": target, "seed_files": seed_files, "seed_symbols": [m["qualname"] for m in matches], "affected_files": affected, "affected_callers": callers, "cochange_partners": cochange_all[:limit], "risk_score": risk}

    def hotspots(self, *, limit: int = 20) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            churn = dict(conn.execute("SELECT rel_path, commits FROM file_churn").fetchall())
            fan_in: Counter[str] = Counter(dict(conn.execute("SELECT callee_rel, COUNT(*) FROM calls WHERE callee_rel IS NOT NULL GROUP BY callee_rel").fetchall()))
            fan_out: Counter[str] = Counter(dict(conn.execute("SELECT caller_rel, COUNT(*) FROM calls WHERE callee_rel IS NOT NULL GROUP BY caller_rel").fetchall()))
            mods = {mod: rel for mod, rel in conn.execute("SELECT module, rel_path FROM files") if mod}
            for t_mod, cnt in conn.execute("SELECT target_module, COUNT(DISTINCT rel_path) FROM imports GROUP BY target_module"):
                if t_mod in mods:
                    fan_in[mods[t_mod]] += int(cnt)
        items = [
            {"rel_path": f, "commits": churn.get(f, 0), "fan_in": fan_in[f], "fan_out": fan_out[f],
             "score": round(max(churn.get(f, 0), 1 if (fan_in[f] or fan_out[f]) else 0) * (1.0 + 0.25 * fan_in[f] + 0.1 * fan_out[f]), 2)}
            for f in (set(churn) | set(fan_in) | set(fan_out))
        ]
        items.sort(key=lambda x: (-x["score"], -x["commits"], x["rel_path"]))
        return {"hotspots": items[:limit]}

    def find_callable_symbols(self, keywords: Sequence[str] = (), *, limit: int = 20) -> list[dict[str, Any]]:
        """Return ranked callable/class symbols enriched with fan_in/fan_out and keyword match score."""
        norm_kws = [str(k).strip().lower() for k in keywords if str(k).strip()]
        with contextlib.closing(self._connect()) as conn:
            fan_in: Counter[str] = Counter(
                dict(conn.execute("SELECT callee_qual, COUNT(*) FROM calls WHERE callee_qual IS NOT NULL GROUP BY callee_qual").fetchall())
            )
            fan_out: Counter[str] = Counter(
                dict(conn.execute("SELECT caller_qual, COUNT(*) FROM calls WHERE callee_qual IS NOT NULL GROUP BY caller_qual").fetchall())
            )
            rows = conn.execute(
                "SELECT rel_path, module, name, qualname, kind, line, end_line FROM defs WHERE kind IN ('function', 'method', 'class')"
            ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            rel_path, mod, name, qualname, kind, line, end_line = r
            hay = f"{name} {qualname} {mod} {rel_path}".lower()
            score = sum(
                (3 if kw == str(name).lower() else (2 if kw in str(name).lower() else 1))
                for kw in norm_kws
                if kw in hay
            )
            if norm_kws and score == 0:
                continue
            fi, fo = int(fan_in.get(qualname, 0)), int(fan_out.get(qualname, 0))
            results.append({
                "rel_path": rel_path,
                "module": mod,
                "name": name,
                "qualname": qualname,
                "kind": kind,
                "line": int(line),
                "end_line": int(end_line),
                "fan_in": fi,
                "fan_out": fo,
                "score": score,
            })
        results.sort(key=lambda x: (-x["score"], -(x["fan_in"] + x["fan_out"]), x["qualname"]))
        return results[: max(1, int(limit))]

    def stats(self) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            cnt = lambda q: conn.execute(q).fetchone()[0]
            return {"files": cnt("SELECT COUNT(*) FROM files"), "defs": cnt("SELECT COUNT(*) FROM defs"), "imports": cnt("SELECT COUNT(*) FROM imports"), "calls": cnt("SELECT COUNT(*) FROM calls"), "resolved_calls": cnt("SELECT COUNT(*) FROM calls WHERE callee_qual IS NOT NULL"), "cochange_pairs": cnt("SELECT COUNT(*) FROM cochange"), "churn_files": cnt("SELECT COUNT(*) FROM file_churn"), "git_head": meta.get("git_head", ""), "db_path": str(self.db_path)}


def _collect_ast_hook_files(data: dict[str, Any], target: str, *, max_files: int = 6) -> list[str]:
    rels: list[str] = []
    for key in ("matches", "callers", "callees", "affected_callers", "hotspots"):
        for item in data.get(key) or ():
            if isinstance(item, dict):
                for fkey in ("rel_path", "caller_rel", "callee_rel"):
                    val = item.get(fkey)
                    if isinstance(val, str) and val.endswith(".py") and val not in rels:
                        rels.append(val)
    for val in data.get("seed_files") or ():
        if isinstance(val, str) and val.endswith(".py") and val not in rels:
            rels.append(val)
    if target.strip().endswith(".py"):
        norm = target.strip().replace("\\", "/")
        if norm not in rels:
            rels.append(norm)
    return rels[:max_files]


def query_code_graph(root: Path, *, mode: str, target: str = "", max_hops: int = 3, limit: int = 40, max_commits: int = 200, db_path: Path | None = None) -> dict[str, Any]:
    """Refresh and query the persistent AST call graph & git co-change index for `root`."""
    idx = CodeGraphIndex(root, db_path=db_path)
    refresh_info = idx.refresh(max_commits=max_commits)
    m = mode.strip().lower()
    dispatch = {"who_calls": lambda: idx.who_calls(target, max_hops=max_hops, limit=limit), "callees": lambda: idx.callees(target, max_hops=max_hops, limit=limit), "cochange": lambda: idx.cochange(target, limit=limit), "blast_radius": lambda: idx.blast_radius(target, max_hops=max_hops, limit=limit), "hotspots": lambda: idx.hotspots(limit=limit)}
    data = dispatch[m]() if m in dispatch else idx.stats()
    exec_edges: list[dict[str, Any]] = []
    for rel in _collect_ast_hook_files(data, target):
        cand = (Path(root).resolve() / rel).resolve(strict=False)
        if not cand.is_file() or not cand.is_relative_to(Path(root).resolve()):
            continue
        try:
            tree = ast.parse(cand.read_text(encoding="utf-8", errors="replace"), filename=str(cand))
        except (OSError, SyntaxError):
            continue
        if len(exec_edges) < limit:
            exec_edges.extend(code_intel_ast_call_graph_sibling.extract_executable_edges(tree, module=module_name(rel), rel_path=rel, limit=limit - len(exec_edges)))
    eff_mode = m if m in dispatch else "stats"
    synthesized = code_graph_exec_synth_sibling.synthesize_executable_from_graph(
        {**data, "executable_edges": exec_edges},
        target=target,
        mode=eff_mode,
    )
    claim_verification = code_graph_claim_verifier_sibling.falsify_cited_symbols(
        Path(root),
        {**data, "executable_edges": exec_edges},
        target=target,
        limit=limit,
    )
    return {
        "ok": True, "mode": eff_mode, "refresh": refresh_info, **data,
        "executable_edges": exec_edges,
        "executable_edge_summary": code_intel_ast_call_graph_sibling.summarize_ast_edges(exec_edges),
        "synthesized_executables": synthesized,
        "claim_verification": claim_verification,
    }
