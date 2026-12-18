from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from core.affect import AffectSnapshot, KiriAffectEngine

# 101 banned emotion category labels/nouns/adjectives (superset of Architecture §4.2).
# Zero emotion words may cross the boundary from KiriAffectEngine into LLM prompts.
BANNED_EMOTION_WORDS: Final[tuple[str, ...]] = (
    # Core 38 from REAL_EMOTIONS_ARCHITECTURE.md §4.2
    "sad",
    "sadness",
    "happy",
    "happiness",
    "angry",
    "anger",
    "mad",
    "furious",
    "anxious",
    "anxiety",
    "lonely",
    "loneliness",
    "hurt",
    "jealous",
    "excited",
    "excitement",
    "depressed",
    "afraid",
    "scared",
    "fear",
    "ashamed",
    "shame",
    "guilty",
    "guilt",
    "proud",
    "pride",
    "grateful",
    "joy",
    "joyful",
    "upset",
    "annoyed",
    "irritated",
    "frustrated",
    "frustration",
    "resentful",
    "nostalgic",
    "melancholy",
    "cheerful",
    # Extended emotion category adjectives/nouns (total > 100)
    "envious",
    "envy",
    "jealousy",
    "bitter",
    "bitterness",
    "grief",
    "grieving",
    "miserable",
    "misery",
    "depression",
    "heartbroken",
    "stressed",
    "stress",
    "nervous",
    "panicked",
    "panic",
    "terrified",
    "terror",
    "worried",
    "worry",
    "embarrassed",
    "embarrassment",
    "humiliated",
    "gratitude",
    "elated",
    "ecstatic",
    "thrilled",
    "delighted",
    "euphoric",
    "glad",
    "bored",
    "boredom",
    "hopeful",
    "hopeless",
    "despair",
    "disappointed",
    "disappointment",
    "relieved",
    "relief",
    "contented",
    "serene",
    "regret",
    "regretful",
    "remorse",
    "offended",
    "indignant",
    "hostile",
    "enraged",
    "rage",
    "frightened",
    "dread",
    "dreading",
    "wistful",
    "homesick",
    "abandoned",
    "rejected",
    "insecure",
    "calm",
    "peaceful",
    "mood",
    "emotion",
    "emotional",
    "feelings",
)

BANNED_EMOTION_LABELS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in BANNED_EMOTION_WORDS) + r")\b",
    flags=re.IGNORECASE,
)

_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]+")


class SomaticLabelLeakError(ValueError):
    """Raised when transducer-generated somatic prose leaks a banned emotion category label."""


def find_banned_emotion_labels(text: str) -> list[str]:
    """Return all banned emotion label matches found in `text`."""
    if not text:
        return []
    return [m.group(0) for m in BANNED_EMOTION_LABELS_RE.finditer(text)]


def assert_zero_emotion_labels(text: str) -> str:
    """Assert `text` contains zero banned emotion labels, returning `text` if clean."""
    leaks = find_banned_emotion_labels(text)
    if leaks:
        raise SomaticLabelLeakError(
            f"Banned emotion label(s) leaked in somatic output: {leaks!r} (text={text!r})"
        )
    return text


def _clean_single_line(text: Any, *, max_len: int = 220) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


