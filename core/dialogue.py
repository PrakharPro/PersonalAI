from __future__ import annotations

import json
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
        pose = str(raw.get("pose", raw.get("mood", "chill")))
        mood = str(raw.get("mood", pose))
        if not is_valid_pose(pose):
            pose = "chill"
        if not is_valid_pose(mood):
            mood = pose
        tier = str(raw.get("tier", "evergreen")).lower()
        if tier not in ("specific", "evergreen"):
            tier = "evergreen"
        raw_tags = raw.get("tags", ())
        tags = tuple(str(t).strip().lower() for t in raw_tags if str(t).strip()) if isinstance(raw_tags, Iterable) and not isinstance(raw_tags, (str, bytes)) else ()
        return cls(
            id=str(raw["id"]),
            category=str(raw["category"]),
            tier=tier,
            tags=tags,
            mood=mood,
            pose=pose,
            delay_seconds=max(0.0, float(raw.get("delay_seconds", 0.0))),
            weight=max(0.01, float(raw.get("weight", 1.0))),
            cooldown_s=max(0.0, float(raw.get("cooldown_s", 300.0))),
            snark_safe=bool(raw.get("snark_safe", True)),
            text=str(raw["text"]),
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
        current = time.monotonic() if now is None else float(now)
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

        rule_id = str(getattr(intent, "rule_id", ""))
        if rule_id:
            last_scored = dialogue.last_rule_scored_ts(rule_id)
            if last_scored is not None:
                elapsed = current - last_scored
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
        data = json.loads(file_path.read_text(encoding="utf-8"))
        raw_lines = data.get("lines", []) if isinstance(data, dict) else []
        lines = [DialogueLine.from_dict(item) for item in raw_lines if isinstance(item, Mapping)]
        return cls(lines, clock=clock, rng=rng)

    @property
    def lines(self) -> tuple[DialogueLine, ...]:
        return tuple(self._lines)

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_category.keys()))

    def last_rule_scored_ts(self, rule_id: str) -> float | None:
        return self._rule_last_scored_ts.get(rule_id)

    def mark_rule_emitted(self, rule_id: str, now: float | None = None) -> None:
        if rule_id:
            self._rule_last_scored_ts[rule_id] = self._clock() if now is None else float(now)

    def score_intent(
        self,
        intent: Any,
        state: CompanionState,
        now: float | None = None,
    ) -> float:
        return UtilityScorer.score(intent, state, self, now=now)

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
                raw_text = self._rng.choice(p_lines)
                fmt_ctx = _SafeFormatDict({k: v for k, v in (context or {}).items() if v is not None and v != ""})
                try:
                    rendered = raw_text.format_map(fmt_ctx)
                except Exception:
                    rendered = raw_text
                synth = DialogueLine(
                    id=f"persona:{p_norm}:{category}",
                    category=category,
                    tier="evergreen",
                    tags=(),
                    mood=profile.default_pose,
                    pose=profile.default_pose,
                    delay_seconds=0.25,
                    weight=1.0,
                    cooldown_s=0.0,
                    snark_safe=True,
                    text=raw_text,
                )
                return SelectedDialogue(
                    line=synth,
                    rendered_text=rendered,
                    pose=profile.default_pose,
                    mood=profile.default_pose,
                    delay_seconds=0.25,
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
