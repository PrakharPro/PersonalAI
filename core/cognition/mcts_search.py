"""Adaptive 3-gear execution-grounded MCTS search and compound autofix engine."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any

from core.belief_graph import BeliefGraph

_TRACE_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+)')
_EXC_TYPE_RE = re.compile(r"\b([A-Za-z_]\w*(?:Error|Exception))\b")
_FATAL_SYNTAX_EXCS = frozenset({"SyntaxError", "IndentationError", "ImportError", "ModuleNotFoundError"})
_TELEMETRY_LOCK = threading.RLock()
_RECENT_RUNS: deque[dict[str, Any]] = deque(maxlen=32)


@dataclass
class MCTSNode:
    node_id: int
    state: Any
    parent_id: int | None = None
    children: list[int] = field(default_factory=list)
    visits: int = 0
    total_reward: float = 0.0
    best_reward: float = 0.0
    depth: int = 0


def get_mcts_telemetry_snapshot() -> dict[str, Any]:
    """Return a thread-safe snapshot of recent adaptive MCTS runs."""
    with _TELEMETRY_LOCK:
        runs = list(_RECENT_RUNS)
    gear_counts = {"reflex": 0, "parallel_live": 0, "uct_background": 0}
    total_branches = total_nodes = 0
    for item in runs:
        g = str(item.get("gear") or "")
        if g in gear_counts:
            gear_counts[g] += 1
        total_branches += int(item.get("branches_evaluated") or 0)
        total_nodes += int(item.get("nodes_expanded") or 0)
    return {
        "total_runs": len(runs), "gear_counts": gear_counts,
        "total_branches_evaluated": total_branches, "total_nodes_expanded": total_nodes,
        "recent_runs": runs[-12:],
    }


def _safe_score(score_fn: Callable[[Any], float] | None, candidate: Any) -> float:
    if not callable(score_fn):
        return 0.0
    try:
        val = float(score_fn(candidate))
        return val if math.isfinite(val) else 0.0
    except Exception:
        return 0.0


def _uct_score(child: MCTSNode, parent_visits: int, exploration_c: float) -> float:
    if child.visits <= 0:
        return float("inf")
    return (child.total_reward / child.visits) + exploration_c * math.sqrt(math.log(max(1, parent_visits) + 1.0) / child.visits)


def _resolve_gear(calibrated_confidence: float, mode: str, gear: str | None) -> str:
    norm_mode = str(mode or "live").strip().lower()
    norm_gear = str(gear or "").strip().lower()
    if norm_mode == "background" or norm_gear in ("branch_and_critic", "uct_background", "background"):
        return "uct_background"
    if norm_gear in ("reflex", "fast"):
        return "reflex"
    if norm_gear in ("verify", "parallel_live", "hard"):
        return "parallel_live"
    return "reflex" if calibrated_confidence >= 0.75 else "parallel_live"


def _backpropagate(nodes: list[MCTSNode], node_id: int | None, reward: float) -> None:
    cur = node_id
    while cur is not None:
        node = nodes[cur]
        node.visits += 1
        node.total_reward += reward
        if reward > node.best_reward:
            node.best_reward = reward
        cur = node.parent_id


def run_adaptive_mcts(
    candidates: Sequence[Any],
    score_fn: Callable[[Any], float] | None = None,
    *,
    calibrated_confidence: float = 0.5,
    mode: str = "live",
    max_nodes: int | None = None,
    exploration_c: float = 1.414,
    expand_fn: Callable[[Any], Sequence[Any]] | None = None,
    gear: str | None = None,
) -> dict[str, Any]:
    """Run 3-gear adaptive search: reflex (0), parallel_live (3-4), or uct_background (8-12)."""
    t0 = time.perf_counter()
    pool = list(candidates)
    conf = max(0.0, min(1.0, float(calibrated_confidence)))
    norm_mode = str(mode or "live").strip().lower()
    active_gear = _resolve_gear(conf, norm_mode, gear)
    best: Any = pool[0] if pool else None
    best_score = 0.0
    branches_evaluated = nodes_expanded = 0
    tree_summary: list[dict[str, Any]] = []
    if active_gear == "parallel_live":
        branch_cap = 4 if max_nodes is None else max(3, min(4, int(max_nodes)))
        selected = pool[:branch_cap]
        if selected:
            with ThreadPoolExecutor(max_workers=min(4, max(1, len(selected)))) as ex:
                scores = list(ex.map(lambda c: _safe_score(score_fn, c), selected))
            best_idx = max(range(len(selected)), key=lambda i: (scores[i], -i))
            best, best_score = selected[best_idx], scores[best_idx]
            branches_evaluated = nodes_expanded = len(selected)
            tree_summary = [{"node_id": i, "depth": 1, "visits": 1, "mean_reward": round(scores[i], 4)} for i in range(len(selected))]
    elif active_gear == "uct_background":
        budget = max(8, min(12, int(max_nodes) if max_nodes is not None else 10))
        nodes: list[MCTSNode] = [MCTSNode(node_id=0, state=None, depth=0)]
        untried: dict[int, list[Any]] = {0: list(pool[:budget])}
        has_best = False
        while nodes_expanded < budget:
            cur_id = 0
            while not untried.get(cur_id) and nodes[cur_id].children:
                pv = max(1, nodes[cur_id].visits)
                cur_id = max(nodes[cur_id].children, key=lambda cid: (_uct_score(nodes[cid], pv, exploration_c), -cid))
            if not untried.get(cur_id):
                if expand_fn is not None and nodes[cur_id].state is not None:
                    try:
                        expanded = list(expand_fn(nodes[cur_id].state) or ())
                    except Exception:
                        expanded = []
                    if expanded:
                        untried[cur_id] = expanded
                if not untried.get(cur_id):
                    break
            cand = untried[cur_id].pop(0)
            child = MCTSNode(node_id=len(nodes), state=cand, parent_id=cur_id, depth=nodes[cur_id].depth + 1)
            nodes.append(child)
            nodes[cur_id].children.append(child.node_id)
            nodes_expanded += 1
            reward = _safe_score(score_fn, cand)
            _backpropagate(nodes, child.node_id, reward)
            if (not has_best) or reward > best_score:
                has_best, best, best_score = True, cand, reward
        branches_evaluated = nodes_expanded
        tree_summary = [{"node_id": n.node_id, "depth": n.depth, "visits": n.visits, "mean_reward": round(n.total_reward / n.visits, 4) if n.visits else 0.0} for n in nodes[1:]]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    result = {
        "ok": True, "gear": active_gear, "mode": norm_mode,
        "calibrated_confidence": round(conf, 4), "best": best, "best_score": round(best_score, 4),
        "branches_evaluated": branches_evaluated, "nodes_expanded": nodes_expanded,
        "elapsed_ms": round(elapsed_ms, 3), "tree_summary": tree_summary,
    }
    with _TELEMETRY_LOCK:
        _RECENT_RUNS.append({k: result[k] for k in ("gear", "mode", "calibrated_confidence", "branches_evaluated", "nodes_expanded", "best_score", "elapsed_ms")} | {"ts": time.time()})
    return result


def _parse_traceback_info(stderr: str, sandbox: Path) -> tuple[str, int, dict[str, set[int]]]:
    from core.cognition.autofix_synthesizer import _is_test_file
    text = str(stderr or "")
    excs = _EXC_TYPE_RE.findall(text)
    exc_type, test_line, suspects, root = (excs[-1] if excs else ""), 0, {}, sandbox.resolve()
    for raw_path, raw_line in _TRACE_FRAME_RE.findall(text):
        line_no = int(raw_line)
        try:
            p = Path(raw_path).resolve()
            rel = p.relative_to(root).as_posix() if p.is_relative_to(root) else Path(raw_path).name
            if not (root / rel).is_file():
                continue
        except OSError:
            continue
        if _is_test_file(rel):
            test_line = max(test_line, line_no)
        else:
            suspects.setdefault(rel, set()).add(line_no)
    return exc_type, test_line, suspects


def _compute_process_reward(run_res: dict[str, Any], parent_line: int, parent_exc: str, sandbox: Path) -> tuple[float, str, int, dict[str, set[int]]]:
    if run_res.get("passed"):
        return 1.0, "", parent_line + 100, {}
    if run_res.get("timed_out"):
        return 0.0, "TimeoutError", parent_line, {}
    exc, test_line, suspects = _parse_traceback_info(str(run_res.get("stderr") or run_res.get("stdout") or ""), sandbox)
    if exc in _FATAL_SYNTAX_EXCS:
        return 0.0, exc, test_line, suspects
    if test_line > parent_line:
        return min(0.85, 0.55 + 0.15 * (test_line - parent_line)), exc, test_line, suspects
    if exc and parent_exc and exc != parent_exc and test_line >= parent_line:
        return 0.45, exc, test_line, suspects
    return 0.05, exc, test_line, suspects


def _state_digest(files_state: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files_state):
        h.update(f"{rel}\0{files_state[rel]}\0".encode("utf-8", errors="ignore"))
    return h.hexdigest()


@dataclass
class _AutofixState:
    files_state: dict[str, str]
    steps: list[dict[str, Any]]
    exc_type: str
    test_line: int
    suspects: dict[str, set[int]]


def run_compound_autofix_search(
    repo_root: str | Path,
    traceback_text: str,
    test_cmd: Sequence[str] | str | None = None,
    belief_graph: BeliefGraph | None = None,
    *,
    max_depth: int = 3,
    max_nodes: int = 12,
    timeout_sec: float = 15.0,
    apply_fix: bool = False,
) -> dict[str, Any]:
    """Chain 2+ AST patches in a temp sandbox using assertion Process Rewards and UCT search."""
    from core.cognition.autofix_synthesizer import (
        _generate_candidates, _hash_files, _ignore_copy, _is_test_file,
        _remap_cmd_for_sandbox, _resolve_test_cmd, _run_test_cmd,
    )
    root, cmd = Path(repo_root).resolve(), _resolve_test_cmd(test_cmd)
    budget, depth_cap, nodes_expanded = max(4, int(max_nodes)), max(1, int(max_depth)), 0
    empty_res = {
        "ok": True, "fixed": False, "applied": False, "baseline_passed": False,
        "steps_applied": 0, "steps": [], "patched_files": [], "nodes_expanded": 0,
        "decoys_untouched": True, "process_rewards": [],
    }
    with tempfile.TemporaryDirectory(prefix="kiri_mcts_autofix_") as tmpdir:
        sandbox = Path(tmpdir) / "repo"
        shutil.copytree(root, sandbox, ignore=_ignore_copy)
        sandbox_cmd = _remap_cmd_for_sandbox(cmd, root, sandbox)
        all_py_rels = [p.relative_to(sandbox).as_posix() for p in sandbox.rglob("*.py") if p.is_file() and not _is_test_file(p.relative_to(sandbox).as_posix())]
        orig_sources = {r: (sandbox / r).read_text(encoding="utf-8", errors="replace") for r in all_py_rels}
        before_hashes = _hash_files(sandbox, all_py_rels)
        base_run = _run_test_cmd(sandbox_cmd, sandbox, timeout_sec)
        if base_run["passed"]:
            return {**empty_res, "fixed": True, "baseline_passed": True}
        base_err = str(base_run.get("stderr") or base_run.get("stdout") or traceback_text or "")
        exc0, line0, suspects0 = _parse_traceback_info(base_err, sandbox)
        nodes: list[MCTSNode] = [MCTSNode(node_id=0, state=_AutofixState({}, [], exc0, line0, suspects0), depth=0)]
        frontier, seen_states, modified_ever = [0], {_state_digest({})}, set()

        def _restore(fstate: dict[str, str]) -> None:
            for r in modified_ever:
                if r not in fstate and r in orig_sources:
                    (sandbox / r).write_text(orig_sources[r], encoding="utf-8")
            for r, src in fstate.items():
                (sandbox / r).write_text(src, encoding="utf-8")
                modified_ever.add(r)

        while frontier and nodes_expanded < budget:
            cur_id = max(frontier, key=lambda nid: (nodes[nid].best_reward, _uct_score(nodes[nid], max(1, nodes[nodes[nid].parent_id or 0].visits), 1.414), -nid))
            frontier.remove(cur_id)
            cur_node, cur_state = nodes[cur_id], nodes[cur_id].state
            if cur_node.depth >= depth_cap:
                continue
            _restore(cur_state.files_state)
            target_rels = [r for r in cur_state.suspects if r in orig_sources] or [r for r in all_py_rels if Path(r).name in base_err or r in traceback_text]
            for rel in target_rels:
                if nodes_expanded >= budget:
                    break
                cands = _generate_candidates(sandbox / rel, rel, cur_state.exc_type, (), cur_state.suspects.get(rel, set()))
                for cand in cands:
                    if nodes_expanded >= budget:
                        break
                    next_files = {**cur_state.files_state, rel: cand["patched_source"]}
                    digest = _state_digest(next_files)
                    if digest in seen_states:
                        continue
                    seen_states.add(digest)
                    (sandbox / rel).write_text(cand["patched_source"], encoding="utf-8")
                    modified_ever.add(rel)
                    run_res = _run_test_cmd(sandbox_cmd, sandbox, timeout_sec)
                    nodes_expanded += 1
                    reward, next_exc, next_line, next_suspects = _compute_process_reward(run_res, cur_state.test_line, cur_state.exc_type, sandbox)
                    next_steps = [*cur_state.steps, {"rel_path": rel, "strategy": cand["strategy"], "line": int(cand["line"]), "exc_before": cur_state.exc_type, "exc_after": next_exc, "process_reward": round(reward, 4), "passed": bool(run_res["passed"])}]
                    if run_res["passed"]:
                        _restore(next_files)
                        patched_files = sorted(next_files)
                        untouched = [r for r in all_py_rels if r not in next_files]
                        decoys_ok = all(before_hashes.get(r) == _hash_files(sandbox, untouched).get(r) for r in untouched)
                        if belief_graph is not None:
                            hyp = belief_graph.add_hypothesis("autofix:compound_mcts", f"Compound {len(next_steps)}-step fix across {patched_files} resolved failure.", title=f"mcts_autofix:{','.join(patched_files)}", prior=0.6, metadata={"patched_files": patched_files, "steps": len(next_steps)})
                            belief_graph.record_evidence(hyp.id, polarity="support", weight=1.5, summary=f"Verified PASS after {len(next_steps)} chained edit(s) in {nodes_expanded} node(s).", source="mcts_compound_autofix")
                        applied = False
                        if apply_fix:
                            backups = {r: (root / r).read_text(encoding="utf-8", errors="replace") for r in patched_files}
                            for r, src in next_files.items():
                                (root / r).write_text(src, encoding="utf-8")
                            if _run_test_cmd(cmd, root, timeout_sec)["passed"]:
                                applied = True
                            else:
                                for r, src in backups.items():
                                    (root / r).write_text(src, encoding="utf-8")
                        return {"ok": True, "fixed": True, "applied": applied, "baseline_passed": False, "steps_applied": len(next_steps), "steps": next_steps, "patched_files": patched_files, "nodes_expanded": nodes_expanded, "decoys_untouched": decoys_ok, "process_rewards": [s["process_reward"] for s in next_steps]}
                    (sandbox / rel).write_text(cur_state.files_state.get(rel, orig_sources[rel]), encoding="utf-8")
                    if reward >= 0.40 and cur_node.depth + 1 < depth_cap:
                        child = MCTSNode(node_id=len(nodes), state=_AutofixState(next_files, next_steps, next_exc, next_line, next_suspects or cur_state.suspects), parent_id=cur_id, depth=cur_node.depth + 1)
                        nodes.append(child)
                        cur_node.children.append(child.node_id)
                        frontier.append(child.node_id)
                        _backpropagate(nodes, child.node_id, reward)
                    else:
                        _backpropagate(nodes, cur_id, reward)
    return {**empty_res, "nodes_expanded": nodes_expanded}
