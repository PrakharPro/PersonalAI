from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

_JANITOR_BOILERPLATE_RE = re.compile(
    r"\b(?:"
    r"input\s+validation|type\s+safety|isinstance|none\s+guard|unused\s+import|dead\s+import"
    r"|validation\s+gap|validation\s+hardening|defensive\s+check|boundary\s+validation"
    r"|parameter\s+validation|type\s+hint|nan/inf\s+guard|bool\s+guard"
    r")\b",
    flags=re.IGNORECASE,
)

_HIGH_IMPACT_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"shell=true|command\s+injection|path\s+traversal|race\s+condition|deadlock|memory\s+leak"
    r"|crash|traceback|exception|timeout|latency|speed|faster|cache|token\s+sav"
    r"|rag|retrieval|embedding|steward|user\s+twin|behavioral|distill|auto[- ]workspace"
    r"|proactive|automation|skill\s+synth|foresight|arena|vulnerable|benchmark|eval"
    r"|capability|workflow|feature|briefing|triage|medic|port\s+collision|ui\s+|workbench"
    r")\b",
    flags=re.IGNORECASE,
)


def evaluate_proposal_impact(
    proposal: Any,
    *,
    has_telemetry_evidence: bool = False,
    explicit_user_goal: str = "",
) -> dict[str, Any]:
    """Filter out speculative boilerplate/input-validation sweeps unless backed by evidence or capability value."""
    if isinstance(proposal, Mapping):
        backlog_id = proposal.get("backlog_id")
        title = str(proposal.get("title") or "")
        problem = str(proposal.get("problem_statement") or "")
        user_val = str(proposal.get("user_value") or "")
        arch = str(proposal.get("proposed_architecture") or "")
    else:
        backlog_id = getattr(proposal, "backlog_id", None)
        title = str(getattr(proposal, "title", "") or "")
        problem = str(getattr(proposal, "problem_statement", "") or "")
        user_val = str(getattr(proposal, "user_value", "") or "")
        arch = str(getattr(proposal, "proposed_architecture", "") or "")

    if backlog_id is not None:
        return {
            "accepted": True,
            "category": "backlog_backed",
            "reason": f"Backed by prioritized RSI backlog item #{backlog_id}.",
        }

    # If the user explicitly asked for validation/type-safety work, respect their direct goal.
    if explicit_user_goal and _JANITOR_BOILERPLATE_RE.search(explicit_user_goal):
        return {
            "accepted": True,
            "category": "explicit_user_request",
            "reason": "Explicitly requested in user goal.",
        }

    blob = f"{title}\n{problem}\n{user_val}\n{arch}"
    has_high_impact = bool(_HIGH_IMPACT_SIGNAL_RE.search(blob))
    is_janitor = bool(_JANITOR_BOILERPLATE_RE.search(f"{title}\n{problem}"))

    if has_high_impact:
        return {
            "accepted": True,
            "category": "capability_or_real_defect",
            "reason": "Targets measurable capability, latency, workflow, security, or concrete defect.",
        }

    if is_janitor and not has_telemetry_evidence:
        return {
            "accepted": False,
            "category": "boilerplate_janitor",
            "reason": (
                "Rejected speculative input-validation/type-safety/dead-import sweep without backlog item, "
                "runtime crash evidence, or measurable capability/latency gain."
            ),
        }

    return {
        "accepted": True,
        "category": "evidence_bugfix" if has_telemetry_evidence else "general_upgrade",
        "reason": "Accepted for verification.",
    }


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def compute_capability_scorecard(
    *,
    memory: Any = None,
    indexer: Any = None,
    user_twin: Any = None,
    steward_engine: Any = None,
    token_optimizer: Any = None,
    data_dir: Path | str | None = None,
    tool_failures_7d: int | None = None,
) -> dict[str, Any]:
    """Compute a deterministic, 0-LLM Capability & Intelligence Scorecard to steer RSI toward real gains."""
    d_dir = Path(data_dir) if data_dir is not None else (PROJECT_ROOT / "data")

    # 1. Knowledge RAG coverage
    rag_chunks = 0
    rag_files = 0
    if indexer is not None and hasattr(indexer, "get_status"):
        try:
            st = indexer.get_status() or {}
            rag_chunks = int(st.get("total_chunks") or 0)
            rag_files = int(st.get("total_files") or 0)
        except Exception:
            pass

    # 2. User Twin behavioral learning
    twin_rules = 0
    twin_survival = 1.0
    if user_twin is not None and hasattr(user_twin, "get_status"):
        try:
            ust = user_twin.get_status() or {}
            twin_rules = len(ust.get("rules") or [])
            twin_survival = float(ust.get("survival_rate", 1.0) or 1.0)
        except Exception:
            pass
    else:
        raw_ut = _read_json_safe(d_dir / "user_twin.json")
        if raw_ut:
            twin_rules = len(raw_ut.get("rules") or []) if isinstance(raw_ut.get("rules"), list) else 0
            st_u = raw_ut.get("stats") if isinstance(raw_ut.get("stats"), Mapping) else {}
            wins = int(st_u.get("clean_wins") or 0)
            corrs = int(st_u.get("user_corrections") or 0)
            twin_survival = round(wins / float(wins + corrs), 3) if (wins + corrs) > 0 else 1.0

    # 3. Steward proactive OS handling
    steward_handled = 0
    steward_approved = 0
    steward_dismissed = 0
    steward_workspace_syncs = 0
    if steward_engine is not None and hasattr(steward_engine, "get_status"):
        try:
            sst = steward_engine.get_status() or {}
            s_stats = sst.get("stats") or {}
            steward_handled = len(sst.get("ledger") or [])
            steward_approved = int(s_stats.get("proposals_approved") or 0)
            steward_dismissed = int(s_stats.get("proposals_dismissed") or 0)
            steward_workspace_syncs = int(s_stats.get("workspace_auto_syncs") or 0)
        except Exception:
            pass
    else:
        raw_st = _read_json_safe(d_dir / "steward_state.json")
        if raw_st:
            s_stats = raw_st.get("stats") if isinstance(raw_st.get("stats"), Mapping) else {}
            steward_handled = len(raw_st.get("ledger") or []) if isinstance(raw_st.get("ledger"), list) else 0
            steward_approved = int(s_stats.get("proposals_approved") or 0)
            steward_dismissed = int(s_stats.get("proposals_dismissed") or 0)
            steward_workspace_syncs = int(s_stats.get("workspace_auto_syncs") or 0)

    # 4. Token efficiency
    tokens_saved = 0
    turns_routed = 0
    if token_optimizer is not None and hasattr(token_optimizer, "get_stats"):
        try:
            tst = token_optimizer.get_stats() or {}
            turns_routed = int(tst.get("turns_routed") or 0)
            tokens_saved = (
                int(tst.get("tokens_saved_routing") or 0)
                + int(tst.get("tokens_saved_schemas") or 0)
                + int(tst.get("tokens_saved_compression") or 0)
            )
        except Exception:
            pass
    else:
        raw_to = _read_json_safe(d_dir / "token_optimizer.json")
        t_st = raw_to.get("stats") if isinstance(raw_to.get("stats"), Mapping) else {}
        turns_routed = int(t_st.get("turns_routed") or 0)
        tokens_saved = (
            int(t_st.get("tokens_saved_routing") or 0)
            + int(t_st.get("tokens_saved_schemas") or 0)
            + int(t_st.get("tokens_saved_compression") or 0)
        )

    # 5. Open RSI backlog pressure
    open_backlog_count = 0
    open_p8_count = 0
    if memory is not None and hasattr(memory, "list_rsi_backlog"):
        try:
            items = memory.list_rsi_backlog(status="open", limit=30) or []
            open_backlog_count = len(items)
            open_p8_count = sum(1 for it in items if int(it.get("priority") or 0) >= 8)
        except Exception:
            pass

    failures_7d = int(tool_failures_7d or 0)

    # Identify concrete, non-boilerplate capability bottlenecks
    bottlenecks: list[str] = []
    if open_p8_count > 0:
        bottlenecks.append(f"{open_p8_count} high-priority (P8+) RSI backlog item(s) waiting for execution")
    if twin_rules == 0:
        bottlenecks.append("User Twin has 0 learned behavioral rules — personalize from recall/chat/steward feedback")
    if twin_survival < 0.85:
        bottlenecks.append(f"User Twin first-shot survival rate is {twin_survival:.0%} — diagnose recurring friction")
    if rag_chunks == 0 and indexer is not None:
        bottlenecks.append("Self-RAG knowledge index has 0 chunks")
    if steward_handled < 2:
        bottlenecks.append("Steward has low proactive OS coverage (<2 handled actions) — expand ambient reflexes")
    if failures_7d >= 3:
        bottlenecks.append(f"{failures_7d} runtime tool failure(s) logged in last 7 days")

    # Composite 0..100 capability score
    score = 45
    if rag_chunks > 0 or indexer is None:
        score += 15
    score += min(15, twin_rules * 3)
    score += int(round(max(0.0, min(1.0, twin_survival)) * 10))
    score += min(10, steward_handled * 2)
    if failures_7d == 0:
        score += 5
    if open_p8_count > 0:
        score -= min(10, open_p8_count * 3)
    score = max(0, min(100, score))

    return {
        "capability_score": score,
        "rag_chunks": rag_chunks,
        "rag_files": rag_files,
        "user_twin_rules": twin_rules,
        "user_twin_survival_rate": twin_survival,
        "steward_handled_count": steward_handled,
        "steward_approved": steward_approved,
        "steward_dismissed": steward_dismissed,
        "steward_workspace_syncs": steward_workspace_syncs,
        "turns_routed": turns_routed,
        "tokens_saved_total": tokens_saved,
        "open_backlog_count": open_backlog_count,
        "open_p8_backlog_count": open_p8_count,
        "tool_failures_7d": failures_7d,
        "bottlenecks": bottlenecks,
    }
