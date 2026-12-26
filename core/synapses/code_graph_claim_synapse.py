"""AST call-graph reachability synapse wired into claim verification.

Queries ``CodeGraphIndex`` (without git subprocesses) so
``verify_draft_claims()`` can falsify claims about unreachable or dead symbols.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from core.tools.code_graph import CodeGraphIndex, module_name

if TYPE_CHECKING:
    from core.cognition.claim_verifier import ClaimFinding

_FENCED_RE = re.compile(r"```[\s\S]*?```")
_FORWARD_CALL_RE = re.compile(
    r"`([^`\n]+)`\s+(?:directly\s+|transitively\s+)?"
    r"(?:calls|invokes|reaches|triggers|executes|delegates\s+to|routes\s+to|dispatches\s+to)"
    r"\s+`([^`\n]+)`", re.IGNORECASE,
)
_REVERSE_CALL_RE = re.compile(
    r"`([^`\n]+)`\s+(?:is\s+)?(?:directly\s+|transitively\s+)?"
    r"(?:called\s+by|invoked\s+by|reachable\s+from|triggered\s+by|executed\s+by)"
    r"\s+`([^`\n]+)`", re.IGNORECASE,
)
_LIVE_CLAIM_RE = re.compile(
    r"`([^`\n]+)`\s+is\s+(?:actively\s+)?"
    r"(?:called|invoked|reachable|wired|executed|used\s+at\s+runtime)\b(?!\s+(?:by|from)\s+`)", re.IGNORECASE,
)


def _index_verified_symbols(verified_findings: tuple[ClaimFinding, ...] | list[ClaimFinding]) -> dict[str, tuple[str, str]]:
    """Map verified Python symbol names and leaf names to ``(rel_path, symbol)``."""
    cited: dict[str, tuple[str, str]] = {}
    for f in verified_findings:
        if f.path.endswith(".py") and f.symbol:
            cited.setdefault(f.symbol, (f.path, f.symbol))
            cited.setdefault(f.symbol.rsplit(".", 1)[-1], (f.path, f.symbol))
    return cited


def _normalize_symbol_ref(raw_ref: str, cited_map: dict[str, tuple[str, str]] | None = None) -> tuple[str, str]:
    """Normalize a backtick symbol ref into ``(target_qual_or_name, rel_path_hint)``."""
    ref = str(raw_ref or "").strip().removesuffix("()").strip()
    if not ref:
        return "", ""
    if "::" in ref:
        raw_path, sym = ref.split("::", 1)
    elif ":" in ref and not ref.startswith(":"):
        left, right = ref.rsplit(":", 1)
        if not (right and (right[0].isalpha() or right[0] == "_")):
            return ref, ""
        raw_path, sym = left, right
    else:
        if cited_map and ref in cited_map:
            rel_path, sym = cited_map[ref]
            mod = module_name(rel_path)
            return (f"{mod}.{sym}" if mod else sym), rel_path
        return ref, ""
    rel_path = raw_path.strip().replace("\\", "/").removeprefix("./")
    sym = sym.strip().removesuffix("()").strip()
    mod = module_name(rel_path) if rel_path.endswith(".py") else ""
    return (f"{mod}.{sym}" if (mod and sym) else (sym or mod)), rel_path


def _symbol_matches_reachable(
    callee_target: str, callee_rel: str, hop_map: dict[str, int], edges: list[dict[str, Any]],
) -> tuple[bool, int | None, str]:
    if not callee_target:
        return False, None, ""
    if callee_target in hop_map:
        return True, hop_map[callee_target], callee_target
    suffix = f".{callee_target}"
    rel_by_qual = {str(e["callee_qual"]): str(e.get("callee_rel") or "") for e in edges if e.get("callee_qual")}
    best_qual, best_hop = "", None
    for qual, hop in hop_map.items():
        if callee_rel and rel_by_qual.get(qual) and rel_by_qual[qual] != callee_rel:
            continue
        if (qual == callee_target or qual.endswith(suffix)) and (best_hop is None or hop < best_hop):
            best_qual, best_hop = qual, hop
    return (True, best_hop, best_qual) if best_hop is not None else (False, None, "")


def query_reachable_symbols(
    repo_root: str | Path, entry_symbol: str, *, max_hops: int = 5, limit: int = 100,
    db_path: Path | None = None, _index: CodeGraphIndex | None = None,
    _cited_map: dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Return AST call-graph symbols transitively reachable from ``entry_symbol``."""
    idx = _index if _index is not None else CodeGraphIndex(Path(repo_root).resolve(), db_path=db_path)
    if _index is None:
        idx.refresh(include_git=False)
    target, _ = _normalize_symbol_ref(entry_symbol, _cited_map)
    callees_res = idx.callees(target, max_hops=max_hops, limit=limit) if target else {"matches": [], "callees": [], "callee_files": []}
    hop_map: dict[str, int] = {}
    for edge in callees_res["callees"]:
        cqual, hop = edge.get("callee_qual"), int(edge.get("hop", 1))
        if cqual and (cqual not in hop_map or hop < hop_map[cqual]):
            hop_map[cqual] = hop
    return {
        "entry_symbol": entry_symbol, "normalized_target": target, "matched_defs": callees_res["matches"],
        "reachable_symbols": sorted(hop_map), "hop_map": hop_map, "edges": callees_res["callees"],
        "reachable_files": callees_res["callee_files"],
    }


