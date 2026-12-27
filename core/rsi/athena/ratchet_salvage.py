"""Green-Commit Ratchet state tracker & partial-salvage rollback engine for bundled RSI runs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import copy
from pathlib import Path
import re
from typing import Any

from core.rsi.analyzer import RSIProposal
from core.rsi.config import run_git_sync, sanitize_rsi_text

_RATCHET_RE = re.compile(r"rsi-ratchet\((\d+)/(\d+)\)", re.IGNORECASE)
_BACKLOG_TAG_RE = re.compile(r"\[backlog:#(\d+)\]", re.IGNORECASE)


def slice_bundled_proposal(proposal: RSIProposal, *, kept_count: int) -> RSIProposal:
    """Slice a `k`-step bundled proposal down to its salvaged `1..kept_count` green prefix."""
    bmeta = copy.deepcopy(proposal.bundle) if isinstance(proposal.bundle, Mapping) else {}
    raw_steps = list(bmeta.get("steps") or ())
    m = max(1, min(int(kept_count), len(raw_steps) or 1))
    if not raw_steps or m >= len(raw_steps):
        return proposal

    kept_steps = raw_steps[:m]
    kept_files: list[str] = []
    kept_criteria: list[str] = []
    kept_bids: list[int] = []
    for idx, st in enumerate(raw_steps, 1):
        st["status"] = "salvaged" if idx <= m else "requeued"
        if idx <= m:
            if st.get("backlog_id"):
                kept_bids.append(int(st["backlog_id"]))
            for f in st.get("files_in_scope") or ():
                if f not in kept_files:
                    kept_files.append(str(f))
            for ac in (st.get("acceptance_criteria") or ())[:3]:
                if ac not in kept_criteria:
                    kept_criteria.append(str(ac))

    bmeta["salvaged_count"] = m
    bmeta["steps"] = raw_steps
    salvaged_titles = " + ".join(str(s.get("title") or "")[:34] for s in kept_steps)
    new_title = sanitize_rsi_text(f"[Salvaged {m}/{len(raw_steps)}] {salvaged_titles}", max_len=136, single_line=True)
    return RSIProposal(
        slug=proposal.slug,
        title=new_title,
        problem_statement="\n\n".join(str(s.get("problem_statement") or "") for s in kept_steps) or proposal.problem_statement,
        user_value=proposal.user_value,
        proposed_architecture="\n\n".join(str(s.get("proposed_architecture") or "") for s in kept_steps) or proposal.proposed_architecture,
        files_in_scope=tuple(kept_files) or proposal.files_in_scope,
        acceptance_criteria=tuple(kept_criteria) or proposal.acceptance_criteria,
        touches_overlay=any(f.lower() == "ui/overlay.py" for f in kept_files),
        backlog_id=kept_bids[0] if kept_bids else proposal.backlog_id,
        entry_point_wiring=" | ".join(str(s.get("entry_point_wiring") or "") for s in kept_steps if s.get("entry_point_wiring"))[:880],
        backlog_ids=tuple(kept_bids),
        bundle=bmeta,
    )


def inspect_worktree_ratchet_state(
    wt_path: Path,
    base_sha: str,
    bundle_meta: Mapping[str, Any] | None,
    *,
    finished_status: str = "",
) -> dict[str, Any] | None:
    """Inspect `base_sha..HEAD` ratchet commits in `wt_path` to update live `[✓ i/k]` checklist states."""
    if not isinstance(bundle_meta, Mapping) or not bundle_meta.get("steps"):
        return None
    out = copy.deepcopy(dict(bundle_meta))
    steps = list(out.get("steps") or ())
    commits: list[tuple[str, str]] = []
    if wt_path.is_dir() and base_sha:
        proc = run_git_sync(
            wt_path,
            ["log", "--reverse", "--no-merges", "--format=%H|%s", f"{base_sha}..HEAD"],
            timeout_s=8.0,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                if "|" in line:
                    sha, subj = line.split("|", 1)
                    commits.append((sha.strip(), subj.strip()))

    done_indices: set[int] = set()
    for idx_pos, (sha, subj) in enumerate(commits, 1):
        m_rat = _RATCHET_RE.search(subj)
        m_bid = _BACKLOG_TAG_RE.search(subj)
        matched = False
        if m_bid:
            t_bid = int(m_bid.group(1))
            for st in steps:
                if st.get("backlog_id") == t_bid:
                    st["commit_sha"] = sha[:12]
                    done_indices.add(int(st["index"]))
                    matched = True
        if not matched and m_rat:
            r_idx = int(m_rat.group(1))
            if 1 <= r_idx <= len(steps):
                steps[r_idx - 1]["commit_sha"] = sha[:12]
                done_indices.add(r_idx)
                matched = True
        if not matched and idx_pos <= len(steps) and "rsi-ratchet" in subj.lower():
            steps[idx_pos - 1]["commit_sha"] = sha[:12]
            done_indices.add(idx_pos)

    fin = finished_status.strip().lower()
    active_assigned = False
    for st in steps:
        s_idx = int(st.get("index") or 1)
        if st.get("status") in ("salvaged", "requeued"):
            continue
        if fin == "merged":
            st["status"] = "done"
        elif s_idx in done_indices:
            st["status"] = "done"
        elif fin in ("failed", "rejected", "cancelled"):
            st["status"] = "failed" if not active_assigned else "pending"
            active_assigned = True
        elif not active_assigned:
            st["status"] = "in_progress"
            active_assigned = True
        else:
            st["status"] = "pending"
    out["steps"] = steps
    out["ratcheted_count"] = len(done_indices)
    return out


async def salvage_green_ratchet_prefix(
    wt_path: Path,
    *,
    base_sha: str,
    proposal: RSIProposal,
    verify_fn: Callable[[Path, str], Awaitable[Any]],
    review_fn: Callable[[Path, RSIProposal, int], Awaitable[Any]],
    relink_fn: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Walk intermediate `rsi-ratchet` commits newest-to-oldest to salvage verified green sub-upgrades."""
    k = proposal.bundle_size
    if k < 2 or not wt_path.is_dir() or not base_sha:
        return {"salvaged": False}

    st_proc = run_git_sync(wt_path, ["status", "--porcelain"], timeout_s=10.0)
    was_dirty = bool(st_proc.returncode == 0 and (st_proc.stdout or "").strip())
    log_proc = run_git_sync(
        wt_path,
        ["log", "--reverse", "--no-merges", "--format=%H|%s", f"{base_sha}..HEAD"],
        timeout_s=10.0,
    )
    if log_proc.returncode != 0:
        return {"salvaged": False}
    commits = [tuple(ln.split("|", 1)) for ln in (log_proc.stdout or "").splitlines() if "|" in ln]
    if not commits:
        return {"salvaged": False}

    candidates: list[tuple[str, int]] = []
    for pos, (sha, subj) in enumerate(commits, 1):
        m_rat = _RATCHET_RE.search(subj)
        step_n = int(m_rat.group(1)) if m_rat else pos
        if 1 <= step_n < k:
            candidates.append((sha.strip(), step_n))
    if not was_dirty and commits and candidates and candidates[-1][0] == commits[-1][0].strip() and len(commits) >= k:
        candidates.pop()
    if not candidates:
        return {"salvaged": False}

    all_bids = list(proposal.backlog_ids)
    for cand_sha, kept_n in reversed(candidates):
        rst = run_git_sync(wt_path, ["reset", "--hard", cand_sha], timeout_s=15.0)
        if rst.returncode != 0:
            continue
        run_git_sync(wt_path, ["clean", "-fd", "-e", "web/node_modules"], timeout_s=15.0)
        if callable(relink_fn):
            relink_fn(wt_path)
        rep = await verify_fn(wt_path, base_sha)
        if not getattr(rep, "all_passed", False):
            continue
        sliced_prop = slice_bundled_proposal(proposal, kept_count=kept_n)
        verdict = await review_fn(wt_path, sliced_prop, kept_n)
        if verdict is not None and not getattr(verdict, "approved", True):
            continue
        return {
            "salvaged": True,
            "kept_count": kept_n,
            "original_count": k,
            "commit_sha": cand_sha,
            "proposal": sliced_prop,
            "report": rep,
            "verdict": verdict,
            "salvaged_backlog_ids": all_bids[:kept_n],
            "requeued_backlog_ids": all_bids[kept_n:],
        }
    return {"salvaged": False}


