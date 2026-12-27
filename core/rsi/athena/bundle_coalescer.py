"""Dynamic Just-In-Time RSI Bundle Coalescer (Full-Stack Feature Capsules & Same-Lobe Sweep Packs)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.rsi.analyzer import RSIProposal, normalize_slug
from core.rsi.athena.codebase_map import classify_engineering_track
from core.rsi.athena.saturation_and_epics import (
    GEN2_SUPERPOWER_EPICS,
    _stage_done,
    infer_epic_metadata_for_blueprint,
)
from core.rsi.config import sanitize_rsi_text
from core.rsi.conveyor import _proposal_from_backlog_item
from core.rsi.scout import _normalize_scope_set


def classify_subsystem_lobe(files_in_scope: Sequence[str], *, track: str = "") -> str:
    """Group file scopes into cohesive architectural lobes for Micro-Batch Sweep Packs."""
    norm = [str(f).replace("\\", "/").strip().lower() for f in (files_in_scope or ()) if str(f).strip()]
    probe = [f for f in norm if not f.startswith("tests/")] or norm
    if any(f.startswith("web/") or f == "core/web_server.py" or f.startswith("core/web_server_") for f in probe):
        return "web_ui"
    if any(f in ("core/brain.py", "core/belief_graph.py") or f.startswith("core/cognition/") for f in probe):
        return "cognition_brain"
    if any(f.startswith(("core/memory", "core/recall", "core/episodic", "core/rem_recall", "core/learning", "core/rag/")) for f in probe):
        return "memory_recall"
    if any(f.startswith(("core/tools/", "core/shades", "core/token_optimizer", "core/tool_forge")) for f in probe):
        return "tools_shades"
    if any(f.startswith(("core/celestia", "core/council", "core/planner", "core/steward", "core/ouroboros")) for f in probe):
        return "celestia_council"
    if any(f.startswith("core/rsi/") for f in probe):
        return "rsi_athena"
    if any(f.startswith(("core/security/", "plugins/")) for f in probe):
        return "security_senses"
    return str(track or "general").strip().lower() or "general"


def _item_epic_meta(it: Mapping[str, Any], prop: RSIProposal | None) -> dict[str, Any] | None:
    ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
    bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
    eid = str(ev.get("epic_id") or bp.get("epic_id") or "").strip()
    if eid:
        return {"epic_id": eid, "stage_index": max(1, int(ev.get("stage_index") or bp.get("stage_index") or 1))}
    files = prop.files_in_scope if prop is not None else (it.get("suggested_files") or ())
    return infer_epic_metadata_for_blueprint(
        files_in_scope=files, slug=prop.slug if prop is not None else "", title=str(it.get("title") or "")
    )


def _item_track(it: Mapping[str, Any], prop: RSIProposal | None) -> str:
    ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
    bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
    files = prop.files_in_scope if prop is not None else (it.get("suggested_files") or ())
    return classify_engineering_track(
        title=str(it.get("title") or ""),
        problem_statement=prop.problem_statement if prop is not None else str(it.get("problem_statement") or ""),
        proposed_architecture=prop.proposed_architecture if prop is not None else "",
        files_in_scope=files,
        explicit_track=str(ev.get("track") or bp.get("track") or ""),
    )


def _expand_epic_capsule(
    root: Path,
    lead_item: dict[str, Any],
    lead_prop: RSIProposal,
    epic_meta: Mapping[str, Any],
    remaining_open: Sequence[dict[str, Any]],
    *,
    max_items: int,
    claimed_files: set[str],
    allow_fe: bool,
    memory: Any = None,
    now_utc: Any = None,
) -> list[tuple[dict[str, Any], RSIProposal]]:
    eid = str(epic_meta.get("epic_id") or "").strip()
    start_idx = max(1, int(epic_meta.get("stage_index") or 1))
    epic_def = next((ep for ep in GEN2_SUPERPOWER_EPICS if str(ep["epic_id"]) == eid), None)
    chain: list[tuple[dict[str, Any], RSIProposal]] = [(lead_item, lead_prop)]
    planned_files = set(_normalize_scope_set(lead_prop.files_in_scope))
    if epic_def is None:
        return chain

    open_by_slug = {}
    for cand in remaining_open:
        if cand.get("id") != lead_item.get("id") and (cp := _proposal_from_backlog_item(cand)) is not None:
            open_by_slug[cp.slug.lower()] = (cand, cp)

    stages = list(epic_def["stages"])
    for idx in range(start_idx + 1, len(stages) + 1):
        if len(chain) >= max_items:
            break
        st = stages[idx - 1]
        if _stage_done(root, st):
            continue
        parents = tuple(st.get("parent_files") or ())
        if parents and not all((root / p).is_file() or p.replace("\\", "/") in planned_files for p in parents):
            break
        st_scope = _normalize_scope_set(st.get("files_in_scope") or ())
        if (st_scope & claimed_files) or (not allow_fe and any(f.startswith("web/src/") for f in st_scope)):
            break
        if (existing := open_by_slug.get(str(st["slug"]).lower())) is not None:
            chain.append(existing)
            planned_files.update(st_scope)
            continue
        bp = {
            **{k: v for k, v in st.items() if k not in ("done_marker_file", "done_marker_token", "parent_files")},
            "epic_id": eid, "stage_index": idx, "stage_total": len(stages), "touches_overlay": False,
        }
        ev_payload = {"track": str(st.get("track") or "feature"), "epic_id": eid, "stage_index": idx, "stage_total": len(stages), "blueprint": bp}
        synth_item = None
        if memory is not None and hasattr(memory, "upsert_rsi_backlog_item"):
            synth_item = memory.upsert_rsi_backlog_item(
                fingerprint=f"epic:{eid}:{st['slug']}", title=str(st["title"]), problem_statement=str(st["problem_statement"]),
                source="athena_chancellery", priority=int(st.get("priority") or 9), suggested_files=list(st["files_in_scope"]),
                evidence=ev_payload, now=now_utc,
            )
        if synth_item is None:
            synth_item = {"id": 0, "status": "open", "title": str(st["title"]), "problem_statement": str(st["problem_statement"]), "priority": int(st.get("priority") or 9), "suggested_files": list(st["files_in_scope"]), "evidence": ev_payload}
        if (s_prop := _proposal_from_backlog_item(synth_item)) is None:
            break
        chain.append((dict(synth_item), s_prop))
        planned_files.update(st_scope)
    return chain


def build_bundled_proposal(
    pairs: Sequence[tuple[Mapping[str, Any], RSIProposal]],
    *,
    bundle_kind: str = "sweep_pack",
    epic_title: str = "",
) -> RSIProposal:
    """Compile 1..k `(backlog_item, proposal)` pairs into a single Ratchet-aware `RSIProposal`."""
    if len(pairs) == 1:
        return pairs[0][1]
    k = len(pairs)
    bids = tuple(int(it["id"]) for it, _ in pairs if it.get("id") and int(it["id"]) > 0)
    steps, union_files, criteria, wirings, step_blocks, tracks = [], [], [], [], [], []

    for idx, (it, prop) in enumerate(pairs, 1):
        bid = int(it["id"]) if it.get("id") and int(it["id"]) > 0 else 0
        tr = _item_track(it, prop)
        tracks.append(tr)
        for f in prop.files_in_scope:
            nf = f.replace("\\", "/").strip()
            if nf and nf not in union_files:
                union_files.append(nf)
        for ac in prop.acceptance_criteria[:3]:
            if ac not in criteria:
                criteria.append(ac)
        if prop.entry_point_wiring and prop.entry_point_wiring not in wirings:
            wirings.append(prop.entry_point_wiring)
        steps.append({
            "index": idx, "backlog_id": bid or None, "slug": prop.slug, "title": prop.title, "track": tr,
            "files_in_scope": list(prop.files_in_scope), "problem_statement": prop.problem_statement,
            "proposed_architecture": prop.proposed_architecture, "entry_point_wiring": prop.entry_point_wiring,
            "acceptance_criteria": list(prop.acceptance_criteria), "status": "in_progress" if idx == 1 else "pending",
        })
        bid_tag = f" [backlog:#{bid}]" if bid > 0 else ""
        step_blocks.append(
            f"STEP {idx}/{k}{bid_tag} — {prop.title} (`{prop.slug}`):\n"
            f"  - Files: {', '.join(prop.files_in_scope)}\n"
            f"  - Problem: {prop.problem_statement}\n"
            f"  - Architecture: {prop.proposed_architecture}\n"
            f"  - Entry-point wiring: {prop.entry_point_wiring or 'Wire into live production caller'}\n"
            f'  - Checkpoint after Step {idx} tests pass: `git add -A && git commit -m "rsi-ratchet({idx}/{k}){bid_tag}: {prop.slug}"`'
        )

    prefix = f"[Capsule {k}x]" if bundle_kind == "feature_capsule" else f"[Bundle {k}x]"
    short_names = " + ".join(p.title[:34].rstrip() for _, p in pairs)
    title = sanitize_rsi_text(f"{prefix} {epic_title or short_names}", max_len=136, single_line=True)
    slug = normalize_slug(f"bundle-{k}x-{pairs[0][1].slug}", fallback="rsi-bundle")
    dom_track = "cognitive_intelligence" if "cognitive_intelligence" in tracks else tracks[0]
    bundle_meta = {"bundle_size": k, "bundle_kind": bundle_kind, "primary_track": dom_track, "backlog_ids": list(bids), "salvaged_count": None, "steps": steps}
    ratchet_header = (
        f"GREEN-COMMIT RATCHET BUNDLE ({k} ORDERED SUB-UPGRADES IN ONE WORKTREE):\n"
        f"Execute Steps 1..{k} IN STRICT SEQUENCE. After EACH step, run its focused `pytest` test file + "
        f"`python -m core.rsi.athena.preflight --track {dom_track} --bundle-size {k}`, then create the exact "
        f"`rsi-ratchet(i/{k})` git commit BEFORE starting the next step so earlier green upgrades survive if a later step stumbles!\n\n"
    )
    return RSIProposal(
        slug=slug, title=title, problem_statement=ratchet_header + "\n\n".join(step_blocks),
        user_value="; ".join(p.user_value for _, p in pairs if p.user_value)[:2200],
        proposed_architecture="\n\n".join(step_blocks), files_in_scope=tuple(union_files[:36]),
        acceptance_criteria=tuple(criteria[:20]) or ("All bundled sub-upgrades verify cleanly.",),
        touches_overlay=any(p.touches_overlay for _, p in pairs), backlog_id=bids[0] if bids else None,
        entry_point_wiring=" | ".join(wirings)[:880], backlog_ids=bids, bundle=bundle_meta,
    )


def coalesce_wave_bundles(
    repo_root: Path,
    open_items: Sequence[Mapping[str, Any]],
    *,
    max_slots: int = 3,
    max_items_per_bundle: int = 3,
    max_fe: int = 1,
    claimed_files: set[str] | None = None,
    active_fe_count: int = 0,
    blocked_titles: set[str] | None = None,
    blocked_run_ids: set[int] | None = None,
    active_epic_ids: set[str] | None = None,
    enable_bundling: bool = True,
    memory: Any = None,
    now_utc: Any = None,
) -> list[dict[str, Any]]:
    """Coalesce open backlog items into up to `max_slots` disjoint Full-Stack Capsules or Same-Lobe Sweep Packs."""
    root = Path(repo_root).resolve()
    slot_cap = max(1, min(5, int(max_slots)))
    k_cap = 1 if not enable_bundling else max(1, min(4, int(max_items_per_bundle)))
    eff_claimed = set(claimed_files or ())
    eff_bt = {str(t).strip().lower() for t in (blocked_titles or ()) if str(t).strip()}
    eff_br = {int(r) for r in (blocked_run_ids or ())}
    eff_epics = {str(e).strip() for e in (active_epic_ids or ()) if str(e).strip()}
    fe_count = max(0, int(active_fe_count))

    candidates: list[tuple[dict[str, Any], RSIProposal, set[str], str, str, dict[str, Any] | None]] = []
    sorted_open = sorted(
        [dict(it) for it in open_items if isinstance(it, Mapping) and str(it.get("status") or "open") == "open"],
        key=lambda x: (-int(x.get("priority") or 0), int(x.get("id") or 0)),
    )
    for it in sorted_open:
        if it.get("linked_run_id") is not None and int(it["linked_run_id"]) in eff_br:
            continue
        if (ttl_low := str(it.get("title") or "").strip().lower()) and ttl_low in eff_bt:
            continue
        if (prop := _proposal_from_backlog_item(it)) is None:
            continue
        scope = _normalize_scope_set(prop.files_in_scope or (it.get("suggested_files") or ()))
        track = _item_track(it, prop)
        candidates.append((it, prop, scope, track, classify_subsystem_lobe(tuple(scope), track=track), _item_epic_meta(it, prop)))

    consumed_ids: set[int] = set()
    bundles: list[dict[str, Any]] = []
    for idx, (it, prop, scope, track, lobe, emeta) in enumerate(candidates):
        bid = int(it.get("id") or -(idx + 1))
        eid = str((emeta or {}).get("epic_id") or "").strip()
        if bid in consumed_ids or (eid and eid in eff_epics) or (scope and (scope & eff_claimed)):
            continue
        touches_fe = any(f.startswith("web/src/") for f in scope)
        if touches_fe and fe_count >= max_fe:
            continue
        ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
        unbundle = bool(ev.get("unbundle_next", False))
        pairs: list[tuple[dict[str, Any], RSIProposal]] = [(it, prop)]
        union_scope = set(scope)
        bundle_kind, epic_title = "single", ""

        if k_cap >= 2 and not unbundle and eid:
            rem_open = [c_it for c_it, *_ in candidates[idx + 1 :] if int(c_it.get("id") or 0) not in consumed_ids]
            chain = _expand_epic_capsule(
                root, it, prop, emeta or {}, rem_open, max_items=k_cap, claimed_files=eff_claimed,
                allow_fe=(fe_count < max_fe), memory=memory, now_utc=now_utc,
            )
            if len(chain) >= 2:
                pairs, bundle_kind = chain, "feature_capsule"
                ep_def = next((ep for ep in GEN2_SUPERPOWER_EPICS if str(ep["epic_id"]) == eid), None)
                epic_title = str(ep_def["title"]) if ep_def else ""
                for _, cp in pairs:
                    union_scope.update(_normalize_scope_set(cp.files_in_scope))
        elif k_cap >= 2 and not unbundle and track != "monolith_split":
            for j in range(idx + 1, len(candidates)):
                if len(pairs) >= k_cap:
                    break
                c_it, c_prop, c_scope, c_track, c_lobe, c_emeta = candidates[j]
                c_bid = int(c_it.get("id") or -(j + 1))
                c_ev = c_it.get("evidence") if isinstance(c_it.get("evidence"), Mapping) else {}
                if c_bid in consumed_ids or c_emeta is not None or c_track == "monolith_split" or bool(c_ev.get("unbundle_next", False)) or (c_scope & eff_claimed):
                    continue
                c_fe = any(f.startswith("web/src/") for f in c_scope)
                if c_fe and not touches_fe and fe_count >= max_fe:
                    continue
                if c_lobe == lobe or bool(c_scope & union_scope):
                    pairs.append((c_it, c_prop))
                    union_scope.update(c_scope)
                    touches_fe = touches_fe or c_fe
                    bundle_kind = "sweep_pack"

        for p_it, _ in pairs:
            if p_it.get("id"):
                consumed_ids.add(int(p_it["id"]))
        touches_fe = any(f.startswith("web/src/") for f in union_scope)
        merged_prop = build_bundled_proposal(pairs, bundle_kind=bundle_kind, epic_title=epic_title)
        bids = [int(p_it["id"]) for p_it, _ in pairs if p_it.get("id") and int(p_it["id"]) > 0]
        bundles.append({
            "bundle_kind": bundle_kind, "bundle_size": len(pairs), "items": [p_it for p_it, _ in pairs],
            "backlog_ids": bids, "proposal": merged_prop, "files_in_scope": union_scope, "touches_fe": touches_fe, "epic_id": eid,
        })
        eff_claimed.update(union_scope)
        if eid:
            eff_epics.add(eid)
        if touches_fe:
            fe_count += 1
        if len(bundles) >= slot_cap:
            break
    return bundles
