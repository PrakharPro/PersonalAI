from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import inspect
import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any, Final

from core.bus import Priority
from core.shades import SHADE_IDS

if TYPE_CHECKING:
    from core.celestia_parliament import CelestiaParliamentEngine

logger = logging.getLogger("desktop_friend.celestia_parliament.sibling")

_VALID_REMEDIES: Final[tuple[str, ...]] = (
    "warn", "mediate", "censure", "strip_authority", "compel_compliance", "pardon_complainant",
)
_VALID_COMPLAINT_DECISIONS: Final[tuple[str, ...]] = (
    "no_intervention", "sovereign_warning", "mandate_mediation", "tribunal_intervention",
)
_MAX_COMPLAINTS_HISTORY: Final[int] = 80
_COOLDOWN_EXEMPT_ACTORS: Final[frozenset[str]] = frozenset(
    {"user", "human", "heavenly_principles", "hp", "throne", "sovereign"}
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp(val: int | float, lo: int = -100, hi: int = 100) -> int:
    return max(lo, min(hi, int(round(val))))


class ParliamentEngineSibling:
    """Extracted Shade-to-Throne Complaint Tribunal subsystem for CelestiaParliamentEngine."""

    def __init__(self, engine: CelestiaParliamentEngine) -> None:
        self._engine = engine

    async def file_complaint(
        self,
        complainant_id: str,
        accused_shade_id: str,
        *,
        grievance: str,
        evidence: str = "",
        requested_remedy: str = "warn",
        auto_adjudicate: bool = True,
        bypass_cooldown: bool = False,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Allow a Shade to lodge a formal complaint with The Throne against another Shade."""
        eng = self._engine
        raw_comp = str(complainant_id or "").strip().lower()
        canon_comp = eng._hp.resolve_shade_alias(raw_comp)
        if not canon_comp:
            return {"ok": False, "error": f"Unknown complainant shade_id: {complainant_id!r}"}
        canon_acc = eng._hp.resolve_shade_alias(accused_shade_id)
        if not canon_acc:
            return {"ok": False, "error": f"Unknown accused shade_id: {accused_shade_id!r}"}
        if canon_comp == canon_acc:
            return {"ok": False, "error": "A Shade cannot file a Throne complaint against itself."}

        clean_grievance = " ".join(str(grievance or "").split()).strip()[:420]
        if len(clean_grievance) < 8:
            return {"ok": False, "error": "Complaint `grievance` must state a concrete allegation (>= 8 chars)."}

        eff_remedy = str(requested_remedy or "warn").strip().lower()
        if eff_remedy not in _VALID_REMEDIES:
            eff_remedy = "warn"

        comp_shade = eng._hp.get_shade(canon_comp)
        acc_shade = eng._hp.get_shade(canon_acc)

        cmp_sig = f"complaint:{canon_acc}"
        if canon_comp in SHADE_IDS and not bypass_cooldown and raw_comp not in _COOLDOWN_EXEMPT_ACTORS:
            cd_chk = eng.check_defeat_cooldown(canon_comp, cmp_sig)
            if cd_chk["blocked"]:
                return {
                    "ok": False,
                    "denied": True,
                    "cooldown_blocked": True,
                    "error": (
                        f"DEFEAT_COOLDOWN_ACTIVE: {comp_shade['name']} recently had a Throne complaint against "
                        f"{acc_shade['name']} dismissed ({cd_chk['remaining_seconds']}s remaining; unlocks early on material state change)."
                    ),
                    "remaining_seconds": cd_chk["remaining_seconds"],
                    "cooldown": cd_chk["cooldown"],
                }

        with eng._lock:
            for prev in reversed(eng._complaints[-10:]):
                if (
                    prev.get("complainant_id") == canon_comp
                    and prev.get("accused_id") == canon_acc
                    and prev.get("grievance", "").lower()[:80] == clean_grievance.lower()[:80]
                ):
                    return {"ok": True, "deduplicated": True, "complaint": dict(prev)}

        cid = f"cmp_{uuid.uuid4().hex[:8]}"
        complaint: dict[str, Any] = {
            "id": cid,
            "ts_filed": _now_iso(),
            "ts_ruled": None,
            "complainant_id": canon_comp,
            "complainant_name": comp_shade["name"],
            "accused_id": canon_acc,
            "accused_name": acc_shade["name"],
            "grievance": clean_grievance,
            "evidence": " ".join(str(evidence or "").split()).strip()[:260],
            "requested_remedy": eff_remedy,
            "status": "pending",
            "ruling": None,
        }

        with eng._lock:
            eng._complaints.append(complaint)
            eng._complaints = eng._complaints[-_MAX_COMPLAINTS_HISTORY:]
            eng._persist_locked()

        eng._emit("celestia.parliament.complaint_filed", {"complaint": dict(complaint)})

        if auto_adjudicate:
            return await eng.adjudicate_complaint(
                cid,
                decision=None,
                actor="heavenly_principles",
                brain=brain,
                runner=runner,
            )
        return {"ok": True, "complaint": dict(complaint)}

    def _evaluate_complaint_heuristics(self, complaint: Mapping[str, Any]) -> tuple[str, str, str]:
        """Gather objective evidence for The Throne's decision on whether intervention is warranted."""
        eng = self._engine
        comp_id = str(complaint["complainant_id"])
        acc_id = str(complaint["accused_id"])
        comp_sh = eng._hp.get_shade(comp_id)
        acc_sh = eng._hp.get_shade(acc_id)
        griev_low = f"{complaint.get('grievance', '')} {complaint.get('evidence', '')}".lower()
        req_rem = str(complaint.get("requested_remedy") or "warn")

        has_evidence_ref = bool(re.search(r"\b(?:mtg_|bb_|edict_|ov_|aud_)[0-9a-f]{4,12}\b", griev_low))
        acc_over_cap = bool((acc_sh.get("soft_cap") or {}).get("over_daily_soft_cap"))
        acc_err_streak = int(acc_sh.get("error_streak") or 0)
        attendance_law = eng.has_active_effect("mandatory_attendance")
        courtesy_law = eng.has_active_effect("handoff_courtesy")

        ghosting_claim = bool(
            re.search(
                r"\b(?:declin\w*|ghost\w*|absent|absence|refus\w*\s+.*summon\w*|reject\w*\s+(?:my\s+|a\s+)?handoff|snub\w*)\b",
                griev_low,
            )
        )
        token_waste_claim = bool(re.search(r"\b(?:token|soft\s*cap|subagent|waste|burn)\b", griev_low))
        denial_protest = bool(
            acc_id == "economy"
            and re.search(r"\b(?:denial|denied|deny|bypass|quota|petition|denominator|ceiling|soft\s*cap)\b", griev_low)
        )
        unfair_censure_claim = comp_sh["status"] == "censured" and ghosting_claim

        if unfair_censure_claim and (courtesy_law or has_evidence_ref):
            return (
                "tribunal_intervention",
                "pardon_complainant_and_warn_accused",
                f"The Throne intervenes: {comp_sh['name']} was unfairly penalized after {acc_sh['name']} spurned coordination. "
                f"{comp_sh['name']}'s standing is restored and {acc_sh['name']} is formally warned.",
            )
        if ghosting_claim and (attendance_law or courtesy_law):
            return (
                "tribunal_intervention",
                "censure_accused",
                f"The Throne intervenes: {acc_sh['name']} violated enacted Parliamentary coordination law by spurning sibling duties.",
            )
        if denial_protest:
            return (
                "no_intervention",
                "dismissed",
                f"The Throne declines intervention: {acc_sh['name']} exercised her Economy stewardship mandate judging soft-cap petitions; resolve policy ceilings via Parliament.",
            )
        if (token_waste_claim and acc_over_cap and acc_id != "economy") or acc_err_streak >= 2:
            return (
                "tribunal_intervention" if req_rem in ("censure", "strip_authority") else "sovereign_warning",
                "censure_accused" if req_rem in ("censure", "strip_authority") else "warn_accused",
                f"The Throne upholds {comp_sh['name']}'s complaint: live telemetry confirms {acc_sh['name']}'s excess/faults.",
            )
        if ghosting_claim or has_evidence_ref:
            return (
                "sovereign_warning" if req_rem == "warn" else "mandate_mediation",
                "warn_accused",
                f"The Throne issues a Sovereign Warning to {acc_sh['name']} on {comp_sh['name']}'s documented petition, stopping short of Tribunal stripping.",
            )
        return (
            "no_intervention",
            "dismissed",
            f"The Throne declines intervention: {comp_sh['name']}'s complaint against {acc_sh['name']} reflects ordinary sibling rivalry without statutory breach or verified damage.",
        )

    async def adjudicate_complaint(
        self,
        complaint_id: str,
        *,
        decision: str | None = None,
        action_taken: str = "",
        rationale: str = "",
        actor: str = "heavenly_principles",
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """The Heavenly Principles judges a Shade's complaint and decides whether Sovereign intervention is required."""
        eng = self._engine
        eff_actor = str(actor or "heavenly_principles").strip().lower()
        if eff_actor not in ("heavenly_principles", "hp", "throne", "sovereign", "user"):
            return {
                "ok": False,
                "denied": True,
                "error": "THRONE_ADJUDICATION_ONLY: Only The Heavenly Principles (or User override) may adjudicate Throne complaints.",
            }
        judge_label = "user_sovereign" if eff_actor == "user" else "heavenly_principles"
        cid = str(complaint_id or "").strip()

        with eng._lock:
            cmp_obj = next((c for c in eng._complaints if c.get("id") == cid), None)
            if cmp_obj is None:
                return {"ok": False, "not_found": True, "error": f"Complaint '{cid}' not found."}
            was_already_ruled = cmp_obj.get("status") == "ruled"
            if was_already_ruled and decision is None:
                return {"ok": True, "already_ruled": True, "complaint": dict(cmp_obj)}
            cmp_snap = json.loads(json.dumps(cmp_obj))

        comp_id = str(cmp_snap["complainant_id"])
        acc_id = str(cmp_snap["accused_id"])
        comp_sh = eng._hp.get_shade(comp_id)
        acc_sh = eng._hp.get_shade(acc_id)

        heur_dec, heur_act, heur_rat = eng._evaluate_complaint_heuristics(cmp_snap)
        eff_dec = str(decision or "").strip().lower()
        eff_act = str(action_taken or "").strip().lower()
        eff_rat = str(rationale or "").strip()

        if eff_dec not in _VALID_COMPLAINT_DECISIONS:
            if runner is not None:
                raw_j = runner("complaint", "heavenly_principles", cmp_snap)
                res_j = await raw_j if inspect.isawaitable(raw_j) else raw_j
                if isinstance(res_j, Mapping):
                    cand_d = str(res_j.get("decision") or heur_dec).strip().lower()
                    eff_dec = cand_d if cand_d in _VALID_COMPLAINT_DECISIONS else heur_dec
                    eff_act = str(res_j.get("action") or heur_act).strip().lower()
                    eff_rat = str(res_j.get("rationale") or heur_rat).strip()[:260]
                else:
                    eff_dec, eff_act, eff_rat = heur_dec, heur_act, str(res_j or heur_rat)[:260]
            elif brain is not None and eng._hp._has_live_cloud_key(brain):
                try:
                    from core.brain import BrainContext, _parse_json_object

                    laws_txt = eng.format_laws_for_prompt(max_laws=5) or "- None enacted yet."
                    c_prompt = (
                        "As The Heavenly Principles, judge this formal Shade-against-Shade complaint and decide whether Throne intervention is required.\n"
                        f"- Complainant: {comp_sh['name']} (@{comp_sh['alias']}, status={comp_sh['status']}, merit={comp_sh['merit_score']})\n"
                        f"- Accused: {acc_sh['name']} (@{acc_sh['alias']}, status={acc_sh['status']}, merit={acc_sh['merit_score']}, "
                        f"error_streak={acc_sh['error_streak']}, over_soft_cap={(acc_sh.get('soft_cap') or {}).get('over_daily_soft_cap')})\n"
                        f"- Bond ({comp_sh['name']} -> {acc_sh['name']}): {(comp_sh.get('bonds') or {}).get(acc_id, 0):+d}\n"
                        f"- Grievance: {cmp_snap['grievance']}\n"
                        f"- Evidence: {cmp_snap['evidence'] or '(none cited)'}\n"
                        f"- Requested Remedy: {cmp_snap['requested_remedy']}\n"
                        f"- Enacted Parliamentary Laws:\n{laws_txt}\n\n"
                        "Choose `no_intervention` for petty/unproven rivalry spats; `sovereign_warning` or `mandate_mediation` for moderate friction; "
                        "or `tribunal_intervention` (`action`: `censure_accused` | `pardon_complainant_and_warn_accused`) when a law was broken or real harm/unfairness occurred.\n"
                        'Respond JSON only: {"decision": "no_intervention|sovereign_warning|mandate_mediation|tribunal_intervention", '
                        '"action": "dismissed|warn_accused|mediate_pair|censure_accused|pardon_complainant_and_warn_accused", '
                        '"rationale": "1-2 sovereign sentences"}'
                    )
                    bctx = BrainContext(
                        surface="bubble",
                        thread_id=f"throne_complaint_{cid}",
                        active_shade_id="heavenly_principles",
                        system_prompt_override="You are The Heavenly Principles adjudicating a Shade complaint in strict JSON. Zero asterisk actions.",
                        isolate_from_kiri_persona=True,
                        speaker_label="The Heavenly Principles",
                        effort_override="none",
                        key_lane="crown",
                    )
                    resp = await brain.respond(
                        c_prompt,
                        context=bctx,
                        mode="banter",
                        is_user_reply=False,
                        include_history=False,
                        max_tokens_override=200,
                    )
                    parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
                    if isinstance(parsed, Mapping):
                        cand_d = str(parsed.get("decision") or "").strip().lower()
                        if cand_d in _VALID_COMPLAINT_DECISIONS:
                            eff_dec = cand_d
                            eff_act = str(parsed.get("action") or heur_act).strip().lower()
                            eff_rat = str(parsed.get("rationale") or "").strip()[:260]
                except Exception:
                    logger.debug("Complaint adjudication LLM fallback used for %s", cid, exc_info=True)

            if eff_dec not in _VALID_COMPLAINT_DECISIONS:
                eff_dec, eff_act, eff_rat = heur_dec, heur_act, heur_rat

        if not eff_act:
            eff_act = (
                "dismissed"
                if eff_dec == "no_intervention"
                else ("censure_accused" if eff_dec == "tribunal_intervention" else "warn_accused")
            )
        if not eff_rat:
            eff_rat = heur_rat

        edict_issued: dict[str, Any] | None = None
        intervened = eff_dec != "no_intervention"

        if eff_dec == "tribunal_intervention":
            if "pardon_complainant" in eff_act and comp_sh["status"] in ("censured", "stripped"):
                p_res = eng._hp.pardon_shade(comp_id, reason=f"Upheld complaint [{cid}]: {eff_rat[:120]}")
                edict_issued = p_res.get("edict")
                with eng._hp._lock:
                    eng._hp._apply_psyche_delta_locked(eng._hp._shades[acc_id], merit=-4, pride=-4, resentment=4)
                    eng._hp._record_memory_locked(
                        eng._hp._shades[acc_id],
                        kind="edict",
                        summary=f"Rebuked by The Throne on {comp_sh['name']}'s complaint [{cid}]: {eff_rat[:95]}",
                        weight=7,
                        actors=["heavenly_principles", comp_id, acc_id],
                    )
                    eng._hp._persist_locked()
            else:
                c_res = eng._hp.censure_shade(acc_id, reason=f"Upheld complaint [{cid}] from {comp_sh['name']}: {eff_rat[:120]}")
                edict_issued = c_res.get("edict")
                with eng._hp._lock:
                    eng._hp._apply_psyche_delta_locked(eng._hp._shades[comp_id], merit=2, pride=3, loyalty=2)
                    eng._hp._record_memory_locked(
                        eng._hp._shades[comp_id],
                        kind="triumph",
                        summary=f"The Throne intervened on my complaint [{cid}] against {acc_sh['name']}.",
                        weight=6,
                        actors=[comp_id, "heavenly_principles", acc_id],
                    )
                    eng._hp._persist_locked()
        elif eff_dec in ("sovereign_warning", "mandate_mediation"):
            with eng._hp._lock:
                eng._hp._apply_psyche_delta_locked(eng._hp._shades[acc_id], pride=-3, resentment=2)
                if eff_dec == "mandate_mediation":
                    cur_ab = int(eng._hp._shades[acc_id]["bonds"].get(comp_id, 0))
                    cur_ba = int(eng._hp._shades[comp_id]["bonds"].get(acc_id, 0))
                    eng._hp._shades[acc_id]["bonds"][comp_id] = _clamp(cur_ab + 6)
                    eng._hp._shades[comp_id]["bonds"][acc_id] = _clamp(cur_ba + 6)
                eng._hp._record_memory_locked(
                    eng._hp._shades[acc_id],
                    kind="edict",
                    summary=f"Sovereign Warning on {comp_sh['name']}'s petition [{cid}]: {eff_rat[:95]}",
                    weight=6,
                    actors=["heavenly_principles", comp_id, acc_id],
                )
                eng._hp._record_memory_locked(
                    eng._hp._shades[comp_id],
                    kind="edict",
                    summary=f"The Throne issued `{eff_dec}` to {acc_sh['name']} on petition [{cid}].",
                    weight=5,
                    actors=[comp_id, "heavenly_principles", acc_id],
                )
                proc = f"SOVEREIGN PETITION RULING [{cid.upper()}] — On {comp_sh['name']}'s complaint against {acc_sh['name']}: {eff_rat}"
                edict_issued = eng._hp._append_edict_locked(
                    action="complaint_warning",
                    shade_id=acc_id,
                    proclamation=proc,
                    reason=eff_rat,
                )
                eng._hp._persist_locked()
            if edict_issued:
                eng._hp._emit_edict(edict_issued, acc_id)
        else:
            with eng._hp._lock:
                eng._hp._apply_psyche_delta_locked(eng._hp._shades[comp_id], pride=-2)
                eng._hp._record_memory_locked(
                    eng._hp._shades[comp_id],
                    kind="grievance",
                    summary=f"The Throne declined intervention on my complaint [{cid}] vs {acc_sh['name']}: {eff_rat[:85]}",
                    weight=4,
                    actors=[comp_id, "heavenly_principles", acc_id],
                )
                eng._hp._persist_locked()

        ruling_obj = {
            "decision": eff_dec,
            "intervened": intervened,
            "action": eff_act,
            "judged_by": judge_label,
            "rationale": eff_rat,
            "edict_id": edict_issued.get("id") if isinstance(edict_issued, Mapping) else None,
            "ts": _now_iso(),
        }

        with eng._lock:
            cmp_mut = next((c for c in eng._complaints if c.get("id") == cid), None)
            if cmp_mut is not None:
                cmp_mut["status"] = "ruled"
                cmp_mut["ts_ruled"] = ruling_obj["ts"]
                cmp_mut["ruling"] = ruling_obj
                final_cmp = json.loads(json.dumps(cmp_mut))
            else:
                final_cmp = {**cmp_snap, "status": "ruled", "ts_ruled": ruling_obj["ts"], "ruling": ruling_obj}
            eng._persist_locked()

        if not was_already_ruled and comp_id in SHADE_IDS:
            eng._record_challenge_outcome(
                comp_id,
                challenge_kind="complaint",
                target_key=acc_id,
                signature=f"complaint:{acc_id}",
                outcome="upheld" if intervened else "no_intervention",
                reason=eff_rat,
            )

        eng._emit("celestia.parliament.complaint_ruled", {"complaint": final_cmp, "ruling": ruling_obj}, priority=Priority.HIGH if intervened else Priority.NORMAL)
        return {
            "ok": True,
            "intervened": intervened,
            "decision": eff_dec,
            "complaint": final_cmp,
            "ruling": ruling_obj,
            "edict": edict_issued,
        }