async def persist_salvaged_ratchet_result(
    *,
    memory: Any,
    run_id: int,
    salvage_res: Mapping[str, Any],
    now_utc: Any,
    log_activity_fn: Callable[..., Awaitable[None]] | None = None,
) -> tuple[list[int], list[int]]:
    """Persist a salvaged proposal onto `rsi_runs` and return unsalvaged tail items to `open` (0 strikes)."""
    import asyncio

    prop: RSIProposal = salvage_res["proposal"]
    merged_bids = [int(x) for x in (salvage_res.get("salvaged_backlog_ids") or ()) if int(x) > 0]
    requeued_bids = [int(x) for x in (salvage_res.get("requeued_backlog_ids") or ()) if int(x) > 0]
    if requeued_bids and memory is not None and hasattr(memory, "update_rsi_backlog_item"):
        for rbid in requeued_bids:
            try:
                await asyncio.to_thread(
                    memory.update_rsi_backlog_item,
                    rbid,
                    status="open",
                    linked_run_id=None,
                    now=now_utc,
                )
            except Exception:
                pass
    if memory is not None and hasattr(memory, "update_rsi_run"):
        await asyncio.to_thread(
            memory.update_rsi_run,
            run_id,
            title=prop.title,
            proposal=prop.to_dict(),
            now=now_utc,
        )
    if callable(log_activity_fn):
        await log_activity_fn(
            "rsi_ratchet_salvaged",
            (
                f"RSI #{run_id} Green-Commit Ratchet salvaged {salvage_res['kept_count']}/"
                f"{salvage_res['original_count']} sub-upgrades; returned {requeued_bids} to backlog."
            ),
            run_id=run_id,
        )
    return merged_bids, requeued_bids

