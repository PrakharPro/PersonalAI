"""Multi-hop bug-hunt investigator combining CodeGraph, BeliefGraph, and ClaimVerifier."""

from __future__ import annotations

import ast
from collections.abc import Sequence
import hashlib
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.autofix_synthesizer import synthesize_and_verify_fix
from core.cognition.claim_verifier import verify_draft_claims
from core.tools.code_graph import CodeGraphIndex, module_name

_IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".rsi_worktrees", ".subagent_worktrees",
})
_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+)(?:, in ([A-Za-z0-9_.<>]+))?')
_EXC_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt))\s*:\s*(.*)$")
_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_QUOTED_RE = re.compile(r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]")
_EXC_CALL_HINTS: dict[str, frozenset[str]] = {
    "ValueError": frozenset({"int", "float", "loads", "fromisoformat", "strptime", "index"}),
    "TypeError": frozenset({"len", "int", "float", "str", "dict", "list"}),
    "JSONDecodeError": frozenset({"loads", "load"}),
    "FileNotFoundError": frozenset({"open", "read_text", "read_bytes"}),
}
_EXC_STOPWORDS = frozenset({
    "invalid", "literal", "for", "with", "base", "from", "into", "that", "this", "object",
    "has", "attribute", "not", "found", "list", "dict", "str", "none", "expected", "got",
    "cannot", "failed", "missing", "unknown", "error", "line",
})


def has_traceback(text: str) -> bool:
    """Return True if *text* appears to contain a Python traceback."""
    raw = str(text or "")
    return ("Traceback (most recent call last):" in raw) or bool(_FRAME_RE.search(raw))


