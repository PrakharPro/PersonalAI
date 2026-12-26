from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from core.rsi.config import sanitize_rsi_text

_LOC_CAP_RE = re.compile(r"LOC cap\s*\(\+?(\d+)\s*>\s*\+?(\d+)\s*LOC", re.IGNORECASE)
_MONOLITH_RE = re.compile(r"Monolith bloat guard:\s*([^;\n]+)", re.IGNORECASE)
_ISLAND_RE = re.compile(r"Island-code detector:\s*([^;\n]+)", re.IGNORECASE)
_COLLISION_RE = re.compile(r"(?:Global shortcut|Route) collision:\s*([^;\n]+)", re.IGNORECASE)
_SCORE_RE = re.compile(r"\((\d+(?:\.\d+)?)/10\)")
_VIOL_COUNT_RE = re.compile(r"(\d+)\s+violation\(s\)", re.IGNORECASE)


def _extract_backlog_id(run: Mapping[str, Any]) -> int | None:
    prop = run.get("proposal")
    if isinstance(prop, Mapping):
        raw = prop.get("backlog_id")
        if raw is not None and not isinstance(raw, bool):
            try:
                val = int(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    return None


def _match_backlog_item(
    run: Mapping[str, Any],
    backlog_by_id: Mapping[int, Mapping[str, Any]] | None = None,
    backlog_by_title: Mapping[str, Mapping[str, Any]] | None = None,
) -> Mapping[str, Any] | None:
    bid = _extract_backlog_id(run)
    if bid is not None and backlog_by_id and bid in backlog_by_id:
        return backlog_by_id[bid]
    title_low = str(run.get("title") or "").strip().lower()
    if title_low and backlog_by_title and title_low in backlog_by_title:
        return backlog_by_title[title_low]
    return None


def _resolve_retry_disposition(
    *,
    category: str,
    backlog_item: Mapping[str, Any] | None,
    max_strikes: int = 2,
) -> tuple[bool, str, str, int | None, str | None, int]:
    """Return `(will_retry, retry_status, retry_plan, backlog_id, backlog_status, strikes)`."""
    if category == "not_required":
        return (
            False,
            "will_not_retry",
            "No — the builder inspected the codebase and determined this change is unnecessary or already covered.",
            int(backlog_item["id"]) if backlog_item and backlog_item.get("id") is not None else None,
            str(backlog_item.get("status")) if backlog_item else None,
            0,
        )
    if category == "safety_boundary":
        return (
            False,
            "will_not_retry",
            "No — blocked by Kiri's Minimal Root-of-Trust safety boundaries and will not be retried automatically.",
            int(backlog_item["id"]) if backlog_item and backlog_item.get("id") is not None else None,
            str(backlog_item.get("status")) if backlog_item else None,
            0,
        )

    if backlog_item is None:
        if category in ("timeout_transient", "interrupted_restart"):
            return (
                False,
                "manual_only",
                "Not linked to an open queue blueprint — launch manually or convene an Upgrade Cabinet Summit if still wanted.",
                None,
                None,
                0,
            )
        return (
            False,
            "will_not_retry",
            "No — standalone run (not queued in Athena's 3-track backlog). Re-run manually if you want another attempt.",
            None,
            None,
            0,
        )

    bid = int(backlog_item["id"])
    b_status = str(backlog_item.get("status") or "open").strip().lower()
    ev = backlog_item.get("evidence") if isinstance(backlog_item.get("evidence"), Mapping) else {}
    strikes = int(ev.get("strikes") or 0)
    prio = int(backlog_item.get("priority") or 5)

    if b_status == "open":
        return (
            True,
            "requeued",
            f"Yes — blueprint #{bid} is still open in Athena's queue (P{prio}, Strike {strikes}/{max_strikes}) and will be retried automatically in an upcoming 2-wide wave.",
            bid,
            b_status,
            strikes,
        )
    if b_status == "in_progress":
        return (
            True,
            "retrying_now",
            f"Yes — blueprint #{bid} is already being retried right now in an active RSI wave.",
            bid,
            b_status,
            strikes,
        )
    if b_status == "blocked":
        return (
            False,
            "quarantined",
            f"No — blueprint #{bid} was quarantined after {strikes}/{max_strikes} failed strikes so it won't waste tokens looping. Click Retry in Athena Chancellery after adjusting scope, or Dismiss it.",
            bid,
            b_status,
            strikes,
        )
    if b_status == "resolved":
        linked = backlog_item.get("linked_run_id")
        ref = f" via Run #{linked}" if linked else ""
        return (
            False,
            "resolved_elsewhere",
            f"No — blueprint #{bid} was already resolved and merged{ref}.",
            bid,
            b_status,
            strikes,
        )
    # dismissed
    return (
        False,
        "dismissed",
        f"No — blueprint #{bid} was dismissed from the queue and will not be picked up again.",
        bid,
        b_status,
        strikes,
    )


def diagnose_rsi_failure(
    run: Mapping[str, Any],
    *,
    backlog_item: Mapping[str, Any] | None = None,
    backlog_by_id: Mapping[int, Mapping[str, Any]] | None = None,
    backlog_by_title: Mapping[str, Mapping[str, Any]] | None = None,
    pr_review: Mapping[str, Any] | None = None,
    max_strikes: int = 2,
) -> dict[str, Any] | None:
    """Produce a structured, human-readable failure autopsy for a failed/rejected/cancelled/rolled-back RSI run."""
    status = str(run.get("status") or "").strip().lower()
    raw_err = str(run.get("error") or "").strip()
    prop = run.get("proposal") if isinstance(run.get("proposal"), Mapping) else {}
    verif = run.get("verification") if isinstance(run.get("verification"), Mapping) else {}

    is_no_upgrade = bool(prop.get("no_upgrade_needed")) or "no upgrade needed" in raw_err.lower()
    if status not in ("failed", "rejected", "cancelled", "rolled_back") and not raw_err:
        return None

    eff_backlog = backlog_item or _match_backlog_item(run, backlog_by_id=backlog_by_id, backlog_by_title=backlog_by_title)
    eff_review = pr_review if isinstance(pr_review, Mapping) else (verif.get("athena_review") if isinstance(verif.get("athena_review"), Mapping) else None)

    err_low = raw_err.lower()
    evidence: list[str] = []

    if is_no_upgrade:
        category = "not_required"
        category_label = "Not Required / Already Covered"
        verdict_type = "not_required"
        verdict_badge = "Not Required"
        reason = sanitize_rsi_text(prop.get("reason") or raw_err or "No concrete code change was needed.", max_len=280, single_line=True)
        plain = f"The builder inspected the target files and confirmed this upgrade was not required ({reason}). No files were modified."
        evidence.append(reason)
    elif "athena pr review rejected" in err_low or (eff_review is not None and str(eff_review.get("decision") or "").upper() == "REQUEST_CHANGES"):
        category = "pr_review_rejected"
        category_label = "Blocked by Athena PR Gate"
        verdict_type = "real_defect"
        verdict_badge = "Real Quality Block"
        score_m = _SCORE_RE.search(raw_err)
        score_str = f"{eff_review['overall_score']}/10" if (eff_review and eff_review.get("overall_score") is not None) else (f"{score_m.group(1)}/10" if score_m else "< 7.5/10")
        if eff_review:
            for v in (eff_review.get("static_violations") or []):
                evidence.append(str(v))
            for b in (eff_review.get("blocking_issues") or []):
                if str(b) not in evidence:
                    evidence.append(str(b))
        if not evidence:
            loc_m = _LOC_CAP_RE.search(raw_err)
            if loc_m:
                evidence.append(f"Diff added +{loc_m.group(1)} net non-test lines, exceeding Athena's +{loc_m.group(2)} LOC lean cap.")
            for pat in (_MONOLITH_RE, _ISLAND_RE, _COLLISION_RE):
                m = pat.search(raw_err)
                if m:
                    evidence.append(m.group(0).strip())
            if not evidence and raw_err:
                evidence.append(sanitize_rsi_text(raw_err, max_len=260, single_line=True))
        vc_m = _VIOL_COUNT_RE.search(raw_err)
        vc_note = f" ({vc_m.group(1)} static gate violations)" if vc_m else ""
        plain = (
            f"The build compiled, but Athena's Pre-Merge PR Gate rejected it ({score_str}){vc_note} and it did not pass repair turns. "
            "Main was protected from bloated, half-wired, or colliding code."
        )
    elif "interrupted by process restart" in err_low or "restart" in err_low and "interrupted" in err_low:
        category = "interrupted_restart"
        category_label = "Interrupted by Kiri Restart"
        verdict_type = "false_positive_or_transient"
        verdict_badge = "Transient (Restart)"
        plain = "Not a code defect — Kiri restarted (or hot-swapped after another merge) while this worktree was still building."
        evidence.append("Process restarted mid-build; worktree was stopped cleanly.")
    elif status == "cancelled" or "cancelled by user" in err_low or "cancellederror" in err_low:
        category = "cancelled_by_user"
        category_label = "Cancelled Before Completion"
        verdict_type = "user_action"
        verdict_badge = "Cancelled"
        plain = "This run was cancelled before it finished building (either manually cancelled or cleared during a wave reset) — not a test or code failure."
        if raw_err:
            evidence.append(sanitize_rsi_text(raw_err, max_len=200, single_line=True))
    elif "timeout" in err_low or "timed out" in err_low:
        category = "timeout_transient"
        category_label = "Build / Command Timed Out"
        verdict_type = "false_positive_or_transient"
        verdict_badge = "Transient Timeout"
        plain = (
            "The builder or verification subprocess exceeded its time budget (often caused by oversized scope or CPU/I/O contention rather than a permanent bug)."
        )
        evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    elif "root-of-trust" in err_low or "proposalrejectederror" in err_low or "immutable" in err_low or "forbidden" in err_low:
        category = "safety_boundary"
        category_label = "Blocked by Safety Root-of-Trust"
        verdict_type = "policy_guard"
        verdict_badge = "Safety Policy Guard"
        plain = "Blocked automatically because the task or diff touched protected Root-of-Trust files (`launcher.py`, `catastrophic_fuse.py`, `.env`, or deleted tests)."
        evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    elif "verification failed" in err_low or "pytest" in err_low or "web_build" in err_low or "npm run build" in err_low or "py_compile" in err_low:
        category = "verification_failed"
        category_label = "Failed Independent Verification"
        verdict_type = "real_defect"
        verdict_badge = "Real Test / Build Failure"
        plain = "The builder's patch failed independent verification (`pytest`, `py_compile`, or `web npm run build`) even after self-repair attempts."
        if verif.get("summary"):
            evidence.append(str(verif["summary"]))
        for sv in (verif.get("safety_violations") or []):
            evidence.append(str(sv))
        if raw_err and (not evidence or raw_err[:60] not in evidence[0]):
            evidence.append(sanitize_rsi_text(raw_err, max_len=260, single_line=True))
    elif "quota" in err_low or "rate limit" in err_low or "429" in err_low or "503" in err_low or "auth" in err_low:
        category = "provider_transient"
        category_label = "Upstream Model / Quota Outage"
        verdict_type = "false_positive_or_transient"
        verdict_badge = "Transient Provider Blip"
        plain = "Stopped due to an upstream model API outage, rate limit, or authentication/quota blip — not a defect in the upgrade idea itself."
        evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    elif "merge" in err_low or "conflict" in err_low or "dirty" in err_low:
        category = "merge_conflict"
        category_label = "Merge / Worktree Conflict"
        verdict_type = "false_positive_or_transient"
        verdict_badge = "Merge Conflict"
        plain = "The patch passed earlier checks, but merging onto `main` hit a git conflict or dirty working tree (likely because another parallel upgrade touched overlapping lines)."
        evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    elif status == "rolled_back":
        category = "boot_rollback"
        category_label = "Auto-Rolled Back After Boot Check"
        verdict_type = "real_defect"
        verdict_badge = "Runtime Regression"
        plain = "The merge triggered a startup/health regression after hot-swap, so the watchdog automatically rolled `main` back to the last safe commit."
        if raw_err:
            evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    elif status == "rejected":
        category = "rejected_manually"
        category_label = "Rejected During Review"
        verdict_type = "user_action"
        verdict_badge = "Rejected"
        plain = "This candidate patch was rejected before merging and its isolated worktree was cleaned up."
        if raw_err:
            evidence.append(sanitize_rsi_text(raw_err, max_len=240, single_line=True))
    else:
        category = "builder_error"
        category_label = "Builder Execution Error"
        verdict_type = "real_defect"
        verdict_badge = "Build Error"
        plain = "The isolated worktree build encountered an unexpected runtime error before verification completed."
        if raw_err:
            evidence.append(sanitize_rsi_text(raw_err, max_len=260, single_line=True))

    will_retry, retry_status, retry_plan, backlog_id, backlog_status, strikes = _resolve_retry_disposition(
        category=category,
        backlog_item=eff_backlog,
        max_strikes=max_strikes,
    )

    return {
        "category": category,
        "category_label": category_label,
        "verdict_type": verdict_type,
        "verdict_badge": verdict_badge,
        "plain_explanation": plain,
        "evidence_points": evidence[:6],
        "will_retry": will_retry,
        "retry_status": retry_status,
        "retry_plan": retry_plan,
        "backlog_id": backlog_id,
        "backlog_status": backlog_status,
        "strikes": strikes,
        "max_strikes": max_strikes,
        "raw_error": sanitize_rsi_text(raw_err, max_len=600) if raw_err else "",
    }
