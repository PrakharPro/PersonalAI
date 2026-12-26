from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH
from core.tools.code_intel_tools import _extract_python_symbols

_PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n([\s\S]*?)```", re.I)
_PY_PATH_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.py)\b")
_PROMPT_EVOLVER_MARKERS = ("prompt_evolver", "PromptEvolverEngine", "_deterministic_mutations", "_deterministic_fitness")
_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS hypothesis_ast_edges ("
    "edge_id TEXT PRIMARY KEY, topic TEXT NOT NULL, hypothesis_id TEXT NOT NULL, "
    "caller TEXT NOT NULL, callee TEXT NOT NULL, source_file TEXT NOT NULL DEFAULT '', "
    "line_no INTEGER NOT NULL DEFAULT 0, relation TEXT NOT NULL DEFAULT 'calls', "
    "grounded INTEGER NOT NULL DEFAULT 0, confidence REAL NOT NULL DEFAULT 0.5, created_at REAL NOT NULL);"
    "CREATE INDEX IF NOT EXISTS idx_ast_edges_topic ON hypothesis_ast_edges(topic);"
    "CREATE INDEX IF NOT EXISTS idx_ast_edges_hyp ON hypothesis_ast_edges(hypothesis_id);"
)


def _norm_topic(topic: str) -> str:
    return " ".join(str(topic or "").split()).strip()


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return ".".join(reversed([*parts, cur.id])) if isinstance(cur, ast.Name) else ""


def _edge_id(topic: str, hypothesis_id: str, caller: str, callee: str, source_file: str, line_no: int) -> str:
    raw = f"{topic}|{hypothesis_id}|{caller}|{callee}|{source_file}|{line_no}"
    return f"ast_{hashlib.sha1(raw.encode('utf-8', errors='replace')).hexdigest()[:16]}"


@dataclass(frozen=True, slots=True)
class ASTCallEdge:
    edge_id: str; topic: str; hypothesis_id: str; caller: str; callee: str
    source_file: str; line_no: int; relation: str; grounded: bool; confidence: float; created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id, "topic": self.topic, "hypothesis_id": self.hypothesis_id,
            "caller": self.caller, "callee": self.callee, "source_file": self.source_file,
            "line_no": self.line_no, "relation": self.relation, "grounded": self.grounded,
            "confidence": round(self.confidence, 4), "created_at": self.created_at,
        }


def extract_ast_call_edges(
    source_text: str = "", *, file_path: Path | None = None, rel_path: str = "", max_edges: int = 40
) -> dict[str, Any]:
    """Extract call-graph edges from Python source or a file on disk using the stdlib AST."""
    defined_symbols: set[str] = set()
    eff_rel = rel_path.replace("\\", "/") if rel_path else ""
    code = ""
    if file_path is not None and file_path.is_file():
        eff_rel = eff_rel or file_path.name
        try:
            code = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"edges": [], "defined_symbols": [], "syntax_error": f"OSError: {exc}"}
        for sym in _extract_python_symbols(file_path, eff_rel):
            for key in ("name", "qualname"):
                if val := str(sym.get(key) or "").strip():
                    defined_symbols.add(val)
    elif source_text:
        fenced = _PY_FENCE_RE.findall(source_text)
        code = "\n\n".join(m.strip() for m in fenced if m.strip()) if fenced else str(source_text).strip()
    if not code:
        return {"edges": [], "defined_symbols": sorted(defined_symbols), "syntax_error": ""}
    try:
        tree = ast.parse(code, filename=eff_rel or "<snippet>")
    except SyntaxError as exc:
        return {"edges": [], "defined_symbols": sorted(defined_symbols), "syntax_error": f"{exc.msg} (line {exc.lineno})"}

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
                grounded = bool(defined_symbols and (caller in defined_symbols or raw in defined_symbols or raw.rsplit(".", 1)[-1] in defined_symbols))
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
    return {"edges": edges, "defined_symbols": sorted(defined_symbols), "syntax_error": ""}


def _resolve_referenced_files(text: str, workspace_root: Path | None, explicit_file: str = "") -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    root = Path(workspace_root).resolve() if workspace_root is not None else None

    def _try_add(raw: str) -> None:
        clean = str(raw or "").strip().replace("\\", "/")
        if not clean.endswith(".py"):
            return
        cand = Path(clean) if Path(clean).is_absolute() else ((root / clean).resolve(strict=False) if root else None)
        if cand is None or not cand.is_file() or cand in seen:
            return
        seen.add(cand)
        try:
            rel = cand.relative_to(root).as_posix() if root is not None else clean
        except ValueError:
            rel = clean
        found.append((cand, rel))

    if explicit_file:
        _try_add(explicit_file)
    for match in _PY_PATH_RE.findall(str(text or "")):
        _try_add(match)
    if root is not None and any(m in str(text or "") for m in _PROMPT_EVOLVER_MARKERS):
        _try_add("core/prompt_evolver.py")
    return found


class BeliefLedgerSynapse:
    """SQLite-backed AST call-graph ledger linked to competing BeliefGraph hypotheses."""

    def __init__(self, *, belief_graph: BeliefGraph | None = None, db_path: Path | str | None = None) -> None:
        if belief_graph is not None:
            self._belief_graph, self._db_path = belief_graph, Path(belief_graph._db_path)
        else:
            eff_db = Path(db_path) if db_path is not None else DEFAULT_BELIEF_DB_PATH
            self._belief_graph, self._db_path = BeliefGraph(db_path=eff_db), eff_db
        self._lock = threading.RLock()
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _save_edges(self, edges: Sequence[ASTCallEdge]) -> list[dict[str, Any]]:
        if not edges:
            return []
        rows = [(e.edge_id, e.topic, e.hypothesis_id, e.caller, e.callee, e.source_file, e.line_no, e.relation, 1 if e.grounded else 0, e.confidence, e.created_at) for e in edges]
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.executemany("INSERT OR REPLACE INTO hypothesis_ast_edges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return [e.to_dict() for e in edges]

    def register_hypothesis_edge(
        self, *, topic: str, hypothesis_id: str = "", caller: str = "", callee: str = "",
        source_file: str = "", line_no: int = 0, relation: str = "calls", code_snippet: str = "",
        workspace_root: Path | str | None = None, statement: str = "", record_evidence: bool = True,
    ) -> dict[str, Any]:
        """Extract and persist AST call-graph edges for a hypothesis, optionally recording BeliefGraph evidence."""
        norm_topic = _norm_topic(topic) or "general"
        eff_hyp_id = str(hypothesis_id or "").strip()
        if record_evidence and not eff_hyp_id and statement.strip():
            eff_hyp_id = self._belief_graph.add_hypothesis(norm_topic, statement.strip()).id
        eff_hyp_id = eff_hyp_id or f"hyp_{hashlib.sha1(f'{norm_topic}|{caller}|{callee}'.encode('utf-8')).hexdigest()[:8]}"
        now, syntax_error = time.time(), ""
        defined_symbols: set[str] = set()
        candidates: list[dict[str, Any]] = []

        if code_snippet and str(code_snippet).strip():
            snip = extract_ast_call_edges(source_text=code_snippet, rel_path=source_file or "<snippet>", max_edges=25)
            syntax_error = snip["syntax_error"]
            defined_symbols.update(snip["defined_symbols"])
            candidates.extend(snip["edges"])

        scan_text = " ".join(p for p in (norm_topic, statement, code_snippet, caller, callee) if p)
        ws_path = Path(workspace_root) if workspace_root is not None else None
        for fpath, rel in _resolve_referenced_files(scan_text, ws_path, explicit_file=source_file):
            f_res = extract_ast_call_edges(file_path=fpath, rel_path=rel, max_edges=40)
            defined_symbols.update(f_res["defined_symbols"])
            f_edges = f_res["edges"]
            if caller or callee:
                c_low, e_low = caller.lower(), callee.lower()
                matched = [ed for ed in f_edges if (c_low and c_low in ed["caller"].lower()) or (e_low and e_low in ed["callee"].lower())]
                f_edges = matched or f_edges[:6]
            candidates.extend(f_edges[:25])

        if caller.strip() and callee.strip():
            c_clean, e_clean = caller.strip(), callee.strip()
            exp_g = bool(defined_symbols and any(s in defined_symbols for s in (c_clean, e_clean, c_clean.rsplit(".", 1)[-1], e_clean.rsplit(".", 1)[-1])))
            candidates.insert(0, {"caller": c_clean, "callee": e_clean, "source_file": source_file.replace("\\", "/"), "line_no": int(line_no or 0), "grounded": exp_g})

        edge_objs: list[ASTCallEdge] = []
        seen_ids: set[str] = set()
        for item in candidates[:25]:
            c_val, e_val = str(item["caller"]).strip(), str(item["callee"]).strip()
            src, ln = str(item.get("source_file") or ""), int(item.get("line_no") or 0)
            if not c_val or not e_val or (eid := _edge_id(norm_topic, eff_hyp_id, c_val, e_val, src, ln)) in seen_ids:
                continue
            seen_ids.add(eid)
            grounded = bool(item.get("grounded", False))
            edge_objs.append(ASTCallEdge(eid, norm_topic, eff_hyp_id, c_val, e_val, src, ln, relation, grounded, 0.85 if grounded else 0.55, now))

        saved = self._save_edges(edge_objs)
        grounded_count = sum(1 for e in saved if e["grounded"])
        if record_evidence and self._belief_graph.get_hypothesis(eff_hyp_id) is not None:
            if syntax_error:
                self._belief_graph.record_evidence(eff_hyp_id, polarity="refute", weight=0.9, source="ast_call_graph", summary=f"AST syntax error: {syntax_error}")
            elif saved:
                w = round(min(0.65, 0.2 + 0.08 * grounded_count + 0.03 * len(saved)), 4)
                self._belief_graph.record_evidence(eff_hyp_id, polarity="support", weight=w, source="ast_call_graph", summary=f"AST call-graph recorded {len(saved)} edge(s) ({grounded_count} grounded).")
        return {"ok": True, "topic": norm_topic, "hypothesis_id": eff_hyp_id, "edges_recorded": len(saved), "grounded_edges": grounded_count, "edges": saved, "syntax_error": syntax_error}

    def list_hypothesis_edges(self, *, topic: str | None = None, hypothesis_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        if topic is not None and _norm_topic(topic):
            clauses.append("topic = ?"); params.append(_norm_topic(topic))
        if hypothesis_id is not None and str(hypothesis_id).strip():
            clauses.append("hypothesis_id = ?"); params.append(str(hypothesis_id).strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM hypothesis_ast_edges {where_sql} ORDER BY topic ASC, hypothesis_id ASC, line_no ASC, edge_id ASC LIMIT ?", params).fetchall()
        return [{**dict(r), "grounded": bool(r["grounded"])} for r in rows]

    def record_competing_hypotheses_ast(
        self, *, topic: str, nodes: Sequence[Mapping[str, Any]], belief_ledger: Mapping[str, Any], workspace_root: Path | str | None = None
    ) -> dict[str, Any]:
        """Link AST call-graph edges to every competing hypothesis recorded for a reasoning run."""
        node_to_hyp = {
            str((h.get("metadata") or {}).get("node_id") or ""): str(h.get("id") or "")
            for h in (belief_ledger.get("hypotheses") or ()) if isinstance(h, Mapping) and (h.get("metadata") or {}).get("node_id") and h.get("id")
        }
        by_hyp: dict[str, int] = {}
        all_edges: list[dict[str, Any]] = []
        grounded_total = 0
        for node in nodes:
            res = self.register_hypothesis_edge(
                topic=topic, hypothesis_id=node_to_hyp.get(str(node.get("id") or ""), ""),
                code_snippet=str(node.get("code_snippet") or "").strip() or str(node.get("proposal") or ""),
                statement=str(node.get("proposal") or node.get("title") or ""),
                workspace_root=workspace_root, record_evidence=(node.get("verification_ok") is not False),
            )
            by_hyp[res["hypothesis_id"]], grounded_total = res["edges_recorded"], grounded_total + res["grounded_edges"]
            all_edges.extend(res["edges"])
        return {"topic": _norm_topic(topic), "total_edges": len(all_edges), "grounded_edges": grounded_total, "by_hypothesis": by_hyp, "edges": all_edges}