def _extract_claims(stripped: str) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    directed, spans = [], []
    for m in _FORWARD_CALL_RE.finditer(stripped):
        directed.append((m.group(1).strip(), m.group(2).strip(), m.group(0).strip()))
        spans.append(m.span())
    for m in _REVERSE_CALL_RE.finditer(stripped):
        directed.append((m.group(2).strip(), m.group(1).strip(), m.group(0).strip()))
        spans.append(m.span())
    liveness = [
        (m.group(1).strip(), m.group(0).strip()) for m in _LIVE_CLAIM_RE.finditer(stripped)
        if not any(not (m.span()[1] <= ds or m.span()[0] >= de) for ds, de in spans)
    ]
    return directed, liveness


def check_claim_symbol_reachability(
    draft_text: str, repo_root: str | Path, *,
    verified_findings: tuple[ClaimFinding, ...] | list[ClaimFinding] = (),
    max_hops: int = 5, db_path: Path | None = None,
) -> list[ClaimFinding]:
    """Verify directed call-reachability and liveness claims against the AST call graph."""
    from core.cognition.claim_verifier import ClaimFinding

    stripped = _FENCED_RE.sub("", str(draft_text or ""))
    directed, liveness = _extract_claims(stripped)
    if not directed and not liveness:
        return []
    cited_map = _index_verified_symbols(verified_findings)
    root = Path(repo_root).resolve()
    idx = CodeGraphIndex(root, db_path=db_path)
    idx.refresh(include_git=False)
    results: list[ClaimFinding] = []
    seen: set[tuple[str, str]] = set()
    cache: dict[str, dict[str, Any]] = {}

    def _emit(f: ClaimFinding) -> None:
        if (f.kind, f.raw) not in seen:
            seen.add((f.kind, f.raw))
            results.append(f)

    for caller_raw, callee_raw, raw_claim in directed:
        reach = cache.setdefault(caller_raw, query_reachable_symbols(root, caller_raw, max_hops=max_hops, _index=idx, _cited_map=cited_map))
        callee_target, callee_rel = _normalize_symbol_ref(callee_raw, cited_map)
        ok, hop, resolved = _symbol_matches_reachable(callee_target, callee_rel, reach["hop_map"], reach["edges"])
        if ok:
            _emit(ClaimFinding("call_reachability", raw_claim, "verified", path=callee_rel, symbol=resolved or callee_target, reason=f"AST call path verified ({reach['normalized_target']} -> {resolved} in {hop} hop(s))."))
        else:
            _emit(ClaimFinding("unreachable_symbol", raw_claim, "falsified", path=callee_rel, symbol=callee_target, reason=f"No AST call path from '{reach['normalized_target']}' to '{callee_target}' within {max_hops} hop(s)."))
    for sym_raw, raw_claim in liveness:
        sym_target, sym_rel = _normalize_symbol_ref(sym_raw, cited_map)
        wc = idx.who_calls(sym_target, max_hops=1, limit=20) if sym_target else {"matches": [], "callers": []}
        if wc["matches"] and wc["callers"]:
            _emit(ClaimFinding("call_reachability", raw_claim, "verified", path=sym_rel or str(wc["matches"][0].get("rel_path") or ""), symbol=sym_target, reason=f"Symbol '{sym_target}' has {len(wc['callers'])} incoming AST call site(s)."))
        else:
            _emit(ClaimFinding("unreachable_symbol", raw_claim, "falsified", path=sym_rel, symbol=sym_target, reason=f"Symbol '{sym_target}' has no incoming AST callers (unreachable or dead)."))
    return results