def _default_belief_db_path(root: Path) -> Path:
    digest = hashlib.sha1(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "kiri_bughunt" / f"{digest}.sqlite3"


def _normalize_frame_path(raw_path: str, root: Path) -> str:
    norm = str(raw_path or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return ""
    cand = Path(norm)
    target = cand.resolve() if cand.is_absolute() else (root / norm).resolve(strict=False)
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return ""


def _parse_traceback(
    traceback_text: str, root: Path
) -> tuple[list[dict[str, Any]], str, str, set[str]]:
    frames: list[dict[str, Any]] = []
    for match in _FRAME_RE.finditer(str(traceback_text or "")):
        rel = _normalize_frame_path(match.group(1), root)
        if rel:
            frames.append({"rel_path": rel, "line": int(match.group(2)), "function": str(match.group(3) or "").strip()})
    exc_type, exc_message = "", ""
    for line in reversed(str(traceback_text or "").splitlines()):
        m = _EXC_LINE_RE.match(line)
        if m:
            exc_type, exc_message = m.group(1).split(".")[-1], m.group(2).strip()
            break
    clues = {t for t in (*_IDENT_RE.findall(exc_message), *_QUOTED_RE.findall(exc_message)) if t.lower() not in _EXC_STOPWORDS}
    clues.update(_EXC_CALL_HINTS.get(exc_type, ()))
    return frames, exc_type, exc_message, clues


def _list_repo_py_files(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                found.append((Path(dirpath) / fname).relative_to(root).as_posix())
    return found


def _call_name(func: ast.AST) -> str:
    return func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")


def _inspect_file_ast(file_path: Path, exc_type: str, clue_tokens: set[str]) -> list[dict[str, Any]]:
    """Return concrete AST failure-site hits with enclosing symbol and line number."""
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"), filename=str(file_path))
    except (OSError, SyntaxError, ValueError):
        return []
    hits: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()

    def _add(kind: str, line: int, symbol: str, detail: str) -> None:
        key = (kind, line, detail)
        if key not in seen:
            seen.add(key)
            hits.append({"kind": kind, "line": int(line), "symbol": symbol, "detail": detail})

    def _scan_expr(node: ast.AST, symbol: str) -> None:
        for sub in ast.walk(node):
            ln = int(getattr(sub, "lineno", 1) or 1)
            if isinstance(sub, ast.Call) and (cn := _call_name(sub.func)) in clue_tokens:
                _add("clue_call", ln, symbol, f"calls {cn}()")
            elif isinstance(sub, ast.Raise) and sub.exc is not None and exc_type:
                tgt = _call_name(sub.exc.func) if isinstance(sub.exc, ast.Call) else _call_name(sub.exc)
                if tgt == exc_type:
                    _add("explicit_raise", ln, symbol, f"raises {exc_type}")
            elif exc_type == "ZeroDivisionError" and isinstance(sub, ast.BinOp) and isinstance(sub.op, (ast.Div, ast.FloorDiv, ast.Mod)):
                _add("exc_op", ln, symbol, "division operation")
            elif exc_type in ("KeyError", "IndexError") and isinstance(sub, ast.Subscript):
                _add("exc_op", ln, symbol, "subscript lookup")
            elif exc_type == "AttributeError" and isinstance(sub, ast.Attribute) and sub.attr in clue_tokens:
                _add("exc_op", ln, symbol, f"attribute access .{sub.attr}")
            elif exc_type == "AssertionError" and isinstance(sub, ast.Assert):
                _add("exc_op", ln, symbol, "assert statement")

    def _walk_body(stmts: list[ast.stmt], symbol: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                _walk_body(stmt.body, f"{symbol}.{stmt.name}" if symbol else stmt.name)
            else:
                _scan_expr(stmt, symbol)

    _walk_body(tree.body, "")
    return hits


def _build_diagnosis(
    top_suspects: list[dict[str, Any]], decoys: list[str], exc_type: str, exc_message: str, root: Path
) -> str:
    parts: list[str] = []
    if exc_type:
        parts.append(f"Exception observed: {exc_type}" + (f" ({exc_message})." if exc_message else "."))
    if top_suspects:
        primary = top_suspects[0]
        rel = primary["rel_path"]
        hits = primary.get("ast_hits") or []
        if hits:
            h = hits[0]
            sym_ref = f" (`{rel}::{h['symbol']}`)" if h.get("symbol") else ""
            parts.append(f"Primary root-cause suspect: `{rel}:{h['line']}`{sym_ref} — {h['detail']} (hop {primary['hop']}).")
        else:
            parts.append(f"Primary root-cause suspect: `{rel}` (hop {primary['hop']}).")
        if len(top_suspects) > 1:
            others = ", ".join(f"`{s['rel_path']}`" for s in top_suspects[1:3])
            parts.append(f"Related call-chain files: {others}.")
    if decoys:
        parts.append(f"Disproven unreachable decoys: {', '.join(f'`{d}`' for d in decoys[:4])}.")
    diagnosis = " ".join(parts).strip() or "No matching Python suspects localized."
    report = verify_draft_claims(diagnosis, repo_root=root)
    for finding in report.falsified:
        diagnosis = diagnosis.replace(f"`{finding.raw}`", finding.raw)
    return diagnosis


def _record_beliefs(
    bg: BeliefGraph, topic: str, exc_type: str, suspects: list[dict[str, Any]], decoys: list[str]
) -> list[dict[str, Any]]:
    any_strong = any(s["strong_hit_count"] > 0 for s in suspects)
    records: list[dict[str, Any]] = []
    for rank, s in enumerate(suspects[:5]):
        rel = s["rel_path"]
        prior = 0.55 if (rank == 0 and (s["strong_hit_count"] > 0 or s["is_leaf"])) else 0.45
        hyp = bg.add_hypothesis(
            topic, f"Root cause is located in {rel} (hop {s['hop']}).", title=rel, prior=prior,
            metadata={"rel_path": rel, "hop": s["hop"], "decoy": False, "score": s["score"]},
        )
        hyp = bg.record_evidence(
            hyp.id, polarity="support", weight=0.75,
            summary=f"{rel} is reachable from traceback frame within {s['hop']} call hop(s).",
            source="code_graph_traversal",
        )
        if s["ast_hits"]:
            h = s["ast_hits"][0]
            hyp = bg.record_evidence(
                hyp.id, polarity="support", weight=1.1,
                summary=f"AST match in {rel}:{h['line']} ({h['detail']}).", source="ast_inspection",
            )
        elif any_strong and not s["is_leaf"]:
            hyp = bg.record_evidence(
                hyp.id, polarity="refute", weight=0.35,
                summary=f"{rel} forwards calls without direct {exc_type or 'failure'} AST match.",
                source="ast_inspection", is_falsifier=False,
            )
        records.append(hyp.to_dict())
    for decoy_rel in decoys[:6]:
        hyp = bg.add_hypothesis(
            topic, f"Root cause is located in {decoy_rel}.", title=decoy_rel, prior=0.25,
            metadata={"rel_path": decoy_rel, "decoy": True},
        )
        hyp = bg.record_evidence(
            hyp.id, polarity="refute", weight=1.5,
            summary=f"{decoy_rel} is unreachable from the traceback call graph.",
            source="code_graph_reachability", is_falsifier=True,
        )
        records.append(hyp.to_dict())
    return records


def investigate_failure(
    repo_root: str | Path,
    traceback_text: str,
    *,
    belief_graph: BeliefGraph | None = None,
    max_hops: int = 4,
    topic: str = "",
    code_graph_db_path: Path | None = None,
    synthesize_fix: bool = False,
    test_cmd: Sequence[str] | str | None = None,
    apply_fix: bool = False,
) -> dict[str, Any]:
    """Localize multi-hop root-cause files, disprove decoys, and verify the diagnosis."""
    root = Path(repo_root).resolve()
    frames, exc_type, exc_message, clues = _parse_traceback(traceback_text, root)
    eff_topic = str(topic or "").strip() or f"bughunt:{exc_type or 'failure'}"
    idx = CodeGraphIndex(root, db_path=code_graph_db_path)
    idx.refresh(include_git=False)

    hop_map: dict[str, int] = {}
    has_outgoing: set[str] = set()
    call_chain: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, int]] = set()
    frame_files: set[str] = set()
    eff_hops = max(1, int(max_hops))

    for frame in frames:
        rel, func = frame["rel_path"], frame["function"]
        frame_files.add(rel)
        hop_map[rel] = min(hop_map.get(rel, 0), 0)
        targets = ([f"{module_name(rel)}.{func}" if module_name(rel) else func] if (func and func != "<module>") else []) + [rel]
        for tgt in targets:
            for edge in (idx.callees(tgt, max_hops=eff_hops, limit=80).get("callees") or ()):
                c_rel, e_rel, hop = str(edge.get("caller_rel") or ""), str(edge.get("callee_rel") or ""), int(edge.get("hop") or 1)
                if c_rel:
                    has_outgoing.add(c_rel)
                if e_rel and (e_rel not in hop_map or hop < hop_map[e_rel]):
                    hop_map[e_rel] = hop
                ekey = (c_rel, e_rel, int(edge.get("line") or 0))
                if e_rel and ekey not in seen_edges:
                    seen_edges.add(ekey)
                    call_chain.append(dict(edge))

    suspect_details: list[dict[str, Any]] = []
    decoys: list[str] = []
    for rel in _list_repo_py_files(root):
        if rel not in hop_map:
            decoys.append(rel)
            continue
        hop = hop_map[rel]
        ast_hits = _inspect_file_ast(root / rel, exc_type, clues)
        strong_hits = [h for h in ast_hits if h["kind"] in ("clue_call", "explicit_raise")]
        is_leaf = hop >= 1 and rel not in has_outgoing
        score = 0.35 + 0.15 * min(hop, 3) + (0.20 if is_leaf else 0.0) + (0.15 if rel in frame_files else 0.0)
        score += (0.50 + 0.10 * min(len(strong_hits) - 1, 3)) if strong_hits else (0.25 if ast_hits else 0.0)
        suspect_details.append({
            "rel_path": rel, "hop": hop, "is_leaf": is_leaf, "in_traceback": rel in frame_files,
            "reachable": True, "ast_hits": ast_hits, "strong_hit_count": len(strong_hits), "score": round(score, 4),
        })

    suspect_details.sort(key=lambda s: (-s["score"], -s["strong_hit_count"], -s["hop"], s["rel_path"]))
    eff_bg = belief_graph if belief_graph is not None else BeliefGraph(db_path=_default_belief_db_path(root))
    hyp_records = _record_beliefs(eff_bg, eff_topic, exc_type, suspect_details, decoys)
    diagnosis = _build_diagnosis(suspect_details, decoys, exc_type, exc_message, root)
    verification = verify_draft_claims(diagnosis, repo_root=root)

    result = {
        "ok": True,
        "topic": eff_topic,
        "exception_type": exc_type,
        "exception_message": exc_message,
        "traceback_frames": frames,
        "suspects": [s["rel_path"] for s in suspect_details],
        "suspect_details": suspect_details,
        "disproven_decoys": decoys,
        "call_chain": call_chain,
        "diagnosis": diagnosis,
        "claim_verification": verification.to_dict(),
        "hypotheses": hyp_records,
    }
    if synthesize_fix:
        result["autofix"] = synthesize_and_verify_fix(
            root,
            traceback_text,
            test_cmd=test_cmd,
            belief_graph=eff_bg,
            max_hops=eff_hops,
            topic=eff_topic,
            code_graph_db_path=code_graph_db_path,
            investigation=dict(result),
            apply_fix=apply_fix,
        )
    return result