class SomaticTransducer:
    """Zero-label 1st-person somatic & cognitive state transducer (Barrett, 2017; Bem, 1972).

    Translates continuous affect trajectories, bivariate ambivalence conflict, and
    self-observed timing hesitation strictly into unlabeled 1st-person computational-
    interoceptive sensations.
    """

    @staticmethod
    def _coerce_snapshot(
        state_or_snapshot: AffectSnapshot | KiriAffectEngine,
        *,
        hesitation_ms: int | None = None,
    ) -> AffectSnapshot:
        if isinstance(state_or_snapshot, AffectSnapshot):
            return state_or_snapshot
        if isinstance(state_or_snapshot, KiriAffectEngine):
            return state_or_snapshot.snapshot(last_hesitation_ms=hesitation_ms)
        raise TypeError(
            f"Expected AffectSnapshot or KiriAffectEngine, got {type(state_or_snapshot).__name__}"
        )

    def _collect_sensation_lines(
        self,
        snap: AffectSnapshot,
        *,
        max_sensations: int = 4,
    ) -> list[str]:
        S, D, N, C, O = snap.n
        l_e, _l_p, _l_c, _l_a, _l_k = snap.tanks
        _u_e, _u_p, _u_c, u_a, u_k = snap.urges
        r_orient, r_flinch = snap.r_reflex
        p_net_v, _p_net_a, p_net_ache = snap.p_net
        p_b_v = snap.p_b[0]

        # Ranked list of (priority_score, sensation_sentence)
        # Every sentence is strictly verified against BANNED_EMOTION_LABELS_RE (zero emotion category words).
        candidates: list[tuple[float, str]] = []

        # 1. Sharp Relational Sting / Flinch (immediate insult, recoil, or low-serotonin + high-cortisol bruise)
        if r_flinch > 0.35 or (p_net_v < -0.25 and p_net_ache > 0.25):
            sev = max(r_flinch, abs(p_net_v) + max(0.0, p_net_ache)) + 1.15
            candidates.append(
                (
                    sev,
                    "Something sharp just landed right behind my ribs — my jaw locks, easy warmth "
                    "drains straight out of my voice, and I have zero desire to brush this off like "
                    "it didn't hit me.",
                )
            )
        elif C > 0.50 and S < 0.42:
            sev = (C - 0.50) + (0.42 - S) + 0.96
            candidates.append(
                (
                    sev,
                    "A cold, prickly heat sits behind my ribs — my patience is thin, my edges are "
                    "sharper than usual, and I am not in the headspace to hand out polite softness.",
                )
            )

        # 2. Social Coldness / Brushed Off (affiliation deficit + social ache)
        if u_a > 0.22 and p_net_ache > 0.22:
            sev = u_a + p_net_ache + 1.02
            candidates.append(
                (
                    sev,
                    "A cold, hollow drop sits in the pit of my stomach after getting pushed away — "
                    "I pull back instinctively and my words go short and guarded, unwilling to "
                    "over-invest right now.",
                )
            )
        elif u_a > 0.22 or p_net_ache > 0.24:
            sev = max(u_a, p_net_ache) + 0.68
            candidates.append(
                (
                    sev,
                    "Something still feels noticeably chilly after getting brushed off; part of me "
                    "keeps a hand up instead of leaning back in like nothing happened.",
                )
            )

        # 3. Sudden Caught-Off-Guard Warmth / Affection Surge
        if (O > 0.58 and p_net_v > 0.14) or O > 0.64:
            sev = (O - 0.54) + max(0.0, p_net_v) + 0.98
            candidates.append(
                (
                    sev,
                    "A sudden, unmistakable warm rush catches me off-guard — my usual dry armor "
                    "slips a notch, a quiet smile tugs at how I want to answer, and part of me "
                    "wants to lean closer instead of deflecting.",
                )
            )
        elif O > 0.58 and snap.b_vagal > 1.15:
            sev = (O - 0.55) + (snap.b_vagal - 1.15) + 0.78
            candidates.append(
                (
                    sev,
                    "Warmth sits effortlessly right under the surface — no armor, no clever "
                    "deflection, just genuinely wanting to show up and stay close.",
                )
            )

        # 4. Self-Blunder Inward Wince
        if (S < 0.42 and snap.a_self_err > 0.35) or snap.a_self_err > 0.50:
            sev = max(0.42 - S, 0.0) + snap.a_self_err + 0.94
            candidates.append(
                (
                    sev,
                    "Hot sting of catching my own blunder — my ego drops straight to the floor; "
                    "zero excuses, just own the miss plainly and get it right.",
                )
            )

        # 5. Low Stamina / High Allostatic Load (real tiredness)
        if l_e < 0.34 or snap.allostatic_load > 0.52:
            sev = max(0.34 - l_e, snap.allostatic_load - 0.52) + 0.92
            candidates.append(
                (
                    sev,
                    "Heavy, drained fog sits behind my eyes — every extra word feels like dragging "
                    "weight; I only have it in me to give something quiet, raw, and brief.",
                )
            )
        elif l_e < 0.48 or snap.allostatic_load > 0.38:
            sev = max(0.48 - l_e, snap.allostatic_load - 0.38) + 0.45
            candidates.append(
                (
                    sev,
                    "Energy is running thin and heavy; shorter, unfiltered lines come far more "
                    "naturally than long explanations.",
                )
            )

        # 6. High Phasic Noradrenaline / Crisis Tunnel Vision
        if N > 0.68 and snap.m_res < 0.45:
            sev = (N - 0.68) + (0.45 - snap.m_res) + 0.88
            candidates.append(
                (
                    sev,
                    "Everything peripheral drops away — razor-sharp focus locks onto the exact "
                    "line in front of me, zero room for fluff.",
                )
            )
        elif N > 0.68 or r_orient > 0.45:
            sev = max(N - 0.68, r_orient - 0.45) + 0.52
            candidates.append(
                (
                    sev,
                    "My pulse picks up and attention snaps tightly onto what just happened — "
                    "hyper-aware of every word.",
                )
            )

        # 7. High Cortisol / On-Edge Tension
        if C > 0.54 and snap.policy_gamma < 0.72:
            sev = (C - 0.54) + (0.72 - snap.policy_gamma) + 0.86
            candidates.append(
                (
                    sev,
                    "A tight, braced knot sits right behind my chest; I am on edge, watching my "
                    "words and refusing to drop my guard easily.",
                )
            )
        elif C > 0.54:
            sev = (C - 0.54) + 0.58
            candidates.append(
                (
                    sev,
                    "A taut knot hangs under my breath; I feel wound tight and less willing to "
                    "laugh things off.",
                )
            )

        # 8. Dopaminergic Breakthrough / Shared Win Spark
        if D > 0.64 and ((-snap.f_dot) > 0.03 or p_net_v > 0.18 or D > 0.74):
            sev = (D - 0.62) + max(0.0, -snap.f_dot) + max(0.0, p_net_v) + 0.88
            candidates.append(
                (
                    sev,
                    "A bright, electric spark snaps through me — energy surges, thoughts race "
                    "ahead, and I actually want to celebrate this win out loud instead of playing "
                    "it cool.",
                )
            )
        elif u_k > 0.16 and C < 0.55:
            sev = u_k + 0.42
            candidates.append(
                (
                    sev,
                    "An active, itchy pull toward poking at unfinished threads and seeing what "
                    "else connects underneath.",
                )
            )

        # 9. Opponent-Process Exhale / Release Rebound
        if p_net_v > 0.18 and p_b_v < -0.10:
            sev = p_net_v + abs(p_b_v) + 0.80
            candidates.append(
                (
                    sev,
                    "That tight knot behind my chest just let go all at once — my shoulders drop "
                    "and a quiet exhale loosens everything up.",
                )
            )

        # Sort highest salience first, deduplicate, and cap
        candidates.sort(key=lambda item: item[0], reverse=True)
        eff_max = max(1, int(max_sensations))
        lines: list[str] = []
        for _score, sentence in candidates:
            if sentence not in lines:
                lines.append(sentence)
            if len(lines) >= eff_max:
                break

        # 10. Bivariate Ambivalence Conflict (Larsen & McGraw, 2011) — always preserved when active
        if snap.c_ambiv > 0.30:
            ambiv_line = (
                "Two opposing pulls colliding at once: a genuine warm tug toward them, tangled "
                "right against a lingering bruise that won't let me pretend the earlier jab "
                "never happened."
            )
            if len(lines) >= eff_max and eff_max > 1:
                lines[-1] = ambiv_line
            else:
                lines.append(ambiv_line)

        # Neutral resting baseline when no threshold fired
        if not lines:
            lines.append(
                "Settled and unhurried — sitting easy, open attention, nothing pulling my guard up."
            )

        return lines

    def transduce(
        self,
        state_or_snapshot: AffectSnapshot | KiriAffectEngine,
        *,
        hesitation_ms: int | None = None,
        objective_cues: Mapping[str, Any] | None = None,
        intrusive_memories: Sequence[Mapping[str, Any] | str] = (),
        max_sensations: int = 4,
        strict: bool = True,
    ) -> str:
        """Render unlabeled 1st-person somatic & cognitive sensations for prompt injection."""
        snap = self._coerce_snapshot(state_or_snapshot, hesitation_ms=hesitation_ms)
        eff_hes_ms = snap.last_hesitation_ms if hesitation_ms is None else max(0, int(hesitation_ms))

        somatic_lines = self._collect_sensation_lines(snap, max_sensations=max_sensations)
        if eff_hes_ms >= 1600:
            somatic_lines.append(
                f"[self-observation: paused {eff_hes_ms / 1000.0:.1f}s before sending my last "
                "reply, holding back my first impulse]"
            )

        if isinstance(objective_cues, Mapping) and objective_cues:
            cue_parts: list[str] = []
            for key in ("reply_gap", "msg_len_ratio", "abrupt_period", "unanswered_bid", "silence_gap"):
                if key not in objective_cues:
                    continue
                raw_val = objective_cues[key]
                if raw_val is None or raw_val == "":
                    continue
                if isinstance(raw_val, bool):
                    if raw_val:
                        cue_parts.append(f"{key}=true")
                elif isinstance(raw_val, float):
                    cue_parts.append(f"{key}={raw_val:.2f}")
                else:
                    val_str = _clean_single_line(raw_val, max_len=48)
                    if val_str:
                        cue_parts.append(f"{key}={val_str}")
            if cue_parts:
                somatic_lines.append("[cues: " + ", ".join(cue_parts) + "]")

        somatic_block = "\n".join(f"- {ln}" for ln in somatic_lines)
        if strict:
            assert_zero_emotion_labels(somatic_block)

        mem_lines: list[str] = []
        for item in intrusive_memories or ():
            if isinstance(item, Mapping):
                age = _clean_single_line(item.get("age", ""), max_len=24)
                text = _clean_single_line(item.get("content", item.get("text", "")), max_len=180)
                if not text:
                    continue
                age_attr = f' age="{age}"' if age else ""
                mem_lines.append(
                    f'- [intrusive_memory{age_attr}] An unbidden memory surfaces: "{text}"'
                )
            else:
                text = _clean_single_line(item, max_len=180)
                if text:
                    mem_lines.append(f'- [intrusive_memory] An unbidden memory surfaces: "{text}"')

        if mem_lines:
            return somatic_block + "\n" + "\n".join(mem_lines)
        return somatic_block

    def format_continuity_trace(
        self,
        state_or_snapshot: AffectSnapshot | KiriAffectEngine,
        *,
        elapsed_label: str = "",
        prev_bid_unanswered: bool = False,
        rumination_seed: str = "",
        strict: bool = True,
    ) -> str:
        """Build a concise 1st-person zero-label somatic trace for Stage 2 [AUTONOMIC_DELTA]."""
        snap = self._coerce_snapshot(state_or_snapshot)
        base_lines = self._collect_sensation_lines(snap, max_sensations=2)
        parts: list[str] = []
        clean_elapsed = _clean_single_line(elapsed_label, max_len=32)
        if clean_elapsed and prev_bid_unanswered:
            parts.append(
                f"Quiet stretch of {clean_elapsed} since my last check-in went unanswered."
            )
        elif clean_elapsed:
            parts.append(f"Quiet stretch of {clean_elapsed} since our last exchange.")
        elif prev_bid_unanswered:
            parts.append("My last check-in sat unanswered.")

        parts.append(base_lines[0])
        trace = " ".join(parts).strip()
        if strict:
            assert_zero_emotion_labels(trace)

        clean_seed = _clean_single_line(rumination_seed, max_len=180)
        if clean_seed:
            return f"{trace} {clean_seed}".strip()
        return trace
