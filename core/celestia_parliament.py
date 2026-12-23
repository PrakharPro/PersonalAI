from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Final
import uuid

from core.bus import Event, Priority
from core.shades import SHADE_DOSSIERS, SHADE_IDS
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

if TYPE_CHECKING:
    from core.shades import HeavenlyPrinciples

logger = logging.getLogger("desktop_friend.celestia_parliament")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PARLIAMENT_PATH = PROJECT_ROOT / "data" / "celestia_parliament.json"

VALID_EFFECT_KINDS: Final[tuple[str, ...]] = (
    "general_statute",
    "mandatory_attendance",
    "handoff_courtesy",
    "soft_cap_adjustment",
    "rivalry_truce",
    "repeal_law",
)

VALID_REMEDIES: Final[tuple[str, ...]] = (
    "warn",
    "mediate",
    "censure",
    "strip_authority",
    "compel_compliance",
    "pardon_complainant",
)

VALID_COMPLAINT_DECISIONS: Final[tuple[str, ...]] = (
    "no_intervention",
    "sovereign_warning",
    "mandate_mediation",
    "tribunal_intervention",
)

MAX_BILLS_HISTORY: Final[int] = 80
MAX_LAWS_HISTORY: Final[int] = 60
MAX_COMPLAINTS_HISTORY: Final[int] = 80


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp(val: int | float, lo: int = -100, hi: int = 100) -> int:
    return max(lo, min(hi, int(round(val))))


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class CelestiaParliamentEngine:
    """Celestia Parliamentary Legislature (>=50% Shade majority + Throne Royal Assent) & Sovereign Complaint Tribunal."""

    def __init__(
        self,
        hp: HeavenlyPrinciples,
        state_path: Path | str | None = None,
        *,
        event_bus: Any = None,
    ) -> None:
        self._hp = hp
        self._state_path = Path(state_path) if state_path is not None else DEFAULT_PARLIAMENT_PATH
        self._event_bus = event_bus
        self._lock = threading.RLock()
        self._bills: list[dict[str, Any]] = []
        self._laws: list[dict[str, Any]] = []
        self._complaints: list[dict[str, Any]] = []
        self._load()
        if hasattr(self._hp, "attach_parliament"):
            self._hp.attach_parliament(self)

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return
            if isinstance(raw.get("bills"), list):
                self._bills = [dict(b) for b in raw["bills"] if isinstance(b, Mapping)][-MAX_BILLS_HISTORY:]
            if isinstance(raw.get("laws"), list):
                self._laws = [dict(l) for l in raw["laws"] if isinstance(l, Mapping)][-MAX_LAWS_HISTORY:]
            if isinstance(raw.get("complaints"), list):
                self._complaints = [dict(c) for c in raw["complaints"] if isinstance(c, Mapping)][-MAX_COMPLAINTS_HISTORY:]
        except Exception:
            logger.warning("Failed loading Celestia Parliament state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        payload = {
            "majority_rule": "gte_50_percent_plus_throne_stamp",
            "majority_threshold_ratio": 0.5,
            "requires_throne_stamp": True,
            "bills": self._bills[-MAX_BILLS_HISTORY:],
            "laws": self._laws[-MAX_LAWS_HISTORY:],
            "complaints": self._complaints[-MAX_COMPLAINTS_HISTORY:],
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting Celestia Parliament state to %s", self._state_path, exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="celestia_parliament", priority=priority)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._bills = []
            self._laws = []
            self._complaints = []
            self._persist_locked()
        return self.get_status()

    # ------------------------------------------------------------------
    # Active Statutory Queries & Machine-Enforced Policy Hooks
    # ------------------------------------------------------------------

    def list_active_laws(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(l) for l in self._laws if str(l.get("status") or "active") == "active"]

    def has_active_effect(self, effect_kind: str) -> bool:
        clean = str(effect_kind or "").strip().lower()
        with self._lock:
            return any(
                str(l.get("status") or "active") == "active" and str(l.get("effect_kind") or "") == clean
                for l in self._laws
            )

    def format_laws_for_prompt(self, *, max_laws: int = 6) -> str:
        active = self.list_active_laws()
        if not active:
            return ""
        lines = []
        for law in active[-max_laws:]:
            lines.append(
                f"- [{law['id']}] {law['title']} (effect={law['effect_kind']}, sponsored by {law['sponsor_name']}, "
                f"passed {law['aye_count']}/{law['eligible_voters']} + Throne Stamp): {law['clause']}"
            )
        return "\n".join(lines)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            active_laws = [dict(l) for l in self._laws if str(l.get("status") or "active") == "active"]
            repealed_laws = [dict(l) for l in self._laws if str(l.get("status") or "") == "repealed"]
            pending_throne_bills = [dict(b) for b in self._bills if b.get("status") == "awaiting_throne_stamp"]
            voting_bills = [dict(b) for b in self._bills if b.get("status") == "voting"]
            open_complaints = [dict(c) for c in self._complaints if c.get("status") == "pending"]
            return {
                "ok": True,
                "majority_rule": ">=50% of active Shades + Final Stamp of Approval from The Throne",
                "majority_threshold_pct": 50,
                "requires_throne_stamp": True,
                "active_laws_count": len(active_laws),
                "pending_throne_bills_count": len(pending_throne_bills),
                "voting_bills_count": len(voting_bills),
                "open_complaints_count": len(open_complaints),
                "active_effects": sorted({str(l.get("effect_kind") or "general_statute") for l in active_laws}),
                "active_laws": list(reversed(active_laws)),
                "repealed_laws": list(reversed(repealed_laws))[:15],
                "bills": list(reversed([dict(b) for b in self._bills]))[:40],
                "complaints": list(reversed([dict(c) for c in self._complaints]))[:40],
            }

    # ------------------------------------------------------------------
    # Parliamentary Floor Voting (>= 50% Active Shades)
    # ------------------------------------------------------------------

    def _deterministic_shade_vote(
        self,
        voter_id: str,
        *,
        sponsor_id: str,
        title: str,
        clause: str,
        effect_kind: str,
        effect_params: Mapping[str, Any],
    ) -> tuple[str, str]:
        """Authentic deterministic vote grounded in Shade domain bias, psyche, and bond with sponsor."""
        v_shade = self._hp.get_shade(voter_id)
        v_name = v_shade["name"]
        if voter_id == sponsor_id:
            return ("aye", f"{v_name} sponsors this bill and votes Aye.")

        bond = int((v_shade.get("bonds") or {}).get(sponsor_id, 0)) if sponsor_id in SHADE_IDS else 10
        score = 8 + (bond // 3)
        low_txt = f"{title} {clause}".lower()

        if effect_kind == "mandatory_attendance":
            if voter_id in ("reason", "death", "time", "economy"):
                score += 18
            elif voter_id == "life":
                score -= 14  # Naberius dislikes being forced into bureaucratic chambers
        elif effect_kind == "handoff_courtesy":
            if voter_id in ("death", "reason", "space", "economy"):
                score += 20
            elif voter_id == "life":
                score -= 8
        elif effect_kind == "soft_cap_adjustment":
            req_daily = int(effect_params.get("daily_soft_cap_tokens") or 600_000)
            if voter_id == "economy":
                score += 20 if req_daily <= 750_000 else -25
            elif voter_id in ("life", "reason"):
                score += 14 if req_daily >= 500_000 else -12
        elif effect_kind == "rivalry_truce":
            if int(v_shade.get("resentment") or 0) >= 65:
                score -= 16
            else:
                score += 15
        elif effect_kind == "repeal_law":
            t_law_id = str(effect_params.get("target_law_id") or "")
            with self._lock:
                orig = next((l for l in self._laws if l.get("id") == t_law_id), None)
            if orig and orig.get("sponsor_id") == voter_id:
                score -= 22

        if "token" in low_txt or "thrift" in low_txt or "soft cap" in low_txt:
            if voter_id == "economy":
                score += 15
        if "checkpoint" in low_txt or "history" in low_txt:
            if voter_id == "time":
                score += 12
        if "verify" in low_txt or "audit" in low_txt or "receipt" in low_txt:
            if voter_id in ("reason", "death"):
                score += 12

        vote = "aye" if score >= 5 else "nay"
        sp_lbl = SHADE_DOSSIERS[sponsor_id]["name"] if sponsor_id in SHADE_DOSSIERS else "the sponsor"
        if vote == "aye":
            reason = f"{v_name} votes Aye: [{title[:55]}] aligns with {v_shade['title']} standards (bond with {sp_lbl}: {bond:+d})."
        else:
            reason = f"{v_name} votes Nay: rejects [{title[:55]}] as overreach into autonomous domain judgment."
        return (vote, reason)

    async def _collect_floor_votes(
        self,
        bill: dict[str, Any],
        eligible_voters: Sequence[str],
        *,
        brain: Any = None,
        runner: Any = None,
        preset_votes: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        sponsor_id = str(bill.get("sponsor_id") or "")
        title = str(bill.get("title") or "")
        clause = str(bill.get("clause") or "")
        effect_kind = str(bill.get("effect_kind") or "general_statute")
        effect_params = bill.get("effect_params") if isinstance(bill.get("effect_params"), Mapping) else {}

        votes: dict[str, dict[str, Any]] = {}
        for sid in eligible_voters:
            if preset_votes and sid in preset_votes:
                pv = preset_votes[sid]
                v_choice = "aye" if str(pv.get("vote") or "aye").strip().lower() in ("aye", "yes", "approve", "for") else "nay"
                votes[sid] = {
                    "shade_id": sid,
                    "shade_name": SHADE_DOSSIERS[sid]["name"],
                    "vote": v_choice,
                    "reason": str(pv.get("reason") or f"Cast {v_choice.upper()}.").strip()[:200],
                    "ts": _now_iso(),
                }
            elif sid == sponsor_id:
                votes[sid] = {
                    "shade_id": sid,
                    "shade_name": SHADE_DOSSIERS[sid]["name"],
                    "vote": "aye",
                    "reason": str(bill.get("rationale") or f"Sponsored [{title[:60]}].").strip()[:200],
                    "ts": _now_iso(),
                }

        remaining = [sid for sid in eligible_voters if sid not in votes]
        if not remaining:
            return votes

        if runner is not None:
            for sid in remaining:
                raw_v = runner("vote", sid, bill)
                res_v = await raw_v if inspect.isawaitable(raw_v) else raw_v
                if isinstance(res_v, Mapping):
                    vc = "aye" if str(res_v.get("vote") or "aye").lower() in ("aye", "yes", "approve") else "nay"
                    vr = str(res_v.get("reason") or f"Voted {vc}.").strip()[:200]
                else:
                    vc = "nay" if "nay" in str(res_v).lower() else "aye"
                    vr = str(res_v or f"Voted {vc}.").strip()[:200]
                votes[sid] = {
                    "shade_id": sid,
                    "shade_name": SHADE_DOSSIERS[sid]["name"],
                    "vote": vc,
                    "reason": vr,
                    "ts": _now_iso(),
                }
            return votes

        # Single ultra-frugal batched nano LLM call for all remaining Shade floor votes (<600 tokens total!)
        if brain is not None and self._hp._has_live_cloud_key(brain):
            try:
                from core.brain import BrainContext, _parse_json_object

                roster_lines = []
                for sid in remaining:
                    sh = self._hp.get_shade(sid)
                    bond = int((sh.get("bonds") or {}).get(sponsor_id, 0)) if sponsor_id in SHADE_IDS else 0
                    roster_lines.append(
                        f"- `{sid}` ({sh['name']}, {sh['title']}): lens=\"{sh['cognitive_bias']}\", "
                        f"status={sh['status']}, resentment={sh['resentment']}, bond_with_sponsor={bond:+d}"
                    )
                sp_name = SHADE_DOSSIERS[sponsor_id]["name"] if sponsor_id in SHADE_DOSSIERS else sponsor_id
                v_prompt = (
                    f"Celestia Parliament Floor Vote on Bill [{bill['id']}] sponsored by {sp_name}:\n"
                    f"Title: {title}\n"
                    f"Statute Clause: {clause}\n"
                    f"Effect Kind: {effect_kind}\n\n"
                    "Each eligible Shade below votes independently (`aye` or `nay`) true to their philosophy, domain, and bond with the sponsor:\n"
                    + "\n".join(roster_lines)
                    + '\n\nRespond JSON only mapping each shade_id to {"vote": "aye"|"nay", "reason": "1 sharp sentence in character"}:'
                )
                bctx = BrainContext(
                    surface="bubble",
                    thread_id=f"parliament_vote_{bill['id']}",
                    system_prompt_override=(
                        "You simulate authentic Parliamentary floor votes for Celestia's Living Shades in strict JSON. "
                        "Zero asterisk roleplay, zero filler."
                    ),
                    isolate_from_kiri_persona=True,
                    speaker_label="Celestia Parliament Clerk",
                    effort_override="none",
                )
                resp = await brain.respond(
                    v_prompt,
                    context=bctx,
                    mode="banter",
                    is_user_reply=False,
                    include_history=False,
                    max_tokens_override=360,
                )
                parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
                if isinstance(parsed, Mapping):
                    for sid in remaining:
                        entry = parsed.get(sid) or parsed.get(SHADE_DOSSIERS[sid]["alias"]) or parsed.get(SHADE_DOSSIERS[sid]["name"])
                        if isinstance(entry, Mapping):
                            raw_c = str(entry.get("vote") or "").strip().lower()
                            if raw_c in ("aye", "nay", "yes", "no"):
                                vc = "aye" if raw_c in ("aye", "yes") else "nay"
                                vr = str(entry.get("reason") or f"Voted {vc}.").strip()[:200]
                                votes[sid] = {
                                    "shade_id": sid,
                                    "shade_name": SHADE_DOSSIERS[sid]["name"],
                                    "vote": vc,
                                    "reason": vr,
                                    "ts": _now_iso(),
                                }
            except Exception:
                logger.debug("Parliament batched LLM vote fell back to deterministic dossier vote", exc_info=True)

        for sid in remaining:
            if sid not in votes:
                vc, vr = self._deterministic_shade_vote(
                    sid,
                    sponsor_id=sponsor_id,
                    title=title,
                    clause=clause,
                    effect_kind=effect_kind,
                    effect_params=effect_params,
                )
                votes[sid] = {
                    "shade_id": sid,
                    "shade_name": SHADE_DOSSIERS[sid]["name"],
                    "vote": vc,
                    "reason": vr,
                    "ts": _now_iso(),
                }
        return votes

    @staticmethod
    def _tally_bill_votes(votes: Mapping[str, Mapping[str, Any]], eligible_count: int) -> dict[str, Any]:
        eff_elig = max(1, int(eligible_count))
        ayes = sum(1 for v in votes.values() if str(v.get("vote") or "").lower() == "aye")
        nays = sum(1 for v in votes.values() if str(v.get("vote") or "").lower() == "nay")
        required_ayes = math.ceil(eff_elig * 0.5)  # >= 50% (e.g. 3 of 6, 3 of 5, 2 of 4)
        aye_pct = round((ayes / float(eff_elig)) * 100.0, 1)
        passed = ayes >= required_ayes
        return {
            "eligible_voters": eff_elig,
            "required_ayes": required_ayes,
            "aye_count": ayes,
            "nay_count": nays,
            "aye_pct": aye_pct,
            "passed_parliament": passed,
        }

    async def propose_bill(
        self,
        sponsor_id: str,
        *,
        title: str,
        clause: str,
        rationale: str = "",
        effect_kind: str = "general_statute",
        effect_params: Mapping[str, Any] | None = None,
        auto_vote: bool = True,
        auto_throne_review: bool = True,
        preset_votes: Mapping[str, Mapping[str, Any]] | None = None,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Introduce a Bill into Celestia Parliament, hold a >=50% Shade vote, and submit passed Bills to The Throne."""
        raw_sp = str(sponsor_id or "reason").strip().lower()
        if raw_sp in ("user", "human"):
            canon_sponsor = "user"
            sponsor_name = "The User"
        elif raw_sp in ("heavenly_principles", "hp", "throne", "sovereign"):
            canon_sponsor = "heavenly_principles"
            sponsor_name = "The Heavenly Principles"
        else:
            resolved = self._hp.resolve_shade_alias(raw_sp)
            if not resolved:
                return {"ok": False, "error": f"Unknown sponsor shade_id: {sponsor_id!r}"}
            sh_sp = self._hp.get_shade(resolved)
            if sh_sp["status"] == "exiled":
                return {
                    "ok": False,
                    "denied": True,
                    "error": f"EXILED_SPONSOR_DENIED: {sh_sp['name']} is exiled and barred from sponsoring Parliamentary Bills.",
                }
            canon_sponsor = resolved
            sponsor_name = sh_sp["name"]

        clean_title = " ".join(str(title or "").split()).strip()[:140]
        clean_clause = " ".join(str(clause or "").split()).strip()[:480]
        if not clean_title or not clean_clause:
            return {"ok": False, "error": "Both bill `title` and statutory `clause` are required."}

        eff_kind = str(effect_kind or "general_statute").strip().lower()
        if eff_kind not in VALID_EFFECT_KINDS:
            eff_kind = "general_statute"
        eff_params = dict(effect_params or {})

        # Deduplicate identical open/enacted bill titles
        with self._lock:
            for existing in reversed(self._bills[-15:]):
                if (
                    str(existing.get("title") or "").lower() == clean_title.lower()
                    and existing.get("status") in ("voting", "awaiting_throne_stamp", "enacted")
                ):
                    return {
                        "ok": True,
                        "deduplicated": True,
                        "bill": dict(existing),
                    }

        status_map = self._hp.get_status()["shades"]
        eligible = [sid for sid in SHADE_IDS if status_map[sid]["status"] != "exiled"]
        if not eligible:
            return {"ok": False, "error": "No active non-exiled Shades available to form a Parliamentary quorum."}

        bill_id = f"bill_{uuid.uuid4().hex[:8]}"
        bill: dict[str, Any] = {
            "id": bill_id,
            "ts_created": _now_iso(),
            "ts_updated": _now_iso(),
            "sponsor_id": canon_sponsor,
            "sponsor_name": sponsor_name,
            "title": clean_title,
            "clause": clean_clause,
            "rationale": " ".join(str(rationale or clean_clause).split()).strip()[:280],
            "effect_kind": eff_kind,
            "effect_params": eff_params,
            "eligible_shades": eligible,
            "votes": {},
            "tally": {
                "eligible_voters": len(eligible),
                "required_ayes": math.ceil(len(eligible) * 0.5),
                "aye_count": 0,
                "nay_count": 0,
                "aye_pct": 0.0,
                "passed_parliament": False,
            },
            "status": "voting",
            "throne_decision": None,
            "throne_stamped_by": None,
            "throne_rationale": "",
            "throne_ts": None,
            "law_id": None,
        }

        if not auto_vote:
            if canon_sponsor in eligible:
                bill["votes"][canon_sponsor] = {
                    "shade_id": canon_sponsor,
                    "shade_name": sponsor_name,
                    "vote": "aye",
                    "reason": bill["rationale"][:200] or f"Sponsored [{clean_title}].",
                    "ts": _now_iso(),
                }
            bill["tally"] = self._tally_bill_votes(bill["votes"], len(eligible))
            with self._lock:
                self._bills.append(bill)
                self._bills = self._bills[-MAX_BILLS_HISTORY:]
                self._persist_locked()
            self._emit("celestia.parliament.bill_proposed", {"bill": bill})
            return {"ok": True, "bill": bill}

        votes = await self._collect_floor_votes(
            bill,
            eligible,
            brain=brain,
            runner=runner,
            preset_votes=preset_votes,
        )
        tally = self._tally_bill_votes(votes, len(eligible))
        bill["votes"] = votes
        bill["tally"] = tally
        bill["status"] = "awaiting_throne_stamp" if tally["passed_parliament"] else "rejected_by_parliament"
        bill["ts_updated"] = _now_iso()

        # Subtle sibling bond shifts from floor alignment with sponsor
        if canon_sponsor in SHADE_IDS:
            with self._hp._lock:
                for vid, vrec in votes.items():
                    if vid == canon_sponsor or vid not in SHADE_IDS:
                        continue
                    delta = 2 if vrec["vote"] == "aye" else -2
                    self._hp._shades[canon_sponsor]["bonds"][vid] = _clamp(
                        int(self._hp._shades[canon_sponsor]["bonds"].get(vid, 0)) + delta
                    )
                    self._hp._shades[vid]["bonds"][canon_sponsor] = _clamp(
                        int(self._hp._shades[vid]["bonds"].get(canon_sponsor, 0)) + (1 if delta > 0 else -1)
                    )
                self._hp._persist_locked()

        with self._lock:
            self._bills.append(bill)
            self._bills = self._bills[-MAX_BILLS_HISTORY:]
            self._persist_locked()

        self._emit("celestia.parliament.bill_voted", {"bill": dict(bill)})

        if tally["passed_parliament"] and auto_throne_review:
            return await self.throne_stamp_bill(
                bill_id,
                decision=None,  # Throne evaluates autonomously!
                actor="heavenly_principles",
                brain=brain,
                runner=runner,
            )

        return {"ok": True, "bill": dict(bill)}

    async def cast_vote(
        self,
        bill_id: str,
        voter_shade_id: str,
        *,
        vote: str,
        reason: str = "",
        auto_advance_if_complete: bool = True,
        auto_throne_review: bool = False,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Cast or update an active Shade's vote on an open Bill."""
        canon = self._hp.resolve_shade_alias(voter_shade_id)
        if not canon:
            return {"ok": False, "error": f"Unknown voter shade_id: {voter_shade_id!r}"}
        v_shade = self._hp.get_shade(canon)
        if v_shade["status"] == "exiled":
            return {"ok": False, "denied": True, "error": f"EXILED_VOTER_DENIED: {v_shade['name']} is exiled and cannot vote."}

        clean_vote = "aye" if str(vote or "").strip().lower() in ("aye", "yes", "approve", "for") else "nay"
        bid = str(bill_id or "").strip()

        should_throne_review = False
        with self._lock:
            bill = next((b for b in self._bills if b.get("id") == bid), None)
            if bill is None:
                return {"ok": False, "not_found": True, "error": f"Bill '{bid}' not found."}
            if bill.get("status") not in ("voting", "awaiting_throne_stamp"):
                return {"ok": False, "error": f"Bill '{bid}' is already closed ({bill.get('status')})."}
            eligible = list(bill.get("eligible_shades") or [sid for sid in SHADE_IDS if self._hp.get_shade(sid)["status"] != "exiled"])
            if canon not in eligible:
                eligible.append(canon)
                bill["eligible_shades"] = eligible
            bill["votes"][canon] = {
                "shade_id": canon,
                "shade_name": v_shade["name"],
                "vote": clean_vote,
                "reason": str(reason or f"{v_shade['name']} voted {clean_vote.upper()}.").strip()[:200],
                "ts": _now_iso(),
            }
            tally = self._tally_bill_votes(bill["votes"], len(eligible))
            bill["tally"] = tally
            bill["ts_updated"] = _now_iso()
            if auto_advance_if_complete and len(bill["votes"]) >= len(eligible):
                bill["status"] = "awaiting_throne_stamp" if tally["passed_parliament"] else "rejected_by_parliament"
                should_throne_review = bool(tally["passed_parliament"] and auto_throne_review)
            elif tally["passed_parliament"] and bill["status"] == "voting" and auto_advance_if_complete and len(bill["votes"]) >= len(eligible):
                bill["status"] = "awaiting_throne_stamp"
            snap = json.loads(json.dumps(bill))
            self._persist_locked()

        self._emit("celestia.parliament.vote_cast", {"bill": snap, "voter": canon, "vote": clean_vote})
        if should_throne_review:
            return await self.throne_stamp_bill(bid, decision=None, actor="heavenly_principles", brain=brain, runner=runner)
        return {"ok": True, "bill": snap}

    # ------------------------------------------------------------------
    # Royal Assent — Final Stamp of Approval from The Throne
    # ------------------------------------------------------------------

    def _apply_law_machine_effects(self, law: Mapping[str, Any]) -> str:
        eff_kind = str(law.get("effect_kind") or "general_statute")
        params = law.get("effect_params") if isinstance(law.get("effect_params"), Mapping) else {}
        if eff_kind == "soft_cap_adjustment":
            run_cap = params.get("per_run_soft_cap_tokens")
            day_cap = params.get("daily_soft_cap_tokens")
            eff_run = max(30_000, min(500_000, int(run_cap))) if run_cap is not None else None
            eff_day = max(150_000, min(2_000_000, int(day_cap))) if day_cap is not None else None
            if eff_run is not None or eff_day is not None:
                self._hp.configure_soft_caps(per_run_soft_cap_tokens=eff_run, daily_soft_cap_tokens=eff_day)
                return f"Adjusted soft caps (run={eff_run or 'unchanged'}, daily={eff_day or 'unchanged'})."
        elif eff_kind == "rivalry_truce":
            with self._hp._lock:
                for a in SHADE_IDS:
                    for b in SHADE_IDS:
                        if a == b:
                            continue
                        cur_b = int(self._hp._shades[a]["bonds"].get(b, 0))
                        if cur_b <= -15:
                            self._hp._shades[a]["bonds"][b] = _clamp(cur_b + 15)
                self._hp._persist_locked()
            return "Lifted severe inter-Shade rivalry bonds by +15 under statutory truce."
        elif eff_kind == "repeal_law":
            t_id = str(params.get("target_law_id") or "").strip()
            if t_id:
                with self._lock:
                    for existing_law in self._laws:
                        if existing_law.get("id") == t_id and existing_law.get("status") == "active":
                            existing_law["status"] = "repealed"
                            existing_law["repealed_ts"] = _now_iso()
                            existing_law["repealed_by_law_id"] = law.get("id")
                            return f"Repealed prior Statute [{t_id}] ({existing_law.get('title')})."
        elif eff_kind == "mandatory_attendance":
            return "Activated +35 Conclave RSVP duty on remediation & high-priority summonses."
        elif eff_kind == "handoff_courtesy":
            return "Protected callers from Oversight censure on peer-declined handoffs."
        return "Enacted into Celestia's binding statutory code."

    async def throne_stamp_bill(
        self,
        bill_id: str,
        *,
        decision: str | None = None,
        rationale: str = "",
        actor: str = "heavenly_principles",
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Grant Royal Assent (`approve`) or Royal Veto (`veto`) from The Throne on a >=50% Parliament-passed Bill."""
        eff_actor = str(actor or "heavenly_principles").strip().lower()
        if eff_actor not in ("heavenly_principles", "hp", "throne", "sovereign", "user"):
            return {
                "ok": False,
                "denied": True,
                "error": "THRONE_STAMP_REQUIRED: Only The Heavenly Principles (or User Sovereign override) may grant the final stamp of approval on Parliamentary Bills.",
            }
        stamp_label = "user_sovereign" if eff_actor == "user" else "heavenly_principles"
        bid = str(bill_id or "").strip()

        with self._lock:
            bill = next((b for b in self._bills if b.get("id") == bid), None)
            if bill is None:
                return {"ok": False, "not_found": True, "error": f"Bill '{bid}' not found."}
            if bill.get("status") in ("enacted", "vetoed_by_throne"):
                return {"ok": True, "already_decided": True, "bill": dict(bill)}
            tally = bill.get("tally") or {}
            if not tally.get("passed_parliament"):
                return {
                    "ok": False,
                    "error": (
                        f"PARLIAMENT_MAJORITY_REQUIRED: Bill '{bid}' only secured {tally.get('aye_count', 0)}/"
                        f"{tally.get('eligible_voters', 6)} Ayes ({tally.get('aye_pct', 0)}%) — below the >=50% threshold."
                    ),
                    "bill": dict(bill),
                }
            bill_snap = json.loads(json.dumps(bill))

        eff_decision = str(decision or "").strip().lower()
        eff_rationale = str(rationale or "").strip()

        if eff_decision not in ("approve", "veto"):
            # Autonomous Sovereign judgment by The Heavenly Principles
            low_clause = f"{bill_snap['title']} {bill_snap['clause']}".lower()
            reckless_cap = (
                bill_snap.get("effect_kind") == "soft_cap_adjustment"
                and int((bill_snap.get("effect_params") or {}).get("daily_soft_cap_tokens") or 600_000) > 1_500_000
            )
            subverts_throne = bool(
                re.search(r"\b(?:abolish\s+the\s+throne|strip\s+heavenly\s+principles|disable\s+essential\s+safeguard|unlimited\s+subagents)\b", low_clause)
            )
            if subverts_throne or reckless_cap:
                eff_decision = "veto"
                eff_rationale = (
                    "Royal Veto by The Heavenly Principles: statute compromises sovereign constitutional safeguards or token sustainability."
                )
            elif runner is not None:
                raw_r = runner("throne_stamp", "heavenly_principles", bill_snap)
                res_r = await raw_r if inspect.isawaitable(raw_r) else raw_r
                if isinstance(res_r, Mapping):
                    eff_decision = "veto" if str(res_r.get("decision") or "approve").lower() == "veto" else "approve"
                    eff_rationale = str(res_r.get("rationale") or "").strip()[:240]
                else:
                    eff_decision = "veto" if "veto" in str(res_r).lower() else "approve"
                    eff_rationale = str(res_r or "").strip()[:240]
            elif brain is not None and self._hp._has_live_cloud_key(brain):
                try:
                    from core.brain import BrainContext, _parse_json_object

                    vote_lines = "\n".join(
                        f"- {v['shade_name']}: {v['vote'].upper()} — {v['reason']}"
                        for v in (bill_snap.get("votes") or {}).values()
                    )
                    t_prompt = (
                        f"As The Heavenly Principles, decide whether to grant your Final Stamp of Approval (`approve`) or Royal Veto (`veto`) "
                        f"to Parliamentary Bill [{bill_snap['id']}] (passed {bill_snap['tally']['aye_count']}/{bill_snap['tally']['eligible_voters']} Ayes, {bill_snap['tally']['aye_pct']}%).\n"
                        f"Sponsor: {bill_snap['sponsor_name']}\n"
                        f"Title: {bill_snap['title']}\n"
                        f"Clause: {bill_snap['clause']}\n"
                        f"Effect: {bill_snap['effect_kind']}\n"
                        f"Shade Floor Votes:\n{vote_lines}\n\n"
                        "Approve constructive statutes that improve coordination, accountability, fairness, or token discipline; "
                        "veto reckless, self-serving, or destabilizing bills.\n"
                        'Respond JSON only: {"decision": "approve|veto", "rationale": "1 authoritative sentence"}'
                    )
                    bctx = BrainContext(
                        surface="bubble",
                        thread_id=f"throne_stamp_{bill_snap['id']}",
                        active_shade_id="heavenly_principles",
                        system_prompt_override="You are The Heavenly Principles ruling on a Parliamentary Bill in strict JSON. Zero asterisk actions.",
                        isolate_from_kiri_persona=True,
                        speaker_label="The Heavenly Principles",
                        effort_override="none",
                    )
                    resp = await brain.respond(
                        t_prompt,
                        context=bctx,
                        mode="banter",
                        is_user_reply=False,
                        include_history=False,
                        max_tokens_override=180,
                    )
                    parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
                    if isinstance(parsed, Mapping):
                        eff_decision = "veto" if str(parsed.get("decision") or "approve").strip().lower() == "veto" else "approve"
                        eff_rationale = str(parsed.get("rationale") or "").strip()[:240]
                except Exception:
                    logger.debug("Throne stamp LLM fallback used for %s", bid, exc_info=True)

            if eff_decision not in ("approve", "veto"):
                eff_decision = "approve"

        if not eff_rationale:
            eff_rationale = (
                f"Royal Assent granted by {'The User & Throne' if stamp_label == 'user_sovereign' else 'The Heavenly Principles'}: enacted into Celestial Law."
                if eff_decision == "approve"
                else f"Royal Veto exercised by {'The User & Throne' if stamp_label == 'user_sovereign' else 'The Heavenly Principles'}."
            )

        enacted_law: dict[str, Any] | None = None
        effect_note = ""
        sp_id = str(bill_snap.get("sponsor_id") or "")

        if eff_decision == "approve":
            law_id = f"law_{uuid.uuid4().hex[:6]}"
            enacted_law = {
                "id": law_id,
                "bill_id": bid,
                "ts_enacted": _now_iso(),
                "status": "active",
                "title": bill_snap["title"],
                "clause": bill_snap["clause"],
                "effect_kind": bill_snap["effect_kind"],
                "effect_params": dict(bill_snap.get("effect_params") or {}),
                "sponsor_id": sp_id,
                "sponsor_name": bill_snap["sponsor_name"],
                "aye_count": bill_snap["tally"]["aye_count"],
                "nay_count": bill_snap["tally"]["nay_count"],
                "eligible_voters": bill_snap["tally"]["eligible_voters"],
                "aye_pct": bill_snap["tally"]["aye_pct"],
                "stamped_by": stamp_label,
                "throne_rationale": eff_rationale,
            }
            effect_note = self._apply_law_machine_effects(enacted_law)
            enacted_law["effect_summary"] = effect_note

        with self._lock:
            bill_mut = next((b for b in self._bills if b.get("id") == bid), None)
            if bill_mut is not None:
                bill_mut["status"] = "enacted" if eff_decision == "approve" else "vetoed_by_throne"
                bill_mut["throne_decision"] = eff_decision
                bill_mut["throne_stamped_by"] = stamp_label
                bill_mut["throne_rationale"] = eff_rationale
                bill_mut["throne_ts"] = _now_iso()
                bill_mut["ts_updated"] = _now_iso()
                if enacted_law is not None:
                    bill_mut["law_id"] = enacted_law["id"]
                    self._laws.append(enacted_law)
                    self._laws = self._laws[-MAX_LAWS_HISTORY:]
                final_bill = json.loads(json.dumps(bill_mut))
            else:
                final_bill = bill_snap
            self._persist_locked()

        # Record official Throne Edict & Shade psyche consequences
        with self._hp._lock:
            if eff_decision == "approve" and enacted_law is not None:
                proc = (
                    f"ROYAL ASSENT [{enacted_law['id'].upper()}] — Parliamentary Statute '{enacted_law['title']}' "
                    f"({enacted_law['aye_count']}/{enacted_law['eligible_voters']} Ayes) receives The Throne's Final Stamp. {eff_rationale}"
                )
                edict = self._hp._append_edict_locked(
                    action="law_enacted",
                    shade_id=sp_id if sp_id in SHADE_IDS else None,
                    proclamation=proc,
                    reason=eff_rationale,
                )
                if sp_id in SHADE_IDS:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sp_id], merit=4, pride=4, loyalty=3, resentment=-4)
                    self._hp._record_memory_locked(
                        self._hp._shades[sp_id],
                        kind="triumph",
                        summary=f"Sponsored Law [{enacted_law['id']}] '{enacted_law['title']}' stamped by The Throne.",
                        weight=7,
                        actors=[sp_id, "heavenly_principles"],
                    )
            else:
                proc = (
                    f"ROYAL VETO [{bid.upper()}] — The Throne withheld assent from Parliamentary Bill "
                    f"'{bill_snap['title']}'. {eff_rationale}"
                )
                edict = self._hp._append_edict_locked(
                    action="bill_vetoed",
                    shade_id=sp_id if sp_id in SHADE_IDS else None,
                    proclamation=proc,
                    reason=eff_rationale,
                )
                if sp_id in SHADE_IDS:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sp_id], resentment=5, pride=-2)
                    self._hp._record_memory_locked(
                        self._hp._shades[sp_id],
                        kind="grievance",
                        summary=f"The Throne vetoed my passed Bill '{bill_snap['title']}': {eff_rationale[:80]}",
                        weight=6,
                        actors=[sp_id, "heavenly_principles"],
                    )
            self._hp._persist_locked()

        self._hp._emit_edict(edict, sp_id if sp_id in SHADE_IDS else None)
        topic = "celestia.parliament.law_enacted" if eff_decision == "approve" else "celestia.parliament.bill_vetoed"
        self._emit(topic, {"bill": final_bill, "law": enacted_law, "edict": edict}, priority=Priority.HIGH)
        return {
            "ok": True,
            "decision": eff_decision,
            "bill": final_bill,
            "law": enacted_law,
            "edict": edict,
        }

    # ------------------------------------------------------------------
    # Shade-to-Throne Complaints & Sovereign Intervention Judgment
    # ------------------------------------------------------------------

    async def file_complaint(
        self,
        complainant_id: str,
        accused_shade_id: str,
        *,
        grievance: str,
        evidence: str = "",
        requested_remedy: str = "warn",
        auto_adjudicate: bool = True,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Allow a Shade to lodge a formal complaint with The Throne against another Shade."""
        raw_comp = str(complainant_id or "").strip().lower()
        canon_comp = self._hp.resolve_shade_alias(raw_comp)
        if not canon_comp:
            return {"ok": False, "error": f"Unknown complainant shade_id: {complainant_id!r}"}
        canon_acc = self._hp.resolve_shade_alias(accused_shade_id)
        if not canon_acc:
            return {"ok": False, "error": f"Unknown accused shade_id: {accused_shade_id!r}"}
        if canon_comp == canon_acc:
            return {"ok": False, "error": "A Shade cannot file a Throne complaint against itself."}

        clean_grievance = " ".join(str(grievance or "").split()).strip()[:420]
        if len(clean_grievance) < 8:
            return {"ok": False, "error": "Complaint `grievance` must state a concrete allegation (>= 8 chars)."}

        eff_remedy = str(requested_remedy or "warn").strip().lower()
        if eff_remedy not in VALID_REMEDIES:
            eff_remedy = "warn"

        comp_shade = self._hp.get_shade(canon_comp)
        acc_shade = self._hp.get_shade(canon_acc)

        # Deduplicate identical recent pending/ruled complaints between same pair
        with self._lock:
            for prev in reversed(self._complaints[-10:]):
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

        with self._lock:
            self._complaints.append(complaint)
            self._complaints = self._complaints[-MAX_COMPLAINTS_HISTORY:]
            self._persist_locked()

        self._emit("celestia.parliament.complaint_filed", {"complaint": dict(complaint)})

        if auto_adjudicate:
            return await self.adjudicate_complaint(
                cid,
                decision=None,  # Throne decides autonomously whether intervention is required!
                actor="heavenly_principles",
                brain=brain,
                runner=runner,
            )
        return {"ok": True, "complaint": dict(complaint)}

    def _evaluate_complaint_heuristics(self, complaint: Mapping[str, Any]) -> tuple[str, str, str]:
        """Gather objective evidence for The Throne's decision on whether intervention is warranted."""
        comp_id = str(complaint["complainant_id"])
        acc_id = str(complaint["accused_id"])
        comp_sh = self._hp.get_shade(comp_id)
        acc_sh = self._hp.get_shade(acc_id)
        griev_low = f"{complaint.get('grievance', '')} {complaint.get('evidence', '')}".lower()
        req_rem = str(complaint.get("requested_remedy") or "warn")

        has_evidence_ref = bool(re.search(r"\b(?:mtg_|bb_|edict_|ov_|aud_)[0-9a-f]{4,12}\b", griev_low))
        acc_over_cap = bool((acc_sh.get("soft_cap") or {}).get("over_daily_soft_cap"))
        acc_err_streak = int(acc_sh.get("error_streak") or 0)
        attendance_law = self.has_active_effect("mandatory_attendance")
        courtesy_law = self.has_active_effect("handoff_courtesy")

        ghosting_claim = bool(
            re.search(
                r"\b(?:declin\w*|ghost\w*|absent|absence|refus\w*\s+.*summon\w*|reject\w*\s+(?:my\s+|a\s+)?handoff|snub\w*)\b",
                griev_low,
            )
        )
        token_waste_claim = bool(re.search(r"\b(?:token|soft\s*cap|subagent|waste|burn)\b", griev_low))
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
        if (token_waste_claim and acc_over_cap) or acc_err_streak >= 2:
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
        eff_actor = str(actor or "heavenly_principles").strip().lower()
        if eff_actor not in ("heavenly_principles", "hp", "throne", "sovereign", "user"):
            return {
                "ok": False,
                "denied": True,
                "error": "THRONE_ADJUDICATION_ONLY: Only The Heavenly Principles (or User override) may adjudicate Throne complaints.",
            }
        judge_label = "user_sovereign" if eff_actor == "user" else "heavenly_principles"
        cid = str(complaint_id or "").strip()

        with self._lock:
            cmp_obj = next((c for c in self._complaints if c.get("id") == cid), None)
            if cmp_obj is None:
                return {"ok": False, "not_found": True, "error": f"Complaint '{cid}' not found."}
            if cmp_obj.get("status") == "ruled" and decision is None:
                return {"ok": True, "already_ruled": True, "complaint": dict(cmp_obj)}
            cmp_snap = json.loads(json.dumps(cmp_obj))

        comp_id = str(cmp_snap["complainant_id"])
        acc_id = str(cmp_snap["accused_id"])
        comp_sh = self._hp.get_shade(comp_id)
        acc_sh = self._hp.get_shade(acc_id)

        heur_dec, heur_act, heur_rat = self._evaluate_complaint_heuristics(cmp_snap)
        eff_dec = str(decision or "").strip().lower()
        eff_act = str(action_taken or "").strip().lower()
        eff_rat = str(rationale or "").strip()

        if eff_dec not in VALID_COMPLAINT_DECISIONS:
            if runner is not None:
                raw_j = runner("complaint", "heavenly_principles", cmp_snap)
                res_j = await raw_j if inspect.isawaitable(raw_j) else raw_j
                if isinstance(res_j, Mapping):
                    cand_d = str(res_j.get("decision") or heur_dec).strip().lower()
                    eff_dec = cand_d if cand_d in VALID_COMPLAINT_DECISIONS else heur_dec
                    eff_act = str(res_j.get("action") or heur_act).strip().lower()
                    eff_rat = str(res_j.get("rationale") or heur_rat).strip()[:260]
                else:
                    eff_dec, eff_act, eff_rat = heur_dec, heur_act, str(res_j or heur_rat)[:260]
            elif brain is not None and self._hp._has_live_cloud_key(brain):
                try:
                    from core.brain import BrainContext, _parse_json_object

                    laws_txt = self.format_laws_for_prompt(max_laws=5) or "- None enacted yet."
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
                        if cand_d in VALID_COMPLAINT_DECISIONS:
                            eff_dec = cand_d
                            eff_act = str(parsed.get("action") or heur_act).strip().lower()
                            eff_rat = str(parsed.get("rationale") or "").strip()[:260]
                except Exception:
                    logger.debug("Complaint adjudication LLM fallback used for %s", cid, exc_info=True)

            if eff_dec not in VALID_COMPLAINT_DECISIONS:
                eff_dec, eff_act, eff_rat = heur_dec, heur_act, heur_rat

        if not eff_act:
            eff_act = (
                "dismissed"
                if eff_dec == "no_intervention"
                else ("censure_accused" if eff_dec == "tribunal_intervention" else "warn_accused")
            )
        if not eff_rat:
            eff_rat = heur_rat

        # Execute concrete Sovereign intervention if warranted!
        edict_issued: dict[str, Any] | None = None
        intervened = eff_dec != "no_intervention"

        if eff_dec == "tribunal_intervention":
            if "pardon_complainant" in eff_act and comp_sh["status"] in ("censured", "stripped"):
                p_res = self._hp.pardon_shade(comp_id, reason=f"Upheld complaint [{cid}]: {eff_rat[:120]}")
                edict_issued = p_res.get("edict")
                with self._hp._lock:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[acc_id], merit=-4, pride=-4, resentment=4)
                    self._hp._record_memory_locked(
                        self._hp._shades[acc_id],
                        kind="edict",
                        summary=f"Rebuked by The Throne on {comp_sh['name']}'s complaint [{cid}]: {eff_rat[:95]}",
                        weight=7,
                        actors=["heavenly_principles", comp_id, acc_id],
                    )
                    self._hp._persist_locked()
            else:
                c_res = self._hp.censure_shade(acc_id, reason=f"Upheld complaint [{cid}] from {comp_sh['name']}: {eff_rat[:120]}")
                edict_issued = c_res.get("edict")
                with self._hp._lock:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[comp_id], merit=2, pride=3, loyalty=2)
                    self._hp._record_memory_locked(
                        self._hp._shades[comp_id],
                        kind="triumph",
                        summary=f"The Throne intervened on my complaint [{cid}] against {acc_sh['name']}.",
                        weight=6,
                        actors=[comp_id, "heavenly_principles", acc_id],
                    )
                    self._hp._persist_locked()
        elif eff_dec in ("sovereign_warning", "mandate_mediation"):
            with self._hp._lock:
                self._hp._apply_psyche_delta_locked(self._hp._shades[acc_id], pride=-3, resentment=2)
                if eff_dec == "mandate_mediation":
                    # Soften mutual rivalry slightly under Sovereign order
                    cur_ab = int(self._hp._shades[acc_id]["bonds"].get(comp_id, 0))
                    cur_ba = int(self._hp._shades[comp_id]["bonds"].get(acc_id, 0))
                    self._hp._shades[acc_id]["bonds"][comp_id] = _clamp(cur_ab + 6)
                    self._hp._shades[comp_id]["bonds"][acc_id] = _clamp(cur_ba + 6)
                self._hp._record_memory_locked(
                    self._hp._shades[acc_id],
                    kind="edict",
                    summary=f"Sovereign Warning on {comp_sh['name']}'s petition [{cid}]: {eff_rat[:95]}",
                    weight=6,
                    actors=["heavenly_principles", comp_id, acc_id],
                )
                self._hp._record_memory_locked(
                    self._hp._shades[comp_id],
                    kind="edict",
                    summary=f"The Throne issued `{eff_dec}` to {acc_sh['name']} on petition [{cid}].",
                    weight=5,
                    actors=[comp_id, "heavenly_principles", acc_id],
                )
                proc = f"SOVEREIGN PETITION RULING [{cid.upper()}] — On {comp_sh['name']}'s complaint against {acc_sh['name']}: {eff_rat}"
                edict_issued = self._hp._append_edict_locked(
                    action="complaint_warning",
                    shade_id=acc_id,
                    proclamation=proc,
                    reason=eff_rat,
                )
                self._hp._persist_locked()
            if edict_issued:
                self._hp._emit_edict(edict_issued, acc_id)
        else:
            # Dismissed (`no_intervention`)
            with self._hp._lock:
                self._hp._apply_psyche_delta_locked(self._hp._shades[comp_id], pride=-2)
                self._hp._record_memory_locked(
                    self._hp._shades[comp_id],
                    kind="grievance",
                    summary=f"The Throne declined intervention on my complaint [{cid}] vs {acc_sh['name']}: {eff_rat[:85]}",
                    weight=4,
                    actors=[comp_id, "heavenly_principles", acc_id],
                )
                self._hp._persist_locked()

        ruling_obj = {
            "decision": eff_dec,
            "intervened": intervened,
            "action": eff_act,
            "judged_by": judge_label,
            "rationale": eff_rat,
            "edict_id": edict_issued.get("id") if isinstance(edict_issued, Mapping) else None,
            "ts": _now_iso(),
        }

        with self._lock:
            cmp_mut = next((c for c in self._complaints if c.get("id") == cid), None)
            if cmp_mut is not None:
                cmp_mut["status"] = "ruled"
                cmp_mut["ts_ruled"] = ruling_obj["ts"]
                cmp_mut["ruling"] = ruling_obj
                final_cmp = json.loads(json.dumps(cmp_mut))
            else:
                final_cmp = {**cmp_snap, "status": "ruled", "ts_ruled": ruling_obj["ts"], "ruling": ruling_obj}
            self._persist_locked()

        self._emit("celestia.parliament.complaint_ruled", {"complaint": final_cmp, "ruling": ruling_obj}, priority=Priority.HIGH if intervened else Priority.NORMAL)
        return {
            "ok": True,
            "intervened": intervened,
            "decision": eff_dec,
            "complaint": final_cmp,
            "ruling": ruling_obj,
            "edict": edict_issued,
        }


def register_parliament_tools(
    registry: ToolRegistry,
    parliament: CelestiaParliamentEngine,
) -> None:
    """Register Parliamentary Legislature & Sovereign Complaint tools for Shades, Throne & Kiri."""

    async def _handle_parliament_ledger(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = parliament.get_status()
        return ToolResult(
            ok=True,
            output=json.dumps(st, ensure_ascii=False, default=str),
            summary=(
                f"parliament ({st['active_laws_count']} active laws, "
                f"{st['pending_throne_bills_count']} awaiting Throne, {st['open_complaints_count']} open complaints)"
            ),
        )

    async def _handle_propose_bill(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sponsor = str(args.get("sponsor_id") or "reason").strip()
        title = str(args.get("title") or "").strip()
        clause = str(args.get("clause") or "").strip()
        rationale = str(args.get("rationale") or "").strip()
        eff_kind = str(args.get("effect_kind") or "general_statute").strip()
        eff_params = args.get("effect_params") if isinstance(args.get("effect_params"), Mapping) else {}
        res = await parliament.propose_bill(
            sponsor,
            title=title,
            clause=clause,
            rationale=rationale,
            effect_kind=eff_kind,
            effect_params=eff_params,
            auto_vote=bool(args.get("auto_vote", True)),
            auto_throne_review=bool(args.get("auto_throne_review", True)),
            brain=ctx.brain,
        )
        b = res.get("bill") or {}
        tally = b.get("tally") or {}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=(
                f"bill {b.get('id', 'err')} ({tally.get('aye_count', 0)}/{tally.get('eligible_voters', 0)} ayes -> {b.get('status')})"
                if res.get("ok")
                else str(res.get("error") or "propose_bill failed")
            ),
        )

    async def _handle_vote_bill(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        bid = str(args.get("bill_id") or "").strip()
        voter = str(args.get("voter_shade_id") or args.get("shade_id") or "").strip()
        vote = str(args.get("vote") or "aye").strip()
        reason = str(args.get("reason") or "").strip()
        res = await parliament.cast_vote(
            bid,
            voter,
            vote=vote,
            reason=reason,
            brain=ctx.brain,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"voted {vote} on {bid}" if res.get("ok") else str(res.get("error") or "vote failed"),
        )

    async def _handle_throne_stamp(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        bid = str(args.get("bill_id") or "").strip()
        dec = str(args.get("decision") or "").strip() or None
        rat = str(args.get("rationale") or "").strip()
        res = await parliament.throne_stamp_bill(
            bid,
            decision=dec,
            rationale=rat,
            actor="heavenly_principles",
            brain=ctx.brain,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"throne {res.get('decision')} {bid}" if res.get("ok") else str(res.get("error") or "stamp failed"),
        )

    async def _handle_file_complaint(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        comp_id = str(args.get("complainant_id") or "").strip()
        acc_id = str(args.get("accused_shade_id") or args.get("target_shade_id") or "").strip()
        grievance = str(args.get("grievance") or args.get("reason") or "").strip()
        evidence = str(args.get("evidence") or "").strip()
        remedy = str(args.get("requested_remedy") or "warn").strip()
        res = await parliament.file_complaint(
            comp_id,
            acc_id,
            grievance=grievance,
            evidence=evidence,
            requested_remedy=remedy,
            auto_adjudicate=bool(args.get("auto_adjudicate", True)),
            brain=ctx.brain,
        )
        cmp_rec = res.get("complaint") or {}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=(
                f"complaint {cmp_rec.get('id')} -> {res.get('decision', cmp_rec.get('status'))}"
                if res.get("ok")
                else str(res.get("error") or "complaint failed")
            ),
        )

    async def _handle_adjudicate_complaint(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        cid = str(args.get("complaint_id") or "").strip()
        dec = str(args.get("decision") or "").strip() or None
        act = str(args.get("action") or "").strip()
        rat = str(args.get("rationale") or "").strip()
        res = await parliament.adjudicate_complaint(
            cid,
            decision=dec,
            action_taken=act,
            rationale=rat,
            actor="heavenly_principles",
            brain=ctx.brain,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"ruled {res.get('decision')} on {cid}" if res.get("ok") else str(res.get("error") or "ruling failed"),
        )

    registry.register(
        ToolSpec(
            name="parliament_ledger",
            description="Inspect Celestia Parliament: active enacted laws (>=50% Shade majority + Throne stamp), recent bills & floor votes, and Shade-to-Throne complaints & rulings.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_parliament_ledger,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="propose_parliament_bill",
            description="Propose a statutory Bill in Celestia Parliament. Passes the floor with >=50% majority of active Shades and enters law upon The Throne's final stamp of approval.",
            parameters={
                "type": "object",
                "properties": {
                    "sponsor_id": {"type": "string", "description": "Sponsoring Shade ID (auto-filled when called by a Shade)"},
                    "title": {"type": "string", "description": "Short statutory title"},
                    "clause": {"type": "string", "description": "Binding rule or governance clause (1-3 crisp sentences)"},
                    "rationale": {"type": "string", "description": "Why Celestia needs this statute"},
                    "effect_kind": {
                        "type": "string",
                        "enum": list(VALID_EFFECT_KINDS),
                        "description": "Machine-enforced statutory hook",
                    },
                    "effect_params": {"type": "object", "description": "Optional parameters (e.g. target_law_id for repeal_law, daily_soft_cap_tokens for soft_cap_adjustment)"},
                },
                "required": ["title", "clause"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_propose_bill,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="vote_parliament_bill",
            description="Cast an active Shade's 'aye' or 'nay' floor vote on an open Parliamentary Bill.",
            parameters={
                "type": "object",
                "properties": {
                    "bill_id": {"type": "string"},
                    "voter_shade_id": {"type": "string"},
                    "vote": {"type": "string", "enum": ["aye", "nay"]},
                    "reason": {"type": "string"},
                },
                "required": ["bill_id", "vote"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_vote_bill,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="throne_stamp_bill",
            description="Throne-only authority: grant The Heavenly Principles' Final Stamp of Approval ('approve') or Royal Veto ('veto') on a >=50% Parliament-passed Bill.",
            parameters={
                "type": "object",
                "properties": {
                    "bill_id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["approve", "veto"]},
                    "rationale": {"type": "string"},
                },
                "required": ["bill_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_throne_stamp,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="file_throne_complaint",
            description="Lodge a formal complaint with The Heavenly Principles against another Shade; The Throne judges whether Sovereign intervention is required.",
            parameters={
                "type": "object",
                "properties": {
                    "complainant_id": {"type": "string", "description": "Complaining Shade ID (auto-filled when called by a Shade)"},
                    "accused_shade_id": {"type": "string", "description": "Accused sibling Shade ID or alias"},
                    "grievance": {"type": "string", "description": "Concrete misconduct, statutory breach, or bad-faith snub"},
                    "evidence": {"type": "string", "description": "Optional meeting_id, blackboard_id, edict_id, or audit receipt"},
                    "requested_remedy": {"type": "string", "enum": list(VALID_REMEDIES)},
                },
                "required": ["accused_shade_id", "grievance"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_file_complaint,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="adjudicate_throne_complaint",
            description="Throne-only authority: judge a Shade's formal complaint and decide whether intervention (no_intervention, sovereign_warning, mandate_mediation, tribunal_intervention) is warranted.",
            parameters={
                "type": "object",
                "properties": {
                    "complaint_id": {"type": "string"},
                    "decision": {"type": "string", "enum": list(VALID_COMPLAINT_DECISIONS)},
                    "action": {"type": "string"},
                    "rationale": {"type": "string"},
                },
                "required": ["complaint_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_adjudicate_complaint,
            mutating=True,
            source="heavenly_principles",
        )
    )
