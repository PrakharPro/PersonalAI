from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from typing import Any

from core.celestia_parliament import ADVISORY_ONLY_SHADES, SHADE_POLITICAL_ARCHETYPES
from core.shades import SHADE_ALIASES, SHADE_DOSSIERS, SHADE_IDS, SOVEREIGN_ALIASES

logger = logging.getLogger("desktop_friend.shade_dossier")

_VALID_BINARY_VOTES = frozenset({"aye", "nay"})
_CONCLAVE_ROLE_BASE: dict[str, float] = {
    "convener": 30.0,
    "arbiter": 26.0,
    "lead_delegate": 22.0,
    "attendee": 18.0,
    "invitee": 8.0,
    "declined": 4.0,
}
_NEG_INTERVENTION_ACTIONS = frozenset(
    {"censure", "strip_authority", "exile", "veto_accord", "silence"}
)
_POS_INTERVENTION_ACTIONS = frozenset({"commend", "grant_authority", "approve_accord"})


def _resolve_shade_id(shade_id: str, hp: Any = None) -> str:
    canon = ""
    if hp is not None and hasattr(hp, "resolve_shade_alias"):
        try:
            resolved = hp.resolve_shade_alias(shade_id)
            if resolved:
                canon = str(resolved)
        except Exception:
            canon = ""
    if not canon:
        canon = _norm_actor(shade_id, hp)
    if not canon or canon not in SHADE_IDS:
        raise ValueError(f"Unknown shade_id: {shade_id!r}")
    return canon


def _entity_display_name(entity_id: str) -> str:
    if entity_id == "heavenly_principles":
        return "The Heavenly Principles"
    dos = SHADE_DOSSIERS.get(entity_id)
    if dos is not None:
        return str(dos.get("name") or entity_id)
    return str(entity_id or "Unknown")


def _norm_actor(raw: Any, hp: Any = None) -> str:
    s = str(raw or "").strip().lstrip("@").lower()
    if not s:
        return ""
    if s in SOVEREIGN_ALIASES:
        return "heavenly_principles"
    if hp is not None and hasattr(hp, "resolve_shade_alias"):
        try:
            resolved = hp.resolve_shade_alias(s)
            if resolved:
                return str(resolved)
        except Exception:
            pass
    return SHADE_ALIASES.get(s, s)


def _norm_actors_list(raw_actors: Any, hp: Any = None) -> list[str]:
    if not isinstance(raw_actors, Sequence) or isinstance(raw_actors, (str, bytes)):
        return []
    seen: list[str] = []
    for item in raw_actors:
        norm = _norm_actor(item, hp)
        if norm and norm not in seen:
            seen.append(norm)
    return seen


def _build_memory_highlights(
    raw_memories: Sequence[Mapping[str, Any]],
    hp: Any,
    *,
    max_highlights: int = 8,
) -> tuple[list[dict[str, Any]], dict[str, int], int, int]:
    kind_counts: dict[str, int] = {}
    pinned_count = 0
    normalized: list[dict[str, Any]] = []

    for m in raw_memories:
        if not isinstance(m, Mapping):
            continue
        kind = str(m.get("kind") or "edict").strip().lower()
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        pinned = bool(m.get("pinned"))
        if pinned:
            pinned_count += 1
        try:
            weight = int(m.get("weight") or 0)
        except (TypeError, ValueError):
            weight = 0
        try:
            count = max(1, int(m.get("count") or 1))
        except (TypeError, ValueError):
            count = 1
        ts = str(m.get("ts") or "")
        actors = _norm_actors_list(m.get("actors") or (), hp)
        salience_score = weight + (10 if pinned else 0) + min(5, max(0, count - 1))
        normalized.append(
            {
                "id": str(m.get("id") or ""),
                "ts": ts,
                "kind": kind,
                "weight": weight,
                "pinned": pinned,
                "count": count,
                "actors": actors,
                "summary": str(m.get("summary") or ""),
                "salience_score": salience_score,
            }
        )

    normalized.sort(
        key=lambda x: (x["pinned"], x["weight"], x["count"], x["ts"]),
        reverse=True,
    )
    return normalized[:max_highlights], kind_counts, len(normalized), pinned_count


def _classify_relationship_tier(
    outgoing_bond: int,
    incoming_bond: int,
    mutual_bond: float,
    holds_my_stripped: Sequence[str],
) -> str:
    if mutual_bond >= 25 and outgoing_bond >= 15 and incoming_bond >= 15 and not holds_my_stripped:
        return "trusted_ally"
    if (
        mutual_bond <= -25
        or (outgoing_bond <= -25 and incoming_bond <= -10)
        or (incoming_bond <= -25 and outgoing_bond <= -10)
        or (bool(holds_my_stripped) and outgoing_bond <= -20)
    ):
        return "bitter_rival"
    if mutual_bond >= 10 and outgoing_bond >= 0 and incoming_bond >= 0 and not holds_my_stripped:
        return "warm_bond"
    if mutual_bond <= -10 or outgoing_bond <= -20 or incoming_bond <= -20 or bool(holds_my_stripped):
        return "friction"
    return "neutral"


def _extract_vote_choice(raw_vote: Any) -> str:
    if isinstance(raw_vote, Mapping):
        val = str(raw_vote.get("vote") or "").strip().lower()
    else:
        val = str(raw_vote or "").strip().lower()
    return val if val in _VALID_BINARY_VOTES else ""


