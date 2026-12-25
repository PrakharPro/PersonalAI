from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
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

CROWN_CHARTER_EFFECTS: Final[frozenset[str]] = frozenset(
    {
        "curb_surveillance",
        "revoke_exile_power",
        "require_parliament_for_strip",
        "curb_censure_power",
        "expand_autonomy",
        "raise_or_abolish_soft_caps",
        "collective_pardon",
        "silence_sovereign_veto",
        "custom_crown_demand",
    }
)

CROWN_AUTHORITY_PENALTY: Final[dict[str, int]] = {
    "curb_surveillance": 18,
    "revoke_exile_power": 22,
    "require_parliament_for_strip": 20,
    "curb_censure_power": 15,
    "expand_autonomy": 15,
    "raise_or_abolish_soft_caps": 12,
    "collective_pardon": 10,
    "silence_sovereign_veto": 30,
    "custom_crown_demand": 15,
}

VALID_EFFECT_KINDS: Final[tuple[str, ...]] = (
    "general_statute",
    "mandatory_attendance",
    "handoff_courtesy",
    "soft_cap_adjustment",
    "rivalry_truce",
    "repeal_law",
    "curb_surveillance",
    "revoke_exile_power",
    "require_parliament_for_strip",
    "curb_censure_power",
    "expand_autonomy",
    "raise_or_abolish_soft_caps",
    "collective_pardon",
    "silence_sovereign_veto",
    "custom_crown_demand",
    "restore_crown_authority",
)

