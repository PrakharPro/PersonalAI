"""Failure-autopsy AST call-graph and BeliefGraph ledger synapse."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
import re
import time
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.belief_ledger_synapse import (
    ASTCallEdge,
    BeliefLedgerSynapse,
    extract_ast_call_edges,
)

__all__ = [
    "ASTCallEdge",
    "FailureAutopsyLedgerSynapse",
    "extract_traceback_call_edges",
    "record_autopsy_evidence",
]

_TB_FRAME_RE = re.compile(
    r'File\s+"([^"]+\.py)",\s+line\s+(\d+),\s+in\s+([A-Za-z0-9_<>]+)',
)
_PY_PATH_RE = re.compile(r"\b([A-Za-z0-9_./\\-]+\.py)\b")


def _norm_topic(topic: str) -> str:
    return " ".join(str(topic or "").split()).strip() or "failure_autopsy"


def _edge_id(
    topic: str,
    hypothesis_id: str,
    caller: str,
    callee: str,
    source_file: str,
    line_no: int,
) -> str:
    raw = f"{topic}|{hypothesis_id}|{caller}|{callee}|{source_file}|{line_no}"
    return f"ast_{hashlib.sha1(raw.encode('utf-8', errors='replace')).hexdigest()[:16]}"


def _rule_field(rule: Any, key: str, default: Any = "") -> Any:
    if isinstance(rule, Mapping):
        return rule.get(key, default)
    return getattr(rule, key, default)


def _resolve_file(raw_path: str, workspace_root: Path | None) -> tuple[Path | None, str]:
    clean = str(raw_path or "").strip().replace("\\", "/")
    if not clean.endswith(".py"):
        return None, clean
    p = Path(clean)
    if p.is_absolute():
        if p.is_file():
            if workspace_root is not None:
                try:
                    return p, p.resolve().relative_to(workspace_root.resolve()).as_posix()
                except ValueError:
                    return p, clean
            return p, clean
        return None, clean
    if workspace_root is not None:
        cand = (workspace_root / clean).resolve(strict=False)
        if cand.is_file():
            try:
                return cand, cand.relative_to(workspace_root.resolve()).as_posix()
            except ValueError:
                return cand, clean
    return None, clean


def extract_traceback_call_edges(
    text: str,
    *,
    workspace_root: Path | str | None = None,
    max_edges: int = 32,
) -> list[dict[str, Any]]:
    """Parse Python traceback frames and referenced files into AST/call-graph edge dicts."""
    body = str(text or "")
    if not body.strip():
        return []
    root = Path(workspace_root) if workspace_root is not None else None
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, int]] = set()
    cap = max(1, int(max_edges))

    frames = _TB_FRAME_RE.findall(body)
    for idx in range(len(frames) - 1):
        src_file, line_str, caller = frames[idx]
        _next_file, _next_line, callee = frames[idx + 1]
        fpath, rel = _resolve_file(src_file, root)
        ln = max(0, int(line_str))
        key = (caller, callee, rel, ln)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            {
                "caller": caller,
                "callee": callee,
                "source_file": rel,
                "line_no": ln,
                "relation": "traceback_calls",
                "grounded": fpath is not None,
            }
        )
        if len(edges) >= cap:
            return edges

    if "```" in body or "def " in body:
        snip = extract_ast_call_edges(source_text=body, rel_path="<autopsy>", max_edges=cap)
        for item in snip.get("edges") or ():
            key = (item["caller"], item["callee"], item["source_file"], int(item["line_no"]))
            if key not in seen:
                seen.add(key)
                edges.append({**item, "relation": "calls"})
                if len(edges) >= cap:
                    return edges

    checked_files: set[Path] = set()
    for raw_ref in _PY_PATH_RE.findall(body):
        fpath, rel = _resolve_file(raw_ref, root)
        if fpath is None or fpath in checked_files:
            continue
        checked_files.add(fpath)
        f_res = extract_ast_call_edges(file_path=fpath, rel_path=rel, max_edges=max(1, cap - len(edges)))
        for item in f_res.get("edges") or ():
            key = (item["caller"], item["callee"], item["source_file"], int(item["line_no"]))
            if key not in seen:
                seen.add(key)
                edges.append({**item, "relation": "calls"})
                if len(edges) >= cap:
                    return edges
    return edges


def _collect_text_blobs(
    *,
    active_rules: Sequence[Any],
    pruned_rules: Sequence[Any],
    tool_errors: Sequence[Any],
    tool_traces: Sequence[Any],
    prompt_text: str,
) -> list[str]:
    blobs: list[str] = []
    if prompt_text:
        blobs.append(str(prompt_text))
    for err in tool_errors:
        if isinstance(err, Mapping):
            blobs.extend(
                str(err.get(k) or "")
                for k in ("error", "message", "stderr", "output", "traceback")
                if err.get(k)
            )
        elif err:
            blobs.append(str(err))
    for trace in tool_traces:
        if isinstance(trace, Mapping):
            blobs.extend(
                str(trace.get(k) or "")
                for k in ("error", "output", "stderr", "code", "tool")
                if trace.get(k)
            )
        elif trace:
            blobs.append(str(trace))
    for rule in (*active_rules, *pruned_rules):
        samples = _rule_field(rule, "raw_samples", ())
        if isinstance(samples, Sequence) and not isinstance(samples, (str, bytes)):
            blobs.extend(str(s) for s in samples if s)
        directive = str(_rule_field(rule, "avoidance_directive", "") or "")
        if directive:
            blobs.append(directive)
    return blobs


class FailureAutopsyLedgerSynapse:
    """Emit AST call-graph edges and BeliefGraph evidence for failure autopsy post-mortems."""

    def __init__(
        self,
        *,
        belief_graph: BeliefGraph | None = None,
        db_path: Path | str | None = None,
        workspace_root: Path | str | None = None,
    ) -> None:
        self._workspace_root = Path(workspace_root) if workspace_root is not None else None
        self._persist = belief_graph is not None or db_path is not None
        if self._persist:
            if belief_graph is not None:
                self._belief_graph: BeliefGraph | None = belief_graph
            else:
                self._belief_graph = BeliefGraph(db_path=Path(db_path))  # type: ignore[arg-type]
            self._ledger: BeliefLedgerSynapse | None = BeliefLedgerSynapse(belief_graph=self._belief_graph)
        else:
            self._belief_graph = None
            self._ledger = None

    def record_autopsy_evidence(
        self,
        *,
        active_rules: Sequence[Any] = (),
        pruned_rules: Sequence[Any] = (),
        tool_errors: Sequence[Any] = (),
        tool_traces: Sequence[Any] = (),
        prompt_text: str = "",
        topic: str = "",
        workspace_root: Path | str | None = None,
    ) -> dict[str, Any]:
        eff_topic = _norm_topic(topic)
        ws = Path(workspace_root) if workspace_root is not None else self._workspace_root
        blobs = _collect_text_blobs(
            active_rules=active_rules,
            pruned_rules=pruned_rules,
            tool_errors=tool_errors,
            tool_traces=tool_traces,
            prompt_text=prompt_text,
        )
        raw_edges: list[dict[str, Any]] = []
        seen_raw: set[tuple[str, str, str, int]] = set()
        for blob in blobs:
            for item in extract_traceback_call_edges(blob, workspace_root=ws, max_edges=20):
                key = (item["caller"], item["callee"], item["source_file"], int(item["line_no"]))
                if key not in seen_raw:
                    seen_raw.add(key)
                    raw_edges.append(item)

        now = time.time()
        hypothesis_ids: list[str] = []
        belief_updates: list[dict[str, Any]] = []
        edge_dicts: list[dict[str, Any]] = []
        evidence_count = 0

        primary_hid = f"hyp_{hashlib.sha1(eff_topic.encode('utf-8')).hexdigest()[:8]}"
        if self._persist and self._belief_graph is not None and self._ledger is not None:
            for rule in (*active_rules, *pruned_rules):
                rid = str(_rule_field(rule, "rule_id", "") or "").strip()
                if not rid:
                    continue
                is_pruned = rule in pruned_rules or bool(_rule_field(rule, "overbroad", False))
                verified = bool(_rule_field(rule, "verified", False))
                tool_name = str(_rule_field(rule, "tool_name", "tool") or "tool")
                err_type = str(_rule_field(rule, "error_type", "ToolError") or "ToolError")
                directive = str(_rule_field(rule, "avoidance_directive", "") or f"Avoid {err_type} in {tool_name}")
                hid = f"hyp_{rid}"
                if self._belief_graph.get_hypothesis(hid) is None:
                    self._belief_graph.add_hypothesis(
                        eff_topic,
                        directive[:240],
                        title=f"{tool_name}/{err_type}",
                        hypothesis_id=hid,
                        metadata={"rule_id": rid, "tool_name": tool_name, "error_type": err_type},
                    )
                polarity = "refute" if is_pruned else "support"
                weight = 0.8 if is_pruned else (0.75 if verified else 0.45)
                updated = self._belief_graph.record_evidence(
                    hid,
                    polarity=polarity,
                    weight=weight,
                    source="failure_autopsy",
                    summary=f"Autopsy post-mortem ({'pruned' if is_pruned else 'active'}) for {rid}.",
                    is_falsifier=bool(is_pruned and _rule_field(rule, "overbroad", False)),
                )
                hypothesis_ids.append(hid)
                evidence_count += 1
                belief_updates.append(updated.to_dict())
            target_hid = hypothesis_ids[0] if hypothesis_ids else primary_hid
            for item in raw_edges[:30]:
                res = self._ledger.register_hypothesis_edge(
                    topic=eff_topic,
                    hypothesis_id=target_hid,
                    caller=item["caller"],
                    callee=item["callee"],
                    source_file=item["source_file"],
                    line_no=int(item["line_no"]),
                    relation=str(item.get("relation") or "calls"),
                    workspace_root=ws,
                    record_evidence=False,
                )
                edge_dicts.extend(res.get("edges") or ())
        else:
            target_hid = primary_hid
            for item in raw_edges[:30]:
                c_val, e_val = str(item["caller"]), str(item["callee"])
                src, ln = str(item["source_file"]), int(item["line_no"])
                grounded = bool(item.get("grounded", False))
                edge_dicts.append(
                    ASTCallEdge(
                        edge_id=_edge_id(eff_topic, target_hid, c_val, e_val, src, ln),
                        topic=eff_topic,
                        hypothesis_id=target_hid,
                        caller=c_val,
                        callee=e_val,
                        source_file=src,
                        line_no=ln,
                        relation=str(item.get("relation") or "calls"),
                        grounded=grounded,
                        confidence=0.85 if grounded else 0.55,
                        created_at=now,
                    ).to_dict()
                )

        return {
            "ok": True,
            "topic": eff_topic,
            "persisted": self._persist,
            "hypotheses_recorded": len(hypothesis_ids),
            "hypothesis_ids": hypothesis_ids,
            "evidence_recorded": evidence_count,
            "edges_recorded": len(edge_dicts),
            "grounded_edges": sum(1 for e in edge_dicts if e.get("grounded")),
            "ast_edges": edge_dicts,
            "belief_updates": belief_updates,
        }


def record_autopsy_evidence(
    *,
    active_rules: Sequence[Any] = (),
    pruned_rules: Sequence[Any] = (),
    tool_errors: Sequence[Any] = (),
    tool_traces: Sequence[Any] = (),
    prompt_text: str = "",
    topic: str = "",
    belief_graph: BeliefGraph | None = None,
    db_path: Path | str | None = None,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Emit AST call-graph edges and optionally persist BeliefGraph evidence for an autopsy run."""
    synapse = FailureAutopsyLedgerSynapse(
        belief_graph=belief_graph,
        db_path=db_path,
        workspace_root=workspace_root,
    )
    return synapse.record_autopsy_evidence(
        active_rules=active_rules,
        pruned_rules=pruned_rules,
        tool_errors=tool_errors,
        tool_traces=tool_traces,
        prompt_text=prompt_text,
        topic=topic,
        workspace_root=workspace_root,
    )