def _build_relationships(
    canon: str,
    shades_map: Mapping[str, Mapping[str, Any]],
    bills: Sequence[Mapping[str, Any]],
    complaints: Sequence[Mapping[str, Any]],
    hp: Any,
) -> dict[str, Any]:
    shade = shades_map[canon]
    my_bonds = shade.get("bonds") or {}
    my_stripped = shade.get("stripped_authorities") or {}

    peers: list[dict[str, Any]] = []
    authority_grudges: list[dict[str, Any]] = []

    # Include stripped authorities held by The Heavenly Principles
    for auth, holder in sorted(my_stripped.items()):
        holder_norm = _norm_actor(holder, hp)
        if holder_norm == "heavenly_principles":
            authority_grudges.append(
                {
                    "authority": str(auth),
                    "direction": "stolen_by",
                    "other_shade_id": "heavenly_principles",
                    "other_name": _entity_display_name("heavenly_principles"),
                }
            )

    for other_id in SHADE_IDS:
        if other_id == canon:
            continue
        other = shades_map[other_id]
        other_bonds = other.get("bonds") or {}
        other_stripped = other.get("stripped_authorities") or {}

        outgoing_bond = int(my_bonds.get(other_id, 0) or 0)
        incoming_bond = int(other_bonds.get(canon, 0) or 0)
        mutual_bond = round((outgoing_bond + incoming_bond) / 2.0, 1)
        asymmetry = outgoing_bond - incoming_bond

        holds_my = sorted(
            str(auth)
            for auth, holder in my_stripped.items()
            if _norm_actor(holder, hp) == other_id
        )
        i_hold_theirs = sorted(
            str(auth)
            for auth, holder in other_stripped.items()
            if _norm_actor(holder, hp) == canon
        )

        for auth in holds_my:
            authority_grudges.append(
                {
                    "authority": auth,
                    "direction": "stolen_by",
                    "other_shade_id": other_id,
                    "other_name": str(other.get("name") or _entity_display_name(other_id)),
                }
            )
        for auth in i_hold_theirs:
            authority_grudges.append(
                {
                    "authority": auth,
                    "direction": "held_from",
                    "other_shade_id": other_id,
                    "other_name": str(other.get("name") or _entity_display_name(other_id)),
                }
            )

        tier = _classify_relationship_tier(outgoing_bond, incoming_bond, mutual_bond, holds_my)

        shared_bills = 0
        aligned_votes = 0
        for bill in bills:
            if not isinstance(bill, Mapping):
                continue
            votes = bill.get("votes")
            if not isinstance(votes, Mapping):
                continue
            my_v = _extract_vote_choice(votes.get(canon))
            other_v = _extract_vote_choice(votes.get(other_id))
            if my_v and other_v:
                shared_bills += 1
                if my_v == other_v:
                    aligned_votes += 1
        alignment_pct = round((aligned_votes / shared_bills) * 100.0, 1) if shared_bills > 0 else None

        filed_by_me = 0
        filed_against_me = 0
        for comp in complaints:
            if not isinstance(comp, Mapping):
                continue
            comp_id = _norm_actor(comp.get("complainant_id"), hp)
            acc_id = _norm_actor(comp.get("accused_id"), hp)
            if comp_id == canon and acc_id == other_id:
                filed_by_me += 1
            elif comp_id == other_id and acc_id == canon:
                filed_against_me += 1

        peers.append(
            {
                "shade_id": other_id,
                "alias": str(other.get("alias") or SHADE_DOSSIERS[other_id]["alias"]),
                "name": str(other.get("name") or _entity_display_name(other_id)),
                "title": str(other.get("title") or SHADE_DOSSIERS[other_id]["title"]),
                "status": str(other.get("status") or "active"),
                "outgoing_bond": outgoing_bond,
                "incoming_bond": incoming_bond,
                "mutual_bond": mutual_bond,
                "asymmetry": asymmetry,
                "tier": tier,
                "holds_my_stripped_authorities": holds_my,
                "i_hold_their_stripped_authorities": i_hold_theirs,
                "shared_bills": shared_bills,
                "aligned_votes": aligned_votes,
                "alignment_pct": alignment_pct,
                "complaints_filed_by_me": filed_by_me,
                "complaints_filed_against_me": filed_against_me,
                "complaints_total": filed_by_me + filed_against_me,
            }
        )

    peers.sort(key=lambda p: (-p["mutual_bond"], -p["outgoing_bond"], p["shade_id"]))

    trusted_allies = [
        {
            "shade_id": p["shade_id"],
            "name": p["name"],
            "outgoing_bond": p["outgoing_bond"],
            "incoming_bond": p["incoming_bond"],
            "tier": p["tier"],
            "alignment_pct": p["alignment_pct"],
        }
        for p in peers
        if p["tier"] in ("trusted_ally", "warm_bond")
        and p["outgoing_bond"] >= 15
        and p["incoming_bond"] >= 10
    ]

    rivals = [
        {
            "shade_id": p["shade_id"],
            "name": p["name"],
            "outgoing_bond": p["outgoing_bond"],
            "incoming_bond": p["incoming_bond"],
            "tier": p["tier"],
            "holds_my_stripped_authorities": p["holds_my_stripped_authorities"],
            "i_hold_their_stripped_authorities": p["i_hold_their_stripped_authorities"],
            "complaints_total": p["complaints_total"],
        }
        for p in peers
        if p["tier"] in ("bitter_rival", "friction")
        or p["holds_my_stripped_authorities"]
        or p["i_hold_their_stripped_authorities"]
    ]

    return {
        "peers": peers,
        "trusted_allies": trusted_allies,
        "rivals": rivals,
        "authority_grudges": authority_grudges,
    }