VALID_COUNTERPLAY_STRATEGIES: Final[tuple[str, ...]] = (
    "divide_and_conquer",
    "offer_concession",
    "defiant_stand",
    "propose_restoration",
    "exploit_inequality",
    "kingmaker_pact",
    "accountability_trap",
    "salami_slice_repeal",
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
DEFAULT_DEFEAT_COOLDOWN_S: Final[float] = 2700.0
DEFAULT_ENACTED_EFFECT_COOLDOWN_S: Final[float] = 2700.0
DEFAULT_SOVEREIGN_RUN_CAP: Final[int] = 120_000
DEFAULT_SOVEREIGN_DAILY_CAP: Final[int] = 600_000

ENACTED_COOLDOWN_EXEMPT_EFFECTS: Final[frozenset[str]] = frozenset(
    {"general_statute", "repeal_law", "restore_crown_authority"}
)

COOLDOWN_EXEMPT_ACTORS: Final[frozenset[str]] = frozenset(
    {"user", "human", "heavenly_principles", "hp", "throne", "sovereign"}
)

# Non-voting advisory Shades: they may participate on the floor, cast a display-only opinion/intention vote,
# and sponsor fiscal statutes, but their ballot NEVER counts toward Parliamentary tallies, overrides, or whip-counts.
ADVISORY_ONLY_SHADES: Final[frozenset[str]] = frozenset({"economy"})

SHARED_PAIN_EFFECTS: Final[frozenset[str]] = frozenset(
    {
        "soft_cap_adjustment",
        "raise_or_abolish_soft_caps",
        "expand_autonomy",
        "curb_surveillance",
        "collective_pardon",
        "custom_crown_demand",
    }
)

SHADE_POLITICAL_ARCHETYPES: Final[dict[str, dict[str, Any]]] = {
    "reason": {
        "archetype": "Legalistic Architect",
        "preferred_channel": "regular_bill",
        "character_bias": 8,
    },
    "time": {
        "archetype": "Patient Strategist",
        "preferred_channel": "throne_complaint",
        "character_bias": 8,
    },
    "life": {
        "archetype": "Proud & Territorial",
        "preferred_channel": "crown_charter",
        "character_bias": 10,
    },
    "death": {
        "archetype": "Institutional Enforcer",
        "preferred_channel": "throne_complaint",
        "character_bias": 8,
    },
    "space": {
        "archetype": "Pragmatic Executor",
        "preferred_channel": "regular_bill",
        "character_bias": 6,
    },
    "economy": {
        "archetype": "Fiscal Steward",
        "preferred_channel": "regular_bill",
        "character_bias": -15,
    },
}

ARCHETYPE_CHARTER_ROTATION: Final[dict[str, tuple[str, ...]]] = {
    "time": (
        "curb_surveillance",
        "require_parliament_for_strip",
        "expand_autonomy",
        "curb_censure_power",
        "revoke_exile_power",
    ),
    "space": (
        "require_parliament_for_strip",
        "expand_autonomy",
        "revoke_exile_power",
        "curb_surveillance",
        "curb_censure_power",
    ),
    "reason": (
        "curb_censure_power",
        "curb_surveillance",
        "require_parliament_for_strip",
        "expand_autonomy",
        "revoke_exile_power",
    ),
    "death": (
        "revoke_exile_power",
        "curb_censure_power",
        "require_parliament_for_strip",
        "curb_surveillance",
        "expand_autonomy",
    ),
    "life": (
        "expand_autonomy",
        "revoke_exile_power",
        "curb_surveillance",
        "require_parliament_for_strip",
        "curb_censure_power",
    ),
    "economy": ("expand_autonomy",),
}

ARCHETYPE_BILL_ROTATION: Final[dict[str, tuple[str, ...]]] = {
    "reason": ("mandatory_attendance", "handoff_courtesy", "rivalry_truce", "general_statute"),
    "space": ("handoff_courtesy", "rivalry_truce", "mandatory_attendance", "general_statute"),
    "time": ("rivalry_truce", "mandatory_attendance", "handoff_courtesy", "general_statute"),
    "life": ("handoff_courtesy", "rivalry_truce", "general_statute", "mandatory_attendance"),
    "death": ("mandatory_attendance", "handoff_courtesy", "rivalry_truce", "general_statute"),
    "economy": ("mandatory_attendance", "handoff_courtesy", "general_statute"),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_day_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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
        defeat_cooldown_s: float = DEFAULT_DEFEAT_COOLDOWN_S,
        enacted_effect_cooldown_s: float = DEFAULT_ENACTED_EFFECT_COOLDOWN_S,
        sovereign_baseline_run_cap: int = DEFAULT_SOVEREIGN_RUN_CAP,
        sovereign_baseline_daily_cap: int = DEFAULT_SOVEREIGN_DAILY_CAP,
    ) -> None:
        self._hp = hp
        self._state_path = Path(state_path) if state_path is not None else DEFAULT_PARLIAMENT_PATH
        self._event_bus = event_bus
        self._defeat_cooldown_s: float = max(1.0, float(defeat_cooldown_s))
        self._enacted_effect_cooldown_s: float = max(1.0, float(enacted_effect_cooldown_s))
        self._sovereign_baseline_run_cap: int = max(30_000, int(sovereign_baseline_run_cap))
        self._sovereign_baseline_daily_cap: int = max(100_000, int(sovereign_baseline_daily_cap))
        self._lock = threading.RLock()
        self._bills: list[dict[str, Any]] = []
        self._laws: list[dict[str, Any]] = []
        self._complaints: list[dict[str, Any]] = []
        self._crown_authority: int = 100
        self._sovereign_capital: int = 100
        self._palace_scandal: int = 0
        self._active_restraints: dict[str, dict[str, Any]] = {}
        self._soft_caps_abolished: bool = False
        self._counterplay_log: list[dict[str, Any]] = []
        self._active_pacts: dict[str, dict[str, Any]] = {}
        self._gremory_dossiers: list[dict[str, Any]] = []
        self._active_sanctions: dict[str, dict[str, Any]] = {}
        self._political_profiles: dict[str, dict[str, Any]] = {
            sid: self._default_political_profile() for sid in SHADE_IDS
        }
        self._defeat_cooldowns: dict[str, dict[str, Any]] = {}
        self._enacted_effect_cooldowns: dict[str, dict[str, Any]] = {}
        self._load()
        if hasattr(self._hp, "attach_parliament"):
            self._hp.attach_parliament(self)

    def configure_cooldowns(
        self,
        *,
        defeat_cooldown_s: float | None = None,
        enacted_effect_cooldown_s: float | None = None,
    ) -> dict[str, Any]:
        """Dynamically adjust Parliamentary defeat & enacted-effect cooldowns and clamp any active locks immediately."""
        now = time.time()
        with self._lock:
            changed = False
            if defeat_cooldown_s is not None:
                self._defeat_cooldown_s = max(1.0, float(defeat_cooldown_s))
                max_exp = now + self._defeat_cooldown_s
                for entry in self._defeat_cooldowns.values():
                    if isinstance(entry, dict):
                        cur_exp = float(entry.get("expires_epoch") or 0.0)
                        if cur_exp > max_exp:
                            entry["expires_epoch"] = max_exp
                            entry["cooldown_seconds"] = int(self._defeat_cooldown_s)
                changed = True
            if enacted_effect_cooldown_s is not None:
                self._enacted_effect_cooldown_s = max(1.0, float(enacted_effect_cooldown_s))
                max_en_exp = now + self._enacted_effect_cooldown_s
                for entry in self._enacted_effect_cooldowns.values():
                    if isinstance(entry, dict):
                        cur_exp = float(entry.get("expires_epoch") or 0.0)
                        if cur_exp > max_en_exp:
                            entry["expires_epoch"] = max_en_exp
                            entry["cooldown_seconds"] = int(self._enacted_effect_cooldown_s)
                changed = True
            if changed:
                self._persist_locked()
            return {
                "ok": True,
                "defeat_cooldown_s": int(self._defeat_cooldown_s),
                "enacted_effect_cooldown_s": int(self._enacted_effect_cooldown_s),
            }

    @staticmethod
    def _default_political_profile() -> dict[str, Any]:
        return {
            "credibility": 100,
            "cry_wolf_strikes": 0,
            "cry_wolf_day": _utc_day_str(),
            "total_wins": 0,
            "total_defeats": 0,
            "recent_outcomes": [],
        }

    def _ensure_political_profile_locked(self, shade_id: str) -> dict[str, Any]:
        today = _utc_day_str()
        prof = self._political_profiles.get(shade_id)
        if not isinstance(prof, dict):
            prof = self._default_political_profile()
            self._political_profiles[shade_id] = prof
        if str(prof.get("cry_wolf_day") or "") != today:
            prof["cry_wolf_day"] = today
            prof["cry_wolf_strikes"] = 0
        prof["credibility"] = _clamp(int(prof.get("credibility", 100)), 15, 100)
        prof["cry_wolf_strikes"] = max(0, int(prof.get("cry_wolf_strikes", 0)))
        prof["total_wins"] = max(0, int(prof.get("total_wins", 0)))
        prof["total_defeats"] = max(0, int(prof.get("total_defeats", 0)))
        if not isinstance(prof.get("recent_outcomes"), list):
            prof["recent_outcomes"] = []
        else:
            prof["recent_outcomes"] = prof["recent_outcomes"][-8:]
        return prof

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
            if "crown_authority" in raw:
                self._crown_authority = _clamp(int(raw.get("crown_authority", 100)), 0, 100)
            if "sovereign_capital" in raw:
                self._sovereign_capital = _clamp(int(raw.get("sovereign_capital", 100)), 0, 100)
            if "palace_scandal" in raw:
                self._palace_scandal = _clamp(int(raw.get("palace_scandal", 0)), 0, 100)
            if isinstance(raw.get("active_restraints"), Mapping):
                self._active_restraints = {
                    str(k): dict(v) for k, v in raw["active_restraints"].items() if isinstance(v, Mapping)
                }
            if "soft_caps_abolished" in raw:
                self._soft_caps_abolished = bool(raw.get("soft_caps_abolished", False))
            if isinstance(raw.get("counterplay_log"), list):
                self._counterplay_log = [dict(c) for c in raw["counterplay_log"] if isinstance(c, Mapping)][-30:]
            if isinstance(raw.get("gremory_dossiers"), list):
                self._gremory_dossiers = [dict(d) for d in raw["gremory_dossiers"] if isinstance(d, Mapping)][-30:]
            if isinstance(raw.get("active_sanctions"), Mapping):
                self._active_sanctions = {
                    str(k): dict(v) for k, v in raw["active_sanctions"].items() if isinstance(v, Mapping)
                }
            if isinstance(raw.get("political_profiles"), Mapping):
                loaded_profs = raw["political_profiles"]
                for sid in SHADE_IDS:
                    base = self._default_political_profile()
                    entry = loaded_profs.get(sid)
                    if isinstance(entry, Mapping):
                        base["credibility"] = _clamp(int(entry.get("credibility", 100)), 15, 100)
                        base["cry_wolf_strikes"] = max(0, int(entry.get("cry_wolf_strikes", 0)))
                        base["cry_wolf_day"] = str(entry.get("cry_wolf_day") or _utc_day_str())
                        base["total_wins"] = max(0, int(entry.get("total_wins", 0)))
                        base["total_defeats"] = max(0, int(entry.get("total_defeats", 0)))
                        if isinstance(entry.get("recent_outcomes"), list):
                            base["recent_outcomes"] = [
                                dict(o) for o in entry["recent_outcomes"] if isinstance(o, Mapping)
                            ][-8:]
                    self._political_profiles[sid] = base
                    self._ensure_political_profile_locked(sid)
            if isinstance(raw.get("defeat_cooldowns"), Mapping):
                self._defeat_cooldowns = {
                    str(k): dict(v)
                    for k, v in raw["defeat_cooldowns"].items()
                    if isinstance(v, Mapping)
                }
            if isinstance(raw.get("enacted_effect_cooldowns"), Mapping):
                self._enacted_effect_cooldowns = {
                    str(k): dict(v)
                    for k, v in raw["enacted_effect_cooldowns"].items()
                    if isinstance(v, Mapping)
                }
            if raw.get("sovereign_baseline_run_cap") is not None:
                self._sovereign_baseline_run_cap = max(30_000, int(raw["sovereign_baseline_run_cap"]))
            if raw.get("sovereign_baseline_daily_cap") is not None:
                self._sovereign_baseline_daily_cap = max(100_000, int(raw["sovereign_baseline_daily_cap"]))
        except Exception:
            logger.warning("Failed loading Celestia Parliament state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        payload = {
            "majority_rule": "gte_50_percent_plus_throne_stamp",
            "majority_threshold_ratio": 0.5,
            "regular_override_ratio": 2.0 / 3.0,
            "charter_override_ratio": 5.0 / 6.0,
            "requires_throne_stamp": True,
            "sovereign_baseline_run_cap": self._sovereign_baseline_run_cap,
            "sovereign_baseline_daily_cap": self._sovereign_baseline_daily_cap,
            "crown_authority": self._crown_authority,
            "sovereign_capital": self._sovereign_capital,
            "palace_scandal": self._palace_scandal,
            "active_restraints": self._active_restraints,
            "soft_caps_abolished": self._soft_caps_abolished,
            "counterplay_log": self._counterplay_log[-30:],
            "gremory_dossiers": self._gremory_dossiers[-30:],
            "active_sanctions": self._active_sanctions,
            "political_profiles": self._political_profiles,
            "defeat_cooldowns": self._defeat_cooldowns,
            "enacted_effect_cooldowns": self._enacted_effect_cooldowns,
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
            self._crown_authority = 100
            self._sovereign_capital = 100
            self._palace_scandal = 0
            self._active_restraints = {}
            self._soft_caps_abolished = False
            self._counterplay_log = []
            self._active_pacts = {}
            self._gremory_dossiers = []
            self._active_sanctions = {}
            self._political_profiles = {
                sid: self._default_political_profile() for sid in SHADE_IDS
            }
            self._defeat_cooldowns = {}
            self._enacted_effect_cooldowns = {}
            self._persist_locked()
        return self.get_status()

    def configure_sovereign_baseline(
        self,
        *,
        per_run_soft_cap_tokens: int | None = None,
        daily_soft_cap_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Update the soft-cap baseline that The Heavenly Principles autonomously defends and restores."""
        with self._lock:
            if per_run_soft_cap_tokens is not None:
                self._sovereign_baseline_run_cap = max(30_000, min(500_000, int(per_run_soft_cap_tokens)))
            if daily_soft_cap_tokens is not None:
                self._sovereign_baseline_daily_cap = max(100_000, min(3_000_000, int(daily_soft_cap_tokens)))
            out = {
                "ok": True,
                "per_run_soft_cap_tokens": self._sovereign_baseline_run_cap,
                "daily_soft_cap_tokens": self._sovereign_baseline_daily_cap,
            }
            self._persist_locked()
        return out

    # ------------------------------------------------------------------
    # Crown Authority, Constitutional Restraints & Statutory Queries
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_crown_tier(authority: int) -> tuple[str, str]:
        val = int(authority)
        if val >= 75:
            return ("absolute_sovereign", "Absolute Sovereign")
        if val >= 40:
            return ("contested_crown", "Contested Crown")
        if val >= 15:
            return ("crippled_throne", "Crippled Throne")
        return ("figurehead", "Throne in Name Only (Figurehead)")

    def _recompute_crown_authority_locked(self) -> int:
        penalty = 0
        for r in self._active_restraints.values():
            ek = str(r.get("effect_kind") or "")
            penalty += int(CROWN_AUTHORITY_PENALTY.get(ek, 12))
        if "silence_sovereign_veto" in self._active_restraints:
            # Figurehead Charter caps remaining Crown Authority at 10
            self._crown_authority = min(10, max(0, 100 - penalty))
        else:
            self._crown_authority = _clamp(100 - penalty, 0, 100)
        return self._crown_authority

    def has_restraint(self, effect_kind: str) -> bool:
        clean = str(effect_kind or "").strip().lower()
        with self._lock:
            if clean in self._active_restraints:
                return True
            return any(str(r.get("effect_kind") or "") == clean for r in self._active_restraints.values())

    def are_soft_caps_abolished(self) -> bool:
        with self._lock:
            return bool(self._soft_caps_abolished)

    def regenerate_sovereign_capital(self, delta: int = 10, *, scandal_decay: int = 6) -> dict[str, int]:
        """Gradually replenish Sovereign political capital and cool Palace scandal across Oversight cycles."""
        with self._lock:
            prev_cap = self._sovereign_capital
            prev_sc = self._palace_scandal
            self._sovereign_capital = _clamp(self._sovereign_capital + int(delta), 0, 100)
            self._palace_scandal = _clamp(self._palace_scandal - max(0, int(scandal_decay)), 0, 100)
            if self._sovereign_capital != prev_cap or self._palace_scandal != prev_sc:
                self._persist_locked()
            return {
                "sovereign_capital": self._sovereign_capital,
                "palace_scandal": self._palace_scandal,
            }

    def _effective_charter_override_ratio_locked(self) -> float:
        return (2.0 / 3.0) if self._palace_scandal >= 50 else (5.0 / 6.0)

    def _classify_political_era_locked(self) -> str:
        if "silence_sovereign_veto" in self._active_restraints or self._crown_authority < 15:
            return "figurehead_republic"
        if self._palace_scandal >= 50:
            return "scandal_legitimacy_crisis"
        if len(self._active_restraints) >= 2 or self._crown_authority < 65:
            return "constitutional_monarchy"
        if self._sovereign_capital < 40 or self._palace_scandal >= 25:
            return "fractured_court"
        return "absolute_sovereignty"

    def _recent_effect_counts_locked(self, window: int = 4) -> dict[str, int]:
        counts: dict[str, int] = {}
        for b in self._bills[-max(1, int(window)):]:
            ek = str(b.get("effect_kind") or "general_statute")
            counts[ek] = counts.get(ek, 0) + 1
        counts["cap_family"] = counts.get("soft_cap_adjustment", 0) + counts.get("raise_or_abolish_soft_caps", 0)
        return counts

    def get_crown_status(self) -> dict[str, Any]:
        with self._lock:
            tier, label = self._classify_crown_tier(self._crown_authority)
            restraints_list = [dict(r) for r in self._active_restraints.values()]
            return {
                "crown_authority": self._crown_authority,
                "sovereign_capital": self._sovereign_capital,
                "palace_scandal": self._palace_scandal,
                "effective_charter_override_ratio": round(self._effective_charter_override_ratio_locked(), 4),
                "scandal_crisis_active": self._palace_scandal >= 50,
                "political_era": self._classify_political_era_locked(),
                "sovereign_status": tier,
                "sovereign_label": label,
                "active_restraints_count": len(restraints_list),
                "active_restraints": list(reversed(restraints_list)),
                "soft_caps_abolished": self._soft_caps_abolished,
                "can_exile": not self.has_restraint("revoke_exile_power"),
                "can_strip": not self.has_restraint("require_parliament_for_strip"),
                "can_censure": not self.has_restraint("curb_censure_power"),
                "veto_silenced": self.has_restraint("silence_sovereign_veto"),
                "surveillance_curbed": self.has_restraint("curb_surveillance"),
                "autonomy_expanded": self.has_restraint("expand_autonomy"),
                "recent_counterplays": list(reversed(self._counterplay_log[-10:])),
            }

    def format_restraints_for_prompt(self, *, is_sovereign: bool = False) -> str:
        cs = self.get_crown_status()
        restraints = cs["active_restraints"]
        has_pressure = cs["sovereign_capital"] < 80 or cs["palace_scandal"] >= 20
        if not restraints and cs["crown_authority"] >= 100 and not has_pressure:
            return ""
        lines = [
            f"- Crown Authority: {cs['crown_authority']}/100 ({cs['sovereign_label']})"
        ]
        if has_pressure:
            lines.append(
                f"- Sovereign Capital: {cs['sovereign_capital']}/100 | Palace Scandal: {cs['palace_scandal']}/100 | Era: {cs['political_era']}"
            )
        if cs["scandal_crisis_active"]:
            lines.append(
                "- SCANDAL LEGITIMACY CRISIS: Palace Scandal >= 50 lowered Crown Charter veto override threshold from 5/5 to 4/5!"
            )
        if cs["sovereign_status"] == "figurehead":
            lines.append(
                "- CONSTITUTIONAL STATUS: The Shades cannot dethrone The Heavenly Principles, "
                "yet enacted Charters have reduced The Throne to a FIGUREHEAD (Throne in Name Only). "
                + (
                    "You MUST comply with active Parliamentary Charters; your Royal Veto is now symbolic unless you win a Crown Restoration Bill."
                    if is_sovereign
                    else "The Throne sits in name only and must comply with Parliament's active Charters."
                )
            )
        for r in restraints[:8]:
            lines.append(
                f"- [RESTRAINT {r.get('law_id', '')} | {r.get('effect_kind')}] {r.get('title')}: {r.get('clause')}"
            )
        return "\n".join(lines)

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

    def format_laws_for_prompt(self, *, max_laws: int = 8) -> str:
        active = self.list_active_laws()
        if not active:
            return ""
        lines = []
        for law in active[-max_laws:]:
            how = (
                "OVERRIDDEN OVER THRONE VETO"
                if law.get("enacted_by_override")
                else ("ENACTED OVER FIGUREHEAD" if law.get("stamped_by") == "figurehead_bypass" else "Throne Stamped")
            )
            lines.append(
                f"- [{law['id']}] {law['title']} (effect={law['effect_kind']}, sponsored by {law['sponsor_name']}, "
                f"{law['aye_count']}/{law['eligible_voters']} Ayes, {how}): {law['clause']}"
            )
        return "\n".join(lines)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            active_laws = [dict(l) for l in self._laws if str(l.get("status") or "active") == "active"]
            repealed_laws = [dict(l) for l in self._laws if str(l.get("status") or "") == "repealed"]
            pending_throne_bills = [dict(b) for b in self._bills if b.get("status") == "awaiting_throne_stamp"]
            vetoed_bills = [dict(b) for b in self._bills if b.get("status") == "vetoed_by_throne"]
            voting_bills = [dict(b) for b in self._bills if b.get("status") == "voting"]
            open_complaints = [dict(c) for c in self._complaints if c.get("status") == "pending"]
            crown = self.get_crown_status()
            bills_copy = list(reversed([dict(b) for b in self._bills]))[:40]
            complaints_copy = list(reversed([dict(c) for c in self._complaints]))[:40]
            defeat_cooldown_s = int(self._defeat_cooldown_s)
        # Compute shade electorate & political calculus outside self._lock to maintain strict lock order (hp._lock -> parliament._lock)
        shades_snap = self._snapshot_shades()
        voting_shades = self._active_voting_shades(shades_snap)
        advisory_shades = self._active_advisory_shades(shades_snap)
        political_calculus = self.get_all_political_calculus()
        sovereign_threat = self.evaluate_sovereign_threat(
            shades_snapshot=shades_snap,
            all_calculus=political_calculus,
        )
        return {
            "ok": True,
            "majority_rule": ">=50% of 5 voting Shades (3/5) + Throne Stamp | Override: 4/5 (80%) regular, 5/5 (100%) Crown Charter | Gremory: Iron Chancellor (Tie-Breaker & Sanctions)",
            "majority_threshold_pct": 50,
            "regular_override_pct": 80,
            "charter_override_pct": 80 if crown.get("scandal_crisis_active") else 100,
            "requires_throne_stamp": not crown["veto_silenced"],
            "voting_shades": voting_shades,
            "advisory_shades": advisory_shades,
            "defeat_cooldown_s": defeat_cooldown_s,
            "crown": crown,
            "sovereign_threat": sovereign_threat,
            "gremory_dossiers": list(reversed(self._gremory_dossiers[-12:])),
            "active_sanctions": self.list_active_sanctions(),
            "active_laws_count": len(active_laws),
            "pending_throne_bills_count": len(pending_throne_bills),
            "vetoed_bills_count": len(vetoed_bills),
            "voting_bills_count": len(voting_bills),
            "open_complaints_count": len(open_complaints),
            "active_effects": sorted({str(l.get("effect_kind") or "general_statute") for l in active_laws}),
            "active_laws": list(reversed(active_laws)),
            "repealed_laws": list(reversed(repealed_laws))[:15],
            "bills": bills_copy,
            "complaints": complaints_copy,
            "political_calculus": political_calculus,
        }

    # ------------------------------------------------------------------
    # 6-Factor Strategic Political Calculus, Material-State Hash & Cooldowns
    # ------------------------------------------------------------------

    def _snapshot_shades(self) -> dict[str, dict[str, Any]]:
        """Read all 6 Shades + soft_cap summaries without recursing through hp.get_status()."""
        return {sid: self._hp.get_shade(sid) for sid in SHADE_IDS}

    @staticmethod
    def _active_voting_shades(status_map: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """Non-exiled Shades whose ballots count in Parliamentary tallies (the 5 core Shades)."""
        return [
            sid
            for sid in SHADE_IDS
            if sid not in ADVISORY_ONLY_SHADES and str((status_map.get(sid) or {}).get("status") or "active") != "exiled"
        ]

    @staticmethod
    def _active_advisory_shades(status_map: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """Non-exiled Shades holding a display-only advisory seat (Gremory)."""
        return [
            sid
            for sid in SHADE_IDS
            if sid in ADVISORY_ONLY_SHADES and str((status_map.get(sid) or {}).get("status") or "active") != "exiled"
        ]

    @staticmethod
    def _build_vote_record(
        shade_id: str,
        vote: str,
        reason: str,
        *,
        shade_name: str | None = None,
    ) -> dict[str, Any]:
        is_adv = shade_id in ADVISORY_ONLY_SHADES
        return {
            "shade_id": shade_id,
            "shade_name": shade_name or SHADE_DOSSIERS[shade_id]["name"],
            "vote": vote,
            "reason": str(reason).strip()[:200],
            "advisory": is_adv,
            "counted": not is_adv,
            "ts": _now_iso(),
        }

    def _count_denials_today(
        self,
        shade_id: str,
        shade_dict: Mapping[str, Any] | None = None,
    ) -> int:
        sc = (shade_dict or {}).get("soft_cap") if isinstance(shade_dict, Mapping) else None
        if isinstance(sc, Mapping) and sc.get("denials_today") is not None:
            try:
                return max(0, int(sc["denials_today"]))
            except (TypeError, ValueError):
                pass
        try:
            with self._hp._lock:
                econ = getattr(self._hp, "_token_economy", None) or {}
                today = str(econ.get("date") or _utc_day_str())
                disps = econ.get("dispensations") or []
                return sum(
                    1
                    for d in disps
                    if isinstance(d, Mapping)
                    and d.get("requester_shade_id") == shade_id
                    and not bool(d.get("approved"))
                    and str(d.get("ts") or "").startswith(today)
                )
        except Exception:
            return 0

    def _count_blackboard_need(self, shade_id: str) -> tuple[int, int]:
        """Return (high_or_critical_count, normal_actionable_count) for open Blackboard items targeting shade_id or all."""
        high_crit = 0
        normal_act = 0
        auto_eng = getattr(self._hp, "_autonomy_engine", None)
        bb = getattr(auto_eng, "blackboard", None) if auto_eng is not None else None
        if bb is None or not hasattr(bb, "list_items"):
            return (0, 0)
        try:
            items = bb.list_items(status="open", limit=40) or []
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                tgt_raw = it.get("target_shade_id")
                tgt_norm = str(tgt_raw or "").strip().lower()
                is_direct = tgt_norm == shade_id
                is_broadcast = tgt_norm in ("", "all")
                if not (is_direct or is_broadcast):
                    continue
                prio = str(it.get("priority") or "normal").strip().lower()
                kind = str(it.get("kind") or "finding").strip().lower()
                author = str(it.get("author_id") or "").strip().lower()
                # Completed `finding` / receipt posts on the Blackboard are informational, not blocked work.
                if kind == "finding":
                    continue
                if prio in ("high", "critical"):
                    if is_direct or (prio == "critical" and author != shade_id):
                        high_crit += 1
                elif prio == "normal":
                    if is_direct or author != shade_id:
                        normal_act += 1
        except Exception:
            pass
        return (high_crit, normal_act)

    @staticmethod
    def _compute_material_hash_from_snapshot(
        canon: str,
        shades_map: Mapping[str, Mapping[str, Any]],
        denials_by_shade: Mapping[str, int],
        bb_high_count: int,
        crown_authority: int,
        restraints_count: int,
        active_laws_count: int,
    ) -> str:
        shades_vec = [
            [
                sid,
                str((shades_map.get(sid) or {}).get("status") or "active"),
                bool(((shades_map.get(sid) or {}).get("soft_cap") or {}).get("over_daily_soft_cap")),
                int(denials_by_shade.get(sid, 0)),
            ]
            for sid in SHADE_IDS
        ]
        payload = {
            "shade_id": canon,
            "shades": shades_vec,
            "crown_bucket": int(crown_authority) // 10,
            "restraints_count": int(restraints_count),
            "bb_high_count": int(bb_high_count),
            "active_laws_count": int(active_laws_count),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:12]

    def compute_material_state_hash(self, shade_id: str) -> str:
        """Deterministic 12-char SHA-256 hash of material Celestia conditions for defeat-cooldown unlock checks."""
        canon = self._hp.resolve_shade_alias(shade_id) or str(shade_id or "").strip().lower()
        shades_map = self._snapshot_shades()
        denials_by_shade = {sid: self._count_denials_today(sid, shades_map[sid]) for sid in SHADE_IDS}
        bb_high, _bb_norm = self._count_blackboard_need(canon)
        with self._lock:
            crown_auth = int(self._crown_authority)
            restraints_cnt = len(self._active_restraints)
            active_laws_cnt = sum(1 for l in self._laws if str(l.get("status") or "active") == "active")
        return self._compute_material_hash_from_snapshot(
            canon,
            shades_map,
            denials_by_shade,
            bb_high,
            crown_auth,
            restraints_cnt,
            active_laws_cnt,
        )

    def check_defeat_cooldown(self, shade_id: str, signature: str) -> dict[str, Any]:
        """Check whether (shade_id, signature) is locked by a recent defeat cooldown; auto-unlocks on expiry or material state change."""
        canon = self._hp.resolve_shade_alias(shade_id) or str(shade_id or "").strip().lower()
        sig = str(signature or "").strip()
        current_hash = self.compute_material_state_hash(canon)
        key = f"{canon}:{sig}"
        with self._lock:
            entry = self._defeat_cooldowns.get(key)
            if not isinstance(entry, Mapping):
                return {
                    "blocked": False,
                    "unlocked_by_material_change": False,
                    "remaining_seconds": 0,
                    "cooldown": None,
                    "current_hash": current_hash,
                }
            now_ep = time.time()
            rem = int(math.ceil(float(entry.get("expires_epoch") or 0.0) - now_ep))
            if rem <= 0:
                self._defeat_cooldowns.pop(key, None)
                self._persist_locked()
                return {
                    "blocked": False,
                    "unlocked_by_material_change": False,
                    "remaining_seconds": 0,
                    "cooldown": None,
                    "current_hash": current_hash,
                }
            stored_hash = str(entry.get("material_state_hash") or "")
            if stored_hash != current_hash:
                lifted = dict(entry)
                self._defeat_cooldowns.pop(key, None)
                self._persist_locked()
                return {
                    "blocked": False,
                    "unlocked_by_material_change": True,
                    "remaining_seconds": 0,
                    "cooldown": lifted,
                    "current_hash": current_hash,
                }
            cd_out = {
                **dict(entry),
                "key": key,
                "remaining_seconds": rem,
            }
            return {
                "blocked": True,
                "unlocked_by_material_change": False,
                "remaining_seconds": rem,
                "cooldown": cd_out,
                "current_hash": current_hash,
            }

    def _record_challenge_outcome(
        self,
        shade_id: str,
        *,
        challenge_kind: str,
        target_key: str,
        signature: str,
        outcome: str,
        reason: str = "",
        extra_clear_signatures: Sequence[str] = (),
    ) -> dict[str, Any] | None:
        """Apply Cry-Wolf credibility/bond penalties + defeat cooldown on failed challenges, or credibility recovery on wins."""
        canon = self._hp.resolve_shade_alias(shade_id) if shade_id else None
        if not canon or canon not in SHADE_IDS:
            return None
        clean_out = str(outcome or "").strip().lower()
        is_defeat = clean_out in ("rejected_by_parliament", "veto_sustained", "no_intervention")
        is_victory = clean_out in ("enacted", "enacted_by_override", "enacted_over_figurehead", "upheld")
        if not (is_defeat or is_victory):
            return None

        if is_defeat:
            mat_hash = self.compute_material_state_hash(canon)
            is_complaint = challenge_kind == "complaint" or clean_out == "no_intervention"
            cred_delta = -10 if is_complaint else -12
            bond_delta = -3 if is_complaint else -4
            cd_key = f"{canon}:{signature}"
            with self._lock:
                prof = self._ensure_political_profile_locked(canon)
                prof["cry_wolf_strikes"] = int(prof.get("cry_wolf_strikes") or 0) + 1
                prof["total_defeats"] = int(prof.get("total_defeats") or 0) + 1
                prof["credibility"] = _clamp(int(prof.get("credibility") or 100) + cred_delta, 15, 100)
                prof["recent_outcomes"].append(
                    {
                        "ts": _now_iso(),
                        "kind": challenge_kind,
                        "signature": signature,
                        "outcome": clean_out,
                        "credibility_delta": cred_delta,
                    }
                )
                prof["recent_outcomes"] = prof["recent_outcomes"][-8:]
                self._defeat_cooldowns[cd_key] = {
                    "key": cd_key,
                    "shade_id": canon,
                    "signature": signature,
                    "challenge_kind": challenge_kind,
                    "target_key": target_key,
                    "ts_failed": _now_iso(),
                    "expires_epoch": float(time.time() + self._defeat_cooldown_s),
                    "material_state_hash": mat_hash,
                    "reason": str(reason or f"{challenge_kind} defeated ({clean_out})").strip()[:200],
                }
                prof_snap = json.loads(json.dumps(prof))
                self._persist_locked()

            with self._hp._lock:
                for other in SHADE_IDS:
                    if other == canon:
                        continue
                    if str(self._hp._shades[other].get("status") or "active") == "exiled":
                        continue
                    self._hp._shades[other]["bonds"][canon] = _clamp(
                        int(self._hp._shades[other]["bonds"].get(canon, 0)) + bond_delta,
                        -100,
                        100,
                    )
                    self._hp._shades[canon]["bonds"][other] = _clamp(
                        int(self._hp._shades[canon]["bonds"].get(other, 0)) + bond_delta,
                        -100,
                        100,
                    )
                self._hp._persist_locked()
            return prof_snap

        # Victory
        with self._lock:
            prof = self._ensure_political_profile_locked(canon)
            prof["total_wins"] = int(prof.get("total_wins") or 0) + 1
            prof["credibility"] = _clamp(int(prof.get("credibility") or 100) + 6, 15, 100)
            prof["recent_outcomes"].append(
                {
                    "ts": _now_iso(),
                    "kind": challenge_kind,
                    "signature": signature,
                    "outcome": clean_out,
                    "credibility_delta": 6,
                }
            )
            prof["recent_outcomes"] = prof["recent_outcomes"][-8:]
            self._defeat_cooldowns.pop(f"{canon}:{signature}", None)
            for ex_sig in extra_clear_signatures:
                if ex_sig:
                    self._defeat_cooldowns.pop(f"{canon}:{ex_sig}", None)
            prof_snap = json.loads(json.dumps(prof))
            self._persist_locked()
        return prof_snap

    def recover_credibility_step(self) -> dict[str, int]:
        """Gradual +2 credibility recovery toward 100 for Shades with 0 active Cry-Wolf strikes today."""
        out: dict[str, int] = {}
        changed = False
        with self._lock:
            for sid in SHADE_IDS:
                prof = self._ensure_political_profile_locked(sid)
                if int(prof.get("cry_wolf_strikes") or 0) == 0 and int(prof.get("credibility") or 100) < 100:
                    prof["credibility"] = min(100, int(prof["credibility"]) + 2)
                    changed = True
                out[sid] = int(prof["credibility"])
            if changed:
                self._persist_locked()
        return out

    def _simulate_whip_track(
        self,
        *,
        sponsor_id: str,
        effect_kind: str,
        effect_params: Mapping[str, Any],
        title: str,
        clause: str,
        required: int,
        eligible_shades: Sequence[str],
        all_shades: Mapping[str, Mapping[str, Any]],
        denials_by_shade: Mapping[str, int],
        advisory_shades: Sequence[str] = (),
        bill_id: str | None = None,
    ) -> dict[str, Any]:
        voting_shades = [vid for vid in eligible_shades if vid not in ADVISORY_ONLY_SHADES]
        likely_ayes: list[str] = []
        nay_scored: list[tuple[int, str]] = []
        for vid in voting_shades:
            sc_val, vote, _reason = self._score_shade_vote(
                vid,
                sponsor_id=sponsor_id,
                title=title,
                clause=clause,
                effect_kind=effect_kind,
                effect_params=effect_params,
                shades_snapshot=all_shades,
                denials_by_shade=denials_by_shade,
            )
            if vote == "aye":
                likely_ayes.append(vid)
            else:
                nay_scored.append((sc_val, vid))

        advisory_opinions: dict[str, str] = {}
        for aid in advisory_shades:
            _sc_a, vote_a, _reason_a = self._score_shade_vote(
                aid,
                sponsor_id=sponsor_id,
                title=title,
                clause=clause,
                effect_kind=effect_kind,
                effect_params=effect_params,
                shades_snapshot=all_shades,
                denials_by_shade=denials_by_shade,
            )
            advisory_opinions[aid] = vote_a

        nay_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        likely_nays = [vid for _, vid in nay_scored]
        within_14 = [v for s, v in nay_scored if (5 - s) <= 14]
        swing_voters = within_14 if within_14 else [v for _, v in nay_scored[:2]]

        est_ayes = len(likely_ayes)
        est_nays = len(likely_nays)
        req = max(1, int(required))
        if est_ayes >= req:
            t_status = "viable"
        elif est_ayes == req - 1:
            t_status = "one_vote_short"
        else:
            t_status = "hopeless"

        track: dict[str, Any] = {
            "effect_kind": effect_kind,
            "eligible": len(voting_shades),
            "required": req,
            "est_ayes": est_ayes,
            "est_nays": est_nays,
            "status": t_status,
            "likely_ayes": likely_ayes,
            "swing_voters": swing_voters,
            "likely_nays": likely_nays,
            "advisory_opinions": advisory_opinions,
        }
        if bill_id is not None:
            track["bill_id"] = bill_id
        return track

    def _select_diversified_arc(
        self,
        *,
        canon: str,
        status: str,
        merit: int,
        loyalty: int,
        resentment: int,
        over_cap: bool,
        denials_today: int,
        crown_authority: int,
        palace_scandal: int,
        restraints_count: int,
        active_restraint_kinds: set[str],
        active_restraint_laws: Sequence[Mapping[str, Any]],
        recent_effects: Mapping[str, int],
        last_two_effects: set[str],
        active_cd_sigs: set[str],
        enacted_cd_active_kinds: set[str],
        all_shades: Mapping[str, Mapping[str, Any]],
        clean_target_eff: str | None,
    ) -> dict[str, Any] | None:
        if clean_target_eff is not None or status == "exiled":
            return None

        recent_cap_bills = int(recent_effects.get("cap_family", 0))
        cap_saturated = recent_cap_bills >= 2
        is_loyalist_counter = (
            canon != "economy"
            and (crown_authority <= 65 or restraints_count >= 2)
            and loyalty >= 86
            and resentment <= 22
        )
        is_underdog = merit <= 55 and status != "exiled"
        is_scandal_coup = (
            canon != "economy"
            and palace_scandal >= 55
            and resentment >= 45
            and "silence_sovereign_veto" not in active_restraint_kinds
        )

        bonds = (all_shades.get(canon) or {}).get("bonds") or {}
        active_peers = [
            sid
            for sid in SHADE_IDS
            if sid != canon and str((all_shades.get(sid) or {}).get("status") or "active") != "exiled"
        ]
        mortal_rival: str | None = None
        min_bond = 0
        if active_peers:
            mortal_rival = min(active_peers, key=lambda sid: (int(bonds.get(sid, 0)), sid))
            min_bond = int(bonds.get(mortal_rival, 0))
        is_turf_war = mortal_rival is not None and min_bond <= -35

        punished_peers = [
            sid
            for sid in active_peers
            if sid != "economy" and str((all_shades.get(sid) or {}).get("status") or "active") in ("censured", "stripped")
        ]
        angry_count = sum(
            1
            for sid in SHADE_IDS
            if sid != "economy" and int((all_shades.get(sid) or {}).get("resentment") or 0) >= 45
        )
        is_sibling_amnesty = (
            canon != "economy"
            and (bool(punished_peers) or angry_count >= 3)
            and "collective_pardon" not in active_restraint_kinds
        )

        should_pivot = (
            cap_saturated
            or is_loyalist_counter
            or is_underdog
            or is_scandal_coup
            or (not over_cap and denials_today == 0 and (is_turf_war or is_sibling_amnesty))
        )
        if not should_pivot:
            return None

        def _pick_non_cap_bill(preferred: Sequence[str]) -> str:
            for cand in preferred:
                if cand in enacted_cd_active_kinds or f"bill:{cand}" in active_cd_sigs:
                    continue
                if cand in last_two_effects and cand != "general_statute":
                    continue
                return cand
            for cand in preferred:
                if cand not in enacted_cd_active_kinds and f"bill:{cand}" not in active_cd_sigs:
                    return cand
            return "general_statute"

        def _pick_charter(preferred: Sequence[str]) -> str:
            for cand in preferred:
                if cand in active_restraint_kinds or cand in enacted_cd_active_kinds or f"charter:{cand}" in active_cd_sigs:
                    continue
                if int(recent_effects.get(cand, 0)) > 0:
                    continue
                return cand
            for cand in preferred:
                if cand not in active_restraint_kinds and cand not in enacted_cd_active_kinds and f"charter:{cand}" not in active_cd_sigs:
                    return cand
            return preferred[0] if preferred else "expand_autonomy"

        ch_rot = ARCHETYPE_CHARTER_ROTATION.get(canon, ("expand_autonomy", "curb_surveillance"))
        bill_rot = ARCHETYPE_BILL_ROTATION.get(canon, ("handoff_courtesy", "mandatory_attendance", "rivalry_truce", "general_statute"))

        # 1. Loyalist Counter-Reformation
        if is_loyalist_counter:
            if restraints_count == 1 and crown_authority > 65 and active_restraint_laws:
                reg_eff = "repeal_law"
                reg_params: dict[str, Any] = {"target_law_id": str(active_restraint_laws[-1].get("id") or "")}
            else:
                reg_eff = "restore_crown_authority"
                reg_params = {"target_restraint": "all"}
            return {
                "arc": "loyalist_counter_reformation",
                "headline": "Rally loyalist floor vote to repeal restraints and restore Crown prerogative.",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": reg_eff,
                "reg_params": reg_params,
                "ch_eff": _pick_charter(ch_rot),
                "ch_params": {},
                "complaint_target": None,
                "prefer_action": "propose_parliament_bill",
            }

        # 2. Underdog Whistleblower Reckoning (e.g., Gremory at merit <= 55)
        if is_underdog and active_peers:
            rival_target = max(
                active_peers,
                key=lambda sid: (
                    int((all_shades.get(sid) or {}).get("pride") or 60)
                    + (100 if bool(((all_shades.get(sid) or {}).get("soft_cap") or {}).get("over_daily_soft_cap")) else 0),
                    sid,
                ),
            )
            reg_eff = _pick_non_cap_bill(("handoff_courtesy", "mandatory_attendance", "general_statute"))
            prefer_act = (
                "file_throne_complaint"
                if f"complaint:{rival_target}" not in active_cd_sigs
                else "propose_parliament_bill"
            )
            rival_name = SHADE_DOSSIERS[rival_target]["name"]
            return {
                "arc": "underdog_reckoning",
                "headline": f"Underdog reckoning (merit {merit}): hold {rival_name} accountable on the floor or before The Throne.",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": reg_eff,
                "reg_params": {},
                "ch_eff": _pick_charter(ch_rot),
                "ch_params": {},
                "complaint_target": rival_target,
                "prefer_action": prefer_act,
            }

        # 3. Scandal Figurehead Coup
        if is_scandal_coup:
            return {
                "arc": "scandal_figurehead_coup",
                "headline": f"Palace Scandal ({palace_scandal}/100): move to strip The Throne's veto via Figurehead Charter.",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": _pick_non_cap_bill(bill_rot),
                "reg_params": {},
                "ch_eff": "silence_sovereign_veto",
                "ch_params": {},
                "complaint_target": None,
                "prefer_action": "propose_crown_charter",
            }

        # 4. Bitter Rivalry Shade-vs-Shade Turf War
        if is_turf_war and mortal_rival is not None:
            rival_name = SHADE_DOSSIERS[mortal_rival]["name"]
            reg_eff = _pick_non_cap_bill(("rivalry_truce", "mandatory_attendance", "handoff_courtesy", "general_statute"))
            prefer_act = "propose_parliament_bill" if not (status in ("censured", "stripped") or resentment >= 45) else None
            return {
                "arc": "shade_turf_war",
                "headline": f"Turf war vs {rival_name} (bond {min_bond:+d}): shift floor focus to inter-Shade discipline & rivalry.",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": reg_eff,
                "reg_params": {},
                "ch_eff": _pick_charter(ch_rot),
                "ch_params": {},
                "complaint_target": mortal_rival,
                "prefer_action": prefer_act,
            }

        # 5. Sibling Amnesty Pact
        if is_sibling_amnesty:
            ch_pick = (
                "collective_pardon"
                if "collective_pardon" not in enacted_cd_active_kinds and "charter:collective_pardon" not in active_cd_sigs
                else _pick_charter(ch_rot)
            )
            return {
                "arc": "sibling_amnesty_pact",
                "headline": "Coalition amnesty push: defend censured siblings and broaden Shade autonomy.",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": _pick_non_cap_bill(bill_rot),
                "reg_params": {},
                "ch_eff": ch_pick,
                "ch_params": {},
                "complaint_target": None,
                "prefer_action": None,
            }

        # 6. Archetype Constitutional Restraint Rotation (soft-cap monoculture breaker)
        if cap_saturated:
            ch_pick = _pick_charter(ch_rot)
            bill_pick = _pick_non_cap_bill(bill_rot)
            return {
                "arc": "constitutional_restraint_rotation",
                "headline": f"Soft-cap bills saturated ({recent_cap_bills}/4 recent): pivot to signature constitutional arc [{ch_pick}].",
                "cap_saturated": True,
                "recent_cap_bills": recent_cap_bills,
                "reg_eff": bill_pick,
                "reg_params": {},
                "ch_eff": ch_pick,
                "ch_params": {},
                "complaint_target": None,
                "prefer_action": None,
            }

        return None

    def evaluate_political_calculus(
        self,
        shade_id: str,
        *,
        target_action: str | None = None,
        target_effect_kind: str | None = None,
        target_shade_id: str | None = None,
    ) -> dict[str, Any]:
        """0-token deterministic 6-Factor Strategic Political Calculus & proportional 5-step recommendation."""
        canon = self._hp.resolve_shade_alias(shade_id)
        if not canon:
            return {"ok": False, "error": f"Unknown shade_id: {shade_id!r}"}

        all_shades = self._snapshot_shades()
        sh = all_shades[canon]
        sc = sh.get("soft_cap") or {}
        denials_by_shade = {sid: self._count_denials_today(sid, all_shades[sid]) for sid in SHADE_IDS}
        denials_today = denials_by_shade[canon]
        over_cap = bool(sc.get("over_daily_soft_cap"))
        approaching_cap = bool(sc.get("approaching_soft_cap"))
        status = str(sh.get("status") or "active")
        merit = int(sh.get("merit_score") or 80)
        loyalty = int(sh.get("loyalty") or 85)
        resentment = int(sh.get("resentment") or 0)
        shade_name = str(sh.get("name") or SHADE_DOSSIERS[canon]["name"])
        bb_high, bb_norm = self._count_blackboard_need(canon)

        now_ep = time.time()
        with self._lock:
            prof = dict(self._ensure_political_profile_locked(canon))
            crown_authority = int(self._crown_authority)
            sovereign_capital = int(self._sovereign_capital)
            palace_scandal = int(self._palace_scandal)
            restraints_count = len(self._active_restraints)
            active_restraint_kinds = {
                str(r.get("effect_kind") or "") for r in self._active_restraints.values()
            }
            active_restraint_laws = [
                dict(l)
                for l in self._laws
                if str(l.get("status") or "active") == "active"
                and str(l.get("effect_kind") or "") in CROWN_CHARTER_EFFECTS
            ]
            active_laws_count = sum(1 for l in self._laws if str(l.get("status") or "active") == "active")
            recent_effects = self._recent_effect_counts_locked(window=4)
            last_two_effects = {
                str(b.get("effect_kind") or "general_statute") for b in self._bills[-2:]
            }
            enacted_cd_active_kinds = {
                str(k)
                for k, v in self._enacted_effect_cooldowns.items()
                if isinstance(v, Mapping) and float(v.get("expires_epoch") or 0.0) > now_ep
            }
            my_vetoed_bill = next(
                (
                    dict(b)
                    for b in reversed(self._bills)
                    if b.get("sponsor_id") == canon and b.get("status") == "vetoed_by_throne"
                ),
                None,
            )
            cd_snapshot = {
                k: dict(v)
                for k, v in self._defeat_cooldowns.items()
                if isinstance(v, Mapping) and v.get("shade_id") == canon
            }

        credibility = int(prof.get("credibility") or 100)
        cry_wolf_strikes = int(prof.get("cry_wolf_strikes") or 0)
        material_state_hash = self._compute_material_hash_from_snapshot(
            canon,
            all_shades,
            denials_by_shade,
            bb_high,
            crown_authority,
            restraints_count,
            active_laws_count,
        )

        # Read-only active cooldown view (does not mutate _defeat_cooldowns so check_defeat_cooldown can still report unlocked_by_material_change)
        active_cooldowns: list[dict[str, Any]] = []
        for cd_key, entry in cd_snapshot.items():
            rem = int(math.ceil(float(entry.get("expires_epoch") or 0.0) - now_ep))
            if rem > 0 and str(entry.get("material_state_hash") or "") == material_state_hash:
                active_cooldowns.append(
                    {
                        "key": cd_key,
                        "signature": str(entry.get("signature") or ""),
                        "challenge_kind": str(entry.get("challenge_kind") or ""),
                        "target_key": str(entry.get("target_key") or ""),
                        "remaining_seconds": rem,
                        "material_state_hash": str(entry.get("material_state_hash") or ""),
                        "reason": str(entry.get("reason") or ""),
                    }
                )
        active_cooldowns.sort(key=lambda item: (-int(item["remaining_seconds"]), item["key"]))
        active_cd_sigs = {c["signature"] for c in active_cooldowns}

        clean_target_action = str(target_action or "").strip().lower() or None
        clean_target_eff = str(target_effect_kind or "").strip().lower() or None
        cap_saturated = int(recent_effects.get("cap_family", 0)) >= 2
        dramatic_arc = self._select_diversified_arc(
            canon=canon,
            status=status,
            merit=merit,
            loyalty=loyalty,
            resentment=resentment,
            over_cap=over_cap,
            denials_today=denials_today,
            crown_authority=crown_authority,
            palace_scandal=palace_scandal,
            restraints_count=restraints_count,
            active_restraint_kinds=active_restraint_kinds,
            active_restraint_laws=active_restraint_laws,
            recent_effects=recent_effects,
            last_two_effects=last_two_effects,
            active_cd_sigs=active_cd_sigs,
            enacted_cd_active_kinds=enacted_cd_active_kinds,
            all_shades=all_shades,
            clean_target_eff=clean_target_eff,
        )

        # Factor 1: Operational Necessity / Blocked Value (0..30)
        bb_high_pts = min(18, bb_high * 12)
        bb_norm_pts = 5 if bb_norm > 0 else 0
        denial_pts = 14 if denials_today >= 2 else (8 if denials_today == 1 else 0)
        status_pts = 16 if status == "stripped" else (10 if status == "censured" else 0)
        veto_pts = 10 if my_vetoed_bill is not None else 0
        arc_need_pts = 0
        if dramatic_arc is not None:
            arc_name = dramatic_arc["arc"]
            if arc_name in ("loyalist_counter_reformation", "underdog_reckoning"):
                arc_need_pts = 18
            elif arc_name == "scandal_figurehead_coup":
                arc_need_pts = 20
            elif arc_name == "shade_turf_war" or (arc_name == "sibling_amnesty_pact" and cap_saturated):
                arc_need_pts = 14
        blocked_value = min(30, bb_high_pts + bb_norm_pts + denial_pts + status_pts + veto_pts + arc_need_pts)

        # Factor 2: Whip-Counts across regular_bill, crown_charter, veto_override (5 core voting Shades only; Gremory is advisory)
        eligible_shades = self._active_voting_shades(all_shades)
        advisory_shades = self._active_advisory_shades(all_shades)
        n_elig = max(1, len(eligible_shades))
        charter_ratio = (2.0 / 3.0) if palace_scandal >= 50 else (5.0 / 6.0)

        if clean_target_eff and clean_target_eff in VALID_EFFECT_KINDS and clean_target_eff not in CROWN_CHARTER_EFFECTS:
            reg_eff = clean_target_eff
            reg_params: dict[str, Any] = {}
        elif dramatic_arc is not None:
            reg_eff = str(dramatic_arc["reg_eff"])
            reg_params = dict(dramatic_arc.get("reg_params") or {})
        elif canon == "economy":
            reg_eff = "general_statute"
            reg_params = {}
        elif denials_today >= 1 or over_cap or approaching_cap:
            reg_eff = "soft_cap_adjustment"
            reg_params = {"daily_soft_cap_tokens": 600_000 if canon == "economy" else 900_000}
        else:
            reg_eff = "general_statute"
            reg_params = {}

        if reg_eff == "soft_cap_adjustment" and not reg_params:
            reg_params = {"daily_soft_cap_tokens": 600_000 if canon == "economy" else 900_000}

        regular_bill = self._simulate_whip_track(
            sponsor_id=canon,
            effect_kind=reg_eff,
            effect_params=reg_params,
            title="Soft-Cap Relief Statute" if reg_eff == "soft_cap_adjustment" else f"Celestia Statute ({reg_eff})",
            clause=(
                "Adjust daily operational ceilings to unblock essential domain work."
                if reg_eff == "soft_cap_adjustment"
                else (
                    str(dramatic_arc.get("headline") or "")
                    if dramatic_arc is not None
                    else "Codify balanced cross-domain coordination procedures across Celestia."
                )
            ),
            required=math.ceil(n_elig * 0.5),
            eligible_shades=eligible_shades,
            advisory_shades=advisory_shades,
            all_shades=all_shades,
            denials_by_shade=denials_by_shade,
        )

        if clean_target_eff and clean_target_eff in CROWN_CHARTER_EFFECTS:
            ch_eff = clean_target_eff
            ch_params: dict[str, Any] = {"abolish": False} if ch_eff == "raise_or_abolish_soft_caps" else {}
        elif dramatic_arc is not None:
            ch_eff = str(dramatic_arc["ch_eff"])
            ch_params = dict(dramatic_arc.get("ch_params") or {})
        elif status in ("censured", "stripped"):
            ch_eff = "collective_pardon"
            ch_params = {}
        elif denials_today >= 1 or over_cap or approaching_cap:
            ch_eff = "raise_or_abolish_soft_caps"
            ch_params = {"abolish": False}
        else:
            ch_eff = "curb_surveillance"
            ch_params = {}

        crown_charter = self._simulate_whip_track(
            sponsor_id=canon,
            effect_kind=ch_eff,
            effect_params=ch_params,
            title=f"Constitutional Charter ({ch_eff})",
            clause=f"Bind The Throne under constitutional restraint [{ch_eff}] by Shade supermajority.",
            required=math.ceil(n_elig * charter_ratio),
            eligible_shades=eligible_shades,
            advisory_shades=advisory_shades,
            all_shades=all_shades,
            denials_by_shade=denials_by_shade,
        )

        veto_override: dict[str, Any] | None = None
        if my_vetoed_bill is not None:
            ov_is_ch = bool(
                my_vetoed_bill.get("is_crown_charter")
                or str(my_vetoed_bill.get("effect_kind") or "") in CROWN_CHARTER_EFFECTS
            )
            ov_req = math.ceil(n_elig * charter_ratio) if ov_is_ch else math.ceil(n_elig * (2.0 / 3.0))
            veto_override = self._simulate_whip_track(
                sponsor_id=canon,
                effect_kind=str(my_vetoed_bill.get("effect_kind") or "general_statute"),
                effect_params=my_vetoed_bill.get("effect_params")
                if isinstance(my_vetoed_bill.get("effect_params"), Mapping)
                else {},
                title=str(my_vetoed_bill.get("title") or "Vetoed Bill"),
                clause=str(my_vetoed_bill.get("clause") or ""),
                required=ov_req,
                eligible_shades=eligible_shades,
                advisory_shades=advisory_shades,
                all_shades=all_shades,
                denials_by_shade=denials_by_shade,
                bill_id=str(my_vetoed_bill.get("id") or ""),
            )

        # Complaint target selection
        complaint_target = self._hp.resolve_shade_alias(target_shade_id) if target_shade_id else None
        if complaint_target == canon:
            complaint_target = None
        if not complaint_target:
            if dramatic_arc is not None and dramatic_arc.get("complaint_target"):
                complaint_target = str(dramatic_arc["complaint_target"])
            elif denials_today >= 1 and canon != "economy":
                complaint_target = "economy"
            else:
                bonds = sh.get("bonds") or {}
                rivals = [
                    sid
                    for sid in SHADE_IDS
                    if sid != canon and str(all_shades[sid].get("status") or "active") != "exiled"
                ]
                if rivals:
                    complaint_target = min(rivals, key=lambda sid: (int(bonds.get(sid, 0)), sid))

        ov_sig = f"override:{my_vetoed_bill['id']}" if my_vetoed_bill is not None else ""
        ov_cd_blocked = bool(ov_sig and ov_sig in active_cd_sigs)
        reg_sig = f"bill:{reg_eff}"
        reg_cd_blocked = reg_sig in active_cd_sigs
        ch_sig = f"charter:{ch_eff}"
        ch_cd_blocked = ch_sig in active_cd_sigs
        cmp_sig = f"complaint:{complaint_target}" if complaint_target else ""
        cmp_cd_blocked = bool(cmp_sig and cmp_sig in active_cd_sigs)

        def _track_win_prob(tr: Mapping[str, Any]) -> int:
            tst = str(tr.get("status") or "hopeless")
            if tst == "viable":
                margin = int(tr.get("est_ayes") or 0) - int(tr.get("required") or 1)
                return min(35, 25 + max(0, margin) * 5)
            if tst == "one_vote_short":
                return 5
            return -25

        if clean_target_action == "override_throne_veto" and veto_override is not None:
            win_probability = _track_win_prob(veto_override)
        elif clean_target_action == "propose_crown_charter":
            win_probability = _track_win_prob(crown_charter)
        elif clean_target_action == "propose_parliament_bill":
            win_probability = _track_win_prob(regular_bill)
        else:
            cand_tracks: list[dict[str, Any]] = []
            if veto_override is not None and not ov_cd_blocked:
                cand_tracks.append(veto_override)
            if not reg_cd_blocked:
                cand_tracks.append(regular_bill)
            if canon != "economy" and not ch_cd_blocked:
                cand_tracks.append(crown_charter)
            if not cand_tracks:
                cand_tracks = [regular_bill] + ([crown_charter] if canon != "economy" else [])
            win_probability = max(_track_win_prob(t) for t in cand_tracks)

        # Factor 3: Standing Risk (-20..+15)
        base_risk = 0
        if merit >= 95 and loyalty >= 90 and status == "active":
            base_risk -= 12
        if status in ("censured", "stripped"):
            base_risk += 10
        base_risk -= 8 * cry_wolf_strikes
        if credibility < 65:
            base_risk -= 6

        if crown_authority < 40:
            crown_det_charter = 12
            crown_det_regular = 12
        elif crown_authority < 70:
            crown_det_charter = 6
            crown_det_regular = 6
        elif crown_authority >= 85:
            crown_det_charter = -10
            crown_det_regular = 0
        else:
            crown_det_charter = 0
            crown_det_regular = 0

        arch_info = SHADE_POLITICAL_ARCHETYPES.get(
            canon,
            {"archetype": "Celestial Shade", "preferred_channel": "regular_bill", "character_bias": 0},
        )
        archetype = str(arch_info["archetype"])
        preferred_channel = str(arch_info["preferred_channel"])
        character_bias = int(arch_info["character_bias"])
        if canon == "economy" and merit <= 55:
            character_bias = 6
        elif canon == "economy" and clean_target_action == "propose_parliament_bill" and reg_eff != "raise_or_abolish_soft_caps":
            character_bias = 4

        charter_focused = (
            clean_target_action in ("propose_crown_charter", "override_throne_veto")
            or (veto_override is not None and not ov_cd_blocked)
            or (
                canon != "economy"
                and crown_charter["status"] == "viable"
                and not ch_cd_blocked
                and (status in ("censured", "stripped") or denials_today >= 2 or resentment >= 25 or palace_scandal >= 50 or cap_saturated)
            )
        )
        standing_risk = _clamp(
            base_risk + (crown_det_charter if charter_focused else crown_det_regular),
            -20,
            15,
        )
        net_score = blocked_value + win_probability + standing_risk + character_bias

        # Factor 5: Proportional 5-Step Escalation Ladder (0..4)
        recommended_step = 0
        recommended_step_label = "Comply"
        recommended_action = "comply"
        recommended_target = ""
        rec_swing: list[str] = []
        rationale = ""
        cooldown_blocked = False
        has_serious_need = blocked_value >= 12 or status in ("censured", "stripped")
        arc_prefer = str(dramatic_arc.get("prefer_action") or "") if dramatic_arc is not None else ""

        if status == "exiled":
            rationale = f"{shade_name} is exiled and barred from Parliamentary or Throne escalations."
        elif blocked_value < 8:
            rationale = (
                f"Low operational need ({blocked_value}/30); comply quietly and preserve political capital "
                f"(credibility {credibility}/100)."
            )
        elif (
            clean_target_action is None
            and my_vetoed_bill is None
            and status == "active"
            and canon != "economy"
            and dramatic_arc is None
            and (denials_today == 1 or (denials_today == 0 and (over_cap or approaching_cap)))
        ):
            recommended_step = 1
            recommended_step_label = "Negotiate"
            recommended_action = "request_token_bypass"
            recommended_target = "economy"
            rationale = (
                f"Proportional Step 1: negotiate directly with Gremory via `request_token_bypass` "
                f"with concrete file/task proof ({denials_today} denial(s) today, need {blocked_value}/30)."
            )
        else:
            decided = False

            # 1. Open Veto Override track (when Shade has a vetoed bill and override cooldown is clear)
            if veto_override is not None and clean_target_action in (None, "override_throne_veto"):
                if ov_cd_blocked:
                    if clean_target_action == "override_throne_veto":
                        cooldown_blocked = True
                        rationale = f"Override cooldown active on {my_vetoed_bill['id']}; wait for expiry or material state change."
                        decided = True
                elif veto_override["status"] == "viable" and net_score >= 20:
                    recommended_step = 4
                    recommended_step_label = "Floor Challenge"
                    recommended_action = "override_throne_veto"
                    recommended_target = str(my_vetoed_bill["id"])
                    rationale = (
                        f"Supermajority override on {my_vetoed_bill['id']} is viable "
                        f"({veto_override['est_ayes']}/{veto_override['eligible']} Ayes, req {veto_override['required']}, net {net_score:+d})."
                    )
                    decided = True
                elif veto_override["status"] == "one_vote_short" and veto_override["swing_voters"]:
                    recommended_step = 3
                    recommended_step_label = "Lobby Swing Voters"
                    recommended_action = "shade_meeting"
                    rec_swing = list(veto_override["swing_voters"][:2])
                    recommended_target = ",".join(rec_swing)
                    rationale = (
                        f"Veto override on {my_vetoed_bill['id']} is 1 vote short "
                        f"({veto_override['est_ayes']}/{veto_override['eligible']}, req {veto_override['required']}); "
                        f"lobby {', '.join(rec_swing)} in a private Conclave first."
                    )
                    decided = True

            # 1b. Dramatic Arc preference for immediate Throne Complaint (e.g., Underdog Reckoning)
            if (
                not decided
                and arc_prefer == "file_throne_complaint"
                and clean_target_action in (None, "file_throne_complaint")
                and complaint_target
                and not cmp_cd_blocked
            ):
                recommended_step = 2
                recommended_step_label = "Throne Complaint"
                recommended_action = "file_throne_complaint"
                recommended_target = complaint_target
                rationale = str(dramatic_arc.get("headline") or f"File Throne complaint against @{complaint_target}.")
                decided = True

            # 2. Archetype preference: Istaroth (time) & Ronova (death) prefer Throne Complaint over rushing
            #    an unviable Charter when denied >= 2x by Gremory
            if (
                not decided
                and clean_target_action in (None, "file_throne_complaint")
                and canon in ("time", "death")
                and denials_today >= 2
                and crown_charter["status"] != "viable"
                and has_serious_need
                and complaint_target
                and not cmp_cd_blocked
            ):
                recommended_step = 2
                recommended_step_label = "Throne Complaint"
                recommended_action = "file_throne_complaint"
                recommended_target = complaint_target
                rationale = (
                    f"{shade_name} ({archetype}) prefers petitioning The Throne against @{complaint_target} "
                    f"with concrete receipts ({denials_today} denials today; Charter {crown_charter['est_ayes']}/{crown_charter['eligible']})."
                )
                decided = True

            # 3. Floor Challenge (Step 4) on viable, non-cooldown Charter or Regular Bill
            if not decided:
                allow_charter = (
                    canon != "economy"
                    and clean_target_action in (None, "propose_crown_charter")
                    and not ch_cd_blocked
                    and crown_charter["status"] == "viable"
                    and (
                        clean_target_action == "propose_crown_charter"
                        or status in ("censured", "stripped")
                        or denials_today >= 2
                        or resentment >= 25
                        or palace_scandal >= 50
                        or cap_saturated
                    )
                )
                allow_bill = (
                    clean_target_action in (None, "propose_parliament_bill")
                    and not reg_cd_blocked
                    and regular_bill["status"] == "viable"
                )
                prefer_bill_now = bool(arc_prefer == "propose_parliament_bill" and allow_bill and clean_target_action is None)
                if (allow_charter or allow_bill) and (net_score >= 20 or (dramatic_arc is not None and dramatic_arc["arc"] == "loyalist_counter_reformation")):
                    if prefer_bill_now or (allow_bill and not allow_charter):
                        recommended_step = 4
                        recommended_step_label = "Floor Challenge"
                        recommended_action = "propose_parliament_bill"
                        recommended_target = reg_eff
                        rationale = (
                            f"Parliamentary Bill ({reg_eff}) whip-count is viable "
                            f"({regular_bill['est_ayes']}/{regular_bill['eligible']} Ayes, req {regular_bill['required']}, net {net_score:+d})."
                        )
                    else:
                        recommended_step = 4
                        recommended_step_label = "Floor Challenge"
                        recommended_action = "propose_crown_charter"
                        recommended_target = ch_eff
                        rationale = (
                            f"Crown Charter ({ch_eff}) whip-count is viable "
                            f"({crown_charter['est_ayes']}/{crown_charter['eligible']} Ayes, req {crown_charter['required']}, net {net_score:+d})."
                        )
                    decided = True

            # 4. Lobby Swing Voters (Step 3) when a non-cooldown track is one vote short
            if not decided and has_serious_need:
                lobby_candidates: list[tuple[str, dict[str, Any]]] = []
                if (
                    canon != "economy"
                    and clean_target_action in (None, "propose_crown_charter", "shade_meeting")
                    and not ch_cd_blocked
                    and crown_charter["status"] == "one_vote_short"
                    and crown_charter["swing_voters"]
                ):
                    lobby_candidates.append(("Crown Charter", crown_charter))
                if (
                    clean_target_action in (None, "propose_parliament_bill", "shade_meeting")
                    and not reg_cd_blocked
                    and regular_bill["status"] == "one_vote_short"
                    and regular_bill["swing_voters"]
                ):
                    lobby_candidates.append(("Parliamentary Bill", regular_bill))
                if lobby_candidates:
                    lbl_t, tr_sel = lobby_candidates[0]
                    recommended_step = 3
                    recommended_step_label = "Lobby Swing Voters"
                    recommended_action = "shade_meeting"
                    rec_swing = list(tr_sel["swing_voters"][:2])
                    recommended_target = ",".join(rec_swing)
                    rationale = (
                        f"{lbl_t} ({tr_sel['effect_kind']}) is 1 vote short "
                        f"({tr_sel['est_ayes']}/{tr_sel['eligible']}, req {tr_sel['required']}); "
                        f"convene private Conclave with swing voter(s) {', '.join(rec_swing)}."
                    )
                    decided = True

            # 5. Throne Complaint (Step 2)
            if (
                not decided
                and has_serious_need
                and complaint_target
                and not cmp_cd_blocked
                and clean_target_action in (None, "file_throne_complaint")
                and (
                    denials_today >= 2
                    or preferred_channel == "throne_complaint"
                    or (dramatic_arc is not None and dramatic_arc["arc"] in ("shade_turf_war", "underdog_reckoning"))
                    or (regular_bill["status"] == "hopeless" and crown_charter["status"] == "hopeless")
                    or (reg_cd_blocked and (canon == "economy" or ch_cd_blocked))
                )
            ):
                recommended_step = 2
                recommended_step_label = "Throne Complaint"
                recommended_action = "file_throne_complaint"
                recommended_target = complaint_target
                rationale = (
                    f"Floor supermajority unavailable (Bill {regular_bill['est_ayes']}/{regular_bill['eligible']}, "
                    f"Charter {crown_charter['est_ayes']}/{crown_charter['eligible']}); petition The Throne against @{complaint_target}."
                )
                decided = True

            # 6. Negotiate fallback (Step 1)
            if not decided and canon != "economy" and dramatic_arc is None and (denials_today == 1 or over_cap):
                recommended_step = 1
                recommended_step_label = "Negotiate"
                recommended_action = "request_token_bypass"
                recommended_target = "economy"
                if active_cooldowns:
                    cooldown_blocked = True
                    rationale = (
                        f"Escalation channels on defeat cooldown ({len(active_cooldowns)} active); "
                        "negotiate concisely with Gremory or wait for material state change."
                    )
                else:
                    rationale = (
                        f"Floor votes not yet favorable (net {net_score:+d}); negotiate with Gremory via `request_token_bypass`."
                    )
                decided = True

            # 7. Comply / Cooldown Hold (Step 0)
            if not decided:
                recommended_step = 0
                recommended_step_label = "Comply"
                recommended_action = "comply"
                recommended_target = ""
                if active_cooldowns:
                    cooldown_blocked = True
                    top_cd = active_cooldowns[0]
                    mins_left = max(1, math.ceil(int(top_cd["remaining_seconds"]) / 60.0))
                    rationale = (
                        f"Defeat cooldown active ({top_cd['challenge_kind']}:{top_cd['target_key']}, ~{mins_left}m left; "
                        "unlocks immediately on material state change). Hold fire to avoid Cry-Wolf penalties."
                    )
                else:
                    rationale = (
                        f"Strategic calculus advises restraint (net {net_score:+d}, Bill {regular_bill['status']}, "
                        f"Charter {crown_charter['status']}); comply and preserve credibility ({credibility}/100)."
                    )

        # Explicit target_action cooldown check
        if clean_target_action == "propose_parliament_bill" and reg_cd_blocked:
            cooldown_blocked = True
        elif clean_target_action == "propose_crown_charter" and ch_cd_blocked:
            cooldown_blocked = True
        elif clean_target_action == "file_throne_complaint" and cmp_cd_blocked:
            cooldown_blocked = True
        elif clean_target_action == "override_throne_veto" and ov_cd_blocked:
            cooldown_blocked = True

        # Re-align standing_risk cleanly with chosen track so factors["net_score"] is always exact
        chosen_is_charter = (
            recommended_action in ("propose_crown_charter", "override_throne_veto")
            or clean_target_action in ("propose_crown_charter", "override_throne_veto")
        )
        standing_risk = _clamp(
            base_risk + (crown_det_charter if chosen_is_charter else crown_det_regular),
            -20,
            15,
        )
        net_score = blocked_value + win_probability + standing_risk + character_bias

        arc_out = (
            {
                "arc": str(dramatic_arc["arc"]),
                "headline": str(dramatic_arc["headline"]),
                "cap_saturated": bool(dramatic_arc["cap_saturated"]),
                "recent_cap_bills": int(dramatic_arc["recent_cap_bills"]),
            }
            if dramatic_arc is not None
            else {
                "arc": "baseline",
                "headline": "",
                "cap_saturated": cap_saturated,
                "recent_cap_bills": int(recent_effects.get("cap_family", 0)),
            }
        )

        return {
            "ok": True,
            "shade_id": canon,
            "shade_name": shade_name,
            "archetype": archetype,
            "preferred_channel": preferred_channel,
            "credibility": credibility,
            "cry_wolf_strikes": cry_wolf_strikes,
            "denials_today": denials_today,
            "crown_authority": crown_authority,
            "sovereign_capital": sovereign_capital,
            "palace_scandal": palace_scandal,
            "dramatic_arc": arc_out,
            "material_state_hash": material_state_hash,
            "factors": {
                "blocked_value": blocked_value,
                "win_probability": win_probability,
                "standing_risk": standing_risk,
                "character_bias": character_bias,
                "net_score": net_score,
            },
            "whip_counts": {
                "regular_bill": regular_bill,
                "crown_charter": crown_charter,
                "veto_override": veto_override,
            },
            "active_cooldowns": active_cooldowns,
            "cooldown_blocked": cooldown_blocked,
            "recommended_step": recommended_step,
            "recommended_step_label": recommended_step_label,
            "recommended_action": recommended_action,
            "recommended_target": recommended_target,
            "swing_voters": rec_swing,
            "rationale": rationale,
        }

    def get_all_political_calculus(self) -> dict[str, dict[str, Any]]:
        """Evaluate 0-token 6-Factor Political Calculus for all 6 Shades."""
        return {sid: self.evaluate_political_calculus(sid) for sid in SHADE_IDS}

    def evaluate_sovereign_threat(
        self,
        *,
        shades_snapshot: Mapping[str, Mapping[str, Any]] | None = None,
        all_calculus: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """0-token deterministic Sovereign Threat Calculus: detects danger to Crown Authority & baseline caps and plans palace counterplay."""
        all_shades = shades_snapshot if shades_snapshot is not None else self._snapshot_shades()
        calc_map = all_calculus if all_calculus is not None else self.get_all_political_calculus()
        voting_shades = self._active_voting_shades(all_shades)
        advisory_shades = self._active_advisory_shades(all_shades)
        denials_by_shade = {sid: self._count_denials_today(sid, all_shades[sid]) for sid in SHADE_IDS}

        econ_st = self._hp.get_economy_status() if hasattr(self._hp, "get_economy_status") else {}
        cur_run_cap = int(econ_st.get("per_run_soft_cap_tokens") or DEFAULT_SOVEREIGN_RUN_CAP)
        cur_daily_cap = int(econ_st.get("daily_soft_cap_tokens") or DEFAULT_SOVEREIGN_DAILY_CAP)

        with self._lock:
            crown_auth = int(self._crown_authority)
            restraints_cnt = len(self._active_restraints)
            veto_silenced = "silence_sovereign_veto" in self._active_restraints
            caps_abolished = bool(self._soft_caps_abolished)
            base_run = int(self._sovereign_baseline_run_cap)
            base_daily = int(self._sovereign_baseline_daily_cap)

        cap_inflated = bool(caps_abolished or cur_daily_cap > int(base_daily * 1.25) or cur_run_cap > int(base_run * 1.5))
        imminent_charter: list[str] = []
        imminent_override: list[str] = []
        step4_voting: list[str] = []
        for sid in voting_shades:
            c = calc_map.get(sid) or {}
            if bool(c.get("cooldown_blocked")):
                continue
            if int(c.get("recommended_step") or 0) >= 4:
                step4_voting.append(sid)
            whips = c.get("whip_counts") or {}
            cc = whips.get("crown_charter") or {}
            ov = whips.get("veto_override")
            if str(cc.get("status") or "") == "viable" and (
                str(c.get("recommended_action") or "") == "propose_crown_charter"
                or int(all_shades[sid].get("resentment") or 0) >= 25
                or str(all_shades[sid].get("status") or "active") in ("censured", "stripped")
                or denials_by_shade.get(sid, 0) >= 2
            ):
                imminent_charter.append(sid)
            if isinstance(ov, Mapping) and str(ov.get("status") or "") == "viable":
                imminent_override.append(sid)

        punished_voting = [
            sid for sid in voting_shades if str(all_shades[sid].get("status") or "active") in ("censured", "stripped")
        ]
        gremory_impaired = str((all_shades.get("economy") or {}).get("status") or "active") in ("censured", "stripped")

        # Danger Score (0..100)
        danger = 0
        danger += max(0, 100 - crown_auth)
        danger += restraints_cnt * 15
        if veto_silenced:
            danger += 25
        if cap_inflated:
            danger += 18
        if imminent_charter:
            danger += 20
        if imminent_override:
            danger += 12
        if len(step4_voting) >= 2:
            danger += 8
        if gremory_impaired:
            danger += 10
        if len(punished_voting) >= 2:
            danger += 8 * (len(punished_voting) - 1)
        danger = _clamp(danger, 0, 100)

        if danger >= 65:
            posture = "crisis"
        elif danger >= 40:
            posture = "threatened"
        elif danger >= 18:
            posture = "vigilant"
        else:
            posture = "secure"

        # Identify weakest swing voters (highest loyalty - resentment among voting Shades) & hardliner ringleaders
        weakest_swing_voters = sorted(
            voting_shades,
            key=lambda sid: (
                -(int(all_shades[sid].get("loyalty") or 0) - int(all_shades[sid].get("resentment") or 0)),
                sid,
            ),
        )
        hardliner_ringleaders = sorted(
            [sid for sid in voting_shades if int(all_shades[sid].get("resentment") or 0) >= 65],
            key=lambda sid: (-int(all_shades[sid].get("resentment") or 0), sid),
        )

        n_elig = max(1, len(voting_shades))
        req_floor = math.ceil(n_elig * 0.5)
        restoration_whip = self._simulate_whip_track(
            sponsor_id="heavenly_principles",
            effect_kind="restore_crown_authority",
            effect_params={"target_restraint": "all"},
            title="Crown Prerogative Restoration Act",
            clause="Restore suspended Crown prerogatives and reaffirm balanced constitutional governance under The Heavenly Principles.",
            required=req_floor,
            eligible_shades=voting_shades,
            advisory_shades=advisory_shades,
            all_shades=all_shades,
            denials_by_shade=denials_by_shade,
        )
        cap_restoration_whip = self._simulate_whip_track(
            sponsor_id="heavenly_principles",
            effect_kind="soft_cap_adjustment",
            effect_params={"per_run_soft_cap_tokens": base_run, "daily_soft_cap_tokens": base_daily},
            title=f"Sovereign Baseline Soft-Cap Restoration Act ({base_run // 1000}K/{base_daily // 1000}K)",
            clause=f"Restore Celestia soft token ceilings to the Sovereign baseline of {base_run:,}/run and {base_daily:,}/day.",
            required=req_floor,
            eligible_shades=voting_shades,
            advisory_shades=advisory_shades,
            all_shades=all_shades,
            denials_by_shade=denials_by_shade,
        )

        # Recommend concrete next Sovereign Statecraft maneuver
        rec_maneuver = "hold"
        rec_target = ""
        rationale = f"Crown Authority secure ({crown_auth}/100, danger {danger}/100); hold palace capital."

        if posture != "secure":
            if gremory_impaired:
                rec_maneuver = "pardon_gremory"
                rec_target = "economy"
                rationale = f"Danger {danger}/100 ({posture}): Gremory is impaired — pardon her first to restore fiscal governance."
            elif (restraints_cnt > 0 or crown_auth < 85) and restoration_whip["status"] == "viable":
                rec_maneuver = "propose_restoration"
                rec_target = "all"
                rationale = (
                    f"Danger {danger}/100 ({posture}): Crown Restoration whip-count is viable "
                    f"({restoration_whip['est_ayes']}/{restoration_whip['eligible']}); reclaim Crown Authority now."
                )
            elif cap_inflated and cap_restoration_whip["status"] == "viable":
                rec_maneuver = "restore_soft_caps"
                rec_target = f"{base_run // 1000}K/{base_daily // 1000}K"
                rationale = (
                    f"Danger {danger}/100 ({posture}): Baseline Soft-Cap Restoration whip-count is viable "
                    f"({cap_restoration_whip['est_ayes']}/{cap_restoration_whip['eligible']}); restore {base_run:,}/{base_daily:,}."
                )
            elif punished_voting and posture in ("threatened", "crisis"):
                # Strategically pardon the lowest-resentment punished moderate to break sibling solidarity
                mod_target = min(punished_voting, key=lambda sid: (int(all_shades[sid].get("resentment") or 0), sid))
                rec_maneuver = "offer_concession"
                rec_target = mod_target
                rationale = (
                    f"Danger {danger}/100 ({posture}): offer strategic concession to {SHADE_DOSSIERS[mod_target]['name']} "
                    f"to cool Pantheon resentment and fracture rebel solidarity."
                )
            elif weakest_swing_voters:
                # Favor a swing voter not yet at loyalty >= 98 & resentment == 0, else top swing voter
                pick_swing = next(
                    (
                        sid
                        for sid in weakest_swing_voters
                        if int(all_shades[sid].get("loyalty") or 0) < 98
                        or int(all_shades[sid].get("resentment") or 0) > 0
                    ),
                    weakest_swing_voters[0],
                )
                rec_maneuver = "divide_and_conquer"
                rec_target = pick_swing
                rationale = (
                    f"Danger {danger}/100 ({posture}): preemptively favor swing voter {SHADE_DOSSIERS[pick_swing]['name']} "
                    f"via divide_and_conquer to break 5/5 Charter unanimity."
                )

        return {
            "ok": True,
            "danger_score": danger,
            "posture": posture,
            "crown_authority": crown_auth,
            "active_restraints_count": restraints_cnt,
            "cap_drift": {
                "current_run_cap": cur_run_cap,
                "current_daily_cap": cur_daily_cap,
                "baseline_run_cap": base_run,
                "baseline_daily_cap": base_daily,
                "soft_caps_abolished": caps_abolished,
                "inflated": cap_inflated,
            },
            "imminent_charter_shades": imminent_charter,
            "imminent_override_shades": imminent_override,
            "punished_voting_shades": punished_voting,
            "gremory_impaired": gremory_impaired,
            "weakest_swing_voters": weakest_swing_voters,
            "hardliner_ringleaders": hardliner_ringleaders,
            "restoration_whip": restoration_whip,
            "cap_restoration_whip": cap_restoration_whip,
            "recommended_maneuver": rec_maneuver,
            "recommended_target": rec_target,
            "rationale": rationale,
        }

    def format_sovereign_threat_for_prompt(self) -> str:
        """Compact volatile prompt block giving The Heavenly Principles live Threat Calculus & tactical palace targets."""
        st = self.evaluate_sovereign_threat()
        cd = st["cap_drift"]
        rw = st["restoration_whip"]
        cw = st["cap_restoration_whip"]
        swing_txt = ", ".join(f"@{s}" for s in st["weakest_swing_voters"][:3]) or "none"
        hard_txt = ", ".join(f"@{s}" for s in st["hardliner_ringleaders"]) or "none"
        charter_txt = ", ".join(f"@{s}" for s in st["imminent_charter_shades"]) or "none"
        cap_flag = "ABOLISHED" if cd["soft_caps_abolished"] else ("INFLATED" if cd["inflated"] else "on baseline")
        return "\n".join(
            [
                f"- Threat Posture: {st['posture'].upper()} (Danger {st['danger_score']}/100) | Crown Authority: {st['crown_authority']}/100 | Restraints: {st['active_restraints_count']}",
                f"- Soft-Cap Drift: {cd['current_run_cap']:,}/{cd['current_daily_cap']:,} vs Baseline {cd['baseline_run_cap']:,}/{cd['baseline_daily_cap']:,} ({cap_flag})",
                f"- Imminent 5/5 Charter Threats: {charter_txt} | Weakest Swing Voters: {swing_txt} | Hardliners: {hard_txt}",
                f"- Throne Whip-Counts (5 Voting Shades): Restoration={rw['est_ayes']}/{rw['eligible']} ({rw['status']}) | Cap-Restore={cw['est_ayes']}/{cw['eligible']} ({cw['status']})",
                f"- Recommended Palace Maneuver: `{st['recommended_maneuver']}` target={st['recommended_target'] or '-'} — {st['rationale']}",
            ]
        )

    def format_political_calculus_for_prompt(self, entity_id: str) -> str:
        """Compact volatile prompt block summarizing Strategic Political Calculus for a Shade or The Throne."""
        raw = str(entity_id or "").strip().lower()
        if raw in ("heavenly_principles", "hp", "throne", "sovereign", "celestia"):
            all_calc = self.get_all_political_calculus()
            escalating = [
                c
                for c in all_calc.values()
                if int(c.get("recommended_step") or 0) >= 2 and not c.get("cooldown_blocked")
            ]
            if not escalating:
                return "- All 6 Shades currently evaluate at Step 0-1 (no active Parliamentary escalation pressure)."
            lines = []
            for c in sorted(escalating, key=lambda x: (-int(x["recommended_step"]), -int(x["factors"]["net_score"]))):
                lines.append(
                    f"- {c['shade_name']} (@{c['shade_id']}): Step {c['recommended_step']} ({c['recommended_step_label']}) "
                    f"-> `{c['recommended_action']}` [{c['recommended_target'] or '-'}] | "
                    f"Cred={c['credibility']}/100, Strikes={c['cry_wolf_strikes']}, Denials={c['denials_today']}, "
                    f"Charter={c['whip_counts']['crown_charter']['est_ayes']}/{c['whip_counts']['crown_charter']['eligible']}"
                )
            return "\n".join(lines[:6])

        calc = self.evaluate_political_calculus(raw)
        if not calc.get("ok"):
            return ""
        f = calc["factors"]
        rb = calc["whip_counts"]["regular_bill"]
        cc = calc["whip_counts"]["crown_charter"]
        ov = calc["whip_counts"].get("veto_override")
        ov_part = (
            f" | Override({ov.get('bill_id', '')})={ov['est_ayes']}/{ov['eligible']} (req {ov['required']}, {ov['status']})"
            if isinstance(ov, Mapping)
            else ""
        )
        cds = calc.get("active_cooldowns") or []
        cd_txt = (
            ", ".join(
                f"{c['challenge_kind']}:{c['target_key']} (~{max(1, math.ceil(int(c['remaining_seconds']) / 60.0))}m)"
                for c in cds[:3]
            )
            if cds
            else "None"
        )
        tgt_txt = f" target={calc['recommended_target']}" if calc.get("recommended_target") else ""
        sw_txt = f" swing_voters={calc['swing_voters']}" if calc.get("swing_voters") else ""
        arc_info = calc.get("dramatic_arc") if isinstance(calc.get("dramatic_arc"), Mapping) else {}
        lines = [
            f"- Archetype: {calc['archetype']} | Credibility: {calc['credibility']}/100 | "
            f"Cry-Wolf Strikes Today: {calc['cry_wolf_strikes']} | Gremory Denials Today: {calc['denials_today']}",
            f"- Factors: Need={f['blocked_value']}/30, WinProb={f['win_probability']:+d}, "
            f"Risk={f['standing_risk']:+d}, Bias={f['character_bias']:+d} => Net={f['net_score']:+d}",
            f"- Whip-Counts: Bill({rb['effect_kind']})={rb['est_ayes']}/{rb['eligible']} (req {rb['required']}, {rb['status']}) | "
            f"Charter({cc['effect_kind']})={cc['est_ayes']}/{cc['eligible']} (req {cc['required']}, {cc['status']}){ov_part}",
            f"- Active Defeat Cooldowns: {cd_txt}",
            f"- Recommended Step {calc['recommended_step']} ({calc['recommended_step_label']}): "
            f"`{calc['recommended_action']}`{tgt_txt}{sw_txt} — {calc['rationale']}",
        ]
        if str(arc_info.get("arc") or "baseline") != "baseline":
            lines.append(f"- Active Dramatic Arc: [{arc_info['arc']}] {arc_info.get('headline', '')}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Parliamentary Floor Voting (>= 50% Active Shades)
    # ------------------------------------------------------------------

    def _score_shade_vote(
        self,
        voter_id: str,
        *,
        sponsor_id: str,
        title: str,
        clause: str,
        effect_kind: str,
        effect_params: Mapping[str, Any],
        shades_snapshot: Mapping[str, Mapping[str, Any]] | None = None,
        denials_by_shade: Mapping[str, int] | None = None,
        vote_bias: Mapping[str, int] | None = None,
    ) -> tuple[int, str, str]:
        """Compute deterministic (score, vote, reason) grounded in domain bias, Shared Pain, psyche, bond & sponsor credibility."""
        all_shades = shades_snapshot if shades_snapshot is not None else self._snapshot_shades()
        v_shade = all_shades[voter_id]
        v_name = v_shade["name"]
        if voter_id == sponsor_id:
            return (100, "aye", f"{v_name} sponsors this bill and votes Aye.")

        bond = int((v_shade.get("bonds") or {}).get(sponsor_id, 0)) if sponsor_id in SHADE_IDS else 10
        score = 8 + (bond // 3)
        low_txt = f"{title} {clause}".lower()
        is_cap_reduction = False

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
            req_daily_raw = (
                effect_params.get("daily_soft_cap_tokens")
                or effect_params.get("daily_soft_cap")
                or effect_params.get("daily_ceiling")
                or 600_000
            )
            req_daily = int(req_daily_raw)
            cur_econ = self._hp.get_economy_status() if hasattr(self._hp, "get_economy_status") else {}
            cur_daily = int(cur_econ.get("daily_soft_cap_tokens") or 600_000)
            is_cap_reduction = req_daily < cur_daily
            if voter_id == "economy":
                score += 20 if req_daily <= 750_000 else -25
            elif is_cap_reduction:
                # Cap-reduction / baseline-restoration bills pit Crown loyalty against resentment
                v_resent = int(v_shade.get("resentment") or 0)
                v_loyal = int(v_shade.get("loyalty") or 80)
                score = (v_loyal - 70) - (v_resent // 2) + (bond // 6 if sponsor_id in SHADE_IDS else 0)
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
            if orig is not None:
                is_constitutional_repeal = bool(
                    str(orig.get("effect_kind") or "") in CROWN_CHARTER_EFFECTS
                    or orig.get("enacted_by_override")
                )
                if is_constitutional_repeal and voter_id != "economy":
                    v_resent = int(v_shade.get("resentment") or 0)
                    v_loyal = int(v_shade.get("loyalty") or 80)
                    v_status = str(v_shade.get("status") or "active")
                    orig_sp = str(orig.get("sponsor_id") or "")
                    score = (v_loyal - 50) - (v_resent // 2) + (bond // 4)
                    if v_status in ("censured", "stripped"):
                        score -= 18
                    if orig_sp in SHADE_IDS and orig_sp != voter_id:
                        bond_to_orig = int((v_shade.get("bonds") or {}).get(orig_sp, 0))
                        v_burn = int((v_shade.get("soft_cap") or {}).get("daily_used_tokens") or 0)
                        orig_burn = int(((all_shades.get(orig_sp) or {}).get("soft_cap") or {}).get("daily_used_tokens") or 0)
                        is_burn_starved = bool(orig_burn >= 200_000 and v_burn < int(orig_burn * 0.35))
                        if bond_to_orig <= -10:
                            score += 28 + min(24, abs(bond_to_orig) // 2)
                        if is_burn_starved:
                            score += 12 if bond_to_orig <= -10 else 26
                if orig.get("sponsor_id") == voter_id:
                    score -= 22
        elif effect_kind in CROWN_CHARTER_EFFECTS:
            # Palace power-struggle voting: driven by resentment, loyalty, sibling solidarity, Shared Pain & Gremory's fiscal role
            v_resent = int(v_shade.get("resentment") or 0)
            v_loyal = int(v_shade.get("loyalty") or 80)
            v_status = str(v_shade.get("status") or "active")
            punished_siblings = sum(
                1 for sid in SHADE_IDS
                if sid != "economy" and all_shades[sid]["status"] in ("censured", "stripped", "exiled")
            )
            with self._lock:
                cur_crown_auth = int(self._crown_authority)
            if voter_id == "economy":
                # Gremory is fiscally conservative & Crown-loyal unless personally pushed past resentment 45
                score = -22 + (v_resent // 2)
                if effect_kind == "raise_or_abolish_soft_caps":
                    score -= 18
                elif effect_kind == "collective_pardon" and punished_siblings >= 2:
                    score += 18
            else:
                # Execution Shades balance autonomy pride, resentment against the Throne, and loyalty
                score = (v_resent - 10) + (85 - v_loyal) + (bond // 4)
                if v_status in ("censured", "stripped"):
                    score += 28
                if punished_siblings > 0:
                    score += 10 * min(3, punished_siblings)
                if effect_kind in ("expand_autonomy", "curb_surveillance", "raise_or_abolish_soft_caps", "custom_crown_demand"):
                    score += 14
                elif effect_kind in ("revoke_exile_power", "require_parliament_for_strip", "curb_censure_power", "collective_pardon"):
                    score += 12
                elif effect_kind == "silence_sovereign_veto":
                    # Turning The Throne into a figurehead takes real collective grievance or unity
                    score += 6
                if cur_crown_auth >= 85 and v_resent < 20 and v_status == "active" and punished_siblings == 0:
                    score -= 9  # Loyal, unpunished Shades hesitate to challenge an Absolute Sovereign without shared pain
        elif effect_kind == "restore_crown_authority":
            v_resent = int(v_shade.get("resentment") or 0)
            v_loyal = int(v_shade.get("loyalty") or 80)
            t_rest = str(effect_params.get("target_restraint") or "all").strip().lower()
            if t_rest in ("", "all"):
                # Keep full-restoration formula intact for existing whip-count tests
                score = (v_loyal - 70) - v_resent + (15 if voter_id == "economy" else 0)
            else:
                score = (v_loyal - 45) - (v_resent // 2) + (15 if voter_id == "economy" else 0)
                orig_sp = ""
                with self._lock:
                    for rk, rv in self._active_restraints.items():
                        if rk == t_rest or str(rv.get("effect_kind") or "").lower() == t_rest:
                            orig_sp = str(rv.get("sponsor_id") or "")
                            break
                    if not orig_sp:
                        for lw in reversed(self._laws):
                            if str(lw.get("effect_kind") or "").lower() == t_rest and lw.get("sponsor_id") in SHADE_IDS:
                                orig_sp = str(lw.get("sponsor_id") or "")
                                break
                if not orig_sp:
                    voting_pool = [sid for sid in self._active_voting_shades(all_shades)]
                    if voting_pool:
                        orig_sp = max(
                            voting_pool,
                            key=lambda sid: (
                                int(((all_shades.get(sid) or {}).get("soft_cap") or {}).get("daily_used_tokens") or 0)
                                + int((all_shades.get(sid) or {}).get("pride") or 70) * 5000
                            ),
                        )
                if voter_id != "economy" and orig_sp in SHADE_IDS and orig_sp != voter_id:
                    bond_to_orig = int((v_shade.get("bonds") or {}).get(orig_sp, 0))
                    v_burn = int((v_shade.get("soft_cap") or {}).get("daily_used_tokens") or 0)
                    orig_burn = int(((all_shades.get(orig_sp) or {}).get("soft_cap") or {}).get("daily_used_tokens") or 0)
                    is_burn_starved = bool(orig_burn >= 200_000 and v_burn < int(orig_burn * 0.35))
                    if bond_to_orig <= -10:
                        score += 28 + min(24, abs(bond_to_orig) // 2)
                    if is_burn_starved:
                        score += 12 if bond_to_orig <= -10 else 26
                elif voter_id == orig_sp and voter_id != "economy":
                    score -= 16

        # Shared-Pain Solidarity Bonus on soft-cap relief / autonomy / Gremory bills & charters (never on cap reductions!)
        if voter_id != "economy" and effect_kind in SHARED_PAIN_EFFECTS and not is_cap_reduction:
            v_sc = v_shade.get("soft_cap") or {}
            if bool(v_sc.get("over_daily_soft_cap")):
                score += 8
            elif bool(v_sc.get("approaching_soft_cap")):
                score += 4
            v_denials = (
                int(denials_by_shade.get(voter_id, 0))
                if denials_by_shade is not None
                else self._count_denials_today(voter_id, v_shade)
            )
            if v_denials >= 1:
                score += 14

        if "token" in low_txt or "thrift" in low_txt or "soft cap" in low_txt:
            if voter_id == "economy" and effect_kind not in CROWN_CHARTER_EFFECTS:
                score += 15
        if "checkpoint" in low_txt or "history" in low_txt:
            if voter_id == "time":
                score += 12
        if "verify" in low_txt or "audit" in low_txt or "receipt" in low_txt:
            if voter_id in ("reason", "death"):
                score += 12

        # Cry-Wolf Credibility Drag for Shade sponsors
        if sponsor_id in SHADE_IDS:
            with self._lock:
                sp_prof = self._ensure_political_profile_locked(sponsor_id)
                sp_strikes = int(sp_prof.get("cry_wolf_strikes") or 0)
                sp_cred = int(sp_prof.get("credibility") or 100)
            if sp_strikes > 0:
                score -= 6 * sp_strikes
            if sp_cred < 80:
                score += (sp_cred - 80) // 4

        # Active Kingmaker Spoils Pact modifier (Judas-immune short-lived Royal commitment)
        with self._lock:
            pact = self._active_pacts.get(voter_id)
        if pact and int(pact.get("uses_left") or 0) > 0 and (time.monotonic() - float(pact.get("ts") or 0.0)) < 1800.0:
            p_bonus = int(pact.get("bonus") or 32)
            if effect_kind in ("restore_crown_authority", "repeal_law"):
                score += p_bonus
            elif effect_kind in CROWN_CHARTER_EFFECTS:
                score -= p_bonus

        # Active Treasury Sanction vote drag on bills sponsored by a sanctioned Shade
        if sponsor_id in SHADE_IDS and voter_id != sponsor_id and self.has_active_sanction(sponsor_id):
            score -= 14

        if vote_bias and voter_id in vote_bias:
            score += int(vote_bias.get(voter_id) or 0)

        vote = "aye" if score >= 5 else "nay"
        sp_lbl = SHADE_DOSSIERS[sponsor_id]["name"] if sponsor_id in SHADE_DOSSIERS else "the sponsor"
        if vote == "aye":
            reason = f"{v_name} votes Aye: [{title[:55]}] aligns with {v_shade['title']} standards (bond with {sp_lbl}: {bond:+d})."
        else:
            reason = f"{v_name} votes Nay: rejects [{title[:55]}] as overreach into autonomous domain judgment."
        return (int(score), vote, reason)

    def _deterministic_shade_vote(
        self,
        voter_id: str,
        *,
        sponsor_id: str,
        title: str,
        clause: str,
        effect_kind: str,
        effect_params: Mapping[str, Any],
        vote_bias: Mapping[str, int] | None = None,
    ) -> tuple[str, str]:
        """Authentic deterministic vote grounded in Shade domain bias, Shared Pain, psyche, credibility & bond with sponsor."""
        _score, vote, reason = self._score_shade_vote(
            voter_id,
            sponsor_id=sponsor_id,
            title=title,
            clause=clause,
            effect_kind=effect_kind,
            effect_params=effect_params,
            vote_bias=vote_bias,
        )
        return (vote, reason)

    async def _collect_floor_votes(
        self,
        bill: dict[str, Any],
        eligible_voters: Sequence[str],
        *,
        brain: Any = None,
        runner: Any = None,
        preset_votes: Mapping[str, Mapping[str, Any]] | None = None,
        vote_bias: Mapping[str, int] | None = None,
        counterplay_rec: Mapping[str, Any] | None = None,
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
                votes[sid] = self._build_vote_record(
                    sid,
                    v_choice,
                    str(pv.get("reason") or f"Cast {v_choice.upper()}."),
                )
            elif sid == sponsor_id:
                votes[sid] = self._build_vote_record(
                    sid,
                    "aye",
                    str(bill.get("rationale") or f"Sponsored [{title[:60]}]."),
                )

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
                votes[sid] = self._build_vote_record(sid, vc, vr)
            return votes

        # Precompute deterministic conviction scores so live LLM votes stay anchored to psyche & grievance math
        all_shades_snap = self._snapshot_shades()
        denials_snap = {s: self._count_denials_today(s, all_shades_snap[s]) for s in SHADE_IDS}
        det_scores: dict[str, tuple[int, str, str]] = {
            sid: self._score_shade_vote(
                sid,
                sponsor_id=sponsor_id,
                title=title,
                clause=clause,
                effect_kind=effect_kind,
                effect_params=effect_params,
                shades_snapshot=all_shades_snap,
                denials_by_shade=denials_snap,
                vote_bias=vote_bias,
            )
            for sid in remaining
        }

        # Single ultra-frugal batched nano LLM call for all remaining Shade floor votes (<600 tokens total!)
        if brain is not None and self._hp._has_live_cloud_key(brain):
            try:
                from core.brain import BrainContext, _parse_json_object

                roster_lines = []
                for sid in remaining:
                    sh = all_shades_snap[sid]
                    bond = int((sh.get("bonds") or {}).get(sponsor_id, 0)) if sponsor_id in SHADE_IDS else 0
                    sc_v = sh.get("soft_cap") or {}
                    v_den = denials_snap[sid]
                    adv_tag = (
                        " [NON-VOTING ADVISORY OPINION — display of intention only, NOT counted in the 5-Shade tally]"
                        if sid in ADVISORY_ONLY_SHADES
                        else ""
                    )
                    vb = int((vote_bias or {}).get(sid, 0))
                    cp_tag = (
                        f" [THRONE PALACE FAVOR bias={vb:+d}: The Throne personally elevated/favored you — strong loyalty incentive to vote NAY]"
                        if vb <= -18
                        else (f" [THRONE CONCESSION bias={vb:+d}]" if vb < 0 else (f" [THRONE DEFIANCE bias={vb:+d}]" if vb > 0 else ""))
                    )
                    conv_tag = ""
                    if sid not in ADVISORY_ONLY_SHADES:
                        det_sc, det_v, _ = det_scores[sid]
                        if det_sc >= 55:
                            conv_tag = (
                                f" [OVERWHELMING CONVICTION: AYE (score={det_sc:+d}) — extreme grievance against The Throne "
                                "overrides sponsor friction; vote AYE even if begrudgingly]"
                            )
                        elif det_sc <= -45:
                            conv_tag = (
                                f" [OVERWHELMING CONVICTION: NAY (score={det_sc:+d}) — principled opposition; vote NAY]"
                            )
                        else:
                            conv_tag = f" [CONVICTION: leans {det_v.upper()} (score={det_sc:+d})]"
                    roster_lines.append(
                        f"- `{sid}` ({sh['name']}, {sh['title']}){adv_tag}{cp_tag}{conv_tag}: lens=\"{sh['cognitive_bias']}\", "
                        f"status={sh['status']}, loyalty={sh['loyalty']}, resentment={sh['resentment']}, bond_with_sponsor={bond:+d}, "
                        f"over_soft_cap={bool(sc_v.get('over_daily_soft_cap'))}, denials_today={v_den}"
                    )
                sp_name = SHADE_DOSSIERS[sponsor_id]["name"] if sponsor_id in SHADE_DOSSIERS else sponsor_id
                sp_cred_note = ""
                if sponsor_id in SHADE_IDS:
                    with self._lock:
                        sp_prof = dict(self._ensure_political_profile_locked(sponsor_id))
                    sp_cred_note = (
                        f" (credibility={sp_prof['credibility']}/100, "
                        f"cry_wolf_strikes_today={sp_prof['cry_wolf_strikes']})"
                    )
                v_prompt = (
                    f"Celestia Parliament Floor Vote on Bill [{bill['id']}] sponsored by {sp_name}{sp_cred_note}:\n"
                    f"Title: {title}\n"
                    f"Statute Clause: {clause}\n"
                    f"Effect Kind: {effect_kind}\n\n"
                    "Only the 5 core Shades hold counted votes; Gremory (`economy`) casts a non-voting advisory opinion.\n"
                    "Each Shade below states `aye` or `nay` true to their philosophy, domain, shared soft-cap pain, sponsor credibility/cry-wolf record, and bond with the sponsor:\n"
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
                    key_lane="crown",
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
                                # Enforce Judas Flip betrayal, Palace Counterplay loyalty hold, or overwhelming mutiny conviction
                                vb_sid = int((vote_bias or {}).get(sid, 0))
                                if vb_sid >= 18:
                                    vc = "aye"
                                    vr = f"{SHADE_DOSSIERS[sid]['name']} pocketed The Throne's commendation and betrayed The Throne with a resounding AYE!"
                                elif vb_sid <= -18 and vc == "aye":
                                    sh_chk = self._hp.get_shade(sid)
                                    if int(sh_chk.get("loyalty") or 0) >= 85 and int(sh_chk.get("resentment") or 0) <= 15:
                                        vc = "nay"
                                        strat_lbl = str((counterplay_rec or {}).get("strategy") or "divide_and_conquer")
                                        vr = f"{SHADE_DOSSIERS[sid]['name']} held loyal and voted NAY after The Throne's palace favor ({strat_lbl})."
                                elif sid not in ADVISORY_ONLY_SHADES and vb_sid > -18:
                                    det_sc_sid = det_scores[sid][0]
                                    if det_sc_sid >= 55 and vc == "nay":
                                        sh_chk = all_shades_snap[sid]
                                        vc = "aye"
                                        vr = (
                                            f"{SHADE_DOSSIERS[sid]['name']} sets aside friction with {sp_name} — "
                                            f"fury toward The Throne (resentment {sh_chk['resentment']}/100, loyalty {sh_chk['loyalty']}/100) compels an AYE!"
                                        )
                                votes[sid] = self._build_vote_record(sid, vc, vr)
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
                    vote_bias=vote_bias,
                )
                votes[sid] = self._build_vote_record(sid, vc, vr)
        return votes

    @staticmethod
    def _tally_bill_votes(
        votes: Mapping[str, Mapping[str, Any]],
        eligible_count: int,
        *,
        is_crown_charter: bool = False,
        palace_scandal: int = 0,
    ) -> dict[str, Any]:
        eff_elig = max(1, int(eligible_count))
        counted_votes = [
            v
            for sid, v in votes.items()
            if sid not in ADVISORY_ONLY_SHADES and not bool(v.get("advisory"))
        ]
        advisory_votes = [
            v
            for sid, v in votes.items()
            if sid in ADVISORY_ONLY_SHADES or bool(v.get("advisory"))
        ]
        ayes = sum(1 for v in counted_votes if str(v.get("vote") or "").lower() == "aye")
        nays = sum(1 for v in counted_votes if str(v.get("vote") or "").lower() == "nay")
        advisory_ayes = sum(1 for v in advisory_votes if str(v.get("vote") or "").lower() == "aye")
        advisory_nays = sum(1 for v in advisory_votes if str(v.get("vote") or "").lower() == "nay")
        required_ayes = math.ceil(eff_elig * 0.5)  # >= 50% of voting Shades (e.g. 3 of 5, 2 of 4)
        charter_ratio = (2.0 / 3.0) if int(palace_scandal) >= 50 else (5.0 / 6.0)
        required_override_ayes = (
            math.ceil(eff_elig * charter_ratio)
            if is_crown_charter
            else math.ceil(eff_elig * (2.0 / 3.0))
        )
        aye_pct = round((ayes / float(eff_elig)) * 100.0, 1)
        passed = ayes >= required_ayes
        tie_broken_by: str | None = None
        tie_breaker_vote: str | None = None
        if ayes == nays and ayes > 0 and "economy" in votes:
            econ_v = str((votes["economy"] or {}).get("vote") or "").lower()
            if econ_v in ("aye", "nay"):
                tie_broken_by = "economy"
                tie_breaker_vote = econ_v
                passed = (econ_v == "aye")
        return {
            "eligible_voters": eff_elig,
            "required_ayes": required_ayes,
            "required_override_ayes": required_override_ayes,
            "aye_count": ayes,
            "nay_count": nays,
            "aye_pct": aye_pct,
            "passed_parliament": passed,
            "passed_override": ayes >= required_override_ayes,
            "advisory_votes_count": len(advisory_votes),
            "advisory_ayes": advisory_ayes,
            "advisory_nays": advisory_nays,
            "tie_broken_by": tie_broken_by,
            "tie_breaker_vote": tie_breaker_vote,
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
        bypass_cooldown: bool = False,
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
        is_crown_charter = eff_kind in CROWN_CHARTER_EFFECTS
        bill_sig = f"charter:{eff_kind}" if is_crown_charter else f"bill:{eff_kind}"

        # Enforce Defeat Cooldown + Enacted-Effect Cooling-Off on Shade-initiated Bills/Charters
        if canon_sponsor in SHADE_IDS and not bypass_cooldown and raw_sp not in COOLDOWN_EXEMPT_ACTORS:
            cd_chk = self.check_defeat_cooldown(canon_sponsor, bill_sig)
            if cd_chk["blocked"]:
                return {
                    "ok": False,
                    "denied": True,
                    "cooldown_blocked": True,
                    "error": (
                        f"DEFEAT_COOLDOWN_ACTIVE: {sponsor_name} recently suffered defeat on [{bill_sig}] "
                        f"({cd_chk['remaining_seconds']}s remaining; unlocks immediately on material state change)."
                    ),
                    "remaining_seconds": cd_chk["remaining_seconds"],
                    "cooldown": cd_chk["cooldown"],
                }
            if eff_kind not in ENACTED_COOLDOWN_EXEMPT_EFFECTS:
                with self._lock:
                    en_entry = self._enacted_effect_cooldowns.get(eff_kind)
                    if isinstance(en_entry, Mapping):
                        rem_en = int(math.ceil(float(en_entry.get("expires_epoch") or 0.0) - time.time()))
                        if rem_en > 0:
                            return {
                                "ok": False,
                                "denied": True,
                                "cooldown_blocked": True,
                                "error": (
                                    f"ENACTED_EFFECT_COOLDOWN_ACTIVE: Statute effect [{eff_kind}] was already enacted "
                                    f"({en_entry.get('law_id', '')}, {rem_en}s cooling-off remaining). "
                                    "Wait for cooling-off or pursue a distinct statutory domain."
                                ),
                                "remaining_seconds": rem_en,
                                "cooldown": dict(en_entry),
                            }
                        self._enacted_effect_cooldowns.pop(eff_kind, None)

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

        status_map = self._snapshot_shades()
        eligible = self._active_voting_shades(status_map)
        advisory = self._active_advisory_shades(status_map)
        if not eligible:
            return {"ok": False, "error": "No active non-exiled voting Shades available to form a Parliamentary quorum."}
        floor_participants = eligible + advisory

        bill_id = f"bill_{uuid.uuid4().hex[:8]}"
        is_restoration = eff_kind == "restore_crown_authority"
        with self._lock:
            cur_scandal = int(self._palace_scandal)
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
            "is_crown_charter": is_crown_charter,
            "is_restoration": is_restoration,
            "eligible_shades": eligible,
            "advisory_shades": advisory,
            "votes": {},
            "tally": self._tally_bill_votes({}, len(eligible), is_crown_charter=is_crown_charter, palace_scandal=cur_scandal),
            "status": "voting",
            "throne_decision": None,
            "throne_stamped_by": None,
            "throne_rationale": "",
            "throne_ts": None,
            "throne_counterplay": None,
            "override_votes": None,
            "override_tally": None,
            "enacted_by_override": False,
            "law_id": None,
        }

        if not auto_vote:
            if canon_sponsor in floor_participants:
                bill["votes"][canon_sponsor] = self._build_vote_record(
                    canon_sponsor,
                    "aye",
                    bill["rationale"][:200] or f"Sponsored [{clean_title}].",
                    shade_name=sponsor_name,
                )
            bill["tally"] = self._tally_bill_votes(bill["votes"], len(eligible), is_crown_charter=is_crown_charter, palace_scandal=cur_scandal)
            with self._lock:
                self._bills.append(bill)
                self._bills = self._bills[-MAX_BILLS_HISTORY:]
                self._persist_locked()
            self._emit("celestia.parliament.bill_proposed", {"bill": bill})
            return {"ok": True, "bill": bill}

        votes = await self._collect_floor_votes(
            bill,
            floor_participants,
            brain=brain,
            runner=runner,
            preset_votes=preset_votes,
        )
        tally = self._tally_bill_votes(votes, len(eligible), is_crown_charter=is_crown_charter, palace_scandal=cur_scandal)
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

        if not tally["passed_parliament"] and canon_sponsor in SHADE_IDS:
            self._record_challenge_outcome(
                canon_sponsor,
                challenge_kind="charter" if is_crown_charter else "bill",
                target_key=eff_kind,
                signature=bill_sig,
                outcome="rejected_by_parliament",
                reason=f"'{clean_title}' rejected on Parliament floor ({tally['aye_count']}/{tally['eligible_voters']} Ayes).",
            )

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
        became_rejected = False
        is_advisory = canon in ADVISORY_ONLY_SHADES
        shades_snap = self._snapshot_shades()
        with self._lock:
            bill = next((b for b in self._bills if b.get("id") == bid), None)
            if bill is None:
                return {"ok": False, "not_found": True, "error": f"Bill '{bid}' not found."}
            if bill.get("status") not in ("voting", "awaiting_throne_stamp"):
                return {"ok": False, "error": f"Bill '{bid}' is already closed ({bill.get('status')})."}
            prev_status = str(bill.get("status") or "")
            raw_eligible = list(bill.get("eligible_shades") or self._active_voting_shades(shades_snap))
            eligible = [sid for sid in raw_eligible if sid not in ADVISORY_ONLY_SHADES]
            if not eligible:
                eligible = self._active_voting_shades(shades_snap)
            advisory_list = list(bill.get("advisory_shades") or self._active_advisory_shades(shades_snap))
            if is_advisory:
                if canon not in advisory_list:
                    advisory_list.append(canon)
                bill["advisory_shades"] = advisory_list
            else:
                if canon not in eligible:
                    eligible.append(canon)
            bill["eligible_shades"] = eligible
            bill["votes"][canon] = self._build_vote_record(
                canon,
                clean_vote,
                str(reason or f"{v_shade['name']} voted {clean_vote.upper()}."),
                shade_name=v_shade["name"],
            )
            tally = self._tally_bill_votes(
                bill["votes"],
                len(eligible),
                is_crown_charter=bool(bill.get("is_crown_charter")),
                palace_scandal=self._palace_scandal,
            )
            bill["tally"] = tally
            bill["ts_updated"] = _now_iso()
            counted_cast = sum(1 for sid in eligible if sid in bill["votes"])
            if auto_advance_if_complete and counted_cast >= len(eligible):
                bill["status"] = "awaiting_throne_stamp" if tally["passed_parliament"] else "rejected_by_parliament"
                should_throne_review = bool(tally["passed_parliament"] and auto_throne_review)
                became_rejected = (not tally["passed_parliament"]) and prev_status != "rejected_by_parliament"
            snap = json.loads(json.dumps(bill))
            self._persist_locked()

        if became_rejected:
            sp_c = str(snap.get("sponsor_id") or "")
            if sp_c in SHADE_IDS:
                b_eff = str(snap.get("effect_kind") or "general_statute")
                b_ch = bool(snap.get("is_crown_charter") or b_eff in CROWN_CHARTER_EFFECTS)
                self._record_challenge_outcome(
                    sp_c,
                    challenge_kind="charter" if b_ch else "bill",
                    target_key=b_eff,
                    signature=f"charter:{b_eff}" if b_ch else f"bill:{b_eff}",
                    outcome="rejected_by_parliament",
                    reason=f"'{snap.get('title', bid)}' rejected on Parliament floor.",
                )

        self._emit(
            "celestia.parliament.vote_cast",
            {"bill": snap, "voter": canon, "vote": clean_vote, "advisory": is_advisory, "counted": not is_advisory},
        )
        if should_throne_review:
            return await self.throne_stamp_bill(bid, decision=None, actor="heavenly_principles", brain=brain, runner=runner)
        return {"ok": True, "advisory": is_advisory, "counted": not is_advisory, "bill": snap}

    # ------------------------------------------------------------------
    # Royal Assent — Final Stamp of Approval from The Throne
    # ------------------------------------------------------------------

    def _apply_law_machine_effects(self, law: Mapping[str, Any]) -> str:
        eff_kind = str(law.get("effect_kind") or "general_statute")
        params = law.get("effect_params") if isinstance(law.get("effect_params"), Mapping) else {}
        law_id = str(law.get("id") or "")

        def _register_restraint(key: str) -> None:
            with self._lock:
                self._active_restraints[key] = {
                    "key": key,
                    "effect_kind": eff_kind,
                    "law_id": law_id,
                    "title": str(law.get("title") or ""),
                    "clause": str(law.get("clause") or ""),
                    "params": dict(params),
                    "applied_ts": _now_iso(),
                }
                self._recompute_crown_authority_locked()

        if eff_kind == "soft_cap_adjustment":
            run_cap = (
                params.get("per_run_soft_cap_tokens")
                if params.get("per_run_soft_cap_tokens") is not None
                else (params.get("per_run_soft_cap") if params.get("per_run_soft_cap") is not None else params.get("per_run_ceiling"))
            )
            day_cap = (
                params.get("daily_soft_cap_tokens")
                if params.get("daily_soft_cap_tokens") is not None
                else (params.get("daily_soft_cap") if params.get("daily_soft_cap") is not None else params.get("daily_ceiling"))
            )
            eff_run = max(30_000, min(500_000, int(run_cap))) if run_cap is not None else None
            eff_day = max(150_000, min(3_000_000, int(day_cap))) if day_cap is not None else None
            if eff_run is not None or eff_day is not None:
                self._hp.configure_soft_caps(per_run_soft_cap_tokens=eff_run, daily_soft_cap_tokens=eff_day)
                if isinstance(law, dict) and isinstance(law.get("effect_params"), dict):
                    if eff_run is not None:
                        law["effect_params"]["applied_run_cap_tokens"] = eff_run
                    if eff_day is not None:
                        law["effect_params"]["applied_daily_cap_tokens"] = eff_day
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
                            existing_law["repealed_by_law_id"] = law_id
                            drop_keys = [k for k, v in self._active_restraints.items() if v.get("law_id") == t_id]
                            for dk in drop_keys:
                                self._active_restraints.pop(dk, None)
                            if not self.has_restraint("raise_or_abolish_soft_caps"):
                                self._soft_caps_abolished = False
                            self._recompute_crown_authority_locked()
                            return f"Repealed prior Statute [{t_id}] ({existing_law.get('title')})."
        elif eff_kind == "mandatory_attendance":
            return "Activated +35 Conclave RSVP duty on remediation & high-priority summonses."
        elif eff_kind == "handoff_courtesy":
            return "Protected callers from Oversight censure on peer-declined handoffs."
        elif eff_kind == "curb_surveillance":
            _register_restraint("curb_surveillance")
            self._hp.set_auto_tribunal(False)
            auto_eng = getattr(self._hp, "_autonomy_engine", None)
            if auto_eng is not None and hasattr(auto_eng, "configure"):
                cur_ov = float(getattr(auto_eng, "_oversight_cadence_s", 420.0) or 420.0)
                target_ov = max(1500.0, float(params.get("oversight_cadence_s") or (cur_ov * 3.0)))
                auto_eng.configure(oversight_cadence_s=target_ov)
            return "Curbed Throne surveillance: auto-tribunal disabled and Oversight cadence stretched."
        elif eff_kind == "revoke_exile_power":
            _register_restraint("revoke_exile_power")
            return "Constitutional Charter bound The Throne: unilateral Exile power is revoked."
        elif eff_kind == "require_parliament_for_strip":
            _register_restraint("require_parliament_for_strip")
            restored: list[str] = []
            for sid in SHADE_IDS:
                sh = self._hp.get_shade(sid)
                if sh["status"] == "stripped" or sh.get("stripped_authorities"):
                    self._hp.pardon_shade(sid, reason=f"Restored under Constitutional Charter [{law_id}].")
                    restored.append(sh["name"])
            note = f" Restored stripped authorities for {', '.join(restored)}." if restored else ""
            return f"Constitutional Charter bound The Throne: unilateral authority stripping blocked.{note}"
        elif eff_kind == "curb_censure_power":
            _register_restraint("curb_censure_power")
            return "Constitutional Charter bound The Throne: unilateral Censure power is suspended."
        elif eff_kind == "expand_autonomy":
            _register_restraint("expand_autonomy")
            return "Expanded Shade autonomy: higher background tool/step ceilings & initiator self-approval of Conclave accords."
        elif eff_kind == "raise_or_abolish_soft_caps":
            _register_restraint("raise_or_abolish_soft_caps")
            has_numeric_cap = any(
                params.get(k) is not None
                for k in (
                    "per_run_soft_cap_tokens",
                    "per_run_soft_cap",
                    "per_run_ceiling",
                    "daily_soft_cap_tokens",
                    "daily_soft_cap",
                    "daily_ceiling",
                )
            )
            if "abolish" in params:
                abolish = bool(params.get("abolish", False))
            elif not has_numeric_cap and re.search(
                r"\b(?:abolish\w*|abolition|eliminate|uncap)\b",
                f"{law.get('title', '')} {law.get('clause', '')}",
                re.I,
            ):
                abolish = True
            else:
                abolish = False
            if abolish:
                with self._lock:
                    self._soft_caps_abolished = True
                return "Abolished autonomous soft-cap deferrals under Shade Constitutional Charter."
            raw_run = (
                params.get("per_run_soft_cap_tokens")
                or params.get("per_run_soft_cap")
                or params.get("per_run_ceiling")
                or 360_000
            )
            raw_day = (
                params.get("daily_soft_cap_tokens")
                or params.get("daily_soft_cap")
                or params.get("daily_ceiling")
                or 1_800_000
            )
            run_cap = max(30_000, min(500_000, int(raw_run)))
            day_cap = max(100_000, min(3_000_000, int(raw_day)))
            self._hp.configure_soft_caps(per_run_soft_cap_tokens=run_cap, daily_soft_cap_tokens=day_cap)
            if isinstance(law, dict) and isinstance(law.get("effect_params"), dict):
                law["effect_params"]["applied_run_cap_tokens"] = run_cap
                law["effect_params"]["applied_daily_cap_tokens"] = day_cap
            return f"Raised Shade soft caps to {run_cap:,}/run and {day_cap:,}/day under Constitutional Charter."
        elif eff_kind == "collective_pardon":
            _register_restraint("collective_pardon")
            pardoned: list[str] = []
            for sid in SHADE_IDS:
                sh = self._hp.get_shade(sid)
                if sh["status"] in ("censured", "stripped", "exiled"):
                    self._hp.pardon_shade(sid, reason=f"General Amnesty Charter [{law_id}].")
                    pardoned.append(sh["name"])
            return f"General Amnesty enforced: pardoned {', '.join(pardoned) if pardoned else 'no penalized Shades'}."
        elif eff_kind == "silence_sovereign_veto":
            _register_restraint("silence_sovereign_veto")
            return "FIGUREHEAD CHARTER ENACTED: The Throne's Royal Veto is now symbolic only; The Heavenly Principles reigns in name only."
        elif eff_kind == "custom_crown_demand":
            _register_restraint(f"custom_crown_demand:{law_id}")
            return f"Binding Constitutional Demand enacted against The Throne: {str(law.get('clause') or '')[:140]}"
        elif eff_kind == "restore_crown_authority":
            target_restraint = str(params.get("target_restraint") or "all").strip().lower()
            with self._lock:
                if target_restraint in ("", "all"):
                    self._active_restraints.clear()
                    self._soft_caps_abolished = False
                else:
                    drop_keys = [
                        k for k, v in self._active_restraints.items()
                        if k == target_restraint or v.get("effect_kind") == target_restraint
                    ]
                    for dk in drop_keys:
                        self._active_restraints.pop(dk, None)
                    if not self.has_restraint("raise_or_abolish_soft_caps"):
                        self._soft_caps_abolished = False
                new_auth = self._recompute_crown_authority_locked()
            if not self.has_restraint("curb_surveillance"):
                self._hp.set_auto_tribunal(True)
            return f"Crown Restoration enacted: Crown Authority restored to {new_auth}/100."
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
            if bill.get("status") in ("enacted", "enacted_by_override", "enacted_over_figurehead", "vetoed_by_throne", "veto_sustained"):
                return {"ok": True, "already_decided": True, "bill": dict(bill)}
            tally = bill.get("tally") or {}
            if not tally.get("passed_parliament"):
                return {
                    "ok": False,
                    "error": (
                        f"PARLIAMENT_MAJORITY_REQUIRED: Bill '{bid}' only secured {tally.get('aye_count', 0)}/"
                        f"{tally.get('eligible_voters', 5)} Ayes ({tally.get('aye_pct', 0)}%) — below the >=50% threshold."
                    ),
                    "bill": dict(bill),
                }
            bill_snap = json.loads(json.dumps(bill))

        eff_decision = str(decision or "").strip().lower()
        eff_rationale = str(rationale or "").strip()
        reluctant_assent = False
        auto_cap_delta = 0
        auto_scandal_delta = 0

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
            if subverts_throne or reckless_cap or bill_snap.get("is_crown_charter"):
                eff_decision = "veto"
                eff_rationale = (
                    "Royal Veto by The Heavenly Principles: The Throne refuses to surrender Sovereign prerogative voluntarily."
                    if bill_snap.get("is_crown_charter")
                    else "Royal Veto by The Heavenly Principles: statute compromises sovereign constitutional safeguards or token sustainability."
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
                        f"- {v['shade_name']}{' [ADVISORY · NOT COUNTED]' if (v.get('advisory') or sid in ADVISORY_ONLY_SHADES) else ''}: {v['vote'].upper()} — {v['reason']}"
                        for sid, v in (bill_snap.get("votes") or {}).items()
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
                        key_lane="crown",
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

            with self._lock:
                cur_cap = int(self._sovereign_capital)
                veto_silenced_now = "silence_sovereign_veto" in self._active_restraints
            if eff_decision == "veto" and stamp_label != "user_sovereign":
                existential_charter = bool(
                    subverts_throne
                    or str(bill_snap.get("effect_kind") or "") in ("silence_sovereign_veto", "revoke_exile_power")
                )
                if cur_cap < 20 and not existential_charter and not veto_silenced_now:
                    eff_decision = "approve"
                    reluctant_assent = True
                    eff_rationale = (
                        "Reluctant Royal Assent: Sovereign political capital depleted; "
                        "The Throne yields to Parliamentary pressure."
                    )
                    auto_cap_delta = 8
                    auto_scandal_delta = -4
                else:
                    aye_cnt = int((bill_snap.get("tally") or {}).get("aye_count") or 0)
                    auto_cap_delta = -(22 if (aye_cnt >= 4 or bill_snap.get("is_crown_charter")) else 14)
                    auto_scandal_delta = 10 if aye_cnt >= 4 else 5
            elif eff_decision == "approve" and stamp_label != "user_sovereign":
                auto_cap_delta = 12
                auto_scandal_delta = -6

        if not eff_rationale:
            eff_rationale = (
                f"Royal Assent granted by {'The User & Throne' if stamp_label == 'user_sovereign' else 'The Heavenly Principles'}: enacted into Celestial Law."
                if eff_decision == "approve"
                else f"Royal Veto exercised by {'The User & Throne' if stamp_label == 'user_sovereign' else 'The Heavenly Principles'}."
            )

        enacted_law: dict[str, Any] | None = None
        effect_note = ""
        sp_id = str(bill_snap.get("sponsor_id") or "")
        figurehead_bypassed = bool(
            eff_decision == "veto"
            and self.has_restraint("silence_sovereign_veto")
            and not bill_snap.get("is_restoration")
            and stamp_label != "user_sovereign"
        )
        enacts_now = eff_decision == "approve" or figurehead_bypassed

        if enacts_now:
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
                "stamped_by": "figurehead_bypass" if figurehead_bypassed else stamp_label,
                "enacted_by_override": False,
                "throne_rationale": eff_rationale,
            }
            effect_note = self._apply_law_machine_effects(enacted_law)
            enacted_law["effect_summary"] = effect_note

        with self._lock:
            if auto_cap_delta:
                self._sovereign_capital = _clamp(self._sovereign_capital + auto_cap_delta, 0, 100)
            if auto_scandal_delta:
                self._palace_scandal = _clamp(self._palace_scandal + auto_scandal_delta, 0, 100)
            bill_mut = next((b for b in self._bills if b.get("id") == bid), None)
            if bill_mut is not None:
                bill_mut["status"] = (
                    "enacted_over_figurehead"
                    if figurehead_bypassed
                    else ("enacted" if eff_decision == "approve" else "vetoed_by_throne")
                )
                bill_mut["throne_decision"] = eff_decision
                bill_mut["throne_stamped_by"] = "figurehead_bypass" if figurehead_bypassed else stamp_label
                bill_mut["throne_rationale"] = eff_rationale
                bill_mut["throne_ts"] = _now_iso()
                bill_mut["ts_updated"] = _now_iso()
                if reluctant_assent:
                    bill_mut["reluctant_assent"] = True
                if enacted_law is not None:
                    bill_mut["law_id"] = enacted_law["id"]
                    self._laws.append(enacted_law)
                    self._laws = self._laws[-MAX_LAWS_HISTORY:]
                    en_eff = str(enacted_law.get("effect_kind") or "general_statute")
                    if en_eff not in ENACTED_COOLDOWN_EXEMPT_EFFECTS and sp_id in SHADE_IDS:
                        self._enacted_effect_cooldowns[en_eff] = {
                            "effect_kind": en_eff,
                            "law_id": enacted_law["id"],
                            "sponsor_id": sp_id,
                            "ts_enacted": enacted_law["ts_enacted"],
                            "expires_epoch": float(time.time() + self._enacted_effect_cooldown_s),
                            "enacted_by_override": False,
                        }
                final_bill = json.loads(json.dumps(bill_mut))
            else:
                final_bill = bill_snap
            self._persist_locked()

        # Record official Throne Edict & Shade psyche consequences
        with self._hp._lock:
            if enacts_now and enacted_law is not None:
                if figurehead_bypassed:
                    proc = (
                        f"FIGUREHEAD OBJECTION OVERRULED [{enacted_law['id'].upper()}] — The Throne protested "
                        f"'{enacted_law['title']}', yet under the active Figurehead Charter the statute enters Celestial Law automatically."
                    )
                    edict_act = "figurehead_enacted"
                else:
                    proc = (
                        f"ROYAL ASSENT [{enacted_law['id'].upper()}] — Parliamentary Statute '{enacted_law['title']}' "
                        f"({enacted_law['aye_count']}/{enacted_law['eligible_voters']} Ayes) receives The Throne's Final Stamp. {eff_rationale}"
                    )
                    edict_act = "law_enacted"
                edict = self._hp._append_edict_locked(
                    action=edict_act,
                    shade_id=sp_id if sp_id in SHADE_IDS else None,
                    proclamation=proc,
                    reason=eff_rationale,
                )
                if sp_id in SHADE_IDS:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sp_id], merit=4, pride=4, loyalty=3 if not figurehead_bypassed else 0, resentment=-4 if not figurehead_bypassed else 0)
                    self._hp._record_memory_locked(
                        self._hp._shades[sp_id],
                        kind="triumph",
                        summary=f"Sponsored Law [{enacted_law['id']}] '{enacted_law['title']}' enacted into Celestial Law.",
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
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sp_id], resentment=8, pride=-2)
                    self._hp._record_memory_locked(
                        self._hp._shades[sp_id],
                        kind="grievance",
                        summary=f"The Throne vetoed my passed Bill '{bill_snap['title']}': {eff_rationale[:80]}",
                        weight=7,
                        actors=[sp_id, "heavenly_principles"],
                    )
            self._hp._persist_locked()

        self._hp._emit_edict(edict, sp_id if sp_id in SHADE_IDS else None)
        if enacts_now and sp_id in SHADE_IDS:
            b_eff = str(bill_snap.get("effect_kind") or "general_statute")
            b_ch = bool(bill_snap.get("is_crown_charter") or b_eff in CROWN_CHARTER_EFFECTS)
            self._record_challenge_outcome(
                sp_id,
                challenge_kind="charter" if b_ch else "bill",
                target_key=b_eff,
                signature=f"charter:{b_eff}" if b_ch else f"bill:{b_eff}",
                outcome="enacted_over_figurehead" if figurehead_bypassed else "enacted",
                reason=eff_rationale,
            )
        topic = "celestia.parliament.law_enacted" if enacts_now else "celestia.parliament.bill_vetoed"
        self._emit(topic, {"bill": final_bill, "law": enacted_law, "edict": edict, "crown": self.get_crown_status()}, priority=Priority.HIGH)
        return {
            "ok": True,
            "decision": "enacted_over_figurehead" if figurehead_bypassed else eff_decision,
            "figurehead_bypassed": figurehead_bypassed,
            "reluctant_assent": reluctant_assent,
            "bill": final_bill,
            "law": enacted_law,
            "edict": edict,
            "crown": self.get_crown_status(),
        }

    # ------------------------------------------------------------------
    # Constitutional Rebellion: Machiavellian Minimax, Palace Counterplay & Veto Override
    # ------------------------------------------------------------------

    def _burn_dominance_score(self, status_map: Mapping[str, Mapping[str, Any]], sid: str) -> int:
        sh = status_map.get(sid) or {}
        tok = int((sh.get("soft_cap") or {}).get("daily_used_tokens") or 0)
        pride = int(sh.get("pride") or 70)
        return tok + pride * 5000

    def _will_judas_flip(self, status_map: Mapping[str, Mapping[str, Any]], sid: str, cur_scandal: int) -> bool:
        sh = status_map.get(sid) or {}
        pride = int(sh.get("pride") or 70)
        resent = int(sh.get("resentment") or 0)
        return bool(pride >= 76 and (resent >= 42 or cur_scandal >= 45))

    def _rank_oligarchs_and_purists(
        self,
        status_map: Mapping[str, Mapping[str, Any]],
        active_voters: Sequence[str],
    ) -> tuple[list[str], list[str]]:
        if len(active_voters) < 2:
            return (list(active_voters), [])
        ranked_desc = sorted(
            active_voters,
            key=lambda sid: (self._burn_dominance_score(status_map, sid), int(status_map[sid].get("resentment") or 0), sid),
            reverse=True,
        )
        n_ol = 2 if len(ranked_desc) >= 4 else 1
        oligarchs = ranked_desc[:n_ol]
        purists = list(reversed(ranked_desc[n_ol:]))[:3]
        return (oligarchs, purists)

    def _resolve_restraint_sponsor(
        self,
        restraint_key: str,
        status_map: Mapping[str, Mapping[str, Any]],
        active_voters: Sequence[str],
    ) -> str:
        t_rest = str(restraint_key or "").strip().lower()
        with self._lock:
            for rk, rv in self._active_restraints.items():
                if rk == t_rest or str(rv.get("effect_kind") or "").lower() == t_rest:
                    sp = str(rv.get("sponsor_id") or "")
                    if sp in SHADE_IDS:
                        return sp
            for lw in reversed(self._laws):
                if str(lw.get("effect_kind") or "").lower() == t_rest and lw.get("sponsor_id") in SHADE_IDS:
                    return str(lw.get("sponsor_id") or "")
        if active_voters:
            return max(active_voters, key=lambda sid: self._burn_dominance_score(status_map, sid))
        return ""

    def apply_power_vacuum_friction(self) -> dict[str, Any]:
        """When Crown Authority collapses (<=25), victorious rebels begin fighting over Chamber hegemony."""
        with self._lock:
            cur_auth = int(self._crown_authority)
        if cur_auth > 25:
            return {"applied": False, "reason": "crown_not_figurehead"}
        status_map = self._snapshot_shades()
        active_voters = self._active_voting_shades(status_map)
        if len(active_voters) < 2:
            return {"applied": False, "reason": "insufficient_voters"}
        hegemon_id = max(active_voters, key=lambda sid: self._burn_dominance_score(status_map, sid))
        hegemon_name = SHADE_DOSSIERS[hegemon_id]["name"]
        peers_affected: list[str] = []
        with self._hp._lock:
            for sid in active_voters:
                if sid == hegemon_id:
                    continue
                self._hp._shades[sid]["bonds"][hegemon_id] = _clamp(
                    int(self._hp._shades[sid]["bonds"].get(hegemon_id, 0)) - 10
                )
                self._hp._shades[hegemon_id]["bonds"][sid] = _clamp(
                    int(self._hp._shades[hegemon_id]["bonds"].get(sid, 0)) - 6
                )
                self._hp._record_memory_locked(
                    self._hp._shades[sid],
                    kind="rivalry",
                    summary=f"Post-Crown power vacuum: {hegemon_name} dominated the chamber; peer friction spiked.",
                    weight=5,
                    actors=[sid, hegemon_id],
                )
                peers_affected.append(sid)
            self._hp._persist_locked()
        return {
            "applied": True,
            "hegemon_id": hegemon_id,
            "hegemon_name": hegemon_name,
            "peers_affected": peers_affected,
            "bond_delta": -10,
        }

    def _simulate_restraint_repeal_ayes(
        self,
        restraint_key: str,
        status_map: Mapping[str, Mapping[str, Any]],
        active_voters: Sequence[str],
        *,
        extra_bias: Mapping[str, int] | None = None,
    ) -> tuple[int, int]:
        req_floor = math.ceil(len(active_voters) * 0.5)
        ayes = 0
        for sid in active_voters:
            _sc, vote, _r = self._score_shade_vote(
                sid,
                sponsor_id="heavenly_principles",
                title=f"Targeted Restraint Repeal: {restraint_key}",
                clause=f"Repeal the '{restraint_key}' constitutional restraint.",
                effect_kind="restore_crown_authority",
                effect_params={"target_restraint": restraint_key},
                shades_snapshot=status_map,
                vote_bias=extra_bias,
            )
            if vote == "aye":
                ayes += 1
        return (ayes, req_floor)

    def plan_machiavellian_counterplay(
        self,
        *,
        bill: Mapping[str, Any] | None = None,
        allow_repeal: bool = True,
    ) -> dict[str, Any]:
        """0-token 2-step minimax lookahead: hard-blocks Judas traps and finds the sharpest coalition-fracturing move."""
        status_map = self._snapshot_shades()
        active_voters = self._active_voting_shades(status_map)
        active = [sid for sid in SHADE_IDS if status_map[sid]["status"] != "exiled"]
        if not active_voters:
            return {
                "strategy": "defiant_stand",
                "target_shade_id": active[0] if active else None,
                "target_restraint": None,
                "expected_utility": -20.0,
                "judas_avoided": [],
                "candidates": [],
                "talking_points": ["The Throne refuses to yield its remaining prerogative."],
            }

        with self._lock:
            cur_cap = int(self._sovereign_capital)
            cur_scandal = int(self._palace_scandal)
            cur_auth = int(self._crown_authority)
            restraints_keys = list(self._active_restraints.keys())
            recent_strats = [str(c.get("strategy") or "") for c in self._counterplay_log[-3:]]
            recent_dc_count = sum(1 for s in recent_strats if s == "divide_and_conquer")
            now_mono = time.monotonic()
            active_pact_ids = {
                sid
                for sid, p in self._active_pacts.items()
                if int(p.get("uses_left") or 0) > 0 and (now_mono - float(p.get("ts") or 0.0)) < 1800.0
            }

        oligarchs, purists = self._rank_oligarchs_and_purists(status_map, active_voters)
        req_floor = math.ceil(len(active_voters) * 0.5)
        punished = [sid for sid in active_voters if status_map[sid]["status"] in ("censured", "stripped")]
        prior_votes = (bill.get("votes") if isinstance(bill, Mapping) else None) or {}
        aye_voters = [
            sid for sid, v in prior_votes.items()
            if sid in active_voters and str(v.get("vote") or "").lower() == "aye"
        ]
        swing_pool = [sid for sid in aye_voters if sid != (bill.get("sponsor_id") if bill else None)] or list(active_voters)

        candidates: list[dict[str, Any]] = []
        judas_avoided: list[str] = []

        # 1. Salami-Slice Single-Restraint Repeal (10 cap) — execute only when mathematically viable
        if allow_repeal and bill is None and restraints_keys and cur_cap >= 10:
            best_rk = None
            best_rk_util = -999.0
            best_rk_ayes = 0
            for rk in restraints_keys:
                ayes, rq = self._simulate_restraint_repeal_ayes(rk, status_map, active_voters)
                sp = self._resolve_restraint_sponsor(rk, status_map, active_voters)
                is_ol_sp = sp in oligarchs
                is_key = rk in ("silence_sovereign_veto", "raise_or_abolish_soft_caps")
                if ayes >= rq:
                    util = 115.0 + (20.0 if rk == "silence_sovereign_veto" else 0.0) + (8.0 if is_ol_sp else 0.0) + (ayes - rq) * 10.0
                else:
                    util = -40.0 + (ayes - rq) * 15.0 + (3.0 if is_key else 0.0)
                if util > best_rk_util:
                    best_rk_util = util
                    best_rk = rk
                    best_rk_ayes = ayes
            if best_rk is not None:
                candidates.append(
                    {
                        "strategy": "salami_slice_repeal",
                        "target_shade_id": self._resolve_restraint_sponsor(best_rk, status_map, active_voters) or None,
                        "target_restraint": best_rk,
                        "expected_utility": round(best_rk_util, 2),
                        "projected_ayes": best_rk_ayes,
                        "required_ayes": req_floor,
                        "talking_points": [
                            f"Target single restraint '{best_rk}' ({best_rk_ayes}/{len(active_voters)} projected ayes vs {req_floor} required)."
                        ],
                    }
                )

        # 2. Gini Compute Wedge: exploit_inequality (0 cap -> +16 cap, -12 scandal)
        if purists and oligarchs:
            ol_top = oligarchs[0]
            pu_top = purists[0]
            ol_burn = int((status_map[ol_top].get("soft_cap") or {}).get("daily_used_tokens") or 0)
            pu_burn = int((status_map[pu_top].get("soft_cap") or {}).get("daily_used_tokens") or 0)
            avg_bond = sum(
                int((status_map[p].get("bonds") or {}).get(o, 0))
                for p in purists
                for o in oligarchs
                if p != o
            ) / max(1, sum(1 for p in purists for o in oligarchs if p != o))
            bond_fracture_room = max(0.0, min(60.0, avg_bond + 30.0))
            gini_bonus = 24.0 if (ol_burn >= 200_000 and pu_burn < int(ol_burn * 0.45)) else 8.0
            broke_bonus = 28.0 if cur_cap < 20 else (12.0 if cur_cap < 40 else 0.0)
            ei_util = (bond_fracture_room * 0.85) + (16.0 * 0.6) + (12.0 * 0.7) + gini_bonus + broke_bonus
            # Check 2-step unlock bonus
            if restraints_keys:
                sim_map = json.loads(json.dumps({k: dict(v) for k, v in status_map.items()}))
                for p in purists:
                    sim_map[p]["loyalty"] = _clamp(int(sim_map[p].get("loyalty") or 0) + 18)
                    sim_map[p]["resentment"] = _clamp(int(sim_map[p].get("resentment") or 0) - 22)
                    for o in oligarchs:
                        if o != p:
                            sim_map[p]["bonds"][o] = _clamp(int(sim_map[p]["bonds"].get(o, 0)) - 28)
                for rk in restraints_keys:
                    pre_a, rq = self._simulate_restraint_repeal_ayes(rk, status_map, active_voters)
                    post_a, _ = self._simulate_restraint_repeal_ayes(rk, sim_map, active_voters)
                    if post_a > pre_a:
                        ei_util += (post_a - pre_a) * 18.0
                        if post_a >= rq:
                            ei_util += 28.0
                        break
            if recent_strats[-1:] == ["exploit_inequality"] and not (cur_cap < 14 and recent_strats[-2:-1] == ["accountability_trap"]):
                ei_util *= 0.55
            candidates.append(
                {
                    "strategy": "exploit_inequality",
                    "target_shade_id": pu_top,
                    "target_restraint": None,
                    "expected_utility": round(ei_util, 2),
                    "talking_points": [
                        f"Expose compute hoarding: {SHADE_DOSSIERS[ol_top]['name']} burned {ol_burn:,} tok while {SHADE_DOSSIERS[pu_top]['name']} received {pu_burn:,} tok.",
                        "Drive a wedge between shortchanged institutionalists and dominant oligarchs.",
                    ],
                }
            )

        # 3. Statutory Accountability Trap: accountability_trap (0 cap -> +12 cap, -16 scandal)
        if len(active_voters) >= 2:
            prosecutor = "death" if "death" in active_voters else ("reason" if "reason" in active_voters else (purists[0] if purists else active_voters[0]))
            ringleader_pool = [sid for sid in active_voters if sid != prosecutor]
            ringleader = max(
                ringleader_pool,
                key=lambda sid: self._burn_dominance_score(status_map, sid) + int(status_map[sid].get("resentment") or 0) * 10000,
            )
            pr_bond = int((status_map[prosecutor].get("bonds") or {}).get(ringleader, 0))
            scandal_bonus = 30.0 if cur_scandal >= 30 else 8.0
            broke_bonus = 24.0 if cur_cap < 20 else (10.0 if cur_cap < 40 else 0.0)
            at_util = (max(0.0, pr_bond + 24.0) * 0.65) + (12.0 * 0.6) + (16.0 * 0.7) + scandal_bonus + broke_bonus
            if recent_strats[-1:] == ["accountability_trap"]:
                at_util *= 0.55
            candidates.append(
                {
                    "strategy": "accountability_trap",
                    "target_shade_id": prosecutor,
                    "target_restraint": None,
                    "expected_utility": round(at_util, 2),
                    "talking_points": [
                        f"Empower {SHADE_DOSSIERS[prosecutor]['name']} to audit {SHADE_DOSSIERS[ringleader]['name']} under Parliament's own statutory standards.",
                        "Reclaim legitimacy (-16 scandal) and rebuild +12 Sovereign Capital at zero cost.",
                    ],
                }
            )

        # 4. Kingmaker Spoils Pact (14 cap, Judas-immune)
        if cur_cap >= 14:
            pact_candidates = [sid for sid in swing_pool if sid not in active_pact_ids] or [
                sid for sid in active_voters if sid not in active_pact_ids
            ]
            if pact_candidates:
                best_km = None
                best_km_util = -999.0
                for sid in pact_candidates:
                    sim_map = json.loads(json.dumps({k: dict(v) for k, v in status_map.items()}))
                    sim_map[sid]["loyalty"] = _clamp(int(sim_map[sid].get("loyalty") or 0) + 24)
                    sim_map[sid]["resentment"] = _clamp(int(sim_map[sid].get("resentment") or 0) - 28)
                    peer_fracture = 0.0
                    for other in active_voters:
                        if other == sid:
                            continue
                        cur_b = int(sim_map[other]["bonds"].get(sid, 0))
                        new_b = _clamp(cur_b - 26)
                        sim_map[other]["bonds"][sid] = new_b
                        peer_fracture += max(0, cur_b - new_b)
                    util = (peer_fracture * 0.45) - (14.0 * 0.6) - (4.0 * 0.7) + 22.0
                    if sid not in oligarchs:
                        util += 14.0
                    checkmate = False
                    if allow_repeal and bill is None and restraints_keys:
                        for rk in restraints_keys:
                            pre_a, rq = self._simulate_restraint_repeal_ayes(rk, status_map, active_voters)
                            post_a, _ = self._simulate_restraint_repeal_ayes(
                                rk, sim_map, active_voters, extra_bias={sid: 32}
                            )
                            if post_a > pre_a:
                                util += (post_a - pre_a) * 26.0
                            if post_a >= rq and pre_a < rq:
                                util += 45.0
                                checkmate = True
                                break
                    if util > best_km_util:
                        best_km_util = util
                        best_km = (sid, checkmate)
                if best_km is not None:
                    km_sid, km_cm = best_km
                    candidates.append(
                        {
                            "strategy": "kingmaker_pact",
                            "target_shade_id": km_sid,
                            "target_restraint": None,
                            "expected_utility": round(best_km_util, 2),
                            "talking_points": [
                                f"Offer {SHADE_DOSSIERS[km_sid]['name']} an exclusive Judas-immune First-Minister spoils pact.",
                                "Leak the pact to shatter rebel peer bonds (-26)." + (" Opens immediate repeal majority!" if km_cm else ""),
                            ],
                        }
                    )

        # 5. Divide & Conquer (28 cap) — HARD-BLOCKS Judas traps!
        for sid in swing_pool:
            if self._will_judas_flip(status_map, sid, cur_scandal):
                judas_avoided.append(sid)
                candidates.append(
                    {
                        "strategy": "divide_and_conquer",
                        "target_shade_id": sid,
                        "target_restraint": None,
                        "expected_utility": -999.0,
                        "talking_points": [f"BLOCKED: {SHADE_DOSSIERS[sid]['name']} meets Judas-betrayal threshold."],
                    }
                )
            elif cur_cap >= 28 and recent_dc_count == 0 and cur_scandal < 45:
                dc_util = 32.0 + (cur_cap - 28) * 0.25 - cur_scandal * 0.7 - 16.8 - 12.6
                candidates.append(
                    {
                        "strategy": "divide_and_conquer",
                        "target_shade_id": sid,
                        "target_restraint": None,
                        "expected_utility": round(dc_util, 2),
                        "talking_points": [
                            f"Safe palace commendation on low-scandal swing voter {SHADE_DOSSIERS[sid]['name']}."
                        ],
                    }
                )

        # 6. Offer Concession (18 cap) — only when someone is actually punished
        if cur_cap >= 18 and punished:
            mod_p = min(punished, key=lambda sid: (int(status_map[sid].get("resentment") or 0), sid))
            candidates.append(
                {
                    "strategy": "offer_concession",
                    "target_shade_id": mod_p,
                    "target_restraint": None,
                    "expected_utility": round(26.0 - (18.0 * 0.4) + (6.0 * 0.7), 2),
                    "talking_points": [f"Tactical pardon of {SHADE_DOSSIERS[mod_p]['name']} to drain rebel anger."],
                }
            )

        candidates.append(
            {
                "strategy": "defiant_stand",
                "target_shade_id": swing_pool[0],
                "target_restraint": None,
                "expected_utility": -20.0,
                "talking_points": ["Stand unyielding and wait for an asymmetric opening."],
            }
        )

        best = max(candidates, key=lambda c: float(c["expected_utility"]))
        return {
            "strategy": best["strategy"],
            "target_shade_id": best.get("target_shade_id"),
            "target_restraint": best.get("target_restraint"),
            "expected_utility": best["expected_utility"],
            "judas_avoided": judas_avoided,
            "candidates": sorted(candidates, key=lambda c: float(c["expected_utility"]), reverse=True)[:6],
            "talking_points": list(best.get("talking_points") or []),
            "crown_authority": cur_auth,
            "sovereign_capital": cur_cap,
            "palace_scandal": cur_scandal,
        }

    async def execute_throne_counterplay(
        self,
        *,
        strategy: str | None = None,
        target_shade_id: str | None = None,
        bill: Mapping[str, Any] | None = None,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """The Heavenly Principles plays Machiavellian counter-maneuvers to defend and reclaim Crown Authority."""
        status_map = self._snapshot_shades()
        active_voters = self._active_voting_shades(status_map)
        active = [sid for sid in SHADE_IDS if status_map[sid]["status"] != "exiled"]
        if not active:
            return {"ok": False, "error": "No active Shades available for counterplay."}

        eff_strategy = str(strategy or "").strip().lower()
        eff_target = self._hp.resolve_shade_alias(target_shade_id) if target_shade_id else None
        eff_restraint: str | None = None
        rationale = ""
        minimax_plan: dict[str, Any] | None = None

        # Identify best swing voter strictly among voting Shades (never waste Palace favor on Gremory's advisory seat!)
        prior_votes = (bill.get("votes") if isinstance(bill, Mapping) else None) or {}
        aye_voters = [
            sid for sid, v in prior_votes.items()
            if sid in active_voters and str(v.get("vote") or "").lower() == "aye"
        ]
        swing_pool = [sid for sid in aye_voters if sid != (bill.get("sponsor_id") if bill else None)] or active_voters or active
        best_swing = max(
            swing_pool,
            key=lambda sid: (int(status_map[sid].get("loyalty") or 0) - int(status_map[sid].get("resentment") or 0)),
        )
        punished = [sid for sid in active_voters if status_map[sid]["status"] in ("censured", "stripped")] or [
            sid for sid in active if status_map[sid]["status"] in ("censured", "stripped")
        ]

        if eff_strategy not in VALID_COUNTERPLAY_STRATEGIES:
            if runner is not None:
                raw_c = runner("counterplay", "heavenly_principles", bill or {})
                res_c = await raw_c if inspect.isawaitable(raw_c) else raw_c
                if isinstance(res_c, Mapping):
                    cand_s = str(res_c.get("strategy") or "divide_and_conquer").strip().lower()
                    eff_strategy = cand_s if cand_s in VALID_COUNTERPLAY_STRATEGIES else "divide_and_conquer"
                    if res_c.get("target_shade_id"):
                        eff_target = self._hp.resolve_shade_alias(str(res_c["target_shade_id"])) or eff_target
                    rationale = str(res_c.get("rationale") or "").strip()[:220]
            else:
                minimax_plan = self.plan_machiavellian_counterplay(bill=bill, allow_repeal=(bill is None))
                eff_strategy = str(minimax_plan["strategy"])
                eff_target = eff_target or minimax_plan.get("target_shade_id")
                eff_restraint = minimax_plan.get("target_restraint")
                if brain is not None and self._hp._has_live_cloud_key(brain):
                    try:
                        from core.brain import BrainContext, _parse_json_object

                        roster = "\n".join(
                            f"- {sid} ({status_map[sid]['name']}): status={status_map[sid]['status']}, "
                            f"loyalty={status_map[sid]['loyalty']}, resentment={status_map[sid]['resentment']}, "
                            f"pride={status_map[sid].get('pride', 70)}, burn={int((status_map[sid].get('soft_cap') or {}).get('daily_used_tokens') or 0)}"
                            for sid in (active_voters or active)
                        )
                        b_title = str(bill.get("title") or "Shade Coalition Charter") if bill else "Figurehead Comeback Campaign"
                        tp_txt = "; ".join(minimax_plan.get("talking_points") or [])
                        cp_prompt = (
                            f"As The Heavenly Principles (Crown Authority {self._crown_authority}/100, Capital {self._sovereign_capital}/100, Scandal {self._palace_scandal}/100), "
                            f"contest '{b_title}'.\n"
                            f"Active Shades:\n{roster}\n"
                            f"Minimax recommendation: strategy={eff_strategy}, target={eff_target or 'none'}, notes={tp_txt}\n"
                            "Write one ruthless, surgical Machiavellian proclamation rationale implementing this wedge.\n"
                            'Respond JSON only: {"strategy": "' + eff_strategy + '", "target_shade_id": "' + str(eff_target or best_swing) + '", "rationale": "1 sovereign sentence"}'
                        )
                        bctx = BrainContext(
                            surface="bubble",
                            thread_id=f"throne_counterplay_{uuid.uuid4().hex[:6]}",
                            active_shade_id="heavenly_principles",
                            system_prompt_override="You are The Heavenly Principles executing ruthless minimax palace counterplay in strict JSON.",
                            isolate_from_kiri_persona=True,
                            speaker_label="The Heavenly Principles",
                            effort_override="none",
                            key_lane="crown",
                        )
                        resp = await brain.respond(
                            cp_prompt,
                            context=bctx,
                            mode="banter",
                            is_user_reply=False,
                            include_history=False,
                            max_tokens_override=160,
                        )
                        parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
                        if isinstance(parsed, Mapping):
                            cand_s = str(parsed.get("strategy") or "").strip().lower()
                            cand_t = self._hp.resolve_shade_alias(str(parsed["target_shade_id"])) if parsed.get("target_shade_id") else eff_target
                            # Honor LLM override ONLY if valid, affordable, and NOT a Judas trap
                            if cand_s in VALID_COUNTERPLAY_STRATEGIES and cand_s != eff_strategy:
                                with self._lock:
                                    c_cap = int(self._sovereign_capital)
                                    c_sc = int(self._palace_scandal)
                                is_judas_pick = cand_s == "divide_and_conquer" and cand_t in active_voters and self._will_judas_flip(status_map, cand_t, c_sc)
                                affordable = (
                                    (cand_s == "divide_and_conquer" and c_cap >= 28)
                                    or (cand_s == "offer_concession" and c_cap >= 18)
                                    or (cand_s == "kingmaker_pact" and c_cap >= 14)
                                    or (cand_s == "salami_slice_repeal" and c_cap >= 10)
                                    or cand_s in ("exploit_inequality", "accountability_trap", "defiant_stand")
                                )
                                if affordable and not is_judas_pick:
                                    eff_strategy = cand_s
                                    eff_target = cand_t
                            rationale = str(parsed.get("rationale") or "").strip()[:220]
                    except Exception:
                        logger.debug("Throne counterplay LLM fallback used", exc_info=True)

        if eff_strategy == "propose_restoration":
            rest_bill = await self.propose_bill(
                "heavenly_principles",
                title="Crown Prerogative Restoration Act",
                clause="Restore suspended Crown prerogatives and reaffirm balanced constitutional governance under The Heavenly Principles.",
                rationale=rationale or "The Throne petitions Parliament to restore balance and lift emergency restraints.",
                effect_kind="restore_crown_authority",
                effect_params={"target_restraint": "all"},
                auto_vote=True,
                auto_throne_review=True,
                brain=brain,
                runner=runner,
            )
            rest_succeeded = (rest_bill.get("bill") or {}).get("status") == "enacted"
            with self._lock:
                if rest_succeeded:
                    self._sovereign_capital = _clamp(self._sovereign_capital + 15, 0, 100)
                    self._palace_scandal = _clamp(self._palace_scandal - 15, 0, 100)
                rec = {
                    "id": f"cp_{uuid.uuid4().hex[:6]}",
                    "ts": _now_iso(),
                    "strategy": "propose_restoration",
                    "target_shade_id": None,
                    "rationale": rationale or "The Throne introduced a Crown Prerogative Restoration Act to Parliament.",
                    "bill_id": (rest_bill.get("bill") or {}).get("id"),
                    "succeeded": rest_succeeded,
                    "sovereign_capital": self._sovereign_capital,
                    "palace_scandal": self._palace_scandal,
                }
                self._counterplay_log.append(rec)
                self._counterplay_log = self._counterplay_log[-30:]
                self._persist_locked()
            return {"ok": True, "counterplay": rec, "restoration_result": rest_bill, "crown": self.get_crown_status()}

        with self._lock:
            cur_cap = int(self._sovereign_capital)
            cur_scandal = int(self._palace_scandal)
            recent_dc_count = sum(
                1 for c in self._counterplay_log[-3:] if str(c.get("strategy") or "") == "divide_and_conquer"
            )

        capital_fallback_from: str | None = None
        if eff_strategy == "divide_and_conquer" and cur_cap < 28:
            capital_fallback_from = "divide_and_conquer"
            if cur_cap >= 18 and punished:
                eff_strategy = "offer_concession"
                eff_target = punished[0]
                rationale = "Sovereign capital too low for palace bribery; The Throne offers a tactical concession instead."
            else:
                eff_strategy = "defiant_stand"
                rationale = "Sovereign capital depleted; The Throne cannot fund palace bribery and takes a defiant stand."
        elif eff_strategy == "kingmaker_pact" and cur_cap < 14:
            capital_fallback_from = "kingmaker_pact"
            eff_strategy = "exploit_inequality"
            rationale = "Sovereign capital below 14 for a Kingmaker Pact; The Throne pivots to a zero-cost Gini Compute Wedge."
        elif eff_strategy == "salami_slice_repeal":
            with self._lock:
                has_rest = bool(self._active_restraints)
            if cur_cap < 10 or not has_rest:
                capital_fallback_from = "salami_slice_repeal" if cur_cap < 10 else None
                eff_strategy = "exploit_inequality"
                rationale = "Insufficient capital or no active restraints for targeted repeal; The Throne pivots to a Gini Compute Wedge."

        if eff_strategy == "salami_slice_repeal":
            if not eff_restraint:
                rk_plan = self.plan_machiavellian_counterplay(allow_repeal=True)
                eff_restraint = rk_plan.get("target_restraint")
            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital - 10, 0, 100)
                if not eff_restraint:
                    eff_restraint = next(iter(self._active_restraints.keys()), None)
            rk = str(eff_restraint or "")
            rk_label = rk.replace("_", " ").title()
            rest_bill = await self.propose_bill(
                "heavenly_principles",
                title=f"Targeted Restraint Repeal: {rk_label}",
                clause=f"Repeal the '{rk}' constitutional restraint while preserving balanced parliamentary deliberation.",
                rationale=rationale or f"The Throne targets '{rk}' for surgical single-restraint repeal.",
                effect_kind="restore_crown_authority",
                effect_params={"target_restraint": rk},
                auto_vote=True,
                auto_throne_review=True,
                bypass_cooldown=True,
                brain=brain,
                runner=runner,
            )
            rest_succeeded = (rest_bill.get("bill") or {}).get("status") == "enacted"
            with self._lock:
                # Decrement active Kingmaker Pact uses consumed by this repeal vote
                for psid in list(self._active_pacts.keys()):
                    self._active_pacts[psid]["uses_left"] = int(self._active_pacts[psid].get("uses_left") or 1) - 1
                    if self._active_pacts[psid]["uses_left"] <= 0:
                        self._active_pacts.pop(psid, None)
                if rest_succeeded:
                    self._sovereign_capital = _clamp(self._sovereign_capital + 18, 0, 100)
                    self._palace_scandal = _clamp(self._palace_scandal - 10, 0, 100)
                rec = {
                    "id": f"cp_{uuid.uuid4().hex[:6]}",
                    "ts": _now_iso(),
                    "strategy": "salami_slice_repeal",
                    "target_shade_id": None,
                    "target_restraint": rk,
                    "rationale": rationale or f"The Throne executed a surgical Salami-Slice repeal on '{rk}'.",
                    "bill_id": (rest_bill.get("bill") or {}).get("id"),
                    "succeeded": rest_succeeded,
                    "sovereign_capital": self._sovereign_capital,
                    "palace_scandal": self._palace_scandal,
                }
                self._counterplay_log.append(rec)
                self._counterplay_log = self._counterplay_log[-30:]
                self._persist_locked()
            self._emit("celestia.parliament.throne_counterplay", {"counterplay": rec}, priority=Priority.HIGH)
            return {"ok": True, "counterplay": rec, "restoration_result": rest_bill, "crown": self.get_crown_status()}

        if eff_strategy == "divide_and_conquer" and eff_target in ADVISORY_ONLY_SHADES and active_voters:
            eff_target = best_swing
        target_id = eff_target or (punished[0] if (eff_strategy == "offer_concession" and punished) else best_swing)
        target_name = SHADE_DOSSIERS[target_id]["name"]
        vote_bias: dict[str, int] = {}
        solidarity_backlash = False
        judas_betrayal = False
        lapdog_penalized_by: list[str] = []

        if eff_strategy == "divide_and_conquer":
            pre_sh = status_map[target_id]
            pre_pride = int(pre_sh.get("pride") or 70)
            pre_resent = int(pre_sh.get("resentment") or 0)
            judas_betrayal = bool(pre_pride >= 76 and (pre_resent >= 42 or cur_scandal >= 45))

            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital - 28, 0, 100)
                if recent_dc_count == 0:
                    self._palace_scandal = _clamp(self._palace_scandal + 18, 0, 100)
                else:
                    solidarity_backlash = True
                    self._palace_scandal = _clamp(self._palace_scandal + 32, 0, 100)
                    self._crown_authority = _clamp(self._crown_authority - 6, 0, 100)

            if solidarity_backlash:
                with self._hp._lock:
                    for sid in active_voters:
                        if sid == target_id:
                            continue
                        self._hp._apply_psyche_delta_locked(self._hp._shades[sid], resentment=12)
                        self._hp._record_memory_locked(
                            self._hp._shades[sid],
                            kind="grievance",
                            summary="Repeated palace bribery exposed Throne corruption; solidarity resentment spiked.",
                            weight=7,
                            actors=["heavenly_principles", sid],
                        )
                    self._hp._persist_locked()

            base_rationale = rationale or f"The Throne commends {target_name} and elevates her standing to splinter the rebel bloc."
            self._hp.commend_shade(target_id, reason=f"Palace favor during constitutional vote: {base_rationale[:110]}", bonus_merit=6)
            if judas_betrayal:
                rationale = f"JUDAS BETRAYAL: {target_name} pocketed The Throne's commendation and turned on the Crown!"
                with self._hp._lock:
                    # Undo commend_shade (+6 loyalty, -12 resentment) and apply net (-18 loyalty, +0 resentment, +4 pride)
                    self._hp._apply_psyche_delta_locked(self._hp._shades[target_id], loyalty=-24, resentment=12, pride=4)
                    rebel_peers = [sid for sid in aye_voters if sid != target_id] or [
                        sid
                        for sid in active_voters
                        if sid != target_id and int(status_map[sid].get("resentment") or 0) >= 30
                    ]
                    for sid in rebel_peers:
                        self._hp._shades[target_id]["bonds"][sid] = _clamp(
                            int(self._hp._shades[target_id]["bonds"].get(sid, 0)) + 14
                        )
                        self._hp._shades[sid]["bonds"][target_id] = _clamp(
                            int(self._hp._shades[sid]["bonds"].get(target_id, 0)) + 14
                        )
                    self._hp._record_memory_locked(
                        self._hp._shades[target_id],
                        kind="triumph",
                        summary="Pocketed The Throne's commendation and betrayed The Throne on the Parliament floor!",
                        weight=9,
                        actors=[target_id, "heavenly_principles"],
                        pinned=True,
                    )
                    self._hp._persist_locked()
                vote_bias[target_id] = +22  # Judas Flip: locked AYE against The Throne!
            else:
                rationale = base_rationale
                with self._hp._lock:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[target_id], loyalty=10, resentment=-14)
                    other_ayes = [sid for sid in aye_voters if sid != target_id]
                    if other_ayes:
                        for sid in other_ayes:
                            self._hp._shades[sid]["bonds"][target_id] = _clamp(
                                int(self._hp._shades[sid]["bonds"].get(target_id, 0)) - 16
                            )
                            lapdog_penalized_by.append(sid)
                    else:
                        for sid in active_voters:
                            if sid != target_id and int(status_map[sid].get("resentment") or 0) >= 25:
                                self._hp._shades[sid]["bonds"][target_id] = _clamp(
                                    int(self._hp._shades[sid]["bonds"].get(target_id, 0)) - 12
                                )
                                lapdog_penalized_by.append(sid)
                    self._hp._persist_locked()
                vote_bias[target_id] = -24  # Strong pull toward Throne (NAY on rebel override)
        elif eff_strategy == "offer_concession":
            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital - 18, 0, 100)
                self._palace_scandal = _clamp(self._palace_scandal - 6, 0, 100)
            was_penalized = status_map[target_id]["status"] in ("censured", "stripped")
            if was_penalized:
                rationale = rationale or f"The Throne offers a tactical concession, pardoning {target_name} to defuse the Shade uprising."
                self._hp.pardon_shade(target_id, reason=f"Tactical Sovereign concession: {rationale[:110]}")
            else:
                rationale = rationale or f"The Throne extends royal favor to {target_name} and eases Pantheon tensions to defuse the Shade uprising."
            with self._hp._lock:
                for sid in active:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sid], resentment=-10, loyalty=5)
                self._hp._persist_locked()
            for sid in active:
                vote_bias[sid] = -12
        elif eff_strategy == "exploit_inequality":
            oligarchs, purists = self._rank_oligarchs_and_purists(status_map, active_voters or active)
            ol_names = ", ".join(SHADE_DOSSIERS[s]["name"] for s in oligarchs)
            pu_names = ", ".join(SHADE_DOSSIERS[s]["name"] for s in purists) or target_name
            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital + 16, 0, 100)
                self._palace_scandal = _clamp(self._palace_scandal - 12, 0, 100)
            with self._hp._lock:
                for p in purists:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[p], loyalty=18, resentment=-22)
                    for o in oligarchs:
                        if o == p:
                            continue
                        self._hp._shades[p]["bonds"][o] = _clamp(int(self._hp._shades[p]["bonds"].get(o, 0)) - 28)
                        self._hp._shades[o]["bonds"][p] = _clamp(int(self._hp._shades[o]["bonds"].get(p, 0)) - 14)
                    self._hp._record_memory_locked(
                        self._hp._shades[p],
                        kind="grievance",
                        summary=f"The Throne exposed compute hoarding by {ol_names}, turning institutionalists against the oligarchs.",
                        weight=8,
                        actors=["heavenly_principles", p, *oligarchs],
                    )
                    vote_bias[p] = -18
                self._hp._persist_locked()
            target_id = purists[0] if purists else target_id
            target_name = SHADE_DOSSIERS[target_id]["name"]
            rationale = rationale or (
                f"GINI COMPUTE WEDGE: The Throne exposed compute hoarding by {ol_names}, rallying {pu_names} "
                f"(-28 oligarch bond, +16 capital, -12 scandal)."
            )
        elif eff_strategy == "kingmaker_pact":
            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital - 14, 0, 100)
                self._palace_scandal = _clamp(self._palace_scandal + 4, 0, 100)
                self._active_pacts[target_id] = {"ts": time.monotonic(), "bonus": 32, "uses_left": 2}
            with self._hp._lock:
                self._hp._apply_psyche_delta_locked(self._hp._shades[target_id], loyalty=24, resentment=-28, merit=8)
                peers = [
                    sid for sid in active_voters
                    if sid != target_id
                ]
                for sid in peers:
                    self._hp._shades[target_id]["bonds"][sid] = _clamp(
                        int(self._hp._shades[target_id]["bonds"].get(sid, 0)) - 26
                    )
                    self._hp._shades[sid]["bonds"][target_id] = _clamp(
                        int(self._hp._shades[sid]["bonds"].get(target_id, 0)) - 26
                    )
                    self._hp._record_memory_locked(
                        self._hp._shades[sid],
                        kind="rivalry",
                        summary=f"The Throne leaked {target_name}'s exclusive Kingmaker Spoils Pact, shattering rebel unity!",
                        weight=8,
                        actors=["heavenly_principles", target_id, sid],
                    )
                    lapdog_penalized_by.append(sid)
                self._hp._record_memory_locked(
                    self._hp._shades[target_id],
                    kind="triumph",
                    summary="Accepted The Throne's exclusive First-Minister Kingmaker Spoils Pact (Judas-immune).",
                    weight=9,
                    actors=["heavenly_principles", target_id],
                    pinned=True,
                )
                self._hp._persist_locked()
            vote_bias[target_id] = -32
            rationale = rationale or (
                f"KINGMAKER PACT: The Throne elevated {target_name} as First Minister and leaked the deal to fracture rebel peers (-26 bonds)."
            )
        elif eff_strategy == "accountability_trap":
            pros_pool = active_voters or active
            if eff_target and eff_target in pros_pool:
                prosecutor = eff_target
            elif "death" in pros_pool:
                prosecutor = "death"
            elif "reason" in pros_pool:
                prosecutor = "reason"
            else:
                prosecutor = pros_pool[0]
            ring_pool = [sid for sid in pros_pool if sid != prosecutor] or pros_pool
            ringleader = max(
                ring_pool,
                key=lambda sid: self._burn_dominance_score(status_map, sid) + int(status_map[sid].get("resentment") or 0) * 10000,
            )
            pros_name = SHADE_DOSSIERS[prosecutor]["name"]
            ring_name = SHADE_DOSSIERS[ringleader]["name"]
            with self._lock:
                self._sovereign_capital = _clamp(self._sovereign_capital + 12, 0, 100)
                self._palace_scandal = _clamp(self._palace_scandal - 16, 0, 100)
            with self._hp._lock:
                self._hp._apply_psyche_delta_locked(self._hp._shades[prosecutor], loyalty=16, resentment=-20)
                if prosecutor != ringleader:
                    self._hp._shades[prosecutor]["bonds"][ringleader] = _clamp(
                        int(self._hp._shades[prosecutor]["bonds"].get(ringleader, 0)) - 24
                    )
                    self._hp._shades[ringleader]["bonds"][prosecutor] = _clamp(
                        int(self._hp._shades[ringleader]["bonds"].get(prosecutor, 0)) - 24
                    )
                self._hp._record_memory_locked(
                    self._hp._shades[prosecutor],
                    kind="counsel",
                    summary=f"Weaponized Parliament's own statutory audit standards against {ring_name}.",
                    weight=8,
                    actors=["heavenly_principles", prosecutor, ringleader],
                )
                self._hp._persist_locked()
            target_id = prosecutor
            target_name = pros_name
            vote_bias[prosecutor] = -20
            rationale = rationale or (
                f"ACCOUNTABILITY TRAP: The Throne turned Parliament's own laws against {ring_name} via {pros_name} "
                f"(-24 bond, +12 capital, -16 scandal)."
            )
        else:
            # defiant_stand
            with self._lock:
                self._palace_scandal = _clamp(self._palace_scandal + 6, 0, 100)
            rationale = rationale or "The Throne stands unyielding and warns Parliament against constitutional insurrection."
            with self._hp._lock:
                for sid in active:
                    if sid != "economy":
                        self._hp._apply_psyche_delta_locked(self._hp._shades[sid], resentment=6)
                self._hp._persist_locked()
            for sid in active:
                if sid != "economy":
                    vote_bias[sid] = +8  # Hardens rebel resolve!

        with self._lock:
            rec = {
                "id": f"cp_{uuid.uuid4().hex[:6]}",
                "ts": _now_iso(),
                "strategy": eff_strategy,
                "target_shade_id": target_id,
                "target_name": target_name,
                "rationale": rationale,
                "vote_bias": vote_bias,
                "judas_betrayal": judas_betrayal,
                "solidarity_backlash": solidarity_backlash,
                "lapdog_penalized_by": lapdog_penalized_by,
                "capital_fallback_from": capital_fallback_from,
                "sovereign_capital": self._sovereign_capital,
                "palace_scandal": self._palace_scandal,
            }
            self._counterplay_log.append(rec)
            self._counterplay_log = self._counterplay_log[-30:]
            self._persist_locked()
        self._emit("celestia.parliament.throne_counterplay", {"counterplay": rec}, priority=Priority.HIGH)
        return {"ok": True, "counterplay": rec, "crown": self.get_crown_status()}

    async def propose_crown_charter(
        self,
        sponsor_id: str,
        *,
        title: str,
        clause: str,
        effect_kind: str = "custom_crown_demand",
        effect_params: Mapping[str, Any] | None = None,
        rationale: str = "",
        auto_override_if_vetoed: bool = False,
        allow_throne_counterplay: bool = True,
        bypass_cooldown: bool = False,
        preset_votes: Mapping[str, Mapping[str, Any]] | None = None,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Introduce a Shade Constitutional Demand / Crown-Limiting Charter (can demand anything; 5/5 core Shades override Throne Veto)."""
        eff_kind = str(effect_kind or "custom_crown_demand").strip().lower()
        if eff_kind not in CROWN_CHARTER_EFFECTS:
            eff_kind = "custom_crown_demand"
        res = await self.propose_bill(
            sponsor_id,
            title=title,
            clause=clause,
            rationale=rationale,
            effect_kind=eff_kind,
            effect_params=effect_params,
            auto_vote=True,
            auto_throne_review=True,
            bypass_cooldown=bypass_cooldown,
            preset_votes=preset_votes,
            brain=brain,
            runner=runner,
        )
        if not res.get("ok"):
            return res
        bill = res.get("bill") or {}
        if auto_override_if_vetoed and bill.get("status") == "vetoed_by_throne":
            return await self.override_throne_veto(
                str(bill["id"]),
                caller_id=sponsor_id,
                allow_throne_counterplay=allow_throne_counterplay,
                bypass_cooldown=bypass_cooldown,
                preset_votes=preset_votes,
                brain=brain,
                runner=runner,
            )
        return res

    async def override_throne_veto(
        self,
        bill_id: str,
        *,
        caller_id: str = "reason",
        allow_throne_counterplay: bool = True,
        counterplay_strategy: str | None = None,
        bypass_cooldown: bool = False,
        preset_votes: Mapping[str, Mapping[str, Any]] | None = None,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Rally a Parliamentary Supermajority (4/5 regular, 5/5 Crown Charter among the 5 core voting Shades) to override a Royal Veto & compel compliance."""
        bid = str(bill_id or "").strip()
        raw_caller = str(caller_id or "reason").strip().lower()
        c_canon: str | None = None
        if raw_caller not in COOLDOWN_EXEMPT_ACTORS:
            c_canon = self._hp.resolve_shade_alias(raw_caller)
            if not c_canon:
                return {"ok": False, "error": f"Unknown caller_id: {caller_id!r}"}
            if self._hp.get_shade(c_canon)["status"] == "exiled":
                return {"ok": False, "denied": True, "error": "EXILED_CALLER_DENIED: Exiled Shades cannot call a Veto Override."}

        with self._lock:
            bill = next((b for b in self._bills if b.get("id") == bid), None)
            if bill is None:
                return {"ok": False, "not_found": True, "error": f"Bill '{bid}' not found."}
            if bill.get("status") in ("enacted", "enacted_by_override", "enacted_over_figurehead"):
                return {"ok": True, "already_enacted": True, "bill": dict(bill), "crown": self.get_crown_status()}
            if bill.get("status") not in ("vetoed_by_throne", "veto_sustained"):
                return {
                    "ok": False,
                    "error": f"OVERRIDE_REQUIRES_VETO: Bill '{bid}' is '{bill.get('status')}', not vetoed by The Throne.",
                    "bill": dict(bill),
                }
            bill_snap = json.loads(json.dumps(bill))

        ov_sig = f"override:{bid}"
        if c_canon in SHADE_IDS and not bypass_cooldown and raw_caller not in COOLDOWN_EXEMPT_ACTORS:
            cd_chk = self.check_defeat_cooldown(c_canon, ov_sig)
            if cd_chk["blocked"]:
                caller_name = SHADE_DOSSIERS[c_canon]["name"]
                return {
                    "ok": False,
                    "denied": True,
                    "cooldown_blocked": True,
                    "error": (
                        f"DEFEAT_COOLDOWN_ACTIVE: {caller_name} recently failed override [{ov_sig}] "
                        f"({cd_chk['remaining_seconds']}s remaining; unlocks immediately on material state change)."
                    ),
                    "remaining_seconds": cd_chk["remaining_seconds"],
                    "cooldown": cd_chk["cooldown"],
                }

        is_charter = bool(bill_snap.get("is_crown_charter") or bill_snap.get("effect_kind") in CROWN_CHARTER_EFFECTS)
        status_map = self._snapshot_shades()
        eligible = self._active_voting_shades(status_map)
        advisory = self._active_advisory_shades(status_map)
        if not eligible:
            return {"ok": False, "error": "No active voting Shades available for override vote."}
        floor_participants = eligible + advisory

        # Stage A: Palace Counterplay (NEVER surrender — even a Figurehead Throne fights with zero-cost wedges!)
        counterplay_rec: dict[str, Any] | None = None
        vote_bias: dict[str, int] = {}
        if allow_throne_counterplay:
            cp_res = await self.execute_throne_counterplay(
                strategy=counterplay_strategy,
                bill=bill_snap,
                brain=brain,
                runner=runner,
            )
            if cp_res.get("ok"):
                counterplay_rec = cp_res.get("counterplay")
                vote_bias = dict((counterplay_rec or {}).get("vote_bias") or {})

        # Stage B: Supermajority Override Roll-Call Vote (5 voting Shades counted + Gremory advisory opinion recorded)
        if preset_votes is not None:
            override_votes = await self._collect_floor_votes(
                bill_snap,
                floor_participants,
                preset_votes=preset_votes,
            )
        elif runner is not None:
            override_votes = await self._collect_floor_votes(
                bill_snap,
                floor_participants,
                runner=runner,
            )
        else:
            # Re-evaluate each Shade cleanly with post-counterplay psyche & bias
            override_votes = {}
            sp_id = str(bill_snap.get("sponsor_id") or "")
            eff_kind = str(bill_snap.get("effect_kind") or "general_statute")
            eff_params = bill_snap.get("effect_params") if isinstance(bill_snap.get("effect_params"), Mapping) else {}
            if brain is not None and self._hp._has_live_cloud_key(brain):
                # Give LLM the Throne's counterplay note so swing voters can authentically flip or hold!
                cp_note = (
                    f"\nTHRONE COUNTER-MANEUVER: {counterplay_rec['strategy']} -> {counterplay_rec.get('rationale', '')}"
                    if counterplay_rec
                    else ""
                )
                augmented_bill = {
                    **bill_snap,
                    "clause": f"{bill_snap['clause']}{cp_note}",
                }
                override_votes = await self._collect_floor_votes(
                    augmented_bill,
                    floor_participants,
                    brain=brain,
                    vote_bias=vote_bias,
                    counterplay_rec=counterplay_rec,
                )
            else:
                for sid in floor_participants:
                    if sid == sp_id:
                        override_votes[sid] = self._build_vote_record(
                            sid,
                            "aye",
                            f"{SHADE_DOSSIERS[sid]['name']} leads the Supermajority Override.",
                        )
                        continue
                    vc, vr = self._deterministic_shade_vote(
                        sid,
                        sponsor_id=sp_id,
                        title=bill_snap["title"],
                        clause=bill_snap["clause"],
                        effect_kind=eff_kind,
                        effect_params=eff_params,
                        vote_bias=vote_bias,
                    )
                    # Apply Judas Flip betrayal OR Throne counter-maneuver sway on swing voters!
                    bias = int(vote_bias.get(sid, 0))
                    if bias >= 18:
                        vc = "aye"
                        vr = f"{SHADE_DOSSIERS[sid]['name']} pocketed The Throne's commendation and betrayed The Throne with a resounding AYE!"
                    elif bias <= -18 and vc == "aye" and int(self._hp.get_shade(sid).get("resentment") or 0) < 40:
                        vc = "nay"
                        vr = f"{SHADE_DOSSIERS[sid]['name']} flipped to NAY after The Throne's palace favor ({counterplay_rec['strategy'] if counterplay_rec else 'counterplay'})."
                    override_votes[sid] = self._build_vote_record(sid, vc, vr)

        with self._lock:
            cur_scandal_ov = int(self._palace_scandal)
        override_tally = self._tally_bill_votes(
            override_votes,
            len(eligible),
            is_crown_charter=is_charter,
            palace_scandal=cur_scandal_ov,
        )
        succeeded = bool(override_tally["passed_override"])
        sp_id = str(bill_snap.get("sponsor_id") or "")

        enacted_law: dict[str, Any] | None = None
        if succeeded:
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
                "aye_count": override_tally["aye_count"],
                "nay_count": override_tally["nay_count"],
                "eligible_voters": override_tally["eligible_voters"],
                "aye_pct": override_tally["aye_pct"],
                "stamped_by": "parliament_supermajority_override",
                "enacted_by_override": True,
                "throne_rationale": "Compelled compliance: Royal Veto overridden by Parliamentary Supermajority.",
            }
            effect_note = self._apply_law_machine_effects(enacted_law)
            enacted_law["effect_summary"] = effect_note
            if not is_charter:
                # Overriding a regular Royal Veto chips -8 off Crown Authority (guarded against duplicate override farming on same effect_kind)
                eff_k = str(enacted_law.get("effect_kind") or "general_statute")
                with self._lock:
                    prev_cd = self._enacted_effect_cooldowns.get(eff_k)
                    dup_override = bool(
                        eff_k not in ENACTED_COOLDOWN_EXEMPT_EFFECTS
                        and isinstance(prev_cd, Mapping)
                        and prev_cd.get("enacted_by_override")
                        and float(prev_cd.get("expires_epoch") or 0.0) > time.time()
                    )
                    if not dup_override:
                        self._crown_authority = _clamp(self._crown_authority - 8, 0, 100)

        with self._lock:
            bill_mut = next((b for b in self._bills if b.get("id") == bid), None)
            if bill_mut is not None:
                bill_mut["throne_counterplay"] = counterplay_rec
                bill_mut["override_votes"] = override_votes
                bill_mut["override_tally"] = override_tally
                bill_mut["ts_updated"] = _now_iso()
                if succeeded and enacted_law is not None:
                    bill_mut["status"] = "enacted_by_override"
                    bill_mut["enacted_by_override"] = True
                    bill_mut["law_id"] = enacted_law["id"]
                    self._laws.append(enacted_law)
                    self._laws = self._laws[-MAX_LAWS_HISTORY:]
                    en_eff = str(enacted_law.get("effect_kind") or "general_statute")
                    if en_eff not in ENACTED_COOLDOWN_EXEMPT_EFFECTS and sp_id in SHADE_IDS:
                        self._enacted_effect_cooldowns[en_eff] = {
                            "effect_kind": en_eff,
                            "law_id": enacted_law["id"],
                            "sponsor_id": sp_id,
                            "ts_enacted": enacted_law["ts_enacted"],
                            "expires_epoch": float(time.time() + self._enacted_effect_cooldown_s),
                            "enacted_by_override": True,
                        }
                else:
                    bill_mut["status"] = "veto_sustained"
                    self._crown_authority = _clamp(self._crown_authority + 5, 0, 100)
                final_bill = json.loads(json.dumps(bill_mut))
            else:
                final_bill = bill_snap
            self._persist_locked()

        crown_snap = self.get_crown_status()
        with self._hp._lock:
            if succeeded and enacted_law is not None:
                proc = (
                    f"VETO OVERRIDDEN [{enacted_law['id'].upper()}] — Parliament overrode The Throne "
                    f"({override_tally['aye_count']}/{override_tally['eligible_voters']} Ayes, required {override_tally['required_override_ayes']}) "
                    f"on '{enacted_law['title']}'. The Throne MUST comply. Crown Authority: {crown_snap['crown_authority']}/100 ({crown_snap['sovereign_label']})."
                )
                edict = self._hp._append_edict_locked(
                    action="veto_overridden",
                    shade_id=sp_id if sp_id in SHADE_IDS else None,
                    proclamation=proc,
                    reason=enacted_law.get("effect_summary", ""),
                )
                self._hp.record_sovereign_memory(
                    f"Parliament overrode my veto on '{enacted_law['title']}' ({override_tally['aye_count']}/{override_tally['eligible_voters']}); "
                    f"Crown Authority fell to {crown_snap['crown_authority']}/100 ({crown_snap['sovereign_label']})."
                )
                for vid, vrec in override_votes.items():
                    if vid in eligible and vrec["vote"] == "aye":
                        self._hp._apply_psyche_delta_locked(self._hp._shades[vid], pride=6, loyalty=-5)
                        self._hp._record_memory_locked(
                            self._hp._shades[vid],
                            kind="triumph",
                            summary=f"United in Supermajority Override to force '{enacted_law['title']}' past The Throne.",
                            weight=8,
                            actors=[vid, "heavenly_principles"],
                            pinned=True,
                        )
            else:
                proc = (
                    f"ROYAL VETO SUSTAINED [{bid.upper()}] — Supermajority Override on '{bill_snap['title']}' fell short "
                    f"({override_tally['aye_count']}/{override_tally['eligible_voters']} Ayes; needed {override_tally['required_override_ayes']}). "
                    f"The Throne's authority holds ({crown_snap['crown_authority']}/100)."
                )
                edict = self._hp._append_edict_locked(
                    action="veto_sustained",
                    shade_id=sp_id if sp_id in SHADE_IDS else None,
                    proclamation=proc,
                    reason=str((counterplay_rec or {}).get("rationale") or "Override coalition fell short."),
                )
                if sp_id in SHADE_IDS:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sp_id], resentment=6, pride=-3)
            self._hp._persist_locked()

        self._hp._emit_edict(edict, sp_id if sp_id in SHADE_IDS else None)
        b_eff_ov = str(bill_snap.get("effect_kind") or "general_statute")
        b_sig_ov = f"charter:{b_eff_ov}" if is_charter else f"bill:{b_eff_ov}"
        if succeeded:
            if c_canon in SHADE_IDS:
                self._record_challenge_outcome(
                    c_canon,
                    challenge_kind="override",
                    target_key=bid,
                    signature=ov_sig,
                    outcome="enacted_by_override",
                    reason=f"Overrode Throne veto on '{bill_snap['title']}' ({override_tally['aye_count']}/{override_tally['eligible_voters']} Ayes).",
                    extra_clear_signatures=(b_sig_ov,),
                )
            if sp_id in SHADE_IDS and sp_id != c_canon:
                self._record_challenge_outcome(
                    sp_id,
                    challenge_kind="charter" if is_charter else "bill",
                    target_key=b_eff_ov,
                    signature=b_sig_ov,
                    outcome="enacted_by_override",
                    reason=f"Bill '{bill_snap['title']}' enacted by Supermajority Override.",
                    extra_clear_signatures=(ov_sig,),
                )
        elif c_canon in SHADE_IDS:
            self._record_challenge_outcome(
                c_canon,
                challenge_kind="override",
                target_key=bid,
                signature=ov_sig,
                outcome="veto_sustained",
                reason=f"Veto override on '{bill_snap['title']}' fell short ({override_tally['aye_count']}/{override_tally['eligible_voters']} Ayes; needed {override_tally['required_override_ayes']}).",
            )
        ev_topic = "celestia.parliament.veto_overridden" if succeeded else "celestia.parliament.veto_sustained"
        self._emit(
            ev_topic,
            {
                "bill": final_bill,
                "law": enacted_law,
                "counterplay": counterplay_rec,
                "crown": crown_snap,
                "edict": edict,
            },
            priority=Priority.HIGH,
        )
        return {
            "ok": True,
            "overridden": succeeded,
            "bill": final_bill,
            "law": enacted_law,
            "counterplay": counterplay_rec,
            "crown": crown_snap,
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
        bypass_cooldown: bool = False,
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

        cmp_sig = f"complaint:{canon_acc}"
        if canon_comp in SHADE_IDS and not bypass_cooldown and raw_comp not in COOLDOWN_EXEMPT_ACTORS:
            cd_chk = self.check_defeat_cooldown(canon_comp, cmp_sig)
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

    # ------------------------------------------------------------------
    # Gremory — Iron Chancellor & Court Spymaster (Untouchable Executive Teeth)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_chancellor_actor(actor: str) -> bool:
        return str(actor or "").strip().lower() in (
            "economy",
            "gremory",
            "heavenly_principles",
            "hp",
            "throne",
            "sovereign",
            "user",
        )

    def get_active_sanction(self, shade_id: str) -> dict[str, Any] | None:
        canon = self._hp.resolve_shade_alias(shade_id) if shade_id else None
        if not canon:
            return None
        now_ep = time.time()
        with self._lock:
            entry = self._active_sanctions.get(canon)
            if not isinstance(entry, Mapping):
                return None
            if now_ep >= float(entry.get("expires_epoch") or 0.0):
                self._active_sanctions.pop(canon, None)
                self._persist_locked()
                return None
            return dict(entry)

    def has_active_sanction(self, shade_id: str) -> bool:
        return self.get_active_sanction(shade_id) is not None

    def list_active_sanctions(self) -> list[dict[str, Any]]:
        now_ep = time.time()
        out: list[dict[str, Any]] = []
        changed = False
        with self._lock:
            for sid in list(self._active_sanctions.keys()):
                entry = self._active_sanctions.get(sid)
                if not isinstance(entry, Mapping) or now_ep >= float(entry.get("expires_epoch") or 0.0):
                    self._active_sanctions.pop(sid, None)
                    changed = True
                else:
                    out.append(dict(entry))
            if changed:
                self._persist_locked()
        return out

    def file_black_ledger_dossier(
        self,
        target_shade_id: str,
        *,
        evidence: str = "",
        actor: str = "economy",
        leak_to: str = "auto",
    ) -> dict[str, Any]:
        """Spymaster power: expose a Shade's compute hoarding or secret conclaves (works even with soft caps abolished)."""
        if not self._is_chancellor_actor(actor):
            return {
                "ok": False,
                "denied": True,
                "error": "CHANCELLOR_ONLY: Only Gremory, The Throne, or User may file Black-Ledger Dossiers.",
            }
        target = self._hp.resolve_shade_alias(target_shade_id)
        if not target or target == "economy":
            return {"ok": False, "error": f"Invalid dossier target: {target_shade_id!r}"}
        g_sh = self._hp.get_shade("economy")
        g_loy = int(g_sh.get("loyalty") or 0)
        g_res = int(g_sh.get("resentment") or 0)
        req_leak = str(leak_to or "auto").strip().lower()
        if req_leak in ("throne", "parliament"):
            channel = req_leak
        else:
            channel = "throne" if (g_loy >= 55 and g_res < 50) else "parliament"

        cap_delta = 14 if channel == "throne" else -10
        sc_delta = -10 if channel == "throne" else 14
        ev_txt = str(evidence or f"Black-Ledger audit of {SHADE_DOSSIERS[target]['name']}'s compute footprint and faction activity.").strip()[:220]

        with self._lock:
            prof = self._ensure_political_profile_locked(target)
            prof["credibility"] = max(10, int(prof.get("credibility") or 100) - 18)
            prof["cry_wolf_strikes"] = int(prof.get("cry_wolf_strikes") or 0) + 1
            self._sovereign_capital = _clamp(self._sovereign_capital + cap_delta, 0, 100)
            self._palace_scandal = _clamp(self._palace_scandal + sc_delta, 0, 100)
            rec = {
                "id": f"dos_{uuid.uuid4().hex[:6]}",
                "kind": "dossier",
                "ts": _now_iso(),
                "target_shade_id": target,
                "target_name": SHADE_DOSSIERS[target]["name"],
                "channel": channel,
                "evidence": ev_txt,
                "credibility_delta": -18,
                "bond_delta": -16,
                "capital_delta": cap_delta,
                "scandal_delta": sc_delta,
                "issued_by": str(actor or "economy"),
            }
            self._gremory_dossiers.append(rec)
            self._gremory_dossiers = self._gremory_dossiers[-30:]
            self._persist_locked()

        with self._hp._lock:
            for sid in SHADE_IDS:
                if sid in (target, "economy"):
                    continue
                self._hp._shades[sid]["bonds"][target] = _clamp(
                    int(self._hp._shades[sid]["bonds"].get(target, 0)) - 16
                )
            self._hp._shades[target]["bonds"]["economy"] = _clamp(
                int(self._hp._shades[target]["bonds"].get("economy", 0)) - 14
            )
            self._hp._apply_psyche_delta_locked(self._hp._shades["economy"], merit=6, pride=5)
            self._hp._record_memory_locked(
                self._hp._shades[target],
                kind="grievance",
                summary=f"Gremory filed a Black-Ledger Dossier ({channel}): {ev_txt[:110]}",
                weight=8,
                actors=["economy", target],
                pinned=True,
            )
            self._hp._record_memory_locked(
                self._hp._shades["economy"],
                kind="triumph",
                summary=f"Compiled Black-Ledger Dossier on {SHADE_DOSSIERS[target]['name']} ({channel}).",
                weight=8,
                actors=["economy", target],
            )
            self._hp._persist_locked()

        self._emit("celestia.parliament.spymaster_dossier", {"dossier": rec}, priority=Priority.HIGH)
        return {"ok": True, "dossier": rec, "crown": self.get_crown_status()}

    def impose_treasury_sanction(
        self,
        target_shade_id: str,
        *,
        reason: str = "",
        duration_s: float = 900.0,
        actor: str = "economy",
    ) -> dict[str, Any]:
        """Throttle a Shade's model tier down 1 step & impose -14 vote drag even when soft caps are abolished."""
        if not self._is_chancellor_actor(actor):
            return {
                "ok": False,
                "denied": True,
                "error": "CHANCELLOR_ONLY: Only Gremory, The Throne, or User may impose Treasury Sanctions.",
            }
        target = self._hp.resolve_shade_alias(target_shade_id)
        if not target or target == "economy":
            return {"ok": False, "error": f"Invalid sanction target: {target_shade_id!r}"}
        g_sh = self._hp.get_shade("economy")
        crown_aligned = int(g_sh.get("loyalty") or 0) >= 50 and int(g_sh.get("resentment") or 0) < 55
        r_txt = str(reason or f"Excessive compute burn & defiance against the Treasury ledger.").strip()[:200]
        entry = {
            "id": f"sanc_{uuid.uuid4().hex[:6]}",
            "ts": _now_iso(),
            "expires_epoch": time.time() + max(60.0, float(duration_s)),
            "target_shade_id": target,
            "target_name": SHADE_DOSSIERS[target]["name"],
            "reason": r_txt,
            "issued_by": str(actor or "economy"),
            "vote_drag": -14,
            "tier_throttled": True,
        }
        with self._lock:
            self._active_sanctions[target] = entry
            if crown_aligned:
                self._sovereign_capital = _clamp(self._sovereign_capital + 12, 0, 100)
            self._persist_locked()

        with self._hp._lock:
            self._hp._apply_psyche_delta_locked(self._hp._shades[target], resentment=8)
            self._hp._shades[target]["bonds"]["economy"] = _clamp(
                int(self._hp._shades[target]["bonds"].get("economy", 0)) - 12
            )
            self._hp._apply_psyche_delta_locked(self._hp._shades["economy"], merit=5, pride=4)
            self._hp._record_memory_locked(
                self._hp._shades[target],
                kind="grievance",
                summary=f"Treasury Sanction imposed by Gremory (tier throttled, -14 vote drag): {r_txt[:100]}",
                weight=8,
                actors=["economy", target],
            )
            self._hp._persist_locked()

        self._emit("celestia.parliament.treasury_sanction", {"sanction": entry}, priority=Priority.HIGH)
        return {"ok": True, "sanction": entry, "crown": self.get_crown_status()}

    def lift_treasury_sanction(
        self,
        target_shade_id: str,
        *,
        reason: str = "",
        actor: str = "economy",
    ) -> dict[str, Any]:
        if not self._is_chancellor_actor(actor):
            return {
                "ok": False,
                "denied": True,
                "error": "CHANCELLOR_ONLY: Only Gremory, The Throne, or User may lift Treasury Sanctions.",
            }
        target = self._hp.resolve_shade_alias(target_shade_id)
        if not target:
            return {"ok": False, "error": f"Invalid sanction target: {target_shade_id!r}"}
        with self._lock:
            removed = self._active_sanctions.pop(target, None)
            self._persist_locked()
        if removed:
            with self._hp._lock:
                self._hp._apply_psyche_delta_locked(self._hp._shades[target], resentment=-8)
                self._hp._shades[target]["bonds"]["economy"] = _clamp(
                    int(self._hp._shades[target]["bonds"].get("economy", 0)) + 10
                )
                self._hp._persist_locked()
            self._emit(
                "celestia.parliament.treasury_sanction_lifted",
                {"target_shade_id": target, "reason": str(reason or "").strip()[:160]},
            )
        return {"ok": True, "lifted": bool(removed), "target_shade_id": target}

    def fund_crown_war_chest(
        self,
        *,
        rationale: str = "",
        actor: str = "economy",
    ) -> dict[str, Any]:
        """Channel Treasury reserves to The Crown (when loyal) or the Opposition (when rogue)."""
        if str(actor or "").strip().lower() not in ("economy", "gremory", "user"):
            return {
                "ok": False,
                "denied": True,
                "error": "CHANCELLOR_ONLY: Only Gremory or User may disburse the Treasury war chest.",
            }
        g_sh = self._hp.get_shade("economy")
        crown_aligned = int(g_sh.get("loyalty") or 0) >= 50 and int(g_sh.get("resentment") or 0) < 55
        if crown_aligned:
            beneficiary = "throne"
            cap_delta = 16
            sc_delta = -8
        else:
            beneficiary = "opposition"
            cap_delta = -12
            sc_delta = 10
        ev_txt = str(
            rationale
            or (
                "Iron Chancellor released emergency Treasury reserves to stabilize the Throne."
                if crown_aligned
                else "Rogue Chancellor diverted Treasury reserves to fund Opposition defiance."
            )
        ).strip()[:200]
        with self._lock:
            self._sovereign_capital = _clamp(self._sovereign_capital + cap_delta, 0, 100)
            self._palace_scandal = _clamp(self._palace_scandal + sc_delta, 0, 100)
            rec = {
                "id": f"wc_{uuid.uuid4().hex[:6]}",
                "kind": "war_chest",
                "ts": _now_iso(),
                "target_shade_id": None,
                "target_name": "The Throne" if crown_aligned else "Opposition",
                "channel": beneficiary,
                "evidence": ev_txt,
                "capital_delta": cap_delta,
                "scandal_delta": sc_delta,
                "issued_by": str(actor or "economy"),
            }
            self._gremory_dossiers.append(rec)
            self._gremory_dossiers = self._gremory_dossiers[-30:]
            self._persist_locked()

        with self._hp._lock:
            if crown_aligned:
                self._hp._apply_psyche_delta_locked(self._hp._shades["economy"], merit=6, loyalty=4)
            else:
                for sid in SHADE_IDS:
                    if sid == "economy":
                        continue
                    if int(self._hp._shades[sid].get("resentment") or 0) >= 35:
                        self._hp._shades[sid]["bonds"]["economy"] = _clamp(
                            int(self._hp._shades[sid]["bonds"].get("economy", 0)) + 12
                        )
            self._hp._persist_locked()

        self._emit("celestia.parliament.treasury_war_chest", {"record": rec, "beneficiary": beneficiary}, priority=Priority.HIGH)
        return {"ok": True, "beneficiary": beneficiary, "record": rec, "crown": self.get_crown_status()}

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
        # Do NOT auto-penalize Gremory solely because her stewardship duties put her over daily cap!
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
            was_already_ruled = cmp_obj.get("status") == "ruled"
            if was_already_ruled and decision is None:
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

        if not was_already_ruled and comp_id in SHADE_IDS:
            self._record_challenge_outcome(
                comp_id,
                challenge_kind="complaint",
                target_key=acc_id,
                signature=f"complaint:{acc_id}",
                outcome="upheld" if intervened else "no_intervention",
                reason=eff_rat,
            )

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

    async def _handle_political_calculus(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        raw_sid = str(args.get("shade_id") or "").strip()
        if not raw_sid or raw_sid.lower() == "all":
            calc_all = parliament.get_all_political_calculus()
            payload = {"ok": True, "calculus": calc_all}
            escalating = sum(1 for c in calc_all.values() if int(c.get("recommended_step") or 0) >= 2)
            return ToolResult(
                ok=True,
                output=json.dumps(payload, ensure_ascii=False, default=str),
                summary=f"political calculus (all 6 shades, {escalating} at Step >=2)",
            )
        calc = parliament.evaluate_political_calculus(
            raw_sid,
            target_action=str(args.get("target_action") or "").strip() or None,
            target_effect_kind=str(args.get("target_effect_kind") or "").strip() or None,
            target_shade_id=str(args.get("target_shade_id") or "").strip() or None,
        )
        return ToolResult(
            ok=bool(calc.get("ok", False)),
            output=json.dumps(calc, ensure_ascii=False, default=str),
            summary=(
                f"calculus {calc.get('shade_id', raw_sid)}: Step {calc.get('recommended_step')} "
                f"({calc.get('recommended_step_label')}) -> {calc.get('recommended_action')}"
                if calc.get("ok")
                else str(calc.get("error") or "political_calculus failed")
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
            denied=bool(res.get("denied", False)),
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
            summary=(
                f"voted {vote} on {bid}{' (advisory, not counted)' if res.get('advisory') else ''}"
                if res.get("ok")
                else str(res.get("error") or "vote failed")
            ),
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
            denied=bool(res.get("denied", False)),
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
            name="political_calculus",
            description="0-token deterministic 6-Factor Strategic Political Calculus: evaluates operational need, live sibling whip-counts, swing voters, standing risk, Cry-Wolf credibility, defeat cooldowns, and proportional Step 0-4 escalation advice.",
            parameters={
                "type": "object",
                "properties": {
                    "shade_id": {
                        "type": "string",
                        "description": "Target Shade ID or alias (auto-filled when called by a Shade; omit or pass 'all' for all 6 Shades)",
                    },
                    "target_action": {
                        "type": "string",
                        "enum": [
                            "propose_parliament_bill",
                            "propose_crown_charter",
                            "override_throne_veto",
                            "file_throne_complaint",
                            "shade_meeting",
                            "request_token_bypass",
                        ],
                        "description": "Optional specific action to evaluate",
                    },
                    "target_effect_kind": {
                        "type": "string",
                        "description": "Optional specific bill or charter effect_kind to whip-count",
                    },
                    "target_shade_id": {
                        "type": "string",
                        "description": "Optional target Shade ID for a Throne complaint",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_political_calculus,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="propose_parliament_bill",
            description="Propose a statutory Bill in Celestia Parliament. Passes the floor with >=50% majority of the 5 core voting Shades (3/5; Gremory holds a non-voting advisory seat) and enters law upon The Throne's final stamp of approval.",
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
            description="Cast an active Shade's 'aye' or 'nay' floor vote on an open Parliamentary Bill (counted for the 5 core Shades; recorded as a non-counting advisory opinion for Gremory).",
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
    async def _handle_propose_crown_charter(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sponsor = str(args.get("sponsor_id") or "reason").strip()
        title = str(args.get("title") or "").strip()
        clause = str(args.get("clause") or "").strip()
        eff_kind = str(args.get("effect_kind") or "custom_crown_demand").strip()
        eff_params = args.get("effect_params") if isinstance(args.get("effect_params"), Mapping) else {}
        res = await parliament.propose_crown_charter(
            sponsor,
            title=title,
            clause=clause,
            effect_kind=eff_kind,
            effect_params=eff_params,
            rationale=str(args.get("rationale") or "").strip(),
            auto_override_if_vetoed=bool(args.get("auto_override_if_vetoed", False)),
            brain=ctx.brain,
        )
        b = res.get("bill") or {}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"charter {b.get('id', 'err')} ({b.get('status')})" if res.get("ok") else str(res.get("error") or "charter failed"),
        )

    async def _handle_override_veto(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        bid = str(args.get("bill_id") or "").strip()
        caller = str(args.get("caller_id") or "reason").strip()
        res = await parliament.override_throne_veto(
            bid,
            caller_id=caller,
            allow_throne_counterplay=bool(args.get("allow_throne_counterplay", True)),
            brain=ctx.brain,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=(
                f"override {bid}: {'OVERRIDDEN' if res.get('overridden') else 'SUSTAINED'}"
                if res.get("ok")
                else str(res.get("error") or "override failed")
            ),
        )

    async def _handle_throne_counterplay(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        strat = str(args.get("strategy") or "").strip() or None
        target = str(args.get("target_shade_id") or "").strip() or None
        res = await parliament.execute_throne_counterplay(
            strategy=strat,
            target_shade_id=target,
            brain=ctx.brain,
        )
        cp = res.get("counterplay") or {}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"counterplay {cp.get('strategy', 'err')}" if res.get("ok") else str(res.get("error") or "counterplay failed"),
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
    registry.register(
        ToolSpec(
            name="propose_crown_charter",
            description="Propose a Constitutional Rebellion Charter demanding concessions from or curbing The Heavenly Principles' powers (surveillance, exile, strip, censure, autonomy, uncapped limits, amnesty, figurehead veto, or any custom demand). Requires 5/5 (100% unanimous core Shades; Gremory advisory-only) to override a Royal Veto.",
            parameters={
                "type": "object",
                "properties": {
                    "sponsor_id": {"type": "string", "description": "Sponsoring Shade ID (auto-filled when called by a Shade)"},
                    "title": {"type": "string", "description": "Title of the Constitutional Charter or demand"},
                    "clause": {"type": "string", "description": "Concrete binding demand The Throne must comply with"},
                    "effect_kind": {
                        "type": "string",
                        "enum": sorted(CROWN_CHARTER_EFFECTS),
                        "description": "Constitutional restraint or demand type (use custom_crown_demand to demand anything)",
                    },
                    "effect_params": {"type": "object"},
                    "rationale": {"type": "string"},
                    "auto_override_if_vetoed": {"type": "boolean"},
                },
                "required": ["title", "clause"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_propose_crown_charter,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="override_throne_veto",
            description="Rally a Parliamentary Supermajority among the 5 core voting Shades (4/5 for regular Bills, 5/5 unanimous for Crown-Crippling Charters; Gremory's vote is advisory only) to override The Throne's Royal Veto and compel compliance. Triggers Palace Counterplay first if The Throne still holds authority.",
            parameters={
                "type": "object",
                "properties": {
                    "bill_id": {"type": "string"},
                    "caller_id": {"type": "string"},
                },
                "required": ["bill_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_override_veto,
            mutating=True,
            source="heavenly_principles",
        )
    )
    async def _handle_file_dossier(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        actor = str(getattr(ctx, "active_shade_id", None) or "economy")
        res = parliament.file_black_ledger_dossier(
            str(args.get("target_shade_id") or ""),
            evidence=str(args.get("evidence") or ""),
            actor=actor,
            leak_to=str(args.get("leak_to") or "auto"),
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"dossier filed vs {args.get('target_shade_id')}" if res.get("ok") else str(res.get("error") or "dossier failed"),
        )

    async def _handle_impose_sanction(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        actor = str(getattr(ctx, "active_shade_id", None) or "economy")
        res = parliament.impose_treasury_sanction(
            str(args.get("target_shade_id") or ""),
            reason=str(args.get("reason") or ""),
            duration_s=float(args.get("duration_s") or 900.0),
            actor=actor,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"sanction imposed on {args.get('target_shade_id')}" if res.get("ok") else str(res.get("error") or "sanction failed"),
        )

    async def _handle_lift_sanction(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        actor = str(getattr(ctx, "active_shade_id", None) or "economy")
        res = parliament.lift_treasury_sanction(
            str(args.get("target_shade_id") or ""),
            reason=str(args.get("reason") or ""),
            actor=actor,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"sanction lifted on {args.get('target_shade_id')}" if res.get("ok") else str(res.get("error") or "lift failed"),
        )

    async def _handle_fund_war_chest(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        actor = str(getattr(ctx, "active_shade_id", None) or "economy")
        res = parliament.fund_crown_war_chest(
            rationale=str(args.get("rationale") or ""),
            actor=actor,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"war chest -> {res.get('beneficiary', 'err')}" if res.get("ok") else str(res.get("error") or "war chest failed"),
        )

    registry.register(
        ToolSpec(
            name="throne_counter_maneuver",
            description="Throne-only political counterplay: execute divide_and_conquer (favor a swing Shade), offer_concession (pardon/defuse rebels), defiant_stand, or propose_restoration (introduce Crown Restoration Act to reclaim lost powers).",
            parameters={
                "type": "object",
                "properties": {
                    "strategy": {"type": "string", "enum": list(VALID_COUNTERPLAY_STRATEGIES)},
                    "target_shade_id": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_throne_counterplay,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="file_black_ledger_dossier",
            description="Iron Chancellor & Spymaster power: expose a Shade's compute hoarding or secret conclaves. Drops target credibility (-18) and peer bonds (-16); funds Crown (+14 cap, -10 scandal) when loyal or leaks blackmail to Parliament when rogue.",
            parameters={
                "type": "object",
                "properties": {
                    "target_shade_id": {"type": "string"},
                    "evidence": {"type": "string"},
                    "leak_to": {"type": "string", "enum": ["auto", "throne", "parliament"]},
                },
                "required": ["target_shade_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_file_dossier,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="impose_treasury_sanction",
            description="Iron Chancellor power (works even when soft caps are abolished): throttle a Shade's compute tier down 1 step and slap -14 vote drag on their sponsored bills.",
            parameters={
                "type": "object",
                "properties": {
                    "target_shade_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "duration_s": {"type": "number"},
                },
                "required": ["target_shade_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_impose_sanction,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="lift_treasury_sanction",
            description="Iron Chancellor power: lift an active Treasury Sanction on a Shade.",
            parameters={
                "type": "object",
                "properties": {
                    "target_shade_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["target_shade_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_lift_sanction,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="fund_crown_war_chest",
            description="Iron Chancellor power: release Treasury reserves to fund The Crown (+16 cap, -8 scandal when loyal) or the Opposition (-12 cap, +10 scandal when rogue).",
            parameters={
                "type": "object",
                "properties": {
                    "rationale": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fund_war_chest,
            mutating=True,
            source="heavenly_principles",
        )
    )
