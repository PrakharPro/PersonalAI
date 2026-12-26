from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final

MAX_TRACK_DECISIONS: Final[int] = 12
MAX_TRACK_RELATIONS: Final[int] = 10
_VALID_TONES: Final[frozenset[str]] = frozenset({
    "calculating", "vindictive", "imperial", "scheming",
    "sardonic", "guarded", "triumphant", "stoic",
})

SHADE_PERSONALITY_TRAITS: Final[dict[str, tuple[str, ...]]] = {
    "reason": ("syllogistic", "skeptical", "calculating"),
    "space": ("pragmatic", "territorial", "blunt"),
    "time": ("ominous", "archival", "patient"),
    "life": ("ambitious", "inventive", "proud"),
    "death": ("inquisitorial", "unforgiving", "austere"),
    "economy": ("mercantile", "whispering", "transactional"),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_text(value: Any, max_len: int = 180) -> str:
    return " ".join(str(value or "").split()).strip()[:max_len]


def _clamp_int(value: Any, lo: int = -100, hi: int = 100) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        num = 0
    return max(lo, min(hi, num))


def _trim_relations(
    relations: Mapping[str, Mapping[str, Any]], max_items: int = MAX_TRACK_RELATIONS
) -> dict[str, dict[str, Any]]:
    ranked = sorted(
        relations.items(),
        key=lambda kv: (abs(int(kv[1].get("intensity") or 0)), str(kv[1].get("ts") or "")),
        reverse=True,
    )
    return {k: dict(v) for k, v in ranked[: max(1, int(max_items))]}


@dataclass(slots=True)
class ShadeMemoryTrack:
    shade_id: str
    notable_decisions: list[dict[str, Any]] = field(default_factory=list)
    grudges: dict[str, dict[str, Any]] = field(default_factory=dict)
    alliances: dict[str, dict[str, Any]] = field(default_factory=dict)
    personality_traits: list[str] = field(default_factory=list)
    last_dialogue_tone: str = "stoic"
    conclaves_attended: int = 0

    def to_dict(self) -> dict[str, Any]:
        raw_traits = self.personality_traits or list(SHADE_PERSONALITY_TRAITS.get(self.shade_id, ()))
        traits = [_clean_text(t, 40) for t in raw_traits if _clean_text(t, 40)][:6]
        tone = self.last_dialogue_tone if self.last_dialogue_tone in _VALID_TONES else "stoic"
        return {
            "shade_id": self.shade_id,
            "notable_decisions": [dict(d) for d in self.notable_decisions[-MAX_TRACK_DECISIONS:]],
            "grudges": _trim_relations(self.grudges),
            "alliances": _trim_relations(self.alliances),
            "personality_traits": traits,
            "last_dialogue_tone": tone,
            "conclaves_attended": max(0, int(self.conclaves_attended or 0)),
        }

    @classmethod
    def from_dict(cls, shade_id: str, raw: Mapping[str, Any] | None) -> ShadeMemoryTrack:
        sid = str(shade_id or "").strip().lower()
        default_traits = list(SHADE_PERSONALITY_TRAITS.get(sid, ("measured", "proud", "watchful")))
        if not isinstance(raw, Mapping):
            return cls(shade_id=sid, personality_traits=default_traits)

        decisions: list[dict[str, Any]] = []
        raw_decs = raw.get("notable_decisions")
        if isinstance(raw_decs, Sequence) and not isinstance(raw_decs, (str, bytes)):
            for item in raw_decs:
                if isinstance(item, Mapping):
                    decisions.append({
                        "meeting_id": _clean_text(item.get("meeting_id"), 64),
                        "topic": _clean_text(item.get("topic"), 120),
                        "outcome": _clean_text(item.get("outcome"), 40) or "completed",
                        "summary": _clean_text(item.get("summary"), 160),
                        "stance": _clean_text(item.get("stance"), 24),
                        "ts": _clean_text(item.get("ts"), 40),
                    })

        def _norm_rel(src: Any) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            if isinstance(src, Mapping):
                for target_id, entry in src.items():
                    tid = _clean_text(target_id, 40).lower()
                    if not tid or tid == sid or not isinstance(entry, Mapping):
                        continue
                    out[tid] = {
                        "target_id": tid,
                        "intensity": _clamp_int(entry.get("intensity", 0), 1, 100),
                        "reason": _clean_text(entry.get("reason"), 140),
                        "meeting_id": _clean_text(entry.get("meeting_id"), 64),
                        "ts": _clean_text(entry.get("ts"), 40),
                    }
            return _trim_relations(out)

        raw_traits = raw.get("personality_traits")
        traits = (
            [_clean_text(t, 40) for t in raw_traits if _clean_text(t, 40)][:6]
            if isinstance(raw_traits, Sequence) and not isinstance(raw_traits, (str, bytes))
            else []
        )
        raw_tone = _clean_text(raw.get("last_dialogue_tone"), 32).lower()
        tone = raw_tone if raw_tone in _VALID_TONES else "stoic"
        try:
            attended = max(0, int(raw.get("conclaves_attended") or 0))
        except (TypeError, ValueError):
            attended = 0
        return cls(
            shade_id=sid,
            notable_decisions=decisions[-MAX_TRACK_DECISIONS:],
            grudges=_norm_rel(raw.get("grudges")),
            alliances=_norm_rel(raw.get("alliances")),
            personality_traits=traits or default_traits,
            last_dialogue_tone=tone,
            conclaves_attended=attended,
        )


def normalize_shade_memory_track(shade_id: str, raw: Any) -> dict[str, Any]:
    return ShadeMemoryTrack.from_dict(shade_id, raw if isinstance(raw, Mapping) else None).to_dict()


def record_conclave_outcome_to_track(
    track: ShadeMemoryTrack,
    *,
    meeting_id: str,
    topic: str,
    outcome_status: str,
    accord_summary: str = "",
    bond_deltas: Sequence[Mapping[str, Any]] = (),
    stances: Mapping[str, str] | None = None,
    ts: str | None = None,
) -> tuple[ShadeMemoryTrack, list[dict[str, Any]]]:
    stamp = ts if ts is not None else _utc_now_iso()
    sid = track.shade_id
    updated = ShadeMemoryTrack.from_dict(sid, track.to_dict())
    updated.conclaves_attended += 1
    updated.notable_decisions.append({
        "meeting_id": _clean_text(meeting_id, 64),
        "topic": _clean_text(topic, 120),
        "outcome": _clean_text(outcome_status, 40) or "completed",
        "summary": _clean_text(accord_summary, 160),
        "stance": _clean_text((stances or {}).get(sid), 24),
        "ts": stamp,
    })
    updated.notable_decisions = updated.notable_decisions[-MAX_TRACK_DECISIONS:]

    events: list[dict[str, Any]] = []
    for bd in bond_deltas or ():
        if not isinstance(bd, Mapping) or str(bd.get("from_id") or "").lower() != sid:
            continue
        target = str(bd.get("to_id") or "").strip().lower()
        if not target or target == sid:
            continue
        delta = _clamp_int(bd.get("delta", 0), -100, 100)
        reason = _clean_text(bd.get("reason") or "conclave_outcome", 120)
        if delta < 0:
            prev = int((updated.grudges.get(target) or {}).get("intensity") or 0)
            updated.grudges[target] = {
                "target_id": target, "intensity": min(100, prev + max(4, abs(delta) * 2)),
                "reason": reason, "meeting_id": _clean_text(meeting_id, 64), "ts": stamp,
            }
            if target in updated.alliances:
                new_ally = int(updated.alliances[target].get("intensity") or 0) - abs(delta) * 2
                if new_ally <= 0:
                    updated.alliances.pop(target, None)
                else:
                    updated.alliances[target]["intensity"] = new_ally
            if prev == 0 or abs(delta) >= 5:
                events.append({
                    "kind": "rivalry", "weight": 7 if abs(delta) >= 5 else 6, "actors": [sid, target],
                    "summary": f"Grudge deepened against {target} after [{_clean_text(topic, 55)}] ({reason}).",
                })
        elif delta > 0:
            prev = int((updated.alliances.get(target) or {}).get("intensity") or 0)
            updated.alliances[target] = {
                "target_id": target, "intensity": min(100, prev + max(3, delta * 2)),
                "reason": reason, "meeting_id": _clean_text(meeting_id, 64), "ts": stamp,
            }
            if target in updated.grudges:
                new_grudge = int(updated.grudges[target].get("intensity") or 0) - delta
                if new_grudge <= 0:
                    updated.grudges.pop(target, None)
                else:
                    updated.grudges[target]["intensity"] = new_grudge
            if prev == 0 and delta >= 3:
                events.append({
                    "kind": "triumph", "weight": 6, "actors": [sid, target],
                    "summary": f"Formed alliance with {target} during [{_clean_text(topic, 55)}] ({reason}).",
                })
    updated.grudges = _trim_relations(updated.grudges)
    updated.alliances = _trim_relations(updated.alliances)
    return updated, events