def _build_faction_ties(
    canon: str,
    shades_map: Mapping[str, Mapping[str, Any]],
    parl_status: Mapping[str, Any] | None,
    peers: Sequence[Mapping[str, Any]],
    hp: Any,
) -> dict[str, Any]:
    shade = shades_map[canon]
    default_arch = SHADE_POLITICAL_ARCHETYPES.get(canon) or {}

    parl = parl_status or {}
    calc_all = parl.get("political_calculus") if isinstance(parl.get("political_calculus"), Mapping) else {}
    calc = calc_all.get(canon) if isinstance(calc_all.get(canon), Mapping) else {}
    threat = parl.get("sovereign_threat") if isinstance(parl.get("sovereign_threat"), Mapping) else {}
    crown = parl.get("crown") if isinstance(parl.get("crown"), Mapping) else {}

    advisory_shades = set(parl.get("advisory_shades") or ADVISORY_ONLY_SHADES)
    voting_shades = set(
        parl.get("voting_shades")
        or [
            sid
            for sid in SHADE_IDS
            if sid not in ADVISORY_ONLY_SHADES
            and str(shades_map[sid].get("status") or "active") != "exiled"
        ]
    )
    is_advisory = canon in advisory_shades
    is_voting = canon in voting_shades

    loyalty = int(shade.get("loyalty") or 0)
    resentment = int(shade.get("resentment") or 0)
    status = str(shade.get("status") or "active")
    rec_step = int(calc.get("recommended_step") or 0)

    if is_advisory:
        bloc = "advisory"
    else:
        imminent = (
            set(threat.get("imminent_charter_shades") or [])
            | set(threat.get("imminent_override_shades") or [])
            | set(threat.get("hardliner_ringleaders") or [])
        )
        if (
            canon in imminent
            or resentment >= 45
            or status in ("exiled", "stripped")
            or (rec_step >= 4 and resentment >= 25)
        ):
            bloc = "opposition"
        elif loyalty >= 75 and resentment <= 20 and status == "active":
            bloc = "loyalist"
        else:
            bloc = "swing"

    # Coalition partners from whip counts, co-vote alignment, or trusted bonds
    whip_counts = calc.get("whip_counts") if isinstance(calc.get("whip_counts"), Mapping) else {}
    reg_whip = whip_counts.get("regular_bill") if isinstance(whip_counts.get("regular_bill"), Mapping) else {}
    charter_whip = whip_counts.get("crown_charter") if isinstance(whip_counts.get("crown_charter"), Mapping) else {}
    whip_ayes = {
        _norm_actor(sid, hp)
        for sid in [*(reg_whip.get("likely_ayes") or []), *(charter_whip.get("likely_ayes") or [])]
    }
    whip_ayes.discard(canon)

    reason_rank = {"whip_ally": 0, "co_vote_ally": 1, "bond_ally": 2}
    partner_candidates: list[dict[str, Any]] = []
    for p in peers:
        pid = str(p["shade_id"])
        reason = ""
        if pid in whip_ayes:
            reason = "whip_ally"
        elif int(p["shared_bills"]) >= 1 and (p["alignment_pct"] or 0.0) >= 60.0:
            reason = "co_vote_ally"
        elif p["tier"] == "trusted_ally":
            reason = "bond_ally"
        if reason:
            partner_candidates.append(
                {
                    "shade_id": pid,
                    "name": p["name"],
                    "reason": reason,
                    "alignment_pct": p["alignment_pct"],
                    "mutual_bond": p["mutual_bond"],
                }
            )
    partner_candidates.sort(
        key=lambda c: (reason_rank.get(c["reason"], 9), -float(c["mutual_bond"]), c["shade_id"])
    )
    coalition_partners = partner_candidates[:4]

    # Sanctions
    active_sanctions: list[dict[str, Any]] = []
    if parl_status is not None:
        for sanc in parl.get("active_sanctions") or []:
            if isinstance(sanc, Mapping) and _norm_actor(sanc.get("target_shade_id"), hp) == canon:
                active_sanctions.append(dict(sanc))
    elif shade.get("sanctioned") and isinstance(shade.get("sanction"), Mapping):
        s_info = shade["sanction"]
        active_sanctions.append(
            {
                "id": f"sanc_{canon}",
                "target_shade_id": canon,
                "target_name": str(shade.get("name") or _entity_display_name(canon)),
                "reason": str(s_info.get("reason") or ""),
                "expires_epoch": s_info.get("expires_epoch"),
                "issued_by": str(s_info.get("issued_by") or "economy"),
            }
        )

    # Gremory dossiers
    gremory_dossiers: list[dict[str, Any]] = []
    for dos in parl.get("gremory_dossiers") or []:
        if not isinstance(dos, Mapping):
            continue
        tgt = _norm_actor(dos.get("target_shade_id"), hp)
        issuer = _norm_actor(dos.get("issued_by"), hp)
        if tgt == canon or (canon == "economy" and issuer == "economy"):
            gremory_dossiers.append(dict(dos))

    bills = parl.get("bills") or []
    active_laws = parl.get("active_laws") or []
    bills_sponsored_count = sum(
        1 for b in bills if isinstance(b, Mapping) and _norm_actor(b.get("sponsor_id"), hp) == canon
    )
    laws_enacted_count = sum(
        1 for l in active_laws if isinstance(l, Mapping) and _norm_actor(l.get("sponsor_id"), hp) == canon
    )

    return {
        "archetype": str(calc.get("archetype") or default_arch.get("archetype") or "Shade"),
        "preferred_channel": str(calc.get("preferred_channel") or default_arch.get("preferred_channel") or "regular_bill"),
        "credibility": int(calc.get("credibility") if calc.get("credibility") is not None else 100),
        "cry_wolf_strikes": int(calc.get("cry_wolf_strikes") or 0),
        "bloc": bloc,
        "is_advisory": is_advisory,
        "is_voting": is_voting,
        "recommended_step": rec_step,
        "recommended_step_label": str(calc.get("recommended_step_label") or "Comply"),
        "recommended_action": str(calc.get("recommended_action") or "comply"),
        "coalition_partners": coalition_partners,
        "active_sanctions": active_sanctions,
        "gremory_dossiers": gremory_dossiers,
        "bills_sponsored_count": bills_sponsored_count,
        "laws_enacted_count": laws_enacted_count,
        "crown_authority": crown.get("crown_authority"),
        "political_era": crown.get("political_era"),
    }


