from __future__ import annotations

import ast
import builtins
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH
from core.tools.code_graph import CodeGraphIndex

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))
_STDLIB_NAMES: frozenset[str] = frozenset(sys.stdlib_module_names) | frozenset({"typing_extensions"})
_PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n([\s\S]*?)```", re.IGNORECASE)
_DOTTED_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b")


@dataclass(frozen=True, slots=True)
class ClaimVerificationResult:
    """Structured result from AST call-graph and belief-ledger claim verification."""

    verified: bool
    verdict: str
    claims_checked: int
    verified_symbols: tuple[str, ...]
    unverified_symbols: tuple[str, ...]
    contradicted_claims: tuple[dict[str, Any], ...]
    ast_consulted: bool
    belief_ledger_consulted: bool
    ast_index_stats: dict[str, Any]
    graph_hits: dict[str, Any]
    belief_summary: dict[str, Any]
    syntax_error: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified, "verdict": self.verdict, "claims_checked": self.claims_checked,
            "verified_symbols": list(self.verified_symbols), "unverified_symbols": list(self.unverified_symbols),
            "contradicted_claims": [dict(c) for c in self.contradicted_claims],
            "ast_consulted": self.ast_consulted, "belief_ledger_consulted": self.belief_ledger_consulted,
            "ast_index_stats": dict(self.ast_index_stats), "graph_hits": dict(self.graph_hits),
            "belief_summary": dict(self.belief_summary),
            "syntax_error": self.syntax_error, "reason": self.reason,
        }


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return ".".join(reversed([*parts, cur.id])) if isinstance(cur, ast.Name) else ""


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)


def _extract_claimed_symbols(code: str, claims: Sequence[str] | None = None) -> tuple[list[str], list[str], str]:
    symbols: set[str] = set()
    raw_claims = [str(c).strip() for c in (claims or ()) if str(c).strip()]
    text = str(code or "").strip()
    if text:
        fenced = _PY_FENCE_RE.findall(text)
        source = "\n\n".join(b.strip() for b in fenced if b.strip()) if fenced else text
        try:
            tree = ast.parse(source, filename="<generated>")
        except SyntaxError as exc:
            return [], raw_claims, f"{exc.msg} (line {exc.lineno})"

        local_names: set[str] = set()
        import_aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_names.add(node.name)
                args = node.args
                for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                    local_names.add(arg.arg)
                if args.vararg: local_names.add(args.vararg.arg)
                if args.kwarg: local_names.add(args.kwarg.arg)
            elif isinstance(node, ast.ClassDef):
                local_names.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets: _collect_target_names(tgt, local_names)
            elif isinstance(node, (ast.AnnAssign, ast.For, ast.AsyncFor)):
                _collect_target_names(node.target, local_names)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None: _collect_target_names(item.optional_vars, local_names)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".", 1)[0]
                    if root_mod not in _STDLIB_NAMES:
                        import_aliases[alias.asname or root_mod] = alias.name if alias.asname else root_mod
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".", 1)[0] in _STDLIB_NAMES: continue
                for alias in node.names:
                    if alias.name == "*": continue
                    qual = f"{node.module}.{alias.name}"
                    import_aliases[alias.asname or alias.name] = qual
                    symbols.add(qual)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call): continue
            raw = _dotted_name(node.func)
            if not raw or raw.startswith(("self.", "cls.")): continue
            head, _, tail = raw.partition(".")
            if head in import_aliases:
                target = import_aliases[head]
                symbols.add(f"{target}.{tail}" if tail else target)
            elif head not in _BUILTIN_NAMES and head not in _STDLIB_NAMES and head not in local_names:
                symbols.add(raw)

    for claim in raw_claims:
        for tok in _DOTTED_IDENT_RE.findall(claim):
            head = tok.split(".", 1)[0]
            if len(tok) >= 3 and head not in _BUILTIN_NAMES and head not in _STDLIB_NAMES:
                symbols.add(tok)
    return sorted(symbols), raw_claims, ""


def _consult_code_graph(
    workspace_root: Path, symbols: Sequence[str], *, db_path: Path | None = None
) -> tuple[list[str], list[str], dict[str, Any], dict[str, Any]]:
    idx = CodeGraphIndex(workspace_root, db_path=db_path)
    idx.refresh(max_commits=20)
    stats = idx.stats()
    verified: list[str] = []
    unverified: list[str] = []
    graph_hits: dict[str, Any] = {}
    for sym in symbols:
        res = idx.who_calls(sym, max_hops=1, limit=5)
        direct_matches = res.get("matches") or []
        if direct_matches:
            graph_hits[sym] = {
                "matches": direct_matches[:5],
                "callers": (res.get("callers") or [])[:5],
                "caller_files": (res.get("caller_files") or [])[:5],
            }
            verified.append(sym)
            continue
        matched_rows: list[dict[str, Any]] = []
        sub_res: dict[str, Any] = {}
        if "." in sym:
            parts = sym.split(".")
            prefix = parts[0]
            sub_res = idx.who_calls(".".join(parts[-2:]), max_hops=1, limit=5)
            for m in sub_res.get("matches") or []:
                mod, qual = str(m.get("module") or ""), str(m.get("qualname") or "")
                if mod == prefix or mod.startswith(f"{prefix}.") or qual == sym or qual.startswith(f"{prefix}."):
                    matched_rows.append(m)
        if matched_rows:
            graph_hits[sym] = {
                "matches": matched_rows[:5],
                "callers": (sub_res.get("callers") or [])[:5],
                "caller_files": (sub_res.get("caller_files") or [])[:5],
            }
            verified.append(sym)
        else:
            unverified.append(sym)
    return sorted(verified), sorted(unverified), stats, graph_hits


def _consult_belief_ledger(
    symbols: Sequence[str], raw_claims: Sequence[str], *, topic: str = "",
    belief_graph: BeliefGraph | None = None, belief_db_path: Path | str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if belief_graph is not None:
        bg = belief_graph
    elif belief_db_path is not None:
        bg = BeliefGraph(db_path=belief_db_path)
    elif DEFAULT_BELIEF_DB_PATH.is_file():
        bg = BeliefGraph(db_path=DEFAULT_BELIEF_DB_PATH)
    else:
        return [], {"ledger_present": False, "checked_hypotheses": 0, "supported_matches": 0, "disproven_matches": 0}

    ranked = bg.rank_hypotheses(topic=topic or None, include_disproven=True, limit=100)
    if topic and not ranked:
        ranked = bg.rank_hypotheses(None, include_disproven=True, limit=100)

    needles: list[tuple[str, re.Pattern[str]]] = []
    seen_needles: set[str] = set()
    for sym in symbols:
        leaf = sym.rsplit(".", 1)[-1]
        for cand in ([sym, leaf] if leaf != sym and len(leaf) >= 4 else [sym]):
            low = cand.lower()
            if low not in seen_needles:
                seen_needles.add(low)
                needles.append((cand, re.compile(rf"(?<![A-Za-z0-9_]){re.escape(cand)}(?![A-Za-z0-9_])", re.IGNORECASE)))
    for claim in raw_claims:
        low = claim.lower()
        if low and low not in seen_needles:
            seen_needles.add(low)
            needles.append((claim, re.compile(re.escape(claim), re.IGNORECASE)))

    contradicted: list[dict[str, Any]] = []
    supported_count = 0
    seen_ids: set[str] = set()
    for hyp in ranked:
        haystack = f"{hyp.title} {hyp.statement} {hyp.falsification_reason}"
        matched_term = next((label for label, pat in needles if pat.search(haystack)), "")
        if not matched_term:
            continue
        if hyp.status == "supported":
            supported_count += 1
        elif hyp.status == "disproven" and hyp.id not in seen_ids:
            seen_ids.add(hyp.id)
            contradicted.append({
                "hypothesis_id": hyp.id, "topic": hyp.topic, "matched_term": matched_term,
                "statement": hyp.statement, "falsification_reason": hyp.falsification_reason,
                "confidence": round(float(hyp.confidence), 4),
            })
    contradicted.sort(key=lambda item: item["hypothesis_id"])
    return contradicted, {
        "ledger_present": True, "checked_hypotheses": len(ranked),
        "supported_matches": supported_count, "disproven_matches": len(contradicted),
    }


class ClaimVerifierInstrument:
    """Verifies code-generation claims against the AST call graph and belief ledger."""

    def __init__(
        self, workspace_root: Path, *, db_path: Path | None = None,
        belief_graph: BeliefGraph | None = None, belief_db_path: Path | str | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.db_path = db_path
        self.belief_graph = belief_graph
        self.belief_db_path = belief_db_path

    def verify_before_speak(
        self, *, code: str = "", claims: Sequence[str] | None = None, topic: str = "", strict: bool = True
    ) -> ClaimVerificationResult:
        symbols, raw_claims, syntax_error = _extract_claimed_symbols(code, claims)
        verified_syms, unverified_syms, ast_stats, graph_hits = _consult_code_graph(
            self.workspace_root, symbols, db_path=self.db_path
        )
        resolved_syms = sorted(set(verified_syms) | set(graph_hits.keys()))
        unresolved_syms = sorted(s for s in (set(symbols) | set(unverified_syms)) if s not in graph_hits)
        contradicted, belief_summary = _consult_belief_ledger(
            symbols, raw_claims, topic=topic,
            belief_graph=self.belief_graph, belief_db_path=self.belief_db_path,
        )
        if syntax_error:
            verdict, verified, reason = "blocked_syntax", False, f"Syntax error in generated code: {syntax_error}"
        elif contradicted:
            first = contradicted[0]
            detail = first["falsification_reason"] or first["statement"]
            verdict, verified = "blocked_contradicted", False
            reason = f"Claim '{first['matched_term']}' contradicted by belief ledger: {detail}"
        elif strict and unresolved_syms:
            verdict, verified = "blocked_unverified", False
            reason = f"Unverified symbol(s) not found in AST call graph: {', '.join(unresolved_syms[:8])}"
        else:
            verdict, verified = "verified", True
            reason = (
                f"Verified {len(resolved_syms)} symbol(s) via AST call graph and belief ledger."
                if resolved_syms else "No unverified symbols or belief contradictions detected."
            )
        return ClaimVerificationResult(
            verified=verified, verdict=verdict, claims_checked=len(symbols) + len(raw_claims),
            verified_symbols=tuple(resolved_syms), unverified_symbols=tuple(unresolved_syms),
            contradicted_claims=tuple(contradicted), ast_consulted=True, belief_ledger_consulted=True,
            ast_index_stats=ast_stats, graph_hits=graph_hits, belief_summary=belief_summary,
            syntax_error=syntax_error, reason=reason,
        )


def verify_before_speak(
    workspace_root: Path, *, code: str = "", claims: Sequence[str] | None = None, topic: str = "",
    db_path: Path | None = None, belief_graph: BeliefGraph | None = None,
    belief_db_path: Path | str | None = None, strict: bool = True,
) -> dict[str, Any]:
    """Run AST call-graph and belief-ledger preflight verification and return a dict summary."""
    return ClaimVerifierInstrument(
        workspace_root, db_path=db_path, belief_graph=belief_graph, belief_db_path=belief_db_path
    ).verify_before_speak(code=code, claims=claims, topic=topic, strict=strict).to_dict()
