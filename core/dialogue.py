from __future__ import annotations

import json
import logging
import math
import random
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.bus import Priority
from core.personalities import get_personality_profile, normalize_personality
from ui.protocol import is_valid_pose

if TYPE_CHECKING:
    from core.state import CompanionState

logger = logging.getLogger(__name__)

GROUNDED_SAFE_CATEGORIES: frozenset[str] = frozenset(
    {
        "grounded_support",
        "rewind_frustration_grounded",
        "debug_spiral_help",
        "stuck_escape_support",
        "stuck_stall_check",
        "stuck_or_dodging_ask",
    }
)


def _coerce_float(value: Any, *, default: float, minimum: float) -> float:
    if value is None or isinstance(value, bool):
        return max(minimum, default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return max(minimum, default)
    return max(minimum, parsed) if math.isfinite(parsed) else max(minimum, default)


def _coerce_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value != 0
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes", "y", "on"):
            return True
        if norm in ("false", "0", "no", "n", "off"):
            return False
    return default


def _require_text_field(raw: Mapping[str, Any], field: str, *, strip_result: bool = False) -> str:
    if field not in raw:
        raise ValueError(f"Missing required dialogue field: {field}")
    val = raw[field]
    if val is None or isinstance(val, (bool, Mapping, list, tuple, set, bytes, bytearray)):
        raise ValueError(f"Invalid dialogue field {field!r}: {type(val).__name__}")
    text = str(val)
    stripped = text.strip()
    if not stripped:
        raise ValueError(f"Empty required dialogue field: {field}")
    return stripped if strip_result else text


def _normalize_rule_id(rule_id: Any) -> str:
    return "" if rule_id is None else str(rule_id).strip()


class _SafeFormatDict(dict[str, Any]):
    _FALLBACKS = {
        "goal": "your focus session",
        "app": "that window",
        "title": "that track",
        "edge": "here",
        "minutes": "a while",
        "play_count": "a few",
    }

    def __missing__(self, key: str) -> str:
        return self._FALLBACKS.get(key, "")


@dataclass(frozen=True, slots=True)
class DialogueLine:
    id: str
    category: str
    tier: str
    tags: tuple[str, ...]
    mood: str
    pose: str
    delay_seconds: float
    weight: float
    cooldown_s: float
    snark_safe: bool
    text: str

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DialogueLine:
        if not isinstance(raw, Mapping):
            raise TypeError("Dialogue line entry must be a mapping")
        line_id = _require_text_field(raw, "id", strip_result=True)
        category = _require_text_field(raw, "category", strip_result=True)
        text = _require_text_field(raw, "text", strip_result=False)

        raw_pose = raw.get("pose")
        raw_mood = raw.get("mood")
        pose_src = raw_pose if raw_pose is not None and str(raw_pose).strip() else (raw_mood or "chill")
        pose = str(pose_src).strip()
        if not is_valid_pose(pose):
            pose = "chill"

        mood = str(raw_mood).strip() if raw_mood is not None and str(raw_mood).strip() else pose
        if not is_valid_pose(mood):
            mood = pose

        tier = str(raw.get("tier") or "evergreen").strip().lower()
        if tier not in ("specific", "evergreen"):
            tier = "evergreen"

        raw_tags = raw.get("tags", ())
        tags = (
            tuple(str(t).strip().lower() for t in raw_tags if t is not None and str(t).strip())
            if isinstance(raw_tags, Iterable) and not isinstance(raw_tags, (str, bytes, Mapping))
            else ()
        )
        return cls(
            id=line_id,
            category=category,
            tier=tier,
            tags=tags,
            mood=mood,
            pose=pose,
            delay_seconds=_coerce_float(raw.get("delay_seconds", 0.0), default=0.0, minimum=0.0),
            weight=_coerce_float(raw.get("weight", 1.0), default=1.0, minimum=0.01),
            cooldown_s=_coerce_float(raw.get("cooldown_s", 300.0), default=300.0, minimum=0.0),
            snark_safe=_coerce_bool(raw.get("snark_safe", True), default=True),
            text=text,
        )


@dataclass(frozen=True, slots=True)
class SelectedDialogue:
    line: DialogueLine
    rendered_text: str
    pose: str
    mood: str
    delay_seconds: float


class UtilityScorer:
    """Side-effect-free priority & recency scorer for candidate reaction intents."""

    @staticmethod
    def score(
        intent: Any,
        state: CompanionState,
        dialogue: DialogueEngine,
        *,
        now: float | None = None,
    ) -> float:
        clock = getattr(dialogue, "_clock", time.monotonic)
        current = clock() if now is None else float(now)
        priority_val = int(getattr(intent, "priority", Priority.NORMAL))
        base = max(0.0, 120.0 - float(priority_val))

        category = str(getattr(intent, "category", ""))
        tags = {str(t).strip().lower() for t in getattr(intent, "tags", ()) if str(t).strip()}
        if getattr(state, "active_contract", None) is not None:
            tags.add("has_contract")
        if getattr(intent, "user_triggered", False):
            base += 60.0

        snark_locked = bool(getattr(state, "snark_locked", False) or getattr(state, "frustration_active", False))
        effective_category = (
            category if category in GROUNDED_SAFE_CATEGORIES else "grounded_support"
        ) if snark_locked else category

        if not getattr(intent, "visual_only", False) and effective_category:
            if dialogue.has_unseen_specific(effective_category, tags, snark_locked=snark_locked):
                base += 20.0
            elif dialogue.has_unseen_any(effective_category, snark_locked=snark_locked):
                base += 8.0

        rule_id = _normalize_rule_id(getattr(intent, "rule_id", ""))
        if rule_id:
            last_emitted = dialogue.last_rule_scored_ts(rule_id)
            if last_emitted is not None:
                elapsed = max(0.0, current - last_emitted)
                if elapsed < 60.0:
                    base -= 12.0 * (1.0 - elapsed / 60.0)
        return round(base, 3)


class DialogueEngine:
    """Anti-repeat local dialogue selector supporting core, preset, and custom personalities."""

    def __init__(
        self,
        lines: Iterable[DialogueLine],
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._clock = clock
        self._rng = rng or random.Random()
        self._lines: list[DialogueLine] = list(lines)
        self._by_category: dict[str, list[DialogueLine]] = defaultdict(list)
        for line in self._lines:
            self._by_category[line.category].append(line)

        self._used_ids: set[str] = set()
        self._last_used_ts: dict[str, float] = {}
        self._last_id_by_category: dict[str, str] = {}
        self._rule_last_emitted_ts: dict[str, float] = {}

    @classmethod
    def from_file(
        cls,
        path: Path | str,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> DialogueEngine:
        file_path = Path(path)
        if not file_path.exists():
            return cls((), clock=clock, rng=rng)
        try:
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Failed to read dialogue pool %s: %s", file_path, exc)
            return cls((), clock=clock, rng=rng)

        lines: list[DialogueLine] = []
        try:
            data = json.loads(content)
            raw_lines: Iterable[Any] = (
                data.get("lines", ())
                if isinstance(data, Mapping)
                else (data if isinstance(data, list) else ())
            )
            if raw_lines is None or isinstance(raw_lines, (str, bytes, Mapping)) or not isinstance(raw_lines, Iterable):
                raw_lines = ()
        except json.JSONDecodeError:
            raw_lines = []
            for raw_line in content.splitlines():
                stripped = raw_line.strip()
                if stripped:
                    try:
                        raw_lines.append(json.loads(stripped))
                    except json.JSONDecodeError:
                        continue

        for item in raw_lines:
            if isinstance(item, Mapping):
                try:
                    lines.append(DialogueLine.from_dict(item))
                except (KeyError, TypeError, ValueError):
                    continue
        return cls(lines, clock=clock, rng=rng)

    @property
    def lines(self) -> tuple[DialogueLine, ...]:
        return tuple(self._lines)

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_category.keys()))

    def last_rule_scored_ts(self, rule_id: str) -> float | None:
        clean = _normalize_rule_id(rule_id)
        return self._rule_last_emitted_ts.get(clean) if clean else None

    def mark_rule_emitted(self, rule_id: str, now: float | None = None) -> None:
        clean = _normalize_rule_id(rule_id)
        if clean:
            self._rule_last_emitted_ts[clean] = self._clock() if now is None else float(now)

    def score_intent(
        self,
        intent: Any,
        state: CompanionState,
        now: float | None = None,
    ) -> float:
        """Score an intent without mutating rule emission timestamps."""
        current = self._clock() if now is None else float(now)
        return UtilityScorer.score(intent, state, self, now=current)

    def _eligible_lines(self, category: str, *, snark_locked: bool) -> list[DialogueLine]:
        pool = self._by_category.get(category, [])
        return [line for line in pool if line.snark_safe] if snark_locked else list(pool)

    @staticmethod
    def _matches_tags(line: DialogueLine, active_tags: set[str]) -> bool:
        return bool(line.tags) and set(line.tags).issubset(active_tags)

    def has_unseen_specific(
        self,
        category: str,
        tags: Iterable[str],
        *,
        snark_locked: bool = False,
    ) -> bool:
        active_tags = {str(t).strip().lower() for t in tags if str(t).strip()}
        if not active_tags:
            return False
        return any(
            line.tier == "specific" and line.id not in self._used_ids and self._matches_tags(line, active_tags)
            for line in self._eligible_lines(category, snark_locked=snark_locked)
        )

    def has_unseen_any(self, category: str, *, snark_locked: bool = False) -> bool:
        return any(
            line.id not in self._used_ids
            for line in self._eligible_lines(category, snark_locked=snark_locked)
        )

    def _weighted_pick(self, candidates: list[DialogueLine]) -> DialogueLine:
        if len(candidates) == 1:
            return candidates[0]
        return self._rng.choices(candidates, weights=[line.weight for line in candidates], k=1)[0]

    def _avoid_back_to_back(self, category: str, candidates: list[DialogueLine]) -> list[DialogueLine]:
        last_id = self._last_id_by_category.get(category)
        if not last_id or len(candidates) <= 1:
            return candidates
        filtered = [line for line in candidates if line.id != last_id]
        return filtered if filtered else candidates

    def _render_selected(self, chosen: DialogueLine, category_key: str, current: float, context: Mapping[str, Any] | None) -> SelectedDialogue:
        self._used_ids.add(chosen.id)
        self._last_used_ts[chosen.id] = current
        self._last_id_by_category[category_key] = chosen.id
        fmt_ctx = _SafeFormatDict({k: v for k, v in (context or {}).items() if v is not None and v != ""})
        try:
            rendered = chosen.text.format_map(fmt_ctx)
        except Exception:
            rendered = chosen.text
        return SelectedDialogue(
            line=chosen,
            rendered_text=rendered,
            pose=chosen.pose,
            mood=chosen.mood,
            delay_seconds=chosen.delay_seconds,
        )

    def select_line(
        self,
        category: str,
        *,
        tags: Iterable[str] = (),
        snark_locked: bool = False,
        context: Mapping[str, Any] | None = None,
        now: float | None = None,
        personality: str = "normal",
        custom_personalities: Mapping[str, Any] | None = None,
    ) -> SelectedDialogue | None:
        current = self._clock() if now is None else float(now)
        p_norm = normalize_personality(personality, custom_personalities=custom_personalities)
        if not snark_locked and p_norm != "normal":
            profile = get_personality_profile(p_norm, custom_personalities=custom_personalities)
            p_lines = profile.fallback_quips.get(category)
            if p_lines:
                pose = profile.default_pose if is_valid_pose(profile.default_pose) else "chill"
                candidates = [
                    DialogueLine(
                        id=f"persona:{p_norm}:{category}:{idx}",
                        category=category,
                        tier="evergreen",
                        tags=(),
                        mood=pose,
                        pose=pose,
                        delay_seconds=0.15,
                        weight=1.0,
                        cooldown_s=0.0,
                        snark_safe=True,
                        text=raw_text,
                    )
                    for idx, raw_text in enumerate(p_lines)
                    if isinstance(raw_text, str) and raw_text.strip()
                ]
                if candidates:
                    cat_key = f"persona:{p_norm}:{category}"
                    unseen = [line for line in candidates if line.id not in self._used_ids]
                    if unseen:
                        chosen_p = self._weighted_pick(self._avoid_back_to_back(cat_key, unseen))
                    else:
                        fb = sorted(
                            self._avoid_back_to_back(cat_key, candidates),
                            key=lambda line: self._last_used_ts.get(line.id, -1e9),
                        )
                        chosen_p = fb[0]
                    return self._render_selected(chosen_p, cat_key, current, context)

        effective_category = (
            category if category in GROUNDED_SAFE_CATEGORIES else "grounded_support"
        ) if snark_locked else category
        pool = self._eligible_lines(effective_category, snark_locked=snark_locked)
        if not pool and snark_locked:
            pool = self._eligible_lines("grounded_support", snark_locked=True)
        if not pool:
            return None

        active_tags = {str(t).strip().lower() for t in tags if str(t).strip()}
        specific_lines = [line for line in pool if line.tier == "specific" and self._matches_tags(line, active_tags)]
        top_specific = (
            [line for line in specific_lines if len(line.tags) == max(len(x.tags) for x in specific_lines)]
            if specific_lines
            else []
        )
        evergreen_lines = [line for line in pool if line.tier == "evergreen"] or [
            line for line in pool if line not in specific_lines
        ]

        chosen: DialogueLine | None = None
        for tier_pool, check_cooldown in (
            ([l for l in top_specific if l.id not in self._used_ids], False),
            ([l for l in evergreen_lines if l.id not in self._used_ids], False),
            (specific_lines, True),
            (evergreen_lines, True),
        ):
            ready = (
                [l for l in tier_pool if (current - self._last_used_ts.get(l.id, -1e9)) >= l.cooldown_s]
                if check_cooldown
                else tier_pool
            )
            if ready:
                chosen = self._weighted_pick(self._avoid_back_to_back(effective_category, ready))
                break

        if chosen is None:
            fb_pool = sorted(
                self._avoid_back_to_back(effective_category, pool),
                key=lambda line: self._last_used_ts.get(line.id, -1e9),
            )
            chosen = fb_pool[0]

        return self._render_selected(chosen, effective_category, current, context)