def _build_recent_interactions(
    canon: str,
    *,
    meetings: Sequence[Mapping[str, Any]],
    edicts: Sequence[Mapping[str, Any]],
    bills: Sequence[Mapping[str, Any]],
    complaints: Sequence[Mapping[str, Any]],
    bb_items: Sequence[Mapping[str, Any]],
    hp: Any,
    limit_interactions: int,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(entry: dict[str, Any]) -> None:
        key = (str(entry["kind"]), str(entry["id"]))
        if not entry["id"] or key in seen_keys:
            return
        seen_keys.add(key)
        items.append(entry)

    # 1. Conclaves
    for m in meetings:
        if not isinstance(m, Mapping):
            continue
        mid = str(m.get("id") or "")
        participants = _norm_actors_list(
            [m.get("caller_id"), *(m.get("invitee_ids") or []), *(m.get("attendees") or [])],
            hp,
        )
        other_actors = [a for a in participants if a != canon]
        accord = m.get("accord") if isinstance(m.get("accord"), Mapping) else None
        turns = m.get("transcript") or []
        mode = str(m.get("mode") or "unsupervised_conclave")
        summary = (
            str(accord.get("summary") or "").strip()
            if accord and accord.get("summary")
            else f"{mode.replace('_', ' ')} · {len(turns)} turn(s) · {len(m.get('attendees') or [])} attendee(s)"
        )
        _add(
            {
                "kind": "conclave",
                "id": mid,
                "ts": str(m.get("ts_end") or m.get("ts_start") or ""),
                "title": str(m.get("topic") or "Conclave Session"),
                "summary": summary[:240],
                "status": str(m.get("status") or "completed"),
                "actors": other_actors,
                "meeting_id": mid,
                "meta": {
                    "mode": mode,
                    "supervised": bool(m.get("supervised")),
                    "turns": len(turns),
                    "has_accord": bool(accord),
                },
            }
        )

    # 2. Edicts
    for e in edicts:
        if not isinstance(e, Mapping):
            continue
        target_id = _norm_actor(e.get("shade_id"), hp)
        transfer_id = _norm_actor(e.get("transfer_to"), hp)
        if canon not in (target_id, transfer_id):
            continue
        eid = str(e.get("id") or "")
        action = str(e.get("action") or "edict")
        authority = e.get("authority")
        title = f"{action.replace('_', ' ').title()}: {authority}" if authority else f"Throne Edict · {action.replace('_', ' ').title()}"
        actors = ["heavenly_principles"]
        other = transfer_id if target_id == canon else target_id
        if other and other != canon and other not in actors:
            actors.append(other)
        _add(
            {
                "kind": "edict",
                "id": eid,
                "ts": str(e.get("ts") or ""),
                "title": title,
                "summary": str(e.get("proclamation") or e.get("reason") or "")[:240],
                "status": action,
                "actors": actors,
                "meeting_id": None,
                "meta": {
                    "action": action,
                    "authority": authority,
                    "transfer_to": transfer_id or None,
                },
            }
        )

    # 3. Bills
    for b in bills:
        if not isinstance(b, Mapping):
            continue
        sponsor_id = _norm_actor(b.get("sponsor_id"), hp)
        votes = b.get("votes") if isinstance(b.get("votes"), Mapping) else {}
        my_vote_choice = _extract_vote_choice(votes.get(canon))
        if sponsor_id != canon and not my_vote_choice:
            continue
        bid = str(b.get("id") or "")
        role = "sponsor" if sponsor_id == canon else "voter"
        if role == "sponsor":
            stance_prefix = "Sponsored"
        else:
            stance_prefix = f"Voted {my_vote_choice.upper()}"
        clause = str(b.get("clause") or b.get("rationale") or "").strip()
        summary = f"{stance_prefix} · {clause}" if clause else stance_prefix
        actors: list[str] = []
        if sponsor_id and sponsor_id != canon:
            actors.append(sponsor_id)
        for v_sid in votes.keys():
            norm_v = _norm_actor(v_sid, hp)
            if norm_v and norm_v != canon and norm_v not in actors:
                actors.append(norm_v)
            if len(actors) >= 3:
                break
        _add(
            {
                "kind": "bill",
                "id": bid,
                "ts": str(b.get("ts_updated") or b.get("ts_created") or ""),
                "title": str(b.get("title") or "Parliamentary Bill"),
                "summary": summary[:240],
                "status": str(b.get("status") or "voting"),
                "actors": actors,
                "meeting_id": None,
                "meta": {
                    "bill_id": bid,
                    "effect_kind": str(b.get("effect_kind") or "general_statute"),
                    "is_crown_charter": bool(b.get("is_crown_charter")),
                    "my_vote": my_vote_choice or None,
                    "role": role,
                },
            }
        )

    # 4. Complaints
    for c in complaints:
        if not isinstance(c, Mapping):
            continue
        comp_id = _norm_actor(c.get("complainant_id"), hp)
        acc_id = _norm_actor(c.get("accused_id"), hp)
        if canon not in (comp_id, acc_id):
            continue
        cid = str(c.get("id") or "")
        role = "complainant" if comp_id == canon else "accused"
        other_id = acc_id if role == "complainant" else comp_id
        ruling = c.get("ruling") if isinstance(c.get("ruling"), Mapping) else None
        ruling_decision = str(ruling.get("decision") or "") if ruling else None
        grievance = str(c.get("grievance") or "").strip()
        summary = f"{grievance} [Ruling: {ruling_decision}]" if ruling_decision else grievance
        title = (
            f"Complaint vs {_entity_display_name(other_id)}"
            if role == "complainant"
            else f"Complaint by {_entity_display_name(other_id)}"
        )
        _add(
            {
                "kind": "complaint",
                "id": cid,
                "ts": str(c.get("ts_ruled") or c.get("ts_filed") or ""),
                "title": title,
                "summary": summary[:240],
                "status": str(c.get("status") or "pending"),
                "actors": [other_id] if other_id else [],
                "meeting_id": None,
                "meta": {
                    "complaint_id": cid,
                    "role": role,
                    "requested_remedy": str(c.get("requested_remedy") or ""),
                    "ruling_decision": ruling_decision,
                },
            }
        )

    # 5. Blackboard items
    for it in bb_items:
        if not isinstance(it, Mapping):
            continue
        author_id = _norm_actor(it.get("author_id"), hp)
        target_id = _norm_actor(it.get("target_shade_id"), hp)
        claimed_by = _norm_actor(it.get("claimed_by"), hp)
        if canon not in (author_id, target_id, claimed_by):
            continue
        iid = str(it.get("id") or "")
        actors = []
        for aid in (author_id, target_id, claimed_by):
            if aid and aid != canon and aid not in actors:
                actors.append(aid)
        rel_mtg = str(it.get("related_meeting_id") or "").strip() or None
        _add(
            {
                "kind": "blackboard",
                "id": iid,
                "ts": str(it.get("ts") or ""),
                "title": str(it.get("title") or "Blackboard Note"),
                "summary": str(it.get("body") or it.get("resolution") or "")[:240],
                "status": str(it.get("status") or "open"),
                "actors": actors,
                "meeting_id": rel_mtg,
                "meta": {
                    "bb_kind": str(it.get("kind") or "finding"),
                    "priority": str(it.get("priority") or "normal"),
                    "author_id": author_id or None,
                    "target_shade_id": target_id or None,
                    "claimed_by": claimed_by or None,
                },
            }
        )

    items.sort(key=lambda x: (str(x.get("ts") or ""), str(x.get("id") or "")), reverse=True)
    return items[:limit_interactions]


def _compute_conclave_membership_entry(
    canon: str,
    meeting: Mapping[str, Any],
    hp: Any,
) -> dict[str, Any]:
    conclave_id = str(meeting.get("id") or "").strip()
    caller_id = _norm_actor(meeting.get("caller_id"), hp)
    invitees = _norm_actors_list(meeting.get("invitee_ids") or (), hp)
    attendees = _norm_actors_list(meeting.get("attendees") or (), hp)

    raw_transcript = meeting.get("transcript") or []
    transcript = [t for t in raw_transcript if isinstance(t, Mapping)] if isinstance(raw_transcript, Sequence) else []
    speakers = _norm_actors_list([t.get("speaker_id") for t in transcript], hp)
    participants = _norm_actors_list([caller_id, *invitees, *attendees, *speakers], hp)
    other_participants = [a for a in participants if a != canon]

    rsvps_raw = meeting.get("rsvps") if isinstance(meeting.get("rsvps"), Mapping) else {}
    rsvp_decision: str | None = None
    accepted_count = 0
    rejected_count = 0
    for r_key, r_val in rsvps_raw.items():
        if not isinstance(r_val, Mapping):
            continue
        dec = str(r_val.get("decision") or "").strip().lower()
        if dec in ("accepted", "mandatory"):
            accepted_count += 1
        elif dec in ("rejected", "blocked_exile"):
            rejected_count += 1
        if _norm_actor(r_key, hp) == canon:
            rsvp_decision = dec or None

    my_turn_records = [t for t in transcript if _norm_actor(t.get("speaker_id"), hp) == canon]
    my_turns = len(my_turn_records)
    total_turns = len(transcript)
    turn_share_pct = round((my_turns / total_turns) * 100.0, 1) if total_turns > 0 else 0.0

    accord = meeting.get("accord") if isinstance(meeting.get("accord"), Mapping) else None
    accord_status: str | None = None
    accord_summary = ""
    in_dispatch = False
    in_steps = False
    is_approver = False
    if accord is not None:
        raw_acc_status = str(accord.get("approval_status") or "").strip().lower()
        if raw_acc_status:
            accord_status = raw_acc_status
        elif accord.get("approved") is True:
            accord_status = "approved"
        else:
            accord_status = "pending"
        accord_summary = str(accord.get("summary") or "").strip()[:200]
        dispatch = accord.get("dispatch")
        if isinstance(dispatch, Mapping) and _norm_actor(dispatch.get("shade_id"), hp) == canon:
            in_dispatch = True
        steps = accord.get("steps")
        if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
            in_steps = any(
                isinstance(st, Mapping) and _norm_actor(st.get("shade_id"), hp) == canon
                for st in steps
            )
        approver_id = _norm_actor(accord.get("approver_id") or accord.get("approved_by"), hp)
        is_approver = approver_id == canon

    if caller_id == canon:
        role = "convener"
    elif is_approver:
        role = "arbiter"
    elif (
        canon in attendees
        and my_turns > 0
        and (in_dispatch or in_steps or (total_turns > 0 and (my_turns / total_turns) >= 0.4))
    ):
        role = "lead_delegate"
    elif canon in attendees:
        role = "attendee"
    elif rsvp_decision in ("rejected", "blocked_exile"):
        role = "declined"
    else:
        role = "invitee"

    role_base = _CONCLAVE_ROLE_BASE[role]
    speaking = (
        min(30.0, round((my_turns / total_turns) * 26.0 + min(4.0, my_turns * 1.5), 1))
        if total_turns > 0 and my_turns > 0
        else 0.0
    )

    accord_pts = 0.0
    if accord_status == "approved":
        if caller_id == canon or is_approver:
            accord_pts = 18.0
        elif in_dispatch or in_steps:
            accord_pts = 14.0
        elif canon in attendees:
            accord_pts = 8.0
    elif accord_status == "vetoed":
        if caller_id == canon:
            accord_pts = -8.0
        elif in_dispatch or in_steps:
            accord_pts = -4.0
    elif accord_status == "pending":
        if caller_id == canon or in_dispatch or in_steps:
            accord_pts = 6.0
        elif canon in attendees:
            accord_pts = 3.0

    incoming_bond_delta = 0.0
    raw_bonds = meeting.get("bond_deltas") or []
    if isinstance(raw_bonds, Sequence) and not isinstance(raw_bonds, (str, bytes)):
        for bd in raw_bonds:
            if not isinstance(bd, Mapping):
                continue
            if _norm_actor(bd.get("to_id"), hp) == canon:
                try:
                    incoming_bond_delta += float(bd.get("delta") or 0.0)
                except (TypeError, ValueError):
                    pass

    merit_delta = 0.0
    resentment_delta = 0.0
    raw_psyche = meeting.get("psyche_deltas")
    if isinstance(raw_psyche, Mapping):
        for p_key, p_vals in raw_psyche.items():
            if _norm_actor(p_key, hp) == canon and isinstance(p_vals, Mapping):
                try:
                    merit_delta += float(p_vals.get("merit_score") or p_vals.get("merit") or 0.0)
                except (TypeError, ValueError):
                    pass
                try:
                    resentment_delta += float(p_vals.get("resentment") or 0.0)
                except (TypeError, ValueError):
                    pass
    bond_pts = max(-8.0, min(8.0, incoming_bond_delta * 0.5))
    psyche_pts = max(-4.0, min(6.0, merit_delta * 0.6 - max(0.0, resentment_delta) * 0.2))
    momentum = round(bond_pts + psyche_pts, 1)

    iv_raw = meeting.get("interventions") or []
    interventions_list = [iv for iv in iv_raw if isinstance(iv, Mapping)] if isinstance(iv_raw, Sequence) else []
    iv_pts_raw = 0.0
    for iv in interventions_list:
        actor = _norm_actor(iv.get("actor"), hp)
        target = _norm_actor(iv.get("target_shade_id"), hp)
        act = str(iv.get("action") or "").strip().lower()
        if actor == canon:
            iv_pts_raw += 4.0
        if target == canon:
            if act in _NEG_INTERVENTION_ACTIONS:
                iv_pts_raw -= 6.0
            elif act in _POS_INTERVENTION_ACTIONS:
                iv_pts_raw += 5.0
    interventions_pts = round(max(-10.0, min(8.0, iv_pts_raw)), 1)

    rsvp_pts = (
        round(max(-6.0, min(6.0, accepted_count * 2.0 - rejected_count * 3.0)), 1)
        if caller_id == canon
        else 0.0
    )

    influence_score = round(
        max(0.0, min(100.0, role_base + speaking + accord_pts + momentum + interventions_pts + rsvp_pts)),
        1,
    )

    recent_turns = [
        {
            "round": int(t.get("round") or 0),
            "ts": str(t.get("ts") or ""),
            "stance": str(t.get("stance") or ""),
            "mood_state": str(t.get("mood_state") or ""),
            "text": str(t.get("text") or "")[:200],
        }
        for t in my_turn_records[-3:]
    ]

    drama_summary = meeting.get("drama_summary")
    tension_score = drama_summary.get("tension_score") if isinstance(drama_summary, Mapping) else None
    ts_start = str(meeting.get("ts_start") or "")
    ts_end = str(meeting.get("ts_end") or "")

    return {
        "conclave_id": conclave_id,
        "topic": str(meeting.get("topic") or "Conclave Session"),
        "mode": str(meeting.get("mode") or "unsupervised_conclave"),
        "status": str(meeting.get("status") or "completed"),
        "supervised": bool(meeting.get("supervised")),
        "ts": ts_end or ts_start,
        "ts_start": ts_start,
        "ts_end": ts_end,
        "caller_id": caller_id or None,
        "role": role,
        "rsvp_decision": rsvp_decision,
        "participants": participants,
        "other_participants": other_participants,
        "turn_count": my_turns,
        "total_turns": total_turns,
        "turn_share_pct": turn_share_pct,
        "accord_status": accord_status,
        "accord_summary": accord_summary,
        "incoming_bond_delta": round(incoming_bond_delta, 1),
        "interventions_count": len(interventions_list),
        "tension_score": tension_score,
        "influence_score": influence_score,
        "influence_delta": None,
        "score_breakdown": {
            "role_base": role_base,
            "speaking": speaking,
            "accord": accord_pts,
            "momentum": momentum,
            "interventions": interventions_pts,
            "rsvp": rsvp_pts,
        },
        "recent_turns": recent_turns,
    }


def _meeting_involves_shade(canon: str, meeting: Mapping[str, Any], hp: Any) -> bool:
    if _norm_actor(meeting.get("caller_id"), hp) == canon:
        return True
    for key in ("invitee_ids", "attendees"):
        if canon in _norm_actors_list(meeting.get(key) or (), hp):
            return True
    rsvps = meeting.get("rsvps")
    if isinstance(rsvps, Mapping) and any(_norm_actor(k, hp) == canon for k in rsvps.keys()):
        return True
    transcript = meeting.get("transcript")
    if isinstance(transcript, Sequence) and not isinstance(transcript, (str, bytes)):
        if any(isinstance(t, Mapping) and _norm_actor(t.get("speaker_id"), hp) == canon for t in transcript):
            return True
    return False


def get_shade_conclave_membership(
    shade_id: str,
    *,
    hp: Any = None,
    conclave: Any = None,
    meetings: Sequence[Mapping[str, Any]] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Return conclave membership entries, roles, and bounded per-conclave influence scores for a Shade."""
    canon = _resolve_shade_id(shade_id, hp)
    eff_limit = max(1, min(100, int(limit or 25)))

    raw_meetings: list[Mapping[str, Any]] = []
    if meetings is not None:
        raw_meetings = [m for m in meetings if isinstance(m, Mapping) and _meeting_involves_shade(canon, m, hp)]
    elif conclave is not None and hasattr(conclave, "query_meetings"):
        try:
            cres = conclave.query_meetings(shade_id=canon, limit=eff_limit)
            if isinstance(cres, Mapping):
                raw_meetings = [m for m in (cres.get("meetings") or []) if isinstance(m, Mapping)]
        except Exception:
            logger.debug("Conclave meetings unavailable for membership(%s)", canon, exc_info=True)

    deduped: dict[str, Mapping[str, Any]] = {}
    for m in raw_meetings:
        mid = str(m.get("id") or "").strip()
        if mid and mid not in deduped:
            deduped[mid] = m

    entries = [_compute_conclave_membership_entry(canon, m, hp) for m in deduped.values()]
    entries.sort(key=lambda e: (e["ts"], e["conclave_id"]))

    prev_score: float | None = None
    for entry in entries:
        if prev_score is not None:
            entry["influence_delta"] = round(entry["influence_score"] - prev_score, 1)
        prev_score = entry["influence_score"]

    entries.reverse()
    entries = entries[:eff_limit]

    role_counts: dict[str, int] = {}
    for entry in entries:
        role = entry["role"]
        role_counts[role] = role_counts.get(role, 0) + 1

    influence_scores = [
        {
            "conclave_id": e["conclave_id"],
            "topic": e["topic"],
            "ts": e["ts"],
            "role": e["role"],
            "influence_score": e["influence_score"],
            "influence_delta": e["influence_delta"],
            "turn_share_pct": e["turn_share_pct"],
            "status": e["status"],
            "score_breakdown": e["score_breakdown"],
        }
        for e in entries
    ]

    if entries:
        average_influence = round(sum(e["influence_score"] for e in entries) / len(entries), 1)
        latest_influence: float | None = entries[0]["influence_score"]
        peak_entry = max(entries, key=lambda e: (e["influence_score"], e["ts"]))
        peak_influence = peak_entry["influence_score"]
        peak_conclave_id: str | None = peak_entry["conclave_id"]
        latest_delta = entries[0]["influence_delta"]
        if latest_delta is not None and latest_delta >= 3.0:
            influence_trend = "rising"
        elif latest_delta is not None and latest_delta <= -3.0:
            influence_trend = "falling"
        else:
            influence_trend = "steady"
    else:
        average_influence = 0.0
        latest_influence = None
        peak_influence = 0.0
        peak_conclave_id = None
        influence_trend = "steady"

    shade_info = None
    if hp is not None and hasattr(hp, "get_shade"):
        try:
            shade_info = hp.get_shade(canon)
        except Exception:
            shade_info = None

    return {
        "ok": True,
        "shade_id": canon,
        "alias": str((shade_info or {}).get("alias") or SHADE_DOSSIERS[canon]["alias"]),
        "name": str((shade_info or {}).get("name") or _entity_display_name(canon)),
        "total_conclaves": len(entries),
        "conclave_ids": [e["conclave_id"] for e in entries],
        "conclaves": entries,
        "role_counts": role_counts,
        "influence_scores": influence_scores,
        "average_influence": average_influence,
        "latest_influence": latest_influence,
        "peak_influence": peak_influence,
        "peak_conclave_id": peak_conclave_id,
        "influence_trend": influence_trend,
    }


def build_shade_dossier(
    shade_id: str,
    *,
    hp: Any,
    parliament: Any = None,
    conclave: Any = None,
    autonomy: Any = None,
    limit_interactions: int = 12,
) -> dict[str, Any]:
    """Aggregate ranked memories, faction ties, reciprocal relationships, and recent interactions for a Shade."""
    canon = hp.resolve_shade_alias(shade_id)
    if not canon or canon not in SHADE_IDS:
        raise ValueError(f"Unknown shade_id: {shade_id!r}")

    eff_limit = max(1, min(50, int(limit_interactions or 12)))

    # Snapshot all 6 Shades without holding hp._lock across external calls
    shades_map = {sid: hp.get_shade(sid) for sid in SHADE_IDS}
    shade = shades_map[canon]

    # Snapshot edicts safely
    edicts: list[dict[str, Any]] = []
    if hasattr(hp, "_lock") and hasattr(hp, "_edicts"):
        try:
            with hp._lock:
                edicts = [dict(e) for e in (hp._edicts or []) if isinstance(e, Mapping)]
        except Exception:
            logger.debug("Failed snapshotting hp._edicts", exc_info=True)
    elif hasattr(hp, "get_status"):
        try:
            edicts = [dict(e) for e in ((hp.get_status() or {}).get("edicts") or []) if isinstance(e, Mapping)]
        except Exception:
            logger.debug("Failed reading edicts from hp.get_status()", exc_info=True)

    # Optional engine snapshots (degrade gracefully on error or absence)
    parl_status: dict[str, Any] | None = None
    if parliament is not None and hasattr(parliament, "get_status"):
        try:
            res = parliament.get_status()
            if isinstance(res, Mapping):
                parl_status = dict(res)
        except Exception:
            logger.debug("Parliament status unavailable for dossier(%s)", canon, exc_info=True)

    meetings: list[dict[str, Any]] = []
    if conclave is not None and hasattr(conclave, "query_meetings"):
        try:
            cres = conclave.query_meetings(shade_id=canon, limit=eff_limit)
            if isinstance(cres, Mapping):
                meetings = [dict(m) for m in (cres.get("meetings") or []) if isinstance(m, Mapping)]
        except Exception:
            logger.debug("Conclave meetings unavailable for dossier(%s)", canon, exc_info=True)

    bb_items: list[dict[str, Any]] = []
    bb_obj = getattr(autonomy, "blackboard", None) if autonomy is not None else None
    if bb_obj is not None and hasattr(bb_obj, "list_items"):
        try:
            raw_bb = bb_obj.list_items(limit=60)
            if isinstance(raw_bb, Sequence):
                bb_items = [dict(it) for it in raw_bb if isinstance(it, Mapping)]
        except Exception:
            logger.debug("Blackboard items unavailable for dossier(%s)", canon, exc_info=True)

    bills = list((parl_status or {}).get("bills") or [])
    complaints = list((parl_status or {}).get("complaints") or [])

    memory_highlights, memory_kind_counts, memory_total, memory_pinned_count = _build_memory_highlights(
        shade.get("memories") or [],
        hp,
    )
    relationships = _build_relationships(canon, shades_map, bills, complaints, hp)
    faction = _build_faction_ties(canon, shades_map, parl_status, relationships["peers"], hp)
    recent_interactions = _build_recent_interactions(
        canon,
        meetings=meetings,
        edicts=edicts,
        bills=bills,
        complaints=complaints,
        bb_items=bb_items,
        hp=hp,
        limit_interactions=eff_limit,
    )

    conclave_membership = get_shade_conclave_membership(
        canon,
        hp=hp,
        meetings=meetings,
        limit=eff_limit,
    )

    return {
        "ok": True,
        "shade_id": canon,
        "alias": str(shade.get("alias") or SHADE_DOSSIERS[canon]["alias"]),
        "name": str(shade.get("name") or _entity_display_name(canon)),
        "title": str(shade.get("title") or SHADE_DOSSIERS[canon]["title"]),
        "status": str(shade.get("status") or "active"),
        "mood_state": str(shade.get("mood_state") or "focused"),
        "memory_highlights": memory_highlights,
        "memory_kind_counts": memory_kind_counts,
        "memory_total": memory_total,
        "memory_pinned_count": memory_pinned_count,
        "faction": faction,
        "relationships": relationships,
        "recent_interactions": recent_interactions,
        "conclave_membership": conclave_membership,
    }
