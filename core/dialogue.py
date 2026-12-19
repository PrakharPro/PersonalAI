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

_TRUE_STRINGS: frozenset[str] = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS: frozenset[str] = frozenset({"false", "0", "no", "n", "off"})


def _coerce_float(value: Any, *, default: float, minimum: float) -> float:
    """Safely coerce a numeric field to a finite float clamped at minimum."""
    if value is None or isinstance(value, bool):
        return max(minimum, default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return max(minimum, default)
    if not math.isfinite(parsed):
        return max(minimum, default)
    return max(minimum, parsed)


def _coerce_bool(value: Any, *, default: bool) -> bool:
    """Safely coerce a boolean field including string/numeric representations."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return default
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
        return default
    return default


def _require_text_field(
    raw: Mapping[str, Any],
    field: str,
    *,
    strip_result: bool = False,
) -> str:
    """Extract a required non-empty scalar text field from a dialogue entry."""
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
    """Return a trimmed rule identifier or empty string when absent/None."""
    if rule_id is None:
        return ""
    return str(rule_id).strip()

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


class _SafeFormatDict(dict[str, Any]):
    """Forgiving format mapping so missing template placeholders degrade cleanly."""

    def __missing__(self, key: str) -> str:
        if key == "goal":
            return "your focus session"
        if key == "app":
            return "that window"
        if key == "title":
            return "that track"
        if key == "edge":
            return "here"
        if key == "minutes":
            return "a while"
        if key == "play_count":
            return "a few"
        return ""


@dataclass(frozen=True, slots=True)
class DialogueLine:
    """Single authored line inside the Hades-style dialogue pool."""

    id: str
    category: str
    tier: str  # "specific" | "evergreen"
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
        pose_src = (
            raw_pose
            if raw_pose is not None and str(raw_pose).strip()
            else (raw_mood if raw_mood is not None and str(raw_mood).strip() else "chill")
        )
        pose = str(pose_src).strip()
        if not is_valid_pose(pose):
            pose = "chill"

        mood_src = raw_mood if raw_mood is not None and str(raw_mood).strip() else pose
        mood = str(mood_src).strip()
        if not is_valid_pose(mood):
            mood = pose

        raw_tier = raw.get("tier")
        tier = str(raw_tier).strip().lower() if raw_tier is not None else "evergreen"
        if tier not in ("specific", "evergreen"):
            tier = "evergreen"

        raw_tags = raw.get("tags", ())
        if isinstance(raw_tags, Iterable) and not isinstance(raw_tags, (str, bytes, Mapping)):
            tags = tuple(
                str(t).strip().lower()
                for t in raw_tags
                if t is not None and str(t).strip()
            )
        else:
            tags = ()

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
    """Resolved dialogue selection ready for emission."""

    line: DialogueLine
    rendered_text: str
    pose: str
    mood: str
    delay_seconds: float


class UtilityScorer:
    """Lightweight deterministic Utility AI scorer for candidate reaction intents."""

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
        # Lower Priority IntEnum means higher urgency.
        base = max(0.0, 120.0 - float(priority_val))

        category = str(getattr(intent, "category", ""))
        tags = {str(t).strip().lower() for t in getattr(intent, "tags", ()) if str(t).strip()}
        if state.active_contract is not None:
            tags.add("has_contract")

        if getattr(intent, "user_triggered", False):
            base += 60.0
        if getattr(intent, "is_distraction_nudge", False):
            strike = max(int(getattr(intent, "strike", 1)), state.ignored_strikes + 1)
            base += 15.0 * strike
        if state.active_contract is not None and category.startswith("distraction_"):
            base += 10.0

        effective_category = (
            category if category in GROUNDED_SAFE_CATEGORIES else "grounded_support"
        ) if (state.snark_locked or state.frustration_active) else category
        if not getattr(intent, "visual_only", False) and effective_category:
            if dialogue.has_unseen_specific(
                effective_category,
                tags,
                snark_locked=(state.snark_locked or state.frustration_active),
            ):
                base += 20.0
            elif dialogue.has_unseen_any(
                effective_category,
                snark_locked=(state.snark_locked or state.frustration_active),
            ):
                base += 8.0

        rule_id = _normalize_rule_id(getattr(intent, "rule_id", ""))
        if rule_id:
            last_scored = dialogue.last_rule_scored_ts(rule_id)
            if last_scored is not None:
                elapsed = max(0.0, current - last_scored)
                if elapsed < 60.0:
                    base -= 12.0 * (1.0 - elapsed / 60.0)
        return round(base, 3)


class DialogueEngine:
    """Hades-style anti-repeat dialogue selector with Utility AI scoring."""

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
        self._rule_last_scored_ts: dict[str, float] = {}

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
        except json.JSONDecodeError as exc:
            logger.warning(
                "Malformed JSON in dialogue pool %s (%s); attempting line-by-line fallback",
                file_path,
                exc,
            )
            for lineno, raw_line in enumerate(content.splitlines(), start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError as line_exc:
                    logger.warning(
                        "Skipping malformed JSON line %d in %s: %s",
                        lineno,
                        file_path,
                        line_exc,
                    )
                    continue
                if not isinstance(item, Mapping):
                    logger.warning(
                        "Skipping non-object JSON line %d in %s",
                        lineno,
                        file_path,
                    )
                    continue
                try:
                    lines.append(DialogueLine.from_dict(item))
                except (KeyError, TypeError, ValueError) as item_exc:
                    logger.warning(
                        "Skipping invalid dialogue line %d in %s: %s",
                        lineno,
                        file_path,
                        item_exc,
                    )
            return cls(lines, clock=clock, rng=rng)

        raw_lines: Iterable[Any]
        if isinstance(data, Mapping):
            candidate = data.get("lines", [])
            if isinstance(candidate, Iterable) and not isinstance(candidate, (str, bytes, Mapping)):
                raw_lines = candidate
            else:
                logger.warning(
                    "Invalid 'lines' container in dialogue pool %s: %s",
                    file_path,
                    type(candidate).__name__,
                )
                raw_lines = ()
        elif isinstance(data, list):
            raw_lines = data
        else:
            logger.warning(
                "Unexpected root JSON type in dialogue pool %s: %s",
                file_path,
                type(data).__name__,
            )
            raw_lines = ()

        for idx, item in enumerate(raw_lines):
            if not isinstance(item, Mapping):
                logger.warning(
                    "Skipping non-mapping dialogue entry #%d in %s",
                    idx,
                    file_path,
                )
                continue
            try:
                lines.append(DialogueLine.from_dict(item))
            except (KeyError, TypeError, ValueError) as item_exc:
                logger.warning(
                    "Skipping invalid dialogue entry #%d in %s: %s",
                    idx,
                    file_path,
                    item_exc,
                )
        return cls(lines, clock=clock, rng=rng)

    @property
    def lines(self) -> tuple[DialogueLine, ...]:
        return tuple(self._lines)

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_category.keys()))

    def last_rule_scored_ts(self, rule_id: str) -> float | None:
        clean = _normalize_rule_id(rule_id)
        if not clean:
            return None
        return self._rule_last_scored_ts.get(clean)

    def mark_rule_emitted(self, rule_id: str, now: float | None = None) -> None:
        clean = _normalize_rule_id(rule_id)
        if clean:
            self._rule_last_scored_ts[clean] = self._clock() if now is None else float(now)

    def score_intent(
        self,
        intent: Any,
        state: CompanionState,
        now: float | None = None,
    ) -> float:
        current = self._clock() if now is None else float(now)
        score = UtilityScorer.score(intent, state, self, now=current)
        rule_id = _normalize_rule_id(getattr(intent, "rule_id", ""))
        if rule_id:
            self._rule_last_scored_ts[rule_id] = current
        return score

    def _eligible_lines(self, category: str, *, snark_locked: bool) -> list[DialogueLine]:
        pool = self._by_category.get(category, [])
        if snark_locked:
            return [line for line in pool if line.snark_safe]
        return list(pool)

    @staticmethod
    def _matches_tags(line: DialogueLine, active_tags: set[str]) -> bool:
        if not line.tags:
            return False
        return set(line.tags).issubset(active_tags)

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
        for line in self._eligible_lines(category, snark_locked=snark_locked):
            if (
                line.tier == "specific"
                and line.id not in self._used_ids
                and self._matches_tags(line, active_tags)
            ):
                return True
        return False

    def has_unseen_any(self, category: str, *, snark_locked: bool = False) -> bool:
        return any(
            line.id not in self._used_ids
            for line in self._eligible_lines(category, snark_locked=snark_locked)
        )

    def _weighted_pick(self, candidates: list[DialogueLine]) -> DialogueLine:
        if len(candidates) == 1:
            return candidates[0]
        weights = [line.weight for line in candidates]
        return self._rng.choices(candidates, weights=weights, k=1)[0]

    def _avoid_back_to_back(self, category: str, candidates: list[DialogueLine]) -> list[DialogueLine]:
        last_id = self._last_id_by_category.get(category)
        if not last_id or len(candidates) <= 1:
            return candidates
        filtered = [line for line in candidates if line.id != last_id]
        return filtered if filtered else candidates

    def select_line(
        self,
        category: str,
        *,
        tags: Iterable[str] = (),
        snark_locked: bool = False,
        context: Mapping[str, Any] | None = None,
        now: float | None = None,
        personality: str = "normal",
    ) -> SelectedDialogue | None:
        """Select a line using Hades-style tier exhaustion and per-line cooldowns."""
        current = self._clock() if now is None else float(now)
        p_norm = normalize_personality(personality)
        if not snark_locked and p_norm != "normal":
            profile = get_personality_profile(p_norm)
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
                        delay_seconds=0.25,
                        weight=1.0,
                        cooldown_s=0.0,
                        snark_safe=True,
                        text=raw_text,
                    )
                    for idx, raw_text in enumerate(p_lines)
                    if isinstance(raw_text, str) and raw_text.strip()
                ]
                if candidates:
                    persona_cat_key = f"persona:{p_norm}:{category}"
                    unseen = [line for line in candidates if line.id not in self._used_ids]
                    if unseen:
                        chosen_persona = self._weighted_pick(
                            self._avoid_back_to_back(persona_cat_key, unseen)
                        )
                    else:
                        fallback_candidates = list(
                            self._avoid_back_to_back(persona_cat_key, candidates)
                        )
                        fallback_candidates.sort(
                            key=lambda line: self._last_used_ts.get(line.id, -1e9)
                        )
                        chosen_persona = fallback_candidates[0]

                    self._used_ids.add(chosen_persona.id)
                    self._last_used_ts[chosen_persona.id] = current
                    self._last_id_by_category[persona_cat_key] = chosen_persona.id

                    fmt_ctx = _SafeFormatDict(
                        {k: v for k, v in (context or {}).items() if v is not None and v != ""}
                    )
                    try:
                        rendered = chosen_persona.text.format_map(fmt_ctx)
                    except Exception:
                        rendered = chosen_persona.text
                    return SelectedDialogue(
                        line=chosen_persona,
                        rendered_text=rendered,
                        pose=chosen_persona.pose,
                        mood=chosen_persona.mood,
                        delay_seconds=chosen_persona.delay_seconds,
                    )
        effective_category = (
            category if category in GROUNDED_SAFE_CATEGORIES else "grounded_support"
        ) if snark_locked else category
        pool = self._eligible_lines(effective_category, snark_locked=snark_locked)
        if not pool and snark_locked:
            pool = self._eligible_lines("grounded_support", snark_locked=True)
        if not pool:
            return None

        active_tags = {str(t).strip().lower() for t in tags if str(t).strip()}

        specific_lines = [
            line
            for line in pool
            if line.tier == "specific" and self._matches_tags(line, active_tags)
        ]
        # Prefer lines matching the most tags if multiple specific tiers match.
        if specific_lines:
            max_tag_len = max(len(line.tags) for line in specific_lines)
            top_specific = [line for line in specific_lines if len(line.tags) == max_tag_len]
        else:
            top_specific = []

        evergreen_lines = [line for line in pool if line.tier == "evergreen"]
        if not evergreen_lines:
            evergreen_lines = [line for line in pool if line not in specific_lines]

        chosen: DialogueLine | None = None

        # 1. Unseen specific (highest priority)
        unseen_specific = [line for line in top_specific if line.id not in self._used_ids]
        if unseen_specific:
            chosen = self._weighted_pick(self._avoid_back_to_back(effective_category, unseen_specific))

        # 2. Unseen evergreen
        if chosen is None:
            unseen_evergreen = [line for line in evergreen_lines if line.id not in self._used_ids]
            if unseen_evergreen:
                chosen = self._weighted_pick(self._avoid_back_to_back(effective_category, unseen_evergreen))

        # 3. Off-cooldown specific
        if chosen is None and specific_lines:
            ready_specific = [
                line
                for line in specific_lines
                if (current - self._last_used_ts.get(line.id, -1e9)) >= line.cooldown_s
            ]
            if ready_specific:
                chosen = self._weighted_pick(self._avoid_back_to_back(effective_category, ready_specific))

        # 4. Off-cooldown evergreen
        if chosen is None and evergreen_lines:
            ready_evergreen = [
                line
                for line in evergreen_lines
                if (current - self._last_used_ts.get(line.id, -1e9)) >= line.cooldown_s
            ]
            if ready_evergreen:
                chosen = self._weighted_pick(self._avoid_back_to_back(effective_category, ready_evergreen))

        # 5. Least-recently-used fallback across pool (still avoiding back-to-back repeat)
        if chosen is None:
            fallback_pool = self._avoid_back_to_back(effective_category, pool)
            fallback_pool.sort(key=lambda line: self._last_used_ts.get(line.id, -1e9))
            chosen = fallback_pool[0]

        self._used_ids.add(chosen.id)
        self._last_used_ts[chosen.id] = current
        self._last_id_by_category[effective_category] = chosen.id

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
